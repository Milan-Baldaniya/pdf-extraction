"""Merge figure names (data/cambridge_g4_water/figure_names.json) into stored extraction rows.

    # dry run: shows what would change, writes nothing
    python -m scripts.merge_figure_names --ids 858 859 860 861
    # the same plus --apply writes the rows and a rollback file holding the ORIGINAL strings
    python -m scripts.merge_figure_names --ids 858 859 860 861 --apply
    python -m scripts.merge_figure_names --rollback data/cambridge_g4_water/rollback/figure_names_<stamp>.json

What it changes: only the keys `name` and `alt_text` are ADDED to each figure entry, in the three places a
figure is listed -- the `asset_manifest` column, `json_content.asset_manifest` (what the extraction viewer
reads) and `json_content.educational_assets.figures`. Nothing is renamed or removed, no file is touched, and
the markdown is not rewritten (a SHA-256 of md_content is compared before and after to prove it).

Why a separate, last step: scripts that rebuild a manifest (rebuild_mineru_manifest.py,
register_read_chapter.py) rewrite it and drop keys they do not know, so names live in a sidecar keyed by the
figure's content hash and are merged once the extraction rows are final.

Safe by construction: dry-run by default; refuses rows outside tenant 341 / board CAMBRIDGE; refuses if any
figure has no name; refuses to overwrite a different existing name without --replace; one transaction;
--rollback restores the original strings and refuses if the rows changed since they were written.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

DEFAULT_NAMES = Path(__file__).resolve().parents[1] / "data" / "cambridge_g4_water" / "figure_names.json"
DEFAULT_ROLLBACK_DIR = Path(__file__).resolve().parents[1] / "data" / "cambridge_g4_water" / "rollback"
KEYS = ("name", "alt_text")


class MergeRefused(Exception):
    """A rule was broken; nothing has been (or will be) written for this row."""


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _add(item: dict, entry: dict, replace: bool, where: str) -> bool:
    """Add name/alt_text to one figure dict. True when the dict changed."""
    changed = False
    for key in KEYS:
        want = entry[key]
        have = item.get(key)
        if have is not None and have != want and not replace:
            raise MergeRefused(f"{where}: already has a different {key} ({have!r}); use --replace to overwrite")
        if have != want:
            item[key] = want
            changed = True
    return changed


def merge_names(asset_manifest: list, json_content: dict, names: dict, *, replace: bool = False) -> dict:
    """Pure core: returns the merged copies and counts. Raises MergeRefused on any broken rule.

    `asset_manifest` and `json_content['asset_manifest']` are matched by sha256; the loose
    `json_content['educational_assets']['figures']` entries carry only a URL, so they are matched by file name.
    """
    manifest = json.loads(json.dumps(asset_manifest))      # deep copies: the inputs are never mutated
    content = json.loads(json.dumps(json_content))
    by_file = {Path(e["file_name"]).name: e for e in names.values() if e.get("file_name")}
    counts = {"manifest": 0, "content_manifest": 0, "educational_figures": 0}

    def merge_list(items: Any, label: str, counter: str) -> None:
        for item in items or []:
            sha = item.get("sha256")
            entry = names.get(sha)
            if not entry:
                raise MergeRefused(f"{label}: figure {str(item.get('file_name'))[:24]} (sha256 {str(sha)[:12]}) has no name")
            _add(item, entry, replace, label)
            counts[counter] += 1

    merge_list(manifest, "asset_manifest", "manifest")
    merge_list(content.get("asset_manifest"), "json_content.asset_manifest", "content_manifest")

    figures = (content.get("educational_assets") or {}).get("figures") or []
    for fig in figures:
        file_name = Path(str(fig.get("img_path") or "")).name
        entry = by_file.get(file_name)
        if entry:
            _add(fig, entry, replace, "json_content.educational_assets.figures")
            counts["educational_figures"] += 1

    if counts["manifest"] != counts["content_manifest"]:
        raise MergeRefused(f"the two manifests disagree on the number of figures "
                           f"({counts['manifest']} vs {counts['content_manifest']})")
    return {"asset_manifest": manifest, "json_content": content, "counts": counts}


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def run(ids: list[int], names_path: Path, apply: bool, replace: bool, rollback_dir: Path) -> int:
    from sqlalchemy import text

    from app.db.mariadb import SessionLocal, init_mariadb

    names = json.loads(names_path.read_text(encoding="utf-8"))
    if not init_mariadb() or SessionLocal is None:
        print("database unavailable")
        return 1

    plans: list[dict] = []
    with SessionLocal() as db:
        for extraction_id in ids:
            row = db.execute(text(
                "SELECT id, sub_institute_id, board, subject_name, standard, asset_manifest, json_content, "
                "SHA2(md_content, 256) AS md_sha FROM document_extractions WHERE id = :i"), {"i": extraction_id}).mappings().fetchone()
            if not row:
                print(f"REFUSED: extraction {extraction_id} does not exist")
                return 1
            if (row["sub_institute_id"], str(row["board"]).upper()) != (341, "CAMBRIDGE"):
                print(f"REFUSED: extraction {extraction_id} is tenant {row['sub_institute_id']} / board {row['board']}, not 341 / CAMBRIDGE")
                return 1
            try:
                merged = merge_names(json.loads(row["asset_manifest"] or "[]"), json.loads(row["json_content"] or "{}"),
                                     names, replace=replace)
            except (MergeRefused, ValueError) as exc:
                print(f"REFUSED: extraction {extraction_id}: {exc}")
                return 1
            new_am, new_jc = _dump(merged["asset_manifest"]), _dump(merged["json_content"])
            plans.append({"id": extraction_id, "md_sha": row["md_sha"], "old_am": row["asset_manifest"], "old_jc": row["json_content"],
                          "new_am": new_am, "new_jc": new_jc, "counts": merged["counts"]})
            unchanged = new_am == row["asset_manifest"] and new_jc == row["json_content"]
            print(f"extraction {extraction_id}: {merged['counts']} -> asset_manifest {len(row['asset_manifest'] or '')}"
                  f"->{len(new_am)} chars, json_content {len(row['json_content'] or '')}->{len(new_jc)} chars"
                  f"{'  (already merged - no change)' if unchanged else ''}")

        if not apply:
            print("\nDRY RUN - nothing written. Add --apply to write these rows (a rollback file is written first).")
            return 0

        rollback = rollback_dir / f"figure_names_{time.strftime('%Y%m%d_%H%M%S')}.json"
        rollback.parent.mkdir(parents=True, exist_ok=True)
        rollback.write_text(json.dumps({"rows": [
            {"id": p["id"], "asset_manifest": p["old_am"], "json_content": p["old_jc"], "md_sha": p["md_sha"],
             "applied_asset_manifest_sha": _sha(p["new_am"]), "applied_json_content_sha": _sha(p["new_jc"])}
            for p in plans]}, ensure_ascii=False), encoding="utf-8")
        for p in plans:
            db.execute(text("UPDATE document_extractions SET asset_manifest = :am, json_content = :jc "
                            "WHERE id = :i AND sub_institute_id = 341 AND UPPER(board) = 'CAMBRIDGE'"),
                       {"am": p["new_am"], "jc": p["new_jc"], "i": p["id"]})
        db.commit()

        for p in plans:       # read back and prove it
            back = db.execute(text("SELECT asset_manifest, json_content, SHA2(md_content, 256) AS md_sha "
                                   "FROM document_extractions WHERE id = :i"), {"i": p["id"]}).mappings().fetchone()
            ok = back["asset_manifest"] == p["new_am"] and back["json_content"] == p["new_jc"] and back["md_sha"] == p["md_sha"]
            print(f"  verify {p['id']}: {'OK (manifests as intended, markdown unchanged)' if ok else 'MISMATCH'}")
            if not ok:
                return 1
    print(f"\nWROTE {len(plans)} rows. Rollback file: {rollback}")
    return 0


def rollback(path: Path) -> int:
    from sqlalchemy import text

    from app.db.mariadb import SessionLocal, init_mariadb

    if not init_mariadb() or SessionLocal is None:
        print("database unavailable")
        return 1
    data = json.loads(path.read_text(encoding="utf-8"))
    with SessionLocal() as db:
        for r in data["rows"]:
            row = db.execute(text("SELECT asset_manifest, json_content FROM document_extractions WHERE id = :i"),
                             {"i": r["id"]}).mappings().fetchone()
            if not row or _sha(row["asset_manifest"] or "") != r["applied_asset_manifest_sha"] \
                    or _sha(row["json_content"] or "") != r["applied_json_content_sha"]:
                print(f"REFUSED: extraction {r['id']} has changed since the names were merged; restore by hand if you really mean to")
                return 1
        for r in data["rows"]:
            db.execute(text("UPDATE document_extractions SET asset_manifest = :am, json_content = :jc WHERE id = :i"),
                       {"am": r["asset_manifest"], "jc": r["json_content"], "i": r["id"]})
        db.commit()
    print(f"restored {len(data['rows'])} rows to their state before the names were merged")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ids", type=int, nargs="+")
    ap.add_argument("--names", type=Path, default=DEFAULT_NAMES)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--replace", action="store_true", help="overwrite a different existing name/alt_text")
    ap.add_argument("--rollback", type=Path, help="undo a previous --apply from its rollback file")
    ap.add_argument("--rollback-dir", type=Path, default=DEFAULT_ROLLBACK_DIR)
    a = ap.parse_args()
    if a.rollback:
        return rollback(a.rollback)
    if not a.ids:
        ap.error("--ids is required")
    return run(a.ids, a.names, a.apply, a.replace, a.rollback_dir)


if __name__ == "__main__":
    raise SystemExit(main())
