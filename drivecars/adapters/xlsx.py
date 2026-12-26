"""XLSX adapter: the standard library only (zipfile and xml.etree), so there is no new dependency.

An .xlsx file is a zip archive of XML parts. This reads the workbook part (sheet names, the date system), its
relationships (which part is which sheet, where the shared strings are), the shared strings, and one sheet's rows: the
first sheet, or the one ``sheet:`` names.

Cells. A shared string, an inline string, a formula's text result and an error text (``#N/A``) are text; a number is an
int when it is whole and a float otherwise; a boolean is True or False. A number stays a number whatever its cell
format says: it is read as a date only where the mapping sends it to a date field (``read_source`` does that, and
honours the workbook's ``date1904`` flag, ``RawTable.date1904``). Excel's ``_x000D_``-style escapes in text are decoded.
The first row with a value is the header; a data row has the header's width (a cell beyond it quarantines the row).
Row refs are ``<file>:<row number>``, the number Excel shows.

The file is data from outside and is treated as hostile:
* The parts are streamed (``iterparse``, one row at a time, freed as it is read), never loaded whole into a tree.
* Any part that holds a DOCTYPE is refused (no entity tricks), and only UTF-8 or ASCII XML is read, so that the DOCTYPE
  check sees the bytes the XML parser sees.
* Each part is cut off at ``MAX_PART_BYTES`` uncompressed (a zip bomb ends with a clear message), and a sheet at
  ``MAX_ROWS`` rows.
* A tiny sheet can still describe a huge table (one cell at column XFD makes every row 16,384 wide), so a value past the
  column cap, or a table past the cell cap (``records.MAX_COLUMNS``, ``records.MAX_CELLS``), is refused before a row is built.
* A part name comes from the archive's own index and is looked up there; nothing is ever extracted to disk.
"""

from __future__ import annotations

import io
import math
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from drivecars import sources
from drivecars.adapters.records import check_cells, check_width, clean_text
from drivecars.models import InputUnreadable, RowError, RowErrors
from drivecars.parse import clip
from drivecars.sources import FileSpec, RawRow, RawTable

MAX_PART_BYTES = 64 * 1024 * 1024  # a sheet or the shared strings, uncompressed
MAX_SMALL_PART_BYTES = 4 * 1024 * 1024  # the workbook part and the relationship lists
MAX_ROWS = 200_000
EXCEL_COLUMNS = 16_384  # Excel's own limit (column XFD): a cell reference past it is damage, not a wide sheet
MAX_SHEETS = 1_000
_CHUNK = 64 * 1024
_DOCTYPE = re.compile(rb"<!DOCTYPE", re.IGNORECASE)
_ENCODING = re.compile(rb"""\A(?:\xef\xbb\xbf)?\s*<\?xml[^>]{0,200}?\bencoding\s*=\s*["']([^"']{1,40})["']""")
_UTF8_NAMES = frozenset({b"utf-8", b"utf8", b"us-ascii", b"ascii"})
_ESCAPE = re.compile(r"_x([0-9A-Fa-f]{4})_")
_WHOLE_NUMBER = re.compile(r"-?\d{1,18}")
_CELL_REF = re.compile(r"([A-Za-z]{1,3})\d*")
_MAX_ROW_NUMBER = 1_048_576  # Excel's own limit


def _bad(path: Path, why: str) -> InputUnreadable:
    return InputUnreadable(path, "undecodable", why)


def _too_big(path: Path, part: str, limit: int) -> InputUnreadable:
    return InputUnreadable(
        path, "unreadable", f"part {clip(part)} is larger than {limit:,} bytes once unpacked, so the file is refused"
    )


def _local(tag: str) -> str:
    """An element's name without its namespace (the strict and the transitional XLSX namespaces differ)."""
    return tag.rpartition("}")[2]


# ---------------------------------------------------------------------------------------------------------
# Reading one part of the archive, safely
# ---------------------------------------------------------------------------------------------------------


def _check_start(path: Path, part: str, first: bytes) -> None:
    if b"\x00" in first[:4]:
        raise _bad(path, f"is not a readable workbook: part {clip(part)} is not UTF-8 XML (UTF-16 and UTF-32 are not supported)")
    found = _ENCODING.match(first[:400])
    if found and found.group(1).lower() not in _UTF8_NAMES:
        shown = found.group(1).decode("ascii", "replace")
        raise _bad(path, f"is not a readable workbook: part {clip(part)} declares the encoding {clip(shown)}; only UTF-8 is read")


def _chunks(zf: zipfile.ZipFile, path: Path, part: str, limit: int) -> Iterator[bytes]:
    """The part's bytes in chunks, checked on the way: size, encoding and DOCTYPE."""
    try:
        info = zf.getinfo(part)
    except KeyError:
        raise _bad(path, f"is not a readable workbook: it has no part {clip(part)}") from None
    if info.file_size > limit:
        raise _too_big(path, part, limit)
    seen, tail, first = 0, b"", True
    try:
        with zf.open(info) as stream:
            while chunk := stream.read(_CHUNK):
                seen += len(chunk)
                if seen > limit:
                    raise _too_big(path, part, limit)
                if first:
                    first = False
                    _check_start(path, part, chunk)
                window = tail + chunk
                if _DOCTYPE.search(window):
                    raise InputUnreadable(
                        path, "unreadable", f"part {clip(part)} holds a DOCTYPE, which is refused (a workbook never needs one)"
                    )
                tail = window[-8:]  # a DOCTYPE cut by a chunk boundary shows up whole in the next window
                yield chunk
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError, OSError) as exc:
        raise _bad(
            path, f"is not a readable workbook: part {clip(part)} is damaged, encrypted or uses an unsupported setting "
                  f"({type(exc).__name__})"
        ) from None


class _Source:
    """A file-like over the chunks of a part: what ``iterparse`` reads from."""

    def __init__(self, chunks: Iterator[bytes]) -> None:
        self._chunks = chunks
        self._buffer = b""

    def read(self, size: int = -1) -> bytes:
        if not self._buffer:
            self._buffer = next(self._chunks, b"")
        if size is None or size < 0:
            size = _CHUNK
        data, self._buffer = self._buffer[:size], self._buffer[size:]
        return data


def _stream(
    zf: zipfile.ZipFile, path: Path, part: str, *, holders: frozenset[str] = frozenset(), limit: int = MAX_SMALL_PART_BYTES
) -> Iterator[ET.Element]:
    """The elements of a part, each when it ends (children before parents), in document order.

    An element inside a ``holder`` (a row, a shared string) is kept until the holder ends, so the holder can be read
    whole; every other element is freed as soon as the caller has seen it, so a large part costs about one row of memory.
    """
    stack: list[ET.Element] = []
    held: ET.Element | None = None
    try:
        for event, elem in ET.iterparse(_Source(_chunks(zf, path, part, limit)), events=("start", "end")):
            if event == "start":
                stack.append(elem)
                if held is None and _local(elem.tag) in holders:
                    held = elem
                continue
            stack.pop()
            yield elem
            if held is not None and elem is not held:
                continue
            held = None
            elem.clear()
            if stack:
                stack[-1].remove(elem)
    except ET.ParseError as exc:
        raise _bad(path, f"is not a readable workbook: part {clip(part)} is not valid XML ({exc})") from None


# ---------------------------------------------------------------------------------------------------------
# The workbook: sheets, relationships, shared strings
# ---------------------------------------------------------------------------------------------------------


def _unescape(text: str) -> str:
    """Excel writes a character XML cannot hold as ``_xHHHH_`` (and a literal ``_x0041_`` as ``_x005F_x0041_``)."""
    if "_x" in text:
        text = _ESCAPE.sub(lambda found: chr(int(found.group(1), 16)), text)
    return clean_text(text)


def _rich_text(elem: ET.Element) -> str:
    """The text of a string item: its ``t`` and its runs' ``t`` (phonetic hints are left out)."""
    parts: list[str] = []
    for child in elem:
        tag = _local(child.tag)
        if tag == "t":
            parts.append(child.text or "")
        elif tag == "r":
            parts += [(run.text or "") for run in child if _local(run.tag) == "t"]
    return _unescape("".join(parts))


def _attr(elem: ET.Element, name: str) -> str | None:
    """An attribute by its local name (``r:id`` is ``{namespace}id``)."""
    for key, value in elem.attrib.items():
        if key == name or key.endswith("}" + name):
            return value
    return None


def _resolve(base_part: str, target: str) -> str:
    """The archive name a relationship's target points to (relative to the part that holds the list, or absolute)."""
    target = target.replace("\\", "/")
    if target.startswith("/"):
        return posixpath.normpath(target.lstrip("/"))
    return posixpath.normpath(posixpath.join(posixpath.dirname(base_part), target))


def _rels_part(part: str) -> str:
    return posixpath.join(posixpath.dirname(part), "_rels", posixpath.basename(part) + ".rels")


def _relationships(zf: zipfile.ZipFile, path: Path, rels: str, owner: str) -> dict[str, tuple[str, str]]:
    """id -> (type, archive name of the target), from the relationship part ``rels`` of the part ``owner`` ("" for
    the package itself): a target is relative to the folder of the part that owns the list."""
    found: dict[str, tuple[str, str]] = {}
    for elem in _stream(zf, path, rels):
        if _local(elem.tag) == "Relationship" and (ident := elem.get("Id")) and (target := elem.get("Target")):
            if elem.get("TargetMode", "").lower() != "external":
                found[ident] = (elem.get("Type", ""), _resolve(owner, target))
    return found


@dataclass
class _Workbook:
    sheets: list[tuple[str, str]] = field(default_factory=list)  # (name, relationship id)
    parts: dict[str, tuple[str, str]] = field(default_factory=dict)  # relationship id -> (type, archive name)
    strings_part: str | None = None
    date1904: bool = False


def _workbook(zf: zipfile.ZipFile, path: Path) -> _Workbook:
    names = set(zf.namelist())
    main = "xl/workbook.xml"
    if "_rels/.rels" in names:
        for kind, target in _relationships(zf, path, "_rels/.rels", "").values():
            if kind.endswith("/officeDocument"):
                main = target
                break
    if main not in names:
        raise _bad(path, "is not an XLSX workbook (it has no xl/workbook.xml part; an old .xls file must be saved as .xlsx)")
    book = _Workbook()
    for elem in _stream(zf, path, main):
        tag = _local(elem.tag)
        if tag == "workbookPr":
            book.date1904 = elem.get("date1904", "").strip().lower() in ("1", "true")
        elif tag == "sheet":
            if len(book.sheets) >= MAX_SHEETS:
                raise _bad(path, f"is not a readable workbook: it lists more than {MAX_SHEETS:,} sheets")
            book.sheets.append((elem.get("name", ""), _attr(elem, "id") or ""))
    rels = _rels_part(main)
    if rels in names:
        book.parts = _relationships(zf, path, rels, main)
        book.strings_part = next((part for kind, part in book.parts.values() if kind.endswith("/sharedStrings")), None)
    return book


def _shared_strings(zf: zipfile.ZipFile, path: Path, book: _Workbook) -> list[str]:
    if book.strings_part is None or book.strings_part not in zf.namelist():
        return []
    strings: list[str] = []
    for elem in _stream(zf, path, book.strings_part, holders=frozenset({"si"}), limit=MAX_PART_BYTES):
        if _local(elem.tag) == "si":
            strings.append(_rich_text(elem))
    return strings


# ---------------------------------------------------------------------------------------------------------
# One sheet
# ---------------------------------------------------------------------------------------------------------


def _column_index(ref: str) -> int:
    found = _CELL_REF.match(ref)
    if found is None:
        raise ValueError(ref)
    index = 0
    for char in found.group(1).upper():
        index = index * 26 + ord(char) - 64
    if not 1 <= index <= EXCEL_COLUMNS:
        raise ValueError(ref)
    return index - 1


def _letters(index: int) -> str:
    name, number = "", index + 1
    while number:
        number, rest = divmod(number - 1, 26)
        name = chr(65 + rest) + name
    return name


def _number(text: str) -> Any:
    text = text.strip()
    if not text:
        return None
    if _WHOLE_NUMBER.fullmatch(text):
        return int(text)
    try:
        number = float(text)
    except ValueError:
        return text  # not a number after all: keep what the file says
    if not math.isfinite(number):
        return text
    return int(number) if number.is_integer() and abs(number) < 1e15 else number


def _cell(c: ET.Element, strings: list[str], path: Path) -> Any:
    """One ``c`` element's value, or None for an empty cell."""
    kind = c.get("t", "n")
    children = {_local(child.tag): child for child in c}
    if kind == "inlineStr":
        return _rich_text(children["is"]) if "is" in children else None
    raw = children["v"].text if "v" in children else None
    if raw is None:
        return None
    if kind == "s":
        try:
            index = int(raw)
        except ValueError:
            index = -1
        if not 0 <= index < len(strings):  # a negative index would read from the end of the list: it is damage
            raise _bad(path, "is not a readable workbook: a cell points to a shared string that does not exist")
        return strings[index]
    if kind in ("str", "e", "d"):
        return _unescape(raw)
    if kind == "b":
        return raw.strip().lower() in ("1", "true")
    return _number(raw)


def _blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _rows(zf: zipfile.ZipFile, path: Path, part: str, strings: list[str]) -> Iterator[tuple[int, dict[int, Any]]]:
    """The sheet's rows as ``(row number, {column index: value})``, empty cells left out."""
    number, seen = 0, 0
    for elem in _stream(zf, path, part, holders=frozenset({"row"}), limit=MAX_PART_BYTES):
        if _local(elem.tag) != "row":
            continue
        seen += 1
        if seen > MAX_ROWS:
            raise InputUnreadable(path, "unreadable", f"has more than {MAX_ROWS:,} rows; split the file")
        given = elem.get("r", "")
        number = int(given) if given.isascii() and given.isdigit() and 0 < int(given) <= _MAX_ROW_NUMBER else number + 1
        cells: dict[int, Any] = {}
        position = -1
        for c in elem:
            if _local(c.tag) != "c":
                continue
            ref = c.get("r")
            try:
                position = _column_index(ref) if ref else position + 1
            except ValueError:
                raise _bad(path, f"is not a readable workbook: a cell has the reference {clip(ref)}") from None
            value = _cell(c, strings, path)
            if value is not None:
                check_width(path, position + 1)  # a value that far right makes every row that wide: refuse it now
                cells[position] = value
        yield number, cells


def _header_name(value: Any) -> str:
    return "" if value is None else value.strip() if isinstance(value, str) else str(value)


def _table(path: Path, sheet: str, rows: Iterator[tuple[int, dict[int, Any]]], date1904: bool) -> RawTable:
    columns: tuple[str, ...] | None = None
    data: list[RawRow] = []
    errors = RowErrors()  # the first 1,000 of each kind are kept; Excel's formatted-but-empty rows can be a million
    for number, cells in rows:
        ref = f"{path.name}:{number}"
        if columns is None:
            used = [index for index, value in cells.items() if not _blank(value)]
            if used:
                columns = tuple(_header_name(cells.get(index)) for index in range(max(used) + 1))
            continue
        width = len(columns)
        beyond = sorted(index for index, value in cells.items() if index >= width and not _blank(value))
        if beyond:
            errors.append(
                RowError(ref, f"has a value in column {_letters(beyond[0])}, beyond the header's {width} column(s)")
            )
        elif all(_blank(value) for value in cells.values()):
            errors.append(RowError(ref, "row is blank (every cell is empty)", "blank"))
        else:
            check_cells(path, len(data) + 1, width)
            data.append(RawRow(ref, tuple(cells.get(index) for index in range(width))))
    if columns is None:
        raise InputUnreadable(path, "empty", f"sheet {clip(sheet)} is empty (it has no header row)")
    return RawTable(columns, data, errors, date1904=date1904)


def _pick(path: Path, book: _Workbook, wanted: str | None) -> tuple[str, str]:
    """(sheet name, archive name of its part): the named sheet, or the first."""
    if not book.sheets:
        raise _bad(path, "is not a readable workbook: it has no sheets")
    if wanted is None:
        name, ident = book.sheets[0]
    else:
        matches = [s for s in book.sheets if s[0] == wanted] or [s for s in book.sheets if s[0].casefold() == wanted.casefold()]
        if not matches:
            names = ", ".join(clip(s[0], 40) for s in book.sheets[:10])
            raise InputUnreadable(path, "bad_header", f"has no sheet named {clip(wanted)}; it has {names}")
        name, ident = matches[0]
    kind, part = book.parts.get(ident, ("", ""))
    if not part or not kind.endswith("/worksheet"):
        raise _bad(path, f"is not a readable workbook: sheet {clip(name)} is not a worksheet or has no part")
    return name, part


def _open(path: Path) -> zipfile.ZipFile:
    data = sources.read_bytes(path)
    try:
        return zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise _bad(path, "is not an XLSX workbook (it is not a zip archive; an old .xls file must be saved as .xlsx)") from None


def sheet_names(path: Path) -> list[str]:
    """The workbook's sheet names in order (``sources add`` proposes the first)."""
    with _open(path) as zf:
        return [name for name, _ident in _workbook(zf, path).sheets]


def read_xlsx(path: Path, spec: FileSpec) -> RawTable:
    with _open(path) as zf:
        book = _workbook(zf, path)
        sheet, part = _pick(path, book, spec.sheet)
        strings = _shared_strings(zf, path, book)
        return _table(path, sheet, _rows(zf, path, part, strings), book.date1904)
