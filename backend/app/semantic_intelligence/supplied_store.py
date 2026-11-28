"""Answer the pipeline's LLM calls from files an assistant wrote - no provider, no spend.

    store = SuppliedStore("data/supplied_llm", run="g4water")
    deepseek_client.install_supplied(store)         # only a driver script does this
    await chapter_pipeline.run(extraction_id)       # every LLM call is now answered from files

The loop, one round at a time:

  1. A call whose prompt has no answer yet is written to <run>/pending/<key>.json
     (the whole system prompt, prompt and response format, plus who asked) and
     raises SuppliedResponseMissing - a subclass of DeepSeekUnavailableError, so no
     caller can mistake "unanswered" for "the model found nothing".
  2. The assistant reads the pending file, writes the model's reply - exactly the
     text a model would have returned, normally a JSON object - to
     <run>/responses/<key>.txt.
  3. Re-running the driver serves that reply. It is parsed by deepseek_client._parse,
     the same function a live reply goes through, so fence-stripping, JSON errors and
     the {"data", "input_tokens", "output_tokens"} shape are identical.

Everything downstream is the repo's own code: grounding, dedupe, quota, confidence
and the audit run on the supplied reply exactly as on a DeepSeek one. That is the
point - the score is measured from the book, not asserted by whoever wrote the reply.

Safety properties, each asserted in tests/test_supplied_llm.py:

  * Exact only. A reply is served only for the exact prompt it was written for
    (sha256 of the canonical JSON of system prompt, prompt and response format). A
    prompt that drifted by one character is NOT served: the near-miss is reported
    with a unified diff against the answered prompt, and reusing the old reply needs
    an explicit adopt(old, new).
  * Allow-listed callers. By default only the chapter pipeline's four call sites are
    served; anything else (the semantic-intelligence swarm, curriculum generation,
    tagging) is refused rather than half-run and left with partial output.
  * Never ambient. Nothing here is selected by a setting. A driver installs the
    store; the API process never does.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterable

from app.semantic_intelligence import deepseek_client as _client
from app.semantic_intelligence.deepseek_client import SuppliedResponseMissing

# The call sites of app.services.chapter_pipeline: unit mapping, topics, concepts,
# and the concept-enrichment pass.
DEFAULT_ALLOWED = frozenset({"map_unit", "_extract_topics", "_extract_concepts", "process_concepts_by_id"})

_CHAPTER_LINE = re.compile(r"^Chapter Name:\s*(.+?)\s*$", re.MULTILINE)
_SKIP_MODULES = {_client.__name__, __name__}


class SuppliedResponseInvalid(SuppliedResponseMissing):
    """A reply file exists but cannot be parsed as the model output it stands for."""


def prompt_key(system_prompt: str, prompt: str, response_format: dict | None) -> str:
    """Identity of a question: canonical JSON, so concatenation cannot collide."""
    blob = json.dumps([system_prompt or "", prompt, response_format or None],
                      ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _asker() -> tuple[str, str]:
    """(module, function) of whoever called the LLM client."""
    frame = sys._getframe(1)
    while frame is not None:
        module = frame.f_globals.get("__name__", "")
        if module not in _SKIP_MODULES:
            return module, frame.f_code.co_name
        frame = frame.f_back
    return "?", "?"


def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


class SuppliedStore:
    def __init__(self, root: Path | str, run: str, allowed: Iterable[str] | None = DEFAULT_ALLOWED):
        self.root = Path(root) / run
        self.pending = self.root / "pending"
        self.responses = self.root / "responses"
        self.diffs = self.root / "diffs"
        for folder in (self.pending, self.responses, self.diffs):
            folder.mkdir(parents=True, exist_ok=True)
        self.allowed = None if allowed is None else frozenset(allowed)

    # -- the hook deepseek_client calls -------------------------------------------------
    def resolve(self, prompt: str, system_prompt: str = "", response_format: dict | None = None) -> dict[str, Any]:
        module, func = _asker()
        if self.allowed is not None and func not in self.allowed:
            raise SuppliedResponseMissing(
                f"supplied responses are not enabled for {module}.{func}; "
                f"allowed callers: {sorted(self.allowed)}")

        key = prompt_key(system_prompt, prompt, response_format)
        answer = self.responses / f"{key}.txt"
        if answer.is_file():
            return self._parse(answer, response_format)

        match = _CHAPTER_LINE.search(prompt)
        record = {
            "key": key,
            "caller": f"{module}.{func}",
            "logical_id": f"{func}|{match.group(1) if match else ''}",
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "response_format": response_format,
            "system_prompt": system_prompt,
            "prompt": prompt,
            "prompt_chars": len(prompt) + len(system_prompt or ""),
        }
        record_path = self.pending / f"{key}.json"
        if not record_path.exists():
            _write_atomic(record_path, json.dumps(record, ensure_ascii=False, indent=2) + "\n")

        message = (f"no supplied reply for {record['caller']} (key {key[:12]}). "
                   f"Read {record_path} and write the model's reply to {answer}.")
        near = self._near_miss(record)
        if near:
            message += (f" This prompt DRIFTED from the answered {near[0][:12]}; diff at {near[1]}. "
                        f"If that reply still applies, adopt({near[0][:12]}..., {key[:12]}...) it explicitly.")
        raise SuppliedResponseMissing(message)

    # -- reading replies ----------------------------------------------------------------
    @staticmethod
    def _parse(path: Path, response_format: dict | None) -> dict[str, Any]:
        shim = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=path.read_text(encoding="utf-8")))],
            usage=None,
        )
        try:
            return _client._parse(shim, response_format)
        except (json.JSONDecodeError, ValueError) as exc:
            raise SuppliedResponseInvalid(f"the reply in {path} is not valid model output: {exc}") from exc

    # -- bookkeeping --------------------------------------------------------------------
    def keys_pending(self) -> list[str]:
        """Questions asked and not yet answered."""
        return sorted(p.stem for p in self.pending.glob("*.json") if not (self.responses / f"{p.stem}.txt").exists())

    def keys_answered(self) -> list[str]:
        return sorted(p.stem for p in self.responses.glob("*.txt"))

    def adopt(self, old_key: str, new_key: str) -> Path:
        """Reuse an answered reply for a drifted prompt. Always an explicit act."""
        old = self._full_key(old_key, self.responses, ".txt")
        new = self._full_key(new_key, self.pending, ".json")
        target = self.responses / f"{new}.txt"
        _write_atomic(target, (self.responses / f"{old}.txt").read_text(encoding="utf-8"))
        _write_atomic(self.responses / f"{new}.adopted_from", old + "\n")
        return target

    def _full_key(self, prefix: str, folder: Path, suffix: str) -> str:
        hits = [p.name[: -len(suffix)] for p in folder.glob(f"{prefix}*{suffix}")]
        if len(hits) != 1:
            raise ValueError(f"{prefix!r} matches {len(hits)} files in {folder}; need exactly one")
        return hits[0]

    def _near_miss(self, record: dict) -> tuple[str, Path] | None:
        """The most recent ANSWERED prompt asked by the same caller about the same chapter."""
        best: tuple[float, str, dict] | None = None
        for path in self.pending.glob("*.json"):
            old_key = path.stem
            if old_key == record["key"] or not (self.responses / f"{old_key}.txt").exists():
                continue
            try:
                old = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if old.get("logical_id") != record["logical_id"]:
                continue
            stamp = (self.responses / f"{old_key}.txt").stat().st_mtime
            if best is None or stamp > best[0]:
                best = (stamp, old_key, old)
        if best is None:
            return None
        _stamp, old_key, old = best
        diff = difflib.unified_diff(
            (old["system_prompt"] + "\n" + old["prompt"]).splitlines(),
            (record["system_prompt"] + "\n" + record["prompt"]).splitlines(),
            fromfile=f"answered {old_key[:12]}", tofile=f"asked {record['key'][:12]}", lineterm="", n=1)
        out = self.diffs / f"{record['key'][:12]}_vs_{old_key[:12]}.diff"
        _write_atomic(out, "\n".join(diff) + "\n")
        return old_key, out
