"""``sources add`` and ``sources check``: put a new listing file into the config, and read every input as a run would.

``run_add`` takes a file (or a pattern such as "listings_*.csv" in its file name), finds its format, shows its columns
and 3 sample rows, and proposes an entry for ``listing_sources`` in config/sources.yaml. Header names are matched first,
by the field's name, its aliases and the columns the existing sources use for it (no bot is called when that maps
everything); the ``map`` bot sees only the columns that are left, with 3 sample rows of those columns. On a paid backend
(api, claude-code) the mapper needs ``--yes``, as ``eval`` and ``bots test`` do: without it the command prints what the
names placed and the columns left, and sends nothing. With it the call counts toward the day budget: it starts from
today's spend, and what it cost goes on the spend ledger (``drivecars.spend``, command sources-add). The entry is
checked before anything is said to be good: the config with it must load, every other source must be unchanged, and the
file must read back through it. Without ``--write`` nothing changes. With it, config/sources.yaml gets a backup
(``sources.yaml.bak-<UTC time>``) and is replaced in one step.

Every value from the file (a column name, a cell, a sheet or table name) goes through ``show_value`` and is only ever
data. It is printed, matched against names, and written into the YAML as a quoted string; it is never read as an
instruction. The YAML is made by ``yaml.safe_dump`` and inserted as text, so the comments and the long patterns of
the rest of the file stay exactly as they are.

``run_check`` reads every input a run reads from an inbox (the listing sources, and the events, changes, replies and
do-not-contact files) the way a run does (``preflight``'s reader) and prints, for each, the rows read and the rows
quarantined with their reasons. Its exit codes are listed below; they make no promise that a run gives the same, and a
source whose rows a run would not use because a field it needs is not given (``source_gaps``) has codes of its own.

``source_gaps`` names those rows. The count is of rows, not cars: a run skips a car whose only row is one of them, and
notes the row as "not used" when another source's row with the same merge key can still match the car. A field a run
needs is one that a check of the rules block fails a listing without (``rules.needed_fields``, worked out from the rules
as they are); each source line says how many rows lack it (empty in the row, or left out of the mapping).
``sources check``, ``sources add`` and ``doctor --inbox`` print the same lines.

Exit codes follow ``drivecars.cli``: 0 clean, 10 rows were quarantined or some rows would not be used because a field is
not given (``sources check``; ``sources add`` too, for those rows) or a WARN line was printed (``sources add``: the
spend ledger, or a budget cap that stopped the mapper), 2 the input fail-safe (a file that is missing, unreadable or
empty, a pattern that matches no file, or a spend ledger that cannot be read before a paid mapper call), 3 config (a
mapping that does not hold, a format not supported, a mapping under which a run would use no row of the file), 4 the
backend the mapper needs is not available, 64 a mistake on the command line (and a paid mapper call without --yes), 1 a
write that failed. ``sources check`` gives 2 over 3 over 10 over 0.
"""

from __future__ import annotations

import json
import re
import shutil
import string
import tempfile
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import count
from pathlib import Path, PurePath
from typing import Any

import yaml

from drivecars import sources
from drivecars.adapters.json import find_records_path, load_json
from drivecars.adapters.sqlite import table_names
from drivecars.adapters.wildcard import expand
from drivecars.adapters.xlsx import sheet_names
from drivecars.alerts import quoted_arg, safe_path, safe_text
from drivecars.config import (
    COMPOSITE_FIELDS,
    COMPOSITE_PARSERS,
    SOURCES_FILE,
    ConfigError,
    ListingSource,
    Loaded,
    Sources,
    load_config,
)
from drivecars.exitcodes import (
    EXIT_BACKEND_UNAVAILABLE,
    EXIT_CRASH,
    EXIT_INPUT_FAILSAFE,
    EXIT_OK,
    EXIT_USAGE,
    EXIT_WARNINGS,
)
from drivecars.exitcodes import EXIT_CONFIG_INVALID as EXIT_CONFIG
from drivecars.llm import BotGateway
from drivecars.llm.base import BackendUnavailable
from drivecars.models import InputUnreadable, Item, ReadSettings, RowError, row_error_counts
from drivecars.preflight import _check_input, _plan
from drivecars.roles import RoleContext, map_columns, map_fields
from drivecars.rules import Policy, needed_fields, not_given, show_value
from drivecars.safe_write import atomic_write, replace_with_backup
from drivecars.sources import ProbeSpec, RawTable, has_wildcard, header_key, read_source, read_table, unused_columns

SAMPLE_ROWS = 3
SHOWN_COLUMNS = 20
SHOWN_ERRORS = 5
SHOWN_UNUSED = 10  # the file's columns a source's mapping does not use, as a hint where a needed field is not mapped
_NAME = re.compile(r"[a-z][a-z0-9_]{0,39}")
_SIMPLE_COLUMN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_ -]*")  # a column an id template may name
_ID_LIKE = re.compile(r"(?:^|_)id$")
_BLOCK_START = re.compile(r"listing_sources\s*:\s*(?:#.*)?\r?")
_BOM = b"\xef\xbb\xbf"
_EXTENSIONS = {
    ".csv": "csv", ".tsv": "tsv", ".tab": "tsv", ".json": "json", ".jsonl": "jsonl", ".ndjson": "jsonl",
    ".xlsx": "xlsx", ".xlsm": "xlsx", ".sqlite": "sqlite", ".sqlite3": "sqlite", ".db": "sqlite", ".db3": "sqlite",
}  # fmt: skip


@dataclass(frozen=True)
class Io:
    """What the commands need from the command line: one output line, a path as shown, a path typed (read from the
    root), a follow-up command line (``--root`` as typed) and the clock. ``drivecars.cli`` supplies them."""

    say: Callable[[str], None]
    shown: Callable[[Path | str], str]
    from_root: Callable[[str], Path]
    again: Callable[..., str]
    now: Callable[[], datetime]


class _Stop(Exception):
    """Ends the command: the lines to print and the exit code."""

    def __init__(self, code: int, *lines: str) -> None:
        super().__init__(lines[0] if lines else "")
        self.code = code
        self.lines = lines


# ---------------------------------------------------------------------------------------------------------
# The file: where it is, what it is
# ---------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Target:
    typed: str  # as typed, shown in messages
    full: Path  # the file or pattern under the root (what read_table is given)
    name: str  # the file name or pattern: what ``file:`` in sources.yaml will say
    folder: str  # the folder it is in, as typed ("." when none): the inbox a run reads it from
    files: tuple[Path, ...]


def _locate(io: Io, typed: str) -> _Target:
    path = PurePath(typed)
    folder = path.parent.as_posix()
    if not path.name or path.name in (".", ".."):
        raise _Stop(EXIT_USAGE, "sources add: name a file (or a pattern such as listings_*.csv), not a folder")
    if has_wildcard(str(path.parent)):
        raise _Stop(EXIT_USAGE, "sources add: a wildcard may be in the file name only, not in a folder name")
    full = io.from_root(typed)
    shown = safe_path(typed, 160)
    try:
        if has_wildcard(path.name):
            files = expand(full, path.name)
            if not files:
                raise _Stop(EXIT_INPUT_FAILSAFE, f"sources add: no file matches {shown}", "nothing was written")
            return _Target(typed, full, path.name, folder, tuple(files))
        sources.check_file(full)
    except InputUnreadable as exc:
        raise _stop_for(exc, shown) from None
    return _Target(typed, full, path.name, folder, (full,))


def _stop_for(exc: InputUnreadable, what: str) -> _Stop:
    """A file that cannot be read: 3 when the config or the format is what is wrong, else the input fail-safe, 2."""
    code = EXIT_CONFIG if exc.kind in ("unsupported", "bad_header") else EXIT_INPUT_FAILSAFE
    return _Stop(code, f"sources add: {what}: {safe_text(exc.reason, 300)}", "nothing was written")


def _head(path: Path) -> bytes:
    try:
        with path.open("rb") as handle:
            return handle.read(16)
    except OSError as exc:
        raise InputUnreadable(path, "unreadable", f"cannot be read ({exc.strerror or type(exc).__name__})") from None


def detect_format(path: Path) -> str:
    """The format of a file: its first bytes (a zip is a workbook, "SQLite format 3" a database), else its extension,
    else its text (JSON, a line per JSON object, or delimited text)."""
    head = _head(path)
    if head.startswith(b"PK\x03\x04"):
        return "xlsx"
    if head.startswith(b"SQLite format 3\x00"):
        return "sqlite"
    known = _EXTENSIONS.get(path.suffix.lower())
    if known is not None:
        return known
    text = sources.read_text(path)
    start = text.lstrip()[:1]
    if start in ("[", "{"):
        try:
            json.loads(text)
        except ValueError:
            return "jsonl" if start == "{" else "json"
        return "json"
    return "csv"


def _options(path: Path, fmt: str, notes: list[str]) -> dict[str, str]:
    """The format's own keys for sources.yaml, from the file's first match: a delimiter other than a comma, a
    ``records_path`` for a JSON object, a workbook's sheet, a database's table."""
    if fmt == "csv":
        delimiter = sources.sniff_delimiter(sources.read_text(path))
        return {} if delimiter == "," else {"delimiter": delimiter}
    if fmt == "json":
        data = load_json(path)
        if not isinstance(data, dict):
            return {}
        found = find_records_path(data)
        if found is None:
            raise InputUnreadable(path, "bad_header", "holds an object with no array of records in it; set records_path by hand")
        notes.append(f"the records are at {show_value(found, 80)} in the file (records_path)")
        return {"records_path": found}
    if fmt == "xlsx":
        names = sheet_names(path)
        if len(names) > 1:
            notes.append(f"the workbook has {len(names)} sheets; the first, {show_value(names[0], 60)}, is used (sheet)")
            return {"sheet": names[0]}
        return {}
    if fmt == "sqlite":
        tables = table_names(path)
        if not tables:
            raise InputUnreadable(path, "empty", "has no table or view to read")
        if len(tables) > 1:
            notes.append(f"the database has {len(tables)} tables; the first, {show_value(tables[0], 60)}, is used (table)")
        return {"table": tables[0]}
    return {}


def _cells(columns: Sequence[str], values: Sequence[Any]) -> str:
    shown = ", ".join(f"{show_value(c, 24)}={show_value(v, 40)}" for c, v in list(zip(columns, values, strict=False))[:12])
    return shown + (", ..." if len(columns) > 12 else "")


def _describe(io: Io, target: _Target, fmt: str, options: Mapping[str, str], table: RawTable) -> None:
    extra = "".join(f" ({key} {show_value(value, 60)})" for key, value in options.items())
    io.say(f"file: {safe_path(target.typed, 160)}")
    if has_wildcard(target.name):
        names = ", ".join(show_value(f.name, 40) for f in target.files[:3]) + (", ..." if len(target.files) > 3 else "")
        io.say(f"matches: {len(target.files)} file(s): {names}")
    io.say(f"format: {fmt}{extra}")
    columns = table.columns
    listed = ", ".join(show_value(c, 30) for c in columns[:SHOWN_COLUMNS]) + (", ..." if len(columns) > SHOWN_COLUMNS else "")
    io.say(f"columns ({len(columns)}): {listed}")
    for number, row in enumerate(table.rows[:SAMPLE_ROWS], 1):
        io.say(f"  sample {number}: {_cells(columns, row.values)}")
    bad = row_error_counts(table.errors)[0]
    if bad:
        io.say(f"  {bad} row(s) could not be read as rows (they would be quarantined)")


# ---------------------------------------------------------------------------------------------------------
# The mapping: names and aliases first
# ---------------------------------------------------------------------------------------------------------


@dataclass
class _Evidence:
    """What the sources already in sources.yaml say about names: the columns they use for each field and the parsers."""

    id_columns: list[str] = field(default_factory=list)
    columns: dict[str, list[str]] = field(default_factory=dict)  # field -> columns a source uses for it alone
    text: dict[str, list[str]] = field(default_factory=dict)  # text field -> columns
    parsers: dict[str, Counter[str]] = field(default_factory=dict)


def _evidence(src: Sources) -> _Evidence:
    out = _Evidence()
    for cfg in src.listing_sources.values():
        if cfg.id.column is not None:
            out.id_columns.append(cfg.id.column)
        used = Counter(
            column for mapping in cfg.fields.values() for column in ([mapping.column] if mapping.column else (mapping.columns or []))
        )
        for name, mapping in cfg.fields.items():
            if mapping.parse is not None:
                out.parsers.setdefault(name, Counter())[mapping.parse] += 1
            if mapping.column is not None and used[mapping.column] == 1:  # a column shared by two fields names neither
                out.columns.setdefault(name, []).append(mapping.column)
        for name, column in cfg.text.items():
            out.text.setdefault(name, []).append(column)
    return out


@dataclass
class _Matched:
    id: str | None = None  # the id column
    fields: dict[str, dict[str, str]] = field(default_factory=dict)
    how: dict[str, str] = field(default_factory=dict)  # field -> "name or alias" | "mapper"
    text: dict[str, str] = field(default_factory=dict)
    claimed: set[int] = field(default_factory=set)  # indexes of the columns something uses
    notes: list[str] = field(default_factory=list)


def _parser(name: str, allowed: Sequence[str], evidence: _Evidence, policy: Policy) -> str:
    """The parser to propose for a field: the one the existing sources use most for it, else its own type, else the first."""
    for parser, _count in evidence.parsers.get(name, Counter()).most_common():
        if parser in allowed:
            return parser
    definition = policy.item_def(name)
    if definition is not None and definition.type in allowed:
        return definition.type
    return allowed[0]


def _match(loaded: Loaded, columns: Sequence[str]) -> _Matched:
    """Match the file's columns to the pack's fields by name, alias and the existing sources' columns. No bot."""
    policy = Policy.from_loaded(loaded)
    allowed = map_fields(policy)
    src = loaded.sources
    evidence = _evidence(src)
    keys: dict[str, list[int]] = {}
    for position, column in enumerate(columns):
        keys.setdefault(header_key(column), []).append(position)
    out = _Matched()
    repeated: set[str] = set()

    def find(candidates: Sequence[str], *, shared: bool = False) -> int | None:
        for candidate in candidates:
            hits = keys.get(header_key(candidate), [])
            if len(hits) > 1 and header_key(candidate) not in repeated:
                repeated.add(header_key(candidate))
                out.notes.append(f"{show_value(columns[hits[0]], 40)} appears more than once, so it is not mapped")
            if len(hits) == 1 and (shared or hits[0] not in out.claimed):
                return hits[0]
        return None

    index = find([*evidence.id_columns, "id"])
    if index is None:
        like = [i for i, column in enumerate(columns) if _ID_LIKE.search(header_key(column))]
        if len(like) == 1:
            index = like[0]
        elif like:
            out.notes.append("more than one column looks like an id, so none is taken as the id")
    if index is not None:
        out.id = columns[index]
        out.claimed.add(index)
    for name, parsers in allowed.items():
        index = find([name, *src.aliases.get(name, ()), *evidence.columns.get(name, ())])
        if index is not None:
            out.claimed.add(index)
            out.fields[name] = {"column": columns[index], "parse": _parser(name, parsers, evidence, policy)}
            out.how[name] = "name or alias"
    for name in loaded.pack.text_fields:
        index = find([name, *evidence.text.get(name, ())], shared=True)
        if index is not None:  # a text field may share a column with a field (the title is also the vehicle)
            out.claimed.add(index)
            out.text[name] = columns[index]
    return out


def _covered(matched: _Matched) -> set[str]:
    """The fields a mapped composite (vehicle, location) already fills."""
    return {name for composite, names in COMPOSITE_FIELDS.items() if composite in matched.fields for name in names}


@dataclass(frozen=True)
class _Asked:
    """What asking the mapper meant for the rest of the command: ``paid``, it ran on a paid backend (so the follow-up
    command needs --yes too); ``warned``, a WARN line was printed (the exit is then 10, not 0)."""

    paid: bool = False
    warned: bool = False


def _free_part(io: Io, matched: _Matched, names: Sequence[str]) -> None:
    """What the header names and aliases placed, which costs nothing, and the columns left for the mapper."""
    io.say("found by the header names and aliases (no bot needed):")
    if matched.id is not None:
        io.say(f"  id: column {show_value(matched.id, 40)}")
    for field_name, mapping in matched.fields.items():
        io.say(f"  {field_name}: {show_value(mapping['column'], 40)} ({mapping['parse']})")
    for text_name, column in matched.text.items():
        io.say(f"  text {text_name}: {show_value(column, 40)}")
    if matched.id is None and not matched.fields and not matched.text:
        io.say("  nothing")
    more = f" and {len(names) - SHOWN_COLUMNS} more" if len(names) > SHOWN_COLUMNS else ""
    io.say(f"left for the mapper bot: {', '.join(show_value(n, 30) for n in names[:SHOWN_COLUMNS])}{more}")


def _mapper_ways_on(
    io: Io, loaded: Loaded, names: Sequence[str], open_fields: Sequence[str], *, again: Sequence[str], write: bool,
    backend: str | None, own: str | None,
) -> list[str]:
    """The ways on when a paid mapper call is refused for want of --yes, the free one that gives a correct entry first.

    The names are matched against each field's ``aliases:`` list in config/sources.yaml (``_match``), so a column added
    there is placed with no bot. A composite (a whole vehicle or location in one column) takes no alias, and an alias on
    one of its fields would put the whole text in that field (make = "2019 Toyota RAV4 GX"). So while a composite is
    open (map_fields offers one only when the pack has all its fields) and some of its fields are, a line says how to
    write that entry by hand. The fake backend is offered last and never with --write: its canned mapper places only a
    column already named like a field, so it leaves these out."""
    shown = ", ".join(f'"{show_value(n, 30)}"' for n in names[:SHOWN_COLUMNS]) + (
        f" and {len(names) - SHOWN_COLUMNS} more" if len(names) > SHOWN_COLUMNS else "")  # fmt: skip
    aliased = [name for name in open_fields if name in loaded.pack.item_fields]
    if aliased:
        lines = [f"Next (free): in {SOURCES_FILE}, under aliases:, add each of {shown} to the list of the field it holds "
                 f"(a field with no list yet gets one: <field>: [<column>]; "
                 f"the fields still open: {', '.join(aliased)}), then run again: {io.again(*again)}"]  # fmt: skip
        for composite, parser in COMPOSITE_PARSERS.items():
            parts = list(COMPOSITE_FIELDS[composite])
            if composite in open_fields and any(name in aliased for name in parts):
                held = f"{', '.join(parts[:-1])} and {parts[-1]}" if len(parts) > 1 else parts[0]
                lines.append(f"  but a column that holds {held} together takes no alias: write the entry by hand under "
                             f"listing_sources in {SOURCES_FILE}, with {composite}: "
                             f"{{column: <its name>, parse: {parser}}} in its fields:")  # fmt: skip
    else:
        lines = [f"Next (free): map {shown} by hand: write the entry under listing_sources in {SOURCES_FILE}"]
    lines.append(f"  or ask the mapper bot, which costs money and counts toward the day budget: "
                 f"{io.again(*again, *(['--write'] if write else []), *(['--backend', backend] if backend else []), '--yes')}")  # fmt: skip
    if own is None:  # the mapper's own backend beats --backend, so only then can the fake one stand in
        lines.append(f"  or try it free on the fake backend, which leaves those columns out and saves nothing: "
                     f"{io.again(*again, '--backend', 'fake')}")  # fmt: skip
    return lines


def _ask_mapper(
    io: Io,
    loaded: Loaded,
    root: Path,
    backend: str | None,
    table: RawTable,
    matched: _Matched,
    allowed: Mapping[str, Any],
    *,
    yes: bool,
    again: Sequence[str],
    write: bool,
) -> _Asked:
    """Give the ``map`` bot the columns the names could not place, and take what it proposes for the fields still open.
    Called only when both exist.

    A paid backend (api, claude-code) sends the columns and sample rows to a model, so it needs ``yes`` (--yes), as
    ``eval`` and ``bots test`` do: without it, only the free part is printed and _Stop (64) says how to ask; nothing is
    sent. With it, the call starts from what today already cost (the day cap holds), goes on the spend ledger
    (<paths.runs>/spend.jsonl, command sources-add) as soon as it returns, and a ledger that cannot be read stops the
    command before any call (_Stop 2, printed only: like eval and bots test it writes no alert; the next run does).
    ``again`` is the command as typed but for ``write`` (--write), for the follow-up lines (``_mapper_ways_on``).
    Raises _Stop (4) when the backend is not available."""
    from drivecars import cli, spend
    from drivecars.bots import PAID_BACKENDS
    from drivecars.llm.budget import ALERT_BUDGET_EXCEEDED

    columns = table.columns
    left = [i for i in range(len(columns)) if i not in matched.claimed]
    open_fields = [name for name in allowed if name not in matched.fields and name not in _covered(matched)]
    if not left or not open_fields:
        return _Asked()
    names = [columns[i] for i in left]
    samples = [{columns[i]: row.values[i] for i in left} for row in table.rows[:SAMPLE_ROWS]]
    mapper = loaded.bots.get(loaded.app.pipeline.map)
    own = mapper.meta.backend if mapper is not None else None  # a bot's own backend beats --backend
    use = own or backend or loaded.app.backend
    paid = use in PAID_BACKENDS
    if paid and not yes:
        _free_part(io, matched, names)
        raise _Stop(
            EXIT_USAGE,
            f"sources add: refused: the mapper bot on the {safe_text(use, 20)} backend sends {len(names)} column name(s) "
            f"and {len(samples)} sample row(s) to a model, so it needs --yes; nothing was sent",
            *_mapper_ways_on(io, loaded, names, open_fields, again=again, write=write, backend=backend, own=own),
        )
    warned = False
    day_spent = 0.0
    if paid:  # today's spend so far, as a run seeds its day budget: the day cap holds across commands
        spent = cli._spent_report(root, loaded, cli._state_path(root, loaded))
        if spent.unreadable:  # today's spend is not known, so the day cap cannot hold: no call (exit 2)
            raise _Stop(
                EXIT_INPUT_FAILSAFE,
                f"sources add: refused: {spent.unreadable}; nothing was sent",
                "Next: make the file readable again (close what holds it, check its permissions), then run sources add "
                "again" + ("" if own is not None else f"; or try it free on the fake backend, which leaves those columns "
                                                      f"out and saves nothing: {io.again(*again, '--backend', 'fake')}"),
            )  # fmt: skip
        day_spent = spent.total
        if spent.damaged:  # lines of today in the spend ledger that cannot be read
            io.say(f"WARN: {spent.damaged}")
            warned = True
    gateway = BotGateway(loaded.app, root, backend=backend, use_cache=False, day_spent=day_spent,
                         vocabulary=loaded.pack.vocabulary)  # fmt: skip
    try:
        gateway.backend(use)
    except BackendUnavailable as exc:
        listed = ", ".join(show_value(n, 30) for n in names[:10])
        raise _Stop(
            EXIT_BACKEND_UNAVAILABLE,
            f"sources add: the mapper bot needs the {safe_text(use, 20)} backend for the columns the names could not place "
            f"({listed}): {safe_text(exc, 200)}",
            "nothing was written; set what is missing yourself (a key goes in the environment), or map those columns by hand "
            "in config/sources.yaml",
        ) from None
    ledger = spend.Ledger(spend.ledger_path(root, loaded), "sources-add", clock=io.now,
                          shown=spend.shown_path(root, loaded))  # fmt: skip
    try:  # every charged call is on the ledger before it is used; a crash still says what could not be written
        outcome = map_columns(names, samples, RoleContext(loaded, spend.LedgerClient(gateway, ledger), io.now().date()))
    finally:
        unwritten = ledger.warning()
        if unwritten:
            io.say(f"WARN: {unwritten}")
            warned = True
    calls = outcome.calls
    cost = sum(call.cost_usd for call in calls)
    io.say(f"mapper ({safe_text(outcome.bot, 40)}): {len(calls)} call(s), cost ${cost:.4f}; it saw {len(names)} column(s) and {len(samples)} sample row(s)")
    if outcome.terminal:
        raise _Stop(
            EXIT_BACKEND_UNAVAILABLE,
            f"sources add: the mapper could not be used ({safe_text(outcome.terminal, 40)})",
            "nothing was written; map those columns by hand in config/sources.yaml, or try again later",
        )
    if ALERT_BUDGET_EXCEEDED in outcome.alerts:  # the gateway refused the call before it was sent
        io.say(f"WARN: a budget cap stopped the mapper bot (today's spend before it: ${day_spent:.4f}; the caps are "
               "limits.* in config/drivecars.yaml), so it proposes nothing; map those columns by hand, or try again "
               "tomorrow")  # fmt: skip
        return _Asked(paid, True)
    for name, spec in outcome.mapping.items():
        index = next((i for i in left if columns[i] == spec["column"]), None)
        if name in matched.fields or index is None or index in matched.claimed:
            continue  # the names already placed this field, or this column
        matched.claimed.add(index)
        matched.fields[name] = {"column": spec["column"], "parse": spec["parse"]}
        matched.how[name] = "mapper"
    if not outcome.mapping:
        io.say("the mapper proposed nothing for those columns")
    return _Asked(paid, warned)


def _id_spec(loaded: Loaded, matched: _Matched, code: str) -> dict[str, str]:
    if matched.id is not None:
        return {"column": matched.id}
    key = loaded.rules.merge.key
    column = matched.fields.get(key, {}).get("column")
    if column is not None and _SIMPLE_COLUMN.fullmatch(column):
        return {"template": f"{code}-{{{column}}}"}  # like source_d: the plate stays the same when rows move
    raise _Stop(
        EXIT_CONFIG,
        f"sources add: no column can serve as the listing id (none is named id or ends in _id, and there is no {key} column "
        "to build one from)",
        "nothing was written; add the id by hand in config/sources.yaml",
    )


# ---------------------------------------------------------------------------------------------------------
# The entry and the file text
# ---------------------------------------------------------------------------------------------------------


def _next_code(src: Sources) -> str:
    used = {cfg.code for cfg in src.listing_sources.values()}
    letter = next((c for c in string.ascii_uppercase if c not in used), None)
    return letter or next(f"S{n}" for n in count(1) if f"S{n}" not in used)


def _derive_name(stem: str, taken: Collection[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "_", stem.lower()).strip("_")[:30]
    if not base or not base[0].isalpha():
        base = f"source_{base}".strip("_")
    candidate, number = base, 2
    while candidate in taken:
        candidate, number = f"{base}_{number}", number + 1
    return candidate


def _dump(name: str, entry: Mapping[str, Any], indent: int) -> list[str]:
    """The entry as YAML lines under its name, indented. ASCII only (anything else is escaped), short collections in
    flow style, like the entries already in the file."""
    dumped = yaml.safe_dump(
        {name: dict(entry)}, sort_keys=False, default_flow_style=None, allow_unicode=False, width=1_000_000
    )
    return [" " * indent + line for line in dumped.rstrip("\n").split("\n")]


def _find_block(lines: Sequence[str]) -> tuple[int, int] | None:
    """(the index of the last line of the ``listing_sources:`` block, the indent of its entries), or None when the file
    has no such block in the usual layout."""
    start = next((i for i, line in enumerate(lines) if _BLOCK_START.fullmatch(line)), None)
    if start is None:
        return None
    last, indent = start, None
    for index in range(start + 1, len(lines)):
        line = lines[index].rstrip("\r")
        if not line.strip():
            continue
        if line[0] not in " \t":
            break  # a top-level key, or a comment above one, ends the block
        last = index
        if indent is None and not line.lstrip().startswith("#"):
            indent = len(line) - len(line.lstrip())
    return (last, indent) if indent else None


def _inserted(text: str, name: str, entry: Mapping[str, Any]) -> str | None:
    """``text`` with the entry added after the last source: the rest of the file is byte for byte as it was."""
    lines = text.split("\n")
    found = _find_block(lines)
    if found is None:
        return None
    last, indent = found
    crlf = "\r" if "\r\n" in text else ""
    block = ["", *_dump(name, entry, indent)]
    lines[last + 1 : last + 1] = [line + crlf for line in block]
    return "\n".join(lines)


def _config_folders(loaded: Loaded) -> list[str]:
    folders = ["config", loaded.app.paths.bots, loaded.app.paths.skill]
    folders += [folder for bot in loaded.bots.values() for folder in bot.meta.skills]
    return list(dict.fromkeys(folders))


def _load_with(loaded: Loaded, root: Path, data: bytes) -> Loaded:
    """The config as it would load with ``data`` as sources.yaml, in a throwaway copy of the folders it reads."""
    with tempfile.TemporaryDirectory(prefix="drivecars-") as stage_name:
        stage = Path(stage_name)
        for folder in _config_folders(loaded):
            if (root / folder).is_dir():
                shutil.copytree(root / folder, stage / folder, dirs_exist_ok=True)
        (stage / SOURCES_FILE).write_bytes(data)
        return load_config(stage)


def _same_but_new(old: Loaded, new: Loaded, name: str, entry: ListingSource) -> bool:
    """True when the new config is the old one plus exactly this source."""
    had = {key: cfg.model_dump() for key, cfg in old.sources.listing_sources.items()}
    now = {key: cfg.model_dump() for key, cfg in new.sources.listing_sources.items()}
    return (
        now.pop(name, None) == entry.model_dump()
        and now == had
        and new.sources.model_dump(exclude={"listing_sources"}) == old.sources.model_dump(exclude={"listing_sources"})
    )


def _reasons(errors: Sequence[RowError], limit: int, count: int | None = None) -> list[str]:
    """The first ``limit`` reasons, then "and N more". ``count`` is how many rows were quarantined in all, when more
    were counted than kept (``RowErrors``)."""
    first = errors[:limit]
    shown = [f"{safe_path(e.ref, 100)}: {safe_text(e.reason, 200)}" for e in first]
    total = len(errors) if count is None else count
    return shown + ([f"and {total - len(first)} more"] if total > len(first) else [])


def _listing_line(item: Any) -> str:
    facts = ", ".join(f"{key}={show_value(value, 20)}" for key, value in list(item.fields.items())[:8])
    return f"{show_value(item.id, 30)}: {facts}"


# ---------------------------------------------------------------------------------------------------------
# Rows a run would not use because a field it needs is not given
# ---------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Gaps:
    """The rows of one listing source a run would not use because a field it needs is not given (``source_gaps``).

    ``lines`` are what to print under the source (no indent): one per rule and field, then one hint when a needed field
    is not mapped. ``rows`` is how many rows were read, ``every`` how many of them a run does not use for any request, and
    ``fields`` the names (as sources.yaml writes them) of the fields every request needs that some row lacks.
    """

    lines: tuple[str, ...] = ()
    rows: int = 0
    every: int = 0
    fields: tuple[str, ...] = ()

    @property
    def all_rows(self) -> bool:
        """True when a run would use no row of the source whatever the request: the mapping must change."""
        return self.rows > 0 and self.every == self.rows


def _gives(cfg: ListingSource, name: str) -> bool:
    """True when the source's mapping can give the item field a value: it maps the field, a composite it maps (vehicle,
    location) fills it, or it is one of the text columns."""
    if name in cfg.fields or name in cfg.text:
        return True
    return any(composite in cfg.fields and name in fills for composite, fills in COMPOSITE_FIELDS.items())


def _unused_line(loaded: Loaded, cfg: ListingSource, path: Path) -> str | None:
    """The file's columns the mapping does not use, as one hint line (names are file text: ``show_value``)."""
    try:
        unused = unused_columns(path, cfg, loaded.sources.aliases)
    except (InputUnreadable, OSError):
        return None
    shown = ", ".join(show_value(name, 40) for name in unused[:SHOWN_UNUSED])
    more = f", and {len(unused) - SHOWN_UNUSED} more" if len(unused) > SHOWN_UNUSED else ""
    return f"columns the mapping does not use: {shown}{more}" if unused else "columns the mapping does not use: none"


def source_gaps(loaded: Loaded, cfg: ListingSource, path: Path, items: Sequence[Item]) -> Gaps:
    """The rows of one listing source that a run would not use because a field it needs is not given.

    ``items`` are the rows as read (``cfg`` is the source's mapping, ``path`` its file). The fields a run needs and the
    rows that lack them come from the engine's own checks (``rules.needed_fields``, ``rules.not_given``), so the count is
    what a run does not use, whatever the rules say today. It counts rows, not cars: a run skips a car whose only row lacks
    the field, and notes the row as "not used" when another source's row with the same merge key can still match the car.
    A check that looks only for requests that set an optional criterion (km, for those that set max km) says so and can
    only warn: it never counts toward using no row. Rows a run leaves out for any other reason (too old, sold, a
    different make) are not counted.
    """
    policy = Policy.from_loaded(loaded)
    needed = needed_fields(policy)
    counts, every = not_given(items, needed, policy)
    rows = len(items)
    lines: list[str] = []
    lacking: list[str] = []  # the fields every request needs that some row lacks
    whole: list[str] = []  # of them, the ones every row lacks: where to look first

    def label(name: str) -> str:
        definition = policy.item_def(name)
        return policy.item_label(name) + (" date" if definition is not None and definition.type == "date" else "")

    unmapped = False
    for need, found in zip(needed, counts, strict=True):
        if not found:
            continue
        names = (need.field, *need.or_fields)  # a check that reads several fields is met by any one of them
        absent = found == rows and not any(_gives(cfg, name) for name in names)
        unmapped = unmapped or absent
        asked = "" if need.every_deal else f" for {policy.words.requests} that set {' or '.join(policy.request_label(r) for r in need.when)}"
        said = " or ".join(label(name) for name in names)
        lines.append(f"a run would not use {found} of {rows} rows: {said} not {'mapped' if absent else 'given'}{asked} [rule: {need.rule}]")
        if need.every_deal:
            lacking.append(" or ".join(names))
            if found == rows:
                whole.append(" or ".join(names))
    hint = _unused_line(loaded, cfg, path) if unmapped else None
    fields = dict.fromkeys(whole or lacking)
    return Gaps((*lines, *([hint] if hint else [])), rows, every, tuple(fields))


# ---------------------------------------------------------------------------------------------------------
# sources add
# ---------------------------------------------------------------------------------------------------------


def run_add(
    loaded: Loaded,
    root: Path,
    *,
    file: str,
    name: str | None,
    write: bool,
    backend: str | None,
    io: Io,
    yes: bool = False,
) -> int:
    """``sources add``: see the module docstring. ``file`` is as typed (relative: read from ``root``). ``yes`` (--yes)
    lets the mapper bot run on a paid backend."""
    try:
        return _add(loaded, root, file, name, write, backend, io, yes)
    except _Stop as stop:
        for line in stop.lines:
            io.say(line)
        return stop.code


def _add(
    loaded: Loaded, root: Path, typed: str, name: str | None, write: bool, backend: str | None, io: Io, yes: bool
) -> int:
    src = loaded.sources
    if name is not None:
        if not _NAME.fullmatch(name):
            raise _Stop(EXIT_USAGE, "sources add: --name must be lower case letters, digits and underscores, starting with a letter (40 at most)")
        if name in src.listing_sources:
            raise _Stop(EXIT_USAGE, f"sources add: --name {name} is already a source in {SOURCES_FILE}; choose another name")
    target = _locate(io, typed)

    notes: list[str] = []
    try:
        first = target.files[0]
        fmt = detect_format(first)
        options = _options(first, fmt, notes)
        table = read_table(target.full, ProbeSpec(file=target.name, format=fmt, **options))
    except InputUnreadable as exc:
        raise _stop_for(exc, safe_path(typed, 160)) from None
    if not table.columns:
        raise _Stop(EXIT_INPUT_FAILSAFE, f"sources add: {safe_path(typed, 160)} has no columns to map", "nothing was written")
    _describe(io, target, fmt, options, table)
    for note in notes:
        io.say(f"note: {note}")
    if not table.rows:
        raise _Stop(
            EXIT_INPUT_FAILSAFE,
            "sources add: the file has no usable rows, so there is nothing to map from or to test the mapping on",
            "nothing was written",
        )

    matched = _match(loaded, table.columns)
    allowed = map_fields(Policy.from_loaded(loaded))
    typed_words = ["sources", "add", quoted_arg(typed), *(["--name", name] if name else [])]
    asked = _ask_mapper(io, loaded, root, backend, table, matched, allowed, yes=yes, again=typed_words, write=write)
    for note in matched.notes:
        io.say(f"note: {note}")
    if not matched.fields:
        raise _Stop(
            EXIT_CONFIG,
            "sources add: no column could be matched to a field of the pack",
            "nothing was written; map the file by hand in config/sources.yaml",
        )

    code = _next_code(src)
    source_name = name or _derive_name(PurePath(target.name).stem, src.listing_sources)
    entry: dict[str, Any] = {
        "label": f"{source_name} (added by sources add)",
        "file": target.name,
        "code": code,
        "format": fmt,
        **options,
        "id": _id_spec(loaded, matched, code),
        "fields": {field_name: matched.fields[field_name] for field_name in allowed if field_name in matched.fields},
    }
    if matched.text:
        entry["text"] = matched.text
    entry["empty_file"] = "fail"

    io.say(f"source: {source_name} (code {code})")
    id_spec = entry["id"]
    io.say("  id: " + (f"column {show_value(id_spec['column'], 40)}" if "column" in id_spec else f"template {show_value(id_spec['template'], 60)}"))
    for field_name, mapping in entry["fields"].items():
        io.say(f"  {field_name}: {show_value(mapping['column'], 40)} ({mapping['parse']}) [{matched.how[field_name]}]")
    for text_name, column in matched.text.items():
        io.say(f"  text {text_name}: {show_value(column, 40)}")
    unplaced = [show_value(c, 30) for i, c in enumerate(table.columns) if i not in matched.claimed]
    if unplaced:
        io.say(f"left out (no field): {', '.join(unplaced[:SHOWN_COLUMNS])}")

    path = root / SOURCES_FILE
    try:
        raw = path.read_bytes()
        original = raw.decode("utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise _Stop(EXIT_CONFIG, f"{SOURCES_FILE}: cannot be read as text ({safe_text(type(exc).__name__, 40)}); nothing was written") from None
    updated = _inserted(original, source_name, entry)
    io.say(f"proposed entry for listing_sources in {SOURCES_FILE}:")
    for line in _dump(source_name, entry, 2):
        io.say(line)
    if updated is None:
        raise _Stop(
            EXIT_CONFIG,
            f"sources add: {SOURCES_FILE} has no 'listing_sources:' block of the usual layout to add this to",
            "nothing was written; add the entry above by hand",
        )
    data = (_BOM if raw.startswith(_BOM) else b"") + updated.encode("utf-8")

    try:
        new = _load_with(loaded, root, data)
        new_cfg = new.sources.listing_sources.get(source_name)
        if new_cfg is None or not _same_but_new(loaded, new, source_name, ListingSource.model_validate(entry)):
            raise _Stop(
                EXIT_CRASH, "sources add: the config with this entry does not read back as proposed (a bug); nothing was written"
            )
    except ConfigError as exc:
        raise _Stop(
            EXIT_CONFIG,
            "sources add: the config would not load with this entry:",
            *[f"  {safe_text(line, 300)}" for line in exc.lines[:5]],
            "nothing was written",
        ) from None
    try:
        items, errors = read_source(target.full, new_cfg, new.sources.catalog, ReadSettings.from_loaded(new))
    except InputUnreadable as exc:
        raise _stop_for(exc, "the mapping cannot read the file") from None
    bad = [e for e in errors if e.kind != "blank"]
    invalid = row_error_counts(errors)[0]
    total = len(items) + invalid
    io.say(f"check: {len(items)} row(s) read, {invalid} quarantined")
    for line in _reasons(bad, 3, invalid):
        io.say(f"  {line}")
    for item in items[:SAMPLE_ROWS]:
        io.say(f"  listing {_listing_line(item)}")
    rate = loaded.app.inputs.min_parse_rate
    if not items or len(items) / total < rate:
        raise _Stop(
            EXIT_CONFIG,
            f"sources add: this mapping reads {len(items)} of {total} rows; a run needs at least {rate:.0%} to read",
            "nothing was written; map the file by hand in config/sources.yaml",
        )
    gaps = source_gaps(new, new_cfg, target.full, items)  # the rows a run would not use for a field this mapping leaves empty
    for line in gaps.lines:
        io.say(f"  {line}")
    if gaps.all_rows:
        names = ", ".join(gaps.fields)
        raise _Stop(
            EXIT_CONFIG,
            f"sources add: a run would not use any of the {gaps.rows} rows this mapping reads, because a field it needs is not given",
            f"nothing was written; map {names} by hand in {SOURCES_FILE}",
        )

    again = ["sources", "add", quoted_arg(typed), "--name", source_name]
    if backend is not None:
        again += ["--backend", backend]
    if asked.paid:  # saving asks the mapper again, on the same paid backend
        again += ["--yes"]
    # a WARN line about the spend ledger or a budget stop, or rows a run would not use for a field not given (some, or only
    # for the requests that set an optional value): the entry is still written
    exit_code = EXIT_WARNINGS if asked.warned or gaps.lines else EXIT_OK
    if not write:
        io.say(f"Nothing was written. To save this entry in {SOURCES_FILE} (a backup of it is made first):")
        io.say(f"Next: {io.again(*again, '--write')}")
        return exit_code
    _save(io, loaded, root, path, raw, data, target)
    return exit_code


def _save(io: Io, loaded: Loaded, root: Path, path: Path, raw: bytes, data: bytes, target: _Target) -> None:
    try:
        if path.read_bytes() != raw:
            raise _Stop(EXIT_CRASH, f"sources add: {SOURCES_FILE} changed while this ran; nothing was written; run the command again")
        stamp = io.now().astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
        backup = replace_with_backup(path, data, stamp)
    except OSError as exc:
        raise _Stop(
            EXIT_CRASH,
            f"sources add: {SOURCES_FILE} could not be written ({show_value(exc.strerror or type(exc).__name__, 80)}); it is unchanged",
        ) from None
    try:
        load_config(root)
    except ConfigError:
        atomic_write(path, raw)  # cannot happen after the checks above; if it does, put the old file back
        raise _Stop(EXIT_CRASH, f"sources add: the saved config did not load, so {SOURCES_FILE} was put back as it was") from None
    io.say(f"saved: {SOURCES_FILE} (backup: {io.shown(backup)})")
    inbox = quoted_arg(target.folder)
    io.say(f"Next: {io.again('sources', 'check', '--inbox', inbox)}")


# ---------------------------------------------------------------------------------------------------------
# sources check
# ---------------------------------------------------------------------------------------------------------


def run_check(loaded: Loaded, root: Path, *, inbox: str, io: Io) -> int:
    """``sources check``: read every input of ``inbox`` as a run would and report rows read and quarantined.

    Exit 0 clean; 10 rows were quarantined, or a run would not use some rows of a source because a field it needs is
    not given; 3 a run would use no row of a source for such a field (the mapping in config/sources.yaml must change);
    2 an input cannot be read (missing, unreadable, empty, a pattern that matches no file, or too few of its rows can be
    read). 2 comes before 3, 3 before 10. Optional inputs (changes, replies) that are not in the inbox are reported as not
    found. It reads files and changes nothing.
    """
    folder = io.from_root(inbox)
    shown = safe_path(inbox, 160)
    if not folder.is_dir():
        io.say(f"sources check: the inbox is not a folder that exists: {shown}; nothing was read")
        return EXIT_INPUT_FAILSAFE
    app = loaded.app
    items = _plan(loaded, tuple(app.inputs.optional))
    io.say(f"inbox: {shown}")
    read = quarantined = failed = 0
    gaps: list[tuple[str, Gaps]] = []
    for item in items:
        check, problems, _warnings = _check_input(item, folder, app.inputs.min_parse_rate)
        label = f"{safe_text(item.name, 40)} ({safe_path(item.file, 120)})"
        if check.status == "absent":
            io.say(f"  {label}: not found (optional)")
            continue
        if check.status == "failed":
            failed += 1
            io.say(f"  {label}: FAILED - {problems[0].reason if problems else 'could not be read'}")
        else:
            blank = f", {check.blank} blank" if check.blank else ""
            io.say(f"  {label}: {check.rows} row(s) read, {check.invalid} quarantined{blank}")
        read += check.rows
        quarantined += check.invalid
        for line in _reasons(check.row_errors, SHOWN_ERRORS, check.invalid):
            io.say(f"    {line}")
        for line in check.money_warnings:  # the WARN doctor and run print too; it changes no exit code
            io.say(f"    {line}")
        if item.kind == "source" and check.status == "ok":
            found = source_gaps(loaded, loaded.sources.listing_sources[item.name], check.path, check.data)
            for line in found.lines:  # the rows a run would not use for a field not given (doctor prints the same)
                io.say(f"    {line}")
            gaps.append((label, found))
    stopped = [(label, found) for label, found in gaps if found.all_rows]
    skipping = any(found.lines for _label, found in gaps)
    code = (
        EXIT_INPUT_FAILSAFE if failed else EXIT_CONFIG if stopped else EXIT_WARNINGS if quarantined or skipping else EXIT_OK
    )
    warning = (
        "rows were quarantined; a run goes on without them"
        if not skipping
        else "some rows would not be used because a field is not given; a run goes on without them"
        if not quarantined
        else "rows were quarantined and some would not be used because a field is not given; a run goes on without them"
    )
    verdict = {
        EXIT_OK: "every input read cleanly",
        EXIT_WARNINGS: warning,
        EXIT_CONFIG: f"a mapping in {SOURCES_FILE} must change: a run would not use any row of a source",
        EXIT_INPUT_FAILSAFE: "a run would stop on an input it cannot read",
    }[code]
    io.say(f"sources check: {len(items)} input(s), {read} row(s) read, {quarantined} quarantined, {failed} failed")
    for label, found in stopped:
        io.say(f"sources check: {label}: a run would not use any of its {found.rows} rows")
    io.say(f"sources check: exit {code} ({verdict})")
    inbox_arg = quoted_arg(inbox)
    again = io.again("sources", "check", "--inbox", inbox_arg)
    if code in (EXIT_OK, EXIT_WARNINGS):
        io.say(f"Next: {io.again('doctor', '--inbox', inbox_arg)} (checks the other input files and the backend too)")
    elif code == EXIT_CONFIG:
        io.say(f"Next: map the field named above in {SOURCES_FILE}, then run {again}")
    else:
        io.say(f"Next: fix the file named above (or its entry in {SOURCES_FILE}), then run {again}")
    return code
