r"""Parse the Grade-4 "Water" unit package into reviewable JSON, offline.

    backend\venv\Scripts\python.exe -I backend\scripts\parse_unit_resources.py --all
    ... --lesson-plans              11 lesson-plan .docx  -> lesson_plans.json
    ... --vocabulary                flashcard PDF         -> vocabulary.json
    ... --resources                 every file + Contents -> resources.json
    ... --check                     parse in memory, verify, write nothing, exit 1 on any failure
    ... --all --check --src "D:\elsewhere\G4 Water" --out D:\scratch

WHY THIS EXISTS. The unit arrives as 32 loose files (textbook PDF, 11 lesson
plans, 4 TLM PDFs, 4 posters, 11 videos) and everything downstream - topic
hierarchy, lesson plans, flashcards, video links - must be built from it. This
script turns the package into three JSON files a person can hold up against the
source documents. It reads only; it never touches the database, the network or
an LLM, and it writes only under --out (default backend/data/cambridge_g4_water).

Every defect in the source is RECORDED, never repaired. The publisher's wording
is kept verbatim (only whitespace and non-breaking spaces are normalised).

Four properties of this package defeat a plain text dump, and each shaped the
parser:

  * The textbook Contents table (pp 4-5) comes out of text extraction in
    scrambled order. Rows and columns are rebuilt from the table's ruling lines
    and the span coordinates. Doing that shows the table only splits the topic
    title and page per topic; the exploration items, the supporting-scheme
    labels and ALL the video lists sit in merged chapter-level cells. They are
    therefore reported per chapter, and replicated on each topic row only with
    an explicit chapter_level_fields marker.
  * The flashcard PDF is laid out for duplex printing, so back pages are
    mirrored left-to-right and page order pairs the wrong cards. Terms are paired
    with definitions by the term's own text, then re-checked against the mirrored
    position. Three definition lines are drawn as vector outlines and have no
    text layer at all; they are transcribed from the rendered page through a
    guarded table (see OUTLINED_LINE_TEXT) and flagged on the card.
  * The lesson plans share a layout but not exactly: tables are located by their
    section label, never by position, and a table whose columns differ from the
    A1 layout is kept as generic columns/rows with an anomaly instead of being
    forced into A1's shape. B4 is a partial copy of B3 and is reported as such.
  * Videos are matched to the Contents titles by normalised text and checked
    against the folder they sit in, because the files are YouTube downloads whose
    names drop punctuation and append channel credits.

Exit status: 0 ok, 1 a --check failure, 2 usage / source folder missing.
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import re
import struct
import sys
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from collections import OrderedDict, defaultdict
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

BACKEND = Path(__file__).resolve().parents[1]
DEFAULT_SRC = Path(r"C:\Users\MILAN\Downloads\G4 Water-20261022T101147Z-1-001\G4 Water")
DEFAULT_OUT = BACKEND / "data" / "cambridge_g4_water"

TEXTBOOK_NAME = "EVS TB_Water -Grade 4 Final Print Version.pdf"
LESSON_DIR = "Lesson plan"
VOCAB_PDF = "TLMs/G4 VC water.pdf"
OBS_PDF = "TLMs/G4_WATER_OBS.pdf"
STC_PDF = "TLMs/STC_EO_WATER_G4.pdf"
STEM_PDF = "TLMs/G4 Water_STEM.pdf"

# --------------------------------------------------------------------------- expectations
# What the human-supplied brief says the package contains. The parsers do NOT
# take their answers from these tables; they are only what the results are
# checked against (see check_*), so a disagreement shows up as a failure.
EXPECTED_PLAN_CODES = ["A1", "A2", "A3", "A4", "A5", "B1", "B2", "B3", "B4", "C2", "C3"]
EXPECTED_PLANS_PER_CHAPTER = {1: 3, 2: 2, 3: 3, 4: 3}
EXPECTED_STEP_MINUTES = 40
EXPECTED_CARD_COUNT = 27
PRIORITY_LABEL = {"A": "Mandatory", "B": "Recommended", "C": "Optional"}
EXPECTED_TOPICS = {
    1: [("Water on Earth: A global view", 9), ("How water shaped civilisations", 10),
        ("Water challenges today", 11), ("Learning from the past, acting for the future", 12)],
    2: [("Properties of liquid water", 16), ("Properties of solid water (ice)", 17),
        ("Properties of water vapour (gas)", 19), ("Water and technology: Using properties wisely", 20)],
    3: [("Changing climate, changing water", 24), ("Impact on people, culture, and nature", 25),
        ("Solutions from nature and technology", 27), ("Rethinking our relationship with water", 29)],
    4: [("What are aquatic ecosystems?", 32), ("Life in aquatic ecosystems: Who lives there?", 33),
        ("Adaptations: How aquatic life survives", 35), ("Why aquatic biodiversity matters", 36)],
}
EXPECTED_FILE_KINDS = {"textbook": 1, "lesson_plan": 11, "tlm_pdf": 4, "supporting_scheme_pdf": 1,
                       "poster": 4, "video": 11}
EXPECTED_OPENER_PAGES = {1: 8, 2: 15, 3: 23, 4: 31}

VIDEO_SECTIONS = (
    ("concept_videos", "Concept videos"),
    ("morning_circle_videos", "Morning circle videos"),
    ("sustainable_cities_videos", "Sustainable cities project videos"),
)
VIDEO_SECTION_LABEL = dict(VIDEO_SECTIONS)
CHAPTER_LEVEL_FIELDS = ["concept_videos", "morning_circle_videos", "sustainable_cities_videos",
                        "supporting_scheme", "supporting_scheme_connections", "exploration"]

# Three flashcard definition lines are drawn as vector outlines (no text layer).
# Transcribed from the rendered page at 110 dpi and re-read against a zoomed crop.
# Keyed by (chapter, printed card number). A card with an outlined line and no
# entry here is reported as unresolved rather than guessed.
OUTLINED_LINE_TEXT = {
    (2, 2): "without becoming liquid first. This",     # sublimation, back p6, 3rd of 4 lines
    (4, 6): "Buoyant means able to float or",          # buoyant, back p14, 1st of 3 lines
    (4, 7): "fish or webbed feet in ducks.",           # adaptation, back p14, 4th of 4 lines
}
# Headline printed inside each supporting-scheme poster (image-only PNGs: read by eye).
POSTER_HEADLINE = {1: "Global Water Resources", 2: "Properties of water in different states",
                   3: "Water and Climate", 4: "Life in Water"}

# Column layouts of the A1 lesson plan, the reference the other ten are compared to.
MATERIAL_COLUMNS = ["S.No", "Material", "Quantity per group", "Quantity per class"]
TLM_COLUMNS = ["S.No.", "TLM Type", "Link", "Quantity", "Comments"]
SUPPORT_COLUMNS = ["S.No.", "Documents", "Link"]
LABELS = {
    "lesson topic": "topic",
    "learning objective": "objective", "learning objectives": "objective",
    "lesson structure": "structure",
    "learning outcome": "outcome", "learning outcomes": "outcome",
    "preparation": "preparation",
    "materials to be issued from the material library": "materials",
    "tlms": "tlms", "tlm": "tlms",
    "teacher support resources": "teacher_support",
    "notes for teachers": "notes",
    "precautions": "precautions",
}
NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8}
QUAD_NAME = {(0, 0): "top-left", (1, 0): "top-right", (0, 1): "bottom-left", (1, 1): "bottom-right"}
NUMERAL_RE = re.compile(r"^\s*(\d+)\.\s*$")
EO_TITLE_RE = re.compile(r"^\s*([ABC]\d)\s*\.\s*(.*\S)?\s*$")
EO_CODE_RE = re.compile(
    r"(Observation sheet|Data sheet|Student task card)\s*:\s*(G(\d)_WATER_EO_(OBS|STC|DS)_(\d+))", re.I)
PLAN_FILE_RE = re.compile(r"^G4_WATER_([A-Z]\d+)_lessonplan\.docx$")
PLAN_TITLE_RE = re.compile(r"^([A-Z]\d+)\s*[.:\-]\s*(.+)$")


# --------------------------------------------------------------------------- generic helpers
def norm_ws(text) -> str:
    """Collapse every run of whitespace (incl. NBSP, tabs, newlines) to one space."""
    return re.sub(r"\s+", " ", text or "").strip()


def canon_text(text) -> str:
    """Whitespace- and case-insensitive form, punctuation kept."""
    return norm_ws(text).casefold()


def canon_title(text) -> str:
    """Letters and digits only, so "Let_s" == "Let's" and "a - b" == "a: b"."""
    folded = unicodedata.normalize("NFKD", text or "").casefold()
    return re.sub(r"[^0-9a-z]+", " ", folded).strip()


_SHA_CACHE: dict[str, str] = {}


def sha256_file(path: Path) -> str:
    key = str(path)
    if key not in _SHA_CACHE:
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(8 * 1024 * 1024), b""):
                digest.update(chunk)
        _SHA_CACHE[key] = digest.hexdigest()
    return _SHA_CACHE[key]


def rel_posix(path: Path, src: Path) -> str:
    return path.relative_to(src).as_posix()


def compress_numbers(nums) -> str:
    """[1, 2, 4, 5, 6] -> "1, 2, 4-6"."""
    nums = sorted(set(nums))
    out, i = [], 0
    while i < len(nums):
        j = i
        while j + 1 < len(nums) and nums[j + 1] == nums[j] + 1:
            j += 1
        if i == j:
            out.append(str(nums[i]))
        elif j == i + 1:
            out.append(f"{nums[i]}, {nums[j]}")
        else:
            out.append(f"{nums[i]}-{nums[j]}")
        i = j + 1
    return ", ".join(out)


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")


def plan_sort_key(code: str):
    return (code[0], int(code[1:]))


# --------------------------------------------------------------------------- PDF span helpers
def page_spans(page) -> list[dict]:
    """Every non-blank text span on a page, with its box, font, size and colour."""
    out = []
    for block in page.get_text("dict")["blocks"]:
        if block.get("type") != 0:
            continue
        for line in block["lines"]:
            for sp in line["spans"]:
                if not sp["text"].strip():
                    continue
                x0, y0, x1, y1 = sp["bbox"]
                out.append({"text": sp["text"], "x0": x0, "y0": y0, "x1": x1, "y1": y1,
                            "cx": (x0 + x1) / 2, "cy": (y0 + y1) / 2, "font": sp["font"],
                            "size": round(sp["size"], 1), "color": sp["color"]})
    return out


def group_lines(spans, tol: float = 3.0) -> list[list[dict]]:
    """Cluster spans into visual lines by vertical centre; each line sorted by x."""
    ordered = sorted(spans, key=lambda s: (s["cy"], s["x0"]))
    lines: list[list[dict]] = []
    anchor = 0.0
    for s in ordered:
        if lines and abs(s["cy"] - anchor) <= tol:
            lines[-1].append(s)
        else:
            lines.append([s])
            anchor = s["cy"]
    return [sorted(line, key=lambda s: s["x0"]) for line in lines]


def join_spans(line) -> str:
    out, prev = "", None
    for s in line:
        text = s["text"]
        if prev is not None and not out.endswith((" ", "\t")) and not text.startswith((" ", "\t")) \
                and s["x0"] - prev["x1"] > 1.0:
            out += " "
        out += text
        prev = s
    return out


def cell_text(spans) -> str:
    return norm_ws(" ".join(join_spans(line) for line in group_lines(spans)))


def numbered_items(lines) -> list[tuple]:
    """Lines whose first span is a numeral ("1.\\t") start an item; the rest continue it."""
    items: list[list] = []
    for line in lines:
        first = line[0]["text"]
        if NUMERAL_RE.match(first) and len(first.strip()) <= 4:
            items.append([int(NUMERAL_RE.match(first).group(1)), []])
            rest = line[1:]
        else:
            rest = line
        if rest:
            if not items:
                items.append([None, []])
            items[-1][1].append(join_spans(rest))
    return [(n, norm_ws(" ".join(parts))) for n, parts in items]


def _cluster(values, tol: float = 1.5) -> list[float]:
    groups: list[list[float]] = []
    for v in sorted(values):
        if groups and v - groups[-1][-1] <= tol:
            groups[-1].append(v)
        else:
            groups.append([v])
    return [round(sum(g) / len(g), 1) for g in groups]


def video_section_key(text: str):
    t = (text or "").casefold()
    if "concept" in t:
        return "concept_videos"
    if "morning" in t:
        return "morning_circle_videos"
    if "sustainab" in t or "citi" in t:
        return "sustainable_cities_videos"
    if "supporting" in t:
        return "supporting_scheme_videos"
    return None


# --------------------------------------------------------------------------- textbook
_TB_CACHE: dict[str, dict] = {}


def _table_grid(page):
    """(column x edges, chapter y edges, topic-row y edges) from the table's ruling lines."""
    verts, horiz = [], []
    for d in page.get_drawings():
        for item in d["items"]:
            if item[0] != "l":
                continue
            p1, p2 = item[1], item[2]
            dx, dy = abs(p1.x - p2.x), abs(p1.y - p2.y)
            if dx < 0.3 and dy > 20:
                verts.append(p1.x)
            elif dy < 0.3 and dx > 20:
                horiz.append((p1.y, min(p1.x, p2.x), max(p1.x, p2.x)))
    xs = _cluster(verts)
    if len(xs) != 7:
        raise ValueError(f"Contents grid: expected 7 column edges, found {len(xs)}: {xs}")

    def covers(col: int):
        lo, hi = xs[col], xs[col + 1]
        return [y for y, a, b in horiz if min(b, hi) - max(a, lo) > 0.5 * (hi - lo)]

    chapter_ys = _cluster(covers(0))      # table top, header bottom, chapter breaks, table bottom
    topic_ys = _cluster(covers(1))        # the same plus one rule per topic row
    if len(chapter_ys) < 3:
        raise ValueError(f"Contents grid: no chapter rows found ({chapter_ys})")
    header_bottom = chapter_ys[1]
    return xs, chapter_ys[1:], [y for y in topic_ys if y >= header_bottom - 0.5]


def parse_contents_page(page) -> list[dict]:
    xs, chapter_edges, row_edges = _table_grid(page)
    spans = [s for s in page_spans(page) if chapter_edges[0] < s["cy"] < chapter_edges[-1]]

    def col_of(s):
        col = 0
        for i in range(1, 6):
            if s["cx"] >= xs[i]:
                col = i
        return col

    chapters = []
    for ci in range(len(chapter_edges) - 1):
        ya, yb = chapter_edges[ci], chapter_edges[ci + 1]
        cells: dict[int, list] = defaultdict(list)
        for s in spans:
            if ya <= s["cy"] < yb:
                cells[col_of(s)].append(s)
        topics = []
        for ri in range(len(row_edges) - 1):
            ra, rb = row_edges[ri], row_edges[ri + 1]
            if ra < ya - 0.5 or rb > yb + 0.5:
                continue
            title = cell_text([s for s in cells[1] if ra <= s["cy"] < rb])
            page_txt = cell_text([s for s in cells[5] if ra <= s["cy"] < rb])
            topics.append({"title": title, "page": int(page_txt) if page_txt.isdigit() else None,
                           "page_text": page_txt})
        ss = sorted(cells[3], key=lambda s: s["cy"])
        primary = [norm_ws(s["text"]) for s in ss if "Bold" in s["font"]]
        others = [norm_ws(s["text"]) for s in ss if "Bold" not in s["font"]]
        sections: dict[str, list] = {key: [] for key, _ in VIDEO_SECTIONS}
        headings: dict[str, str] = {}
        current = None
        raw_items: list[tuple] = []
        for line in group_lines(cells[4]):
            if "BoldItalic" in line[0]["font"]:
                text = norm_ws(join_spans(line))
                current = video_section_key(text)
                headings[current] = text
                if current is not None:
                    raw_items.append((current, None))
                continue
            raw_items.append((current, line))
        for key in sections:
            lines = [line for k, line in raw_items if k == key and line is not None]
            sections[key] = [t for _, t in numbered_items(lines)]
        chapters.append({
            "title": cell_text(cells[0]),
            "topics": topics,
            "exploration": [t for _, t in numbered_items(group_lines(cells[2]))],
            "supporting_scheme": primary[0] if primary else None,
            "supporting_scheme_connections": others,
            "headings": headings,
            **sections,
        })
    return chapters


def parse_opener(spans) -> dict:
    """Chapter number/title, 'What will we learn?' list and the video box of a chapter opener."""
    lines = group_lines(spans)
    chapter = None
    title_parts, topics, sections = [], [], {}
    headings: dict[str, str] = {}
    mode = None            # None -> topics -> videos
    current = None
    topic_lines, video_lines = [], defaultdict(list)
    for line in lines:
        text = norm_ws(join_spans(line))
        m = re.match(r"^CHAPTER\s+(\d+)$", text)
        if m:
            chapter = int(m.group(1))
            continue
        if all(s["color"] == 0xFFFFFF and abs(s["size"] - 24) < 0.6 for s in line):
            title_parts.append(text)
            continue
        if text.casefold().startswith("what will we learn"):
            mode = "topics"
            continue
        biggest = max(s["size"] for s in line)
        key = video_section_key(text)
        if mode and key and 13 <= biggest <= 15:
            mode = "videos"
            current = key
            headings[key] = text
            video_lines.setdefault(key, [])
            continue
        if mode == "topics" and biggest >= 15:
            topic_lines.append(line)
        elif mode == "videos" and current and biggest <= 11:
            video_lines[current].append(line)
    topics = [(n, t) for n, t in numbered_items(topic_lines)]
    for key, ls in video_lines.items():
        sections[key] = [t for _, t in numbered_items(ls)]
    return {"chapter": chapter, "title": norm_ws(" ".join(title_parts)), "topics": topics,
            "sections": sections, "headings": headings}


def find_topic_headings(pages_spans: dict[int, list]) -> list[dict]:
    """The 18 pt Roboto-Bold topic headings and the numbered badge printed beside each."""
    out = []
    for page, spans in sorted(pages_spans.items()):
        for s in spans:
            if s["font"] == "Roboto-Bold" and abs(s["size"] - 18.0) < 0.05:
                badge = [b for b in spans if b["font"] == "Roboto-Black" and abs(b["size"] - 18.0) < 0.05
                         and b["text"].strip().isdigit() and abs(b["cy"] - s["cy"]) < 6]
                out.append({"page": page, "y": round(s["y0"], 1), "title": norm_ws(s["text"]),
                            "no": int(badge[0]["text"]) if badge else None})
    return out


def find_eo_boxes(pages_spans: dict[int, list], first_page: int) -> list[dict]:
    """Exploration-and-observation boxes (A1, B1, ...) with the worksheet codes printed in them."""
    boxes = []
    for page, spans in sorted(pages_spans.items()):
        if page < first_page:
            continue
        lines = group_lines(spans)
        label_spans = [s for s in spans if "BlackItalic" in s["font"] and abs(s["size"] - 16) < 0.6
                       and s["color"] == 0xFFFFFF]
        codes = {"observation_sheet": None, "student_task_card": None, "data_sheet": None}
        raw_codes = []
        for s in spans:
            for m in EO_CODE_RE.finditer(s["text"]):
                kind = {"observation sheet": "observation_sheet", "student task card": "student_task_card",
                        "data sheet": "data_sheet"}[m.group(1).casefold()]
                codes[kind] = m.group(2)
                raw_codes.append(norm_ws(m.group(0)))
        for i, line in enumerate(lines):
            first = line[0]
            if "BoldItalic" not in first["font"] or abs(first["size"] - 16) > 0.6:
                continue
            m = EO_TITLE_RE.match(norm_ws(join_spans(line)))
            if not m:
                continue
            title = m.group(2) or ""
            j = i + 1
            while j < len(lines):
                nxt = lines[j]
                nxt_text = norm_ws(join_spans(nxt))
                if "BoldItalic" in nxt[0]["font"] and abs(nxt[0]["size"] - 16) <= 0.6 \
                        and nxt[0]["cy"] - lines[j - 1][0]["cy"] < 30 and not EO_TITLE_RE.match(nxt_text):
                    title += " " + nxt_text
                    j += 1
                else:
                    break
            near = [s for s in label_spans if abs(s["cy"] - first["cy"]) < 80]
            near.sort(key=lambda s: abs(s["cy"] - first["cy"]))
            boxes.append({"code": m.group(1), "title": norm_ws(title), "page": page,
                          "y": round(first["y0"], 1), "label": norm_ws(near[0]["text"]) if near else None,
                          "codes": dict(codes), "code_text": raw_codes})
    return boxes


def parse_textbook(src: Path) -> dict:
    """Contents map, chapter openers, topic headings, EO boxes - cross-checked against each other."""
    key = str(Path(src).resolve())
    if key in _TB_CACHE:
        return _TB_CACHE[key]
    import fitz

    path = Path(src) / TEXTBOOK_NAME
    anomalies: list[str] = []
    with fitz.open(path) as doc:
        n_pages = doc.page_count
        pages_spans = {p: page_spans(doc[p - 1]) for p in range(1, n_pages + 1)}
        contents_pages = [p for p in range(1, min(n_pages, 12) + 1)
                          if any(s["text"].strip() == "Page" and s["color"] == 0xFFFFFF for s in pages_spans[p])]
        chapters: list[dict] = []
        for p in contents_pages:
            for ch in parse_contents_page(doc[p - 1]):
                ch["contents_page"] = p
                chapters.append(ch)
    openers = {}
    for p, spans in pages_spans.items():
        if any(re.match(r"^CHAPTER\s+\d+$", norm_ws(s["text"])) for s in spans):
            info = parse_opener(spans)
            info["page"] = p
            openers[info["chapter"]] = info

    for number, ch in enumerate(chapters, 1):
        ch["chapter"] = number
        for t_no, t in enumerate(ch["topics"], 1):
            t["topic_no"] = t_no
        ch["opener"] = openers.get(number)

    # ---- cross-checks: Contents vs the openers, vs the body headings, vs the brief's topic list
    headings = find_topic_headings({p: s for p, s in pages_spans.items() if p > max(openers.values(), key=lambda o: o["page"])["page"] - 30})
    for ch in chapters:
        n = ch["chapter"]
        op = ch["opener"]
        if op is None:
            anomalies.append(f"[opener] no chapter opener page found for chapter {n}")
            continue
        if canon_title(op["title"]) != canon_title(ch["title"]):
            anomalies.append(f"[opener] Ch{n} title: Contents {ch['title']!r} vs opener p{op['page']} {op['title']!r}")
        for (num, title), topic in zip(op["topics"], ch["topics"]):
            if title != topic["title"]:
                kind = "case only" if title.casefold() == topic["title"].casefold() else "wording"
                anomalies.append(f"[opener] Ch{n} topic {num}: Contents {topic['title']!r} vs opener "
                                 f"p{op['page']} {title!r} ({kind})")
        if len(op["topics"]) != len(ch["topics"]):
            anomalies.append(f"[opener] Ch{n}: opener lists {len(op['topics'])} topics, Contents {len(ch['topics'])}")
        for key_, label in VIDEO_SECTIONS:
            printed = op["headings"].get(key_)
            if printed and printed != label:
                anomalies.append(f"[opener] Ch{n} p{op['page']} heading printed as {printed!r} "
                                 f"(Contents and p8/p15 use {label!r})")
            a, b = ch[key_], op["sections"].get(key_, [])
            if len(a) != len(b):
                anomalies.append(f"[opener] Ch{n} {label}: Contents lists {len(a)}, opener p{op['page']} lists {len(b)}")
            for k, (ta, tb_) in enumerate(zip(a, b), 1):
                if ta != tb_:
                    kind = "case only" if ta.casefold() == tb_.casefold() else (
                        "punctuation only" if canon_title(ta) == canon_title(tb_) else "wording")
                    anomalies.append(f"[opener] Ch{n} {label} #{k}: Contents {ta!r} vs opener p{op['page']} {tb_!r} ({kind})")
        if op["sections"].get("supporting_scheme_videos") == [] or "supporting_scheme_videos" in op["headings"]:
            if not op["sections"].get("supporting_scheme_videos"):
                pass
        for t in ch["topics"]:
            heads = [h for h in headings if h["page"] == t["page"] and h["no"] == t["topic_no"]]
            if not heads:
                anomalies.append(f"[body] Ch{n} topic {t['topic_no']}: no 18 pt heading numbered {t['topic_no']} "
                                 f"on Contents page {t['page']}")
            else:
                t["body_heading"] = heads[0]["title"]
                if heads[0]["title"] != t["title"]:
                    kind = "case only" if heads[0]["title"].casefold() == t["title"].casefold() else "wording"
                    anomalies.append(f"[body] Ch{n} topic {t['topic_no']} p{t['page']}: Contents {t['title']!r} vs "
                                     f"body heading {heads[0]['title']!r} ({kind})")
    seen_chapters = [c["chapter"] for c in chapters]
    for ch_no, topics in EXPECTED_TOPICS.items():
        got = [(t["title"], t["page"]) for t in chapters[ch_no - 1]["topics"]] if ch_no <= len(chapters) else []
        if got != topics:
            anomalies.append(f"[contents] Ch{ch_no} topics differ from the brief: got {got}")
    if seen_chapters != [1, 2, 3, 4]:
        anomalies.append(f"[contents] expected 4 chapters, found {seen_chapters}")

    opener_pages = {n: o["page"] for n, o in openers.items()}
    first_chapter_page = min(opener_pages.values()) if opener_pages else 8
    boxes = find_eo_boxes(pages_spans, first_chapter_page)
    topic_starts = sorted((t["page"], ch["chapter"], t["topic_no"]) for ch in chapters for t in ch["topics"]
                          if t["page"])

    def chapter_of_page(page):
        best = None
        for n, op_page in sorted(opener_pages.items()):
            if op_page <= page:
                best = n
        return best

    def topic_by_page(page):
        best = None
        for start, ch_no, t_no in topic_starts:
            if start <= page:
                best = (ch_no, t_no)
        return best

    def topic_by_layout(page, y):
        best = None
        for h in headings:
            if (h["page"], h["y"]) < (page, y) and h["no"]:
                best = (chapter_of_page(h["page"]), h["no"])
        return best

    for box in boxes:
        box["chapter"] = chapter_of_page(box["page"])
        by_page, by_layout = topic_by_page(box["page"]), topic_by_layout(box["page"], box["y"])
        box["topic_no_by_page"] = by_page[1] if by_page else None
        box["topic_no_by_layout"] = by_layout[1] if by_layout else None
        for kind, code in box["codes"].items():
            if code and not code.startswith("G4_"):
                anomalies.append(f"[eo-box] {box['code']} (p{box['page']}) prints {code!r} for its {kind.replace('_', ' ')}"
                                 f" - grade prefix is not G4")
    page_counts = defaultdict(int)
    for box in boxes:
        page_counts[box["page"]] += 1
    for page, count in sorted(page_counts.items()):
        if count > 1:
            anomalies.append(f"[eo-box] p{page} holds {count} EO boxes; worksheet codes cannot be assigned by page")
    # Contents exploration items <-> EO boxes
    by_title = {canon_title(b["title"]): b for b in boxes}
    for ch in chapters:
        ch["exploration_eo"] = []
        for item in ch["exploration"]:
            box = by_title.get(canon_title(item))
            ch["exploration_eo"].append({"title": item, "eo_code": box["code"] if box else None,
                                         "textbook_page": box["page"] if box else None})
            if box is None:
                anomalies.append(f"[contents] Ch{ch['chapter']} exploration item {item!r} matches no EO box")
            elif item != box["title"]:
                anomalies.append(f"[contents] exploration item {item!r} (Contents) vs {box['code']} box title "
                                 f"{box['title']!r} (p{box['page']}): wording differs only in punctuation/case")
    facts = {"path": path, "pages": n_pages, "chapters": chapters, "openers": openers,
             "opener_pages": opener_pages, "headings": headings, "eo_boxes": boxes,
             "chapter_of_page": chapter_of_page, "anomalies": anomalies}
    _TB_CACHE[key] = facts
    return facts


# --------------------------------------------------------------------------- TLM worksheets
def parse_tlm_pdfs(src: Path) -> dict:
    """Which observation sheets / student task cards / STEM cards the TLM PDFs really hold."""
    import fitz

    inventory: dict = {"obs": [], "stc": [], "stem": [], "anomalies": []}
    for key, name, kind in (("obs", OBS_PDF, "OBS"), ("stc", STC_PDF, "STC")):
        path = Path(src) / name
        if not path.exists():
            inventory["anomalies"].append(f"[tlm] {name} not found")
            continue
        by_code: "OrderedDict[str, dict]" = OrderedDict()
        with fitz.open(path) as doc:
            for pno, page in enumerate(doc, 1):
                text = page.get_text("text")
                m = re.search(rf"(G\d)_WATER_EO_{kind}_(\d+)", text)
                pm = re.search(r"^\s*([ABC]\d)\.", text, re.M)
                if not m:
                    inventory["anomalies"].append(f"[tlm] {name} p{pno}: no {kind} code found")
                    continue
                code = f"{m.group(1)}_WATER_EO_{kind}_{m.group(2)}"
                entry = by_code.setdefault(code, {"code": code, "number": int(m.group(2)),
                                                  "plan": pm.group(1) if pm else None, "pages": []})
                entry["pages"].append(pno)
                if pm and entry["plan"] != pm.group(1):
                    inventory["anomalies"].append(f"[tlm] {name} p{pno}: {code} page names {pm.group(1)} but p{entry['pages'][0]} names {entry['plan']}")
        inventory[key] = sorted(by_code.values(), key=lambda e: e["number"])
    path = Path(src) / STEM_PDF
    if path.exists():
        with fitz.open(path) as doc:
            for pno, page in enumerate(doc, 1):
                m = re.search(r"G4_WATER_(Data Collection|DCS|STEM)", page.get_text("text"))
                inventory["stem"].append({"page": pno, "code": f"G4_WATER_{m.group(1)}" if m else None})
    return inventory


# --------------------------------------------------------------------------- lesson plans
def _iter_blocks(document):
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    for child in document.element.body.iterchildren():
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            yield "p", Paragraph(child, document)
        elif tag == "tbl":
            yield "t", Table(child, document)


def _is_list_item(paragraph) -> bool:
    return bool(paragraph._p.xpath("./w:pPr/w:numPr"))


def docx_cell_text(cell) -> str:
    """Paragraph breaks inside a cell are kept as "\\n"; whitespace inside a line is normalised."""
    lines = []
    for p in cell.paragraphs:
        for line in p.text.split("\n"):
            line = norm_ws(line)
            if line:
                lines.append(line)
    return "\n".join(lines)


def docx_table_rows(table) -> list[list[str]]:
    rows = []
    for row in table.rows:
        cells, seen = [], set()
        for c in row.cells:
            if id(c._tc) in seen:
                continue
            seen.add(id(c._tc))
            cells.append(docx_cell_text(c))
        rows.append(cells)
    return rows


def docx_hyperlinks(path: Path) -> dict:
    out = {"relationships": [], "elements": 0, "fields": 0, "urls_in_text": 0}
    with zipfile.ZipFile(path) as z:
        for name in sorted(z.namelist()):
            if name.startswith("word/_rels/") and name.endswith(".rels"):
                for rel in ET.fromstring(z.read(name)):
                    if rel.get("Type", "").endswith("/hyperlink"):
                        out["relationships"].append({"part": name, "target": rel.get("Target")})
            elif re.fullmatch(r"word/[^/]+\.xml", name):
                xml = z.read(name).decode("utf-8", "replace")
                out["elements"] += xml.count("<w:hyperlink")
                out["fields"] += len(re.findall(r"<w:instrText[^>]*>[^<]*HYPERLINK", xml))
                out["fields"] += len(re.findall(r"<w:fldSimple[^>]*HYPERLINK", xml))
                out["urls_in_text"] += len(re.findall(r"https?://|www\.", re.sub(r"<[^>]+>", " ", xml)))
    return out


def _generic_table(rows: list[list[str]]) -> dict:
    return {"columns": rows[0] if rows else [], "rows": rows[1:] if rows else []}


def _canon_cols(cols) -> list[str]:
    return [re.sub(r"[^a-z]", "", c.casefold()) for c in cols]


def _keyed_rows(rows: list[list[str]], expected: list[str], label: str, anomalies: list[str]):
    """Rows as dicts keyed by the header text as found; generic columns/rows if the header differs."""
    if not rows:
        return []
    header = rows[0]
    if _canon_cols(header) != _canon_cols(expected):
        anomalies.append(f"{label} table columns {header!r} differ from the A1 layout {expected!r}; "
                         f"kept as generic columns/rows")
        return _generic_table(rows)
    out = []
    for r in rows[1:]:
        cells = list(r) + [""] * (len(header) - len(r))
        if len(r) != len(header):
            anomalies.append(f"{label} table row {r!r} has {len(r)} cells for {len(header)} columns")
        out.append(OrderedDict(zip(header, cells[:len(header)])))
    return out


def parse_plan(path: Path, src: Path, tb) -> dict:
    import docx

    document = docx.Document(str(path))
    sections: dict[str, dict] = {}
    current = None
    lesson_type_line = None
    for kind, obj in _iter_blocks(document):
        if kind == "t":
            sections.setdefault(current or "_preamble", {"paras": [], "tables": []})["tables"].append(
                docx_table_rows(obj))
            continue
        text = norm_ws(obj.text)
        if not text:
            continue
        low = text.casefold()
        if low.startswith("lesson type"):
            lesson_type_line = text
            current = "lesson_type"
            sections.setdefault(current, {"paras": [], "tables": []})
            continue
        label = LABELS.get(low.rstrip(":").strip())
        if label:
            current = label
            sections.setdefault(current, {"paras": [], "tables": []})
            continue
        sections.setdefault(current or "_preamble", {"paras": [], "tables": []})["paras"].append(
            (text, _is_list_item(obj)))

    anomalies: list[str] = []
    m_file = PLAN_FILE_RE.match(path.name)
    code = m_file.group(1) if m_file else path.stem
    if not m_file:
        anomalies.append(f"file name {path.name!r} does not follow G4_WATER_<code>_lessonplan.docx")

    topic_paras = [t for t, _ in sections.get("topic", {}).get("paras", [])]
    title_line_raw = topic_paras[0] if topic_paras else None
    m_title = PLAN_TITLE_RE.match(title_line_raw or "")
    title_code = m_title.group(1) if m_title else None
    title = m_title.group(2).strip() if m_title else (title_line_raw or "")
    if title_code is None:
        anomalies.append(f"title line {title_line_raw!r} carries no activity code")
    elif title_code != code:
        anomalies.append(f"title code {title_code!r} does not match file name code {code!r}")
    lesson_type = re.sub(r"^lesson type\s*:?\s*", "", lesson_type_line or "", flags=re.I) or None

    objective = " ".join(t for t, _ in sections.get("objective", {}).get("paras", [])) or None

    # lesson structure ------------------------------------------------------------------
    structure, total = [], None
    s_tables = sections.get("structure", {}).get("tables", [])
    if s_tables:
        rows = s_tables[0]
        if rows and not re.match(r"^\d+\.?$", rows[0][0] if rows[0] else ""):
            anomalies.append(f"lesson structure table has a header row {rows[0]!r}")
            rows = rows[1:]
        std = all(len(r) == 3 and re.match(r"^\d+\.?$", r[0]) for r in rows)
        if std:
            for r in rows:
                mins = re.search(r"(\d+)\s*min", r[2], re.I)
                if not mins:
                    anomalies.append(f"structure step {r[0]!r}: no minutes in {r[2]!r}")
                structure.append(OrderedDict([("step", int(re.match(r"\d+", r[0]).group())), ("text", r[1]),
                                              ("minutes", int(mins.group(1)) if mins else None)]))
            total = sum(s["minutes"] or 0 for s in structure)
        else:
            anomalies.append("lesson structure table is not [step, text, minutes] rows; kept as generic columns/rows")
            structure = _generic_table(s_tables[0])
    if len(s_tables) > 1:
        anomalies.append(f"{len(s_tables)} tables under 'Lesson Structure'; only the first was used")

    # learning outcomes -------------------------------------------------------------------
    lead, outcomes = None, []
    outcome_paras = sections.get("outcome", {}).get("paras", [])
    for text, is_list in outcome_paras:
        if lead is None and not is_list:
            lead = text
        else:
            outcomes.append(text)
            if not is_list:
                anomalies.append(f"learning outcome {text!r} is not a numbered/bulleted item")

    # materials / TLMs / teacher support -----------------------------------------------------
    m_tables = sections.get("materials", {}).get("tables", [])
    materials = []
    if m_tables:
        rows = m_tables[0]
        if rows and _canon_cols(rows[0]) == _canon_cols(MATERIAL_COLUMNS):
            for r in rows[1:]:
                cells = list(r) + [""] * (4 - len(r))
                materials.append(OrderedDict([("sno", cells[0]), ("material", cells[1]),
                                              ("qty_per_group", cells[2]), ("qty_per_class", cells[3])]))
        else:
            anomalies.append(f"materials table columns {rows[0] if rows else None!r} differ from the A1 layout "
                             f"{MATERIAL_COLUMNS!r}; kept as generic columns/rows")
            materials = _generic_table(rows)
    tlm_tables = sections.get("tlms", {}).get("tables", [])
    tlms = _keyed_rows(tlm_tables[0], TLM_COLUMNS, "TLMs", anomalies) if tlm_tables else []
    sup_tables = sections.get("teacher_support", {}).get("tables", [])
    teacher_support = _keyed_rows(sup_tables[0], SUPPORT_COLUMNS, "Teacher Support Resources", anomalies) \
        if sup_tables else []

    notes = [t for t, _ in sections.get("notes", {}).get("paras", [])]
    precautions = []
    for text, _ in sections.get("precautions", {}).get("paras", []):
        label, sep, rest = text.partition(":")
        if sep:
            precautions.append(OrderedDict([("label", label.strip()), ("text", rest.strip())]))
        else:
            precautions.append(OrderedDict([("label", None), ("text", text)]))
            anomalies.append(f"precaution {text!r} has no 'Label:' prefix")

    sec = document.sections[0]
    header_line = norm_ws(" ".join(p.text for p in sec.header.paragraphs)) or None
    m_hdr = re.search(r"(\d+)\s*mins?", header_line or "", re.I)
    header_minutes = int(m_hdr.group(1)) if m_hdr else None
    links = docx_hyperlinks(path)

    # empty-section and arithmetic checks ----------------------------------------------------
    for name, value in (("learning_objective", objective), ("structure", structure), ("learning_outcomes", outcomes),
                        ("materials", materials), ("tlms", tlms), ("teacher_support", teacher_support),
                        ("notes_for_teachers", notes), ("precautions", precautions)):
        empty = (not value) or (isinstance(value, dict) and not value.get("rows"))
        if empty:
            anomalies.append(f"empty section: {name}")
    if lead is None:
        anomalies.append("no lead-in sentence before the learning outcomes")
    if total is not None and total != EXPECTED_STEP_MINUTES:
        anomalies.append(f"structure minutes sum to {total}, not {EXPECTED_STEP_MINUTES}")
    if header_minutes is not None and total is not None and header_minutes != total:
        anomalies.append(f"header says {header_minutes} mins but structure sums to {total}")
    if isinstance(materials, list):
        blanks = [r["sno"] == "" for r in materials]
        if any(blanks):
            anomalies.append(f"materials: S.No blank on {sum(blanks)} of {len(materials)} rows")
        for col, label in (("qty_per_group", "Quantity per group"), ("qty_per_class", "Quantity per class")):
            n_blank = sum(1 for r in materials if r[col] == "")
            if materials and n_blank == len(materials):
                anomalies.append(f"materials: '{label}' blank on all {len(materials)} rows")
            elif n_blank:
                anomalies.append(f"materials: '{label}' blank on {n_blank} of {len(materials)} rows")
    if isinstance(tlms, list) and tlms:
        if all(r.get("S.No.", "") == "" for r in tlms):
            anomalies.append(f"TLMs: S.No. blank on all {len(tlms)} rows")
        if all(r.get("Link", "") == "" for r in tlms):
            anomalies.append(f"TLMs: Link blank on all {len(tlms)} rows")
    if isinstance(teacher_support, list) and teacher_support and all(r.get("Link", "") == "" for r in teacher_support):
        anomalies.append(f"Teacher Support Resources: Link blank on all {len(teacher_support)} rows")
    if not links["relationships"] and not links["elements"] and not links["fields"]:
        anomalies.append("no hyperlinks in the file (0 hyperlink relationships, 0 w:hyperlink elements, 0 HYPERLINK fields)")
    else:
        anomalies.append(f"hyperlinks present: {links}")
    # does step 3 quote this plan's own activity title, and does the group count match the TLM copies?
    if structure and isinstance(structure, list) and len(structure) >= 3:
        quoted = re.search(r"[\u201c\"](.+?)[\u201d\"]", structure[2]["text"])
        if quoted and canon_title(quoted.group(1)) != canon_title(title):
            anomalies.append(f"structure step 3 quotes {quoted.group(1)!r}, not this plan's title {title!r}")
        groups = re.search(r"forms?\s+(\w+)\s+groups?", structure[1]["text"], re.I) if len(structure) > 1 else None
        n_groups = NUMBER_WORDS.get(groups.group(1).casefold()) if groups else None
        card_rows = [r for r in tlms if isinstance(r, dict) and "task card" in r.get("TLM Type", "").casefold()] \
            if isinstance(tlms, list) else []
        copies = re.search(r"(\d+)\s+cop", card_rows[0].get("Quantity", "")) if card_rows else None
        if n_groups and copies and n_groups != int(copies.group(1)):
            anomalies.append(f"structure step 2 forms {n_groups} groups but the Student Task Card row says "
                             f"{card_rows[0]['Quantity']!r}")

    # textbook cross-reference -----------------------------------------------------------------
    chapter = textbook_page = None
    textbook_box = None
    if tb is not None:
        box = next((b for b in tb["eo_boxes"] if b["code"] == code), None)
        if box is None:
            anomalies.append(f"no EO box {code} found in the textbook")
        else:
            chapter, textbook_page = box["chapter"], box["page"]
            textbook_box = OrderedDict([
                ("heading_as_printed", f"{box['code']}. {box['title']}"), ("box_label", box["label"]),
                ("codes", box["codes"]), ("topic_no_by_page", box["topic_no_by_page"]),
                ("topic_no_by_layout", box["topic_no_by_layout"])])
            if canon_title(box["title"]) != canon_title(title):
                anomalies.append(f"textbook p{box['page']} titles this activity {box['title']!r}, plan says {title!r}")
            if box["topic_no_by_page"] != box["topic_no_by_layout"]:
                anomalies.append(
                    f"textbook p{box['page']}: the EO box sits in topic {box['topic_no_by_layout']}'s text "
                    f"(it precedes the next heading on the page) but the page number alone gives topic "
                    f"{box['topic_no_by_page']}")
    plan = OrderedDict([
        ("code", code), ("priority", code[0]), ("priority_label", PRIORITY_LABEL.get(code[0])),
        ("chapter", chapter), ("textbook_page", textbook_page), ("title", title),
        ("title_line_raw", title_line_raw), ("lesson_type", lesson_type), ("header_line", header_line),
        ("learning_objective", objective), ("structure", structure), ("structure_total_minutes", total),
        ("learning_outcome_lead", lead), ("learning_outcomes", outcomes), ("materials", materials),
        ("tlms", tlms), ("teacher_support", teacher_support), ("notes_for_teachers", notes),
        ("precautions", precautions), ("textbook_box", textbook_box),
        ("hyperlinks", links["relationships"]), ("source_file", rel_posix(path, src)),
        ("source_sha256", sha256_file(path)), ("anomalies", anomalies)])
    return plan


def _plan_signature(plan: dict, section: str):
    c = canon_text
    if section == "objective":
        return c(plan["learning_objective"])
    if section == "structure":
        s = plan["structure"]
        return tuple((x["step"], c(x["text"]), x["minutes"]) for x in s) if isinstance(s, list) else json.dumps(s)
    if section == "outcomes":
        return tuple(c(x) for x in plan["learning_outcomes"])
    if section == "materials":
        m = plan["materials"]
        return tuple(tuple(c(v) for v in r.values()) for r in m) if isinstance(m, list) else json.dumps(m)
    if section == "precautions":
        return tuple((c(p["label"] or ""), c(p["text"])) for p in plan["precautions"])
    if section in ("tlms", "teacher_support"):
        t = plan[section]
        return tuple(tuple(c(v) for v in r.values()) for r in t) if isinstance(t, list) else json.dumps(t)
    if section == "notes":
        return tuple(c(x) for x in plan["notes_for_teachers"])
    raise KeyError(section)


def cross_plan_checks(plans: list[dict]) -> tuple[list[str], list[str]]:
    """(anomalies, checks_passed) across the whole set of plans."""
    anomalies, passed = [], []
    codes = [p["code"] for p in plans]
    missing = [c for c in EXPECTED_PLAN_CODES if c not in codes]
    extra = [c for c in codes if c not in EXPECTED_PLAN_CODES]
    if missing or extra:
        anomalies.append(f"plan set differs from the brief: missing {missing}, unexpected {extra}")
    else:
        passed.append(f"plan set is exactly {', '.join(EXPECTED_PLAN_CODES)} (11 files)")
    bad = [p["code"] for p in plans if p["structure_total_minutes"] != EXPECTED_STEP_MINUTES]
    if bad:
        anomalies.append(f"step minutes do not sum to {EXPECTED_STEP_MINUTES} in: {bad}")
    else:
        passed.append(f"step minutes sum to {EXPECTED_STEP_MINUTES} (5+5+25+5) in all {len(plans)} plans")
    mism = [p["code"] for p in plans if any("does not match file name" in a for a in p["anomalies"])]
    if mism:
        anomalies.append(f"title code does not match the file name in: {mism}")
    else:
        passed.append("every plan's title code matches its file name")
    empties = sorted({(p["code"], a) for p in plans for a in p["anomalies"] if a.startswith("empty section")})
    if empties:
        anomalies.append("empty sections: " + "; ".join(f"{c}: {a[15:]}" for c, a in empties))
    else:
        passed.append("no empty section in any plan (objective, structure, outcomes, materials, TLMs, "
                      "teacher support, notes, precautions)")
    off_layout = [p["code"] for p in plans if any("differ from the A1 layout" in a for a in p["anomalies"])]
    if off_layout:
        anomalies.append(f"table columns differ from the A1 layout in: {off_layout} (kept as generic columns/rows)")
    else:
        passed.append("materials, TLMs and teacher-support tables have the A1 column layout in all plans")

    by_code = {p["code"]: p for p in plans}
    if "B3" in by_code and "B4" in by_code:
        b3, b4 = by_code["B3"], by_code["B4"]
        names = [("objective", "learning_objective"), ("structure", "lesson_structure"),
                 ("outcomes", "learning_outcomes"), ("materials", "materials"), ("precautions", "precautions"),
                 ("tlms", "tlms"), ("teacher_support", "teacher_support"), ("notes", "notes_for_teachers")]
        same = [label for sec, label in names if _plan_signature(b3, sec) == _plan_signature(b4, sec)]
        diff = [label for sec, label in names if _plan_signature(b3, sec) != _plan_signature(b4, sec)]
        boiler = [label for sec, label in names if sec in ("tlms", "teacher_support", "notes")
                  and len({json.dumps(_plan_signature(p, sec)) for p in plans}) == 1]
        content_same = [s for s in same if s not in boiler]
        if content_same:
            n_out, n_mat, n_pre = len(b4["learning_outcomes"]), len(b4["materials"]), len(b4["precautions"])
            anomalies.append(
                f"B4 repeats B3: {', '.join(content_same)} are IDENTICAL to B3 after whitespace/case "
                f"normalisation (outcomes {n_out}/{n_out}, materials {n_mat}/{n_mat} rows incl. quantities, "
                f"precautions {n_pre}/{n_pre}); {', '.join(d for d in diff)} DIFFER (B4-specific). "
                f"{', '.join(s for s in same if s in boiler) or 'No boilerplate section'} identical in every plan. "
                f"B4's objective and step 3 are about a steam-boat model, but its outcomes mention density/layering "
                f"and its materials list a tall glass, salt, food colours and beads (B3's density-layers activity).")
        else:
            passed.append("B4 does not duplicate B3's outcomes/materials/precautions")
    for sec, label in (("outcomes", "learning_outcomes"), ("materials", "materials"), ("precautions", "precautions"),
                       ("objective", "learning_objective")):
        groups: dict[str, list[str]] = defaultdict(list)
        for p in plans:
            groups[json.dumps(_plan_signature(p, sec))].append(p["code"])
        for members in groups.values():
            if len(members) > 1 and not (set(members) == {"B3", "B4"} and sec in ("outcomes", "materials", "precautions")):
                anomalies.append(f"{label} are identical in plans {members}")
    for sec, label in (("tlms", "TLMs table"), ("teacher_support", "Teacher Support Resources table"),
                       ("notes", "NOTES FOR TEACHERS")):
        groups = defaultdict(list)
        for p in plans:
            groups[json.dumps(_plan_signature(p, sec))].append(p["code"])
        if len(groups) == 1:
            passed.append(f"{label} is identical boilerplate in all {len(plans)} plans (no activity-specific content)")
        else:
            odd = sorted((v for v in groups.values()), key=len)[:-1]
            anomalies.append(f"{label} differs between plans: {[m for g in odd for m in g]} differ from the other "
                             f"{max(len(v) for v in groups.values())}")

    n_rel = sum(len(p["hyperlinks"]) for p in plans)
    if n_rel == 0 and all(any("no hyperlinks" in a for a in p["anomalies"]) for p in plans):
        n_tlm = sum(len(p["tlms"]) for p in plans if isinstance(p["tlms"], list))
        n_sup = sum(len(p["teacher_support"]) for p in plans if isinstance(p["teacher_support"], list))
        anomalies.append(
            f"no hyperlinks anywhere: word/_rels/*.rels has 0 hyperlink relationships and the XML has 0 w:hyperlink "
            f"elements / HYPERLINK fields in all {len(plans)} files; every Link cell is blank ({n_tlm} TLM rows, "
            f"{n_sup} teacher-support rows), so there is no URL to harvest")
    else:
        anomalies.append(f"hyperlinks found: {n_rel} relationship(s)")
    types = defaultdict(list)
    for p in plans:
        types[p["lesson_type"]].append(p["code"])
    if len(types) > 1:
        common = max(types.items(), key=lambda kv: len(kv[1]))
        others = "; ".join(f"{k!r} in {v}" for k, v in types.items() if k != common[0])
        anomalies.append(f"lesson type is {common[0]!r} in {len(common[1])} plans but {others}")
    blank_qty = [p["code"] for p in plans if isinstance(p["materials"], list) and p["materials"]
                 and all(r["qty_per_group"] == "" and r["qty_per_class"] == "" for r in p["materials"])]
    part_qty = [p["code"] for p in plans if isinstance(p["materials"], list) and p["code"] not in blank_qty
                and any(r["qty_per_group"] == "" or r["qty_per_class"] == "" for r in p["materials"])]
    if blank_qty or part_qty:
        anomalies.append(f"materials quantities: no quantity at all in {blank_qty}; some blank cells in {part_qty}")
    blank_sno = {p["code"]: sum(1 for r in p["materials"] if r["sno"] == "") for p in plans
                 if isinstance(p["materials"], list) and any(r["sno"] == "" for r in p["materials"])}
    if blank_sno:
        anomalies.append("materials rows with a blank S.No: " + ", ".join(f"{c} ({n} rows)" for c, n in blank_sno.items()))
    b1 = by_code.get("B1")
    if b1 and isinstance(b1["tlms"], list):
        extra_rows = [r["TLM Type"] for r in b1["tlms"] if "task card" not in r["TLM Type"].casefold()
                      and "observation" not in r["TLM Type"].casefold()]
        if extra_rows:
            anomalies.append(f"B1's TLMs table has an extra row {extra_rows} with blank Quantity/Comments")
    return anomalies, passed


def parse_lesson_plans(src: Path) -> dict:
    src = Path(src)
    tb, tb_error = None, None
    try:
        tb = parse_textbook(src)
    except Exception as exc:                       # the plans are still useful without the cross-reference
        tb_error = f"{type(exc).__name__}: {exc}"
    folder = src / LESSON_DIR
    paths = sorted(folder.glob("*.docx"), key=lambda p: (PLAN_FILE_RE.match(p.name) is None,
                                                         plan_sort_key(PLAN_FILE_RE.match(p.name).group(1))
                                                         if PLAN_FILE_RE.match(p.name) else (p.name, 0)))
    plans = [parse_plan(p, src, tb) for p in paths]
    anomalies, passed = cross_plan_checks(plans)
    if tb_error:
        anomalies.append(f"textbook cross-reference unavailable ({tb_error}); chapter/textbook_page not filled")
    else:
        passed.append("every plan title matches its EO box heading in the textbook (case/punctuation-insensitive)"
                      if not any("titles this activity" in a for p in plans for a in p["anomalies"])
                      else "see per-plan anomalies for textbook title differences")
    return OrderedDict([("source_dir", str(src)), ("plans", plans), ("anomalies", anomalies),
                        ("checks_passed", passed)])


def check_lesson_plans(data: dict) -> list[str]:
    fails = []
    plans = data["plans"]
    codes = [p["code"] for p in plans]
    if sorted(codes) != sorted(EXPECTED_PLAN_CODES):
        fails.append(f"lesson plans: codes {sorted(codes)} != expected {EXPECTED_PLAN_CODES}")
    per_chapter: dict = defaultdict(int)
    for p in plans:
        c = p["code"]
        if not p["learning_objective"]:
            fails.append(f"{c}: empty learning objective")
        if not isinstance(p["structure"], list) or len(p["structure"]) < 1:
            fails.append(f"{c}: no lesson-structure steps")
        elif p["structure_total_minutes"] != EXPECTED_STEP_MINUTES:
            fails.append(f"{c}: structure minutes sum to {p['structure_total_minutes']}, not {EXPECTED_STEP_MINUTES}")
        if len(p["learning_outcomes"]) < 3:
            fails.append(f"{c}: only {len(p['learning_outcomes'])} learning outcomes")
        if not p["materials"] or not isinstance(p["materials"], list):
            fails.append(f"{c}: materials missing or not in the A1 column layout")
        if p["chapter"] is None or p["textbook_page"] is None:
            fails.append(f"{c}: chapter / textbook page not resolved")
        else:
            per_chapter[p["chapter"]] += 1
        if any("does not match file name" in a for a in p["anomalies"]):
            fails.append(f"{c}: title code does not match the file name")
        if not re.fullmatch(r"[0-9a-f]{64}", p["source_sha256"] or ""):
            fails.append(f"{c}: bad source_sha256")
    if dict(per_chapter) != EXPECTED_PLANS_PER_CHAPTER:
        fails.append(f"lesson plans per chapter {dict(sorted(per_chapter.items()))} != {EXPECTED_PLANS_PER_CHAPTER}")
    return fails


# --------------------------------------------------------------------------- vocabulary flashcards
def _quad(s, w, h):
    return (0 if s["cx"] < w / 2 else 1, 0 if s["cy"] < h / 2 else 1)


def _term_match_tier(term: str, definition: str) -> int:
    """1 = definition opens with the term, 2 = opens with the first half of 'a and b' and contains b,
    3 = term appears somewhere inside, 0 = not found."""
    t, d = canon_text(term), canon_text(definition)
    d = re.sub(r"^(a|an|the)\s+", "", d)
    if d.startswith(t) and (len(d) == len(t) or not d[len(t)].isalnum()):
        return 1
    parts = [x.strip() for x in re.split(r"\s+and\s+", t)]
    if len(parts) == 2 and d.startswith(parts[0]) and re.search(rf"\b{re.escape(parts[1])}\b", d):
        return 2
    if re.search(rf"\b{re.escape(t)}\b", d):
        return 3
    return 0


def parse_vocabulary(src: Path) -> dict:
    import fitz

    src = Path(src)
    path = src / VOCAB_PDF
    terms: list[dict] = []
    defs: list[dict] = []
    notes: list[str] = []
    with fitz.open(path) as doc:
        for pno, page in enumerate(doc, 1):
            w, h = page.rect.width, page.rect.height
            spans = page_spans(page)
            is_back = any(re.fullmatch(r"G\d_WATER\s*_C\d+", norm_ws(s["text"])) for s in spans)
            quads: dict[tuple, list] = defaultdict(list)
            for s in spans:
                quads[_quad(s, w, h)].append(s)
            if not is_back:
                for q, qs in sorted(quads.items(), key=lambda kv: (kv[0][1], kv[0][0])):
                    text = cell_text(qs)
                    if text:
                        terms.append({"term": text, "page": pno, "quad": q})
                continue
            outlines = []
            for d in page.get_drawings():
                curves = sum(1 for it in d["items"] if it[0] == "c")
                if d.get("fill") is not None and curves >= 20:
                    r = d["rect"]
                    outlines.append({"x0": r.x0, "y0": r.y0, "x1": r.x1, "y1": r.y1,
                                     "cx": (r.x0 + r.x1) / 2, "cy": (r.y0 + r.y1) / 2})
            for q, qs in sorted(quads.items(), key=lambda kv: (kv[0][1], kv[0][0])):
                label = number = None
                head, body, other = [], [], []
                for s in qs:
                    t = norm_ws(s["text"])
                    if re.fullmatch(r"G\d_WATER\s*_C\d+", t):
                        label = t
                    elif s["color"] == 0xFFFFFF and abs(s["size"] - 18) < 0.6 and t.isdigit():
                        number = int(t)
                    elif s["color"] == 0xFFFFFF and abs(s["size"] - 14) < 0.6:
                        head.append(s)
                    elif s["color"] == 0x000000 and s["size"] >= 18:
                        body.append(s)
                    else:
                        other.append(t)
                chapter = int(re.search(r"_C(\d+)", label).group(1)) if label else None
                pieces = [(ln[0]["cy"], norm_ws(join_spans(ln))) for ln in group_lines(body)]
                card_outlines = [o for o in outlines if _quad(o, w, h) == q]
                for o in card_outlines:
                    clash = [s for s in body if min(s["x1"], o["x1"]) - max(s["x0"], o["x0"]) > 5
                             and min(s["y1"], o["y1"]) - max(s["y0"], o["y0"]) > 5]
                    if clash:
                        continue
                    fix = OUTLINED_LINE_TEXT.get((chapter, number))
                    if fix:
                        pieces.append((o["cy"], fix))
                        width_per_char = (o["x1"] - o["x0"]) / max(1, len(fix))
                        known = [(s["x1"] - s["x0"]) / max(1, len(s["text"])) for s in body]
                        avg = sum(known) / len(known) if known else width_per_char
                        if not 0.75 <= width_per_char / avg <= 1.25:
                            notes.append(f"C{chapter} #{number}: transcribed outlined line is "
                                         f"{width_per_char / avg:.2f}x the usual glyph width - re-check it")
                    else:
                        notes.append(f"C{chapter} #{number} (p{pno}): outlined text line with no transcription; "
                                     f"definition is incomplete")
                pieces.sort()
                patched = any(o for o in card_outlines if OUTLINED_LINE_TEXT.get((chapter, number)))
                defs.append({"page": pno, "quad": q, "chapter": chapter, "chapter_label": label, "n": number,
                             "chapter_title": cell_text(head), "text": norm_ws(" ".join(t for _, t in pieces)),
                             "patched": patched, "patched_text": OUTLINED_LINE_TEXT.get((chapter, number))
                             if patched else None, "other": other})

    # ---- pair by the term's own text; positions only break ties and double-check
    def mirrored(term):                          # where the back of this term's card is
        return (term["page"] + 1, (1 - term["quad"][0], term["quad"][1]))

    def position(d):
        return (d["page"], d["quad"])

    claims: dict[int, list] = {}
    for ti, term in enumerate(terms):
        claims[ti] = [(di, _term_match_tier(term["term"], d["text"])) for di, d in enumerate(defs)
                      if _term_match_tier(term["term"], d["text"]) in (1, 2)]
    pair_of: dict[int, int] = {}
    for ti, cands in claims.items():
        term = terms[ti]
        if len(cands) == 1:
            pair_of[ti] = cands[0][0]
        elif len(cands) > 1:
            on_position = [c for c in cands if position(defs[c[0]]) == mirrored(term)]
            listing = " and ".join(f"C{defs[c[0]]['chapter']} #{defs[c[0]]['n']} (p{defs[c[0]]['page']})"
                                   for c in cands)
            if len(on_position) == 1:
                pair_of[ti] = on_position[0][0]
                notes.append(f"term '{term['term']}' matches {len(cands)} definition cards by text ({listing}); "
                             f"resolved by mirrored position (front p{term['page']} "
                             f"{QUAD_NAME[term['quad']]} prints behind back p{term['page'] + 1} "
                             f"{QUAD_NAME[mirrored(term)[1]]})")
            else:
                notes.append(f"term '{term['term']}' matches {len(cands)} definition cards by text ({listing}) "
                             f"and position does not decide; left unpaired")
    taken: dict[int, int] = {}
    for ti, di in list(pair_of.items()):
        if di in taken:
            notes.append(f"definition C{defs[di]['chapter']} #{defs[di]['n']} claimed by both "
                         f"'{terms[taken[di]]['term']}' and '{terms[ti]['term']}'; both left unpaired")
            del pair_of[ti]
            del pair_of[taken[di]]
        else:
            taken[di] = ti

    cards, unpaired_terms = [], []
    off_position = []
    for ti, term in enumerate(terms):
        if ti in pair_of:
            d = defs[pair_of[ti]]
            if position(d) != mirrored(term):
                off_position.append(term["term"])
            cards.append(OrderedDict([
                ("n", d["n"]), ("term", term["term"]), ("definition", d["text"]), ("chapter", d["chapter"]),
                ("chapter_label", d["chapter_label"]), ("front_page", term["page"]), ("back_page", d["page"]),
                ("front_position", QUAD_NAME[term["quad"]]), ("back_position", QUAD_NAME[d["quad"]]),
                ("text_layer_complete", not d["patched"]),
                ("chapter_title_on_card", d["chapter_title"])]))
        else:
            back = next((d for d in defs if position(d) == mirrored(term)), None)
            unpaired_terms.append(OrderedDict([
                ("term", term["term"]), ("front_page", term["page"]), ("front_position", QUAD_NAME[term["quad"]]),
                ("positional_back", OrderedDict([("page", back["page"]), ("chapter", back["chapter"]), ("n", back["n"]),
                                                 ("text", back["text"])]) if back else None),
                ("reason", "no definition card contains this term's text")]))
    paired_defs = set(pair_of.values())
    unpaired_defs = []
    for di, d in enumerate(defs):
        if di in paired_defs:
            continue
        twin = next((c for c in cards if canon_text(c["definition"]) == canon_text(d["text"])), None)
        owner = next((t for t in terms if mirrored(t) == position(d)), None)
        unpaired_defs.append(OrderedDict([
            ("chapter", d["chapter"]), ("n", d["n"]), ("chapter_label", d["chapter_label"]), ("page", d["page"]),
            ("position", QUAD_NAME[d["quad"]]), ("text", d["text"]),
            ("printed_behind_term", owner["term"] if owner else None),
            ("reason", f"verbatim duplicate of the C{twin['chapter']} #{twin['n']} definition of "
                       f"'{twin['term']}'" if twin else "no term's text appears in it")]))
    for u in unpaired_terms:
        pb = u["positional_back"]
        if pb:
            twin = next((c for c in cards if canon_text(c["definition"]) == canon_text(pb["text"])), None)
            if twin:
                u["reason"] = (f"no definition card contains this term's text; the card printed behind it "
                               f"(back p{pb['page']}, C{pb['chapter']} #{pb['n']}) repeats the definition of "
                               f"'{twin['term']}' (C{twin['chapter']} #{twin['n']}) word for word")
    cards.sort(key=lambda c: (c["chapter"], c["n"]))

    # ---- structure checks: numbering, header titles, mirroring, chapter titles vs the textbook
    by_chapter: dict = defaultdict(list)
    for d in defs:
        by_chapter[d["chapter"]].append(d["n"])
    for ch, nums in sorted(by_chapter.items()):
        if sorted(nums) != list(range(1, len(nums) + 1)):
            notes.append(f"C{ch}: printed card numbers {sorted(nums)} are not 1..{len(nums)}")
    titles: dict = defaultdict(set)
    for d in defs:
        titles[d["chapter"]].add(d["chapter_title"])
    for ch, ts in sorted(titles.items()):
        if len(ts) > 1:
            notes.append(f"C{ch}: card headers carry different chapter titles {sorted(ts)}")
    try:
        tb = parse_textbook(src)
        for ch in tb["chapters"]:
            printed = next(iter(titles.get(ch["chapter"], [])), None)
            if printed and printed != ch["title"]:
                how = "punctuation only" if canon_title(printed) == canon_title(ch["title"]) else "wording"
                notes.append(f"C{ch['chapter']} card header reads {printed!r}; textbook chapter title is "
                             f"{ch['title']!r} ({how})")
    except Exception as exc:
        notes.append(f"textbook chapter titles unavailable for comparison ({type(exc).__name__}: {exc})")
    n_pos = len(cards) - len(off_position)
    notes.insert(0, f"{len(terms)} term cards (front pages {compress_numbers({t['page'] for t in terms})}) and "
                    f"{len(defs)} definition cards (back pages {compress_numbers({d['page'] for d in defs})}); "
                    f"terms carry no chapter label or number, so chapter, number and back_page come from the "
                    f"paired definition card.")
    notes.insert(1, f"Back pages are mirrored left-to-right for duplex printing. All {len(cards)} paired cards were "
                    f"matched by the term's text; {n_pos} of {len(cards)} also sit at the mirrored position"
                    + (f" (disagree: {off_position})." if off_position else "."))
    for c in cards:
        if not c["text_layer_complete"]:
            notes.append(f"C{c['chapter']} #{c['n']} '{c['term']}' (back p{c['back_page']}): one text line is drawn "
                         f"as vector outlines and has no text layer; transcribed from the rendered page: "
                         f"'{OUTLINED_LINE_TEXT[(c['chapter'], c['n'])]}'.")
    for u in unpaired_terms:
        notes.append(f"UNPAIRED TERM '{u['term']}' (front p{u['front_page']}): {u['reason']}.")
    return OrderedDict([
        ("source_file", VOCAB_PDF), ("source_sha256", sha256_file(path)),
        ("cards", cards), ("count", len(cards)), ("terms_found", len(terms)), ("definition_cards_found", len(defs)),
        ("unpaired_terms", unpaired_terms), ("unpaired_definitions", unpaired_defs), ("notes", notes)])


def check_vocabulary(data: dict) -> list[str]:
    """Parser integrity only.

    A flashcard whose printed back repeats another card's definition is a defect
    in the publisher's file, not a parser failure: the parser must find it, say
    so (see source_defects) and keep going. What must hold is that every card in
    the PDF is accounted for - paired, or reported as unpaired with a reason.
    """
    fails = []
    if data["terms_found"] != EXPECTED_CARD_COUNT or data["definition_cards_found"] != EXPECTED_CARD_COUNT:
        fails.append(f"vocabulary: found {data['terms_found']} term cards and {data['definition_cards_found']} "
                     f"definition cards, expected {EXPECTED_CARD_COUNT} of each")
    if data["count"] + len(data["unpaired_terms"]) != data["terms_found"]:
        fails.append(f"vocabulary: {data['count']} paired + {len(data['unpaired_terms'])} unpaired "
                     f"!= {data['terms_found']} terms - a card is unaccounted for")
    for u in data["unpaired_terms"] + data["unpaired_definitions"]:
        if not u.get("reason"):
            fails.append(f"vocabulary: unpaired card {u} carries no reason")
    for c in data["cards"]:
        if _term_match_tier(c["term"], c["definition"]) not in (1, 2):
            fails.append(f"vocabulary: card C{c['chapter']} #{c['n']} '{c['term']}' does not open with its term")
    return fails


def source_defects(vocabulary: dict | None) -> list[str]:
    """Defects in the publisher's flashcards, worded for a report to the publisher."""
    out: list[str] = []
    for u in (vocabulary or {}).get("unpaired_terms", []):
        out.append(f"flashcard '{u['term']}' (front p{u['front_page']}): {u['reason']}")
    for u in (vocabulary or {}).get("unpaired_definitions", []):
        out.append(f"flashcard back C{u['chapter']} #{u['n']} (p{u['page']}): {u['reason']}")
    return out


# --------------------------------------------------------------------------- resources
def probe_png(path: Path) -> dict:
    with open(path, "rb") as fh:
        head = fh.read(24)
    if head[:8] != b"\x89PNG\r\n\x1a\n" or head[12:16] != b"IHDR":
        return {"width": None, "height": None}
    width, height = struct.unpack(">II", head[16:24])
    return {"width": width, "height": height}


def _mp4_probe(path: Path) -> dict:
    """Header-only fallback (mvhd/tkhd/hdlr) for when PyAV is not importable; never reads media data."""
    info = {"duration_s": None, "width": None, "height": None, "has_audio": False}

    def boxes(fh, start, end):
        pos = start
        while pos + 8 <= end:
            fh.seek(pos)
            size, kind = struct.unpack(">I4s", fh.read(8))
            head = 8
            if size == 1:
                size, head = struct.unpack(">Q", fh.read(8))[0], 16
            elif size == 0:
                size = end - pos
            if size < head:
                return
            yield kind.decode("latin1"), pos + head, pos + size
            pos += size

    with open(path, "rb") as fh:
        total = path.stat().st_size
        for kind, a, b in boxes(fh, 0, total):
            if kind != "moov":
                continue
            for k2, a2, b2 in boxes(fh, a, b):
                if k2 == "mvhd":
                    fh.seek(a2)
                    ver = fh.read(1)[0]
                    fh.seek(a2 + 4 + (16 if ver == 1 else 8))
                    timescale = struct.unpack(">I", fh.read(4))[0]
                    duration = struct.unpack(">Q" if ver == 1 else ">I", fh.read(8 if ver == 1 else 4))[0]
                    info["duration_s"] = round(duration / timescale, 3)
                elif k2 == "trak":
                    handler, width, height = None, None, None
                    for k3, a3, b3 in boxes(fh, a2, b2):
                        if k3 == "tkhd":
                            fh.seek(a3)
                            ver = fh.read(1)[0]
                            fh.seek(a3 + (88 if ver == 1 else 76))
                            width, height = (v / 65536 for v in struct.unpack(">II", fh.read(8)))
                        elif k3 == "mdia":
                            for k4, a4, b4 in boxes(fh, a3, b3):
                                if k4 == "hdlr":
                                    fh.seek(a4 + 8)
                                    handler = fh.read(4).decode("latin1")
                    if handler == "vide" and info["width"] is None:
                        info["width"], info["height"] = int(width), int(height)
                    elif handler == "soun":
                        info["has_audio"] = True
    return info


def probe_video(path: Path) -> dict:
    try:
        import av
    except ImportError:
        return _mp4_probe(path)
    with av.open(str(path)) as container:
        video = next((s for s in container.streams if s.type == "video"), None)
        audio = next((s for s in container.streams if s.type == "audio"), None)
        duration = round(container.duration / av.time_base, 3) if container.duration else None
        return {"duration_s": duration,
                "width": video.codec_context.width if video else None,
                "height": video.codec_context.height if video else None,
                "has_audio": audio is not None}


def probe_pdf(path: Path) -> dict:
    import fitz

    with fitz.open(path) as doc:
        first = doc[0].rect if doc.page_count else None
        return {"pages": doc.page_count, "width": round(first.width) if first else None,
                "height": round(first.height) if first else None}


def classify_file(rel: str) -> tuple[str, str]:
    parts = rel.split("/")
    low = parts[-1].casefold()
    if len(parts) == 1 and low.endswith(".pdf"):
        if "support" in low and "scheme" in low:
            return "supporting_scheme_pdf", "publisher"
        if low.startswith("evs tb"):
            return "textbook", "publisher"
    if parts[0] == LESSON_DIR and low.endswith(".docx"):
        return "lesson_plan", "publisher"
    if parts[0] == "TLMs" and low.endswith(".pdf"):
        return "tlm_pdf", "publisher"
    if parts[0] == "SS Images" and low.endswith(".png"):
        return "poster", "publisher"
    if parts[0] == "SS Videos" and low.endswith(".mp4"):
        return "video", "publisher"
    if re.match(r"G4 Water Chapter \d+ Videos$", parts[0]) and low.endswith(".mp4"):
        return "video", "third_party_youtube"
    return "other", "publisher_unknown"


def _video_stem(name: str) -> str:
    """File stem with the ' - 1080' quality suffix removed and underscores read as apostrophes."""
    stem = re.sub(r"\s*-\s*1080p?$", "", Path(name).stem)
    stem = re.sub(r"(?<=[A-Za-z])_(?=s\b)", "'", stem)
    return norm_ws(stem)


def _folder_section(rel: str):
    folder = rel.split("/")[-2].casefold() if rel.count("/") >= 1 else ""
    return video_section_key(folder)


def match_videos(video_rels: list[str], chapters: list[dict]) -> tuple[list[dict], list[str]]:
    """Match each third-party video file to a title listed in the Contents table."""
    cands = []
    for ch in chapters:
        for key, _ in VIDEO_SECTIONS:
            for pos, title in enumerate(ch[key], 1):
                cands.append({"chapter": ch["chapter"], "section": key, "position": pos, "title": title,
                              "canon": canon_title(title)})
    out, notes, used = [], [], defaultdict(list)
    for rel in video_rels:
        stem = _video_stem(rel.split("/")[-1])
        c_stem = canon_title(stem)
        scored = []
        for cand in cands:
            if stem == cand["title"]:
                rank, kind, score = 4, "exact", 1.0
            elif c_stem == cand["canon"]:
                rank, kind, score = 3, "normalised", 1.0
            elif f" {cand['canon']} " in f" {c_stem} ":
                rank, kind, score = 2, "fuzzy", len(cand["canon"]) / max(1, len(c_stem))
            else:
                ratio = difflib.SequenceMatcher(None, c_stem, cand["canon"]).ratio()
                rank, kind, score = (1, "fuzzy", ratio) if ratio >= 0.6 else (0, None, ratio)
            if rank:
                scored.append((rank, score, kind, cand))
        scored.sort(key=lambda x: (-x[0], -x[1]))
        if not scored:
            notes.append(f"[videos] {rel}: no Contents title matches {stem!r}")
            continue
        rank, score, kind, best = scored[0]
        if len(scored) > 1 and scored[1][0] == rank and abs(scored[1][1] - score) < 0.05:
            notes.append(f"[videos] {rel}: ambiguous between {best['title']!r} and {scored[1][3]['title']!r}")
        base = {4: "high", 3: "high", 2: "medium", 1: "low"}[rank]
        folder_ok = _folder_section(rel) == best["section"]
        folder_chapter = re.search(r"Chapter (\d+)", rel.split("/")[0])
        chapter_ok = folder_chapter is None or int(folder_chapter.group(1)) == best["chapter"]
        order = ["low", "medium", "high"]
        level = order.index(base)
        if rank <= 2 and folder_ok and chapter_ok:
            level = min(2, level + 1)
        if not folder_ok or not chapter_ok:
            level = max(0, level - 1)
            notes.append(f"[videos] {rel}: sits in folder section {_folder_section(rel)!r} / chapter folder "
                         f"{folder_chapter.group(1) if folder_chapter else None} but matches Contents "
                         f"{best['section']!r} of chapter {best['chapter']}")
        used[(best["chapter"], best["section"], best["position"])].append(rel)
        out.append(OrderedDict([
            ("rel_path", rel), ("matched_title", best["title"]), ("chapter", best["chapter"]), ("topic_no", None),
            ("how_matched", kind), ("confidence", order[level]), ("section", best["section"]),
            ("position", best["position"]), ("file_title", stem), ("folder_section_agrees", folder_ok)]))
    for key, rels in used.items():
        if len(rels) > 1:
            notes.append(f"[videos] Contents title Ch{key[0]} {key[1]} #{key[2]} claimed by several files: {rels}")
    return out, notes


def _title_guess(rel: str, kind: str, chapters: list[dict], plans_by_code: dict, tlm: dict) -> str:
    name = rel.split("/")[-1]
    ch_title = {c["chapter"]: c["title"] for c in chapters}
    if kind == "textbook":
        return "Water - Level 4 Integrated Studies: Science & Humanities (textbook, 2nd edition 2026)"
    if kind == "lesson_plan":
        m = PLAN_FILE_RE.match(name)
        plan = plans_by_code.get(m.group(1)) if m else None
        return f"{plan['title_line_raw']} (lesson plan)" if plan and plan["title_line_raw"] else name
    if kind == "supporting_scheme_pdf":
        return "Supporting schemes SS1-SS4, one image-only page each (concept-map posters)"
    if kind == "tlm_pdf":
        if name == "G4 VC water.pdf":
            return "Vocabulary flashcards, duplex print layout (terms on odd pages, definitions on even pages)"
        if name == "G4_WATER_OBS.pdf":
            nums = [e["number"] for e in tlm["obs"]]
            return f"Observation sheets G4_WATER_EO_OBS_{compress_numbers(nums)} (one per page)"
        if name == "STC_EO_WATER_G4.pdf":
            nums = [e["number"] for e in tlm["stc"]]
            return f"Student task cards G4_WATER_EO_STC_{compress_numbers(nums)} (EO activities)"
        if name == "G4 Water_STEM.pdf":
            codes = ", ".join(e["code"] for e in tlm["stem"] if e["code"])
            return f"STEM cards and data-collection sheet ({codes})"
    if kind == "poster":
        n = int(re.search(r"SS(\d)", name).group(1))
        return f"SS{n} supporting-scheme poster '{POSTER_HEADLINE.get(n, '?')}' (chapter {n})"
    if kind == "video":
        if rel.startswith("SS Videos/"):
            n = int(re.search(r"Ch(\d)", name).group(1))
            return f"Chapter {n} supporting-scheme video ({ch_title.get(n, '?')})"
        return _video_stem(name)
    return name


def _rights_note(kind: str, source: str, rel: str) -> str:
    if source == "third_party_youtube":
        extra = " Filename credits 'Balsher Singh Sidhu'." if "Balsher Singh Sidhu" in rel else ""
        return ("Third-party YouTube download (1080p), not publisher-made; channel/URL is not recorded in the file."
                " Link to the original with attribution; do not re-host or redistribute." + extra)
    if kind == "textbook":
        return ("Publisher textbook, (c) 2025-2026 Marina Avakian & the HES Research and Development Team "
                "(Holistic Education System Program). All rights reserved; reproduction or distribution needs the "
                "publisher's prior written permission (copyright page, p2).")
    return ("Publisher-supplied programme material (Holistic Education System Program). The file carries no licence "
            "text; treat as all rights reserved and confirm hosting rights before any public upload.")


def _empty_dirs(src: Path) -> list[str]:
    out = []
    for d in sorted(p for p in src.rglob("*") if p.is_dir()):
        if not any(f.is_file() for f in d.rglob("*")):
            out.append(rel_posix(d, src))
    return out


def parse_resources(src: Path, plans: dict | None = None, hash_files: bool = True) -> dict:
    src = Path(src)
    tb = parse_textbook(src)
    tlm = parse_tlm_pdfs(src)
    if plans is None:
        plans = parse_lesson_plans(src)
    plans_by_code = {p["code"]: p for p in plans["plans"]}
    chapters = tb["chapters"]
    anomalies = list(tb["anomalies"]) + list(tlm["anomalies"])

    # ---- file inventory
    files = []
    for path in sorted((p for p in src.rglob("*") if p.is_file()), key=lambda p: rel_posix(p, src)):
        rel = rel_posix(path, src)
        kind, source = classify_file(rel)
        info = {"pages": None, "width": None, "height": None, "duration_s": None, "has_audio": None}
        suffix = path.suffix.casefold()
        if suffix == ".pdf":
            info.update(probe_pdf(path))
        elif suffix == ".png":
            info.update(probe_png(path))
        elif suffix == ".mp4":
            info.update(probe_video(path))
        chapter = None
        if kind == "lesson_plan":
            m = PLAN_FILE_RE.match(path.name)
            chapter = plans_by_code[m.group(1)]["chapter"] if m and m.group(1) in plans_by_code else None
        elif kind == "poster":
            chapter = int(re.search(r"SS(\d)", path.name).group(1))
        elif kind == "video":
            m = re.search(r"Ch(\d)", path.name) if rel.startswith("SS Videos/") else re.search(r"Chapter (\d+)", rel)
            chapter = int(m.group(1)) if m else None
        files.append(OrderedDict([
            ("rel_path", rel), ("kind", kind), ("bytes", path.stat().st_size),
            ("sha256", sha256_file(path) if hash_files else None), ("pages", info["pages"]),
            ("width", info["width"]), ("height", info["height"]), ("duration_s", info["duration_s"]),
            ("has_audio", info["has_audio"]), ("source", source), ("chapter", chapter), ("topic_no", None),
            ("topic_title", None), ("title_guess", _title_guess(rel, kind, chapters, plans_by_code, tlm)),
            ("rights_note", _rights_note(kind, source, rel))]))
        if kind == "other":
            anomalies.append(f"[files] {rel}: not recognised as any expected kind of file")
    for d in _empty_dirs(src):
        anomalies.append(f"[files] folder {d!r} is empty")

    # ---- Contents map: chapter-level cells replicated on each topic row, flagged as such
    contents_chapters, contents_map = [], []
    for ch in chapters:
        op = ch["opener"]
        contents_chapters.append(OrderedDict([
            ("chapter", ch["chapter"]), ("title", ch["title"]), ("contents_page", ch["contents_page"]),
            ("opener_page", op["page"] if op else None),
            ("topics", [OrderedDict([("topic_no", t["topic_no"]), ("title", t["title"]), ("page", t["page"])])
                        for t in ch["topics"]]),
            ("exploration", ch["exploration"]), ("exploration_eo", ch["exploration_eo"]),
            ("supporting_scheme", ch["supporting_scheme"]),
            ("supporting_scheme_connections", ch["supporting_scheme_connections"]),
            ("concept_videos", ch["concept_videos"]), ("morning_circle_videos", ch["morning_circle_videos"]),
            ("sustainable_cities_videos", ch["sustainable_cities_videos"]),
            ("opener", OrderedDict([
                ("concept_videos", op["sections"].get("concept_videos", [])),
                ("morning_circle_videos", op["sections"].get("morning_circle_videos", [])),
                ("sustainable_cities_videos", op["sections"].get("sustainable_cities_videos", [])),
                ("supporting_scheme_videos_heading_printed", "supporting_scheme_videos" in op["headings"]),
                ("supporting_scheme_videos_titles", op["sections"].get("supporting_scheme_videos", [])),
                ("headings", op["headings"])]) if op else None)]))
        for t in ch["topics"]:
            contents_map.append(OrderedDict([
                ("chapter", ch["chapter"]), ("topic_no", t["topic_no"]), ("topic_title", t["title"]),
                ("page", t["page"]), ("chapter_title", ch["title"]),
                ("concept_videos", list(ch["concept_videos"])),
                ("morning_circle_videos", list(ch["morning_circle_videos"])),
                ("sustainable_cities_videos", list(ch["sustainable_cities_videos"])),
                ("supporting_scheme", ch["supporting_scheme"]),
                ("supporting_scheme_connections", list(ch["supporting_scheme_connections"])),
                ("exploration", list(ch["exploration"])),
                ("chapter_level_fields", list(CHAPTER_LEVEL_FIELDS))]))
    anomalies.insert(0, "[contents] the Contents table assigns exploration items, supporting-scheme labels and ALL "
                        "video lists to a whole chapter (merged cells spanning its 4 topic rows), not to individual "
                        "topics; contents_map repeats them on every topic row of the chapter and marks them in "
                        "chapter_level_fields. Only topic title and page are per topic.")
    ss_opener = [c["chapter"] for c in chapters if c["opener"] and "supporting_scheme_videos" in c["opener"]["headings"]
                 and not c["opener"]["sections"].get("supporting_scheme_videos")]
    if ss_opener:
        anomalies.append(f"[opener] chapters {ss_opener}: the opener prints a 'Supporting scheme videos' heading with no "
                         f"titles under it; the 4 files in 'SS Videos' (G4 Ch1-Ch4.mp4) are the only candidates")

    # ---- videos <-> Contents titles
    video_rels = [f["rel_path"] for f in files if f["kind"] == "video" and f["source"] == "third_party_youtube"]
    video_to_contents, video_notes = match_videos(video_rels, chapters)
    anomalies.extend(video_notes)

    # ---- things referenced but not supplied
    missing: list[str] = []
    listed = [(ch["chapter"], key, pos, title) for ch in chapters for key, _ in VIDEO_SECTIONS
              for pos, title in enumerate(ch[key], 1)]
    matched = {(m["chapter"], m["section"], m["position"]) for m in video_to_contents}
    absent = [x for x in listed if (x[0], x[1], x[2]) not in matched]
    per_ch = defaultdict(int)
    for x in absent:
        per_ch[x[0]] += 1
    missing.append(f"{len(absent)} of the {len(listed)} videos listed in the Contents table are not supplied "
                   f"(" + ", ".join(f"Ch{c}: {per_ch.get(c, 0)} of {sum(1 for x in listed if x[0] == c)}"
                                    for c in sorted({x[0] for x in listed})) +
                   f"); the only video folder is 'G4 Water Chapter 1 Videos' ({len(video_to_contents)} files)")
    for ch_no, key, pos, title in absent:
        missing.append(f"video not supplied: Ch{ch_no} {VIDEO_SECTION_LABEL[key]} #{pos} '{title}'")
    plan_codes = set(plans_by_code)
    for box in tb["eo_boxes"]:
        if box["code"] not in plan_codes:
            missing.append(f"lesson plan {box['code']} '{box['title']}' (textbook p{box['page']}, EO label "
                           f"'{box['label']}', listed in the Contents exploration column) - no plan supplied "
                           f"(the 11 supplied are {', '.join(sorted(plan_codes, key=plan_sort_key))})")
    supplied = {"OBS": {e["number"] for e in tlm["obs"]}, "STC": {e["number"] for e in tlm["stc"]}}
    kinds = {"observation_sheet": ("OBS", "Observation sheet", OBS_PDF), "student_task_card": ("STC", "Student task card", STC_PDF),
             "data_sheet": ("DS", "Data sheet", None)}
    for box in tb["eo_boxes"]:
        for field, code in box["codes"].items():
            if not code:
                continue
            short, label, pdf = kinds[field]
            number = int(re.search(r"_(\d+)$", code).group(1))
            if short == "DS" or number not in supplied[short]:
                where = (f"{pdf} holds {short}_{compress_numbers(supplied[short])}" if pdf
                         else "no data-sheet file is in the package")
                missing.append(f"{code} ({label} for {box['code']} '{box['title']}', textbook p{box['page']}) is not "
                               f"supplied: {where}")
    for code, plan in sorted(plans_by_code.items(), key=lambda kv: plan_sort_key(kv[0])):
        if not isinstance(plan["tlms"], list):
            continue
        for row in plan["tlms"]:
            kind_ = row.get("TLM Type", "").casefold()
            if "task card" in kind_:
                have = [e for e in tlm["stc"] if e["plan"] == code]
                kind_label, box_code = "Student Task Card", (plan["textbook_box"] or {}).get("codes", {}).get("student_task_card")
            elif "observation" in kind_:
                have = [e for e in tlm["obs"] if e["plan"] == code]
                kind_label, box_code = "Observation Sheet", (plan["textbook_box"] or {}).get("codes", {}).get("observation_sheet")
            else:
                have, kind_label, box_code = [], row.get("TLM Type", "").strip(), None
            if not have:
                printed = f"textbook prints {box_code}" if box_code else "the textbook box prints no code for it"
                missing.append(f"plan {code} TLMs row '{kind_label}' has no supplied file ({printed})")
    n_docs = sum(len(p["teacher_support"]) for p in plans_by_code.values() if isinstance(p["teacher_support"], list))
    doc_names = sorted({r["Documents"] for p in plans_by_code.values() if isinstance(p["teacher_support"], list)
                        for r in p["teacher_support"]})
    missing.append(f"Teacher Support Resources: every one of the {len(plans_by_code)} lesson plans lists "
                   f"{', '.join(repr(n) for n in doc_names)} ({n_docs} rows); every Link cell is blank and none of these "
                   f"documents is in the package")
    missing.append("legend on textbook p6 names 'Exploration and observation video' and 'Read along video' types "
                   "(sample marker 'Water_VID'); no title for either appears in the Contents table or any plan, and "
                   "none was supplied")
    missing.append("textbook p7 'Introduction and choosing the location of the sustainable city' refers to a data sheet "
                   "and guiding questions with no code printed; none was supplied (only the project videos)")

    anomalies.sort(key=lambda a: (re.match(r"\[(\w+)", a).group(1) if a.startswith("[") else "", a))
    eo_boxes = []
    for box in tb["eo_boxes"]:
        eo_boxes.append(OrderedDict([
            ("code", box["code"]), ("title", box["title"]), ("page", box["page"]), ("chapter", box["chapter"]),
            ("box_label", box["label"]), ("codes", box["codes"]), ("topic_no_by_page", box["topic_no_by_page"]),
            ("topic_no_by_layout", box["topic_no_by_layout"]), ("has_lesson_plan", box["code"] in plan_codes)]))
    return OrderedDict([
        ("source_dir", str(src)), ("files", files), ("contents_map", contents_map),
        ("video_to_contents", video_to_contents), ("missing", missing),
        ("contents_chapters", contents_chapters), ("eo_boxes", eo_boxes),
        ("tlm_inventory", OrderedDict([("obs", tlm["obs"]), ("stc", tlm["stc"]), ("stem", tlm["stem"])])),
        ("anomalies", anomalies)])


def check_resources(data: dict) -> list[str]:
    fails = []
    kinds: dict = defaultdict(int)
    for f in data["files"]:
        kinds[f["kind"]] += 1
        if f["sha256"] is None or not re.fullmatch(r"[0-9a-f]{64}", f["sha256"]):
            fails.append(f"resources: {f['rel_path']} has no valid sha256")
    if dict(kinds) != EXPECTED_FILE_KINDS:
        fails.append(f"resources: file kinds {dict(sorted(kinds.items()))} != expected {EXPECTED_FILE_KINDS}")
    cm = data["contents_map"]
    if len(cm) != 16:
        fails.append(f"resources: contents_map has {len(cm)} topics, expected 16")
    for ch_no, topics in EXPECTED_TOPICS.items():
        got = [(r["topic_title"], r["page"]) for r in cm if r["chapter"] == ch_no]
        if got != topics:
            fails.append(f"resources: Ch{ch_no} Contents topics {got} != brief {topics}")
    n_third = sum(1 for f in data["files"] if f["source"] == "third_party_youtube")
    if len(data["video_to_contents"]) != n_third:
        fails.append(f"resources: only {len(data['video_to_contents'])} of {n_third} third-party videos matched a Contents title")
    for m in data["video_to_contents"]:
        if m["confidence"] == "low":
            fails.append(f"resources: low-confidence video match {m['rel_path']} -> {m['matched_title']!r}")
    for f in data["files"]:
        if f["kind"] == "video" and (f["duration_s"] is None or f["width"] is None or f["has_audio"] is None):
            fails.append(f"resources: video {f['rel_path']} was not probed (duration/size/audio missing)")
    for ch in data["contents_chapters"]:
        # Contents vs chapter-opener wording differences are the book's own
        # inconsistencies; they are recorded in data["anomalies"], not failures.
        if ch["opener_page"] != EXPECTED_OPENER_PAGES.get(ch["chapter"]):
            fails.append(f"resources: Ch{ch['chapter']} opener on p{ch['opener_page']}, expected p{EXPECTED_OPENER_PAGES.get(ch['chapter'])}")
    return fails


# --------------------------------------------------------------------------- command line
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Parse the Grade-4 Water unit package into JSON (offline, read-only on the source).")
    ap.add_argument("--src", type=Path, default=DEFAULT_SRC, help="source folder (default: %(default)s)")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT, help="output folder (default: %(default)s)")
    ap.add_argument("--lesson-plans", action="store_true", help="write lesson_plans.json")
    ap.add_argument("--vocabulary", action="store_true", help="write vocabulary.json")
    ap.add_argument("--resources", action="store_true", help="write resources.json")
    ap.add_argument("--all", action="store_true", help="all three")
    ap.add_argument("--check", action="store_true",
                    help="verify parser integrity (exit 1 on a failure). Alone: parses in memory and writes "
                         "nothing. With --all / --lesson-plans / ...: those files are written first, then checked. "
                         "Defects in the publisher's files are reported, never failures")
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    parts = [name for name, on in (("lesson-plans", args.lesson_plans), ("vocabulary", args.vocabulary),
                                    ("resources", args.resources)) if on or args.all]
    if not parts and not args.check:
        ap.print_help()
        return 2
    src = args.src
    if not src.is_dir():
        print(f"source folder not found: {src}")
        return 2
    write = bool(parts)
    if not parts:
        parts = ["lesson-plans", "vocabulary", "resources"]
    results: dict[str, dict] = {}
    if "lesson-plans" in parts or "resources" in parts:
        results["lesson-plans"] = parse_lesson_plans(src)
    if "vocabulary" in parts:
        results["vocabulary"] = parse_vocabulary(src)
    if "resources" in parts:
        results["resources"] = parse_resources(src, plans=results["lesson-plans"])
    names = {"lesson-plans": "lesson_plans.json", "vocabulary": "vocabulary.json", "resources": "resources.json"}
    if write:
        for part in parts:
            target = args.out / names[part]
            write_json(target, results[part])
            data = results[part]
            if part == "lesson-plans":
                print(f"wrote {target}  ({len(data['plans'])} plans, {len(data['anomalies'])} cross-plan anomalies)")
            elif part == "vocabulary":
                print(f"wrote {target}  ({data['count']} paired cards of {data['terms_found']} terms / "
                      f"{data['definition_cards_found']} definition cards; {len(data['unpaired_terms'])} unpaired term(s))")
            else:
                print(f"wrote {target}  ({len(data['files'])} files, {len(data['contents_map'])} topics, "
                      f"{len(data['video_to_contents'])} video matches, {len(data['missing'])} missing items, "
                      f"{len(data['anomalies'])} anomalies)")
    if args.check:
        fails: list[str] = []
        if "lesson-plans" in parts:
            fails += check_lesson_plans(results["lesson-plans"])
        if "vocabulary" in parts:
            fails += check_vocabulary(results["vocabulary"])
        if "resources" in parts:
            fails += check_resources(results["resources"])
        defects = source_defects(results.get("vocabulary"))
        if "resources" in parts:
            defects += [a for a in results["resources"]["anomalies"]]
        if "lesson-plans" in parts:
            defects += [a for a in results["lesson-plans"]["anomalies"]]
        if fails:
            print(f"CHECK FAILED ({len(fails)} problem(s)):")
            for line in fails:
                print("  -", line)
            return 1
        print("CHECK PASSED (parser integrity)")
        print(f"{len(defects)} source defect(s) recorded in the JSON files for the publisher - not failures:")
        for line in defects:
            print("  *", line[:200])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
