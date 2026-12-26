"""JSON Lines adapter: one JSON object per line.

A line ends at LF or CR LF only (a U+2028 inside a string is part of the string). A blank line is skipped; a line that is
not valid JSON, or not an object, is quarantined with a reason, and the file stays readable. Row refs are
``<file>:<line>``. See ``records.py`` for how records become cells.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from drivecars import sources
from drivecars.adapters.records import Fault, table_from_records
from drivecars.sources import FileSpec, RawTable


def _refuse_constant(name: str) -> Any:
    raise ValueError(f"{name} is not valid JSON")


def read_jsonl(path: Path, spec: FileSpec) -> RawTable:
    text = sources.read_text(path)
    records: list[tuple[int, Any]] = []
    for number, line in enumerate(text.split("\n"), 1):
        line = line.rstrip("\r")
        if not line.strip():
            continue
        try:
            records.append((number, json.loads(line, parse_constant=_refuse_constant)))
        except RecursionError:
            records.append((number, Fault("is nested too deeply to read as JSON")))
        except ValueError as exc:
            reason = exc.msg if isinstance(exc, json.JSONDecodeError) else str(exc)
            records.append((number, Fault(f"is not valid JSON ({reason})")))
    return table_from_records(path, records)
