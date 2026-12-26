"""The single-run lock: one command at a time changes the workspace.

``run``, ``approve``, ``reject``, ``approvals`` and ``reset`` take an OS file lock on ``.drivecars-run.lock`` (the helper
the activity stream uses: ``msvcrt.locking`` on Windows, ``fcntl.flock`` elsewhere) and hold it for the whole command: a
run takes it before it picks its run id and lets go after the files it writes once the transaction is committed; reset
takes it before its checks and lets go after its last move and delete. A second command that finds it held stops at
once, changes nothing and exits 75 (EX_TEMPFAIL, "try again later").

The file is in the workspace folder itself (the ``--root`` folder), not in ``state/``, ``runs/``, ``outbox/`` or
``alerts/``: reset moves and deletes those folders while it holds the lock, and Windows cannot rename a folder with an
open file in it. Nothing ever moves, deletes or rewrites this file, so every command that takes the lock agrees on
the one path.

The operating system frees the lock when its holder ends, however it ends (a crash, a kill, a power cut): the file is
left behind and the next command goes ahead. Nobody ever has to delete it, and nothing deletes it.

The holder writes one fixed-size record into the file: when it started, its command and (a run, once its id is
picked) its run id. A command that is refused reads that record to say who holds the lock. The text is untrusted
(anything can write into the file), so it is read capped and every value is shown through ``show_value``.

A dry run and the commands that only read never take the lock and never create the file.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, overload

from drivecars.activity import try_lock, unlock

# EXIT_BUSY is re-exported: tests read runlock.EXIT_BUSY
from drivecars.exitcodes import EXIT_BUSY  # 75, EX_TEMPFAIL: another command holds the lock; nothing was changed  # noqa: F401
from drivecars.rules import show_value

LOCK_NAME = ".drivecars-run.lock"  # in the workspace folder, outside everything reset moves or deletes
_RECORD_BYTES = 512  # the holder's record, padded: each update is one write over the last, never a truncate
_READ_BYTES = 2_048  # a refused command reads no more than this of whatever the file holds
_SHOWN_CHARS = 80


class RunInProgress(Exception):
    """Another command holds the lock. ``str(exc)`` is the one line to print (exit ``EXIT_BUSY``)."""


def read_holder(path: Path) -> dict[str, Any]:
    """The record in the lock file as a dict: ``started``, ``run_id`` and ``command`` (strings), or ``{}`` when the
    file is missing, empty or not a record. Not trusted: anything can be written there."""
    try:
        with path.open("rb") as handle:
            raw = handle.read(_READ_BYTES)
        record = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):  # UnicodeDecodeError is a ValueError
        return {}
    return record if isinstance(record, dict) else {}


def _who(record: dict[str, Any]) -> str:
    """``started <time>, run <id>`` (or ``<command> command``) from an untrusted record, every value through
    ``show_value``; a value that is missing or not text is "unknown". A run that has the lock but has not picked its
    run id yet reads "run, id not picked yet"."""

    def text(key: str) -> str:
        value = record.get(key)
        return value if isinstance(value, str) and value.strip() else ""

    started, run_id, command = text("started"), text("run_id"), text("command")
    if run_id:
        what = f"run {show_value(run_id, _SHOWN_CHARS)}"
    elif command == "run":
        what = "run, id not picked yet"
    elif command:
        what = f"{show_value(command, _SHOWN_CHARS)} command"  # a holder that is not a run (approve, reset ...)
    else:
        what = "run unknown"
    return f"started {show_value(started, _SHOWN_CHARS) if started else 'unknown'}, {what}"


class RunLock:
    """The lock, held. ``release`` (or leaving the ``with`` block) lets go; a second call does nothing."""

    def __init__(self, path: Path, fd: int, command: str, started: str) -> None:
        self.path = path
        self._fd: int | None = fd
        self._record = {"started": started, "command": command, "run_id": ""}
        self._write()

    def _write(self) -> None:
        if self._fd is None:
            return
        data = json.dumps(self._record, ensure_ascii=True, separators=(",", ":")).encode("ascii")
        data = data[: _RECORD_BYTES - 1].ljust(_RECORD_BYTES, b" ")
        os.lseek(self._fd, 0, os.SEEK_SET)
        written = 0
        while written < len(data):
            written += os.write(self._fd, data[written:])

    def note_run(self, run_id: str) -> None:
        """A run says which run id it picked, so a refused command can name it."""
        self._record["run_id"] = run_id[:100]
        self._write()

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            unlock(fd)
        except OSError:
            pass  # closing the handle frees it too
        finally:
            os.close(fd)

    def __enter__(self) -> RunLock:
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


@overload
def acquire(
    root: Path | str, command: str, *, create: Literal[True] = True, now: Callable[[], datetime] | None = None
) -> RunLock: ...


@overload
def acquire(
    root: Path | str, command: str, *, create: bool, now: Callable[[], datetime] | None = None
) -> RunLock | None: ...


def acquire(
    root: Path | str, command: str, *, create: bool = True, now: Callable[[], datetime] | None = None
) -> RunLock | None:
    """Take the lock for ``command`` (``"run"``, ``"approve"`` ...) or raise ``RunInProgress``. Never waits.

    The lock file is created in ``root`` when it is missing, unless ``create`` is false: then a workspace that has
    no lock file and no ``state/`` folder has never run, so there is nothing to protect, no lock is taken and None is
    returned (nothing is created). ``now`` is the clock for the start time (default: the machine's clock, in its own
    time zone)."""
    folder = Path(root)
    path = folder / LOCK_NAME
    if not create and not path.exists() and not (folder / "state").exists():
        return None
    if create:
        folder.mkdir(parents=True, exist_ok=True)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0)
    fd = os.open(path, flags, 0o644)
    try:
        if not try_lock(fd):
            raise RunInProgress(
                f"another run is in progress ({_who(read_holder(path))}); nothing was changed; "
                "try again when it finishes"
            )
        moment = now() if now is not None else datetime.now()
        if moment.tzinfo is None:
            moment = moment.astimezone()  # no zone given: the machine's own
        return RunLock(path, fd, command, moment.isoformat(timespec="seconds"))
    except BaseException:
        os.close(fd)
        raise
