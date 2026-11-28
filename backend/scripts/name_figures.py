"""Give every extracted figure a name a person can understand, and say what it shows.

    python -m scripts.name_figures export   --review-dir <dir> --prefix g4water --out figures_to_name.json
    python -m scripts.name_figures validate --figures figures_to_name.json --names figure_names.json

MinerU names a figure by a hash and writes the alt text "Figure". Nothing downstream can
tell a map of the world's fresh water from a food web. This is the second half of fixing
that: `export` lists every figure with the context a reader needs (the chapter, the page,
the image file to LOOK at, the text printed in it), the names are written by someone who
has looked at each image, and `validate` refuses a name set that breaks the rules.

Names live in a sidecar keyed by the figure's SHA-256, not in the manifest file name: the
repo's figure matching and the CDN key both depend on the content-addressed file name, so
renaming files would silently drop figures. Keying by content also survives a re-extraction
that gives the same image a different file name. Merging names into the stored manifests is a
separate, gated step (not here: this module never touches a database).

Rules a name must meet (checked, not hoped for):
  * kebab-case ASCII, 3 to 8 words, at most 60 characters;
  * says WHAT it shows, not where it sits: no "image", "figure", "photo", "picture";
  * unique across the whole unit;
  * starts with the unit and chapter (g4-water-ch<N>-), so a name is meaningful alone;
and an alt text of one sentence (15-200 characters) that describes the picture for someone
who cannot see it.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

GENERIC = {"image", "images", "figure", "figures", "photo", "photos", "picture", "pictures", "img",
           "untitled", "diagram1", "pic"}
NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+){2,7}$")


def export(review_dir: Path, prefix: str) -> list[dict]:
    figures: list[dict] = []
    for folder in sorted(review_dir.glob(f"{prefix}_ch[0-9][0-9]")):
        number = int(re.search(r"_ch(\d+)", folder.name).group(1))
        manifest = json.loads((folder / "asset_manifest.json").read_text(encoding="utf-8"))
        # The files live under backend/output/<slug>/ - the review folder holds copies of the text only.
        summary = json.loads((folder / "summary.json").read_text(encoding="utf-8")) if (folder / "summary.json").exists() else {}
        for item in manifest:
            figures.append({
                "chapter": number,
                "slug": folder.name,
                "sha256": item.get("sha256"),
                "file_name": item.get("file_name"),
                "relative_path": item.get("relative_path"),
                "page_in_chapter_pdf": item.get("page_number"),
                "width": item.get("width"),
                "height": item.get("height"),
                "caption": item.get("caption"),
                "ocr_text": item.get("ocr_text"),
                "extraction_sha256": summary.get("sha256"),
            })
    return figures


def validate(figures: list[dict], names: dict) -> list[str]:
    problems: list[str] = []
    wanted = {f["sha256"]: f for f in figures if f.get("sha256")}
    for sha in wanted:
        if sha not in names:
            problems.append(f"{sha[:12]} (ch{wanted[sha]['chapter']} {wanted[sha]['file_name'][:14]}): no name")
    for sha in names:
        if sha not in wanted:
            problems.append(f"{sha[:12]}: a name for a figure that is not in the export")
    seen = Counter(v.get("name") for v in names.values())
    for sha, entry in sorted(names.items()):
        name, alt = entry.get("name", ""), entry.get("alt_text", "")
        tag = f"{sha[:12]} {name!r}"
        if not NAME_RE.match(name or ""):
            problems.append(f"{tag}: must be 3-8 kebab-case words")
        if len(name or "") > 60:
            problems.append(f"{tag}: longer than 60 characters")
        if set((name or "").split("-")) & GENERIC:
            problems.append(f"{tag}: contains a generic word {sorted(set(name.split('-')) & GENERIC)}")
        if seen[name] > 1:
            problems.append(f"{tag}: not unique")
        fig = wanted.get(sha)
        if fig and not (name or "").startswith(f"g4-water-ch{fig['chapter']}-"):
            problems.append(f"{tag}: must start with g4-water-ch{fig['chapter']}-")
        if not (15 <= len(alt or "") <= 200) or not alt.rstrip().endswith("."):
            problems.append(f"{tag}: alt text must be one sentence of 15-200 characters ending in a full stop")
    return problems


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("export")
    e.add_argument("--review-dir", required=True, type=Path)
    e.add_argument("--prefix", required=True)
    e.add_argument("--out", required=True, type=Path)
    v = sub.add_parser("validate")
    v.add_argument("--figures", required=True, type=Path)
    v.add_argument("--names", required=True, type=Path)
    a = ap.parse_args()

    if a.cmd == "export":
        figures = export(a.review_dir, a.prefix)
        a.out.write_text(json.dumps(figures, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"{len(figures)} figure(s) -> {a.out}")
        for f in figures:
            print(f"  ch{f['chapter']} p{f['page_in_chapter_pdf']} {f['width']}x{f['height']} {f['sha256'][:12]} {f['relative_path']}")
        return 0

    figures = json.loads(a.figures.read_text(encoding="utf-8"))
    names = json.loads(a.names.read_text(encoding="utf-8"))
    problems = validate(figures, names)
    for p in problems:
        print("  -", p)
    print(f"{len(names)} name(s), {len(problems)} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
