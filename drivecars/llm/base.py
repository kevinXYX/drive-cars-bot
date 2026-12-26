"""The shared types of the bot client layer: the result, the request, the backend base class and small helpers.

A *backend* (api, claude-code, fake, replay) makes exactly one request on one model at one effort and returns an
``LLMResult``. The ``BotGateway`` in ``drivecars.llm`` is the ``BotClient`` the pipeline talks to: it picks the
model and effort from the bot's settings, applies the cache, the budget and the circuit breaker, tries the
fallback models, and records the fields every llm_calls row needs.

Rules every part of this layer follows:

* The model's text is untrusted. It is parsed and validated, never echoed in an error message.
* A secret never reaches a message: error text goes through ``redact`` first.
* Nothing here reads the clock. Latency is measured by the gateway with an injectable monotonic clock.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, Protocol

from pydantic import BaseModel, ValidationError

from drivecars.alerts import safe_text, scrub_folders
from drivecars.config import Bot, BotMeta
from drivecars.llm.capabilities import model_for_attempt, plan_attempt

logger = logging.getLogger("drivecars.llm")

BETA_SERVER_FALLBACK = "server-side-fallback-2026-07-01"
# Failures a different model can cure: the provider is overloaded, broken or too slow. A refusal, a bad request
# or a rate limit is not cured by trying another model, so those never use fallback_models.
FALLBACK_CODES = frozenset({"overloaded", "server_error", "timeout"})
# Failures of the backend itself. Only these count toward the circuit breaker: a refusal, a bad answer or a cut-off
# reply means the backend worked, so it resets the count instead. (budget_cap is claude's own per-call cap.)
BACKEND_FAULT_CODES = frozenset(
    {
        "timeout",
        "connection",
        "overloaded",
        "server_error",
        "rate_limited",
        "auth",
        "api_error",
        "sdk_error",
        "cli_error",
        "cli_bad_output",
        "usage_limit",
        "launch_failed",
    }
)
# Failures nothing can cure within the run: no retry, no escalation model, no other model. The roles treat them as fatal.
TERMINAL_CODES = frozenset({"replay_miss", "usage_limit", "circuit_open"})

_KEY_SHAPE = re.compile(r"sk-ant-[A-Za-z0-9_\-]{6,}")


class BackendUnavailable(Exception):
    """The backend cannot be built: the API key is missing or the claude program is not installed."""


@dataclass(frozen=True)
class Usage:
    """Token counts of one call. ``input_tokens`` already excludes the cached tokens."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0


@dataclass(frozen=True)
class LLMResult:
    """What one bot call came back with. A failed call has ``ok`` False, ``parsed`` None and an ``error``.

    ``error_code`` is the machine name of the failure: refusal, max_tokens, bad_stop_reason, empty_output,
    invalid_json, schema_violation, timeout, overloaded, server_error, rate_limited, auth, bad_request,
    connection, api_error, cli_error, cli_bad_output (claude printed no JSON result), usage_limit, budget_cap,
    launch_failed, replay_miss, circuit_open.
    ``alert_code`` is set when the call should raise an alert (backend_circuit_open, budget_exceeded).
    ``warnings`` lists "code: message" notes about the call (a skipped server fallback, an unknown model).
    """

    parsed: BaseModel | None
    ok: bool
    error: str | None
    stop_reason: str | None
    model_used: str | None
    usage: Usage
    cost_usd: float
    cost_is_estimate: bool
    latency_ms: int
    backend: str
    # Recorded on every result and every llm_calls row.
    bot: str = ""
    responsibility: str = ""
    model_requested: str = ""
    effort: str | None = None
    prompt_hash: str = ""
    rules_hash: str = ""
    api_request_id: str | None = None
    cached: bool = False
    error_code: str | None = None
    alert_code: str | None = None
    models_tried: tuple[str, ...] = ()
    attempt: int = 0
    warnings: tuple[str, ...] = ()

    @property
    def is_backend_fault(self) -> bool:
        """True for a failure of the backend itself (these count toward the circuit breaker)."""
        return not self.ok and self.error_code in BACKEND_FAULT_CODES

    @property
    def terminal(self) -> bool:
        """True when nothing can cure the failure within the run: do not retry, escalate or fall back."""
        return not self.ok and self.error_code in TERMINAL_CODES

    def shown_error(self, root: Path | str | None = None) -> str | None:
        """The error as it is stored (llm_calls) and streamed (the activity): the same clean line as the breaker's cause
        (``backend_error_text``), with the workspace ``root`` shown as "." and the home folder as "~". The result keeps
        the backend's own text. A circuit-open call's text is made from a cause that was cleaned when the circuit
        opened, so it is left as it is: it is escaped once."""
        if not self.error or self.error_code == "circuit_open":
            return self.error
        return backend_error_text(self.error, root)

    def as_llm_call(self, root: Path | str | None = None) -> dict[str, Any]:
        """The llm_calls columns for this call, ready for ``LlmCallRow(run_id=..., **result.as_llm_call(root))``.
        ``root`` is the workspace folder: the error text is cleaned of it and of the home folder (``shown_error``)."""
        return {
            "bot": self.bot,
            "responsibility": self.responsibility,
            "backend": self.backend,
            "model_requested": self.model_requested,
            "model_used": self.model_used,
            "effort": self.effort,
            "input_tokens": self.usage.input_tokens,
            "output_tokens": self.usage.output_tokens,
            "cache_write_tokens": self.usage.cache_write_tokens,
            "cache_read_tokens": self.usage.cache_read_tokens,
            "cost_usd": self.cost_usd,
            "cost_is_estimate": self.cost_is_estimate,
            "latency_ms": self.latency_ms,
            "ok": self.ok,
            "error": self.shown_error(root),
            "stop_reason": self.stop_reason,
            "prompt_hash": self.prompt_hash,
            "rules_hash": self.rules_hash,
            "api_request_id": self.api_request_id,
            "cached": self.cached,
        }


def failed(
    backend: str,
    code: str,
    error: str,
    *,
    stop_reason: str | None = None,
    model_used: str | None = None,
    usage: Usage | None = None,
    cost_usd: float = 0.0,
    cost_is_estimate: bool = False,
    api_request_id: str | None = None,
    warnings: tuple[str, ...] = (),
) -> LLMResult:
    """A failed result. Backends use it so every failure has the same shape."""
    return LLMResult(
        parsed=None,
        ok=False,
        error=error,
        stop_reason=stop_reason,
        model_used=model_used,
        usage=usage or Usage(),
        cost_usd=cost_usd,
        cost_is_estimate=cost_is_estimate,
        latency_ms=0,
        backend=backend,
        api_request_id=api_request_id,
        error_code=code,
        warnings=warnings,
    )


@dataclass
class RunContext:
    """What the pipeline tells the client about the run. ``emit(event_type, payload)`` is the activity callback.

    The pipeline wires ``emit`` to state/activity.jsonl and adds the sequence number, the time and the trace ids there.
    """

    run_id: str = ""
    rules_hash: str = ""
    emit: Callable[[str, dict[str, Any]], None] | None = None

    def event(self, event_type: str, payload: dict[str, Any]) -> None:
        """Send one activity event. A broken callback must never break a bot call, so it is logged and dropped."""
        if self.emit is None:
            return
        try:
            self.emit(event_type, payload)
        except Exception:  # noqa: BLE001 - the dashboard feed is best effort
            logger.warning("activity callback failed for %s", event_type)


@dataclass(frozen=True)
class Request:
    """One request on one model, as a backend receives it."""

    bot: str
    responsibility: str
    model: str
    effort: str | None
    system: str
    user: str
    schema: type[BaseModel]
    max_tokens: int
    server_fallback: bool
    timeout_s: float
    max_budget_usd: float | None = None
    rules_hash: str = ""


class Backend(ABC):
    """One way to reach a model. ``send`` makes one request and never raises for an ordinary failure."""

    name: ClassVar[str]
    # The cache family: api and claude-code answers are kept apart, because their outputs differ.
    family: ClassVar[str]
    cacheable: ClassVar[bool] = True  # the gateway caches its ok answers
    metered: ClassVar[bool] = True  # its requests count against the budget and the circuit breaker

    @abstractmethod
    def send(self, req: Request) -> LLMResult:
        """Make the request. Failures come back as a failed result; only a programming error raises."""


class BotClient(Protocol):
    """What the pipeline calls. ``attempt`` is 0 for the first try, 1 for the first retry, 2 after the second failure."""

    def call(
        self,
        bot: Bot | BotMeta,
        system: str,
        user: str,
        schema: type[BaseModel],
        *,
        run_ctx: RunContext | None = None,
        attempt: int = 0,
        n_items: int | None = None,
    ) -> LLMResult: ...


# ---------------------------------------------------------------------------------------------------------
# Policy: model and effort per attempt
# ---------------------------------------------------------------------------------------------------------


def bot_meta(bot: Bot | BotMeta) -> BotMeta:
    """The settings of a bot, whether the caller holds the loaded Bot or just its BotMeta."""
    return bot.meta if isinstance(bot, Bot) else bot


def effort_for(meta: BotMeta, attempt: int = 0, n_items: int | None = None) -> str | None:
    """The effort to send, or None to send none (see ``capabilities.plan_attempt`` for the rules)."""
    return plan_attempt(meta, attempt, n_items).effort


def model_for(meta: BotMeta, attempt: int = 0) -> str:
    """The model to ask: the bot's own until the second failure, then ``escalate_model`` if there is one."""
    return model_for_attempt(meta, attempt)


# ---------------------------------------------------------------------------------------------------------
# Hashes, schemas and safe text
# ---------------------------------------------------------------------------------------------------------


def prompt_hash(system: str, user: str) -> str:
    """A short fingerprint of the prompt, for the run log and provenance. It identifies, it does not store."""
    digest = hashlib.sha256(system.encode("utf-8", "surrogatepass") + b"\0" + user.encode("utf-8", "surrogatepass"))
    return digest.hexdigest()[:16]


def schema_json(schema: type[BaseModel] | Mapping[str, Any] | str) -> str:
    """The schema as canonical compact JSON (sorted keys, ASCII): the cache key part and the --json-schema value."""
    if isinstance(schema, str):
        return schema
    if isinstance(schema, Mapping):
        doc: Any = dict(schema)
    elif isinstance(schema, type) and issubclass(schema, BaseModel):
        doc = schema.model_json_schema()
    else:
        raise TypeError(f"schema must be a Pydantic model class, a mapping or JSON text, not {type(schema).__name__}")
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def clip(text: str, limit: int = 300) -> str:
    """Collapse whitespace and cut long text, so an error stays one short line."""
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[: limit - 3] + "..."


def redact(text: str, secrets: tuple[str, ...] = ()) -> str:
    """Remove any secret from text: the known values, and anything shaped like an Anthropic key."""
    for secret in secrets:
        if len(secret) >= 6:
            text = text.replace(secret, "[redacted]")
    return _KEY_SHAPE.sub("[redacted]", text)


def backend_error_text(text: object, root: Path | str | None = None, limit: int = 300) -> str:
    """A backend's own error text, for people: the workspace folder shown as "." and the home folder as "~" (the way
    an exception's text is), then one printable line with key shapes redacted (``safe_text``), cut to ``limit``
    keeping the start. The circuit breaker's cause, the run warning and alert, the fallback decision line and
    doctor's version line all use it, and no other form of the text reaches a person."""
    return safe_text(scrub_folders(str(text), root), limit)


def last_error_note(backend: str, cause: str) -> str:
    """The words that end a warning or an alert message about an open circuit: what the backend last said."""
    return f"; the last error from {backend} was: {cause}"


def validation_problems(exc: ValidationError) -> str:
    """The field paths and messages of a validation error, without the offending values (they are untrusted)."""
    parts = []
    for item in exc.errors(include_input=False, include_url=False)[:5]:
        where = ".".join(str(p) for p in item.get("loc", ())) or "(root)"
        parts.append(f"{where}: {item.get('msg', 'invalid')}")
    return clip("; ".join(parts), 400)


def parse_structured(value: Any, schema: type[BaseModel]) -> tuple[BaseModel | None, str | None, str | None]:
    """Turn a model's output (JSON text or an already decoded object) into the schema's instance.

    Returns ``(parsed, error_code, error)``: the first is None exactly when the second and third are set.
    Text may be wrapped in a Markdown code fence. The model's own words never appear in the error.
    """
    obj = value
    if isinstance(value, str):
        text = value.strip()
        fence = re.match(r"^```[A-Za-z]*\s*\n?(.*?)\n?```$", text, re.DOTALL)
        if fence:
            text = fence.group(1).strip()
        try:
            obj = json.loads(text)
        except ValueError as exc:
            return None, "invalid_json", f"the reply is not valid JSON ({clip(str(exc), 120)})"
    try:
        return schema.model_validate(obj), None, None
    except ValidationError as exc:
        return None, "schema_violation", f"the reply does not match the schema: {validation_problems(exc)}"
