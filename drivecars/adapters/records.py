"""Rows from records: the last step the json and jsonl adapters share, and the text hygiene every adapter needs.

A record is one JSON object. The table's columns are the keys in the order they first appear; a record that lacks a
key has an empty cell there. A scalar is kept as it is (a number stays a number, so a price of 37990 reads as such);
an object or an array in a cell becomes its compact JSON text, so nothing nested is lost or guessed at.

Every value in a file is data. Nothing here interprets it; the only change is that a NUL or a lone surrogate (a JSON
``"\\ud800"`` escape makes one) becomes U+FFFD, because the rest of the program writes UTF-8 and would otherwise fail on it.

Size. A small file can describe a huge table (one key per record, or one cell at column XFD), so every adapter checks the
width and then the number of cells *before* it builds a row: ``check_width`` and ``check_cells``. A table past either cap
is unreadable (``InputUnreadable`` "unreadable") with a plain reason.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from drivecars.models import InputUnreadable, RowError, RowErrors
from drivecars.sources import RawRow, RawTable

MAX_COLUMNS = 1000  # per source: the union of a JSON file's keys, or the widest row of a sheet
MAX_CELLS = 5_000_000  # per source: rows times columns
_NESTED_TOO_DEEP = "<value too deeply nested to read>"


class Fault(str):
    """A record that could not be read, and why (the ``jsonl`` adapter hands these in beside the good records)."""


def clean_text(text: str) -> str:
    """``text`` with every NUL and lone surrogate replaced by U+FFFD, so that it can always be written as UTF-8
    (a CSV with a NUL byte is refused as not text; the other formats get the same treatment per value)."""
    if text.isascii() and "\x00" not in text:
        return text
    return "".join("�" if char == "\x00" or "\ud800" <= char <= "\udfff" else char for char in text)


def check_width(path: Path, width: int) -> None:
    """Refuse a table of more than ``MAX_COLUMNS`` columns: ``width`` is the count so far, or the count the file asks for."""
    if width > MAX_COLUMNS:
        raise InputUnreadable(path, "unreadable", f"too many columns: {width} (limit {MAX_COLUMNS})")


def check_cells(path: Path, rows: int, width: int) -> None:
    """Refuse a table of more than ``MAX_CELLS`` cells: ``rows`` rows of ``width`` columns."""
    if rows * width > MAX_CELLS:
        raise InputUnreadable(path, "unreadable", f"too many cells: {rows * width} (limit {MAX_CELLS})")


def cell(value: Any) -> Any:
    """One value of a record as a cell: a scalar as it is, a container as compact JSON text."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        return clean_text(value)
    if isinstance(value, (int, float)):
        return value
    try:
        return clean_text(json.dumps(value, ensure_ascii=False, separators=(",", ":")))
    except (RecursionError, TypeError, ValueError):
        return _NESTED_TOO_DEEP


def _kind(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "a boolean"
    if isinstance(value, (int, float)):
        return "a number"
    if isinstance(value, str):
        return "text"
    return "an array" if isinstance(value, list) else "a value"


def _blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def table_from_records(path: Path, records: Iterable[tuple[int, Any]]) -> RawTable:
    """A RawTable from ``(number, record)`` pairs; a row's ref is ``<file name>:<number>``.

    A record that is a ``Fault`` or not an object is quarantined with a reason; one with no value at all is a blank row.
    A table of more than ``MAX_COLUMNS`` columns or ``MAX_CELLS`` cells is refused before any row is built.
    """
    name = path.name
    kept: list[tuple[int, dict[str, Any]]] = []
    errors = RowErrors()
    columns: dict[str, None] = {}
    for number, record in records:
        ref = f"{name}:{number}"
        if isinstance(record, Fault):
            errors.append(RowError(ref, str(record)))
        elif not isinstance(record, Mapping):
            errors.append(RowError(ref, f"is {_kind(record)}, not an object"))
        else:
            clean = {clean_text(str(key)): value for key, value in record.items()}
            columns.update(dict.fromkeys(clean))
            check_width(path, len(columns))
            kept.append((number, clean))
    header = tuple(columns)
    check_cells(path, len(kept), len(header))
    rows: list[RawRow] = []
    for number, record in kept:
        values = tuple(cell(record.get(column)) for column in header)
        ref = f"{name}:{number}"
        if all(_blank(value) for value in values):
            errors.append(RowError(ref, "row is blank (every cell is empty)", "blank"))
        else:
            rows.append(RawRow(ref, values))
    return RawTable(header, rows, errors)
