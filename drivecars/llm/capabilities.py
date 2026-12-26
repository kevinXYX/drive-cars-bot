"""The effort policy built on the capability table.

The table itself (which models exist, their default and top effort, whether they support server-side fallback, and the
doc lines it comes from) is ``drivecars.capability_table``; it is re-exported here.

Effort used = the effort sent, or the model's default when none was sent. A retry goes one level above the effort the
failed attempt used, or to ``effort_on_retry`` if that is higher, and never above the model's top level.
"""

from __future__ import annotations

from dataclasses import dataclass

from drivecars.capability_table import (
    CAPABILITIES,
    EFFORT_LEVELS,
    UNKNOWN_TOP_EFFORT,
    ModelCapability,
    capability_for,
    supports_server_fallback,
)
from drivecars.config import NEXT_EFFORT, BotMeta

__all__ = [
    "CAPABILITIES",
    "EFFORT_LEVELS",
    "UNKNOWN_TOP_EFFORT",
    "AttemptPlan",
    "ModelCapability",
    "capability_for",
    "model_for_attempt",
    "plan_attempt",
    "supports_server_fallback",
]


def _higher(a: str, b: str) -> str:
    return a if EFFORT_LEVELS.index(a) >= EFFORT_LEVELS.index(b) else b


def _capped(effort: str, top: str) -> str:
    return top if EFFORT_LEVELS.index(effort) > EFFORT_LEVELS.index(top) else effort


@dataclass(frozen=True)
class AttemptPlan:
    """The model and effort for one attempt, and warnings about the choice (an unknown model, for example)."""

    model: str
    effort: str | None
    warnings: tuple[str, ...] = ()


def model_for_attempt(meta: BotMeta, attempt: int) -> str:
    """The bot's own model until the second failure, then ``escalate_model`` if there is one."""
    if attempt >= 2 and meta.escalate_model:
        return meta.escalate_model
    return meta.model


def _first_effort(meta: BotMeta, n_items: int | None) -> str | None:
    if (
        meta.effort_when_large is not None
        and meta.large_input_items is not None
        and n_items is not None
        and n_items >= meta.large_input_items
    ):
        return meta.effort_when_large
    return meta.effort


def plan_attempt(meta: BotMeta, attempt: int = 0, n_items: int | None = None) -> AttemptPlan:
    """The model and effort for attempt 0 (first try), 1 (first retry), 2 and up (after the second failure).

    Each attempt is planned from the one before it, so pass the same ``n_items`` on a retry as on the first try.
    """
    used: str | None = None  # the effort the previous attempt ran at (sent, or the model's default); None = unknown
    plan = AttemptPlan(meta.model, None)
    for k in range(max(attempt, 0) + 1):
        model = model_for_attempt(meta, k)
        cap = capability_for(model)
        warnings: tuple[str, ...] = ()
        if k == 0:
            sent = _first_effort(meta, n_items)
        else:
            top = cap.top_effort if cap else UNKNOWN_TOP_EFFORT
            wanted = meta.effort_on_retry
            if used is None:
                # Nothing was sent and the model's default is unknown, so "one level above" cannot be worked out.
                sent = _capped(wanted, top) if wanted is not None else None
                if sent is None:
                    warnings = (
                        f"{model} is not in the capability table, so its default effort is unknown: "
                        "the retry sends no effort either",
                    )
            else:
                above = _capped(NEXT_EFFORT[used], top)
                sent = above if wanted is None else _higher(_capped(wanted, top), above)
        used = sent if sent is not None else (cap.default_effort if cap else None)
        plan = AttemptPlan(model, sent, warnings)
    return plan
