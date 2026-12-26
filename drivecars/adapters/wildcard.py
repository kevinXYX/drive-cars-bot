"""A wildcard in ``file:`` ("listings_*.csv") reads every file the pattern matches.

The files are read in sorted order (by their path under the inbox), each through the source's own format, and the rows
are merged into one table. Each row's ref keeps the file's path under the inbox, with forward slashes
(``listings_2.csv:7``, or ``s1/listings.csv:7`` for a pattern such as ``s*/listings.csv``), so a quarantine reason says
which file it was in even when two folders hold a file of one name. Every file must have the same columns as the first
one (in any order); one that differs makes the whole source unreadable, and so does a file that cannot be read, with its
name in the reason. A pattern that matches no file is a missing file (``InputUnreadable`` kind ``missing``), never an
empty success.

Not matched: a directory, and Excel's lock files (``~$name.xlsx``), which exist only while a workbook is open.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path, PurePosixPath

from drivecars.adapters.records import check_cells
from drivecars.models import InputUnreadable, RowErrors
from drivecars.parse import clip
from drivecars.sources import RawRow, RawTable, relabel

MAX_FILES = 500


def base_folder(path: Path, pattern: str) -> Path:
    """The inbox folder: ``path`` (the inbox joined with ``pattern``) without the parts the pattern has."""
    base = path
    for _part in PurePosixPath(pattern).parts:
        base = base.parent
    return base


def expand(path: Path, pattern: str) -> list[Path]:
    """The files ``pattern`` matches, sorted. ``path`` is the inbox folder joined with ``pattern``."""
    base = base_folder(path, pattern)
    matches: list[Path] = []
    try:
        for found in base.glob(pattern):
            if found.name.startswith("~$") or not found.is_file():
                continue
            matches.append(found)
            if len(matches) > MAX_FILES:
                raise InputUnreadable(path, "unreadable", f"the pattern {clip(pattern)} matches more than {MAX_FILES} files")
    except (OSError, ValueError, NotImplementedError) as exc:
        raise InputUnreadable(path, "unreadable", f"the pattern {clip(pattern)} cannot be used ({type(exc).__name__})") from None
    return sorted(matches, key=lambda p: p.relative_to(base).as_posix())


def _order(reference: Sequence[str], columns: Sequence[str]) -> list[int] | None:
    """Where each reference column sits in ``columns``, or None when the two differ in more than order."""
    if len(set(reference)) != len(reference) or sorted(columns) != sorted(reference):
        return None
    return [list(columns).index(name) for name in reference]


def _difference(reference: Sequence[str], columns: Sequence[str]) -> str:
    missing = [clip(c, 30) for c in reference if c not in columns][:3]
    extra = [clip(c, 30) for c in columns if c not in reference][:3]
    parts = ([f"lacks {', '.join(missing)}"] if missing else []) + ([f"adds {', '.join(extra)}"] if extra else [])
    return "; ".join(parts) or "repeats a column name"


def merge(path: Path, names: Sequence[str], tables: Sequence[RawTable]) -> RawTable:
    """One table from the tables of the files called ``names`` (their paths under the inbox, same order as ``tables``):
    the first table's columns, every file's rows in file order."""
    if len({table.date1904 for table in tables}) > 1:
        raise InputUnreadable(
            path, "unsupported", "mixes workbooks that count dates from 1900 and from 1904, so a date could be read wrongly"
        )
    first = next((i for i, table in enumerate(tables) if table.columns), 0)
    reference = tables[first].columns
    rows: list[RawRow] = []
    errors = RowErrors()
    for name, table in zip(names, tables, strict=True):
        errors.extend(table.errors)
        if not table.columns or table.columns == reference:
            rows.extend(table.rows)
            continue
        order = _order(reference, table.columns)
        if order is None:
            reason = f"{clip(name, 60)} has different columns than {clip(names[first], 60)}: {_difference(reference, table.columns)}"
            raise InputUnreadable(path, "bad_header", reason)
        rows.extend(row._replace(values=tuple(row.values[i] for i in order)) for row in table.rows)
    check_cells(path, len(rows), len(reference))  # the cap is per source, not per file
    return RawTable(reference, rows, errors, date1904=tables[0].date1904)


def read_matches(path: Path, pattern: str, read_one: Callable[[Path], RawTable]) -> RawTable:
    """Every file of ``pattern`` through ``read_one``, merged. See the module docstring."""
    files = expand(path, pattern)
    if not files:
        raise InputUnreadable(path, "missing", f"no file matches {clip(pattern)}")
    base = base_folder(path, pattern)
    names = [file.relative_to(base).as_posix() for file in files]
    tables: list[RawTable] = []
    rows = width = 0
    for file, name in zip(files, names, strict=True):
        try:
            table = relabel(read_one(file), file.name, name)
        except InputUnreadable as exc:
            raise InputUnreadable(path, exc.kind, f"{clip(name, 60)}: {exc.reason}") from None
        tables.append(table)
        rows += len(table.rows)
        width = width or len(table.columns)  # the first file that has a header sets the width
        check_cells(path, rows, width)  # before the next file is read: the cap is for the whole source
    return merge(path, names, tables)
