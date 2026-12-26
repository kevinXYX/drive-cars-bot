"""What each known model supports: a table with no imports from the rest of the package.

It sits at the top level (not in ``drivecars.llm``) so that config validation can read it without loading the SDK.
``drivecars.llm.capabilities`` re-exports it and builds the effort policy on top.

The table comes from the claude-api skill's docs (the ``shared`` folder; line numbers are those of the skill version
the review used):

* Opus 5.5:   default effort medium (models.md:83). It has "the same ... feature set as Claude Opus 5", and Opus 5
  has the "Full effort ladder through max" (models.md:84), so the top effort is ``max``.
* Sonnet 5.5: default effort high (models.md:89). models.md lists low/medium/high/xhigh/max for Sonnet 5 and says
  Sonnet 5.5 has "recalibrated" levels, so the top effort is ``max``.
* Haiku 5.5:  default effort medium, efforts low through max (models.md:91).

Server-side fallback (``fallbacks: "default"`` under the beta ``server-side-fallback-2026-07-01``):

* Opus 5.5 supports it. model-migration.md:1014 ("recommended for every caller", Opus 5) and :2049 (Opus 5.5).
* Sonnet 5.5 supports it. model-migration.md:2213.
* Haiku 5.5 does not: "a `fallbacks` list returns 400 (no server-side fallback)" (models.md:91, error-codes.md:126).

A model that is not in the table is an unknown model: its top effort is ``high``, its default effort is not known,
and server-side fallback is not sent to it.
"""

from __future__ import annotations

from dataclasses import dataclass

EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
UNKNOWN_TOP_EFFORT = "high"


@dataclass(frozen=True)
class ModelCapability:
    default_effort: str  # the effort the model runs at when none is sent
    top_effort: str  # the highest effort level it accepts
    server_fallback: bool  # whether the server-side refusal fallback beta may be sent


CAPABILITIES: dict[str, ModelCapability] = {
    "claude-opus-5-5": ModelCapability("medium", "max", True),
    "claude-sonnet-5-5": ModelCapability("high", "max", True),
    "claude-haiku-5-5": ModelCapability("medium", "max", False),
}


def capability_for(model: str) -> ModelCapability | None:
    """The entry for a model: the exact id, or the longest known id it starts with (a dated id). None if unknown."""
    if model in CAPABILITIES:
        return CAPABILITIES[model]
    best = max((name for name in CAPABILITIES if model.startswith(name)), key=len, default=None)
    return CAPABILITIES[best] if best is not None else None


def supports_server_fallback(model: str) -> bool:
    """True only for a model the table lists as supporting server-side fallback."""
    capability = capability_for(model)
    return capability is not None and capability.server_fallback
