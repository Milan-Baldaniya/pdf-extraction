"""Gate check for the supplied-response store (app/semantic_intelligence/supplied_store).

The store lets an assistant answer the pipeline's LLM calls from files, so the
properties that keep that honest are asserted here:

  * it is OFF by default, and removing it restores the provider's own behaviour;
  * a question nobody has answered is written to a pending file and raises an error
    that is also a DeepSeekUnavailableError (so no caller reads it as "empty");
  * an answered question comes back in exactly the shape a live reply has - because
    it goes through the same deepseek_client._parse - sync and async;
  * a prompt that drifted by one character is NOT served; it is reported with a
    diff, and reusing the old reply takes an explicit adopt();
  * concurrent unanswered calls are all recorded in one round;
  * callers outside the allow-list are refused and leave no trace;
  * a reply that is not valid model output is refused with the file named.

Safety net, installed before anything else: the API keys are blanked and the
provider client constructor is replaced by one that fails the test. Whatever goes
wrong below, no network call is made and no token is spent. No database is touched.
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.semantic_intelligence import deepseek_client as dc  # noqa: E402
from app.semantic_intelligence.deepseek_client import (  # noqa: E402
    DeepSeekUnavailableError,
    SuppliedResponseMissing,
)
from app.semantic_intelligence.supplied_store import (  # noqa: E402
    DEFAULT_ALLOWED,
    SuppliedResponseInvalid,
    SuppliedStore,
    prompt_key,
)

dc.settings.deepseek_api_key = ""
dc.settings.gemini_api_key = ""


def _no_provider(*_a, **_k):
    raise AssertionError("a provider client was constructed - a real call could have been made")


dc._client = _no_provider

JSON = {"type": "json_object"}
SYSTEM = "You are a curriculum analyst."


# Fake callers, named like the real ones: the store allow-lists by function name.
async def _extract_topics(prompt: str, system: str = SYSTEM, fmt=JSON):
    return await dc.async_call_deepseek(prompt, system_prompt=system, response_format=fmt)


def process_concepts_by_id(prompt: str, system: str = SYSTEM, fmt=JSON):
    return dc.call_deepseek(prompt, system_prompt=system, response_format=fmt)


async def evil_caller(prompt: str):
    return await dc.async_call_deepseek(prompt, system_prompt=SYSTEM, response_format=JSON)


def _check(failures: list[str], label: str, got, want) -> None:
    if got != want:
        failures.append(f"{label}: got {got!r}, want {want!r}")


def _expect_raises(failures: list[str], label: str, exc_type, call):
    try:
        call()
    except exc_type as exc:
        return exc
    except BaseException as exc:  # noqa: BLE001
        failures.append(f"{label}: raised {type(exc).__name__}, wanted {exc_type.__name__}")
        return None
    failures.append(f"{label}: did not raise")
    return None


def _store(tmp: str, **kw) -> SuppliedStore:
    return SuppliedStore(tmp, run="t", **kw)


def test_off_by_default(failures: list[str]) -> None:
    _check(failures, "no store is installed at import", dc._supplied, None)
    exc = _expect_raises(failures, "provider path with no key", DeepSeekUnavailableError,
                         lambda: asyncio.run(_extract_topics("hello")))
    if exc is not None and isinstance(exc, SuppliedResponseMissing):
        failures.append("without a store the error must be the provider's, not the store's")


def test_miss_then_pending(failures: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        dc.install_supplied(store)
        try:
            prompt = "Chapter Name: Water on Earth\nList the topics."
            exc = _expect_raises(failures, "unanswered call", SuppliedResponseMissing,
                                 lambda: asyncio.run(_extract_topics(prompt)))
            if exc is not None and not isinstance(exc, DeepSeekUnavailableError):
                failures.append("SuppliedResponseMissing must also be a DeepSeekUnavailableError")
            key = prompt_key(SYSTEM, prompt, JSON)
            _check(failures, "pending keys", store.keys_pending(), [key])
            record = json.loads((store.pending / f"{key}.json").read_text(encoding="utf-8"))
            _check(failures, "recorded caller", record["caller"].rsplit(".", 1)[-1], "_extract_topics")
            _check(failures, "recorded logical id", record["logical_id"], "_extract_topics|Water on Earth")
            _check(failures, "recorded prompt", record["prompt"], prompt)
            _check(failures, "recorded system prompt", record["system_prompt"], SYSTEM)
        finally:
            dc.uninstall_supplied()


def test_hit_has_the_live_shape(failures: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        prompt = "Chapter Name: Properties of water\nList the topics."
        key = prompt_key(SYSTEM, prompt, JSON)
        reply = {"topics": [{"topic_name": "Properties of liquid water", "source_evidence": "It flows"}]}
        fenced = "```json\n" + json.dumps(reply) + "\n```"           # models often wrap JSON like this
        (store.responses / f"{key}.txt").write_text(fenced, encoding="utf-8")
        shim = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=fenced))], usage=None)
        want = dc._parse(shim, JSON)                                    # what a live reply would give
        dc.install_supplied(store)
        try:
            _check(failures, "async hit", asyncio.run(_extract_topics(prompt)), want)
            _check(failures, "sync hit", process_concepts_by_id(prompt), want)
            _check(failures, "shape", sorted(want), ["data", "input_tokens", "output_tokens"])
            _check(failures, "data", want["data"], reply)
            _check(failures, "tokens are zero", (want["input_tokens"], want["output_tokens"]), (0, 0))
            _check(failures, "nothing is pending once answered", store.keys_pending(), [])
        finally:
            dc.uninstall_supplied()


def test_drift_is_not_served(failures: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        old_prompt = "Chapter Name: Water\nThe chapter has 4 topics.\nList them."
        new_prompt = "Chapter Name: Water\nThe chapter has 5 topics.\nList them."
        old_key, new_key = prompt_key(SYSTEM, old_prompt, JSON), prompt_key(SYSTEM, new_prompt, JSON)
        dc.install_supplied(store)
        try:
            _expect_raises(failures, "first ask", SuppliedResponseMissing,
                           lambda: asyncio.run(_extract_topics(old_prompt)))
            (store.responses / f"{old_key}.txt").write_text('{"topics": []}', encoding="utf-8")
            exc = _expect_raises(failures, "a one-character edit must not be served", SuppliedResponseMissing,
                                 lambda: asyncio.run(_extract_topics(new_prompt)))
            if exc is not None and "DRIFTED" not in str(exc):
                failures.append("the drift was not reported")
            diffs = list(store.diffs.glob("*.diff"))
            _check(failures, "one diff written", len(diffs), 1)
            if diffs:
                text = diffs[0].read_text(encoding="utf-8")
                if "-The chapter has 4 topics." not in text or "+The chapter has 5 topics." not in text:
                    failures.append(f"the diff does not show the change: {text!r}")
            store.adopt(old_key[:10], new_key[:10])
            _check(failures, "adopted reply is served", asyncio.run(_extract_topics(new_prompt))["data"], {"topics": []})
            if not (store.responses / f"{new_key}.adopted_from").exists():
                failures.append("adopt() left no record of where the reply came from")
        finally:
            dc.uninstall_supplied()


def test_concurrent_misses_all_recorded(failures: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        dc.install_supplied(store)
        try:
            async def both():
                return await asyncio.gather(
                    _extract_topics("Chapter Name: A\nunit mapping"),
                    _extract_topics("Chapter Name: A\ntopics"),
                    return_exceptions=True,
                )
            results = asyncio.run(both())
            if not all(isinstance(r, SuppliedResponseMissing) for r in results):
                failures.append(f"both concurrent calls should raise SuppliedResponseMissing, got {results!r}")
            _check(failures, "both questions recorded in one round", len(store.keys_pending()), 2)
        finally:
            dc.uninstall_supplied()


def test_disallowed_caller(failures: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        dc.install_supplied(store)
        try:
            exc = _expect_raises(failures, "caller outside the allow-list", SuppliedResponseMissing,
                                 lambda: asyncio.run(evil_caller("Chapter Name: X\nhi")))
            if exc is not None and "not enabled" not in str(exc):
                failures.append(f"unexpected message: {exc}")
            _check(failures, "a refused call leaves no pending file", list(store.pending.glob("*.json")), [])
            _check(failures, "the default allow-list is the pipeline's four call sites",
                   sorted(DEFAULT_ALLOWED),
                   ["_extract_concepts", "_extract_topics", "map_unit", "process_concepts_by_id"])
        finally:
            dc.uninstall_supplied()


def test_invalid_reply(failures: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        prompt = "Chapter Name: Water\nhi"
        key = prompt_key(SYSTEM, prompt, JSON)
        (store.responses / f"{key}.txt").write_text("this is not json", encoding="utf-8")
        dc.install_supplied(store)
        try:
            exc = _expect_raises(failures, "invalid reply", SuppliedResponseInvalid,
                                 lambda: asyncio.run(_extract_topics(prompt)))
            if exc is not None and f"{key}.txt" not in str(exc):
                failures.append("the error does not name the reply file")
        finally:
            dc.uninstall_supplied()


def test_key_is_canonical(failures: list[str]) -> None:
    if prompt_key("a", "bc", None) == prompt_key("ab", "c", None):
        failures.append("system/prompt boundary collides")
    if prompt_key("s", "p", None) == prompt_key("s", "p", JSON):
        failures.append("response_format is not part of the key")
    _check(failures, "stable", prompt_key("s", "p", JSON), prompt_key("s", "p", {"type": "json_object"}))


def test_hook_removed(failures: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        dc.install_supplied(_store(tmp))
        dc.uninstall_supplied()
        _check(failures, "uninstalled", dc._supplied, None)
        exc = _expect_raises(failures, "provider error is back", DeepSeekUnavailableError,
                             lambda: asyncio.run(_extract_topics("hello")))
        if exc is not None and isinstance(exc, SuppliedResponseMissing):
            failures.append("still answering from the store after uninstall")


def main() -> int:
    failures: list[str] = []
    for test in (test_off_by_default, test_miss_then_pending, test_hit_has_the_live_shape,
                 test_drift_is_not_served, test_concurrent_misses_all_recorded,
                 test_disallowed_caller, test_invalid_reply, test_key_is_canonical, test_hook_removed):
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
