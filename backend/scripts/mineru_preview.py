"""Run the project's MinerU service on chapter PDFs WITHOUT touching the database.

    # 1. cut a book into chapter PDFs (pypdf; 1-based inclusive page ranges)
    python -m scripts.mineru_preview split --book "<book.pdf>" --out-dir <dir> --prefix g4water \\
        --ranges 1=8-14,2=15-22,3=23-30,4=31-38

    # 2. extract each chapter with MinerU, one process at a time
    python -m scripts.mineru_preview run --dir <dir> --prefix g4water --review-dir <dir2> \\
        --asset-base http://127.0.0.1:8001/api/assets [--lang auto] [--chapter 1] [--force]

Why this exists. run_extraction_queue creates its database stub BEFORE MinerU
starts, so there is no way to look at what MinerU produced before a row exists in a
shared ERP database. This calls the same `extract_pdf` the queue calls, with the same
settings, writes into the same output directory the asset route serves from
(backend/output/<slug>/), and stores the finished response in the same by-hash cache
(output/cache/<sha256>.json).

Two consequences are the point:

  * Nothing is written to a database. The markdown can be read, checked and argued
    about first.
  * The later queue run is a CACHE HIT: `_run_extraction_job` finds the response by
    the PDF's hash and persists exactly what was reviewed - no second 30 s/page run,
    and the image URLs stay the ones reviewed. A fresh run bakes a random job id
    into every image URL, which changes every prompt the LLM stage hashes.

`--lang` defaults to auto: the live .env carries MINERU_LANG=devanagari for the Hindi
and Sanskrit books, which is the wrong recogniser for an English textbook.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def parse_ranges(spec: str) -> dict[int, tuple[int, int]]:
    """"1=8-14,2=15-22" -> {1: (8, 14), 2: (15, 22)} (1-based, inclusive)."""
    out: dict[int, tuple[int, int]] = {}
    for part in spec.split(","):
        m = re.fullmatch(r"\s*(\d+)\s*=\s*(\d+)\s*-\s*(\d+)\s*", part)
        if not m or int(m.group(2)) > int(m.group(3)):
            raise SystemExit(f"bad range {part!r}; expected N=first-last, e.g. 1=8-14")
        out[int(m.group(1))] = (int(m.group(2)), int(m.group(3)))
    return out


def split_book(book: Path, ranges: dict[int, tuple[int, int]], out_dir: Path, prefix: str) -> list[Path]:
    """One PDF per chapter, cut with pypdf. Names follow the *ch<NN>_*.pdf convention."""
    from pypdf import PdfReader, PdfWriter

    reader = PdfReader(str(book))
    total = len(reader.pages)
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for number, (first, last) in sorted(ranges.items()):
        if not 1 <= first <= last <= total:
            raise SystemExit(f"chapter {number}: pages {first}-{last} outside the book's {total} pages")
        writer = PdfWriter()
        for index in range(first - 1, last):
            writer.add_page(reader.pages[index])
        path = out_dir / f"{prefix}_ch{number:02d}.pdf"
        with path.open("wb") as handle:
            writer.write(handle)
        written.append(path)
        print(f"chapter {number}: book pages {first}-{last} ({last - first + 1} pp) -> {path}")
    return written


def run_one(pdf: Path, slug: str, asset_base: str, lang: str, force: bool, review_dir: Path | None,
            no_formula: bool = False) -> dict:
    from app.extraction.cache import file_sha256, get_cached_response, set_cached_response
    from app.models.schemas import ExtractionResponse
    from app.services.mineru_service import extract_pdf
    from app.utils.config import settings

    digest = file_sha256(pdf)
    cached = get_cached_response(settings.output_dir, digest)
    started = time.perf_counter()
    if cached and not force:
        response, how = cached, "cache hit"
    else:
        out_dir = Path(settings.output_dir).resolve() / slug
        if out_dir.exists():
            if not force:
                raise SystemExit(f"{out_dir} already exists but nothing is cached for this PDF; use --force to redo it")
            shutil.rmtree(out_dir)                     # this slug's own folder only
        result = extract_pdf(
            pdf, out_dir, settings.mineru_backend,
            method=settings.mineru_method, lang=lang,
            server_url=settings.mineru_server_url,
            formula=settings.mineru_formula and not no_formula, table=settings.mineru_table,
            image_analysis=settings.mineru_image_analysis,
            asset_base_url=f"{asset_base.rstrip('/')}/{slug}",
            cpu_threads=settings.mineru_cpu_threads,
            timeout_seconds=settings.mineru_timeout_seconds,
            quality_mode=settings.mineru_quality_mode,
            ocr_fallback=settings.mineru_ocr_fallback,
        )
        elapsed = time.perf_counter() - started
        response = ExtractionResponse(
            status="success",
            processing_mode=result.processing_mode,
            markdown_content=result.markdown,
            json_content=result.json_content,
            metadata={**result.metadata, "processing_time": f"{elapsed:.2f}s", "job_id": slug,
                      "cached": False, "source_sha256": digest},
            page_count=result.page_count,
            images_extracted=result.images_extracted,
        )
        set_cached_response(settings.output_dir, digest, response)
        how = "extracted"

    summary = {
        "slug": slug, "pdf": str(pdf), "sha256": digest, "how": how,
        "seconds": round(time.perf_counter() - started, 1),
        "pages": response.page_count, "images": response.images_extracted,
        "markdown_chars": len(response.markdown_content or ""),
        "selected_pass": (response.metadata or {}).get("selected_pass"),
        "pass_scores": [(p.get("method"), p.get("quality_score")) for p in
                        (response.metadata or {}).get("extraction_passes", [])],
    }
    if review_dir is not None:
        folder = review_dir / slug
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "chapter.md").write_text(response.markdown_content or "", encoding="utf-8")
        manifest = (response.json_content or {}).get("asset_manifest", []) if isinstance(response.json_content, dict) else []
        dump = lambda o: json.dumps(o, indent=2, ensure_ascii=False, sort_keys=True, default=str) + "\n"  # noqa: E731
        (folder / "asset_manifest.json").write_text(dump(manifest), encoding="utf-8")
        (folder / "summary.json").write_text(dump({**summary, "metadata": response.metadata}), encoding="utf-8")
    return summary


def apply_outline(pdf: Path, number: int, review_dir: Path | None) -> dict:
    """Add the book's own `## N.M Title` headings to a CACHED extraction, with provenance.

    The cached response is what the queue run will persist, so this is the one place the
    text is changed after MinerU. Only structure changes (see normalize_chapter_outline,
    which proves no word is added or removed). The original cache entry is kept once, as
    <cache>/original/<sha256>.json, and the change is recorded in the response metadata
    (stored as extraction_metadata) so a reader can tell which text MinerU wrote.
    """
    from app.extraction.cache import file_sha256, get_cached_response, set_cached_response
    from app.utils.config import settings
    from scripts.normalize_chapter_outline import normalise_outline

    digest = file_sha256(pdf)
    response = get_cached_response(settings.output_dir, digest)
    if response is None:
        raise SystemExit(f"{pdf.name}: nothing cached for this PDF - run `run` first")
    raw = response.markdown_content or ""
    fixed, report = normalise_outline(raw, number)
    if report["problems"]:
        raise SystemExit(f"{pdf.name}: {report['problems']}")

    cache_dir = Path(settings.output_dir).resolve() / "cache"
    backup = cache_dir / "original" / f"{digest}.json"
    if not backup.exists():
        backup.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(cache_dir / f"{digest}.json", backup)

    changed = fixed != raw
    if changed:
        response.markdown_content = fixed
        if isinstance(response.json_content, dict) and response.json_content.get("structured_markdown") == raw:
            response.json_content["structured_markdown"] = fixed     # the identical second copy
        response.metadata = {**(response.metadata or {}), "outline_normalised": {
            "tool": "scripts/normalize_chapter_outline.py",
            "source": "the numbered 'What will we learn?' list on the chapter opener",
            "topics": [{k: t[k] for k in ("number", "heading", "similarity", "was_heading", "removed_badge_digit")}
                       for t in report["topics"]],
            "words_added_by_numbering": report["words_added"],
            "raw_mineru_markdown_chars": len(raw),
            "note": "only headings were added and a stray badge digit removed; no other word changed",
        }}
        set_cached_response(settings.output_dir, digest, response)

    if review_dir is not None:
        folder = review_dir / f"{pdf.stem}"
        folder.mkdir(parents=True, exist_ok=True)
        raw_copy = folder / "chapter.raw_mineru.md"
        if not raw_copy.exists():
            raw_copy.write_text(raw, encoding="utf-8")
        (folder / "chapter.md").write_text(fixed, encoding="utf-8")
    return {"pdf": pdf.name, "sha256": digest, "changed": changed, "raw_chars": len(raw), "chars": len(fixed),
            "topics": [(t["number"], t["heading"], t["similarity"]) for t in report["topics"]]}


def write_sheet(out: Path, pdfs: dict[int, Path], titles: dict[int, str], *, board: str, standard: int,
                subject: str, syear: int, tenant: int) -> None:
    """A queue workbook for run_extraction_queue, written offline (the stock builder reads the database)."""
    from openpyxl import Workbook

    from scripts import queue_sheet as qs

    book = Workbook()
    sheet = book.active
    sheet.title = qs.QUEUE_SHEET_NAME
    sheet.append(qs.COLUMNS)
    for number in sorted(pdfs):
        row = dict.fromkeys(qs.COLUMNS, None)
        row.update(enabled="yes", board=board, standard=standard, subject_name=subject, chapter_number=number,
                   document_title=titles[number], document_type="Chapter", syear=syear, sub_institute_id=tenant,
                   pdf_url=str(pdfs[number]), status="pending")
        sheet.append([row[c] for c in qs.COLUMNS])
    out.parent.mkdir(parents=True, exist_ok=True)
    book.save(out)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    sp2 = sub.add_parser("sheet", help="write a queue workbook for the chapter PDFs (offline)")
    sp2.add_argument("--dir", required=True, type=Path)
    sp2.add_argument("--prefix", required=True)
    sp2.add_argument("--out", required=True, type=Path)
    sp2.add_argument("--titles-from", required=True, type=Path,
                     help="resources.json (parse_unit_resources): contents_map carries each chapter's title")
    sp2.add_argument("--board", required=True)
    sp2.add_argument("--standard", required=True, type=int)
    sp2.add_argument("--subject", required=True)
    sp2.add_argument("--syear", required=True, type=int)
    sp2.add_argument("--tenant", required=True, type=int)

    op = sub.add_parser("apply-outline", help="add the book's own N.M topic headings to the cached extractions")
    op.add_argument("--dir", required=True, type=Path)
    op.add_argument("--prefix", required=True)
    op.add_argument("--review-dir", type=Path)

    sp = sub.add_parser("split", help="cut a book into chapter PDFs with pypdf")
    sp.add_argument("--book", required=True, type=Path)
    sp.add_argument("--out-dir", required=True, type=Path)
    sp.add_argument("--prefix", required=True)
    sp.add_argument("--ranges", required=True, help="N=first-last,... (1-based, inclusive)")

    rp = sub.add_parser("run", help="extract chapter PDFs with MinerU (no database)")
    rp.add_argument("--dir", required=True, type=Path, help="folder holding <prefix>_chNN.pdf")
    rp.add_argument("--prefix", required=True)
    rp.add_argument("--asset-base", required=True, help="e.g. http://127.0.0.1:8001/api/assets")
    rp.add_argument("--review-dir", type=Path, help="also write chapter.md / manifest / summary here")
    rp.add_argument("--lang", default="auto")
    rp.add_argument("--chapter", type=int, action="append")
    rp.add_argument("--force", action="store_true", help="re-run even if cached; clears this slug's output folder")
    rp.add_argument("--no-formula", action="store_true",
                    help="skip formula detection/recognition (the queue runner's own switch for books with no "
                         "maths). Left on, MinerU turns '97%%' into '$9 7 \\%%$'; off, it is also faster")

    a = ap.parse_args()
    if a.cmd == "split":
        split_book(a.book, parse_ranges(a.ranges), a.out_dir, a.prefix)
        return 0
    if a.cmd == "sheet":
        resources = json.loads(a.titles_from.read_text(encoding="utf-8"))
        titles = {int(r["chapter"]): r["chapter_title"] for r in resources["contents_map"]}
        pdfs = {int(re.search(r"_ch(\d+)", p.name).group(1)): p.resolve()
                for p in sorted(a.dir.glob(f"{a.prefix}_ch[0-9][0-9]*.pdf"))}
        missing = sorted(set(pdfs) - set(titles))
        if missing:
            raise SystemExit(f"no title for chapter(s) {missing} in {a.titles_from}")
        write_sheet(a.out, pdfs, titles, board=a.board, standard=a.standard, subject=a.subject,
                    syear=a.syear, tenant=a.tenant)
        for n in sorted(pdfs):
            print(f"  ch{n}: {titles[n]}  <- {pdfs[n].name}")
        print("wrote", a.out)
        return 0
    if a.cmd == "apply-outline":
        for pdf in sorted(a.dir.glob(f"{a.prefix}_ch[0-9][0-9]*.pdf")):
            number = int(re.search(r"_ch(\d+)", pdf.name).group(1))
            r = apply_outline(pdf, number, a.review_dir)
            print(f"ch{number}: {'normalised' if r['changed'] else 'already normalised'} | "
                  f"{r['raw_chars']:,} -> {r['chars']:,} chars | sha {r['sha256'][:10]}")
            for t in r["topics"]:
                print(f"     ## {t[0]} {t[1]}  (similarity {t[2]})")
        return 0

    pdfs = sorted(a.dir.glob(f"{a.prefix}_ch[0-9][0-9]*.pdf"))
    if a.chapter:
        pdfs = [p for p in pdfs if int(re.search(r"_ch(\d+)", p.name).group(1)) in set(a.chapter)]
    if not pdfs:
        print("no chapter PDFs found")
        return 1
    status = 0
    for pdf in pdfs:
        number = int(re.search(r"_ch(\d+)", pdf.name).group(1))
        slug = f"{a.prefix}_ch{number:02d}"
        print(f"== {slug}: {pdf.name}", flush=True)
        try:
            s = run_one(pdf, slug, a.asset_base, a.lang, a.force, a.review_dir, a.no_formula)
        except SystemExit:
            raise
        except Exception as exc:                      # one chapter's failure must not stop the others
            print(f"   FAILED: {type(exc).__name__}: {str(exc)[:300]}", flush=True)
            status = 1
            continue
        print(f"   {s['how']} in {s['seconds']}s | {s['pages']} pages | {s['images']} images | "
              f"{s['markdown_chars']:,} md chars | pass {s['selected_pass']} {s['pass_scores']}", flush=True)
    return status


if __name__ == "__main__":
    raise SystemExit(main())
