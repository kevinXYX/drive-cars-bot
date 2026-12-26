"""The activity stream: one JSON line per event in ``state/activity.jsonl``.

A run holds the database's write lock from start to commit, so a table would stay invisible to the dashboard until
the end. The stream is a plain file instead: each event is appended and flushed as it happens, and a reader that
tails the file sees the run live. There is no activity table.

Every line has ``seq`` (one count across runs, continued from the last line of the file), ``ts`` (UTC), ``run_id``,
``trace_id``, ``span_id``, ``parent_span_id``, ``type`` and ``payload``. The ids follow OpenTelemetry's shapes (32 hex
digits for the trace, 16 for a span) and are derived from the run id, so the same run always gets the same ids:

* the run is one span (``run_started`` and ``run_finished``);
* each stage is a span under the run (``stage_started`` and ``stage_finished``; the decisions, queue items and alerts
  of a stage carry its span);
* each bot call is a span under the stage it ran in (``bot_call_started``, ``bot_call_warning``,
  ``bot_call_finished``; their payloads carry the gen_ai.* names the gateway sets).

The stream is written from the bot workers' threads as well as the main one, and two runs (two processes, or two
streams in one) may write it at once: a run that stops before its transaction writes here too, with no database lock
held. So each event is written under a thread lock and an OS file lock (``msvcrt.locking`` on one byte far past the
end of the file on Windows, ``fcntl.flock`` elsewhere): under them the stream reads the last seq again whenever the
file is not the size its own last write left, then appends the whole line with one ``os.write`` loop. Seq is
therefore unique and increasing across runs, however they overlap. Payloads hold code text and the gateway's call
records, never a listing's or a reply's text.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

EVENT_TYPES: tuple[str, ...] = (
    "run_started",
    "stage_started",
    "stage_finished",
    "bot_call_started",
    "bot_call_warning",
    "bot_call_finished",
    "decision",
    "queue_item",
    "alert",
    "run_finished",
)
_CALL_EVENTS = frozenset({"bot_call_started", "bot_call_warning", "bot_call_finished"})
_TAIL_BYTES = 65_536  # the last seq is read from this much of the end of the file
_LOCK_OFFSET = 1 << 40  # the byte the Windows lock takes: far past any real end of the file, so reads never meet it
LOCK_WAIT_SECONDS = 10.0  # how long a write waits for another run's lock before it gives up (a hold is one append)


class StreamLocked(OSError):
    """Another run held the stream's file lock for longer than ``LOCK_WAIT_SECONDS``."""


if os.name == "nt":
    import msvcrt

    def try_lock(fd: int) -> bool:
        """One attempt, no waiting: True when this handle now holds the lock (False: another handle holds it)."""
        os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]  # msvcrt exists only on Windows; mypy reads sys.platform, not os.name
        except OSError:
            return False
        return True

    def _unlock(fd: int) -> None:
        os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]  # msvcrt exists only on Windows; mypy reads sys.platform, not os.name

else:
    import fcntl

    def try_lock(fd: int) -> bool:
        """One attempt, no waiting: True when this handle now holds the lock (False: another handle holds it)."""
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # type: ignore[attr-defined]  # fcntl exists only off Windows; mypy reads sys.platform, not os.name
        except BlockingIOError:
            return False
        return True

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)  # type: ignore[attr-defined]  # fcntl exists only off Windows; mypy reads sys.platform, not os.name


unlock = _unlock  # the same release, for the single-run lock (drivecars.runlock)


def _lock(fd: int) -> None:
    """Wait (up to ``LOCK_WAIT_SECONDS``) for the stream's lock; a hold is one append."""
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    while not try_lock(fd):
        if time.monotonic() >= deadline:
            raise StreamLocked("the activity stream stayed locked by another run")
        time.sleep(0.001)


def _hex(*parts: str, digits: int) -> str:
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:digits]


def last_seq(path: Path) -> int:
    """The seq of the last complete line of the stream, or 0 (no file, or no readable line at its end)."""
    try:
        with path.open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(size - _TAIL_BYTES, 0))
            tail = handle.read()
    except FileNotFoundError:
        return 0
    for raw in reversed(tail.splitlines()):
        try:
            seq = json.loads(raw.decode("utf-8")).get("seq")
        except (ValueError, UnicodeDecodeError, AttributeError):
            continue  # a cut first line of the tail, or a line a crash left half written
        if isinstance(seq, int) and not isinstance(seq, bool):
            return seq
    return 0


def _ends_with_newline(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            handle.seek(0, 2)
            if handle.tell() == 0:
                return True
            handle.seek(-1, 2)
            return handle.read(1) == b"\n"
    except FileNotFoundError:
        return True


class ActivityStream:
    """The events of one run, appended to the stream file. ``emit`` is safe to call from any thread."""

    def __init__(self, path: Path | str, run_id: str, *, clock: Callable[[], datetime]) -> None:
        self.path = Path(path)
        self.run_id = run_id
        self.trace_id = _hex("trace", run_id, digits=32)
        self.run_span = _hex("span", run_id, "run", digits=16)
        self.count = 0  # events written by this run
        self._clock = clock
        self._lock = threading.Lock()
        self._stage_span: str | None = None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._seq = 0
        self._size = -1  # the file's size after this stream's last write; any other size means it must look again
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0)
        self._fd: int | None = os.open(self.path, flags)

    def _stamp(self) -> str:
        moment = self._clock()
        moment = moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)
        return moment.isoformat(timespec="milliseconds")

    def emit(
        self,
        event_type: str,
        payload: Mapping[str, Any],
        *,
        span_id: str | None = None,
        parent_span_id: str | None = None,
    ) -> dict[str, Any]:
        """Append one event; returns it. With no span given it belongs to the current stage (else to the run)."""
        if event_type not in EVENT_TYPES:
            raise ValueError(f"unknown activity event type {event_type!r}; use one of {', '.join(EVENT_TYPES)}")
        with self._lock:
            if span_id is None:
                span_id = self._stage_span or self.run_span
                parent_span_id = self.run_span if self._stage_span else None
            if self._fd is None:
                raise ValueError("the activity stream is closed")
            _lock(self._fd)
            try:
                return self._append(self._fd, event_type, payload, span_id, parent_span_id)
            finally:
                _unlock(self._fd)

    def _append(
        self, fd: int, event_type: str, payload: Mapping[str, Any], span_id: str, parent_span_id: str | None
    ) -> dict[str, Any]:
        """One line, under both locks: the seq after the file's last line, then the line written whole."""
        size = os.fstat(fd).st_size
        prefix = b""
        if size != self._size:  # another run wrote since (or this is the first write): read where the file stands
            self._seq = last_seq(self.path)
            if not _ends_with_newline(self.path):  # a crash left a half line: start a fresh one so this one stays whole
                prefix = b"\n"
        event = {
            "seq": self._seq + 1,
            "ts": self._stamp(),
            "run_id": self.run_id,
            "trace_id": self.trace_id,
            "span_id": span_id,
            "parent_span_id": parent_span_id,
            "type": event_type,
            "payload": dict(payload),
        }
        line = json.dumps(event, ensure_ascii=False, default=str, separators=(",", ":")) + "\n"
        data = memoryview(prefix + line.encode("utf-8"))
        written = 0
        while written < len(data):
            written += os.write(fd, data[written:])
        self._seq += 1
        self._size = size + len(data)
        self.count += 1
        return event

    def run_started(self, payload: Mapping[str, Any]) -> None:
        self.emit("run_started", payload, span_id=self.run_span)

    def run_finished(self, payload: Mapping[str, Any]) -> None:
        self.emit("run_finished", payload, span_id=self.run_span)

    @contextmanager
    def stage(self, name: str) -> Iterator[None]:
        """A stage span: ``stage_started``, the block, then ``stage_finished`` (``ok`` false when the block raised)."""
        span = _hex("span", self.run_id, "stage", name, digits=16)
        self.emit("stage_started", {"stage": name}, span_id=span, parent_span_id=self.run_span)
        self._stage_span = span
        ok = False
        try:
            yield
            ok = True
        finally:
            self._stage_span = None
            self.emit("stage_finished", {"stage": name, "ok": ok}, span_id=span, parent_span_id=self.run_span)

    def call_event(self, event_type: str, payload: Mapping[str, Any]) -> None:
        """The gateway's callback (``RunContext.emit``): a bot call event, as a span of its own under the stage."""
        parent = self._stage_span or self.run_span
        call_id = str(payload.get("call_id", ""))
        if event_type in _CALL_EVENTS and call_id:
            span = _hex("span", self.run_id, "call", call_id, digits=16)
            self.emit(event_type, payload, span_id=span, parent_span_id=parent)
        else:
            self.emit(event_type, payload)

    def close(self) -> None:
        with self._lock:
            if self._fd is not None:
                os.close(self._fd)
                self._fd = None
