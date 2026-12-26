"""Test fixtures for the file formats beyond CSV: workbooks and databases built at test time, never committed.

``make_xlsx`` writes a minimal but real .xlsx (a zip of XML parts) with ``zipfile``; ``make_sqlite`` writes a SQLite
file with ``sqlite3``. Both take plain Python values, and options for the hostile shapes the tests need (a DOCTYPE, an
oversized part, a workbook that counts dates from 1904).
"""

from __future__ import annotations

import csv
import re
import sqlite3
import zipfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

REPO_ROOT = Path(__file__).resolve().parents[2]
SOURCE_A_CSV = REPO_ROOT / "data" / "day1" / "source_a_dealer.csv"

_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG = "http://schemas.openxmlformats.org/package/2006/relationships"
_CONTROL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f]")


def source_a_records() -> list[dict[str, str]]:
    """The five rows of data/day1/source_a_dealer.csv, every value as the CSV has it (text)."""
    with SOURCE_A_CSV.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def source_a_table() -> list[list[Any]]:
    """The same rows as a table: the header, then one list per row."""
    records = source_a_records()
    header = list(records[0])
    return [header, *([record[name] for name in header] for record in records)]


def letters(index: int) -> str:
    """Column letters of a zero-based column index: 0 is A, 26 is AA."""
    name = ""
    index += 1
    while index:
        index, rest = divmod(index - 1, 26)
        name = chr(65 + rest) + name
    return name


def xml_text(text: str) -> str:
    """Text for an XML element: escaped, and a control character written the way Excel writes it (``_x001B_``)."""
    return _CONTROL.sub(lambda found: f"_x{ord(found.group()):04X}_", escape(text))


def _sheet_xml(rows: Sequence[Sequence[Any]], strings: list[str] | None) -> bytes:
    """One worksheet. A str is a shared string (``strings`` given) or an inline string; an int or float is a number;
    a bool is a boolean; None is an empty cell (left out of the XML)."""
    lines = []
    for number, row in enumerate(rows, 1):
        cells = []
        for column, value in enumerate(row):
            ref = f"{letters(column)}{number}"
            if value is None:
                continue
            if isinstance(value, bool):
                cells.append(f'<c r="{ref}" t="b"><v>{int(value)}</v></c>')
            elif isinstance(value, (int, float)):
                cells.append(f'<c r="{ref}"><v>{value!r}</v></c>')
            elif strings is not None:
                strings.append(str(value))
                cells.append(f'<c r="{ref}" t="s"><v>{len(strings) - 1}</v></c>')
            else:
                cells.append(f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{xml_text(str(value))}</t></is></c>')
        lines.append(f'<row r="{number}">{"".join(cells)}</row>')
    body = "".join(lines)
    return f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><worksheet xmlns="{_MAIN}"><sheetData>{body}</sheetData></worksheet>'.encode()


def make_xlsx(
    path: Path,
    sheets: Mapping[str, Sequence[Sequence[Any]]],
    *,
    inline: bool = False,
    date1904: bool = False,
    doctype: str | None = None,
    parts: Mapping[str, bytes] | None = None,
) -> Path:
    """Write a workbook with the given sheets (name -> rows of values) and return its path.

    ``inline``: strings are written in the cells (inlineStr) and there is no sharedStrings part. ``date1904``: the
    workbook counts date serials from 1904. ``doctype``: this text (a DOCTYPE declaration) is put before the root of
    the first sheet. ``parts``: archive members to add or replace (a name -> bytes).
    """
    strings: list[str] | None = None if inline else []
    members: dict[str, bytes] = {}
    sheet_tags, sheet_rels = [], []
    for number, (name, rows) in enumerate(sheets.items(), 1):
        xml = _sheet_xml(rows, strings)
        if doctype is not None and number == 1:
            xml = xml.replace(b"?>", ("?>" + doctype).encode(), 1)
        members[f"xl/worksheets/sheet{number}.xml"] = xml
        sheet_tags.append(f'<sheet name="{escape(name, {chr(34): "&quot;"})}" sheetId="{number}" r:id="rId{number}"/>')
        sheet_rels.append(
            f'<Relationship Id="rId{number}" Type="{_REL}/worksheet" Target="worksheets/sheet{number}.xml"/>'
        )
    if strings is not None:
        items = "".join(f'<si><t xml:space="preserve">{xml_text(text)}</t></si>' for text in strings)
        members["xl/sharedStrings.xml"] = (
            f'<?xml version="1.0" encoding="UTF-8"?><sst xmlns="{_MAIN}" count="{len(strings)}">{items}</sst>'.encode()
        )
        sheet_rels.append(f'<Relationship Id="rIdS" Type="{_REL}/sharedStrings" Target="sharedStrings.xml"/>')
    pr = '<workbookPr date1904="1"/>' if date1904 else ""
    members["xl/workbook.xml"] = (
        f'<?xml version="1.0" encoding="UTF-8"?><workbook xmlns="{_MAIN}" xmlns:r="{_REL}">{pr}'
        f'<sheets>{"".join(sheet_tags)}</sheets></workbook>'
    ).encode()
    members["xl/_rels/workbook.xml.rels"] = (
        f'<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="{_PKG}">{"".join(sheet_rels)}</Relationships>'
    ).encode()
    members["_rels/.rels"] = (
        f'<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="{_PKG}">'
        f'<Relationship Id="rId1" Type="{_REL}/officeDocument" Target="xl/workbook.xml"/></Relationships>'
    ).encode()
    members["[Content_Types].xml"] = (
        b'<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        b'<Default Extension="xml" ContentType="application/xml"/></Types>'
    )
    members.update(parts or {})
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for member, data in members.items():
            archive.writestr(member, data)
    return path


def make_sqlite(
    path: Path,
    tables: Mapping[str, tuple[Sequence[str], Sequence[Sequence[Any]]]],
    *,
    views: Mapping[str, str] | None = None,
) -> Path:
    """Write a SQLite file: each table is ``name -> (columns, rows)``; each view is ``name -> its SELECT``."""
    conn = sqlite3.connect(path)
    try:
        for name, (columns, rows) in tables.items():
            quoted = ", ".join('"' + column.replace('"', '""') + '"' for column in columns)
            table = '"' + name.replace('"', '""') + '"'
            conn.execute(f"CREATE TABLE {table} ({quoted})")
            marks = ", ".join("?" for _ in columns)
            conn.executemany(f"INSERT INTO {table} VALUES ({marks})", rows)
        for name, select in (views or {}).items():
            conn.execute(f'CREATE VIEW "{name}" AS {select}')
        conn.commit()
    finally:
        conn.close()
    return path
