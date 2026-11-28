"""Drive the chapter pipeline's LLM calls from replies an assistant wrote - no provider.

    # OFFLINE (no database): what would the pipeline make of this chapter?
    python -m scripts.run_supplied_chapter preview --md chapter.md --run g4water_ch01 \\
        --chapter-name "Global water resources: Distribution and historical impact" \\
        --subject EVS --standard 4 --board CAMBRIDGE [--report preview.json]

    python -m scripts.run_supplied_chapter status --run g4water_ch01
    python -m scripts.run_supplied_chapter adopt  --run g4water_ch01 OLDKEY NEWKEY

    # LIVE: writes real rows into the shared database. Needs --confirm-live.
    python -m scripts.run_supplied_chapter run --extraction-id 123 --run g4water_ch01 --confirm-live

How a chapter gets through, in rounds. Each command runs until the pipeline asks a
question nobody has answered, writes that question to
data/supplied_llm/<run>/pending/<key>.json, and exits with status 3. The assistant
reads it, writes the model's reply to data/supplied_llm/<run>/responses/<key>.txt, and
the command is run again. The topics round, then the concepts round. Nothing is
decided here: grounding, dedupe, quota, confidence and the audit are the repo's own
code running on the reply, so the scores are measured from the book.

`preview` never opens a database connection: before anything from `app` is imported
the connection settings are pointed at a closed local port (the same device the tests
use), so the imports the services make at load time fail harmlessly. What it shows are
the pre-audit scores - the audit needs the rows in the database and can only lower a
score. `run` is the real thing and refuses to start without --confirm-live. It never
passes force=True: re-running a chapter that already has topics and concepts would
rewrite real rows.

Exit status: 0 done, 3 waiting for replies, 2 usage, 1 error.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

DEFAULT_STORE = Path(__file__).resolve().parents[1] / "data" / "supplied_llm"
EXIT_WAITING = 3


def _report_pending(store, exc: Exception) -> int:
    pending = store.keys_pending()
    print(f"\nWAITING: {len(pending)} question(s) need a reply.")
    print(f"  reason: {exc}")
    for key in pending:
        record = json.loads((store.pending / f"{key}.json").read_text(encoding="utf-8"))
        print(f"  - {key[:12]}  {record['caller'].rsplit('.', 1)[-1]:<22} {record['prompt_chars']:>7,} chars   "
              f"{record['logical_id'].split('|', 1)[-1][:50]}")
        print(f"      read   {store.pending / (key + '.json')}")
        print(f"      write  {store.responses / (key + '.txt')}")
    return EXIT_WAITING


def _units_for_prompt(unit_json: Path) -> list[dict]:
    """The `Available Units` list the live pipeline will offer for this standard/subject: the one unit that
    scripts/create_unit.py wrote (read from its rollback file, so no database is needed)."""
    data = json.loads(Path(unit_json).read_text(encoding="utf-8"))
    return [{"unit_id": data["unit_id"], "unit_name": data["unit"]["name"],
             "chapters_in_this_unit": json.loads(data["unit"]["unit_chapters"])}]


def _bar(value: float, width: int = 10) -> str:
    filled = max(0, min(width, round(value * width)))
    return "#" * filled + "." * (width - filled)


async def preview(args) -> int:
    # Before ANY import from app: a closed local port keeps module-load-time database
    # initialisation off the shared server. Nothing below opens a session.
    os.environ["MARIADB_HOST"] = "127.0.0.1"
    os.environ["MARIADB_PORT"] = "1"

    from app.semantic_intelligence import deepseek_client as dc
    from app.semantic_intelligence.deepseek_client import SuppliedResponseMissing
    from app.semantic_intelligence.supplied_store import SuppliedStore
    from app.services import chapter_text as ct
    from app.services import concept_budget, concept_service, topic_service
    from app.services import curriculum_frame as curf

    md = Path(args.md).read_text(encoding="utf-8")
    store = SuppliedStore(args.store_dir, args.run)
    dc.install_supplied(store)
    report: dict = {"run": args.run, "md_chars": len(md)}

    outline, authoritative = ct.topic_outline(md)
    print(f"chapter markdown: {len(md):,} chars | outline authoritative: {authoritative}")
    print(outline if authoritative else "(no numbered outline - topic confidence caps at 0.75)")
    report["outline_authoritative"] = authoritative

    frame = curf.CurriculumFrame()                      # nothing loaded for this unit: the 'content' profile
    # The live pipeline hands the topic call frame.prompt_block(), never an empty string; a preview that passed ""
    # would build a different prompt, so every reply would have to be adopted onto the live key.
    tasks = [topic_service.generate_topics(
        md_content=md, chapter_name=args.chapter_name, subject_name=args.subject,
        standard=args.standard, board=args.board, curriculum_block=frame.prompt_block(), extraction_id=0)]
    if args.unit_json:                                  # the live pipeline asks the unit question at the same moment
        from app.services import chapter_service
        tasks.insert(0, chapter_service.map_unit(
            chapter_name=args.chapter_name, md_content=md, units_for_prompt=_units_for_prompt(args.unit_json)))
    outcomes = await asyncio.gather(*tasks, return_exceptions=True)   # both questions are recorded in one round
    for outcome in outcomes:
        if isinstance(outcome, SuppliedResponseMissing):
            return _report_pending(store, outcome)
        if isinstance(outcome, BaseException):
            raise outcome
    topics = outcomes[-1]
    if args.unit_json:
        unit = outcomes[0]
        print(f"unit question answered: mapped_unit_id {unit['unit_id']} | confidence {unit['confidence']} | "
              f"{unit['chapter_summary'][:110]}")
        report["unit"] = {k: unit[k] for k in ("unit_id", "confidence", "chapter_summary")}

    print(f"\n== TOPICS ({len(topics['topics'])}) | duplicates dropped {topics['duplicates_dropped']} | "
          f"thin {topics['thin_topics'] or 'none'}")
    for i, t in enumerate(topics["topics"], start=1):
        print(f"  {i}. {t['topic_name'][:58]:<58} conf {t['confidence']:.3f} {_bar(t['confidence'])} "
              f"{t['confidence_status']:<14} grounded={bool(t.get('evidence_verified'))} span={t['span_chars']:,}")
    report["topics"] = [{k: t.get(k) for k in ("topic_name", "description", "estimated_minutes", "source_evidence",
                                               "evidence_verified", "confidence", "confidence_status", "span_chars")}
                        for t in topics["topics"]]

    live_topics = [{"id": i, "name": t["topic_name"], "description": t.get("description", ""),
                    "estimated_minutes": t.get("estimated_minutes")} for i, t in enumerate(topics["topics"], start=1)]
    spans = ct.partition_by_topics(md, [t["name"] for t in live_topics])
    budget =concept_budget.chapter_budget(
        topic_count=len(live_topics), spans=spans, lo_count=frame.lo_count,
        competency_count=frame.competency_count, periods=None, chapter_chars=len(md))
    print(f"\nconcept budget: target {budget.target} ({budget.low}-{budget.high}) from {budget.source}; quota {budget.quota}")
    report["concept_budget"] = budget.as_dict()

    try:
        extracted = await concept_service.generate_concepts(
            extraction_id=0, md_content=md, all_topics=live_topics, budget=budget, frame=frame,
            chapter_name=args.chapter_name, subject_name=args.subject, standard=args.standard, board=args.board)
    except SuppliedResponseMissing as exc:
        return _report_pending(store, exc)

    print(f"\n== CONCEPTS ({extracted['concepts_extracted']}) | grounded {extracted['grounded_concepts']} | "
          f"ungrounded {extracted['ungrounded_concepts']} | duplicates dropped {extracted['duplicates_dropped']} | "
          f"trimmed {len(extracted['trimmed'])} | failed topics {len(extracted['failed_topics'])}")
    bands: dict[str, int] = {}
    report["concepts"] = []
    for result in extracted["results"]:
        print(f"\n  [{result['topic_name']}]")
        for c in result["concepts"]:
            bands[c["review_status"]] = bands.get(c["review_status"], 0) + 1
            print(f"    {c['confidence']:.3f} {_bar(c['confidence'])} {c['review_status']:<14} "
                  f"{c['name'][:56]}")
            report["concepts"].append({"topic": result["topic_name"], **{k: c.get(k) for k in (
                "name", "description", "source_evidence", "evidence_verified", "confidence",
                "confidence_profile", "confidence_parts", "review_status", "estimated_mastery_minutes")}})
    print(f"\nbands (pre-audit): {bands}")
    report["bands"] = bands
    if args.report:
        Path(args.report).write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str) + "\n",
                                     encoding="utf-8")
        print(f"report -> {args.report}")
    return 0


async def live(args) -> int:
    if not args.confirm_live:
        print("refusing: `run` writes real rows into the shared database; pass --confirm-live to proceed.")
        return 2

    from app.semantic_intelligence import deepseek_client as dc
    from app.semantic_intelligence.deepseek_client import SuppliedResponseMissing
    from app.semantic_intelligence.supplied_store import SuppliedStore
    from app.services import chapter_pipeline

    store = SuppliedStore(args.store_dir, args.run)
    dc.install_supplied(store)
    try:
        result = await chapter_pipeline.run(args.extraction_id, force=False, progress=lambda m: print("  ..", m))
    except SuppliedResponseMissing as exc:
        return _report_pending(store, exc)
    summary = {k: result.get(k) for k in (
        "status", "action", "chapter_master_id", "topics_extracted", "concepts_extracted", "grounded_concepts",
        "ungrounded_concepts", "flagged_concepts", "extraction_confidence", "outline_authoritative")}
    print(json.dumps(summary, indent=2, default=str))
    return 0


async def enrich(args) -> int:
    """LIVE: the Concept Queue's enrichment pass (definition, mastery threshold, minutes) for one extraction.

    One call per chapter. The first run only READS and records the question (the prompt carries the real concept ids);
    nothing is written until a reply is in place and the run is repeated."""
    if not args.confirm_live:
        print("refusing: `enrich` writes definitions and thresholds into lms_concept; pass --confirm-live to proceed.")
        return 2

    from app.semantic_intelligence import deepseek_client as dc
    from app.semantic_intelligence.deepseek_client import SuppliedResponseMissing
    from app.semantic_intelligence.supplied_store import SuppliedStore
    from app.services import concept_service

    store = SuppliedStore(args.store_dir, args.run)
    dc.install_supplied(store)
    try:
        result = await concept_service.process_concepts_by_id(args.extraction_id, force=False)
    except SuppliedResponseMissing as exc:
        return _report_pending(store, exc)
    print(json.dumps({k: result.get(k) for k in ("status", "action", "updated", "message")}, indent=2, default=str))
    return 0


def check_reply(md: str, reply: dict, allowance: dict[str, int] | None = None) -> list[str]:
    """Test a reply's evidence quotes the way the pipeline will, before the pipeline sees them.

    For every quote: 5-10 words, present VERBATIM in the chapter, present exactly ONCE, and inside
    the part of the chapter its own topic owns. For a concepts reply also: one entry per topic with
    the topic name unchanged, concept names of 2-6 words, descriptions of 1-2 sentences, and each
    topic's minutes summing to its budget when `allowance` ({topic: minutes}) is given.
    """
    os.environ.setdefault("MARIADB_HOST", "127.0.0.1")
    os.environ.setdefault("MARIADB_PORT", "1")
    from app.services import chapter_text as ct

    norm = lambda s: " ".join(str(s).split())  # noqa: E731
    problems: list[str] = []
    topics = reply.get("topics") or []
    names = [t.get("topic_name") or t.get("name") for t in topics]
    spans = ct.partition_by_topics(md, [str(n) for n in names])
    flat = norm(md)

    def check_quote(label: str, quote: str, span: tuple[int, int]) -> None:
        q = norm(quote)
        n_words = len(q.split())
        if not 5 <= n_words <= 10:
            problems.append(f"{label}: quote has {n_words} words (need 5-10): {q!r}")
        count = flat.lower().count(q.lower())
        if count == 0:
            problems.append(f"{label}: quote is NOT in the chapter verbatim: {q!r}")
        elif count > 1:
            problems.append(f"{label}: quote occurs {count} times (must be unique): {q!r}")
        elif q.lower() not in norm(md[span[0]:span[1]]).lower():
            problems.append(f"{label}: quote is outside its own topic's part of the chapter: {q!r}")

    for topic, span in zip(topics, spans):
        tname = topic.get("topic_name") or topic.get("name")
        if "source_evidence" in topic:                                   # a topics reply
            check_quote(f"topic {tname!r}", topic["source_evidence"], span)
        for concept in topic.get("concepts") or []:                      # a concepts reply
            label = f"concept {concept.get('name')!r}"
            check_quote(label, concept.get("source_evidence", ""), span)
            if not 2 <= len(str(concept.get("name", "")).split()) <= 6:
                problems.append(f"{label}: name must be 2-6 words")
            sentences = len(re.findall(r"[.!?](?:\s|$)", str(concept.get("description", ""))))
            if not 1 <= sentences <= 2:
                problems.append(f"{label}: description must be 1-2 sentences, has {sentences}")
            if concept.get("curriculum_codes"):
                problems.append(f"{label}: cites curriculum codes, but none are loaded")
        if allowance and tname in allowance and topic.get("concepts"):
            total = sum(int(c.get("estimated_mastery_minutes") or 0) for c in topic["concepts"])
            if abs(total - allowance[tname]) > 2:
                problems.append(f"topic {tname!r}: minutes sum to {total}, budget is {allowance[tname]}")
    return problems


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    cp = sub.add_parser("check-reply", help="offline: test a reply file's quotes and shape against the chapter")
    cp.add_argument("--md", required=True, type=Path)
    cp.add_argument("--reply", required=True, type=Path)
    cp.add_argument("--minutes", help='topic budgets as JSON, e.g. \'{"Topic A": 20}\'')

    def common(p):
        p.add_argument("--run", required=True, help="name of this run's folder under the store")
        p.add_argument("--store-dir", type=Path, default=DEFAULT_STORE)

    p = sub.add_parser("preview", help="offline: topics, concepts and scores for a markdown file")
    common(p)
    p.add_argument("--md", required=True, type=Path)
    p.add_argument("--chapter-name", required=True)
    p.add_argument("--subject", required=True)
    p.add_argument("--standard", required=True)
    p.add_argument("--board", required=True)
    p.add_argument("--report", type=Path, help="write the full preview as JSON")
    p.add_argument("--unit-json", type=Path,
                   help="the unit's rollback file from create_unit.py: also builds the unit question the live pipeline asks")

    p = sub.add_parser("status", help="what is pending / answered")
    common(p)

    p = sub.add_parser("adopt", help="reuse an answered reply for a drifted prompt")
    common(p)
    p.add_argument("old_key")
    p.add_argument("new_key")

    p = sub.add_parser("run", help="LIVE: run chapter_pipeline for one extraction")
    common(p)
    p.add_argument("--extraction-id", required=True, type=int)
    p.add_argument("--confirm-live", action="store_true")

    p = sub.add_parser("enrich", help="LIVE: the enrichment pass (definition, mastery threshold, minutes) for one extraction")
    common(p)
    p.add_argument("--extraction-id", required=True, type=int)
    p.add_argument("--confirm-live", action="store_true")

    args = ap.parse_args()
    if args.cmd == "check-reply":
        text = args.reply.read_text(encoding="utf-8").strip()
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
        problems = check_reply(args.md.read_text(encoding="utf-8"), json.loads(text),
                               json.loads(args.minutes) if args.minutes else None)
        for p in problems:
            print("  -", p)
        print(f"{len(problems)} problem(s)")
        return 1 if problems else 0
    if args.cmd in ("status", "adopt"):
        os.environ["MARIADB_HOST"], os.environ["MARIADB_PORT"] = "127.0.0.1", "1"
        from app.semantic_intelligence.supplied_store import SuppliedStore
        store = SuppliedStore(args.store_dir, args.run)
        if args.cmd == "adopt":
            print("adopted ->", store.adopt(args.old_key, args.new_key))
            return 0
        print(f"answered: {len(store.keys_answered())} | pending: {len(store.keys_pending())}")
        for key in store.keys_pending():
            record = json.loads((store.pending / f"{key}.json").read_text(encoding="utf-8"))
            print(f"  pending {key[:12]} {record['caller'].rsplit('.', 1)[-1]} {record['prompt_chars']:,} chars")
        return 0
    if args.cmd == "enrich":
        return asyncio.run(enrich(args))
    return asyncio.run(preview(args) if args.cmd == "preview" else live(args))


if __name__ == "__main__":
    raise SystemExit(main())
