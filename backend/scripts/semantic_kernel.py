"""Semantic-intelligence 'kernels': the authored content behind the four-agent swarm's replies.

The swarm (app/semantic_intelligence/agents.py) asks four agents, in order, about each TOPIC and expects one
block per concept back. There is no provider credit, so the replies are written by an assistant. Writing four
deeply nested JSON documents per topic by hand invites inconsistency (references that do not match, Bloom
scores that do not sum, mark schemes of the wrong shape), so the authored part is split from the mechanical part:

  * a KERNEL is one compact JSON document per chapter holding, for every concept, what only a person who has read
    the book can supply: the knowledge it teaches (with the book's own words as evidence), the abilities and
    misconceptions, the objectives and outcomes, and 4-6 assessment items with their mark schemes;
  * build_agent1..4() turn kernels into the exact reply each agent is asked for, with every reference spelled out
    as the string it refers to, Bloom/DOK made unique, and every mark scheme in the shape its type requires.

Nothing here decides what the book says. validate() refuses a kernel whose evidence is not VERBATIM in the topic's
text, whose names do not match the saved concepts, or whose structure the swarm's own validators would reject.

CLI:  python -m scripts.semantic_kernel validate --chapter 2 [--file path]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

KERNEL_DIR = BACKEND / "data" / "cambridge_g4_water" / "semantic_kernels"
AUTHOR_NOTE = "[Written in-session by the assistant from the textbook; no provider model was called.]"

# ----- controlled vocabularies: the swarm's own schemas and prompts, restated ------------------------------------
CONCEPT_TYPES = ["Concept", "Definition", "Fact", "Formula", "Rule", "Principle", "Theory", "Law", "Process", "Procedure", "Skill"]
IMPORTANCE = ["Core", "Important", "Supporting", "Optional"]
DIFFICULTY = ["Easy", "Medium", "Hard"]
KNOWLEDGE_TYPES = ["Fact", "Definition", "Principle", "Law", "Process", "Rule", "Relationship", "Classification"]
VERBS = ["Explain", "Interpret", "Classify", "Compare", "Differentiate", "Predict", "Analyze", "Evaluate", "Apply", "Model", "Design", "Solve"]
SKILLS = ["Problem Solving", "Scientific Investigation", "Observation", "Experimentation", "Classification", "Communication",
          "Reasoning", "Data Interpretation", "Model Building", "Critical Thinking"]
BLOOM = ["Remember", "Understand", "Apply", "Analyze", "Evaluate", "Create"]
DOK = {"1": "Recall and Reproduction", "2": "Skills and Concepts", "3": "Strategic Thinking", "4": "Extended Thinking"}
PREREQ_TYPES = ["Knowledge", "Ability", "Skill", "Concept"]
NECESSITY = ["Mandatory", "Recommended", "Helpful"]
APP_TYPES = ["Daily Life", "Career", "Industry", "Technology", "Environment", "Research", "Society"]
RELEVANCE = ["Low", "Medium", "High"]
STRATEGIES = ["Inquiry Based Teaching", "Experiential Based Teaching", "Art Integrated Teaching", "Game Based Teaching",
              "Activity Based Teaching", "Project Based Teaching", "Flashcard Based / Spaced Repetition Teaching",
              "Flipped Classroom Teaching", "Scenario Based Teaching", "Skill / Competency Based Teaching"]
REL_TYPES = ["depends_on", "part_of", "causes", "uses", "extends", "related_to"]
OBJ_TYPES = ["Knowledge", "Ability", "Skill", "Competency"]
PRIORITY = ["High", "Medium", "Low"]
OUTCOME_TYPES = ["Knowledge Outcome", "Ability Outcome", "Skill Outcome", "Competency Outcome"]
ASSESS_TYPES = ["MCQ", "Assertion Reason", "Case Study", "Short Answer", "Long Answer", "Numerical", "Practical", "Project", "Viva",
                "HOTS", "Competency Based Question"]
KEY_TYPES = {"MCQ": "options", "Assertion Reason": "options", "Short Answer": "points", "Numerical": "points",
             "Long Answer": "indicative", "Case Study": "indicative", "HOTS": "indicative", "Competency Based Question": "indicative",
             "Project": "criteria", "Practical": "criteria", "Viva": "criteria"}
CRITERIA = ["Conceptual Understanding", "Scientific Method / Process", "Data Handling & Accuracy", "Analysis & Interpretation",
            "Application & Relevance", "Presentation & Communication", "Originality & Creativity", "Record / Documentation",
            "Viva / Oral Defence", "Collaboration & Teamwork"]
AOS = ["AO1", "AO2", "AO3", "AO4"]            # Class 4 / EVS: rubric_reference.valid_ao_codes('EVS', '4')
OBJ_VERBS = {"define", "list", "name", "identify", "recall", "state", "describe", "explain", "summarise", "summarize", "classify",
             "compare", "give", "illustrate", "use", "demonstrate", "show", "solve", "apply", "analyse", "analyze", "differentiate",
             "examine", "relate", "judge", "justify", "evaluate", "design", "create", "plan", "predict", "interpret", "observe",
             "measure", "record", "distinguish", "locate", "match", "sort", "draw", "make", "build", "model"}
NOTES_KEYS = ["key_vocabulary", "practical_activities", "blooms_verbs_used", "written_evidence_tips", "oral_evidence_tips",
              "experimental_evidence_tips"]


def norm(text: str) -> str:
    return " ".join(str(text).split()).lower()


# ----- context: the chapter, its topics, its concepts, and each topic's text slice -----------------------------------
def load_context(chapter: int) -> dict:
    """The saved hierarchy of one chapter plus the slice of text each topic owns, built the way the swarm builds it."""
    import os
    os.environ.setdefault("MARIADB_HOST", "127.0.0.1")
    os.environ.setdefault("MARIADB_PORT", "1")
    from app.semantic_intelligence import pipeline as sp
    from scripts.verify_unit import load_unit

    info = load_unit()[chapter]
    unit_json = json.loads((BACKEND / "data" / "cambridge_g4_water" / "rollback" / "unit_20261022_231356.json").read_text(encoding="utf-8"))
    chapter_name = json.loads(unit_json["unit"]["unit_chapters"])[chapter - 1]
    replies = {}
    for path in (BACKEND / "data" / "supplied_llm" / f"g4water_ch0{chapter}" / "responses").glob("*.txt"):
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("topics") and "concepts" not in data["topics"][0]:
            replies = {t["topic_name"]: t for t in data["topics"]}
    topic_plan = [{"topic_id": i, "topic_name": t["name"], "description": (replies.get(t["name"]) or {}).get("description", "").strip(),
                   "concepts": [{"name": c["name"], "description": c["description"].strip()} for c in t["concepts"]]}
                  for i, t in enumerate(info["topics"], start=1)]
    slices = sp._slices_from_topics(info["md"], topic_plan)
    summary = sp._summary_from_topics(chapter_name, topic_plan)
    return {"chapter": chapter, "chapter_name": chapter_name, "md": info["md"], "topic_plan": topic_plan, "slices": slices,
            "summary": summary,
            "concepts": {c["name"]: {"topic": s["topic_name"], "slice": s["content"]} for s in slices for c in s["concepts"]}}


# ----- validation -------------------------------------------------------------------------------------------------
def validate(chapter: int, kernel: dict, context: dict | None = None) -> list[str]:
    ctx = context or load_context(chapter)
    problems: list[str] = []
    P = problems.append
    concepts = kernel.get("concepts")
    if not isinstance(concepts, list):
        return ["kernel must be an object with a 'concepts' list"]
    expected = ctx["concepts"]
    names = [c.get("name") for c in concepts]
    for name in expected:
        if names.count(name) != 1:
            P(f"concept {name!r}: expected exactly once in the kernel, found {names.count(name)}")
    for name in names:
        if name not in expected:
            P(f"concept {name!r}: not one of the saved concepts of chapter {chapter}")

    def enum(label: str, value, allowed) -> None:
        if value not in allowed:
            P(f"{label}: {value!r} is not one of {allowed}")

    def need_list(label: str, value, low: int, high: int) -> list:
        if not isinstance(value, list) or not low <= len(value) <= high:
            P(f"{label}: needs a list of {low}-{high} entries, has {len(value) if isinstance(value, list) else type(value).__name__}")
            return []
        return value

    def text(label: str, value, minimum: int = 3, maximum: int = 600) -> None:
        if not isinstance(value, str) or not minimum <= len(value.strip()) <= maximum:
            P(f"{label}: needs text of {minimum}-{maximum} characters")

    for k in concepts:
        name = k.get("name")
        if name not in expected:
            continue
        where = f"[{name}]"
        slice_norm = norm(expected[name]["slice"])
        if k.get("topic") != expected[name]["topic"]:
            P(f"{where} topic: {k.get('topic')!r} but the concept belongs to {expected[name]['topic']!r}")
        enum(f"{where} type", k.get("type"), CONCEPT_TYPES)
        enum(f"{where} importance", k.get("importance"), IMPORTANCE)
        enum(f"{where} difficulty", k.get("difficulty"), DIFFICULTY)
        text(f"{where} definition", k.get("definition"), 10, 320)

        know = need_list(f"{where} knowledge", k.get("knowledge"), 3, 5)
        labels = [x.get("label") for x in know]
        if len(set(labels)) != len(labels):
            P(f"{where} knowledge: labels must be unique")
        for x in know:
            text(f"{where} knowledge {x.get('label')!r} statement", x.get("statement"), 10, 300)
            text(f"{where} knowledge label", x.get("label"), 3, 80)
            enum(f"{where} knowledge {x.get('label')!r} type", x.get("type"), KNOWLEDGE_TYPES)
            q = x.get("quote", "")
            if not isinstance(q, str) or len(q.split()) < 4:
                P(f"{where} knowledge {x.get('label')!r}: quote must be at least 4 words")
            elif norm(q) not in slice_norm:
                P(f"{where} knowledge {x.get('label')!r}: quote is NOT verbatim in the topic text: {q!r}")

        abil = need_list(f"{where} abilities", k.get("abilities"), 2, 3)
        alabels = [a.get("label") for a in abil]
        if len(set(alabels)) != len(alabels):
            P(f"{where} abilities: labels must be unique")
        for a in abil:
            enum(f"{where} ability {a.get('label')!r} verb", a.get("verb"), VERBS)
            if not str(a.get("label", "")).lower().startswith(str(a.get("verb", "")).lower()):
                P(f"{where} ability label {a.get('label')!r} must start with its verb {a.get('verb')!r}")
            text(f"{where} ability description", a.get("description"), 15, 300)
            refs = a.get("knowledge")
            if not isinstance(refs, list) or not refs or any(r not in labels for r in refs):
                P(f"{where} ability {a.get('label')!r}: 'knowledge' must list labels of this concept's knowledge items")

        sk = need_list(f"{where} skills", k.get("skills"), 1, 2)
        for s in sk:
            enum(f"{where} skill", s.get("skill"), SKILLS)
            refs = s.get("abilities")
            if not isinstance(refs, list) or not refs or any(r not in alabels for r in refs):
                P(f"{where} skill {s.get('skill')!r}: 'abilities' must list labels of this concept's abilities")
        slist = [s.get("skill") for s in sk]

        comp = k.get("competency") or {}
        text(f"{where} competency label", comp.get("label"), 5, 120)
        text(f"{where} competency statement", comp.get("statement"), 20, 400)
        for key, pool in (("knowledge", labels), ("abilities", alabels), ("skills", slist)):
            refs = comp.get(key)
            if not isinstance(refs, list) or not refs or any(r not in pool for r in refs):
                P(f"{where} competency '{key}': must list labels/names that exist in this concept's {key}")

        bloom = k.get("bloom")
        if not isinstance(bloom, dict) or not 2 <= len(bloom) <= 3 or any(l not in BLOOM for l in bloom) or sum(bloom.values()) != 100:
            P(f"{where} bloom: needs 2-3 distinct levels from {BLOOM} whose values sum to exactly 100")
        dok = k.get("dok")
        if not isinstance(dok, list) or not 1 <= len(dok) <= 2 or len(set(dok)) != len(dok) or any(str(d) not in DOK for d in dok):
            P(f"{where} dok: needs 1-2 distinct levels from 1-4")

        for x in need_list(f"{where} prerequisites", k.get("prerequisites"), 1, 3):
            text(f"{where} prerequisite name", x.get("name"), 3, 120)
            if norm(x.get("name", "")) == norm(name):
                P(f"{where} prerequisite repeats the concept itself")
            enum(f"{where} prerequisite type", x.get("type"), PREREQ_TYPES)
            enum(f"{where} prerequisite necessity", x.get("necessity"), NECESSITY)

        mis = need_list(f"{where} misconceptions", k.get("misconceptions"), 2, 3)
        mlabels = [m.get("label") for m in mis]
        if len(set(mlabels)) != len(mlabels):
            P(f"{where} misconceptions: labels must be unique")
        for m in mis:
            text(f"{where} misconception label", m.get("label"), 5, 140)
            for f in ("statement", "root_cause", "correction"):
                text(f"{where} misconception {f}", m.get(f), 15, 400)

        for x in need_list(f"{where} applications", k.get("applications"), 2, 3):
            enum(f"{where} application type", x.get("type"), APP_TYPES)
            enum(f"{where} application relevance", x.get("relevance"), RELEVANCE)
            text(f"{where} application example", x.get("example"), 15, 300)

        for x in need_list(f"{where} pedagogy", k.get("pedagogy"), 2, 3):
            enum(f"{where} pedagogy strategy", x.get("strategy"), STRATEGIES)
            text(f"{where} pedagogy why", x.get("why"), 20, 400)
            need_list(f"{where} pedagogy characteristics", x.get("characteristics"), 1, 3)

        for x in need_list(f"{where} relationships", k.get("relationships"), 1, 3):
            enum(f"{where} relationship type", x.get("relation"), REL_TYPES)
            text(f"{where} relationship target", x.get("target"), 3, 140)
            if norm(x.get("target", "")) == norm(name):
                P(f"{where} relationship points at the concept itself")

        for x in need_list(f"{where} objectives", k.get("objectives"), 2, 3):
            first = str(x.get("text", "")).split()[:1]
            if not first or first[0].strip(",.").lower() not in OBJ_VERBS:
                P(f"{where} objective {x.get('text')!r}: must begin with one action verb (e.g. Explain, Identify, Compare)")
            enum(f"{where} objective type", x.get("type"), OBJ_TYPES)
            enum(f"{where} objective priority", x.get("priority"), PRIORITY)
        for x in need_list(f"{where} outcomes", k.get("outcomes"), 2, 3):
            if not re.match(r"^(The student|Students?)\b", str(x.get("text", ""))):
                P(f"{where} outcome {x.get('text')!r}: must be student-centred ('The student ...')")
            enum(f"{where} outcome type", x.get("type"), OUTCOME_TYPES)

        items = need_list(f"{where} items", k.get("items"), 4, 6)
        if len({i.get("type") for i in items}) < 3:
            P(f"{where} items: use at least 3 different assessment types")
        if not any(i.get("type") == "MCQ" for i in items):
            P(f"{where} items: include at least one MCQ")
        for n, it in enumerate(items, start=1):
            tag = f"{where} item {n} ({it.get('type')})"
            enum(f"{tag} type", it.get("type"), ASSESS_TYPES)
            enum(f"{tag} difficulty", it.get("difficulty"), DIFFICULTY)
            enum(f"{tag} bloom", it.get("bloom"), BLOOM)
            if str(it.get("dok")) not in DOK:
                P(f"{tag} dok: must be 1, 2, 3 or 4")
            aos = it.get("ao")
            if not isinstance(aos, list) or not aos or any(a not in AOS for a in aos):
                P(f"{tag} ao: must be a non-empty list from {AOS}")
            text(f"{tag} question", it.get("question"), 15, 700)
            text(f"{tag} skill_phrase", it.get("skill_phrase"), 8, 140)
            quotes = it.get("quotes")
            if not isinstance(quotes, list) or not quotes:
                P(f"{tag} quotes: at least one verbatim quote from the topic text is required")
            else:
                for q in quotes:
                    if not isinstance(q, str) or len(q.split()) < 4 or norm(q) not in slice_norm:
                        P(f"{tag}: quote is NOT verbatim in the topic text (or under 4 words): {q!r}")
            if not isinstance(it.get("common_errors"), list) or not it["common_errors"]:
                P(f"{tag} common_errors: at least one expected error")
            shape = KEY_TYPES.get(it.get("type"))
            if shape == "options":
                opts = it.get("options")
                if not isinstance(opts, list) or [o.get("label") for o in opts] != ["A", "B", "C", "D"]:
                    P(f"{tag} options: exactly four, labelled A, B, C, D in order")
                else:
                    if sum(1 for o in opts if o.get("correct") is True) != 1:
                        P(f"{tag} options: exactly one option must have correct: true")
                    for o in opts:
                        text(f"{tag} option {o.get('label')} text", o.get("text"), 1, 220)
                        text(f"{tag} option {o.get('label')} rationale", o.get("rationale"), 10, 320)
                        m = o.get("misconception")
                        if o.get("correct") is True and m is not None:
                            P(f"{tag} option {o.get('label')}: the correct option has no misconception")
                        if m is not None and m not in mlabels:
                            P(f"{tag} option {o.get('label')}: misconception {m!r} is not one of this concept's misconception labels")
            elif shape == "points":
                pts = it.get("points")
                if not isinstance(pts, list) or len(pts) < 2 or any(not str(p.get("point", "")).strip() for p in pts):
                    P(f"{tag} points: at least two creditworthy points, each with 'point' (and optional 'alternatives')")
            elif shape == "indicative":
                ind = it.get("indicative")
                if not isinstance(ind, list) or len(ind) < 3:
                    P(f"{tag} indicative: at least three content points")
            elif shape == "criteria":
                cr = it.get("criteria")
                if not isinstance(cr, list) or not 3 <= len(cr) <= 5 or any(c not in CRITERIA for c in cr) or len(set(cr)) != len(cr):
                    P(f"{tag} criteria: 3-5 distinct names from {CRITERIA}")
        notes = k.get("teaching_notes")
        if not isinstance(notes, dict) or any(not isinstance(notes.get(key), list) or not notes[key] for key in NOTES_KEYS):
            P(f"{where} teaching_notes: needs non-empty lists for {NOTES_KEYS}")
    return problems


# ----- builders: the replies each agent is asked for ----------------------------------------------------------------
def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def _by_name(kernel: dict) -> dict:
    return {c["name"]: c for c in kernel["concepts"]}


def build_agent1(kernel: dict, topic_name: str, concept_names: list[str]) -> dict:
    kernels = _by_name(kernel)
    blocks = []
    for name in concept_names:
        k = kernels[name]
        know = {x["label"]: x for x in k["knowledge"]}
        blooms = [{"level": level, "coverage_score": float(score)} for level, score in k["bloom"].items()]
        evidence = [{"source_type": "Textbook", "source_text": x["quote"]} for x in k["knowledge"]]
        blocks.append({
            "concept_name": name,
            "concept": {"concept_id": _slug(name), "concept_name": name, "concept_type": k["type"], "definition": k["definition"],
                        "importance": k["importance"], "difficulty": k["difficulty"], "confidence": 0.9},
            "knowledge_items": [{"knowledge": x["label"], "statement": x["statement"], "knowledge_type": x["type"], "confidence": 0.9}
                                for x in k["knowledge"]],
            "abilities": [{"ability": a["label"], "verb": a["verb"], "description": a["description"],
                           "knowledge_refs": [know[r]["label"] for r in a["knowledge"]]} for a in k["abilities"]],
            "skills": [{"skill": s["skill"], "ability_refs": list(s["abilities"])} for s in k["skills"]],
            "competencies": [{"competency": k["competency"]["label"], "statement": k["competency"]["statement"],
                              "knowledge_refs": list(k["competency"]["knowledge"]), "ability_refs": list(k["competency"]["abilities"]),
                              "skill_refs": list(k["competency"]["skills"])}],
            "blooms": blooms,
            "dok": [{"level": str(d), "description": DOK[str(d)]} for d in k["dok"]],
            "evidence": evidence,
        })
    levels = "; ".join(f"{n}: {', '.join(c['bloom'])}" for n, c in ((n, kernels[n]) for n in concept_names))
    return {"pedagogical_reasoning": (
        f"Topic '{topic_name}' teaches {len(concept_names)} concept(s). Each concept's knowledge items are single statements the topic's "
        f"own text makes, each carrying the sentence it comes from as evidence; abilities use the controlled verbs and skills the "
        f"transferable vocabulary. Bloom levels per concept - {levels}. Idea ownership: an idea is listed under one concept only. "
        f"{AUTHOR_NOTE}"), "concepts": blocks}


def build_agent2(kernel: dict, topic_name: str, concept_names: list[str]) -> dict:
    kernels = _by_name(kernel)
    blocks = []
    for name in concept_names:
        k = kernels[name]
        blocks.append({
            "concept_name": name,
            "prerequisites": [{"concept_name": p["name"], "prerequisite_type": p["type"], "necessity": p["necessity"]} for p in k["prerequisites"]],
            "misconceptions": [{"misconception": m["label"], "statement": m["statement"], "root_cause": m["root_cause"],
                                "correction": m["correction"]} for m in k["misconceptions"]],
            "real_world_applications": [{"application_type": a["type"], "example": a["example"], "relevance": a["relevance"]}
                                        for a in k["applications"]],
            "pedagogy_recommendations": [{"strategy": p["strategy"], "why_effective": p["why"], "concept_characteristics": list(p["characteristics"])}
                                         for p in k["pedagogy"]],
            "concept_relationships": [{"source_concept": name, "target_concept": r["target"], "relation_type": r["relation"]}
                                      for r in k["relationships"]],
            "evidence": [{"source_type": "Textbook", "source_text": k["knowledge"][0]["quote"]}]
                        + [{"source_type": "Inferred", "source_text": m["statement"]} for m in k["misconceptions"]],
        })
    return {"pedagogical_reasoning": (
        f"For topic '{topic_name}', prerequisites are earlier-grade or earlier-chapter ideas a learner needs first; misconceptions are the "
        f"ones a Grade 4 learner plausibly forms from the same wording, each with its root cause and the corrected idea; applications and "
        f"strategies favour observation and hands-on work for the Preparatory stage. {AUTHOR_NOTE}"), "concepts": blocks}


def build_agent3(kernel: dict, topic_name: str, concept_names: list[str]) -> dict:
    kernels = _by_name(kernel)
    blocks = []
    for name in concept_names:
        k = kernels[name]
        blocks.append({
            "concept_name": name,
            "learning_objectives": [{"objective": o["text"], "objective_type": o["type"], "priority": o["priority"]} for o in k["objectives"]],
            "learning_outcomes": [{"outcome": o["text"], "outcome_type": o["type"], "measurable": True, "assessment_ready": True}
                                  for o in k["outcomes"]],
            "assessment_blueprint": [{"assessment_type": i["type"], "bloom_level": i["bloom"], "dok_level": str(i["dok"]),
                                      "difficulty": i["difficulty"], "marks": 0, "recommended_question": i["question"]} for i in k["items"]],
            "evidence": [{"source_type": "Textbook", "source_text": k["knowledge"][0]["quote"]}],
        })
    return {"pedagogical_reasoning": (
        f"For topic '{topic_name}', each objective starts with one measurable action verb and each outcome describes what the learner can "
        f"be seen to do. The blueprint mixes question types and difficulty so recall, understanding and application are all sampled; marks "
        f"are 0 because the Preparatory stage is reported with Proficient/Progressing/Beginner descriptors, not marks. {AUTHOR_NOTE}"),
        "concepts": blocks}


def _draft_item(it: dict) -> dict:
    out = {"question": it["question"], "assessment_type": it["type"], "difficulty": it["difficulty"], "marks": 0,
           "bloom_level": it["bloom"], "dok_level": str(it["dok"]), "assessment_objectives": list(it["ao"]),
           "skill_phrase": it["skill_phrase"], "source_evidence": list(it["quotes"]), "answer_key": [], "acceptable_points": [],
           "indicative_content": [], "criteria": [], "threshold_conditions": list(it.get("threshold") or []),
           "common_errors": list(it["common_errors"])}
    shape = KEY_TYPES[it["type"]]
    if shape == "options":
        out["answer_key"] = [{"option_label": o["label"], "option_text": o["text"], "is_correct": bool(o["correct"]),
                              "rationale": o["rationale"], "misconception_tested": o.get("misconception")} for o in it["options"]]
    elif shape == "points":
        # the swarm's own rule: point marks sum to the item's marks, and a Preparatory-stage item carries 0
        out["acceptable_points"] = [{"point": p["point"], "marks": 0, "alternatives": list(p.get("alternatives") or [])} for p in it["points"]]
    elif shape == "indicative":
        out["indicative_content"] = list(it["indicative"])
    else:
        out["criteria"] = [{"criterion": c, "weight_marks": 0} for c in it["criteria"]]
    return out


def build_agent4(kernel: dict, topic_name: str, concept_names: list[str]) -> dict:
    kernels = _by_name(kernel)
    blocks = []
    for name in concept_names:
        k = kernels[name]
        # misconception_tested must be the EXACT misconception statement, not the label used inside the kernel
        stmt = {m["label"]: m["statement"] for m in k["misconceptions"]}
        items = []
        for it in k["items"]:
            draft = _draft_item(it)
            for opt, src in zip(draft["answer_key"], it.get("options") or []):
                opt["misconception_tested"] = stmt.get(src.get("misconception")) if src.get("misconception") else None
            items.append(draft)
        blocks.append({"concept_name": name, "items": items, "teaching_notes": dict(k["teaching_notes"])})
    return {"pedagogical_reasoning": (
        f"For topic '{topic_name}' every item is answerable from the topic's own text and quotes it; the mix favours short, concrete, "
        f"activity-based tasks with oral and observation evidence, as the Preparatory stage requires. Marks are 0 and the descriptors are "
        f"applied automatically. Each multiple-choice distractor is aimed at one of that concept's misconceptions. {AUTHOR_NOTE}"),
        "concepts": blocks}


BUILDERS = {1: build_agent1, 2: build_agent2, 3: build_agent3, 4: build_agent4}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("validate")
    v.add_argument("--chapter", type=int, required=True)
    v.add_argument("--file", type=Path)
    a = ap.parse_args()
    path = a.file or KERNEL_DIR / f"ch0{a.chapter}.json"
    kernel = json.loads(path.read_text(encoding="utf-8"))
    problems = validate(a.chapter, kernel)
    for p in problems:
        print("  -", p)
    print(f"{path.name}: {len(kernel.get('concepts', []))} concept(s), {len(problems)} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
