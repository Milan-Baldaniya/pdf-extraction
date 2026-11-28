"""Independent checks on the Grade 4 'Water' unit. None of them relies on the assistant's say-so.

    python -m scripts.verify_unit controls    # offline: does the confidence score catch bad evidence? (negative controls)
    python -m scripts.verify_unit coverage    # offline: held-out answer key vs the authored concepts
    python -m scripts.verify_unit reconcile   # read-only database check, after the writes: counts, tenant, hierarchy, no stray rows

controls   Takes the real authored concepts and damages them in ways a careless or dishonest author could:
           a quote from another chapter, a quote from another topic, a duplicated name, an empty quote - and
           three that a score of this kind CANNOT see: a one-word quote, a heading used as the quote, and a real
           quote that does not support the concept. The repo's own scorer (confidence.score_concept) judges all
           of them, so the output says where the instrument is sound and where it is blind.
coverage   Compares the concepts with things written independently of them: the publisher's lesson-plan outcomes,
           the 27 vocabulary terms and the book's own "Key points". It is a LEXICAL measure (shared word stems),
           so it under-counts paraphrase and cannot judge process skills such as "measure and record". Be honest
           about what it is: the outcomes and vocabulary were parsed earlier in the same session, so they are
           held out only in the sense that they were not consulted while the concepts were written.
reconcile  Read-only. Needs the writes to have happened. Prints PASS/FAIL per check and exits 1 on any FAIL.
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

DATA = BACKEND / "data" / "cambridge_g4_water"
STORE = BACKEND / "data" / "supplied_llm"
REVIEW = Path(r"C:\Users\MILAN\Downloads\g4_water_mineru_review")
TENANT, UNIT_ID = 341, 374
EXTRACTION_BY_CHAPTER = {1: 858, 2: 859, 3: 860, 4: 861}


# ---------------------------------------------------------------------------------------------------------------
# loading what was authored
# ---------------------------------------------------------------------------------------------------------------

def load_unit() -> dict[int, dict]:
    """chapter -> {md, topics:[{name, concepts:[{name, description, source_evidence}]}]} from the reply files."""
    unit: dict[int, dict] = {}
    for chapter in (1, 2, 3, 4):
        md = (REVIEW / f"g4water_ch0{chapter}" / "chapter.md").read_text(encoding="utf-8")
        topics_reply = concepts_reply = None
        for path in sorted((STORE / f"g4water_ch0{chapter}" / "responses").glob("*.txt")):
            data = json.loads(path.read_text(encoding="utf-8"))
            if not data.get("topics"):                    # the unit reply (mapped_unit_id ...) carries no topics
                continue
            if "concepts" in data["topics"][0]:
                concepts_reply = data
            else:
                topics_reply = data
        if not topics_reply or not concepts_reply:
            raise SystemExit(f"chapter {chapter}: expected one topics reply and one concepts reply in {STORE}")
        names = [t["topic_name"] for t in topics_reply["topics"]]
        by_topic = {t["topic_name"]: t["concepts"] for t in concepts_reply["topics"]}
        unit[chapter] = {"md": md, "topic_names": names,
                         "topics": [{"name": n, "concepts": by_topic[n]} for n in names]}
    return unit


# ---------------------------------------------------------------------------------------------------------------
# controls
# ---------------------------------------------------------------------------------------------------------------

def cmd_controls(_args) -> int:
    import os
    os.environ.setdefault("MARIADB_HOST", "127.0.0.1")          # nothing below may reach a real database
    os.environ.setdefault("MARIADB_PORT", "1")
    from app.services import chapter_text as ct
    from app.services import confidence as cs

    unit = load_unit()
    profile = cs.profile_for(curriculum_usable=False)

    def score(chapter: int, topic_index: int, name: str, quote: str, siblings: list[str]):
        md, names = unit[chapter]["md"], unit[chapter]["topic_names"]
        span = ct.partition_by_topics(md, names)[topic_index]
        return cs.score_concept({"name": name, "source_evidence": quote}, profile=profile, md_content=md, span=span,
                                slice_stems=ct.stems(md[span[0]:span[1]]), siblings=siblings, curriculum_available=False)

    rows: dict[str, list[float]] = {k: [] for k in (
        "authored", "quote from another chapter", "quote from another topic", "duplicated name", "empty quote",
        "one-word quote", "heading as the quote", "real quote, wrong concept")}
    for chapter, info in unit.items():
        every_name = [c["name"] for t in info["topics"] for c in t["concepts"]]
        others = {c: [x["concepts"][0]["source_evidence"] for x in unit[c]["topics"]] for c in unit if c != chapter}
        foreign = [q for quotes in others.values() for q in quotes]
        for ti, topic in enumerate(info["topics"]):
            for ci, concept in enumerate(topic["concepts"]):
                name, quote = concept["name"], concept["source_evidence"]
                siblings = [n for n in every_name if n != name]
                rows["authored"].append(score(chapter, ti, name, quote, siblings).value)
                rows["quote from another chapter"].append(score(chapter, ti, name, foreign[(ti + ci) % len(foreign)], siblings).value)
                other_topic = info["topics"][(ti + 1) % len(info["topics"])]["concepts"][0]["source_evidence"]
                rows["quote from another topic"].append(score(chapter, ti, name, other_topic, siblings).value)
                rows["duplicated name"].append(score(chapter, ti, siblings[0], quote, [n for n in every_name if n != siblings[0]]
                                                     + [name]).value)
                rows["empty quote"].append(score(chapter, ti, name, "", siblings).value)
                rows["one-word quote"].append(score(chapter, ti, name, "water", siblings).value)
                rows["heading as the quote"].append(score(chapter, ti, name, topic_heading(info, ti), siblings).value)
                mate = topic["concepts"][(ci + 1) % len(topic["concepts"])]["source_evidence"]
                rows["real quote, wrong concept"].append(
                    score(chapter, ti, name, mate if len(topic["concepts"]) > 1 else quote, siblings).value)

    print(f"{'control':<30} {'n':>3} {'mean':>6} {'min':>6} {'max':>6}   share still auto_accepted (>= {cs.ACCEPT})")
    verdict = {}
    for label, values in rows.items():
        accepted = sum(1 for v in values if v >= cs.ACCEPT) / len(values)
        verdict[label] = accepted
        print(f"{label:<30} {len(values):>3} {statistics.mean(values):6.3f} {min(values):6.3f} {max(values):6.3f}   {accepted:6.0%}")
    print()
    caught = [k for k in ("quote from another chapter", "quote from another topic", "empty quote") if verdict[k] < 0.2]
    blind = [k for k in ("one-word quote", "heading as the quote", "real quote, wrong concept") if verdict[k] >= 0.8]
    missed = [k for k in ("quote from another chapter", "quote from another topic", "empty quote", "duplicated name")
              if verdict[k] >= 0.2 and k not in caught]
    print("the score CATCHES  :", caught or "-")
    print("only PARTLY (loses points but stays accepted):", [k for k in missed] or "-")
    print("the score is BLIND to:", blind or "-", " <- a high score does not rule these out")
    return 0


def topic_heading(info: dict, index: int) -> str:
    """The topic's own heading words, as they stand in the chapter text (a quote the scorer accepts trivially)."""
    return info["topic_names"][index]


# ---------------------------------------------------------------------------------------------------------------
# coverage
# ---------------------------------------------------------------------------------------------------------------

_STOP = set("a an the and or of to in on at for with by from as is are was were be been it its this that these those which "
            "how what when where why who not no into than then so such can may will would should could do does did have has had "
            "their there they them students student able lesson end learn understand different".split())
_SUFFIXES = ("ations", "ation", "ities", "ity", "ments", "ment", "ings", "ing", "ies", "ied", "ed", "es", "s")


def light_stem(word: str) -> str:
    for suffix in _SUFFIXES:
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            word = word[: -len(suffix)]
            break
    return word[:-1] if word.endswith("e") and len(word) > 4 else word


def stems(text: str) -> set[str]:
    return {light_stem(w) for w in re.findall(r"[a-z]+", text.lower()) if w not in _STOP and len(w) > 2}


def best_overlap(item: set[str], concepts: list[dict]) -> tuple[float, str]:
    best, name = 0.0, ""
    for c in concepts:
        pool = stems(c["name"] + " " + c["description"])
        ratio = len(item & pool) / len(item) if item else 0.0
        if ratio > best:
            best, name = ratio, c["name"]
    return best, name


def key_points(md: str) -> list[str]:
    points = []
    for match in re.finditer(r"Key points\s+(.*?)(?=\s(?:Activity\b|Experiment\b|[A-C]\d\.|Direct questions|C\d\.|##)|$)", md, re.S):
        for sentence in re.split(r"(?<=[.!?])\s+", " ".join(match.group(1).split())):
            if len(sentence.split()) >= 5:
                points.append(sentence)
    return points


def cmd_coverage(_args) -> int:
    unit = load_unit()
    concepts_by_chapter = {ch: [c for t in info["topics"] for c in t["concepts"]] for ch, info in unit.items()}

    vocab = json.loads((DATA / "vocabulary.json").read_text(encoding="utf-8"))
    cards = [(int(c["chapter"]), c["term"]) for c in vocab["cards"]] + [(3, "rainwater harvesting")]
    in_name = in_text = 0
    elsewhere, missing = [], []
    for chapter, term in cards:
        t = stems(term)
        mine = concepts_by_chapter[chapter]
        if any(t <= stems(c["name"]) for c in mine):
            in_name += 1
        elif any(t <= stems(c["name"] + " " + c["description"]) for c in mine):
            in_text += 1
        else:
            home = next((ch for ch, cs_ in concepts_by_chapter.items()
                         if any(t <= stems(c["name"] + " " + c["description"]) for c in cs_)), None)
            (elsewhere if home else missing).append((chapter, term, home))
    print(f"vocabulary terms ({len(cards)}): in a concept NAME {in_name} | in a concept description {in_text} | "
          f"only in ANOTHER chapter's concepts {len(elsewhere)} | in no concept {len(missing)}")
    for chapter, term, home in elsewhere:
        print(f"    card is in ch{chapter} but the term appears only in ch{home}'s concepts: {term!r}")
    for chapter, term, _ in missing:
        print(f"    not found in any concept: ch{chapter} {term!r}")

    plans = json.loads((DATA / "lesson_plans.json").read_text(encoding="utf-8"))["plans"]
    seen, outcomes = set(), []
    for plan in plans:
        for text in plan["learning_outcomes"]:
            key = (plan["chapter"], " ".join(text.lower().split()))
            if key not in seen:                                   # B4 repeats B3's four outcomes
                seen.add(key)
                outcomes.append((int(plan["chapter"]), plan["code"], text))
    bands = {"covered (>= 0.5 of its words in one concept)": 0, "partly (0.25-0.5)": 0, "not covered (< 0.25)": 0}
    not_covered = []
    for chapter, code, text in outcomes:
        ratio, name = best_overlap(stems(text), concepts_by_chapter[chapter])
        if ratio >= 0.5:
            bands["covered (>= 0.5 of its words in one concept)"] += 1
        elif ratio >= 0.25:
            bands["partly (0.25-0.5)"] += 1
        else:
            bands["not covered (< 0.25)"] += 1
            not_covered.append((chapter, code, text, ratio))
    print(f"\nlesson-plan learning outcomes ({len(outcomes)} distinct; B4's four repeat B3's and are counted once):")
    for label, n in bands.items():
        print(f"    {label:<48} {n:>3}  ({n / len(outcomes):.0%})")
    print("    outcomes NOT covered inside their own chapter (many are process skills - measure, record, observe - "
          "or belong to an idea the unit teaches in another chapter):")
    tagged = [(ch, c) for ch, cs_ in concepts_by_chapter.items() for c in cs_]
    for chapter, code, text, ratio in not_covered:
        elsewhere_best, where = 0.0, ""
        target = stems(text)
        for ch, c in tagged:
            r = len(target & stems(c["name"] + " " + c["description"])) / len(target) if target else 0.0
            if r > elsewhere_best:
                elsewhere_best, where = r, f"ch{ch} '{c['name']}'"
        print(f"      ch{chapter} {code}: {text[:92]}  [{ratio:.2f}]  best in the unit: {where} [{elsewhere_best:.2f}]")

    covered = partly = 0
    total = 0
    print("\nthe book's own Key points:")
    for chapter, info in unit.items():
        for sentence in key_points(info["md"]):
            ratio, name = best_overlap(stems(sentence), concepts_by_chapter[chapter])
            total += 1
            covered += ratio >= 0.5
            partly += 0.25 <= ratio < 0.5
            if ratio < 0.5:
                print(f"    ch{chapter} [{ratio:.2f}] {sentence[:110]}")
    print(f"    Key-point sentences: {total} | covered {covered} | partly {partly} | not covered {total - covered - partly}")
    print("\nNote: lexical overlap only. 'Covered' means the words are there, not that the idea is taught well; "
          "'not covered' needs a human look before it is called a gap.")
    return 0


# ---------------------------------------------------------------------------------------------------------------
# reconcile (read-only, after the writes)
# ---------------------------------------------------------------------------------------------------------------

def _connect():
    import pymysql

    from app.utils.config import settings
    conn = pymysql.connect(host=settings.mariadb_host, port=int(settings.mariadb_port), user=settings.mariadb_user,
                           password=settings.mariadb_password, database=settings.mariadb_db, charset="utf8mb4",
                           connect_timeout=20, read_timeout=120, autocommit=True)
    with conn.cursor() as cur:
        cur.execute("SET SESSION TRANSACTION READ ONLY")
    return conn


def cmd_reconcile(args) -> int:
    unit = load_unit()
    from app.services import chapter_text as ct

    conn = _connect()
    cur = conn.cursor()
    results: list[tuple[bool, str]] = []

    def check(ok: bool, label: str) -> None:
        results.append((bool(ok), label))
        print(f"  {'PASS' if ok else 'FAIL'}  {label}")

    def scalar(sql: str, params: tuple = ()):
        cur.execute(sql, params)
        row = cur.fetchone()
        return row[0] if row else None

    print("== hierarchy")
    for chapter, extraction_id in EXTRACTION_BY_CHAPTER.items():
        cur.execute("SELECT id, unit_id, sub_institute_id FROM chapter_master WHERE extraction_id=%s", (extraction_id,))
        rows = cur.fetchall()
        check(len(rows) == 1 and rows[0][1] == UNIT_ID and rows[0][2] == TENANT, f"ch{chapter}: one chapter row, unit_id {UNIT_ID}, tenant {TENANT}")
        cur.execute("SELECT name, sub_institute_id, chapter_id FROM topic_master WHERE extraction_id=%s AND COALESCE(topic_show_hide,1)=1 "
                    "ORDER BY topic_sort_order, id", (extraction_id,))
        topics = cur.fetchall()
        want = [t["name"] for t in unit[chapter]["topics"]]
        check([t[0] for t in topics] == want, f"ch{chapter}: {len(want)} live topics, names equal the book's headings, in order")
        check(all(t[1] == TENANT and t[2] == rows[0][0] for t in topics), f"ch{chapter}: every topic is tenant {TENANT} and hangs off this chapter")
        cur.execute("SELECT c.name, t.name, c.sub_institute_id, c.chapter_id, c.standard_id, c.subject_id FROM lms_concept c "
                    "LEFT JOIN topic_master t ON t.id = c.topic_id WHERE c.extraction_id=%s", (extraction_id,))
        concepts = cur.fetchall()
        want_pairs = sorted((t["name"], c["name"]) for t in unit[chapter]["topics"] for c in t["concepts"])
        check(sorted((r[1], r[0]) for r in concepts) == want_pairs, f"ch{chapter}: {len(want_pairs)} concepts, each under its intended topic")
        check(all(r[2] == TENANT and r[3] == rows[0][0] and r[4] and r[5] for r in concepts),
              f"ch{chapter}: every concept has tenant {TENANT}, this chapter, and non-NULL standard/subject")

    print("\n== nothing else moved (counts vs the baseline taken before the writes)")
    baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8")) if args.baseline else None
    expected = {"topic_master": 16, "lms_concept": 51}
    if baseline:
        for table, delta in expected.items():
            now = scalar(f"SELECT COUNT(*) FROM {table}")
            was = int(baseline["tables"][table]["all"]["n"])
            check(now - was == delta, f"{table}: {was} -> {now} (expected +{delta})")
    else:
        print("  (no --baseline given; skipped)")

    print("\n== resources")
    cur.execute("SELECT id FROM chapter_master WHERE extraction_id IN (858,859,860,861)")
    chapters = [r[0] for r in cur.fetchall()]
    marks = ",".join(["%s"] * len(chapters))
    n = lambda sql: scalar(sql, tuple(chapters))  # noqa: E731
    check(n(f"SELECT COUNT(*) FROM content_master WHERE sub_institute_id=341 AND chapter_id IN ({marks}) AND source='HES publisher material'") == 17,
          "17 content_master rows (4 videos, 4 posters, 7 task-card/OBS PDFs, 2 whole-unit PDFs)")
    check(n(f"SELECT COUNT(*) FROM content_master WHERE chapter_id IN ({marks}) AND (topic_id IS NOT NULL AND topic_id<>0)") == 0,
          "no content row is topic-tagged (readers would hide it)")
    check(n(f"SELECT COUNT(*) FROM lms_flashcard WHERE sub_institute_id=341 AND chapter_id IN ({marks}) AND status='1'") == 27, "27 flashcards, status '1'")
    check(n(f"SELECT COUNT(*) FROM lms_lesson_plan WHERE sub_institute_id=341 AND chapter_id IN ({marks})") == 4, "4 lesson-plan headers (one per chapter)")
    check(n(f"SELECT COUNT(*) FROM lms_lessonplan_dayswise d JOIN lms_lesson_plan p ON p.id=d.lpid WHERE p.sub_institute_id=341 AND p.chapter_id IN ({marks})") == 11,
          "11 lesson-plan day rows")
    check(n(f"SELECT COUNT(*) FROM pal_concept_video WHERE sub_institute_id=341 AND chapter_id IN ({marks}) AND quality_status='draft'") == 7,
          "7 pal_concept_video drafts (third-party videos linked, not re-hosted)")
    check(n(f"SELECT COUNT(*) FROM chapter_master WHERE id IN ({marks}) AND availability=1 AND show_hide=1") == 4, "the 4 chapters are visible (availability 1, show_hide 1)")
    failed =[label for ok, label in results if not ok]
    print(f"\n{len(results) - len(failed)} of {len(results)} checks passed" + ("" if not failed else f"; {len(failed)} FAILED"))
    return 1 if failed else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("controls")
    sub.add_parser("coverage")
    r = sub.add_parser("reconcile")
    r.add_argument("--baseline", help="state341.py --json output taken BEFORE the writes")
    args = ap.parse_args()
    return {"controls": cmd_controls, "coverage": cmd_coverage, "reconcile": cmd_reconcile}[args.cmd](args)


if __name__ == "__main__":
    raise SystemExit(main())
