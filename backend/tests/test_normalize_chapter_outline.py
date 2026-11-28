"""Gate check for scripts/normalize_chapter_outline.

The script turns MinerU's run-together opener ("What will we learn? 1. ... 2. ...") into
`## N.M Title` headings so the repo's outline detector trusts the chapter. What must hold:

  * the four titles are found where they BEGIN A SECTION and become headings, whether
    MinerU left them inline, made the first one a '#' heading that swallowed its
    paragraph, or put a stray badge digit in front of one;
  * nothing but structure changes: the word multiset is unchanged apart from the badge
    digit that is removed and the N.M digits that are added;
  * running it twice changes nothing;
  * a title it cannot find is REPORTED, not guessed;
  * where the book words a heading slightly differently from its opener list (chapter 2
    topic 4) the closest match is taken and the difference is reported;
  * on the real MinerU extractions (when they are on this machine) chapter_text's own
    topic_outline() calls the outline authoritative and the topic spans start at their
    headings - which the raw MinerU text does not achieve.

Offline; no database (chapter_text is imported with a closed local port, as in the other
tests, so its module-load imports cannot reach the shared server).
"""

from __future__ import annotations

import os
import re
import sys
from collections import Counter
from pathlib import Path

os.environ["MARIADB_HOST"], os.environ["MARIADB_PORT"] = "127.0.0.1", "1"

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services import chapter_text as ct  # noqa: E402
from scripts import normalize_chapter_outline as nco  # noqa: E402

REVIEW = Path(r"C:\Users\MILAN\Downloads\g4_water_mineru_review")

# MinerU-shaped text: the opener as one run, the first title swallowed by a '#' heading,
# two titles inline mid-paragraph, one preceded by its badge digit.
SYNTHETIC = (
    "## Page 1\n\n\n"
    "# CHAPTER 1 Rivers of the world What will we learn? 1. Water on Earth: A global view "
    "2. How water shaped civilisations 3. Water challenges today 4. Learning from the past, "
    "acting for the future Q Concept videos 1. A video 2. Another video "
    "Morning circle videos 1. One\n\n\n"
    "## Page 2\n\n\n"
    "# Water on Earth: A global view Water covers seventy one percent of the planet. "
    "Only three percent is fresh.\n\n\n"
    "## Page 3\n\n\n"
    "How water shaped civilisations Throughout history people settled by rivers. "
    "Rivers gave them food.\n\n\n"
    "## Page 4\n\n\n"
    "Water challenges today Today water is shared unevenly. Pollution makes it worse.\n\n\n"
    "## Page 5\n\n\n"
    "4 Learning from the past, acting for the future History shows water decides survival.\n"
)
TITLES = ["Water on Earth: A global view", "How water shaped civilisations", "Water challenges today",
          "Learning from the past, acting for the future"]


def _check(failures: list[str], label: str, got, want) -> None:
    if got != want:
        failures.append(f"{label}: got {got!r}, want {want!r}")


def _words(md: str) -> Counter:
    return Counter(re.findall(r"[a-z0-9]+", md.lower()))


def test_opener(failures: list[str]) -> None:
    titles, _start, _end = nco.parse_opener(SYNTHETIC)
    _check(failures, "opener titles", titles, TITLES)


def test_synthetic(failures: list[str]) -> None:
    fixed, report = nco.normalise_outline(SYNTHETIC, 1)
    _check(failures, "no problems", report["problems"], [])
    headings = re.findall(r"^##[ \t]+(1\.\d [^\n]+)$", fixed, re.MULTILINE)
    _check(failures, "headings", headings, [f"1.{i} {t}" for i, t in enumerate(TITLES, start=1)])
    if "4 ## 1.4" in fixed or "# ## 1.1" in fixed:
        failures.append("a '#' marker or a badge digit was left in front of a heading")
    if "Learning from the past, acting for the future" not in fixed.split("## 1.4")[0]:
        failures.append("the opener list was damaged")
    # Net word change. "1.1".."1.4" add the digits 1,1 / 1,2 / 1,3 / 1,4 and the stray badge
    # digit 4 is removed, so the '4' cancels: five 1s, one 2 and one 3 are the only difference.
    added, gone = _words(fixed) - _words(SYNTHETIC), _words(SYNTHETIC) - _words(fixed)
    _check(failures, "words added (only the N.M digits, net of the badge digit)",
           sorted(added.elements()), ["1", "1", "1", "1", "1", "2", "3"])
    _check(failures, "words removed (nothing, net)", sorted(gone.elements()), [])


def test_idempotent(failures: list[str]) -> None:
    once, _ = nco.normalise_outline(SYNTHETIC, 1)
    twice, report = nco.normalise_outline(once, 1)
    _check(failures, "second pass changes nothing", twice, once)
    _check(failures, "second pass reports no problems", report["problems"], [])


def test_punctuation_inside_the_lead_words(failures: list[str]) -> None:
    # Chapter 3's first topic is "Changing climate, changing water": a comma sits inside the
    # first three words, and the body carries it with a badge digit in front.
    md = ("## Page 1\n\n\n# CHAPTER 3 Climate What will we learn? 1. Changing climate, changing water "
          "2. Impact on people 3. Solutions now 4. Rethinking water Q Concept videos 1. A\n\n\n"
          "## Page 2\n\n\nWater and climate are linked. 1 Changing climate, changing water As the planet warms.\n\n\n"
          "## Page 3\n\n\n2 Impact on people Farmers suffer. 3 Solutions now We act. 4 Rethinking water Be kind.\n")
    fixed, report = nco.normalise_outline(md, 3)
    _check(failures, "no problems", report["problems"], [])
    if "## 3.1 Changing climate, changing water" not in fixed:
        failures.append("a title with a comma among its first words was not found")


def test_missing_title_is_reported(failures: list[str]) -> None:
    broken = SYNTHETIC.replace("Water challenges today Today water", "Today water")
    fixed, report = nco.normalise_outline(broken, 1)
    if not any("Water challenges today" in p for p in report["problems"]):
        failures.append("a title absent from the body was not reported")
    if "## 1.3" in fixed:
        failures.append("a heading was invented for a title that is not in the body")


def test_close_wording(failures: list[str]) -> None:
    # The book words chapter 2's last topic two ways ("Using properties wisely" in the opener,
    # "Using its properties wisely" as the heading): same lead words, one extra word later.
    md = SYNTHETIC.replace("5\n\n\n4 Learning from the past, acting for the future History",
                           "5\n\n\n4 Learning from the past, acting for our future History")
    md = md.replace("## Page 5\n\n\n4 Learning from the past, acting for the future History",
                    "## Page 5\n\n\n4 Learning from the past, acting for our future History")
    fixed, report = nco.normalise_outline(md, 1)
    topic4 = next((t for t in report["topics"] if t["number"] == "1.4"), None)
    if topic4 is None or not 0.8 <= topic4["similarity"] < 1.0:
        failures.append(f"a slightly different heading should match with similarity < 1, got {topic4}")
    elif "## 1.4 Learning from the past, acting for our future" not in fixed:
        failures.append("the heading should carry the wording the book uses in the body")


def test_real_extractions(failures: list[str]) -> None:
    ran = 0
    for number in (1, 2, 3, 4):
        folder = REVIEW / f"g4water_ch{number:02d}"
        # apply-outline keeps what MinerU wrote as chapter.raw_mineru.md and puts the normalised
        # text in chapter.md; before it has run, chapter.md IS the raw text.
        path = folder / "chapter.raw_mineru.md"
        if not path.is_file():
            path = folder / "chapter.md"
        if not path.is_file():
            continue
        ran += 1
        md = path.read_text(encoding="utf-8")
        fixed, report = nco.normalise_outline(md, number)
        _check(failures, f"ch{number} problems", report["problems"], [])
        outline, authoritative = ct.topic_outline(fixed)
        if not authoritative:
            failures.append(f"ch{number}: the repo still does not trust the outline after normalising")
        _check(failures, f"ch{number} outline numbers",
               [line.split(" ", 2)[1] for line in outline.splitlines()], [f"{number}.{i}" for i in range(1, 5)])
        names = [t["heading"].split(" ", 1)[-1] if t.get("already") else t["heading"] for t in report["topics"]]
        spans = ct.partition_by_topics(fixed, names)
        for index in range(1, 4):
            if not fixed[spans[index][0]:].startswith(f"## {number}.{index + 1}"):
                failures.append(f"ch{number}: topic {index + 1} is not anchored at its heading")
        _check(failures, f"ch{number} second pass is a no-op", nco.normalise_outline(fixed, number)[0], fixed)
        _, raw_authoritative = ct.topic_outline(md)
        if raw_authoritative:
            failures.append(f"ch{number}: raw MinerU text was already authoritative - the script is not needed")
    print(f"     (real extractions checked: {ran} of 4)")


def main() -> int:
    failures: list[str] = []
    for test in (test_opener, test_synthetic, test_idempotent, test_punctuation_inside_the_lead_words,
                 test_missing_title_is_reported, test_close_wording, test_real_extractions):
        before = len(failures)
        try:
            test(failures)
        except Exception as exc:  # noqa: BLE001
            failures.append(f"{test.__name__} crashed: {type(exc).__name__}: {exc}")
        print(f"{'ok  ' if len(failures) == before else 'FAIL'} {test.__name__}")
    for line in failures:
        print("  -", line)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
