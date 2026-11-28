"""Stamp each Water extraction row with WHO wrote the model replies behind its topics, concepts and intelligence.

    python -m scripts.record_provenance                       # dry run: shows the record, writes nothing
    python -m scripts.record_provenance --apply               # writes it (original extraction_metadata saved first)
    python -m scripts.record_provenance --rollback data/cambridge_g4_water/rollback/provenance_<stamp>.json

Why: the pipeline normally runs on a provider model, and the rows it writes look the same whoever authored the reply.
Here the replies were written in-session by an assistant and served from files (app/semantic_intelligence/supplied_store),
so the database should say so. The record goes under one key, `supplied_llm`, in document_extractions.extraction_metadata
(a JSON object the extraction already carries); nothing else in the row is touched. For every stage it lists the prompt
key (a SHA-256 of the exact question) and the SHA-256 of the exact reply that answered it, so anyone can re-check.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

STORE = BACKEND / "data" / "supplied_llm"
ROLLBACK_DIR = BACKEND / "data" / "cambridge_g4_water" / "rollback"
EXTRACTION = {1: 858, 2: 859, 3: 860, 4: 861}
AUTHOR = "Claude (claude-sonnet-5-5), writing in-session from the textbook; no provider model was called"
CALLERS = {"unit": "map_unit", "topics": "_extract_topics", "concepts": "_extract_concepts", "enrichment": "process_concepts_by_id"}


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def stage_records(chapter: int) -> dict:
    """The reply that answered each chapter-pipeline question the LIVE run asked (the newest answered one per call site)."""
    folder = STORE / f"g4water_ch0{chapter}"
    out: dict = {}
    for stage, caller in CALLERS.items():
        best = None
        for pending in (folder / "pending").glob("*.json"):
            record = json.loads(pending.read_text(encoding="utf-8"))
            if not record["caller"].endswith("." + caller):
                continue
            reply = folder / "responses" / f"{pending.stem}.txt"
            if reply.exists() and (best is None or reply.stat().st_mtime > best[0]):
                best = (reply.stat().st_mtime, pending.stem, reply)
        if best:
            _stamp, key, reply = best
            adopted = folder / "responses" / f"{key}.adopted_from"
            entry = {"prompt_key": key, "reply_sha256": sha(reply)}
            if adopted.exists():
                entry["adopted_from_prompt_key"] = adopted.read_text(encoding="utf-8").strip()
            out[stage] = entry
    return out


def semantic_record(chapter: int) -> dict | None:
    manifest = STORE / f"g4water_sem_ch0{chapter}" / "final_keys.json"
    if not manifest.exists():
        return None
    calls = json.loads(manifest.read_text(encoding="utf-8"))["calls"]
    return {"calls": len(calls), "agents": {"1": "cognitive", "2": "pedagogy", "3": "assessment", "4": "rubrics"},
            "replies": [{"agent": c["agent"], "topic": c["topic"], "prompt_key": c["key"], "reply_sha256": c["reply_sha256"]} for c in calls],
            "kernel_sha256": sha(BACKEND / "data" / "cambridge_g4_water" / "semantic_kernels" / f"ch0{chapter}.json")
            if (BACKEND / "data" / "cambridge_g4_water" / "semantic_kernels" / f"ch0{chapter}.json").exists() else None}


def build(chapter: int) -> dict:
    record = {"author": AUTHOR, "provider_called": False, "recorded_on": time.strftime("%Y-%m-%d"),
              "run": f"g4water_ch0{chapter}", "driver": "scripts/run_supplied_chapter.py (stages) and scripts/run_supplied_semantic.py (swarm)",
              "how_checked": "every concept quote verified verbatim in its topic's text; the repo's own audit passes; the swarm's "
                             "own validators and quote checks ran on the swarm replies",
              "stages": stage_records(chapter)}
    semantic = semantic_record(chapter)
    if semantic:
        record["semantic_swarm"] = semantic
    return record


def connect():
    import pymysql

    from app.utils.config import settings
    return pymysql.connect(host=settings.mariadb_host, port=int(settings.mariadb_port), user=settings.mariadb_user,
                           password=settings.mariadb_password, database=settings.mariadb_db, charset="utf8mb4",
                           autocommit=False, connect_timeout=20, read_timeout=120)


def run(apply: bool) -> int:
    conn = connect()
    cur = conn.cursor()
    plans = []
    for chapter, extraction_id in EXTRACTION.items():
        cur.execute("SELECT extraction_metadata, sub_institute_id, board FROM document_extractions WHERE id = %s", (extraction_id,))
        row = cur.fetchone()
        if not row or (row[1], str(row[2]).upper()) != (341, "CAMBRIDGE"):
            print(f"REFUSED: extraction {extraction_id} is missing or not tenant 341 / CAMBRIDGE")
            return 1
        try:
            metadata = json.loads(row[0] or "{}")
        except ValueError:
            print(f"REFUSED: extraction {extraction_id} has extraction_metadata that is not JSON; not touching it")
            return 1
        before = row[0]
        metadata["supplied_llm"] = build(chapter)
        after = json.dumps(metadata, ensure_ascii=False)
        stages = list(metadata["supplied_llm"]["stages"])
        swarm = (metadata["supplied_llm"].get("semantic_swarm") or {}).get("calls")
        print(f"extraction {extraction_id}: stages {stages} | swarm calls {swarm} | {len(before or '')} -> {len(after)} chars")
        plans.append((extraction_id, before, after))
    if not apply:
        print("\nDRY RUN - nothing written. Add --apply to write these records (originals are saved first).")
        return 0
    rollback = ROLLBACK_DIR / f"provenance_{time.strftime('%Y%m%d_%H%M%S')}.json"
    rollback.parent.mkdir(parents=True, exist_ok=True)
    rollback.write_text(json.dumps({"rows": [{"id": i, "extraction_metadata": b, "written_sha256": hashlib.sha256(a.encode()).hexdigest()}
                                             for i, b, a in plans]}, ensure_ascii=False), encoding="utf-8")
    for extraction_id, _before, after in plans:
        cur.execute("UPDATE document_extractions SET extraction_metadata = %s WHERE id = %s AND sub_institute_id = 341 "
                    "AND UPPER(board) = 'CAMBRIDGE'", (after, extraction_id))
    conn.commit()
    for extraction_id, _before, after in plans:
        cur.execute("SELECT extraction_metadata FROM document_extractions WHERE id = %s", (extraction_id,))
        print(f"  verify {extraction_id}: {'OK' if cur.fetchone()[0] == after else 'MISMATCH'}")
    print(f"\nWROTE {len(plans)} rows. Rollback file: {rollback}")
    return 0


def rollback(path: Path) -> int:
    data = json.loads(path.read_text(encoding="utf-8"))
    conn = connect()
    cur = conn.cursor()
    for row in data["rows"]:
        cur.execute("SELECT extraction_metadata FROM document_extractions WHERE id = %s", (row["id"],))
        current = cur.fetchone()
        if not current or hashlib.sha256((current[0] or "").encode()).hexdigest() != row["written_sha256"]:
            print(f"REFUSED: extraction {row['id']} changed since the record was written")
            return 1
    for row in data["rows"]:
        cur.execute("UPDATE document_extractions SET extraction_metadata = %s WHERE id = %s", (row["extraction_metadata"], row["id"]))
    conn.commit()
    print(f"restored {len(data['rows'])} rows")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--rollback", type=Path)
    a = ap.parse_args()
    return rollback(a.rollback) if a.rollback else run(a.apply)


if __name__ == "__main__":
    raise SystemExit(main())
