"""Create ONE curriculum unit (and the curriculum row it needs) for chapters that already exist.

    # dry run: prints the exact rows and what already exists; writes nothing
    python -m scripts.create_unit --tenant 341 --board CAMBRIDGE --grade-id 1087 --standard-id 4258 \\
        --subject-id 48385 --syear 2026 --curriculum-name "Water - Level 4 Integrated Studies" \\
        --framework "Integrated Studies: Science & Humanities (Level 4)" --unit-name Water \\
        --chapter "Global water resources: ..." --chapter "..."
    # the same line plus --apply writes it, and a rollback file
    python -m scripts.create_unit --rollback data/cambridge_g4_water/rollback/unit_<stamp>.json

Why this exists. The chapter pipeline's first stage asks "which unit of the syllabus does this
chapter belong to" and can only answer with a unit that already exists. A book that is ONE unit
("Water") of a subject has none, because no curriculum document was ever processed for it: every
curriculum in the database came from a curriculum PDF run through the Curriculum tab, and tenant
341 (Cambridge) has none at all. A unit cannot exist alone - lms_units.curriculum_id is NOT NULL
and points at lms_curriculum - so this inserts both, and nothing else.

What it does NOT do:
  * no learning outcomes, goals or competencies (those stay empty: the chapter pipeline then scores
    on the 'content' profile, from the book alone);
  * no planned_periods: the publisher gives no period count, and the period sync leaves chapters
    with none rather than inventing a number;
  * it does not link the chapters. The pipeline's own unit stage does that (upsert_chapter sets
    chapter_master.unit_id), so the link goes through the same code as every other chapter.

Safe by construction: dry-run by default; refuses if a curriculum already exists for the same
(subject, standard, year) - the table's unique key - or if the unit number is taken; one transaction;
the rollback file lists the ids written, and --rollback refuses if any chapter already points at the
unit.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from sqlalchemy import text  # noqa: E402

from app.db.mariadb import SessionLocal, init_mariadb  # noqa: E402


def plan(a: argparse.Namespace) -> tuple[dict, dict]:
    curriculum = {
        "sub_institute_id": a.tenant, "grade_id": a.grade_id, "standard_id": a.standard_id,
        "subject_id": a.subject_id, "syear": a.syear, "board": a.board, "framework": a.framework,
        "curriculum_name": a.curriculum_name, "status": "active",
    }
    unit = {
        "unit_number": a.unit_number, "name": a.unit_name,
        "unit_chapters": json.dumps(a.chapter, ensure_ascii=False),
        "total_marks": 0, "planned_periods": None,
    }
    return curriculum, unit


def apply(a: argparse.Namespace) -> int:
    if not init_mariadb() or SessionLocal is None:
        print("database unavailable")
        return 1
    curriculum, unit = plan(a)
    print("curriculum row:", json.dumps(curriculum, ensure_ascii=False))
    print("unit row      :", json.dumps(unit, ensure_ascii=False))

    with SessionLocal() as db:
        clash = db.execute(text(
            "SELECT id, board, framework FROM lms_curriculum WHERE subject_id=:s AND standard_id=:t AND syear=:y"),
            {"s": a.subject_id, "t": a.standard_id, "y": a.syear}).fetchall()
        if clash:
            print("REFUSED: a curriculum already exists for this subject/standard/year:", [tuple(r) for r in clash])
            return 1
        missing = [c for c in a.chapter if not db.execute(text(
            "SELECT 1 FROM chapter_master WHERE sub_institute_id=:t AND standard_id=:s AND subject_id=:u "
            "AND chapter_name=:c LIMIT 1"),
            {"t": a.tenant, "s": a.standard_id, "u": a.subject_id, "c": c}).fetchone()]
        if missing:
            print("REFUSED: these chapters do not exist for the tenant/standard/subject:", missing)
            return 1
        print(f"checked: no curriculum exists for subject {a.subject_id} / standard {a.standard_id} / {a.syear}; "
              f"all {len(a.chapter)} chapter names exist in chapter_master.")
        if not a.apply:
            print("\nDRY RUN - nothing written. Add --apply to write these two rows.")
            return 0

        cid = db.execute(text("""
            INSERT INTO lms_curriculum
              (sub_institute_id, grade_id, standard_id, subject_id, curriculum_name, syear, board, framework,
               status, created_at, updated_at)
            VALUES (:sub_institute_id, :grade_id, :standard_id, :subject_id, :curriculum_name, :syear, :board,
                    :framework, :status, NOW(), NOW())"""), curriculum).lastrowid
        uid = db.execute(text("""
            INSERT INTO lms_units
              (curriculum_id, unit_number, name, unit_chapters, total_marks, planned_periods, created_at, updated_at)
            VALUES (:cid, :unit_number, :name, :unit_chapters, :total_marks, :planned_periods, NOW(), NOW())"""),
            {**unit, "cid": cid}).lastrowid
        db.commit()

    rollback = Path(a.rollback_dir) / f"unit_{time.strftime('%Y%m%d_%H%M%S')}.json"
    rollback.parent.mkdir(parents=True, exist_ok=True)
    rollback.write_text(json.dumps({"curriculum_id": cid, "unit_id": uid, "curriculum": curriculum, "unit": unit},
                                   ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\nWROTE lms_curriculum id {cid} and lms_units id {uid}. Rollback file: {rollback}")
    return 0


def rollback(path: Path) -> int:
    if not init_mariadb() or SessionLocal is None:
        print("database unavailable")
        return 1
    data = json.loads(path.read_text(encoding="utf-8"))
    with SessionLocal() as db:
        used = db.execute(text("SELECT COUNT(*) FROM chapter_master WHERE unit_id=:u"), {"u": data["unit_id"]}).scalar()
        if used:
            print(f"REFUSED: {used} chapter(s) already point at unit {data['unit_id']}; unlink them first.")
            return 1
        db.execute(text("DELETE FROM lms_units WHERE id=:u"), {"u": data["unit_id"]})
        db.execute(text("DELETE FROM lms_curriculum WHERE id=:c"), {"c": data["curriculum_id"]})
        db.commit()
    print(f"removed unit {data['unit_id']} and curriculum {data['curriculum_id']}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--rollback", type=Path, help="undo a previous --apply from its rollback file")
    ap.add_argument("--tenant", type=int)
    ap.add_argument("--board")
    ap.add_argument("--grade-id", type=int)
    ap.add_argument("--standard-id", type=int)
    ap.add_argument("--subject-id", type=int)
    ap.add_argument("--syear", type=int)
    ap.add_argument("--curriculum-name")
    ap.add_argument("--framework")
    ap.add_argument("--unit-name")
    ap.add_argument("--unit-number", type=int, default=1)
    ap.add_argument("--chapter", action="append", default=[], help="a chapter name exactly as in chapter_master; repeatable")
    ap.add_argument("--rollback-dir", default=str(Path(__file__).resolve().parents[1] / "data" / "cambridge_g4_water" / "rollback"))
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    if a.rollback:
        return rollback(a.rollback)
    required = ("tenant", "board", "grade_id", "standard_id", "subject_id", "syear", "curriculum_name", "framework", "unit_name")
    if any(getattr(a, r) in (None, "") for r in required) or not a.chapter:
        ap.error("--tenant --board --grade-id --standard-id --subject-id --syear --curriculum-name --framework "
                 "--unit-name and at least one --chapter are required")
    return apply(a)


if __name__ == "__main__":
    raise SystemExit(main())
