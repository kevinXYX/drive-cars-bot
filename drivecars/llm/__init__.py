"""The bot client layer: backends, response cache, replay, cost, budget and circuit breaker.

The pipeline talks to one object, a ``BotGateway``, through ``BotClient.call``. Per call it:

1. picks the model and effort from the bot's settings and the attempt number (``capabilities.plan_attempt``);
2. answers from the response cache when it can, at cost 0 (api and claude-code only; ``--no-cache`` turns it off).
   The cache is keyed on the request as asked (the bot's own model, not a fallback), so a fallback model's answer
   is found again;
3. checks the call cap and, with the call's own cost estimate added, the run and day cost caps (``BudgetExceeded``),
   and the circuit breaker (alert ``backend_circuit_open``). Only backend faults count toward the breaker; a usage
   limit opens it at once. The breaker keeps the cleaned error text of the fault that opened it (the cause), and
   the error of a call the open circuit refuses ends with it;
4. sends one request to the bot's backend and, on overload, a 5xx or a timeout, to each ``fallback_models`` entry.
   Server-side fallback is sent only to a model the capability table says supports it (skipped quietly otherwise);
5. records on the result everything an llm_calls row needs, and emits ``bot_call_started``, ``bot_call_warning``
   (an unreadable cache entry, an answering model with no price) and ``bot_call_finished`` through ``run_ctx.emit``.

Retrying after a validation failure is the caller's job (the roles have the validator errors to add to the prompt); it asks
for a retry by passing ``attempt=1``, and ``attempt=2`` once that fails too (the escalation model).
"""

from __future__ import annotations

import itertools
import logging
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from drivecars.config import AppConfig, Bot, BotMeta, Vocabulary
from drivecars.llm.api import ApiBackend
from drivecars.llm.base import (
    FALLBACK_CODES,
    Backend,
    BackendUnavailable,
    BotClient,
    LLMResult,
    Request,
    RunContext,
    Usage,
    backend_error_text,
    bot_meta,
    failed,
    prompt_hash,
    schema_json,
)
from drivecars.llm.budget import (
    ALERT_BUDGET_EXCEEDED,
    ALERT_CIRCUIT_OPEN,
    Budget,
    BudgetExceeded,
    CircuitBreaker,
)
from drivecars.llm.cache import ResponseCache, cache_key
from drivecars.llm.capabilities import plan_attempt, supports_server_fallback
from drivecars.llm.claude_code import ClaudeCodeBackend
from drivecars.llm.cost import estimate_cost
from drivecars.llm.fake import FakeBackend
from drivecars.llm.replay import ReplayBackend

logger = logging.getLogger("drivecars.llm")

BACKEND_NAMES = ("api", "claude-code", "fake", "replay")


class BotGateway:
    """The ``BotClient`` of one run: cache, budget and circuit breaker around the backends."""

    def __init__(
        self,
        app: AppConfig,
        root: Path,
        *,
        backend: str | None = None,
        use_cache: bool = True,
        budget: Budget | None = None,
        day_spent: float = 0.0,
        breaker: CircuitBreaker | None = None,
        backends: Mapping[str, Backend] | None = None,
        clock: Callable[[], float] = time.monotonic,
        vocabulary: Vocabulary | None = None,
        sold_intent: str = "sold",
        business: str | None = None,
    ) -> None:
        """``backend`` is the run's backend (default: the one in config); a bot's own ``backend`` overrides it.

        ``backends`` holds ready-made backends by name (tests pass stubs); any other name is built on first use, so
        a missing key only matters once an api call is really made. ``clock`` is read for latency and nothing else.
        ``day_spent`` is what earlier runs of the same day already cost (the pipeline reads it from the llm_calls table); it
        counts toward ``limits.max_cost_usd_per_day``. It is ignored when a ready-made ``budget`` is passed.
        ``vocabulary``: the pack's words, which the fake backend writes its text with; ``sold_intent``: the name of the
        pack's reply intent for an item no longer available, which the fake backend answers with; ``business``: the pack's
        title, which the fake backend's enquiries open with.
        """
        self.app = app
        self.root = Path(root)
        self.default_backend = backend or app.backend
        self.cache = ResponseCache(self.root / app.paths.cache)
        self.budget = budget or Budget.from_limits(app.limits, day_spent)
        self.breaker = breaker or CircuitBreaker(app.limits.circuit_breaker_failures)
        self._use_cache = use_cache and app.cache.enabled
        self.vocabulary = vocabulary
        self.sold_intent = sold_intent
        self.business = business
        self._backends: dict[str, Backend] = dict(backends or {})
        self._backend_lock = threading.Lock()
        self._clock = clock
        self._ids = itertools.count(1)
        self._id_lock = threading.Lock()

    # -- backends ------------------------------------------------------------------------------------------

    def backend(self, name: str) -> Backend:
        """The backend of that name, built on first use. Raises BackendUnavailable (no key, no claude program)."""
        with self._backend_lock:
            if name not in self._backends:
                self._backends[name] = self._build(name)
            return self._backends[name]

    def _build(self, name: str) -> Backend:
        if name == "api":
            return ApiBackend(self.app)
        if name == "claude-code":
            return ClaudeCodeBackend(self.app)
        if name == "fake":
            return FakeBackend(vocabulary=self.vocabulary, sold_intent=self.sold_intent, business=self.business)
        if name == "replay":
            return ReplayBackend(self.cache)
        raise ValueError(f"unknown backend {name!r}: use one of {', '.join(BACKEND_NAMES)}")

    # -- the call ------------------------------------------------------------------------------------------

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
        call_id: str | None = None,
    ) -> LLMResult:
        """Run one bot call. Returns a result (ok or failed); raises BudgetExceeded at a call or cost cap.

        ``call_id`` names the call in its activity events. A caller whose calls run on several threads at once passes
        one built from what the call is for (the run's recorder: phase, task, turn), so the same run always writes the
        same ids; left out, the gateway counts the calls in the order they arrive (call-1, call-2 ...)."""
        meta = bot_meta(bot)
        ctx = run_ctx or RunContext()
        name = meta.backend or self.default_backend
        backend = self.backend(name)
        plan = plan_attempt(meta, attempt, n_items)
        model, effort = plan.model, plan.effort
        ident: dict[str, Any] = {
            "bot": meta.name,
            "responsibility": meta.responsibility,
            "backend": name,
            "model_requested": model,
            "effort": effort,
            "prompt_hash": prompt_hash(system, user),
            "rules_hash": ctx.rules_hash,
            "attempt": attempt,
        }
        schema_text = schema_json(schema)
        use_cache = self._use_cache and backend.cacheable
        trace = _CallTrace(ctx, call_id or self._next_call_id(), ident, model)
        for note in plan.warnings:
            trace.warn("effort_unknown_model", note)

        # The key is the request as asked (the bot's own model), whichever model ends up answering it.
        key = cache_key(backend.family, model, effort, system, user, schema_text, ctx.rules_hash) if use_cache else ""
        if use_cache:
            started = self._clock()
            hit, problem = self.cache.lookup(key, schema)
            if problem:
                trace.warn("cache_entry_unreadable", problem)
            if hit is not None:
                cached = replace(hit.to_result(name), latency_ms=self._ms(started), warnings=trace.notes(), **ident)
                trace.start()
                self._finish(ctx, trace.call_id, cached)
                return cached

        tried: list[str] = []
        total_ms = 0
        result: LLMResult | None = None
        try:
            for model_now in _model_chain(model, meta.fallback_models):
                if backend.metered and self.breaker.is_open(backend.name):
                    result = self._circuit_open(name, backend.name)
                    trace.start()
                    break
                # Reserve the call and its estimated cost first, so a cap is never passed (raises BudgetExceeded).
                reserved = 0.0
                if backend.metered:
                    estimate = estimate_cost(
                        self.app.prices_usd_per_mtok, model_now, system, user, schema_text, meta.max_tokens
                    )
                    reserved = self.budget.begin_call(estimate)
                request = Request(
                    bot=meta.name,
                    responsibility=meta.responsibility,
                    model=model_now,
                    effort=effort,
                    system=system,
                    user=user,
                    schema=schema,
                    max_tokens=meta.max_tokens,
                    # Sent only where the capability table says the model supports it; otherwise skipped, quietly
                    # (doctor already warns once about a bot that asks for it on a model that cannot).
                    server_fallback=meta.server_fallback and supports_server_fallback(model_now),
                    timeout_s=self.app.limits.call_timeout_s,
                    # What is left once the other calls in flight have taken their reservations (a run makes calls in
                    # parallel); this call's own reservation is not subtracted from itself.
                    max_budget_usd=self.budget.remaining_cost(reserved) if backend.metered else None,
                    rules_hash=ctx.rules_hash,
                )
                trace.start()
                began = self._clock()
                try:
                    result = backend.send(request)
                except BaseException:
                    if backend.metered:
                        self.budget.settle(reserved, 0.0)
                    raise
                total_ms += self._ms(began)
                tried.append(model_now)
                for note in result.warnings:  # a warning from the backend (an unpriced answering model)
                    code, _, message = note.partition(": ")
                    trace.warn(code, message)
                if backend.metered:
                    self.budget.settle(reserved, result.cost_usd)  # the estimate gives way to what it really cost
                    fault = result.is_backend_fault
                    opened = self.breaker.record(
                        backend.name, not fault, trip=result.error_code == "usage_limit",
                        cause=backend_error_text(result.error or "", self.root) if fault else None,
                    )
                    if opened:
                        result = replace(result, alert_code=ALERT_CIRCUIT_OPEN)
                if result.ok or result.error_code not in FALLBACK_CODES:
                    break
        except Exception as exc:
            if isinstance(exc, BudgetExceeded):
                trace.start()  # a refused call still gets its started and finished pair
            if trace.started:
                code = "budget_exceeded" if isinstance(exc, BudgetExceeded) else "internal_error"
                text = str(exc) if isinstance(exc, BudgetExceeded) else type(exc).__name__
                aborted = replace(
                    failed(name, code, text), latency_ms=total_ms, models_tried=tuple(tried), warnings=trace.notes(),
                    **ident, alert_code=ALERT_BUDGET_EXCEEDED if isinstance(exc, BudgetExceeded) else None,
                )
                self._finish(ctx, trace.call_id, aborted)
            raise

        assert result is not None  # the chain always has at least the requested model
        final = replace(result, latency_ms=total_ms, models_tried=tuple(tried), warnings=trace.notes(), **ident)
        if final.ok and use_cache:
            self.cache.put(key, final, family=backend.family, model=model, effort=effort)
        self._finish(ctx, trace.call_id, final)
        return final

    # -- helpers -------------------------------------------------------------------------------------------

    def _circuit_open(self, backend: str, breaker_name: str) -> LLMResult:
        """The result of a call the open circuit refused. It says what the backend last said when it opened the
        circuit (``breaker_name`` is the name the breaker keeps it under), when that is known."""
        text = (
            f"{ALERT_CIRCUIT_OPEN}: {backend} failed {self.breaker.threshold} times in a row, "
            "so its calls are skipped for the rest of this run"
        )
        cause = self.breaker.cause(breaker_name)
        if cause:
            text += f"; the last error was: {cause}"
        return replace(failed(backend, "circuit_open", text), alert_code=ALERT_CIRCUIT_OPEN)

    def _next_call_id(self) -> str:
        with self._id_lock:
            return f"call-{next(self._ids)}"

    def _ms(self, since: float) -> int:
        return max(int(round((self._clock() - since) * 1000)), 0)

    def _finish(self, ctx: RunContext, call_id: str, result: LLMResult) -> None:
        ctx.event("bot_call_finished", _finished_payload(call_id, result, self.root))
        logger.info(
            "bot call: bot=%s backend=%s model=%s ok=%s cached=%s cost_usd=%.5f latency_ms=%d error_code=%s",
            result.bot,
            result.backend,
            result.model_used or result.model_requested,
            result.ok,
            result.cached,
            result.cost_usd,
            result.latency_ms,
            result.error_code,
        )


class _CallTrace:
    """The started and warning events of one call, in order, and the warnings that go on its result.

    A warning raised before the call has started (an unreadable cache entry, an unknown model) waits and is sent right
    after ``bot_call_started``, so every start is first and every finish is last.
    """

    def __init__(self, ctx: RunContext, call_id: str, ident: Mapping[str, Any], model: str) -> None:
        self.ctx = ctx
        self.call_id = call_id
        self.ident = ident
        self.model = model
        self.started = False
        self._notes: list[tuple[str, str]] = []
        self._waiting: list[tuple[str, str]] = []

    def notes(self) -> tuple[str, ...]:
        return tuple(f"{code}: {message}" for code, message in self._notes)

    def warn(self, code: str, message: str) -> None:
        self._notes.append((code, message))
        if self.started:
            self._send(code, message)
        else:
            self._waiting.append((code, message))

    def start(self) -> None:
        if self.started:
            return
        self.started = True
        self.ctx.event("bot_call_started", _started_payload(self.call_id, self.ident, self.model))
        for code, message in self._waiting:
            self._send(code, message)
        self._waiting.clear()

    def _send(self, code: str, message: str) -> None:
        self.ctx.event(
            "bot_call_warning",
            {
                "call_id": self.call_id,
                "bot": self.ident["bot"],
                "responsibility": self.ident["responsibility"],
                "backend": self.ident["backend"],
                "code": code,
                "message": message,
            },
        )


def _model_chain(model: str, fallbacks: list[str]) -> list[str]:
    """The model first, then each fallback model once (a repeat of an earlier model is dropped)."""
    chain = [model]
    for name in fallbacks:
        if name not in chain:
            chain.append(name)
    return chain


def _started_payload(call_id: str, ident: Mapping[str, Any], model: str) -> dict[str, Any]:
    return {
        "call_id": call_id,
        "bot": ident["bot"],
        "responsibility": ident["responsibility"],
        "backend": ident["backend"],
        "attempt": ident["attempt"],
        "effort": ident["effort"],
        "prompt_hash": ident["prompt_hash"],
        "gen_ai.operation.name": "chat",
        "gen_ai.agent.name": ident["bot"],
        "gen_ai.request.model": model,
    }


def _finished_payload(call_id: str, r: LLMResult, root: Path) -> dict[str, Any]:
    return {
        "call_id": call_id,
        "bot": r.bot,
        "responsibility": r.responsibility,
        "backend": r.backend,
        "attempt": r.attempt,
        "effort": r.effort,
        "ok": r.ok,
        "error": r.shown_error(root),
        "error_code": r.error_code,
        "alert_code": r.alert_code,
        "stop_reason": r.stop_reason,
        "cached": r.cached,
        "cost_usd": r.cost_usd,
        "cost_is_estimate": r.cost_is_estimate,
        "latency_ms": r.latency_ms,
        "api_request_id": r.api_request_id,
        "models_tried": list(r.models_tried),
        "gen_ai.operation.name": "chat",
        "gen_ai.agent.name": r.bot,
        "gen_ai.request.model": r.model_requested,
        "gen_ai.response.model": r.model_used,
        "gen_ai.usage.input_tokens": r.usage.input_tokens,
        "gen_ai.usage.output_tokens": r.usage.output_tokens,
        "cache_write_tokens": r.usage.cache_write_tokens,
        "cache_read_tokens": r.usage.cache_read_tokens,
    }


__all__ = [
    "ALERT_BUDGET_EXCEEDED",
    "ALERT_CIRCUIT_OPEN",
    "BACKEND_NAMES",
    "ApiBackend",
    "Backend",
    "BackendUnavailable",
    "BotClient",
    "BotGateway",
    "Budget",
    "BudgetExceeded",
    "CircuitBreaker",
    "ClaudeCodeBackend",
    "FakeBackend",
    "LLMResult",
    "ReplayBackend",
    "Request",
    "ResponseCache",
    "RunContext",
    "Usage",
]
