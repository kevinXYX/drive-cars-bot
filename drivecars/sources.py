"""Source adapters: read a listing file through the column mappings in ``config/sources.yaml``.

The shape is two layers. An *adapter* turns one file into a ``RawTable`` (columns, rows of cells, and the rows it
had to quarantine); there is one adapter function per file format, chosen by ``format`` in ``ADAPTERS``, so a new
format only adds a function. ``read_source`` then maps a table onto the pack's item fields and returns
``(items, row_errors)``.

``csv`` (the delimiter is sniffed among comma, semicolon, tab and pipe unless one is set) and ``tsv`` (a tab) live
here. ``json``, ``jsonl``, ``xlsx`` and ``sqlite`` are in ``drivecars/adapters``, and a wildcard in
``file:`` ("listings_*.csv") reads every matching file in sorted order and merges the rows (``read_table``); a pattern
that matches nothing is a missing file, never an empty success.

Failure model. A row that cannot be used (the wrong number of cells, no id or a blank field in the id template, a
repeated id, a blank row, a quote that never closes) is quarantined with a reason and the file still counts as
readable. A blank row (every cell empty, such as Excel's trailing delimiter-only rows) has ``kind`` "blank" and every
other fault "invalid", so that the parse rate can leave the blank ones out. A file that cannot be read
as a whole raises ``InputUnreadable``: missing, not a file, too big, not UTF-8 text, no header, no rows when
``empty_file: fail``, a header that lacks a column the config needs, or a format not built yet. Preflight and the
exit codes are another step's; this module only reports the condition.

Every cell is data. Free text is kept exactly as read in ``Item.text``, and anything echoed into a reason is clipped.
"""

from __future__ import annotations

import csv
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePath
from typing import Any, NamedTuple

from drivecars.config import (
    COMPOSITE_PARSERS,
    ChangesInput,
    DncInput,
    EventsInput,
    FieldMap,
    ListingSource,
    RepliesInput,
)
from drivecars.models import ACTIVE, ORIGIN_FILE, SOLD, InputUnreadable, Item, ParseError, ReadSettings, RowError, RowErrors
from drivecars.parse import build_item, clean_id, clip, fixed_fields, read_mapped, template_parts


@dataclass(frozen=True)
class ProbeSpec:
    """The file keys of a file nobody has configured yet (``sources add`` reads it this way): what every
    ``_FileInput`` of sources.yaml has, so the adapters need no special case."""

    file: str
    format: str
    delimiter: str | None = None
    table: str | None = None
    sheet: str | None = None
    query: str | None = None
    records_path: str | None = None


FileSpec = ListingSource | EventsInput | ChangesInput | RepliesInput | DncInput | ProbeSpec

MAX_FILE_BYTES = 20 * 1024 * 1024  # a person-edited file bigger than this is refused, not read
CANDIDATE_DELIMITERS = (",", ";", "\t", "|")
SERIAL_1904_OFFSET = 1462  # days between a 1904-system Excel serial and the 1900-system serial of the same date
_SNIFF_CHARS = 65536
QUOTE_REASON = "has a quote that is never closed or badly placed"  # why a row with a stray quote is quarantined
_SNIFF_LINES = 40
_WILDCARD = re.compile(r"[*?\[]")
_LINES = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+")


class RawRow(NamedTuple):
    """One data row as the adapter found it: where it was ("<file>:<line>") and its cells, in header order.

    Two marks for the files that keep every row (replies, do-not-contact, CRM events, changes: see ``_delimited``).
    ``lenient`` is true for a row that a strict reader would have refused for its quotes: it is kept as read, and the
    run says so. ``last_line`` is the line a row ends on when it runs over lines (0 when it is on one line): the run
    names the whole range, because the lines after the first may hold rows of their own."""

    ref: str
    values: tuple[Any, ...]
    lenient: bool = False
    last_line: int = 0


@dataclass
class RawTable:
    """What an adapter returns: the header, the usable rows and the rows it quarantined.

    ``errors`` is a ``RowErrors``: the first 1,000 quarantined rows of each kind in full, the rest only counted (its
    ``invalid`` and ``blank`` are the true totals), so a file of a million bad rows is not held in memory.

    ``date1904`` is true for a workbook that counts its date serials from 1904 (an old Mac Excel setting). Cells stay
    plain numbers whatever they mean; ``read_source`` shifts a number to the 1900 system only where the mapping reads
    it as a date.
    """

    columns: tuple[str, ...]
    rows: list[RawRow] = field(default_factory=list)
    errors: RowErrors = field(default_factory=RowErrors)
    date1904: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.errors, RowErrors):  # an adapter that built a plain list: only the first 1,000 are kept
            self.errors = RowErrors(self.errors)


Adapter = Callable[[Path, FileSpec], RawTable]


# ---------------------------------------------------------------------------------------------------------
# Reading the file
# ---------------------------------------------------------------------------------------------------------


def check_file(path: Path) -> None:
    """The checks every adapter starts with: the file exists, is a file and is not too big. Raises InputUnreadable.

    ``read_bytes`` does this and then reads. An adapter that opens the file itself (SQLite) calls it alone, so the
    missing, not-a-file, too-big and I/O faults are reported the same way for every format.
    """
    try:
        if not path.exists():
            raise InputUnreadable(path, "missing", "file not found")
        if not path.is_file():
            raise InputUnreadable(path, "unreadable", "is not a file")
        if path.stat().st_size > MAX_FILE_BYTES:
            raise InputUnreadable(path, "unreadable", f"is larger than the {MAX_FILE_BYTES:,} byte limit")
    except FileNotFoundError:
        raise InputUnreadable(path, "missing", "file not found") from None
    except OSError as exc:
        raise InputUnreadable(path, "unreadable", f"cannot be read ({exc.strerror or type(exc).__name__})") from None


def read_bytes(path: Path) -> bytes:
    """The file's bytes, after the checks every adapter needs: it exists, is a file and is not too big.

    The first step of every adapter, text or binary (the xlsx adapter starts here too), so the
    missing, not-a-file, too-big and I/O faults are reported the same way for every format. It only reads:
    deciding what the bytes are is the adapter's job.
    """
    check_file(path)
    try:
        return path.read_bytes()
    except FileNotFoundError:
        raise InputUnreadable(path, "missing", "file not found") from None
    except OSError as exc:
        raise InputUnreadable(path, "unreadable", f"cannot be read ({exc.strerror or type(exc).__name__})") from None


def read_text(path: Path) -> str:
    """The file as text: UTF-8 with or without a BOM. Anything else is an InputUnreadable."""
    data = read_bytes(path)
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise InputUnreadable(path, "undecodable", "is not valid UTF-8 text") from None
    if "\x00" in text:
        raise InputUnreadable(path, "undecodable", "contains NUL bytes, so it is not a text file")
    return text


def _split_lines(text: str) -> list[str]:
    """Physical lines with their line endings (a line ends at LF, CR LF or a lone CR, as the csv module sees it)."""
    return _LINES.findall(text)


def sniff_delimiter(text: str) -> str:
    """The delimiter among comma, semicolon, tab and pipe that gives the header 2+ columns and the most rows of that width.

    Ties (and a one-column or empty file) go to the first candidate in the list, the comma.
    """
    sample = _split_lines(text[:_SNIFF_CHARS])[:_SNIFF_LINES]
    best, best_score = CANDIDATE_DELIMITERS[0], (False, -1, 0)
    for delimiter in CANDIDATE_DELIMITERS:
        try:
            rows = [row for row in csv.reader(sample, delimiter=delimiter) if row]
        except csv.Error:
            continue
        if not rows:
            continue
        width = len(rows[0])
        score = (width >= 2, sum(len(row) == width for row in rows[1:]), width)
        if score > best_score:
            best, best_score = delimiter, score
    return best


def _strict_refuses(lines: Sequence[str], first: int, last: int, delimiter: str) -> bool:
    """True when a strict reader raises on lines ``first`` to ``last`` (1-based) read as one record: a quote that is
    never closed, or one followed by anything but the delimiter. A text with no quote in it never does."""
    span = lines[first - 1 : last]
    if not any('"' in line for line in span):
        return False
    try:
        for _ in csv.reader(span, delimiter=delimiter, strict=True):
            pass
    except csv.Error:
        return True
    return False


def _delimited(path: Path, text: str, delimiter: str, *, lenient: bool = False) -> RawTable:
    """Parse delimited text into a RawTable, quarantining the rows that cannot be used.

    Strict, so that a quote that is followed by anything but the delimiter ("Hybrid,"50,000 km") or that is never closed
    is an error, not a cell with the next characters glued on. A lenient reader keeps such a row with its cells shifted
    (an odometer cell of '000 km"' once read as 0 km), and a quote that opens the last cell of the last line without
    closing it reads as a complete row. Only the rows it raises on are read again, line by line.

    ``lenient`` is for the four files whose rows must never be dropped for their content, because a dropped row fails
    open (a STOP that is not applied, a do-not-contact entry that is missed, a Lost event or a sold change that never
    happens): the replies, the do-not-contact log, the CRM events and the listing changes. They are read as they always
    were, a row that a strict reader would have refused is marked (``RawRow.lenient``), and so is a row that runs over
    lines (``RawRow.last_line``), so that the run can name them.
    """
    from drivecars.adapters import records  # that package imports this module, so it is read here

    lines = _split_lines(text)
    reader = csv.reader(iter(lines), delimiter=delimiter, strict=not lenient)
    name = path.name
    columns: tuple[str, ...] | None = None
    rows: list[RawRow] = []
    errors = RowErrors()

    def take(cells: list[str], line: int, lenient_read: bool = False, last: int = 0) -> None:
        """Add one parsed record as a row, or quarantine it."""
        ref = f"{name}:{line}"
        if not any(cell.strip() for cell in cells):
            errors.append(RowError(ref, "row is blank (every cell is empty)", "blank"))
        elif columns is None or len(cells) != len(columns):
            errors.append(RowError(ref, f"has {len(cells)} fields, the header has {len(columns or ())}"))
        else:
            records.check_cells(path, len(rows) + 1, len(columns))
            rows.append(RawRow(ref, tuple(cells), lenient_read, last))

    def one_line_at_a_time(first: int, last: int) -> None:
        """A record that raised ``csv.Error`` (a stray quote), or that spans lines and cannot be used, is read again line
        by line, so that one stray quote costs its own lines and not the rest of the file. Each line is read strictly
        too: the one that cannot be read is quarantined, the others are rows."""
        for number in range(first, last + 1):
            try:
                cells = next(csv.reader([lines[number - 1]], delimiter=delimiter, strict=True), [])
            except csv.Error:
                errors.append(RowError(f"{name}:{number}", QUOTE_REASON))
                continue
            if cells:
                take(cells, number)

    while True:
        start = reader.line_num + 1
        try:
            record = next(reader)
        except StopIteration:
            break
        except csv.Error:
            end = reader.line_num
            if end < start:
                break  # no progress: stop rather than loop
            if columns is None:
                raise InputUnreadable(path, "bad_header", "the header row cannot be read") from None
            one_line_at_a_time(start, end)
            continue
        end = reader.line_num
        if not any(cell.strip() for cell in record) and columns is None:
            continue  # blank lines before the header
        if not record:
            continue  # an empty line is not a row
        if columns is None:
            records.check_width(path, len(record))  # before any row: a short row is never padded out to this width
            columns = tuple(cell.strip() for cell in record)
        elif len(record) != len(columns) and end > start:
            one_line_at_a_time(start, end)
        else:
            take(record, start, lenient and _strict_refuses(lines, start, end, delimiter), end if lenient and end > start else 0)
    if columns is None:
        raise InputUnreadable(path, "empty", "has no header row")
    return RawTable(columns, rows, errors)


def _keeps_every_row(spec: FileSpec) -> bool:
    """True for the replies file, the do-not-contact log, the CRM events and the listing changes: a row of any of them is
    never dropped for its content. A listing source and a probe of an unknown file are read strictly."""
    return isinstance(spec, (RepliesInput, DncInput, EventsInput, ChangesInput))


def _read_csv(path: Path, spec: FileSpec) -> RawTable:
    text = read_text(path)
    return _delimited(path, text, spec.delimiter or sniff_delimiter(text), lenient=_keeps_every_row(spec))


def _read_tsv(path: Path, spec: FileSpec) -> RawTable:
    return _delimited(path, read_text(path), "\t", lenient=_keeps_every_row(spec))


# One function per file format, chosen by `format` in sources.yaml. A new format adds a function here.
ADAPTERS: dict[str, Adapter] = {"csv": _read_csv, "tsv": _read_tsv}


def has_wildcard(name: str) -> bool:
    """True when a source's ``file:`` is a pattern ("listings_*.csv") that may match several files."""
    return _WILDCARD.search(name) is not None


def _read_one(path: Path, spec: FileSpec) -> RawTable:
    """Read one file through the adapter for ``spec.format``."""
    adapter = ADAPTERS.get(spec.format)
    if adapter is None:
        from drivecars.adapters import ADAPTERS as more  # that package imports this module, so it is read here

        adapter = more.get(spec.format)
    if adapter is None:
        raise InputUnreadable(path, "unsupported", f"format {spec.format!r} is not supported")
    return adapter(path, spec)


def relabel(table: RawTable, old: str, new: str) -> RawTable:
    """``table`` with each ref "<old>:<n>" renamed "<new>:<n>": the adapters name a file by its own name, and a file in a
    folder of the inbox is shown by its path under the inbox, so that "s1/x.csv:2" and "s2/x.csv:2" stay apart."""
    if old == new:
        return table

    def renamed(ref: str) -> str:
        return new + ref[len(old) :] if ref.startswith(old + ":") else ref

    rows = [row._replace(ref=renamed(row.ref)) for row in table.rows]
    errors = table.errors.mapped(lambda error: replace(error, ref=renamed(error.ref)))
    return RawTable(table.columns, rows, errors, date1904=table.date1904)


def read_table(path: Path, spec: FileSpec) -> RawTable:
    """Read the file, or every file a wildcard in ``spec.file`` matches (sorted, rows merged), through the adapter for
    ``spec.format``. ``path`` is the inbox folder joined with ``spec.file``. A row's ref names the file by its path under
    the inbox (forward slashes): ``x.csv:2`` at the inbox root, ``sub/x.csv:2`` in a folder."""
    if has_wildcard(spec.file):
        from drivecars.adapters.wildcard import read_matches

        return read_matches(path, spec.file, lambda one: _read_one(one, spec))
    shown = "/".join(path.parts[-len(PurePath(spec.file).parts) :])  # the path under the inbox, as ``file:`` has it
    return relabel(_read_one(path, spec), path.name, shown)


# ---------------------------------------------------------------------------------------------------------
# Matching the header to the config
# ---------------------------------------------------------------------------------------------------------


def header_key(name: str) -> str:
    """A header name compared ignoring case, padding and the difference between space, underscore and hyphen."""
    return re.sub(r"[\s_\-]+", "_", name.strip().casefold()).strip("_")


_header_key = header_key


class Wanted(NamedTuple):
    """A column the config needs: its name, the item field whose aliases may stand in for it, and what it is for."""

    column: str
    field: str | None
    why: str


def resolve_columns(
    path: Path,
    table: RawTable,
    wanted: Sequence[Wanted],
    aliases: Mapping[str, Sequence[str]] | None = None,
) -> dict[tuple[str, str | None], int]:
    """Find every wanted column in the header, by name or by one of the field's aliases.

    Returns (column, field) -> index. A column that is missing or appears twice makes the file unreadable
    (bad_header), and the reason names every such column.
    """
    positions: dict[str, list[int]] = {}
    for index, name in enumerate(table.columns):
        positions.setdefault(_header_key(name), []).append(index)
    found: dict[tuple[str, str | None], int] = {}
    problems: list[str] = []
    for column, field_name, why in wanted:
        if (column, field_name) in found:
            continue
        hits = positions.get(_header_key(column), [])
        if not hits and field_name is not None:
            for alias in (aliases or {}).get(field_name, ()):
                hits = positions.get(_header_key(alias), [])
                if hits:
                    break
        if not hits:
            problems.append(f"{column!r} ({why})")
        elif len(hits) > 1:
            problems.append(f"{column!r} appears more than once ({why})")
        else:
            found[(column, field_name)] = hits[0]
    if problems:
        problems = list(dict.fromkeys(problems))
        seen = ", ".join(clip(c, 40) for c in table.columns[:12]) + (", ..." if len(table.columns) > 12 else "")
        reason = f"missing or unclear column(s): {', '.join(problems)}; the file has {seen or 'no columns'}"
        raise InputUnreadable(path, "bad_header", reason)
    return found


# ---------------------------------------------------------------------------------------------------------
# Listings
# ---------------------------------------------------------------------------------------------------------


def _cell_text(value: Any) -> str:
    """A cell as text, exactly as read (None is empty)."""
    return "" if value is None else value if isinstance(value, str) else str(value)


def _columns_of(mapping: FieldMap) -> list[str]:
    if mapping.column is not None:
        return [mapping.column]
    return list(mapping.columns or [])


@dataclass
class _Read:
    """One mapped field of a source and the header positions of its columns."""

    name: str
    mapping: FieldMap
    indexes: list[int]

    def raw(self, values: Sequence[Any]) -> Any:
        """The cell itself, or the non-blank cells of several columns joined by a space."""
        if len(self.indexes) == 1:
            return values[self.indexes[0]]
        return " ".join(text for i in self.indexes if (text := _cell_text(values[i]).strip()))


def _reads_a_date(read: _Read, settings: ReadSettings) -> bool:
    """True when the mapping sends this field's cells to the date parser (its parse is date, or the field is a date)."""
    if read.mapping.parse is not None:
        return read.mapping.parse == "date"
    definition = settings.pack.item_fields.get(read.name)
    return definition is not None and definition.type == "date"


def _alias_field(name: str) -> str | None:
    """The field whose aliases may stand in for a column: none for a composite, which reads free text."""
    return None if name in COMPOSITE_PARSERS else name


def _listing_columns(cfg: ListingSource) -> list[Wanted]:
    """Every column a listing source needs from its file."""
    wanted: list[Wanted] = []
    if cfg.id.column is not None:
        wanted.append(Wanted(cfg.id.column, None, "listing id"))
    wanted += [Wanted(name, None, "id template") for _, name in template_parts(cfg.id.template or "") if name]
    for name, mapping in cfg.fields.items():
        if mapping.value is None:
            wanted += [Wanted(column, _alias_field(name), name) for column in _columns_of(mapping)]
    wanted += [Wanted(column, None, f"text {name}") for name, column in cfg.text.items()]
    if cfg.status is not None:
        wanted.append(Wanted(cfg.status.column, None, "status"))
    return wanted


def unused_columns(path: Path, cfg: ListingSource, aliases: Mapping[str, Sequence[str]]) -> list[str]:
    """The file's columns that this source's mapping does not read (its id, fields, text and status columns, by name or
    alias), in the file's order: what a person could still map. Raises ``InputUnreadable`` as ``read_listing_source`` does."""
    table = read_table(path, cfg)
    used = set(resolve_columns(path, table, _listing_columns(cfg), aliases).values())
    return [name for index, name in enumerate(table.columns) if index not in used]


def _row_id(
    cfg: ListingSource, values: Sequence[Any], id_index: int | None, template_indexes: Mapping[str, int]
) -> tuple[str, str]:
    """(the raw id of a row, why the row has none): the id column, or the template filled from its columns.

    A blank id column, or a template with any blank field (a missing plate), has no id and the caller quarantines
    the row. Nothing is made up from the rest of the row: an id built from a row's other values changes when its
    price drops, and the same car would then be treated as a new listing and contacted twice.
    """
    if id_index is not None:
        raw = _cell_text(values[id_index]).strip()
        return raw, "" if raw else f"row has no id (column {cfg.id.column!r} is blank)"
    filled = {name: _cell_text(values[i]).strip() for name, i in template_indexes.items()}
    blank = [name for name, text in filled.items() if not text]
    if blank:
        verb = "is" if len(blank) == 1 else "are"
        return "", f"{' and '.join(blank)} {verb} blank, so the listing can't be tracked across runs"
    template = template_parts(cfg.id.template or "")
    return "".join(literal + (filled[name] if name else "") for literal, name in template), ""


@dataclass(frozen=True)
class UnreadMoney:
    """The money cells of one file and column that held a digit but gave no price, of one kind: ``parse.FOREIGN``
    (another currency than the pack's ``currency``) or ``parse.UNREADABLE`` (digits that are no amount). ``count``
    of them; ``line`` and ``value`` are the first one's (its row's line, and the cell as read). ``file`` is the path
    under the inbox, as a row's ref names it. A cell with no digit (POA) is a price not listed and is not counted."""

    file: str
    column: str
    kind: str
    count: int
    line: int
    value: Any
    currency: str


class SourceRead(NamedTuple):
    """What ``read_listing_source`` gives: the items, the quarantined rows, and the money cells it could not read
    (one ``UnreadMoney`` per file, column and kind, in the order they were first met)."""

    items: list[Item]
    errors: list[RowError]
    unread_money: list[UnreadMoney]


def read_source(
    path: Path,
    cfg: ListingSource,
    catalog: Mapping[str, Sequence[str]],
    settings: ReadSettings,
) -> tuple[list[Item], list[RowError]]:
    """Read one listing source file. Returns the items (in file order) and the rows that were quarantined.

    ``cfg`` is the source's entry in sources.yaml and ``catalog`` its make -> models list; ``settings`` brings the
    pack, the header aliases, the merge key and the contact identity fields (``ReadSettings.from_loaded``).
    Raises ``InputUnreadable`` when the file cannot be read as a whole (see the module docstring).
    """
    found = read_listing_source(path, cfg, catalog, settings)
    return found.items, found.errors


def read_listing_source(
    path: Path,
    cfg: ListingSource,
    catalog: Mapping[str, Sequence[str]],
    settings: ReadSettings,
) -> SourceRead:
    """``read_source``, and the money cells it could not read (``UnreadMoney``), which preflight turns into one WARN
    line each, the same for sources check, doctor and run."""
    table = read_table(path, cfg)
    if not table.columns and not table.rows and not table.errors:  # a JSON file with no records has no header either
        if cfg.empty_file == "fail":
            raise InputUnreadable(path, "empty", "has no records (empty_file is fail for this source)")
        return SourceRead([], [], [])
    index = resolve_columns(path, table, _listing_columns(cfg), settings.aliases)
    if not table.rows and not table.errors:
        if cfg.empty_file == "fail":
            raise InputUnreadable(path, "empty", "has a header but no rows (empty_file is fail for this source)")
        return SourceRead([], [], [])

    # Composites go first, so that an explicit field (a make column, say) overrides what the free text gave.
    reads = [
        _Read(name, mapping, [index[(column, _alias_field(name))] for column in _columns_of(mapping)])
        for name, mapping in sorted(cfg.fields.items(), key=lambda pair: pair[0] not in COMPOSITE_PARSERS)
        if mapping.value is None
    ]
    fixed, fixed_notes = fixed_fields(cfg, settings)
    id_index = index[(cfg.id.column, None)] if cfg.id.column is not None else None
    template_indexes = {name: index[(name, None)] for _, name in template_parts(cfg.id.template or "") if name}
    text_indexes = {name: index[(column, None)] for name, column in cfg.text.items()}
    status_index = index[(cfg.status.column, None)] if cfg.status is not None else None
    sold_values = {v.strip().casefold() for v in cfg.status.sold_values} if cfg.status is not None else set()
    # A 1904-system workbook counts its date serials 1,462 days lower; only a number read as a date is shifted.
    shifted = {read.name for read in reads if table.date1904 and _reads_a_date(read, settings)}

    items: list[Item] = []
    errors = RowErrors(table.errors)
    seen: set[str] = set()
    unread: dict[tuple[str, str, str], list[Any]] = {}  # (file, column, kind) -> [count, first line, first value]
    for row in table.rows:
        raw_id, problem = _row_id(cfg, row.values, id_index, template_indexes)
        if problem:
            errors.append(RowError(row.ref, problem))
            continue
        try:
            item_id = clean_id(raw_id)
        except ParseError as exc:
            errors.append(RowError(row.ref, str(exc)))
            continue
        if item_id in seen:
            errors.append(RowError(row.ref, f"duplicate id {clip(item_id)}; the first row with it is kept"))
            continue
        seen.add(item_id)

        fields = dict(fixed)
        notes = list(fixed_notes)
        for read in reads:
            raw = read.raw(row.values)
            if read.name in shifted and isinstance(raw, (int, float)) and not isinstance(raw, bool):
                raw += SERIAL_1904_OFFSET
            found, more, why = read_mapped(
                read.name,
                raw,
                settings,
                catalog,
                parse=read.mapping.parse,
                pattern=read.mapping.pattern,
                type_=read.mapping.type,
            )
            fields.update(found)
            notes.extend(more)
            if why is not None:
                file, _, line = row.ref.rpartition(":")
                counted = unread.setdefault((file, " + ".join(_columns_of(read.mapping)), why), [0, line, raw])
                counted[0] += 1
        sold = status_index is not None and _cell_text(row.values[status_index]).strip().casefold() in sold_values
        items.append(
            build_item(
                item_id=item_id,
                code=cfg.code,
                fields=fields,
                text={name: _cell_text(row.values[i]) for name, i in text_indexes.items()},
                status=SOLD if sold else ACTIVE,
                origin=ORIGIN_FILE,
                row_ref=row.ref,
                notes=notes,
                settings=settings,
            )
        )
    errors.sort(key=lambda e: (e.ref.rpartition(":")[0], e.line))  # by file (a wildcard merges several), then line
    money = [
        UnreadMoney(file, column, kind, count, int(line) if line.isdigit() else 0, value, settings.pack.currency)
        for (file, column, kind), (count, line, value) in unread.items()
    ]
    return SourceRead(items, errors, money)


