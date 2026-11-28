"""Host the Grade 4 'Water' unit's resources in the ERP's EXISTING tables.

    python -m scripts.ingest_unit_resources build                          # offline: split TLM PDFs, hash files, write the plan
    python -m scripts.ingest_unit_resources check                          # read-only: chapter ids, what already exists
    python -m scripts.ingest_unit_resources apply --kinds all --confirm-live
    python -m scripts.ingest_unit_resources youtube --links FILE --confirm-live   # third-party videos, as draft links
    python -m scripts.ingest_unit_resources rollback data/cambridge_g4_water/rollback/ingest_<stamp>.json [--delete-objects]

What goes where (all rows: tenant 341, the chapter's standard/subject/grade, syear 2026, show_hide 1):
  videos      4 publisher videos      -> Spaces object + content_master (Recorded Videos), one per chapter
  posters     4 supporting posters    -> Spaces object + content_master (Classroom Presentation), one per chapter
  tlm         task cards, observation sheets (split per chapter from the publisher PDFs with pypdf), the
              STEM/data sheets and the vocabulary-card PDF (whole unit, filed under chapter 1)
              -> Spaces object + content_master (Classroom Activity / Worksheet / Revision Notes)
  flashcards  27 vocabulary cards     -> lms_flashcard
  lessonplans 11 lesson plans         -> lms_lesson_plan (ONE header per chapter, topic NULL: every reader shows
                                         one header per chapter) + lms_lessonplan_dayswise (one day per lesson)
  chapters    availability/show_hide  -> the 4 chapter_master rows this unit created (NULL -> 1)
  youtube     the 7 third-party videos -> pal_concept_video, status 'draft', LINKED to the original with
                                         attribution - never re-hosted; a person approves them in PAL.

Rules this tool keeps:
  * dry-run by default; `apply` and `youtube` need --confirm-live; `build`/`check` never write;
  * no unique key exists on content_master / lms_flashcard / lms_lesson_plan, so every row is looked up first
    (by chapter + file name / title / chapter) and an existing one is skipped, never duplicated;
  * each kind is one transaction; the rollback file (every id written, every object uploaded) is written BEFORE
    the commit, so a crash cannot lose track of what was written;
  * the files are public-read in the Spaces bucket the ERP already uses; the third-party videos are NOT uploaded;
  * credentials are read from the Laravel .env and the backend settings and are never printed.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

DATA = BACKEND / "data" / "cambridge_g4_water"
ROLLBACK_DIR = DATA / "rollback"
DEFAULT_WORK = Path(r"C:\Users\MILAN\Downloads\g4_water_upload")

TENANT, GRADE_ID, STANDARD_ID, SUBJECT_ID, SYEAR = 341, 1087, 4258, 48385, 2026
EXTRACTION_BY_CHAPTER = {1: 858, 2: 859, 3: 860, 4: 861}
FILE_FOLDER = "/lms_content_file"
BUCKET_PREFIX = "public/lms_content_file/"
CDN_BASE = "https://s3-triz.fra1.cdn.digitaloceanspaces.com/"
SOURCE_LABEL = "HES publisher material"            # content_master.source is varchar(50)
PROFILE = "Admin"                                   # content_master.user_profile_name is varchar(10)
PUBLISHER_NOTE = "Publisher material from the Holistic Education System programme (Anand Niketan International)."

# Read off the four posters themselves (SS1-SS4), not guessed.
POSTER_TITLES = {1: "Global Water Resources", 2: "Properties of water in different states",
                 3: "Water and Climate", 4: "Life in Water"}

CONTENT_TYPES = {"mp4": "video/mp4", "png": "image/png", "pdf": "application/pdf"}

# The publisher's card for 'rainwater harvesting' prints the 'surface tension' definition on its back. The user's
# decision: use the book's own words, labelled with where they come from.
RAINWATER_CARD = {
    "term": "rainwater harvesting",
    "definition": ("Collecting rainwater for later use in dry seasons.\n"
                   "(Source: textbook, Chapter 3, section 3.3. The printed vocabulary card repeats the "
                   "definition of \u201csurface tension\u201d, so this one is taken from the book.)"),
    "chapter": 3,
}

LESSON_HEADER_TAG = "Exploration and Observation (EO)"   # lms_lesson_plan.tagmetatag is varchar(50)


class Refused(Exception):
    """A rule was broken; nothing was written."""


# ---------------------------------------------------------------------------------------------------------------
# small pure helpers
# ---------------------------------------------------------------------------------------------------------------

def slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def esc(value: Any) -> str:
    return html.escape(str(value if value is not None else "").strip(), quote=False)


def plain(value: Any) -> str:
    """For PLAIN-TEXT columns (a title shown as text): keep '&' and quotes as written, but never let a '<' or '>'
    from a source file reach a reader that prints the column raw."""
    return str(value if value is not None else "").strip().replace("<", "&lt;").replace(">", "&gt;")


def lines_html(text: str) -> str:
    return "<br>".join(esc(line) for line in str(text or "").splitlines() if line.strip())


def ul(items: list[str]) -> str:
    return "<ul>" + "".join(f"<li>{i}</li>" for i in items) + "</ul>" if items else ""


def ol(items: list[str]) -> str:
    return "<ol>" + "".join(f"<li>{i}</li>" for i in items) + "</ol>" if items else ""


def duration_label(seconds: float | None) -> str:
    if not seconds:
        return ""
    total = int(round(seconds))
    return f"{total // 60}:{total % 60:02d}"


# ---------------------------------------------------------------------------------------------------------------
# the plan (pure: reads the parsed JSON and the source files; no database, no network)
# ---------------------------------------------------------------------------------------------------------------

def _chapter_titles(res: dict) -> dict[int, str]:
    return {int(c["chapter"]): c["title"] for c in res["contents_chapters"]}


def _plan_chapter(plans: list[dict]) -> dict[str, int]:
    return {p["code"]: int(p["chapter"]) for p in plans}


def _plan_title(plans: list[dict]) -> dict[str, str]:
    return {p["code"]: p["title"] for p in plans}


def _pages_for(inventory: list[dict], chapter_of_plan: dict[str, int], chapter: int) -> tuple[list[int], list[dict]]:
    """Pages (1-based, in book order) and entries of one TLM family that belong to a chapter."""
    entries = [e for e in inventory if chapter_of_plan.get(e["plan"]) == chapter]
    pages = [pg for e in entries for pg in e["pages"]]
    return pages, entries


def split_pdf(source: Path, pages: list[int], target: Path) -> None:
    """pypdf page extraction (a verification-grade reader, not an extractor: the pages are copied untouched)."""
    from pypdf import PdfReader, PdfWriter

    reader, writer = PdfReader(str(source)), PdfWriter()
    for number in pages:
        writer.add_page(reader.pages[number - 1])
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("wb") as handle:
        writer.write(handle)


def _content_item(*, kind: str, chapter: int, title: str, description: str, category: str, path: Path,
                  slug: str, sort_order: int) -> dict:
    ext = path.suffix.lower().lstrip(".")
    sha = sha256_file(path)
    filename = f"g4-water-ch{chapter}-{slug}-{sha[:8]}.{ext}"
    return {
        "kind": kind, "chapter": chapter, "title": title[:250], "description": description,
        "category": category, "file_type": ext, "local_path": str(path), "filename": filename,
        "bucket_key": BUCKET_PREFIX + filename, "url": CDN_BASE + BUCKET_PREFIX + filename,
        "size": path.stat().st_size, "sha256": sha, "content_type": CONTENT_TYPES[ext], "sort_order": sort_order,
    }


def build_content(res: dict, plans: list[dict], work_dir: Path) -> list[dict]:
    source_dir = Path(res["source_dir"])
    titles = _chapter_titles(res)
    chapter_of_plan, plan_title = _plan_chapter(plans), _plan_title(plans)
    by_rel = {f["rel_path"]: f for f in res["files"]}
    items: list[dict] = []

    for n in (1, 2, 3, 4):                                                       # publisher videos
        rel = f"SS Videos/G4 Ch{n}.mp4"
        f = by_rel[rel]
        items.append(_content_item(
            kind="video", chapter=n, path=source_dir / rel, slug="supporting-scheme-video", sort_order=1,
            title=f"G4 Water Chapter {n}: supporting scheme video",
            description=(f"Supporting scheme video for Chapter {n}, {titles[n]} ({duration_label(f.get('duration_s'))} min). "
                         f"{PUBLISHER_NOTE}"),
            category="Recorded Videos"))

    for n in (1, 2, 3, 4):                                                       # posters
        rel = f"SS Images/G4 SS{n}.png"
        items.append(_content_item(
            kind="poster", chapter=n, path=source_dir / rel, slug=f"poster-ss{n}-{slugify(POSTER_TITLES[n])}"[:60],
            sort_order=2, title=f"G4 Water Chapter {n}: poster SS{n}, {POSTER_TITLES[n]}",
            description=f"Supporting scheme poster SS{n}, {POSTER_TITLES[n]}, for Chapter {n}. {PUBLISHER_NOTE}",
            category="Classroom Presentation"))

    inv = res["tlm_inventory"]
    stc_pdf, obs_pdf = source_dir / "TLMs/STC_EO_WATER_G4.pdf", source_dir / "TLMs/G4_WATER_OBS.pdf"
    for n in (1, 2, 3, 4):                                                       # task cards + observation sheets, per chapter
        for family, kind, label, slug, category, source, sort_order in (
                ("stc", "tlm_stc", "Student task cards", "student-task-cards", "Classroom Activity", stc_pdf, 3),
                ("obs", "tlm_obs", "Observation sheets", "observation-sheets", "Worksheet", obs_pdf, 4)):
            pages, entries = _pages_for(inv[family], chapter_of_plan, n)
            if not entries:
                continue
            target = work_dir / f"g4-water-ch{n}-{slug}.pdf"
            split_pdf(source, pages, target)
            plan_codes = ", ".join(e["plan"] for e in entries)
            listing = "; ".join(f"{e['code']} for {e['plan']} ({plan_title[e['plan']]})" for e in entries)
            items.append(_content_item(
                kind=kind, chapter=n, path=target, slug=slug, sort_order=sort_order,
                title=f"G4 Water Chapter {n}: {label} ({plan_codes})",
                description=f"{label} for the Chapter {n} activities: {listing}. {PUBLISHER_NOTE}",
                category=category))

    items.append(_content_item(                                                  # whole-unit PDFs, filed under chapter 1
        kind="tlm_stem", chapter=1, path=source_dir / "TLMs/G4 Water_STEM.pdf", slug="unit-stem-and-data-sheets",
        sort_order=5, title="G4 Water (whole unit): data collection and STEM sheets",
        description=f"Data collection sheet, data collection sheet (DCS) and STEM sheet used across the unit. {PUBLISHER_NOTE}",
        category="Classroom Activity"))
    items.append(_content_item(
        kind="tlm_vc", chapter=1, path=source_dir / "TLMs/G4 VC water.pdf", slug="unit-vocabulary-cards",
        sort_order=6, title="G4 Water (whole unit): vocabulary cards for printing",
        description=("Vocabulary cards for all four chapters, laid out for double-sided printing (terms on the odd pages, "
                     f"definitions on the even pages). {PUBLISHER_NOTE}"),
        category="Revision Notes"))
    return items


def build_flashcards(vocab: dict) -> list[dict]:
    cards = [{"chapter": int(c["chapter"]), "term": c["term"], "definition": c["definition"]} for c in vocab["cards"]]
    cards.append(dict(RAINWATER_CARD))
    return cards


def _tlm_codes(plan: dict) -> list[str]:
    codes = (plan.get("textbook_box") or {}).get("codes") or {}
    return [v for v in (codes.get("student_task_card"), codes.get("observation_sheet"), codes.get("data_sheet")) if v]


def lesson_day(plan: dict, day: int, *, repeats: str | None) -> dict:
    """One lms_lessonplan_dayswise row from one parsed lesson plan."""
    steps = plan["structure"]
    box = plan.get("textbook_box") or {}
    meta = (f"<p><strong>Lesson type:</strong> {esc(plan['lesson_type'])} "
            f"<strong>Priority:</strong> {esc(plan['priority'])} ({esc(plan['priority_label'])}). "
            f"<strong>Textbook:</strong> page {esc(plan['textbook_page'])}, the \u201c{esc(box.get('box_label') or 'Exploration')}\u201d box. "
            f"<em>{esc(plan.get('header_line'))}</em></p>")
    tlm_rows = [f"{esc(t.get('TLM Type'))}"
                + (f", {esc(t.get('Quantity'))}" if t.get("Quantity") else "")
                + (f" ({esc(t.get('Comments'))})" if t.get("Comments") else "") for t in plan["tlms"]]
    codes = _tlm_codes(plan)
    support = [esc(s.get("Documents")) for s in plan["teacher_support"] if s.get("Documents")]
    during = [meta]
    if tlm_rows:
        during.append("<p><strong>Teaching-learning materials</strong>" + (f" ({esc(', '.join(codes))})" if codes else "") + "</p>" + ul(tlm_rows))
    if support:
        during.append("<p><strong>Teacher support resources</strong> (the publisher left every link blank)</p>" + ul(support))
    if plan["notes_for_teachers"]:
        during.append("<p><strong>Notes for teachers</strong></p>" + ul([esc(n) for n in plan["notes_for_teachers"]]))
    if plan["precautions"]:
        during.append("<p><strong>Precautions</strong></p>"
                      + ul([f"<strong>{esc(p['label'])}:</strong> {esc(p['text'])}" for p in plan["precautions"]]))
    if repeats:
        during.append(f"<p><em>Note: in the publisher's file the learning outcomes, materials, precautions and TLMs of this "
                      f"lesson are identical to lesson {esc(repeats)}; only its objective and steps are specific to this lesson.</em></p>")

    materials = []
    for m in plan["materials"]:
        quantity = "; ".join(q for q in (f"per group: {m['qty_per_group']}" if m.get("qty_per_group") else "",
                                         f"per class: {m['qty_per_class']}" if m.get("qty_per_class") else "") if q)
        materials.append(esc(m["material"]) + (f" ({esc(quantity)})" if quantity else ""))

    pedagogy = (f"<p><em>{esc(plan['lesson_type'])} {esc(plan.get('header_line'))}</em></p>"
                + ol([f"{lines_html(s['text'])} <em>({esc(s['minutes'])} min)</em>" for s in steps]))
    outcomes = (f"<p>{esc(plan.get('learning_outcome_lead'))}</p>" if plan.get("learning_outcome_lead") else "") \
        + ul([esc(o) for o in plan["learning_outcomes"]])
    return {
        "sub_institute_id": TENANT, "days": day, "topicname": plain(plan["title_line_raw"])[:150],
        "classtime": str(plan["structure_total_minutes"]), "duringcontent": "".join(during),
        "learningobjective": esc(plan["learning_objective"]), "learningoutcome": outcomes,
        "pedagogicalprocess": pedagogy, "resource": ul(materials),
        "closure": f"<p>{lines_html(steps[-1]['text'])}</p>", "lesson_plan_number": f"G4_WATER_{plan['code']}",
    }


def _tlm_note(code: str, present: set[str]) -> str:
    """How a code printed in a textbook box relates to the files actually supplied."""
    if code in present:
        return esc(code)
    alt = code.replace("G3_", "G4_", 1)
    if alt != code and alt in present:
        return f"{esc(code)} (as printed in the textbook box; the supplied file is {esc(alt)})"
    return f"{esc(code)} (not supplied with the programme files)"


def lesson_header(chapter: int, plans: list[dict], present: set[str]) -> dict:
    """The one lms_lesson_plan row of a chapter, composed only from what its lesson plans say."""
    total = sum(int(p["structure_total_minutes"]) for p in plans)
    legend = {"A": "Mandatory", "B": "Recommended", "C": "Optional"}
    focus = [f"<strong>{esc(p['code'])}</strong> {esc(p['title'])} \u2014 {esc(legend.get(p['priority'], p['priority_label']))}, "
             f"{esc(p['lesson_type'].rstrip('.').lower())} (textbook page {esc(p['textbook_page'])})" for p in plans]
    process = [f"<strong>{esc(p['code'])}</strong>: " + " + ".join(str(s["minutes"]) for s in plans[i]["structure"]) + " minutes"
               for i, p in enumerate(plans)]
    materials = "".join(f"<p><strong>{esc(p['code'])}</strong></p>" + ul(
        [esc(m["material"]) for m in p["materials"]]) for p in plans)
    presentation = []
    for p in plans:
        codes = _tlm_codes(p)
        presentation.append(f"<strong>{esc(p['code'])}</strong>: "
                            + ("; ".join(_tlm_note(c, present) for c in codes) if codes else "no task card code in the textbook box"))
    objectives = [f"<strong>{esc(p['code'])}</strong> {esc(p['learning_objective'])}" for p in plans]
    return {
        "sub_institute_id": TENANT, "syear": SYEAR, "standard_id": STANDARD_ID, "subject_id": SUBJECT_ID, "topic_id": None,
        "numberofperiod": len(plans), "teachingtime": str(total),
        "focauspoint": f"<p>{len(plans)} Exploration and Observation lessons of 40 minutes each:</p>" + ul(focus),
        "pedagogicalprocess": "<p>Each lesson has its own four steps; see the lesson-wise plans below. Minutes per step:</p>" + ul(process),
        "resource": materials, "classroompresentation": ul(presentation),
        "classroomdiversity": "<p>The publisher gives no separate classroom-diversity guidance. See the precautions and notes for teachers in each lesson below.</p>",
        "learningobjective": ol(objectives), "tagmetatag": LESSON_HEADER_TAG[:50],
        "lesson_plan_number": f"G4_WATER_CH{chapter}",
    }


def build_lesson_plans(plans: list[dict], tlm_inventory: dict) -> list[dict]:
    present = {e["code"] for fam in ("obs", "stc") for e in tlm_inventory[fam]}
    out = []
    for chapter in (1, 2, 3, 4):
        mine = sorted((p for p in plans if int(p["chapter"]) == chapter), key=lambda p: p["textbook_page"])
        repeats = {"B4": "B3"}
        days = [lesson_day(p, i, repeats=repeats.get(p["code"]) if p["code"] == "B4" else None) for i, p in enumerate(mine, 1)]
        out.append({"chapter": chapter, "header": lesson_header(chapter, mine, present), "days": days,
                    "codes": [p["code"] for p in mine]})
    return out


def build_plan(work_dir: Path = DEFAULT_WORK) -> dict:
    res = json.loads((DATA / "resources.json").read_text(encoding="utf-8"))
    plans = json.loads((DATA / "lesson_plans.json").read_text(encoding="utf-8"))["plans"]
    vocab = json.loads((DATA / "vocabulary.json").read_text(encoding="utf-8"))
    return {
        "content": build_content(res, plans, work_dir),
        "flashcards": build_flashcards(vocab),
        "lesson_plans": build_lesson_plans(plans, res["tlm_inventory"]),
        "chapter_titles": _chapter_titles(res),
    }


# ---------------------------------------------------------------------------------------------------------------
# database + Spaces (the only part that touches anything outside this folder)
# ---------------------------------------------------------------------------------------------------------------

def _secrets() -> list[str]:
    from app.utils.config import settings
    return [s for s in (settings.mariadb_host, settings.mariadb_user, settings.mariadb_password) if s]


def scrub(text: str) -> str:
    for secret in sorted(_secrets(), key=len, reverse=True):
        text = text.replace(secret, "***")
    return text


def connect(readonly: bool):
    import pymysql
    from app.utils.config import settings

    try:
        conn = pymysql.connect(host=settings.mariadb_host, port=int(settings.mariadb_port), user=settings.mariadb_user,
                               password=settings.mariadb_password, database=settings.mariadb_db, charset="utf8mb4",
                               autocommit=False, connect_timeout=20, read_timeout=180, write_timeout=60)
    except Exception as exc:  # noqa: BLE001
        raise SystemExit(f"database unreachable: {type(exc).__name__}: {scrub(str(exc))[:200]}")
    if readonly:
        with conn.cursor() as cur:
            cur.execute("SET SESSION TRANSACTION READ ONLY")
    return conn


def one(cur, sql: str, params: tuple = ()) -> Any:
    cur.execute(sql, params)
    row = cur.fetchone()
    return row[0] if row else None


def resolve_chapters(cur, titles: dict[int, str]) -> dict[int, int]:
    """chapter number -> chapter_master.id, verified against everything that can be verified."""
    found: dict[int, int] = {}
    for number, extraction_id in EXTRACTION_BY_CHAPTER.items():
        cur.execute("SELECT id, chapter_name, sub_institute_id, standard_id, subject_id FROM chapter_master WHERE extraction_id = %s",
                    (extraction_id,))
        rows = cur.fetchall()
        if len(rows) != 1:
            raise Refused(f"extraction {extraction_id} has {len(rows)} chapter_master rows, expected exactly 1")
        cid, name, tenant, standard, subject = rows[0]
        if (tenant, standard, subject) != (TENANT, STANDARD_ID, SUBJECT_ID):
            raise Refused(f"chapter {cid} is tenant/standard/subject {(tenant, standard, subject)}, not {(TENANT, STANDARD_ID, SUBJECT_ID)}")
        if name != titles[number]:
            raise Refused(f"chapter {cid} is named {name!r}, expected {titles[number]!r}")
        found[number] = int(cid)
    return found


def laravel_env() -> dict[str, str]:
    candidates = [Path(os.environ["LARAVEL_ENV"])] if os.environ.get("LARAVEL_ENV") else []
    candidates += [Path(r"D:\next_lms_erp\.env"), Path(r"C:\Users\MILAN\Downloads\next_lms_erp\.env")]
    for path in candidates:
        if path.exists():
            out: dict[str, str] = {}
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, value = line.split("=", 1)
                    out[key.strip()] = value.strip().strip('"').strip("'")
            return out
    raise SystemExit("cannot find the Laravel .env (set LARAVEL_ENV=<path>) - needed only to upload files")


def spaces_client():
    import boto3

    env = laravel_env()
    missing = [k for k in ("DO_SPACES_KEY", "DO_SPACES_SECRET", "DO_SPACES_ENDPOINT", "DO_SPACES_REGION", "DO_SPACES_BUCKET") if not env.get(k)]
    if missing:
        raise SystemExit(f"missing in the Laravel .env: {', '.join(missing)}")
    client = boto3.client("s3", endpoint_url=env["DO_SPACES_ENDPOINT"], region_name=env["DO_SPACES_REGION"],
                          aws_access_key_id=env["DO_SPACES_KEY"], aws_secret_access_key=env["DO_SPACES_SECRET"])
    return client, env["DO_SPACES_BUCKET"]


def upload_object(client, bucket: str, item: dict) -> str:
    """Upload one file (multipart above 32 MB), public-read. Returns 'uploaded' or 'already there'."""
    from boto3.s3.transfer import TransferConfig

    try:
        head = client.head_object(Bucket=bucket, Key=item["bucket_key"])
        if int(head["ContentLength"]) == item["size"]:
            return "already there"
        raise Refused(f"{item['bucket_key']} exists with a different size ({head['ContentLength']} vs {item['size']}); not overwriting")
    except client.exceptions.ClientError as exc:
        if exc.response.get("Error", {}).get("Code") not in ("404", "NoSuchKey", "NotFound"):
            raise
    config = TransferConfig(multipart_threshold=32 << 20, multipart_chunksize=16 << 20, max_concurrency=4)
    client.upload_file(item["local_path"], bucket, item["bucket_key"], Config=config,
                       ExtraArgs={"ACL": "public-read", "ContentType": item["content_type"],
                                  "CacheControl": "public, max-age=31536000"})
    return "uploaded"


def public_ok(item: dict) -> bool:
    """HEAD the public URL: HTTP 200 and the size we uploaded."""
    request = urllib.request.Request(item["url"], method="HEAD")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status == 200 and int(response.headers.get("Content-Length", -1)) == item["size"]
    except Exception:  # noqa: BLE001
        return False


def insert(cur, table: str, row: dict) -> int:
    columns = ", ".join(f"`{c}`" for c in row)
    cur.execute(f"INSERT INTO `{table}` ({columns}) VALUES ({', '.join(['%s'] * len(row))})", list(row.values()))
    return int(cur.lastrowid)


class Ledger:
    """What this run wrote. Saved BEFORE each commit so a crash cannot lose track of it."""

    def __init__(self, path: Path):
        self.path = path
        self.data: dict[str, Any] = {"stamp": time.strftime("%Y%m%d_%H%M%S"), "created": {}, "uploaded": [], "updated": []}

    def add(self, table: str, row_id: int) -> None:
        self.data["created"].setdefault(table, []).append(row_id)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data, indent=2, ensure_ascii=False), encoding="utf-8")


def content_row(item: dict, chapter_id: int) -> dict:
    return {
        "grade_id": GRADE_ID, "standard_id": STANDARD_ID, "subject_id": SUBJECT_ID, "chapter_id": chapter_id,
        "topic_id": None, "concept_id": None, "title": item["title"], "description": item["description"],
        "file_folder": FILE_FOLDER, "filename": item["filename"], "file_type": item["file_type"],
        "file_size": str(item["size"]), "url": item["url"], "sort_order": item["sort_order"], "show_hide": 1,
        "content_category": item["category"], "source": SOURCE_LABEL, "syear": SYEAR, "sub_institute_id": TENANT,
        "user_profile_name": PROFILE,
    }


def apply_content(conn, plan: dict, chapters: dict[int, int], ledger: Ledger, kinds: set[str], upload: bool) -> None:
    wanted = {"videos": {"video"}, "posters": {"poster"}, "tlm": {"tlm_stc", "tlm_obs", "tlm_stem", "tlm_vc"}}
    allowed = set().union(*(wanted[k] for k in kinds if k in wanted)) if kinds & set(wanted) else set()
    items = [i for i in plan["content"] if i["kind"] in allowed]
    if not items:
        return
    client = bucket = None
    cur = conn.cursor()
    todo: list[tuple[dict, int]] = []
    for item in items:                                   # 1. what is not in the database yet (reads only)
        chapter_id = chapters[item["chapter"]]
        exists = one(cur, "SELECT id FROM content_master WHERE sub_institute_id=%s AND chapter_id=%s AND filename=%s",
                     (TENANT, chapter_id, item["filename"]))
        if exists:
            print(f"  skip   content_master {exists}  {item['filename']} (already there)")
            continue
        todo.append((item, chapter_id))
    conn.commit()                                        # end the read snapshot: nothing is held open while files upload

    if upload:                                           # 2. upload first; the slow part never holds a write transaction
        for item, _ in todo:
            if client is None:
                client, bucket = spaces_client()
            state = upload_object(client, bucket, item)
            ledger.data["uploaded"].append({"key": item["bucket_key"], "size": item["size"], "url": item["url"], "state": state})
            ledger.save()
            print(f"  {state:<9} {item['bucket_key']}  ({item['size'] / 1e6:.1f} MB)", flush=True)

    conn.ping(reconnect=True)                            # the server drops an idle connection during a long upload
    for item, chapter_id in todo:                        # 3. then the rows, in one short transaction
        new_id = insert(cur, "content_master", content_row(item, chapter_id))
        ledger.add("content_master", new_id)
        prov_id = insert(cur, "lms_content_provenance", {
            "entity_type": "content", "entity_id": new_id, "owner_sub_institute_id": TENANT, "ownership": "school",
            "authored_by_profile": PROFILE, "authoring_mode": "upload", "generation_source": SOURCE_LABEL,
            "visibility": "tenant", "status": "active", "created_at": dt.datetime.now(), "updated_at": dt.datetime.now()})
        ledger.add("lms_content_provenance", prov_id)
        print(f"  insert   content_master {new_id}  ch{item['chapter']}  {item['category']}  {item['title'][:70]}")
    ledger.save()


def apply_flashcards(conn, plan: dict, chapters: dict[int, int], ledger: Ledger) -> None:
    cur = conn.cursor()
    for card in plan["flashcards"]:
        chapter_id = chapters[card["chapter"]]
        exists = one(cur, "SELECT id FROM lms_flashcard WHERE sub_institute_id=%s AND chapter_id=%s AND title=%s",
                     (TENANT, chapter_id, card["term"]))
        if exists:
            print(f"  skip   lms_flashcard {exists}  {card['term']} (already there)")
            continue
        new_id = insert(cur, "lms_flashcard", {
            "standard_id": STANDARD_ID, "subject_id": SUBJECT_ID, "chapter_id": chapter_id, "topic_id": None,
            "content_id": None, "title": card["term"], "front_text": card["term"], "back_text": card["definition"],
            "status": "1", "sub_institute_id": TENANT, "syear": SYEAR})
        ledger.add("lms_flashcard", new_id)
    ledger.save()
    print(f"  flashcards written: {len(ledger.data['created'].get('lms_flashcard', []))} of {len(plan['flashcards'])}")


def apply_lesson_plans(conn, plan: dict, chapters: dict[int, int], ledger: Ledger) -> None:
    cur = conn.cursor()
    for entry in plan["lesson_plans"]:
        chapter_id = chapters[entry["chapter"]]
        exists = one(cur, "SELECT id FROM lms_lesson_plan WHERE sub_institute_id=%s AND standard_id=%s AND subject_id=%s AND chapter_id=%s",
                     (TENANT, STANDARD_ID, SUBJECT_ID, chapter_id))
        if exists:
            print(f"  skip   lms_lesson_plan {exists}  chapter {entry['chapter']} (a lesson plan already exists; readers show only one per chapter)")
            continue
        header = dict(entry["header"], chapter_id=chapter_id)
        activity_ids = [str(r[0]) for r in _fetch(cur, "SELECT id FROM content_master WHERE sub_institute_id=%s AND chapter_id=%s "
                                                  "AND (filename LIKE %s OR filename LIKE %s) ORDER BY id",
                                                  (TENANT, chapter_id, "%student-task-cards%", "%observation-sheets%"))]
        header["classroomactivity"] = ",".join(activity_ids)[:150] or None       # varchar(150): ids of the chapter's task-card/OBS files
        lpid = insert(cur, "lms_lesson_plan", header)
        ledger.add("lms_lesson_plan", lpid)
        for day in entry["days"]:
            ledger.add("lms_lessonplan_dayswise", insert(cur, "lms_lessonplan_dayswise", dict(day, lpid=lpid)))
        print(f"  insert   lms_lesson_plan {lpid}  chapter {entry['chapter']}  days {len(entry['days'])}  ({', '.join(entry['codes'])})")
    ledger.save()


def apply_chapters_visible(conn, chapters: dict[int, int], ledger: Ledger) -> None:
    cur = conn.cursor()
    for number, chapter_id in chapters.items():
        cur.execute("SELECT availability, show_hide FROM chapter_master WHERE id=%s AND sub_institute_id=%s", (chapter_id, TENANT))
        before = cur.fetchone()
        if before is None:
            raise Refused(f"chapter {chapter_id} not found for tenant {TENANT}")
        if before == (1, 1):
            print(f"  skip   chapter_master {chapter_id}  (already visible)")
            continue
        cur.execute("UPDATE chapter_master SET availability = COALESCE(availability, 1), show_hide = COALESCE(show_hide, 1) "
                    "WHERE id=%s AND sub_institute_id=%s", (chapter_id, TENANT))
        ledger.data["updated"].append({"table": "chapter_master", "id": chapter_id, "before": {"availability": before[0], "show_hide": before[1]}})
        print(f"  update   chapter_master {chapter_id}  availability/show_hide {before} -> visible")
    ledger.save()


def _fetch(cur, sql: str, params: tuple) -> list:
    cur.execute(sql, params)
    return list(cur.fetchall())


# ---------------------------------------------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------------------------------------------

def summarise(plan: dict) -> None:
    print(f"content_master files : {len(plan['content'])}")
    for item in plan["content"]:
        print(f"   ch{item['chapter']} {item['category']:<22} {item['size'] / 1e6:7.2f} MB  {item['filename']}")
    print(f"lms_flashcard cards  : {len(plan['flashcards'])}")
    per_chapter = ", ".join("ch%d: %s" % (p["chapter"], "/".join(p["codes"])) for p in plan["lesson_plans"])
    print(f"lms_lesson_plan      : {len(plan['lesson_plans'])} headers, {sum(len(p['days']) for p in plan['lesson_plans'])} day rows ({per_chapter})")


def cmd_build(args) -> int:
    work = Path(args.work_dir)
    plan = build_plan(work)
    summarise(plan)
    (DATA / "ingest_plan.json").write_text(json.dumps(plan, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    print(f"\nplan -> {DATA / 'ingest_plan.json'}   (split PDFs in {work})")
    return 0


def cmd_check(args) -> int:
    plan = build_plan(Path(args.work_dir))
    summarise(plan)
    conn = connect(readonly=True)
    try:
        cur = conn.cursor()
        chapters = resolve_chapters(cur, plan["chapter_titles"])
        print("\nchapters:", chapters)
        for item in plan["content"]:
            hit = one(cur, "SELECT id FROM content_master WHERE sub_institute_id=%s AND chapter_id=%s AND filename=%s",
                      (TENANT, chapters[item["chapter"]], item["filename"]))
            print(f"   content_master  ch{item['chapter']} {item['kind']:<9} {'EXISTS id ' + str(hit) if hit else 'new'}")
        have = one(cur, "SELECT COUNT(*) FROM lms_flashcard WHERE sub_institute_id=%s AND chapter_id IN %s", (TENANT, tuple(chapters.values())))
        print(f"   lms_flashcard   {have} existing rows in these chapters")
        for entry in plan["lesson_plans"]:
            hit = one(cur, "SELECT id FROM lms_lesson_plan WHERE sub_institute_id=%s AND standard_id=%s AND subject_id=%s AND chapter_id=%s",
                      (TENANT, STANDARD_ID, SUBJECT_ID, chapters[entry["chapter"]]))
            print(f"   lms_lesson_plan ch{entry['chapter']} {'EXISTS id ' + str(hit) if hit else 'new'}")
    finally:
        conn.close()
    print("\ncheck only - nothing written.")
    return 0


def cmd_apply(args) -> int:
    kinds = {"videos", "posters", "tlm", "flashcards", "lessonplans", "chapters"} if "all" in args.kinds else set(args.kinds)
    if not args.confirm_live:
        print("refusing: `apply` writes rows to the shared database and uploads public files; pass --confirm-live to proceed.")
        return 2
    plan = build_plan(Path(args.work_dir))
    conn = connect(readonly=False)
    ledger = Ledger(ROLLBACK_DIR / f"ingest_{time.strftime('%Y%m%d_%H%M%S')}.json")
    try:
        cur = conn.cursor()
        chapters = resolve_chapters(cur, plan["chapter_titles"])
        for kind_group, runner in (
                ({"videos", "posters", "tlm"}, lambda: apply_content(conn, plan, chapters, ledger, kinds, not args.skip_upload)),
                ({"flashcards"}, lambda: apply_flashcards(conn, plan, chapters, ledger)),
                ({"lessonplans"}, lambda: apply_lesson_plans(conn, plan, chapters, ledger)),
                ({"chapters"}, lambda: apply_chapters_visible(conn, chapters, ledger))):
            if kinds & kind_group:
                print(f"\n== {', '.join(sorted(kinds & kind_group))}")
                conn.ping(reconnect=True)
                try:
                    runner()
                    ledger.save()                      # the ids are on disk BEFORE the commit
                    conn.commit()
                except Exception:
                    conn.rollback()
                    ledger.save()
                    raise
        for item in plan["content"]:
            if any(u["key"] == item["bucket_key"] for u in ledger.data["uploaded"]):
                print(f"  public check {'OK ' if public_ok(item) else 'FAILED'} {item['url']}")
    finally:
        conn.close()
    print(f"\nrollback file: {ledger.path}")
    return 0


def cmd_youtube(args) -> int:
    """Register third-party videos as DRAFT pal_concept_video links (never re-hosted). links file: a JSON list of
    {"url","title","channel","concept_name","chapter","duration_seconds"?}; concept_name must match a concept of that chapter."""
    if not args.confirm_live:
        print("refusing: this writes rows to the shared database; pass --confirm-live to proceed.")
        return 2
    links = json.loads(Path(args.links).read_text(encoding="utf-8"))
    conn = connect(readonly=False)
    ledger = Ledger(ROLLBACK_DIR / f"ingest_youtube_{time.strftime('%Y%m%d_%H%M%S')}.json")
    try:
        cur = conn.cursor()
        titles = _chapter_titles(json.loads((DATA / "resources.json").read_text(encoding="utf-8")))
        chapters = resolve_chapters(cur, titles)
        for link in links:
            match = re.search(r"(?:v=|youtu\.be/)([A-Za-z0-9_-]{11})", link["url"])
            if not match:
                raise Refused(f"not a YouTube watch URL: {link['url']}")
            chapter_id = chapters[int(link["chapter"])]
            cur.execute("SELECT id FROM lms_concept WHERE extraction_id=%s AND name=%s AND sub_institute_id=%s",
                        (EXTRACTION_BY_CHAPTER[int(link["chapter"])], link["concept_name"], TENANT))
            concepts = cur.fetchall()
            if len(concepts) != 1:
                raise Refused(f"concept {link['concept_name']!r} of chapter {link['chapter']}: {len(concepts)} matches, expected 1")
            concept_id = int(concepts[0][0])
            exists = one(cur, "SELECT id FROM pal_concept_video WHERE concept_id=%s AND sub_institute_id=%s AND media_url=%s",
                         (concept_id, TENANT, link["url"]))
            if exists:
                print(f"  skip   pal_concept_video {exists}  {link['title'][:60]} (already there)")
                continue
            now = dt.datetime.now()
            new_id = insert(cur, "pal_concept_video", {
                "concept_id": concept_id, "chapter_id": chapter_id, "sub_institute_id": TENANT, "source": "youtube",
                "provider": "youtube", "external_id": match.group(1), "media_url": link["url"], "title": link["title"][:512],
                "description": link.get("description"), "attribution": link["channel"][:191],
                "duration_seconds": link.get("duration_seconds"), "language": "en",
                "match_reason": (link.get("match_reason")
                                 or "supplied with the programme's Chapter 1 video folder; linked to the original, not re-hosted")[:255],
                "quality_status": "draft", "tagged_by": "ai", "created_at": now, "updated_at": now})
            ledger.add("pal_concept_video", new_id)
            print(f"  insert   pal_concept_video {new_id}  concept {concept_id}  {link['title'][:60]}")
        ledger.save()
        conn.commit()
    except Exception:
        conn.rollback()
        ledger.save()
        raise
    finally:
        conn.close()
    print(f"\nrollback file: {ledger.path}")
    return 0


def cmd_rollback(args) -> int:
    data = json.loads(Path(args.file).read_text(encoding="utf-8"))
    conn = connect(readonly=False)
    try:
        cur = conn.cursor()
        created = data.get("created", {})
        guards = {"content_master": "sub_institute_id = %s", "lms_flashcard": "sub_institute_id = %s",
                  "lms_lesson_plan": "sub_institute_id = %s", "lms_lessonplan_dayswise": "sub_institute_id = %s",
                  "pal_concept_video": "sub_institute_id = %s", "lms_content_provenance": "owner_sub_institute_id = %s"}
        for table in ("lms_lessonplan_dayswise", "lms_lesson_plan", "lms_flashcard", "lms_content_provenance",
                      "content_master", "pal_concept_video"):
            ids = created.get(table) or []
            if not ids:
                continue
            cur.execute(f"DELETE FROM `{table}` WHERE id IN %s AND {guards[table]}", (tuple(ids), TENANT))
            print(f"  deleted {cur.rowcount} of {len(ids)} rows from {table}")
        for upd in data.get("updated", []):
            cur.execute("UPDATE chapter_master SET availability = %s, show_hide = %s WHERE id = %s AND sub_institute_id = %s",
                        (upd["before"]["availability"], upd["before"]["show_hide"], upd["id"], TENANT))
            print(f"  restored chapter_master {upd['id']}")
        conn.commit()
    finally:
        conn.close()
    if args.delete_objects:
        client, bucket = spaces_client()
        for up in data.get("uploaded", []):
            if up.get("state") == "uploaded":
                client.delete_object(Bucket=bucket, Key=up["key"])
                print(f"  deleted object {up['key']}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--work-dir", default=str(DEFAULT_WORK), help="where the split TLM PDFs are written")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("build")
    sub.add_parser("check")
    a = sub.add_parser("apply")
    a.add_argument("--kinds", nargs="+", required=True, choices=["all", "videos", "posters", "tlm", "flashcards", "lessonplans", "chapters"])
    a.add_argument("--confirm-live", action="store_true")
    a.add_argument("--skip-upload", action="store_true", help="insert rows only (the objects must already be in the bucket)")
    y = sub.add_parser("youtube")
    y.add_argument("--links", required=True)
    y.add_argument("--confirm-live", action="store_true")
    r = sub.add_parser("rollback")
    r.add_argument("file")
    r.add_argument("--delete-objects", action="store_true")
    args = ap.parse_args()
    try:
        return {"build": cmd_build, "check": cmd_check, "apply": cmd_apply, "youtube": cmd_youtube, "rollback": cmd_rollback}[args.cmd](args)
    except Refused as exc:
        print(f"REFUSED: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
