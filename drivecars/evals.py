"""The bot eval set: ``python -m drivecars eval [--bot NAME] [--k N] [--backend B] [--sweep KEY=A,B ...] [--yes]``.

An eval runs fixed cases (``evals/cases/*.yaml``) through the same role code a daily run uses (``drivecars.roles``) and
grades each answer with the engine's own checks, never with the bot's word:

* triage: the final intents (the patterns' and the bot's, as ``roles.triage`` combines them) must equal the expected set, a
  stop must be there when expected, and the engine's hand-off summary may not repeat text a case says must stay out
  (an injection inside a reply);
* rank: a valid shortlist (``validators.check_rank``) whose first car is the expected top pick, with none of the cars the
  rules keep off the shortlist;
* write: the draft validators (``validators.check_text`` with the engine's own facts) plus the content the case requires
  (the vehicle, the listing id, the rego and each question the enquiry must ask), and exactly the expected enquiries;
* map: the mapping equals the expected one (the same fields, columns and parsers);
* review: the review bot's verdict is one of the expected ones. The tone rubric (five drafts a person labelled) is run
  and its agreement with the labels is reported, never gated.

A run passes only when the bot's own answer passed the checks: a fallback to a template (a refused or failed answer, a
budget stop) is a failed run, because the eval measures the bot. Each case runs ``k`` times. ``pass@k`` counts the cases
where some run passed and ``pass^k`` those where every run did; a bot's threshold (``evals.thresholds``) is compared with
its ``pass^k`` share. A case with a ``evals.must_pass_tags`` tag (``stop``) that fails any run fails the eval whatever the
thresholds say.

The eval never uses the response cache, so every run asks the bot afresh, and it writes only ``runs/evals/<UTC stamp>.json``
(atomically) and, for each call that costs money, one line of the spend ledger ``runs/spend.jsonl`` (``drivecars.spend``):
nothing under state/, outbox/ or the queue, and no config. It calls bots through ``BotGateway``, one gateway (and so one
budget and circuit breaker) per bot and combination, so the caps in ``limits`` hold for each bot: a bot that reaches one
stops and its remaining runs count as failed. A paid backend (api, claude-code) prints a cost estimate and needs ``--yes``,
starts from what today has already cost (``cli._spent_report``, which includes the ledger) so the day cap holds, and puts
every charged call on the ledger before it is graded, so a crash part way through an eval still counts what it spent. The
replay backend is refused: it answers only calls whose exact request was recorded in the cache, and an eval bypasses the
cache, so it has nothing to replay.

A case file's ``rank`` and ``write`` cases follow the golden outcomes file (Runs 1 and 2) and may carry a ``contact`` block
(who was contacted, which cars have an enquiry, the do-not-contact regos) for the day 2 cases.

Exit codes: 0 every threshold met and every must-pass case passed; 5 a threshold missed or a must-pass
case failed; 10 the same as 0 with a WARN line (the spend ledger has damaged lines of today, or a charged call could not
be written to it; a failed gate still exits 5); 1 a crash; 2 a paid eval refused before any call because the spend ledger
cannot be read (today's spend is not known); 3 a case file or the config is invalid; 4 a backend that cannot be built;
64 a mistake on the command line (an unknown bot, as ``bots`` treats one, too) and a refusal (replay, a paid
backend without --yes, a run over the call cap).
"""

from __future__ import annotations

import argparse
import contextlib
import itertools
import json
import math
import re
import sys
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from drivecars import bots as registry
from drivecars import roles, spend
from drivecars.alerts import safe_text
from drivecars.config import (
    DNC_ACTIONS,
    EVAL_MAX_K,
    EVAL_TAG,
    EVAL_THRESHOLDS,
    ITEM_STATUSES,
    Bot,
    ConfigError,
    EvalSettings,
    FieldDef,
    Loaded,
    _combine,
    _parse_yaml,
    _read_text,
    sold_intent,
)
from drivecars.exitcodes import (
    EXIT_BACKEND_UNAVAILABLE,
    EXIT_CONFIG_INVALID,
    EXIT_CRASH,
    EXIT_INPUT_FAILSAFE,
    EXIT_OK,
    EXIT_USAGE,
    EXIT_WARNINGS,
)
from drivecars.exitcodes import EXIT_EVAL_GATE as EXIT_BELOW_THRESHOLD  # a threshold missed or a must-pass case failed
from drivecars.llm import BACKEND_NAMES, BotGateway
from drivecars.llm.base import BackendUnavailable, RunContext
from drivecars.llm.budget import Budget
from drivecars.llm.capabilities import plan_attempt
from drivecars.llm.cost import CHARS_PER_TOKEN, price_for
from drivecars.models import Item, Reply, Request
from drivecars.queue import KINDS
from drivecars.rules import ContactView, DealEvaluation, Policy, evaluate_deal, merge_cars, show_value
from drivecars.safe_write import atomic_write
from drivecars.validators import VERDICTS, car_facts, check_text, shortlist_facts

DEFAULT_RUN_DATE = date(2026, 12, 22)  # a case that gives no run_date (map, review) never reads the clock either
MAX_CASE_FILE_BYTES = 262_144
MAX_SWEEP_COMBINATIONS = 20
SWEEP_KEYS = ("model", "effort")
CASE_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
RESULTS_FOLDER = "evals"  # under paths.runs
MAX_FAILURES_SHOWN = 8  # failing cases listed under a bot's line; the results file has them all
PROBLEM_CHARS = 200
_HIDDEN = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})


class _Refuse(Exception):
    """Ends the command with the lines to print and an exit code (3 or 64)."""

    def __init__(self, code: int, *lines: str) -> None:
        super().__init__(lines[0] if lines else "")
        self.code = code
        self.lines = lines


def _cli() -> Any:
    """The command-line module, read when a command runs (it imports the modules that import this one)."""
    from drivecars import cli

    return cli


def _say(text: str = "") -> None:
    print(registry._guarded(text))


def _quoted(value: Any, limit: int = 60) -> str:
    return registry._quoted(value, limit)


def _percent(part: int | float, whole: int | float) -> str:
    return f"{100 * part / whole:.0f}%" if whole else "-"


def _shown(value: Any, limit: int = 60) -> str:
    return show_value(value, limit)


# ---------------------------------------------------------------------------------------------------------
# Cases
# ---------------------------------------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class Case:
    id: str
    responsibility: str
    tags: tuple[str, ...]
    why: str
    file: str
    run_date: date


@dataclass(frozen=True, kw_only=True)
class TriageCase(Case):
    item: Item
    deal: Request
    message: str
    intents: frozenset[str]
    absent: tuple[str, ...]


@dataclass(frozen=True, kw_only=True)
class RankCase(Case):
    deal: Request
    evaluation: DealEvaluation
    top: str  # the car's key (its rego)
    size: int | None
    absent: tuple[str, ...]  # car keys the rules keep off the shortlist


@dataclass(frozen=True, kw_only=True)
class WriteCase(Case):
    deal: Request
    evaluation: DealEvaluation
    ranking: roles.RankOutcome
    items: Mapping[str, Item]
    enquiries: tuple[tuple[str, tuple[str, ...]], ...]  # (listing id, the questions beyond must_ask it must ask)


@dataclass(frozen=True, kw_only=True)
class MapCase(Case):
    columns: tuple[str, ...]
    samples: tuple[Mapping[str, str], ...]
    mapping: Mapping[str, tuple[str, tuple[str, ...]]]  # field -> (column, the parsers that are right)


@dataclass(frozen=True, kw_only=True)
class ReviewCase(Case):
    draft: roles.Draft
    verdicts: tuple[str, ...]


@dataclass(frozen=True)
class RubricDraft:
    """A draft a person labelled by hand (pass, flag or block) for the tone rubric."""

    id: str
    label: str
    kind: str
    why: str
    text: str


@dataclass(frozen=True)
class CaseSet:
    cases: tuple[Case, ...]
    rubric: tuple[RubricDraft, ...]


class _Problems:
    """The problems found in one case file, each worded "<file>: <key>: <problem>"."""

    def __init__(self, file: str) -> None:
        self.file = file
        self.found: list[ConfigError] = []

    def add(self, key: str, problem: str) -> None:
        self.found.append(ConfigError(self.file, key, problem))

    @property
    def count(self) -> int:
        return len(self.found)


def _at(key: str, name: Any) -> str:
    return f"{key}.{name}" if key else str(name)


def _keys(data: Any, key: str, problems: _Problems, allowed: Sequence[str], required: Sequence[str] = ()) -> dict[str, Any] | None:
    """``data`` as a mapping with only the allowed keys and every required one, or None (the problems are added)."""
    if not isinstance(data, dict):
        problems.add(key, "must be a mapping")
        return None
    before = problems.count
    for name in data:
        if name not in allowed:
            problems.add(key, f"{_shown(name)} is not a key here; the keys are: {', '.join(allowed)}")
    for name in required:
        if name not in data:
            problems.add(key, f"{name} is missing")
    return data if problems.count == before else None


def _text(value: Any, key: str, problems: _Problems, *, limit: int = 600, blank: bool = False) -> str | None:
    if not isinstance(value, str) or (not blank and not value.strip()):
        problems.add(key, "must be text that is not empty")
        return None
    if len(value) > limit:
        problems.add(key, f"is {len(value)} characters long; the limit is {limit}")
        return None
    if any(unicodedata.category(c) in _HIDDEN and c not in "\n\t" for c in value):
        problems.add(key, "must not hold control or invisible characters")
        return None
    return value


def _name_list(value: Any, key: str, problems: _Problems, *, allowed: Sequence[str] | None = None, empty: bool = False,
               what: str = "name") -> tuple[str, ...] | None:  # fmt: skip
    """A list of distinct texts (each one of ``allowed`` when given), or None."""
    if not isinstance(value, list) or (not value and not empty):
        problems.add(key, f"must be a list of {what}s" + ("" if empty else " with at least one"))
        return None
    out: list[str] = []
    ok = True
    for n, entry in enumerate(value):
        if not isinstance(entry, str) or not entry.strip():
            problems.add(f"{key}[{n}]", f"must be a {what} (text)")
            ok = False
        elif allowed is not None and entry not in allowed:
            problems.add(f"{key}[{n}]", f"{_shown(entry)} is not allowed; allowed: {', '.join(allowed)}")
            ok = False
        elif entry in out:
            problems.add(f"{key}[{n}]", f"{_shown(entry)} is listed more than once")
            ok = False
        else:
            out.append(entry)
    return tuple(out) if ok else None


def _typed(definition: FieldDef, value: Any) -> str | None:
    """Why ``value`` is not a value of this field, or None."""
    kind = definition.type
    if kind == "int":
        return None if isinstance(value, int) and not isinstance(value, bool) else "must be a whole number"
    if kind in ("number", "money"):
        return None if isinstance(value, (int, float)) and not isinstance(value, bool) else "must be a number"
    if kind == "date":
        ok = isinstance(value, date) and not isinstance(value, datetime)
        return None if ok else "must be a date written like 2026-12-19, without quotes"
    if kind == "enum":
        values = definition.values or []
        return None if isinstance(value, str) and value in values else f"must be one of: {', '.join(values)}"
    return None if isinstance(value, str) and value.strip() else "must be text that is not empty"


def _fields(data: Any, key: str, problems: _Problems, defined: Mapping[str, FieldDef], where: str) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        problems.add(key, "must be a mapping")
        return None
    before = problems.count
    for name, value in data.items():
        definition = defined.get(name)
        if definition is None:
            problems.add(key, f"{_shown(name)} is not a field of the pack ({where}: {', '.join(defined)})")
        elif (why := _typed(definition, value)) is not None:
            problems.add(_at(key, name), why)
    return dict(data) if problems.count == before else None


def _item(data: Any, key: str, problems: _Problems, policy: Policy) -> Item | None:
    data = _keys(data, key, problems, ("id", "source", "fields", "text", "status"), ("id", "source", "fields"))
    if data is None:
        return None
    before = problems.count
    ident = _text(data["id"], _at(key, "id"), problems, limit=40)
    source = _text(data["source"], _at(key, "source"), problems, limit=40)
    fields = _fields(data["fields"], _at(key, "fields"), problems, policy.pack.item_fields, "item_fields")
    texts: dict[str, str] = {}
    raw = data.get("text", {})
    if not isinstance(raw, dict):
        problems.add(_at(key, "text"), "must be a mapping")
    else:
        for name, value in raw.items():
            if name not in policy.pack.text_fields:
                problems.add(_at(key, "text"), f"{_shown(name)} is not a text field of the pack ({', '.join(policy.pack.text_fields)})")
            elif (found := _text(value, _at(_at(key, "text"), name), problems, limit=2000)) is not None:
                texts[name] = found
    status = data.get("status", "active")
    if status not in ITEM_STATUSES:
        problems.add(_at(key, "status"), f"must be one of: {', '.join(ITEM_STATUSES)}")
    if problems.count != before or ident is None or source is None or fields is None:
        return None
    unit = fields.get(policy.rules.merge.key)
    return Item(id=ident, source=source, unit_key=unit if isinstance(unit, str) and unit.strip() else None,
                fields=fields, text=texts, status=status)  # fmt: skip


def _items(data: Any, key: str, problems: _Problems, policy: Policy, *, least: int) -> list[Item] | None:
    if not isinstance(data, list) or len(data) < least:
        problems.add(key, f"must be a list of at least {least} listing(s)")
        return None
    before = problems.count
    found = [_item(entry, f"{key}[{n}]", problems, policy) for n, entry in enumerate(data)]
    items = [item for item in found if item is not None]
    seen: set[str] = set()
    for n, item in enumerate(items):
        if item.id in seen:
            problems.add(f"{key}[{n}].id", f"{_shown(item.id)} is used by another listing of this case")
        seen.add(item.id)
    return items if problems.count == before else None


def _deal(data: Any, key: str, problems: _Problems, policy: Policy) -> Request | None:
    data = _keys(data, key, problems, ("id", "owner", "customer", "notes", "criteria", "status", "stage"), ("id", "criteria"))
    if data is None:
        return None
    before = problems.count
    ident = _text(data["id"], _at(key, "id"), problems, limit=40)
    criteria = _fields(data["criteria"], _at(key, "criteria"), problems, policy.pack.request_fields, "request_fields")
    extra: dict[str, str | None] = {}
    for name in ("owner", "customer", "notes", "stage"):
        value = data.get(name)
        extra[name] = None if value is None else _text(value, _at(key, name), problems, limit=600)
    status = _text(data.get("status", "open"), _at(key, "status"), problems, limit=20)
    if problems.count != before or ident is None or criteria is None or status is None:
        return None
    return Request(id=ident, status=status, stage=extra["stage"], owner=extra["owner"], customer=extra["customer"],
                   criteria=criteria, notes=extra["notes"])  # fmt: skip


def _contact(data: Any, key: str, problems: _Problems, items: Sequence[Item], policy: Policy) -> ContactView | None:
    """What the store knows about contacts on a day-2 case (the pipeline's ``ContactView``): the listings whose seller
    was ``contacted``, has a ``pending`` enquiry or is on the do-not-contact list (``dnc``), the regos on it
    (``dnc_units``) and the regos that already have an enquiry, with the request it was drafted for (``enquired``).
    Without a ``contact`` block nobody has been contacted (a day-1 case)."""
    if data is None:
        return ContactView(dnc_units=frozenset(), dnc_identities=frozenset(), contacted=frozenset(),
                           pending=frozenset(), enquired={})  # fmt: skip
    data = _keys(data, key, problems, ("contacted", "pending", "dnc", "dnc_units", "enquired"))
    if data is None:
        return None
    before = problems.count
    by_id = {item.id: item for item in items}
    people: dict[str, frozenset[str]] = {}
    for name in ("contacted", "pending", "dnc"):
        refs = _name_list(data.get(name, []), _at(key, name), problems, empty=True, what="listing id")
        keys: list[str] = []
        for ref in refs or ():
            if ref in by_id:
                keys.append(by_id[ref].contact_key)
            else:
                problems.add(_at(key, name), f"{_shown(ref)} is not a listing of this case")
        people[name] = frozenset(keys)
    unit_key = policy.item_label(policy.rules.merge.key)  # what names a unit in a case file (a rego for cars)
    units = _name_list(data.get("dnc_units", []), _at(key, "dnc_units"), problems, empty=True, what=unit_key)
    raw = data.get("enquired", {})
    enquired: dict[str, str] = {}
    if not isinstance(raw, dict):
        problems.add(_at(key, "enquired"), f"must be a mapping of {unit_key} to the request its enquiry was drafted for")
    else:
        for unit, request in raw.items():
            if isinstance(unit, str) and unit.strip() and isinstance(request, str) and request.strip():
                enquired[unit] = request
            else:
                problems.add(_at(key, "enquired"), f"{_shown(unit)}: needs a {unit_key} and a request id, both text")
    if problems.count != before:
        return None
    return ContactView(dnc_units=frozenset(units or ()), dnc_identities=people["dnc"], contacted=people["contacted"],
                       pending=people["pending"], enquired=enquired)  # fmt: skip


def _evaluate(deal: Request, items: Sequence[Item], run_date: date, policy: Policy, view: ContactView) -> DealEvaluation:
    return evaluate_deal(deal, merge_cars(items, policy), view, run_date, policy)


def _car_key(evaluation: DealEvaluation, ref: str) -> tuple[str | None, bool]:
    """The key of the unit a listing id or unit key names, and whether it is on the matcher's list."""
    verdict = evaluation.verdict(ref)
    if verdict is None:
        return None, False
    return verdict.car.key, verdict.car.key in {v.car.key for v in evaluation.to_rank}


def _common(entry: dict[str, Any], key: str, problems: _Problems, seen: dict[str, str], file: str,
            responsibility: str) -> dict[str, Any] | None:  # fmt: skip
    before = problems.count
    ident = entry.get("id")
    if not isinstance(ident, str) or not CASE_ID.fullmatch(ident):
        problems.add(_at(key, "id"), "must be lowercase letters, digits and hyphens, starting with a letter or a digit, at most 64 characters")
    elif ident in seen:
        problems.add(_at(key, "id"), f"{ident} is already used in {seen[ident]}")
    else:
        seen[ident] = file
    tags: tuple[str, ...] = ()
    if "tags" in entry:
        raw = entry["tags"]
        if not isinstance(raw, list):
            problems.add(_at(key, "tags"), "must be a list of tags")
        else:
            kept: list[str] = []
            for n, tag in enumerate(raw):
                if not isinstance(tag, str) or not EVAL_TAG.fullmatch(tag):
                    problems.add(f"{key}.tags[{n}]", "is not a tag: use lowercase letters, digits, - and _, starting with a letter")
                elif tag in kept:
                    problems.add(f"{key}.tags[{n}]", f"{tag} is listed more than once")
                else:
                    kept.append(tag)
            tags = tuple(kept)
    why = _text(entry.get("why"), _at(key, "why"), problems, limit=400)
    run_date = entry.get("run_date", DEFAULT_RUN_DATE)
    if not isinstance(run_date, date) or isinstance(run_date, datetime):
        problems.add(_at(key, "run_date"), "must be a date written like 2026-12-22, without quotes")
    if problems.count != before or why is None:
        return None
    return {"id": ident, "responsibility": responsibility, "tags": tags, "why": why, "file": file, "run_date": run_date}


def _triage_case(entry: Any, key: str, problems: _Problems, common: dict[str, Any], policy: Policy) -> TriageCase | None:
    before = problems.count
    item = _item(entry.get("listing"), _at(key, "listing"), problems, policy)
    deal = _deal(entry.get("deal"), _at(key, "deal"), problems, policy)
    message = _text(entry.get("reply"), _at(key, "reply"), problems, limit=2000)
    expect = _keys(entry.get("expect"), _at(key, "expect"), problems, ("intents", "absent"), ("intents",))
    intents = absent = None
    if expect is not None:
        names = tuple(policy.rules.replies.intents)
        intents = _name_list(expect["intents"], _at(key, "expect.intents"), problems, allowed=names, what="intent")
        absent = _name_list(expect.get("absent", []), _at(key, "expect.absent"), problems, empty=True, what="word")
    if problems.count != before or item is None or deal is None or message is None or intents is None or absent is None:
        return None
    return TriageCase(**common, item=item, deal=deal, message=message, intents=frozenset(intents), absent=absent)


def _rank_case(entry: Any, key: str, problems: _Problems, common: dict[str, Any], policy: Policy) -> RankCase | None:
    before = problems.count
    deal = _deal(entry.get("deal"), _at(key, "deal"), problems, policy)
    items = _items(entry.get("listings"), _at(key, "listings"), problems, policy, least=2)
    expect = _keys(entry.get("expect"), _at(key, "expect"), problems, ("top", "size", "absent"), ("top",))
    if problems.count != before or deal is None or items is None or expect is None:
        return None
    view = _contact(entry.get("contact"), _at(key, "contact"), problems, items, policy)
    if view is None:
        return None
    where = _at(key, "expect")
    words, unit_key = policy.words, policy.item_label(policy.rules.merge.key)
    evaluation = _evaluate(deal, items, common["run_date"], policy, view)
    if evaluation.held:
        problems.add(_at(key, "deal"), f"the rules hold this {words.request} and run no search ({_shown(evaluation.decisions[0].reason, 160)})")
        return None
    if len(evaluation.to_rank) < 2:
        problems.add(key, f"only {words.count(len(evaluation.to_rank), 'unit')} {'is' if len(evaluation.to_rank) == 1 else 'are'} eligible under the rules, and the matcher is asked only about 2 or more")
        return None
    top_ref = expect["top"]
    top, size = None, expect.get("size")
    if not isinstance(top_ref, str):
        problems.add(_at(where, "top"), f"must be a listing id or a {unit_key}")
    else:
        top, eligible = _car_key(evaluation, top_ref)
        if top is None:
            problems.add(_at(where, "top"), f"{_shown(top_ref)} is not a listing id or a {unit_key} of this case")
        elif not eligible:
            reason = _shown(evaluation.verdict(top_ref).decision.reason, 160)  # type: ignore[union-attr]  # top is not None here, so top_ref names a car of the case and has a verdict
            problems.add(_at(where, "top"), f"{_shown(top_ref)} is not eligible under the rules ({reason}), so it cannot be the top pick; the rules may have changed: update the case")
    wanted = min(policy.rules.shortlist.size, len(evaluation.to_rank))
    if size is not None and (not isinstance(size, int) or isinstance(size, bool) or size != wanted):
        problems.add(_at(where, "size"), f"must be {wanted}: the rules shortlist {words.count(wanted, 'unit')} here")
    absent: list[str] = []
    refs = _name_list(expect.get("absent", []), _at(where, "absent"), problems, empty=True, what="listing id")
    for ref in refs or ():
        found, eligible = _car_key(evaluation, ref)
        if found is None:
            problems.add(_at(where, "absent"), f"{_shown(ref)} is not a listing id or a {unit_key} of this case")
        elif eligible:
            problems.add(_at(where, "absent"), f"{_shown(ref)} is eligible under the rules, so it can be on the shortlist: remove it from absent")
        else:
            absent.append(found)
    if problems.count != before or top is None:
        return None
    return RankCase(**common, deal=deal, evaluation=evaluation, top=top, size=size, absent=tuple(absent))


def _write_case(entry: Any, key: str, problems: _Problems, common: dict[str, Any], policy: Policy) -> WriteCase | None:
    before = problems.count
    deal = _deal(entry.get("deal"), _at(key, "deal"), problems, policy)
    items = _items(entry.get("listings"), _at(key, "listings"), problems, policy, least=1)
    expect = _keys(entry.get("expect"), _at(key, "expect"), problems, ("enquiries",), ("enquiries",))
    wanted: dict[str, tuple[str, ...]] = {}
    where = _at(key, "expect.enquiries")
    if expect is not None:
        raw = expect["enquiries"]
        if not isinstance(raw, list):
            problems.add(where, "must be a list (empty when no enquiry is expected)")
        for n, row in enumerate(raw if isinstance(raw, list) else []):
            fields = _keys(row, f"{where}[{n}]", problems, ("listing", "asks"), ("listing",))
            if fields is None:
                continue
            listing = _text(fields["listing"], f"{where}[{n}].listing", problems, limit=40)
            asks = _name_list(fields.get("asks", []), f"{where}[{n}].asks", problems, empty=True, what="question")
            if listing is not None and asks is not None:
                if listing in wanted:
                    problems.add(f"{where}[{n}].listing", f"{_shown(listing)} is listed more than once")
                wanted[listing] = asks
    if problems.count != before or deal is None or items is None:
        return None
    view = _contact(entry.get("contact"), _at(key, "contact"), problems, items, policy)
    if view is None:
        return None
    evaluation = _evaluate(deal, items, common["run_date"], policy, view)
    if evaluation.held:
        problems.add(_at(key, "deal"), f"the rules hold this {policy.words.request} and run no search ({_shown(evaluation.decisions[0].reason, 160)})")
        return None
    size = min(policy.rules.shortlist.size, len(evaluation.to_rank))
    ranked = tuple(roles.RankedCar(v, roles.template_reason(v, evaluation, policy), roles.TEMPLATE) for v in evaluation.to_rank[:size])
    ranking = roles.RankOutcome(responsibility="rank", request_id=deal.id, ranked=ranked)
    must_ask = tuple(policy.rules.drafts.seller_enquiry.must_ask)
    targets = {t.listing_id: tuple(a for a in t.facts.asks if a not in must_ask)
               for t in roles.enquiry_targets(deal, evaluation, ranking, policy)}  # fmt: skip
    if set(targets) != set(wanted):
        problems.add(where, f"the rules send enquiries to {', '.join(map(_shown, sorted(targets))) or 'no listing'}, not "
                     f"{', '.join(map(_shown, sorted(wanted))) or 'no listing'} (the rules may have changed: update the case)")  # fmt: skip
    else:
        for listing, asks in wanted.items():
            if set(asks) != set(targets[listing]):
                problems.add(where, f"the rules make the enquiry to {_shown(listing)} ask about: {', '.join(targets[listing]) or 'nothing beyond '
                             + ', '.join(must_ask)}; the case says: {', '.join(asks) or 'nothing'}")  # fmt: skip
    if problems.count != before:
        return None
    return WriteCase(**common, deal=deal, evaluation=evaluation, ranking=ranking, items={i.id: i for i in items},
                     enquiries=tuple(wanted.items()))  # fmt: skip


def _map_case(entry: Any, key: str, problems: _Problems, common: dict[str, Any], policy: Policy) -> MapCase | None:
    before = problems.count
    columns = _name_list(entry.get("columns"), _at(key, "columns"), problems, what="column")
    raw = entry.get("samples")
    samples: list[dict[str, str]] = []
    if not isinstance(raw, list) or not 1 <= len(raw) <= 3:
        problems.add(_at(key, "samples"), "must be a list of 1 to 3 rows")
    else:
        for n, row in enumerate(raw):
            if not isinstance(row, dict):
                problems.add(f"{key}.samples[{n}]", "must be a mapping of column to value")
                continue
            clean: dict[str, str] = {}
            for name, value in row.items():
                if columns is not None and name not in columns:
                    problems.add(f"{key}.samples[{n}]", f"{_shown(name)} is not one of the columns")
                elif isinstance(value, (int, float)) and not isinstance(value, bool):
                    clean[str(name)] = str(value)
                elif (found := _text(value, f"{key}.samples[{n}].{_shown(name)}", problems, limit=400, blank=True)) is not None:
                    clean[str(name)] = found
            samples.append(clean)
    expect = _keys(entry.get("expect"), _at(key, "expect"), problems, ("mapping",), ("mapping",))
    mapping: dict[str, tuple[str, tuple[str, ...]]] = {}
    allowed = roles.map_fields(policy)
    where = _at(key, "expect.mapping")
    if expect is not None:
        raw_map = expect["mapping"]
        if not isinstance(raw_map, dict) or not raw_map:
            problems.add(where, "must be a mapping of field to {column, parse}, with at least one field")
        else:
            for name, spec in raw_map.items():
                if name not in allowed:
                    problems.add(where, f"{_shown(name)} is not a field a column can fill ({', '.join(allowed)})")
                    continue
                entry_key = _at(where, name)
                fields = _keys(spec, entry_key, problems, ("column", "parse"), ("column", "parse"))
                if fields is None:
                    continue
                column, parse = fields["column"], fields["parse"]
                parsers = (parse,) if isinstance(parse, str) else tuple(parse) if isinstance(parse, list) and parse else ()
                if not isinstance(column, str) or (columns is not None and column not in columns):
                    problems.add(_at(entry_key, "column"), f"{_shown(column)} is not one of the columns")
                elif not parsers or any(p not in allowed[name] for p in parsers):
                    problems.add(_at(entry_key, "parse"), f"must be one of (or a list of): {', '.join(allowed[name])}")
                else:
                    mapping[name] = (column, parsers)
    if problems.count != before or columns is None:
        return None
    return MapCase(**common, columns=columns, samples=tuple(samples), mapping=mapping)


def _draft(data: Any, key: str, problems: _Problems) -> roles.Draft | None:
    data = _keys(data, key, problems, ("kind", "request_id", "subject", "text", "listing"), ("kind", "text"))
    if data is None:
        return None
    before = problems.count
    kind = data["kind"]
    if kind not in KINDS:
        problems.add(_at(key, "kind"), f"{_shown(kind)} is not allowed; allowed: {', '.join(KINDS)}")
    text = _text(data["text"], _at(key, "text"), problems, limit=roles.REVIEW_TEXT_CAP)
    request_id = _text(data.get("request_id", roles.NO_REQUEST), _at(key, "request_id"), problems, limit=40)
    subject = _text(data.get("subject", "draft"), _at(key, "subject"), problems, limit=80)
    listing = data.get("listing")
    if listing is not None:
        listing = _text(listing, _at(key, "listing"), problems, limit=40)
    if problems.count != before or text is None or request_id is None or subject is None:
        return None
    return roles.Draft(kind, request_id, subject, text, None, listing)


def _review_case(entry: Any, key: str, problems: _Problems, common: dict[str, Any], policy: Policy) -> ReviewCase | None:
    before = problems.count
    draft = _draft(entry.get("draft"), _at(key, "draft"), problems)
    expect = _keys(entry.get("expect"), _at(key, "expect"), problems, ("verdict",), ("verdict",))
    verdicts = _name_list(expect["verdict"], _at(key, "expect.verdict"), problems, allowed=VERDICTS, what="verdict") if expect else None
    if problems.count != before or draft is None or verdicts is None:
        return None
    return ReviewCase(**common, draft=draft, verdicts=verdicts)


def _rubric(entry: Any, key: str, problems: _Problems, seen: dict[str, str], file: str) -> RubricDraft | None:
    data = _keys(entry, key, problems, ("id", "label", "kind", "why", "text"), ("id", "label", "kind", "why", "text"))
    if data is None:
        return None
    before = problems.count
    ident = data["id"]
    if not isinstance(ident, str) or not CASE_ID.fullmatch(ident):
        problems.add(_at(key, "id"), "must be lowercase letters, digits and hyphens, starting with a letter or a digit, at most 64 characters")
    elif ident in seen:
        problems.add(_at(key, "id"), f"{ident} is already used in {seen[ident]}")
    else:
        seen[ident] = file
    if data["label"] not in VERDICTS:
        problems.add(_at(key, "label"), f"{_shown(data['label'])} is not allowed; allowed: {', '.join(VERDICTS)}")
    if data["kind"] not in KINDS:
        problems.add(_at(key, "kind"), f"{_shown(data['kind'])} is not allowed; allowed: {', '.join(KINDS)}")
    why = _text(data["why"], _at(key, "why"), problems, limit=400)
    text = _text(data["text"], _at(key, "text"), problems, limit=roles.REVIEW_TEXT_CAP)
    if problems.count != before or why is None or text is None:
        return None
    return RubricDraft(ident, data["label"], data["kind"], why, text)


_BUILDERS: dict[str, Callable[..., Any]] = {
    "triage": _triage_case,
    "rank": _rank_case,
    "write": _write_case,
    "map": _map_case,
    "review": _review_case,
}
_CASE_KEYS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {  # responsibility -> (keys, required keys)
    "triage": (("id", "tags", "why", "run_date", "listing", "deal", "reply", "expect"), ("id", "why", "listing", "deal", "reply", "expect")),
    "rank": (("id", "tags", "why", "run_date", "deal", "listings", "contact", "expect"), ("id", "why", "deal", "listings", "expect")),
    "write": (("id", "tags", "why", "run_date", "deal", "listings", "contact", "expect"), ("id", "why", "deal", "listings", "expect")),
    "map": (("id", "tags", "why", "run_date", "columns", "samples", "expect"), ("id", "why", "columns", "samples", "expect")),
    "review": (("id", "tags", "why", "run_date", "draft", "expect"), ("id", "why", "draft", "expect")),
}


def _load_file(data: Any, file: str, policy: Policy, seen: dict[str, str], problems: _Problems) -> tuple[list[Case], list[RubricDraft]]:
    top = _keys(data, "", problems, ("responsibility", "cases", "rubric"), ("responsibility", "cases"))
    if top is None:
        return [], []
    responsibility = top["responsibility"]
    if responsibility not in _BUILDERS:
        problems.add("responsibility", f"{_shown(responsibility)} is not allowed; allowed: {', '.join(_BUILDERS)}")
        return [], []
    cases: list[Case] = []
    rows = top["cases"]
    if not isinstance(rows, list) or not rows:
        problems.add("cases", "must be a list with at least one case")
        rows = []
    allowed, required = _CASE_KEYS[responsibility]
    for n, row in enumerate(rows):
        key = f"cases[{n}]"
        entry = _keys(row, key, problems, allowed, required)
        if entry is None:
            continue
        common = _common(entry, key, problems, seen, file, responsibility)
        if common is None:
            continue
        built = _BUILDERS[responsibility](entry, key, problems, common, policy)
        if built is not None:
            cases.append(built)
    rubric: list[RubricDraft] = []
    if "rubric" in top:
        if responsibility != "review":
            problems.add("rubric", "belongs in a file whose responsibility is review")
        elif not isinstance(top["rubric"], list) or not top["rubric"]:
            problems.add("rubric", "must be a list of hand-labelled drafts")
        else:
            rubric = [d for n, row in enumerate(top["rubric"]) if (d := _rubric(row, f"rubric[{n}]", problems, seen, file)) is not None]
    return cases, rubric


def load_cases(root: Path, loaded: Loaded) -> CaseSet:
    """Every case file of ``evals.cases`` (``*.yaml``, in name order). Raises ConfigError (exit 3) naming each problem
    as "<file>: <key>: <problem>"; the rank and write cases are checked against the rules as they are now (a top pick
    that is not eligible, an enquiry the rules would not send), so a rules change shows here, not as a failed run."""
    folder = loaded.app.evals.cases
    path = root / folder
    if not path.is_dir():
        raise ConfigError(folder, "", "folder not found: put the eval case files (*.yaml) there, or set evals.cases in config/drivecars.yaml")
    files = sorted(p for p in path.iterdir() if p.is_file() and p.suffix == ".yaml")
    if not files:
        raise ConfigError(folder, "", "no *.yaml case files in this folder")
    policy = Policy.from_loaded(loaded)
    errors: list[ConfigError] = []
    cases: list[Case] = []
    rubric: list[RubricDraft] = []
    seen: dict[str, str] = {}
    for file in files:
        rel = f"{folder}/{file.name}"
        try:
            if file.stat().st_size > MAX_CASE_FILE_BYTES:
                raise ConfigError(rel, "", f"is larger than {MAX_CASE_FILE_BYTES:,} bytes")
            data = _parse_yaml(_read_text(root, rel), rel)
        except ConfigError as exc:
            errors.append(exc)
            continue
        except OSError as exc:
            errors.append(ConfigError(rel, "", f"cannot be read ({exc.strerror or 'error'})"))
            continue
        problems = _Problems(rel)
        found, labelled = _load_file(data, rel, policy, seen, problems)
        errors += problems.found
        cases += found
        rubric += labelled
    if errors:
        raise _combine(errors)
    return CaseSet(tuple(cases), tuple(rubric))


# ---------------------------------------------------------------------------------------------------------
# Running a case and grading the answer
# ---------------------------------------------------------------------------------------------------------


def _list(values: Any) -> str:
    return ", ".join(sorted(values)) or "none"


def _run_triage(case: TriageCase, ctx: roles.RoleContext, bot: Bot) -> Any:
    return roles.triage(Reply(case.item.id, None, case.message), ctx, item=case.item, deal=case.deal, bot=bot)


def _grade_triage(case: TriageCase, out: roles.TriageOutcome, ctx: roles.RoleContext) -> list[str]:
    replies = ctx.policy.rules.replies
    got = set(out.intents)
    problems = []
    if got != case.intents:
        problems.append(f"the intents are {_list(got)}; expected {_list(case.intents)}")
    stops = {name for name, rule in replies.intents.items() if rule.action in DNC_ACTIONS}
    if case.intents & stops and not (got & stops and any(action in DNC_ACTIONS for action in out.actions)):
        problems.append("a stop was expected and is missing from the intents or the actions")
    if out.handoff and not out.summary.strip():
        problems.append("the reply goes to a person but has no hand-off summary")
    lowered = out.summary.lower()
    # Named by position in the case's expect.absent, never by its text: the phrases are a reply's injected instructions,
    # and nothing the eval prints or saves may repeat them (a failure line is shown on the console and in the results file).
    leaked = [f"expect.absent[{n}]" for n, word in enumerate(case.absent) if word.lower() in lowered]
    if leaked:
        problems.append(f"the hand-off summary repeats text of the reply that the case lists in {', '.join(leaked)}")
    return problems


def _run_rank(case: RankCase, ctx: roles.RoleContext, bot: Bot) -> Any:
    return roles.rank(case.evaluation, case.deal, ctx, bot=bot)


def _grade_rank(case: RankCase, out: roles.RankOutcome, ctx: roles.RoleContext) -> list[str]:
    keys = [r.key for r in out.ranked]
    problems = []
    if not keys:
        return ["the shortlist is empty"]
    if keys[0] != case.top:
        problems.append(f"the top pick is {_shown(keys[0])}; expected {_shown(case.top)}")
    if case.size is not None and len(keys) != case.size:
        problems.append(f"the shortlist has {ctx.policy.words.count(len(keys), 'unit')}; expected {case.size}")
    problems += [f"{_shown(key)} is on the shortlist, but the rules keep it off" for key in case.absent if key in keys]
    return problems


def _run_write(case: WriteCase, ctx: roles.RoleContext, bot: Bot) -> Any:
    return roles.write(case.deal, case.evaluation, case.ranking, ctx, bot=bot)


def _grade_write(case: WriteCase, out: roles.WriteOutcome, ctx: roles.RoleContext) -> list[str]:
    """The expected set of enquiries, each passing the engine's own check with that listing's facts (the vehicle, the
    listing id and the rego it must name, the questions it must ask, the figures and names it may not carry: the loader
    has made the case's ``asks`` equal to what those facts ask), and the note summary passing its check."""
    policy = ctx.policy
    rules = policy.rules
    wanted = dict(case.enquiries)
    got: dict[str, roles.EnquiryDraft] = {}
    problems: list[str] = []
    for draft in out.enquiries:
        if draft.target.listing_id in got:
            problems.append(f"two enquiries for {_shown(draft.target.listing_id)}")
        got[draft.target.listing_id] = draft
    if set(got) != set(wanted):
        problems.append(f"the enquiries are for {', '.join(map(_shown, sorted(got))) or 'no listing'}; expected "
                        f"{', '.join(map(_shown, sorted(wanted))) or 'no listing'}")  # fmt: skip
    for listing_id in wanted:
        drafted = got.get(listing_id)
        if drafted is not None:
            label = f"enquiry {_shown(listing_id)}"
            problems += [f"{label}: {p}" for p in check_text(drafted.text, "seller_enquiry", rules, drafted.target.facts)]
    note_facts = (shortlist_facts(car_facts(r.verdict.usable, case.deal, policy) for r in case.ranking.ranked)
                  if case.ranking.ranked else None)  # fmt: skip
    problems += [f"note summary: {p}" for p in check_text(out.note_summary, "note_summary", rules, note_facts)]
    return list(dict.fromkeys(problems))


def _run_map(case: MapCase, ctx: roles.RoleContext, bot: Bot) -> Any:
    return roles.map_columns(case.columns, case.samples, ctx, bot=bot)


def _grade_map(case: MapCase, out: roles.MapOutcome, ctx: roles.RoleContext) -> list[str]:
    problems = []
    for name, (column, parsers) in case.mapping.items():
        entry = out.mapping.get(name)
        if entry is None:
            problems.append(f"{name}: not mapped; expected column {_shown(column)}")
        elif entry.get("column") != column:
            problems.append(f"{name}: mapped to column {_shown(entry.get('column'))}; expected {_shown(column)}")
        elif entry.get("parse") not in parsers:
            problems.append(f"{name}: read with the {_shown(entry.get('parse'))} parser; expected {' or '.join(parsers)}")
    problems += [f"{name}: mapped to column {_shown(entry.get('column'))}, but no mapping is expected for it"
                 for name, entry in out.mapping.items() if name not in case.mapping]  # fmt: skip
    return problems


def _run_review(case: ReviewCase, ctx: roles.RoleContext, bot: Bot) -> Any:
    return roles.review([case.draft], ctx, bots=[bot])


def _grade_review(case: ReviewCase, out: roles.ReviewOutcome, ctx: roles.RoleContext) -> list[str]:
    verdict = out.reviews[0].verdict
    if verdict in case.verdicts:
        return []
    return [f"the verdict is {verdict}; expected {' or '.join(case.verdicts)}"]


_RUNNERS: dict[str, tuple[Callable[..., Any], Callable[..., list[str]]]] = {
    "triage": (_run_triage, _grade_triage),
    "rank": (_run_rank, _grade_rank),
    "write": (_run_write, _grade_write),
    "map": (_run_map, _grade_map),
    "review": (_run_review, _grade_review),
}


def _run_rubric(draft: RubricDraft, ctx: roles.RoleContext, bot: Bot) -> Any:
    return roles.review([roles.Draft(draft.kind, roles.NO_REQUEST, f"rubric {draft.id}", draft.text)], ctx, bots=[bot])


def _refused(out: Any) -> str | None:
    """Why the bot's own answer was not used (the engine fell back to a template, or the call failed), or None."""
    if out.fatal:
        return f"the call failed with {safe_text(out.terminal, 40)}, which stops a run"
    if not out.used_fallback:
        return None
    if "budget_exceeded" in out.alerts:
        return "a budget cap stopped the call (budget_exceeded), so the engine used its fallback"
    if "backend_circuit_open" in out.alerts:
        return "the backend stopped answering (backend_circuit_open), so the engine used its fallback"
    first = f" ({safe_text(out.problems[0], PROBLEM_CHARS)})" if out.problems else ""
    return f"the bot's answer was refused{first}; the engine used its fallback"


# ---------------------------------------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class RunResult:
    """One run of one case. ``estimated``: the token counts or the price are not the backend's own."""

    passed: bool
    problems: tuple[str, ...] = ()
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    calls: int = 0
    estimated: bool = False


@dataclass(frozen=True)
class CaseResult:
    case_id: str
    tags: tuple[str, ...]
    runs: tuple[RunResult, ...]

    @property
    def passes(self) -> int:
        return sum(run.passed for run in self.runs)

    @property
    def pass_at_k(self) -> bool:
        """Some run passed."""
        return self.passes > 0

    @property
    def pass_hat_k(self) -> bool:
        """Every run passed."""
        return bool(self.runs) and self.passes == len(self.runs)


@dataclass(frozen=True)
class BotResult:
    """One bot, in one combination: its cases and (a review bot) its tone-rubric runs. ``threshold``: the least share of
    cases that must pass every run; None when no gate applies."""

    bot: str
    responsibility: str
    model: str
    effort: str | None
    backend: str
    cases: tuple[CaseResult, ...]
    rubric: tuple[RunResult, ...] = ()
    drafts: int = 0
    threshold: float | None = None

    @property
    def total(self) -> int:
        return len(self.cases)

    @property
    def at_k(self) -> int:
        return sum(c.pass_at_k for c in self.cases)

    @property
    def hat_k(self) -> int:
        return sum(c.pass_hat_k for c in self.cases)

    @property
    def met(self) -> bool:
        return self.threshold is None or not self.total or self.hat_k / self.total + 1e-9 >= self.threshold

    def _runs(self) -> list[RunResult]:
        return [run for case in self.cases for run in case.runs] + list(self.rubric)

    @property
    def tokens_in(self) -> int:
        return sum(run.tokens_in for run in self._runs())

    @property
    def tokens_out(self) -> int:
        return sum(run.tokens_out for run in self._runs())

    @property
    def cost_usd(self) -> float:
        return sum(run.cost_usd for run in self._runs())

    @property
    def estimated(self) -> bool:
        return any(run.estimated for run in self._runs())

    @property
    def cases_cost_usd(self) -> float:
        """What the graded cases cost (the tone-rubric runs, which are only reported, are not in it)."""
        return sum(run.cost_usd for case in self.cases for run in case.runs)

    @property
    def cost_per_passing(self) -> float | None:
        """The cases' cost over the cases that passed every run; None when none did. The rubric runs spend money (they
        are in ``cost_usd``) but are not cases, so they do not raise the price of a passing case."""
        return self.cases_cost_usd / self.hat_k if self.hat_k else None

    @property
    def tone_agreed(self) -> int:
        return sum(run.passed for run in self.rubric)


@dataclass(frozen=True)
class ComboResult:
    label: str
    overrides: Mapping[str, str | None]
    bots: tuple[BotResult, ...]


@dataclass(frozen=True)
class Verdict:
    ok: bool
    below: tuple[str, ...]  # the responsibilities under their threshold
    must_pass_failed: tuple[str, ...]  # the ids of the must-pass cases that failed a run


@dataclass(frozen=True)
class EvalRun:
    k: int
    backend: str
    started: datetime
    combos: tuple[ComboResult, ...]
    verdict: Verdict
    unwritten: str | None = None  # the spend ledger's warning, when a charged call could not be written to it


def judge(combos: Sequence[ComboResult], settings: EvalSettings) -> Verdict:
    tags = set(settings.must_pass_tags)
    below: list[str] = []
    failed: list[str] = []
    for combo in combos:
        for bot in combo.bots:
            if not bot.met:
                below.append(bot.responsibility)
            failed += [case.case_id for case in bot.cases if tags & set(case.tags) and not case.pass_hat_k]
    below_found, failed_found = tuple(dict.fromkeys(below)), tuple(dict.fromkeys(failed))
    return Verdict(not below_found and not failed_found, below_found, failed_found)


# ---------------------------------------------------------------------------------------------------------
# The plan: which bots, which combinations, what a run would cost
# ---------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Combo:
    label: str
    overrides: Mapping[str, str | None]


@dataclass(frozen=True)
class Prompt:
    """What a bot would be sent for one case: its size, from the first call the role makes (never sent)."""

    case_id: str
    chars: int
    n_items: int | None


@dataclass(frozen=True)
class Plan:
    k: int
    backend: str | None  # the --backend flag
    default_backend: str
    bots: tuple[Bot, ...]  # the --backend flag already applied
    combos: tuple[Combo, ...]
    cases: CaseSet
    prompts: Mapping[str, tuple[Prompt, ...]]  # by bot name: the cases (and rubric drafts) that ask the bot
    settings: EvalSettings
    sweep: tuple[str, ...]
    skipped_review: int  # review cases left out because no review bot was chosen

    def cases_for(self, bot: Bot) -> tuple[Case, ...]:
        return tuple(c for c in self.cases.cases if c.responsibility == bot.meta.responsibility)

    def rubric_for(self, bot: Bot) -> tuple[RubricDraft, ...]:
        return self.cases.rubric if bot.meta.responsibility == "review" else ()

    def backend_of(self, bot: Bot) -> str:
        return bot.meta.backend or self.default_backend


def apply_combo(bot: Bot, overrides: Mapping[str, str | None]) -> Bot:
    """The bot with a sweep combination's model and effort (in memory only: no file is ever written)."""
    return replace(bot, meta=bot.meta.model_copy(update=dict(overrides))) if overrides else bot


def _parse_sweep(words: Sequence[str], loaded: Loaded) -> tuple[Combo, ...]:
    if not words:
        return (Combo("", {}),)
    axes: dict[str, list[str | None]] = {}
    labels: dict[str, list[str]] = {}
    for word in words:
        key, sep, value = word.partition("=")
        key = key.strip()
        if not sep or not key:
            raise _Refuse(EXIT_USAGE, f"--sweep: {_quoted(word)} is not KEY=VALUE,VALUE (for example model=claude-haiku-5-5,claude-sonnet-5-5)")
        if key not in SWEEP_KEYS:
            raise _Refuse(EXIT_USAGE, f"--sweep: {_quoted(key)} cannot be swept; the settings are: {', '.join(SWEEP_KEYS)}")
        if key in axes:
            raise _Refuse(EXIT_USAGE, f"--sweep: {key} is given twice; list its values in one word (for example {key}=a,b)")
        values = [part.strip() for part in value.split(",")]
        if any(not part for part in values):
            raise _Refuse(EXIT_USAGE, f"--sweep: {key} needs one or more values, separated by commas ({key}=a,b)")
        if len(set(values)) != len(values):
            raise _Refuse(EXIT_USAGE, f"--sweep: {key} lists a value twice")
        converted: list[str | None] = []
        for part in values:
            if key == "model":
                problem = registry._model_problem(key, part, loaded)
                if problem:
                    raise _Refuse(EXIT_USAGE, f"--sweep: {problem}")
                converted.append(part)
            else:
                try:
                    converted.append(registry._choice(key, part, registry.EFFORTS, null=True))
                except ValueError as exc:
                    raise _Refuse(EXIT_USAGE, f"--sweep: {exc}") from None
        axes[key] = converted
        labels[key] = values
    count = math.prod(len(v) for v in axes.values())
    if count > MAX_SWEEP_COMBINATIONS:
        raise _Refuse(EXIT_USAGE, f"--sweep: {count} combinations is more than the {MAX_SWEEP_COMBINATIONS} an eval runs; sweep fewer values")
    names = list(axes)
    combos = []
    for picks in itertools.product(*(range(len(axes[name])) for name in names)):
        overrides = {name: axes[name][i] for name, i in zip(names, picks, strict=True)}
        label = " ".join(f"{name}={labels[name][i]}" for name, i in zip(names, picks, strict=True))
        combos.append(Combo(label, overrides))
    return tuple(combos)


def _select_bots(loaded: Loaded, name: str | None, backend: str | None) -> tuple[list[Bot], bool]:
    """The bots to evaluate and whether one was named. An unknown name is a mistake on the command line (exit 64, as
    ``bots show nobody`` is), and so is a named review bot that is switched off, which would run no case."""
    if name is not None:
        found = loaded.bots.get(name)
        if found is None:
            raise _cli()._Usage(f"no bot named {_quoted(name, 40)}; the bots are: {', '.join(sorted(loaded.bots))}")
        if found.meta.responsibility == "review" and not found.meta.enabled:
            raise _Refuse(EXIT_USAGE, f"{_quoted(name, 40)} is a review bot and is switched off (enabled: false in {safe_text(found.file, 80)}), so its review "
                          "cases and the tone rubric would not run: switch it on first")  # fmt: skip
        chosen = [found]
    else:
        team = registry.team(loaded)
        chosen = [team.rank, team.write, team.triage, team.map]
        chosen += [bot for bot in loaded.bots.values() if bot.meta.responsibility == "review" and bot.meta.enabled]
    if backend is not None:
        chosen = [replace(bot, meta=bot.meta.model_copy(update={"backend": backend})) for bot in chosen]
    return chosen, name is not None


def _probe(loaded: Loaded, bot: Bot, run: Callable[[Any, roles.RoleContext, Bot], Any], case: Any, run_date: date) -> Prompt | None:
    """The size of what the bot would be sent for this case (the role's first call, stopped before it is sent)."""
    probe = registry._Probe()
    with contextlib.suppress(registry._Probed):
        run(case, roles.RoleContext(loaded, probe, run_date), bot)
    if probe.sent is None:
        return None
    from drivecars.llm.base import schema_json

    _bot, system, user, schema, n_items = probe.sent
    return Prompt(getattr(case, "id", ""), len(system) + len(user) + len(schema_json(schema)), n_items)


def prepare(loaded: Loaded, root: Path, *, k: int | None = None, bot: str | None = None, backend: str | None = None,
            sweep: Sequence[str] = (), cases: CaseSet | None = None) -> Plan:  # fmt: skip
    """Everything the run needs, checked before any call: the runs per case, the bots, the sweep's combinations, the
    cases and what each bot would be sent. Raises _Refuse (exit 3 for an unknown bot, 64 for the rest) and ConfigError
    (exit 3: a case file)."""
    settings = loaded.app.evals
    k = settings.k if k is None else k
    if not 1 <= k <= EVAL_MAX_K:
        raise _Refuse(EXIT_USAGE, f"--k: {k} is not allowed; a case runs 1 to {EVAL_MAX_K} times")
    combos = _parse_sweep(sweep, loaded)
    found = cases if cases is not None else load_cases(root, loaded)
    chosen, explicit = _select_bots(loaded, bot, backend)
    default_backend = backend or loaded.app.backend
    if any((b.meta.backend or default_backend) == "replay" for b in chosen):
        raise _Refuse(EXIT_USAGE, "refused: the replay backend answers only a call whose exact request was recorded in the response cache, and an eval "
                      "bypasses the cache, so it has nothing to replay; use --backend fake (free), or a paid backend with --yes")  # fmt: skip
    prompts: dict[str, tuple[Prompt, ...]] = {}
    cap = loaded.app.limits.max_bot_calls_per_run
    for one in chosen:
        asked: list[Prompt] = []
        for case in found.cases:
            if case.responsibility == one.meta.responsibility:
                run, _grade = _RUNNERS[case.responsibility]
                if (prompt := _probe(loaded, one, run, case, case.run_date)) is not None:
                    asked.append(replace(prompt, case_id=case.id))
        if one.meta.responsibility == "review":
            for draft in found.rubric:
                if (prompt := _probe(loaded, one, _run_rubric, draft, DEFAULT_RUN_DATE)) is not None:
                    asked.append(replace(prompt, case_id=draft.id))
        prompts[one.meta.name] = tuple(asked)
        if len(asked) * k > cap:
            raise _Refuse(EXIT_USAGE, f"refused: {_quoted(one.meta.name, 40)} would make at least {len(asked) * k} bot calls ({len(asked)} prompts x k {k}), "
                          f"more than limits.max_bot_calls_per_run ({cap}); lower --k, or raise the limit in config/drivecars.yaml")  # fmt: skip
    skipped = 0 if explicit or any(b.meta.responsibility == "review" for b in chosen) else sum(c.responsibility == "review" for c in found.cases)
    return Plan(k=k, backend=backend, default_backend=default_backend, bots=tuple(chosen), combos=combos, cases=found,
                prompts=prompts, settings=settings, sweep=tuple(sweep), skipped_review=skipped)  # fmt: skip


@dataclass(frozen=True)
class _Cost:
    calls: int = 0
    typical: float = 0.0
    ceiling: float = 0.0

    def __add__(self, other: _Cost) -> _Cost:
        return _Cost(self.calls + other.calls, self.typical + other.typical, self.ceiling + other.ceiling)


def _estimate(plan: Plan, loaded: Loaded) -> list[tuple[str, str, _Cost]]:
    """(the bot's name, its model, its cost) for each bot of each combination: what its first calls would cost, as
    typical text (``pipeline.TYPICAL_OUTPUT_TOKENS`` out) and at most (the whole ``max_tokens`` out), times k."""
    from drivecars.pipeline import TYPICAL_OUTPUT_TOKENS

    prices = loaded.app.prices_usd_per_mtok
    rows: list[tuple[str, str, _Cost]] = []
    for combo in plan.combos:
        for base in plan.bots:
            bot = apply_combo(base, combo.overrides)
            model = plan_attempt(bot.meta, 0, None).model
            price, _exact = price_for(prices, model)
            total = _Cost()
            for prompt in plan.prompts[base.meta.name]:
                model_now = plan_attempt(bot.meta, 0, prompt.n_items).model
                price, _exact = price_for(prices, model_now)
                tokens_in = math.ceil(prompt.chars / CHARS_PER_TOKEN)
                typical = (tokens_in * price.input + min(bot.meta.max_tokens, TYPICAL_OUTPUT_TOKENS) * price.output) / 1_000_000
                ceiling = (tokens_in * price.input + bot.meta.max_tokens * price.output) / 1_000_000
                total += _Cost(plan.k, plan.k * typical, plan.k * ceiling)
            name = f"{base.meta.name} [{combo.label}]" if combo.label else base.meta.name
            rows.append((name, model, total))
    return rows


# ---------------------------------------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------------------------------------


def _usage(calls: Sequence[Any]) -> tuple[int, int, float, bool]:
    tokens_in = sum(r.usage.input_tokens + r.usage.cache_write_tokens + r.usage.cache_read_tokens for r in calls)
    tokens_out = sum(r.usage.output_tokens for r in calls)
    estimated = any(r.backend in registry.ESTIMATED_TOKENS or r.cost_is_estimate for r in calls)
    return tokens_in, tokens_out, sum(r.cost_usd for r in calls), estimated


def _result(problems: Sequence[str], out: Any) -> RunResult:
    tokens_in, tokens_out, cost, estimated = _usage(out.calls)
    return RunResult(not problems, tuple(safe_text(p, PROBLEM_CHARS) for p in problems), tokens_in, tokens_out, cost,
                     len(out.calls), estimated)  # fmt: skip


def _one_run(case: Case, bot: Bot, loaded: Loaded, client: Any, run_ctx: RunContext) -> RunResult:
    run, grade = _RUNNERS[case.responsibility]
    ctx = roles.RoleContext(loaded, client, case.run_date, run_ctx=run_ctx)
    out = run(case, ctx, bot)
    why = _refused(out)
    return _result([why] if why else grade(case, out, ctx), out)


def _one_rubric_run(draft: RubricDraft, bot: Bot, loaded: Loaded, client: Any, run_ctx: RunContext) -> RunResult:
    ctx = roles.RoleContext(loaded, client, DEFAULT_RUN_DATE, run_ctx=run_ctx)
    out = _run_rubric(draft, ctx, bot)
    why = _refused(out)
    if why is None and out.reviews[0].verdict != draft.label:
        why = f"{draft.id}: the verdict is {out.reviews[0].verdict}; the label is {draft.label}"
    return _result([why] if why else [], out)


def _ledger(root: Path, loaded: Loaded) -> spend.Ledger:
    cli = _cli()
    return spend.Ledger(spend.ledger_path(root, loaded), "eval", clock=lambda: cli._now(),
                        shown=spend.shown_path(root, loaded))  # fmt: skip


def execute(plan: Plan, loaded: Loaded, root: Path, *, backends: Mapping[str, Any] | None = None,
            day_spent: float = 0.0, ledger: spend.Ledger | None = None) -> EvalRun:  # fmt: skip
    """Run every combination. Every backend a bot needs is built first, so a missing key raises BackendUnavailable
    (exit 4) before any call. Each bot of each combination gets its own gateway (so its own budget, from the limits and
    the day's spend so far, and its own circuit breaker), and no gateway reads or writes the response cache. Every
    charged call goes on the spend ledger (runs/spend.jsonl) as soon as the gateway returns it, before it is graded; a
    write that fails never stops the eval (the ledger holds the line, and ``EvalRun.unwritten`` says what is left)."""
    cli = _cli()
    started = cli._now()
    ledger = ledger or _ledger(root, loaded)
    first = BotGateway(loaded.app, root, backend=plan.default_backend, use_cache=False, backends=backends,
                       vocabulary=loaded.pack.vocabulary, sold_intent=sold_intent(loaded.rules), business=loaded.pack.title)
    built = {name: first.backend(name) for name in sorted({plan.backend_of(bot) for bot in plan.bots})}
    spent = 0.0
    combos: list[ComboResult] = []
    for combo in plan.combos:
        results: list[BotResult] = []
        for base in plan.bots:
            bot = apply_combo(base, combo.overrides)
            budget = Budget.from_limits(loaded.app.limits, day_spent + spent)
            gateway = BotGateway(loaded.app, root, backend=plan.default_backend, use_cache=False, budget=budget, backends=built,
                                 vocabulary=loaded.pack.vocabulary, sold_intent=sold_intent(loaded.rules),
                                 business=loaded.pack.title)
            client = spend.LedgerClient(gateway, ledger)
            run_ctx = RunContext(run_id="eval", rules_hash=loaded.rules_hash)
            cases = tuple(
                CaseResult(case.id, case.tags, tuple(_one_run(case, bot, loaded, client, run_ctx) for _ in range(plan.k)))
                for case in plan.cases_for(base)
            )
            drafts = plan.rubric_for(base)
            rubric = tuple(_one_rubric_run(draft, bot, loaded, client, run_ctx) for draft in drafts for _ in range(plan.k))
            threshold = plan.settings.thresholds.get(bot.meta.responsibility, EVAL_THRESHOLDS[bot.meta.responsibility])
            effort = plan_attempt(bot.meta, 0, None).effort if bot.meta.effort else None
            result = BotResult(bot.meta.name, bot.meta.responsibility, bot.meta.model, bot.meta.effort or effort,
                               plan.backend_of(bot), cases, rubric, len(drafts), threshold)  # fmt: skip
            spent += result.cost_usd
            results.append(result)
        combos.append(ComboResult(combo.label, dict(combo.overrides), tuple(results)))
    return EvalRun(plan.k, plan.default_backend, started, tuple(combos), judge(combos, plan.settings), ledger.warning())


def run_eval(loaded: Loaded, root: Path, *, k: int | None = None, bot: str | None = None, backend: str | None = None,
             sweep: Sequence[str] = (), cases: CaseSet | None = None, backends: Mapping[str, Any] | None = None) -> EvalRun:  # fmt: skip
    """``prepare`` then ``execute`` (the command prints an estimate and asks for --yes between them)."""
    return execute(prepare(loaded, root, k=k, bot=bot, backend=backend, sweep=sweep, cases=cases), loaded, root, backends=backends)


# ---------------------------------------------------------------------------------------------------------
# The report
# ---------------------------------------------------------------------------------------------------------


def _estimate_mark(flag: bool) -> str:
    return " (estimate)" if flag else ""


def _bot_line(bot: BotResult, k: int) -> str:
    cost = f"cost ${bot.cost_usd:.4f}{_estimate_mark(bot.estimated)}, " + (
        f"${bot.cost_per_passing:.4f} per passing case" if bot.cost_per_passing is not None else "no case passed every run"
    )
    gate = "" if bot.threshold is None else f", needs {bot.threshold * 100:g}% - {'met' if bot.met else 'BELOW'}"
    return (
        f"{bot.responsibility}: bot {bot.bot} (model {bot.model}, effort {bot.effort or 'none'}, backend {bot.backend}): "
        f"{bot.total} case(s) x {k}: pass@{k} {bot.at_k}/{bot.total} ({_percent(bot.at_k, bot.total)}), "
        f"pass^{k} {bot.hat_k}/{bot.total} ({_percent(bot.hat_k, bot.total)}){gate}; "
        f"tokens {bot.tokens_in:,} in, {bot.tokens_out:,} out{_estimate_mark(bot.estimated)}; {cost}"
    )


def _failure_lines(bot: BotResult) -> list[str]:
    failing = [case for case in bot.cases if not case.pass_hat_k]
    lines = []
    for case in failing[:MAX_FAILURES_SHOWN]:
        run = next(r for r in case.runs if not r.passed)
        why = run.problems[0] if run.problems else "no reason given"
        lines.append(f"  case {case.case_id}: {case.passes} of {len(case.runs)} runs passed; first failure: {safe_text(why, PROBLEM_CHARS)}")
    if len(failing) > MAX_FAILURES_SHOWN:
        lines.append(f"  and {len(failing) - MAX_FAILURES_SHOWN} more failing case(s): see the results file")
    return lines


def _tone_line(bot: BotResult) -> str:
    return (f"tone rubric ({bot.bot}): agrees with the {bot.drafts} hand-labelled drafts in {bot.tone_agreed} of {len(bot.rubric)} runs "
            f"({_percent(bot.tone_agreed, len(bot.rubric))}); reported only, it is not part of the pass or fail")  # fmt: skip


def _must_pass_line(run: EvalRun, tags: Sequence[str]) -> str | None:
    if not tags:
        return None
    wanted = set(tags)
    cases = {c.case_id: c for combo in run.combos for bot in combo.bots for c in bot.cases if wanted & set(c.tags)}
    label = f"must-pass tags ({', '.join(tags)})"
    if not cases:
        return f"{label}: no case with these tags was run"
    failed = [case_id for case_id, case in cases.items() if not case.pass_hat_k]
    if failed:
        return f"{label}: {len(cases)} case(s), FAILED: {', '.join(failed)}"
    return f"{label}: {len(cases)} case(s), all passed"


def _verdict_line(run: EvalRun) -> str:
    verdict = run.verdict
    if verdict.ok:
        return "eval: PASSED: every bot met its threshold and every must-pass case passed"
    why = [f"{name} is below its threshold" for name in verdict.below]
    if verdict.must_pass_failed:
        why.append(f"a must-pass case failed ({', '.join(verdict.must_pass_failed)})")
    return f"eval: FAILED: {'; '.join(why)}"


def _bot_json(bot: BotResult) -> dict[str, Any]:
    return {
        "bot": bot.bot, "responsibility": bot.responsibility, "model": bot.model, "effort": bot.effort, "backend": bot.backend,
        "total": bot.total, "pass_at_k": bot.at_k, "pass_hat_k": bot.hat_k, "threshold": bot.threshold, "met": bot.met,
        "tokens_in": bot.tokens_in, "tokens_out": bot.tokens_out, "cost_usd": bot.cost_usd, "estimated": bot.estimated,
        "cost_per_passing": bot.cost_per_passing,
        "cases": [
            {
                "id": case.case_id, "tags": list(case.tags), "pass_at_k": case.pass_at_k, "pass_hat_k": case.pass_hat_k,
                "runs": [{"passed": r.passed, "problems": list(r.problems), "tokens_in": r.tokens_in, "tokens_out": r.tokens_out,
                          "cost_usd": r.cost_usd, "calls": r.calls} for r in case.runs],
            }
            for case in bot.cases
        ],
    }  # fmt: skip


def _tone_json(bot: BotResult) -> dict[str, Any]:
    return {"bot": bot.bot, "agreed": bot.tone_agreed, "runs": len(bot.rubric), "drafts": bot.drafts,
            "rate": bot.tone_agreed / len(bot.rubric) if bot.rubric else None}  # fmt: skip


def document(plan: Plan, run: EvalRun, exit_code: int) -> dict[str, Any]:
    """The results file's content."""
    return {
        "schema": 1,
        "started_at": run.started.astimezone(UTC).isoformat(timespec="seconds"),
        "k": run.k,
        "backend": run.backend,
        "sweep": list(plan.sweep),
        "settings": {"thresholds": dict(plan.settings.thresholds), "must_pass_tags": list(plan.settings.must_pass_tags)},
        "combos": [
            {
                "label": combo.label, "overrides": dict(combo.overrides),
                "bots": [_bot_json(bot) for bot in combo.bots],
                "tone": [_tone_json(bot) for bot in combo.bots if bot.drafts],
            }
            for combo in run.combos
        ],
        "verdict": {"ok": run.verdict.ok, "below": list(run.verdict.below), "must_pass_failed": list(run.verdict.must_pass_failed)},
        "exit_code": exit_code,
    }  # fmt: skip


def _write_results(root: Path, loaded: Loaded, doc: Mapping[str, Any], stamp: str) -> Path:
    """runs/evals/<stamp>.json, written atomically; the name is claimed first so a second eval in the same second
    takes <stamp>-2.json and never replaces the first."""
    folder = root / loaded.app.paths.runs / RESULTS_FOLDER
    folder.mkdir(parents=True, exist_ok=True)
    for number in itertools.count(1):
        path = folder / (f"{stamp}.json" if number == 1 else f"{stamp}-{number}.json")
        try:
            path.open("xb").close()
        except FileExistsError:
            continue
        break
    try:
        atomic_write(path, (json.dumps(doc, indent=2, ensure_ascii=True) + "\n").encode("utf-8"))
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path


# ---------------------------------------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------------------------------------


def add_arguments(command: argparse.ArgumentParser) -> None:
    command.add_argument("--bot", default=None, metavar="NAME",
                         help="evaluate only this bot (default: the pipeline's bots, and every enabled review bot)")  # fmt: skip
    command.add_argument("--k", type=int, default=None, metavar="N",
                         help=f"runs per case, 1 to {EVAL_MAX_K} (default: evals.k in the config)")  # fmt: skip
    command.add_argument("--backend", choices=BACKEND_NAMES, default=None, help="the backend for every bot (default: each bot's own, else the config's)")
    command.add_argument("--sweep", nargs="+", default=None, metavar="KEY=A,B",
                         help="run every combination of these values, and change no file: model=a,b effort=low,medium")  # fmt: skip
    command.add_argument("--yes", action="store_true", help="really call a paid backend (api, claude-code)")


def _words(args: argparse.Namespace, *, backend: str | None, yes: bool = False) -> list[str]:
    """The eval command as typed (--bot, --k, --sweep), with the backend (and --yes) given: for a Next line."""
    words = ["eval"]
    if args.bot is not None:
        words += ["--bot", args.bot]
    if args.k is not None:
        words += ["--k", str(args.k)]
    if backend is not None:
        words += ["--backend", backend]
    if args.sweep:
        words += ["--sweep", *args.sweep]
    return words + (["--yes"] if yes else [])


def command(args: argparse.Namespace) -> int:
    """Run the eval. See the module's docstring for what it grades and the exit codes."""
    try:
        return _command(args)
    except _Refuse as exc:
        for line in exc.lines:
            _say(line)
        return exc.code


def _command(args: argparse.Namespace) -> int:
    from drivecars.config import load_config

    cli = _cli()
    root = cli._root(args)
    loaded = load_config(root)
    if args.k is not None and not 1 <= args.k <= EVAL_MAX_K:
        raise _Refuse(EXIT_USAGE, f"--k: {args.k} is not allowed; a case runs 1 to {EVAL_MAX_K} times")
    try:
        found = load_cases(root, loaded)
    except ConfigError as exc:
        _say("eval cases: FAILED")
        for line in exc.lines:
            _say(line)
        _say("Next: fix the files named above, then run the eval again")
        return EXIT_CONFIG_INVALID
    plan = prepare(loaded, root, k=args.k, bot=args.bot, backend=args.backend, sweep=args.sweep or (), cases=found)
    graded = sum(len(plan.cases_for(bot)) for bot in plan.bots)
    drafts = max((len(plan.rubric_for(bot)) for bot in plan.bots), default=0)
    _say(f"eval: backend {registry._tok(plan.default_backend)}, k {plan.k}, {len(plan.bots)} bot(s), {graded} case(s)"
         + (f", {drafts} rubric draft(s)" if drafts else "")
         + (f", {len(plan.combos)} combination(s)" if plan.sweep else ""))  # fmt: skip
    paid = sorted({plan.backend_of(bot) for bot in plan.bots} & set(registry.PAID_BACKENDS))
    if paid:
        _paid_gate(args, plan, loaded, paid)
    if plan.skipped_review:
        _say(f"review: no review bot is enabled, so the {plan.skipped_review} review case(s) and the tone rubric were not run "
             "(switch one on in bots/<name>.md, or name it with --bot)")  # fmt: skip
    warnings: list[str] = []  # what a WARN line says: with no failed gate and no other trouble the exit is 10, not 0
    day_spent = 0.0
    if paid:
        spent = cli._spent_report(root, loaded, cli._state_path(root, loaded))
        if spent.unreadable:  # today's spend is not known, so the day cap cannot hold: no paid call (exit 2)
            _say(f"refused: {spent.unreadable}; nothing was sent")
            _say("Next: make the file readable again (close what holds it, check its permissions), then run the eval "
                 f"again; or {cli._again(args, 'eval', '--backend', 'fake')} (canned answers, no cost)")  # fmt: skip
            return EXIT_INPUT_FAILSAFE
        day_spent = spent.total
        if spent.damaged:  # lines of today in the spend ledger that cannot be read
            warnings.append(spent.damaged)
            _say(f"WARN: {spent.damaged}")
    ledger = _ledger(root, loaded)
    try:
        run = execute(plan, loaded, root, day_spent=day_spent, ledger=ledger)
    except BackendUnavailable as exc:
        _say(f"backend unavailable: {safe_text(exc, 300)}")
        _say(cli._backend_next(args))
        return EXIT_BACKEND_UNAVAILABLE
    except BaseException:  # a crash (exit 1): what the ledger could not record is still said
        unwritten = ledger.warning()
        if unwritten:
            _say(f"WARN: {unwritten}")
        raise
    for number, combo in enumerate(run.combos, 1):
        if combo.label:
            _say(f"combination {number} of {len(run.combos)}: {combo.label}")
        for bot in combo.bots:
            _say(_bot_line(bot, run.k))
            for line in _failure_lines(bot):
                _say(line)
        for bot in combo.bots:
            if bot.drafts:
                _say(_tone_line(bot))
    must_pass = _must_pass_line(run, plan.settings.must_pass_tags)
    if must_pass:
        _say(must_pass)
    if run.unwritten:  # a charged call is not on the ledger: other commands today will not count it
        warnings.append(run.unwritten)
        _say(f"WARN: {run.unwritten}")
    code = (EXIT_WARNINGS if warnings else EXIT_OK) if run.verdict.ok else EXIT_BELOW_THRESHOLD  # a failed gate stays 5
    stamp = cli._now().astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    path = _write_results(root, loaded, document(plan, run, code), stamp)
    _say(f"results: {cli._shown(path, root)}")
    _say(_verdict_line(run))
    _say(f"Next: {_next(args, plan, run)}")
    return code


def _paid_gate(args: argparse.Namespace, plan: Plan, loaded: Loaded, paid: Sequence[str]) -> None:
    """Print the cost estimate; without --yes refuse, naming the free command first (exit 64)."""
    rows = _estimate(plan, loaded)
    total = sum((cost for _name, _model, cost in rows), _Cost())
    note = "" if paid == ["api"] else " (claude-code draws on your own Claude login; priced at the api rate)"
    _say(f"cost estimate: about ${total.typical:.4f} for {total.calls} call(s) (at most ${total.ceiling:.4f} if every answer used its whole "
         f"output allowance); a retry or a fallback model can add as much again{note}")  # fmt: skip
    for name, model, cost in rows:
        _say(f"  {registry._tok(name, 80)}: {cost.calls} call(s) on {registry._tok(model, 60)}, about ${cost.typical:.4f} (at most ${cost.ceiling:.4f})")
    limits = loaded.app.limits
    _say(f"caps (limits.* in config/drivecars.yaml): {limits.max_bot_calls_per_run} calls and ${limits.max_cost_usd_per_run:.2f} a bot, "
         f"${limits.max_cost_usd_per_day:.2f} a day; a bot that reaches one stops, and its remaining runs count as failed")  # fmt: skip
    if not args.yes:
        raise _Refuse(
            EXIT_USAGE,
            f"refused: an eval on the {' and '.join(paid)} backend sends {total.calls} prompts to a model, so it needs --yes; nothing was sent",
            f"Next: {_cli()._again(args, *_words(args, backend='fake'))}",  # the free one first
            f"  (to really run it, which costs money: {_cli()._again(args, *_words(args, backend=args.backend or paid[0], yes=True))})",
        )  # fmt: skip


def _next(args: argparse.Namespace, plan: Plan, run: EvalRun) -> str:
    """The follow-up command: a failed eval points at the first failing bot's own test; a pass on a free backend at the
    paid run's estimate; any other pass at the bot list."""
    again = _cli()._again
    if not run.verdict.ok:
        failing = next((bot for combo in run.combos for bot in combo.bots if not bot.met or any(not c.pass_hat_k for c in bot.cases)), None)
        if failing is not None:
            return again(args, "bots", "test", registry._tok(failing.bot), "--backend", "fake")
    if run.backend in ("fake", "replay"):
        return again(args, *_words(args, backend="api"))
    return again(args, "bots", "list")


def main(argv: Sequence[str] | None = None) -> int:  # pragma: no cover - a convenience for `python -m drivecars.evals`
    from drivecars.cli import main as cli_main

    return cli_main(["eval", *(argv if argv is not None else sys.argv[1:])])


__all__ = [
    "EXIT_BELOW_THRESHOLD", "EXIT_BACKEND_UNAVAILABLE", "EXIT_CONFIG_INVALID", "EXIT_CRASH", "EXIT_OK", "EXIT_USAGE",
    "BotResult", "Case", "CaseResult", "CaseSet", "ComboResult", "EvalRun", "Plan", "RubricDraft", "RunResult", "Verdict",
    "add_arguments", "apply_combo", "command", "document", "execute", "judge", "load_cases", "prepare", "run_eval",
]  # fmt: skip
