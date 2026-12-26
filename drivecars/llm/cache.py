"""The response cache.

An identical bot call gets its recorded answer at no cost. The key is the sha256 of the request: the backend
family, the model asked for, the effort sent, the system text, the user text, the schema and the rules hash. An
answer that a fallback model gave is stored under the key of the request as asked, with the model that really
answered inside the entry, so a replay returns what happened. One file per answer, named by its key, under
the cache path in config. A file holds the answer and its metadata, never the prompts (a prompt can hold listing
and reply text). Writes are atomic: a temp file in the same folder, then ``os.replace``.

The replay backend reads the same files, so an answer recorded from a real api or claude-code run can be played
back in tests with no network.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError

from drivecars.llm.base import LLMResult, Usage, schema_json

logger = logging.getLogger("drivecars.llm")

ENTRY_VERSION = 1
_KEY = re.compile(r"[0-9a-f]{64}")


def cache_key(
    family: str,
    model: str,
    effort: str | None,
    system: str,
    user: str,
    schema: type[BaseModel] | str,
    rules_hash: str = "",
) -> str:
    """The cache key. The parts are JSON-encoded together, so none of them can slide into another."""
    parts = [family, model, effort, system, user, schema_json(schema), rules_hash]
    text = json.dumps(parts, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(text.encode("ascii")).hexdigest()


@dataclass(frozen=True)
class CacheHit:
    """A recorded answer."""

    parsed: BaseModel
    model_used: str | None
    stop_reason: str | None
    api_request_id: str | None

    def to_result(self, backend: str) -> LLMResult:
        """The hit as a result: cost 0, no tokens spent, flagged cached."""
        return LLMResult(
            parsed=self.parsed,
            ok=True,
            error=None,
            stop_reason=self.stop_reason,
            model_used=self.model_used,
            usage=Usage(),
            cost_usd=0.0,
            cost_is_estimate=False,
            latency_ms=0,
            backend=backend,
            api_request_id=self.api_request_id,
            cached=True,
        )


class ResponseCache:
    """Answers on disk, keyed by ``cache_key``."""

    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)
        self._lock = threading.Lock()

    def _path(self, key: str) -> Path | None:
        return self.directory / f"{key}.json" if _KEY.fullmatch(key) else None

    def get(self, key: str, schema: type[BaseModel]) -> CacheHit | None:
        """The recorded answer, or None. A missing, unreadable or no-longer-valid file is a miss, never an error."""
        return self.lookup(key, schema)[0]

    def lookup(self, key: str, schema: type[BaseModel]) -> tuple[CacheHit | None, str | None]:
        """``(hit, problem)``. A missing file is a plain miss; a file that is there but cannot be used is a miss with
        a ``problem`` (a short reason, never any of the file's text), so the caller can warn about it."""
        path = self._path(key)
        if path is None:
            return None, None
        try:
            with self._lock:
                raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None, None
        except (OSError, UnicodeError):
            return None, "the cached answer is unreadable (cannot read the file)"
        try:
            entry: Any = json.loads(raw)
        except ValueError:
            return None, "the cached answer is unreadable (not valid JSON)"
        if not isinstance(entry, dict) or entry.get("version") != ENTRY_VERSION:
            return None, "the cached answer is unreadable (unsupported entry version)"
        try:
            parsed = schema.model_validate(entry["parsed"])
        except (KeyError, ValidationError):
            return None, "the cached answer is unreadable (it no longer matches the schema)"
        hit = CacheHit(
            parsed=parsed,
            model_used=_text(entry.get("model_used")),
            stop_reason=_text(entry.get("stop_reason")),
            api_request_id=_text(entry.get("api_request_id")),
        )
        return hit, None

    def put(self, key: str, result: LLMResult, *, family: str, model: str, effort: str | None) -> None:
        """Record an ok answer. A cache that cannot be written is logged and skipped: it never fails a call."""
        path = self._path(key)
        if path is None or not result.ok or result.parsed is None:
            return
        entry = {
            "version": ENTRY_VERSION,
            "family": family,
            "model": model,
            "effort": effort,
            "model_used": result.model_used,
            "stop_reason": result.stop_reason,
            "api_request_id": result.api_request_id,
            "usage": {
                "input_tokens": result.usage.input_tokens,
                "output_tokens": result.usage.output_tokens,
                "cache_write_tokens": result.usage.cache_write_tokens,
                "cache_read_tokens": result.usage.cache_read_tokens,
            },
            "cost_usd": result.cost_usd,
            "parsed": result.parsed.model_dump(mode="json"),
        }
        temp_name: str | None = None
        try:
            with self._lock:
                self.directory.mkdir(parents=True, exist_ok=True)
                fd, temp_name = tempfile.mkstemp(dir=self.directory, prefix=".tmp-", suffix=".json")
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(entry, handle, ensure_ascii=False, indent=1, sort_keys=True)
                os.replace(temp_name, path)
                temp_name = None
        except OSError as exc:
            logger.warning("response cache write failed: %s", type(exc).__name__)
        finally:
            if temp_name is not None:
                with contextlib.suppress(OSError):
                    os.unlink(temp_name)


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) else None
