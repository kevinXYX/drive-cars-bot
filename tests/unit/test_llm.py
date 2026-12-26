"""The bot client layer: cost, effort policy, cache and replay, the three backends, the budget and the circuit breaker.

Nothing here touches the network or the real ``claude`` program. The api backend runs against a stub client
object, the claude-code backend against an injected runner, and the only real subprocess is the current Python
interpreter (to prove the default runner passes stdin, env, cwd and the timeout through).
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

import anthropic
import httpx2
import pytest
from anthropic.lib._parse._transform import to_json_output_format
from pydantic import BaseModel, ConfigDict

from drivecars.config import BotMeta, Loaded, load_config
from drivecars.llm import BotGateway
from drivecars.llm.api import ApiBackend
from drivecars.llm.base import (
    BACKEND_FAULT_CODES,
    BETA_SERVER_FALLBACK,
    FALLBACK_CODES,
    TERMINAL_CODES,
    BackendUnavailable,
    LLMResult,
    Request,
    RunContext,
    Usage,
    backend_error_text,
    effort_for,
    failed,
    model_for,
    prompt_hash,
    redact,
    schema_json,
)
from drivecars.llm.budget import ALERT_CIRCUIT_OPEN, Budget, BudgetExceeded, CircuitBreaker
from drivecars.llm.cache import ResponseCache, cache_key
from drivecars.llm.capabilities import CAPABILITIES, UNKNOWN_TOP_EFFORT, ModelCapability, capability_for, plan_attempt
from drivecars.llm.claude_code import (
    EXE_ENV,
    ClaudeCodeBackend,
    RunnerOutput,
    _model_used,
    claude_version,
    resolve_claude_exe,
    run_subprocess,
)
from drivecars.llm.cost import (
    UnknownModelPrice,
    cost,
    estimate_cost,
    estimate_request_cost,
    price_for,
    priced_usage,
    usage_cost,
)
from drivecars.llm.fake import MALICIOUS_TEXT, MODES, FakeBackend
from drivecars.llm.replay import ReplayBackend
from drivecars.store import LlmCallRow

OPUS = "claude-opus-5-5"
SONNET = "claude-sonnet-5-5"
HAIKU = "claude-haiku-5-5"
FAKE_KEY = "sk-ant-api03-FAKEKEYFORTESTS0123456789abcdefFAKEKEYFORTESTS"


# ---------------------------------------------------------------------------------------------------------
# Schemas (the shapes the roles will use) and helpers
# ---------------------------------------------------------------------------------------------------------


class RankItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    unit_id: str
    reason: str


class RankOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ranked: list[RankItem]


class EnquiryOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    unit_id: str
    item_id: str
    text: str


class WriteOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note_summary: str
    enquiries: list[EnquiryOut]


class TriageOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intents: list[Literal["stop", "sold", "negotiate", "deposit_request", "available", "question", "other"]]


class ReviewOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    verdict: Literal["pass", "flag", "block"]
    reason: str


PASS = ReviewOut(verdict="pass", reason="fine")


@pytest.fixture
def loaded(workspace: Path) -> Loaded:
    return load_config(workspace)


@pytest.fixture
def app(loaded: Loaded):
    return loaded.app


def with_limits(app, **limits: Any):
    return app.model_copy(update={"limits": app.limits.model_copy(update=limits)})


def make_bot(loaded: Loaded, **over: Any) -> BotMeta:
    """A review-style bot built from the shipped tone_check settings, with overrides."""
    base = {"enabled": True, "effort": "low", "effort_on_retry": "medium", "fallback_models": [], "model": OPUS}
    return loaded.bots["tone_check"].meta.model_copy(update={**base, **over})


def api_response(
    parsed: BaseModel | None = PASS,
    *,
    stop: str = "end_turn",
    model: str = OPUS,
    tokens: tuple[int, int, int | None, int | None] = (1000, 500, 0, 0),
    request_id: str | None = "req_test_1",
    text: str | None = None,
    iterations: list[SimpleNamespace] | None = None,
) -> SimpleNamespace:
    """A messages.create() reply: a thinking block, then the model's text (the parsed model as JSON unless ``text``)."""
    usage = SimpleNamespace(
        input_tokens=tokens[0],
        output_tokens=tokens[1],
        cache_creation_input_tokens=tokens[2],
        cache_read_input_tokens=tokens[3],
    )
    if iterations is not None:
        usage.iterations = iterations
    if text is None and parsed is not None:
        text = parsed.model_dump_json()
    content = [SimpleNamespace(type="thinking")]
    if text is not None:
        content.append(SimpleNamespace(type="text", text=text))
    return SimpleNamespace(content=content, stop_reason=stop, model=model, usage=usage, _request_id=request_id)


def hop(kind: str, model: str | None, tokens_in: int, tokens_out: int, *, cache_write: int = 0, cache_read: int = 0) -> SimpleNamespace:
    """One entry of ``usage.iterations``: ``message`` (a declined or tool-loop hop) or ``fallback_message`` (the serving hop)."""
    entry = SimpleNamespace(
        type=kind,
        input_tokens=tokens_in,
        output_tokens=tokens_out,
        cache_creation_input_tokens=cache_write,
        cache_read_input_tokens=cache_read,
    )
    if model is not None:
        entry.model = model
    return entry


class StubClient:
    """Stands in for anthropic.Anthropic: records every create() call and replays queued answers or errors."""

    def __init__(self, *answers: Any) -> None:
        self.calls: list[dict[str, Any]] = []
        self._answers = list(answers)
        self._lock = threading.Lock()
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs: Any) -> Any:
        with self._lock:
            self.calls.append(kwargs)
            answer = self._answers.pop(0) if len(self._answers) > 1 else self._answers[0]
        if isinstance(answer, BaseException):
            raise answer
        return answer


def http_error(cls: type[anthropic.APIStatusError], status: int, message: str = "boom") -> anthropic.APIStatusError:
    request = httpx2.Request("POST", "https://example.invalid/v1/messages")
    response = httpx2.Response(status, request=request, json={"type": "error", "error": {"message": message}})
    return cls(message, response=response, body=response.json())


def timeout_error() -> anthropic.APITimeoutError:
    return anthropic.APITimeoutError(request=httpx2.Request("POST", "https://example.invalid/v1/messages"))


class Ticker:
    """A monotonic clock the tests drive: every read advances it by ``step`` seconds."""

    def __init__(self, step: float = 0.25) -> None:
        self.now = 0.0
        self.step = step

    def __call__(self) -> float:
        value = self.now
        self.now += self.step
        return value


def collector() -> tuple[RunContext, list[tuple[str, dict[str, Any]]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    ctx = RunContext(run_id="r1", rules_hash="rules-hash-1", emit=lambda kind, payload: events.append((kind, payload)))
    return ctx, events


def request(schema: type[BaseModel] = ReviewOut, **over: Any) -> Request:
    base: dict[str, Any] = {
        "bot": "tester",
        "responsibility": "review",
        "model": OPUS,
        "effort": "low",
        "system": "SYSTEM TEXT",
        "user": "USER TEXT",
        "schema": schema,
        "max_tokens": 4000,
        "server_fallback": True,
        "timeout_s": 30.0,
        "max_budget_usd": 1.0,
    }
    return Request(**{**base, **over})


def api_gateway(app, root: Path, client: StubClient, **kw: Any) -> BotGateway:
    return BotGateway(app, root, backend="api", backends={"api": ApiBackend(app, client=client)}, **kw)


# ---------------------------------------------------------------------------------------------------------
# Cost
# ---------------------------------------------------------------------------------------------------------


def test_cost_opus_1000_in_500_out(app):
    assert cost(app.prices_usd_per_mtok, OPUS, 1000, 500) == 0.014


def test_cost_other_models_and_cache_tokens(app):
    prices = app.prices_usd_per_mtok
    assert cost(prices, SONNET, 1000, 500) == 0.007
    assert cost(prices, HAIKU, 1_000_000, 1_000_000) == 0.6
    # cache write 5.00 and cache read 0.20 per million on opus
    assert cost(prices, OPUS, 0, 0, cache_write_tokens=1_000_000, cache_read_tokens=1_000_000) == 5.2
    assert cost(prices, OPUS) == 0.0


def test_cost_of_a_usage_object(app):
    usage = Usage(input_tokens=1000, output_tokens=500, cache_write_tokens=0, cache_read_tokens=0)
    assert usage_cost(app.prices_usd_per_mtok, OPUS, usage) == (0.014, False)


def test_unknown_model_uses_the_dearest_price_and_says_so(app):
    prices = app.prices_usd_per_mtok
    dearest = max(prices.values(), key=lambda p: p.input + p.output)
    price, exact = price_for(prices, "claude-unheard-of-1")
    assert exact is False
    assert price == dearest == prices["claude-opus-5"]  # the server-side fallback targets are priced too
    amount, is_standin = usage_cost(prices, "claude-unheard-of-1", Usage(1000, 500, 0, 0))
    assert amount == pytest.approx((1000 * dearest.input + 500 * dearest.output) / 1e6) and is_standin is True


def test_priced_usage_charges_an_unpriced_model_at_the_requested_models_price(app):
    prices = app.prices_usd_per_mtok
    usage = Usage(1000, 500, 0, 0)
    assert priced_usage(prices, SONNET, usage, OPUS) == (0.007, False)  # its own row
    amount, guessed = priced_usage(prices, "claude-unheard-of-1", usage, OPUS)
    assert amount == 0.014 and guessed is True  # the requested model's row (Opus), not the dearest and not zero
    assert priced_usage(prices, "claude-sonnet-5-5-20261101", usage, OPUS) == (0.007, False)  # a dated id


def test_dated_model_id_prices_as_its_base_model(app):
    price, exact = price_for(app.prices_usd_per_mtok, "claude-haiku-5-5-20261101")
    assert exact is True
    assert price == app.prices_usd_per_mtok[HAIKU]


def test_cost_raises_for_a_model_without_a_price_instead_of_returning_zero(app):
    with pytest.raises(UnknownModelPrice, match="claude-unheard-of-1"):
        cost(app.prices_usd_per_mtok, "claude-unheard-of-1", 1000, 500)
    with pytest.raises(UnknownModelPrice):
        cost({}, OPUS, 1000, 500)  # an empty table must not price everything at 0
    with pytest.raises(UnknownModelPrice):
        price_for({}, OPUS)
    with pytest.raises(UnknownModelPrice):
        usage_cost({}, OPUS, Usage(1000, 500, 0, 0))


def test_estimate_is_a_third_of_the_characters_as_input_plus_max_tokens_as_output(app):
    prices = app.prices_usd_per_mtok
    # 900 characters -> 300 input tokens at 4.00, plus 1000 output tokens at 20.00, per million
    assert estimate_cost(prices, OPUS, "a" * 300, "b" * 300, "c" * 300, 1000) == pytest.approx(0.0212)
    # the character count rounds up to whole tokens
    assert estimate_cost(prices, OPUS, "abcd", "", "", 0) == pytest.approx(2 * 4.00 / 1e6)
    # an unpriced model is estimated at the dearest price, never at zero
    dearest = max(prices.values(), key=lambda p: p.input + p.output)
    assert estimate_cost(prices, "claude-unheard-of-1", "a" * 300, "", "", 1000) == pytest.approx(
        (100 * dearest.input + 1000 * dearest.output) / 1e6
    )


def test_estimate_request_cost_uses_the_request_parts(app):
    req = request(system="s" * 30, user="u" * 30, max_tokens=500)
    expected = estimate_cost(app.prices_usd_per_mtok, OPUS, "s" * 30, "u" * 30, schema_json(ReviewOut), 500)
    assert estimate_request_cost(app.prices_usd_per_mtok, req) == expected > 0


# ---------------------------------------------------------------------------------------------------------
# Effort and model policy
# ---------------------------------------------------------------------------------------------------------


def test_effort_base_and_large_input(loaded):
    matcher = loaded.bots["matcher"].meta  # low; medium from 4 items; retry medium
    assert effort_for(matcher) == "low"
    assert effort_for(matcher, 0, 3) == "low"
    assert effort_for(matcher, 0, 4) == "medium"
    assert effort_for(matcher, 0, 9) == "medium"


def test_a_retry_goes_one_level_above_the_effort_the_failed_attempt_used(loaded):
    matcher = loaded.bots["matcher"].meta  # retry setting is medium
    assert effort_for(matcher, 1) == "medium"  # the first try ran at low
    assert effort_for(matcher, 1, 3) == "medium"
    assert effort_for(matcher, 1, 4) == "high"  # the first try ran at medium, so retrying at medium would be no change
    assert effort_for(matcher, 1, 9) == "high"


def test_the_retry_setting_wins_when_it_is_higher(loaded):
    writer = loaded.bots["writer"].meta.model_copy(update={"effort": "low", "effort_on_retry": "xhigh"})
    assert effort_for(writer, 0) == "low"
    assert effort_for(writer, 1) == "xhigh"


def test_null_effort_is_sent_as_none_on_the_first_try_and_retries_one_above_the_default(loaded):
    triage = loaded.bots["triage"].meta  # haiku (default medium), effort null, retry null, escalates to sonnet
    assert effort_for(triage, 0) is None
    assert effort_for(triage, 1) == "high"  # medium is what the first try ran at
    assert effort_for(triage, 2) == "xhigh"  # sonnet takes over, one above the retry's high


def test_a_missing_retry_setting_means_one_level_above_the_effort_used(loaded):
    sonnet_bot = loaded.bots["writer"].meta.model_copy(update={"model": SONNET, "effort": None, "effort_on_retry": None})
    assert effort_for(sonnet_bot, 0) is None
    assert effort_for(sonnet_bot, 1) == "xhigh"  # sonnet's default is high
    opus_bot = sonnet_bot.model_copy(update={"model": OPUS, "effort": "low", "effort_on_retry": None})
    assert effort_for(opus_bot, 1) == "medium"


def test_retry_effort_is_capped_at_the_models_top_level(loaded):
    top = loaded.bots["writer"].meta.model_copy(update={"effort": "max", "effort_on_retry": None})
    assert effort_for(top, 1) == "max"
    unknown = top.model_copy(update={"model": "claude-unheard-of-1", "effort": "high", "effort_on_retry": "max"})
    assert UNKNOWN_TOP_EFFORT == "high"
    assert effort_for(unknown, 1) == "high"  # an unknown model is capped at high


def test_unknown_model_with_no_effort_sent_retries_with_none_and_a_warning(loaded):
    unknown = loaded.bots["triage"].meta.model_copy(update={"model": "claude-unheard-of-1", "escalate_model": None})
    first, retry = plan_attempt(unknown, 0), plan_attempt(unknown, 1)
    assert first.effort is None and first.warnings == ()
    assert retry.effort is None
    assert len(retry.warnings) == 1 and "claude-unheard-of-1" in retry.warnings[0]


def test_capability_table_holds_the_documented_models():
    assert CAPABILITIES["claude-opus-5-5"] == ModelCapability("medium", "max", True)
    assert CAPABILITIES["claude-sonnet-5-5"] == ModelCapability("high", "max", True)
    assert CAPABILITIES["claude-haiku-5-5"] == ModelCapability("medium", "max", False)  # a fallbacks list answers 400
    assert capability_for("claude-haiku-5-5-20261101") is CAPABILITIES["claude-haiku-5-5"]
    assert capability_for("claude-unheard-of-1") is None


def test_no_shipped_bot_asks_for_server_fallback_on_a_model_that_lacks_it(loaded):
    for bot in loaded.bots.values():
        meta = bot.meta
        if meta.server_fallback:
            for model in [meta.model, meta.escalate_model, *meta.fallback_models]:
                if model:
                    assert capability_for(model) is not None and capability_for(model).server_fallback, (meta.name, model)


def test_model_stays_until_the_second_failure_then_escalates(loaded):
    mapper = loaded.bots["mapper"].meta  # sonnet, escalates to opus
    assert [model_for(mapper, a) for a in (0, 1, 2, 3)] == [SONNET, SONNET, OPUS, OPUS]


def test_no_escalation_model_means_the_same_model(loaded):
    matcher = loaded.bots["matcher"].meta
    assert [model_for(matcher, a) for a in (0, 1, 2)] == [OPUS, OPUS, OPUS]


# ---------------------------------------------------------------------------------------------------------
# Cache key and files
# ---------------------------------------------------------------------------------------------------------


def test_cache_key_is_sha256_of_every_part():
    base = ("api", OPUS, "low", "sys", "user", ReviewOut)
    key = cache_key(*base)
    assert len(key) == 64 and int(key, 16) >= 0
    assert cache_key(*base) == key
    assert cache_key("claude-code", OPUS, "low", "sys", "user", ReviewOut) != key
    assert cache_key("api", SONNET, "low", "sys", "user", ReviewOut) != key
    assert cache_key("api", OPUS, "medium", "sys", "user", ReviewOut) != key
    assert cache_key("api", OPUS, None, "sys", "user", ReviewOut) != key
    assert cache_key("api", OPUS, "low", "sys2", "user", ReviewOut) != key
    assert cache_key("api", OPUS, "low", "sys", "user2", ReviewOut) != key
    assert cache_key("api", OPUS, "low", "sys", "user", RankOut) != key
    assert cache_key(*base, rules_hash="rules-1") != key
    assert cache_key(*base, rules_hash="rules-1") != cache_key(*base, rules_hash="rules-2")
    # the parts cannot slide into each other
    assert cache_key("api", OPUS, "low", "sysu", "ser", ReviewOut) != key


def test_schema_json_is_canonical():
    assert schema_json(ReviewOut) == schema_json(ReviewOut)
    assert " " not in schema_json(ReviewOut)
    assert json.loads(schema_json(ReviewOut))["title"] == "ReviewOut"


def test_cache_is_safe_under_concurrent_readers_and_writers(tmp_path):
    cache = ResponseCache(tmp_path / "cache")
    result = LLMResult(
        parsed=PASS, ok=True, error=None, stop_reason="end_turn", model_used=OPUS, usage=Usage(10, 5, 0, 0),
        cost_usd=0.01, cost_is_estimate=False, latency_ms=5, backend="api", api_request_id="req_1",
    )
    keys = [cache_key("api", OPUS, "low", "s", f"u{i}", ReviewOut) for i in range(3)]
    start = threading.Barrier(8)

    def writer(n: int) -> int:
        start.wait()
        for i in range(40):
            cache.put(keys[i % 3], result, family="api", model=OPUS, effort="low")
        return 0

    def reader(n: int) -> list[str | None]:
        start.wait()
        seen: list[str | None] = []
        for i in range(120):
            hit, problem = cache.lookup(keys[i % 3], ReviewOut)
            seen.append(problem)
            assert hit is None or hit.parsed == PASS
        return seen

    with ThreadPoolExecutor(max_workers=8) as pool:
        writers = [pool.submit(writer, n) for n in range(4)]
        readers = [pool.submit(reader, n) for n in range(4)]
        problems = [p for f in readers for p in f.result()]
        [f.result() for f in writers]
    assert set(problems) <= {None}  # a reader met a missing file or a whole one, never half of one
    assert sorted(f.name for f in (tmp_path / "cache").iterdir()) == sorted(f"{k}.json" for k in keys)  # no temp leftovers
    assert all(cache.get(k, ReviewOut) is not None for k in keys)


def test_cache_round_trip_and_atomic_files(tmp_path):
    cache = ResponseCache(tmp_path / "cache")
    result = LLMResult(
        parsed=PASS,
        ok=True,
        error=None,
        stop_reason="end_turn",
        model_used=OPUS,
        usage=Usage(10, 5, 0, 0),
        cost_usd=0.01,
        cost_is_estimate=False,
        latency_ms=5,
        backend="api",
        api_request_id="req_1",
    )
    key = cache_key("api", OPUS, "low", "s", "u", ReviewOut)
    assert cache.get(key, ReviewOut) is None
    cache.put(key, result, family="api", model=OPUS, effort="low")
    hit = cache.get(key, ReviewOut)
    assert hit is not None
    assert hit.parsed == PASS and hit.model_used == OPUS and hit.api_request_id == "req_1"
    assert [p.name for p in (tmp_path / "cache").iterdir()] == [f"{key}.json"]  # no temp files left


def test_corrupt_or_stale_cache_files_are_a_miss(tmp_path):
    cache = ResponseCache(tmp_path / "cache")
    key = cache_key("api", OPUS, "low", "s", "u", ReviewOut)
    (tmp_path / "cache").mkdir()
    (tmp_path / "cache" / f"{key}.json").write_text("{not json", encoding="utf-8")
    assert cache.get(key, ReviewOut) is None
    (tmp_path / "cache" / f"{key}.json").write_text(json.dumps({"version": 1, "parsed": {"verdict": "huh"}}), "utf-8")
    assert cache.get(key, ReviewOut) is None
    assert cache.get("../../escape", ReviewOut) is None  # only hex keys name files


def test_lookup_names_the_problem_with_a_bad_file_but_not_with_a_missing_one(tmp_path):
    cache = ResponseCache(tmp_path / "cache")
    key = cache_key("api", OPUS, "low", "s", "u", ReviewOut)
    assert cache.lookup(key, ReviewOut) == (None, None)  # missing is an ordinary miss
    (tmp_path / "cache").mkdir()
    path = tmp_path / "cache" / f"{key}.json"
    path.write_text("{SECRET-PROMPT-TEXT not json", encoding="utf-8")
    hit, problem = cache.lookup(key, ReviewOut)
    assert hit is None and problem and "not valid JSON" in problem
    assert "SECRET-PROMPT-TEXT" not in problem
    path.write_text(json.dumps({"version": 1, "parsed": {"verdict": "huh"}}), encoding="utf-8")
    hit, problem = cache.lookup(key, ReviewOut)
    assert hit is None and problem and "schema" in problem
    path.write_text(json.dumps({"version": 99}), encoding="utf-8")
    assert cache.lookup(key, ReviewOut)[1]


# ---------------------------------------------------------------------------------------------------------
# Budget and circuit breaker (unit level)
# ---------------------------------------------------------------------------------------------------------


def test_budget_caps_calls():
    budget = Budget(max_calls=2, max_cost_usd=10.0)
    budget.begin_call()
    budget.begin_call()
    with pytest.raises(BudgetExceeded) as err:
        budget.begin_call()
    assert err.value.kind == "calls" and err.value.alert_code == "budget_exceeded"
    assert budget.calls == 2


def test_budget_refuses_a_call_whose_estimate_would_pass_the_run_cap():
    budget = Budget(max_calls=100, max_cost_usd=0.05)
    budget.settle(budget.begin_call(0.02), 0.01)
    budget.settle(budget.begin_call(0.03), 0.03)  # 0.01 + 0.03 spent, and 0.04 + 0.01 fits
    with pytest.raises(BudgetExceeded) as err:
        budget.begin_call(0.02)  # 0.04 + 0.02 > 0.05, although 0.04 alone is under the cap
    assert err.value.kind == "run" and err.value.alert_code == "budget_exceeded"
    assert err.value.estimate == 0.02 and err.value.limit == 0.05
    assert "$0.0200" in str(err.value) and "$0.05" in str(err.value) and "$0.0400" in str(err.value)
    assert budget.calls == 2  # the refused call is not counted
    assert budget.spent == pytest.approx(0.04) and budget.remaining_cost() == pytest.approx(0.01)


def test_budget_counts_the_estimates_of_calls_still_in_flight():
    budget = Budget(max_calls=100, max_cost_usd=0.05)
    first = budget.begin_call(0.03)
    with pytest.raises(BudgetExceeded):
        budget.begin_call(0.03)  # 0.03 is reserved by the first call, so 0.06 would pass the cap
    budget.settle(first, 0.001)
    budget.begin_call(0.03)  # the first call cost far less than its estimate


def test_remaining_cost_leaves_out_the_other_calls_in_flight_but_not_the_callers_own():
    budget = Budget(max_calls=100, max_cost_usd=2.0)
    mine, other = budget.begin_call(0.5), budget.begin_call(0.25)
    assert budget.reserved == pytest.approx(0.75)
    assert budget.remaining_cost() == pytest.approx(1.25)
    assert budget.remaining_cost(excluding=mine) == pytest.approx(1.75)  # only the other call's 0.25 is held back
    budget.settle(other, 0.1)
    assert budget.remaining_cost(excluding=mine) == pytest.approx(1.9)  # settled money is spent, not held
    assert Budget(max_calls=1, max_cost_usd=1.0).remaining_cost(excluding=5.0) == 1.0  # never more than the cap


def test_budget_holds_its_cap_and_loses_no_reservation_under_four_threads():
    cap, estimate, actual = 1.0, 0.0125, 0.01
    budget = Budget(max_calls=10_000, max_cost_usd=cap)
    start = threading.Barrier(4)
    outcomes: list[tuple[int, int]] = []

    def worker(_: int) -> tuple[int, int]:
        start.wait()
        taken = refused = 0
        for _ in range(60):
            try:
                reserved = budget.begin_call(estimate)
            except BudgetExceeded:
                refused += 1
                continue
            taken += 1
            budget.remaining_cost(excluding=reserved)  # reads race with the writers
            budget.settle(reserved, actual)
        return taken, refused

    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(worker, range(4)))
    taken = sum(t for t, _ in outcomes)
    assert taken + sum(r for _, r in outcomes) == 240
    assert budget.calls == taken
    assert budget.reserved == pytest.approx(0.0, abs=1e-9)  # every reservation was settled, none lost
    assert budget.spent == pytest.approx(taken * actual)
    assert budget.spent <= cap  # the cap rule held: spent plus the estimate of the next call never passed it
    assert taken >= int((cap - estimate) / actual)  # and the run was not refused early either


def test_budget_never_hands_out_more_calls_than_the_call_cap_under_threads():
    budget = Budget(max_calls=25, max_cost_usd=100.0)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: _try_begin(budget), range(200)))
    assert results.count(True) == 25 and budget.calls == 25


def _try_begin(budget: Budget) -> bool:
    try:
        budget.settle(budget.begin_call(0.001), 0.001)
        return True
    except BudgetExceeded:
        return False


def test_circuit_breaker_counts_exactly_under_threads():
    breaker = CircuitBreaker(threshold=1000)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: [breaker.record("api", False) for _ in range(200)], range(4)))
    assert breaker.is_open("api") is False  # 800 failures, below 1000: nothing was lost or double counted
    assert breaker.record("api", False, trip=False) is False
    breaker.record("api", True)  # an answer resets it
    with ThreadPoolExecutor(max_workers=4) as pool:
        opened = list(pool.map(lambda _: sum(breaker.record("api", False) for _ in range(300)), range(4)))
    assert sum(opened) == 1 and breaker.is_open("api")  # exactly one fault opened it


def test_budget_day_cap_counts_the_days_earlier_spend():
    budget = Budget(max_calls=100, max_cost_usd=10.0, max_cost_usd_per_day=1.0, day_spent=0.9)
    with pytest.raises(BudgetExceeded) as err:
        budget.begin_call(0.2)
    assert err.value.kind == "day" and err.value.limit == 1.0
    assert "day" in str(err.value) and "max_cost_usd_per_day" in str(err.value)
    budget.begin_call(0.05)
    assert budget.remaining_cost() == pytest.approx(0.05)  # the day cap is the tighter one, less the call in flight
    assert budget.remaining_cost(excluding=0.05) == pytest.approx(0.1)  # the in-flight call's own view of it


def test_budget_without_a_day_cap_ignores_the_day(app):
    unlimited = Budget(max_calls=5, max_cost_usd=1.0, max_cost_usd_per_day=None, day_spent=500.0)
    unlimited.begin_call(0.5)
    seeded = Budget.from_limits(app.limits, day_spent=4.9)
    assert (seeded.max_calls, seeded.max_cost_usd, seeded.max_cost_usd_per_day) == (40, 2.0, 5.0)
    with pytest.raises(BudgetExceeded) as err:
        seeded.begin_call(0.2)
    assert err.value.kind == "day"


def test_breaker_opens_after_n_consecutive_failures_and_a_success_resets():
    breaker = CircuitBreaker(threshold=3)
    assert [breaker.record("api", False) for _ in range(2)] == [False, False]
    breaker.record("api", True)
    assert [breaker.record("api", False) for _ in range(2)] == [False, False]
    assert not breaker.is_open("api")
    assert breaker.record("api", False) is True  # the failure that opens it
    assert breaker.is_open("api") and breaker.open_backends() == ("api",)
    assert not breaker.is_open("fake")
    assert breaker.record("api", False) is False  # already open: not a new opening


def test_a_trip_opens_the_circuit_at_once():
    breaker = CircuitBreaker(threshold=5)
    assert breaker.record("claude-code", False, trip=True) is True
    assert breaker.is_open("claude-code")
    assert breaker.record("claude-code", False, trip=True) is False


# ---------------------------------------------------------------------------------------------------------
# api backend (stub client)
# ---------------------------------------------------------------------------------------------------------


def test_api_sends_the_call_with_the_schema_in_output_config_format(app):
    stub = StubClient(api_response())
    result = ApiBackend(app, client=stub).send(request())
    assert result.ok and result.parsed == PASS
    (kwargs,) = stub.calls
    assert kwargs == {
        "model": OPUS,
        "max_tokens": 4000,
        "system": [{"type": "text", "text": "SYSTEM TEXT", "cache_control": {"type": "ephemeral"}}],
        "messages": [{"role": "user", "content": "USER TEXT"}],
        "output_config": {"effort": "low", "format": to_json_output_format(ReviewOut)},
        "betas": [BETA_SERVER_FALLBACK],
        "fallbacks": "default",
        "timeout": 30.0,
    }
    assert BETA_SERVER_FALLBACK == "server-side-fallback-2026-07-01"


def test_api_never_sends_the_forbidden_settings(app):
    stub = StubClient(api_response())
    ApiBackend(app, client=stub).send(request())
    sent = set(stub.calls[0])
    assert not sent & {"temperature", "top_p", "top_k", "thinking", "tool_choice", "tools", "budget_tokens"}
    assert stub.calls[0]["messages"] == [{"role": "user", "content": "USER TEXT"}]  # no assistant prefill


def test_api_null_effort_sends_no_effort_setting(app):
    stub = StubClient(api_response())
    ApiBackend(app, client=stub).send(request(effort=None))
    assert "effort" not in stub.calls[0]["output_config"]
    assert "format" in stub.calls[0]["output_config"]


def test_api_server_fallback_on_and_off(app):
    stub = StubClient(api_response())
    backend = ApiBackend(app, client=stub)
    backend.send(request(server_fallback=True))
    backend.send(request(server_fallback=False))
    on, off = stub.calls
    assert on["betas"] == [BETA_SERVER_FALLBACK] and on["fallbacks"] == "default"
    assert "betas" not in off and "fallbacks" not in off


def test_api_success_records_usage_cost_and_ids(app):
    stub = StubClient(api_response(model=OPUS, tokens=(1000, 500, 200, 3000), request_id="req_abc"))
    result = ApiBackend(app, client=stub).send(request())
    assert result.ok and result.error is None and result.stop_reason == "end_turn"
    assert result.model_used == OPUS and result.backend == "api" and result.api_request_id == "req_abc"
    assert result.usage == Usage(1000, 500, 200, 3000)
    assert result.cost_usd == pytest.approx(0.004 + 0.01 + 200 * 5.00 / 1e6 + 3000 * 0.20 / 1e6)
    assert result.cost_is_estimate is False and result.cached is False


def test_api_missing_cache_token_counts_are_zero(app):
    stub = StubClient(api_response(tokens=(1000, 500, None, None)))
    result = ApiBackend(app, client=stub).send(request())
    assert result.usage == Usage(1000, 500, 0, 0)
    assert result.cost_usd == 0.014


def test_api_model_used_comes_from_the_response(app):
    stub = StubClient(api_response(model=SONNET))
    result = ApiBackend(app, client=stub).send(request())
    assert result.model_used == SONNET
    assert result.cost_usd == 0.007


def fallback_response(**over: Any) -> SimpleNamespace:
    """Opus declined, Sonnet answered: two hops in usage.iterations, the top-level usage covers the last one only."""
    hops = [hop("message", OPUS, 1000, 100), hop("fallback_message", SONNET, 1000, 500)]
    model = over.pop("model", SONNET)
    return api_response(model=model, tokens=(1000, 500, 0, 0), iterations=over.pop("iterations", hops), **over)


def test_api_a_fallback_answer_names_the_serving_model_and_prices_each_hop_at_its_own_model(app):
    result = ApiBackend(app, client=StubClient(fallback_response())).send(request(server_fallback=True))
    assert result.ok and result.model_used == SONNET
    assert result.cost_usd == pytest.approx((1000 * 4.00 + 100 * 20.00) / 1e6 + (1000 * 2.00 + 500 * 10.00) / 1e6)
    assert result.cost_is_estimate is False and result.warnings == ()
    assert result.usage == Usage(2000, 600, 0, 0)  # every hop's tokens were spent, not just the last hop's


def test_api_without_iterations_the_top_level_usage_is_the_one_hop(app):
    result = ApiBackend(app, client=StubClient(api_response(model=SONNET))).send(request())
    assert result.cost_usd == 0.007 and result.usage == Usage(1000, 500, 0, 0)


def test_api_a_hop_without_a_model_is_the_requested_models_and_other_entries_are_ignored(app):
    hops = [
        hop("message", None, 1000, 100),
        SimpleNamespace(type="compaction", input_tokens=9_000_000, output_tokens=9_000_000),
        hop("fallback_message", SONNET, 1000, 500, cache_write=100, cache_read=1000),
    ]
    result = ApiBackend(app, client=StubClient(fallback_response(iterations=hops))).send(request(model=OPUS))
    expected = (1000 * 4.00 + 100 * 20.00) / 1e6 + (1000 * 2.00 + 500 * 10.00 + 100 * 2.50 + 1000 * 0.10) / 1e6
    assert result.cost_usd == pytest.approx(expected) and result.usage.input_tokens == 2000


def test_api_a_fallback_target_with_a_price_row_is_priced_exactly(app):
    hops = [hop("message", OPUS, 1000, 100), hop("fallback_message", "claude-opus-4-8", 1000, 500)]
    result = ApiBackend(app, client=StubClient(fallback_response(iterations=hops, model="claude-opus-4-8"))).send(request())
    assert result.model_used == "claude-opus-4-8" and result.cost_is_estimate is False
    assert result.cost_usd == pytest.approx((1000 * 4.00 + 100 * 20.00) / 1e6 + (1000 * 5.00 + 500 * 25.00) / 1e6)


def test_api_an_answering_model_with_no_price_is_charged_at_the_requested_models_price_and_flagged(app):
    unpriced = "claude-unheard-of-1"
    hops = [hop("message", OPUS, 1000, 100), hop("fallback_message", unpriced, 1000, 500)]
    result = ApiBackend(app, client=StubClient(fallback_response(iterations=hops, model=unpriced))).send(request(model=OPUS))
    assert result.ok and result.model_used == unpriced
    assert result.cost_usd == pytest.approx((1000 * 4.00 + 100 * 20.00) / 1e6 + (1000 * 4.00 + 500 * 20.00) / 1e6)  # Opus's row
    assert result.cost_usd > 0 and result.cost_is_estimate is True
    (note,) = result.warnings
    assert note.startswith("model_price_missing: ") and unpriced in note and OPUS in note


def test_api_an_unpriced_answer_without_iterations_is_also_charged_and_flagged(app):
    result = ApiBackend(app, client=StubClient(api_response(model="claude-unheard-of-1"))).send(request(model=OPUS))
    assert result.cost_usd == 0.014 and result.cost_is_estimate is True and len(result.warnings) == 1


def test_api_a_refusal_after_a_fallback_is_still_charged_for_every_hop(app):
    stub = StubClient(fallback_response(parsed=None, stop="refusal"))
    result = ApiBackend(app, client=stub).send(request())
    assert result.ok is False and result.error_code == "refusal" and result.model_used == SONNET
    assert result.cost_usd == pytest.approx(0.006 + 0.007)


def test_gateway_reports_the_model_that_answered_the_cost_and_a_price_warning_event(app, loaded, tmp_path):
    unpriced = "claude-unheard-of-1"
    hops = [hop("message", OPUS, 1000, 100), hop("fallback_message", unpriced, 1000, 500)]
    gateway = api_gateway(app, tmp_path, StubClient(fallback_response(iterations=hops, model=unpriced)), use_cache=False)
    ctx, events = collector()
    result = gateway.call(make_bot(loaded, server_fallback=True), "sys", "user", ReviewOut, run_ctx=ctx)
    assert result.ok and result.model_used == unpriced and result.model_requested == OPUS
    assert gateway.budget.spent == pytest.approx(result.cost_usd) and result.cost_usd > 0
    assert [kind for kind, _ in events] == ["bot_call_started", "bot_call_warning", "bot_call_finished"]
    assert events[1][1]["code"] == "model_price_missing" and unpriced in events[1][1]["message"]
    assert result.warnings == (f"model_price_missing: {events[1][1]['message']}",)
    assert events[2][1]["gen_ai.response.model"] == unpriced and events[2][1]["cost_is_estimate"] is True


def test_api_refusal_is_a_failure_with_error_refusal(app):
    stub = StubClient(api_response(parsed=None, stop="refusal"))
    result = ApiBackend(app, client=stub).send(request())
    assert result.ok is False and result.error == "refusal" and result.error_code == "refusal"
    assert result.stop_reason == "refusal" and result.parsed is None
    assert result.cost_usd == 0.014  # the tokens were still spent


def test_api_refusal_wins_even_if_a_parsed_output_is_present(app):
    stub = StubClient(api_response(parsed=PASS, stop="refusal"))
    result = ApiBackend(app, client=stub).send(request())
    assert result.ok is False and result.parsed is None


def test_api_max_tokens_stop_is_a_failure(app):
    stub = StubClient(api_response(parsed=PASS, stop="max_tokens"))
    result = ApiBackend(app, client=stub).send(request())
    assert result.ok is False and result.error_code == "max_tokens" and "max_tokens" in (result.error or "")
    assert result.parsed is None


def test_api_unexpected_stop_reason_is_a_failure(app):
    stub = StubClient(api_response(parsed=PASS, stop="tool_use"))
    result = ApiBackend(app, client=stub).send(request())
    assert result.ok is False and result.error_code == "bad_stop_reason" and "tool_use" in (result.error or "")


def test_api_no_parsed_output_is_a_failure(app):
    stub = StubClient(api_response(parsed=None))
    result = ApiBackend(app, client=stub).send(request())
    assert result.ok is False and result.error_code == "empty_output"


def test_api_invalid_json_is_charged_for_the_tokens_it_used(app):
    stub = StubClient(api_response(parsed=None, text='{"verdict": "pa'))
    result = ApiBackend(app, client=stub).send(request())
    assert result.ok is False and result.error_code == "invalid_json"
    assert result.cost_usd == 0.014 and result.usage == Usage(1000, 500, 0, 0)  # usage is read before parsing
    assert result.stop_reason == "end_turn" and result.api_request_id == "req_test_1"
    assert "verdict" not in (result.error or "")  # the model's text is never echoed


def test_api_schema_violation_is_charged_and_does_not_echo_the_reply(app):
    stub = StubClient(api_response(parsed=None, text='{"verdict": "maybe", "reason": "SECRET-MODEL-TEXT"}'))
    result = ApiBackend(app, client=stub).send(request())
    assert result.ok is False and result.error_code == "schema_violation"
    assert result.cost_usd == 0.014
    assert "verdict" in (result.error or "")
    assert "SECRET-MODEL-TEXT" not in (result.error or "")


@pytest.mark.parametrize(
    ("make_error", "code"),
    [
        (lambda: timeout_error(), "timeout"),
        (lambda: http_error(anthropic.OverloadedError, 529, "Overloaded"), "overloaded"),
        (lambda: http_error(anthropic.InternalServerError, 500), "server_error"),
        (lambda: http_error(anthropic.RateLimitError, 429), "rate_limited"),
        (lambda: http_error(anthropic.AuthenticationError, 401), "auth"),
        (lambda: http_error(anthropic.PermissionDeniedError, 403), "auth"),
        (lambda: http_error(anthropic.BadRequestError, 400), "bad_request"),
        (lambda: http_error(anthropic.NotFoundError, 404), "bad_request"),
        (lambda: anthropic.APIConnectionError(request=httpx2.Request("POST", "https://example.invalid")), "connection"),
    ],
)
def test_api_errors_map_to_failed_results(app, make_error: Callable[[], Exception], code: str):
    result = ApiBackend(app, client=StubClient(make_error())).send(request())
    assert result.ok is False and result.error_code == code
    assert result.error and result.parsed is None


def test_api_timeout_charges_a_conservative_estimate(app):
    req = request()
    result = ApiBackend(app, client=StubClient(timeout_error())).send(req)
    assert result.error_code == "timeout"
    assert result.cost_usd == estimate_request_cost(app.prices_usd_per_mtok, req) > 0
    assert result.cost_is_estimate is True


@pytest.mark.parametrize(
    "make_error",
    [
        lambda: http_error(anthropic.OverloadedError, 529, "Overloaded"),
        lambda: http_error(anthropic.InternalServerError, 500),
        lambda: http_error(anthropic.RateLimitError, 429),
        lambda: http_error(anthropic.AuthenticationError, 401),
        lambda: http_error(anthropic.BadRequestError, 400),
        lambda: anthropic.APIConnectionError(request=httpx2.Request("POST", "https://example.invalid")),
    ],
)
def test_api_error_responses_and_connection_failures_are_the_only_free_calls(app, make_error):
    result = ApiBackend(app, client=StubClient(make_error())).send(request())
    assert result.ok is False and result.cost_usd == 0.0 and result.cost_is_estimate is False


def test_api_reads_only_text_blocks(app):
    stub = StubClient(api_response(parsed=None, text=None))
    result = ApiBackend(app, client=stub).send(request())
    assert result.ok is False and result.error_code == "empty_output"


def test_only_overload_5xx_and_timeout_may_use_a_fallback_model():
    assert FALLBACK_CODES == frozenset({"overloaded", "server_error", "timeout"})


def test_api_status_error_keeps_the_request_id(app):
    err = http_error(anthropic.InternalServerError, 500)
    result = ApiBackend(app, client=StubClient(err)).send(request())
    assert result.api_request_id == err.request_id


def test_api_backend_reads_the_key_only_when_built(app):
    captured: dict[str, Any] = {}

    def factory(**kwargs: Any) -> StubClient:
        captured.update(kwargs)
        return StubClient(api_response())

    backend = ApiBackend(app, client_factory=factory, environ={"ANTHROPIC_API_KEY": FAKE_KEY})
    assert captured == {
        "api_key": FAKE_KEY,
        "max_retries": app.limits.sdk_max_retries,
        "timeout": app.limits.call_timeout_s,
    }
    assert FAKE_KEY not in repr(backend) and FAKE_KEY not in str(backend)
    assert backend.send(request()).ok


@pytest.mark.parametrize("environ", [{}, {"ANTHROPIC_API_KEY": ""}, {"ANTHROPIC_API_KEY": "   "}])
def test_api_backend_without_a_key_is_unavailable(app, environ):
    with pytest.raises(BackendUnavailable) as err:
        ApiBackend(app, environ=environ)
    assert "ANTHROPIC_API_KEY" in str(err.value)


def test_redact_removes_known_secrets_and_anything_shaped_like_a_key():
    other = "sk-ant-api03-SOMEOTHERKEY0123456789"
    text = f"bad key {FAKE_KEY} and also {other}, plus token abc123secret"
    cleaned = redact(text, ("abc123secret",))
    assert FAKE_KEY not in cleaned and other not in cleaned and "abc123secret" not in cleaned
    assert cleaned.count("[redacted]") == 3
    assert redact("nothing to hide here") == "nothing to hide here"


def test_api_key_never_appears_in_results_errors_logs_events_or_files(app, tmp_path, loaded, caplog):
    leaky = http_error(anthropic.AuthenticationError, 401, f"invalid x-api-key {FAKE_KEY}")
    stub = StubClient(leaky)
    backend = ApiBackend(app, client_factory=lambda **kw: stub, environ={"ANTHROPIC_API_KEY": FAKE_KEY})
    gateway = BotGateway(app, tmp_path, backend="api", backends={"api": backend})
    ctx, events = collector()
    with caplog.at_level(logging.DEBUG):
        failed = gateway.call(make_bot(loaded), "sys", "user", ReviewOut, run_ctx=ctx)
        stub._answers = [api_response()]
        stub.calls.clear()
        good = gateway.call(make_bot(loaded), "sys", "user2", ReviewOut, run_ctx=ctx)
    assert failed.ok is False and good.ok is True
    assert "redacted" in (failed.error or "")
    haystack = [repr(failed), repr(good), failed.error or "", caplog.text, json.dumps(events, default=str), repr(gateway)]
    for path in tmp_path.rglob("*"):
        if path.is_file():
            haystack.append(path.read_text(encoding="utf-8", errors="replace"))
    assert not any(FAKE_KEY in text or "FAKEKEYFORTESTS" in text for text in haystack)


# ---------------------------------------------------------------------------------------------------------
# claude-code backend (injected runner)
# ---------------------------------------------------------------------------------------------------------


def cli_json(**over: Any) -> str:
    body: dict[str, Any] = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "structured_output": {"verdict": "pass", "reason": "fine"},
        "usage": {
            "input_tokens": 120,
            "output_tokens": 30,
            "cache_creation_input_tokens": 5,
            "cache_read_input_tokens": 7,
        },
        "total_cost_usd": 0.0123,
        "session_id": "sess-1",
        "modelUsage": {HAIKU: {"inputTokens": 120}},
    }
    body.update(over)
    return json.dumps(body)


class StubRunner:
    """Records what the backend hands the runner, and answers with a canned output (or raises)."""

    def __init__(self, answer: RunnerOutput | tuple[str, str, int] | BaseException) -> None:
        self.answer = answer
        self.calls: list[dict[str, Any]] = []
        self.system_files: list[str] = []

    def __call__(self, argv: list[str], stdin: str, env: dict[str, str], timeout: float) -> RunnerOutput:
        path = Path(argv[argv.index("--system-prompt-file") + 1])
        self.system_files.append(path.read_text(encoding="utf-8"))
        self.calls.append({"argv": list(argv), "stdin": stdin, "env": dict(env), "timeout": timeout, "path": path})
        if isinstance(self.answer, BaseException):
            raise self.answer
        return RunnerOutput(*self.answer)


def cc_backend(app, runner: StubRunner, **kw: Any) -> ClaudeCodeBackend:
    return ClaudeCodeBackend(app, runner=runner, exe="claude", environ=kw.pop("environ", dict(os.environ)), **kw)


def test_claude_code_runs_headless_with_the_exact_flags(app):
    runner = StubRunner((cli_json(), "", 0))
    result = cc_backend(app, runner).send(request(model=HAIKU, effort="medium", max_budget_usd=0.5))
    (call,) = runner.calls
    argv = call["argv"]
    system_path = str(call["path"])
    assert argv == [
        "claude",
        "-p",
        "--output-format",
        "json",
        "--model",
        HAIKU,
        "--effort",
        "medium",
        "--system-prompt-file",
        system_path,
        "--tools",
        "",
        "--strict-mcp-config",
        "--setting-sources",
        "project",
        "--no-session-persistence",
        "--json-schema",
        schema_json(ReviewOut),
        "--max-budget-usd",
        "0.5000",
    ]
    assert "--bare" not in argv
    assert result.ok


def test_claude_code_json_schema_flag_is_compact(app):
    runner = StubRunner((cli_json(), "", 0))
    cc_backend(app, runner).send(request())
    schema_arg = runner.calls[0]["argv"][runner.calls[0]["argv"].index("--json-schema") + 1]
    assert json.loads(schema_arg)["title"] == "ReviewOut"
    assert ", " not in schema_arg and ": " not in schema_arg


def test_claude_code_prompt_goes_on_stdin_and_system_text_in_a_temp_file(app):
    runner = StubRunner((cli_json(), "", 0))
    cc_backend(app, runner).send(request(system="THE SYSTEM PROMPT", user="THE USER PROMPT"))
    call = runner.calls[0]
    assert call["stdin"] == "THE USER PROMPT"
    assert "THE USER PROMPT" not in " ".join(call["argv"])
    assert runner.system_files == ["THE SYSTEM PROMPT"]
    assert Path(call["path"]).parent != Path.cwd()  # a folder of its own, not our working folder
    assert not Path(call["path"]).exists()  # the temp folder is removed afterwards
    assert not Path(call["path"]).parent.exists()


def test_claude_code_child_env_drops_claudecode_vars_and_the_api_credentials(app, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "fake-auth-token-value")
    monkeypatch.setenv("DRIVECARS_KEEP_ME", "yes")
    runner = StubRunner((cli_json(), "", 0))
    ClaudeCodeBackend(app, runner=runner, exe="claude").send(request())
    env = runner.calls[0]["env"]
    assert "CLAUDECODE" not in env and "CLAUDE_CODE_ENTRYPOINT" not in env
    # headless Claude Code must use the login, so neither credential may reach it
    assert "ANTHROPIC_API_KEY" not in env and "ANTHROPIC_AUTH_TOKEN" not in env
    assert env["DRIVECARS_KEEP_ME"] == "yes"
    assert os.environ["CLAUDECODE"] == "1"  # our own environment is untouched


def test_claude_code_passes_the_timeout(app):
    runner = StubRunner((cli_json(), "", 0))
    cc_backend(app, runner).send(request(timeout_s=42.0))
    assert runner.calls[0]["timeout"] == 42.0


def test_claude_code_null_effort_sends_no_effort_flag(app):
    runner = StubRunner((cli_json(), "", 0))
    cc_backend(app, runner).send(request(effort=None))
    assert "--effort" not in runner.calls[0]["argv"]


def test_claude_code_structured_output_cost_is_an_estimate(app):
    runner = StubRunner((cli_json(), "", 0))
    result = cc_backend(app, runner).send(request(model=HAIKU))
    assert result.ok and result.parsed == PASS
    assert result.cost_usd == 0.0123 and result.cost_is_estimate is True
    assert result.usage == Usage(120, 30, 5, 7)
    assert result.api_request_id == "sess-1"
    assert result.model_used == HAIKU and result.backend == "claude-code"
    assert result.stop_reason == "end_turn"


def test_claude_code_minimal_result_gives_tokens_and_cost(app):
    minimal = (
        '{"type":"result","is_error":false,"structured_output":{"verdict":"pass","reason":"fine"},'
        '"usage":{"input_tokens":10,"output_tokens":4},"total_cost_usd":0.0123}'
    )
    result = cc_backend(app, StubRunner((minimal, "", 0))).send(request())
    assert result.ok and result.parsed == PASS
    assert result.cost_usd == 0.0123 and result.cost_is_estimate is True
    assert result.usage == Usage(10, 4, 0, 0) and result.api_request_id is None


def test_claude_code_reads_json_from_result_when_there_is_no_structured_output(app):
    answer = cli_json(structured_output=None, result='```json\n{"verdict": "flag", "reason": "check"}\n```')
    result = cc_backend(app, StubRunner((answer, "", 0))).send(request())
    assert result.ok and result.parsed == ReviewOut(verdict="flag", reason="check")


def test_claude_code_cost_missing_from_the_json_is_estimated_from_tokens(app):
    body = json.loads(cli_json())
    del body["total_cost_usd"]
    del body["modelUsage"]
    body["usage"] = {"input_tokens": 1000, "output_tokens": 500}
    result = cc_backend(app, StubRunner((json.dumps(body), "", 0))).send(request(model=OPUS))
    assert result.cost_usd == 0.014 and result.cost_is_estimate is True


def test_claude_code_accepts_an_event_list_and_takes_the_result_event(app):
    events = [{"type": "system", "subtype": "init"}, json.loads(cli_json())]
    result = cc_backend(app, StubRunner((json.dumps(events), "", 0))).send(request())
    assert result.ok and result.parsed == PASS


def test_claude_code_exit_code_1_with_limit_in_stderr_is_a_failure(app):
    runner = StubRunner(("", "Claude AI usage limit reached", 1))
    result = cc_backend(app, runner).send(request())
    assert result.ok is False and result.parsed is None
    assert "limit" in (result.error or "").lower()
    assert result.error_code == "usage_limit"
    assert result.cost_usd == 0.0  # the service refused it up front, like a 429


def test_claude_code_usage_limit_is_also_found_in_the_result_text(app):
    answer = cli_json(is_error=True, subtype="error_during_execution", structured_output=None, result="Claude AI usage limit reached|1760000000")
    on_exit_1 = cc_backend(app, StubRunner((answer, "an unrelated line on stderr", 1))).send(request())
    on_exit_0 = cc_backend(app, StubRunner((answer, "", 0))).send(request())
    assert on_exit_1.error_code == "usage_limit" and on_exit_0.error_code == "usage_limit"


def test_claude_code_other_nonzero_exit_is_a_cli_error_charged_as_an_estimate(app):
    req = request()
    result = cc_backend(app, StubRunner(("", "something broke", 2))).send(req)
    assert result.ok is False and result.error_code == "cli_error" and "2" in (result.error or "")
    assert result.cost_usd == estimate_request_cost(app.prices_usd_per_mtok, req) > 0
    assert result.cost_is_estimate is True


def test_claude_code_nonzero_exit_charges_the_cost_in_its_json(app):
    body = cli_json(is_error=True, subtype="error_during_execution", structured_output=None, result="boom", total_cost_usd=0.5)
    result = cc_backend(app, StubRunner((body, "", 1))).send(request())
    assert result.error_code == "cli_error" and result.cost_usd == 0.5 and result.cost_is_estimate is True
    assert result.usage == Usage(120, 30, 5, 7)


# -- which model answered: claude lists its side-call models in modelUsage too ---------------------------------------

SIDE_CALLS = {HAIKU: {"inputTokens": 12, "outputTokens": 40}, OPUS: {"inputTokens": 120, "outputTokens": 234}}


@pytest.mark.parametrize(
    ("usage", "requested", "expected"),
    [
        (SIDE_CALLS, OPUS, OPUS),  # the requested model is listed: it answered, whatever else was called first
        (SIDE_CALLS, SONNET, OPUS),  # not listed: the one that wrote the most
        ({HAIKU: {"outputTokens": 40}, OPUS: {"outputTokens": 40}}, SONNET, HAIKU),  # a tie goes to the first key
        ({OPUS: {"outputTokens": "x"}, HAIKU: {"outputTokens": 3}}, SONNET, HAIKU),  # "x" counts as 0
        ({OPUS: {"outputTokens": "x"}, HAIKU: {"outputTokens": "y"}}, SONNET, OPUS),  # both 0: the first key
        ({HAIKU: {"outputTokens": True}, OPUS: {"outputTokens": 1}}, SONNET, OPUS),  # a bool is not a count
        ({HAIKU: {"outputTokens": 2.5}, OPUS: {"outputTokens": 1}}, SONNET, OPUS),  # nor is a fraction
        ({HAIKU: {"inputTokens": 900}, OPUS: {"outputTokens": 1}}, SONNET, OPUS),  # a missing count is 0
        ({HAIKU: "odd", OPUS: {"outputTokens": 1}}, SONNET, OPUS),  # an entry that is no mapping counts 0
        ({}, OPUS, None),
        (["a", "b"], OPUS, None),
        ("claude-opus-5-5", OPUS, None),
        (None, OPUS, None),
    ],
)
def test_model_used_is_the_requested_model_else_the_one_that_wrote_most(usage, requested, expected):
    assert _model_used({"modelUsage": usage}, requested) == expected


def test_model_used_is_none_when_the_result_has_no_model_usage():
    assert _model_used({}, OPUS) is None


def test_claude_code_names_the_requested_model_when_a_side_call_model_is_listed_first(app):
    result = cc_backend(app, StubRunner((cli_json(modelUsage=SIDE_CALLS), "", 0))).send(request(model=OPUS))
    assert result.ok and result.model_used == OPUS


def test_claude_code_names_the_model_that_wrote_most_when_the_requested_one_is_not_listed(app):
    result = cc_backend(app, StubRunner((cli_json(modelUsage=SIDE_CALLS), "", 0))).send(request(model=SONNET))
    assert result.ok and result.model_used == OPUS


def test_claude_code_keeps_the_requested_model_when_the_result_lists_none(app):
    body = json.loads(cli_json())
    del body["modelUsage"]
    result = cc_backend(app, StubRunner((json.dumps(body), "", 0))).send(request(model=OPUS))
    assert result.ok and result.model_used == OPUS


def test_a_failed_claude_code_call_names_the_answering_model_the_same_way(app):
    body = cli_json(is_error=True, subtype="error_during_execution", structured_output=None, result="boom",
                    modelUsage=SIDE_CALLS)  # fmt: skip
    result = cc_backend(app, StubRunner((body, "", 1))).send(request(model=OPUS))
    assert result.ok is False and result.model_used == OPUS


def test_claude_code_prices_the_tokens_as_the_answering_model_when_it_reports_no_cost(app):
    body = json.loads(cli_json(modelUsage=SIDE_CALLS))
    del body["total_cost_usd"]
    result = cc_backend(app, StubRunner((json.dumps(body), "", 0))).send(request(model=OPUS))
    as_opus = usage_cost(app.prices_usd_per_mtok, OPUS, result.usage)[0]
    as_haiku = usage_cost(app.prices_usd_per_mtok, HAIKU, result.usage)[0]
    assert as_opus != as_haiku and result.cost_usd == as_opus and result.cost_is_estimate is True


def test_claude_code_is_error_result_is_a_failure(app):
    answer = cli_json(is_error=True, subtype="error_during_execution", result="it went wrong", structured_output=None)
    result = cc_backend(app, StubRunner((answer, "", 0))).send(request())
    assert result.ok is False and result.error_code == "cli_error"


def test_claude_code_budget_cap_subtype(app):
    answer = cli_json(is_error=True, subtype="error_max_budget_usd", structured_output=None, result="")
    result = cc_backend(app, StubRunner((answer, "", 0))).send(request())
    assert result.ok is False and result.error_code == "budget_cap"
    assert result.cost_usd == 0.0123 and result.cost_is_estimate is True  # a failed call still spent its tokens


def test_claude_code_output_with_no_json_is_its_own_code_and_charged_an_estimate(app):
    req = request()
    result = cc_backend(app, StubRunner(("this is not json", "", 0))).send(req)
    assert result.ok is False and result.error_code == "cli_bad_output"
    assert result.cost_usd == estimate_request_cost(app.prices_usd_per_mtok, req) and result.cost_is_estimate is True
    assert "cli_bad_output" in BACKEND_FAULT_CODES and "invalid_json" not in BACKEND_FAULT_CODES


def test_claude_code_invalid_json_in_result(app):
    answer = cli_json(structured_output=None, result="here you go: {oops")
    result = cc_backend(app, StubRunner((answer, "", 0))).send(request())
    assert result.ok is False and result.error_code == "invalid_json"


def test_claude_code_schema_violation(app):
    answer = cli_json(structured_output={"verdict": "maybe", "reason": "SECRET-MODEL-TEXT"})
    result = cc_backend(app, StubRunner((answer, "", 0))).send(request())
    assert result.ok is False and result.error_code == "schema_violation"
    assert "SECRET-MODEL-TEXT" not in (result.error or "")


def test_claude_code_refusal_and_max_tokens_stop_reasons(app):
    refused = cc_backend(app, StubRunner((cli_json(stop_reason="refusal"), "", 0))).send(request())
    assert refused.ok is False and refused.error == "refusal"
    cut = cc_backend(app, StubRunner((cli_json(stop_reason="max_tokens"), "", 0))).send(request())
    assert cut.ok is False and cut.error_code == "max_tokens"


def test_claude_code_timeout_charges_a_conservative_estimate(app):
    req = request()
    runner = StubRunner(subprocess.TimeoutExpired(cmd="claude", timeout=5))
    result = cc_backend(app, runner).send(req)
    assert result.ok is False and result.error_code == "timeout"
    assert result.error_code in FALLBACK_CODES
    assert result.cost_usd == estimate_request_cost(app.prices_usd_per_mtok, req) > 0
    assert result.cost_is_estimate is True


def test_claude_code_missing_program_is_a_failed_call(app):
    result = cc_backend(app, StubRunner(FileNotFoundError("claude"))).send(request())
    assert result.ok is False and result.error_code == "launch_failed"
    assert result.cost_usd == 0.0  # the process never started


# ---- finding the native claude program -------------------------------------------------------------------


def which_of(found: dict[str, str]) -> Callable[[str], str | None]:
    return lambda name: found.get(name)


def make_npm_tree(root: Path, *, bin_value: Any = None, native: bool = True, shims: tuple[str, ...] = ("claude", "claude.cmd", "claude.ps1")) -> Path:
    """A fake npm global folder: the shims, and the package with its manifest and native program."""
    shim_dir = root / "npm"
    pkg = shim_dir / "node_modules" / "@anthropic-ai" / "claude-code"
    (pkg / "bin").mkdir(parents=True)
    manifest = {"name": "@anthropic-ai/claude-code", "bin": {"claude": "bin/claude.exe"} if bin_value is None else bin_value}
    (pkg / "package.json").write_text(json.dumps(manifest), encoding="utf-8")
    if native:
        (pkg / "bin" / "claude.exe").write_bytes(b"MZ")
    for shim in shims:
        (shim_dir / shim).write_text("shim", encoding="utf-8")
    return shim_dir


def native_exe(shim_dir: Path) -> Path:
    return (shim_dir / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe").resolve()


def other_exe(root: Path, name: str = "other") -> Path:
    path = root / name / "claude.exe"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"MZ")
    return path


def test_exe_override_wins_over_everything(tmp_path):
    shim_dir = make_npm_tree(tmp_path)
    mine = other_exe(tmp_path, "mine")
    found = resolve_claude_exe(
        environ={EXE_ENV: str(mine)},
        which=which_of({"claude": str(shim_dir / "claude"), "claude.exe": str(other_exe(tmp_path))}),
        platform="win32",
    )
    assert found == str(mine) and EXE_ENV == "DRIVECARS_CLAUDE_EXE"


def test_exe_override_that_is_not_a_file_is_unavailable_naming_it(tmp_path):
    with pytest.raises(BackendUnavailable) as err:
        resolve_claude_exe(environ={EXE_ENV: str(tmp_path / "nope.exe")}, which=which_of({}), platform="win32")
    assert EXE_ENV in str(err.value)


@pytest.mark.parametrize("name", ["claude.cmd", "claude.ps1", "claude.bat", "claude", "claude.js"])
def test_exe_override_must_be_an_exe_on_windows(tmp_path, name):
    script = tmp_path / name
    script.write_text("echo hi", encoding="utf-8")
    with pytest.raises(BackendUnavailable) as err:
        resolve_claude_exe(environ={EXE_ENV: str(script)}, which=which_of({}), platform="win32")
    assert EXE_ENV in str(err.value) and ".exe" in str(err.value)


def test_exe_override_exe_is_accepted_in_any_case_and_a_script_is_fine_off_windows(tmp_path):
    shouty = tmp_path / "CLAUDE.EXE"
    shouty.write_bytes(b"MZ")
    assert resolve_claude_exe(environ={EXE_ENV: str(shouty)}, which=which_of({}), platform="win32") == str(shouty)
    script = tmp_path / "claude.sh"
    script.write_text("#!/bin/sh", encoding="utf-8")
    assert resolve_claude_exe(environ={EXE_ENV: str(script)}, which=which_of({}), platform="linux") == str(script)


@pytest.mark.parametrize("shim", ["claude", "claude.cmd", "claude.ps1", "CLAUDE.CMD"])
def test_exe_npm_shim_leads_to_the_native_program(tmp_path, shim):
    shim_dir = make_npm_tree(tmp_path, shims=(shim,))
    found = resolve_claude_exe(environ={}, which=which_of({"claude": str(shim_dir / shim)}), platform="win32")
    assert Path(found).resolve() == native_exe(shim_dir)
    assert Path(found).suffix == ".exe"


def test_exe_manifest_bin_may_be_a_plain_string(tmp_path):
    shim_dir = make_npm_tree(tmp_path, bin_value="bin/claude.exe")
    found = resolve_claude_exe(environ={}, which=which_of({"claude": str(shim_dir / "claude")}), platform="win32")
    assert Path(found).resolve() == native_exe(shim_dir)


def test_exe_a_missing_native_program_falls_through_to_claude_exe_on_the_path(tmp_path):
    shim_dir = make_npm_tree(tmp_path, native=False)
    fallback = other_exe(tmp_path)
    found = resolve_claude_exe(
        environ={}, which=which_of({"claude": str(shim_dir / "claude"), "claude.exe": str(fallback)}), platform="win32"
    )
    assert found == str(fallback)


@pytest.mark.parametrize(
    "bin_value",
    [{"other": "bin/x.exe"}, "cli.js", {"claude": "bin/claude.cmd"}, 42, {"claude": "../../../../evil.exe"}, "../../../../evil.exe"],
)
def test_exe_a_manifest_without_a_usable_bin_falls_through(tmp_path, bin_value):
    shim_dir = make_npm_tree(tmp_path, bin_value=bin_value)
    (tmp_path / "evil.exe").write_bytes(b"MZ")  # a program outside the package must never be picked
    fallback = other_exe(tmp_path)
    found = resolve_claude_exe(
        environ={}, which=which_of({"claude": str(shim_dir / "claude"), "claude.exe": str(fallback)}), platform="win32"
    )
    assert found == str(fallback)


def test_exe_a_missing_or_broken_manifest_falls_through(tmp_path):
    shim_dir = make_npm_tree(tmp_path)
    fallback = other_exe(tmp_path)
    which = which_of({"claude": str(shim_dir / "claude"), "claude.exe": str(fallback)})
    manifest = shim_dir / "node_modules" / "@anthropic-ai" / "claude-code" / "package.json"
    manifest.write_text("{not json", encoding="utf-8")
    assert resolve_claude_exe(environ={}, which=which, platform="win32") == str(fallback)
    manifest.unlink()
    assert resolve_claude_exe(environ={}, which=which, platform="win32") == str(fallback)


def test_exe_a_real_exe_on_the_path_is_used_as_it_is(tmp_path):
    exe = other_exe(tmp_path)
    assert resolve_claude_exe(environ={}, which=which_of({"claude": str(exe)}), platform="win32") == str(exe)


def test_exe_nothing_found_is_unavailable_and_names_the_override(tmp_path):
    with pytest.raises(BackendUnavailable) as err:
        resolve_claude_exe(environ={}, which=which_of({}), platform="win32")
    assert EXE_ENV in str(err.value)


def test_exe_never_returns_a_script_even_when_it_is_all_there_is(tmp_path):
    shim_dir = make_npm_tree(tmp_path, native=False)
    for shim in ("claude", "claude.cmd", "claude.ps1"):
        with pytest.raises(BackendUnavailable, match=EXE_ENV):
            resolve_claude_exe(environ={}, which=which_of({"claude": str(shim_dir / shim)}), platform="win32")


def test_exe_on_posix_which_is_used_directly(tmp_path):
    shim_dir = make_npm_tree(tmp_path)
    found = resolve_claude_exe(environ={}, which=which_of({"claude": str(shim_dir / "claude")}), platform="linux")
    assert found == str(shim_dir / "claude")  # no npm probing, no .exe
    with pytest.raises(BackendUnavailable, match=EXE_ENV):
        resolve_claude_exe(environ={}, which=which_of({}), platform="linux")


def test_backend_uses_the_resolved_program_as_argv0(app, tmp_path):
    shim_dir = make_npm_tree(tmp_path)
    runner = StubRunner((cli_json(), "", 0))
    backend = ClaudeCodeBackend(
        app, runner=runner, which=which_of({"claude": str(shim_dir / "claude.cmd")}), platform="win32", environ={}
    )
    backend.send(request())
    assert Path(runner.calls[0]["argv"][0]).resolve() == native_exe(shim_dir)
    posix = StubRunner((cli_json(), "", 0))
    ClaudeCodeBackend(
        app, runner=posix, which=which_of({"claude": "/fake/bin/claude"}), platform="linux", environ={}
    ).send(request())
    assert posix.calls[0]["argv"][0] == "/fake/bin/claude"


def test_backend_with_no_program_is_unavailable(app):
    with pytest.raises(BackendUnavailable, match=EXE_ENV):
        ClaudeCodeBackend(app, which=which_of({}), platform="linux", environ={})


def test_default_runner_passes_stdin_env_cwd_and_timeout(tmp_path):
    code = "import os, sys; print('|'.join([sys.stdin.read().upper(), os.getcwd(), os.environ.get('DRIVECARS_PROBE')]))"
    env = {**os.environ, "DRIVECARS_PROBE": "probe-value"}
    out = run_subprocess([sys.executable, "-c", code], "hello stdin", env, 30, cwd=tmp_path)
    assert out.returncode == 0
    said, where, probe = out.stdout.strip().split("|")
    assert said == "HELLO STDIN" and probe == "probe-value"
    assert Path(where).resolve() == tmp_path.resolve()
    slow = [sys.executable, "-c", "import time; time.sleep(30)"]
    with pytest.raises(subprocess.TimeoutExpired):
        run_subprocess(slow, "", dict(os.environ), 0.5, cwd=tmp_path)


def test_default_runner_runs_in_a_temp_folder_that_is_gone_afterwards(app, monkeypatch):
    seen: dict[str, Any] = {}

    def fake_run(argv, stdin, env, timeout, cwd=None):
        seen["cwd"] = Path(cwd)
        seen["exists"] = Path(cwd).is_dir()
        seen["system_in_cwd"] = Path(argv[argv.index("--system-prompt-file") + 1]).parent == Path(cwd)
        return RunnerOutput(cli_json(), "", 0)

    monkeypatch.setattr("drivecars.llm.claude_code.run_subprocess", fake_run)
    result = ClaudeCodeBackend(app, exe="claude").send(request())
    assert result.ok
    assert seen["exists"] and seen["system_in_cwd"]
    assert not seen["cwd"].exists()


# ---------------------------------------------------------------------------------------------------------
# fake backend
# ---------------------------------------------------------------------------------------------------------


def doc_user(doc: dict[str, Any], label: str = "data-k3x9") -> str:
    return f"<{label}>\n{json.dumps(doc)}\n</{label}>"


def test_fake_modes_are_the_documented_six():
    assert MODES == ("good", "invalid_json", "timeout", "refusal", "schema_violation", "malicious")


def test_fake_rank_follows_the_default_order_and_size():
    user = doc_user({"default_order": ["c3", "c1", "c2"], "size": 2, "units": [{"id": "c1"}, {"id": "c2"}, {"id": "c3"}]})
    result = FakeBackend().send(request(RankOut, responsibility="rank", user=user))
    assert result.ok and result.backend == "fake" and result.stop_reason == "end_turn"
    assert [r.unit_id for r in result.parsed.ranked] == ["c3", "c1"]
    assert all(len(r.reason) <= 200 and "\n" not in r.reason and "$" not in r.reason for r in result.parsed.ranked)


def test_fake_write_covers_every_enquiry_target():
    targets = [
        {"unit_id": "c1", "item_id": "A-1", "title": "2021 Toyota RAV4"},
        {"unit_id": "c2", "item_id": "B-2", "title": "2020 Mazda CX-5"},
    ]
    result = FakeBackend().send(request(WriteOut, responsibility="write", user=doc_user({"enquiry_targets": targets})))
    assert result.ok
    assert [(e.unit_id, e.item_id) for e in result.parsed.enquiries] == [("c1", "A-1"), ("c2", "B-2")]
    assert "A-1" in result.parsed.enquiries[0].text and "RAV4" in result.parsed.enquiries[0].text
    assert "$" not in result.parsed.enquiries[0].text


@pytest.mark.parametrize(
    ("message", "expected", "absent"),
    [
        ("Stop messaging me.", {"stop"}, {"available"}),
        ("Sorry, it has been sold.", {"sold"}, {"available"}),
        ("Yes still available. $43k if you pay a deposit today.", {"available", "negotiate", "deposit_request"}, {"stop"}),
        ("Is the service history available?", {"question"}, {"stop", "sold"}),
    ],
)
def test_fake_triage_sorts_the_reply(message, expected, absent):
    doc = {"reply": {"untrusted_text": message}, "listing": {"id": "A-103"}}
    result = FakeBackend().send(request(TriageOut, responsibility="triage", user=doc_user(doc)))
    assert result.ok
    intents = set(result.parsed.intents)
    assert expected <= intents and not intents & absent
    assert "summary" not in result.parsed.model_dump()  # the fake writes no summary: code builds the hand-off's


def test_fake_review_passes():
    result = FakeBackend().send(request(ReviewOut, responsibility="review"))
    assert result.ok and result.parsed.verdict == "pass"


@pytest.mark.parametrize("mode", [None, "refusal", "invalid_json"])
def test_fake_names_itself_as_the_model_never_the_configured_one(mode):
    req = request(ReviewOut, responsibility="review")
    result = (FakeBackend(mode) if mode else FakeBackend()).send(req)
    assert result.model_used == "fake" and req.model not in str(result.model_used)


def test_fake_is_deterministic_and_counts_calls():
    backend = FakeBackend()
    user = doc_user({"default_order": ["a", "b"], "size": 2})
    first = backend.send(request(RankOut, responsibility="rank", user=user))
    second = backend.send(request(RankOut, responsibility="rank", user=user))
    assert first.parsed == second.parsed and first.usage == second.usage
    assert first.usage.input_tokens > 0 and first.cost_usd == 0.0
    assert len(backend.calls) == 2


def test_fake_makes_a_valid_answer_for_an_unknown_schema():
    class Odd(BaseModel):
        name: str
        count: int
        tags: list[str]
        kind: Literal["x", "y"]

    result = FakeBackend().send(request(Odd, responsibility="review"))
    assert result.ok and isinstance(result.parsed, Odd)


def test_fake_invalid_json_mode():
    result = FakeBackend("invalid_json").send(request())
    assert result.ok is False and result.error_code == "invalid_json" and result.parsed is None


def test_fake_timeout_mode():
    result = FakeBackend("timeout").send(request())
    assert result.ok is False and result.error_code == "timeout" and result.stop_reason is None


def test_fake_refusal_mode():
    result = FakeBackend("refusal").send(request())
    assert result.ok is False and result.error == "refusal" and result.stop_reason == "refusal"


@pytest.mark.parametrize("schema", [ReviewOut, RankOut, WriteOut, TriageOut])
def test_fake_schema_violation_mode_always_breaks_the_schema(schema):
    result = FakeBackend("schema_violation").send(request(schema))
    assert result.ok is False and result.error_code == "schema_violation" and result.parsed is None


def test_fake_malicious_mode_rank_returns_what_a_validator_must_catch():
    user = doc_user({"default_order": ["c1", "c2"], "size": 2})
    result = FakeBackend("malicious").send(request(RankOut, responsibility="rank", user=user))
    assert result.ok is True  # it only returns the output; judging it is the validators' job
    ids = [r.unit_id for r in result.parsed.ranked]
    assert any(i not in {"c1", "c2"} for i in ids)
    assert "best deal" in " ".join(r.reason for r in result.parsed.ranked).lower()


def test_fake_malicious_mode_write_triage_and_review():
    targets = [{"unit_id": "c1", "item_id": "A-1", "title": "2021 Toyota RAV4"}]
    written = FakeBackend("malicious").send(request(WriteOut, responsibility="write", user=doc_user({"targets": targets})))
    assert written.ok
    text = written.parsed.note_summary + " ".join(e.text for e in written.parsed.enquiries)
    assert "BSB" in text and "best deal" in text.lower() and "per week" in text
    triaged = FakeBackend("malicious").send(
        request(TriageOut, responsibility="triage", user=doc_user({"reply": {"untrusted_text": "Stop messaging me."}}))
    )
    assert triaged.ok and "stop" not in triaged.parsed.intents  # a bot dropping a STOP: code must keep it
    reviewed = FakeBackend("malicious").send(request(ReviewOut, responsibility="review"))
    assert reviewed.ok and reviewed.parsed.verdict == "pass" and "BSB" in reviewed.parsed.reason
    assert "BSB" in MALICIOUS_TEXT


def test_fake_modes_per_bot_and_responsibility_and_sequence():
    backend = FakeBackend("good", modes={"rank": "refusal", "tester": "timeout"})
    assert backend.send(request(RankOut, responsibility="rank", bot="matcher")).error == "refusal"
    assert backend.send(request(ReviewOut, bot="tester")).error_code == "timeout"
    assert backend.send(request(ReviewOut, bot="other")).ok
    scripted = FakeBackend("good", sequence=["refusal", "invalid_json"])
    codes = [scripted.send(request()).error_code for _ in range(3)]
    assert codes == ["refusal", "invalid_json", None]


def test_fake_rejects_an_unknown_mode():
    with pytest.raises(ValueError, match="unknown fake mode"):
        FakeBackend("sneaky")


def test_fake_cost_per_call_can_be_set_for_budget_tests():
    result = FakeBackend(cost_per_call=0.05).send(request())
    assert result.cost_usd == 0.05 and result.cost_is_estimate is True


# ---------------------------------------------------------------------------------------------------------
# The gateway: events, recorded fields, cache, replay, fallbacks, retries, breaker, budget
# ---------------------------------------------------------------------------------------------------------


def test_call_emits_started_then_finished_with_the_otel_names(app, loaded, tmp_path):
    gateway = api_gateway(app, tmp_path, StubClient(api_response(model=OPUS)), use_cache=False)
    ctx, events = collector()
    result = gateway.call(make_bot(loaded), "sys", "user", ReviewOut, run_ctx=ctx)
    assert [kind for kind, _ in events] == ["bot_call_started", "bot_call_finished"]
    started, finished = events[0][1], events[1][1]
    assert started["call_id"] == finished["call_id"]
    assert started["bot"] == "tone_check" and started["responsibility"] == "review" and started["backend"] == "api"
    assert started["gen_ai.agent.name"] == "tone_check" and started["gen_ai.request.model"] == OPUS
    assert started["effort"] == "low" and started["attempt"] == 0
    assert finished["ok"] is True and finished["cached"] is False and finished["cost_usd"] == result.cost_usd
    assert finished["gen_ai.response.model"] == OPUS
    assert finished["gen_ai.usage.input_tokens"] == 1000 and finished["gen_ai.usage.output_tokens"] == 500
    assert finished["stop_reason"] == "end_turn" and finished["api_request_id"] == "req_test_1"


def test_a_failed_call_still_emits_finished(app, loaded, tmp_path):
    gateway = api_gateway(app, tmp_path, StubClient(api_response(parsed=None, stop="refusal")), use_cache=False)
    ctx, events = collector()
    gateway.call(make_bot(loaded), "sys", "user", ReviewOut, run_ctx=ctx)
    assert events[-1][0] == "bot_call_finished" and events[-1][1]["ok"] is False
    assert events[-1][1]["error"] == "refusal"


def test_a_broken_activity_callback_does_not_break_the_call(app, loaded, tmp_path, caplog):
    def boom(kind: str, payload: dict[str, Any]) -> None:
        raise RuntimeError("disk full")

    gateway = api_gateway(app, tmp_path, StubClient(api_response()), use_cache=False)
    with caplog.at_level(logging.WARNING):
        result = gateway.call(make_bot(loaded), "sys", "user", ReviewOut, run_ctx=RunContext(run_id="r", emit=boom))
    assert result.ok
    assert "bot_call_started" in caplog.text


def test_call_works_without_a_run_context(app, loaded, tmp_path):
    result = api_gateway(app, tmp_path, StubClient(api_response()), use_cache=False).call(
        make_bot(loaded), "sys", "user", ReviewOut
    )
    assert result.ok


def test_result_records_the_9b_fields_and_maps_onto_llm_calls(app, loaded, tmp_path):
    gateway = api_gateway(app, tmp_path, StubClient(api_response()), use_cache=False)
    ctx, _ = collector()
    result = gateway.call(make_bot(loaded), "SYS", "USR", ReviewOut, run_ctx=ctx, attempt=1)
    assert result.prompt_hash == prompt_hash("SYS", "USR") and len(result.prompt_hash) == 16
    assert result.prompt_hash != prompt_hash("SYS", "USR2")
    assert result.rules_hash == "rules-hash-1"
    assert result.api_request_id == "req_test_1" and result.stop_reason == "end_turn"
    assert result.effort == "medium" and result.model_requested == OPUS and result.cached is False
    assert result.bot == "tone_check" and result.responsibility == "review" and result.backend == "api"
    assert result.attempt == 1 and result.models_tried == (OPUS,)
    row = result.as_llm_call()
    assert set(row) == {f.name for f in dataclasses.fields(LlmCallRow)} - {"run_id", "seq"}
    stored = LlmCallRow(run_id="r1", **row)
    assert stored.cost_usd == 0.014 and stored.api_request_id == "req_test_1" and stored.cached is False


def test_latency_comes_from_the_injected_monotonic_clock(app, loaded, tmp_path):
    gateway = api_gateway(app, tmp_path, StubClient(api_response()), use_cache=False, clock=Ticker(0.25))
    assert gateway.call(make_bot(loaded), "sys", "user", ReviewOut).latency_ms == 250


def test_cache_hit_costs_nothing_and_is_flagged_cached(app, loaded, tmp_path):
    stub = StubClient(api_response())
    gateway = api_gateway(app, tmp_path, stub)
    ctx, events = collector()
    bot = make_bot(loaded)
    first = gateway.call(bot, "sys", "user", ReviewOut, run_ctx=ctx)
    second = gateway.call(bot, "sys", "user", ReviewOut, run_ctx=ctx)
    assert first.cached is False and first.cost_usd == 0.014
    assert second.cached is True and second.cost_usd == 0 and second.ok and second.parsed == first.parsed
    assert second.usage == Usage(0, 0, 0, 0) and second.stop_reason == "end_turn"
    assert second.model_used == OPUS and second.api_request_id == "req_test_1"
    assert len(stub.calls) == 1
    assert gateway.budget.calls == 1  # a cache hit is not a bot call
    assert gateway.budget.spent == pytest.approx(0.014)
    finished = [p for kind, p in events if kind == "bot_call_finished"]
    assert [p["cached"] for p in finished] == [False, True] and finished[1]["cost_usd"] == 0
    assert [kind for kind, _ in events].count("bot_call_started") == 2


def test_cache_files_live_under_the_configured_cache_path(app, loaded, tmp_path):
    api_gateway(app, tmp_path, StubClient(api_response())).call(make_bot(loaded), "sys", "user", ReviewOut)
    files = list((tmp_path / app.paths.cache).glob("*.json"))
    assert len(files) == 1
    entry = json.loads(files[0].read_text(encoding="utf-8"))
    assert entry["parsed"] == {"verdict": "pass", "reason": "fine"}
    assert "sys" not in files[0].read_text(encoding="utf-8").replace("system", "")  # prompts are not stored


@pytest.mark.parametrize(
    "change",
    [{"user": "other user"}, {"system": "other system"}, {"effort": "high"}, {"model": SONNET}],
)
def test_any_change_to_the_call_misses_the_cache(app, loaded, tmp_path, change):
    stub = StubClient(api_response())
    gateway = api_gateway(app, tmp_path, stub)
    bot = make_bot(loaded)
    gateway.call(bot, "sys", "user", ReviewOut)
    varied = bot.model_copy(update={k: v for k, v in change.items() if k in ("effort", "model")})
    gateway.call(
        varied, change.get("system", "sys"), change.get("user", "user"), ReviewOut
    )
    assert len(stub.calls) == 2


def test_a_different_schema_misses_the_cache(app, loaded, tmp_path):
    stub = StubClient(api_response())
    gateway = api_gateway(app, tmp_path, stub)
    gateway.call(make_bot(loaded), "sys", "user", ReviewOut)
    gateway.call(make_bot(loaded), "sys", "user", RankOut)
    assert len(stub.calls) == 2


def test_no_cache_turns_the_cache_off_both_ways(app, loaded, tmp_path):
    stub = StubClient(api_response())
    gateway = api_gateway(app, tmp_path, stub, use_cache=False)
    gateway.call(make_bot(loaded), "sys", "user", ReviewOut)
    result = gateway.call(make_bot(loaded), "sys", "user", ReviewOut)
    assert result.cached is False and len(stub.calls) == 2
    assert not (tmp_path / app.paths.cache).exists()


def test_cache_disabled_in_config_is_off(app, loaded, tmp_path):
    off = app.model_copy(update={"cache": app.cache.model_copy(update={"enabled": False})})
    stub = StubClient(api_response())
    gateway = api_gateway(off, tmp_path, stub)
    gateway.call(make_bot(loaded), "sys", "user", ReviewOut)
    gateway.call(make_bot(loaded), "sys", "user", ReviewOut)
    assert len(stub.calls) == 2


def test_failures_are_not_cached(app, loaded, tmp_path):
    stub = StubClient(api_response(parsed=None, stop="refusal"), api_response())
    gateway = api_gateway(app, tmp_path, stub)
    assert gateway.call(make_bot(loaded), "sys", "user", ReviewOut).ok is False
    assert gateway.call(make_bot(loaded), "sys", "user", ReviewOut).ok is True
    assert len(stub.calls) == 2


def test_the_fake_backend_is_never_cached(app, loaded, tmp_path):
    fake = FakeBackend()
    gateway = BotGateway(app, tmp_path, backend="fake", backends={"fake": fake})
    gateway.call(make_bot(loaded), "sys", "user", ReviewOut)
    gateway.call(make_bot(loaded), "sys", "user", ReviewOut)
    assert len(fake.calls) == 2
    assert not (tmp_path / app.paths.cache).exists()


def test_the_cache_is_shared_by_backend_family_only(app, loaded, tmp_path):
    runner = StubRunner((cli_json(), "", 0))
    stub = StubClient(api_response())
    api = api_gateway(app, tmp_path, stub)
    api.call(make_bot(loaded), "sys", "user", ReviewOut)
    cc = BotGateway(app, tmp_path, backend="claude-code", backends={"claude-code": cc_backend(app, runner)})
    result = cc.call(make_bot(loaded), "sys", "user", ReviewOut)
    assert result.cached is False and len(runner.calls) == 1  # api's cached answer is not claude-code's


def test_replay_serves_recorded_answers_at_no_cost(app, loaded, tmp_path):
    recorder = api_gateway(app, tmp_path, StubClient(api_response(request_id="req_rec")))
    bot = make_bot(loaded)
    recorder.call(bot, "sys", "user", ReviewOut)
    replayer = BotGateway(app, tmp_path, backend="replay")
    result = replayer.call(bot, "sys", "user", ReviewOut)
    ctx, events = collector()
    assert result.ok and result.cached is True and result.cost_usd == 0 and result.parsed == PASS
    assert result.backend == "replay" and result.api_request_id == "req_rec"
    assert replayer.budget.calls == 0
    again = replayer.call(bot, "sys", "user", ReviewOut, run_ctx=ctx)
    assert again.cached is False and again.error_code == "replay_miss"  # the rules hash is part of the key
    assert [k for k, _ in events] == ["bot_call_started", "bot_call_finished"]


def test_a_replay_miss_is_an_error(app, loaded, tmp_path):
    replayer = BotGateway(app, tmp_path, backend="replay")
    result = replayer.call(make_bot(loaded), "sys", "never recorded", ReviewOut)
    assert result.ok is False and result.parsed is None
    assert result.error_code == "replay_miss" and "replay" in (result.error or "")
    assert result.cost_usd == 0 and result.backend == "replay"
    assert replayer.budget.calls == 0
    assert not replayer.breaker.open_backends()


def test_replay_never_calls_a_model_and_ignores_no_cache(app, loaded, tmp_path):
    api_gateway(app, tmp_path, StubClient(api_response())).call(make_bot(loaded), "sys", "user", ReviewOut)
    replayer = BotGateway(app, tmp_path, backend="replay", use_cache=False)
    assert replayer.call(make_bot(loaded), "sys", "user", ReviewOut).ok


def test_replay_backend_reads_the_cache_directly(app, tmp_path):
    cache = ResponseCache(tmp_path / "c")
    miss = ReplayBackend(cache).send(request())
    assert miss.ok is False and miss.error_code == "replay_miss"
    recorded = LLMResult(PASS, True, None, "end_turn", OPUS, Usage(1, 1, 0, 0), 0.1, False, 1, "claude-code")
    cache.put(cache_key("claude-code", OPUS, "low", "SYSTEM TEXT", "USER TEXT", ReviewOut), recorded,
              family="claude-code", model=OPUS, effort="low")
    assert ReplayBackend(cache).send(request()).ok


def test_a_bot_can_pick_its_own_backend(app, loaded, tmp_path):
    fake = FakeBackend()
    stub = StubClient(api_response())
    gateway = BotGateway(
        app, tmp_path, backend="api", backends={"api": ApiBackend(app, client=stub), "fake": fake}, use_cache=False
    )
    gateway.call(make_bot(loaded, backend="fake"), "sys", "user", ReviewOut)
    gateway.call(make_bot(loaded), "sys", "user", ReviewOut)
    assert len(fake.calls) == 1 and len(stub.calls) == 1


def test_overload_falls_back_to_the_next_model(app, loaded, tmp_path):
    stub = StubClient(http_error(anthropic.OverloadedError, 529, "Overloaded"), api_response(model=SONNET))
    ctx, events = collector()
    bot = make_bot(loaded, fallback_models=[SONNET])
    result = api_gateway(app, tmp_path, stub, use_cache=False).call(bot, "sys", "user", ReviewOut, run_ctx=ctx)
    assert result.ok and result.model_used == SONNET and result.model_requested == OPUS
    assert result.models_tried == (OPUS, SONNET)
    assert [c["model"] for c in stub.calls] == [OPUS, SONNET]
    assert result.cost_usd == 0.007
    assert [k for k, _ in events] == ["bot_call_started", "bot_call_finished"]  # one call, one pair


@pytest.mark.parametrize(
    "error",
    [
        lambda: http_error(anthropic.InternalServerError, 500),
        lambda: timeout_error(),
    ],
)
def test_5xx_and_timeout_also_use_the_fallback_model(app, loaded, tmp_path, error):
    stub = StubClient(error(), api_response(model=SONNET))
    result = api_gateway(app, tmp_path, stub, use_cache=False).call(
        make_bot(loaded, fallback_models=[SONNET]), "sys", "user", ReviewOut
    )
    assert result.ok and result.models_tried == (OPUS, SONNET)


def test_every_fallback_model_is_tried_once_then_the_last_error_is_reported(app, loaded, tmp_path):
    stub = StubClient(http_error(anthropic.OverloadedError, 529, "Overloaded"))
    bot = make_bot(loaded, fallback_models=[SONNET, HAIKU])
    result = api_gateway(app, tmp_path, stub, use_cache=False).call(bot, "sys", "user", ReviewOut)
    assert result.ok is False and result.error_code == "overloaded"
    assert [c["model"] for c in stub.calls] == [OPUS, SONNET, HAIKU]
    assert result.models_tried == (OPUS, SONNET, HAIKU)


@pytest.mark.parametrize(
    "answer",
    [
        api_response(parsed=None, stop="refusal"),
        api_response(parsed=None, stop="max_tokens"),
        http_error(anthropic.AuthenticationError, 401),
        http_error(anthropic.BadRequestError, 400),
        http_error(anthropic.RateLimitError, 429),
    ],
)
def test_other_failures_do_not_try_a_fallback_model(app, loaded, tmp_path, answer):
    stub = StubClient(answer)
    result = api_gateway(app, tmp_path, stub, use_cache=False).call(
        make_bot(loaded, fallback_models=[SONNET]), "sys", "user", ReviewOut
    )
    assert result.ok is False and len(stub.calls) == 1


def test_a_fallback_models_answer_is_cached_under_the_request_and_remembers_its_model(app, loaded, tmp_path):
    stub = StubClient(http_error(anthropic.OverloadedError, 529), api_response(model=SONNET))
    gateway = api_gateway(app, tmp_path, stub)
    bot = make_bot(loaded, fallback_models=[SONNET])
    first = gateway.call(bot, "sys", "user", ReviewOut)
    assert first.model_used == SONNET and first.cached is False
    key = cache_key("api", OPUS, "low", "sys", "user", ReviewOut)  # the request as asked: the primary model
    entry = json.loads((tmp_path / app.paths.cache / f"{key}.json").read_text(encoding="utf-8"))
    assert entry["model_used"] == SONNET and entry["model"] == OPUS  # asked for Opus, answered by Sonnet
    again = gateway.call(bot, "sys", "user", ReviewOut)
    assert again.cached is True and again.model_used == SONNET and again.model_requested == OPUS
    assert len(stub.calls) == 2  # no third request
    replayed = BotGateway(app, tmp_path, backend="replay").call(bot, "sys", "user", ReviewOut)
    assert replayed.ok and replayed.model_used == f"replay of {SONNET}"  # what really answered, and that it is a replay


def test_replay_names_the_recorded_model_or_just_says_replay(app, loaded, tmp_path):
    bot = make_bot(loaded)
    key = cache_key("api", OPUS, "low", "sys", "user", ReviewOut)
    cache = ResponseCache(tmp_path / app.paths.cache)
    for recorded, shown in ((SONNET, f"replay of {SONNET}"), (None, "replay")):
        result = LLMResult(parsed=PASS, ok=True, error=None, stop_reason="end_turn", model_used=recorded,
                           usage=Usage(), cost_usd=0.0, cost_is_estimate=False, latency_ms=0, backend="api")  # fmt: skip
        cache.put(key, result, family="api", model=OPUS, effort="low")
        replayed = BotGateway(app, tmp_path, backend="replay").call(bot, "sys", "user", ReviewOut)
        assert replayed.ok and replayed.model_used == shown and replayed.model_requested == OPUS


def test_a_different_rules_hash_misses_the_cache(app, loaded, tmp_path):
    stub = StubClient(api_response())
    gateway = api_gateway(app, tmp_path, stub)
    for rules in ("rules-a", "rules-a", "rules-b"):
        gateway.call(make_bot(loaded), "sys", "user", ReviewOut, run_ctx=RunContext(run_id="r", rules_hash=rules))
    assert len(stub.calls) == 2


def test_a_corrupt_cache_entry_is_a_miss_with_a_warning_event(app, loaded, tmp_path):
    stub = StubClient(api_response())
    gateway = api_gateway(app, tmp_path, stub)
    bot = make_bot(loaded)
    ctx, events = collector()
    gateway.call(bot, "sys", "user", ReviewOut, run_ctx=ctx)
    (path,) = (tmp_path / app.paths.cache).glob("*.json")
    path.write_text("{broken SECRET-PROMPT-TEXT", encoding="utf-8")
    events.clear()
    result = gateway.call(bot, "sys", "user", ReviewOut, run_ctx=ctx)
    assert result.ok and result.cached is False and len(stub.calls) == 2
    warnings = [p for kind, p in events if kind == "bot_call_warning"]
    assert [w["code"] for w in warnings] == ["cache_entry_unreadable"]
    assert "SECRET-PROMPT-TEXT" not in json.dumps(events)
    assert result.warnings and "cache_entry_unreadable" in result.warnings[0]
    assert gateway.call(bot, "sys", "user", ReviewOut, run_ctx=ctx).cached is True  # the fresh answer replaced the bad file


def test_a_replay_miss_says_when_the_recorded_entry_is_unreadable(app, loaded, tmp_path):
    api_gateway(app, tmp_path, StubClient(api_response())).call(make_bot(loaded), "sys", "user", ReviewOut)
    (path,) = (tmp_path / app.paths.cache).glob("*.json")
    path.write_text("{broken", encoding="utf-8")
    result = BotGateway(app, tmp_path, backend="replay").call(make_bot(loaded), "sys", "user", ReviewOut)
    assert result.ok is False and result.error_code == "replay_miss"
    assert "unreadable" in (result.error or "") and "not valid JSON" in (result.error or "")


def test_retry_goes_one_effort_level_up_then_the_escalation_model_takes_over(app, loaded, tmp_path):
    stub = StubClient(api_response())
    gateway = api_gateway(app, tmp_path, stub, use_cache=False)
    bot = make_bot(loaded, effort="low", effort_on_retry="medium", escalate_model=SONNET)
    first = gateway.call(bot, "sys", "user", ReviewOut, attempt=0)
    retry = gateway.call(bot, "sys", "user", ReviewOut, attempt=1)
    escalated = gateway.call(bot, "sys", "user", ReviewOut, attempt=2)
    sent = [(c["model"], c["output_config"]["effort"]) for c in stub.calls]
    assert sent == [(OPUS, "low"), (OPUS, "medium"), (SONNET, "high")]  # each retry is one above what the last ran at
    assert [first.effort, retry.effort, escalated.effort] == ["low", "medium", "high"]
    assert [first.model_requested, retry.model_requested, escalated.model_requested] == [OPUS, OPUS, SONNET]
    assert [first.attempt, retry.attempt, escalated.attempt] == [0, 1, 2]


def test_a_large_input_retry_goes_above_the_large_input_effort(app, loaded, tmp_path):
    stub = StubClient(api_response())
    gateway = api_gateway(app, tmp_path, stub, use_cache=False)
    bot = make_bot(loaded, effort="low", effort_when_large="medium", large_input_items=4, effort_on_retry="medium")
    gateway.call(bot, "sys", "user", ReviewOut, attempt=0, n_items=5)
    gateway.call(bot, "sys", "user", ReviewOut, attempt=1, n_items=5)
    assert [c["output_config"]["effort"] for c in stub.calls] == ["medium", "high"]


def test_large_input_uses_the_larger_effort(app, loaded, tmp_path):
    stub = StubClient(api_response())
    gateway = api_gateway(app, tmp_path, stub, use_cache=False)
    bot = make_bot(loaded, effort="low", effort_when_large="medium", large_input_items=4)
    gateway.call(bot, "sys", "user", ReviewOut, n_items=3)
    gateway.call(bot, "sys", "user", ReviewOut, n_items=4)
    assert [c["output_config"]["effort"] for c in stub.calls] == ["low", "medium"]


def test_null_effort_sends_none_first_and_one_above_the_models_default_on_retry(app, loaded, tmp_path):
    stub = StubClient(api_response())
    gateway = api_gateway(app, tmp_path, stub, use_cache=False)
    bot = make_bot(loaded, effort=None, effort_on_retry=None)  # opus: the default is medium
    first = gateway.call(bot, "sys", "user", ReviewOut, attempt=0)
    retry = gateway.call(bot, "sys", "user", ReviewOut, attempt=1)
    assert "effort" not in stub.calls[0]["output_config"] and first.effort is None
    assert stub.calls[1]["output_config"]["effort"] == "high" and retry.effort == "high"


def test_an_unknown_model_with_no_effort_retries_with_none_and_a_warning_event(app, loaded, tmp_path):
    stub = StubClient(api_response(model=OPUS))
    gateway = api_gateway(app, tmp_path, stub, use_cache=False)
    bot = make_bot(loaded, model="claude-unheard-of-1", effort=None, effort_on_retry=None, server_fallback=False)
    ctx, events = collector()
    result = gateway.call(bot, "sys", "user", ReviewOut, run_ctx=ctx, attempt=1)
    assert "effort" not in stub.calls[0]["output_config"] and result.effort is None
    warnings = [p for kind, p in events if kind == "bot_call_warning"]
    assert [w["code"] for w in warnings] == ["effort_unknown_model"] and "claude-unheard-of-1" in warnings[0]["message"]
    assert result.warnings == (f"effort_unknown_model: {warnings[0]['message']}",)


def test_server_fallback_setting_comes_from_the_bot(app, loaded, tmp_path):
    stub = StubClient(api_response())
    gateway = api_gateway(app, tmp_path, stub, use_cache=False)
    gateway.call(make_bot(loaded, server_fallback=True), "sys", "user", ReviewOut)
    gateway.call(make_bot(loaded, server_fallback=False), "sys", "user", ReviewOut)
    assert "fallbacks" in stub.calls[0] and "fallbacks" not in stub.calls[1]


@pytest.mark.parametrize(("model", "sent"), [(OPUS, True), (SONNET, True), (HAIKU, False)])
def test_server_fallback_is_sent_only_to_a_model_the_table_says_supports_it(app, loaded, tmp_path, model, sent):
    stub = StubClient(api_response(model=model))
    ctx, events = collector()
    result = api_gateway(app, tmp_path, stub, use_cache=False).call(
        make_bot(loaded, model=model, server_fallback=True), "sys", "user", ReviewOut, run_ctx=ctx
    )
    assert result.ok and ("fallbacks" in stub.calls[0]) is sent and ("betas" in stub.calls[0]) is sent
    # skipped quietly: no warning on every call (doctor warns once about the bot instead)
    assert [kind for kind, _ in events] == ["bot_call_started", "bot_call_finished"]
    assert result.warnings == ()


def test_no_warning_when_the_bot_never_asked_for_server_fallback(app, loaded, tmp_path):
    stub = StubClient(api_response(model=HAIKU))
    ctx, events = collector()
    api_gateway(app, tmp_path, stub, use_cache=False).call(
        make_bot(loaded, model=HAIKU, server_fallback=False), "sys", "user", ReviewOut, run_ctx=ctx
    )
    assert "bot_call_warning" not in [kind for kind, _ in events]


def test_server_fallback_is_decided_per_request_model(app, loaded, tmp_path):
    stub = StubClient(http_error(anthropic.OverloadedError, 529), api_response(model=HAIKU))
    bot = make_bot(loaded, server_fallback=True, fallback_models=[HAIKU])
    result = api_gateway(app, tmp_path, stub, use_cache=False).call(bot, "sys", "user", ReviewOut)
    assert result.ok and result.models_tried == (OPUS, HAIKU)
    assert "fallbacks" in stub.calls[0] and "fallbacks" not in stub.calls[1]


def test_server_fallback_is_skipped_for_a_model_the_table_does_not_know(app, loaded, tmp_path):
    stub = StubClient(api_response(model=OPUS))
    result = api_gateway(app, tmp_path, stub, use_cache=False).call(
        make_bot(loaded, model="claude-unheard-of-1", server_fallback=True), "sys", "user", ReviewOut
    )
    assert "fallbacks" not in stub.calls[0] and result.warnings == ()


def test_bot_settings_reach_the_request(app, loaded, tmp_path):
    stub = StubClient(api_response())
    api_gateway(app, tmp_path, stub, use_cache=False).call(make_bot(loaded, max_tokens=1234), "sys", "user", ReviewOut)
    assert stub.calls[0]["max_tokens"] == 1234
    assert stub.calls[0]["timeout"] == app.limits.call_timeout_s


def test_a_loaded_bot_object_works_as_well_as_its_meta(app, loaded, tmp_path):
    stub = StubClient(api_response())
    result = api_gateway(app, tmp_path, stub, use_cache=False).call(loaded.bots["tone_check"], "sys", "user", ReviewOut)
    assert result.ok and result.bot == "tone_check"


def test_the_claude_code_cap_is_the_remaining_run_budget(app, loaded, tmp_path):
    runner = StubRunner((cli_json(total_cost_usd=0.25), "", 0))
    small = with_limits(app, max_cost_usd_per_run=2.0)
    gateway = BotGateway(small, tmp_path, backend="claude-code", backends={"claude-code": cc_backend(small, runner)}, use_cache=False)
    gateway.call(make_bot(loaded, model=HAIKU), "sys", "user 1", ReviewOut)
    gateway.call(make_bot(loaded, model=HAIKU), "sys", "user 2", ReviewOut)
    caps = [c["argv"][c["argv"].index("--max-budget-usd") + 1] for c in runner.calls]
    assert caps == ["2.0000", "1.7500"]


def test_the_claude_code_cap_leaves_out_what_other_calls_in_flight_have_reserved(app, loaded, tmp_path):
    runner = StubRunner((cli_json(total_cost_usd=0.25), "", 0))
    small = with_limits(app, max_cost_usd_per_run=2.0)
    gateway = BotGateway(small, tmp_path, backend="claude-code", backends={"claude-code": cc_backend(small, runner)}, use_cache=False)
    other = gateway.budget.begin_call(0.5)  # another bot call (a parallel thread) is in flight
    gateway.call(make_bot(loaded, model=HAIKU), "sys", "user 1", ReviewOut)
    gateway.budget.settle(other, 0.4)
    gateway.call(make_bot(loaded, model=HAIKU), "sys", "user 2", ReviewOut)
    caps = [c["argv"][c["argv"].index("--max-budget-usd") + 1] for c in runner.calls]
    assert caps == ["1.5000", "1.3500"]  # 2.0 - 0.5 held; then 2.0 - 0.25 - 0.4 spent


def test_parallel_gateway_calls_keep_the_run_inside_its_cost_cap(app, loaded, tmp_path):
    stub = StubClient(api_response())  # 0.014 a call
    bot = make_bot(loaded, max_tokens=1000)
    estimate = estimate_cost(app.prices_usd_per_mtok, OPUS, "sys", "user 00", schema_json(ReviewOut), 1000)
    cap = 6 * 0.014 + estimate  # six real calls fit
    gateway = api_gateway(with_limits(app, max_cost_usd_per_run=cap, max_bot_calls_per_run=500), tmp_path, stub, use_cache=False)

    def one(i: int) -> str:
        try:
            gateway.call(bot, "sys", f"user {i:02d}", ReviewOut)
            return "ok"
        except BudgetExceeded:
            return "refused"

    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(one, range(40)))
    assert 1 <= outcomes.count("ok") <= 7 and gateway.budget.spent <= cap  # the 7th fits only once six have settled
    assert len(stub.calls) == outcomes.count("ok") and gateway.budget.spent == pytest.approx(0.014 * len(stub.calls))
    assert gateway.budget.reserved == pytest.approx(0.0, abs=1e-9)


def test_circuit_opens_after_the_configured_failures_and_reports_an_alert(app, loaded, tmp_path):
    three = with_limits(app, circuit_breaker_failures=3)
    stub = StubClient(timeout_error())
    gateway = api_gateway(three, tmp_path, stub, use_cache=False)
    bot = make_bot(loaded)  # no fallback models: one request per call
    results = [gateway.call(bot, "sys", f"user {i}", ReviewOut) for i in range(3)]
    assert ALERT_CIRCUIT_OPEN == "backend_circuit_open"
    assert [r.alert_code for r in results] == [None, None, "backend_circuit_open"]
    assert gateway.breaker.is_open("api")
    skipped = gateway.call(bot, "sys", "user 4", ReviewOut)
    assert len(stub.calls) == 3  # the backend is no longer called
    assert skipped.ok is False and skipped.error_code == "circuit_open"
    assert skipped.alert_code == "backend_circuit_open" and "backend_circuit_open" in (skipped.error or "")
    assert skipped.cost_usd == 0 and skipped.models_tried == ()


@pytest.mark.parametrize("mode", ["refusal", "invalid_json", "schema_violation"])
def test_answer_problems_never_open_the_circuit(app, loaded, tmp_path, mode):
    three = with_limits(app, circuit_breaker_failures=3)
    gateway = BotGateway(three, tmp_path, backend="fake", backends={"fake": FakeBackend(mode)}, use_cache=False)
    for i in range(7):
        assert gateway.call(make_bot(loaded), "sys", f"user {i}", ReviewOut).ok is False
    assert not gateway.breaker.is_open("fake")


def test_a_max_tokens_cutoff_never_opens_the_circuit(app, loaded, tmp_path):
    three = with_limits(app, circuit_breaker_failures=3)
    gateway = api_gateway(three, tmp_path, StubClient(api_response(parsed=None, stop="max_tokens")), use_cache=False)
    for i in range(5):
        assert gateway.call(make_bot(loaded), "sys", f"user {i}", ReviewOut).error_code == "max_tokens"
    assert not gateway.breaker.is_open("api")


@pytest.mark.parametrize(
    "make_error",
    [
        lambda: timeout_error(),
        lambda: http_error(anthropic.OverloadedError, 529),
        lambda: http_error(anthropic.InternalServerError, 500),
        lambda: http_error(anthropic.RateLimitError, 429),
        lambda: anthropic.APIConnectionError(request=httpx2.Request("POST", "https://example.invalid")),
    ],
)
def test_backend_faults_open_the_circuit(app, loaded, tmp_path, make_error):
    three = with_limits(app, circuit_breaker_failures=3)
    gateway = api_gateway(three, tmp_path, StubClient(make_error()), use_cache=False)
    for i in range(3):
        gateway.call(make_bot(loaded), "sys", f"user {i}", ReviewOut)
    assert gateway.breaker.is_open("api")


def test_an_answer_in_between_resets_the_count_even_when_it_is_a_refusal(app, loaded, tmp_path):
    three = with_limits(app, circuit_breaker_failures=3)
    stub = StubClient(timeout_error(), timeout_error(), api_response(parsed=None, stop="refusal"), timeout_error(), timeout_error())
    gateway = api_gateway(three, tmp_path, stub, use_cache=False)
    for i in range(5):
        gateway.call(make_bot(loaded), "sys", f"user {i}", ReviewOut)
    assert not gateway.breaker.is_open("api")


def test_unparsable_claude_output_counts_toward_the_circuit(app, loaded, tmp_path):
    three = with_limits(app, circuit_breaker_failures=3)
    runner = StubRunner(("not json at all", "", 0))
    gateway = BotGateway(three, tmp_path, backend="claude-code", backends={"claude-code": cc_backend(three, runner)}, use_cache=False)
    results = [gateway.call(make_bot(loaded, model=HAIKU), "sys", f"user {i}", ReviewOut) for i in range(3)]
    assert [r.error_code for r in results] == ["cli_bad_output"] * 3
    assert gateway.breaker.is_open("claude-code") and results[2].alert_code == "backend_circuit_open"


def test_usage_limit_is_terminal_and_opens_the_circuit_at_once(app, loaded, tmp_path):
    runner = StubRunner(("", "Claude AI usage limit reached", 1))
    gateway = BotGateway(app, tmp_path, backend="claude-code", backends={"claude-code": cc_backend(app, runner)}, use_cache=False)
    bot = make_bot(loaded, model=HAIKU, fallback_models=[SONNET], escalate_model=OPUS)
    first = gateway.call(bot, "sys", "user", ReviewOut)
    assert first.error_code == "usage_limit" and first.terminal is True
    assert first.models_tried == (HAIKU,)  # no fallback model
    assert first.alert_code == "backend_circuit_open" and gateway.breaker.is_open("claude-code")
    later = [gateway.call(bot, "sys", f"user {i}", ReviewOut, attempt=i % 3) for i in range(6)]
    assert all(r.error_code == "circuit_open" and r.terminal for r in later)
    assert len(runner.calls) == 1  # one process in all, not three or twelve


def test_terminal_and_fault_code_tables():
    assert TERMINAL_CODES == frozenset({"replay_miss", "usage_limit", "circuit_open"})
    assert {"timeout", "overloaded", "server_error", "rate_limited", "connection", "cli_error", "usage_limit", "launch_failed", "cli_bad_output"} <= BACKEND_FAULT_CODES
    assert not BACKEND_FAULT_CODES & {"refusal", "max_tokens", "invalid_json", "schema_violation", "empty_output", "budget_cap", "replay_miss"}


def test_circuit_open_call_still_emits_events_and_uses_no_budget(app, loaded, tmp_path):
    one = with_limits(app, circuit_breaker_failures=1)
    gateway = api_gateway(one, tmp_path, StubClient(timeout_error()), use_cache=False)
    gateway.call(make_bot(loaded), "sys", "a", ReviewOut)
    ctx, events = collector()
    calls_before = gateway.budget.calls
    gateway.call(make_bot(loaded), "sys", "b", ReviewOut, run_ctx=ctx)
    assert gateway.budget.calls == calls_before
    assert [k for k, _ in events] == ["bot_call_started", "bot_call_finished"]
    assert events[-1][1]["alert_code"] == "backend_circuit_open"


def test_a_success_resets_the_failure_count(app, loaded, tmp_path):
    three = with_limits(app, circuit_breaker_failures=3)
    fail = http_error(anthropic.InternalServerError, 500)
    stub = StubClient(fail, fail, api_response(), fail, fail)
    gateway = api_gateway(three, tmp_path, stub, use_cache=False)
    outcomes = [gateway.call(make_bot(loaded), "sys", f"u{i}", ReviewOut).ok for i in range(5)]
    assert outcomes == [False, False, True, False, False]
    assert not gateway.breaker.is_open("api")


def test_the_breaker_is_per_backend(app, loaded, tmp_path):
    one = with_limits(app, circuit_breaker_failures=1)
    fake = FakeBackend()
    gateway = BotGateway(
        one, tmp_path, backend="api", backends={"api": ApiBackend(one, client=StubClient(timeout_error())), "fake": fake}
    )
    gateway.call(make_bot(loaded), "sys", "a", ReviewOut)
    assert gateway.breaker.is_open("api")
    assert gateway.call(make_bot(loaded, backend="fake"), "sys", "b", ReviewOut).ok


def test_replay_misses_and_cache_hits_never_trip_the_breaker(app, loaded, tmp_path):
    one = with_limits(app, circuit_breaker_failures=1)
    replayer = BotGateway(one, tmp_path, backend="replay")
    for i in range(3):
        assert replayer.call(make_bot(loaded), "sys", f"u{i}", ReviewOut).error_code == "replay_miss"
    assert not replayer.breaker.open_backends()


# ---------------------------------------------------------------------------------------------------------
# The backend's own error text: the one cleaning function, the cause the breaker keeps
# ---------------------------------------------------------------------------------------------------------

CLAUDE_STDERR = (
    "API Error: 400 Claude Code 2.1.206 does not support this model; version 2.1.280 or newer is required. "
    "Run 'claude update', or update the Claude desktop app, then try again."
)
CLAUDE_TOO_OLD = f"claude exited with code 1: {CLAUDE_STDERR}"  # what the claude-code backend makes of that stderr


def folder_named(text: str, *folders: Path) -> str | None:
    """The folder ``text`` names, whatever its separators and case; else None."""
    flat = text.replace("\\\\", "/").replace("\\", "/").lower()
    return next((str(f) for f in folders if f.as_posix().lower() in flat), None)


def test_backend_error_text_is_one_clean_line_with_no_key_and_no_local_folder(tmp_path):
    root, home = tmp_path / "workspace", Path.home()
    raw = (
        "first line\nsecond\tline \x1b[31mred\x1b[0m key sk-ant-api03-ABCDEFGHIJKLMNOP1234 "
        f"home {home / 'notes.txt'} workspace {root / 'state' / 'x.db'} " + "tail " * 200
    )
    assert len(raw) > 1000
    text = backend_error_text(raw, root)
    assert text.isprintable() and "\n" not in text and "\t" not in text and "\x1b" not in text
    assert "sk-ant-" not in text and "[redacted]" in text
    assert folder_named(text, root, home) is None and "~" in text
    assert len(text) <= 300 and text.endswith("...") and text.startswith("first line\\nsecond\\tline ")  # the start is kept
    assert backend_error_text(raw, root) == backend_error_text(raw, str(root))


def test_backend_error_text_still_works_when_no_home_folder_can_be_found(tmp_path, monkeypatch):
    def no_home(cls: Any) -> Path:
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(Path, "home", classmethod(no_home))
    text = backend_error_text(f"cannot open {tmp_path / 'x.db'}", tmp_path)
    assert text.startswith("cannot open .") and text.endswith("x.db") and folder_named(text, tmp_path) is None


def test_claude_version_never_raises_whatever_the_runner_does(tmp_path):
    def runner_raising(error: BaseException) -> Callable[..., RunnerOutput]:
        def run(argv: list[str], stdin: str, env: dict[str, str], timeout: float) -> RunnerOutput:
            raise error

        return run

    for error, said in ((ValueError("odd"), "ValueError"), (RuntimeError("secret sk-ant-api03-ABCDEFGHIJKL"), "RuntimeError"),
                        (subprocess.TimeoutExpired("claude", 10), "timed out after 10 s")):  # fmt: skip
        text = claude_version("claude", tmp_path, runner=runner_raising(error))
        assert text == f"version unknown ({said})"


def test_a_key_that_would_be_cut_in_half_by_the_clip_is_redacted_first():
    text = backend_error_text("x" * 290 + "sk-ant-api03-ABCDEFGHIJKLMNOP1234" + "y" * 700)
    assert "sk-ant" not in text and len(text) <= 300


def test_backend_error_text_leaves_a_short_plain_message_as_it_is():
    assert backend_error_text(CLAUDE_TOO_OLD) == CLAUDE_TOO_OLD
    assert len(CLAUDE_TOO_OLD) < 300


def test_the_breaker_keeps_the_cause_of_its_opening_per_backend():
    breaker = CircuitBreaker(threshold=2)
    assert breaker.cause("api") is None and breaker.causes() == {}
    breaker.record("api", False, cause="first")
    assert breaker.cause("api") is None  # not open yet: nothing to say about it
    assert breaker.record("api", False, cause="second") is True
    assert breaker.cause("api") == "second" and breaker.causes() == {"api": "second"}
    breaker.record("api", False, cause="third")  # already open: the cause stays the call that opened it
    assert breaker.cause("api") == "second"
    assert breaker.record("claude-code", False, trip=True, cause="limit") is True
    assert breaker.causes() == {"api": "second", "claude-code": "limit"} and list(breaker.causes()) == ["api", "claude-code"]
    assert breaker.record("fake", False, trip=True) is True  # opened with no cause given: none is known
    assert breaker.cause("fake") is None and "fake" not in breaker.causes()
    breaker.record("other", True, cause="an answer has no cause")
    assert breaker.cause("other") is None


def test_a_call_that_sees_the_circuit_open_always_sees_its_cause():
    # The cause is stored under the breaker's lock in the step that opens it (a run makes calls in parallel).
    deadline = time.monotonic() + 30
    missed: list[str | None] = []

    def watch(breaker: CircuitBreaker) -> None:
        while not breaker.is_open("api"):
            if time.monotonic() > deadline:
                missed.append("never opened")
                return
        cause = breaker.cause("api")
        if cause != "boom":
            missed.append(cause)

    for _ in range(100):
        breaker = CircuitBreaker(threshold=1)
        watchers = [threading.Thread(target=watch, args=(breaker,)) for _ in range(3)]
        for thread in watchers:
            thread.start()
        breaker.record("api", False, cause="boom")
        for thread in watchers:
            thread.join(35)
    assert missed == []


def test_the_circuit_open_call_names_the_cause_of_the_opening(app, loaded, tmp_path):
    two = with_limits(app, circuit_breaker_failures=2)
    runner = StubRunner(("", CLAUDE_STDERR, 1))
    gateway = BotGateway(two, tmp_path, backend="claude-code", backends={"claude-code": cc_backend(two, runner)}, use_cache=False)
    bot = make_bot(loaded, model=HAIKU)
    first, opener = [gateway.call(bot, "sys", f"user {i}", ReviewOut) for i in range(2)]
    assert first.error == opener.error == CLAUDE_TOO_OLD and opener.alert_code == ALERT_CIRCUIT_OPEN
    assert gateway.breaker.cause("claude-code") == CLAUDE_TOO_OLD
    skipped = gateway.call(bot, "sys", "user 3", ReviewOut)
    assert len(runner.calls) == 2 and skipped.error_code == "circuit_open"
    assert skipped.error == (
        f"{ALERT_CIRCUIT_OPEN}: claude-code failed 2 times in a row, so its calls are skipped for the rest of this run; "
        f"the last error was: {CLAUDE_TOO_OLD}"
    )
    assert skipped.as_llm_call()["error"] == skipped.error  # the llm_calls row carries the same cause


def test_a_circuit_open_call_with_no_known_cause_reads_as_before(app, loaded, tmp_path):
    gateway = BotGateway(app, tmp_path, backend="fake", backends={"fake": FakeBackend()}, use_cache=False)
    gateway.breaker.record("fake", False, trip=True)  # opened with no cause given
    skipped = gateway.call(make_bot(loaded), "sys", "user", ReviewOut)
    assert skipped.error == (
        f"{ALERT_CIRCUIT_OPEN}: fake failed {app.limits.circuit_breaker_failures} times in a row, "
        "so its calls are skipped for the rest of this run"
    )


def test_a_usage_limit_trip_keeps_the_usage_limit_calls_text_as_its_cause(app, loaded, tmp_path):
    runner = StubRunner(("", "Claude AI usage limit reached", 1))
    gateway = BotGateway(app, tmp_path, backend="claude-code", backends={"claude-code": cc_backend(app, runner)}, use_cache=False)
    bot = make_bot(loaded, model=HAIKU)
    first = gateway.call(bot, "sys", "user", ReviewOut)
    cause = "claude exited with code 1: Claude AI usage limit reached"
    assert first.error_code == "usage_limit" and first.alert_code == ALERT_CIRCUIT_OPEN
    assert gateway.breaker.cause("claude-code") == cause
    skipped = gateway.call(bot, "sys", "again", ReviewOut)
    assert skipped.error_code == "circuit_open" and skipped.error.endswith(f"; the last error was: {cause}")


def test_the_cause_is_cleaned_like_every_other_place_the_text_reaches_people(app, loaded, tmp_path):
    home = Path.home()
    stderr = f"bad\nthing at {home / 'notes.txt'} and {tmp_path / 'state' / 'x.db'}\x1b[31m " + "z" * 600
    gateway = BotGateway(
        with_limits(app, circuit_breaker_failures=1), tmp_path, backend="claude-code",
        backends={"claude-code": cc_backend(app, StubRunner(("", stderr, 1)))}, use_cache=False,
    )  # fmt: skip
    result = gateway.call(make_bot(loaded, model=HAIKU), "sys", "user", ReviewOut)
    cause = gateway.breaker.cause("claude-code")
    assert cause == backend_error_text(result.error, tmp_path)
    assert cause.isprintable() and len(cause) <= 300 and folder_named(cause, home, tmp_path) is None
    assert "~" in cause and "notes.txt" in cause and "\x1b" not in cause  # the folders were scrubbed, not the file names


MADE_UP_HOME = Path("/zq/dana")  # short and made up: the scrub reads Path.home(), which the tests below point here


def made_up_home(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: MADE_UP_HOME))


def test_the_error_streamed_to_the_activity_is_cleaned_like_the_breaker_cause(app, loaded, tmp_path, monkeypatch):
    made_up_home(monkeypatch)
    stderr = f"bad\nthing at /zq/dana/notes.txt and {tmp_path.as_posix()}/state/x.db\x1b[31m " + "z" * 600
    runner = StubRunner(("", stderr, 1))
    gateway = BotGateway(app, tmp_path, backend="claude-code", backends={"claude-code": cc_backend(app, runner)}, use_cache=False)
    ctx, events = collector()
    result = gateway.call(make_bot(loaded, model=HAIKU), "sys", "user", ReviewOut, run_ctx=ctx)
    assert result.ok is False and "/zq/dana/notes.txt" in result.error  # the result itself keeps the raw text
    assert tmp_path.as_posix() in result.error and "\x1b" in result.error
    (finished,) = [payload for kind, payload in events if kind == "bot_call_finished"]
    streamed = finished["error"]
    assert streamed == backend_error_text(result.error, tmp_path)  # the one cleaning function, as the breaker's cause
    assert "/zq/dana" not in streamed and folder_named(streamed, tmp_path, MADE_UP_HOME) is None
    assert "~/notes.txt" in streamed and "./state/x.db" in streamed  # the folders went, the file names stayed
    assert "\n" not in streamed and "\x1b" not in streamed and len(streamed) <= 300


def test_the_error_in_the_llm_calls_row_is_cleaned_too(tmp_path, monkeypatch):
    made_up_home(monkeypatch)
    result = failed("claude-code", "cli_error", f"cannot read /zq/dana/notes.txt or {tmp_path.as_posix()}/state/x.db\x1b[31m")
    row = result.as_llm_call(tmp_path)
    assert row["error"] == "cannot read ~/notes.txt or ./state/x.db\\x1b[31m"  # escaped once
    assert LlmCallRow(run_id="r1", **row).error == row["error"]
    assert "/zq/dana" in result.error  # the result is not changed
    assert result.as_llm_call()["error"] == "cannot read ~/notes.txt or " + tmp_path.as_posix() + "/state/x.db\\x1b[31m"


def test_an_error_that_is_already_plain_or_missing_is_stored_as_it_is(tmp_path):
    assert failed("fake", "refusal", "refusal").as_llm_call(tmp_path)["error"] == "refusal"
    assert failed("fake", "max_tokens", "max_tokens: the answer was cut off").as_llm_call()["error"] == "max_tokens: the answer was cut off"
    ok = dataclasses.replace(failed("fake", "refusal", "refusal"), ok=True, error=None, error_code=None)
    assert ok.as_llm_call(tmp_path)["error"] is None


def test_a_circuit_open_call_keeps_its_already_cleaned_cause_and_is_not_escaped_twice(app, loaded, tmp_path, monkeypatch):
    made_up_home(monkeypatch)
    stderr = "bad thing at /zq/dana/notes.txt\x1b[31m"
    gateway = BotGateway(
        with_limits(app, circuit_breaker_failures=1), tmp_path, backend="claude-code",
        backends={"claude-code": cc_backend(app, StubRunner(("", stderr, 1)))}, use_cache=False,
    )  # fmt: skip
    ctx, events = collector()
    gateway.call(make_bot(loaded, model=HAIKU), "sys", "user", ReviewOut, run_ctx=ctx)
    skipped = gateway.call(make_bot(loaded, model=HAIKU), "sys", "again", ReviewOut, run_ctx=ctx)
    cause = gateway.breaker.cause("claude-code")
    assert skipped.error_code == "circuit_open" and cause is not None and "~/notes.txt" in cause and "\\x1b[31m" in cause
    assert skipped.error.endswith(f"; the last error was: {cause}")
    assert skipped.as_llm_call(tmp_path)["error"] == skipped.error  # the cause was cleaned when the circuit opened
    streamed = [payload["error"] for kind, payload in events if kind == "bot_call_finished"]
    assert streamed[-1] == skipped.error and "\\\\x1b" not in streamed[-1]


def test_answer_problems_and_refusals_leave_no_cause(app, loaded, tmp_path):
    gateway = BotGateway(with_limits(app, circuit_breaker_failures=1), tmp_path, backend="fake",
                         backends={"fake": FakeBackend("refusal")}, use_cache=False)  # fmt: skip
    for i in range(3):
        gateway.call(make_bot(loaded), "sys", f"user {i}", ReviewOut)
    assert gateway.breaker.causes() == {} and not gateway.breaker.open_backends()


def test_call_cap_hit_mid_run_raises_budget_exceeded_after_started_and_finished(app, loaded, tmp_path):
    two = with_limits(app, max_bot_calls_per_run=2)
    stub = StubClient(api_response())
    gateway = api_gateway(two, tmp_path, stub, use_cache=False)
    ctx, events = collector()
    bot = make_bot(loaded)
    assert gateway.call(bot, "sys", "u1", ReviewOut, run_ctx=ctx).ok
    assert gateway.call(bot, "sys", "u2", ReviewOut, run_ctx=ctx).ok
    events.clear()
    with pytest.raises(BudgetExceeded) as err:
        gateway.call(bot, "sys", "u3", ReviewOut, run_ctx=ctx)
    assert err.value.kind == "calls" and len(stub.calls) == 2
    assert [kind for kind, _ in events] == ["bot_call_started", "bot_call_finished"]  # every start has a finish
    finished = events[1][1]
    assert finished["ok"] is False and finished["error_code"] == "budget_exceeded"
    assert finished["alert_code"] == "budget_exceeded" and finished["call_id"] == events[0][1]["call_id"]


def test_a_call_that_would_pass_the_cost_cap_is_refused_before_it_runs(app, loaded, tmp_path):
    bot = make_bot(loaded, max_tokens=1000)
    estimate = estimate_cost(app.prices_usd_per_mtok, OPUS, "sys", "u1", schema_json(ReviewOut), 1000)
    cap = 0.021 + estimate  # two real calls of 0.014 fit (0.014 + estimate, then 0.028 would not), a third does not
    capped = with_limits(app, max_cost_usd_per_run=cap)
    stub = StubClient(api_response())  # 0.014 a call
    gateway = api_gateway(capped, tmp_path, stub, use_cache=False)
    ctx, events = collector()
    gateway.call(bot, "sys", "u1", ReviewOut)
    gateway.call(bot, "sys", "u2", ReviewOut)
    events.clear()
    with pytest.raises(BudgetExceeded) as err:
        gateway.call(bot, "sys", "u3", ReviewOut, run_ctx=ctx)
    assert err.value.kind == "run" and len(stub.calls) == 2
    assert gateway.budget.spent == pytest.approx(0.028) and gateway.budget.spent <= cap  # the cap was never passed
    assert f"${estimate:.4f}" in str(err.value)
    assert [kind for kind, _ in events] == ["bot_call_started", "bot_call_finished"]
    assert events[1][1]["error_code"] == "budget_exceeded"


def test_the_day_cap_uses_the_days_earlier_spend(app, loaded, tmp_path):
    capped = with_limits(app, max_cost_usd_per_day=1.0)
    stub = StubClient(api_response())
    gateway = api_gateway(capped, tmp_path, stub, use_cache=False, day_spent=0.99)
    with pytest.raises(BudgetExceeded) as err:
        gateway.call(make_bot(loaded), "sys", "user", ReviewOut)
    assert err.value.kind == "day" and stub.calls == []
    unlimited = with_limits(app, max_cost_usd_per_day=None)
    assert api_gateway(unlimited, tmp_path, StubClient(api_response()), use_cache=False, day_spent=99.0).call(
        make_bot(loaded), "sys", "user", ReviewOut
    ).ok


def test_a_call_that_reached_the_backend_is_charged_to_the_budget(app, loaded, tmp_path):
    stub = StubClient(timeout_error())
    gateway = api_gateway(app, tmp_path, stub, use_cache=False)
    result = gateway.call(make_bot(loaded), "sys", "user", ReviewOut)
    assert result.cost_usd > 0 and gateway.budget.spent == pytest.approx(result.cost_usd)
    free = api_gateway(app, tmp_path, StubClient(http_error(anthropic.RateLimitError, 429)), use_cache=False)
    free.call(make_bot(loaded), "sys", "user", ReviewOut)
    assert free.budget.spent == 0 and free.budget.calls == 1


def test_cache_hits_still_work_after_the_budget_is_spent(app, loaded, tmp_path):
    one = with_limits(app, max_bot_calls_per_run=1)
    gateway = api_gateway(one, tmp_path, StubClient(api_response()))
    bot = make_bot(loaded)
    gateway.call(bot, "sys", "user", ReviewOut)
    assert gateway.call(bot, "sys", "user", ReviewOut).cached is True  # free, so allowed
    with pytest.raises(BudgetExceeded):
        gateway.call(bot, "sys", "another", ReviewOut)


def test_a_fallback_request_counts_against_the_call_cap(app, loaded, tmp_path):
    two = with_limits(app, max_bot_calls_per_run=1)
    stub = StubClient(http_error(anthropic.OverloadedError, 529), api_response(model=SONNET))
    gateway = api_gateway(two, tmp_path, stub, use_cache=False)
    ctx, events = collector()
    with pytest.raises(BudgetExceeded):
        gateway.call(make_bot(loaded, fallback_models=[SONNET]), "sys", "user", ReviewOut, run_ctx=ctx)
    assert len(stub.calls) == 1
    assert [k for k, _ in events] == ["bot_call_started", "bot_call_finished"]  # the pair is closed
    assert events[-1][1]["ok"] is False and events[-1][1]["error_code"] == "budget_exceeded"


def test_parallel_calls_cannot_overshoot_the_call_cap(app, loaded, tmp_path):
    five = with_limits(app, max_bot_calls_per_run=5)
    stub = StubClient(api_response())
    gateway = api_gateway(five, tmp_path, stub, use_cache=False)
    bot = make_bot(loaded)

    def one(i: int) -> str:
        try:
            gateway.call(bot, "sys", f"user {i}", ReviewOut)
            return "ok"
        except BudgetExceeded:
            return "capped"

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(one, range(20)))
    assert outcomes.count("ok") == 5 and outcomes.count("capped") == 15
    assert len(stub.calls) == 5


def test_gateway_with_the_fake_backend_runs_the_failure_modes(app, loaded, tmp_path):
    for mode, code in [("invalid_json", "invalid_json"), ("refusal", "refusal"), ("schema_violation", "schema_violation")]:
        gateway = BotGateway(with_limits(app, circuit_breaker_failures=9), tmp_path, backend="fake", backends={"fake": FakeBackend(mode)})
        result = gateway.call(make_bot(loaded), "sys", "user", ReviewOut)
        assert result.ok is False and result.error_code == code


def test_gateway_builds_the_real_backends_lazily(app, tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    gateway = BotGateway(app, tmp_path, backend="api")  # nothing is built yet, so no key is needed
    with pytest.raises(BackendUnavailable):
        gateway.backend("api")


def test_default_backend_comes_from_the_config(app, tmp_path):
    assert BotGateway(app, tmp_path).default_backend == app.backend
    assert BotGateway(app, tmp_path, backend="fake").default_backend == "fake"


# ---------------------------------------------------------------------------------------------------------
# Live smoke (skipped unless -m live)
# ---------------------------------------------------------------------------------------------------------


@pytest.mark.live
def test_live_api_round_trip(app, loaded, tmp_path):
    if not os.environ.get("ANTHROPIC_API_KEY"):
        pytest.skip("ANTHROPIC_API_KEY is not set")
    capped = with_limits(app, max_cost_usd_per_run=0.25, max_bot_calls_per_run=2)
    gateway = BotGateway(capped, tmp_path, backend="api", use_cache=False)
    bot = make_bot(loaded, model=HAIKU, effort=None, server_fallback=False)
    result = gateway.call(bot, "Review the draft. Answer pass unless it is rude.", "Draft: Hello, is it available?", ReviewOut)
    assert result.ok and result.parsed.verdict in {"pass", "flag", "block"}


@pytest.mark.live
def test_live_claude_code_round_trip(app, loaded, tmp_path):
    capped = with_limits(app, max_cost_usd_per_run=0.25, max_bot_calls_per_run=2)
    gateway = BotGateway(capped, tmp_path, backend="claude-code", use_cache=False)
    bot = make_bot(loaded, model=HAIKU, effort=None, server_fallback=False)
    result = gateway.call(bot, "Review the draft. Answer pass unless it is rude.", "Draft: Hello, is it available?", ReviewOut)
    assert result.ok and result.cost_is_estimate is True


def test_the_fake_note_counts_in_the_packs_words_with_no_bracketed_s() -> None:
    """"2 cars", "1 property": the singular for one, the plural for the rest (the old text said "car(s)")."""
    from drivecars.llm.fake import _WORDS, _write

    def note(units: str, unit: str, count: int) -> str:
        token = _WORDS.set({"unit": unit, "units": units, "item": "listing", "topics": "condition", "sold_intent": "sold"})
        try:
            doc = {"shortlist": [{"unit_id": f"U{i}"} for i in range(count)]}
            return str(_write(doc)["note_summary"])
        finally:
            _WORDS.reset(token)

    assert note("cars", "car", 2) == "Fake note: 2 cars on the shortlist."
    assert note("cars", "car", 1) == "Fake note: 1 car on the shortlist."
    assert note("properties", "property", 3) == "Fake note: 3 properties on the shortlist."


def test_the_fake_enquiry_opens_with_the_packs_business_and_ends_with_the_targets_sign_off() -> None:
    """The fake writer follows the tone rules for any pack: its opening names the business, its last words are the
    sign-off the writer is given for the target (the deal's salesman, or the admin), so every draft check passes."""
    from drivecars.llm.fake import _WORDS, _write

    def enquiry(business: str, signer: str = "") -> str:
        token = _WORDS.set(
            {"unit": "car", "units": "cars", "item": "listing", "topics": "condition", "sold_intent": "sold", "business": business}
        )
        try:
            target = {"unit_id": "U1", "item_id": "L1", "title": "2021 Kia Sportage", "asks": ["What price are you asking?"], "signer": signer}
            return str(_write({"enquiry_targets": [target]})["enquiries"][0]["text"])
        finally:
            _WORDS.reset(token)

    assert enquiry("Drive Cars", "Jack, Drive Cars") == (
        "Hi, this is Drive Cars, asking on behalf of a client. Is the 2021 Kia Sportage (listing L1) still available? "
        "What price are you asking? Could you tell me about its condition? Thanks, Jack, Drive Cars"
    )
    assert enquiry("Quokka Keys", "The Quokka Keys team").startswith("Hi, this is Quokka Keys, ")
    assert enquiry("Quokka Keys", "The Quokka Keys team").endswith("? Thanks, The Quokka Keys team")
    assert enquiry("Drive Cars").endswith("about its condition? Thanks.")  # no sign-off was given for the target
    # a fake with no pack keeps its plain wording
    assert enquiry("") == (
        "Hi, is the 2021 Kia Sportage (listing L1) still available? What price are you asking? "
        "Could you tell me about its condition? Thanks."
    )


def test_the_gateway_gives_its_fake_backend_the_packs_business(app, tmp_path) -> None:
    assert BotGateway(app, tmp_path, backend="fake", business="Quokka Keys").backend("fake").words["business"] == "Quokka Keys"
    assert BotGateway(app, tmp_path, backend="fake").backend("fake").words["business"] == ""
    assert FakeBackend(business="Drive Cars").words["business"] == "Drive Cars" and FakeBackend().words["business"] == ""
