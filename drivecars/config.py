"""Load and validate the whole business pack, so a typo or a broken rule stops the run at start-up.

A workspace folder (the root) holds the pack:

* ``config/drivecars.yaml``  engine settings (backend, paths, limits, prices, wiring of the bots)
* ``config/pack.yaml``       the business vocabulary and the request and item fields
* ``config/sources.yaml``    how each input file maps onto the pack's fields
* ``skills/<name>/SKILL.md`` prose for the writer bot, plus the fenced ``drivecars-rules`` YAML block
* ``bots/<name>.md``         one bot: YAML front matter for its settings, the prompt as the body

``load_config(root)`` reads all of it, validates every mapping with Pydantic models that forbid unknown keys,
cross-checks the files against each other and returns a ``Loaded``. Every problem is a ``ConfigError`` worded
"<file>: <dotted.key>: <problem>"; no Pydantic traceback ever reaches the user.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import math
import re
import string
import types
from collections.abc import Callable, Collection, Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from datetime import timezone as FixedOffset
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Literal, TypeVar, Union, get_args, get_origin

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Discriminator,
    Field,
    Tag,
    ValidationError,
    WithJsonSchema,
    field_validator,
    model_validator,
)

from drivecars.capability_table import supports_server_fallback
from drivecars.words import line_problem, render_line

APP_FILE = "config/drivecars.yaml"
PACK_FILE = "config/pack.yaml"
SOURCES_FILE = "config/sources.yaml"
SCHEMA_DIR = "config/schemas"
RULES_FENCE = "drivecars-rules"

# Keys the Claude API rejects on the models we use; a bot file that sets one is refused.
UNSUPPORTED_BOT_KEYS = ("temperature", "top_p", "top_k", "budget_tokens", "thinking")

Backend = Literal["api", "claude-code", "fake", "replay"]
Effort = Literal["low", "medium", "high", "xhigh", "max"]
Responsibility = Literal["rank", "write", "triage", "review", "map"]
FieldType = Literal["int", "number", "money", "date", "text", "key", "enum"]
# A glob is not a format: a wildcard in `file:` reads several files of one format.
SourceFormat = Literal["csv", "tsv", "json", "jsonl", "xlsx", "sqlite"]
Parser = Literal[
    "int", "number", "money", "km", "date", "key", "text", "enum", "location", "catalog_text", "regex"
]
# The parsers a sources.yaml mapping may name. The parse library implements each of them.
KNOWN_PARSERS: tuple[str, ...] = get_args(Parser)

# Composite mappings: one column fills several item fields, so each has its own parser.
COMPOSITE_PARSERS = {"vehicle": "catalog_text", "location": "location"}
# The item fields each composite fills, and the field types each may have. The reader drops a value the pack has
# no field for, so a composite that names a missing field is a config error at load, never a silent gap.
COMPOSITE_FIELDS: dict[str, dict[str, tuple[str, ...]]] = {
    "vehicle": {"year": ("int", "number"), "make": ("text",), "model": ("text",), "variant": ("text",)},
    "location": {"city": ("text",), "state": ("text",)},
}

# Which item field types each (non-composite) parser can fill. `regex` takes its target type from `type:`.
PARSER_FIELD_TYPES: dict[str, tuple[str, ...]] = {
    "int": ("int",),
    "number": ("number", "money"),
    "money": ("money", "number"),
    "km": ("number", "int"),
    "date": ("date",),
    "key": ("key",),
    "text": ("text",),
    "enum": ("enum",),
}

# Engine tables: values the code understands, defined once. Other modules import them.
ItemStatus = Literal["active", "sold"]
ITEM_STATUSES: tuple[str, ...] = get_args(ItemStatus)  # an item is active until a feed or a reply says sold
# What a check does when the item has no value: fail = skip it, pass = keep it, price_not_listed = keep it
# and show "price not listed" (money fields only).
IfMissing = Literal["fail", "pass", "price_not_listed"]
IF_MISSING: tuple[str, ...] = get_args(IfMissing)
IntentAction = Literal["dnc_and_handoff", "mark_sold_and_withdraw", "handoff", "log"]
INTENT_ACTIONS: tuple[str, ...] = get_args(IntentAction)
# Actions that write the seller to the do-not-contact file. A pattern that matches every reply must never drive one.
DNC_ACTIONS: tuple[str, ...] = ("dnc_and_handoff",)
# A question an enquiry must ask is found by the pattern group ask_<name>: each drafts.<kind>.must_ask name, the price
# (asked whenever the listing shows none) and each stated need's ask.
ASK_GROUP_PREFIX = "ask_"
PRICE_ASK = "price"
# The names the engine gives its own reasons ([rule: <name>]) and markers, defined once (rules.py imports them). A
# check or flag id names the rule behind a reason too, so it may never be one of these.
ENGINE_IDS: tuple[str, ...] = (
    "trigger", "events", "criteria", "routing",  # the rules-block sections whose settings decide an event
    "dnc", "contacts",  # the do-not-contact and never-contact-twice exclusions, which no setting turns off
    "price_not_listed", "rego_conflict",  # markers: kept with no price; one merge key on different units
)  # fmt: skip
# The queue's kinds of item, in the order the engine lists them (queue.KINDS is this table).
QUEUE_KINDS: tuple[str, ...] = ("internal_note", "seller_enquiry", "handoff", "criteria_request")
# The reply intents the engine itself knows by name (the hand-off summary has words for them, and the fake backend
# answers with them); a pack may add intents of its own besides these. The intent that marks an item no longer available
# is found by its action (``mark_sold_and_withdraw``, ``sold_intent``), so a pack names it as it likes (leased).
ENGINE_INTENTS: tuple[str, ...] = ("stop", "available", "negotiate", "deposit_request", "question", "other")
# The attention flags a queue item carries (meta.flags), shown by `queue` and `show`, in the reports, the dashboard and
# the MCP tools.
ATTENTION_FLAGS: tuple[str, ...] = (
    "fallback", "unsolicited", "deal_closed", "unsure", "review_flag", "price_not_listed", "first_contact", "stale_draft",
)  # fmt: skip
# The statuses of a tracked request (stored in the state and shown to a bot and in a hand-off).
REQUEST_STATUSES: tuple[str, ...] = ("open", "awaiting_criteria", "closed")
# The run's counts, in the order the report and `status` list them (pipeline.COUNT_KEYS is this table).
COUNT_NAMES: tuple[str, ...] = (
    "events_processed", "events_ignored", "events_duplicate", "events_conflict", "dnc_added", "changes_applied",
    "changes_duplicate", "replies_handled", "replies_duplicate", "deals_searched", "deals_held", "deals_failed",
    "queued", *(f"queued_{kind}" for kind in QUEUE_KINDS), "withdrawn", "handoffs", "blocked", "fallbacks", "warnings",
    "bot_calls",
)  # fmt: skip
# The label a person or a bot reads for an engine id: a single token (it is also typed, as `approve --kind <label>`).
LABEL_PATTERN = r"^[A-Za-z][A-Za-z0-9_-]{0,39}$"
_LABEL = re.compile(LABEL_PATTERN)
# The vocabulary roles routing.no_owner may name, besides any role a pack adds to its vocabulary (such as manager).
# The other built-in roles name things (request, item, unit, counterparty) or the missing owner itself.
NO_OWNER_ROLES: tuple[str, ...] = ("admin",)
# The pack's display keys that are line templates over an item's fields, not number formats (money, km, date ...):
# item_title (a title), then the lines of a note and of a hand-off summary. See ``words.render_line`` for the syntax.
NOTE_TEMPLATES: tuple[str, ...] = ("note_line", "note_listed", "note_flagged", "counterparty_line")
DISPLAY_TEMPLATES: tuple[str, ...] = ("item_title", *NOTE_TEMPLATES)
# What a note's line templates may name besides the item's fields: the listing id, its title and its price.
NOTE_EXTRA_NAMES: tuple[str, ...] = ("id", "item_title", "price")

# A pack's timezone is a fixed UTC offset: no daylight-saving rules, and no new dependency for a zone database.
UTC_OFFSET_PATTERN = r"^[+-]\d{2}:\d{2}$"
_UTC_OFFSET = re.compile(r"([+-])(\d{2}):(\d{2})")
_OFFSET_PROBLEM = (
    "must be a fixed UTC offset from -12:00 to +14:00 written +HH:MM, such as +10:00 (no daylight-saving rules)"
)


def parse_utc_offset(text: str) -> FixedOffset:
    """A fixed offset written "+HH:MM" or "-HH:MM" (from -12:00 to +14:00) as a timezone. Raises ValueError."""
    found = _UTC_OFFSET.fullmatch(text) if isinstance(text, str) else None
    if found is None:
        raise ValueError(_OFFSET_PROBLEM)
    sign, hours, minutes = found.group(1), int(found.group(2)), int(found.group(3))
    offset = timedelta(hours=hours, minutes=minutes)
    if minutes > 59 or offset > timedelta(hours=12 if sign == "-" else 14):
        raise ValueError(_OFFSET_PROBLEM)
    return FixedOffset(-offset if sign == "-" else offset)


def _utc_offset_text(value: Any) -> Any:
    if isinstance(value, int) and not isinstance(value, bool):
        # YAML 1.1 reads an unquoted +10:00 as base-60 (600); +05:30 stays text. Say so instead of "must be text".
        raise ValueError('write the offset in quotes, such as "+10:00" (YAML reads an unquoted +10:00 as a number)')
    if not isinstance(value, str):
        raise ValueError(_OFFSET_PROBLEM)
    parse_utc_offset(value)
    return value


UtcOffset = Annotated[
    str,
    BeforeValidator(_utc_offset_text),
    WithJsonSchema({"type": "string", "pattern": UTC_OFFSET_PATTERN, "description": "a fixed UTC offset, +HH:MM"}),
]

# The currencies a pack may name (pack.yaml ``currency``, an ISO code in upper case), each with the markers a money
# cell may write it with, in upper case (a cell is matched ignoring case). A word marker (AUD, EURO) counts only as a
# whole word, so Audi is not AUD; a marker glued to a $ (NZ$) counts only with no letter before it. A bare $ is the
# pack's own currency when that is a dollar currency, and another currency's otherwise. The money reader
# (``parse.price_reading``) builds its search from this table: a cell with another currency's marker is no price.
CURRENCIES: dict[str, tuple[str, ...]] = {
    "AUD": ("$", "A$", "AU$", "AUD"),
    "NZD": ("$", "NZ$", "NZD"),
    "USD": ("$", "US$", "USD"),
    "CAD": ("$", "C$", "CA$", "CAD"),
    "GBP": ("£", "GBP"),
    "EUR": ("€", "EUR", "EURO", "EUROS"),
    "JPY": ("¥", "JPY"),
}
DEFAULT_CURRENCY = "AUD"
_CURRENCY_CODES = ", ".join(CURRENCIES)


def _currency_code(value: Any) -> Any:
    if isinstance(value, str) and value in CURRENCIES:
        return value
    if isinstance(value, str) and value.strip().upper() in CURRENCIES:
        raise ValueError(f"write the code in upper case, as {value.strip().upper()} (the codes: {_CURRENCY_CODES})")
    raise ValueError(f"must be one of the currency codes {_CURRENCY_CODES}, in upper case")


Currency = Annotated[
    str,
    BeforeValidator(_currency_code),
    WithJsonSchema({"type": "string", "enum": list(CURRENCIES), "description": "the ISO code of the pack's money"}),
]

# A min or max check may allow a little over (or under) its limit: a number in the field's own unit (days for a
# date field), or a share of the limit written "5%".
_PERCENT = re.compile(r"\s*(\d+(?:\.\d+)?)\s*%\s*")
_TOLERANCE_PROBLEM = "must be a number of at least 0, or a percentage from 0% to 100% such as '5%'"


def _tolerance(value: Any) -> Any:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if math.isfinite(value) and value >= 0:
            return float(value)
    elif isinstance(value, str):
        found = _PERCENT.fullmatch(value)
        if found is not None and float(found.group(1)) <= 100:
            return f"{found.group(1)}%"
    raise ValueError(_TOLERANCE_PROBLEM)


Tolerance = Annotated[
    float | str,
    BeforeValidator(_tolerance),
    WithJsonSchema({"anyOf": [{"type": "number", "minimum": 0}, {"type": "string", "pattern": r"^\d+(\.\d+)?%$"}]}),
]


def is_percent(tolerance: float | str | None) -> bool:
    """True for a tolerance written as a share of the limit ("5%")."""
    return isinstance(tolerance, str)


def tolerance_amount(tolerance: float | str | None, limit: float) -> float:
    """How far past ``limit`` a value may go: 0 with no tolerance, the number itself, or the share of the limit."""
    if tolerance is None:
        return 0.0
    if isinstance(tolerance, str):
        return abs(float(limit)) * float(tolerance.rstrip("%")) / 100
    return float(tolerance)

# The extra keys each file format takes (besides `file` and `format`), in the order they are reported.
FORMAT_OPTIONS = ("delimiter", "table", "sheet", "query", "records_path")
FORMAT_KEYS: dict[str, tuple[str, ...]] = {
    "csv": ("delimiter",),
    "tsv": ("delimiter",),
    "json": ("records_path",),
    "jsonl": (),
    "xlsx": ("sheet",),
    "sqlite": ("table", "query"),
}

NEXT_EFFORT = {"low": "medium", "medium": "high", "high": "xhigh", "xhigh": "max", "max": "max"}


@dataclass(frozen=True)
class TemplateVars:
    """The placeholders a template may use: the names the engine supplies, plus the pack's fields if flagged.

    ``item``: the pack's item fields are available (the template renders one listing).
    ``request``: the pack's request fields are available (the template renders one request).
    A stated need's ``<ask>_ask`` template takes the same placeholders as ``price_ask``; the seller enquiry
    also takes every ``<ask>_ask`` name, which holds that question's text.
    """

    names: tuple[str, ...]
    item: bool = False
    request: bool = False


# One table for every rendered text: the `templates` block and the two signers in `routing`.
# The code that renders a template must supply every name listed here.
TEMPLATE_VARS: dict[str, TemplateVars] = {
    "intro_owner": TemplateVars(("owner",)),
    "intro_admin": TemplateVars(()),
    "seller_enquiry": TemplateVars(("intro", "item_title", "id", "price_ask", "signer"), item=True),
    "price_ask": TemplateVars(("item_title", "id"), item=True),
    "rank_reason": TemplateVars(("id", "item_title", "price_text", "need_text"), item=True),
    "note_summary": TemplateVars(("count", "request_id", "top_id", "top_title", "top_reason"), request=True),
    "note_summary_empty": TemplateVars(("request_id",), request=True),
    # counterparty: who sent the reply, as display.counterparty_line shows it ("Sydney dealer"); listing: "listed
    # $44,500", "price not listed" or, for a stop, "rego 123ABC"; said: what the reply says, from its intents and its
    # one offer; needs: what follows from it.
    "handoff_summary": TemplateVars(
        ("id", "item_title", "intents", "request_id", "counterparty", "listing", "said", "needs"), item=True
    ),
    "criteria_request": TemplateVars(("request_id", "customer", "owner"), request=True),
    "routing.owner_signer": TemplateVars(("owner",)),
    "routing.admin_signer": TemplateVars(()),
}
# Templates the engine falls back on; the rules block must define every one of them.
REQUIRED_TEMPLATES = tuple(name for name in TEMPLATE_VARS if not name.startswith("routing."))


class ConfigError(Exception):
    """A config problem, worded "<file>: <dotted.key>: <problem>".

    ``also`` holds the messages of any further problems found in the same pass, so a person can fix them all.
    """

    def __init__(self, file: str, key: str, problem: str, also: Sequence[str] = ()) -> None:
        self.file = file
        self.key = key
        self.problem = problem
        self.also = list(also)
        super().__init__(f"{file}: {key}: {problem}" if key else f"{file}: {problem}")

    @property
    def lines(self) -> list[str]:
        """Every message, the first one first."""
        return [str(self), *self.also]


def _combine(errors: Sequence[ConfigError]) -> ConfigError:
    """Fold several problems into one error whose message is the first one."""
    first = errors[0]
    rest = [line for err in errors[1:] for line in err.lines]
    return ConfigError(first.file, first.key, first.problem, [*first.also, *rest])


# ---------------------------------------------------------------------------------------------------------
# Models: shared helpers
# ---------------------------------------------------------------------------------------------------------


class _Strict(BaseModel):
    """Base for every mapping: unknown keys are errors, never silent defaults."""

    model_config = ConfigDict(extra="forbid", frozen=True)


def _relative_path(value: str) -> str:
    """A path inside the workspace, written with forward slashes."""
    text = value.strip().replace("\\", "/")
    pure = PurePosixPath(text)
    if not text or pure.is_absolute() or re.match(r"^[A-Za-z]:", text) or ".." in pure.parts:
        raise ValueError("must be a relative path inside the workspace (no drive letter, no ..)")
    return pure.as_posix()


def _number_as_text(value: Any) -> Any:
    """YAML reads 308 as a number; where the schema wants text (a model, a column), it means "308"."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return value


RelPath = Annotated[str, AfterValidator(_relative_path)]
Text = Annotated[str, BeforeValidator(_number_as_text)]
Name = Annotated[str, BeforeValidator(_number_as_text), Field(min_length=1)]


def _label_text(value: str) -> str:
    if not _LABEL.fullmatch(value):
        raise ValueError("must be one plain word of letters, digits, '_' and '-', starting with a letter (40 at most)")
    return value


Label = Annotated[
    str,
    BeforeValidator(_number_as_text),
    AfterValidator(_label_text),
    WithJsonSchema({"type": "string", "pattern": LABEL_PATTERN, "description": "one plain word"}),
]


def _as_list(value: Any) -> Any:
    return [value] if isinstance(value, str) else value


# One field name or a list of them; stored as a list.
StrList = Annotated[
    list[str],
    Field(min_length=1),
    BeforeValidator(_as_list),
    WithJsonSchema(
        {"anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}, "minItems": 1}]}
    ),
]


# ---------------------------------------------------------------------------------------------------------
# Models: config/drivecars.yaml
# ---------------------------------------------------------------------------------------------------------


class Paths(_Strict):
    """Where the workspace keeps its state and outputs (relative to the workspace folder)."""

    state: RelPath
    activity: RelPath
    cache: RelPath
    runs: RelPath
    alerts: RelPath
    outbox: RelPath
    bots: RelPath
    skill: RelPath


class Pipeline(_Strict):
    """Which bot does each job (bots/<name>.md)."""

    rank: Name
    write: Name
    triage: Name
    review: list[Name]
    map: Name


class Limits(_Strict):
    """Caps that keep a run cheap, fast and finite."""

    max_bot_calls_per_run: int = Field(gt=0)
    max_cost_usd_per_run: float = Field(ge=0)
    max_cost_usd_per_day: float | None = Field(default=None, ge=0)  # null: no day cap; a run seeds the day's spend
    call_timeout_s: float = Field(gt=0)
    sdk_max_retries: int = Field(ge=0)
    parallel_bot_calls: int = Field(ge=1)
    cache_warmup: Literal["auto", "off"]
    max_candidates_to_rank: int = Field(gt=0)
    max_untrusted_chars: int = Field(gt=0)
    circuit_breaker_failures: int = Field(gt=0)


class Approvals(_Strict):
    """How the approval queue behaves."""

    recheck_on_approve: bool
    stale_after_days: int = Field(ge=0)
    auto_approve_internal: bool


class CacheSettings(_Strict):
    """The response cache."""

    enabled: bool


class Price(_Strict):
    """US dollars per million tokens."""

    input: float = Field(ge=0)
    output: float = Field(ge=0)
    cache_write: float = Field(ge=0)
    cache_read: float = Field(ge=0)


EVAL_MAX_K = 20  # runs per case: a live eval pays for every one
EVAL_TAG = re.compile(r"[a-z][a-z0-9_-]{0,31}")  # a case tag: lowercase, so "Stop" and "stop" are never two tags
EVAL_THRESHOLDS: dict[str, float] = {"triage": 0.95, "rank": 0.9, "write": 0.9, "map": 0.75, "review": 0.8}


class EvalSettings(_Strict):
    """Settings for `drivecars eval` (drivecars/evals.py). Every key has a default, so a pack with no `evals:` section
    still loads.

    ``k``: how many times each case runs (pass^k means all k runs passed). ``thresholds``: the least share of a bot's
    cases that must pass all k runs, by responsibility. ``must_pass_tags``: a case with one of these tags that fails
    (any of its k runs) fails the eval whatever the thresholds say. ``cases``: the folder of case files.
    """

    k: int = Field(default=3, ge=1, le=EVAL_MAX_K)
    thresholds: dict[Responsibility, Annotated[float, Field(ge=0, le=1)]] = Field(
        default_factory=lambda: dict(EVAL_THRESHOLDS)  # type: ignore[arg-type]  # a dict[str, float], not keyed by Responsibility
    )
    must_pass_tags: list[str] = Field(default_factory=lambda: ["stop"])
    cases: RelPath = "evals/cases"

    @field_validator("must_pass_tags")
    @classmethod
    def _tags(cls, value: list[str]) -> list[str]:
        bad = [tag for tag in value if not EVAL_TAG.fullmatch(tag)]
        if bad:
            raise ValueError(f"{bad[0]!r} is not a tag: use lowercase letters, digits, - and _, starting with a letter")
        repeated = sorted({tag for tag in value if value.count(tag) > 1})
        if repeated:
            raise ValueError(f"lists {', '.join(repeated)} more than once")
        return value


class Dashboard(_Strict):
    """The local dashboard server."""

    # The server binds 127.0.0.1 and nothing else, so another address here would be a setting that changes nothing:
    # it is a load error, not a branch in the server.
    host: Literal["127.0.0.1"]
    port: int = Field(ge=1, le=65535)
    poll_ms: int = Field(ge=100)


class ConsoleSettings(_Strict):
    """How much the console prints."""

    level: Literal["quiet", "normal", "verbose", "debug"]


# The day files a person may leave out of an inbox (a WARN line, not a stop). The listing sources and the
# do-not-contact file are never optional: a missing one stops the run (R5), and a DNC list read as empty would let
# a stopped seller be contacted again (R3).
OptionalInput = Literal["events", "changes", "replies"]
OPTIONAL_INPUT_NAMES: tuple[str, ...] = get_args(OptionalInput)


class InputSettings(_Strict):
    """What preflight accepts from an inbox (preflight.py): optional files and the share of rows that must parse."""

    optional: list[OptionalInput] = Field(default_factory=lambda: ["changes", "replies"])  # type: ignore[arg-type]  # mypy types the list literal as list[str], not list[OptionalInput]
    # A strict number from 0.5 to 1.0: true or '0.5' is refused, and so is a rate that lets most of a file go.
    min_parse_rate: float = Field(default=0.5, ge=0.5, le=1, strict=True)

    @field_validator("optional")
    @classmethod
    def _no_repeats(cls, value: list[str]) -> list[str]:
        repeated = sorted({name for name in value if value.count(name) > 1})
        if repeated:
            raise ValueError(f"lists {', '.join(repeated)} more than once")
        return value


class AppConfig(_Strict):
    """Engine settings: config/drivecars.yaml."""

    backend: Backend
    paused: bool
    paths: Paths
    inputs: InputSettings = Field(default_factory=InputSettings)
    pipeline: Pipeline
    limits: Limits
    on_llm_failure: Literal["fallback", "abort"]
    approvals: Approvals
    cache: CacheSettings
    prices_usd_per_mtok: dict[str, Price]
    evals: EvalSettings = Field(default_factory=EvalSettings)
    dashboard: Dashboard
    console: ConsoleSettings


# ---------------------------------------------------------------------------------------------------------
# Models: config/pack.yaml
# ---------------------------------------------------------------------------------------------------------


class Vocabulary(_Strict):
    """The words this business uses for the engine's generic roles, and the few other words the core prints.

    The six roles below are required, and so are the words after them: the plural of three of the roles (a count
    reads "3 properties", not "3 propertys"), the label for an item that is no longer available (sold, leased), and
    what a message asks about an item's state (``condition_topics``, the fake backend's and ``bots test``'s question).
    A pack may add staff roles (``manager: sales manager``) for routing to name; each added role is a plain name and
    its word is text.
    """

    model_config = ConfigDict(extra="allow", frozen=True)
    __pydantic_extra__: dict[str, Name] = Field(init=False)

    request: Name
    item: Name
    unit: Name
    counterparty: Name
    owner: Name
    admin: Name
    request_plural: Name
    unit_plural: Name
    counterparty_plural: Name
    sold: Name  # the status label of an item or unit that is no longer available
    condition_topics: Name  # what an enquiry asks about an item's state, as the fake backend and `bots test` write it

    @model_validator(mode="after")
    def _added_roles_are_plain_names(self) -> Vocabulary:
        for role in self.model_extra or {}:
            if not role.isidentifier():
                raise ValueError(f"role '{role}' must be a plain name (letters, digits and underscores)")
        return self

    @property
    def extra_roles(self) -> dict[str, str]:
        """The roles the pack added, role -> word."""
        return dict(self.model_extra or {})

    def word(self, role: str) -> str:
        """The word this business uses for a role (a built-in one or one it added). Raises KeyError if unknown."""
        if role in type(self).model_fields:
            return str(getattr(self, role))
        return self.extra_roles[role]


class FieldDef(_Strict):
    """One request or item field."""

    type: FieldType
    label: Name
    format: str | None = None
    values: list[Text] | None = Field(default=None, min_length=1)
    # An enum's words for display.counterparty_line, by value ("private" is shown "private seller"). A value with no
    # word shows as empty, so the placeholder's own text is used; an enum with no words shows its values as they are.
    words: dict[Text, Name] | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _values_match_type(self) -> FieldDef:
        if self.type == "enum" and self.values is None:
            raise ValueError("an enum field needs a values list")
        if self.type != "enum" and self.values is not None:
            raise ValueError("values only apply to an enum field")
        if self.words is not None:
            if self.type != "enum":
                raise ValueError("words only apply to an enum field")
            unknown = [value for value in self.words if value not in (self.values or [])]
            if unknown:
                raise ValueError(f"words names '{unknown[0]}', which is not one of the values ({', '.join(self.values or [])})")
        return self


OWNER_MARK = "{owner}"  # in an introduction pattern: the first name of the deal's salesman (``EnquiryTone``)
REASON_CHARS = 200
OPENING_MAX_CHARS = 400  # the most an enquiry's opening may be (a draft is at most 700 characters long)
_BUSINESS_WORD = re.compile(r"[^\W_][\w&'\N{RIGHT SINGLE QUOTATION MARK}.-]*(?: [^\W_][\w&'\N{RIGHT SINGLE QUOTATION MARK}.-]*){0,3}")


def _reason_text(value: str) -> str:
    if not value.isprintable() or value != value.strip():
        raise ValueError("must be one plain line of text (no line break, tab or invisible character)")
    return value


def _business_word(value: str) -> str:
    if not _BUSINESS_WORD.fullmatch(value):
        raise ValueError("must be one to four plain words (letters, digits, '&', an apostrophe, '.' or '-'), one space apart")
    return value


# What a problem says about an enquiry: one plain line, because it goes back to the bot and into a decision line.
Reason = Annotated[str, BeforeValidator(_number_as_text), Field(min_length=1, max_length=REASON_CHARS), AfterValidator(_reason_text)]
# A word that ends the name of a business of this pack's kind ("Motors", "Car Sales", "Realty"): plain text, never a regex.
BusinessWord = Annotated[str, BeforeValidator(_number_as_text), Field(min_length=1, max_length=40), AfterValidator(_business_word)]


class WordingCheck(_Strict):
    """One wording check of a seller enquiry: an enquiry that any of the ``patterns`` finds fails with ``reason``."""

    reason: Reason  # the problem a draft that has it is given, in the pack's own words ("haggles over the price ...")
    patterns: list[Name] = Field(min_length=1)  # regexes, compiled case-insensitively; the text is read one space apart


class EnquiryTone(_Strict):
    """What the pack's seller enquiries must never sound like (checked in code with the Skill's tone rules).

    An enquiry must open by naming the pack's ``title`` (within ``opening_chars`` characters of its start) and end
    with the deal's sign-off (``routing.owner_signer`` for the deal's salesman, ``routing.admin_signer`` for a deal with
    none: the closing must name the salesman, or on a deal with none the admin, and no one else). More checks are the
    pack's own words:

    * ``business_words``: the words a name of a business of this pack's kind ends with ("Motors", "Car Sales").
      "from" and capitalised words that end in one of them, in the opening or the closing, name a business: one that
      is not the pack's own fails the enquiry. Plain words, not patterns.
    * ``introductions``: the lead-ins that say who is writing ("this is {owner} from <business>"). Each pattern has a
      named group ``business`` that holds the business named; a business named there that is not the pack's own fails
      the enquiry. ``{owner}`` stands for the first name of the deal's salesman (a pattern with it is skipped for a deal
      with no salesman). A pattern may ask for a capital letter at the start of the name, so that "Jack with a question"
      is not read as a business.
    * ``wording``: named groups, each with the ``reason`` a draft that has one of its ``patterns`` is given: an offer
      of a deposit or a payment, haggling, a promise to buy. A word on its own never fails a draft: a pattern is the
      phrase where we offer, haggle or promise. Add a group to refuse another kind of wording.

    Every pattern is a regex, compiled case-insensitively and run over the text with its whitespace collapsed to
    single spaces. It is checked at load: it must compile and must not match every text.
    """

    opening_chars: int = Field(ge=1, le=OPENING_MAX_CHARS)  # the characters of an enquiry's start in which the business is named
    business_words: list[BusinessWord] = Field(min_length=1)
    introductions: list[Name] = Field(min_length=1)
    wording: dict[Label, WordingCheck] = Field(min_length=1)


class Pack(_Strict):
    """The business vocabulary and its fields: config/pack.yaml."""

    name: Name
    title: Name
    timezone: UtcOffset  # a fixed UTC offset (+HH:MM): zone-less times in the inputs and the day of the cost cap
    currency: Currency = DEFAULT_CURRENCY  # a code of CURRENCIES: a money cell in another currency is no price
    vocabulary: Vocabulary
    request_fields: dict[str, FieldDef] = Field(min_length=1)
    item_fields: dict[str, FieldDef] = Field(min_length=1)
    text_fields: list[str]
    display: dict[str, str]
    enquiry_tone: EnquiryTone  # the checks of a seller enquiry's opening, sign-off and wording (checked at load)
    # What a person or a bot reads for an engine id (a queue kind, a reply action, a count, a rule or an outcome name):
    # engine id -> the pack's word. An id with no label is shown as it is. Checked against the engine's id table at load.
    labels: dict[str, Label] = {}

    @field_validator("display")
    @classmethod
    def _needs_the_templates(cls, value: dict[str, str]) -> dict[str, str]:
        missing = [name for name in DISPLAY_TEMPLATES if name not in value]
        if missing:
            raise ValueError(f"{missing[0]} is required (the line templates are: {', '.join(DISPLAY_TEMPLATES)})")
        return value

    @property
    def tzinfo(self) -> FixedOffset:
        """The pack's timezone as a fixed-offset tzinfo (no daylight-saving rules)."""
        return parse_utc_offset(self.timezone)


# ---------------------------------------------------------------------------------------------------------
# Models: config/sources.yaml
# ---------------------------------------------------------------------------------------------------------


class IdSpec(_Strict):
    """How a listing gets its id: a column, or a template over column names such as "D-{plate}"."""

    column: str | None = None
    template: str | None = None

    @model_validator(mode="after")
    def _one_of(self) -> IdSpec:
        if (self.column is None) == (self.template is None):
            raise ValueError("needs exactly one of column or template")
        return self


class FieldMap(_Strict):
    """How one item field (or a composite such as vehicle) is read: a column, several columns or a fixed value."""

    column: Text | None = None
    columns: list[Text] | None = Field(default=None, min_length=1)
    value: str | int | float | bool | None = None
    parse: Parser | None = None
    pattern: str | None = None
    type: FieldType | None = None

    @model_validator(mode="after")
    def _one_source(self) -> FieldMap:
        given = [n for n in ("column", "columns", "value") if getattr(self, n) is not None]
        if len(given) != 1:
            raise ValueError("needs exactly one of column, columns or value")
        if self.parse == "regex" and (self.pattern is None or self.type is None):
            raise ValueError("a regex parse needs a pattern and a type")
        if self.parse != "regex" and (self.pattern is not None or self.type is not None):
            raise ValueError("pattern and type only apply to a regex parse")
        return self


class StatusSpec(_Strict):
    """A status column and the values that mean the listing is sold."""

    column: Name
    sold_values: list[Text] = Field(min_length=1)


class _FileInput(_Strict):
    """A file the engine reads: its name (a wildcard reads several files), its format and the keys that format takes."""

    file: RelPath
    format: SourceFormat = "csv"
    delimiter: str | None = Field(default=None, min_length=1, max_length=1)
    table: str | None = None
    sheet: str | None = None
    query: str | None = None
    records_path: str | None = None

    @model_validator(mode="after")
    def _keys_fit_the_format(self) -> _FileInput:
        takes = FORMAT_KEYS[self.format]
        extra = [key for key in FORMAT_OPTIONS if getattr(self, key) is not None and key not in takes]
        if extra:
            takes_text = f"it takes {', '.join(takes)}" if takes else "it takes no extra keys"
            raise ValueError(f"format {self.format} does not use {', '.join(extra)} ({takes_text})")
        if self.format == "tsv" and self.delimiter not in (None, "\t"):
            raise ValueError("delimiter must be a tab for a tsv file")
        if self.format == "sqlite" and (self.table is None) == (self.query is None):
            raise ValueError("needs exactly one of table or query")
        return self


class ListingSource(_FileInput):
    """One listing source: its file, id, field mappings and status."""

    label: Name
    code: Name
    id: IdSpec
    fields: dict[str, FieldMap] = Field(min_length=1)
    text: dict[str, Text] = {}
    status: StatusSpec | None = None
    empty_file: Literal["fail", "allow"] = "fail"


class EventColumns(_Strict):
    """Engine role -> column in the events file."""

    event_id: Name
    time: Name
    pipeline: Name
    request_id: Name
    to_stage: Name
    from_stage: Text | None = None
    customer: Text | None = None
    owner: Text | None = None
    notes: Text | None = None
    criteria: dict[str, Text] = {}


class EventsInput(_FileInput):
    """The CRM events file."""

    columns: EventColumns


class ChangeKinds(_Strict):
    """The words the changes file uses for each kind of change."""

    sold: list[Text] = Field(min_length=1)
    new_listing: list[Text] = Field(min_length=1)


class ChangeColumns(_Strict):
    """Engine role -> column in the changes file."""

    source: Name
    id: Name
    change: Name


class ChangesInput(_FileInput):
    """The listing changes file."""

    columns: ChangeColumns
    kinds: ChangeKinds
    new_listing_patterns: dict[str, str] = {}


class ReplyColumns(_Strict):
    """Engine role -> column in the replies file."""

    listing_id: Name
    received_at: Name
    message: Name


class RepliesInput(_FileInput):
    """The seller replies file."""

    columns: ReplyColumns


class DncInput(_FileInput):
    """The do-not-contact file. Columns: the merge key field, note and logged_at."""

    columns: dict[str, Text] = Field(min_length=1)


class Sources(_Strict):
    """Input adapters and mappings: config/sources.yaml."""

    listing_sources: dict[str, ListingSource] = Field(min_length=1)
    aliases: dict[str, list[Text]] = {}
    catalog: dict[str, list[Text]] = {}
    events: EventsInput
    changes: ChangesInput
    replies: RepliesInput
    dnc: DncInput


# ---------------------------------------------------------------------------------------------------------
# Models: bots/<name>.md front matter
# ---------------------------------------------------------------------------------------------------------


class BotMeta(_Strict):
    """A bot's settings: the YAML front matter of bots/<name>.md."""

    name: Name
    responsibility: Responsibility
    description: Name
    model: Name
    effort: Effort | None
    effort_when_large: Effort | None = None
    large_input_items: int | None = Field(default=None, ge=1)
    effort_on_retry: Effort | None = None  # left out: one level above `effort`; filled in when the file loads
    escalate_model: str | None = None
    fallback_models: list[Name] = []
    server_fallback: bool = True  # only sent to a model the capability table says supports it (doctor warns)
    max_tokens: int = Field(gt=0)
    backend: Backend | None = None  # null: the run's backend
    skills: list[RelPath] = []
    enabled: bool

    @model_validator(mode="before")
    @classmethod
    def _default_retry_effort(cls, data: Any) -> Any:
        if isinstance(data, dict) and "effort_on_retry" not in data:
            effort = data.get("effort")
            return {**data, "effort_on_retry": NEXT_EFFORT.get(effort) if isinstance(effort, str) else None}
        return data

    @model_validator(mode="after")
    def _large_needs_threshold(self) -> BotMeta:
        if self.effort_when_large is not None and self.large_input_items is None:
            raise ValueError("large_input_items: required when effort_when_large is set")
        return self


# ---------------------------------------------------------------------------------------------------------
# Models: the rules block in SKILL.md
# ---------------------------------------------------------------------------------------------------------


class Trigger(_Strict):
    """Which events open a search: one stage, or a list of them ("Sourcing", or [Sourcing, Re-Sourcing])."""

    pipelines: list[Name] = Field(min_length=1)
    to_stage: list[Name] = Field(min_length=1)
    close_on_other_stage: bool

    @field_validator("to_stage", mode="before")
    @classmethod
    def _one_stage_is_a_list(cls, value: Any) -> Any:
        return [value] if isinstance(value, str) else value


class EventRules(_Strict):
    """Event de-duplication."""

    dedupe_key: Name
    same_id_different_payload: Literal["first_wins_with_alert"]


class CriteriaRules(_Strict):
    """Which request fields a search needs."""

    required: list[Name]
    ask_once: bool


class Routing(_Strict):
    """Who gets the notes and how messages are signed."""

    no_owner: Name  # a vocabulary role: admin, or one the pack adds (checked against pack.yaml at load)
    owner_signer: Name
    admin_signer: Name


class StatedNeed(_Strict):
    """A customer need that ranks items but never removes one."""

    id: Name
    request_pattern: Name
    item_pattern: Name
    ask: Name


class OrderKey(_Strict):
    """One tie-break key of the default order."""

    field: Name
    desc: bool = False


def _order_tag(value: Any) -> str:
    return "key" if isinstance(value, (dict, OrderKey)) else "name"


# Either the string "stated_need" or a mapping {field, desc}.
OrderItem = Annotated[
    Annotated[str, Tag("name")] | Annotated[OrderKey, Tag("key")],
    Discriminator(_order_tag),
]


class Shortlist(_Strict):
    """Shortlist size and default order."""

    size: int = Field(ge=1)
    default_order: list[OrderItem]
    unpriced: Literal["after_priced", "in_order"]
    stated_needs: list[StatedNeed] = []

    @field_validator("default_order")
    @classmethod
    def _names_are_stated_need(cls, value: list[Any]) -> list[Any]:
        for item in value:
            if isinstance(item, str) and item != "stated_need":
                raise ValueError(
                    f"'{item}' is not valid here; use 'stated_need' or a mapping with a 'field' key"
                )
        return value


class _CheckBase(_Strict):
    id: Name
    scope: Literal["item", "unit"] = "item"
    report_alone: bool = False


class EqualsCheck(_CheckBase):
    """Item fields equal the request fields, compared pairwise after normalising."""

    type: Literal["equals"]
    item: StrList
    request: StrList
    normalise: Literal["alnum_ci"] = "alnum_ci"

    @model_validator(mode="after")
    def _same_length(self) -> EqualsCheck:
        if len(self.item) != len(self.request):
            raise ValueError("item and request must list the same number of fields")
        return self


class AllTokensInCheck(_CheckBase):
    """Every word of a request field appears in one of the item fields."""

    type: Literal["all_tokens_in"]
    item: StrList
    request: Name


class RangeCheck(_CheckBase):
    """An item number lies between two request limits (inclusive; a blank limit is open)."""

    type: Literal["range"]
    item: Name
    min: str | None = None
    max: str | None = None

    @model_validator(mode="after")
    def _has_a_limit(self) -> RangeCheck:
        if self.min is None and self.max is None:
            raise ValueError("needs min, max or both")
        return self


class MinCheck(_CheckBase):
    """An item number is at least a request limit, less an optional tolerance."""

    type: Literal["min"]
    item: Name
    limit: Name
    if_missing: IfMissing = "fail"
    tolerance: Tolerance | None = None


class MaxCheck(_CheckBase):
    """An item number is at most a request limit, plus an optional tolerance (500, or "5%" of the limit)."""

    type: Literal["max"]
    item: Name
    limit: Name
    if_missing: IfMissing = "fail"
    tolerance: Tolerance | None = None


class StatusCheck(_CheckBase):
    """The item's status is not the given status."""

    type: Literal["status"]
    status: ItemStatus


class PatternCheck(_CheckBase):
    """Text fields must not match any of the patterns.

    ``risk: true`` makes a match a risk flag (like the flags below: bots never see the listing's text), not
    a plain marker such as "no dealers".
    """

    type: Literal["pattern"]
    fields: list[Name] = Field(min_length=1)
    patterns: list[Name] = Field(min_length=1)
    reason: Name
    risk: bool = False


class MaxAgeCheck(_CheckBase):
    """A date field is at most N days before the run date."""

    type: Literal["max_age"]
    item: Name
    max_days: int = Field(ge=0)
    if_missing: IfMissing = "fail"


class InSetCheck(_CheckBase):
    """An item field is one of the allowed values and none of the excluded ones (an empty list allows all).

    The values arrive as written in YAML; ``load_config`` converts each one to the item field's type
    (a whole number for an int field, a string for a text field, an ISO date string for a date field).
    ``if_missing`` says what a listing with no value gets when either list names a value: fail, or pass.
    """

    type: Literal["in_set"]
    item: Name
    allowed: list[Any] = []
    excluded: list[Any] = []
    if_missing: Literal["fail", "pass"] = "fail"


Check = Annotated[
    EqualsCheck | AllTokensInCheck | RangeCheck | MinCheck | MaxCheck | StatusCheck | PatternCheck | MaxAgeCheck | InSetCheck,
    Field(discriminator="type"),
]


class Flag(_Strict):
    """A flagged listing is shown as "flagged, not contacted" and its text never reaches a bot."""

    id: Name
    reason: Name
    fields: list[Name] = Field(min_length=1)
    patterns: list[Name] = Field(min_length=1)


class Merge(_Strict):
    """Items that share the key are one unit, when they agree on every must_agree field.

    Items that share the key but differ on a must_agree field (or leave one blank) are kept apart and flagged
    rego_conflict: never merged, ranked or contacted. A unit gets one enquiry, ever, to its cheapest open item.
    """

    key: Name
    contact: Literal["cheapest"]
    must_agree: list[Name] = Field(min_length=1)
    unit_level: list[str] = []

    @field_validator("contact", mode="before")
    @classmethod
    def _one_enquiry_per_unit(cls, value: Any) -> Any:
        if value == "all":
            raise ValueError(
                "'all' would send more than one enquiry about the same unit, which breaks never-contact-twice "
                "(one enquiry per unit, ever); use cheapest"
            )
        return value


class ContactRules(_Strict):
    """Who counts as contacted. A pending enquiry always counts (count_pending: true is the only value), and a contact
    row is written only when a message is approved (contacted_when: approved is the only value)."""

    identity: list[str]
    count_pending: Literal[True]
    contacted_when: Literal["approved"]

    @field_validator("contacted_when", mode="before")
    @classmethod
    def _contact_means_approved(cls, value: Any) -> Any:
        if value == "drafted":
            raise ValueError(
                "'drafted' is not allowed: a contact row is written only when a message is approved (it means the "
                "message was approved and sent, and a draft may still be rejected); use approved"
            )
        return value

    @field_validator("count_pending", mode="before")
    @classmethod
    def _pending_counts(cls, value: Any) -> Any:
        if value is False:
            raise ValueError(
                "false would let a second enquiry go to someone who already has one pending, which breaks "
                "never-contact-twice; set it to true"
            )
        return value


class IntentRule(_Strict):
    """What to do when a reply has this intent, and how patterns and the bot combine."""

    action: IntentAction
    combine: Literal["union", "bot_decides"] = "union"
    patterns: list[Name] = []


class ReplyRules(_Strict):
    """How seller replies are read and routed.

    ``intents`` maps an intent name to its rule. It must hold ``stop``; any other name is a new intent.
    """

    order_by: Name
    intents: dict[str, IntentRule]
    unclear: Literal["handoff"]
    unknown_listing: Literal["handoff_admin_unsolicited"]
    closed_request: Literal["handoff_marked_closed"]  # a reply for a closed request (the first pack calls it a deal)


class DraftRule(_Strict):
    """Checks a draft of one kind must pass."""

    max_chars: int = Field(gt=0)
    must_not_include: list[Literal["customer_name", "budget_figure"]] = []
    price_figures: Literal["own_listing_only", "any", "none"] = "any"
    must_name: list[str] = []
    must_ask: list[Name] = []  # questions every text of this kind asks, each found by the pattern group ask_<name>
    forbidden: list[str] = []


class Drafts(_Strict):
    """Rules per kind of draft."""

    seller_enquiry: DraftRule
    note_summary: DraftRule
    rank_reason: DraftRule
    handoff_summary: DraftRule  # code text: a hand-off summary built from a reply's intents
    review_reason: DraftRule  # bot text: a review bot's reason


class Rules(_Strict):
    """The machine-readable rules block of SKILL.md."""

    version: Literal[1]
    trigger: Trigger
    events: EventRules
    criteria: CriteriaRules
    routing: Routing
    shortlist: Shortlist
    checks: list[Check]
    flags: list[Flag]
    merge: Merge
    contacts: ContactRules
    replies: ReplyRules
    drafts: Drafts
    patterns: dict[str, list[Name]]
    templates: dict[str, str]

    @field_validator("checks", "flags")
    @classmethod
    def _unique_ids(cls, value: list[Any]) -> list[Any]:
        seen: set[str] = set()
        for item in value:
            if item.id in seen:
                raise ValueError(f"duplicate id '{item.id}'")
            seen.add(item.id)
        return value


# ---------------------------------------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Bot:
    """One bot: its settings, its prompt and the file it came from."""

    meta: BotMeta
    body: str
    file: str


@dataclass(frozen=True)
class Loaded:
    """The validated pack. ``skill_texts`` maps a skill folder to its full SKILL.md text."""

    app: AppConfig
    pack: Pack
    sources: Sources
    bots: dict[str, Bot]
    rules: Rules
    skill_texts: dict[str, str]
    rules_hash: str
    warnings: list[str]
    root: Path


def sold_intent(rules: Rules) -> str:
    """The name of the reply intent whose action marks an item no longer available (a pack calls it "sold", another
    "leased"); "sold" when the pack has none."""
    return next((name for name, rule in rules.replies.intents.items() if rule.action == "mark_sold_and_withdraw"), "sold")


# ---------------------------------------------------------------------------------------------------------
# Reading files
# ---------------------------------------------------------------------------------------------------------

M = TypeVar("M", bound=BaseModel)
T = TypeVar("T")


def _read_text(root: Path, rel: str) -> str:
    """Read a UTF-8 file (BOM allowed, line endings normalised) or raise a ConfigError."""
    try:
        return (root / rel).read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        raise ConfigError(rel, "", "file not found") from None
    except UnicodeDecodeError:
        raise ConfigError(rel, "", "not valid UTF-8 text") from None
    except OSError as exc:
        raise ConfigError(rel, "", f"cannot be read ({exc.strerror or exc})") from None


class _UniqueKeyLoader(yaml.SafeLoader):
    """A YAML loader that refuses a repeated key (and a second `<<`) instead of silently keeping the last one."""

    def construct_document(self, node: Any) -> Any:
        # PyYAML flattens `<<` merges in place while it builds objects, so look at the nodes before that starts.
        self._refuse_repeats(node, set(), set())
        return super().construct_document(node)

    def _refuse_repeats(self, node: Any, done: set[int], active: set[int]) -> None:
        """Check every mapping in the document, including the ones that are only reached through a `<<` merge."""
        if id(node) in done:
            return
        done.add(id(node))
        if isinstance(node, yaml.SequenceNode):
            for item in node.value:
                self._refuse_repeats(item, done, active)
        elif isinstance(node, yaml.MappingNode):
            active.add(id(node))
            self._check_mapping(node, active)
            for key_node, value_node in node.value:
                self._refuse_repeats(key_node, done, active)
                self._refuse_repeats(value_node, done, active)
            active.discard(id(node))

    def _check_mapping(self, node: Any, active: set[int]) -> None:
        merges = [(k, v) for k, v in node.value if k.tag == "tag:yaml.org,2002:merge"]
        if len(merges) > 1:
            raise yaml.constructor.ConstructorError(
                None,
                None,
                "more than one '<<' merge key in a mapping (merge several with <<: [*a, *b])",
                merges[1][0].start_mark,
            )
        for key_node, value_node in merges:
            merged = value_node.value if isinstance(value_node, yaml.SequenceNode) else [value_node]
            if any(id(m) in active for m in merged):
                raise yaml.constructor.ConstructorError(
                    None, None, "a mapping cannot be merged into itself", key_node.start_mark
                )
        seen: set[Hashable] = set()
        for key_node, _value_node in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                continue  # `<<: *anchor` merges another mapping; explicit keys override its keys by design
            key = self.construct_object(key_node, deep=True)
            if isinstance(key, Hashable):
                if key in seen:
                    raise yaml.constructor.ConstructorError(
                        None, None, f"duplicate key '{key}'", key_node.start_mark
                    )
                seen.add(key)


def _parse_yaml(text: str, rel: str, line_offset: int = 0) -> Any:
    """Parse YAML; errors become ConfigErrors that name the line (offset for text inside a larger file)."""
    try:
        return yaml.load(text, Loader=_UniqueKeyLoader)  # noqa: S506 (a SafeLoader subclass)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        problem = getattr(exc, "problem", None) or str(exc).splitlines()[0]
        where = f"line {mark.line + 1 + line_offset}" if mark is not None else "yaml"
        raise ConfigError(rel, where, f"invalid YAML: {problem}") from None


def _parse_mapping(text: str, rel: str, line_offset: int = 0) -> dict[str, Any]:
    data = _parse_yaml(text, rel, line_offset)
    if data is None:
        raise ConfigError(rel, "", "file is empty")
    if not isinstance(data, dict):
        raise ConfigError(rel, "", "must be a mapping of settings (key: value lines)")
    return data


def _split_front_matter(text: str, rel: str) -> tuple[str, str]:
    """Split a bot file into its YAML front matter and its prompt body."""
    lines = text.split("\n")
    if lines[0].strip() != "---":
        raise ConfigError(rel, "front matter", "missing: the file must start with a line holding only ---")
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            return "\n".join(lines[1:index]), "\n".join(lines[index + 1 :]).strip()
    raise ConfigError(rel, "front matter", "not closed: add a line holding only --- after the settings")


def _extract_rules_block(text: str, rel: str) -> tuple[str, int]:
    """Return the rules block text and the number of lines before it in the file."""
    pattern = re.compile(r"^```yaml[ \t]+" + re.escape(RULES_FENCE) + r"[ \t]*\n(.*?)^```[ \t]*$", re.M | re.S)
    found = list(pattern.finditer(text))
    if not found:
        raise ConfigError(
            rel, RULES_FENCE, f"block not found: add a fenced block that starts with ```yaml {RULES_FENCE}"
        )
    if len(found) > 1:
        raise ConfigError(rel, RULES_FENCE, "found more than once: keep a single rules block")
    match = found[0]
    return match.group(1), text.count("\n", 0, match.start(1))


# ---------------------------------------------------------------------------------------------------------
# Turning Pydantic errors into "<file>: <key>: <problem>"
# ---------------------------------------------------------------------------------------------------------


def _members(tp: Any) -> list[Any]:
    """The concrete types inside Annotated and unions (None included)."""
    origin = get_origin(tp)
    if origin is Annotated:
        return _members(get_args(tp)[0])
    if origin is Union or origin is types.UnionType:
        return [member for arg in get_args(tp) for member in _members(arg)]
    return [tp]


def _models(tp: Any) -> list[type[BaseModel]]:
    return [m for m in _members(tp) if isinstance(m, type) and issubclass(m, BaseModel)]


def _literals(tp: Any) -> list[Any]:
    return [v for m in _members(tp) if get_origin(m) is Literal for v in get_args(m)]


def _step(tp: Any, part: Any) -> Any:
    """The annotation one location part below ``tp`` (a list index, a mapping key or a field), or None."""
    for member in _members(tp):
        origin = get_origin(member)
        if origin is dict:
            return get_args(member)[1]
        if origin is list:
            if isinstance(part, int):
                return get_args(member)[0]
        elif isinstance(member, type) and issubclass(member, BaseModel) and isinstance(part, str):
            if part in member.model_fields:
                return member.model_fields[part].annotation
    return None


def _union_branches(tp: Any) -> list[Any]:
    """The branches of a union (seen through Annotated); empty when ``tp`` is not a union."""
    while get_origin(tp) is Annotated:
        tp = get_args(tp)[0]
    if get_origin(tp) is Union or get_origin(tp) is types.UnionType:
        return [arg for arg in get_args(tp) if arg is not type(None)]
    return []


def _branch_tag(branch: Any) -> Any:
    """The discriminator value of a union branch: an explicit Tag, or the model's `type` literal."""
    if get_origin(branch) is Annotated:
        for meta in get_args(branch)[1:]:
            if isinstance(meta, Tag):
                return meta.tag
    for member in _members(branch):
        if isinstance(member, type) and issubclass(member, BaseModel):
            field = member.model_fields.get("type")
            if field is not None and len(get_args(field.annotation)) == 1:
                return get_args(field.annotation)[0]
    return None


def _trace(model: type[BaseModel], loc: Sequence[Any]) -> list[tuple[Any, str, Any]]:
    """Walk a Pydantic location through the model. Each part is a "step", a union "label" or a "marker".

    A part right after a union is the name of the branch Pydantic tried (a discriminator tag), not a key in the
    file, even when a key of the same name exists. The third item is the annotation after the part.
    """
    tp: Any = model
    out: list[tuple[Any, str, Any]] = []
    for part in loc:
        if part == "[key]":
            out.append((part, "marker", tp))
        elif isinstance(part, str) and len(_union_branches(tp)) > 1:
            for branch in _union_branches(tp):
                if _branch_tag(branch) == part:
                    tp = _members(branch)[0]
                    break
            out.append((part, "label", tp))
        else:
            nxt = _step(tp, part)
            tp = tp if nxt is None else nxt
            out.append((part, "step", tp))
    return out


def _annotation_at(model: type[BaseModel], loc: Sequence[Any]) -> Any:
    """The annotation Pydantic validated at ``loc`` (for a trailing "[key]": the mapping's key type)."""
    if loc and loc[-1] == "[key]":
        for member in _members(_annotation_at(model, loc[:-2])):
            if get_origin(member) is dict:
                return get_args(member)[0]
        return None
    trace = _trace(model, loc)
    return trace[-1][2] if trace else model


def _clean_loc(model: type[BaseModel], loc: Sequence[Any], data: Any, err_type: str) -> list[str]:
    """Location parts as written in the file: list indexes become the item's id, union labels are dropped."""
    parts: list[str] = []
    node = data
    last = len(loc) - 1
    for index, (part, kind, _tp) in enumerate(_trace(model, loc)):
        if kind != "step":
            continue
        if isinstance(node, dict):
            if part in node:
                parts.append(str(part))
                node = node[part]
            elif index == last and err_type == "missing":
                parts.append(str(part))
        elif isinstance(node, list) and isinstance(part, int) and 0 <= part < len(node):
            item = node[part]
            ident = item.get("id") if isinstance(item, dict) else None
            parts.append(ident if isinstance(ident, str) else f"[{part}]")
            node = item
    return parts


def _dotted(parts: Sequence[str]) -> str:
    out = ""
    for part in parts:
        out += part if part.startswith("[") else (("." if out else "") + part)
    return out


_TYPE_TEXT = {
    "string_type": "must be text",
    "int_type": "must be a whole number",
    "int_parsing": "must be a whole number",
    "int_from_float": "must be a whole number",
    "float_type": "must be a number",
    "float_parsing": "must be a number",
    "bool_type": "must be true or false",
    "bool_parsing": "must be true or false",
    "list_type": "must be a list",
    "dict_type": "must be a mapping",
    "model_type": "must be a mapping",
    "model_attributes_type": "must be a mapping",
    "string_too_short": "must not be empty",
}


def _choice_message(model: type[BaseModel], loc: Sequence[Any], ctx: Mapping[str, Any]) -> str:
    """"must be one of a, b, c" (with ", or null" when the key may be null)."""
    tp = _annotation_at(model, loc)
    values = _literals(tp)
    if not values:
        values = re.findall(r"'([^']*)'", str(ctx.get("expected", "")))
    text = "must be one of " + ", ".join(str(v) for v in values)
    if type(None) in _members(tp):
        text += ", or null"
    return text


def _unknown_key_message(model: type[BaseModel], loc: Sequence[Any]) -> str:
    bad = str(loc[-1])
    allowed = [name for cls in _models(_annotation_at(model, loc[:-1])) for name in cls.model_fields]
    text = "unknown key"
    close = difflib.get_close_matches(bad, allowed, n=1)
    if close:
        text += f"; did you mean '{close[0]}'?"
    if allowed:
        text += f" (allowed: {', '.join(allowed)})"
    return text


def _describe(err: Mapping[str, Any], model: type[BaseModel]) -> str:
    """One Pydantic error as a short problem statement."""
    kind = err["type"]
    loc = tuple(err["loc"])
    ctx = err.get("ctx") or {}
    if kind in ("missing", "union_tag_not_found"):
        return "is required"
    if kind == "extra_forbidden":
        return _unknown_key_message(model, loc)
    if kind == "literal_error":
        return _choice_message(model, loc, ctx)
    if kind == "union_tag_invalid":
        return "must be one of " + ", ".join(re.findall(r"'([^']*)'", str(ctx.get("expected_tags", ""))))
    if kind in _TYPE_TEXT:
        return _TYPE_TEXT[kind]
    if kind == "too_short":
        minimum = ctx.get("min_length", 1)
        return "must not be empty" if minimum == 1 else f"needs at least {minimum} items"
    if kind == "string_too_long":
        limit = ctx.get("max_length", 1)
        return "must be a single character" if limit == 1 else f"must be at most {limit} characters"
    for ctx_key, template in (
        ("ge", "must be at least {}"),
        ("gt", "must be more than {}"),
        ("le", "must be at most {}"),
        ("lt", "must be less than {}"),
    ):
        if ctx_key in ctx:
            return template.format(ctx[ctx_key])
    msg = str(err["msg"])
    if msg.startswith("Value error, "):
        return msg[len("Value error, ") :]
    return msg[:1].lower() + msg[1:]


def _tag_key(err: Mapping[str, Any]) -> list[str]:
    """An invalid or missing union tag is reported on the tag's own key (for example "type")."""
    if err["type"] in ("union_tag_invalid", "union_tag_not_found"):
        found = re.fullmatch(r"'(\w+)'", str((err.get("ctx") or {}).get("discriminator", "")))
        if found:
            return [found.group(1)]
    return []


def _convert(exc: ValidationError, model: type[BaseModel], data: Any, rel: str) -> ConfigError:
    """Turn a Pydantic ValidationError into one ConfigError (the first problem, the rest in ``also``)."""
    problems: list[ConfigError] = []
    seen: set[tuple[str, str]] = set()
    # Unknown keys first: a typo is the usual cause of the "is required" error that comes with it.
    ordered = sorted(exc.errors(include_url=False), key=lambda e: e["type"] != "extra_forbidden")
    for err in ordered:
        parts = _clean_loc(model, err["loc"], data, err["type"]) + _tag_key(err)
        key, text = _dotted(parts), _describe(err, model)
        if (key, text) not in seen:
            seen.add((key, text))
            problems.append(ConfigError(rel, key, text))
    return _combine(problems)


def _validate(model: type[M], data: Any, rel: str) -> M:
    """Validate parsed YAML against a model; a failure is a ConfigError, never a Pydantic traceback."""
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        raise _convert(exc, model, data, rel) from None


def _load_model(root: Path, rel: str, model: type[M]) -> M:
    return _validate(model, _parse_mapping(_read_text(root, rel), rel), rel)


# ---------------------------------------------------------------------------------------------------------
# Bots and skills
# ---------------------------------------------------------------------------------------------------------


def _load_bot(path: Path, rel: str) -> Bot:
    """Read one bots/<name>.md file."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(rel, "", f"cannot be read as UTF-8 text ({exc})") from None
    front, body = _split_front_matter(text, rel)
    data = _parse_mapping(front, rel, line_offset=1)
    refused = [
        ConfigError(rel, key, "not supported on this API version") for key in data if key in UNSUPPORTED_BOT_KEYS
    ]
    clean = {k: v for k, v in data.items() if k not in UNSUPPORTED_BOT_KEYS}
    problems = list(refused)
    meta: BotMeta | None = None
    try:
        meta = _validate(BotMeta, clean, rel)
    except ConfigError as exc:
        problems.append(exc)
    if meta is not None and meta.name != path.stem:
        problems.append(ConfigError(rel, "name", f"must equal the file name ('{path.stem}')"))
    if not body:
        problems.append(ConfigError(rel, "body", "empty: the bot needs instructions after the front matter"))
    if problems:
        raise _combine(problems)
    assert meta is not None
    return Bot(meta=meta, body=body, file=rel)


def _load_bots(root: Path, app: AppConfig) -> dict[str, Bot]:
    """Read every bot file in the bots folder."""
    folder = root / app.paths.bots
    if not folder.is_dir():
        raise ConfigError(APP_FILE, "paths.bots", f"folder '{app.paths.bots}' not found")
    bots: dict[str, Bot] = {}
    errors: list[ConfigError] = []
    for path in sorted(folder.glob("*.md")):
        try:
            bots[path.stem] = _load_bot(path, f"{app.paths.bots}/{path.name}")
        except ConfigError as exc:
            errors.append(exc)
    if errors:
        raise _combine(errors)
    return bots


def _collect_skill_texts(
    root: Path, app: AppConfig, bots: Mapping[str, Bot], rules_skill_text: str, errs: list[ConfigError]
) -> dict[str, str]:
    """Map each skill folder (the rules skill and every bot's skills) to its SKILL.md text."""
    texts = {app.paths.skill: rules_skill_text}
    for bot in bots.values():
        for index, folder in enumerate(bot.meta.skills):
            if folder in texts:
                continue
            key = f"skills[{index}]"
            if not (root / folder).is_dir():
                errs.append(ConfigError(bot.file, key, f"skill folder '{folder}' not found"))
            elif not (root / folder / "SKILL.md").is_file():
                errs.append(ConfigError(bot.file, key, f"skill folder '{folder}' has no SKILL.md"))
            else:
                texts[folder] = _read_text(root, f"{folder}/SKILL.md")
    return texts


def _check_model_prices(bots: Mapping[str, Bot], prices: Mapping[str, Price], errors: list[ConfigError]) -> None:
    """Every model a bot can use (its own, its escalation and its fallbacks) needs a prices row.

    Without one the budget could not count the call, so the run would not stay inside its cost caps.
    """
    for bot in bots.values():
        used = [("model", bot.meta.model)]
        if bot.meta.escalate_model:
            used.append(("escalate_model", bot.meta.escalate_model))
        used += [(f"fallback_models[{i}]", m) for i, m in enumerate(bot.meta.fallback_models)]
        for key, model_id in used:
            if model_id not in prices:
                problem = f"{model_id} has no price: add a row for it under prices_usd_per_mtok in {APP_FILE}"
                errors.append(ConfigError(bot.file, key, problem))


def _check_server_fallback(bots: Mapping[str, Bot], warnings: list[str]) -> None:
    """Warn, once per bot, when it asks for server-side fallback on a model that does not support it.

    Nothing breaks (the gateway only sends the fallback where the capability table allows it), so this is a warning.
    """
    for bot in bots.values():
        model = bot.meta.model
        if bot.meta.enabled and bot.meta.server_fallback and not supports_server_fallback(model):
            warnings.append(
                f"{bot.file}: server_fallback: {model} does not support server-side fallback, so it is never sent; "
                "set server_fallback: false to silence this"
            )


def _check_cost_caps(app: AppConfig, bots: Mapping[str, Bot], warnings: list[str]) -> None:
    """Warn when a cost cap is below the worst single call: that bot's calls would be refused before they run.

    The worst call fills ``max_tokens`` at the output price of the dearest model the bot can use (its own, its
    escalation model or a fallback). The prompt is not counted: it is not known until the run.
    """
    worst, who = 0.0, ""
    for bot in bots.values():
        if not bot.meta.enabled:
            continue
        models = [bot.meta.model, *([bot.meta.escalate_model] if bot.meta.escalate_model else []), *bot.meta.fallback_models]
        for model in models:
            price = app.prices_usd_per_mtok.get(model)
            if price is not None and bot.meta.max_tokens * price.output / 1_000_000 > worst:
                worst = bot.meta.max_tokens * price.output / 1_000_000
                who = f"bot '{bot.meta.name}' on {model}, max_tokens {bot.meta.max_tokens}"
    caps = [("max_cost_usd_per_run", app.limits.max_cost_usd_per_run), ("max_cost_usd_per_day", app.limits.max_cost_usd_per_day)]
    for key, cap in caps:
        if cap is not None and cap < worst:
            warnings.append(
                f"{APP_FILE}: limits.{key}: ${cap:.2f} is below the worst single-call cost ${worst:.2f} ({who}), "
                "so that call would be refused before it runs"
            )


# ---------------------------------------------------------------------------------------------------------
# Cross-checks
# ---------------------------------------------------------------------------------------------------------

# A pattern that matches all of these texts applies to everything, which is almost never intended.
_PROBE_TEXTS = ("", "x", "Hello world 123")


class _Reporter:
    """Collects the problems and warnings found while cross-checking one file."""

    def __init__(self, errors: list[ConfigError], warnings: list[str], file: str) -> None:
        self.errors, self.warnings, self.file = errors, warnings, file

    def __call__(self, key: str, problem: str) -> None:
        self.errors.append(ConfigError(self.file, key, problem))

    def at(self, file: str) -> _Reporter:
        """A reporter for another file that shares this one's lists."""
        return _Reporter(self.errors, self.warnings, file)

    def warn(self, key: str, problem: str) -> None:
        self.warnings.append(f"{self.file}: {key}: {problem}")

    def regex(self, key: str, pattern: str, *, permanent: bool = False, who: str = "sender") -> bool:
        """Check a pattern (compiled case-insensitively). Returns False, with an error, when it does not compile.

        A pattern that matches every probe text is a warning, or an error when ``permanent`` (a match writes a
        do-not-contact row that nothing takes back). ``who``: the pack's word for the one who sent the reply.
        """
        try:
            compiled = re.compile(pattern, re.IGNORECASE)
        except re.error as exc:
            self(key, f"invalid regex '{pattern}': {exc}")
            return False
        if all(compiled.search(text) for text in _PROBE_TEXTS):
            if permanent:
                self(
                    key,
                    f"regex '{pattern}' matches every text, so every reply would put the {who} on the do-not-contact list",
                )
            else:
                self.warn(key, f"regex '{pattern}' matches every text, so it applies to everything")
        return True


def _names(values: Iterable[str]) -> str:
    return ", ".join(values)


def _placeholders(template: str) -> list[str]:
    """Every {placeholder} in a format string, as written (so {a.b} and {} show up); ValueError if unbalanced."""
    return [name for _text, name, _spec, _conv in string.Formatter().parse(template) if name is not None]


def _format_problem(text: str) -> str | None:
    """Why a {value}-style display format cannot be applied to a number, or None. Never raises."""
    try:
        text.format(value=1234.5)
    except KeyError as exc:
        return f"unknown placeholder {{{exc.args[0]}}}; use {{value}}"
    except Exception as exc:  # noqa: BLE001 - any failure on a sample value is a config error
        return f"{exc}; use {{value}}, for example {{value:,.0f}}"
    return None


def _article(word: str) -> str:
    return "an" if word[:1] in "aeiou" else "a"


def _check_fills(add: _Reporter, key: str, parser: str, field_type: str) -> None:
    """A parser can only fill the field types listed for it in PARSER_FIELD_TYPES."""
    fills = PARSER_FIELD_TYPES.get(parser)
    if fills is not None and field_type not in fills:
        add(key, f"'{parser}' cannot fill {_article(field_type)} {field_type} field (it fills {_names(fills)} fields)")


def _coerce_allowed(value: Any, definition: FieldDef | None) -> Any:
    """Convert one in_set value to its item field's type. Raises ValueError with the problem."""
    if value is None or isinstance(value, (bool, list, dict)):
        raise ValueError(f"{value!r} is not text or a number")
    kind = definition.type if definition is not None else "text"
    if kind == "enum":
        text = str(value)
        if definition is not None and definition.values is not None and text not in definition.values:
            raise ValueError(f"'{text}' is not one of {_names(definition.values)}")
        return text
    if kind == "int":
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, int):
            return value
        if isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
            return int(value.strip())
        raise ValueError(f"'{value}' is not a whole number")
    if kind in ("number", "money"):
        try:
            return float(str(value).replace(",", "").lstrip("$"))
        except ValueError:
            raise ValueError(f"'{value}' is not a number") from None
    if kind == "date":
        try:
            return value.isoformat() if isinstance(value, date) else date.fromisoformat(str(value)).isoformat()
        except ValueError:
            raise ValueError(f"'{value}' is not a date (use YYYY-MM-DD)") from None
    return str(value)


def _check_pack(pack: Pack, add: _Reporter) -> None:
    """Pack-level consistency: names, display formats, overlaps."""
    for section in ("request_fields", "item_fields"):
        for name in getattr(pack, section):
            if not name.isidentifier():
                add(f"{section}.{name}", "must be a plain name (letters, digits and underscores)")
    for index, name in enumerate(pack.text_fields):
        if not name.isidentifier():
            add(f"text_fields[{index}]", f"'{name}' must be a plain name (letters, digits and underscores)")
        if name in pack.item_fields:
            add(f"text_fields[{index}]", f"'{name}' is also an item field; use one or the other")
    if "id" in pack.item_fields:
        add("item_fields.id", "'id' is reserved for the item id")
    formats = [key for key in pack.display if key not in DISPLAY_TEMPLATES]
    for section in ("request_fields", "item_fields"):
        for name, definition in getattr(pack, section).items():
            if definition.format is not None and definition.format not in formats:
                add(
                    f"{section}.{name}.format",
                    f"unknown display format '{definition.format}'; known: {_names(formats)}",
                )
            if definition.type in ("money", "date") and definition.type not in pack.display:
                add("display", f"'{definition.type}' format is required (used by {section}.{name})")
    _check_display(pack, add)
    _check_labels(pack, add)
    _check_enquiry_tone(pack.enquiry_tone, add)


def _tone_regex(add: _Reporter, key: str, pattern: str, *, sample: str | None = None) -> re.Pattern[str] | None:
    """Compile one pattern of ``enquiry_tone`` as a check does (case-insensitive). An error, and None, when it does not
    compile or matches every probe text (every enquiry would fail it). ``sample``: the first name an introduction's
    ``{owner}`` stands for."""
    try:
        compiled = re.compile(pattern if sample is None else pattern.replace(OWNER_MARK, re.escape(sample)), re.IGNORECASE)
    except re.error as exc:
        add(key, f"invalid regex '{pattern}': {exc}")
        return None
    if all(compiled.search(text) for text in _PROBE_TEXTS):
        add(key, f"regex '{pattern}' matches every text, so every enquiry would fail")
        return None
    return compiled


def _check_enquiry_tone(tone: EnquiryTone, add: _Reporter) -> None:
    for index, pattern in enumerate(tone.introductions):
        key = f"enquiry_tone.introductions[{index}]"
        compiled = _tone_regex(add, key, pattern, sample="Sam")
        if compiled is not None and "business" not in compiled.groupindex:
            add(key, f"regex '{pattern}' has no (?P<business>...) group, so it cannot say which business is named")
    for group, check in tone.wording.items():
        for index, pattern in enumerate(check.patterns):
            _tone_regex(add, f"enquiry_tone.wording.{group}.patterns[{index}]", pattern)


def engine_id_tables() -> dict[str, tuple[str, ...]]:
    """Every table of ids the engine shows to a person or a bot, by name. A pack gives a label to each id that carries
    a word of its first business (pack.yaml ``labels``). The two status tables have no labels: the item status ``sold``
    is shown as ``vocabulary.sold``, and the request statuses hold no word of any business."""
    return {
        "queue kinds": QUEUE_KINDS,
        "draft kinds": tuple(Drafts.model_fields),
        "reply actions": INTENT_ACTIONS,
        "reply intents the engine knows": ENGINE_INTENTS,
        "counts": COUNT_NAMES,
        "rule ids and markers": ENGINE_IDS,
        "attention flags": ATTENTION_FLAGS,
        "request statuses": REQUEST_STATUSES,
        "item statuses": ITEM_STATUSES,
    }


def label_ids() -> tuple[str, ...]:
    """Every engine id a pack may label (pack.yaml ``labels``): all of ``engine_id_tables`` but the two status tables."""
    tables = engine_id_tables()
    for statuses in ("item statuses", "request statuses"):
        tables.pop(statuses)
    return tuple(dict.fromkeys(name for ids in tables.values() for name in ids))


def _check_labels(pack: Pack, add: _Reporter) -> None:
    ids = label_ids()
    given: dict[str, str] = {}
    for name, label in pack.labels.items():
        if name == "sold":
            add(f"labels.{name}", "the word for an item that is no longer available is vocabulary.sold, not a label")
        elif name not in ids:
            add(f"labels.{name}", f"'{name}' is not an engine id; the ids are: {_names(ids)}")
        elif label in ids and label != name:
            add(f"labels.{name}", f"'{label}' is the engine's own id for something else; use another word")
        elif label in given:
            add(f"labels.{name}", f"'{label}' is already the label of {given[label]}; each label names one thing")
        given.setdefault(label, name)


def _check_display(pack: Pack, add: _Reporter) -> None:
    fields = list(pack.item_fields)
    names_of_text = [n for n, d in pack.item_fields.items() if d.type in ("text", "enum")]
    for key in NOTE_TEMPLATES:
        allowed = names_of_text if key == "counterparty_line" else [*fields, *NOTE_EXTRA_NAMES]
        problem = line_problem(pack.display[key], allowed)
        if problem:
            add(f"display.{key}", problem + (" (text and enum item fields only)" if key == "counterparty_line" else ""))
            continue
        # Render it with sample facts, filled and empty, as a run will: a line that leaves a brace behind is refused here.
        for facts in (lambda _name: "x", lambda _name: ""):
            shown = render_line(pack.display[key], facts)
            if "{" in shown or "}" in shown:
                add(f"display.{key}", f"is shown as '{shown}' with sample values: a placeholder is left in the line")
                break
    for key, text in pack.display.items():
        if key in NOTE_TEMPLATES:
            continue
        if key == "item_title":
            try:
                names = _placeholders(text)
            except ValueError as exc:
                add("display.item_title", f"invalid format: {exc}")
                continue
            for name in names:
                if name not in pack.item_fields and name != "id":
                    add("display.item_title", f"unknown placeholder '{{{name}}}'; use item fields or id")
        elif "{" in text:
            problem = _format_problem(text)
            if problem:
                add(f"display.{key}", f"invalid format: {problem}")


def _check_sources(sources: Sources, pack: Pack, add: _Reporter) -> None:
    """sources.yaml against pack.yaml: mapping keys, parsers, text fields, enum values, patterns."""
    codes: dict[str, str] = {}
    uses_catalog = False
    for sid, src in sources.listing_sources.items():
        base = f"listing_sources.{sid}"
        if src.code in codes:
            add(f"{base}.code", f"'{src.code}' is already used by {codes[src.code]}")
        codes.setdefault(src.code, sid)
        for fname, fmap in src.fields.items():
            key = f"{base}.fields.{fname}"
            uses_catalog = uses_catalog or fmap.parse == "catalog_text"
            _check_field_map(add, key, fname, fmap, pack)
        for tname in src.text:
            if tname not in pack.text_fields:
                add(f"{base}.text.{tname}", f"unknown text field '{tname}'; known: {_names(pack.text_fields)}")
        if src.id.template is not None:
            try:
                _placeholders(src.id.template)
            except ValueError as exc:
                add(f"{base}.id.template", f"invalid template: {exc}")
    if uses_catalog and not sources.catalog:
        add("catalog", "is empty, but a mapping uses catalog_text")
    for name in sources.aliases:
        if name not in pack.item_fields:
            add(f"aliases.{name}", f"unknown item field '{name}'; known: {_names(pack.item_fields)}")
    for name in sources.events.columns.criteria:
        if name not in pack.request_fields:
            add(
                f"events.columns.criteria.{name}",
                f"unknown request field '{name}'; known: {_names(pack.request_fields)}",
            )
    _check_change_patterns(sources, pack, add)


def _check_field_map(add: _Reporter, key: str, fname: str, fmap: FieldMap, pack: Pack) -> None:
    """One mapping of listing_sources.<id>.fields."""
    composite = COMPOSITE_PARSERS.get(fname)
    if composite is not None:
        if fmap.parse != composite:
            add(f"{key}.parse", f"must be {composite} (the {fname} mapping reads free text)")
        _check_composite_fields(add, key, fname, pack)
    elif fname not in pack.item_fields:
        add(
            key,
            f"unknown field '{fname}'; mapping keys are item fields ({_names(pack.item_fields)}) "
            f"or {_names(COMPOSITE_PARSERS)}",
        )
    elif fmap.parse in COMPOSITE_PARSERS.values():
        add(f"{key}.parse", f"{fmap.parse} only works on the '{_owner_of(fmap.parse)}' mapping")
    definition = pack.item_fields.get(fname)
    if definition is not None:
        if fmap.parse is not None:
            _check_fills(add, f"{key}.parse", fmap.parse, definition.type)
        if fmap.parse == "regex" and fmap.type is not None:
            _check_fills(add, f"{key}.type", fmap.type, definition.type)
        if definition.type == "enum" and fmap.value is not None and definition.values is not None:
            if str(fmap.value) not in definition.values:
                add(f"{key}.value", f"'{fmap.value}' is not one of {_names(definition.values)}")
    if fmap.pattern is not None and add.regex(f"{key}.pattern", fmap.pattern):
        if len(re.compile(fmap.pattern).groupindex) != 1:
            add(f"{key}.pattern", "needs exactly one named group, for example (?P<value>...)")


def _owner_of(parser: str | None) -> str:
    return next(name for name, p in COMPOSITE_PARSERS.items() if p == parser)


def _check_composite_fields(add: _Reporter, key: str, composite: str, pack: Pack) -> None:
    """A composite mapping fills fixed item fields; the pack must have each of them, with a type it can hold."""
    fills = COMPOSITE_FIELDS[composite]
    missing = [name for name in fills if name not in pack.item_fields]
    if missing:
        add(key, f"the {composite} mapping fills {_names(fills)}; add {_names(missing)} to item_fields in {PACK_FILE}")
    for name, kinds in fills.items():
        definition = pack.item_fields.get(name)
        if definition is not None and definition.type not in kinds:
            add(
                key,
                f"the {composite} mapping fills {name} as {' or '.join(kinds)}, but {PACK_FILE} makes it "
                f"{_article(definition.type)} {definition.type} field",
            )


def _check_change_patterns(sources: Sources, pack: Pack, add: _Reporter) -> None:
    """changes.new_listing_patterns: keys name item fields; each regex has the matching named group."""
    allowed = ["id", *COMPOSITE_PARSERS, *pack.item_fields]
    for name, pattern in sources.changes.new_listing_patterns.items():
        key = f"changes.new_listing_patterns.{name}"
        if name not in allowed:
            add(key, f"unknown field '{name}'; use id, vehicle, location or an item field")
            continue
        if name in COMPOSITE_PARSERS:
            _check_composite_fields(add, key, name, pack)
        if add.regex(key, pattern) and f"(?P<{name}>" not in pattern:
            add(key, f"must contain a named group (?P<{name}>...)")


class _RulesCheck:
    """Cross-checks of the rules block against pack.yaml and sources.yaml."""

    def __init__(self, rules: Rules, pack: Pack, sources: Sources, rep: _Reporter) -> None:
        self.rules, self.pack, self.sources, self.rep = rules, pack, sources, rep
        self.item_names = [*pack.item_fields, *(t for t in pack.text_fields if t not in pack.item_fields), "id"]
        self.request_names = list(pack.request_fields)
        self.set_values: dict[str, dict[str, list[Any]]] = {}  # in_set check id -> converted allowed and excluded

    def run(self) -> Rules:
        """Run every check; returns the rules with each in_set check's values converted to the field's type."""
        self.criteria_and_events()
        self.routing()
        self.ids()
        self.checks()
        self.flags()
        self.shortlist()
        self.merge_and_contacts()
        self.replies()
        self.drafts()
        self.patterns()
        self.templates()
        checks = [
            c.model_copy(update=self.set_values[c.id]) if isinstance(c, InSetCheck) else c for c in self.rules.checks
        ]
        return self.rules.model_copy(update={"checks": checks})

    # -- helpers

    def add(self, key: str, problem: str, file: str | None = None) -> None:
        (self.rep if file is None else self.rep.at(file))(key, problem)

    def need(self, key: str, name: str, known: Sequence[str], what: str) -> bool:
        if name in known:
            return True
        self.add(key, f"unknown {what} '{name}'; known: {_names(known)}")
        return False

    def item_field(self, key: str, name: str) -> None:
        self.need(key, name, self.item_names, "item field")

    def request_field(self, key: str, name: str) -> None:
        self.need(key, name, self.request_names, "request field")

    def regex(self, key: str, pattern: str, *, permanent: bool = False) -> None:
        self.rep.regex(key, pattern, permanent=permanent, who=self.pack.vocabulary.counterparty)

    def item_type(self, key: str, name: str, allowed: Collection[str], why: str) -> None:
        definition = self.pack.item_fields.get(name)
        if definition is not None and definition.type not in allowed:
            self.add(key, f"'{name}' is a {definition.type} field, but {why}")

    def if_missing(self, base: str, chk: MinCheck | MaxCheck | MaxAgeCheck) -> None:
        """price_not_listed (keep it, show "price not listed") only makes sense for a money field."""
        if chk.if_missing != "price_not_listed" or chk.item not in self.item_names:  # unknown items are reported
            return
        definition = self.pack.item_fields.get(chk.item)
        if definition is None or definition.type != "money":
            what = f"a {definition.type} field" if definition is not None else "a text field"
            self.add(f"{base}.if_missing", f"price_not_listed only applies to a money field, but '{chk.item}' is {what}")

    # -- sections

    def criteria_and_events(self) -> None:
        mapped = self.sources.events.columns.criteria
        for index, name in enumerate(self.rules.criteria.required):
            key = f"criteria.required[{index}]"
            self.request_field(key, name)
            if name in self.request_names and name not in mapped:
                self.add(key, f"'{name}' is not mapped in {SOURCES_FILE} (events.columns.criteria)")
        roles = [n for n in EventColumns.model_fields if n != "criteria"]
        self.need("events.dedupe_key", self.rules.events.dedupe_key, roles, "events column")

    def routing(self) -> None:
        """routing.no_owner names who takes a request with no owner: admin, or a role the pack's vocabulary adds."""
        role = self.rules.routing.no_owner
        allowed = [*NO_OWNER_ROLES, *self.pack.vocabulary.extra_roles]
        if role in allowed:
            return
        tail = f"use {_names(allowed)}, or add the role to vocabulary in {PACK_FILE}"
        if role in Vocabulary.model_fields:
            self.add("routing.no_owner", f"'{role}' is not a role that can take the work of a request with no owner; {tail}")
        else:
            self.add("routing.no_owner", f"unknown role '{role}'; {tail}")

    def ids(self) -> None:
        """A reason names its rule by id ([rule: <id>]), so every id names one rule: never an engine name, and
        never both a check and a flag."""
        reserved = f"is a name the engine gives its own reasons and markers ({_names(ENGINE_IDS)}); use another id"
        flag_ids = {flag.id for flag in self.rules.flags}
        for chk in self.rules.checks:
            if chk.id in ENGINE_IDS:
                self.add(f"checks.{chk.id}", f"'{chk.id}' {reserved}")
            elif chk.id in flag_ids:
                self.add(f"checks.{chk.id}", f"'{chk.id}' is also a flag id; a check and a flag need different ids")
        for flag in self.rules.flags:
            if flag.id in ENGINE_IDS:
                self.add(f"flags.{flag.id}", f"'{flag.id}' {reserved}")
        # A label stands for an engine id where a person reads it, so it may not be another name the rules use.
        taken = {*(chk.id for chk in self.rules.checks), *flag_ids, *self.rules.replies.intents}
        for name, label in self.pack.labels.items():
            if label in taken:
                self.rep.at(PACK_FILE)(
                    f"labels.{name}", f"'{label}' is also the name of a check, a flag or a reply intent in the rules; use another word"
                )

    def tolerance(self, base: str, chk: MinCheck | MaxCheck) -> None:
        """A percentage is a share of a number; a date field's tolerance is a number of days."""
        definition = self.pack.item_fields.get(chk.item)
        if is_percent(chk.tolerance) and definition is not None and definition.type == "date":
            self.add(
                f"{base}.tolerance",
                f"'{chk.tolerance}' is a percentage, but '{chk.item}' is a date field; give a number of days",
            )

    def checks(self) -> None:
        numeric = ("int", "number", "money", "date")
        for chk in self.rules.checks:
            base = f"checks.{chk.id}"
            if isinstance(chk, EqualsCheck):
                for name in chk.item:
                    self.item_field(f"{base}.item", name)
                for name in chk.request:
                    self.request_field(f"{base}.request", name)
            elif isinstance(chk, AllTokensInCheck):
                for name in chk.item:
                    self.item_field(f"{base}.item", name)
                self.request_field(f"{base}.request", chk.request)
            elif isinstance(chk, RangeCheck):
                self.item_field(f"{base}.item", chk.item)
                self.item_type(f"{base}.item", chk.item, numeric, "a range check needs a number or date")
                for side in ("min", "max"):
                    limit = getattr(chk, side)
                    if limit is not None:
                        self.request_field(f"{base}.{side}", limit)
            elif isinstance(chk, (MinCheck, MaxCheck)):
                self.item_field(f"{base}.item", chk.item)
                self.item_type(f"{base}.item", chk.item, numeric, f"a {chk.type} check needs a number or date")
                self.request_field(f"{base}.limit", chk.limit)
                self.if_missing(base, chk)
                self.tolerance(base, chk)
            elif isinstance(chk, PatternCheck):
                for name in chk.fields:
                    self.item_field(f"{base}.fields", name)
                for index, pattern in enumerate(chk.patterns):
                    self.regex(f"{base}.patterns[{index}]", pattern)
            elif isinstance(chk, MaxAgeCheck):
                self.item_field(f"{base}.item", chk.item)
                self.item_type(f"{base}.item", chk.item, ("date",), "a max_age check needs a date")
                self.if_missing(base, chk)
            elif isinstance(chk, InSetCheck):
                self.item_field(f"{base}.item", chk.item)
                self.in_set_values(base, chk)

    def in_set_values(self, base: str, chk: InSetCheck) -> None:
        """Every allowed and excluded value must be a value of the item field (an enum's values, or a value of its
        type), and no value may be both."""
        definition = self.pack.item_fields.get(chk.item)
        converted: dict[str, list[Any]] = {"allowed": [], "excluded": []}
        for side, values in converted.items():
            for index, value in enumerate(getattr(chk, side)):
                try:
                    values.append(_coerce_allowed(value, definition))
                except ValueError as exc:
                    self.add(f"{base}.{side}[{index}]", str(exc))
                    continue
                if side == "excluded" and values[-1] in converted["allowed"]:
                    self.add(f"{base}.excluded[{index}]", f"'{value}' is both allowed and excluded")
        self.set_values[chk.id] = converted

    def flags(self) -> None:
        for flag in self.rules.flags:
            base = f"flags.{flag.id}"
            for name in flag.fields:
                self.item_field(f"{base}.fields", name)
            for index, pattern in enumerate(flag.patterns):
                self.regex(f"{base}.patterns[{index}]", pattern)

    def shortlist(self) -> None:
        for index, item in enumerate(self.rules.shortlist.default_order):
            if isinstance(item, OrderKey):
                self.item_field(f"shortlist.default_order[{index}].field", item.field)
        seen: set[str] = set()
        for need in self.rules.shortlist.stated_needs:
            base = f"shortlist.stated_needs.{need.id}"
            if need.id in seen:
                self.add(base, f"duplicate id '{need.id}'")
            seen.add(need.id)
            self.regex(f"{base}.request_pattern", need.request_pattern)
            self.regex(f"{base}.item_pattern", need.item_pattern)
            if f"{need.ask}_ask" not in self.rules.templates:
                self.add(f"{base}.ask", f"no template '{need.ask}_ask' to ask it with (add it under templates)")

    def merge_and_contacts(self) -> None:
        merge = self.rules.merge
        self.need("merge.key", merge.key, list(self.pack.item_fields), "item field")
        for index, name in enumerate(merge.must_agree):
            self.need(f"merge.must_agree[{index}]", name, list(self.pack.item_fields), "item field")
        scopes = {chk.id: chk.scope for chk in self.rules.checks}
        for index, name in enumerate(merge.unit_level):
            key = f"merge.unit_level[{index}]"
            if self.need(key, name, list(scopes), "check id") and scopes[name] != "unit":
                self.add(key, f"check '{name}' must have scope: unit")
        for name, scope in scopes.items():  # the other way round: scope: unit alone would be a second, silent list
            if scope == "unit" and name not in merge.unit_level:
                self.add("merge.unit_level", f"check '{name}' has scope: unit, so list it here (or give it scope: item)")
        for index, name in enumerate(self.rules.contacts.identity):
            self.need(f"contacts.identity[{index}]", name, list(self.pack.item_fields), "item field")
        dnc_keys = [merge.key, "note", "logged_at"]
        dnc = self.sources.dnc.columns
        if merge.key not in dnc:
            self.add("dnc.columns", f"must map the merge key '{merge.key}'", SOURCES_FILE)
        for name in dnc:
            if name not in dnc_keys:
                self.add(f"dnc.columns.{name}", f"unknown key; use {_names(dnc_keys)}", SOURCES_FILE)

    def replies(self) -> None:
        replies = self.rules.replies
        self.need("replies.order_by", replies.order_by, list(ReplyColumns.model_fields), "replies column")
        for name, rule in replies.intents.items():
            base = f"replies.intents.{name}"
            if not name.isidentifier():
                self.add(base, "must be a plain name (letters, digits and underscores)")
            for index, pattern in enumerate(rule.patterns):
                self.regex(f"{base}.patterns[{index}]", pattern, permanent=rule.action in DNC_ACTIONS)
        stop =replies.intents.get("stop")
        if stop is None:
            self.add("replies.intents.stop", "is required")
            return
        if stop.action != "dnc_and_handoff":
            self.add("replies.intents.stop.action", "must be dnc_and_handoff (a stop is permanent)")
        if stop.combine != "union":
            self.add("replies.intents.stop.combine", "must be union (a bot can never remove a stop)")
        if not stop.patterns:
            self.add(
                "replies.intents.stop.patterns",
                "needs at least one pattern (code must catch a stop without the bot)",
            )

    def drafts(self) -> None:
        groups = list(self.rules.patterns)
        for kind in Drafts.model_fields:
            rule = getattr(self.rules.drafts, kind)
            for name in rule.must_name:
                self.item_field(f"drafts.{kind}.must_name", name)
            for name in rule.must_ask:
                self.need(f"drafts.{kind}.must_ask", f"{ASK_GROUP_PREFIX}{name}", groups, "pattern group")
            for name in rule.forbidden:
                self.need(f"drafts.{kind}.forbidden", name, groups, "pattern group")
        price = f"{ASK_GROUP_PREFIX}{PRICE_ASK}"
        if price not in groups:  # an enquiry to a listing with no price asks for it (validators.enquiry_facts)
            self.add("patterns", f"needs the pattern group '{price}' (it finds the price question an enquiry to an "
                     "unpriced listing must ask)")  # fmt: skip
        for need in self.rules.shortlist.stated_needs:
            group = f"{ASK_GROUP_PREFIX}{need.ask}"
            if group not in groups:
                self.add(f"shortlist.stated_needs.{need.id}.ask", f"no pattern group '{group}' to check the question "
                         "with (add it under patterns)")  # fmt: skip

    def patterns(self) -> None:
        for group, patterns in self.rules.patterns.items():
            for index, pattern in enumerate(patterns):
                self.regex(f"patterns.{group}[{index}]", pattern)

    def templates(self) -> None:
        """Every template exists, is known to the engine and uses only placeholders the engine supplies."""
        rules = self.rules
        asks = [f"{need.ask}_ask" for need in rules.shortlist.stated_needs]
        for name in REQUIRED_TEMPLATES:
            if name not in rules.templates:
                self.add(f"templates.{name}", "is required")
        for name, text in rules.templates.items():
            key = f"templates.{name}"
            if name in REQUIRED_TEMPLATES:
                spec, extra = TEMPLATE_VARS[name], (asks if name == "seller_enquiry" else [])
            elif name in asks:
                spec, extra = TEMPLATE_VARS["price_ask"], []
            else:
                self.add(key, f"unknown template; known: {_names([*REQUIRED_TEMPLATES, *asks])}")
                continue
            self.placeholders(key, text, spec, extra)
        for slot in ("owner_signer", "admin_signer"):
            self.placeholders(f"routing.{slot}", getattr(rules.routing, slot), TEMPLATE_VARS[f"routing.{slot}"], [])

    def placeholders(self, key: str, text: str, spec: TemplateVars, extra: Sequence[str]) -> None:
        try:
            used = _placeholders(text)
        except ValueError as exc:
            self.add(key, f"invalid template: {exc}")
            return
        engine = list(dict.fromkeys([*spec.names, *extra]))
        allowed = [*engine]
        if spec.item:
            allowed += self.pack.item_fields
        if spec.request:
            allowed += self.pack.request_fields
        for name in dict.fromkeys(used):
            if name not in allowed:
                fields = "item" if spec.item else "request" if spec.request else ""
                tail = f", and the {fields} fields" if fields else ""
                self.add(key, f"unknown placeholder '{{{name}}}'; this template can use: {_names(engine)}{tail}")


def _check_pipeline(app: AppConfig, bots: Mapping[str, Bot], add: _Reporter) -> None:
    """Every bot named in the pipeline exists, is enabled and has the matching responsibility."""
    wiring: list[tuple[str, str, str]] = [
        (name, getattr(app.pipeline, name), name) for name in ("rank", "write", "triage", "map")
    ]
    wiring += [(f"review[{i}]", bot_name, "review") for i, bot_name in enumerate(app.pipeline.review)]
    for slot, bot_name, responsibility in wiring:
        key = f"pipeline.{slot}"
        bot = bots.get(bot_name)
        if bot is None:
            add(key, f"unknown bot '{bot_name}'")
        elif not bot.meta.enabled:
            add(key, f"bot '{bot_name}' is disabled (enabled: false in {bot.file})")
        elif bot.meta.responsibility != responsibility:
            add(
                key,
                f"bot '{bot_name}' has responsibility '{bot.meta.responsibility}', not '{responsibility}'",
            )


# ---------------------------------------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------------------------------------


def _attempt(errors: list[ConfigError], load: Callable[[], T]) -> T | None:
    """Run one loading step; a ConfigError is collected so that every broken file is reported in one pass."""
    try:
        return load()
    except ConfigError as exc:
        errors.append(exc)
        return None


def load_config(root: Path) -> Loaded:
    """Load and validate the whole pack under ``root``. Raises ConfigError when anything is wrong.

    Files are validated one by one (every broken file is reported), then cross-checked against each other.
    """
    root = Path(root)
    errors: list[ConfigError] = []
    app = _attempt(errors, lambda: _load_model(root, APP_FILE, AppConfig))
    pack = _attempt(errors, lambda: _load_model(root, PACK_FILE, Pack))
    sources = _attempt(errors, lambda: _load_model(root, SOURCES_FILE, Sources))
    rules = skill_text = rules_text = None
    bots: dict[str, Bot] | None = None
    if app is not None:  # the skill and bots folders are named in drivecars.yaml
        skill_rel = f"{app.paths.skill}/SKILL.md"
        loaded_rules = _attempt(errors, lambda: _load_rules(root, skill_rel))
        if loaded_rules is not None:
            rules, rules_text, skill_text = loaded_rules
        bots = _attempt(errors, lambda: _load_bots(root, app))
    if errors:
        raise _combine(errors)
    assert app and pack and sources and rules and rules_text is not None and skill_text is not None and bots is not None

    errs: list[ConfigError] = []
    warnings: list[str] = []
    _check_model_prices(bots, app.prices_usd_per_mtok, errs)
    _check_server_fallback(bots, warnings)
    skill_texts = _collect_skill_texts(root, app, bots, skill_text, errs)
    _check_pack(pack, _Reporter(errs, warnings, PACK_FILE))
    _check_sources(sources, pack, _Reporter(errs, warnings, SOURCES_FILE))
    rules = _RulesCheck(rules, pack, sources, _Reporter(errs, warnings, f"{app.paths.skill}/SKILL.md")).run()
    _check_pipeline(app, bots, _Reporter(errs, warnings, APP_FILE))
    if not errs:
        _check_cost_caps(app, bots, warnings)
    if errs:
        raise _combine(errs)

    loaded = Loaded(
        app=app,
        pack=pack,
        sources=sources,
        bots=bots,
        rules=rules,
        skill_texts=skill_texts,
        rules_hash=hashlib.sha256(rules_text.encode("utf-8")).hexdigest(),
        warnings=warnings,
        root=root,
    )
    # Every draft template rendered with sample facts must pass its own draft checks (roles.template_problems):
    # a template that states where it must ask, or that breaks a rule, is a config error, never a run-time surprise.
    from drivecars.roles import template_problems  # roles imports this module, so it is read here, at load

    report = _Reporter(errs, warnings, f"{app.paths.skill}/SKILL.md")
    for key, problem in template_problems(loaded):
        report(key, problem)
    if errs:
        raise _combine(errs)
    return loaded


def _load_rules(root: Path, skill_rel: str) -> tuple[Rules, str, str]:
    """Read SKILL.md and validate its rules block. Returns the rules, the block text and the whole file."""
    skill_text = _read_text(root, skill_rel)
    rules_text, offset = _extract_rules_block(skill_text, skill_rel)
    rules = _validate(Rules, _parse_mapping(rules_text, skill_rel, offset), skill_rel)
    return rules, rules_text, skill_text


SCHEMA_MODELS: dict[str, type[BaseModel]] = {
    "drivecars.schema.json": AppConfig,
    "pack.schema.json": Pack,
    "sources.schema.json": Sources,
}


def schema_text(model: type[BaseModel]) -> str:
    """The JSON Schema of a config model, as the text written to config/schemas/."""
    return json.dumps(model.model_json_schema(), indent=2, ensure_ascii=False) + "\n"


def write_schemas(root: Path) -> list[Path]:
    """Write the JSON Schemas the YAML files point at; returns the files written."""
    folder = Path(root) / SCHEMA_DIR
    folder.mkdir(parents=True, exist_ok=True)
    written = []
    for name, model in SCHEMA_MODELS.items():
        path = folder / name
        path.write_text(schema_text(model), encoding="utf-8", newline="\n")
        written.append(path)
    return written
