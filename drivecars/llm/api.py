"""The api backend: the Anthropic SDK, with the key from ANTHROPIC_API_KEY (docs: 2026-12-20-sdk-notes.md).

The call shape: ``client.beta.messages.create`` with the schema in ``output_config["format"]`` (built by the SDK's
own ``to_json_output_format``, the same schema ``parse`` would send), the effort in ``output_config`` (left out when
the effort is null), the system text marked for prompt caching, and the server-side refusal fallback beta when the
request asks for it. It never sends temperature, top_p, top_k, a thinking setting, a forced tool choice or an
assistant prefill: this API version rejects all of them.

``create`` is used instead of ``parse`` because ``parse`` validates the reply inside the call and raises, which hides
the response: its stop_reason and usage (the tokens were spent) would be lost. Here the response is read first, the
stop_reason is checked, usage is priced, and only then is the text validated against the schema.

The key is read from the environment only when this backend is built, is handed straight to the SDK client and
is kept nowhere else but a private list used to scrub error text. It is never printed, logged or written.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Mapping
from typing import Any

import anthropic

# A private SDK module: the SDK is pinned in requirements.lock, so re-check this import whenever it is upgraded.
from anthropic.lib._parse._transform import to_json_output_format

from drivecars.config import AppConfig
from drivecars.llm.base import (
    BETA_SERVER_FALLBACK,
    Backend,
    BackendUnavailable,
    LLMResult,
    Request,
    Usage,
    clip,
    failed,
    parse_structured,
    redact,
)
from drivecars.llm.cost import estimate_request_cost, priced_usage

logger = logging.getLogger("drivecars.llm")

KEY_VARIABLE = "ANTHROPIC_API_KEY"


class ApiBackend(Backend):
    name = "api"
    family = "api"

    def __init__(
        self,
        app: AppConfig,
        *,
        client: Any = None,
        client_factory: Callable[..., Any] | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        """Build the backend. Pass ``client`` (a stub) in tests; otherwise the key is read from the environment now."""
        self._prices = app.prices_usd_per_mtok
        self._secrets: tuple[str, ...] = ()
        if client is None:
            key = (environ if environ is not None else os.environ).get(KEY_VARIABLE, "").strip()
            if not key:
                raise BackendUnavailable(f"{KEY_VARIABLE} is missing: set it in the environment before an api run")
            factory = client_factory or anthropic.Anthropic
            client = factory(api_key=key, max_retries=app.limits.sdk_max_retries, timeout=app.limits.call_timeout_s)
            self._secrets = (key,)
        self._client = client

    def __repr__(self) -> str:
        return "ApiBackend()"

    def _scrub(self, text: str) -> str:
        return clip(redact(text, self._secrets))

    def send(self, req: Request) -> LLMResult:
        output_config: dict[str, Any] = {"format": to_json_output_format(req.schema)}
        if req.effort is not None:
            output_config["effort"] = req.effort
        kwargs: dict[str, Any] = {
            "model": req.model,
            "max_tokens": req.max_tokens,
            "messages": [{"role": "user", "content": req.user}],
            "output_config": output_config,
            "timeout": req.timeout_s,
        }
        if req.system:
            kwargs["system"] = [{"type": "text", "text": req.system, "cache_control": {"type": "ephemeral"}}]
        if req.server_fallback:
            kwargs["betas"] = [BETA_SERVER_FALLBACK]
            kwargs["fallbacks"] = "default"
        try:
            response = self._client.beta.messages.create(**kwargs)
        except anthropic.AnthropicError as exc:
            return self._api_error(exc, req)
        return self._read(response, req)

    def _read(self, response: Any, req: Request) -> LLMResult:
        stop = getattr(response, "stop_reason", None)
        raw_usage = getattr(response, "usage", None)
        hops = _hops(raw_usage, req.model)
        # The model that served the answer: the response's own model (a fallback model when the fallback ran).
        model_used = getattr(response, "model", None) or next((h[0] for h in reversed(hops) if h[2]), None) or req.model
        request_id = getattr(response, "_request_id", None)
        usage, amount, estimated, notes = self._price_hops(hops, _usage(raw_usage), model_used, req.model)
        spent: dict[str, Any] = {
            "stop_reason": stop,
            "model_used": model_used,
            "usage": usage,
            "cost_usd": amount,
            "cost_is_estimate": estimated,
            "api_request_id": request_id,
            "warnings": notes,
        }
        # Check stop_reason before reading parsed_output: a refusal or a cut-off reply is a failed call.
        if stop == "refusal":
            return failed(self.name, "refusal", "refusal", **spent)
        if stop == "max_tokens":
            return failed(
                self.name, "max_tokens", "max_tokens: the reply was cut off at the token limit (raise max_tokens)", **spent
            )
        if stop != "end_turn":
            return failed(self.name, "bad_stop_reason", f"unexpected stop_reason {clip(str(stop), 40)!r}", **spent)
        text = "".join(
            block.text for block in getattr(response, "content", None) or [] if getattr(block, "type", None) == "text"
        )
        if not text.strip():
            return failed(self.name, "empty_output", "the reply had no text", **spent)
        parsed, code, error = parse_structured(text, req.schema)
        if parsed is None:
            return failed(self.name, code or "invalid_json", error or "invalid reply", **spent)
        return LLMResult(
            parsed=parsed,
            ok=True,
            error=None,
            stop_reason=stop,
            model_used=model_used,
            usage=usage,
            cost_usd=amount,
            cost_is_estimate=estimated,
            latency_ms=0,
            backend=self.name,
            api_request_id=request_id,
            warnings=notes,
        )

    def _price_hops(
        self, hops: list[tuple[str, Usage, bool]], top: Usage, model_used: str, requested: str
    ) -> tuple[Usage, float, bool, tuple[str, ...]]:
        """The total usage and cost of a response, each hop priced at its own model.

        Without ``usage.iterations`` the response is one hop: its top-level usage, on the model that answered.
        With them (a server-side fallback ran), the iterations are the per-attempt source of truth and the top-level
        usage covers only the last attempt.
        """
        if not hops:
            hops = [(model_used, top, True)]
        total = Usage(
            sum(u.input_tokens for _, u, _ in hops),
            sum(u.output_tokens for _, u, _ in hops),
            sum(u.cache_write_tokens for _, u, _ in hops),
            sum(u.cache_read_tokens for _, u, _ in hops),
        )
        amount, estimated, unpriced = 0.0, False, []
        for model, usage, _ in hops:
            part, guessed = priced_usage(self._prices, model, usage, requested)
            amount += part
            if guessed:
                estimated = True
                if model not in unpriced:
                    unpriced.append(model)
        notes = tuple(
            f"model_price_missing: {model} has no price, so its tokens were charged at the price of {requested} "
            "(an estimate); add a row under prices_usd_per_mtok"
            for model in unpriced
        )
        return total, amount, estimated, notes

    def _api_error(self, exc: anthropic.AnthropicError, req: Request) -> LLMResult:
        """Map an SDK error to a failed result, most specific class first. The SDK has already retried.

        An error response (4xx, 5xx, 429, 529) or a connection failure carries no usage and costs nothing. A timeout
        is different: the model may have run to the end, so it is charged the conservative estimate.
        """
        request_id = getattr(exc, "request_id", None)
        status = getattr(exc, "status_code", None)
        if isinstance(exc, anthropic.APITimeoutError):
            code = "timeout"
        elif isinstance(exc, anthropic.APIConnectionError):
            code = "connection"
        elif isinstance(exc, anthropic.OverloadedError):
            code = "overloaded"
        elif isinstance(exc, anthropic.InternalServerError):
            code = "server_error"
        elif isinstance(exc, anthropic.RateLimitError):
            code = "rate_limited"
        elif isinstance(exc, (anthropic.AuthenticationError, anthropic.PermissionDeniedError, anthropic.PaymentRequiredError)):
            code = "auth"
        elif isinstance(exc, (anthropic.BadRequestError, anthropic.NotFoundError, anthropic.UnprocessableEntityError)):
            code = "bad_request"
        elif isinstance(exc, anthropic.APIStatusError):
            code = "api_error"
        else:
            code = "sdk_error"
        where = f" (HTTP {status})" if status else ""
        message = getattr(exc, "message", None) or str(exc)
        text = self._scrub(f"{code}{where}: {type(exc).__name__}: {message}")
        logger.info("api call failed: %s%s", code, where)
        if code == "timeout":
            charge = estimate_request_cost(self._prices, req)
            return failed(self.name, code, text, api_request_id=request_id, cost_usd=charge, cost_is_estimate=True)
        return failed(self.name, code, text, api_request_id=request_id)


def _hops(raw_usage: Any, requested: str) -> list[tuple[str, Usage, bool]]:
    """One ``(model, usage, served)`` per sampling iteration of a response, or [] when it has none.

    ``served`` is True for the entry that produced the returned message (``fallback_message``, or the only
    ``message`` entry). A ``message`` entry without a model is the requested model's attempt.
    """
    entries = getattr(raw_usage, "iterations", None) or []
    hops: list[tuple[str, Usage, bool]] = []
    for entry in entries:
        kind = getattr(entry, "type", None)
        if kind not in ("message", "fallback_message"):
            continue  # compaction and advisor entries are not part of this call's answer
        hops.append((getattr(entry, "model", None) or requested, _usage(entry), kind == "fallback_message"))
    if hops and not any(served for _, _, served in hops):
        model, usage, _ = hops[-1]
        hops[-1] = (model, usage, True)
    return hops


def _usage(raw: Any) -> Usage:
    def count(name: str) -> int:
        value = getattr(raw, name, 0) if raw is not None else 0
        return int(value) if isinstance(value, (int, float)) else 0

    return Usage(
        input_tokens=count("input_tokens"),
        output_tokens=count("output_tokens"),
        cache_write_tokens=count("cache_creation_input_tokens"),
        cache_read_tokens=count("cache_read_input_tokens"),
    )

