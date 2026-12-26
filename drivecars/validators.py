"""Checks in code on every bot output: the output schemas, the draft rules of the rules block, and the edit
validator the queue uses for ``approve <id> --edit <file>``.

Code beats a bot. A bot's answer is first parsed into a Pydantic schema (unknown keys are errors), then checked here:

* ``check_text``   one text against ``drafts.<kind>`` in the rules block: length, one line, control characters, the
                   forbidden pattern groups, and, with its facts, the names it must give, the questions it must ask,
                   the customer's name and budget, other listings, dates, and every figure it states (``figures``);
* ``check_rank``   a ranking: only eligible ids, each once, exactly ``size`` of them, unpriced cars last, and each
                   reason checked against its own car's facts;
* ``check_write``  the writer's answer: the note summary against the shortlist's facts, and exactly one enquiry per
                   target, each checked with that listing's own facts;
* ``check_triage``, ``check_review``, ``check_map``: a reply's intents (the schema limits them), a review's reason,
                   a column mapping;
* ``draft_problems`` the draft checks for one queue item's text, by its kind: the one list a run (before it queues an
                   item) and approve and a run's auto-approve (before an item can reach the outbox) apply, with
                   ``draft_refusal`` the one line that refuses it. approve checks a seller enquiry against the facts
                   kept with it when it was queued (``kept_facts``, ``facts_from_kept``).

The tone of a seller enquiry is checked in code too (``_tone_problems``): it must open by naming the pack's business, close
with the deal's sign-off (it names the salesman, or on a deal with none the admin, and no other person), name no other
business as its own, and hold none of the pack's wording groups (a deposit or a payment, haggling, a promise to buy:
``pack.yaml`` ``enquiry_tone``, each with a reason of its own). A word on its own never fails a draft, only a phrase.

The fact check is one function for every kind. It reads every number in a text (``figures``): a "$" or "AUD"
amount, a k suffix, thousands grouped by a comma or a space, or a whole number of 1000 or more counts as money; a
number followed by km, kms, kilometres or miles is a distance; a number with letters attached (RAV4, 4x4, 456DEF,
A-102) is part of a word, never a figure. A distance must be the car's own odometer reading, and a four-digit
whole number may be the car's own year. Every other money figure must be one the text may quote: an enquiry only
its listing's own listed price (and never the budget); an internal text (rank reason, note summary) a listed price
of its car(s), the budget, or the budget minus a listed price. A car with no listed price allows no money figure.

A problem is code text. It names a position, a rule, a group or one of our own facts (an id, a listing's price),
never the bot's words or a figure read from them, so it can go back to the bot in a retry and into a decision line.
Every function here is pure (no files, no clock, no store) and runs in time linear in its text.
"""

from __future__ import annotations

import hashlib
import json
import re
import string
import unicodedata
from bisect import bisect_right
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from itertools import accumulate
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, TypeGuard

from pydantic import BaseModel, ConfigDict, Field, create_model, model_validator

from drivecars.config import ASK_GROUP_PREFIX, OWNER_MARK, PRICE_ASK, DraftRule, Drafts, FieldDef, Rules
from drivecars.models import Item, Request
from drivecars.queue import ENQUIRY, KINDS, edit_hint
from drivecars.rules import Policy, show_value
from drivecars.words import Words

if TYPE_CHECKING:
    from drivecars.store import QueueRow

DRAFT_KINDS: tuple[str, ...] = tuple(Drafts.model_fields)  # seller_enquiry, note_summary, rank_reason, handoff_summary
ONE_LINE_KINDS = frozenset({"rank_reason", "handoff_summary", "review_reason"})
SELLER_KINDS = frozenset({"seller_enquiry"})  # texts that go to a seller: no dates, no other listings
VERDICTS = ("pass", "flag", "block")
# The draft rule an edited queue item of each internal kind is checked against (forbidden wording only: an edited
# item is the whole body, so the summary's length and one-line limits do not apply).
EDIT_RULES: dict[str, str] = {"internal_note": "note_summary", "handoff": "handoff_summary", "criteria_request": "note_summary"}
WHOLE_ITEM_CHARS = 8_000  # an edited queue item longer than this is refused (it also bounds the pattern checks)
_BAD_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})  # control, format (bidi, zero-width), line separators
_DISTANCE_FORMATS = frozenset({"km", "miles"})  # item fields shown in one of these display formats are distances

_DIGITS = re.compile(r"\d+")
_SUFFIX = re.compile(r" ?([kKmM])(?![A-Za-z])")  # 28k, $1.2m (m only after a currency sign)
_UNIT = re.compile(r"\s?(?:kms?|kilomet(?:re|er)s?|miles?)(?![A-Za-z])", re.IGNORECASE)
_CURRENCY_TAIL = re.compile(r"(?:\$|\bAUD ?\$?) ?\Z", re.IGNORECASE)  # searched on the few characters before a number
_GROUP_SEPARATORS = frozenset(",  ")
_MULTIPLIER = {"k": 1_000, "m": 1_000_000}
_DATE = re.compile(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)|(?<![\d/])\d{1,2}/\d{1,2}/\d{2,4}(?![\d/])")
_NAME_WORD = re.compile(r"[^\W\d_][\w'-]*")
_SHORT_NAME = 5  # a customer-name word shorter than this counts in lower case only if UPPER
# Name words that are also everyday words: Title-case at a sentence start ("Will you ...", "Mark the ...") they are
# taken as words. Any other name word counts there too ("Finn is keen.").
_COMMON_WORDS = frozenset(
    {"will", "may", "mark", "bill", "rose", "pat", "grant", "hope", "joy", "dawn", "june", "april", "ray", "art", "max", "sky"}
)
_LOOKBACK = 64
_ASK_CHARS = 64
_LINE_CHARS = 200  # a kept text value a problem shows (a shown figure, a field's label or value): one plain line
_NAME_CHARS = 60  # a salesman's name is read to this length (roles reads it the same way, for the intro and the signer)
_WORDS = re.compile(r"\w+")
# The closing of an enquiry (``_closing``): its last sentence before any P.S. A "." after a single letter is an initial
# ("Jack R."), not the end of a sentence.
_POSTSCRIPT = re.compile(r"(?<![\w.])(?:p\.\s?){1,3}s\b\.?|(?<![\w.])ps\b[.:]?", re.IGNORECASE)
_SENTENCE_END = re.compile(r"(?<!\s[A-Za-z])[.!?]+(?=\s|\Z)")
_CLOSING_PHRASE_END = re.compile(r"[,\n]")  # "Kind Regards," ends the phrase that comes before the name
_TRAILING = " \t\r\n.!?,;:-"
_FILLER_WORDS = frozenset({"the", "a", "an", "at", "of", "from", "with", "and", "for", "by", "to", "on", "in"})
_BRANCH_WORDS = 2  # capitalised words after the business's name that are a branch or a place ("Drive Cars Brisbane")


# ---------------------------------------------------------------------------------------------------------
# Output schemas: one per responsibility; unknown keys are errors
# ---------------------------------------------------------------------------------------------------------


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RankEntry(_Out):
    unit_id: str
    reason: str


class RankOutput(_Out):
    """The matcher's answer: the shortlist in order, each unit with a one-line reason."""

    ranked: list[RankEntry]


class EnquiryText(_Out):
    unit_id: str
    item_id: str
    text: str


class WriteOutput(_Out):
    """The writer's answer: the note summary and one enquiry per target."""

    note_summary: str
    enquiries: list[EnquiryText]


class TriageOutput(_Out):
    """The triage bot's answer: its intents only (``triage_schema`` narrows them to the rules block's intent names).
    Code writes the hand-off summary. An answer that still carries a ``summary`` (a recording made before the field
    was dropped) is not refused for it: the field is removed unread, so it is never checked, stored or shown."""

    intents: list[str]

    @model_validator(mode="before")
    @classmethod
    def _drop_old_summary(cls, data: Any) -> Any:
        if isinstance(data, dict) and "summary" in data:
            return {key: value for key, value in data.items() if key != "summary"}
        return data


class ReviewOutput(_Out):
    """A review bot's verdict on one draft."""

    verdict: Literal["pass", "flag", "block"]
    reason: str


@lru_cache(maxsize=32)
def _triage_schema(names: tuple[str, ...]) -> type[TriageOutput]:
    intent = Literal[names]  # type: ignore[valid-type]  # Literal[...] is built from run-time values
    return create_model("TriageOutput", __base__=TriageOutput, intents=(list[intent], ...))


def triage_schema(intents: Iterable[str]) -> type[TriageOutput]:
    """The triage schema for these intent names (replies.intents, so a Stage 2 intent needs no code). One class per
    list of names, so the schema text, and with it the response cache key, stays the same run after run."""
    names = tuple(intents)
    if not names:
        raise ValueError("triage needs at least one intent")
    return _triage_schema(names)


@lru_cache(maxsize=32)
def map_schema(fields: tuple[str, ...], parsers: tuple[str, ...]) -> type[BaseModel]:
    """The mapper's schema: ``{field: {column, parse}}`` for the given fields only, each optional, ``parse`` one of the
    given parsers. Fields are attributes under safe names with the real name as the alias, so a field called "json"
    or "copy" cannot clash with the model's own attributes."""
    entry = create_model("MapEntry", __base__=_Out, column=(str, ...), parse=(Literal[parsers], ...))  # type: ignore[arg-type]  # create_model takes (type, default); Literal[parsers] is not a type to mypy
    spec: dict[str, Any] = {
        f"f{index}": (entry | None, Field(default=None, alias=name)) for index, name in enumerate(fields)
    }
    return create_model("MapOutput", __base__=_Out, **spec)


# ---------------------------------------------------------------------------------------------------------
# The facts a text is checked against
# ---------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class DraftFacts:
    """What a text about one listing, one car or a shortlist must and must not say.

    ``names``: (field, label, value) for each ``must_name`` field the listing has. ``price``: an enquiry's listing's
    own listed price (None when it shows none); ``price_text`` is that price as the pack displays it. ``prices``:
    every listed price of the car(s) the text is about. ``customer``: the customer's name (never in a seller
    message). ``budgets``: the request's money criteria. ``allowed``: words that may appear even though they are part
    of the customer's name (the salesman signs the message with his own). ``years`` and ``kms``: the car's own years
    and odometer readings (``year_text`` and ``km_text`` show them). ``limit_kms`` and ``limit_years``: the request's
    km limit and year range, which only an internal text may state. ``foreign``: ids and regos of other listings and
    cars the bot saw, which a seller message may not name. ``own``: the car's own names with digits in them (its
    title, make, model, variant, listing ids and rego); a number inside one of them is a name, not a figure.
    ``asks``: the questions an enquiry must ask, each found by the pattern group ``ask_<name>`` (``enquiry_facts``).
    ``words`` and ``distance_label``: the pack's words for the retry problems (the unit, the counterparty, the odometer).
    ``needs``: the asks of the deal's stated needs that no listing of the car meets (they are in ``asks`` too).
    The tone of an enquiry (``_tone_problems``): ``business``: the pack's name for the business ("" checks no tone);
    ``owner``: the deal's salesman's first name ("" for a deal with none); ``signer``: the sign-off the enquiry's closing
    must hold ("" when the deal is not known: the sign-off is then not checked); ``opening_chars``, ``business_words``,
    ``introductions`` and ``wording``: the pack's ``enquiry_tone`` (the characters of the opening, the words a business's
    name ends with, the lead-in patterns, and each wording group's reason with its patterns; 0 opening characters read
    the whole text as the opening).
    """

    names: tuple[tuple[str, str, Any], ...] = ()
    price: float | None = None
    price_text: str = ""
    customer: str | None = None
    budgets: tuple[float, ...] = ()
    allowed: tuple[str, ...] = ()
    prices: tuple[float, ...] = ()
    years: tuple[float, ...] = ()
    year_text: str = ""
    kms: tuple[float, ...] = ()
    km_text: str = ""
    foreign: tuple[str, ...] = ()
    limit_kms: tuple[float, ...] = ()
    limit_years: tuple[float, ...] = ()
    own: tuple[str, ...] = ()
    asks: tuple[str, ...] = ()
    words: Words = Words()  # the pack's words, for the problems a retry shows the bot
    distance_label: str = "distance"  # the pack's label of its distance field ("odometer"), for the same problems
    needs: tuple[str, ...] = ()
    business: str = ""
    owner: str = ""
    signer: str = ""
    opening_chars: int = 0
    business_words: tuple[str, ...] = ()
    introductions: tuple[str, ...] = ()
    wording: tuple[tuple[str, tuple[str, ...]], ...] = ()

    def money(self, own_listing_only: bool) -> tuple[float, ...]:
        """The money figures the text may state: the listing's own price, or (internal texts) a listed price, the
        budget and the budget minus a listed price. None at all when nothing is priced."""
        if own_listing_only:
            return (self.price,) if self.price is not None else ()
        if not self.prices:
            return ()
        return (*self.prices, *self.budgets, *(budget - price for budget in self.budgets for price in self.prices))

    def distances(self, own_listing_only: bool) -> tuple[float, ...]:
        """The distances the text may state: the car's odometer readings, and (internal texts) the request's km limit
        and the limit minus a reading. A seller enquiry never states the customer's limits."""
        if own_listing_only:
            return self.kms
        return (*self.kms, *self.limit_kms, *(limit - km for limit in self.limit_kms for km in self.kms))

    def year_values(self, own_listing_only: bool) -> tuple[float, ...]:
        """The years the text may state: the car's own, and (internal texts) the request's year limits."""
        return self.years if own_listing_only else (*self.years, *self.limit_years)


def _blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _is_number(value: Any) -> TypeGuard[float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _alnum(value: Any) -> str:
    return "".join(c for c in str(value).casefold() if c.isalnum())


def _number_text(policy: Policy, definition: FieldDef | None, value: float) -> str:
    """A number the pack's way: its display format (money, km), else plain (a year has no thousands comma)."""
    if definition is not None and definition.type == "int":
        return str(int(value))
    name = (definition.format or definition.type) if definition is not None else "money"
    template = policy.pack.display.get(name) if name != "item_title" else None
    if template:
        try:
            return template.format(value=value)
        except (ValueError, TypeError, KeyError, IndexError):
            pass
    return f"{value:,.0f}"


def _numbers(items: Iterable[Item], names: Iterable[str]) -> tuple[float, ...]:
    wanted = tuple(names)
    return tuple(dict.fromkeys(float(v) for item in items for n in wanted if _is_number(v := item.fields.get(n))))


def _shown_numbers(policy: Policy, names: Sequence[str], values: Sequence[float]) -> str:
    definition = policy.item_def(names[0]) if names else None
    return " or ".join(_number_text(policy, definition, v) for v in values)


def _title_text(policy: Policy, name: str, value: Any) -> str:
    if _is_number(value):
        return _number_text(policy, policy.item_def(name), value)
    return "" if value is None else str(value)


def _own_values(items: Iterable[Item], policy: Policy) -> tuple[str, ...]:
    """The car's own names with digits in them: each listing's id, its rego (the merge key), its title, the title's
    text fields (make, model, variant) and their neighbouring runs, as in "2021 Peugeot 3008 GT", "Peugeot 3008",
    "1234567" or "456K". A value that reads as a price or a distance ("$5,000", "50,000 km") is never a name. A value
    with no letters counts only where it is written as a name (see _own_rx)."""
    template = policy.pack.display.get("item_title", "")
    try:
        title_fields = list(dict.fromkeys(name for _text, name, _spec, _conv in string.Formatter().parse(template) if name))
    except ValueError:
        title_fields = []
    key = policy.rules.merge.key
    found: list[Any] = []
    for item in items:
        found += [item.id, item.unit_key, item.fields.get(key)]
        texts = [value for name in title_fields if isinstance(value := item.fields.get(name), str)]
        found += texts
        # Runs of neighbouring title words ("Peugeot 3008", "3008 GT"): a model with no letters is a name only where it
        # is written beside them (see _own_rx).
        found += [" ".join(texts[i:j]) for i in range(len(texts)) for j in range(i + 2, len(texts) + 1)]
        try:
            found.append(template.format_map({n: _title_text(policy, n, item.fields.get(n)) for n in title_fields}))
        except (ValueError, TypeError, KeyError, IndexError, AttributeError):
            pass
    names = (" ".join(v.split()) for v in found if isinstance(v, str))
    return tuple(
        name
        for name in dict.fromkeys(names)
        if any(c.isdigit() for c in name) and not any(f.currency or f.distance for f in figures(name))
    )


def _car_numbers(items: Sequence[Item], deal: Request | None, policy: Policy) -> dict[str, Any]:
    """The figures a text about these listings may state: prices, years (int fields), odometers (distance fields),
    the request's budgets, km limit and year range, and the car's own names with digits in them."""
    fields = policy.pack.item_fields
    year_names = [n for n, d in fields.items() if d.type == "int"]
    km_names = [n for n, d in fields.items() if d.format in _DISTANCE_FORMATS]
    years, kms = _numbers(items, year_names), _numbers(items, km_names)
    criteria = deal.criteria if deal is not None else {}
    request = policy.pack.request_fields

    def criterion(wanted: Callable[[FieldDef], bool]) -> tuple[float, ...]:
        return tuple(float(v) for name, d in request.items() if wanted(d) and _is_number(v := criteria.get(name)))

    distance_label = next((d.label for d in fields.values() if d.format in _DISTANCE_FORMATS), "distance")
    return {
        "words": policy.words,
        "distance_label": distance_label,
        "prices": _numbers(items, policy.price_fields),
        "years": years,
        "year_text": _shown_numbers(policy, year_names, years),
        "kms": kms,
        "km_text": _shown_numbers(policy, km_names, kms),
        "budgets": criterion(lambda d: d.type == "money"),
        "limit_kms": criterion(lambda d: d.format in _DISTANCE_FORMATS),
        "limit_years": criterion(lambda d: d.type == "int"),
        "own": _own_values(items, policy),
    }


def _one_line(value: Any) -> str:
    """A value as one plain line: control and invisible characters become spaces, whitespace is collapsed."""
    return " ".join("".join(" " if unicodedata.category(c) in _BAD_CATEGORIES else c for c in str(value)).split())


def first_name(owner: str | None) -> str:
    """The first word of a salesman's name, as a message shows it ("" for none): read to ``_NAME_CHARS`` characters."""
    text = _one_line(owner or "")
    return (text[:_NAME_CHARS].rstrip() if len(text) > _NAME_CHARS else text).split(" ")[0]


def signer_for(owner: str | None, policy: Policy) -> str:
    """The sign-off an enquiry for a deal with this salesman ends with: ``routing.owner_signer`` with his first name, or
    ``routing.admin_signer`` for a deal with no salesman. The text the writer is given as its signer (``roles``)."""
    first = first_name(owner)
    routing = policy.rules.routing
    try:
        return _one_line((routing.owner_signer if first else routing.admin_signer).format_map({"owner": first} if first else {}))
    except (ValueError, TypeError, KeyError, IndexError, AttributeError):
        return ""  # a template that cannot be rendered (config refuses one at load): the sign-off is not checked


def _tone_facts(deal: Request | None, policy: Policy) -> dict[str, Any]:
    """The part of an enquiry's facts that its tone is checked against: the pack's business and ``enquiry_tone``, and the
    deal's salesman and sign-off (none when the deal is not known)."""
    tone = policy.pack.enquiry_tone
    return {
        "business": _one_line(policy.pack.title),
        "owner": first_name(deal.owner) if deal is not None else "",
        "signer": signer_for(deal.owner, policy) if deal is not None else "",
        "opening_chars": tone.opening_chars,
        "business_words": tuple(tone.business_words),
        "introductions": tuple(tone.introductions),
        "wording": tuple((check.reason, tuple(check.patterns)) for check in tone.wording.values()),
    }


def enquiry_facts(
    item: Item,
    deal: Request | None,
    policy: Policy,
    *,
    allowed: Iterable[str] = (),
    foreign: Iterable[str] = (),
    needs: Iterable[str] = (),
) -> DraftFacts:
    """The facts a seller enquiry about ``item`` is checked against (``drafts.seller_enquiry``).

    ``foreign``: the ids and regos of every other listing and car the writer saw; the listing's own id, its rego and
    anything it must name are dropped from it, as is anything shorter than 3 letters and digits.
    ``needs``: the ``ask`` of each stated need of the deal that no listing of the car meets (the caller decides that).
    The questions the enquiry must ask (``asks``) are ``must_ask``, then the price when the listing shows none, then
    those needs.
    ``approve --edit`` rebuilds the same facts from the store when a person edits an enquiry, for ``edit_validator``.
    """
    rule = policy.rules.drafts.seller_enquiry
    names: list[tuple[str, str, Any]] = []
    value: Any
    for name in rule.must_name:
        if name == "id":
            label, value = f"{policy.word('item')} id", item.id
        else:
            label = policy.item_label(name)
            value = item.fields.get(name)
            if _blank(value):
                value = item.text.get(name)
            if _blank(value) and name == policy.rules.merge.key:
                value = item.unit_key
        if not _blank(value):
            names.append((name, label, value))
    numbers = _car_numbers([item], deal, policy)
    price = numbers["prices"][0] if numbers["prices"] else None
    own = {_alnum(v) for v in (item.id, item.unit_key, *(value for _n, _l, value in names)) if v is not None}
    others = tuple(dict.fromkeys(v for v in foreign if len(_alnum(v)) >= 3 and _alnum(v) not in own))
    unmet = tuple(dict.fromkeys(needs))
    asks = tuple(dict.fromkeys([*rule.must_ask, *([PRICE_ASK] if price is None else []), *unmet]))
    return DraftFacts(
        names=tuple(names),
        price=price,
        price_text=_number_text(policy, None, price) if price is not None else "",
        customer=deal.customer if deal is not None else None,
        allowed=tuple(allowed),
        foreign=others,
        asks=asks,
        needs=unmet,
        **numbers,
        **_tone_facts(deal, policy),
    )


def car_facts(items: Sequence[Item], deal: Request | None, policy: Policy) -> DraftFacts:
    """The facts a rank reason about one car (its usable listings) is checked against."""
    return DraftFacts(**_car_numbers(items, deal, policy))


def shortlist_facts(cars: Iterable[DraftFacts]) -> DraftFacts:
    """The facts a note summary about several cars is checked against: every car's facts together."""
    found = list(cars)

    def joined(name: str) -> tuple[Any, ...]:
        return tuple(dict.fromkeys(v for f in found for v in getattr(f, name)))

    def texts(name: str) -> str:
        return " or ".join(dict.fromkeys(t for f in found if (t := getattr(f, name))))

    return DraftFacts(
        prices=joined("prices"), budgets=joined("budgets"), years=joined("years"), kms=joined("kms"),
        year_text=texts("year_text"), km_text=texts("km_text"), limit_kms=joined("limit_kms"),
        limit_years=joined("limit_years"), own=joined("own"),
        words=found[0].words if found else Words(), distance_label=found[0].distance_label if found else "distance",
    )  # fmt: skip


# ---------------------------------------------------------------------------------------------------------
# The facts kept with a queued seller enquiry, for approve
# ---------------------------------------------------------------------------------------------------------


LISTING_FACTS = ("names", "price", "price_text", "prices", "years", "year_text", "kms", "km_text", "own")
KEPT_FACTS = (*LISTING_FACTS, "foreign", "needs")  # kept_facts adds "must_name"


def facts_digest(facts: DraftFacts | Mapping[str, Any]) -> str:
    """The sha256 of a seller enquiry's listing facts (``LISTING_FACTS`` of its ``DraftFacts``, as canonical JSON),
    kept in the queue item's meta as ``facts_digest``. ``approve --edit`` rebuilds the facts from the --inbox it is
    given and compares digests, so an edit is checked against the data the enquiry was drafted from; approve hashes
    the facts kept with the item (``kept_facts``, which hash the same) before it checks the text against them.

    Only what the inbox's files decide is in it. The deal's part (customer, budgets, limits, the owner's name) is
    read from the store, can change in a later run, and must never be derivable from meta; ``foreign`` depends on
    the cars the writer saw that day, which the inbox alone cannot rebuild. A kept copy that lacks one of the listing
    facts raises KeyError."""
    data = {name: facts[name] if isinstance(facts, Mapping) else getattr(facts, name) for name in LISTING_FACTS}
    text = json.dumps(data, sort_keys=True, ensure_ascii=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def kept_facts(facts: DraftFacts, rules: Rules, *, shown: Callable[[str], str | None]) -> dict[str, Any]:
    """What a seller enquiry's queue item keeps (its own ``check_facts`` column, written once when it is queued and
    never changed) of the facts its text was checked against, so approve can check the text again under the rules of
    its own day (``facts_from_kept``): the listing's facts as the run built them from the day's files and the store's
    overlay (``LISTING_FACTS``, which ``facts_digest`` covers), the ids and regos of the other listings the writer saw
    (``foreign``), the asks of the deal's unmet needs (``needs``) and the fields ``drafts.seller_enquiry.must_name``
    listed (``must_name``). Never the deal's own part (customer, budgets, limits, the salesman): approve reads it from
    the store.

    ``shown`` gives each other listing's id or rego as the writer saw it, the way the rest of the state keeps a flagged
    value: a flagged id as its stand-in, which a draft that names it still names, and None (left out) for a flagged
    merge key, which the writer saw only as "(flagged)". The run's own check used the values as read. Plain JSON
    values: a value JSON has no type for becomes its text, as when the facts are hashed."""
    data: dict[str, Any] = {name: getattr(facts, name) for name in LISTING_FACTS}
    data["foreign"] = list(dict.fromkeys(ref for value in facts.foreign if (ref := shown(value)) is not None))
    data["needs"] = list(facts.needs)
    data["must_name"] = list(rules.drafts.seller_enquiry.must_name)
    kept: dict[str, Any] = json.loads(json.dumps(data, ensure_ascii=True, default=str))
    return kept


def _kept_list(kept: Mapping[str, Any], name: str, wanted: Callable[[Any], bool]) -> list[Any]:
    value = kept.get(name)
    if not isinstance(value, list) or not all(wanted(v) for v in value):
        raise ValueError(f"check_facts.{name} is not a list of the values it holds")
    return value


def _is_text(value: Any) -> bool:
    return isinstance(value, str)


def _is_line(value: Any, *, blank: bool = True) -> bool:
    """A kept text value a problem shows as it is (a shown figure, a field's label or text value): one plain line of
    at most _LINE_CHARS characters, with no line break or control character. ``blank`` False: not empty either."""
    return isinstance(value, str) and (blank or bool(value.strip())) and len(value) <= _LINE_CHARS \
        and not _bad_characters(value, "")  # fmt: skip


def _is_ask(value: Any) -> bool:
    """An ask name (``ask_<name>`` finds the question), a kept value outside the digest that a problem shows: one
    plain line of at most 64 characters."""
    return isinstance(value, str) and 0 < len(value) <= _ASK_CHARS and not _bad_characters(value, "")


def facts_from_kept(kept: Any, deal: Request | None, policy: Policy) -> DraftFacts:
    """The facts a pending seller enquiry is checked against at approve: the facts kept with it (``kept_facts``),
    with the deal's part as the store holds it now (the customer, the budget and limits, the salesman's first name,
    who may sign), and today's rules and pack words. The questions it must ask are today's ``must_ask``, the price
    when the listing shows none, and the needs kept with it; the fields it must name are the kept ones that today's
    ``must_name`` still lists (a field it adds is ``names_added``). Raises ValueError when the kept facts cannot be
    read: not an object, a value of the wrong type, or a value a problem shows that is not one plain line (``_is_line``,
    ``_is_ask``)."""
    if not isinstance(kept, Mapping):
        raise ValueError("check_facts is not an object")
    names: list[tuple[str, str, Any]] = []
    for entry in _kept_list(kept, "names", lambda v: isinstance(v, list) and len(v) == 3):
        name, label, value = entry
        if not (_is_line(name, blank=False) and _is_line(label, blank=False)
                and (_is_number(value) or _is_line(value, blank=False))):  # fmt: skip
            raise ValueError("check_facts.names holds an entry that is not a field, its label and its value")
        names.append((name, label, value))
    price = kept.get("price")
    texts = {name: kept.get(name) for name in ("price_text", "year_text", "km_text")}
    if (price is not None and not _is_number(price)) or not all(_is_line(v) for v in texts.values()):
        raise ValueError("check_facts holds a price, or a shown figure that is not one plain line")
    numbers = {name: tuple(float(v) for v in _kept_list(kept, name, _is_number)) for name in ("prices", "years", "kms")}
    own, foreign, _listed = (tuple(_kept_list(kept, name, _is_text)) for name in ("own", "foreign", "must_name"))
    needs = tuple(_kept_list(kept, "needs", _is_ask))
    rule = policy.rules.drafts.seller_enquiry
    current = _car_numbers([], deal, policy)  # the deal's part only: the listing's numbers are the kept ones
    return DraftFacts(
        names=tuple(entry for entry in names if entry[0] in rule.must_name),
        price=float(price) if price is not None else None,
        price_text=str(texts["price_text"]),
        customer=deal.customer if deal is not None else None,
        budgets=current["budgets"],
        allowed=tuple((deal.owner or "").split()[:1]) if deal is not None else (),
        prices=numbers["prices"],
        years=numbers["years"],
        year_text=str(texts["year_text"]),
        kms=numbers["kms"],
        km_text=str(texts["km_text"]),
        foreign=foreign,
        limit_kms=current["limit_kms"],
        limit_years=current["limit_years"],
        own=own,
        asks=tuple(dict.fromkeys([*rule.must_ask, *([PRICE_ASK] if price is None else []), *needs])),
        words=policy.words,
        distance_label=current["distance_label"],
        needs=needs,
        **_tone_facts(deal, policy),
    )


def names_added(kept: Mapping[str, Any], policy: Policy) -> list[str]:
    """A problem for each field today's ``drafts.seller_enquiry.must_name`` lists that it did not list when the text
    was checked: the kept facts do not hold its value, so the text cannot be checked for it (fail closed). Call it
    after ``facts_from_kept`` has read the kept facts."""
    then = set(kept.get("must_name") or ())
    problems = []
    for name in policy.rules.drafts.seller_enquiry.must_name:
        if name not in then:
            label = f"{policy.word('item')} id" if name == "id" else policy.item_label(name)
            problems.append(f"must now name the {label} (drafts.seller_enquiry.must_name), which the facts kept with it do not hold")
    return problems


# ---------------------------------------------------------------------------------------------------------
# Figures: every number a text states
# ---------------------------------------------------------------------------------------------------------


class Figure(NamedTuple):
    """One number in a text. ``money``: it counts as a money figure. ``year_like``: a bare four-digit whole number
    (a year, or an amount). ``currency``: it has a "$" or "AUD" before it."""

    value: float
    money: bool
    distance: bool
    year_like: bool
    currency: bool


def figures(text: str) -> list[Figure]:
    """Every number the text states, in order, in one pass over its digit runs (no backtracking regex).

    A run with a letter or "_" right before it, or "-"/"/" after a letter (A-102, CX-5, D/4), or a letter or digit
    right after it once any suffix or unit is read (456DEF, 4x4, 2WD), is part of a word and is skipped whole.
    """
    return [figure for _start, _end, figure in _scan(text)]


def _scan(text: str) -> list[tuple[int, int, Figure]]:
    """``figures`` with where each one sits: from its currency sign (or first digit) to the end of its suffix or unit."""
    atoms = [(m.start(), m.end()) for m in _DIGITS.finditer(text)]
    size, count, i = len(text), len(atoms), 0
    out: list[tuple[int, int, Figure]] = []
    while i < count:
        start, end = atoms[i]
        i += 1
        before = text[start - 1] if start else " "
        if before.isalpha() or before == "_" or (before in "-/" and start >= 2 and text[start - 2].isalpha()):
            continue
        digits, grouped, decimal = text[start:end], False, ""
        if end - start <= 3:  # thousands groups: 37,000 / 37 000 / 1,234,567
            while i < count and atoms[i][0] == end + 1 and text[end] in _GROUP_SEPARATORS and atoms[i][1] - atoms[i][0] == 3:
                digits += text[atoms[i][0] : atoms[i][1]]
                end, grouped = atoms[i][1], True
                i += 1
        if i < count and end < size and text[end] == "." and atoms[i][0] == end + 1:  # 37.5
            decimal = text[end : atoms[i][1]]
            end = atoms[i][1]
            i += 1
        sign = _CURRENCY_TAIL.search(text, max(0, start - 6), start)
        currency = sign is not None
        value = float(digits + decimal)
        position, suffix = end, ""
        found = _SUFFIX.match(text, position)
        if found and (found.group(1) in "kK" or currency):
            suffix = found.group(1).lower()
            value *= _MULTIPLIER[suffix]
            position = found.end()
        unit = _UNIT.match(text, position)
        if unit is not None:
            position = unit.end()
        if position < size and (text[position].isalnum() or text[position] == "_"):
            continue
        distance = unit is not None
        year_like = not (currency or suffix or grouped or decimal or distance) and len(digits) == 4
        money = not distance and (currency or bool(suffix) or grouped or value >= 1000)
        out.append((sign.start() if sign is not None else start, position, Figure(value, money, distance, year_like, currency)))
    return out


_ID_LABEL = r"(?:listing|ad|id|rego|plate|registration|stock)\s*[:#]?\s*"


@lru_cache(maxsize=1024)
def _own_rx(value: str) -> re.Pattern[str] | None:
    """One of the car's own names as a whole token in any case, its words split by any spaces.

    A name with no letters in it ("1234567", "38000", a model such as "3008") counts only where it is written as a
    name: after a label ("listing 38000", "rego: 38000", "ad #38000"), or inside a longer own name that has letters
    ("Peugeot 3008", the whole title). Anywhere else the same number is a figure, so a numeric id or model that equals
    the budget or another amount cannot carry it into a message."""
    words = value.split()
    if not words:
        return None
    body = r"\s+".join(map(re.escape, words))
    if not any(c.isalpha() for c in value):
        body = _ID_LABEL + body
    return re.compile(r"(?<!\w)" + body + r"(?!\w)", re.IGNORECASE)


def _checked_figures(text: str, own: Sequence[str]) -> list[Figure]:
    """The figures of a text less those inside one of the car's own names ("Peugeot 3008", "listing 1234567", "rego
    456K"). Only those spans are left out: a figure that merely touches one ("AUD 3008", "3008 km", or "3,000" by
    a Mazda 3) is still a figure."""
    spans = sorted(m.span() for value in own if (found := _own_rx(value)) is not None for m in found.finditer(text))
    if not spans:
        return figures(text)
    starts = [start for start, _end in spans]
    reach = list(accumulate((end for _start, end in spans), max))  # the furthest end of any span starting by here
    out: list[Figure] = []
    for start, end, figure in _scan(text):
        at = bisect_right(starts, start) - 1
        if not (at >= 0 and reach[at] >= end):
            out.append(figure)
    return out


def money_figures(text: str) -> list[float]:
    """The money amounts a text states with a currency sign ("$37,990", "$43k", "AUD 37500"), in order."""
    return [value for _start, _end, value in money_spans(text)]


def money_spans(text: str) -> list[tuple[int, int, float]]:
    """``money_figures`` with where each amount sits: (start, end, amount)."""
    return [(start, end, f.value) for start, end, f in _scan(text) if f.currency and not f.distance]


# ---------------------------------------------------------------------------------------------------------
# Text checks
# ---------------------------------------------------------------------------------------------------------


@lru_cache(maxsize=2048)
def _rx(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)  # config.py compiles every pattern the same way at load


@lru_cache(maxsize=1024)
def _ref_rx(value: str) -> re.Pattern[str] | None:
    """An id or rego written with or without spaces and hyphens ("B-201", "b 201", "999 ZZZ")."""
    chars = [re.escape(c) for c in _alnum(value)]
    return re.compile(r"(?<![^\W_])" + r"[\s-]?".join(chars) + r"(?![^\W_])", re.IGNORECASE) if chars else None


def _named(text: str, value: Any) -> bool:
    """Whether the text names a value: a whole number as a number of its own, anything else ignoring case, spaces
    and punctuation ("456 DEF" names 456DEF, "CX5" names CX-5)."""
    if _is_number(value) and float(value).is_integer():
        return re.search(rf"(?<!\d){int(value)}(?!\d)", text) is not None
    wanted = _alnum(value)
    return not wanted or wanted in _alnum(text)


def _shown(value: Any) -> str:
    if _is_number(value) and float(value).is_integer():
        return str(int(value))
    return show_value(value)


def _bad_characters(text: str, allowed: str = "\n\r") -> bool:
    return any(unicodedata.category(c) in _BAD_CATEGORIES for c in text if c not in allowed)


def _sentence_start(text: str, position: int) -> bool:
    """Whether a word at ``position`` starts the text or a sentence (after ". ", "! " or "? ")."""
    i, steps = position - 1, 0
    while i >= 0 and text[i].isspace():
        if steps >= _LOOKBACK:
            return False
        i, steps = i - 1, steps + 1
    return i < 0 or text[i] in ".!?"


def _has_customer_name(text: str, facts: DraftFacts) -> bool:
    """The customer's full name in any case, or one of its words: Title-case and UPPER forms always, lower case for
    words of 5 letters or more. A common word (_COMMON_WORDS) at a sentence start ("Will you ...") is taken as a
    plain word; any other name word there is a name ("Finn is keen.")."""
    customer = " ".join((facts.customer or "").split())
    if not customer:
        return False
    allowed = {word.casefold() for phrase in facts.allowed for word in _NAME_WORD.findall(phrase)}
    named = {_alnum(value) for _name, _label, value in facts.names}
    if " " in customer and re.search(rf"(?<!\w){re.escape(customer)}(?!\w)", text, re.IGNORECASE):
        return True
    for word in _NAME_WORD.findall(customer):
        if len(word) < 2 or word.casefold() in allowed or _alnum(word) in named:
            continue
        title = word[:1].upper() + word[1:].lower()
        forms = {title, word.upper(), *([word.lower()] if len(word) >= _SHORT_NAME else [])}
        for form in forms:
            for found in re.finditer(rf"(?<!\w){re.escape(form)}(?!\w)", text):
                common = form == title and form != word.upper() and word.casefold() in _COMMON_WORDS
                if not (common and _sentence_start(text, found.start())):
                    return True
    return False


def _forbidden(text: str, rule: DraftRule, rules: Rules) -> list[str]:
    return [
        f"uses {group} wording, which is not allowed here"
        for group in rule.forbidden
        if any(_rx(pattern).search(text) for pattern in rules.patterns.get(group, ()))
    ]


def _figure_problems(text: str, rule: DraftRule, facts: DraftFacts) -> list[str]:
    """The one fact check: every distance, year and money figure against what this text may state (the figures
    inside the car's own names, such as a model "3008", are names)."""
    own = rule.price_figures == "own_listing_only"
    unpriced = facts.price is None if own else not facts.prices
    allowed, kms, years = facts.money(own), facts.distances(own), facts.year_values(own)
    problems: dict[str, str] = {}  # one problem per kind, in the order found
    for figure in _checked_figures(text, facts.own):
        if figure.distance:
            if not any(abs(figure.value - km) < 0.5 for km in kms):
                problems.setdefault("km", f"names a distance other than the {facts.words.unit}'s {facts.distance_label} "
                                    f"({facts.km_text})" if facts.kms else f"names a distance, but the listing shows no "
                                    f"{facts.distance_label} reading")  # fmt: skip
            continue
        if not figure.money or (figure.year_like and any(abs(figure.value - y) < 0.5 for y in years)):
            continue
        if unpriced:
            problems.setdefault("unpriced", "")
        elif any(abs(figure.value - amount) < 0.5 for amount in allowed):
            continue
        elif figure.year_like and 1900 <= figure.value <= 2100:
            problems.setdefault("year", f"names a year other than the {facts.words.unit}'s own ({facts.year_text})")
        elif own:
            problems.setdefault("money", f"names a price other than the listing's own price ({facts.price_text}); quote no other")
        else:
            problems.setdefault("money", "names a money figure that is not one of its facts (a listed price, the budget, "
                                "or the budget minus a listed price)")  # fmt: skip
    if unpriced and "$" in text:
        problems.setdefault("unpriced", "")
    if "unpriced" in problems:
        problems["unpriced"] = (
            "has a money figure, but the listing shows no price: ask for the price with no figure"
            if own
            else "has a money figure, but there is no listed price to quote"
        )
    return list(problems.values())


def _asked(text: str, ask: str, rules: Rules) -> bool:
    """Whether the text asks the question ``ask``: a pattern of the group ask_<ask> matches (no group: it does not)."""
    return any(_rx(pattern).search(text) for pattern in rules.patterns.get(f"{ASK_GROUP_PREFIX}{ask}", ()))


def asks_missing(text: str, rules: Rules, asks: Iterable[str]) -> list[str]:
    """The questions of ``asks`` the text does not ask (``ask_<name>`` finds each one; a missing group finds none)."""
    return [ask for ask in asks if not _asked(text, ask, rules)]


def _facts_problems(text: str, rule: DraftRule, facts: DraftFacts, rules: Rules, *, asks: bool = True) -> list[str]:
    problems = [
        f"does not name the {label} ({_shown(value)})" for _name, label, value in facts.names if not _named(text, value)
    ]
    if asks:
        wanted = ", ".join(facts.asks)
        problems += [
            f"does not ask about '{ask}' (this enquiry must ask about: {wanted})"
            for ask in asks_missing(text, rules, facts.asks)
        ]
    if "customer_name" in rule.must_not_include and _has_customer_name(text, facts):
        problems.append(f"contains the customer's name, which never goes to a {facts.words.counterparty}")
    if "budget_figure" in rule.must_not_include:
        found = _checked_figures(text, facts.own)
        budget = [f for f in found if f.money and any(abs(f.value - b) < 0.5 for b in facts.budgets)]
        if any(facts.price is None or abs(f.value - facts.price) >= 0.5 for f in budget):
            problems.append(f"contains the customer's budget, which never goes to a {facts.words.counterparty}")
    if any((rx := _ref_rx(value)) is not None and rx.search(text) for value in facts.foreign):
        problems.append(f"names another listing or {facts.words.unit}; write only about this listing")
    if rule.price_figures != "none":
        problems += _figure_problems(text, rule, facts)
    return problems


@lru_cache(maxsize=64)
def _business_rx(business: str, *, the: bool = False) -> re.Pattern[str]:
    """The business's name as words, in any case and spacing; a longer word ("Drive Carsonville") is not the name."""
    words = r"\s+".join(re.escape(word) for word in business.split())
    return re.compile((r"(?:the\s+)?" if the else r"(?<!\w)") + words + r"(?!\w)", re.IGNORECASE)


@lru_cache(maxsize=64)
def _other_business_rx(words: tuple[str, ...]) -> re.Pattern[str]:
    """"from" and a name: capitalised words that end in one of the pack's business words ("from Coast Motors"). The name,
    business word included, is the group ``name``. Four name words at most, so it runs in time linear in the text."""
    kinds = "|".join(r"\s+".join(re.escape(part) for part in word.split()) for word in sorted(words, key=len, reverse=True))
    name = r"(?:(?-i:[A-Z0-9])[\w&'\N{RIGHT SINGLE QUOTATION MARK}.-]*\s+){1,4}?(?:" + kinds + ")"
    return re.compile(r"\bfrom\s+(?P<name>" + name + r")(?!\w)", re.IGNORECASE)


def _closing(text: str) -> tuple[int, str]:
    """Where the closing of an enquiry starts in ``text`` and what it says: its last sentence before any P.S. (a closing
    of one word, "Regards", goes with the sentence before it). A "." after a single letter ("Jack R.") ends no sentence."""
    postscript = _POSTSCRIPT.search(text)
    head = (text[: postscript.start()] if postscript else text).rstrip(_TRAILING)
    ends = [match.end() for match in _SENTENCE_END.finditer(head)]
    start = ends[-1] if ends else 0
    if ends and len(_WORDS.findall(head, start)) == 1:
        start = ends[-2] if len(ends) > 1 else 0
    return start, head[start:]


def _last_run(words: list[str], run: list[str]) -> int | None:
    """Where the words of ``run`` last come one after the other in ``words`` (None if they never do)."""
    size = len(run)
    for at in range(len(words) - size, -1, -1):
        if words[at : at + size] == run:
            return at
    return None


def _names_someone(closing: str, known: set[str], business_end: str) -> bool:
    """Whether a closing names a person: a capitalised word that is neither a word of the sign-off or of the business's
    name nor a branch or a place right after it ("Drive Cars Brisbane"). The phrase before the name ("Kind Regards,") is
    not read."""
    phrase = _CLOSING_PHRASE_END.search(closing)
    first = _WORDS.search(closing)
    after = phrase.end() if phrase else (first.end() if first else len(closing))
    branch = 0  # capitalised words still allowed after the business's name
    for found in _WORDS.finditer(closing, after):
        word = found.group()
        if word.casefold() in known:
            branch = _BRANCH_WORDS if word.casefold() == business_end else 0
        elif not word[0].isupper():
            branch = 0
        elif branch == 0:
            return True
        else:
            branch -= 1
    return False


def _signoff(region_start: int, closing: str, facts: DraftFacts) -> int | None:
    """Where in the text the sign-off starts if the closing (that starts at ``region_start``) is the deal's, else None.

    A deal with a salesman: the closing names him by his first name, alone or with a surname, an initial, a role, the
    business or a branch. A deal with none (or a signer that holds no first name): the closing holds the signer's words
    (the admin's: "The Drive Cars team", "the team at Drive Cars") or just the business's name, and names no person."""
    words = [(found.start() + region_start, found.group().casefold()) for found in _WORDS.finditer(closing)]
    folded = [word for _, word in words]
    signer = [word.casefold() for word in _WORDS.findall(facts.signer)]
    person = [word.casefold() for word in _WORDS.findall(facts.owner)]
    if person and _last_run(signer, person) is not None:
        at = _last_run(folded, person)
        return None if at is None else words[at][0]
    wanted = [word for word in signer if word not in _FILLER_WORDS]
    business = [word.casefold() for word in _WORDS.findall(facts.business)]
    have = set(folded)
    if not ((wanted and have.issuperset(wanted)) or (business and have.issuperset(business))):
        return None
    if _names_someone(closing, {*wanted, *business, *_FILLER_WORDS}, business[-1] if business else ""):
        return None
    return next(start for start, word in words if word in wanted or word in business)


def _tone_problems(text: str, facts: DraftFacts) -> list[str]:
    """The tone of a seller enquiry (``facts.business`` empty: not checked), each problem a line of its own:

    * the business is not named in its opening: the first ``facts.opening_chars`` characters, the sign-off left out;
    * a business other than ours is named as the writer's: each ``introductions`` pattern's ``business`` group, and
      "from" and a name that ends in one of ``business_words``, in the opening (the first ``opening_chars`` characters)
      or the closing (its last sentence, before any P.S.);
    * its closing is not the deal's sign-off (``facts.signer``; not checked when the deal is unknown): the last sentence
      before any P.S. must name the salesman, or on a deal with none the admin, and no other person (``_signoff``);
    * a wording group of the pack's ``enquiry_tone`` finds its wording: the group's reason.
    The patterns read the text with its whitespace collapsed to single spaces. Problems are the pack's own words."""
    if not facts.business:
        return []
    problems: list[str] = []
    flat = " ".join(text.split())
    region_start, closing = _closing(text)
    start = _signoff(region_start, closing, facts) if facts.signer else None
    body = flat if start is None else " ".join(text[:start].split())
    opening = body[: facts.opening_chars or None]
    if not _business_rx(facts.business).search(opening):
        problems.append(f"does not name the business in its opening ({show_value(facts.business)})")
    named_ours = _business_rx(facts.business, the=True)
    other = False
    for pattern in facts.introductions:
        if OWNER_MARK in pattern:
            if not facts.owner:
                continue  # a deal with no salesman is not written as one
            pattern = pattern.replace(OWNER_MARK, re.escape(facts.owner))
        if any(
            (named := found.groupdict().get("business")) and not named_ours.match(named)
            for found in _rx(pattern).finditer(flat)
        ):
            other = True
            break
    if not other and facts.business_words:
        said_from = _other_business_rx(facts.business_words)
        other = any(
            not named_ours.match(found["name"]) for part in (opening, " ".join(closing.split())) for found in said_from.finditer(part)
        )
    if other:
        problems.append(f"names a business other than {show_value(facts.business)} as its own")
    if facts.signer and start is None:
        problems.append(f"does not end with its sign-off ({show_value(facts.signer)})")
    for reason, patterns in facts.wording:
        if reason not in problems and any(_rx(pattern).search(flat) for pattern in patterns):
            problems.append(reason)
    return problems


def check_text(
    text: str, kind: str, rules: Rules, facts: DraftFacts | None = None, *, whole_item: bool = False, asks: bool = True
) -> list[str]:
    """Problems with one text under the rules block's ``drafts.<kind>`` rule; an empty list means it may be used.

    ``kind`` is one of DRAFT_KINDS. ``facts`` are needed when the rule names fields, excludes the customer's name or
    budget, or allows only the listing's own price; without them such a text is refused (fail closed). With facts,
    every figure is checked (``_figure_problems``); without them an internal text's figures are not. A text over its
    length limit is refused on that alone. ``whole_item`` checks an edited queue item: control characters (tabs and
    line breaks are fine), at most WHOLE_ITEM_CHARS characters, and forbidden wording. ``asks`` False leaves the
    questions it must ask out (``EditCheck`` reports them as warnings instead).
    """
    if kind not in DRAFT_KINDS:
        raise ValueError(f"unknown draft kind {kind!r}; use one of {', '.join(DRAFT_KINDS)}")
    rule: DraftRule = getattr(rules.drafts, kind)
    if not isinstance(text, str) or not text.strip():
        return ["is empty"]
    problems: list[str] = []
    if _bad_characters(text, "\n\r\t" if whole_item else "\n\r"):
        problems.append("contains control or invisible formatting characters")
    if whole_item:
        if len(text) > WHOLE_ITEM_CHARS:
            return [*problems, f"is {len(text)} characters long; an edited item may have at most {WHOLE_ITEM_CHARS}"]
        return problems + _forbidden(text, rule, rules)
    if kind in ONE_LINE_KINDS and ("\n" in text or "\r" in text):
        problems.append("must be one line")
    if len(text) > rule.max_chars:
        return [*problems, f"is {len(text)} characters long; the limit is {rule.max_chars}"]
    problems += _forbidden(text, rule, rules)
    if kind in SELLER_KINDS and _DATE.search(text):
        counterparty = facts.words.counterparty if facts is not None else Words().counterparty
        problems.append(f"contains a date; a message to a {counterparty} gives no dates")
    if rule.price_figures == "none" and ("$" in text or any(f.money and not f.year_like for f in figures(text))):
        problems.append("may not state any price")
    if facts is not None:
        problems += _facts_problems(text, rule, facts, rules, asks=asks)
        if kind in SELLER_KINDS:
            problems += _tone_problems(text, facts)
    elif rule.must_name or rule.must_not_include or rule.price_figures == "own_listing_only":
        problems.append("cannot be checked without its listing facts, so it is refused")
    return problems


# ---------------------------------------------------------------------------------------------------------
# Answer checks, one per responsibility
# ---------------------------------------------------------------------------------------------------------


def check_rank(output: RankOutput, candidates: Mapping[str, DraftFacts], size: int, rules: Rules) -> list[str]:
    """A ranking: ``candidates`` maps each eligible unit id to its facts (``car_facts``).

    The ids must be eligible ones, each once, exactly ``size`` of them; with ``shortlist.unpriced: after_priced`` no
    unpriced car may sit above a priced one; each reason must pass ``drafts.rank_reason`` and state only its own
    car's figures (none at all for a car with no listed price).
    """
    problems: list[str] = []
    count = len(output.ranked)
    if count != size:
        problems.append(f"ranked has {count} entr{'y' if count == 1 else 'ies'}; it must have exactly {size}")
    ids = ", ".join(show_value(key) for key in candidates)
    seen: dict[str, int] = {}
    first_unpriced: tuple[int, str] | None = None
    reported = False
    for n, entry in enumerate(output.ranked, 1):
        key = entry.unit_id
        facts = candidates.get(key)
        if facts is None:
            problems.append(f"ranked entry {n}: unit_id is not one of the eligible ids ({ids})")
        elif key in seen:
            problems.append(f"ranked entry {n}: unit_id repeats entry {seen[key]}")
        else:
            seen[key] = n
            if not facts.prices:
                first_unpriced = first_unpriced or (n, key)
            elif first_unpriced is not None and not reported and rules.shortlist.unpriced == "after_priced":
                at, unpriced = first_unpriced
                problems.append(
                    f"ranked entry {at}: {facts.words.unit} {show_value(unpriced)} has no listed price, so it goes below "
                    f"every priced {facts.words.unit}"
                )
                reported = True
        where = f"ranked entry {n} reason" + (f" ({show_value(key)})" if facts is not None else "")
        problems += [f"{where}: {p}" for p in check_text(entry.reason, "rank_reason", rules, facts)]
    return problems


class TargetFacts(NamedTuple):
    """One enquiry target: the car, the listing to write to, and that listing's facts."""

    unit_id: str
    item_id: str
    facts: DraftFacts


def check_write(
    output: WriteOutput, targets: Sequence[TargetFacts], rules: Rules, *, note: DraftFacts | None = None
) -> list[str]:
    """The writer's answer: the note summary (``drafts.note_summary``, against the shortlist's facts ``note``) and
    exactly one enquiry per target, each checked against ``drafts.seller_enquiry`` with that listing's facts."""
    problems = [f"note_summary: {p}" for p in check_text(output.note_summary, "note_summary", rules, note)]
    wanted = {(t.unit_id, t.item_id): t for t in targets}
    pairs = ", ".join(f"{show_value(c)}/{show_value(lid)}" for c, lid in wanted) or "none"
    seen: dict[tuple[str, str], int] = {}
    for n, enquiry in enumerate(output.enquiries, 1):
        pair = (enquiry.unit_id, enquiry.item_id)
        target = wanted.get(pair)
        if target is None:
            problems.append(f"enquiries entry {n}: is not one of the enquiry targets (unit_id/item_id: {pairs})")
            continue
        if pair in seen:
            problems.append(f"enquiries entry {n}: repeats entry {seen[pair]} (one enquiry per target)")
            continue
        seen[pair] = n
        where = f"enquiries entry {n} ({show_value(target.item_id)})"
        problems += [f"{where}: {p}" for p in draft_problems(ENQUIRY, enquiry.text, rules, target.facts)]
    for pair, target in wanted.items():
        if pair not in seen:
            problems.append(
                f"enquiries: missing the one for {show_value(target.item_id)} (unit_id {show_value(target.unit_id)})"
            )
    return problems


def check_triage(output: TriageOutput, rules: Rules) -> list[str]:
    """A triage answer: its intents are limited by the schema, and it has no text of its own to check."""
    return []


def check_review(output: ReviewOutput, rules: Rules) -> list[str]:
    """A review: the verdict is limited by the schema; the reason is bot text a person reads on the REVIEWED and
    BLOCKED lines, so it passes ``drafts.review_reason`` (one line, 160 characters, no payment or contact details,
    no links)."""
    return [f"reason: {p}" for p in check_text(output.reason, "review_reason", rules)]


def check_map(mapping: Mapping[str, Mapping[str, Any]], columns: Sequence[str], allowed: Mapping[str, Sequence[str]]) -> list[str]:
    """A column mapping ``{field: {column, parse}}``: every field known, every column one of the file's, and every
    parser one that can fill its field (``allowed``: field -> parsers)."""
    problems: list[str] = []
    for name, entry in mapping.items():
        if name not in allowed:
            problems.append(f"{show_value(name)}: is not a known field")
            continue
        if entry.get("column") not in columns:
            problems.append(f"{show_value(name)}: column is not one of the file's columns")
        parse = entry.get("parse")
        if parse not in allowed[name]:
            problems.append(
                f"{show_value(name)}: the {show_value(parse)} parser cannot fill it (use {', '.join(allowed[name])})"
            )
    return problems


# ---------------------------------------------------------------------------------------------------------
# The draft checks of a queue item, and the queue's edit validator
# ---------------------------------------------------------------------------------------------------------


def draft_rule(kind: str) -> str | None:
    """The ``drafts.<rule>`` a queue item of this kind is checked against; None for a kind the queue does not know."""
    return "seller_enquiry" if kind == ENQUIRY else EDIT_RULES.get(kind)


def draft_problems(kind: str, body: str, rules: Rules, facts: DraftFacts | None = None, *, asks: bool = True) -> list[str]:
    """The draft checks for one queue item's text: the one list a run applies before it queues an item (the writer's
    check, ``check_write``, and the queue gate, ``EditCheck``) and approve applies before an item can reach the
    outbox, so a check added here or in ``check_text`` holds for both. A seller enquiry is checked against
    ``drafts.seller_enquiry`` with its listing's facts (refused without them); a note, a hand-off or a criteria
    request is a whole item, checked for control characters, its length and its kind's forbidden wording
    (``EDIT_RULES``). ``asks`` False leaves out the questions an enquiry must ask (a person's edit: ``EditCheck``
    reports them as warnings)."""
    rule = draft_rule(kind)
    if rule is None or kind not in KINDS:
        return [f"unknown kind {show_value(kind)}"]
    if kind == ENQUIRY:
        return check_text(body, rule, rules, facts, asks=asks)
    return check_text(body, rule, rules, whole_item=True)


def draft_refusal(row: QueueRow, problems: Sequence[str]) -> str:
    """The one line that refuses a queue item whose text fails its draft checks (``draft_problems``) at approve, in an
    approvals file or at a run's auto-approve: the rule, the problems (code text) and the command that fixes the text
    (``queue.edit_hint``: placeholders only, as the line is kept with the item; a console fills them in)."""
    rule = draft_rule(row.kind) or show_value(row.kind, 20)
    return f"its text fails today's draft checks (drafts.{rule}): {'; '.join(problems)}; fix the text with: {edit_hint(row)}"


class EditCheck:
    """``validate(kind, body) -> problems`` for ``queue.approve_edited``, plus ``missing_asks(kind, body)``.

    A seller enquiry is checked like a drafted one, with its listing's facts (``approve --edit`` rebuilds them with
    ``enquiry_facts``); without facts it is refused. The questions it must ask are not problems here: a person wrote
    the edit, so a missing one is a warning (``missing_asks``) that the approval records, never a refusal. A bot's
    draft still fails on a missing ask. An internal item (note, hand-off, criteria request) is the whole body a person
    edited: it is checked for control characters (tabs are fine), its length (WHOLE_ITEM_CHARS) and its kind's
    forbidden wording.
    """

    def __init__(self, rules: Rules, facts: DraftFacts | None = None) -> None:
        self.rules, self.facts = rules, facts

    def __call__(self, kind: str, body: str) -> list[str]:
        return draft_problems(kind, body, self.rules, self.facts, asks=False)

    def missing_asks(self, kind: str, body: str) -> list[str]:
        """The questions (ask names) an edited seller enquiry leaves out; none for any other kind or without facts."""
        if kind != ENQUIRY or self.facts is None:
            return []
        return asks_missing(body, self.rules, self.facts.asks)


def edit_validator(rules: Rules, facts: DraftFacts | None = None) -> EditCheck:
    """The check ``approve <id> --edit <file>`` uses (``EditCheck``)."""
    return EditCheck(rules, facts)
