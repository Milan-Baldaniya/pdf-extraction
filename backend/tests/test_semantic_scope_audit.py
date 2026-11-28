"""Gate check: the audit's "semantic scope" test counts the chapter's concepts, not the prerequisites' own names.

Found on the Grade 4 "Water" chapters (Cambridge, tenant 341) after their Semantic Intelligence rows were saved: a chapter
with 13 concepts and 39 prerequisites raised "Only 13 of 52 concept names correspond to a topic or concept of this chapter
(25%) ... Re-run Semantic Intelligence", although the payload was generated from the saved hierarchy. A prerequisite's own
``concept_name`` is the thing learners must already know (usually NOT a concept of this chapter); the semantic service
tags it with ``_parent_concept`` so the chapter concept stays recoverable. The audit now reads the tag.

Pinned here:
  * prerequisites no longer dilute the share (their ``_parent_concept`` is what is counted);
  * a payload that really is about other concepts still counts those names (the warning can still fire);
  * rows without the tag (saved before it existed) are counted as before.

No database is touched: the connection settings point at a closed local port before anything from `app` is imported.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

os.environ["MARIADB_HOST"] = "127.0.0.1"
os.environ["MARIADB_PORT"] = "1"

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services import validation_service  # noqa: E402

names = validation_service._semantic_concept_names


def _payload(**columns) -> dict:
    return {key: json.dumps(value) for key, value in columns.items()}


def test_prerequisites_do_not_dilute(failures: list[str]) -> None:
    payload = _payload(
        knowledge=[{"concept_name": "Salt water and fresh water", "topic_name": "T"}],
        prerequisites=[{"concept_name": "Measuring temperature", "_parent_concept": "Salt water and fresh water"},
                       {"concept_name": "Oceans as places", "_parent_concept": "Salt water and fresh water"}])
    got = names(payload)
    if got != ["Salt water and fresh water"]:
        failures.append(f"prerequisite names leaked into the count: {got}")


def test_a_misaligned_payload_is_still_visible(failures: list[str]) -> None:
    payload = _payload(knowledge=[{"concept_name": "Photosynthesis"}], skill=[{"concept_name": "Photosynthesis"}])
    if names(payload) != ["Photosynthesis"]:
        failures.append(f"a payload about another concept must still be counted: {names(payload)}")


def test_old_rows_without_the_tag_count_as_before(failures: list[str]) -> None:
    payload = _payload(prerequisites=[{"concept_name": "Fractions"}], knowledge=[{"concept_name": "Decimals"}])
    if names(payload) != ["Decimals", "Fractions"]:
        failures.append(f"untagged rows must keep the old behaviour: {names(payload)}")


def test_empty_and_malformed(failures: list[str]) -> None:
    if names(None) != [] or names({}) != []:
        failures.append("no payload must give no names")
    if names({"knowledge": "not json", "ability": "[1, 2]", "skill": json.dumps([{"concept_name": ""}])}) != []:
        failures.append("malformed or empty entries must be ignored")


def main() -> int:
    failures: list[str] = []
    for fn in (test_prerequisites_do_not_dilute, test_a_misaligned_payload_is_still_visible,
               test_old_rows_without_the_tag_count_as_before, test_empty_and_malformed):
        before = len(failures)
        fn(failures)
        print(f"{'ok  ' if len(failures) == before else 'FAIL'} {fn.__name__}")
    for line in failures:
        print("  -", line)
    print(f"\n{'PASS' if not failures else 'FAILED'}: {len(failures)} problem(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
