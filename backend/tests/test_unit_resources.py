"""Gate check for the Grade 4 "Water" resource parsers (scripts/parse_unit_resources).

What is asserted is what the rest of the work leans on:

  * all 11 lesson plans parse, map 3/2/3/3 onto the four chapters, and every
    string taken from a plan occurs VERBATIM in its Word file (an independent
    read with python-docx, not the parser's own);
  * the vocabulary flashcards are all accounted for: 26 paired by the term's own
    text, the one card whose printed back repeats another card's definition is
    reported as a defect and not silently paired, and the three lines drawn as
    vector outlines carry the transcription that was checked against the page;
  * the catalogue lists every file, the 16 topics, and the 7 third-party videos
    matched to their Contents titles; the 24 videos the book lists but nobody
    supplied are recorded as missing.

It reads the source folder and writes nothing; it never touches a database. If
the folder is not on this machine the test says so and exits 0.
"""

from __future__ import annotations

import re
import sys
import unicodedata
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import parse_unit_resources as pur  # noqa: E402


def _check(failures: list[str], label: str, got, want) -> None:
    if got != want:
        failures.append(f"{label}: got {got!r}, want {want!r}")


def _norm(text) -> str:
    cleaned = unicodedata.normalize("NFKC", str(text)).replace(" ", " ")
    return re.sub(r"\s+", " ", cleaned).strip().lower()


def _docx_text(path: Path) -> str:
    import docx

    doc = docx.Document(str(path))
    parts = [p.text for p in doc.paragraphs]
    for table in doc.tables:
        for row in table.rows:
            parts.extend(cell.text for cell in row.cells)
    for section in doc.sections:                   # the page header carries "G4_Water_EO 40 mins ..."
        for part in (section.header, section.footer):
            parts.extend(p.text for p in part.paragraphs)
    return "\n".join(parts)


_SKIP_KEYS = {"source_file", "source_sha256", "anomalies", "hyperlinks", "textbook_box", "code",
              "priority", "priority_label", "chapter", "textbook_page", "structure_total_minutes",
              "title_line_raw"}


def _leaf_strings(obj, key=""):
    if key in _SKIP_KEYS:
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _leaf_strings(v, k)
    elif isinstance(obj, list):
        for v in obj:
            yield from _leaf_strings(v, key)
    elif isinstance(obj, str):
        yield obj


def test_lesson_plans(failures: list[str], src: Path) -> None:
    data = pur.parse_lesson_plans(src)
    plans = data["plans"]
    _check(failures, "plan codes", sorted(p["code"] for p in plans), sorted(pur.EXPECTED_PLAN_CODES))
    per_chapter: dict[int, int] = {}
    for p in plans:
        per_chapter[p["chapter"]] = per_chapter.get(p["chapter"], 0) + 1
        if not p["learning_objective"]:
            failures.append(f"{p['code']}: empty learning objective")
        if len(p["learning_outcomes"]) < 3:
            failures.append(f"{p['code']}: fewer than 3 learning outcomes")
        _check(failures, f"{p['code']} structure minutes", p["structure_total_minutes"], 40)
    _check(failures, "plans per chapter", dict(sorted(per_chapter.items())), {1: 3, 2: 2, 3: 3, 4: 3})

    # Independent read: nothing the parser reports may be absent from the Word file.
    folder = src / "Lesson plan"
    for p in plans:
        text = _norm(_docx_text(folder / Path(p["source_file"]).name))
        missing = [s[:70] for s in _leaf_strings(p) if len(_norm(s)) >= 4 and _norm(s) not in text]
        if missing:
            failures.append(f"{p['code']}: {len(missing)} parsed string(s) not verbatim in the docx, e.g. {missing[:2]}")

    joined = " ".join(data["anomalies"])
    if "B4 repeats B3" not in joined:
        failures.append("the B4-copies-B3 defect was not reported")
    if "no hyperlinks" not in joined.lower():
        failures.append("the absence of hyperlinks was not reported")


def test_vocabulary(failures: list[str], src: Path) -> None:
    data = pur.parse_vocabulary(src)
    _check(failures, "term cards", data["terms_found"], 27)
    _check(failures, "definition cards", data["definition_cards_found"], 27)
    _check(failures, "paired cards", data["count"], 26)
    _check(failures, "unpaired terms", [u["term"] for u in data["unpaired_terms"]], ["rainwater harvesting"])
    _check(failures, "unpaired definitions", [(u["chapter"], u["n"]) for u in data["unpaired_definitions"]], [(3, 3)])
    failures.extend(pur.check_vocabulary(data))

    by_term = {c["term"]: c for c in data["cards"]}
    tension = by_term.get("surface tension")
    if not tension or (tension["chapter"], tension["n"]) != (2, 3):
        failures.append("'surface tension' was not resolved to its own card (C2 #3)")

    # Three definition lines are outlines with no text layer; each was transcribed
    # from the rendered card and checked by eye against the page.
    for term, tail in (("sublimation", "without becoming liquid first. This"),
                       ("buoyant", "Buoyant means able to float or"),
                       ("adaptation", "fish or webbed feet in ducks.")):
        card = by_term.get(term)
        if not card or tail not in card["definition"]:
            failures.append(f"'{term}': the outlined line {tail!r} is missing from the definition")
        elif card.get("text_layer_complete"):
            failures.append(f"'{term}': should be flagged as having an incomplete text layer")


def test_resources(failures: list[str], src: Path) -> None:
    plans = pur.parse_lesson_plans(src)
    data = pur.parse_resources(src, plans=plans, hash_files=False)
    kinds: dict[str, int] = {}
    for f in data["files"]:
        kinds[f["kind"]] = kinds.get(f["kind"], 0) + 1
    _check(failures, "files", len(data["files"]), 32)
    _check(failures, "videos", kinds.get("video"), 11)
    _check(failures, "posters", kinds.get("poster"), 4)
    _check(failures, "lesson plan files", kinds.get("lesson_plan"), 11)
    _check(failures, "contents topics", len(data["contents_map"]), 16)
    third_party = [f for f in data["files"] if f["source"] == "third_party_youtube"]
    _check(failures, "third-party videos", len(third_party), 7)
    _check(failures, "third-party videos matched", len(data["video_to_contents"]), 7)
    if any(m["confidence"] == "low" for m in data["video_to_contents"]):
        failures.append("a third-party video was matched to a Contents title with low confidence")
    missing = " ".join(data["missing"])
    if "24 of the 31 videos" not in missing:
        failures.append("the 24 unsupplied videos were not recorded as missing")
    if "C1" not in missing:
        failures.append("the missing C1 lesson plan was not recorded")
    failures.extend(f for f in pur.check_resources(data) if "sha256" not in f)


def main() -> int:
    src = pur.DEFAULT_SRC
    if not src.is_dir():
        print(f"SKIP: source folder not on this machine ({src})")
        return 0
    failures: list[str] = []
    for test in (test_lesson_plans, test_vocabulary, test_resources):
        before = len(failures)
        test(failures, src)
        print(f"{'ok  ' if len(failures) == before else 'FAIL'} {test.__name__}")
    for line in failures:
        print("  -", line)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
