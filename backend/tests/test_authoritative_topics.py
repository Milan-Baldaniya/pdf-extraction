"""Gate check: the book's own numbered sections are never merged, and the audit agrees.

Found on the Grade 4 "Water" book (Cambridge, tenant 341), chapter 4. It numbers four
sections:

    4.1 What are aquatic ecosystems?
    4.2 Life in aquatic ecosystems: Who lives there?

Every content word of the first heading ("aquatic", "ecosystem") is inside the second, so
chapter_text.is_duplicate_name judged 4.2 a repeat of 4.1 and topic_service._dedupe_topics
deleted it -- although the topic prompt itself says "Do not merge two numbered sections into
one". The audit then flagged the pair as a duplicate-topic ERROR, which fails the chapter.

The fix is narrow and these checks pin both halves of it:

  * with an AUTHORITATIVE outline, a topic named exactly like a book section is exempt from
    the containment test (only a verbatim repeat is dropped), and an extra topic the model
    invented that merely resembles a section is still dropped;
  * with no authoritative outline nothing changes: the old containment rule still applies;
  * the audit treats two different book sections as distinct, and still flags a real repeat.

No database is touched: the connection settings point at a closed local port before anything
from `app` is imported, and the audit's loader is replaced with an in-memory one.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ["MARIADB_HOST"] = "127.0.0.1"
os.environ["MARIADB_PORT"] = "1"

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services import chapter_text as ct  # noqa: E402
from app.services import topic_service, validation_service  # noqa: E402

TITLES = [
    "What are aquatic ecosystems?",
    "Life in aquatic ecosystems: Who lives there?",
    "Adaptations: How aquatic life survives",
    "Why aquatic biodiversity matters",
]

BODY = ("Aquatic ecosystems are living systems where plants, animals and microorganisms interact "
        "with each other and their water environment. " * 6)


def chapter_md(numbered: bool = True) -> str:
    parts = ["## Page 1\n\n# CHAPTER 4 Life in water: Aquatic ecosystems and biodiversity\n"]
    for i, title in enumerate(TITLES, start=1):
        parts.append(f"## 4.{i} {title}\n\n {BODY}\n" if numbered else f"{title}\n\n {BODY}\n")
    return "\n".join(parts)


def topics_for(names: list[str]) -> list[dict]:
    return [{"topic_name": n, "description": "", "sequence_order": i, "estimated_minutes": 20,
             "source_evidence": ""} for i, n in enumerate(names, start=1)]


def _check(failures: list[str], label: str, got, want) -> None:
    if got != want:
        failures.append(f"{label}: got {got!r}, want {want!r}")


def test_outline_titles(failures: list[str]) -> None:
    outline, authoritative = ct.topic_outline(chapter_md())
    _check(failures, "outline is authoritative", authoritative, True)
    _check(failures, "outline_titles", ct.outline_titles(outline), TITLES)


def test_dedupe(failures: list[str]) -> None:
    # The regression: both sections survive when the outline is the book's own.
    topics = topics_for(TITLES)
    dropped = topic_service._dedupe_topics(topics, TITLES)
    _check(failures, "authoritative: dropped", dropped, 0)
    _check(failures, "authoritative: kept", [t["topic_name"] for t in topics], TITLES)

    # ...and it IS the exemption that does it: without it the old rule deletes 4.2.
    topics = topics_for(TITLES)
    dropped = topic_service._dedupe_topics(topics)
    _check(failures, "no outline: dropped (old rule unchanged)", dropped, 1)
    _check(failures, "no outline: 4.2 is the one lost",
           TITLES[1] in [t["topic_name"] for t in topics], False)

    # A verbatim repeat of a book section is still a repeat.
    topics = topics_for([TITLES[0], TITLES[1], TITLES[0]])
    dropped = topic_service._dedupe_topics(topics, TITLES)
    _check(failures, "verbatim repeat dropped", dropped, 1)
    _check(failures, "verbatim repeat kept order", [t["topic_name"] for t in topics], TITLES[:2])

    # A topic the model invented that is not a book section is judged as before.
    topics = topics_for(TITLES + ["Aquatic ecosystems explained"])
    dropped = topic_service._dedupe_topics(topics, TITLES)
    _check(failures, "invented near-repeat dropped", dropped, 1)
    _check(failures, "invented near-repeat kept the four sections",
           [t["topic_name"] for t in topics], TITLES)


def _audit(md: str, names: list[str]) -> dict:
    """validate_extraction on in-memory rows: the real audit code, no database."""
    topics = [{"id": 100 + i, "name": n, "description": "", "estimated_minutes": 20,
               "topic_sort_order": i, "topic_show_hide": 1} for i, n in enumerate(names, start=1)]
    concepts = [{"id": 200 + i, "topic_id": t["id"], "name": f"{t['name'].split(':')[0]} idea",
                 "description": "", "mastery_threshold": 80, "estimated_mastery_minutes": 20}
                for i, t in enumerate(topics, start=1)]
    loaded = {
        "row": {"id": 1, "document_tittle": "Chapter", "subject_name": "EVS", "standard": 4, "md_content": md},
        "chapter": {"id": 1, "chapter_name": "Life in water", "key_concepts": ""},
        "topics": topics, "concepts": concepts, "semantic": None,
    }
    original = validation_service._load
    validation_service._load = lambda _id: loaded
    try:
        return validation_service.validate_extraction(1)
    finally:
        validation_service._load = original


def _duplicate_topic_issues(report: dict) -> list[str]:
    return [i["message"] for i in report["issues"]
            if i["check"] == "relevance" and i["message"].startswith("Duplicate topic")]


def test_audit(failures: list[str]) -> None:
    report = _audit(chapter_md(numbered=True), TITLES)
    _check(failures, "audit: no duplicate-topic error for two book sections",
           _duplicate_topic_issues(report), [])

    # The same two names in a chapter whose sections are NOT numbered keep the old verdict.
    report = _audit(chapter_md(numbered=False), TITLES)
    _check(failures, "audit: unnumbered chapter still flags the pair",
           len(_duplicate_topic_issues(report)), 1)

    # A verbatim repeat is flagged even when the outline is the book's.
    report = _audit(chapter_md(numbered=True), TITLES + [TITLES[0]])
    _check(failures, "audit: verbatim repeat still flagged",
           len(_duplicate_topic_issues(report)) >= 1, True)


def test_real_chapter(failures: list[str]) -> None:
    """The reviewed MinerU chapter 4 of the real book, when it is on this machine."""
    path = Path(r"C:\Users\MILAN\Downloads\g4_water_mineru_review\g4water_ch04\chapter.md")
    if not path.exists():
        print("  (real chapter not present - skipped)")
        return
    md = path.read_text(encoding="utf-8")
    outline, authoritative = ct.topic_outline(md)
    _check(failures, "real ch4 outline authoritative", authoritative, True)
    _check(failures, "real ch4 titles", ct.outline_titles(outline), TITLES)
    topics = topics_for(TITLES)
    _check(failures, "real ch4: nothing dropped",
           topic_service._dedupe_topics(topics, ct.outline_titles(outline)), 0)


def main() -> int:
    failures: list[str] = []
    for fn in (test_outline_titles, test_dedupe, test_audit, test_real_chapter):
        before = len(failures)
        fn(failures)
        print(f"{'ok  ' if len(failures) == before else 'FAIL'} {fn.__name__}")
    for line in failures:
        print("  -", line)
    print(f"\n{'PASS' if not failures else 'FAILED'}: {len(failures)} problem(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
