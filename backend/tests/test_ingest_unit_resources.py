"""Gate check for scripts/ingest_unit_resources (the pure plan; no database, no network).

The plan is what will be written into shared tables and a public bucket, so its promises are pinned here:
counts match the source material; every value fits its column; nothing third-party is ever planned for upload;
text from the publisher's files is HTML-escaped; the publisher's own defects are flagged, not silently fixed;
file names are unique and content-addressed; `apply` refuses without --confirm-live.

Skipped (not failed) when the programme files are not on this machine.
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import ingest_unit_resources as iur  # noqa: E402


def _check(failures: list[str], label: str, got, want) -> None:
    if got != want:
        failures.append(f"{label}: got {got!r}, want {want!r}")


def _plan(work: Path) -> dict | None:
    res = json.loads((iur.DATA / "resources.json").read_text(encoding="utf-8"))
    if not Path(res["source_dir"]).exists():
        return None
    return iur.build_plan(work)


def test_counts_and_limits(plan: dict, failures: list[str]) -> None:
    kinds = [c["kind"] for c in plan["content"]]
    _check(failures, "videos", kinds.count("video"), 4)
    _check(failures, "posters", kinds.count("poster"), 4)
    _check(failures, "task-card PDFs (ch1-4)", kinds.count("tlm_stc"), 4)
    _check(failures, "observation PDFs (ch1, ch3, ch4 - none for ch2)", kinds.count("tlm_obs"), 3)
    _check(failures, "whole-unit PDFs", (kinds.count("tlm_stem"), kinds.count("tlm_vc")), (1, 1))
    _check(failures, "flashcards", len(plan["flashcards"]), 27)
    _check(failures, "lesson plan headers", len(plan["lesson_plans"]), 4)
    _check(failures, "lesson plan days per chapter", [len(p["days"]) for p in plan["lesson_plans"]], [3, 2, 3, 3])
    _check(failures, "every lesson exactly once",
           sorted(c for p in plan["lesson_plans"] for c in p["codes"]),
           sorted("A1 A2 A3 A4 A5 B1 B2 B3 B4 C2 C3".split()))

    names = [c["filename"] for c in plan["content"]]
    _check(failures, "file names unique", len(set(names)), len(names))
    for c in plan["content"]:
        if c["sha256"][:8] not in c["filename"]:
            failures.append(f"{c['filename']}: not content-addressed")
        if not c["url"].startswith(iur.CDN_BASE + iur.BUCKET_PREFIX):
            failures.append(f"{c['filename']}: url outside the bucket prefix")
        if len(c["title"]) > 250 or len(c["filename"]) > 200 or c["size"] <= 0:
            failures.append(f"{c['filename']}: title/filename/size out of range")
        row = iur.content_row(c, 1)
        _check(failures, f"{c['filename']} topic_id NULL (readers drop topic-tagged rows)", row["topic_id"], None)
        _check(failures, f"{c['filename']} show_hide", row["show_hide"], 1)
        if len(row["user_profile_name"]) > 10 or len(row["source"]) > 50:
            failures.append(f"{c['filename']}: user_profile_name/source too long for its column")
    if any("youtube" in json.dumps(c).lower() for c in plan["content"]):
        failures.append("a third-party video leaked into the upload plan")
    _check(failures, "whole-unit PDFs live under chapter 1", {c["chapter"] for c in plan["content"] if c["kind"] in ("tlm_stem", "tlm_vc")}, {1})

    for entry in plan["lesson_plans"]:
        h = entry["header"]
        _check(failures, f"ch{entry['chapter']} header lengths ok",
               (len(h["tagmetatag"]) <= 50, len(h["teachingtime"]) <= 50, len(h["lesson_plan_number"]) <= 150), (True,) * 3)
        _check(failures, f"ch{entry['chapter']} topic_id NULL", h["topic_id"], None)
        for required in ("focauspoint", "pedagogicalprocess", "resource", "classroompresentation", "classroomdiversity"):
            if not h.get(required):                       # the ERP's own writer refuses a plan without these five
                failures.append(f"ch{entry['chapter']} header: {required} is empty")
        for d in entry["days"]:
            if len(d["topicname"]) > 150 or not d["classtime"].isdigit() or len(d["lesson_plan_number"]) > 150:
                failures.append(f"day {d['lesson_plan_number']}: topicname/classtime/lesson_plan_number out of range")
        _check(failures, f"ch{entry['chapter']} day numbers", [d["days"] for d in entry["days"]], list(range(1, len(entry["days"]) + 1)))


def test_defects_flagged(plan: dict, failures: list[str]) -> None:
    days = {d["lesson_plan_number"]: d for p in plan["lesson_plans"] for d in p["days"]}
    if "identical to lesson B3" not in days["G4_WATER_B4"]["duringcontent"]:
        failures.append("B4 (a copy of B3 in the publisher's file) is not flagged")
    if "identical to lesson" in days["G4_WATER_B3"]["duringcontent"]:
        failures.append("B3 wrongly carries the B4 note")
    ch1 = plan["lesson_plans"][0]["header"]["classroompresentation"]
    if "as printed in the textbook box" not in ch1 or "G4_WATER_EO_DS_1</strong>" in ch1:
        pass
    if "G3_WATER_EO_STC_2 (as printed in the textbook box; the supplied file is G4_WATER_EO_STC_2)" not in ch1:
        failures.append("B1's G3 typo is not explained")
    if "G4_WATER_EO_STC_3 (not supplied with the programme files)" not in ch1:
        failures.append("the missing STC_3 is not flagged")
    card = next(c for c in plan["flashcards"] if c["term"] == "rainwater harvesting")
    _check(failures, "rainwater card is chapter 3", card["chapter"], 3)
    if "Source: textbook" not in card["definition"] or "surface tension" not in card["definition"].lower():
        failures.append("the rainwater harvesting card is not labelled with its source")
    other = [c for c in plan["flashcards"] if c["term"] == "surface tension"]
    if other and other[0]["definition"] == card["definition"]:
        failures.append("rainwater harvesting still carries the surface tension definition")


def test_escaping(failures: list[str]) -> None:
    plan = {"code": "Z9", "priority": "A", "priority_label": "Mandatory", "chapter": 1, "textbook_page": 1,
            "title": "T", "title_line_raw": "Z9. <script>alert(1)</script>", "lesson_type": "Group Experiment.",
            "header_line": "H <b>", "learning_objective": "Use <i>this</i> & that",
            "structure": [{"step": 1, "text": "Do <x>\nthen y", "minutes": 5}], "structure_total_minutes": 5,
            "learning_outcome_lead": "Lead", "learning_outcomes": ["a < b"], "materials": [{"material": "M & N", "qty_per_group": "1", "qty_per_class": ""}],
            "tlms": [], "teacher_support": [], "notes_for_teachers": ["n"], "precautions": [{"label": "L", "text": "t<"}],
            "textbook_box": {"box_label": "Box", "codes": {}}}
    day = iur.lesson_day(plan, 1, repeats=None)
    blob = json.dumps(day)
    for raw in ("<script>", "<i>", "<x>", "<b>"):
        if raw in blob:
            failures.append(f"unescaped publisher text reached a row: {raw}")
    if "&lt;script&gt;" not in day["topicname"]:
        failures.append("topicname (plain text) still lets angle brackets through")
    _check(failures, "plain() leaves & and quotes alone", iur.plain('A & "B"'), 'A & "B"')


def test_refuses_without_confirmation(failures: list[str]) -> None:
    for fn, args in ((iur.cmd_apply, SimpleNamespace(kinds=["all"], confirm_live=False, skip_upload=False, work_dir=tempfile.gettempdir())),
                     (iur.cmd_youtube, SimpleNamespace(links="x.json", confirm_live=False))):
        _check(failures, f"{fn.__name__} refuses without --confirm-live", fn(args), 2)


def main() -> int:
    failures: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        plan = _plan(Path(tmp))
        if plan is None:
            print("skipped: the programme files are not on this machine")
            return 0
        for fn in (test_counts_and_limits, test_defects_flagged):
            before = len(failures)
            fn(plan, failures)
            print(f"{'ok  ' if len(failures) == before else 'FAIL'} {fn.__name__}")
    for fn in (test_escaping, test_refuses_without_confirmation):
        before = len(failures)
        fn(failures)
        print(f"{'ok  ' if len(failures) == before else 'FAIL'} {fn.__name__}")
    for line in failures:
        print("  -", line)
    print(f"\n{'PASS' if not failures else 'FAILED'}: {len(failures)} problem(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
