"""The rules engine: plain code that decides, so that no bot ever does.

It reads the machine-readable rules block of SKILL.md and the pack's fields, and decides:

* ``triage_event``     what one CRM event does: open a search, ask for criteria, update, close, ignore, a repeat,
                       or hold one dated after the run's date;
* ``missing_criteria`` which required request fields a request lacks;
* ``listing_flags``    what one listing carries whatever the request: risk flags (scam, injection, written-off)
                       apart from plain markers (sold, stale, no dealers, price not listed);
* ``merge_cars``       which listings are one unit (the same merge key, such as a rego, on the same make and model);
* ``check``            whether one unit passes a request's checks, in the order of the rules block;
* ``evaluate_deal``    every unit against one request: eligible, skipped or flagged, and whom an enquiry goes to;
* ``default_order``    the code order the matcher bot starts from and falls back to;
* ``needed_fields``    the item fields a check fails a listing without, and ``not_given`` how many listings lack them
                       (``sources check`` and ``doctor`` report the rows a run would not use for one).

Every decision has a one-line reason, printed as ``[OUTCOME] <request> <subject>: <reason>`` (a held request's
subject is ``criteria``: ``[HOLD] DC-601 criteria: missing budget [rule: criteria]``). A reason that comes from a
rule ends with ``[rule: <id>]``: a check or flag id from the rules block, or one of the engine's own names
(config.ENGINE_IDS, which no check or flag may take).

Everything here is pure: no files, no clock (the run date is an argument), no store. The contact facts arrive in a
``ContactView`` that the pipeline builds from the store. The do-not-contact and never-contact-twice exclusions run
whatever the pack says: no switch turns them off. Listing text is data: it is searched by the pack's patterns and
never copied into a reason. Every other value from a file or a person (a make, an id, an owner, a stage) goes
through ``show_value``: cut short, then shown plain when it holds only letters, digits, spaces and ``- . / ' & ,``,
else quoted and escaped (``repr``), so it can never add a line, a rule tag or a reason of its own.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from functools import cached_property, lru_cache
from typing import Any

from drivecars.config import (
    ENGINE_IDS,
    IF_MISSING,
    REQUEST_STATUSES,
    AllTokensInCheck,
    EqualsCheck,
    FieldDef,
    Flag,
    InSetCheck,
    Loaded,
    MaxAgeCheck,
    MaxCheck,
    MinCheck,
    OrderKey,
    Pack,
    PatternCheck,
    RangeCheck,
    Rules,
    StatusCheck,
    is_percent,
    tolerance_amount,
)
from drivecars.models import ACTIVE, SOLD, Event, Item, Request
from drivecars.parse import FLAGGED_ID_PREFIX, normalise_rego
from drivecars.words import Words


def _engine_name(table: Sequence[str], name: str) -> str:
    """A name that one of config.py's engine tables knows (checked once, at import)."""
    if name not in table:
        raise RuntimeError(f"{name!r} is not in the config engine table {tuple(table)}")
    return name


IF_FAIL = _engine_name(IF_MISSING, "fail")
IF_PASS = _engine_name(IF_MISSING, "pass")
PRICE_NOT_LISTED = _engine_name(ENGINE_IDS, _engine_name(IF_MISSING, "price_not_listed"))
REGO_CONFLICT = _engine_name(ENGINE_IDS, "rego_conflict")

# Decision outcomes: events, then units, then a request that cannot be searched yet.
PROCESS, IGNORE, DUPLICATE, CONFLICT = "PROCESS", "IGNORE", "DUPLICATE", "CONFLICT"
MATCH, SKIP, FLAGGED, HOLD = "MATCH", "SKIP", "FLAGGED", "HOLD"
OUTCOMES = (PROCESS, IGNORE, DUPLICATE, CONFLICT, MATCH, SKIP, FLAGGED, HOLD)

# What an event asks the pipeline to do.
OPEN, REQUEST_CRITERIA, UPDATE, CLOSE, NOTHING = "open", "request_criteria", "update", "close", "none"
EVENT_ACTIONS = (OPEN, REQUEST_CRITERIA, UPDATE, CLOSE, NOTHING)

# A tracked request's status (the store's requests.status values).
DEAL_OPEN, DEAL_AWAITING, DEAL_CLOSED = REQUEST_STATUSES
DEAL_STATUSES = (DEAL_OPEN, DEAL_AWAITING, DEAL_CLOSED)

# The engine's own rules, named after the rules-block section that holds their settings.
RULE_TRIGGER, RULE_EVENTS, RULE_CRITERIA, RULE_ROUTING = (
    _engine_name(ENGINE_IDS, name) for name in ("trigger", "events", "criteria", "routing")
)
RULE_DNC, RULE_CONTACTS = (_engine_name(ENGINE_IDS, name) for name in ("dnc", "contacts"))

_SHOW_CHARS = 60  # a value from a file or a person is cut to this in a reason
_SAFE_PUNCTUATION = frozenset(" -./'&,")  # with letters and digits: a value made only of these shows plain
_DROP = ("Cc", "Cf", "Zl", "Zp")  # control, format and line-break characters never reach a decision line
_WORD_GAP = re.compile(r"[\s,;/|()]+")
_ALTERNATIVES = re.compile(r"\s+or\s+|/", re.IGNORECASE)  # equals checks (make, model): "RAV4 or CX-5", "RAV4/CX-5"
_OR = re.compile(r"\s+or\s+", re.IGNORECASE)  # keywords: only " or ", since "D/C", "A/T" and "C/Cab" are one keyword


# ---------------------------------------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------------------------------------


def _one_line(value: Any) -> str:
    text = "" if value is None else str(value)
    return " ".join("".join(" " if unicodedata.category(c) in _DROP else c for c in text).split())


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def show_value(value: Any, limit: int = _SHOW_CHARS) -> str:
    """A value from a file or a person, for a reason: cut to ``limit`` characters, then shown plain when it holds
    only letters, digits, spaces and ``- . / ' & ,``, else quoted and escaped (``repr``). It never holds a raw line
    break or control character, so it cannot add a line, a ``[rule: ...]`` tag or a reason of its own.
    """
    text = _clip("" if value is None else str(value).strip(), limit)
    return text if all(c.isalnum() or c in _SAFE_PUNCTUATION for c in text) else repr(text)


_show = show_value


def _blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _alnum(value: Any) -> str:
    """Letters and digits only, ignoring case ("CX-5" == "cx5"): the alnum_ci normalisation."""
    return "".join(c for c in str(value).casefold() if c.isalnum())


def _words(value: Any) -> list[str]:
    return [word for word in _WORD_GAP.split(str(value)) if _alnum(word)]


def _norm(value: Any) -> str:
    """A pipeline or stage name for comparing: trimmed, inner spaces collapsed, case ignored."""
    return " ".join(str(value or "").split()).casefold()


def _list(words: Sequence[str], last: str = "and") -> str:
    if len(words) <= 1:
        return "".join(words)
    return f"{', '.join(words[:-1])} {last} {words[-1]}"


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _as_day(value: Any) -> Any:
    if isinstance(value, str):  # a date limit stored with the request comes back from the database as ISO text
        try:
            return date.fromisoformat(value.strip())
        except ValueError:
            return value
    return value.date() if isinstance(value, datetime) else value


@lru_cache(maxsize=1024)
def _rx(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)  # config.py compiles every pattern the same way at load


def _unit_ref(key: str) -> str:
    """A unit key for a lookup, normalised the way listing regos are, so "456 def" finds 456DEF."""
    return normalise_rego(key) or key


# ---------------------------------------------------------------------------------------------------------
# Decisions
# ---------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Reason:
    """One part of a decision's reason, with the rule that gave it (None for a plain fact)."""

    text: str
    rule_id: str | None = None
    shown: str | None = None  # what the reason prints for the rule: the pack's label for an engine id, else the id

    def __str__(self) -> str:
        return f"{self.text} [rule: {self.shown or self.rule_id}]" if self.rule_id else self.text


def _rule(policy: Policy, text: str, rule_id: str) -> Reason:
    """A reason that names one of the engine's own rules (``ENGINE_IDS``): it prints the pack's label for the id."""
    label = policy.words.label(rule_id)
    return Reason(text, rule_id, label if label != rule_id else None)


def _joined(reasons: Iterable[Reason]) -> str:
    return "; ".join(str(r) for r in reasons)


def decision_line(outcome: str, request_id: str, subject: str, reason: str) -> str:
    """``[OUTCOME] <request> <subject>: <reason>`` (no subject: ``[OUTCOME] <request>: <reason>``), always one line.

    The parts arrive ready to print (``Decision.line`` shows its request id with ``show_value``); this only makes
    sure that whatever arrives stays on one line.
    """
    head = f"[{_one_line(outcome)}] {_one_line(request_id)}"
    subject = _one_line(subject)
    return f"{head} {subject}: {_one_line(reason)}" if subject else f"{head}: {_one_line(reason)}"


@dataclass(frozen=True)
class Decision:
    """One decision: what the console and decisions.log print, and what the store's decisions table keeps."""

    outcome: str
    request_id: str
    subject: str
    reason: str
    rule_ids: tuple[str, ...] = ()

    @property
    def rule_id(self) -> str | None:
        """The rules that gave the reason, comma-separated (the decisions.rule_id column)."""
        return ",".join(self.rule_ids) or None

    @property
    def line(self) -> str:
        return decision_line(self.outcome, _show(self.request_id), self.subject, self.reason)

    def __str__(self) -> str:
        return self.line


def _decision(outcome: str, request_id: str, subject: str, reasons: Sequence[Reason]) -> Decision:
    ids = tuple(dict.fromkeys(r.rule_id for r in reasons if r.rule_id))
    return Decision(outcome, request_id, subject, _joined(reasons), ids)


# ---------------------------------------------------------------------------------------------------------
# Policy: the rules block plus the pack, ready to apply
# ---------------------------------------------------------------------------------------------------------


@dataclass(frozen=True, eq=False)
class Policy:
    """The rules block and the pack (labels, formats, vocabulary), plus the cap on cars sent to the matcher."""

    rules: Rules
    pack: Pack
    max_candidates: int | None = None

    @classmethod
    def from_loaded(cls, loaded: Loaded) -> Policy:
        return cls(rules=loaded.rules, pack=loaded.pack, max_candidates=loaded.app.limits.max_candidates_to_rank)

    def word(self, role: str) -> str:
        return self.pack.vocabulary.word(role)

    @cached_property
    def words(self) -> Words:
        """The pack's words for the things the core names (a request, a unit, a counterparty, a sold item)."""
        return Words.from_pack(self.pack)

    def status_label(self, status: str) -> str:
        """The pack's word for an item status in a reason: its label for sold (sold, leased), else the engine's name."""
        return self.words.sold if status == SOLD else status

    @cached_property
    def no_owner_recipient(self) -> str:
        """Who takes a request with no owner: the vocabulary word of routing.no_owner."""
        return self.word(self.rules.routing.no_owner)

    @cached_property
    def flags(self) -> dict[str, Flag]:
        return {flag.id: flag for flag in self.rules.flags}

    @cached_property
    def flag_read_fields(self) -> tuple[str, ...]:
        """What every flag reads besides its own fields: the listing's id, its text fields, each item field the pack
        types as text or key (a rego), and each contact identity field. Any of them can reach a bot or an output as a
        plain value (the contact fields reach no bot, but they are a file's words all the same), so a flag phrase in any
        of them is a flag."""
        typed = [name for name, d in self.pack.item_fields.items() if d.type in ("text", "key")]
        return tuple(dict.fromkeys(["id", *self.pack.text_fields, *typed, *self.rules.contacts.identity]))

    @cached_property
    def flag_scans(self) -> dict[int, tuple[Item, Any]]:
        """Each listing's flag scan (rules._scan), by id(listing) with the listing itself: every request of a run asks
        about every listing, so the patterns run once per listing. Listings are frozen; a changed one is a new object."""
        return {}

    @cached_property
    def price_fields(self) -> tuple[str, ...]:
        """The fields "cheapest" and "unpriced" look at: those of a price_not_listed check, else the money fields."""
        named = [c.item for c in self.rules.checks if isinstance(c, (MinCheck, MaxCheck)) and c.if_missing == PRICE_NOT_LISTED]
        money = [name for name, d in self.pack.item_fields.items() if d.type == "money"]
        return tuple(dict.fromkeys(named or money))

    def item_def(self, name: str) -> FieldDef | None:
        return self.pack.item_fields.get(name)

    def request_def(self, name: str) -> FieldDef | None:
        return self.pack.request_fields.get(name)

    def item_label(self, name: str) -> str:
        definition = self.item_def(name)
        return definition.label if definition is not None else name

    def request_label(self, name: str) -> str:
        definition = self.request_def(name)
        return definition.label if definition is not None else name


def route(owner: str | None, policy: Policy) -> str:
    """Who gets a request's notes and approves its enquiries: its owner, else the routing.no_owner role."""
    return owner.strip() if owner and owner.strip() else policy.no_owner_recipient


# ---------------------------------------------------------------------------------------------------------
# Values and their display
# ---------------------------------------------------------------------------------------------------------


def _value(item: Item, name: str) -> Any:
    """An item field, a text field or the id; None when it is missing or blank."""
    if name == "id":
        return item.id
    value = item.fields[name] if name in item.fields else item.text.get(name)
    return None if _blank(value) else value


def _criterion(criteria: Mapping[str, Any], name: str | None) -> Any:
    value = criteria.get(name) if name else None
    return None if _blank(value) else value


def _fmt(policy: Policy, definition: FieldDef | None, value: Any) -> str:
    """A value shown the pack's way: its display format, else plainly (a year never gets a thousands comma)."""
    display = policy.pack.display
    if isinstance(value, date):
        try:
            return _as_day(value).strftime(display.get("date", "%Y-%m-%d"))
        except ValueError:
            return _as_day(value).isoformat()
    if _is_number(value):
        name = definition.format if definition is not None and definition.format else (definition.type if definition else None)
        template = display.get(name) if name and name != "item_title" else None
        if template:
            try:
                return _clip(_one_line(template.format(value=value)), _SHOW_CHARS)  # the pack's own format
            except (ValueError, TypeError, KeyError, IndexError):
                pass
        if float(value).is_integer():
            return str(int(value)) if definition is not None and definition.type == "int" else f"{int(value):,}"
        return f"{value:,}"
    return _show(value)


def _is_date(definition: FieldDef | None, value: Any) -> bool:
    return (definition is not None and definition.type == "date") or isinstance(value, date)


def _diff(value: Any, limit: Any, definition: FieldDef | None) -> Any:
    """value - limit (days for dates), or None when the two cannot be compared."""
    try:
        if _is_date(definition, value):
            return (_as_day(value) - _as_day(limit)).days
        if _is_number(value) and _is_number(limit):
            return value - limit
    except TypeError:
        pass
    return None


def _amount(policy: Policy, definition: FieldDef | None, amount: Any) -> str:
    """A distance between two values: in days for a date field, else in the field's own format."""
    if definition is not None and definition.type == "date":
        days = int(amount)
        return f"{days} day{'' if days == 1 else 's'}"
    return _fmt(policy, definition, amount)


# ---------------------------------------------------------------------------------------------------------
# One check on one listing
# ---------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Outcome:
    ok: bool
    reason: Reason | None = None  # why it failed
    note: Reason | None = None  # a fact worth showing when it passed
    unpriced: bool = False
    missing: tuple[str, ...] = ()  # the item fields the listing has no value for that made it fail (``needed_fields``)
    either: bool = False  # a value in any one of ``missing`` would have been enough (a check that looks in several fields)


_PASS = _Outcome(True)


def _texts(item: Item, names: Iterable[str]) -> list[str]:
    return [str(v) for name in names if (v := _value(item, name)) is not None]


def _search(item: Item, names: Iterable[str], patterns: Iterable[str]) -> bool:
    texts = _texts(item, names)
    return any(_rx(pattern).search(text) for pattern in patterns for text in texts)


FLAGGED_VALUE = "(flagged)"  # what a reason shows for a listing value a flag matched (``flagged_fields``)
# How the stand-in for a listing id a flag matched starts (``flagged_id``): parse's constant, so that no id read from a
# file can start with it (``parse.clean_id``).
FLAGGED_ID = FLAGGED_ID_PREFIX


def flagged_id(listing_id: str) -> str:
    """The stand-in for a listing id a flag matched: "flagged-id-" and the first 8 hex digits of the id's SHA-256 (UTF-8).
    One id always gets the same stand-in, so a rerun writes the same bytes, and two ids get two stand-ins."""
    return FLAGGED_ID + hashlib.sha256(listing_id.encode("utf-8", "surrogatepass")).hexdigest()[:8]


def _show_field(item: Item, name: str, policy: Policy) -> str:
    """A listing's value for a check's reason: ``show_value``, or FLAGGED_VALUE for a value a flag matched."""
    return FLAGGED_VALUE if name in flagged_fields(item, policy) else _show(_value(item, name))


def _run_check(chk: Any, item: Item, criteria: Mapping[str, Any], run_date: date, policy: Policy) -> _Outcome:
    if isinstance(chk, EqualsCheck):
        return _equals(chk, item, criteria, policy)
    if isinstance(chk, AllTokensInCheck):
        return _all_tokens(chk, item, criteria, policy)
    if isinstance(chk, RangeCheck):
        return _range(chk, item, criteria, policy)
    if isinstance(chk, (MinCheck, MaxCheck)):
        return _bound(chk, item, criteria, policy)
    if isinstance(chk, StatusCheck):
        return _Outcome(False, Reason(policy.status_label(chk.status), chk.id)) if item.status == chk.status else _PASS
    if isinstance(chk, PatternCheck):
        return _Outcome(False, Reason(chk.reason, chk.id)) if _search(item, chk.fields, chk.patterns) else _PASS
    if isinstance(chk, MaxAgeCheck):
        return _max_age(chk, item, run_date, policy)
    if isinstance(chk, InSetCheck):
        return _in_set(chk, item, policy)
    raise TypeError(f"unknown check type {type(chk).__name__}")


def _missing(chk: Any, label: str, name: str, *, what: str = "") -> _Outcome:
    """What a check does when the item has no value for the field ``name``, as its if_missing says."""
    mode = getattr(chk, "if_missing", IF_FAIL)
    if mode == PRICE_NOT_LISTED:
        return _Outcome(True, note=Reason(PRICE_NOT_LISTED.replace("_", " "), chk.id), unpriced=True)
    if mode == IF_PASS:
        return _Outcome(True, note=Reason(f"{label}{what} not given, so not checked", chk.id))
    return _Outcome(False, Reason(f"{label}{what} not given", chk.id), missing=(name,))


def _not_comparable(chk: Any, label: str, value: Any) -> _Outcome:
    return _Outcome(False, Reason(f"{label} {_show(value)} cannot be compared with the limit", chk.id))


def _alternatives(value: Any, splitter: re.Pattern[str] = _ALTERNATIVES) -> list[str]:
    """A criterion's alternatives: "RAV4 or CX-5" and "RAV4/CX-5" hold two, and a listing may fit any of them.

    Keywords pass ``_OR``: there only " or " separates alternatives, and a slash stays inside the keyword.
    """
    return [part.strip() for part in splitter.split(str(value)) if _alnum(part)] or [str(value)]


def _equals(chk: EqualsCheck, item: Item, criteria: Mapping[str, Any], policy: Policy) -> _Outcome:
    wanted = [(name, want) for name, req in zip(chk.item, chk.request, strict=False) if (want := _criterion(criteria, req)) is not None]
    if all(
        _value(item, name) is not None and _alnum(_value(item, name)) in {_alnum(alt) for alt in _alternatives(want)}
        for name, want in wanted
    ):
        return _PASS
    labels = "/".join(policy.item_label(name) for name, _want in wanted)
    have = " ".join(
        _show_field(item, name, policy) if _value(item, name) is not None else f"no {policy.item_label(name)}"
        for name, _w in wanted
    )
    want = " ".join(_show(w) for _name, w in wanted)
    absent = tuple(name for name, _w in wanted if _value(item, name) is None)
    return _Outcome(False, Reason(f"different {labels}: {have} (wanted {want})", chk.id), missing=absent)


def _all_tokens(chk: AllTokensInCheck, item: Item, criteria: Mapping[str, Any], policy: Policy) -> _Outcome:
    """Every word of one of the request's alternatives ("XLT 4x4 or wildtrak") appears in the item fields.

    A slash is no alternative here: "XLT D/C" needs XLT, D and C, so a "C/C" (cab chassis) listing fails.
    """
    want = _criterion(criteria, chk.request)
    if want is None:
        return _PASS
    have = {_alnum(word) for text in _texts(item, chk.item) for word in _words(text)}
    options = _alternatives(want, _OR)
    misses = [[w for w in dict.fromkeys(_words(option)) if _alnum(w) not in have] for option in options]
    if any(not missing for missing in misses):
        return _PASS
    where = _list([policy.item_label(name) for name in chk.item], "or")
    if len(options) == 1:
        lacking = _list([_show(w, 30) for w in misses[0]])
    else:
        lacking = " or ".join(_show(option, 30) for option in options)
    # a listing with some text is skipped for what the text says; one with none in any of the fields, for a field not given
    nothing = tuple(name for name in chk.item if _value(item, name) is None)
    absent = nothing if len(nothing) == len(chk.item) else ()
    reason = Reason(f"{policy.request_label(chk.request)}: no {lacking} in the {where}", chk.id)
    return _Outcome(False, reason, missing=absent, either=True)


def _range(chk: RangeCheck, item: Item, criteria: Mapping[str, Any], policy: Policy) -> _Outcome:
    sides = [(name, limit) for name in (chk.min, chk.max) if (limit := _criterion(criteria, name)) is not None]
    if not sides:
        return _PASS
    definition, label = policy.item_def(chk.item), policy.item_label(chk.item)
    value = _value(item, chk.item)
    if value is None:
        return _Outcome(False, Reason(f"{label} not given", chk.id), missing=(chk.item,))
    shown = _fmt(policy, definition, value)
    notes: list[str] = []
    for name, limit in sides:
        diff = _diff(value, limit, definition)
        if diff is None:
            return _not_comparable(chk, label, value)
        limit_text = f"{_fmt(policy, policy.request_def(name), limit)} {policy.request_label(name)}"  # type: ignore[arg-type]  # a side is listed only when its name is set
        low_side = name == chk.min
        if (low_side and diff < 0) or (not low_side and diff > 0):
            word = "below" if low_side else "above"
            return _Outcome(False, Reason(f"{shown} is {_amount(policy, definition, abs(diff))} {word} the {limit_text}", chk.id))
        if diff == 0:
            notes.append(f"{shown} is at the {limit_text}")
    return _Outcome(True, note=Reason("; ".join(notes)) if notes else None)


def _bound(chk: MinCheck | MaxCheck, item: Item, criteria: Mapping[str, Any], policy: Policy) -> _Outcome:
    limit = _criterion(criteria, chk.limit)
    if limit is None:
        return _PASS  # a blank limit means no limit on that side
    definition, label = policy.item_def(chk.item), policy.item_label(chk.item)
    value = _value(item, chk.item)
    if value is None:
        return _missing(chk, label, chk.item)
    diff = _diff(value, limit, definition)
    if diff is None:
        return _not_comparable(chk, label, value)
    is_max = isinstance(chk, MaxCheck)
    past = diff if is_max else -diff  # > 0: on the wrong side of the limit
    shown = _fmt(policy, definition, value)
    limit_text = f"{_fmt(policy, policy.request_def(chk.limit), limit)} {policy.request_label(chk.limit)}"
    wrong, right = ("over", "under") if is_max else ("under", "over")
    if past == 0:
        return _Outcome(True, note=Reason(f"{shown} is at the {limit_text}"))
    if past < 0:
        return _Outcome(True, note=Reason(f"{shown} is {_amount(policy, definition, -past)} {right} the {limit_text}"))
    text = f"{shown} is {_amount(policy, definition, past)} {wrong} the {limit_text}"
    allowed = tolerance_amount(chk.tolerance, 0 if _is_date(definition, limit) else limit)
    if chk.tolerance is not None:
        amount = _amount(policy, definition, allowed)
        tolerance_text = f"{chk.tolerance} ({amount})" if is_percent(chk.tolerance) else amount
        if past <= allowed:
            return _Outcome(True, note=Reason(f"{text}, inside the {tolerance_text} tolerance", chk.id))
        if allowed > 0:
            text += f", beyond the {tolerance_text} tolerance"
    return _Outcome(False, Reason(text, chk.id))


def _max_age(chk: MaxAgeCheck, item: Item, run_date: date, policy: Policy) -> _Outcome:
    definition, label = policy.item_def(chk.item), policy.item_label(chk.item)
    value = _value(item, chk.item)
    if value is None:
        return _missing(chk, label, chk.item, what=" date")
    if not isinstance(value, date):
        return _Outcome(False, Reason(f"{label} {_show(value)} is not a date", chk.id))
    age = (_as_day(run_date) - _as_day(value)).days
    if age > chk.max_days:
        shown = _fmt(policy, definition, value)
        return _Outcome(False, Reason(f"{label} {shown} is {age} days old, over the {chk.max_days}-day limit", chk.id))
    return _PASS


def _member_key(value: Any) -> Any:
    if isinstance(value, date):
        return _as_day(value).isoformat()
    if isinstance(value, str):
        return value.strip().casefold()
    return float(value) if _is_number(value) else value


def _in_set(chk: InSetCheck, item: Item, policy: Policy) -> _Outcome:
    if not chk.allowed and not chk.excluded:
        return _PASS  # empty lists allow all
    label = policy.item_label(chk.item)
    allowed = _list([_show(a) for a in chk.allowed], "or")
    value = _value(item, chk.item)
    if value is None:
        if chk.if_missing == IF_PASS:
            return _missing(chk, label, chk.item)
        reason = Reason(f"{label} not given" + (f" (allowed: {allowed})" if chk.allowed else ""), chk.id)
        return _Outcome(False, reason, missing=(chk.item,))
    key = _member_key(value)
    if chk.allowed and key not in {_member_key(a) for a in chk.allowed}:
        return _Outcome(False, Reason(f"{label} {_show_field(item, chk.item, policy)} is not {allowed}", chk.id))
    if key in {_member_key(e) for e in chk.excluded}:
        return _Outcome(False, Reason(f"{label} {_show_field(item, chk.item, policy)} is excluded", chk.id))
    return _PASS


# ---------------------------------------------------------------------------------------------------------
# Criteria and listing flags
# ---------------------------------------------------------------------------------------------------------


def missing_criteria(criteria: Mapping[str, Any], policy: Policy) -> list[str]:
    """The required request fields (criteria.required, in that order) that are missing or blank."""
    return [name for name in policy.rules.criteria.required if _criterion(criteria, name) is None]


def crossed_limits(criteria: Mapping[str, Any], policy: Policy) -> list[tuple[str, str]]:
    """The (minimum, maximum) request fields whose values cross: a minimum above the maximum on the same item field
    (a range check's two sides, or a min check and a max check). Such a request is held, never guessed at."""
    lows: dict[str, list[str]] = {}
    highs: dict[str, list[str]] = {}
    for chk in policy.rules.checks:
        if isinstance(chk, RangeCheck):
            lows.setdefault(chk.item, []).extend([chk.min] if chk.min else [])
            highs.setdefault(chk.item, []).extend([chk.max] if chk.max else [])
        elif isinstance(chk, MinCheck):
            lows.setdefault(chk.item, []).append(chk.limit)
        elif isinstance(chk, MaxCheck):
            highs.setdefault(chk.item, []).append(chk.limit)
    crossed: list[tuple[str, str]] = []
    for name, low_names in lows.items():
        for low_name in low_names:
            for high_name in highs.get(name, []):
                low, high = _criterion(criteria, low_name), _criterion(criteria, high_name)
                if low is None or high is None:
                    continue
                gap = _diff(low, high, policy.item_def(name))
                if gap is not None and gap > 0 and (low_name, high_name) not in crossed:
                    crossed.append((low_name, high_name))
    return crossed


# Checks that need no request: their verdict on a listing is the same for every request.
_REQUEST_FREE = (StatusCheck, PatternCheck, MaxAgeCheck, InSetCheck)


@dataclass(frozen=True)
class ListingFlags:
    """What one listing carries whatever the request (the outcomes table's "status and flags" column).

    ``flags`` are risks: the rules block's flags that match (scam, injection) in their own fields or any other field a
    flag reads (``Policy.flag_read_fields``), a failed pattern check marked ``risk: true`` (wovr), and rego_conflict.
    The bot roles withhold a flagged listing's text from every bot, and every output the values a flag matched
    (``withhold_flagged``); a flagged listing is never ranked or contacted. ``markers`` are plain facts: the other
    request-free checks it fails (sold, stale, no_dealers, an in_set filter) and price_not_listed when a check keeps
    it with no price.
    """

    flags: frozenset[str] = frozenset()
    markers: frozenset[str] = frozenset()


@dataclass(frozen=True)
class _FlagScan:
    """One listing against every rules-block flag. ``found``: per flag id, None when it does not match, () when one
    of its own fields matches, else the other fields it reads that match (``Policy.flag_read_fields`` order).
    ``fields``: every item field whose value a flag matched, and "id" when the listing's id is one."""

    found: Mapping[str, tuple[str, ...] | None]
    fields: frozenset[str]


_SCANS_KEPT = 100_000  # the listings' scans a policy keeps at most (each request asks about every listing again)


def _scan(item: Item, policy: Policy) -> _FlagScan:
    """Every rules-block flag on every field it reads, once per listing and policy (``Policy.flag_scans``)."""
    kept = policy.flag_scans.get(id(item))
    if kept is not None and kept[0] is item:
        return kept[1]
    found: dict[str, tuple[str, ...] | None] = {}
    fields: set[str] = set()
    for flag in policy.rules.flags:
        hits = [n for n in dict.fromkeys([*flag.fields, *policy.flag_read_fields]) if _search(item, (n,), flag.patterns)]
        extra = tuple(n for n in hits if n not in flag.fields)
        found[flag.id] = () if len(extra) < len(hits) else (extra or None)
        fields.update(n for n in hits if n in item.fields or n == "id")
    scan = _FlagScan(found, frozenset(fields))
    if len(policy.flag_scans) >= _SCANS_KEPT:
        policy.flag_scans.clear()
    policy.flag_scans[id(item)] = (item, scan)  # the listing is kept with its scan, so its id cannot be reused
    return scan


def _flag_found(item: Item, flag: Flag, policy: Policy) -> tuple[str, ...] | None:
    """Where a rules-block flag matches a listing (``_FlagScan.found``)."""
    return _scan(item, policy).found.get(flag.id)


def _flag_hits(item: Item, policy: Policy) -> frozenset[str]:
    """The rules block's flags (scam, injection) whose patterns match the listing, in any field a flag reads."""
    return frozenset(flag_id for flag_id, where in _scan(item, policy).found.items() if where is not None)


def _flag_reason(flag: Flag, item: Item, policy: Policy, car: Car | None = None) -> Reason:
    """A flag's own reason; a hit found only outside its own fields names them ("..., in the seller field"). A flag
    that matched the unit's merge key on another of its listings (``Car.key_flags``) names the merge key."""
    where = _flag_found(item, flag, policy)
    if where is None and car is not None and flag.id in car.key_flags:
        key = policy.rules.merge.key
        where = () if key in flag.fields else (key,)
    labels = list(dict.fromkeys(policy.item_label(name) for name in where or ()))
    if not labels:
        return Reason(flag.reason, flag.id)
    return Reason(f"{flag.reason}, in the {_list(labels)} field{'s' if len(labels) > 1 else ''}", flag.id)


def flagged_fields(item: Item, policy: Policy) -> frozenset[str]:
    """The item fields whose value a rules-block flag matched, with "id" for the id (none for a listing no flag matches)."""
    return _scan(item, policy).fields


def withhold_flagged(item: Item, policy: Policy) -> Item:
    """The listing as a person or a bot may still see it: without the item field values a flag matched (and without
    its merge key when that was one), and under its stand-in id (``flagged_id``) when a flag matched the id. A flagged
    listing's text never leaves the engine; a matching value in a plain field (a seller's name, a state) is held back
    the same way. A listing with no such value comes back as the same object, so it shows exactly as before."""
    names = flagged_fields(item, policy)
    if not names:
        return item
    fields = {name: value for name, value in item.fields.items() if name not in names}
    return replace(item, id=shown_id(item, policy), fields=fields,
                   unit_key=None if policy.rules.merge.key in names else item.unit_key)  # fmt: skip


def shown_id(item: Item, policy: Policy) -> str:
    """A listing's id as every output and bot shows it: the id, or its stand-in (``flagged_id``) when a flag matched
    it. State keeps the id itself."""
    return flagged_id(item.id) if "id" in flagged_fields(item, policy) else item.id


def shown_ref(listing_id: str, policy: Policy) -> str:
    """``shown_id`` for a listing id with no listing at hand (a reply's or a change's): every flag reads the id, so
    this is the same answer for an id of today's files."""
    found = any(_rx(pattern).search(listing_id) for flag in policy.rules.flags for pattern in flag.patterns)
    return flagged_id(listing_id) if listing_id.strip() and found else listing_id


def key_flags(listings: Iterable[Item], policy: Policy) -> frozenset[str]:
    """The rules-block flags that matched the merge key's value (merge.key) on any of these listings (one unit's)."""
    name = policy.rules.merge.key
    return frozenset(
        flag.id
        for item in listings
        if name in flagged_fields(item, policy)
        for flag in policy.rules.flags
        if _search(item, (name,), flag.patterns)
    )


def _split(
    item: Item, failed: Iterable[str], hits: Iterable[str], policy: Policy, *, conflict: bool = False
) -> ListingFlags:
    """Sort a listing's flag hits and failed checks into risk flags and plain markers."""
    failed = set(failed)
    flags: set[str] = set(hits)
    markers: set[str] = set()
    for chk in policy.rules.checks:
        if isinstance(chk, _REQUEST_FREE) and chk.id in failed:
            (flags if isinstance(chk, PatternCheck) and chk.risk else markers).add(chk.id)
        elif isinstance(chk, (MinCheck, MaxCheck)) and chk.if_missing == PRICE_NOT_LISTED:
            if _value(item, chk.item) is None:
                markers.add(PRICE_NOT_LISTED)
    if conflict:
        flags.add(REGO_CONFLICT)
    return ListingFlags(frozenset(flags), frozenset(markers))


def listing_flags(listing: Item, run_date: date, policy: Policy) -> ListingFlags:
    """The risk flags and plain markers one listing carries on its own, whatever the request.

    A unit-level check (sold) is reported only on the listing that fails it; ``check`` applies it to the whole unit.
    rego_conflict needs the other listings, so it comes from ``merge_cars`` (``CarVerdict.flags`` carries it).
    """
    request_free = [c for c in policy.rules.checks if isinstance(c, _REQUEST_FREE)]
    failed = [c.id for c in request_free if not _run_check(c, listing, {}, run_date, policy).ok]
    return _split(listing, failed, _flag_hits(listing, policy), policy)


# ---------------------------------------------------------------------------------------------------------
# Units (cars)
# ---------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Car:
    """One unit: every listing with the same merge key (rego). A listing with no key is a unit of its own.

    ``conflict``: the ids (as shown: ``shown_id``) of every listing that shares this one's merge key without agreeing
    on merge.must_agree (make and model). Such a listing is a unit of its own (key "<source>:<id>"), flagged
    rego_conflict. ``key_flags``: the rules-block flags that matched the merge key's value on a listing with this key
    (``key_flags``). Every listing of the unit carries them, so it is never ranked or contacted, and no output or bot
    is shown the key: FLAGGED_VALUE stands in for it.
    """

    key: str
    items: tuple[Item, ...]
    conflict: tuple[str, ...] = ()
    key_flags: frozenset[str] = frozenset()

    @property
    def ids(self) -> tuple[str, ...]:
        return tuple(item.id for item in self.items)

    @property
    def unit_key(self) -> str | None:
        """The merge key value, or None for a listing that has none (its key is "<source>:<id>")."""
        return self.items[0].unit_key

    @property
    def status(self) -> str:
        """Sold covers the vehicle: the unit is sold when any of its listings is."""
        return SOLD if any(item.status == SOLD for item in self.items) else ACTIVE


def unit_key_of(item: Item) -> str:
    return item.unit_key or f"{item.source}:{item.id}"


def _agree(items: Sequence[Item], policy: Policy) -> bool:
    """Listings with one merge key agree on every merge.must_agree field ("CX-5" == "cx5"); a blank never agrees."""
    for name in policy.rules.merge.must_agree:
        values = {_alnum(v) if (v := _value(item, name)) is not None else None for item in items}
        if None in values or len(values) > 1:
            return False
    return True


def merge_cars(listings: Iterable[Item], policy: Policy) -> list[Car]:
    """Group listings by merge key (the same rego is one car), in the order each unit is first seen.

    Listings with no key are never merged ("<source>:<id>" keeps them apart). Listings that share a key but not
    their make and model (merge.must_agree) are not one car: each is a unit of its own, flagged rego_conflict, so
    none is ranked or contacted (it fails closed). Unit-level checks (scope: unit, such as sold and wovr) then
    apply to every listing of a unit in ``check``. A unit's listings, and a conflict's ids, are in id order, so a
    decision line is the same whatever order the listings came in.
    """
    groups: dict[str, list[Item]] = {}
    for item in listings:
        groups.setdefault(unit_key_of(item), []).append(item)
    cars: list[Car] = []
    for key, found in groups.items():
        items = sorted(found, key=lambda item: (item.id, item.source))  # a unit's lines never depend on input order
        flags = key_flags(items, policy)
        if len(items) > 1 and not _agree(items, policy):
            ids = tuple(shown_id(item, policy) for item in items)
            cars += [Car(f"{item.source}:{item.id}", (item,), conflict=ids, key_flags=flags) for item in items]
        else:
            cars.append(Car(key, tuple(items), key_flags=flags))
    return cars


def _shown_key(car: Car, key: str | None) -> str:
    """A unit's merge key (or its "<source>:<id>" key) for a reason: FLAGGED_VALUE when a flag matched the key."""
    return FLAGGED_VALUE if car.key_flags else _show(key)


def _shown(item: Item, policy: Policy) -> str:
    return _show(shown_id(item, policy))


def _subject(car: Car, policy: Policy) -> str:
    if len(car.items) == 1:
        return _shown(car.items[0], policy)
    return f"{policy.word('unit')} {_shown_key(car, car.key)} ({', '.join(_shown(i, policy) for i in car.items)})"


def car_ref(car: Car, policy: Policy) -> str:
    """A unit as the writer's lists and the note name it: its one listing's id, else the unit and its merge key."""
    return _shown(car.items[0], policy) if len(car.items) == 1 else f"{policy.word('unit')} {_shown_key(car, car.key)}"


def _conflict_reason(car: Car, policy: Policy) -> Reason:
    fields = "/".join(policy.item_label(name) for name in policy.rules.merge.must_agree)
    key = f"{policy.item_label(policy.rules.merge.key)} {_shown_key(car, car.unit_key)}"
    ids = _list([_show(i) for i in car.conflict])
    return _rule(policy, f"{key} is on {ids}, which do not agree on {fields}: not merged", REGO_CONFLICT)


# ---------------------------------------------------------------------------------------------------------
# A unit against a request's checks
# ---------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class CheckResult:
    """A unit against one request's checks.

    ``ok``: every unit-level check passes and at least one listing passes every listing-level check.
    ``reasons``: why not, in the rules block's order (a failed report_alone check, such as make/model, alone).
    ``notes``: the facts of a pass (headroom, inclusive limits, price not listed, a listing of the unit not used).
    ``passing``: the listings that pass; ``unpriced``: the ids of passing listings kept with no price.
    ``failed``: for each listing of the unit, in order, the ids of the checks it fails on its own.
    """

    ok: bool
    reasons: tuple[Reason, ...] = ()
    notes: tuple[Reason, ...] = ()
    passing: tuple[Item, ...] = ()
    unpriced: frozenset[str] = frozenset()
    alone: bool = False
    failed: tuple[frozenset[str], ...] = ()


def _failures(chk: Any, items: Sequence[Item], outs: Sequence[_Outcome], failed: Sequence[int], policy: Policy) -> list[Reason]:
    """One check's failures on a unit: once when they agree, else per listing; unit-level ones name the listings."""
    first = outs[failed[0]].reason or Reason("failed", chk.id)
    if len(items) == 1:
        return [first]
    if chk.scope == "unit":
        return [replace(first, text=f"{first.text} ({', '.join(_shown(items[k], policy) for k in failed)})")]
    texts = {(outs[k].reason or first).text for k in failed}
    if len(texts) == 1 and len(failed) == len(items):
        return [first]
    return [Reason(f"{_shown(items[k], policy)}: {(outs[k].reason or first).text}", chk.id) for k in failed]


def _notes(items: Sequence[Item], outs: Sequence[_Outcome], passing: Sequence[int], policy: Policy) -> list[Reason]:
    """One check's notes on the passing listings: once when every passing listing says the same, else per listing."""
    pairs = [(k, outs[k].note) for k in passing if outs[k].note is not None]
    if not pairs:
        return []
    texts = {note.text for _k, note in pairs if note is not None}
    if len(items) == 1 or (len(texts) == 1 and len(pairs) == len(passing) == len(items)):
        return [pairs[0][1]] if pairs[0][1] is not None else []
    return [replace(note, text=f"{_shown(items[k], policy)}: {note.text}") for k, note in pairs if note is not None]


def check(deal: Request, car: Car, run_date: date, policy: Policy) -> CheckResult:
    """Run the rules block's checks, in order, on one unit for one request.

    Listing-level checks run per listing; unit-level ones (sold, wovr) fail the whole unit when any listing fails
    them. A report_alone check (make/model) that fails is the only reason given.
    """
    items = car.items
    table = [(chk, [_run_check(chk, it, deal.criteria, run_date, policy) for it in items]) for chk in policy.rules.checks]
    passing = [k for k in range(len(items)) if all(outs[k].ok for chk, outs in table if chk.scope != "unit")]
    unit_failed = any(chk.scope == "unit" and not all(o.ok for o in outs) for chk, outs in table)
    each = tuple(frozenset(chk.id for chk, outs in table if not outs[k].ok) for k in range(len(items)))
    for chk, outs in table:
        failed = [k for k, o in enumerate(outs) if not o.ok]
        if chk.report_alone and failed and (chk.scope == "unit" or len(failed) == len(items)):
            return CheckResult(False, tuple(_failures(chk, items, outs, failed, policy)), alone=True, failed=each)
    if unit_failed or not passing:
        reasons: list[Reason] = []
        for chk, outs in table:
            failed = [k for k, o in enumerate(outs) if not o.ok]
            if failed and (chk.scope == "unit" or not passing):
                reasons += _failures(chk, items, outs, failed, policy)
        return CheckResult(False, tuple(reasons), passing=tuple(items[k] for k in passing), failed=each)
    notes: list[Reason] = []
    for _chk, outs in table:
        notes += _notes(items, outs, passing, policy)
    for k in range(len(items)):
        if k not in passing:
            fails = [outs[k].reason for _chk, outs in table if not outs[k].ok and outs[k].reason is not None]
            notes.append(Reason(f"{_shown(items[k], policy)} not used: {_joined(r for r in fails if r is not None)}"))
    unpriced = frozenset(items[k].id for k in passing if any(outs[k].unpriced for _chk, outs in table))
    return CheckResult(True, (), tuple(notes), tuple(items[k] for k in passing), unpriced, failed=each)


# ---------------------------------------------------------------------------------------------------------
# The fields a run needs
# ---------------------------------------------------------------------------------------------------------

_PROBE_ITEM = Item(id="probe", source="probe")  # a listing with no value for any field
_PROBE_DAY = date(2000, 1, 1)  # a check that finds no value never reads the run date
_PROBE_VALUE = 1  # a request value that makes a check look: a listing with no value fails before the limit is read


@dataclass(frozen=True)
class NeededField:
    """An item field a check cannot pass a listing without: a listing with no value for ``field`` fails ``rule``.

    ``when`` lists the request fields (criteria) of which one must be set for the check to look at the field: empty
    when it looks at every request. ``every_deal`` is true when every request a run searches makes it look: ``when`` is
    empty, or names a required criterion (a request without one is held, never searched). ``or_fields`` are the other
    fields the same check looks in (the variant check reads the variant or the title): a listing is lacking only when it
    has no value in ``field`` and none in any of them.
    """

    rule: str
    field: str
    when: tuple[str, ...] = ()
    every_deal: bool = True
    or_fields: tuple[str, ...] = ()


def _absent(chk: Any, criteria: Mapping[str, Any], policy: Policy) -> list[tuple[str, tuple[str, ...]]]:
    """What a listing with no value at all lacks for ``chk``, for a request that sets these criteria: one (field,
    other fields that would do instead) for each field a check needs, or one for the group of fields it looks in."""
    out = _run_check(chk, _PROBE_ITEM, criteria, _PROBE_DAY, policy)
    if out.either and out.missing:
        return [(out.missing[0], out.missing[1:])]
    return [(name, ()) for name in out.missing]


def needed_fields(policy: Policy) -> tuple[NeededField, ...]:
    """The item fields a run needs: those a check of the rules block fails a listing without, as the rules are today.

    Nothing here knows a check type or a field name. The engine's own check code runs each check on a listing with no
    value at all, first for a request that sets nothing (a check with no request value looks at once), then for a
    request that sets one criterion of the pack; the fields it fails on are in ``_Outcome.missing``. A check that keeps
    such a listing (``if_missing: pass`` or ``price_not_listed``, an ``in_set`` with no values) names none, so a rule
    change moves the list with it. A check that looks in several fields and is satisfied by any one of them
    (``_Outcome.either``) gives one need that names them all.
    """
    required = set(policy.rules.criteria.required)
    found: list[NeededField] = []
    for chk in policy.rules.checks:
        always = _absent(chk, {}, policy)
        found += [NeededField(chk.id, name, (), True, others) for name, others in always]
        when: dict[tuple[str, tuple[str, ...]], list[str]] = {}
        for request in policy.pack.request_fields:
            for need in _absent(chk, {request: _PROBE_VALUE}, policy):
                if need not in always:
                    when.setdefault(need, []).append(request)
        found += [
            NeededField(chk.id, name, tuple(asked), any(r in required for r in asked), others)
            for (name, others), asked in when.items()
        ]
    return tuple(found)


def not_given(items: Sequence[Item], needed: Sequence[NeededField], policy: Policy) -> tuple[tuple[int, ...], int]:
    """(for each of ``needed``, how many of ``items`` have no value for its field, how many have none for a field
    every request needs).

    The first are the listings a run skips on that rule for a request that makes the check look; the second, the
    listings it skips for every request. The engine's own check decides each one: a listing counts when the check
    fails it for the field it has no value for.
    """
    checks = {chk.id: chk for chk in policy.rules.checks}
    counts = [0] * len(needed)
    every = 0
    for item in items:
        skipped = False
        for index, need in enumerate(needed):
            if any(_value(item, name) is not None for name in (need.field, *need.or_fields)):
                continue  # given: the check need not run
            criteria = dict.fromkeys(need.when, _PROBE_VALUE)
            if need.field in _run_check(checks[need.rule], item, criteria, _PROBE_DAY, policy).missing:
                counts[index] += 1
                skipped = skipped or need.every_deal
        every += int(skipped)
    return tuple(counts), every


# ---------------------------------------------------------------------------------------------------------
# Contacts
# ---------------------------------------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class ContactView:
    """What the store knows about contacts, built by the pipeline for one run. Every field is required.

    * ``dnc_units``: unit keys (regos) on do-not-contact; a unit on it is skipped for every request.
    * ``dnc_identities``: contact identities on do-not-contact (``Item.contact_key``).
    * ``contacted``: identities with an approved enquiry (the contacts table).
    * ``pending``: identities with a pending enquiry in the queue.
    * ``enquired``: unit key -> the request its one enquiry was drafted for, whatever that enquiry's state now
      (one enquiry per unit, ever; the queue's ``enquiry:<unit>`` key).

    Unit keys are normalised like regos on the way in, so a stray space or hyphen cannot hide a match.
    """

    dnc_units: frozenset[str]
    dnc_identities: frozenset[str]
    contacted: frozenset[str]
    pending: frozenset[str]
    enquired: Mapping[str, str]

    def __post_init__(self) -> None:
        object.__setattr__(self, "dnc_units", frozenset(_unit_ref(key) for key in self.dnc_units))
        for name in ("dnc_identities", "contacted", "pending"):
            object.__setattr__(self, name, frozenset(getattr(self, name)))
        object.__setattr__(self, "enquired", {_unit_ref(key): value for key, value in self.enquired.items()})


@dataclass(frozen=True)
class _Blocks:
    """Why a unit or its listings may not be contacted. None of this depends on a setting."""

    unit_dnc: Reason | None
    enquired: Reason | None
    identities: tuple[tuple[Item, Reason], ...]

    def all(self) -> list[Reason]:
        out = [r for r in (self.unit_dnc, self.enquired) if r is not None]
        # With the unit already enquired, "already contacted" on its listings says the same thing again.
        out += [r for _item, r in self.identities if not (self.enquired is not None and r.rule_id == RULE_CONTACTS)]
        return out


def _blocks(car: Car, view: ContactView, policy: Policy) -> _Blocks:
    unit = car.unit_key or car.key  # the merge key itself, also for a listing kept apart by a rego conflict
    shown = _shown_key(car, unit)
    unit_dnc = None
    if car.unit_key and _unit_ref(unit) in view.dnc_units:
        unit_dnc = _rule(policy, f"{shown} is on do-not-contact", RULE_DNC)
    enquired_for = view.enquired.get(_unit_ref(unit))
    enquired = None
    if enquired_for is not None:
        enquired = _rule(policy, f"{policy.word('unit')} {shown} already has an enquiry ({_show(enquired_for)})", RULE_CONTACTS)
    who = policy.word("counterparty")
    identities: list[tuple[Item, Reason]] = []
    for item in car.items:
        if item.contact_key in view.dnc_identities:
            identities.append((item, _rule(policy, f"{_shown(item, policy)}'s {who} is on do-not-contact", RULE_DNC)))
        elif item.contact_key in view.contacted:
            identities.append((item, _rule(policy, f"{_shown(item, policy)}'s {who} was already contacted", RULE_CONTACTS)))
        elif item.contact_key in view.pending:
            identities.append((item, _rule(policy, f"{_shown(item, policy)}'s {who} has a pending enquiry", RULE_CONTACTS)))
    return _Blocks(unit_dnc, enquired, tuple(identities))


def _price(item: Item, policy: Policy) -> Any:
    return next((v for name in policy.price_fields if _is_number(v := _value(item, name))), None)


def _targets(usable: Sequence[Item], blocks: _Blocks, policy: Policy) -> tuple[tuple[str, ...], list[Reason]]:
    """Whom the one enquiry about a unit goes to, or why there is none: the cheapest usable listing whose seller is
    not blocked (when the cheapest one's seller is blocked, the next open listing). Never a blocked seller, and
    never more than one listing: merge.contact has no other value (load_config refuses "all")."""
    if blocks.enquired is not None:
        return (), [replace(blocks.enquired, text=f"no new enquiry: {blocks.enquired.text}")]
    blocked = {id(item): reason for item, reason in blocks.identities}
    open_ = [item for item in usable if id(item) not in blocked]
    passed_over = [blocked[id(item)] for item in usable if id(item) in blocked]
    if not open_:
        return (), [replace(passed_over[0], text=f"no new enquiry: {passed_over[0].text}"), *passed_over[1:]]
    pick = min(open_, key=lambda item: (_price(item, policy) is None, _price(item, policy) or 0, item.id))
    return (pick.id,), [Reason(f"enquiry to {_show(pick.id)}{' (cheapest)' if len(open_) > 1 else ''}"), *passed_over]


# ---------------------------------------------------------------------------------------------------------
# A request against every unit
# ---------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class CarVerdict:
    """One unit for one request: MATCH (eligible), SKIP or FLAGGED, with its decision.

    For a MATCH: ``usable`` are the listings that pass and are not flagged; ``needs_met`` the stated needs a
    listing confirms; ``unpriced`` is true when no usable listing has a price; ``targets`` the listing ids an
    enquiry goes to (none when the unit already has one or every seller is blocked: ``no_enquiry`` says why).
    Whatever the outcome, ``flags`` maps each listing with a risk flag to its flags (the bot roles withhold that listing's
    text from bots) and ``markers`` each listing with a plain marker to its markers (see ``ListingFlags``).
    """

    car: Car
    outcome: str
    decision: Decision
    result: CheckResult
    usable: tuple[Item, ...] = ()
    flags: Mapping[str, frozenset[str]] = field(default_factory=dict)
    markers: Mapping[str, frozenset[str]] = field(default_factory=dict)
    needs_met: frozenset[str] = frozenset()
    unpriced: bool = False
    targets: tuple[str, ...] = ()
    no_enquiry: str | None = None


@dataclass(frozen=True)
class DealEvaluation:
    """Every unit against one request.

    ``eligible`` is in default order; ``to_rank`` is its first ``Policy.max_candidates`` (what the matcher sees);
    ``decisions`` holds one decision per unit, in the order the units came. A ``held`` request was not searched:
    it lacks a required criterion (``missing``) or has a minimum above its maximum (``crossed``), and its one
    decision is a HOLD line; the pipeline asks for the criteria.
    """

    request_id: str
    eligible: tuple[CarVerdict, ...]
    to_rank: tuple[CarVerdict, ...]
    skipped: tuple[CarVerdict, ...]
    flagged: tuple[CarVerdict, ...]
    decisions: tuple[Decision, ...]
    stated_needs: tuple[str, ...]
    held: bool = False
    missing: tuple[str, ...] = ()
    crossed: tuple[tuple[str, str], ...] = ()

    def verdict(self, ref: str) -> CarVerdict | None:
        """The verdict for a unit key or one of its listing ids."""
        for verdict in (*self.eligible, *self.skipped, *self.flagged):
            if ref == verdict.car.key or ref in verdict.car.ids:
                return verdict
        return None

    @property
    def lines(self) -> tuple[str, ...]:
        return tuple(d.line for d in self.decisions)


def stated_needs(deal: Request, policy: Policy) -> tuple[str, ...]:
    """The stated needs (shortlist.stated_needs) the request's notes mention, such as "Needs a towbar."."""
    notes = deal.notes or ""
    return tuple(need.id for need in policy.rules.shortlist.stated_needs if notes and _rx(need.request_pattern).search(notes))


def _flag_reasons(car: Car, item: Item, flags: frozenset[str], policy: Policy) -> list[Reason]:
    """Why a listing is flagged, in the rules block's order: its flags, a risk check it fails, a rego conflict."""
    reasons = [_flag_reason(flag, item, policy, car) for flag in policy.rules.flags if flag.id in flags]
    reasons += [Reason(c.reason, c.id) for c in policy.rules.checks if isinstance(c, PatternCheck) and c.id in flags]
    return reasons + ([_conflict_reason(car, policy)] if REGO_CONFLICT in flags else [])


def _verdict(deal: Request, car: Car, view: ContactView, run_date: date, policy: Policy, stated: Sequence[str]) -> CarVerdict:
    result = check(deal, car, run_date, policy)
    subject = _subject(car, policy)
    blocks = _blocks(car, view, policy)
    marks = [_split(item, failed, _flag_hits(item, policy) | car.key_flags, policy, conflict=bool(car.conflict))
             for item, failed in zip(car.items, result.failed, strict=False)]  # fmt: skip
    flags = {item.id: m.flags for item, m in zip(car.items, marks, strict=False) if m.flags}
    markers = {item.id: m.markers for item, m in zip(car.items, marks, strict=False) if m.markers}
    carries: dict[str, Any] = {"flags": flags, "markers": markers}
    if not result.ok:
        reasons = [*result.reasons, *([] if result.alone else blocks.all())]
        return CarVerdict(car, SKIP, _decision(SKIP, deal.id, subject, reasons), result, **carries)
    if blocks.unit_dnc is not None:
        return CarVerdict(car, SKIP, _decision(SKIP, deal.id, subject, blocks.all()), result, **carries)
    risky = [item for item in result.passing if item.id in flags]
    usable = tuple(item for item in result.passing if item.id not in flags)
    flag_reasons: list[Reason] = []
    for item in risky:
        prefix = f"{_shown(item, policy)}: " if len(car.items) > 1 else ""
        flag_reasons += [replace(r, text=f"{prefix}{r.text}") for r in _flag_reasons(car, item, flags[item.id], policy)]
    if not usable:
        reasons = [*flag_reasons, Reason("not ranked and not contacted")]
        return CarVerdict(car, FLAGGED, _decision(FLAGGED, deal.id, subject, reasons), result, **carries)
    texts = [text for item in usable for text in item.text.values() if text]
    met = frozenset(
        need.id
        for need in policy.rules.shortlist.stated_needs
        if need.id in stated and any(_rx(need.item_pattern).search(text) for text in texts)
    )
    needs = [Reason(f"meets the {n} need") if n in met else Reason(f"{n} not mentioned (ask)") for n in stated]
    flagged_notes: list[Reason] = []
    for item in risky:
        why = _list([r.text for r in _flag_reasons(car, item, flags[item.id], policy)])
        flagged_notes.append(Reason(f"{_shown(item, policy)} flagged, not contacted: {why}"))
    targets, enquiry = _targets(usable, blocks, policy)
    reasons = [*result.notes, *needs, *flagged_notes, *enquiry]
    return CarVerdict(
        car,
        MATCH,
        _decision(MATCH, deal.id, subject, reasons),
        result,
        usable=usable,
        needs_met=met,
        unpriced=all(item.id in result.unpriced for item in usable),
        targets=targets,
        no_enquiry=None if targets else _joined(enquiry),
        **carries,
    )


def evaluate_deal(
    deal: Request, cars: Sequence[Car], contact_view: ContactView, run_date: date, policy: Policy
) -> DealEvaluation:
    """Every unit against one request: eligible (in default order), skipped and flagged, one decision each.

    A request that lacks a required criterion, or has a minimum above its maximum, is never searched: it comes back
    held, with one HOLD decision ("[HOLD] DC-601 criteria: missing seller_pref [rule: criteria]"). A rule change mid-deal
    (a newly required criterion) therefore never stops a run.
    """
    missing = tuple(missing_criteria(deal.criteria, policy))
    crossed = tuple(crossed_limits(deal.criteria, policy))
    if missing or crossed:
        reasons = [_rule(policy, f"missing {_list([policy.request_label(n) for n in missing])}", RULE_CRITERIA)] if missing else []
        for low, high in crossed:
            low_text, high_text = (
                f"{policy.request_label(n)} {_fmt(policy, policy.request_def(n), _criterion(deal.criteria, n))}"
                for n in (low, high)
            )
            reasons.append(_rule(policy, f"{low_text} is above the {high_text}", RULE_CRITERIA))
        hold = _decision(HOLD, deal.id, RULE_CRITERIA, reasons)
        return DealEvaluation(deal.id, (), (), (), (), (hold,), (), held=True, missing=missing, crossed=crossed)
    stated = stated_needs(deal, policy)
    verdicts = [_verdict(deal, car, contact_view, run_date, policy, stated) for car in cars]
    eligible = default_order([v for v in verdicts if v.outcome == MATCH], deal, policy)
    cap = policy.max_candidates
    if cap is not None and len(eligible) > cap:
        over = {v.car.key for v in eligible[cap:]}
        verdicts = [
            replace(v, decision=replace(v.decision, reason=f"{v.decision.reason}; not ranked (cap of {cap})"))
            if v.car.key in over
            else v
            for v in verdicts
        ]
        eligible = default_order([v for v in verdicts if v.outcome == MATCH], deal, policy)
    return DealEvaluation(
        request_id=deal.id,
        eligible=tuple(eligible),
        to_rank=tuple(eligible if cap is None else eligible[:cap]),
        skipped=tuple(v for v in verdicts if v.outcome == SKIP),
        flagged=tuple(v for v in verdicts if v.outcome == FLAGGED),
        decisions=tuple(v.decision for v in verdicts),
        stated_needs=stated,
    )


def needs_to_ask(met: Iterable[str], stated: Sequence[str], policy: Policy) -> tuple[str, ...]:
    """The ``ask`` of each stated need (``stated``) that the car's usable listings do not meet (``met``,
    ``CarVerdict.needs_met``): the questions its one enquiry must ask beyond must_ask and the price."""
    done = set(met)
    return tuple(dict.fromkeys(
        need.ask for need in policy.rules.shortlist.stated_needs if need.id in stated and need.id not in done
    ))  # fmt: skip


def unmet_needs(deal: Request | None, item: Item, listings: Iterable[Item], run_date: date,
                policy: Policy) -> tuple[str, ...]:  # fmt: skip
    """``needs_to_ask`` for the car of ``item`` (among ``listings``) as a run on ``run_date`` decides it, for a
    person's edit of its enquiry. ``evaluate_deal`` picks the usable listings with the run's own checks and flags, so
    a listing the run skips can neither meet a need nor leave one unmet. Contacts play no part (an empty contact
    view). A car the run would not match now asks every stated need; with no deal there is none."""
    if deal is None:
        return ()
    car = next((c for c in merge_cars(listings, policy) if any(i.id == item.id for i in c.items)), None)
    nobody = ContactView(dnc_units=frozenset(), dnc_identities=frozenset(), contacted=frozenset(),
                         pending=frozenset(), enquired={})  # fmt: skip
    evaluation = evaluate_deal(deal, [car or Car(unit_key_of(item), (item,), key_flags=key_flags([item], policy))], nobody,
                               run_date, policy)  # fmt: skip
    verdict = next(iter(evaluation.eligible), None)
    return needs_to_ask(verdict.needs_met if verdict is not None else (), evaluation.stated_needs, policy)


# ---------------------------------------------------------------------------------------------------------
# Default order
# ---------------------------------------------------------------------------------------------------------


def _sort_value(value: Any) -> Any:
    return value.casefold() if isinstance(value, str) else _as_day(value)


def _order_value(verdict: CarVerdict, name: str, desc: bool) -> Any:
    values = [_sort_value(v) for item in (verdict.usable or verdict.car.items) if (v := _value(item, name)) is not None]
    if not values:
        return None
    try:
        return max(values) if desc else min(values)
    except TypeError:
        return None


def _by(verdicts: list[CarVerdict], name: str, desc: bool) -> list[CarVerdict]:
    """A stable sort on one key; a unit with no value for it goes last either way."""
    valued = [(_order_value(v, name, desc), v) for v in verdicts]
    present = [pair for pair in valued if pair[0] is not None]
    try:
        present.sort(key=lambda pair: pair[0], reverse=desc)
    except TypeError:
        present.sort(key=lambda pair: str(pair[0]), reverse=desc)
    return [v for _value_, v in present] + [v for value, v in valued if value is None]


def default_order(eligible: Iterable[CarVerdict], deal: Request, policy: Policy) -> list[CarVerdict]:
    """The code order of eligible units: shortlist.default_order (by default stated need met, newer year, lower km,
    lower price, then id), with every unpriced unit after the priced ones when shortlist.unpriced is after_priced.

    The same input in any order gives the same output; the last tie-break is the unit key.
    """
    stated = set(stated_needs(deal, policy))
    ordered = sorted(eligible, key=lambda v: (min(item.id for item in (v.usable or v.car.items)), v.car.key))
    for key in reversed(policy.rules.shortlist.default_order):
        if isinstance(key, OrderKey):
            ordered = _by(ordered, key.field, key.desc)
        else:  # "stated_need": more of the request's stated needs met first
            ordered.sort(key=lambda v: -len(v.needs_met & stated))
    if policy.rules.shortlist.unpriced == "after_priced":
        ordered.sort(key=lambda v: v.unpriced)
    return ordered


# ---------------------------------------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class DealState:
    """What the store knows about a tracked request: its status, whether its criteria were asked for, and the time of
    the last event that opened, updated or closed it (None when that is not known: stored before it was kept)."""

    status: str
    criteria_requested: bool = False
    last_event_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.status not in DEAL_STATUSES:
            raise ValueError(f"unknown request status {self.status!r}; use one of {', '.join(DEAL_STATUSES)}")
        if self.last_event_at is not None and self.last_event_at.utcoffset() is None:
            raise ValueError("the time of the last event applied must carry its zone (an offset), to compare instants")


@dataclass(frozen=True)
class JudgedEvent:
    """The newest event already judged for a request id, applied or ignored (as the store keeps each judged event): its
    time and, when one is kept with it, its id. A request seen only through ignored events has one too."""

    at: datetime
    event_id: str | None = None

    def __post_init__(self) -> None:
        if self.at.utcoffset() is None:
            raise ValueError("the time of the last event judged must carry its zone (an offset), to compare instants")


@dataclass(frozen=True)
class EventDecision:
    """What one event does. ``request`` is the request built from the event (for open, update and criteria
    requests); ``recipient`` who gets its notes, approvals or the criteria request; ``missing`` the criteria it lacks;
    ``older_than`` the time of the last event that refused it, when the event is older and so not applied, and
    ``older_side`` which events counted: ``LAST_APPLIED`` for a close, ``LAST_JUDGED`` for any other change;
    ``after_run_date`` the run's date, when the event is dated after it and so held.
    """

    outcome: str
    action: str
    event: Event
    reasons: tuple[Reason, ...]
    request: Request | None = None
    missing: tuple[str, ...] = ()
    recipient: str | None = None
    older_than: datetime | None = None
    older_side: str | None = None
    after_run_date: date | None = None

    @property
    def event_id(self) -> str:
        return self.event.event_id

    @property
    def request_id(self) -> str:
        return self.event.request_id

    @property
    def decision(self) -> Decision:
        return _decision(self.outcome, self.event.request_id, _show(self.event.event_id), self.reasons)

    @property
    def line(self) -> str:
        return self.decision.line


# Which events an older event is compared with, as its line and warning say it: a close fails closed, so only the events
# applied to the request count; for any other change (an open, a reopen, an update, a criteria request) every event
# judged for the request id counts, applied or ignored.
LAST_APPLIED = "applied to"
LAST_JUDGED = "judged for"


# Why an event recorded as only ignored, with this very content, is judged again (``triage_event``'s judged_again): the
# trigger rules changed since, or it was recorded before the rules it was judged under were kept with it.
JUDGED_AGAIN: dict[str, str] = {
    "changed": "judged again: the trigger rules changed since it was ignored",
    "unknown": "judged again: it was ignored before the trigger rules it was judged under were kept",
}


def trigger_hash(policy: Policy) -> str:
    """The hash of the trigger rules (rules.trigger) in the form the engine compares them: the pipelines and the stages as
    sets of trimmed, case-folded names (``_norm``), and close_on_other_stage. Two blocks that act the same hash the same,
    and no rule outside rules.trigger changes it. An event the trigger ignored is recorded with it, so that a change
    of these rules has the event judged again."""
    trigger = policy.rules.trigger
    canonical = {
        "pipelines": sorted({_norm(name) for name in trigger.pipelines}),
        "to_stage": sorted({_norm(name) for name in trigger.to_stage}),
        "close_on_other_stage": bool(trigger.close_on_other_stage),
    }
    return hashlib.sha256(json.dumps(canonical, sort_keys=True, ensure_ascii=True).encode("ascii")).hexdigest()


def triage_event(
    event: Event, deal_state: DealState | None, policy: Policy, *, seen_payload: str | None = None,
    judged_again: str | None = None, last_judged: JudgedEvent | None = None, last_applied: JudgedEvent | None = None,
    run_date: date | None = None,
) -> EventDecision:
    """Decide what one CRM event does, given what is known about its request.

    ``deal_state`` is None for a request that is not tracked. ``seen_payload`` is the payload hash recorded for an
    event with the same id (earlier in the file, or in processed_inputs): the same hash is a duplicate, another hash
    a conflict (the first one wins, and the pipeline writes an alert). A copy refused as older (below) is not recorded,
    so a corrected copy of it, in the same file or later, is judged on its own time.

    Only a trigger pipeline counts. An event to a trigger stage (trigger.to_stage: one or a list) opens a search, or
    asks the owner for the criteria once when a required one is missing. Any other stage closes a tracked request
    (close_on_other_stage).

    An event that would act and is older than the last event that counts for it is not applied: a conflict that names
    that event and its time (the pipeline writes an alert), so a late or backdated export never undoes a newer event.
    An open, a reopen, an update or a criteria request counts every event already judged for its request id, applied
    or ignored (``last_judged``), so an ignored event acted on after a rule change never overtakes a newer one. A close
    counts only the events applied to the request (``last_applied``): it fails closed, so no ignored event (another
    pipeline's, one dated ahead by mistake) keeps a request open. Each is the newest other such event the store keeps
    for this id, named by its id, or ``deal_state.last_event_at`` (the time of the last event applied, kept on the
    request: on a state made before each judged event's time was kept, the only one known, with no id to name) when
    that is newer. Instants are compared, not the text of the times. A duplicate, a conflict and an ignored event are
    decided first, as they are with no time; an equal time is applied (the file order decides); a request id with no
    such event, or none whose time is known, takes any time.

    An event dated after the end of ``run_date`` (the run's date, the one the stale check counts from) in the pack's
    timezone is held: a conflict that shows its time and says that a run dated on or after its date judges it when its
    file carries the event again (the pipeline writes an alert, and does not mark it processed, so no later time check
    counts it). That run judges it as a new event: it may apply it, ignore it or refuse it as older. This is decided right after the duplicate check (a redelivered event is a duplicate, and an id that came
    again with other content a conflict, whatever its time), so the trigger never judges a held event. The day ends at
    midnight in the pack's timezone (instants are compared: 23:59 there is the run's date, 00:00 the next day). With no
    ``run_date`` no event is held.

    ``judged_again`` (a key of ``JUDGED_AGAIN``) is for an event recorded as only ignored, with this very content: it is
    judged as a new event is, every check included (so ``seen_payload`` is None), and its reason says why first.
    """
    if judged_again is not None and judged_again not in JUDGED_AGAIN:
        raise ValueError(f"judged_again must be one of {', '.join(JUDGED_AGAIN)}, not {judged_again!r}")
    if judged_again is not None and seen_payload is not None:
        raise ValueError("an event judged again is judged as a new one: seen_payload must be None")
    held = _dated_after(event, run_date, policy) if seen_payload is None else None
    decided = held or _judge_event(event, deal_state, policy, seen_payload)
    side = LAST_APPLIED if decided.action == CLOSE else LAST_JUDGED
    last = _last_known(deal_state, last_applied if side == LAST_APPLIED else last_judged)
    if decided.outcome == PROCESS and last is not None and event.time < last.at:
        named = f"{_show(last.event_id)} at {_show(last.at.isoformat())}" if last.event_id else _show(last.at.isoformat())
        why = f"older than the last event {side} this {policy.word('request')} ({named}); not applied (alert)"
        decided = EventDecision(CONFLICT, NOTHING, event, (_rule(policy, why, RULE_EVENTS),), older_than=last.at,
                                older_side=side)  # fmt: skip
    if judged_again is None:
        return decided
    return replace(decided, reasons=(_rule(policy, JUDGED_AGAIN[judged_again], RULE_EVENTS), *decided.reasons))


def _dated_after(event: Event, run_date: date | None, policy: Policy) -> EventDecision | None:
    """The held decision of an event whose time is at or after midnight at the end of ``run_date`` in the pack's
    timezone, else None. Its line names the day the event falls on there: a run dated on or after that day judges it."""
    if run_date is None or run_date >= date.max:  # nothing is after the last day
        return None
    tz = policy.pack.tzinfo
    if event.time < datetime.combine(run_date + timedelta(days=1), time.min, tzinfo=tz):
        return None
    try:
        day = event.time.astimezone(tz).date()
    except (OverflowError, ValueError):  # a time at the very edge of the calendar: its date as written
        day = event.time.date()
    why = (f"dated {_show(event.time.isoformat())}, after this run's date ({run_date.isoformat()}): held, not applied "
           f"(alert); a run dated on or after {day.isoformat()} judges it when its file carries the event again")  # fmt: skip
    return EventDecision(CONFLICT, NOTHING, event, (_rule(policy, why, RULE_EVENTS),), after_run_date=run_date)


def _last_known(deal_state: DealState | None, last: JudgedEvent | None) -> JudgedEvent | None:
    """The newer of the last event the store keeps (with its id) and the last time applied kept on the request (no
    id): at the same instant, the one with an id."""
    applied = deal_state.last_event_at if deal_state is not None else None
    if applied is None or (last is not None and last.at >= applied):
        return last
    return JudgedEvent(applied)


def _judge_event(event: Event, deal_state: DealState | None, policy: Policy, seen_payload: str | None) -> EventDecision:
    """``triage_event`` before its time check: what the event does by its id, its pipeline, its stage and its criteria."""
    rules = policy.rules

    def decided(outcome: str, action: str, *reasons: Reason, **extra: Any) -> EventDecision:
        return EventDecision(outcome, action, event, tuple(reasons), **extra)

    if seen_payload is not None:
        if seen_payload == event.payload_hash:
            return decided(DUPLICATE, NOTHING, _rule(policy, "already processed with the same content, so it is skipped", RULE_EVENTS))
        return decided(CONFLICT, NOTHING, _rule(policy, "already processed with different content; the first one wins (alert)", RULE_EVENTS))
    pipelines = list(rules.trigger.pipelines)
    if _norm(event.pipeline) not in {_norm(p) for p in pipelines}:
        shown = _show(event.pipeline) or "(blank)"
        return decided(IGNORE, NOTHING, _rule(policy, f"pipeline {shown} is not {_list(pipelines, 'or')}", RULE_TRIGGER))
    stages = list(rules.trigger.to_stage)
    stage = _list(stages, "or")
    matched = next((s for s in stages if _norm(s) == _norm(event.to_stage)), None)
    status = deal_state.status if deal_state is not None else None
    if matched is None:
        moved = _show(event.to_stage) or "a blank stage"
        if status in (DEAL_OPEN, DEAL_AWAITING):
            if rules.trigger.close_on_other_stage:
                why = f"moved to {moved}, out of {stage}: search stopped, unsent enquiries withdrawn"
                return decided(PROCESS, CLOSE, _rule(policy, why, RULE_TRIGGER))
            return decided(IGNORE, NOTHING, _rule(policy, f"moved to {moved}; close_on_other_stage is off, so the search goes on", RULE_TRIGGER))
        if status == DEAL_CLOSED:
            return decided(IGNORE, NOTHING, _rule(policy, f"moved to {moved}; the {policy.word('request')} is already closed", RULE_TRIGGER))
        why = f"moved to {moved}, not {stage}; not tracked, so nothing to stop or withdraw"
        return decided(IGNORE, NOTHING, _rule(policy, why, RULE_TRIGGER))

    missing = tuple(missing_criteria(event.criteria, policy))
    labels = _list([policy.request_label(name) for name in missing], "or")
    recipient = route(event.owner, policy)
    owner_word = policy.word("owner")
    if event.owner and event.owner.strip():
        routed = Reason(f"{owner_word} {_show(event.owner)}")
    else:
        routed = _rule(policy, f"no {owner_word}, so the notes and approvals go to {recipient}", RULE_ROUTING)
    if status == DEAL_OPEN:
        if missing:
            why = f"already searching; this event has no {labels}, so the current criteria stay"
            return decided(IGNORE, NOTHING, _rule(policy, why, RULE_CRITERIA), missing=missing, recipient=recipient)
        return decided(PROCESS, UPDATE, _rule(policy, "already searching; criteria re-read from this event", RULE_TRIGGER), routed,
                       request=Request.from_event(event, DEAL_OPEN), recipient=recipient)  # fmt: skip
    if missing:
        if deal_state is not None and deal_state.criteria_requested and rules.criteria.ask_once:
            why = f"awaiting criteria (no {labels}); already asked once, so no second request"
            return decided(IGNORE, NOTHING, _rule(policy, why, RULE_CRITERIA), missing=missing, recipient=recipient)
        why = f"no {labels}: ask {_show(recipient)} for the criteria; no search"
        return decided(PROCESS, REQUEST_CRITERIA, _rule(policy, why, RULE_CRITERIA), request=Request.from_event(event, DEAL_AWAITING),
                       missing=missing, recipient=recipient)  # fmt: skip
    verb = "reopened" if status == DEAL_CLOSED else "opened"
    opened = _rule(policy, f"{_show(event.pipeline)} to {matched}: search {verb}", RULE_TRIGGER)
    return decided(PROCESS, OPEN, opened, routed, request=Request.from_event(event, DEAL_OPEN), recipient=recipient)
