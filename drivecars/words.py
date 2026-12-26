"""The words the core prints for the business's things, read from the pack (config/pack.yaml, ``vocabulary``).

The core never says "car", "seller" or "deal": it says the pack's word for a unit (an item's merge group, such as a
car or a property), a counterparty (who the pack's items come from), a request, and for an item that is no longer
available (sold, leased). A ``Words`` carries those few words to the places that print them. The defaults are neutral
and appear only where no pack is loaded (a unit test that builds a part of the engine on its own).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from drivecars.config import Pack

# A hand-off's summary is code text, so its "Written by" label says who wrote the summary (the pack's
# templates.handoff_summary, or the code line that stands in when that text fails the draft checks) and who read the
# reply for its intents (the triage bot, or, when no bot answered, the code's own patterns, or the patterns and the bot
# when a refused answer still added an intent). The hand-off keeps both in its provenance (``text_by``,
# ``intents_by``); every place that shows the label reads them through ``hand_off_by``. A hand-off saved before the two
# were kept has neither, and its label says so.
WRITER_TEMPLATE, WRITER_CODE = "template", "code"
READER_PATTERNS = "code patterns"
READER_PATTERNS_AND = f"{READER_PATTERNS} and "  # then the bot's name: a refused answer's stop or hand-off intent was added
WRITER_UNRECORDED = "not recorded"

# A line template of the pack's display section (note_line, note_listed, note_flagged, counterparty_line): parts
# separated by ", ", each holding {field} or {field|text to show when the field is empty}.
_LINE_PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)(?:\|([^{}|]*))?\}")


def line_names(template: str) -> list[str]:
    """The names a line template uses, in order (a repeat is listed once)."""
    return list(dict.fromkeys(m.group(1) for m in _LINE_PLACEHOLDER.finditer(template)))


def line_problem(template: str, allowed: Collection[str]) -> str | None:
    """Why a line template cannot be used, or None: a brace that is not a {name} or {name|text}, or a name outside
    ``allowed``."""
    if "{" in _LINE_PLACEHOLDER.sub("", template) or "}" in _LINE_PLACEHOLDER.sub("", template):
        return "a brace is not part of a {name} or {name|text shown when empty}"
    unknown = [name for name in line_names(template) if name not in allowed]
    if unknown:
        return f"unknown placeholder '{{{unknown[0]}}}'; use {', '.join(sorted(allowed))}"
    return None


def _parts(template: str) -> list[str]:
    """A line template cut at each ", " that is not inside a {placeholder} (a fallback may hold a comma)."""
    parts: list[str] = []
    depth = start = 0
    for index, char in enumerate(template):
        if char == "{":
            depth += 1
        elif char == "}":
            depth = max(0, depth - 1)
        elif char == "," and depth == 0 and template.startswith(", ", index):
            parts.append(template[start:index])
            start = index + 2
    parts.append(template[start:])
    return parts


def render_line(template: str, value_of: Callable[[str], str] | Mapping[str, str]) -> str:
    """A line template filled in. Each ", "-separated part is dropped when every placeholder in it came out empty
    (and has no text of its own to show); spaces inside a part are collapsed. A ", " inside a {placeholder|text}
    belongs to its text."""
    get = value_of.get if isinstance(value_of, Mapping) else value_of
    parts: list[str] = []
    for part in _parts(template):
        found = list(_LINE_PLACEHOLDER.finditer(part))
        filled = [(get(m.group(1)) or m.group(2) or "").strip() for m in found]
        if found and not any(filled):
            continue
        shown = iter(filled)
        text = " ".join(_LINE_PLACEHOLDER.sub(lambda _m: next(shown), part).split())  # noqa: B023  # sub() calls it now, in this pass
        if text:
            parts.append(text)
    return ", ".join(parts)


def hand_off_by(provenance: Mapping[str, Any], clean: Callable[[object], str], *, is_hand_off: bool = False) -> str | None:
    """The name part of a hand-off's "Written by" label, "template, intents from triage" (the model, where a place
    shows it, follows in its own field). A provenance without both parts gives None, except for a hand-off
    (``is_hand_off``): one saved before the parts were kept gets ``WRITER_UNRECORDED``, which says nothing of who wrote
    the summary or read the reply (its ``bot`` does not tell: it is "triage" even when no bot answered). A value that
    is neither writer counts as missing. ``clean`` shows the bot's name the way the file or page it goes to shows a
    name; the code's own words go as they are."""
    text_by, intents_by = provenance.get("text_by"), provenance.get("intents_by")
    if text_by not in (WRITER_TEMPLATE, WRITER_CODE) or not isinstance(intents_by, str) or not intents_by:
        return WRITER_UNRECORDED if is_hand_off else None
    if intents_by == READER_PATTERNS:
        reader = intents_by
    elif intents_by.startswith(READER_PATTERNS_AND) and len(intents_by) > len(READER_PATTERNS_AND):
        reader = READER_PATTERNS_AND + clean(intents_by[len(READER_PATTERNS_AND) :])
    else:
        reader = clean(intents_by)
    return f"{text_by}, intents from {reader}"


def capitalized(text: str) -> str:
    """The text with its first letter in capitals and the rest as it is ("RFQ" stays "RFQ"; ``str.capitalize`` makes it "Rfq")."""
    return text[:1].upper() + text[1:]


@dataclass(frozen=True, slots=True)
class Words:
    """The pack's words for the things the core names, singular and plural, and its label for a sold item."""

    request: str = "request"
    requests: str = "requests"
    unit: str = "unit"
    units: str = "units"
    counterparty: str = "counterparty"
    counterparties: str = "counterparties"
    sold: str = "sold"
    # The pack's labels for engine ids (pack.yaml ``labels``): what a person or a bot reads instead of the id.
    labels: Mapping[str, str] = field(default_factory=dict, hash=False)

    @classmethod
    def from_pack(cls, pack: Pack) -> Words:
        vocabulary = pack.vocabulary
        return cls(
            request=vocabulary.request,
            requests=vocabulary.request_plural,
            unit=vocabulary.unit,
            units=vocabulary.unit_plural,
            counterparty=vocabulary.counterparty,
            counterparties=vocabulary.counterparty_plural,
            sold=vocabulary.sold,
            labels=dict(pack.labels),
        )

    def label(self, name: str) -> str:
        """What a person or a bot reads for an engine id (a queue kind, a reply action, a count, a rule id): the pack's
        label, else the id itself (the item status ``sold`` reads as the pack's word for it). The only place an id is
        turned into a word."""
        if name == "sold":
            return self.sold
        return self.labels.get(name, name)

    def tag(self) -> str:
        """The decision tag of an item that is no longer available: the pack's word for it, in capitals (SOLD)."""
        return self.sold.upper()

    def count(self, n: int, role: str) -> str:
        """"1 deal", "3 deals": a count and the word for ``role`` ("request", "unit" or "counterparty")."""
        one, many = {
            "request": (self.request, self.requests),
            "unit": (self.unit, self.units),
            "counterparty": (self.counterparty, self.counterparties),
        }[role]
        return f"{n} {one if n == 1 else many}"
