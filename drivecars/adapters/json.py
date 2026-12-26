"""JSON adapter: an array of records, or ``records_path: data.items`` to reach one inside an object.

Each record is an object whose keys are the columns (see ``records.py``). The file is read as UTF-8 text like a CSV
(a BOM is fine; anything else is undecodable). ``NaN`` and ``Infinity``, which are not JSON, are refused, and a
document nested deeper than Python can follow is unreadable, never a crash. A record that is not an object is
quarantined with a reason. Row refs are ``<file>:<n>``, the record's place in the array, counted from 1.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from drivecars import sources
from drivecars.adapters.records import table_from_records
from drivecars.models import InputUnreadable
from drivecars.parse import clip
from drivecars.sources import FileSpec, RawTable

_PATH_DEPTH = 3  # sources add looks this many objects deep for the array of records


def _refuse_constant(name: str) -> Any:
    raise ValueError(f"{name} is not valid JSON")


def load_json(path: Path) -> Any:
    """The parsed document. Raises InputUnreadable: the file's faults, or "undecodable" for text that is not JSON."""
    text = sources.read_text(path)
    try:
        return json.loads(text, parse_constant=_refuse_constant)
    except RecursionError:
        raise InputUnreadable(path, "undecodable", "is nested too deeply to read as JSON") from None
    except ValueError as exc:
        where = f" at line {exc.lineno}" if isinstance(exc, json.JSONDecodeError) else ""
        reason = exc.msg if isinstance(exc, json.JSONDecodeError) else str(exc)
        raise InputUnreadable(path, "undecodable", f"is not valid JSON ({reason}{where})") from None


def _kind(value: Any) -> str:
    if isinstance(value, dict):
        return "an object"
    return "text" if isinstance(value, str) else "a single value"


def records_at(path: Path, data: Any, records_path: str | None) -> list[Any]:
    """The array of records: the document itself, or what ``records_path`` (dotted object keys) points to."""
    node = data
    if records_path:
        for part in records_path.split("."):
            if not isinstance(node, dict) or part not in node:
                raise InputUnreadable(
                    path, "bad_header", f"records_path {clip(records_path)} is not in the file (nothing named {clip(part)})"
                )
            node = node[part]
    if not isinstance(node, list):
        hint = "; set records_path to the array (for example data.items)" if isinstance(node, dict) and not records_path else ""
        raise InputUnreadable(path, "bad_header", f"holds {_kind(node)}, not an array of records{hint}")
    return node


def find_records_path(data: Any) -> str | None:
    """For a document that is an object: the dotted path of the array of records most likely to be the listings (the
    longest array that holds objects, within ``_PATH_DEPTH`` levels; the first one found on a tie). None if there is none."""
    best: tuple[int, str] | None = None
    queue: list[tuple[str, Any, int]] = [("", data, 0)]
    while queue:
        prefix, node, depth = queue.pop(0)
        if not isinstance(node, dict) or depth >= _PATH_DEPTH:
            continue
        for key, value in node.items():
            if not isinstance(key, str) or not key or "." in key:
                continue
            here = f"{prefix}.{key}" if prefix else key
            if isinstance(value, list) and any(isinstance(item, dict) for item in value):
                if best is None or len(value) > best[0]:
                    best = (len(value), here)
            elif isinstance(value, dict):
                queue.append((here, value, depth + 1))
    return best[1] if best else None


def read_json(path: Path, spec: FileSpec) -> RawTable:
    records = records_at(path, load_json(path), spec.records_path)
    return table_from_records(path, enumerate(records, 1))
