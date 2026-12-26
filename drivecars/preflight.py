"""Preflight: check every input and the backend before the run touches any state or calls any bot.

``preflight(inbox, loaded, backend)`` reads each input through the source readers (so the checks are exactly what the run
will see: the file exists, is UTF-8 text with or without a BOM, has a header with the columns the config needs, is not
empty, and most of its rows parse) and checks that the backend can start. It returns a ``PreflightResult`` and lists
*every* problem it finds, each with a one-line reason; it never stops at the first. It opens no store, writes no file
and calls no bot. ``write_preflight_alerts`` turns the problems into alert files (``alerts.py``).

Exit codes (a contract; 2 means only the input fail-safe):

* 0 clean. 10 completed with quarantined rows (the run goes on, a person should read the warning).
* 2 an input fails: a required file is missing or unreadable, a file that is present is unreadable (even an optional
  one: a broken replies file could be hiding a STOP), or too few rows parse.
* 3 config: only ``config_failure``, for a ConfigError at load. ``preflight`` itself never returns 3.
* 4 the backend is unavailable (``BackendUnavailable``): the api backend has no key, or ``claude`` cannot be found
  (``resolve_claude_exe`` raises BackendUnavailable for every way the program can be missing).
When an input and the backend both fail, 2 wins; every problem is still listed.

What is optional: the changes and replies files (day 1 has neither); a missing one is a WARN line that does not change
the exit code. Everything else is required. A listing source with ``empty_file: fail`` must have at least one usable row.
Blank rows never count against the parse rate; at least ``MIN_PARSE_RATE`` of the other rows must parse.

Money cells a listing source holds, and the prices of new listings in the changes file, that give no price although
they have a digit (another currency than the pack's ``currency``, or digits that are no amount) are one WARN line per
file, column and kind (``money_warning``), the same for sources check, doctor and run. It does not change the exit code either; a cell with no digit (POA) says nothing.

Key hygiene: the only question asked about ``ANTHROPIC_API_KEY`` is whether it is set and not blank, through the same
``ApiBackend`` code a real run uses, with a stand-in client factory so no client is ever built. The value is never
put in a message, a log or an alert, and the problem text is always exactly "ANTHROPIC_API_KEY: missing".
"""

from __future__ import annotations

import shutil
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from drivecars.alerts import AlertFiles, display_path, safe_path, safe_text, write_alert
from drivecars.config import ConfigError, ListingSource, Loaded
from drivecars.exitcodes import EXIT_BACKEND_UNAVAILABLE, EXIT_INPUT_FAILSAFE, EXIT_OK, EXIT_WARNINGS
from drivecars.exitcodes import EXIT_CONFIG_INVALID as EXIT_CONFIG
from drivecars.inputs import read_changes_counted, read_dnc, read_events, read_replies
from drivecars.llm import BACKEND_NAMES
from drivecars.llm.api import KEY_VARIABLE, ApiBackend
from drivecars.llm.base import BackendUnavailable
from drivecars.llm.claude_code import resolve_claude_exe
from drivecars.models import InputUnreadable, ReadSettings, RowError, row_error_counts
from drivecars.parse import FOREIGN
from drivecars.rules import show_value
from drivecars.sources import UnreadMoney, read_listing_source

_STOP_ORDER = (EXIT_INPUT_FAILSAFE, EXIT_BACKEND_UNAVAILABLE)

MIN_PARSE_RATE = 0.5  # of the rows that are not blank, at least this share must parse (a wrong delimiter reads 0%)
OPTIONAL_INPUTS: tuple[str, ...] = ("changes", "replies")  # a missing file is a WARN; a present one must still be readable
_SHOWN_ROW_ERRORS = 3


@dataclass(frozen=True)
class Problem:
    """One thing that stops the run. ``message`` names it, ``reason`` is one line saying why, ``file`` is the input file."""

    kind: str  # an alert kind
    message: str
    reason: str
    exit_code: int
    file: str = ""

    def __str__(self) -> str:
        return f"{self.message} - {self.reason}"


@dataclass(frozen=True)
class InputCheck:
    """What preflight found for one input. ``data`` is what the reader returned, kept so the run need not read twice.

    ``status`` is "ok", "absent" (an optional file that is not there) or "failed". ``rows`` counts usable rows,
    ``invalid`` the quarantined ones and ``blank`` the empty ones (which never count against the parse rate).
    """

    name: str
    kind: str  # source | events | changes | replies | dnc
    file: str
    path: Path = field(repr=False)  # not shown in a repr: it may be an absolute local path
    required: bool
    status: str
    rows: int = 0
    invalid: int = 0
    blank: int = 0
    data: tuple[Any, ...] = field(default=(), repr=False)
    row_errors: tuple[RowError, ...] = ()
    # The WARN lines about money cells the reader could not read (also in the result's ``warnings``): sources check
    # prints them under the input's own line.
    money_warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class PreflightResult:
    """The outcome. ``exit_code`` is what the run exits with if it stops here: 0, 10 (ok but rows were quarantined), 2, 3 or 4.

    ``warnings`` are the WARN lines to print; ``backend_checks`` say only "set" or "found" for what was checked.
    """

    ok: bool
    exit_code: int
    problems: tuple[Problem, ...]
    inputs: tuple[InputCheck, ...]
    warnings: tuple[str, ...] = ()
    backend_checks: tuple[str, ...] = ()


# What an input's reader gives: its rows (items, events ...), the quarantined rows and, for a listing source and the
# changes file, the money it could not read.
_Found = tuple[Sequence[Any], Sequence[RowError], Sequence[UnreadMoney]]


@dataclass(frozen=True)
class _Input:
    name: str
    kind: str
    file: str
    required: bool
    allow_empty: bool
    read: Callable[[Path], _Found]


def _source_reader(cfg: ListingSource, catalog: Mapping[str, Sequence[str]], settings: ReadSettings) -> Callable[[Path], _Found]:
    return lambda path: read_listing_source(path, cfg, catalog, settings)


def _no_money(read: Callable[[Path], tuple[Sequence[Any], Sequence[RowError]]]) -> Callable[[Path], _Found]:
    """A reader of a file with no listing prices (events, replies, dnc)."""
    return lambda path: (*read(path), ())


def money_warning(unread: UnreadMoney) -> str:
    """The WARN line for the money cells of one file, column and kind that gave no price, for example
    ``WARN: marketplace.jsonl, price: 3 prices not in AUD, first at row 7 ('US$9,000'); read as no price.``
    The value goes through show_value and the file name through display_path."""
    what = f"not in {unread.currency}" if unread.kind == FOREIGN else "that could not be read"
    count = f"{unread.count} {'price' if unread.count == 1 else 'prices'}"
    shown = (
        f"{safe_path(display_path(unread.file), 120)}, {safe_text(unread.column, 60)}: {count} {what}, "
        f"first at row {unread.line} ({show_value(unread.value)}); read as no price."
    )
    return "WARN: " + safe_text(shown, 400)


def _plan(loaded: Loaded, optional: Collection[str]) -> list[_Input]:
    """Every input the run reads, in the order they are checked: the listing sources, events, changes, replies, dnc."""
    settings = ReadSettings.from_loaded(loaded)
    src = loaded.sources
    plan = [
        _Input(
            key,
            "source",
            cfg.file,
            key not in optional,
            cfg.empty_file == "allow",
            _source_reader(cfg, src.catalog, settings),
        )
        for key, cfg in src.listing_sources.items()
    ]
    # A header with no rows is "nothing today" for these (empty_file is a listing-source setting).
    plan += [
        _Input(
            "events", "events", src.events.file, "events" not in optional, True,
            _no_money(lambda p: read_events(p, src.events, settings)),
        ),
        _Input(
            "changes", "changes", src.changes.file, "changes" not in optional, True,
            lambda p: read_changes_counted(p, src, settings),  # a new listing's price is counted like a source file's
        ),
        _Input(
            "replies", "replies", src.replies.file, "replies" not in optional, True,
            _no_money(lambda p: read_replies(p, src.replies, settings)),
        ),
        _Input(
            "dnc", "dnc", src.dnc.file, "dnc" not in optional, True, _no_money(lambda p: read_dnc(p, src.dnc, settings))
        ),
    ]
    return plan


def _problem(item: _Input, kind: str, reason: str) -> Problem:
    file = safe_path(item.file, 120)
    return Problem(kind, f"{kind}: {safe_text(item.name, 60)} ({file})", safe_text(reason), EXIT_INPUT_FAILSAFE, file)


def _first_errors(errors: Sequence[RowError], count: int) -> str:
    """The first few quarantine reasons, then "and N more" for the rest of the ``count`` rows (more are counted than kept)."""
    first = errors[:_SHOWN_ROW_ERRORS]
    shown = "; ".join(f"{e.ref}: {e.reason}" for e in first)
    return shown + (f"; and {count - len(first)} more" if count > len(first) else "")


def _check_input(
    item: _Input, folder: Path, min_rate: float
) -> tuple[InputCheck, list[Problem], list[str]]:
    path = folder / item.file
    base: dict[str, Any] = {"name": item.name, "kind": item.kind, "file": item.file, "path": path, "required": item.required}
    try:
        data, errors, unread = item.read(path)
    except InputUnreadable as exc:
        if exc.kind == "missing" and not item.required:
            warning = f"WARN: {item.name}: {safe_path(item.file, 120)} not found (optional); nothing to apply from it"
            return InputCheck(**base, status="absent"), [], [warning]
        kind = "missing_source" if exc.kind == "missing" else "unreadable_source"
        return InputCheck(**base, status="failed"), [_problem(item, kind, exc.reason)], []

    invalid_count, blank_count = row_error_counts(errors)  # the true totals: only the first 1,000 of each kind are kept
    usable, total = len(data), len(data) + invalid_count
    outcome: dict[str, Any] = dict(rows=usable, invalid=invalid_count, blank=blank_count, data=tuple(data))
    kept = tuple(e for e in errors if e.kind != "blank")
    if usable == 0 and not invalid_count and not item.allow_empty:
        reason = "has a header but no usable rows (empty_file is fail for this source)"
        return InputCheck(**base, status="failed", **outcome, row_errors=kept), [_problem(item, "unreadable_source", reason)], []
    if invalid_count and (usable / total < min_rate or (usable == 0 and not item.allow_empty)):
        reason = (
            f"only {usable} of {total} rows could be read ({usable / total:.0%}; at least {min_rate:.0%} must read); "
            f"first: {_first_errors(kept, invalid_count)}"
        )
        return InputCheck(**base, status="failed", **outcome, row_errors=kept), [_problem(item, "unreadable_source", reason)], []
    warnings = []
    if invalid_count:
        shown = f"{item.name}: {invalid_count} of {total} rows quarantined (first: {_first_errors(kept, invalid_count)})"
        warnings.append("WARN: " + safe_text(shown))
    money = tuple(money_warning(found) for found in unread)  # a WARN line changes no exit code
    warnings += money
    return InputCheck(**base, status="ok", **outcome, row_errors=kept, money_warnings=money), [], warnings


def _no_client(**_settings: Any) -> None:
    """Stands in for the SDK client factory: preflight asks whether a key is set, and never builds a client."""
    return None


def wired_backends(loaded: Loaded, run_backend: str) -> list[str]:
    """The backends the run's enabled bots will use: each bot's own, else the run's. The map bot is not part of a run."""
    pipeline = loaded.app.pipeline
    names = [pipeline.rank, pipeline.write, pipeline.triage, *pipeline.review]
    used = {
        (bot.meta.backend or run_backend)
        for bot in (loaded.bots.get(name) for name in names)
        if bot is not None and bot.meta.enabled
    }
    return sorted(used or {run_backend})


def _check_backends(
    loaded: Loaded, run_backend: str, environ: Mapping[str, str] | None, which: Callable[[str], str | None]
) -> tuple[list[Problem], list[str]]:
    problems: list[Problem] = []
    notes: list[str] = []
    for name in wired_backends(loaded, run_backend):
        if name == "api":
            try:
                ApiBackend(loaded.app, environ=environ, client_factory=_no_client)
            except BackendUnavailable:
                reason = "the api backend needs it set in the environment; set it yourself (it is never read into a message)"
                problems.append(Problem("backend_unavailable", f"{KEY_VARIABLE}: missing", reason, EXIT_BACKEND_UNAVAILABLE))
            else:
                notes.append(f"{KEY_VARIABLE}: set")
        elif name == "claude-code":
            try:
                resolve_claude_exe(environ=environ, which=which)
            except BackendUnavailable as exc:
                problems.append(Problem("backend_unavailable", "claude: not found", safe_text(exc), EXIT_BACKEND_UNAVAILABLE))
            else:
                notes.append("claude: found")
    return problems, notes


def check_backends(
    loaded: Loaded,
    backend: str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> tuple[tuple[Problem, ...], tuple[str, ...]]:
    """Only the backend half of ``preflight`` (``doctor`` with no inbox): (problems, notes) for every backend the
    run's bots use, as ``preflight`` reports them. It reads the environment and the PATH only: no client is built
    and no program is run."""
    run_backend = backend or loaded.app.backend
    if run_backend not in BACKEND_NAMES:
        raise ValueError(f"unknown backend {safe_text(repr(run_backend), 40)}: use one of {', '.join(BACKEND_NAMES)}")
    problems, notes = _check_backends(loaded, run_backend, environ, which)
    return tuple(problems), tuple(notes)


def preflight(
    inbox: Path | str,
    loaded: Loaded,
    backend: str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] = shutil.which,
    min_parse_rate: float = MIN_PARSE_RATE,
    optional: Collection[str] = OPTIONAL_INPUTS,
) -> PreflightResult:
    """Check the inbox and the backend. Reads files and the environment, changes nothing.

    ``backend`` is the run's backend (default: the config's). ``environ`` and ``which`` stand in for the process
    environment and the PATH lookup (tests pass fakes). ``optional`` names the inputs that may be absent.
    """
    run_backend = backend or loaded.app.backend
    if run_backend not in BACKEND_NAMES:
        raise ValueError(f"unknown backend {safe_text(repr(run_backend), 40)}: use one of {', '.join(BACKEND_NAMES)}")
    folder = Path(inbox)
    problems: list[Problem] = []
    warnings: list[str] = []
    checks: list[InputCheck] = []
    if not folder.is_dir():
        shown = safe_path(display_path(inbox, loaded.root), 120)  # never resolved; inside the root it is shown relative
        reason = "the inbox is not a folder that exists"
        problems.append(Problem("missing_source", f"missing_source: inbox ({shown})", reason, EXIT_INPUT_FAILSAFE, shown))
    else:
        for item in _plan(loaded, optional):
            check, found, notes = _check_input(item, folder, min_parse_rate)
            checks.append(check)
            problems += found
            warnings += notes
    backend_problems, backend_notes = _check_backends(loaded, run_backend, environ, which)
    problems += backend_problems

    if problems:
        codes = {p.exit_code for p in problems}
        exit_code = next((c for c in _STOP_ORDER if c in codes), max(codes))
    else:
        exit_code = EXIT_WARNINGS if any(c.invalid for c in checks) else EXIT_OK
    return PreflightResult(not problems, exit_code, tuple(problems), tuple(checks), tuple(warnings), tuple(backend_notes))


def config_failure(error: ConfigError) -> PreflightResult:
    """The result for a config that did not load (exit 3): one problem per message the ConfigError carries."""
    problems = []
    for line in error.lines:
        file, _, rest = line.partition(": ")
        shown = safe_path(file, 120)
        problems.append(Problem("config_invalid", f"config_invalid: {shown}", safe_text(rest or line), EXIT_CONFIG, shown))
    return PreflightResult(False, EXIT_CONFIG, tuple(problems), ())


def write_preflight_alerts(
    result: PreflightResult,
    alerts_dir: Path | str,
    *,
    run: str,
    run_date: str | date,
    now: datetime | None = None,
) -> list[AlertFiles]:
    """Write one alert per kind of problem, each listing all the problems of its kind. A result that is ok writes none.

    Preflight runs before any state change, so every alert says no state changed and no drafts were created.
    """
    groups: dict[str, list[Problem]] = {}
    for problem in result.problems:
        groups.setdefault(problem.kind, []).append(problem)
    made = []
    for kind, found in groups.items():
        message = found[0].message if len(found) == 1 else f"{len(found)} problems: " + "; ".join(p.message for p in found)
        made.append(
            write_alert(
                kind,
                alerts_dir,
                run=run,
                run_date=run_date,
                message=message,
                details=[str(p) for p in found],
                files=list(dict.fromkeys(p.file for p in found if p.file)),
                state_changed=False,
                drafts_created=0,
                exit_code=result.exit_code,
                now=now,
                escaped=True,  # the problems were made safe when they were built
            )
        )
    return made
