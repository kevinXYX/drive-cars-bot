"""SQLite adapter: a ``table`` (or view) or a ``query`` of a SQLite file, read-only.

The file is opened as ``file:...?mode=ro`` (a URI, so the read-only flag belongs to the connection), then
``PRAGMA query_only=ON`` is set, and an authorizer allows nothing but reading: SELECT, reading a column, a built-in
function. A query that tries to write (or to ATTACH, or to change a pragma) fails with a clear message and changes
nothing. A query that runs longer than ``QUERY_SECONDS`` is stopped. A table name is quoted as an identifier; the
query is the config's own text and runs as one statement.

Row refs are ``<file>:<n>``, the row's place in the result, counted from 1.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from drivecars import sources
from drivecars.adapters import records
from drivecars.adapters.records import clean_text
from drivecars.models import InputUnreadable, RowError, RowErrors
from drivecars.parse import clip
from drivecars.sources import FileSpec, RawRow, RawTable

MAX_ROWS = 200_000
QUERY_SECONDS = 30
_BATCH = 1000
_READ_ONLY_ACTIONS = frozenset(
    {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
)
_DENIED_FUNCTIONS = frozenset({"load_extension", "fts3_tokenizer"})
_LISTING = "SELECT name FROM sqlite_master WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite!_%' ESCAPE '!' ORDER BY rowid"


def quote_identifier(name: str) -> str:
    """A table or column name as an SQL identifier: in double quotes, a quote inside doubled."""
    return '"' + name.replace('"', '""') + '"'


def _authorize(action: int, _first: Any = None, name: Any = None, *_rest: Any) -> int:
    """Reading is allowed; so is any built-in function except the two that load code or reach into the engine."""
    if action == sqlite3.SQLITE_FUNCTION and str(name).casefold() in _DENIED_FUNCTIONS:
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK if action in _READ_ONLY_ACTIONS else sqlite3.SQLITE_DENY


def _unreadable(path: Path, exc: sqlite3.Error, what: str = "file") -> InputUnreadable:
    text = str(exc)
    if "not a database" in text or "malformed" in text:
        return InputUnreadable(path, "undecodable", "is not a readable SQLite database")
    return InputUnreadable(
        path, "unreadable", f"the {what} could not be read ({clip(text, 100)}); the file is opened read-only, nothing is written"
    )


@contextmanager
def _connect(path: Path) -> Iterator[sqlite3.Connection]:
    sources.check_file(path)
    uri = path.resolve().as_uri() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5)
    except sqlite3.Error as exc:
        raise _unreadable(path, exc) from None
    try:
        conn.execute("PRAGMA query_only=ON")
        conn.set_authorizer(_authorize)
        deadline = time.monotonic() + QUERY_SECONDS
        conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10_000)
        yield conn
    except sqlite3.Error as exc:
        raise _unreadable(path, exc) from None
    finally:
        conn.close()


def table_names(path: Path) -> list[str]:
    """The tables and views of the file, in the order they were created (``sources add`` proposes the first)."""
    with _connect(path) as conn:
        return [str(row[0]) for row in conn.execute(_LISTING)]


def _select_table(conn: sqlite3.Connection, path: Path, table: str) -> str:
    names = [str(row[0]) for row in conn.execute(_LISTING)]
    found = [n for n in names if n == table] or [n for n in names if n.casefold() == table.casefold()]
    if not found:
        listing = ", ".join(clip(n, 40) for n in names[:10]) or "none"
        raise InputUnreadable(path, "bad_header", f"has no table or view named {clip(table)}; it has {listing}")
    return f"SELECT * FROM {quote_identifier(found[0])}"


def _value(value: Any) -> Any:
    if isinstance(value, str):
        return clean_text(value)
    if isinstance(value, (bytes, bytearray)):
        return clean_text(bytes(value).decode("utf-8", "replace"))
    return value


def _blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def read_sqlite(path: Path, spec: FileSpec) -> RawTable:
    what = "query" if spec.query is not None else "table"
    with _connect(path) as conn:
        try:
            sql = spec.query if spec.query is not None else _select_table(conn, path, spec.table or "")
            cursor = conn.execute(sql)
            if cursor.description is None:
                raise InputUnreadable(path, "unreadable", "the query returns no rows to read (it must be a SELECT)")
            records.check_width(path, len(cursor.description))
            columns = tuple(clean_text(str(item[0])) for item in cursor.description)
            rows: list[RawRow] = []
            errors = RowErrors()
            count = 0
            while batch := cursor.fetchmany(_BATCH):
                for record in batch:
                    count += 1
                    if count > MAX_ROWS:
                        raise InputUnreadable(path, "unreadable", f"has more than {MAX_ROWS:,} rows; narrow the {what}")
                    records.check_cells(path, count, len(columns))
                    values = tuple(_value(item) for item in record)
                    ref = f"{path.name}:{count}"
                    if all(_blank(item) for item in values):
                        errors.append(RowError(ref, "row is blank (every cell is empty)", "blank"))
                    else:
                        rows.append(RawRow(ref, values))
        except sqlite3.Error as exc:
            raise _unreadable(path, exc, what) from None
    return RawTable(columns, rows, errors)
