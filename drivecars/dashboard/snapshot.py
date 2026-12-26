"""What the dashboard shows, read-only.

Three sources, none of them written to:

* ``state/activity.jsonl``, tailed by byte offset (``ActivityTail``): each poll reads only the bytes appended since the
  last one and keeps the whole lines. From the lines it builds the live view (the current run, its stages, each bot's
  calls in flight, tokens, cost and latency, and the spans of a trace) and answers ``/api/activity?after=<seq>``.
* ``state/drivecars.db``, through ``Store.open_readonly`` (a ``mode=ro`` URI) with a short busy timeout: the queue,
  the deals, the do-not-contact list, the hand-offs and each bot's history. Under WAL a reader sees only committed
  data, so a run in progress does not block it. A database that is locked, unreadable or not there yet gives a
  "busy, showing the last snapshot" state, never an error.
* the files a run leaves (``runs/run_log.jsonl``, ``alerts/*.json``), re-read only when they change.

Nothing here creates a file or a folder, calls a model or makes a request. Every string that came from a file or a
person goes through ``_token`` (a code-made name: plain when it is one safe token), ``_s`` (``show_value``, after a
key-shape is redacted: a name or a short value, quoted when it holds anything odd) or ``_p`` (``safe_text``: prose,
shown as it was written with no quote marks round it), so no value holds a raw line break or control character. The
activity feed's payload strings are the run's own code text, already made safe when it wrote them; they pass
``safe_text`` as the last guard.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import threading
import time
from collections import OrderedDict, deque
from datetime import datetime
from pathlib import Path
from typing import Any

from drivecars.alerts import safe_text
from drivecars.config import ConfigError, Loaded, load_config
from drivecars.exitcodes import EXIT_OK, EXIT_WARNINGS
from drivecars.llm.base import redact
from drivecars.pipeline import PAUSE_FILE, RUN_LOG
from drivecars.report import read_run_log
from drivecars.rules import Policy, show_value, shown_ref
from drivecars.store import Store
from drivecars.words import Words, hand_off_by

SNAPSHOT_VERSION = 1
MAX_ROWS = 200  # every list in the snapshot: the newest this many
MAX_EVENTS_PER_CALL = 500  # one /api/activity answer
BUSY_MESSAGE = "busy, showing the last snapshot"
MAX_BODY_LINES = 30
LINE_CHARS = 300
_HISTORY = 50  # runs in the run history
_TRACE_RUNS = 5  # runs in the trace view
_MAX_SPANS = 400  # spans kept per run
_MAX_ALERTS = 50
_MAX_HANDOFFS = 100
_KEEP_EVENTS = 5000  # events kept in memory for /api/activity
_KEEP_RUNS = 30  # runs kept in the live view
_MAX_BACKLOG = 8_000_000  # a larger file is read from this far from its end
_CHUNK = 4_000_000  # bytes read in one go
_MAX_LINE = 1_000_000  # a line longer than this with no end is dropped
_HEAD_BYTES = 4096  # the first line of the file, kept to notice a replaced file
_ALERT_BYTES = 65_536
_ITEM_ROWS = 20_000  # queue rows read for each bot's approval and fallback rates
_SNAPSHOT_EVERY = 0.1  # seconds: requests closer together share one snapshot
_TOKEN = re.compile(r"[\w.:+@-]+", re.ASCII)
_COUNT_KEYS = 40
_PAYLOAD_DEPTH = 3
_WORD_NAMES = ("request", "requests", "unit", "units", "counterparty", "counterparties")  # a Words' fields

Json = dict[str, Any]


# ---------------------------------------------------------------------------------------------------------
# Safe values
# ---------------------------------------------------------------------------------------------------------


def _s(value: Any, limit: int = 60) -> str:
    """A file or person value: a key shape redacted, then ``show_value`` (one line; quoted when it holds anything odd)."""
    return show_value(None if value is None else redact(str(value)), limit)


def _token(value: Any, limit: int = 80) -> str:
    """A code-made name (a kind, a state, a flag, an id): plain when it is one token of letters, digits and
    ``_ . : + @ -``, which cannot forge a word or a line; anything else goes through ``_s``."""
    text = "" if value is None else redact(str(value))
    return text if len(text) <= limit and _TOKEN.fullmatch(text) else show_value(text, limit)


def _p(value: Any, limit: int = 200) -> str:
    """Prose from a file or a person (a body line, a reason, a note, a message): as it was written, with no quote marks
    put round it. ``safe_text`` redacts a key shape, shows a control character or a backslash escaped and clips to
    ``limit``, so the result is one line of printable characters. The page sets it with ``textContent`` and the JSON
    escapes ``<``, ``>`` and ``&``, so the words can be read but never run."""
    return safe_text("" if value is None else str(value).strip(), limit)


def _opt(value: Any, limit: int = 60, *, token: bool = False, prose: bool = False) -> str | None:
    if value is None:
        return None
    return _token(value, limit) if token else _p(value, limit) if prose else _s(value, limit)


def _int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _num(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return float(value) if value == value and abs(value) != float("inf") else 0.0


def _obj(text: Any) -> Json:
    try:
        value = json.loads(text) if isinstance(text, str) else None
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _lines(text: Any) -> tuple[list[str], bool]:
    """A body as at most ``MAX_BODY_LINES`` safe lines, and whether lines were left out."""
    lines = ("" if text is None else str(text)).splitlines()
    return [_p(line, LINE_CHARS) for line in lines[:MAX_BODY_LINES]], len(lines) > MAX_BODY_LINES


def _plain(value: Any, depth: int = 0) -> Any:
    """An activity payload value as safe JSON: strings through ``safe_text``, containers cut."""
    if isinstance(value, str):
        return safe_text(value, 400)
    if isinstance(value, bool) or value is None or isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if value == value and abs(value) != float("inf") else None
    if depth >= _PAYLOAD_DEPTH:
        return None
    if isinstance(value, list):
        return [_plain(item, depth + 1) for item in value[:20]]
    if isinstance(value, dict):
        return {safe_text(key, 60): _plain(item, depth + 1) for key, item in list(value.items())[:40]}
    return safe_text(value, 100)


def clean_event(event: Json) -> Json:
    """One activity event as the API gives it: ids as tokens, every payload string through ``safe_text``."""
    return {
        "seq": _int(event.get("seq")),
        "ts": safe_text(event.get("ts"), 40),
        "run_id": _token(event.get("run_id")),
        "trace_id": _token(event.get("trace_id"), 40),
        "span_id": _token(event.get("span_id"), 40),
        "parent_span_id": _opt(event.get("parent_span_id"), 40, token=True),
        "type": _token(event.get("type"), 40),
        "payload": _plain(event.get("payload")) if isinstance(event.get("payload"), dict) else {},
    }


def _when(text: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(text) if isinstance(text, str) else None
    except ValueError:
        return None


def _ms_between(start: Any, end: Any) -> int | None:
    a, b = _when(start), _when(end)
    if a is None or b is None:
        return None
    try:
        return max(int(round((b - a).total_seconds() * 1000)), 0)
    except TypeError:  # one with a zone and one without
        return None


# ---------------------------------------------------------------------------------------------------------
# The activity stream, tailed
# ---------------------------------------------------------------------------------------------------------


def _new_agg() -> Json:
    return {"calls": 0, "failed": 0, "cached": 0, "input_tokens": 0, "output_tokens": 0, "cache_write_tokens": 0,
            "cache_read_tokens": 0, "cost_usd": 0.0, "latency_ms_total": 0, "last_latency_ms": None}  # fmt: skip


class ActivityTail:
    """``state/activity.jsonl`` read by byte offset. ``poll`` reads only the whole lines appended since the last
    poll (a half-written last line waits for its end), so a second's poll costs a ``stat`` when nothing happened.
    A file that is shorter than the offset, or whose first line changed, was replaced (a reset): the tail starts over.
    A file larger than ``max_backlog`` is read from that far before its end, at a line start."""

    def __init__(self, path: Path, *, max_backlog: int = _MAX_BACKLOG, keep: int = _KEEP_EVENTS) -> None:
        self.path = Path(path)
        self.max_backlog = max_backlog
        self.bytes_read = 0  # whole lines consumed since the tail started (a reset does not clear it)
        self.last_seq = 0
        self._keep = keep
        self._lock = threading.RLock()
        self._generation = 0  # how many times the tail has started over (see ``stream``)
        self._reset()

    def _reset(self) -> None:
        self._generation += 1
        self.offset = 0
        self._head = b""
        self._events: deque[Json] = deque(maxlen=self._keep)
        self.last_seq = 0
        self.runs: OrderedDict[str, Json] = OrderedDict()
        self._spans: dict[tuple[str, str], Json] = {}
        self._inflight: dict[tuple[str, str], Json] = {}
        self.bot_last: dict[str, Json] = {}

    # -- reading ----------------------------------------------------------------------------------------

    def poll(self) -> None:
        with self._lock:
            for _ in range(8):  # a backlog is read in chunks; a busy writer cannot keep this loop going for long
                if not self._read_once():
                    return

    def _read_once(self) -> bool:
        try:
            size = self.path.stat().st_size
        except OSError:
            if self.offset or self._events:
                self._reset()
            return False
        if size < self.offset:
            self._reset()
        if size == self.offset:
            return False
        try:
            with self.path.open("rb") as handle:
                if self.offset and handle.read(len(self._head)) != self._head:
                    self._reset()  # the first line changed: a new file
                start, skip_first = self.offset, False
                if start == 0:
                    handle.seek(0)
                    first = handle.readline(_HEAD_BYTES)
                    self._head = first if first.endswith(b"\n") else b""
                    if size > self.max_backlog:
                        start, skip_first = size - self.max_backlog, True
                handle.seek(start)
                data = handle.read(min(size - start, _CHUNK))
        except OSError:
            return False
        end = data.rfind(b"\n")
        if end < 0:
            if len(data) > _MAX_LINE:  # a line with no end that long is damage: step over it
                self.offset = start + len(data)
                return True
            return False
        block = data[: end + 1]
        self.offset = start + len(block)
        self.bytes_read += len(block)
        if skip_first:
            block = block[block.find(b"\n") + 1 :]  # the cut line at the start of a huge file's tail
        for raw in block.split(b"\n"):
            if raw.strip():
                self._take(raw)
        return self.offset < size

    def _take(self, raw: bytes) -> None:
        try:
            event = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            return  # a line a crash left half written, or damage
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            return
        seq = event.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool):
            return
        if not isinstance(event.get("payload"), dict):
            event["payload"] = {}
        self._events.append(event)
        self.last_seq = max(self.last_seq, seq)
        self._ingest(event)

    # -- what a client asks ----------------------------------------------------------------------------

    def events_after(self, after: int, limit: int = MAX_EVENTS_PER_CALL) -> tuple[list[Json], bool]:
        """The kept events with a seq above ``after`` (at most ``limit``, in file order), and whether more follow."""
        with self._lock:
            found: list[Json] = []
            more = False
            for event in self._events:
                if event["seq"] > after:
                    if len(found) == limit:
                        more = True
                        break
                    found.append(event)
            return found, more

    @property
    def first_seq(self) -> int:
        with self._lock:
            return int(self._events[0]["seq"]) if self._events else 0

    @property
    def stream(self) -> str:
        """The name of the log being tailed: a hash of its first line and of how many times the tail has started over.
        A client that was following another name was reading a log that has since been replaced (a reset), and its
        seq means nothing now. Empty while the log has no complete first line (or no file)."""
        with self._lock:
            if not self._head:
                return ""
            return hashlib.sha256(self._head + b"\0" + str(self._generation).encode("ascii")).hexdigest()[:16]

    def read(self, after: int, stream: str | None, limit: int = MAX_EVENTS_PER_CALL) -> Json:
        """One answer for ``/api/activity``, taken under one lock so a reset cannot fall between its parts: the events
        above ``after``, or every kept event when ``stream`` names another log than this one (``reset`` is then true:
        the client starts its feed again), with where the log has got to."""
        with self._lock:
            self.poll()
            current = self.stream
            reset = stream is not None and stream != current
            events, more = self.events_after(0 if reset else after, limit)
            return {"events": events, "last_seq": self.last_seq, "first_seq": self.first_seq, "more": more,
                    "stream": current, "reset": reset}  # fmt: skip

    # -- the live view -----------------------------------------------------------------------------------

    def _run(self, run_id: str, ts: Any) -> Json:
        run = self.runs.get(run_id)
        if run is None:  # the start is before what was read: a stub, filled in as events arrive
            run = self._new_run(run_id, ts)
            self._store_run(run_id, run)
        return run

    @staticmethod
    def _new_run(run_id: str, ts: Any) -> Json:
        return {"run_id": run_id, "trace_id": None, "label": None, "run_date": None, "backend": None, "dry_run": False,
                "started": ts, "finished": None, "state": "running", "exit_code": None, "status": None, "committed": None,
                "stage": None, "stages": [], "spans": [], "span_overflow": 0, "bots": {}, "decisions": 0, "outcomes": {},
                "queued": 0, "alerts": [], "calls": 0, "failed_calls": 0}  # fmt: skip

    def _store_run(self, run_id: str, run: Json) -> None:
        self.runs[run_id] = run
        self.runs.move_to_end(run_id)
        while len(self.runs) > _KEEP_RUNS:
            old, _gone = self.runs.popitem(last=False)
            for key in [k for k in self._spans if k[0] == old]:
                del self._spans[key]

    def _span(self, run: Json, span_id: Any, parent: Any, kind: str, name: Any, ts: Any, **extra: Any) -> None:
        if len(run["spans"]) >= _MAX_SPANS:
            run["span_overflow"] += 1
            return
        span = {"span": span_id, "parent": parent, "kind": kind, "name": name, "start": ts, "end": None, "ok": None, **extra}
        run["spans"].append(span)
        self._spans[(run["run_id"], str(span_id))] = span

    def _close_span(self, run: Json, span_id: Any, ts: Any, ok: bool | None) -> None:
        span = self._spans.get((run["run_id"], str(span_id)))
        if span is not None:
            span["end"], span["ok"] = ts, ok

    def _ingest(self, event: Json) -> None:
        kind, ts, payload = event["type"], event.get("ts"), event["payload"]
        run_id = str(event.get("run_id"))
        if kind == "run_started":
            for old in self.runs.values():  # one run at a time: an earlier one with no end was cut off
                if old["state"] == "running":
                    self._interrupt(old)
            run = self._new_run(run_id, ts)
            self._store_run(run_id, run)
            run.update(trace_id=event.get("trace_id"), label=payload.get("label"), run_date=payload.get("run_date"),
                       backend=payload.get("backend"), dry_run=payload.get("dry_run") is True)  # fmt: skip
            self._span(run, event.get("span_id"), None, "run", run_id, ts)
            return
        run = self._run(run_id, ts)
        if run["state"] == "interrupted":  # another run's start cut it off, yet here it is again: that start was refused
            run["state"] = "running"
            self.runs.move_to_end(run_id)  # it is the latest run again, not the refused one that came after it
        run["last_ts"] = ts
        span, parent = event.get("span_id"), event.get("parent_span_id")
        if kind == "stage_started":
            name = payload.get("stage")
            run["stage"] = name
            run["stages"].append({"name": name, "state": "running", "started": ts, "finished": None})
            self._span(run, span, parent, "stage", name, ts)
        elif kind == "stage_finished":
            name = payload.get("stage")
            for stage in reversed(run["stages"]):
                if stage["name"] == name and stage["state"] == "running":
                    stage["state"], stage["finished"] = ("done" if payload.get("ok") is not False else "failed"), ts
                    break
            if run["stage"] == name:
                run["stage"] = None
            self._close_span(run, span, ts, payload.get("ok") is not False)
        elif kind == "bot_call_started":
            call = {"bot": payload.get("bot"), "responsibility": payload.get("responsibility"),
                    "backend": payload.get("backend"), "effort": payload.get("effort"),
                    "model_requested": payload.get("gen_ai.request.model")}  # fmt: skip
            self._inflight[(run_id, str(payload.get("call_id")))] = call
            self._span(run, span, parent, "call", payload.get("bot"), ts, model=payload.get("gen_ai.request.model"),
                       backend=payload.get("backend"))  # fmt: skip
        elif kind == "bot_call_finished":
            self._finish_call(run, run_id, span, ts, payload)
        elif kind == "decision":
            run["decisions"] += 1
            outcome = str(payload.get("outcome"))
            if outcome in run["outcomes"] or len(run["outcomes"]) < _COUNT_KEYS:
                run["outcomes"][outcome] = run["outcomes"].get(outcome, 0) + 1
        elif kind == "queue_item":
            run["queued"] += 1
        elif kind == "alert":
            if len(run["alerts"]) < 10:
                run["alerts"].append(payload.get("kind"))
        elif kind == "run_finished":
            run.update(state="finished", finished=ts, exit_code=payload.get("exit_code"), status=payload.get("status"),
                       committed=payload.get("committed"), stage=None)  # fmt: skip
            self._interrupt(run, state="finished")
            self._close_span(run, event.get("span_id"), ts, payload.get("exit_code") in (EXIT_OK, EXIT_WARNINGS))

    def _interrupt(self, run: Json, state: str = "interrupted") -> None:
        """The run is over (or was cut off): its calls in flight can never finish."""
        if run["state"] == "running":
            run["state"] = state
        for key in [k for k in self._inflight if k[0] == run["run_id"]]:
            del self._inflight[key]

    def _finish_call(self, run: Json, run_id: str, span: Any, ts: Any, p: Json) -> None:
        call = self._inflight.pop((run_id, str(p.get("call_id"))), {})
        bot = str(p.get("bot") or call.get("bot") or "?")
        agg = run["bots"].setdefault(bot, _new_agg())
        ok = p.get("ok") is True
        agg["calls"] += 1
        agg["failed"] += 0 if ok else 1
        agg["cached"] += 1 if p.get("cached") is True else 0
        agg["input_tokens"] += _int(p.get("gen_ai.usage.input_tokens"))
        agg["output_tokens"] += _int(p.get("gen_ai.usage.output_tokens"))
        agg["cache_write_tokens"] += _int(p.get("cache_write_tokens"))
        agg["cache_read_tokens"] += _int(p.get("cache_read_tokens"))
        agg["cost_usd"] += _num(p.get("cost_usd"))
        latency = _int(p.get("latency_ms"))
        agg["latency_ms_total"] += latency
        agg["last_latency_ms"] = latency
        run["calls"] += 1
        run["failed_calls"] += 0 if ok else 1
        # The model as the run wrote it: the fake backend says "fake", a replay says "replay of <model>".
        model = p.get("gen_ai.response.model") or p.get("gen_ai.request.model") or call.get("model_requested")
        self.bot_last[bot] = {"backend": p.get("backend") or call.get("backend"), "model": model,
                              "effort": p.get("effort") if "effort" in p else call.get("effort"), "ok": ok, "ts": ts,
                              "run_id": run_id}  # fmt: skip
        self._close_span(run, span, ts, ok)
        spans = self._spans.get((run_id, str(span)))
        if spans is not None:
            spans["model"] = model

    # -- views for the snapshot --------------------------------------------------------------------------

    def current_run(self) -> Json | None:
        """The run being shown: the latest one still going, else the latest."""
        with self._lock:
            runs = list(self.runs.values())
            going = [run for run in runs if run["state"] == "running"]
            return (going or runs or [None])[-1]  # type: ignore[list-item]  # [None] stands for no run; the signature allows it

    def in_flight(self) -> dict[str, list[Json]]:
        with self._lock:
            found: dict[str, list[Json]] = {}
            for call in self._inflight.values():
                found.setdefault(str(call.get("bot")), []).append(dict(call))
            return found

    def last_calls(self) -> dict[str, Json]:
        with self._lock:
            return {name: dict(call) for name, call in self.bot_last.items()}

    def recent_runs(self, count: int) -> list[Json]:
        with self._lock:
            return list(self.runs.values())[-count:][::-1]


# ---------------------------------------------------------------------------------------------------------
# The database, read once per snapshot
# ---------------------------------------------------------------------------------------------------------


def _read_database(conn: sqlite3.Connection, words: Words, policy: Policy) -> Json:
    """Everything the page takes from the database, in one read snapshot. Raises ``sqlite3.Error`` when it cannot."""
    conn.execute("BEGIN")
    try:
        return _read_tables(conn, words, policy)
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")


def _queue_item(row: sqlite3.Row, words: Words) -> Json:
    meta = _obj(row["meta_json"])
    provenance: Any = meta.get("provenance") if isinstance(meta.get("provenance"), dict) else {}
    flags = meta.get("flags")
    body, cut = _lines(row["body"])
    return {
        "item_id": _token(row["item_id"], 20),
        "kind": _token(words.label(row["kind"]), 30),
        "state": _token(row["state"], 20),
        "request": _opt(row["request_id"], 40, token=True),
        "approver": _opt(row["approver"], 40),
        "recipient": _opt(row["recipient"], 60),
        "listing": _opt(row["target_item_id"], 40, token=True),
        "unit": _opt(row["unit_key"], 40, token=True),
        "flags": [_token(words.label(str(flag)), 40) for flag in flags[:12]] if isinstance(flags, list) else [],
        "bot": _opt(provenance.get("bot"), 40, token=True),
        "written_by": hand_off_by(provenance, lambda name: _token(name, 40), is_hand_off=row["kind"] == "handoff"),
        "model": _opt(provenance.get("model_used"), 60, token=True),
        "effort": _opt(provenance.get("effort"), 20, token=True),
        "cached": provenance.get("cached") is True,
        "fallback": provenance.get("fallback_used") is True,
        "edited": bool(row["edited"]),
        "created_run": _opt(row["created_run"], 80, token=True),
        "decided_by": _opt(row["decided_by"], 64),
        "body": body,
        "body_truncated": cut,
    }


_QUEUE_COLUMNS = ("item_no, item_id, kind, state, request_id, recipient, approver, target_item_id, unit_key, body, "
                  "body_original IS NOT NULL AS edited, meta_json, created_run, decided_by")  # fmt: skip


def _criteria(value: Any) -> Json:
    out: Json = {}
    for key, item in list(_obj(value).items())[:20]:
        if isinstance(item, str):  # a written value ("XLT 4x4 (diesel)"): shown as written, like the other prose
            shown: Any = _p(item, 80)
        elif isinstance(item, bool) or not isinstance(item, (int, float)):
            shown = _s(item, 80)
        elif isinstance(item, float) and not math.isfinite(item):
            shown = "invalid: not a finite number"  # this field's error state: the answer never carries NaN or Infinity
        else:
            shown = item
        out[_token(key, 40)] = shown
    return out


def _dnc_entry(row: sqlite3.Row, policy: Policy) -> Json:
    """One do-not-contact row. A listing id a flag matched shows as its stand-in (``rules.shown_ref``) in the key, the
    listing and the note alike, as in every other output; the state keeps the id itself."""
    listing, key, note = row["item_id"], str(row["key"]), row["note"]
    if isinstance(listing, str) and listing and (shown := shown_ref(listing, policy)) != listing:
        key, listing = key.replace(listing, shown), shown
        note = note.replace(row["item_id"], shown) if isinstance(note, str) else note
    return {"key": _token(key, 60), "kind": _token(row["kind"], 20), "listing": _opt(listing, 40, token=True),
            "note": _opt(note, 120, prose=True), "logged_at": _opt(row["logged_at"], 40, token=True),
            "origin": _token(row["origin"], 20)}  # fmt: skip


def _read_tables(conn: sqlite3.Connection, words: Words, policy: Policy) -> Json:
    counts = {str(state): int(n) for state, n in conn.execute("SELECT state, COUNT(*) FROM queue GROUP BY state")}
    queue_counts = {state: counts.get(state, 0) for state in ("pending", "approved", "rejected", "withdrawn")}
    by_kind = {_token(words.label(kind), 30): int(n) for kind, n in conn.execute(
        "SELECT kind, COUNT(*) FROM queue WHERE state = 'pending' GROUP BY kind ORDER BY kind")}  # fmt: skip
    pending_rows = conn.execute(
        f"SELECT {_QUEUE_COLUMNS} FROM queue WHERE state = 'pending' ORDER BY item_no DESC LIMIT ?", (MAX_ROWS,)
    ).fetchall()
    handoff_rows = conn.execute(
        f"SELECT {_QUEUE_COLUMNS} FROM queue WHERE kind = 'handoff' ORDER BY item_no DESC LIMIT ?", (_MAX_HANDOFFS,)
    ).fetchall()
    outbox = int(conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0])
    handoff_total = int(conn.execute("SELECT COUNT(*) FROM queue WHERE kind = 'handoff'").fetchone()[0])

    pending_per_deal = {str(deal): int(n) for deal, n in conn.execute(
        "SELECT request_id, COUNT(*) FROM queue WHERE state = 'pending' AND request_id IS NOT NULL GROUP BY request_id")}  # fmt: skip
    shortlists: dict[str, list[Json]] = {}
    withdrawn: dict[str, int] = {}
    for row in conn.execute("SELECT request_id, unit_key, rank, reason, state FROM shortlist ORDER BY request_id, rank, unit_key LIMIT 4000"):
        deal = str(row["request_id"])
        if row["state"] != "current":
            withdrawn[deal] = withdrawn.get(deal, 0) + 1
        elif len(shortlists.setdefault(deal, [])) < 10:
            shortlists[deal].append({"rank": _int(row["rank"]), "unit": _token(row["unit_key"], 40),
                                     "reason": _p(row["reason"], 200)})  # fmt: skip
    deal_total = int(conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0])
    deal_rows = conn.execute(
        "SELECT request_id, pipeline, stage, status, customer, owner, criteria_json, notes, opened_run, updated_run "
        "FROM requests ORDER BY rowid DESC LIMIT ?", (MAX_ROWS,)
    ).fetchall()[::-1]  # fmt: skip
    requests = [{
        "request": _token(row["request_id"], 40), "pipeline": _opt(row["pipeline"], 40), "stage": _opt(row["stage"], 40),
        "status": _token(row["status"], 30), "customer": _opt(row["customer"], 60), "owner": _opt(row["owner"], 60),
        "criteria": _criteria(row["criteria_json"]), "notes": _opt(row["notes"], 200, prose=True),
        "shortlist": shortlists.get(str(row["request_id"]), []), "withdrawn": withdrawn.get(str(row["request_id"]), 0),
        "pending": pending_per_deal.get(str(row["request_id"]), 0),
        "opened_run": _opt(row["opened_run"], 80, token=True), "updated_run": _opt(row["updated_run"], 80, token=True),
    } for row in deal_rows]  # fmt: skip

    dnc_total = int(conn.execute("SELECT COUNT(*) FROM dnc").fetchone()[0])
    dnc = [_dnc_entry(row, policy)
           for row in conn.execute('SELECT "key", kind, item_id, note, logged_at, origin FROM dnc ORDER BY rowid DESC LIMIT ?', (MAX_ROWS,))]  # fmt: skip

    history: dict[str, Json] = {}
    for row in conn.execute(
        "SELECT bot, COUNT(*) AS calls, SUM(CASE WHEN ok THEN 0 ELSE 1 END) AS failed, SUM(COALESCE(cached, 0)) AS cached, "
        "SUM(COALESCE(input_tokens, 0)) AS input_tokens, SUM(COALESCE(output_tokens, 0)) AS output_tokens, "
        "SUM(COALESCE(cache_write_tokens, 0)) AS cache_write_tokens, SUM(COALESCE(cache_read_tokens, 0)) AS cache_read_tokens, "
        "SUM(COALESCE(cost_usd, 0)) AS cost_usd, AVG(latency_ms) AS avg_latency_ms FROM llm_calls GROUP BY bot"
    ):
        history[str(row["bot"])] = {
            "calls": _int(row["calls"]), "failed": _int(row["failed"]), "cached": _int(row["cached"]),
            "input_tokens": _int(row["input_tokens"]), "output_tokens": _int(row["output_tokens"]),
            "cache_write_tokens": _int(row["cache_write_tokens"]), "cache_read_tokens": _int(row["cache_read_tokens"]),
            "cost_usd": round(_num(row["cost_usd"]), 6),
            "avg_latency_ms": None if row["avg_latency_ms"] is None else int(round(_num(row["avg_latency_ms"]))),
        }  # fmt: skip

    items: dict[str, Json] = {}  # per bot: queued items, items on fallback text, items decided and approved
    for meta_json, state in conn.execute("SELECT meta_json, state FROM queue ORDER BY item_no DESC LIMIT ?", (_ITEM_ROWS,)):
        provenance: Any = _obj(meta_json).get("provenance")
        bot = provenance.get("bot") if isinstance(provenance, dict) else None
        if not isinstance(bot, str) or bot == "code":
            continue
        entry = items.setdefault(bot, {"items": 0, "fallback": 0, "approved": 0, "decided": 0})
        entry["items"] += 1
        entry["fallback"] += 1 if provenance.get("fallback_used") is True else 0
        entry["approved"] += 1 if state == "approved" else 0
        entry["decided"] += 1 if state in ("approved", "rejected") else 0

    runs = [{"run_id": _token(row["run_id"]), "label": _opt(row["label"], 40), "run_date": _opt(row["run_date"], 12, token=True),
             "backend": _opt(row["backend"], 30, token=True), "status": _opt(row["status"], 30, token=True),
             "exit_code": row["exit_code"] if isinstance(row["exit_code"], int) else None, "committed": True,
             "dry_run": bool(row["dry_run"]), "started_at": _opt(row["started_at"], 40, token=True),
             "finished_at": _opt(row["finished_at"], 40, token=True), "cost_usd": round(_num(row["cost_usd"]), 6),
             "bot_calls": _int(_obj(row["counts_json"]).get("bot_calls")), "queued": _int(_obj(row["counts_json"]).get("queued"))}
            for row in conn.execute(
                "SELECT run_id, label, run_date, backend, status, exit_code, dry_run, started_at, finished_at, cost_usd, counts_json "
                "FROM runs ORDER BY started_at DESC, run_id DESC LIMIT ?", (_HISTORY,))]  # fmt: skip

    return {
        "queue": {
            "counts": queue_counts, "pending_by_kind": by_kind, "outbox": outbox, "total_pending": queue_counts["pending"],
            "truncated": queue_counts["pending"] > len(pending_rows),
            "pending": [_queue_item(row, words) for row in pending_rows[::-1]],
        },  # fmt: skip
        "requests": requests, "dnc": dnc, "handoffs": [_queue_item(row, words) for row in handoff_rows],
        "totals": {"requests": deal_total, "dnc": dnc_total, "handoffs": handoff_total},
        "history": history, "items": items, "runs": runs,
    }


def _empty_database() -> Json:
    return {
        "queue": {"counts": {"pending": 0, "approved": 0, "rejected": 0, "withdrawn": 0}, "pending_by_kind": {},
                  "outbox": 0, "total_pending": 0, "truncated": False, "pending": []},  # fmt: skip
        "requests": [], "dnc": [], "handoffs": [], "totals": {"requests": 0, "dnc": 0, "handoffs": 0},
        "history": {}, "items": {}, "runs": [],
    }


# ---------------------------------------------------------------------------------------------------------
# The snapshot
# ---------------------------------------------------------------------------------------------------------


def _rate(part: int, whole: int) -> float | None:
    return round(part / whole, 4) if whole else None


class Snapshotter:
    """Builds ``/api/snapshot`` and ``/api/activity``. Reads only; thread-safe (the server answers in threads)."""

    def __init__(self, root: Path, loaded: Loaded) -> None:
        self.root = Path(root)
        self._loaded = loaded
        self._words = Words.from_pack(loaded.pack)
        self._policy = Policy.from_loaded(loaded)  # for a flagged listing id's stand-in (rules.shown_ref)
        self._config_ok: tuple[bool, str | None] = (True, None)
        self._config_sig = self._signature(loaded)
        self.tail = ActivityTail(self.root / loaded.app.paths.activity)
        self._lock = threading.Lock()
        self._built = 0.0
        self._last: Json | None = None
        self._database: Json | None = None  # the last database part that was read whole
        self._run_log: tuple[tuple[int, int], list[Json]] | None = None
        self._alerts: dict[str, tuple[tuple[int, int], Json]] = {}

    # -- config -----------------------------------------------------------------------------------------

    def _signature(self, loaded: Loaded) -> tuple[Any, ...]:
        files = [self.root / "config" / "drivecars.yaml", *sorted((self.root / loaded.app.paths.bots).glob("*.md"))]
        sig: list[Any] = []
        for path in files:
            try:
                info = path.stat()
                sig.append((path.name, info.st_mtime_ns, info.st_size))
            except OSError:
                sig.append((path.name, None, None))
        return tuple(sig)

    def _refresh_config(self) -> None:
        """The bots shown come from the config, re-read when drivecars.yaml or a bot file changes. A config that no
        longer loads keeps the last good one and says so."""
        sig = self._signature(self._loaded)
        if sig == self._config_sig:
            return
        self._config_sig = sig
        try:
            self._loaded = load_config(self.root)
            self._words = Words.from_pack(self._loaded.pack)
            self._policy = Policy.from_loaded(self._loaded)
            self._config_ok = (True, None)
        except ConfigError as exc:
            first = exc.lines[0] if getattr(exc, "lines", None) else "the config does not load"
            self._config_ok = (False, f"config changed and does not load, showing the last good one: {_p(first, 160)}")
        except Exception:  # noqa: BLE001 - never a 500 for a config being edited
            self._config_ok = (False, "config changed and cannot be read, showing the last good one")

    # -- the files -------------------------------------------------------------------------------------

    def _run_records(self) -> list[Json]:
        path = self.root / self._loaded.app.paths.runs / RUN_LOG
        try:
            info = path.stat()
        except OSError:
            self._run_log = None
            return []
        sig = (info.st_mtime_ns, info.st_size)
        if self._run_log is None or self._run_log[0] != sig:
            self._run_log = (sig, read_run_log(path))
        return self._run_log[1]

    def _alert_records(self) -> list[Json]:
        folder = self.root / self._loaded.app.paths.alerts
        try:
            names = sorted((p.name for p in folder.iterdir() if p.suffix == ".json"), reverse=True)[:_MAX_ALERTS]
        except OSError:
            self._alerts = {}
            return []
        found: list[Json] = []
        kept: dict[str, tuple[tuple[int, int], Json]] = {}
        for name in names:
            try:
                info = (folder / name).stat()
            except OSError:
                continue
            sig = (info.st_mtime_ns, info.st_size)
            cached = self._alerts.get(name)
            if cached is not None and cached[0] == sig:
                record = cached[1]
            elif 0 < info.st_size <= _ALERT_BYTES:  # a 0-byte file is an alert still being written
                try:
                    data = json.loads((folder / name).read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if not isinstance(data, dict):
                    continue
                record = self._alert(name, data)
            else:
                continue
            kept[name] = (sig, record)
            found.append(record)
        self._alerts = kept
        return found

    @staticmethod
    def _alert(name: str, data: Json) -> Json:
        def many(key: str) -> list[str]:
            value = data.get(key)
            return [_p(item, 160) for item in value[:5]] if isinstance(value, list) else []

        exit_code = data.get("exit_code")
        return {
            "file": _token(name, 120), "kind": _token(data.get("kind"), 40), "severity": _token(data.get("severity"), 20),
            "run": _token(data.get("run"), 80), "written_at": _token(data.get("written_at"), 40),
            "message": _p(data.get("message"), 300), "state_changed": data.get("state_changed") is True,
            "drafts_created": _int(data.get("drafts_created")), "exit_code": exit_code if isinstance(exit_code, int) else None,
            "next_step": _p(data.get("next_step"), 300), "files": many("files"), "details": many("details"),
        }  # fmt: skip

    def _database_part(self) -> tuple[Json, Json]:
        """(the database part, its state): fresh when it can be read, else the last one read and a busy/error state."""
        path = self.root / self._loaded.app.paths.state
        if not path.is_file():  # never created here: a workspace with no run yet is simply empty
            self._database = None
            return _empty_database(), {"state": "missing", "message": "no run has written the state store yet"}
        try:
            conn = Store.open_readonly(path)
        except (OSError, sqlite3.Error) as exc:
            return self._unreadable(exc)
        try:
            conn.execute("PRAGMA busy_timeout = 300")  # a lock is a state to show, not a wait
            part = _read_database(conn, self._words, self._policy)
        except sqlite3.Error as exc:
            return self._unreadable(exc)
        finally:
            conn.close()
        self._database = part
        return part, {"state": "ok", "message": None}

    def _unreadable(self, exc: Exception) -> tuple[Json, Json]:
        text = str(exc).lower()
        busy = isinstance(exc, sqlite3.OperationalError) and any(w in text for w in ("locked", "busy", "no such table", "unable to open"))
        state = {"state": "busy" if busy else "error", "message": BUSY_MESSAGE if busy else
                 f"the state store cannot be read ({_s(type(exc).__name__, 40)}), showing the last snapshot"}  # fmt: skip
        return (self._database if self._database is not None else _empty_database()), state

    # -- the snapshot ------------------------------------------------------------------------------------

    def snapshot(self) -> Json:
        with self._lock:
            now = time.monotonic()
            if self._last is not None and now - self._built < _SNAPSHOT_EVERY:
                return self._last
            self.tail.poll()
            self._refresh_config()
            part, db_state = self._database_part()
            records = self._run_records()
            snap = self._build(part, db_state, records)
            self._last, self._built = snap, time.monotonic()
            return snap

    def activity(self, after: int, stream: str | None = None) -> Json:
        answer = self.tail.read(after, stream, MAX_EVENTS_PER_CALL)
        return {**answer, "events": [clean_event(event) for event in answer["events"]]}

    def _pack(self) -> Json:
        """The pack's title and its words for the things the page names (request, unit, ...): the page puts them in its
        headings, so it holds no business word of its own."""
        pack = self._loaded.pack
        words = Words.from_pack(pack)
        return {"title": _s(pack.title, 60), "words": {name: _s(getattr(words, name), 40) for name in _WORD_NAMES}}

    def _build(self, part: Json, db_state: Json, records: list[Json]) -> Json:
        app = self._loaded.app
        state_dir = (self.root / app.paths.state).parent
        paused = app.paused or (self.root / "state" / PAUSE_FILE).exists() or (state_dir / PAUSE_FILE).exists()
        by_id = {str(record.get("run_id")): record for record in records}
        run = self._run_view(by_id, records, part)
        history = self._history(records, part)
        return {
            "version": SNAPSHOT_VERSION,
            "poll_ms": max(app.dashboard.poll_ms, 250),
            "paused": paused,
            "config": {"ok": self._config_ok[0], "message": self._config_ok[1]},
            "db": {**db_state, "totals": part["totals"]},
            "bots": self._bots(part),
            "run": run,
            "queue": part["queue"],
            "pack": self._pack(),
            "requests": part["requests"],
            "dnc": part["dnc"],
            "handoffs": part["handoffs"],
            "alerts": self._alert_records(),
            "runs": history,
            "traces": self._traces(),
            "activity": {"last_seq": self.tail.last_seq, "first_seq": self.tail.first_seq, "file": self.tail.offset > 0,
                         "stream": self.tail.stream},  # fmt: skip
        }

    # -- views ---------------------------------------------------------------------------------------------

    def _counts(self, record: Json | None) -> Json | None:
        counts = record.get("counts") if record is not None else None
        if not isinstance(counts, dict):
            return None
        return {_token(self._words.label(key), 40): value for key, value in list(counts.items())[:_COUNT_KEYS]
                if isinstance(value, int) and not isinstance(value, bool)}  # fmt: skip

    def _run_view(self, by_id: dict[str, Json], records: list[Json], part: Json) -> Json | None:
        live = self.tail.current_run()
        if live is None:
            if records:
                return self._finished_view(records[-1])
            if part["runs"]:
                row = part["runs"][0]
                return {"run_id": row["run_id"], "label": row["label"], "run_date": row["run_date"], "backend": row["backend"],
                        "dry_run": row["dry_run"], "state": "finished", "stage": None, "stages": [], "started": row["started_at"],
                        "finished": row["finished_at"], "exit_code": row["exit_code"], "status": row["status"],
                        "committed": True, "live": None, "final": None, "cost_usd": row["cost_usd"]}  # fmt: skip
            return None
        record = by_id.get(str(live["run_id"]))
        state = "finished" if record is not None and live["state"] == "running" else live["state"]
        exit_code = record.get("exit_code") if record is not None else live["exit_code"]
        status = record.get("status") if record is not None else live["status"]
        committed = record.get("committed") if record is not None else live["committed"]
        stages = [{"name": _token(stage["name"], 40),
                   "state": stage["state"] if state == "running" or stage["state"] != "running" else "failed",
                   "ms": _ms_between(stage["started"], stage["finished"])} for stage in live["stages"]]  # fmt: skip
        return {
            "run_id": _token(live["run_id"]), "label": _opt(live["label"], 40), "run_date": _opt(live["run_date"], 12, token=True),
            "backend": _opt(live["backend"], 30, token=True), "dry_run": live["dry_run"], "state": _token(state, 20),
            "stage": _opt(live["stage"], 40, token=True), "stages": stages, "started": _opt(live["started"], 40, token=True),
            "finished": _opt(live["finished"], 40, token=True),
            "exit_code": exit_code if isinstance(exit_code, int) and not isinstance(exit_code, bool) else None,
            "status": _opt(status, 30, token=True), "committed": committed if isinstance(committed, bool) else None,
            "live": {"decisions": live["decisions"], "queued": live["queued"], "bot_calls": live["calls"],
                     "failed_calls": live["failed_calls"], "alerts": [_token(kind, 40) for kind in live["alerts"]],
                     "outcomes": {_token(key, 20): n for key, n in live["outcomes"].items()}},  # fmt: skip
            "final": self._counts(record),
            "cost_usd": round(sum(agg["cost_usd"] for agg in live["bots"].values()), 6),
        }

    def _finished_view(self, record: Json) -> Json:
        exit_code = record.get("exit_code")
        return {
            "run_id": _token(record.get("run_id")), "label": _opt(record.get("label"), 40), "run_date": _opt(record.get("run_date"), 12, token=True),
            "backend": _opt(record.get("backend"), 30, token=True), "dry_run": record.get("dry_run") is True, "state": "finished",
            "stage": None, "stages": [], "started": _opt(record.get("started_at"), 40, token=True),
            "finished": _opt(record.get("finished_at"), 40, token=True),
            "exit_code": exit_code if isinstance(exit_code, int) and not isinstance(exit_code, bool) else None,
            "status": _opt(record.get("status"), 30, token=True),
            "committed": record.get("committed") if isinstance(record.get("committed"), bool) else None,
            "live": None, "final": self._counts(record), "cost_usd": round(_num(record.get("cost_usd")), 6),
        }  # fmt: skip

    @staticmethod
    def _history(records: list[Json], part: Json) -> list[Json]:
        if not records:
            return list(part["runs"])
        out = []
        for record in records[-_HISTORY:][::-1]:
            counts: Any = record.get("counts") if isinstance(record.get("counts"), dict) else {}
            exit_code = record.get("exit_code")
            out.append({
                "run_id": _token(record.get("run_id")), "label": _opt(record.get("label"), 40),
                "run_date": _opt(record.get("run_date"), 12, token=True), "backend": _opt(record.get("backend"), 30, token=True),
                "status": _opt(record.get("status"), 30, token=True),
                "exit_code": exit_code if isinstance(exit_code, int) and not isinstance(exit_code, bool) else None,
                "committed": record.get("committed") if isinstance(record.get("committed"), bool) else None,
                "dry_run": record.get("dry_run") is True, "started_at": _opt(record.get("started_at"), 40, token=True),
                "finished_at": _opt(record.get("finished_at"), 40, token=True), "cost_usd": round(_num(record.get("cost_usd")), 6),
                "bot_calls": _int(counts.get("bot_calls")), "queued": _int(counts.get("queued")),
            })  # fmt: skip
        return out

    def _bots(self, part: Json) -> list[Json]:
        live = self.tail.current_run()
        this = live["bots"] if live is not None else {}  # the run being shown is the live one whenever there is one
        last, flying = self.tail.last_calls(), self.tail.in_flight()
        wired: dict[str, list[str]] = {}
        pipeline = self._loaded.app.pipeline
        for role in ("rank", "write", "triage", "map"):
            wired.setdefault(getattr(pipeline, role), []).append(role)
        for name in pipeline.review:
            wired.setdefault(name, []).append("review")
        out = []
        for name in sorted(self._loaded.bots):
            meta = self._loaded.bots[name].meta
            agg = this.get(name) or _new_agg()
            history = part["history"].get(name) or {"calls": 0, "failed": 0, "cached": 0, "input_tokens": 0, "output_tokens": 0,
                                                    "cache_write_tokens": 0, "cache_read_tokens": 0, "cost_usd": 0.0,
                                                    "avg_latency_ms": None}  # fmt: skip
            queued = part["items"].get(name) or {"items": 0, "fallback": 0, "approved": 0, "decided": 0}
            calls = last.get(name)
            going = flying.get(name, [])
            status = "running" if going else "failed" if calls is not None and not calls["ok"] else "idle"
            out.append({
                "name": _token(name, 40), "responsibility": _token(meta.responsibility, 20), "description": _p(meta.description, 200),
                "enabled": bool(meta.enabled), "wired": [_token(role, 20) for role in wired.get(name, [])],
                "configured": {"model": _token(meta.model, 60), "effort": _opt(meta.effort, 20, token=True),
                               "backend": _opt(meta.backend, 20, token=True), "max_tokens": meta.max_tokens},  # fmt: skip
                "status": status,
                "in_flight": None if not going else {  # the backend it goes to, as the run wrote it
                    "calls": len(going), "backend": _opt(going[0].get("backend"), 30, token=True),
                    "effort": _opt(going[0].get("effort"), 20, token=True)},  # fmt: skip
                "last_call": None if calls is None else {
                    "backend": _opt(calls["backend"], 30, token=True), "model": _opt(calls["model"], 80, token=True),
                    "effort": _opt(calls["effort"], 20, token=True), "ok": calls["ok"], "ts": _opt(calls["ts"], 40, token=True),
                    "run_id": _opt(calls["run_id"], 80, token=True)},  # fmt: skip
                "this_run": {**{key: agg[key] for key in ("calls", "failed", "cached", "input_tokens", "output_tokens",
                                                          "cache_write_tokens", "cache_read_tokens", "last_latency_ms")},
                             "cost_usd": round(agg["cost_usd"], 6),
                             "avg_latency_ms": int(round(agg["latency_ms_total"] / agg["calls"])) if agg["calls"] else None},  # fmt: skip
                "all_runs": history,
                "fallback": {"items": queued["items"], "fallback": queued["fallback"], "rate": _rate(queued["fallback"], queued["items"])},
                "approval": {"approved": queued["approved"], "decided": queued["decided"], "rate": _rate(queued["approved"], queued["decided"])},
            })  # fmt: skip
        return out

    def _traces(self) -> list[Json]:
        out = []
        for run in self.tail.recent_runs(_TRACE_RUNS):
            first = run["started"]
            spans = []
            for span in run["spans"]:
                offset = _ms_between(first, span["start"])
                spans.append({
                    "span": _token(span["span"], 20), "parent": _opt(span["parent"], 20, token=True), "kind": span["kind"],
                    "name": _s(span["name"], 40), "start_ms": offset, "ms": _ms_between(span["start"], span["end"]),
                    "ok": span["ok"], "model": _opt(span.get("model"), 80, token=True),
                    "backend": _opt(span.get("backend"), 30, token=True),
                })  # fmt: skip
            exit_code = run["exit_code"]
            out.append({"run_id": _token(run["run_id"]), "trace_id": _opt(run["trace_id"], 40, token=True), "state": run["state"],
                        "backend": _opt(run["backend"], 30, token=True), "dry_run": run["dry_run"],
                        "exit_code": exit_code if isinstance(exit_code, int) and not isinstance(exit_code, bool) else None,
                        "status": _opt(run["status"], 30, token=True),
                        "ms": _ms_between(run["started"], run["finished"] or run.get("last_ts")), "spans": spans,
                        "span_overflow": run["span_overflow"]})  # fmt: skip
        return out
