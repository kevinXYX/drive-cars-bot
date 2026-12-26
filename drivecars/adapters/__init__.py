"""The file-format adapters beyond csv and tsv, one function per format, chosen by ``format`` in sources.yaml.

Each takes ``(path, spec)`` and returns a ``sources.RawTable`` (header, rows, quarantined rows) or raises
``InputUnreadable``; ``sources.read_table`` picks the function and handles wildcards (``wildcard.py``). A new format is a
new module here and one entry in ``ADAPTERS``. Network sources are not built (the brief bans scraping); this interface
is where one would go.
"""

from __future__ import annotations

from drivecars.adapters.json import read_json
from drivecars.adapters.jsonl import read_jsonl
from drivecars.adapters.sqlite import read_sqlite
from drivecars.adapters.xlsx import read_xlsx

ADAPTERS = {"json": read_json, "jsonl": read_jsonl, "xlsx": read_xlsx, "sqlite": read_sqlite}
