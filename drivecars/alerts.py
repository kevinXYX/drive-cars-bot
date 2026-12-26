"""Alert files: a small json record and a Markdown note for a person, written when something stops or bends a run.

An alert says what happened, which file, whether state changed, whether drafts were made, the exit code and what to
do next. It holds no secrets and no whole files. Three rules keep that true:

* Every value is run through ``safe_text``: one printable line, control characters shown escaped, anything shaped
  like an Anthropic key redacted, and a length cap. Text that came from a file may hold anything, so it is never
  trusted, and a newline in it cannot forge a heading or close the fenced block that shows it.
* The file name comes from the ``ALERT_KINDS`` table (its own slug) and a sanitised run label, never from the
  caller's kind string, and an unknown kind is refused before anything is written. There is no way to steer the path.
* Files are written whole to a temp file in the same folder and then linked into place under a name nothing else has
  (``os.link`` refuses an existing name), so a reader never sees half an alert and an earlier alert is never replaced.
  A timestamp in the name keeps alerts apart; a counter is added only when two share the same second. A file system
  with no hard links takes a second route (claim the name with an empty file, then move the finished file over it); on
  that route a reader can see a 0-byte file for a moment, so a reader treats a 0-byte alert as not written yet.
* A path is shown the way a person would type it and never resolved: inside the workspace root it is shown relative
  to the root (``display_path``), so a public hand-back carries no local folder names. Any other path is shown as given.

This module uses the standard library only, so a crash alert can still be written when config, pydantic or the SDK
fail to import. The kind names that other modules raise (``llm.budget``) are checked against this table by a test.
The clock is read for the file stamp only (``now`` can be passed), never for ages or ids.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

MAX_DETAIL_LINES = 50  # more lines than this are replaced by "... and N more"
TEXT_LIMIT = 300  # characters per message, detail or file line
LONG_MESSAGE_LIMIT = 1500  # a message that quotes what each backend last said (up to 300 characters apiece)
LONG_DETAIL_LIMIT = TEXT_LIMIT + 300  # a detail that is a decision line quoting what the backend last said (up to 300)
# A detail that is an event's line refused as older or held as dated after the run: two ids and a time (an older line
# names one more of each), the judged-again reason, the pack's label and word. The longest, with ids at the 60 characters
# a line shows of them, is about 540 (tests/unit/test_future_events.py), and its end says what happens next.
EVENT_DETAIL_LIMIT = TEXT_LIMIT + 300
LABEL_LIMIT = 80  # characters of the run label kept in the record
_SLUG_LIMIT = 24  # characters of the run label kept in a file name (keeps a path under Windows' 260 limit)
_MAX_SAME_SECOND = 1000
SEVERITIES = ("error", "warning")

_KEY_SHAPE = re.compile(r"sk-ant-[A-Za-z0-9_\-]{6,}")  # the shape of an Anthropic key (kept in step with llm.base)
_SLUG_CHARS = re.compile(r"[^A-Za-z0-9_-]+")


@dataclass(frozen=True)
class AlertKind:
    """One kind of alert: the slug used in file names, how serious it is, what it means and what to do next. The two
    texts may name the engine's nouns in braces ({request}, {requests}): ``write_alert`` puts in the pack's words."""

    slug: str
    severity: str  # error: the run stopped; warning: the run carried on
    what: str
    next_step: str


def quoted_arg(value: str) -> str:
    """A typed value for a command line, in double quotes (a quote in it escaped), made safe like a path."""
    return '"' + safe_path(value, 400).replace('"', '\\"') + '"'


def next_command(root_arg: str | None, *words: str) -> str:
    """A drivecars command for a Next line or a hint, the one way every command the run and the CLI print is made:
    --root only when one was typed, exactly as typed (never a resolved folder), then ``words``."""
    root = [f"--root {quoted_arg(root_arg)}"] if root_arg is not None else []
    return " ".join(["python -m drivecars", *root, *words])


def files_failed_step(root_arg: str | None) -> str:
    """The files_failed alert's next step: the outbox command with --root only when one was typed (``next_command``)."""
    return (
        "Close whatever holds the file named below (an editor, a sync tool), then rewrite the outbox with "
        f"'{next_command(root_arg, 'outbox')}'. The run's changes are saved, so there is no need to run the day again."
    )


ALERT_KINDS: dict[str, AlertKind] = {
    "missing_source": AlertKind(
        "missing-source",
        "error",
        "An input file the run needs was not found.",
        "Put the missing file in the inbox folder (or fix the folder you gave), then run again.",
    ),
    "unreadable_source": AlertKind(
        "unreadable-source",
        "error",
        "An input file exists but cannot be used: it is empty, not UTF-8 text, has the wrong columns, or most of its "
        "rows cannot be read.",
        "Open the file named below, fix the problem it describes (or export it again), then run again.",
    ),
    "config_invalid": AlertKind(
        "config-invalid",
        "error",
        "The configuration files are not valid.",
        "Fix the file and key named below, check them with 'python -m drivecars doctor', then run again.",
    ),
    "backend_unavailable": AlertKind(
        "backend-unavailable",
        "error",
        "The bot backend cannot be used.",
        "Set the missing credential or install the missing program yourself, or pick another backend with "
        "--backend, then run again. A key is never read into this alert.",
    ),
    "backend_circuit_open": AlertKind(
        "backend-circuit-open",
        "warning",
        "The backend failed several times in a row, so no more bot calls were made and fallback text was used.",
        "Check the backend (key, login, network), then run again for bot-written text.",
    ),
    "llm_fallback": AlertKind(
        "llm-fallback",
        "warning",
        "A bot call failed, so template text was used for that item.",
        "Read the drafts marked as templates before approving them, or run again later.",
    ),
    "budget_exceeded": AlertKind(
        "budget-exceeded",
        "warning",
        "The call or cost cap for this run was reached, so the remaining items used fallback text.",
        "Raise the cap in config/drivecars.yaml if you want more bot calls, then run again.",
    ),
    "event_conflict": AlertKind(
        "event-conflict",
        "warning",
        "Two events share an id but differ. The first one was used.",
        "Check the events file for the event named below and correct it at the source.",
    ),
    "event_out_of_order": AlertKind(
        "event-out-of-order",
        "warning",
        "An event is dated before an event already recorded for its {request}, so it was not applied. A close is "
        "refused only by a newer event applied to it; an open, a reopen, an update or a criteria request by any newer "
        "event judged for it, applied or ignored.",
        "Check the time of the event named below. If it is wrong, correct it at the source: the corrected event is "
        "judged again on the next run. If the newer event stands, nothing needs doing.",
    ),
    "event_after_run_date": AlertKind(
        "event-after-run-date",
        "warning",
        "An event is dated after this run's date, so it was held: it was not applied or recorded, and its {request} was "
        "not changed.",
        "Check the time of the event named below. If it is wrong (a typo in the year, say), correct it at the source: the "
        "corrected event is judged on the next run. If it is right, nothing needs doing: a run dated on or after that "
        "date judges it when its file carries the event again.",
    ),
    "request_failed": AlertKind(
        "request-failed",
        "warning",
        "One {request} failed and was rolled back. The other {requests} carried on.",
        "Read the details below, fix the cause, then run again.",
    ),
    "files_failed": AlertKind(
        "files-failed",
        "warning",
        "The run finished and its changes were saved, but a file written after the save (the outbox, the run's "
        "report or the run log) could not be written.",
        files_failed_step(None),
    ),
    "crash": AlertKind(
        "crash",
        "error",
        "The run stopped on an unexpected error and was rolled back.",
        "Nothing was kept from this run. Send the details below to whoever maintains this tool, then run again.",
    ),
}


@dataclass(frozen=True)
class AlertFiles:
    """The two files of one alert."""

    json_path: Path
    md_path: Path


def _escape(char: str) -> str:
    return char.encode("unicode_escape").decode("ascii")


def _clean(value: object, limit: int, *, double_backslash: bool, keep_end: bool = False) -> str:
    """The text behind ``safe_text`` and ``safe_path``.

    A key shape is redacted before anything is cut, so a cut cannot leave half a key.
    """
    text = _KEY_SHAPE.sub("[redacted]", str(value))
    text = text[-limit * 4 :] if keep_end else text[: limit * 4]
    if double_backslash:
        text = text.replace("\\", "\\\\")  # first, so a typed backslash-n and a real newline read differently
    shown = "".join(char if char.isprintable() else _escape(char) for char in text)
    if len(shown) <= limit:
        return shown
    return "..." + shown[3 - limit :] if keep_end else shown[: limit - 3] + "..."


def safe_text(value: object, limit: int = TEXT_LIMIT) -> str:
    """One printable line, safe to show: key shapes redacted, control and format characters shown escaped, cut to ``limit``.

    A backslash is doubled before anything is escaped, so a typed backslash followed by an n and a real newline
    are never shown the same way.
    """
    return _clean(value, limit, double_backslash=True)


def safe_path(value: object, limit: int = TEXT_LIMIT) -> str:
    """Like ``safe_text`` for a path: a backslash is a path separator on Windows, so it is left as it is.

    A path too long for ``limit`` is clipped from the left and keeps its end (three dots, then the last folders
    and the file name), because the end of a path names what is missing.
    """
    return _clean(value, limit, double_backslash=False, keep_end=True)


def display_path(path: Path | str, root: Path | None = None) -> str:
    """A path for a message. Inside ``root`` it is shown relative to it, and a relative path is shown as it was given;
    both use forward slashes. An absolute path outside the root is shown as given.

    Never calls ``resolve()``: that would turn a relative path into a local one. The result is not yet made safe;
    pass it through ``safe_path``.
    """
    shown = Path(path)
    if not shown.is_absolute():
        return shown.as_posix()
    if root is not None:
        try:
            return shown.relative_to(root).as_posix()
        except ValueError:
            pass
    return str(path)


def scrub_folders(text: str, root: Path | str | None) -> str:
    """``text`` with the workspace folder shown as "." and the home folder as "~", so a message names no local
    folder. Between the folder's parts any run of slashes or backslashes matches: an OSError shows its file name
    through repr, which doubles every backslash. Any case on Windows. Not yet made safe: pass it through
    ``safe_text``."""
    flags = re.IGNORECASE if os.name == "nt" else 0
    try:
        home: Path | None = Path.home()
    except RuntimeError:  # no home folder can be found: there is none to hide
        home = None
    for folder, shown in ((root, "."), (home, "~")):
        if folder is None or not str(folder):
            continue
        base = Path(folder)
        forms = {str(base), base.as_posix()}
        try:
            resolved = base.resolve()
            forms |= {str(resolved), resolved.as_posix()}
        except OSError:
            pass
        for form in sorted((f for f in forms if len(f) > 1), key=len, reverse=True):
            pattern = r"[\\/]+".join(re.escape(part) for part in re.split(r"[\\/]+", form))
            text = re.sub(pattern, shown, text, flags=flags)
    return text


def _lines(
    values: Sequence[str] | str,
    *,
    double_backslash: bool = True,
    path: bool = False,
    limit: int = MAX_DETAIL_LINES,
    width: int = TEXT_LIMIT,
) -> list[str]:
    """Each value as one safe line of at most ``width`` characters (a path keeps its backslashes and its end).

    A long list is cut and says how many were left out.
    """
    items = [values] if isinstance(values, str) else list(values)
    shown = [
        _clean(item, width, double_backslash=double_backslash and not path, keep_end=path) for item in items[:limit]
    ]
    if len(items) > limit:
        shown.append(f"... and {len(items) - limit} more")
    return shown


def _slug(label: object) -> str:
    text = _SLUG_CHARS.sub("-", str(label)[:200]).strip("-_.")
    return text[:_SLUG_LIMIT].strip("-_.") or "run"


def _fenced(lines: Sequence[str]) -> list[str]:
    """The lines inside a ~~~ fence that is longer than any run of ~ inside, so the content cannot close it."""
    longest = max((len(m) for line in lines for m in re.findall(r"~+", line)), default=0)
    fence = "~" * max(3, longest + 1)
    return [fence, *lines, fence]


def _state_line(drafts: int, state_changed: bool) -> str:
    """"No drafts created, no state changed." when nothing was done (the wording the outcomes file asks for)."""
    made = "No drafts created" if drafts == 0 else "1 draft created" if drafts == 1 else f"{drafts} drafts created"
    return f"{made}, {'state changed' if state_changed else 'no state changed'}."


# The engine's nouns a kind's text may name in braces, and the word each stands for when the pack gives none.
_NOUNS = ("request", "requests")


def _worded(text: str, words: Mapping[str, str] | None) -> str:
    """A kind's own text with each noun in braces in the pack's word (``words``), else the engine's, made safe."""
    for noun in _NOUNS:
        text = text.replace("{" + noun + "}", safe_text((words or {}).get(noun) or noun, LABEL_LIMIT))
    return text


def _markdown(spec: AlertKind, record: dict[str, Any], what: str) -> str:
    message = [str(record["message"])]
    details, files = list(record["details"]), list(record["files"])
    drafts = int(record["drafts_created"])
    exit_code = record["exit_code"]
    lines = [
        f"# Alert: {record['kind']} ({record['severity']})",
        "",
        f"- Run: {record['run']} (run date {record['run_date']})",
        f"- Written: {record['written_at']}",
        f"- Exit code: {exit_code if exit_code is not None else 'not set'}",
        "",
        "## What happened",
        "",
        what,
        "",
        *_fenced(message),
        "",
        "## Which file",
        "",
        *(_fenced(files) if files else ["No file is involved."]),
        "",
        "## Details",
        "",
        *(_fenced(details) if details else ["None."]),
        "",
        "## State",
        "",
        _state_line(drafts, bool(record["state_changed"])),
        "",
        "## What to do next",
        "",
        str(record["next_step"]),
        "",
    ]
    return "\n".join(lines)


def _publish(data: bytes, directory: Path, destination: Path) -> bool:
    """Write ``data`` whole under ``destination`` without replacing anything. False when the name is already taken.

    Normally the finished temp file is hard-linked to the name, so the name never holds half a file. Where the file
    system has no hard links, the name is claimed with an empty file and the finished file is moved over it: on that
    route a reader can see a 0-byte file for a moment, so a reader treats a 0-byte alert as not written yet. If the
    move fails, the empty file is removed again and the error is raised.
    """
    fd, name = tempfile.mkstemp(dir=directory, prefix=".alert-", suffix=".tmp")
    temp = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temp, destination)  # fails if the name exists: an earlier alert is never replaced
        except FileExistsError:
            return False
        except OSError:
            # No hard links on this file system: claim the name exclusively, then swap the finished content in.
            try:
                with open(destination, "xb"):
                    pass
            except FileExistsError:
                return False
            try:
                os.replace(temp, destination)
            except BaseException:
                destination.unlink(missing_ok=True)  # the empty file we claimed
                raise
        return True
    finally:
        temp.unlink(missing_ok=True)


def write_alert(
    kind: str,
    alerts_dir: Path | str,
    *,
    run: str,
    run_date: str | date,
    message: str,
    details: Sequence[str] | str = (),
    files: Sequence[str] | str = (),
    state_changed: bool = False,
    drafts_created: int = 0,
    exit_code: int | None = None,
    severity: str | None = None,
    next_step: str | None = None,
    now: datetime | None = None,
    escaped: bool = False,
    message_limit: int = TEXT_LIMIT,
    detail_limit: int = TEXT_LIMIT,
    words: Mapping[str, str] | None = None,
) -> AlertFiles:
    """Write one alert as ``<stamp>-<run>-<kind slug>.json`` and ``.md`` in ``alerts_dir`` and return both paths.

    ``kind`` must be a key of ``ALERT_KINDS`` (anything else is a ValueError, before anything is written). ``message``,
    each of ``details`` and each of ``files`` are made safe (see ``safe_text``). ``severity`` and ``next_step``
    default to the kind's own. ``now`` is the file stamp (UTC; the clock when left out). ``files`` are paths: a
    backslash stays, and a long one is clipped from the left. ``escaped=True`` says ``message`` and ``details``
    were already made safe by ``safe_text`` (preflight's problems are), so their backslashes are not doubled twice.
    ``message_limit`` is the length the message is cut to (``LONG_MESSAGE_LIMIT`` for one that quotes a backend) and
    ``detail_limit`` the length of each detail (``LONG_DETAIL_LIMIT`` for decision lines that quote one). ``words`` are
    the pack's words for the nouns the kind's own texts name in braces ({request}: "deal"); without them the engine's.
    """
    if not isinstance(kind, str) or kind not in ALERT_KINDS:
        raise ValueError(f"unknown alert kind {safe_text(repr(kind), 60)}; use one of {', '.join(ALERT_KINDS)}")
    spec = ALERT_KINDS[kind]
    if severity is not None and severity not in SEVERITIES:
        raise ValueError(f"severity {safe_text(repr(severity), 40)} is not one of {', '.join(SEVERITIES)}")
    moment = now or datetime.now(UTC)
    moment = moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)
    record: dict[str, Any] = {
        "kind": kind,
        "severity": severity or spec.severity,
        "run": safe_text(run, LABEL_LIMIT),
        "run_date": safe_text(run_date.isoformat() if isinstance(run_date, date) else run_date, LABEL_LIMIT),
        "written_at": moment.isoformat(),
        "message": _clean(message, message_limit, double_backslash=not escaped),
        "details": _lines(details, double_backslash=not escaped, width=detail_limit),
        "files": _lines(files, path=True),
        "state_changed": bool(state_changed),
        "drafts_created": int(drafts_created),
        "exit_code": exit_code,
        "next_step": safe_text(next_step if next_step is not None else _worded(spec.next_step, words), 400),
    }
    json_bytes = (json.dumps(record, indent=2, ensure_ascii=True) + "\n").encode("ascii")
    md_bytes = _markdown(spec, record, _worded(spec.what, words)).encode("utf-8")

    directory = Path(alerts_dir)
    directory.mkdir(parents=True, exist_ok=True)
    stem = f"{moment.strftime('%Y%m%dT%H%M%SZ')}-{_slug(run)}-{spec.slug}"
    for n in range(1, _MAX_SAME_SECOND + 1):
        name = stem if n == 1 else f"{stem}-{n}"
        json_path, md_path = directory / f"{name}.json", directory / f"{name}.md"
        if not _publish(json_bytes, directory, json_path):
            continue
        try:
            published = _publish(md_bytes, directory, md_path)
        except BaseException:
            json_path.unlink(missing_ok=True)  # never leave a json with no md beside it
            raise
        if published:
            return AlertFiles(json_path, md_path)
        json_path.unlink(missing_ok=True)  # we wrote it a moment ago; the md name was taken, so try the next one
    raise RuntimeError(f"{_MAX_SAME_SECOND} alerts of one kind in one second: cannot find a free file name")
