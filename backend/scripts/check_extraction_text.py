"""Measure an extraction's text against the PDF's own text layer, order-independently.

    python -m scripts.check_extraction_text --pdf chapter.pdf --md chapter.md [--show 40] [--json out.json]

Why this exists. MinerU OCRs a rendered page image, so every word it returns is a
reading of pixels. A born-digital PDF also carries the words themselves (the text
layer), which turns "is the OCR right?" from an opinion into a count: which words
did MinerU lose, which did it invent, and which are one edit away from a word the
book actually prints ("ls" for "is", "rn" for "m"). This reports that.

Two things about the method, both learned the hard way on this repo's books:

  * It is ORDER-INSENSITIVE. A 5-gram comparison against another PDF reader scored
    0.81-0.91 on a book whose text was complete, because the other readers scramble
    multi-column pages. The multiset of words is exact and does not care where a
    reader put a column.
  * It uses TWO independent readers (pdfminer.six and pypdf - not PyMuPDF), and a
    word counts against MinerU only when BOTH readers agree on the reference. One
    reader's quirk must not be passed off as an OCR error.

Running heads and page numbers are removed from the reference (a line repeated on
three or more pages, a bare number): MinerU files them as discarded furniture and the
chapter pipeline does not want them either.

It cannot see text that has no text layer at all (letters drawn as vector outlines):
that exists on the page but in neither reader, so it needs a look at the rendered
page. The flashcards in this unit have three such lines.
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
import sys
import unicodedata
from collections import Counter
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

_IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")


def words(text: str) -> list[str]:
    text = unicodedata.normalize("NFKC", text).lower().replace("’", "").replace("'", "")
    return re.findall(r"[a-z0-9]+", text)


def _strip_furniture(pages: list[str]) -> list[str]:
    """Drop bare page numbers and running heads.

    A running head is a line that is among the first or last two lines of three or
    more pages. Position matters: "Key points" repeats on many pages too, but in the
    middle of them, and it is body text.
    """
    def edges(page: str) -> list[str]:
        lines = [" ".join(l.split()) for l in page.splitlines() if l.strip()]
        return lines[:2] + lines[-2:]

    seen: Counter = Counter()
    for page in pages:
        for line in {e.lower() for e in edges(page)}:
            seen[line] += 1
    limit = 3 if len(pages) >= 4 else 99
    kept = []
    for page in pages:
        at_edge = {e.lower() for e in edges(page)}
        lines = []
        for raw in page.splitlines():
            line = " ".join(raw.split())
            low = line.lower()
            if not line or re.fullmatch(r"\d{1,3}", line) or (low in at_edge and seen[low] >= limit):
                continue
            lines.append(line)
        kept.append("\n".join(lines))
    return kept


_PAGE_MARKER = re.compile(r"^#+\s*Page\s+\d+\s*$", re.MULTILINE | re.IGNORECASE)


def _markdown_words(md: str) -> list[str]:
    """Words of the extraction, minus what MinerU adds that is not the book's text.

    `## Page N` markers are the queue's own; every figure carries the alt text
    "Figure", which is a label, not a word the book printed.
    """
    md = _PAGE_MARKER.sub("", md)
    md = _IMAGE.sub(lambda m: "" if m.group(1).strip().lower() in ("", "figure", "image") else m.group(1), md)
    return words(md)


def read_pdfminer(pdf: Path) -> list[str]:
    from pdfminer.high_level import extract_text
    from pdfminer.pdfpage import PDFPage

    with pdf.open("rb") as fh:
        count = sum(1 for _ in PDFPage.get_pages(fh))
    return [extract_text(str(pdf), page_numbers=[i]) for i in range(count)]


def read_pypdf(pdf: Path) -> list[str]:
    from pypdf import PdfReader

    return [(page.extract_text() or "") for page in PdfReader(str(pdf)).pages]


def compare(reference: Counter, mine: Counter) -> dict:
    common = sum((reference & mine).values())
    return {
        "reference_words": sum(reference.values()),
        "markdown_words": sum(mine.values()),
        "recall": round(common / max(1, sum(reference.values())), 4),
        "precision": round(common / max(1, sum(mine.values())), 4),
        "missing": (reference - mine),
        "extra": (mine - reference),
    }


def ocr_confusions(missing: Counter, extra: Counter, limit: int) -> list[tuple[str, str, int]]:
    """Extra words that look like a missing word read badly: (markdown word, book word, count)."""
    pairs = []
    for wrong, n in extra.items():
        candidates = [m for m in missing if abs(len(m) - len(wrong)) <= 2]
        best = difflib.get_close_matches(wrong, candidates, n=1, cutoff=0.7)
        if best:
            pairs.append((wrong, best[0], min(n, missing[best[0]])))
    return sorted(pairs, key=lambda p: -p[2])[:limit]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pdf", required=True, type=Path)
    ap.add_argument("--md", required=True, type=Path)
    ap.add_argument("--show", type=int, default=25, help="how many words to list per category")
    ap.add_argument("--json", type=Path, help="write the full result")
    a = ap.parse_args()

    md = a.md.read_text(encoding="utf-8")
    mine = Counter(_markdown_words(md))
    readers = {"pdfminer": read_pdfminer(a.pdf), "pypdf": read_pypdf(a.pdf)}
    refs = {name: Counter(words("\n".join(_strip_furniture(pages)))) for name, pages in readers.items()}

    results = {name: compare(ref, mine) for name, ref in refs.items()}
    # A word counts against the extraction only if BOTH readers carry it and it is short in the markdown.
    both_missing = {w: min(results["pdfminer"]["missing"][w], results["pypdf"]["missing"][w])
                    for w in results["pdfminer"]["missing"] if w in results["pypdf"]["missing"]}
    both_extra = {w: min(results["pdfminer"]["extra"][w], results["pypdf"]["extra"][w])
                  for w in results["pdfminer"]["extra"] if w in results["pypdf"]["extra"]}
    missing_c, extra_c = Counter(both_missing), Counter(both_extra)

    print(f"markdown: {sum(mine.values()):,} words | {a.md}")
    for name, r in results.items():
        print(f"  vs {name:<9} reference {r['reference_words']:>6,} words | recall {r['recall']:.4f} | precision {r['precision']:.4f}")
    print(f"\nconfirmed by BOTH readers: {sum(missing_c.values())} word(s) the PDF has and the markdown lacks, "
          f"{sum(extra_c.values())} word(s) the markdown has and the PDF does not")
    print("\nlost words (PDF has, markdown lacks):", ", ".join(f"{w}x{n}" for w, n in missing_c.most_common(a.show)) or "none")
    print("invented words (markdown has, PDF does not):", ", ".join(f"{w}x{n}" for w, n in extra_c.most_common(a.show)) or "none")
    confusions = ocr_confusions(missing_c, extra_c, a.show)
    print("\nlikely OCR confusions (markdown word <- word the book prints):")
    for wrong, right, n in confusions:
        print(f"  {wrong!r:<18} <- {right!r:<18} x{n}")
    if not confusions:
        print("  none")
    verdict = "CLEAN" if sum(missing_c.values()) + sum(extra_c.values()) <= 0.005 * max(1, sum(mine.values())) else "REVIEW"
    print(f"\nverdict: {verdict} (clean = under 0.5% of words in dispute)")

    if a.json:
        a.json.write_text(json.dumps({
            "markdown_words": sum(mine.values()),
            "readers": {n: {k: v for k, v in r.items() if k not in ("missing", "extra")} for n, r in results.items()},
            "lost_both_readers": dict(missing_c), "invented_both_readers": dict(extra_c),
            "ocr_confusions": [{"markdown": w, "book": r, "count": n} for w, r, n in confusions],
            "verdict": verdict}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
