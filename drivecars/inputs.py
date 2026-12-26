"""Input readers: the CRM events, seller replies, listing changes and do-not-contact files.

They share the adapters and the failure model of ``sources.py``: a row that cannot be used is quarantined with a
reason (and the file stays readable); a file that cannot be read as a whole raises ``InputUnreadable``. A file with
a header and no rows is simply "nothing today" here (``empty_file`` is a listing-source setting); a file with no
header at all is unreadable.

Text from these files is data. Notes, customer names and messages are kept exactly as read; whatever is echoed
into a reason is clipped. Times are timezone-aware, and the readers return events and replies in time order. A time
with no zone is read in ``ReadSettings.timezone``; one that carries an offset keeps it.

Listing ids in replies and change rows are typed by people, so they are kept as typed here and matched to the known
listings by ``resolve_listing_id`` (case and punctuation ignored); the run decides what a match, none or several mean.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

from drivecars.config import ChangesInput, DncInput, EventsInput, RepliesInput, Sources
from drivecars.models import (
    CHANGE_NEW_LISTING,
    CHANGE_SOLD,
    Change,
    DncEntry,
    Event,
    ParseError,
    ReadSettings,
    Reply,
    RowError,
    RowErrors,
)
from drivecars.parse import (
    clean_id,
    clip,
    normalise_rego,
    parse_datetime,
    parse_value,
    read_change_listing,
)
from drivecars.sources import RawRow, UnreadMoney, Wanted, read_table, resolve_columns

# The engine roles of the events file that hold one value each; the first five must be mapped.
_EVENT_ROLES = ("event_id", "time", "pipeline", "request_id", "from_stage", "to_stage", "customer", "owner", "notes")


def _text(value: Any) -> str:
    return "" if value is None else value if isinstance(value, str) else str(value)


def _verbatim(value: Any) -> str | None:
    """Free text exactly as read, or None when it is blank."""
    text = _text(value)
    return text if text.strip() else None


def _sorted_errors(errors: RowErrors) -> RowErrors:
    return errors.ordered(lambda e: e.line)


# ---------------------------------------------------------------------------------------------------------
# CRM events
# ---------------------------------------------------------------------------------------------------------


def read_events(path: Path, cfg: EventsInput, settings: ReadSettings) -> tuple[list[Event], list[RowError]]:
    """Read the CRM events file: ``(events in time order, quarantined rows)``.

    The criteria are typed by the pack's request fields; a blank one is left out (a blank limit means no limit).
    A row with no event id, no request id or no readable time is quarantined, and so is a row whose criteria
    value cannot be read as its type: a limit is never dropped silently. Equal times keep file order.
    """
    table = read_table(path, cfg)
    columns = {role: getattr(cfg.columns, role) for role in _EVENT_ROLES if getattr(cfg.columns, role) is not None}
    criteria_columns = dict(cfg.columns.criteria)
    wanted = [Wanted(column, None, role) for role, column in columns.items()]
    wanted += [Wanted(column, None, f"criteria {name}") for name, column in criteria_columns.items()]
    index = resolve_columns(path, table, wanted)
    errors = RowErrors(table.errors)
    events: list[Event] = []
    for row in table.rows:
        event = _event_from(row, columns, criteria_columns, index, settings, errors)
        if event is not None:
            events.append(event)
    events.sort(key=lambda e: e.time)
    return events, _sorted_errors(errors)


def _event_from(
    row: RawRow,
    columns: dict[str, str],
    criteria_columns: dict[str, str],
    index: dict[tuple[str, str | None], int],
    settings: ReadSettings,
    errors: RowErrors,
) -> Event | None:
    def cell(role: str) -> Any:
        return row.values[index[(columns[role], None)]] if role in columns else None

    def reject(reason: str) -> None:
        errors.append(RowError(row.ref, reason))

    event_id = _text(cell("event_id")).strip()
    if not event_id:
        reject(f"event_id (column {columns['event_id']!r}) is blank")
        return None
    request_id = _text(cell("request_id")).strip()
    if not request_id:
        reject(f"request_id (column {columns['request_id']!r}) is blank")
        return None
    raw_time = cell("time")
    time = parse_datetime(raw_time, settings.timezone)
    if time is None:
        shown = "is blank" if not _text(raw_time).strip() else f"{clip(raw_time)} is not a date and time"
        reject(f"time (column {columns['time']!r}) {shown}")
        return None
    criteria: dict[str, Any] = {}
    for name, column in criteria_columns.items():
        raw = row.values[index[(column, None)]]
        if not _text(raw).strip():
            continue
        definition = settings.pack.request_fields.get(name)
        kind = definition.type if definition is not None else "text"
        value = parse_value(
            kind,
            raw,
            tz=settings.timezone,
            enum_values=definition.values if definition is not None else None,
            currency=settings.pack.currency,  # a budget is money in the pack's currency, as a listed price is
        )
        if value is None:
            reject(f"{name} {clip(raw)} cannot be read as {kind}, so the row is not used")
            return None
        criteria[name] = value
    return Event(
        event_id=event_id,
        time=time,
        pipeline=_text(cell("pipeline")).strip(),
        request_id=request_id,
        from_stage=_text(cell("from_stage")).strip() or None,
        to_stage=_text(cell("to_stage")).strip(),
        customer=_verbatim(cell("customer")),
        owner=_text(cell("owner")).strip() or None,
        notes=_verbatim(cell("notes")),
        criteria=criteria,
        row_ref=row.ref,
        lenient=row.lenient,
        last_line=row.last_line,
    )


# ---------------------------------------------------------------------------------------------------------
# Seller replies
# ---------------------------------------------------------------------------------------------------------


def read_replies(path: Path, cfg: RepliesInput, settings: ReadSettings) -> tuple[list[Reply], list[RowError]]:
    """Read the seller replies file: ``(replies in received order, quarantined rows)``.

    Only a row with the wrong number of cells is quarantined. A reply is never dropped for its content: a blank
    or unknown listing id, an empty message or a time that cannot be read is kept (a person has to see a STOP),
    and a reply with no readable time sorts last. The message is kept exactly as written. A time with no zone is
    read in ``settings.timezone``.
    """
    table = read_table(path, cfg)
    names = {"listing_id": cfg.columns.listing_id, "received_at": cfg.columns.received_at, "message": cfg.columns.message}
    index = resolve_columns(path, table, [Wanted(column, None, role) for role, column in names.items()])
    replies = []
    for row in table.rows:
        received_raw = _text(row.values[index[(names["received_at"], None)]]).strip()
        replies.append(
            Reply(
                listing_id=_text(row.values[index[(names["listing_id"], None)]]).strip(),
                received_at=parse_datetime(received_raw, settings.timezone),
                message=_text(row.values[index[(names["message"], None)]]),
                received_raw=received_raw,
                row_ref=row.ref,
                lenient=row.lenient,
                last_line=row.last_line,
            )
        )
    replies.sort(key=lambda r: (r.received_at is None, r.received_at.timestamp() if r.received_at else 0.0))
    return replies, _sorted_errors(table.errors)


# ---------------------------------------------------------------------------------------------------------
# Listing ids people type
# ---------------------------------------------------------------------------------------------------------


def listing_id_key(listing_id: str) -> str:
    """A listing id as typed ids are compared: upper-cased, with every character that is not a letter or digit dropped
    (A-102, a-102, A102 and " a 102 " are the same)."""
    return "".join(char for char in listing_id.upper() if char.isalnum())


def listing_id_index(ids: Iterable[str]) -> dict[str, list[str]]:
    """The known listing ids by ``listing_id_key``, each id once, in the order given: what ``resolve_listing_id`` reads."""
    index: dict[str, list[str]] = {}
    for listing_id in ids:
        same = index.setdefault(listing_id_key(listing_id), [])
        if listing_id not in same:
            same.append(listing_id)
    return index


def resolve_listing_id(typed: str, index: Mapping[str, Sequence[str]]) -> tuple[str, ...]:
    """The known listings a typed listing id (a reply's, a change row's) names: every id in ``index``
    (``listing_id_index``) with the typed id's ``listing_id_key``, in the index's order.

    Exactly one is a match: the caller goes on with that listing's own id. None, or two or more, is no match, and a
    caller never picks one of several. A typed id with no letter or digit names only an id written exactly like it.
    """
    text = typed.strip()
    key = listing_id_key(text)
    if not key:
        return tuple(listing_id for listing_id in index.get("", ()) if listing_id == text)
    return tuple(index.get(key, ()))


# ---------------------------------------------------------------------------------------------------------
# Listing changes
# ---------------------------------------------------------------------------------------------------------


def _words(values: Sequence[str]) -> set[str]:
    return {v.strip().casefold() for v in values}


class ChangesRead(NamedTuple):
    """What ``read_changes_counted`` gives: the changes, the quarantined rows, and the money cells of new listings that
    gave no price (one ``UnreadMoney`` per file, field and kind, in the order they were first met)."""

    changes: list[Change]
    errors: list[RowError]
    unread_money: list[UnreadMoney]


def read_changes(path: Path, sources: Sources, settings: ReadSettings) -> tuple[list[Change], list[RowError]]:
    """Read the listing changes file: ``(changes in file order, quarantined rows)``.

    A change is "sold" (by listing id) or a "new listing" that arrives whole in the id column and is parsed with
    ``changes.new_listing_patterns`` into an ``Item``. The source column holds a source's code; the change words
    come from ``changes.kinds``; both ignore case. A row with an unknown source or change, no id or a new listing
    with no id inside it is quarantined.
    """
    found = read_changes_counted(path, sources, settings)
    return found.changes, found.errors


def read_changes_counted(path: Path, sources: Sources, settings: ReadSettings) -> ChangesRead:
    """``read_changes``, and the prices of new listings it could not read (``UnreadMoney``, the way
    ``sources.read_listing_source`` counts a source file's): preflight turns them into one WARN line each, the same for
    sources check, doctor and run. A new listing's price is read from the text of its id cell, so the "column" is the
    price field's name."""
    cfg: ChangesInput = sources.changes
    table = read_table(path, cfg)
    names = {"source": cfg.columns.source, "id": cfg.columns.id, "change": cfg.columns.change}
    index = resolve_columns(path, table, [Wanted(column, None, role) for role, column in names.items()])
    by_code = {src.code.strip().casefold(): src for src in sources.listing_sources.values()}
    kind_words = {CHANGE_SOLD: _words(sources.changes.kinds.sold), CHANGE_NEW_LISTING: _words(sources.changes.kinds.new_listing)}
    errors = RowErrors(table.errors)
    changes: list[Change] = []
    unread: dict[tuple[str, str, str], list[Any]] = {}  # (file, field, kind) -> [count, first line, first text]
    for row in table.rows:
        raw_source, raw_id, raw_change = (_text(row.values[index[(names[r], None)]]) for r in ("source", "id", "change"))
        source = by_code.get(raw_source.strip().casefold())
        kind = next((k for k, words in kind_words.items() if raw_change.strip().casefold() in words), None)
        reason: str | None = None
        if not raw_source.strip():
            reason = "source is blank"
        elif source is None:
            codes = ", ".join(sorted(s.code for s in sources.listing_sources.values()))
            reason = f"source {clip(raw_source)} is not one of {codes}"
        elif not raw_id.strip():
            reason = "id is blank"
        elif not raw_change.strip():
            reason = "change is blank"
        elif kind is None:
            known = ", ".join(sorted(w for words in kind_words.values() for w in words))
            reason = f"change {clip(raw_change)} is not one of: {known}"
        if reason is not None or source is None or kind is None:
            errors.append(RowError(row.ref, reason or "row cannot be used"))
            continue
        unread_here: tuple[tuple[str, str, str], ...] = ()
        try:
            if kind == CHANGE_NEW_LISTING:
                listing = read_change_listing(
                    source, raw_id, sources.catalog, cfg.new_listing_patterns, settings, row_ref=row.ref
                )
                item, unread_here = listing.item, listing.unread
                item_id = item.id
            else:
                item, item_id = None, clean_id(raw_id)
        except ParseError as exc:
            errors.append(RowError(row.ref, str(exc)))
            continue
        file, _, line = row.ref.rpartition(":")
        for field, why, text in unread_here:
            unread.setdefault((file, field, why), [0, line, text])[0] += 1
        changes.append(
            Change(
                kind=kind,
                source=source.code,
                item_id=item_id,
                id_field=raw_id.strip(),
                change=raw_change.strip(),
                item=item,
                row_ref=row.ref,
                lenient=row.lenient,
                last_line=row.last_line,
            )
        )
    money = [
        UnreadMoney(file, field, kind, count, int(line) if line.isdigit() else 0, text, settings.pack.currency)
        for (file, field, kind), (count, line, text) in unread.items()
    ]
    return ChangesRead(changes, _sorted_errors(errors), money)


# ---------------------------------------------------------------------------------------------------------
# Do-not-contact
# ---------------------------------------------------------------------------------------------------------


def read_dnc(path: Path, cfg: DncInput, settings: ReadSettings) -> tuple[list[DncEntry], list[RowError]]:
    """Read the do-not-contact file: ``(entries in file order, quarantined rows)``.

    The key is the merge key field (a rego), normalised the way listing regos are, so that a stray space, a hyphen
    or an invisible character cannot hide a match. A row with no key is quarantined; a time that cannot be read is
    left out and the entry is kept, because a stop must never be dropped for a bad date.
    """
    table = read_table(path, cfg)
    key_name = settings.merge_key
    names = {key_name: cfg.columns.get(key_name), "note": cfg.columns.get("note"), "logged_at": cfg.columns.get("logged_at")}
    mapped = {role: column for role, column in names.items() if column is not None}
    index = resolve_columns(path, table, [Wanted(column, None, role) for role, column in mapped.items()])

    def cell(row: RawRow, role: str) -> Any:
        return row.values[index[(mapped[role], None)]] if role in mapped else None

    errors = RowErrors(table.errors)
    entries: list[DncEntry] = []
    for row in table.rows:
        key = normalise_rego(cell(row, key_name))
        if key is None:
            errors.append(RowError(row.ref, f"{key_name} (column {mapped.get(key_name)!r}) is blank"))
            continue
        logged: datetime | None = parse_datetime(cell(row, "logged_at"), settings.timezone)
        entries.append(
            DncEntry(
                key=key,
                note=_verbatim(cell(row, "note")),
                logged_at=logged,
                row_ref=row.ref,
                lenient=row.lenient,
                last_line=row.last_line,
            )
        )
    return entries, _sorted_errors(errors)
