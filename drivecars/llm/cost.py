"""What a call costs. Prices come from ``prices_usd_per_mtok`` in config/drivecars.yaml, never from code.

cost = (input * in + output * out + cache_write * cache_write_price + cache_read * cache_read_price) / 1e6

``input_tokens`` already excludes cached tokens, so the four parts never overlap.

A model with no price is never priced at zero. ``cost`` raises ``UnknownModelPrice`` (config validation already
refuses a bot whose model has no row). ``usage_cost`` and ``estimate_cost``, which run on a live call where a raise
would lose the result, price an unknown model at the dearest configured price and say it is only an estimate.

A call that reached a backend is never charged zero: it costs its real usage, or a conservative estimate
(``estimate_cost``: a third of the prompt's characters as input tokens, and the whole ``max_tokens`` as output).
"""

from __future__ import annotations

import math
from collections.abc import Mapping

from drivecars.config import Price
from drivecars.llm.base import Request, Usage, schema_json

TOKENS_PER_MTOK = 1_000_000
CHARS_PER_TOKEN = 3  # a deliberately low figure (English averages about 4), so the estimate errs high


class UnknownModelPrice(KeyError):
    """A model has no row in ``prices_usd_per_mtok``."""

    def __str__(self) -> str:
        return f"no price for model {self.args[0]!r}: add a row under prices_usd_per_mtok in config/drivecars.yaml"


def exact_price(prices: Mapping[str, Price], model: str) -> Price | None:
    """The price of a model: its own row, or the longest configured id it starts with (a dated id). Else None."""
    if model in prices:
        return prices[model]
    best = max((name for name in prices if model.startswith(name)), key=len, default=None)
    return prices[best] if best is not None else None


def price_for(prices: Mapping[str, Price], model: str) -> tuple[Price, bool]:
    """The price of a model and whether it is exact. An unknown model gets the dearest price and ``exact`` False.

    Raises UnknownModelPrice when no prices are configured at all.
    """
    found = exact_price(prices, model)
    if found is not None:
        return found, True
    if not prices:
        raise UnknownModelPrice(model)
    dearest = max(prices.values(), key=lambda p: (p.input + p.output, p.cache_write, p.cache_read))
    return dearest, False


def _amount(
    price: Price, input_tokens: int, output_tokens: int, cache_write_tokens: int, cache_read_tokens: int
) -> float:
    micro = (
        input_tokens * price.input
        + output_tokens * price.output
        + cache_write_tokens * price.cache_write
        + cache_read_tokens * price.cache_read
    )
    return micro / TOKENS_PER_MTOK


def cost(
    prices: Mapping[str, Price],
    model: str,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_write_tokens: int = 0,
    cache_read_tokens: int = 0,
) -> float:
    """The US-dollar cost of the given token counts on ``model``. Raises UnknownModelPrice for a model with no price."""
    price = exact_price(prices, model)
    if price is None:
        raise UnknownModelPrice(model)
    return _amount(price, input_tokens, output_tokens, cache_write_tokens, cache_read_tokens)


def usage_cost(prices: Mapping[str, Price], model: str, usage: Usage) -> tuple[float, bool]:
    """The cost of a ``Usage`` and whether the price was a stand-in (so the cost is only an estimate)."""
    price, exact = price_for(prices, model)
    amount = _amount(price, usage.input_tokens, usage.output_tokens, usage.cache_write_tokens, usage.cache_read_tokens)
    return amount, not exact


def priced_usage(prices: Mapping[str, Price], model: str, usage: Usage, requested: str) -> tuple[float, bool]:
    """The cost of one hop of a call, and whether it is only an estimate.

    A server-side fallback can answer with a model the pack has no price for. That hop is charged at the price of
    the model the call asked for (``requested``) and flagged as an estimate: never zero, never a crash.
    """
    price = exact_price(prices, model)
    guessed = price is None
    if price is None:
        price, _ = price_for(prices, requested)  # the requested model's own row (or the dearest, if even that is missing)
    amount = _amount(price, usage.input_tokens, usage.output_tokens, usage.cache_write_tokens, usage.cache_read_tokens)
    return amount, guessed


def estimate_cost(
    prices: Mapping[str, Price], model: str, system: str, user: str, schema_text: str, max_tokens: int
) -> float:
    """The most a call is likely to cost: its prompt at a third of a token per character, and ``max_tokens`` out."""
    price, _ = price_for(prices, model)
    input_tokens = math.ceil((len(system) + len(user) + len(schema_text)) / CHARS_PER_TOKEN)
    return _amount(price, input_tokens, max_tokens, 0, 0)


def estimate_request_cost(prices: Mapping[str, Price], req: Request) -> float:
    """``estimate_cost`` for a backend request."""
    return estimate_cost(prices, req.model, req.system, req.user, schema_json(req.schema), req.max_tokens)
