"""The spend ledger (``runs/spend.jsonl``): money spent outside a run counts toward the day cap.

A run's own spend is already in the state store (``llm_calls``, for a run that committed) or in the run log (a run that
rolled back), and the next run is seeded with it. ``eval``, ``bots test`` and ``sources add`` (its mapper bot) write
neither, so on a paid backend their calls would be invisible to ``limits.max_cost_usd_per_day``. Each charged call is
therefore appended to this ledger, one JSON line (``ts`` in UTC, ``command`` eval, bots-test or sources-add, ``bot``,
``model``, ``cost_usd``), right after the gateway has
charged it and before anything is graded or printed. A crash part way through an eval still leaves every call it made
on the ledger. A call that cost nothing (the fake and replay backends) writes no line, so a free run never creates
``runs/``.

The file is append-only. Each line is written whole with one ``os.write`` loop under a thread lock and the OS file lock
the activity stream uses (``msvcrt.locking`` on Windows, ``fcntl.flock`` elsewhere), so two commands at once never
interleave a line. A file that does not end with a newline (a crash cut the last line) gets one first, so a torn line
never swallows the next record. Lines hold code text and numbers only, never a listing's, a reply's or a bot's text.

One reader, ``read_day``, serves ``run``, ``status``, ``eval``, ``bots test`` and ``sources add``
(``cli._spent_report`` and the run's own seed add its day to the rest of the day's spend). It reads bytes. A line that does not decode, parse or carry a valid
``ts`` and a positive ``cost_usd`` is DAMAGED: counted, never raised and never skipped silently. It is dated by its own
``ts`` when that can still be read (the writer puts it first), otherwise by the next line that has a day (appends happen
under the lock, so the lines are in time order), and with no such line it may be today's. Only a damaged line that is
today's, or may be, makes ``damaged_warning`` necessary: an old one never warns again.

A ledger that exists but cannot be read at all (a permission problem, a folder in its place) is never raised either:
``LedgerDay.unreadable`` says why, and the day's spend is not known. Then no paid call is made (a run, an eval, a
``bots test`` or a ``sources add --yes`` on a paid backend stops before it, exit 2, the input fail-safe), a free one goes
on with a WARN line, and
``status`` shows the WARN (``unreadable_warning``).

A write that fails after a call was charged (``StreamLocked`` after the lock wait, or an ``OSError``) never escapes.
``Ledger.record`` keeps the line, in order, and writes every held line before the next one; ``Ledger.warning`` tries
the held lines once more, then says what is still unwritten when the command ends, and the command exits at least 10.

Every message names the file as the workspace has it, ``<paths.runs>/spend.jsonl`` (``shown_path``).
"""

from __future__ import annotations

import json
import math
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, tzinfo
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Any

# The activity stream's own file lock and half-line check, reused so both files follow one pattern.
from drivecars.activity import StreamLocked, _ends_with_newline, _lock, _unlock
from drivecars.alerts import display_path, safe_path

if TYPE_CHECKING:
    from drivecars.config import Loaded

LEDGER = "spend.jsonl"
COMMANDS: tuple[str, ...] = ("eval", "bots-test", "sources-add")  # the commands that spend money outside a run
_SHOWN_CHARS = 160  # a shown path is clipped keeping its end, as the CLI and the run show paths
# The writer puts ts first, so a line cut off anywhere after its seconds can still be dated.
_TS_HEAD = re.compile(rb'\s*\{\s*"ts"\s*:\s*"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:[+-]\d\d:\d\d|Z)?)')


def ledger_path(root: Path, loaded: Loaded) -> Path:
    """``<paths.runs>/spend.jsonl`` of the workspace."""
    return root / loaded.app.paths.runs / LEDGER


def shown_path(root: Path, loaded: Loaded) -> str:
    """How a message names the ledger: ``<paths.runs>/spend.jsonl`` relative to the workspace, never a local folder."""
    return safe_path(display_path(ledger_path(root, loaded), root), _SHOWN_CHARS)


# ---------------------------------------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class LedgerDay:
    """What the ledger says about one day: ``spent`` is the sum of that day's well-formed lines; ``damaged`` counts the
    lines that cannot be read and are from that day or may be (a line known to be from another day is not counted).
    ``unreadable`` is why the whole file could not be read ("" when it was read, or is not there): then the day's spend
    is not known and no paid call may be made."""

    spent: float
    damaged: int
    unreadable: str = ""


def damaged_warning(damaged: int, total: float, shown: str) -> str:
    """The warning for ``damaged`` lines of today, where ``total`` is the day's spend as the command shows or uses it
    and ``shown`` names the ledger (``shown_path``)."""
    return f"{shown}: {damaged} damaged line(s) from today; today's spend may be higher than ${total:.4f}"


def unreadable_warning(shown: str, reason: str) -> str:
    """The warning for a ledger that cannot be read at all (``LedgerDay.unreadable``): the day's spend is not known."""
    return (f"{shown} cannot be read ({reason}): today's spend is not known, so no paid bot call is made until it can "
            "be read (a command on the fake backend still runs)")  # fmt: skip


def _day_of(stamp: Any, tz: tzinfo) -> date | None:
    """The calendar day in ``tz`` of an ISO time (no zone means UTC), or None when it is not one."""
    if not isinstance(stamp, str):
        return None
    try:
        moment = datetime.fromisoformat(stamp)
        moment = moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment
        return moment.astimezone(tz).date()
    except (ValueError, OverflowError):
        return None


def _charge(value: Any) -> float | None:
    """A cost the writer could have written: a finite number above zero (not a bool)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return float(value) if math.isfinite(value) and value > 0 else None
    except OverflowError:  # an integer too large for a float
        return None


def _read_line(line: bytes, tz: tzinfo) -> tuple[date | None, float | None]:
    """``(day, cost)`` of one line; ``cost`` is None for a damaged line, whose ``day`` is None when it cannot be told."""
    try:
        record = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        record = None
    day = _day_of(record.get("ts"), tz) if isinstance(record, dict) else None
    cost = _charge(record.get("cost_usd")) if isinstance(record, dict) else None
    if day is not None and cost is not None:
        return day, cost
    if day is None:
        head = _TS_HEAD.match(line)
        day = _day_of(head.group(1).decode("ascii"), tz) if head else None
    return day, None


def read_day(path: Path, tz: tzinfo, now: datetime) -> LedgerDay:
    """What the ledger holds for the pack's calendar day of ``now``. A missing file is an empty day; a file that cannot
    be read at all is an unknown one (``unreadable`` says why). A line that cannot be read is never raised and never
    dropped without a count: see the module's docstring for how it is dated."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return LedgerDay(0.0, 0)
    except OSError as exc:  # it is there, but nothing of it can be read: the caller refuses paid calls
        return LedgerDay(0.0, 0, _why(exc))
    today = (now.replace(tzinfo=UTC) if now.tzinfo is None else now).astimezone(tz).date()
    lines = [_read_line(line, tz) for line in raw.split(b"\n") if line.strip()]
    spent = sum(cost for day, cost in lines if cost is not None and day == today)
    damaged = 0
    after: date | None = None  # the day of the nearest later line that has one
    for day, cost in reversed(lines):
        if cost is None:
            if day is not None:
                damaged += day == today
            elif after is None or after >= today:  # at most its successor's day: only an earlier day clears it
                damaged += 1
        if day is not None:
            after = day
    return LedgerDay(float(spent), damaged)


# ---------------------------------------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------------------------------------


def _why(exc: OSError) -> str:
    """The reason a write failed, short and plain ASCII for the console."""
    if isinstance(exc, StreamLocked):
        return "locked by another command"
    text = " ".join(str(exc.strerror or type(exc).__name__).split())[:120]
    return text.encode("ascii", "replace").decode("ascii")


class Ledger:
    """The charged calls of one command, appended to the ledger. ``clock`` gives the time of each line.

    ``record`` never raises on a failed write: the line is held (it keeps the time it was charged), and every held line
    is written, oldest first, before the next one. ``warning`` tries the held lines once more and is the text to print
    when the command ends and a line is still held. ``shown`` names the file in that text (``shown_path``)."""

    def __init__(self, path: Path | str, command: str, *, clock: Callable[[], datetime], shown: str = LEDGER) -> None:
        if command not in COMMANDS:
            raise ValueError(f"unknown spend command {command!r}; use one of {', '.join(COMMANDS)}")
        self.path = Path(path)
        self.command = command
        self.shown = shown
        self._clock = clock
        self._lock = Lock()
        self._held: list[tuple[bytes, float]] = []  # lines not on disk yet, oldest first, with their cost
        self._reason = ""

    def record(self, bot: str, model: str, cost_usd: float) -> None:
        """Append one line for a call that cost something (a call that cost nothing writes nothing)."""
        if not (isinstance(cost_usd, (int, float)) and math.isfinite(cost_usd) and cost_usd > 0):
            return
        moment = self._clock()
        moment = moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)
        line = json.dumps({"ts": moment.isoformat(timespec="milliseconds"), "command": self.command, "bot": str(bot),
                           "model": str(model), "cost_usd": float(cost_usd)}, ensure_ascii=True) + "\n"  # fmt: skip
        with self._lock:
            self._held.append((line.encode("ascii"), float(cost_usd)))
            try:
                self._flush()
            except OSError as exc:  # StreamLocked is one: nothing escapes, the line waits for the next record
                self._reason = _why(exc)

    def warning(self) -> str | None:
        """The text for a command that ends with a line still unwritten, or None when every line is on disk. A held line
        gets one last write first (the lock may have been let go since), so only what is still unwritten is named."""
        with self._lock:
            if self._held:
                try:
                    self._flush()
                except OSError as exc:  # StreamLocked is one: the warning names it
                    self._reason = _why(exc)
            if not self._held:
                return None
            total = sum(cost for _line, cost in self._held)
            return (f"{self.shown} not written ({self._reason}): ${total:.4f} spent by this command is not recorded; "
                    "other commands today won't count it")  # fmt: skip

    def _flush(self) -> None:
        """Append the held lines under the file lock. A line leaves the list only once it is whole on disk."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0)
        fd = os.open(self.path, flags)
        try:
            _lock(fd)
            try:
                prefix = b"" if _ends_with_newline(self.path) else b"\n"  # a crash left half a line: keep this one whole
                while self._held:
                    data = memoryview(prefix + self._held[0][0])
                    prefix = b""
                    written = 0
                    while written < len(data):
                        written += os.write(fd, data[written:])
                    del self._held[0]
            finally:
                _unlock(fd)
        finally:
            os.close(fd)


class LedgerClient:
    """A bot client that hands every call to ``client`` (a gateway) and puts what the call cost on the ledger before it
    returns the result, so nothing is graded, shown or lost before the spend is on record. A failed write is held by the
    ledger (see ``Ledger.record``), so the result is always returned and its cost still counts against the caller's caps."""

    def __init__(self, client: Any, ledger: Ledger) -> None:
        self._client = client
        self._ledger = ledger

    def call(self, bot: Any, system: str, user: str, schema: Any, *, run_ctx: Any = None, attempt: int = 0,
             n_items: int | None = None) -> Any:  # fmt: skip
        result = self._client.call(bot, system, user, schema, run_ctx=run_ctx, attempt=attempt, n_items=n_items)
        self._ledger.record(result.bot or bot.meta.name, result.model_used or result.model_requested, result.cost_usd)
        return result
