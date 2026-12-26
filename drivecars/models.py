"""Plain data types shared by the parsers, the source adapters and the input readers.

Everything here is typed by the pack (``config/pack.yaml``), never by a business: an ``Item`` holds
whatever fields the pack names, a ``Request`` holds whatever criteria it names. Nothing in this module
reads the clock; ages are computed later, from the run date.

Text that came from a file is data. ``Item.text`` keeps it exactly as read, and every message that echoes
it (a quarantine reason, an ``InputUnreadable``) clips it first (``parse.clip``).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Literal, NoReturn

from drivecars.config import ITEM_STATUSES, ChangeKinds, Loaded, Pack


def _status(name: str) -> str:
    """A status name that config.py's ITEM_STATUSES table knows."""
    if name not in ITEM_STATUSES:
        raise RuntimeError(f"item status {name!r} is not in config.ITEM_STATUSES {ITEM_STATUSES}")
    return name


ACTIVE = _status("active")
SOLD = _status("sold")

# Where an item came from: a daily source file, or a "new listing" row in the changes file.
ORIGIN_FILE = "file"
ORIGIN_CHANGE = "change"

# The kinds of change a changes file can carry: the keys of the ChangeKinds model in config.py.
CHANGE_KINDS: tuple[str, ...] = tuple(ChangeKinds.model_fields)
CHANGE_SOLD, CHANGE_NEW_LISTING = CHANGE_KINDS

# Why a file cannot be read at all (as opposed to a row that is quarantined).
UNREADABLE_KINDS = ("missing", "unreadable", "undecodable", "empty", "bad_header", "unsupported")

# Why a row was quarantined: "blank" (every cell empty, such as Excel's trailing delimiter-only rows; the parse rate
# leaves these out) or "invalid" (anything else: wrong width, no id, a repeated id, a value that cannot be used).
ROW_ERROR_KINDS = ("blank", "invalid")

# The zone a stamp with no zone is read in, until the config names one: Brisbane, UTC+10 with no daylight saving.
# It is only the default of ``ReadSettings.timezone``; the parsers take the zone as an argument and hold no constant.
DEFAULT_TIMEZONE = timezone(timedelta(hours=10))


class ParseError(ValueError):
    """A value or a row that cannot be turned into a field. The message is safe to print (text is clipped)."""


class InputUnreadable(Exception):
    """An input file that cannot be read as a whole.

    ``kind`` is one of UNREADABLE_KINDS: missing (no such file), unreadable (not a file, too big, an I/O
    error), undecodable (not UTF-8 text), empty (no header, or no rows when empty_file is fail), bad_header
    (a column the config needs is not in the file) or unsupported (a format nobody has built, or workbooks that cannot be merged).
    Preflight turns this into an alert; this module only reports the condition.
    """

    def __init__(self, path: Path | str, kind: str, reason: str) -> None:
        if kind not in UNREADABLE_KINDS:
            raise ValueError(f"unknown kind {kind!r}")
        self.path = Path(path)
        self.kind = kind
        self.reason = reason
        super().__init__(f"{self.path.name}: {reason}")


@dataclass(frozen=True)
class RowError:
    """A row that was quarantined: where it was ("<file>:<line>") and why. The file stays readable.

    ``kind`` is "blank" for an empty or delimiter-only row and "invalid" for every other fault.
    """

    ref: str
    reason: str
    kind: Literal["blank", "invalid"] = "invalid"

    def __post_init__(self) -> None:
        if self.kind not in ROW_ERROR_KINDS:
            raise ValueError(f"unknown row error kind {self.kind!r}; use one of {ROW_ERROR_KINDS}")

    def __str__(self) -> str:
        return f"{self.ref}: {self.reason}"

    @property
    def line(self) -> int:
        tail = self.ref.rsplit(":", 1)[-1]
        return int(tail) if tail.isdigit() else 0


MAX_ROW_ERRORS_KEPT = 1_000  # per source and per kind (blank, invalid): the first this many are kept in full


class RowErrors(list[RowError]):
    """The quarantined rows of one source: the first ``MAX_ROW_ERRORS_KEPT`` of each kind in full, the rest only counted.

    A file of a million bad rows must not hold a million entries. It is still a list (``== []`` and iteration work as
    before), but ``len()`` is the number kept; ``invalid`` and ``blank`` are the true totals, and every count that
    decides an outcome (the parse rate, an exit code) or is shown ("12 quarantined", "and 11 more") uses them.
    Add with ``append`` or ``extend`` only; ``ordered`` and ``mapped`` give a new one with the same counts.
    """

    def __init__(self, errors: Iterable[RowError] = ()) -> None:
        super().__init__()
        self._kept = {"invalid": 0, "blank": 0}
        self._more = {"invalid": 0, "blank": 0}
        self.extend(errors)

    @property
    def invalid(self) -> int:
        return self._kept["invalid"] + self._more["invalid"]

    @property
    def blank(self) -> int:
        return self._kept["blank"] + self._more["blank"]

    def append(self, error: RowError) -> None:
        if self._kept[error.kind] < MAX_ROW_ERRORS_KEPT:
            self._kept[error.kind] += 1
            super().append(error)
        else:
            self._more[error.kind] += 1

    def extend(self, errors: Iterable[RowError]) -> None:
        for error in errors:
            self.append(error)
        if isinstance(errors, RowErrors):  # what it only counted, this one only counts too
            for kind, number in errors._more.items():
                self._more[kind] += number

    def _like(self, kept: Iterable[RowError]) -> RowErrors:
        return _rebuilt_row_errors(kept, self._more)

    # A plain list operation would drop the counts without a sound: copy and pickle rebuild through append (which
    # would count the kept ones twice), and +, * and insert make or change a list outside append. So copies go
    # through _like, += through extend, and the rest is refused. list(errors) still gives a plain list: don't.
    def __reduce__(self) -> tuple[Any, ...]:
        return (_rebuilt_row_errors, (list(self), dict(self._more)))

    def copy(self) -> RowErrors:
        return self._like(self)

    def __iadd__(self, errors: Iterable[RowError]) -> RowErrors:  # type: ignore[override,misc]  # list's += takes any iterable and returns Self; this keeps the counts
        self.extend(errors)
        return self

    def __add__(self, other: object) -> NoReturn:
        raise TypeError(_COUNTS_WOULD_DROP)

    def __radd__(self, other: object) -> NoReturn:
        raise TypeError(_COUNTS_WOULD_DROP)

    def __mul__(self, times: object) -> NoReturn:
        raise TypeError(_COUNTS_WOULD_DROP)

    def __rmul__(self, times: object) -> NoReturn:
        raise TypeError(_COUNTS_WOULD_DROP)

    def __imul__(self, times: object) -> NoReturn:
        raise TypeError(_COUNTS_WOULD_DROP)

    def insert(self, index: object, error: object) -> NoReturn:
        raise TypeError(_COUNTS_WOULD_DROP)

    def ordered(self, key: Callable[[RowError], Any]) -> RowErrors:
        """These, in ``key`` order, with the same counts."""
        return self._like(sorted(self, key=key))

    def mapped(self, change: Callable[[RowError], RowError]) -> RowErrors:
        """``change`` applied to each kept one (a new ref, say), with the same counts."""
        return self._like(change(error) for error in self)


_COUNTS_WOULD_DROP = "RowErrors keeps its true totals only through append and extend (+, * and insert would drop them)"


def _rebuilt_row_errors(kept: Iterable[RowError], more: Mapping[str, int]) -> RowErrors:
    """A ``RowErrors`` holding ``kept`` plus the rows another one only counted (``more``): copies and pickles."""
    out = RowErrors(kept)
    out._more = dict(more)
    return out


def row_error_counts(errors: Sequence[RowError]) -> tuple[int, int]:
    """``(invalid, blank)``: the true totals of ``errors`` (a ``RowErrors`` knows them; any other list is counted)."""
    if isinstance(errors, RowErrors):
        return errors.invalid, errors.blank
    invalid = sum(1 for error in errors if error.kind != "blank")
    return invalid, len(errors) - invalid


@dataclass(frozen=True)
class VehicleText:
    """What a free-text vehicle description holds. ``make_inferred`` is true when the make came from the model;
    ``variant_clipped`` is true when words of the variant were left out to keep it short."""

    year: int | None
    make: str | None
    model: str | None
    variant: str | None
    make_inferred: bool = False
    variant_clipped: bool = False


@dataclass(frozen=True, eq=False)
class ReadSettings:
    """What the readers need from the rest of the pack, gathered once.

    ``aliases`` maps an item field to other header names its column may arrive under; ``merge_key`` is the item
    field whose value is the unit key (the rego); ``identity`` lists the item fields that name a contact;
    ``timezone`` is the zone a stamp with no zone is read in (``from_loaded`` takes the pack's ``timezone``).
    """

    pack: Pack
    aliases: Mapping[str, tuple[str, ...]]
    merge_key: str
    identity: tuple[str, ...]
    timezone: tzinfo = DEFAULT_TIMEZONE

    @classmethod
    def from_loaded(cls, loaded: Loaded) -> ReadSettings:
        return cls(
            pack=loaded.pack,
            aliases={name: tuple(values) for name, values in loaded.sources.aliases.items()},
            merge_key=loaded.rules.merge.key,
            identity=tuple(loaded.rules.contacts.identity),
            timezone=loaded.pack.tzinfo,
        )


def _json_value(value: Any) -> Any:
    return value.isoformat() if isinstance(value, (date, datetime)) else value


@dataclass(frozen=True)
class Item:
    """One listing (an item of the pack), from a source file or from a new-listing change.

    ``fields`` holds the pack's item fields that were read (a blank or unreadable value is left out, so a
    missing price is a missing key, never 0). ``text`` holds the free text exactly as read. ``source`` is the
    source's code. ``unit_key`` is the merge key (the rego) and is always kept. ``contact_key`` is who we would
    contact: the first ``contacts.identity`` field the row gives, else "<source code>:<id>".
    ``flags`` are set later by the rules engine. ``parse_notes`` say what the parsers could not read or had to infer.
    """

    id: str
    source: str
    unit_key: str | None = None
    fields: dict[str, Any] = field(default_factory=dict)
    text: dict[str, str] = field(default_factory=dict)
    status: str = ACTIVE
    flags: frozenset[str] = frozenset()
    origin: str = ORIGIN_FILE
    row_ref: str = ""
    contact_key: str = ""
    parse_notes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.contact_key:
            object.__setattr__(self, "contact_key", f"{self.source}:{self.id}")

    def to_dict(self) -> dict[str, Any]:
        """A JSON-safe form (dates as ISO text), for the persisted overlay."""
        return {
            "id": self.id,
            "source": self.source,
            "unit_key": self.unit_key,
            "fields": {name: _json_value(value) for name, value in self.fields.items()},
            "text": dict(self.text),
            "status": self.status,
            "flags": sorted(self.flags),
            "origin": self.origin,
            "row_ref": self.row_ref,
            "contact_key": self.contact_key,
            "parse_notes": list(self.parse_notes),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], pack: Pack) -> Item:
        """The inverse of ``to_dict``; the pack says which fields are dates."""
        fields: dict[str, Any] = {}
        for name, value in data.get("fields", {}).items():
            definition = pack.item_fields.get(name)
            if definition is not None and definition.type == "date" and isinstance(value, str):
                value = date.fromisoformat(value)
            fields[name] = value
        return cls(
            id=data["id"],
            source=data["source"],
            unit_key=data.get("unit_key"),
            fields=fields,
            text=dict(data.get("text", {})),
            status=data.get("status", ACTIVE),
            flags=frozenset(data.get("flags", ())),
            origin=data.get("origin", ORIGIN_FILE),
            row_ref=data.get("row_ref", ""),
            contact_key=data.get("contact_key", ""),
            parse_notes=tuple(data.get("parse_notes", ())),
        )


@dataclass(frozen=True)
class Request:
    """One request (a deal): who asked, who owns it and what it needs. ``criteria`` is typed by the pack."""

    id: str
    pipeline: str | None = None
    stage: str | None = None
    status: str = "open"
    owner: str | None = None
    customer: str | None = None
    criteria: dict[str, Any] = field(default_factory=dict)
    notes: str | None = None

    @classmethod
    def from_event(cls, event: Event, status: str = "open") -> Request:
        return cls(
            id=event.request_id,
            pipeline=event.pipeline,
            stage=event.to_stage,
            status=status,
            owner=event.owner,
            customer=event.customer,
            criteria=dict(event.criteria),
            notes=event.notes,
        )


def _digest(*parts: str) -> str:
    """A short, stable key for a dedupe: the first 32 hex digits of a SHA-256."""
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:32]


@dataclass(frozen=True)
class Event:
    """One CRM event. ``time`` is timezone-aware. Blank optional values are None."""

    event_id: str
    time: datetime
    pipeline: str
    request_id: str
    from_stage: str | None
    to_stage: str
    customer: str | None
    owner: str | None
    notes: str | None
    criteria: dict[str, Any] = field(default_factory=dict)
    row_ref: str = ""
    # How the row was read (``RawRow.lenient``, ``RawRow.last_line``): not part of the event, so never in a hash or an equality.
    lenient: bool = field(default=False, compare=False)
    last_line: int = field(default=0, compare=False)

    @property
    def payload_hash(self) -> str:
        """Hash of everything except the id and where it was read, to tell a repeat from a conflicting event."""
        return _digest(
            self.time.astimezone(UTC).isoformat(),
            self.pipeline,
            self.request_id,
            self.from_stage or "",
            self.to_stage,
            self.customer or "",
            self.owner or "",
            self.notes or "",
            json.dumps(self.criteria, sort_keys=True, default=str),
        )


@dataclass(frozen=True)
class Reply:
    """A seller reply. ``received_at`` is None when the time could not be read (``received_raw`` keeps it)."""

    listing_id: str
    received_at: datetime | None
    message: str
    received_raw: str = ""
    row_ref: str = ""
    # How the row was read (``RawRow.lenient``: a quote that a strict reader refuses, so its cells may be shifted;
    # ``RawRow.last_line``: it runs over lines). Not part of what the reply is: it never changes the key or an equality.
    lenient: bool = field(default=False, compare=False)
    last_line: int = field(default=0, compare=False)

    @property
    def key(self) -> str:
        """Dedupe key: hash(listing id | received_at | message)."""
        when = (
            self.received_at.astimezone(UTC).isoformat()
            if self.received_at is not None
            else self.received_raw
        )
        return _digest(self.listing_id, when, self.message)


@dataclass(frozen=True)
class Change:
    """One row of the changes file. ``kind`` is one of CHANGE_KINDS; ``item`` is set for a new listing.

    ``source`` is the source's code, ``id_field`` the id column as written (a whole listing for a new one).
    """

    kind: str
    source: str
    item_id: str
    id_field: str
    change: str
    item: Item | None = None
    row_ref: str = ""
    lenient: bool = field(default=False, compare=False)  # as ``Reply.lenient`` and ``Reply.last_line``: how the row was read
    last_line: int = field(default=0, compare=False)

    @property
    def key(self) -> str:
        """Dedupe key: hash(source | id field | change)."""
        return _digest(self.source, self.id_field, self.change.casefold())


@dataclass(frozen=True)
class DncEntry:
    """One do-not-contact row, keyed by the merge key (a rego)."""

    key: str
    note: str | None
    logged_at: datetime | None
    row_ref: str = ""
    lenient: bool = field(default=False, compare=False)  # as ``Reply.lenient`` and ``Reply.last_line``: how the row was read
    last_line: int = field(default=0, compare=False)
