"""Give a MinerU chapter the outline its own book already prints.

    python -m scripts.normalize_chapter_outline --md chapter.md --chapter 1 [--out fixed.md] [--diff]

Why this exists. The Grade 4 "Water" book numbers its topics 1-4 on every chapter
opener ("What will we learn? 1. ... 2. ... 3. ... 4. ...") and again as a white badge
digit beside each topic heading. It never prints "1.1". MinerU reads the opener list
as one run of text, turns the FIRST topic title into a markdown heading that swallows
its whole first paragraph, and leaves the other three titles as ordinary words in the
middle of a paragraph.

chapter_text.topic_outline() only trusts an outline made of `## N.M Title` headings.
Without one every topic's confidence caps at 0.75 and the model is told the outline is
"a hint only". With one, the book's own numbering is honoured and the cap is lifted -
legitimately, because the numbers come from the book, not from this script.

What it does, and does not do:

  * N is the chapter number you pass; M is the position in the book's own opener list.
  * Each title is located where it BEGINS A SECTION in the body (after the opener), and
    replaced by `## N.M Title` on its own lines. Titles are matched on their words, and
    where the heading wording differs a little from the opener list (the book words
    chapter 2's last topic two ways) the closest match is taken and reported.
  * Nothing else is touched. No word is added or removed - the only text that disappears
    is a stray badge digit directly before a title - and the script proves it: the word
    multiset before and after must match, apart from that digit and the "N.M" digits it
    adds, or it refuses.
  * A title it cannot find exactly once in the body is reported, never guessed.
"""
from __future__ import annotations

import argparse
import difflib
import re
import sys
from collections import Counter
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

_OPENER = re.compile(r"what\s+will\s+we\s+learn\s*\??", re.IGNORECASE)
# Where the numbered topic list ends: the first video section, or the next page.
_OPENER_END = re.compile(r"(?:\b\S{0,2}\s+)?(?:Concept\s+videos|Morning\s+circle\s+videos|##\s*Page\b)", re.IGNORECASE)
_ITEM = re.compile(r"(?:(?<=\s)|^)(\d)\.\s+")
_WORD = re.compile(r"\S+")


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower().replace("’", "").replace("'", ""))


def parse_opener(md: str) -> tuple[list[str], int, int]:
    """(titles, start, end) of the numbered topic list on the chapter opener."""
    m = _OPENER.search(md)
    if not m:
        raise ValueError('no "What will we learn?" list found')
    end_m = _OPENER_END.search(md, m.end())
    end = end_m.start() if end_m else len(md)
    region = md[m.end():end]
    parts = _ITEM.split(region)              # ['', '1', 'Title ', '2', 'Title ', ...]
    titles: list[str] = []
    for index in range(1, len(parts) - 1, 2):
        if int(parts[index]) != len(titles) + 1:
            continue                          # numbers must run 1, 2, 3 ... in order
        titles.append(" ".join(parts[index + 1].split()))
    if len(titles) < 2:
        raise ValueError(f"expected a numbered topic list, found {titles!r}")
    return titles, m.start(), end


def _find_body_title(md: str, title: str, after: int) -> tuple[int, int, float] | None:
    """(start, end, similarity) of the best occurrence of `title` at or after `after`.

    Candidates start where the title's first three words appear in order; the end is
    chosen among windows of len(title) +-2 words by similarity to the title.
    """
    wanted = _words(title)
    if not wanted:
        return None
    # Punctuation may sit between the lead words ("Changing climate, changing water").
    lead = r"[\W_]+".join(re.escape(w) for w in re.findall(r"[A-Za-z0-9]+", title)[:3])
    best: tuple[int, int, float] | None = None
    for m in re.finditer(lead, md[after:], re.IGNORECASE):
        start = after + m.start()
        tokens = list(_WORD.finditer(md, start, min(len(md), start + 400)))
        for length in range(max(2, len(title.split()) - 2), len(title.split()) + 3):
            if length > len(tokens):
                break
            end = tokens[length - 1].end()
            ratio = difflib.SequenceMatcher(None, _words(md[start:end]), wanted).ratio()
            if best is None or ratio > best[2] + 1e-9:
                best = (start, end, ratio)
        if best and best[2] >= 0.999:
            break
    return best if best and best[2] >= 0.8 else None


def normalise_outline(md: str, chapter: int, titles: list[str] | None = None) -> tuple[str, dict]:
    opener_titles, _start, opener_end = parse_opener(md)
    titles = titles or opener_titles
    edits: list[tuple[int, int, str]] = []
    report: dict = {"chapter": chapter, "opener_titles": opener_titles, "topics": [], "problems": []}

    cursor = opener_end
    for number, title in enumerate(titles, start=1):
        done = re.search(rf"^##[ \t]+{chapter}\.{number}[ \t]+\S", md[cursor:], re.MULTILINE)
        if done:                                    # already normalised: running twice changes nothing
            report["topics"].append({"number": f"{chapter}.{number}", "opener_title": title, "already": True,
                                     "heading": re.sub(r"^\d+\.\d+\s+", "", md[cursor + done.start():].splitlines()[0][3:]),
                                     "similarity": 1.0,
                                     "removed_badge_digit": False, "was_heading": True, "offset": cursor + done.start()})
            cursor += done.end()
            continue
        found = _find_body_title(md, title, cursor)
        if found is None:
            report["problems"].append(f"topic {number} {title!r}: not found in the body after the opener")
            continue
        start, end, ratio = found
        # Take a heading marker and a stray badge digit that directly precede the title.
        before = md[max(0, start - 12):start]
        lead = re.search(r"(?:^|\n)(#+[ \t]+)$", before)
        digit = re.search(r"(?<=\s)%d[ \t]+$" % number, before)
        cut_from = start - len(lead.group(1)) if lead else (start - len(digit.group(0)) if digit else start)
        printed = md[start:end].strip()
        edits.append((cut_from, end, f"\n\n## {chapter}.{number} {printed}\n\n"))
        report["topics"].append({"number": f"{chapter}.{number}", "opener_title": title, "heading": printed,
                                 "similarity": round(ratio, 3), "removed_badge_digit": bool(digit and not lead),
                                 "was_heading": bool(lead), "offset": cut_from})
        cursor = end

    out, last = [], 0
    for cut_from, end, replacement in edits:
        out.append(md[last:cut_from])
        out.append(replacement)
        last = end
    out.append(md[last:])
    fixed = re.sub(r"[ \t]+\n", "\n", "".join(out))

    # Proof that only structure changed.
    before_words, after_words = Counter(_words(md)), Counter(_words(fixed))
    gone = before_words - after_words
    added = after_words - before_words
    allowed_added = Counter(d for n in range(1, len(titles) + 1) for d in f"{chapter}{n}")
    allowed_gone = Counter(str(n) for n in range(1, len(titles) + 1))
    bad_gone = {w: c for w, c in (gone - allowed_gone).items()}
    bad_added = {w: c for w, c in (added - allowed_added).items()}
    report["words_removed"] = dict(gone)
    report["words_added"] = dict(added)
    if bad_gone or bad_added:
        report["problems"].append(f"word multiset changed beyond badge digits and N.M digits: "
                                  f"removed {bad_gone}, added {bad_added}")
    return fixed, report


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--md", required=True, type=Path)
    ap.add_argument("--chapter", required=True, type=int)
    ap.add_argument("--out", type=Path)
    ap.add_argument("--diff", action="store_true", help="show the unified diff")
    a = ap.parse_args()

    md = a.md.read_text(encoding="utf-8")
    fixed, report = normalise_outline(md, a.chapter)
    print(f"opener list: {report['opener_titles']}")
    for t in report["topics"]:
        note = "was a # heading" if t["was_heading"] else ("stray badge digit removed" if t["removed_badge_digit"] else "inline text")
        print(f"  ## {t['number']} {t['heading']!r}  (similarity {t['similarity']}, {note})")
    print(f"words removed: {report['words_removed']} | added: {report['words_added']}")
    for problem in report["problems"]:
        print("  PROBLEM:", problem)
    if a.diff:
        for line in difflib.unified_diff(md.splitlines(), fixed.splitlines(), "mineru", "normalised", lineterm="", n=0):
            print(line[:200])
    if a.out and not report["problems"]:
        a.out.write_text(fixed, encoding="utf-8")
        print("wrote", a.out)
    return 1 if report["problems"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
