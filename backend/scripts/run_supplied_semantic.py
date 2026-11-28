"""Run the semantic-intelligence agent swarm from assistant-written replies - no provider, no spend.

    # OFFLINE (no database): walk every topic through the four agents, fulfil questions from the kernel, validate
    python -m scripts.run_supplied_semantic rounds --chapter 2 [--fulfil data/cambridge_g4_water/semantic_kernels/ch02.json]
    python -m scripts.run_supplied_semantic check-db --chapter 2         # read-only: offline plan == saved topics/concepts
    python -m scripts.run_supplied_semantic status --chapter 2

    # LIVE: runs app.services.semantic_intelligence_service.process_semantic_chapter_by_id and WRITES the chapter's row
    python -m scripts.run_supplied_semantic run --extraction-id 859 --chapter 2 --confirm-live

Why `rounds` instead of just running the pipeline: when a reply is missing, the pipeline's abort logic stops every
slice that has not started, so one question would surface per round. `rounds` calls the REAL agent methods
(IntelligenceSwarm._run_agent_1..4 and _merge_concept) slice by slice and records every missing question in one pass.
The prompts are therefore the ones the live run will build, and the live run finds every reply already in place.

The store serves only the swarm's call site (_generate_with_fallback) here. Replies come from files; a prompt that
differs by one character is not served. The `llm_model` column is set truthfully for the live run (it would otherwise
say deepseek for text the assistant wrote).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

STORE_ROOT = BACKEND / "data" / "supplied_llm"
ALLOWED = frozenset({"_generate_with_fallback"})
MODEL_LABEL = "claude-sonnet-5-5 (supplied in-session)"          # llm_model is varchar(50)
OFFICIAL = "No official curriculum outcomes available for this subject."
ROLE = {1: "CBSE Curriculum Intelligence Expert", 2: "Master CBSE Teacher", 3: "Senior CBSE Assessment Architect", 4: "CBSE Chief Examiner"}
EXTRACTION = {1: 858, 2: 859, 3: 860, 4: 861}


def run_name(chapter: int) -> str:
    return f"g4water_sem_ch0{chapter}"


def _offline_env() -> None:
    os.environ["MARIADB_HOST"] = "127.0.0.1"
    os.environ["MARIADB_PORT"] = "1"


def _agent_of(prompt: str) -> int | None:
    for number, role in ROLE.items():
        if role in prompt[:600]:
            return number
    return None


def _topic_and_concepts(prompt: str, known: list[str]) -> tuple[str, list[str]]:
    topic = re.search(r"^Topic being (?:analysed|assessed):\s*(.+?)\s*$", prompt, re.MULTILINE).group(1)
    block = prompt.split("CONCEPTS TO EXTRACT", 1)[1].split("\n\n", 1)[0].splitlines()[1:]
    names = []
    for line in block:
        for name in known:
            if re.match(rf"^\d+\.\s+{re.escape(name)}(?:\s+-\s|$)", line.strip()):
                names.append(name)
                break
    return topic, names


def fulfil_pending(store, kernel: dict) -> int:
    """Write a reply for every unanswered question whose topic and concepts the kernel covers."""
    from scripts import semantic_kernel as sk

    known = [c["name"] for c in kernel["concepts"]]
    written = 0
    for key in store.keys_pending():
        record = json.loads((store.pending / f"{key}.json").read_text(encoding="utf-8"))
        prompt = record["prompt"]
        agent = _agent_of(prompt)
        if agent is None:
            continue
        topic, names = _topic_and_concepts(prompt, known)
        if not names:
            continue
        reply = sk.BUILDERS[agent](kernel, topic, names)
        (store.responses / f"{key}.txt").write_text(json.dumps(reply, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        written += 1
    return written


async def walk(chapter: int, store, quiet: bool = False) -> dict:
    """One pass over every slice: ask each agent whose inputs exist; collect all missing questions."""
    from app.semantic_intelligence.agents import IntelligenceSwarm
    from app.semantic_intelligence.deepseek_client import SuppliedResponseMissing
    from scripts import semantic_kernel as sk

    ctx = sk.load_context(chapter)
    swarm = IntelligenceSwarm()
    result = {"slices": [], "complete": 0, "merged": [], "ctx": ctx}
    for s in ctx["slices"]:
        title, content, concepts = s["title"], s["content"], s["concepts"]
        state = {"slice": title, "concepts": [c["name"] for c in concepts], "A1": False, "A2": False, "A3": False, "A4": False}
        out = {}
        try:
            out[1], *_ = await swarm._run_agent_1_cognitive(content, ctx["chapter_name"], ctx["summary"], title, concepts)
            state["A1"] = True
            out[2], *_ = await swarm._run_agent_2_pedagogy(content, out[1], ctx["chapter_name"], ctx["summary"], title, concepts)
            state["A2"] = True
        except SuppliedResponseMissing:
            pass
        if state["A2"]:
            for number, call in ((3, lambda: swarm._run_agent_3_assessment(content, out[1], out[2], ctx["chapter_name"], ctx["summary"], title, concepts, OFFICIAL)),
                                 (4, lambda: swarm._run_agent_4_rubrics(content, out[1], out[2], ctx["chapter_name"], ctx["summary"], title, concepts, "EVS", "4"))):
                try:
                    out[number], *_ = await call()
                    state[f"A{number}"] = True
                except SuppliedResponseMissing:
                    pass
        if all(state[f"A{n}"] for n in (1, 2, 3, 4)):
            from app.semantic_intelligence.agents import _blocks_by_concept
            by_agent = [_blocks_by_concept(out[n], concepts) for n in (1, 2, 3, 4)]
            reasoning = {"cognitive": out[1].get("pedagogical_reasoning"), "pedagogy": out[2].get("pedagogical_reasoning"),
                         "assessment": out[3].get("pedagogical_reasoning"), "rubrics": out[4].get("pedagogical_reasoning")}
            for c in concepts:
                blocks = [a.get(c["name"]) or {} for a in by_agent]
                merged = swarm._merge_concept(c["name"], *blocks, reasoning, content, "EVS", "4")
                result["merged"].append(merged)
            result["complete"] += 1
        result["slices"].append(state)
    return result


def _print_table(result: dict) -> None:
    print(f"{'slice':<52} A1 A2 A3 A4  concepts")
    for s in result["slices"]:
        print(f"{s['slice'][:50]:<52} " + "  ".join("ok" if s[f"A{n}"] else ".." for n in (1, 2, 3, 4)) + f"  {len(s['concepts'])}")


def _summarise(result: dict) -> None:
    merged = result["merged"]
    if not merged:
        return
    from app.semantic_intelligence.schemas import ConceptIntelligenceObject
    print(f"\nmerged concepts: {len(merged)} of {sum(len(s['concepts']) for s in result['slices'])}")
    bad = 0
    for m in merged:
        name = m.get("concept", {}).get("concept_name")
        items = ((m.get("assessment_rubrics") or {}).get("items")) or []
        unverified = [i["item_id"] for i in items if not i.get("evidence_verified")]
        try:
            ConceptIntelligenceObject(**m)
            valid = True
        except Exception as exc:  # noqa: BLE001
            valid, bad = False, bad + 1
            print(f"  INVALID {name}: {str(exc)[:200]}")
        print(f"  {'ok ' if valid else 'BAD'} {name[:44]:<44} know {len(m['knowledge_items'])} abil {len(m['abilities'])} "
              f"misc {len(m['misconceptions'])} obj {len(m['learning_objectives'])} blueprint {len(m['assessment_blueprint'])} "
              f"items {len(items)} verified {len(items) - len(unverified)}/{len(items)}")
    print("all merged concepts validate" if not bad else f"{bad} concept(s) failed validation")


async def cmd_rounds(args) -> int:
    _offline_env()
    from app.semantic_intelligence import deepseek_client as dc
    from app.semantic_intelligence.supplied_store import SuppliedStore

    from app.semantic_intelligence.supplied_store import prompt_key

    store = SuppliedStore(STORE_ROOT, run_name(args.chapter), allowed=ALLOWED)
    asked: list[str] = []
    original_resolve = store.resolve

    def recording_resolve(prompt, system_prompt="", response_format=None):
        asked.append(prompt_key(system_prompt, prompt, response_format))
        return original_resolve(prompt, system_prompt, response_format)

    store.resolve = recording_resolve                      # remember exactly which questions a complete pass asks
    # The store names the asker as the first stack frame outside the store and client modules. The recording wrapper above
    # is such a frame, so without this the store would see the wrapper as the caller, refuse every question as "not an
    # allowed caller" and never write a pending file. Skipping the wrapper's own module lets the real caller
    # (_generate_with_fallback, one frame further out) be found.
    from app.semantic_intelligence import supplied_store as _ss
    _ss._SKIP_MODULES = set(_ss._SKIP_MODULES) | {recording_resolve.__module__}
    dc.install_supplied(store)
    kernel = json.loads(Path(args.fulfil).read_text(encoding="utf-8")) if args.fulfil else None
    for round_no in range(1, 8):
        del asked[:]
        result = await walk(args.chapter, store)
        print(f"\n== round {round_no}: {result['complete']} of {len(result['slices'])} slices complete; "
              f"{len(store.keys_pending())} unanswered question(s) on file")
        _print_table(result)
        if result["complete"] == len(result["slices"]):
            _summarise(result)
            manifest = []
            for key in dict.fromkeys(asked):
                record = json.loads((store.pending / f"{key}.json").read_text(encoding="utf-8"))
                reply = (store.responses / f"{key}.txt").read_bytes()
                import hashlib
                manifest.append({"key": key, "agent": _agent_of(record["prompt"]),
                                 "topic": re.search(r"^Topic being (?:analysed|assessed):\s*(.+?)\s*$", record["prompt"], re.MULTILINE).group(1),
                                 "reply_sha256": hashlib.sha256(reply).hexdigest()})
            (store.root / "final_keys.json").write_text(json.dumps({"chapter": args.chapter, "calls": manifest}, indent=2), encoding="utf-8")
            print(f"final manifest: {len(manifest)} agent call(s) -> {store.root / 'final_keys.json'}")
            return 0
        if kernel is None:
            print("\nnothing fulfils these automatically (no --fulfil kernel); answer the pending files by hand.")
            return 3
        written = fulfil_pending(store, kernel)
        print(f"fulfilled {written} question(s) from the kernel")
        if not written:
            print("no progress: a question could not be matched to the kernel (topic or concept names differ?)")
            return 3
    return 3


def cmd_status(args) -> int:
    _offline_env()
    from app.semantic_intelligence.supplied_store import SuppliedStore

    store = SuppliedStore(STORE_ROOT, run_name(args.chapter), allowed=ALLOWED)
    print(f"answered: {len(store.keys_answered())} | unanswered: {len(store.keys_pending())}")
    return 0


def cmd_check_db(args) -> int:
    """Read-only: every input the LIVE run builds its prompts from equals what the offline run used.

    The live service (process_semantic_chapter_by_id) takes the chapter name from document_tittle, subject and
    standard from the row, the text from md_content, the topics/concepts from topic_master/lms_concept and the official
    outcomes from the curriculum. If any of them differs by a character the prompts differ, no stored reply matches,
    and the swarm would save a PARTIAL row. So all of them are compared here, before anything is written.
    """
    import pymysql

    _offline_env()
    from app.semantic_intelligence import pipeline as sp
    from scripts import semantic_kernel as sk
    ctx = sk.load_context(args.chapter)
    os.environ.pop("MARIADB_HOST", None)
    os.environ.pop("MARIADB_PORT", None)
    from app.utils.config import Settings
    live = Settings()          # the module-level `settings` was frozen with the offline placeholder host when the pipeline imported it
    conn = pymysql.connect(host=live.mariadb_host, port=int(live.mariadb_port), user=live.mariadb_user,
                           password=live.mariadb_password, database=live.mariadb_db, charset="utf8mb4", autocommit=True,
                           connect_timeout=20, read_timeout=120)
    ext_id = EXTRACTION[args.chapter]
    with conn.cursor() as cur:
        cur.execute("SET SESSION TRANSACTION READ ONLY")
        cur.execute("SELECT md_content, document_tittle, subject_name, standard, standard_id, subject_id FROM document_extractions WHERE id = %s", (ext_id,))
        md, title, subject, standard, std_id, sub_id = cur.fetchone()
        cur.execute("""SELECT t.id, t.name, t.description, c.name, c.description FROM topic_master t LEFT JOIN lms_concept c ON c.topic_id = t.id
                        WHERE t.extraction_id = %s AND COALESCE(t.topic_show_hide, 1) = 1
                        ORDER BY t.topic_sort_order ASC, t.id ASC, c.id ASC""", (ext_id,))
        rows = cur.fetchall()
        cur.execute("SELECT id FROM lms_curriculum WHERE standard_id = %s AND subject_id = %s ORDER BY id DESC LIMIT 1", (std_id, sub_id))
        curriculum = cur.fetchone()
        outcomes = 0
        if curriculum:
            cur.execute("SELECT COUNT(*) FROM lms_learning_outcomes WHERE curriculum_id = %s", (curriculum[0],))
            outcomes = cur.fetchone()[0]
    plan: list[dict] = []                                           # the same shape _topic_plan builds
    for topic_id, tname, tdesc, cname, cdesc in rows:
        if not plan or plan[-1]["topic_id"] != topic_id:
            plan.append({"topic_id": topic_id, "topic_name": tname, "description": (tdesc or "").strip(), "concepts": []})
        if cname:
            plan[-1]["concepts"].append({"name": cname, "description": (cdesc or "").strip()})

    def shape(slices: list[dict]) -> list:
        return [(s["title"], s["content"], [(c["name"], c["description"]) for c in s["concepts"]]) for s in slices]

    live_slices = sp._slices_from_topics(md, plan)
    checks = {
        "chapter name (document_tittle) == unit chapter name": title == ctx["chapter_name"],
        "subject is EVS and standard is 4 (the service uses str(standard))": (str(subject), str(standard)) == ("EVS", "4"),
        "md_content == the text the offline run used": md == ctx["md"],
        "no official outcomes (agent 3 sees the 'none available' sentence)": outcomes == 0,
        "chapter summary identical": sp._summary_from_topics(title, plan) == ctx["summary"],
        "topics and concepts (names, descriptions, order) identical":
            [(t["topic_name"], t["description"], [(c["name"], c["description"]) for c in t["concepts"]]) for t in plan]
            == [(t["topic_name"], t["description"], [(c["name"], c["description"]) for c in t["concepts"]]) for t in ctx["topic_plan"]],
        "slices (title, text, concepts) identical": shape(live_slices) == shape(ctx["slices"]),
    }
    for label, ok in checks.items():
        print(f"  {'ok  ' if ok else 'FAIL'} {label}")
    ok = all(checks.values())
    print(f"chapter {args.chapter}: live inputs == offline inputs: {ok}")
    if not checks["chapter name (document_tittle) == unit chapter name"]:
        print(f"  document_tittle={title!r}  offline={ctx['chapter_name']!r}")
    if not checks["md_content == the text the offline run used"]:
        print(f"  md lengths: db {len(md)} offline {len(ctx['md'])}")
    return 0 if ok else 1


async def cmd_run(args) -> int:
    if not args.confirm_live:
        print("refusing: `run` writes the chapter's semantic_intelligence row to the shared database; pass --confirm-live.")
        return 2
    from app.semantic_intelligence import deepseek_client as dc
    from app.semantic_intelligence.deepseek_client import SuppliedResponseMissing
    from app.semantic_intelligence.supplied_store import SuppliedStore
    from app.utils.config import Settings
    from app.services import semantic_intelligence_service as svc

    Settings.active_llm_model = property(lambda self: MODEL_LABEL)          # the truth about who wrote the replies
    store = SuppliedStore(STORE_ROOT, run_name(args.chapter), allowed=ALLOWED)
    dc.install_supplied(store)
    try:
        result = await svc.process_semantic_chapter_by_id(args.extraction_id, force=bool(args.force))
    except SuppliedResponseMissing as exc:
        print("WAITING: a reply is missing (the offline `rounds` run should have produced all of them):", exc)
        return 3
    print(json.dumps({k: result.get(k) for k in ("status", "action", "semantic_id", "semantic_data", "message")}, indent=2, default=str))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("rounds")
    r.add_argument("--chapter", type=int, required=True)
    r.add_argument("--fulfil", type=Path, help="a kernel JSON; unanswered questions it covers are answered from it")
    for name in ("status", "check-db"):
        s = sub.add_parser(name)
        s.add_argument("--chapter", type=int, required=True)
    x = sub.add_parser("run")
    x.add_argument("--chapter", type=int, required=True)
    x.add_argument("--extraction-id", type=int, required=True)
    x.add_argument("--confirm-live", action="store_true")
    x.add_argument("--force", action="store_true",
                   help="the chapter already has a row (this tool wrote it): regenerate and UPDATE that same row in place")
    a = ap.parse_args()
    if a.cmd == "rounds":
        return asyncio.run(cmd_rounds(a))
    if a.cmd == "run":
        return asyncio.run(cmd_run(a))
    return cmd_status(a) if a.cmd == "status" else cmd_check_db(a)


if __name__ == "__main__":
    raise SystemExit(main())
