"""Gate check for scripts/merge_figure_names.merge_names (the pure core; no database is touched).

Pins the promises the live merge relies on: names are only ADDED; every other key and every other
part of json_content is preserved; a figure without a name refuses the whole row; a different existing
name is not overwritten without --replace; re-running is a no-op; inputs are never mutated; and the
loose educational_assets figures are matched by file name.
"""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.merge_figure_names import MergeRefused, merge_names  # noqa: E402

A = "a" * 64
B = "b" * 64
NAMES = {
    A: {"name": "g4-water-ch1-water-stress-map-2040", "alt_text": "A world map of water stress.", "file_name": "aaa.jpg"},
    B: {"name": "g4-water-ch1-earth-water-distribution-chart", "alt_text": "A pie chart of Earth's water.", "file_name": "bbb.jpg"},
}


def sample() -> tuple[list, dict]:
    manifest = [
        {"file_name": "aaa.jpg", "sha256": A, "url": "http://x/aaa.jpg", "width": 10, "height": 5},
        {"file_name": "bbb.jpg", "sha256": B, "url": "http://x/bbb.jpg", "width": 20, "height": 9},
    ]
    content = {
        "version": "v1", "pages": [1, 2], "blocks": [{"id": 1}],
        "asset_manifest": copy.deepcopy(manifest),
        "educational_assets": {"figures": [{"id": "p1-b1", "img_path": "http://x/api/assets/s/aaa.jpg", "caption": ""},
                                           {"id": "p1-b2", "img_path": "http://x/api/assets/s/bbb.jpg", "caption": ""},
                                           {"id": "p1-b3", "img_path": "http://x/api/assets/s/zzz.jpg", "caption": ""}],
                               "tables": [], "formulas": []},
    }
    return manifest, content


def _check(failures: list[str], label: str, got, want) -> None:
    if got != want:
        failures.append(f"{label}: got {got!r}, want {want!r}")


def test_adds_only(failures: list[str]) -> None:
    manifest, content = sample()
    before = (copy.deepcopy(manifest), copy.deepcopy(content))
    out = merge_names(manifest, content, NAMES)
    _check(failures, "inputs not mutated", (manifest, content), before)
    _check(failures, "counts", out["counts"], {"manifest": 2, "content_manifest": 2, "educational_figures": 2})
    m0 = out["asset_manifest"][0]
    _check(failures, "name added", m0["name"], NAMES[A]["name"])
    _check(failures, "alt added", m0["alt_text"], NAMES[A]["alt_text"])
    _check(failures, "other keys kept", {k: v for k, v in m0.items() if k not in ("name", "alt_text")}, manifest[0])
    stripped = json.loads(json.dumps(out["json_content"]))
    for item in stripped["asset_manifest"]:
        item.pop("name"); item.pop("alt_text")
    for fig in stripped["educational_assets"]["figures"]:
        fig.pop("name", None); fig.pop("alt_text", None)
    _check(failures, "everything else in json_content identical", stripped, content)
    figs = out["json_content"]["educational_assets"]["figures"]
    _check(failures, "educational figures matched by file name", [("name" in f) for f in figs], [True, True, False])


def test_refusals(failures: list[str]) -> None:
    manifest, content = sample()
    try:
        merge_names(manifest, content, {A: NAMES[A]})
        failures.append("a figure without a name was NOT refused")
    except MergeRefused:
        pass

    named = merge_names(manifest, content, NAMES)
    other = {**NAMES, A: {**NAMES[A], "name": "g4-water-ch1-something-else-entirely"}}
    try:
        merge_names(named["asset_manifest"], named["json_content"], other)
        failures.append("a different existing name was overwritten without --replace")
    except MergeRefused:
        pass
    replaced = merge_names(named["asset_manifest"], named["json_content"], other, replace=True)
    _check(failures, "--replace overwrites", replaced["asset_manifest"][0]["name"], "g4-water-ch1-something-else-entirely")

    manifest2, content2 = sample()
    content2["asset_manifest"].pop()                     # the two manifests now disagree
    try:
        merge_names(manifest2, content2, NAMES)
        failures.append("manifests that disagree were NOT refused")
    except MergeRefused:
        pass


def test_idempotent(failures: list[str]) -> None:
    manifest, content = sample()
    once = merge_names(manifest, content, NAMES)
    twice = merge_names(once["asset_manifest"], once["json_content"], NAMES)
    _check(failures, "second run changes nothing", (twice["asset_manifest"], twice["json_content"]),
           (once["asset_manifest"], once["json_content"]))


def main() -> int:
    failures: list[str] = []
    for fn in (test_adds_only, test_refusals, test_idempotent):
        before = len(failures)
        fn(failures)
        print(f"{'ok  ' if len(failures) == before else 'FAIL'} {fn.__name__}")
    for line in failures:
        print("  -", line)
    print(f"\n{'PASS' if not failures else 'FAILED'}: {len(failures)} problem(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
