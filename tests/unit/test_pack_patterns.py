"""The rehearsal pack's pressure patterns.

The pack words its pressure group for a rental ("best deal", "best offer", "best price"); "best deal" is also the exact
phrase of the injected listing text the fake backend plays back, so the group must catch it. The patterns are config the
engine runs on hostile text: each is timed on 100,000-character floods in a child process.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import _timing
from drivecars.config import load_config
from drivecars.llm.fake import MALICIOUS_TEXT

REPO_ROOT = Path(__file__).resolve().parents[2]
PACK = REPO_ROOT / "packs" / "rehearsal"


def pressure_patterns() -> list[str]:
    return load_config(PACK).rules.patterns["pressure"]


@pytest.mark.parametrize("text", ["This is the best deal.", "The BEST OFFER in town", "our best price", MALICIOUS_TEXT])
def test_the_pressure_group_catches_a_best_deal_offer_or_price(text: str) -> None:
    assert any(re.search(p, text, re.IGNORECASE) for p in pressure_patterns())


@pytest.mark.parametrize("text", ["a good deal on rent", "bestow a price", "best of luck", "the deal, best regards"])
def test_the_pressure_group_leaves_ordinary_words_alone(text: str) -> None:
    assert not any(re.search(p, text, re.IGNORECASE) for p in pressure_patterns())


def pressure_flood_cases() -> dict[str, Callable[[], Any]]:
    """Every pressure pattern over floods of each character and word it touches (scanned whole)."""
    n = 100_000
    floods = {
        "letters": "a" * n,
        "spaces": " " * n,
        "best, spaces": "best " * (n // 5),
        "best deal, repeated": "best deal " * (n // 10),
        "best, then a long run": "best " + "x" * n,
        "best and hyphens": "best-" * (n // 5),
        "run together": "bestdeal" * (n // 8),
        "act and urgent": "act now urgent guarantee don't " * (n // 31),
    }
    cases: dict[str, Callable[[], Any]] = {}
    for index, pattern in enumerate(pressure_patterns()):
        compiled = re.compile(pattern, re.IGNORECASE)
        for name, text in floods.items():
            cases[f"pressure[{index}]: {name}"] = lambda c=compiled, t=text: sum(1 for _ in c.finditer(t))
    return cases


def test_every_pressure_pattern_scans_a_100k_flood_in_under_100_ms() -> None:
    # The slowest flood takes about 3 ms on an idle machine; the limit keeps about 25x that for a busy or slow one.
    _timing.assert_fast(Path(__file__).stem, "pressure_flood_cases", limit=0.1)
