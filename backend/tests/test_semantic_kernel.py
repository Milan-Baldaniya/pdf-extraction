"""Gate check for scripts/semantic_kernel (offline; no database, no provider).

The kernel toolkit stands between an author and four agent replies that are persisted into the shared database,
so its promises are pinned here:
  * the worked example concept passes the validator (the only complaints are the concepts it does not contain);
  * the replies the builders make satisfy the swarm's OWN declared reply schemas (Agent1..4 output models);
  * the validator rejects what must be rejected: a quote that is not in the book, a multiple-choice item with two
    correct options, a prerequisite that is the concept itself, an unknown concept name, a skill outside the vocabulary;
  * assembled through the swarm's own _merge_concept, every authored item survives with its quotes verified.
"""
from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path

os.environ["MARIADB_HOST"] = "127.0.0.1"
os.environ["MARIADB_PORT"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import semantic_kernel as sk  # noqa: E402

EXAMPLE = sk.KERNEL_DIR / "EXAMPLE_ch02.json"


def _check(failures: list[str], label: str, got, want) -> None:
    if got != want:
        failures.append(f"{label}: got {got!r}, want {want!r}")


def _own_problems(kernel: dict, ctx: dict) -> list[str]:
    """Problems about the concepts the kernel DOES contain (the example is deliberately one concept of thirteen)."""
    return [p for p in sk.validate(2, kernel, ctx) if "expected exactly once in the kernel" not in p]


def test_example_valid(kernel: dict, ctx: dict, failures: list[str]) -> None:
    _check(failures, "example concept has no problems", _own_problems(kernel, ctx), [])


def test_builders_match_agent_schemas(kernel: dict, ctx: dict, failures: list[str]) -> None:
    from app.semantic_intelligence import agents

    topic = "Properties of liquid water"
    names = ["Heating and cooling slowly"]
    pairs = [(1, agents.Agent1CognitiveOutput), (2, agents.Agent2PedagogyOutput), (3, agents.Agent3AssessmentOutput),
             (4, agents.Agent4RubricOutput)]
    for number, model in pairs:
        reply = sk.BUILDERS[number](kernel, topic, names)
        try:
            model(**json.loads(json.dumps(reply)))
        except Exception as exc:  # noqa: BLE001
            failures.append(f"agent {number} reply does not satisfy {model.__name__}: {str(exc)[:200]}")
    a1 = sk.build_agent1(kernel, topic, names)["concepts"][0]
    _check(failures, "bloom scores sum to 100", sum(b["coverage_score"] for b in a1["blooms"]), 100.0)
    _check(failures, "dok levels unique", len({d["level"] for d in a1["dok"]}), len(a1["dok"]))
    know = {k["knowledge"] for k in a1["knowledge_items"]}
    _check(failures, "ability refs are spelled-out knowledge labels (no K1/A1 shorthand)",
           all(r in know for a in a1["abilities"] for r in a["knowledge_refs"]), True)
    a4 = sk.build_agent4(kernel, topic, names)["concepts"][0]
    stated = {m["statement"] for m in kernel["concepts"][0]["misconceptions"]}
    used = {o["misconception_tested"] for it in a4["items"] for o in it["answer_key"] if o["misconception_tested"]}
    _check(failures, "distractors carry the EXACT misconception statement", used <= stated and bool(used), True)
    _check(failures, "marks are 0 at the Preparatory stage", {it["marks"] for it in a4["items"]}, {0})


def test_rejections(kernel: dict, ctx: dict, failures: list[str]) -> None:
    def broken(mutate) -> list[str]:
        k = copy.deepcopy(kernel)
        mutate(k["concepts"][0])
        return _own_problems(k, ctx)

    cases = {
        "a quote that is not in the book": (lambda c: c["knowledge"][0].__setitem__("quote", "Water is made of tiny blue dragons"), "NOT verbatim"),
        "an item quote that is not in the book": (lambda c: c["items"][0].__setitem__("quotes", ["Hot water always boils at ten degrees"]), "NOT verbatim"),
        "two correct options": (lambda c: c["items"][0]["options"][1].__setitem__("correct", True), "exactly one option"),
        "a prerequisite that is the concept": (lambda c: c["prerequisites"][0].__setitem__("name", c["name"]), "repeats the concept"),
        "a skill outside the vocabulary": (lambda c: c["skills"][0].__setitem__("skill", "Wizardry"), "skill"),
        "a Bloom total of 90": (lambda c: c.__setitem__("bloom", {"Remember": 30, "Understand": 40, "Apply": 20}), "sum to exactly 100"),
        "an unknown concept name": (lambda c: c.__setitem__("name", "Not a saved concept"), "not one of the saved concepts"),
        "an ability that cites a missing knowledge label": (lambda c: c["abilities"][0].__setitem__("knowledge", ["No such label"]), "labels of this concept"),
        "an MCQ with a misconception label that does not exist": (lambda c: c["items"][0]["options"][1].__setitem__("misconception", "invented"), "misconception labels"),
    }
    for label, (mutate, needle) in cases.items():
        problems = broken(mutate)
        if not any(needle in p for p in problems):
            failures.append(f"validator did NOT reject {label} (wanted a problem containing {needle!r}; got {problems[:2]})")


def test_swarm_assembly(kernel: dict, ctx: dict, failures: list[str]) -> None:
    """Through the swarm's own merge: every item kept, every quote verified, mark schemes in the right shape."""
    import asyncio

    from app.semantic_intelligence.agents import IntelligenceSwarm

    swarm = IntelligenceSwarm()
    s = next(x for x in ctx["slices"] if x["topic_name"] == "Properties of liquid water")
    name = "Heating and cooling slowly"
    out = {n: sk.BUILDERS[n](kernel, s["topic_name"], [name]) for n in (1, 2, 3, 4)}
    blocks = [o["concepts"][0] for o in out.values()]
    reasoning = {k: out[i]["pedagogical_reasoning"] for k, i in (("cognitive", 1), ("pedagogy", 2), ("assessment", 3), ("rubrics", 4))}
    merged = swarm._merge_concept(name, *blocks, reasoning, s["content"], "EVS", "4")
    items = merged["assessment_rubrics"]["items"]
    _check(failures, "every authored item survives the swarm's assembly", len(items), len(kernel["concepts"][0]["items"]))
    _check(failures, "every quote verified", all(i["evidence_verified"] for i in items), True)
    shapes = {i["assessment_type"]: i["rubric_type"] for i in items}
    _check(failures, "mark-scheme shapes follow the type", shapes,
           {"MCQ": "answer_key", "Short Answer": "point_based", "Competency Based Question": "levels_of_response", "Practical": "analytical"})
    _check(failures, "no marks at the Preparatory stage", {i["marks"] for i in items}, {0})
    _check(failures, "the concept object validates", "concept_id" in merged["concept"], True)


def main() -> int:
    kernel = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    ctx = sk.load_context(2)
    failures: list[str] = []
    for fn in (test_example_valid, test_builders_match_agent_schemas, test_rejections, test_swarm_assembly):
        before = len(failures)
        fn(kernel, ctx, failures)
        print(f"{'ok  ' if len(failures) == before else 'FAIL'} {fn.__name__}")
    for line in failures:
        print("  -", line)
    print(f"\n{'PASS' if not failures else 'FAILED'}: {len(failures)} problem(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
