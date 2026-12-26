"""Command-line entry point: python -m drivecars [--root DIR] [-q | -v] <command> ...

Commands: `run` (one daily cycle); `queue`, `show`, `approve`, `reject`, `approvals`, `outbox`, `status`, `doctor` and
`reset`; `config schema`; `sources add` and `sources check`; `bots list|show|add|set|remove|test` (drivecars.bots);
`eval` (drivecars.evals: exit 5 when a bot is below its threshold or a must-pass case fails).

Exit codes are a contract: 0 clean, 10 completed with warnings (for approve, reject and approvals: some id or row was
refused, each with its reason, or the decisions were saved but the outbox file could not be rewritten; for reset:
configured paths outside its four folders were left in place), 1 crash, nothing kept (or a reset that could not
finish), 2 input fail-safe (an inbox, approvals file or body file that is missing, unreadable, too large or not
UTF-8; or a spend ledger that cannot be read before a paid call; nothing changed), 3 config invalid (or a run over the cost cap), 4 backend unavailable, 5 an eval below its
threshold, 64 a mistake on the command line (reset without --yes too), 75 another run is in progress (run, approve,
reject, approvals and reset --yes hold the single-run lock, the file .drivecars-run.lock in the workspace folder, see
drivecars.runlock; a second one stops at once, changes nothing and exits 75. A dry run and the commands that only
read never take it).

Every value from a file, a bot or the store is shown through ``show_value`` (or ``report.neutral`` as the last guard
of each line), and every path through ``display_path`` then ``safe_path``, so no command prints a raw control
character or a local folder. A relative path the user types (an inbox, an approvals file, a body file) is read from
--root, as the run reads its inbox, and shown as typed. Commands that only read never create state/: with no state
store yet they say so. `reset` deletes only state/, runs/, outbox/ and alerts/ under the workspace: it moves them all
aside first (or none, deleting nothing), and never follows a symbolic link or a junction out of the workspace.
"""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import stat
import sys
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from datetime import UTC, date, datetime
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple, NoReturn

from drivecars import __version__, mcp_server
from drivecars.alerts import display_path, next_command, quoted_arg, safe_path
from drivecars.config import PRICE_ASK, SOURCES_FILE, ConfigError, Loaded, load_config, write_schemas

# The exit codes. EXIT_REFUSED (10): approve, reject, approvals: some id or row was refused (the others
# applied). EXIT_USAGE (64): a mistake on the command line (exit 2 is reserved for the input fail-safe).
from drivecars.exitcodes import (
    EXIT_BACKEND_UNAVAILABLE,
    EXIT_BUSY,
    EXIT_CONFIG_INVALID,
    EXIT_CRASH,
    EXIT_OK,
    EXIT_USAGE,
)
from drivecars.exitcodes import EXIT_INPUT_FAILSAFE as EXIT_INPUT
from drivecars.exitcodes import EXIT_WARNINGS as EXIT_REFUSED
from drivecars.llm import BACKEND_NAMES, BotGateway
from drivecars.llm.base import Backend, BackendUnavailable
from drivecars.llm.claude_code import claude_version, resolve_claude_exe
from drivecars.models import ORIGIN_CHANGE, Item, Request
from drivecars.preflight import check_backends, preflight, wired_backends
from drivecars.queue import (
    ALL,
    ENQUIRY,
    KINDS,
    MAX_APPROVALS_BYTES,
    MAX_APPROVALS_ROWS,
    ApprovalPolicy,
    ContactRecorder,
    DraftCheck,
    Outcome,
    apply_approvals_file,
    approve,
    approve_edited,
    attention_flags,
    edit_hint,
    export_outbox,
    list_queue,
    refusal_history,
    reject,
    show,
)
from drivecars.report import neutral, read_run_log
from drivecars.rules import Policy, show_value, unmet_needs
from drivecars.runlock import RunInProgress, RunLock, acquire
from drivecars.store import QueueRow, Store
from drivecars.validators import (
    DraftFacts,
    draft_problems,
    draft_refusal,
    edit_validator,
    enquiry_facts,
    facts_digest,
    facts_from_kept,
    names_added,
)
from drivecars.words import Words, capitalized, hand_off_by

_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)
_TOKEN = re.compile(r"[\w.:+@-]+", re.ASCII)
RESET_FOLDERS = ("state", "runs", "outbox", "alerts")  # the only folders reset deletes, always under the root
MAX_BODY_BYTES = 65_536  # an edited body file; the validator caps the text itself much lower
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_PATH_CHARS = 160
_LIST_ALERTS = 5  # status shows the newest alerts, then a count
_ASIDE_PREFIX = ".drivecars-reset-"  # reset moves each folder aside, inside the workspace, before deleting it
_ASIDE = re.compile(r"\.drivecars-reset-(?:state|runs|outbox|alerts)-\d{8}T\d{6}(?:-\d+)?", re.ASCII)
_OUTPUT_PATHS = ("state", "activity", "cache", "runs", "alerts", "outbox")  # paths.* a run writes to

COMMANDS: dict[str, str] = {
    "run": "Run one daily cycle for a run date and an inbox folder",
    "queue": "List the pending queue items (--all: every state)",
    "show": "Show one queue item in full",
    "approve": "Approve queue items (approved items go to the outbox)",
    "reject": "Reject queue items",
    "approvals": "Apply an approvals file (CSV: item_id, decision, by, note)",
    "outbox": "Write outbox/outbox.jsonl from the approved items",
    "status": "Show the last run, the queue, today's spend, the alerts and the pause switch",
    "doctor": "Check the config and an inbox without changing state",
    "config": "Config tools (config schema writes the JSON Schemas for the YAML files)",
    "sources": "Add a listing file to the config (sources add) or read every input of an inbox (sources check)",
    "reset": "Delete state/, runs/, outbox/ and alerts/ (needs --yes)",
    "bots": "List, add, change, test or remove bots",
    "dashboard": "Serve the live dashboard on 127.0.0.1",
    "eval": "Run the bot eval set",
}
IMPLEMENTED = ("run", "queue", "show", "approve", "reject", "approvals", "outbox", "status", "doctor", "config", "bots", "sources", "reset", "dashboard", "eval")


class _Usage(Exception):
    """A mistake on the command line found after parsing (exit 64)."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


_now: Callable[[], datetime] = _utc_now  # the clock for decision times and "today"; tests may replace it


def exit_code_for(exc: BaseException) -> int:
    """The exit code for an exception that reached the command line: 3 for a config error, 4 for a backend that
    cannot be used, else 1. Every command that loads the config or builds a backend maps its failures through this."""
    if isinstance(exc, ConfigError):
        return EXIT_CONFIG_INVALID
    if isinstance(exc, BackendUnavailable):
        return EXIT_BACKEND_UNAVAILABLE
    return EXIT_CRASH


def build_gateway(
    loaded: Loaded,
    root: Path,
    *,
    backend: str,
    use_cache: bool = True,
    day_spent: float = 0.0,
    backends: Mapping[str, Backend] | None = None,
) -> BotGateway:
    """The bot client for a command, with every backend its bots use built up front, so a missing key or program
    raises BackendUnavailable (exit 4 through ``exit_code_for``) before anything is written."""
    from drivecars.pipeline import make_gateway  # the run module builds it the same way

    return make_gateway(loaded, root, backend=backend, use_cache=use_cache, day_spent=day_spent, backends=backends)


def _configure_console() -> None:
    """Windows consoles default to a legacy code page; print UTF-8 and never crash on a character."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]  # sys.stdout and sys.stderr are typed TextIO, which has no reconfigure
        except (AttributeError, ValueError):
            pass


def _say(text: str = "") -> None:
    """One output line. Its values were shown through show_value already; ``neutral`` is the last guard."""
    print(neutral(text))


def _warn(text: str) -> None:
    print(neutral(text), file=sys.stderr)


def _token(value: Any, limit: int = 80) -> str:
    """A code-made value (a kind, a state, a flag, a queue id, a time, a model name): plain when it is one token of
    letters, digits and ``_ . : + @ -``, which cannot forge a word or a line; anything else through show_value."""
    text = "" if value is None else str(value)
    return text if len(text) <= limit and _TOKEN.fullmatch(text) else show_value(text, limit)


def _text(value: Any, limit: int) -> str:
    """Code-made prose that may quote values (a refusal reason): clipped, hidden characters escaped."""
    text = neutral(value)
    return text if len(text) <= limit else text[: limit - 3] + "..."


# ---------------------------------------------------------------------------------------------------------
# The parser
# ---------------------------------------------------------------------------------------------------------


class _Parser(argparse.ArgumentParser):
    """argparse exits with 2 on a usage error; drivecars uses 64, because 2 means a missing input file."""

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(EXIT_USAGE, f"{self.prog}: error: {neutral(message)[:300]}\n")


def _iso_date(text: str) -> date:
    """A run date: exactly YYYY-MM-DD, and a real day of the calendar (no 20261221, no week dates)."""
    try:
        if not _ISO_DATE.fullmatch(text):
            raise ValueError(text)
        return date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a date (use YYYY-MM-DD): {text[:20]!r}") from None


def _port(text: str) -> int:
    """A TCP port for `dashboard --port`: a whole number from 0 (the system picks one) to 65535."""
    try:
        port = int(text)
    except ValueError:
        port = -1
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError(f"not a port (use a whole number from 0 to 65535): {text[:20]!r}")
    return port


def _add_run_arguments(command: argparse.ArgumentParser) -> None:
    command.add_argument("--date", required=True, type=_iso_date, help="the run date, YYYY-MM-DD")
    command.add_argument("--inbox", required=True, help="the folder holding the day's files (relative: from --root)")
    command.add_argument("--label", default=None, help="a short name for the run id (default: the inbox folder's name)")
    command.add_argument("--backend", choices=BACKEND_NAMES, default=None, help="overrides backend: in the config")
    command.add_argument("--no-cache", action="store_true", help="do not answer bot calls from state/llm_cache")
    command.add_argument("--dry-run", action="store_true", help="do everything, then roll it back (writes dry_run.md)")
    command.add_argument(
        "--force-budget", action="store_true", help="run even when the cost estimate is over max_cost_usd_per_run"
    )
    command.add_argument(
        "--via-mcp", action="store_true",
        help="make the run's hand-off writes through an in-process MCP client (needs the fastmcp extra)",
    )  # fmt: skip


def _add_arguments(name: str, command: argparse.ArgumentParser) -> None:
    if name == "run":
        _add_run_arguments(command)
    elif name == "queue":
        command.add_argument("--all", action="store_true", help="every item, whatever its state")
    elif name == "show":
        command.add_argument("item", help="a queue item id, such as Q3")
    elif name == "approve":
        command.add_argument("ids", nargs="*", metavar="ID", help="queue item ids, such as Q1 Q2")
        command.add_argument("--all", action="store_true", help="every pending item (with --kind: of those kinds)")
        command.add_argument("--kind", action="append", metavar="KIND",
                             help="only items of this kind, as `queue` names it (repeatable)")  # fmt: skip
        command.add_argument("--by", required=True, help="the name of the person approving (required)")
        command.add_argument("--note", default=None, help="a note kept with the decision")
        command.add_argument("--edit", default=None, metavar="ID", help="approve this one item with an edited body")
        command.add_argument("--body-file", default=None, help="the edited body, UTF-8 text (with --edit)")
        command.add_argument("--inbox", default=None, help="the day's files, to check an edited enquiry")
        command.add_argument(
            "--via-mcp", action="store_true",
            help="record each approved contact through an in-process MCP client's log_contact (needs the fastmcp extra)",
        )  # fmt: skip
    elif name == "reject":
        command.add_argument("ids", nargs="+", metavar="ID", help="queue item ids, such as Q1 Q2")
        command.add_argument("--by", required=True, help="the name of the person rejecting (required)")
        command.add_argument("--reason", required=True, help="why (kept with the decision)")
    elif name == "approvals":
        command.add_argument("file", help="CSV with item_id, decision (approve or reject), by and note")
    elif name == "doctor":
        command.add_argument("--inbox", default=None, help="also preflight this inbox (relative: from --root)")
        command.add_argument("--backend", choices=BACKEND_NAMES, default=None, help="the backend to check")
    elif name == "reset":
        command.add_argument("--yes", action="store_true", help="really delete (without it: list what would go)")
    elif name == "config":
        actions = command.add_subparsers(dest="config_action", metavar="<action>")
        actions.add_parser("schema", help="Write JSON Schemas to config/schemas/", allow_abbrev=False)
    elif name == "bots":
        from drivecars import bots

        bots.add_arguments(command)
    elif name == "eval":
        from drivecars import evals

        evals.add_arguments(command)
    elif name == "dashboard":
        command.add_argument("--port", type=_port, default=None, metavar="PORT",
                             help="port to listen on (default: dashboard.port in config/drivecars.yaml; 0 picks a free one)")  # fmt: skip
    elif name == "sources":
        actions = command.add_subparsers(dest="sources_action", metavar="<action>", parser_class=_Parser)
        add = actions.add_parser("add", help="Propose a sources.yaml entry for a file (--write saves it)", allow_abbrev=False)
        add.add_argument("file", help="the listing file or a pattern in its name, such as listings_*.csv (relative: from --root)")
        add.add_argument("--name", default=None, help="the source's name in sources.yaml (default: from the file name)")
        add.add_argument("--write", action="store_true", help="save the entry (a backup of sources.yaml is made first)")
        add.add_argument("--backend", choices=BACKEND_NAMES, default=None, help="the backend for the mapper bot")
        add.add_argument("--yes", action="store_true",
                         help="really ask the mapper bot on a paid backend (api, claude-code); it counts toward the day budget")  # fmt: skip
        check = actions.add_parser("check", help="Read every listing source of an inbox and report its rows", allow_abbrev=False)
        check.add_argument("--inbox", required=True, help="the folder holding the day's files (relative: from --root)")


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="drivecars",
        description="Daily rule checks, Claude bots and an approval queue for the items a pack's requests ask for.",
        allow_abbrev=False,  # --force must never mean --force-budget
    )
    parser.add_argument("--version", action="version", version=f"drivecars {__version__}")
    parser.add_argument(
        "--root",
        type=Path,
        default=None,
        help="workspace folder holding config/, skills/, bots/ and the outputs (default: current folder)",
    )
    verbosity = parser.add_mutually_exclusive_group()
    verbosity.add_argument("-q", "--quiet", action="store_true", help="print the summary only")
    verbosity.add_argument(
        "-v", "--verbose", action="count", default=0, help="-v adds bot calls, -vv adds debug lines"
    )
    sub = parser.add_subparsers(dest="command", metavar="<command>", parser_class=_Parser)
    for name, help_text in COMMANDS.items():
        command = sub.add_parser(name, help=help_text, description=help_text, allow_abbrev=False)
        _add_arguments(name, command)
    return parser


# ---------------------------------------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------------------------------------


def _root(args: argparse.Namespace) -> Path:
    """The workspace folder: --root, else the current folder."""
    return (args.root if args.root is not None else Path.cwd()).resolve()


def _verbosity(args: argparse.Namespace) -> int | None:
    """0 quiet, 1 normal, 2 verbose, 3 debug; None when no flag was given (the config's console.level decides)."""
    if args.quiet:
        return 0
    if args.verbose:
        return min(1 + args.verbose, 3)
    return None


def _from_root(root: Path, typed: str) -> Path:
    """A path the user typed: an absolute one as typed, a relative one from the root (like the run's inbox)."""
    path = Path(typed)
    return path if path.is_absolute() else root / path


def _shown(path: Path | str, root: Path) -> str:
    """A path for a message: relative to the root inside it, as typed outside it; never a resolved local folder."""
    return safe_path(display_path(path, root), _PATH_CHARS)


def _again(args: argparse.Namespace, *words: str) -> str:
    """A follow-up command, with --root only when one was typed, exactly as typed (``alerts.next_command``, as the
    run's Next lines)."""
    return next_command(None if args.root is None else str(args.root), *words)


def _load(root: Path) -> Loaded:
    """The config; a ConfigError reaches ``main``, which prints it and exits 3."""
    return load_config(root)


def _state_path(root: Path, loaded: Loaded) -> Path:
    return root / loaded.app.paths.state


def _open_store(root: Path, loaded: Loaded) -> Store | None:
    """The state store when it exists, else None: a command never creates state/ just by looking."""
    path = _state_path(root, loaded)
    return Store(path) if path.is_file() else None


def _hold(root: Path, command: str, *, create: bool = False) -> AbstractContextManager[RunLock | None]:
    """The single-run lock for a command that changes state (approve, reject, approvals, reset), held for the whole
    command. When another command holds it, ``RunInProgress`` reaches ``main``, which prints it and exits 75. A
    workspace with no lock file and no state/ folder has never run: there is nothing to protect, so no lock is taken
    and nothing is created (a command never makes files just by looking). ``create``: take it (creating the file)
    whatever the workspace looks like; ``reset`` does so when it has folders to move."""
    return acquire(root, command, create=create, now=_now) or nullcontext()


def _policy(loaded: Loaded) -> ApprovalPolicy:
    block = loaded.app.approvals
    return ApprovalPolicy(recheck_on_approve=block.recheck_on_approve, stale_after_days=block.stale_after_days,
                          auto_approve_internal=block.auto_approve_internal,
                          words=Words.from_pack(loaded.pack))  # fmt: skip


def _decided_at(loaded: Loaded) -> str:
    """A decision time in the pack's timezone, as the run stamps its own decisions."""
    return _now().astimezone(loaded.pack.tzinfo).isoformat(timespec="seconds")


def _flags(row: QueueRow, words: Words) -> str:
    return ", ".join(_token(words.label(flag), 40) for flag in attention_flags(row)) or "none"


def _yes_no(value: Any) -> str:
    return "yes" if value is True else "no" if value is False else _token(value if value is not None else "-", 40)


def _print_outcomes(outcomes: Sequence[Outcome], shown: Callable[[Outcome], str] = lambda outcome: outcome.message,
                    ) -> tuple[int, int]:  # fmt: skip
    """Every outcome on its own line (a refusal with its reason; ``shown`` makes the line); returns (applied,
    refused)."""
    for outcome in outcomes:
        _say(shown(outcome))
    applied = sum(1 for outcome in outcomes if outcome.ok)
    return applied, len(outcomes) - applied


def _export(store: Store, root: Path, loaded: Loaded, args: argparse.Namespace, *, own_command: bool = False) -> bool:
    """Rewrite the outbox file after the decisions were committed. They stay saved whatever happens here: a file that
    cannot be written (held open, a full disk) is reported with how to rewrite it, and False makes the command exit 10,
    never 1 (which means nothing was kept). ``own_command``: this is the outbox command itself, which changed nothing,
    so the message says to free the file and run it again (and the command exits 1)."""
    from drivecars.pipeline import exception_text

    path = root / loaded.app.paths.outbox
    try:
        count = export_outbox(store, path)
    except OSError as exc:
        if own_command:
            _say(f"the outbox file could not be rewritten ({exception_text(exc, root)}); close whatever holds it and "
                 "run this command again")  # fmt: skip
        else:
            _say(f"approved and saved; the outbox file could not be rewritten ({exception_text(exc, root)}); "
                 f"run: {_again(args, 'outbox')}")  # fmt: skip
        return False
    _say(f"outbox: {count} item(s) in {_shown(path, root)}")
    return True


def _read_input_file(root: Path, typed: str, what: str, limit: int, max_rows: int | None = None) -> str | None:
    """A UTF-8 text file the user named, read from the root; None (and the reason printed) when it cannot be used:
    missing, unreadable (held or locked), larger than ``limit`` bytes, more than ``max_rows`` rows, or not UTF-8."""
    path = _from_root(root, typed)
    shown = _shown(typed, root)
    try:
        with path.open("rb") as handle:
            data = handle.read(limit + 1)
    except FileNotFoundError:
        _say(f"refused: {what} not found: {shown}; nothing changed")
        return None
    except OSError as exc:
        _say(f"refused: {what} cannot be read ({show_value(exc.strerror or type(exc).__name__, 80)}): {shown}; "
             "nothing changed")  # fmt: skip
        return None
    if len(data) > limit:
        _say(f"refused: {what} is larger than {limit:,} bytes: {shown}; split it; nothing changed")
        return None
    if max_rows is not None and len(data.splitlines()) - 1 > max_rows:
        _say(f"refused: {what} has more than {max_rows:,} rows: {shown}; split it; nothing changed")
        return None
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        _say(f"refused: {what} is not UTF-8 text: {shown}; nothing changed")
        return None


# ---------------------------------------------------------------------------------------------------------
# run, doctor, config
# ---------------------------------------------------------------------------------------------------------


def _cmd_run(args: argparse.Namespace) -> int:
    """One daily cycle (drivecars.pipeline). It reports its own problems; anything it could not is shown here
    as one line, with the exit code ``exit_code_for`` gives."""
    from drivecars import pipeline

    options = pipeline.RunOptions(
        root=_root(args),
        root_arg=str(args.root) if args.root is not None else None,
        run_date=args.date,
        inbox=args.inbox,
        label=args.label,
        backend=args.backend,
        use_cache=not args.no_cache,
        dry_run=args.dry_run,
        force_budget=args.force_budget,
        via_mcp=args.via_mcp,
        verbosity=_verbosity(args),
        now=lambda: _now(),
    )
    try:
        return pipeline.run(options).exit_code
    except Exception as exc:  # noqa: BLE001 - the last line of defence: one safe line, never a traceback
        print(f"drivecars run: {pipeline.exception_text(exc, options.root)}", file=sys.stderr)
        return exit_code_for(exc)


def _backend_next(args: argparse.Namespace) -> str:
    return (f"Next: set what is missing yourself (a key goes in the environment, never in a file here), then run doctor "
            f"again; or work without it: {_again(args, 'doctor', '--backend fake')} (canned bot answers, no cost), "
            "and run --backend fake the same way")  # fmt: skip


def _claude_version_notes(loaded: Loaded, backend: str | None, root: Path) -> list[str]:
    """doctor's line about the claude program's version, when a bot of the run would use the claude-code backend and the
    program is found (when it is not, the backend problem says so). It runs ``<program> --version`` and nothing else, so
    no model is asked and no state is touched; whatever it finds, the exit code is not changed by it."""
    if "claude-code" not in wired_backends(loaded, backend or loaded.app.backend):
        return []
    try:
        exe = resolve_claude_exe()
    except BackendUnavailable:
        return []
    return [f"claude: {claude_version(exe, root)}"]


def _cmd_doctor(args: argparse.Namespace) -> int:
    """The config and the backend (with the claude program's version when the claude-code backend is in use), then
    (with --inbox) the run's preflight with the same inbox rules: a relative inbox is read from --root and shown as
    typed. It reads files and the environment and writes nothing: no state/, no alerts. Exit 0, 10 (rows would be
    quarantined, or not used because a field is not given), 2 (an input fail-safe), 3 (config, or a mapping under which a
    run would use no row of a source) or 4 (backend), in the order 2, 3, 4, 10, 0."""
    root = _root(args)
    loaded = _load(root)
    _say("config: OK")
    for warning in loaded.warnings:
        _say(f"warning: {warning}")
    app = loaded.app
    if args.inbox is None:
        problems, notes = check_backends(loaded, args.backend)
        for note in (*notes, *_claude_version_notes(loaded, args.backend, root)):
            _say(f"backend: {note}")
        for problem in problems:
            _say(f"problem: {problem}")
        if problems:
            _say(_backend_next(args))
            return EXIT_BACKEND_UNAVAILABLE
        return EXIT_OK
    checked = preflight(_from_root(root, args.inbox), loaded, args.backend, min_parse_rate=app.inputs.min_parse_rate,
                        optional=tuple(app.inputs.optional))  # fmt: skip
    from drivecars import onboard

    _say(f"inbox: {_shown(args.inbox, root)}")
    gaps = []
    for check in checked.inputs:
        rows = f": {check.rows} row(s)" + (f", {check.invalid} quarantined" if check.invalid else "")
        _say(f"  {_token(check.name, 40)} ({_token(check.file, 80)}): {_token(check.status, 20)}"
             f"{rows if check.status == 'ok' else ''}")  # fmt: skip
        if check.kind == "source" and check.status == "ok":  # the same lines sources check prints under the source
            found = onboard.source_gaps(loaded, loaded.sources.listing_sources[check.name], check.path, check.data)
            for line in found.lines:
                _say(f"    {line}")
            gaps.append((check, found))
    for warning in checked.warnings:
        _say(warning)
    for note in (*checked.backend_checks, *_claude_version_notes(loaded, args.backend, root)):
        _say(f"backend: {note}")
    for problem in checked.problems:
        _say(f"problem: {problem}")
    if any(problem.exit_code == EXIT_BACKEND_UNAVAILABLE for problem in checked.problems):
        _say(_backend_next(args))
    # 2 (an input fails) comes first, then 3 (a run would use no row of a source), then 4 (the backend), then 10
    code = checked.exit_code
    skipping = any(found.lines for _check, found in gaps)
    unused = [(check, found) for check, found in gaps if found.all_rows]
    if code != EXIT_INPUT and unused:
        code = EXIT_CONFIG_INVALID
    elif code == EXIT_OK and skipping:
        code = EXIT_REFUSED
    quarantining = any(check.invalid for check in checked.inputs)
    would = "quarantine or not use" if skipping and quarantining else "not use" if skipping else "quarantine"
    verdict = {
        EXIT_OK: "ready",
        EXIT_REFUSED: f"ready, with rows a run would {would}",
    }.get(code, "a run would stop")
    if code == EXIT_CONFIG_INVALID and unused:  # true whether or not the backend is ready: it names the source and what to map
        verdict = "; ".join(
            f"a run would not use any row of {_token(check.name, 40)} ({_token(check.file, 80)}): map {', '.join(found.fields)} in {SOURCES_FILE}"
            for check, found in unused
        )
    _say(f"doctor: exit {code} ({verdict})")
    return code


def _cmd_config(args: argparse.Namespace) -> int:
    """`config schema`: write the JSON Schemas the YAML files point at."""
    if args.config_action != "schema":
        print("usage: drivecars config schema", file=sys.stderr)
        return EXIT_USAGE
    root = _root(args)
    for path in write_schemas(root):
        print(f"wrote {path.relative_to(root).as_posix()}")
    return EXIT_OK


def _cmd_sources(args: argparse.Namespace) -> int:
    """`sources add <file>` proposes (and with --write saves) a sources.yaml entry; `sources check --inbox DIR` reads
    every listing source. The work is in ``drivecars.onboard``; a relative path is read from --root and shown as typed."""
    if args.sources_action not in ("add", "check"):
        print("usage: drivecars sources {add,check} ...", file=sys.stderr)
        return EXIT_USAGE
    from drivecars import onboard

    root = _root(args)
    loaded = _load(root)
    io = onboard.Io(
        say=_say,
        shown=lambda path: _shown(path, root),
        from_root=lambda typed: _from_root(root, typed),
        again=lambda *words: _again(args, *words),
        now=lambda: _now(),
    )
    if args.sources_action == "check":
        return onboard.run_check(loaded, root, inbox=args.inbox, io=io)
    return onboard.run_add(loaded, root, file=args.file, name=args.name, write=args.write, backend=args.backend, io=io,
                           yes=args.yes)  # fmt: skip


# ---------------------------------------------------------------------------------------------------------
# queue, show
# ---------------------------------------------------------------------------------------------------------


def _queue_line(row: QueueRow, words: Words, *, with_state: bool) -> str:
    state = f"{_token(row.state, 12):<10}" if with_state else ""
    deal = show_value(row.request_id or "-", 40)
    to = show_value(row.recipient or "-", 60)
    kind = _token(words.label(row.kind), 20)
    return f"{_token(row.item_id, 12):<5} {state}{kind:<17} {deal:<8} to {to}  flags: {_flags(row, words)}"


def _cmd_queue(args: argparse.Namespace) -> int:
    root = _root(args)
    loaded = _load(root)
    store = _open_store(root, loaded)
    if store is None:
        _say("No queue yet: no run has written the state store.")
        return EXIT_OK
    with store:
        rows = list_queue(store, state=None if args.all else "pending")
    words = Words.from_pack(loaded.pack)
    for row in rows:
        _say(_queue_line(row, words, with_state=args.all))
    if args.all:
        states = {state: sum(1 for row in rows if row.state == state) for state in ("pending", "approved", "rejected",
                                                                                     "withdrawn")}  # fmt: skip
        _say(", ".join(f"{count} {state}" for state, count in states.items()))
    else:
        _say(f"{len(rows)} pending")
    if rows:
        _say(f"Next: {_again(args, 'show', _token(rows[0].item_id, 12))} (then approve or reject)")
    return EXIT_OK


def _cmd_show(args: argparse.Namespace) -> int:
    """One item in full: its body, provenance and attention flags. The body is what was queued (code text and checked
    bot text); a flagged listing's own text is never in it."""
    root = _root(args)
    loaded = _load(root)
    words = Words.from_pack(loaded.pack)
    store = _open_store(root, loaded)
    view = None
    if store is not None:
        with store:
            view = show(store, args.item)
    if view is None:
        _say(f"refused: no queue item {show_value(args.item, 40)}")
        return EXIT_REFUSED
    row = view.row
    meta = row.meta if isinstance(row.meta, dict) else {}
    provenance: Any = meta.get("provenance") if isinstance(meta.get("provenance"), dict) else {}
    target = show_value(row.target_item_id or "-")
    if row.unit_key and row.unit_key != row.target_item_id:
        target += f" / {words.unit} {show_value(row.unit_key)}"
    _say(f"{_token(row.item_id, 12)} {_token(words.label(row.kind), 20)} ({_token(row.state, 12)})")
    _say(f"{capitalized(words.request)}: {show_value(row.request_id or '-')}")
    _say(f"Approver: {show_value(row.approver or '-')}")
    _say(f"To: {show_value(row.recipient or '-', 80)}")
    _say(f"Listing: {target}")
    _say(f"Flags: {_flags(row, words)}")
    by = hand_off_by(provenance, lambda name: _token(name, 40), is_hand_off=row.kind == "handoff") or _token(
        provenance.get("bot") or "code", 40
    )
    _say(f"Written by: {by}; model: {_token(provenance.get('model_used') or '-', 60)}; "
         f"effort: {_token(provenance.get('effort') or '-', 20)}; cached: {_yes_no(provenance.get('cached'))}; "
         f"fallback used: {_yes_no(provenance.get('fallback_used'))}")  # fmt: skip
    _say(f"  prompt hash: {_token(provenance.get('prompt_hash') or '-')}; "
         f"rules hash: {_token(provenance.get('rules_hash') or '-')}")  # fmt: skip
    _say(f"Created in run: {_token(row.created_run or '-')}")
    if row.state != "pending":
        note = f"; note: {show_value(row.decision_note, 200)}" if row.decision_note else ""
        _say(f"Decided: {_token(row.state, 12)} by {show_value(row.decided_by or '-', 64)} at "
             f"{_token(row.decided_at or '-', 40)}{note}")  # fmt: skip
    warned = meta.get("edit_warnings")
    if isinstance(warned, list) and warned:
        _say(f"Approved with warnings: {'; '.join(_text(warning, 160) for warning in warned)}")
    if view.outbox is not None:
        _say(f"Released to the outbox at {_token(view.outbox.released_at, 40)}")
    if view.contact is not None:
        _say(f"Contact recorded: {_token(view.contact.contact_key, 80)} at {_token(view.contact.contacted_at, 40)}")
    for refusal in refusal_history(row):
        _say(f"Refused at {_token(refusal.get('at'), 40)} ({show_value(refusal.get('by'), 64)}): "
             f"{_text(refusal.get('reason'), 300)}")  # fmt: skip
    if row.body_original is not None:
        _say("Edited: yes (the first draft is kept)")
    _say("--- body ---")
    for line in row.body.splitlines() or [""]:
        _say(line)
    _say("--- end ---")
    return EXIT_OK


# ---------------------------------------------------------------------------------------------------------
# approve, reject, approvals, outbox
# ---------------------------------------------------------------------------------------------------------


def _approve_check(args: argparse.Namespace) -> None:
    chosen = [bool(args.ids), args.all, args.edit is not None]
    if sum(chosen) != 1:
        raise _Usage("give item ids, --all or --edit ID (exactly one of them)")
    if (args.edit is None) != (args.body_file is None):
        raise _Usage("--edit ID and --body-file FILE go together")
    if args.edit is not None and args.kind:
        raise _Usage("--kind selects among many items; --edit approves one")
    if args.inbox is not None and args.edit is None:
        raise _Usage("--inbox is only for checking an edited enquiry (--edit)")


@contextmanager
def _contacts_through_mcp(
    args: argparse.Namespace, store: Store, loaded: Loaded, at: str
) -> Iterator[tuple[ContactRecorder | None, Counter[str] | None]]:
    """``approve --via-mcp``: each approved enquiry's contact is recorded through ``log_contact`` on an in-process MCP
    client, which writes on this store inside approve's own transaction (a savepoint). Yields (the recorder, the call
    counts); (None, None) without the flag. The client is closed on the way out, whatever happened."""
    if not args.via_mcp:
        yield None, None
        return
    bridge = mcp_server.McpBridge(mcp_server.ApprovalTools(store, at=at, words=Words.from_pack(loaded.pack)))

    def record(item_id: str) -> None:
        done = bridge.call("log_contact", item_id=item_id)
        if not done.get("ok"):  # approve's own contact checks ran in this transaction, so a refusal is a bug: undo it
            raise RuntimeError(f"{item_id}: log_contact refused after the approval: {done.get('reason')}")

    try:
        yield record, bridge.calls
    finally:
        bridge.close()


def _say_mcp_calls(calls: Counter[str] | None) -> None:
    if calls is not None:
        _say(f"mcp calls: log_contact {calls['log_contact']}")


def _kinds_chosen(given: list[str] | None, words: Words) -> list[str] | None:
    """``--kind`` names as the pack shows them (``queue`` prints the labels); the engine's ids work too."""
    if not given:
        return given
    known = {**{kind: kind for kind in KINDS}, **{words.label(kind): kind for kind in KINDS}}
    unknown = [name for name in given if name not in known]
    if unknown:
        raise _Usage(f"--kind {_token(unknown[0], 40)}: not a kind of item; use one of {', '.join(words.label(k) for k in KINDS)}")
    return [known[name] for name in given]


def _cmd_approve(args: argparse.Namespace) -> int:
    _approve_check(args)
    if args.via_mcp and mcp_server.fastmcp_missing():  # first of all: no lock, nothing read or changed
        _say(mcp_server.missing_line("--via-mcp"))
        return EXIT_BACKEND_UNAVAILABLE
    root = _root(args)
    loaded = _load(root)
    args.kind = _kinds_chosen(args.kind, Words.from_pack(loaded.pack))
    with _hold(root, "approve"):
        return _approve(args, root, loaded)


def _approve(args: argparse.Namespace, root: Path, loaded: Loaded) -> int:
    if args.edit is not None:
        return _approve_edit(args, root, loaded)
    store = _open_store(root, loaded)
    if store is None:
        if args.all:
            _say("0 approved: nothing is pending (no run has written the state store)")
            return EXIT_OK
        for item in args.ids:
            _say(f"{show_value(item, 40)} refused: unknown item (no run has written the state store)")
        return EXIT_REFUSED
    saved = True
    at = _decided_at(loaded)
    with store, _contacts_through_mcp(args, store, loaded, at) as (record_contact, calls):
        outcomes = approve(store, ALL if args.all else list(args.ids), by=args.by, at=at, policy=_policy(loaded),
                           kinds=args.kind, note=args.note, record_contact=record_contact,
                           draft_check=_draft_check(loaded, store))  # fmt: skip
        applied, refused = _print_outcomes(outcomes, _console_line(args, root, store))
        if applied:
            saved = _export(store, root, loaded, args)
    _say(f"{applied} approved, {refused} refused" if outcomes else "0 approved: nothing is pending")
    _say_mcp_calls(calls)
    return EXIT_REFUSED if refused or not saved else EXIT_OK


def _approve_edit(args: argparse.Namespace, root: Path, loaded: Loaded) -> int:
    """``approve --edit ID --body-file FILE``: the edited body passes ``validators.edit_validator`` (a seller enquiry
    against its listing's facts, read from --inbox and matched to the draft's facts digest) before it is stored; the
    first draft is kept."""
    body = _read_input_file(root, args.body_file, "body file", MAX_BODY_BYTES)
    if body is None:
        return EXIT_INPUT
    store = _open_store(root, loaded)
    if store is None:
        _say(f"{show_value(args.edit, 40)} refused: unknown item (no run has written the state store)")
        return EXIT_REFUSED
    saved = True
    with store:
        view = show(store, args.edit)
        if view is None:
            _say(f"{show_value(args.edit, 40)} refused: no such queue item")
            return EXIT_REFUSED
        row = view.row
        policy = Policy.from_loaded(loaded)
        if row.kind == ENQUIRY and row.state == "pending":
            if args.inbox is None:
                raise _Usage(f"an edited {policy.words.counterparty} enquiry is checked against its listing's facts: "
                             "add --inbox DIR (the day's files)")  # fmt: skip
            facts = _enquiry_facts(root, loaded, store, row, args.inbox, policy)
            if isinstance(facts, int):
                return facts
            validate = edit_validator(policy.rules, facts)
        else:
            validate = edit_validator(policy.rules)
        warnings = [_ask_warning(ask, policy) for ask in validate.missing_asks(row.kind, body.strip())]
        at = _decided_at(loaded)
        with _contacts_through_mcp(args, store, loaded, at) as (record_contact, calls):
            outcome = approve_edited(store, str(row.item_id), body, by=args.by, at=at, policy=_policy(loaded),
                                     validate=validate, note=args.note, warnings=warnings,
                                     record_contact=record_contact)  # fmt: skip
        _print_outcomes([outcome])
        if outcome.ok:
            for warning in warnings:
                _say(f"warning: {_token(row.item_id, 12)} {warning} (approved as edited; check it before it is sent)")
            saved = _export(store, root, loaded, args)
        _say_mcp_calls(calls)
    # Approved with warnings exits 10 like a refusal, so a script notices; the warnings are kept with the approval.
    return EXIT_OK if outcome.ok and saved and not warnings else EXIT_REFUSED


def _ask_warning(ask: str, policy: Policy) -> str:
    """A question an edited enquiry leaves out (``EditCheck.missing_asks``), in plain words."""
    if ask == "available":
        return f"does not ask whether the {policy.word('unit')} is still available"
    if ask == "condition":
        return "does not ask about its condition"
    if ask == PRICE_ASK:
        return "does not ask for the asking price"
    return f"does not ask about the {ask.replace('_', ' ')}"


def _enquiry_facts(root: Path, loaded: Loaded, store: Store, row: QueueRow, inbox: str, policy: Policy) -> Any:
    """The facts an edited seller enquiry is checked against, rebuilt as the run builds them (``enquiry_facts``): its
    listing from the inbox's files (with the stored overlay on top), its deal from the store, and every other listing
    id and rego as foreign. The draft's ``facts_digest`` (validators.facts_digest) must match: an edit is checked
    against the data the enquiry was drafted from, not whatever --inbox says. An item queued before the digest existed
    has none and is checked as before. Returns an exit code instead when the facts cannot be used."""
    app = loaded.app
    checked = preflight(_from_root(root, inbox), loaded, "fake", min_parse_rate=app.inputs.min_parse_rate,
                        optional=tuple(app.inputs.optional))  # fmt: skip  (the fake backend: no backend check here)
    items: dict[str, Item] = {}
    for check in checked.inputs:
        if check.kind == "source" and check.status == "ok":
            for item in check.data:
                items.setdefault(item.id, item)
    for stored in store.list_items():
        if stored.origin == ORIGIN_CHANGE and stored.item_id not in items and isinstance(stored.fields, dict):
            if stored.fields.get("id"):
                items[stored.item_id] = Item.from_dict(stored.fields, loaded.pack)
    if not items and not Path(_from_root(root, inbox)).is_dir():
        _say(f"refused: the inbox is not a folder that exists: {_shown(inbox, root)}; nothing changed")
        return EXIT_INPUT
    item = items.get(row.target_item_id or "")
    if item is None:
        _say(f"{_token(row.item_id, 12)} refused: listing {show_value(row.target_item_id or '-')} is not in the "
             f"inbox's files, so the edit cannot be checked against its facts")  # fmt: skip
        return EXIT_REFUSED
    deal = _request_of(store, row)
    words = (deal.owner or "").split() if deal is not None else []
    foreign = [value for other in items.values() if other.id != item.id for value in (other.id, other.unit_key) if value]
    needs = unmet_needs(deal, item, items.values(), _drafted_on(store, row, loaded), policy)
    facts = enquiry_facts(item, deal, policy, allowed=tuple(words[:1]), foreign=foreign, needs=needs)
    meta = row.meta if isinstance(row.meta, dict) else {}
    digest = meta.get("facts_digest")
    if isinstance(digest, str) and digest and facts_digest(facts) != digest:
        drafted = meta.get("inbox")
        shown = _shown(drafted, root) if isinstance(drafted, str) and drafted else "-"
        _say(f"{_token(row.item_id, 12)} refused: --inbox is not the data this enquiry was drafted from "
             f"(run {_token(meta.get('run_id') or row.created_run or '-')}, inbox {shown})")  # fmt: skip
        return EXIT_REFUSED
    return facts


def _request_of(store: Store, row: QueueRow) -> Request | None:
    """The deal a queue item is for, as the store holds it now (None when it has none, or the store does not)."""
    deal_row = store.get_request(row.request_id) if row.request_id else None
    if deal_row is None:
        return None
    criteria = deal_row.criteria if isinstance(deal_row.criteria, dict) else {}
    return Request(id=deal_row.request_id, pipeline=deal_row.pipeline, stage=deal_row.stage, status=deal_row.status,
                   owner=deal_row.owner, customer=deal_row.customer, criteria=dict(criteria), notes=deal_row.notes)  # fmt: skip


def _console_line(args: argparse.Namespace, root: Path, store: Store) -> Callable[[Outcome], str]:
    """An outcome's line for the console: a refusal's fix command (``queue.edit_hint``, kept with the item with
    placeholders) filled in so it pastes as it is, with --root when one was typed and an enquiry's --inbox: the
    folder of the run that drafted it (meta ``inbox``, as that run was given it, quoted and shown safely). The file
    and the name stay for the person to choose."""

    def line(outcome: Outcome) -> str:
        row = store.get_queue_item(outcome.item_id) if not outcome.ok and outcome.item_id else None
        if row is None:
            return outcome.message
        hint = edit_hint(row)
        meta = row.meta if isinstance(row.meta, dict) else {}
        inbox = meta.get("inbox")
        filled = hint
        if row.kind == ENQUIRY and isinstance(inbox, str) and inbox.strip():
            filled = hint.replace(" --inbox DIR", f" --inbox {quoted_arg(display_path(inbox, root))}")
        return outcome.message.replace(hint, _again(args, filled))

    return line


def _kept_facts(store: Store, row: QueueRow, policy: Policy) -> tuple[DraftFacts, list[str]] | str:
    """The facts a pending seller enquiry's text is checked against at approve, and the problems they raise on their own
    (a field ``must_name`` added since): the ones kept with it when it was queued (its ``check_facts``,
    ``validators.kept_facts``, which a trigger keeps as they were written), which must still hash to its
    ``facts_digest`` (a check against accidents: meta can change), with the deal's part as the store holds it now
    (``validators.facts_from_kept``). Fails closed: an item queued before the facts were kept, kept facts that do not
    match the digest, or that cannot be read give the refusal's text instead, with a way out that exists (an edit is
    checked against the listing in the day's files; or reject it). Each fits show's 300 characters whole."""
    way_out = f"edit it ({edit_hint(row)}), which checks it against the day's files, or reject it"
    kept = row.check_facts
    if kept is None:
        return f"it was queued by an older version of drivecars that kept no facts to check its text against; {way_out}"
    meta = row.meta if isinstance(row.meta, dict) else {}
    try:
        if not isinstance(kept, dict):
            raise ValueError("check_facts is not an object")
        if facts_digest(kept) != meta.get("facts_digest"):
            return f"the facts kept with it no longer match its facts digest, so its text cannot be checked against them; {way_out}"
        return facts_from_kept(kept, _request_of(store, row), policy), names_added(kept, policy)
    except (KeyError, TypeError, ValueError, RecursionError):
        return f"the facts kept with it cannot be read, so its text cannot be checked against them; {way_out}"


def _draft_check(loaded: Loaded, store: Store) -> DraftCheck:
    """The draft checks approve and the approvals file run on each item before it can reach the outbox: the list a run
    applies to the item's kind (``validators.draft_problems``), on the text that would go out (the item's body), with
    the rules as loaded now. Code checks only: no bot, no backend, nothing spent (a review bot's verdict is not asked
    again). A seller enquiry is checked as the writer's draft was, its must-ask questions included, against its kept
    facts (``_kept_facts``). A refusal is one line (``validators.draft_refusal``): the check, its reasons (code text; a
    file value only through ``show_value``) and how to fix the text."""
    policy = Policy.from_loaded(loaded)

    def check(row: QueueRow) -> list[str]:
        facts: DraftFacts | None = None
        problems: list[str] = []
        if row.kind == ENQUIRY:
            kept = _kept_facts(store, row, policy)
            if isinstance(kept, str):
                return [kept]
            facts, problems = kept
        problems += draft_problems(row.kind, row.body, policy.rules, facts)
        return [draft_refusal(row, problems)] if problems else []

    return check


def _drafted_on(store: Store, row: QueueRow, loaded: Loaded) -> date:
    """The run date of the run that drafted the item (the run's checks are dated, like a listing's age), else today
    in the pack's timezone."""
    meta = row.meta if isinstance(row.meta, dict) else {}
    run_id = meta.get("run_id") or row.created_run
    run = store.get_run(str(run_id)) if run_id else None
    if run is not None and run.run_date:
        try:
            return date.fromisoformat(str(run.run_date)[:10])
        except ValueError:
            pass
    return date.fromisoformat(_decided_at(loaded)[:10])


def _cmd_reject(args: argparse.Namespace) -> int:
    if not args.reason.strip():
        raise _Usage("--reason must say why (it is kept with the decision)")
    root = _root(args)
    loaded = _load(root)
    with _hold(root, "reject"):
        return _reject(args, root, loaded)


def _reject(args: argparse.Namespace, root: Path, loaded: Loaded) -> int:
    store = _open_store(root, loaded)
    if store is None:
        for item in args.ids:
            _say(f"{show_value(item, 40)} refused: unknown item (no run has written the state store)")
        return EXIT_REFUSED
    with store:
        outcomes = reject(store, list(args.ids), by=args.by, at=_decided_at(loaded), reason=args.reason)
    applied, refused = _print_outcomes(outcomes)
    _say(f"{applied} rejected, {refused} refused")
    return EXIT_REFUSED if refused else EXIT_OK


def _cmd_approvals(args: argparse.Namespace) -> int:
    """The approvals file, row by row: every row's result printed. Exit 2 when the file is missing, unreadable (held or
    locked), too large or not UTF-8 (nothing changed); 10 when any row, or the whole file (a bad header), was refused,
    or when the decisions were saved but the outbox file could not be rewritten."""
    root = _root(args)
    loaded = _load(root)
    with _hold(root, "approvals"):
        return _approvals(args, root, loaded)


def _approvals(args: argparse.Namespace, root: Path, loaded: Loaded) -> int:
    if _read_input_file(root, args.file, "approvals file", MAX_APPROVALS_BYTES, MAX_APPROVALS_ROWS) is None:
        return EXIT_INPUT
    store = _open_store(root, loaded)
    if store is None:
        _say("refused: no run has written the state store, so there is nothing to decide; nothing changed")
        return EXIT_REFUSED
    saved = True
    with store:
        outcomes = apply_approvals_file(store, _from_root(root, args.file), at=_decided_at(loaded), policy=_policy(loaded),
                                        draft_check=_draft_check(loaded, store))  # fmt: skip
        applied, refused = _print_outcomes(outcomes, _console_line(args, root, store))
        if any(outcome.ok and outcome.action == "approve" for outcome in outcomes):
            saved = _export(store, root, loaded, args)
    _say(f"{applied} applied, {refused} refused")
    return EXIT_REFUSED if refused or not saved else EXIT_OK


def _cmd_outbox(args: argparse.Namespace) -> int:
    root = _root(args)
    loaded = _load(root)
    store = _open_store(root, loaded)
    if store is None:
        _say("outbox: nothing approved yet (no run has written the state store); no file written")
        return EXIT_OK
    with store:
        return EXIT_OK if _export(store, root, loaded, args, own_command=True) else EXIT_CRASH  # nothing changed: 1


# ---------------------------------------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------------------------------------


class SpentReport(NamedTuple):
    """Today's spend (``_spent_report``) and the WARN texts that go with it (None when there is nothing to say)."""

    total: float
    damaged: str | None  # the ledger has damaged lines that are today's or may be: the spend may be higher
    unreadable: str | None  # the ledger cannot be read at all: the spend is not known, so no paid call may be made


def _spent_report(root: Path, loaded: Loaded, db_path: Path) -> SpentReport:
    """Today's spend, as the run seeds its day budget: committed runs' llm_calls rows plus the run log's cost of
    runs that did not commit (crashed, stopped or dry) plus what evals, `bots test` and `sources add` charged (the spend
    ledger, <paths.runs>/spend.jsonl), all on the pack's calendar day, with the warnings to print where the spend is
    shown or used. A command that would make a paid call refuses it when ``unreadable`` is set (exit 2)."""
    from drivecars.pipeline import RUN_LOG, day_spent, rolled_back_spend
    from drivecars.spend import damaged_warning, ledger_path, read_day, shown_path, unreadable_warning

    tz = loaded.pack.tzinfo
    now = _now()
    spent = 0.0
    if db_path.is_file():
        conn = Store.open_readonly(db_path)
        try:
            spent = day_spent(conn, tz, now)
        finally:
            conn.close()
    ledger = read_day(ledger_path(root, loaded), tz, now)
    total = spent + rolled_back_spend(root / loaded.app.paths.runs / RUN_LOG, tz, now) + ledger.spent
    shown = shown_path(root, loaded)
    return SpentReport(
        total,
        damaged_warning(ledger.damaged, total, shown) if ledger.damaged else None,
        unreadable_warning(shown, ledger.unreadable) if ledger.unreadable else None,
    )


def _counts_text(counts: Any, words: Words) -> str:
    if not isinstance(counts, dict):
        return "-"
    shown = [f"{_token(words.label(key), 30)} {value}" for key, value in counts.items()
             if isinstance(value, int) and not isinstance(value, bool) and value]  # fmt: skip
    return ", ".join(shown) or "all 0"


def _cmd_status(args: argparse.Namespace) -> int:
    """The last run (from runs/run_log.jsonl, which has every run, failed and dry ones too), the queue by state,
    today's spend against the day cap, the alerts and the pause switch. Read-only: it creates nothing."""
    from drivecars.pipeline import PAUSE_FILE, RUN_LOG

    root = _root(args)
    loaded = _load(root)
    app = loaded.app
    db_path = _state_path(root, loaded)
    paused = app.paused or (root / "state" / PAUSE_FILE).exists() or (db_path.parent / PAUSE_FILE).exists()
    _say(f"paused: {'yes' if paused else 'no'}" + (" (paused: true in config/drivecars.yaml)" if app.paused else ""))
    records = read_run_log(root / app.paths.runs / RUN_LOG)
    if records:
        last = records[-1]
        flags = [*(["dry run"] if last.get("dry_run") is True else []),
                 *(["rolled back"] if last.get("committed") is False else [])]  # fmt: skip
        extra = f", {', '.join(flags)}" if flags else ""
        _say(f"last run: {_token(last.get('run_id'), 80)}, exit {_token(last.get('exit_code'), 6)} "
             f"({_token(last.get('status'), 30)}){extra}, run date {_token(last.get('run_date'), 12)}")  # fmt: skip
        _say(f"  counts: {_counts_text(last.get('counts'), Words.from_pack(loaded.pack))}")
    else:
        _say("last run: no runs yet")
    if db_path.is_file():
        conn = Store.open_readonly(db_path)
        try:
            states = dict(conn.execute("SELECT state, COUNT(*) FROM queue GROUP BY state").fetchall())
            released = int(conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0])
        finally:
            conn.close()
    else:
        states, released = {}, 0
    _say("queue: " + ", ".join(f"{int(states.get(state, 0))} {state}" for state in ("pending", "approved", "rejected",
                                                                                    "withdrawn")))  # fmt: skip
    _say(f"outbox: {released} released")
    spent = _spent_report(root, loaded, db_path)
    cap = app.limits.max_cost_usd_per_day
    _say(f"spend today: ${spent.total:.4f}" + (f" of the ${cap:.2f} day cap" if cap is not None else " (no day cap)"))
    for warning in (spent.unreadable, spent.damaged):  # a warning, not a failure: status keeps its exit 0
        if warning:
            _say(f"WARN: {warning}")
    alerts_dir = root / app.paths.alerts
    found: list[Path] = []
    if alerts_dir.is_dir():  # an alert is open until a person deletes its file
        found = sorted((p for p in alerts_dir.glob("*.md") if p.is_file()), key=lambda p: p.name, reverse=True)
    if found:
        _say(f"alerts: {len(found)} in {_shown(alerts_dir, root)}, newest first:")
        for path in found[:_LIST_ALERTS]:
            _say(f"  {_shown(path, root)}")
    else:
        _say("alerts: none")
    return EXIT_OK


# ---------------------------------------------------------------------------------------------------------
# reset
# ---------------------------------------------------------------------------------------------------------


def _is_link(path: Path) -> bool:
    """A symbolic link, a junction or any other reparse point: removed itself, never entered."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)


def _why(exc: OSError) -> str:
    return show_value(exc.strerror or type(exc).__name__, 120)


def _remove_link(path: Path, failed: list[tuple[Path, str]]) -> None:
    """Remove the link itself. Neither call can delete what it points to: unlink removes one name, rmdir removes a
    directory link (or an empty folder) only."""
    try:
        os.unlink(path)
        return
    except OSError:
        pass
    try:
        os.rmdir(path)
    except OSError as exc:
        failed.append((path, _why(exc)))


def _delete(path: Path, failed: list[tuple[Path, str]]) -> None:
    """Delete ``path`` without following any link; what cannot be deleted is listed in ``failed``."""
    if _is_link(path):
        _remove_link(path, failed)
        return
    if not path.is_dir():
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            failed.append((path, _why(exc)))
        return
    before = len(failed)
    try:
        children = sorted(Path(entry.path) for entry in os.scandir(path))
    except OSError as exc:
        failed.append((path, _why(exc)))
        return
    for child in children:
        _delete(child, failed)
    if len(failed) == before:
        try:
            os.rmdir(path)
        except OSError as exc:
            failed.append((path, _why(exc)))


def _count(path: Path) -> tuple[int, int]:
    """(files, links) under ``path``, never entering a link."""
    if _is_link(path):
        return 0, 1
    if not path.is_dir():
        return 1, 0
    files = links = 0
    try:
        entries = list(os.scandir(path))
    except OSError:
        return 0, 0
    for entry in entries:
        more_files, more_links = _count(Path(entry.path))
        files, links = files + more_files, links + more_links
    return files, links


def _left_in_place(root: Path) -> list[str] | None:
    """The output paths config/drivecars.yaml sets (paths.state, .activity, .cache, .runs, .alerts, .outbox) that are
    not inside the four folders reset deletes and exist: reset leaves them and says so. None when the config does not
    load (reset still works then: it is how a broken workspace is cleaned)."""
    try:
        paths = load_config(root).app.paths
    except ConfigError:
        return None
    inside = {os.path.normcase(name) for name in RESET_FOLDERS}
    left = []
    for name in _OUTPUT_PATHS:
        value = str(getattr(paths, name))
        parts = PurePosixPath(value).parts  # a relative path with "/" and no "..": the config checked it
        if parts and os.path.normcase(parts[0]) in inside:
            continue
        if os.path.lexists(root / value):
            left.append(value)
    return list(dict.fromkeys(left))


def _say_left(left: list[str] | None, root: Path) -> None:
    if left is None:
        _say("note: config/drivecars.yaml does not load, so outputs it may put outside these folders were not checked")
        return
    for value in left:
        _say(f"left in place: {_shown(value, root)} (set in config/drivecars.yaml, outside the folders reset deletes)")


def _ledger_note(root: Path) -> str:
    """The end of the runs/ line in reset's listing: the spend ledger (``<paths.runs>/spend.jsonl``) goes with the folder,
    so the day cap (max_cost_usd_per_day) starts again. Empty when the config keeps the runs folder, and so the ledger,
    outside runs/ (reset leaves it). A config that does not load: the default place."""
    from drivecars.spend import LEDGER, shown_path

    try:
        loaded = load_config(root)
    except ConfigError:
        shown = f"{RESET_FOLDERS[1]}/{LEDGER}"
    else:
        parts = PurePosixPath(str(loaded.app.paths.runs)).parts
        if not parts or os.path.normcase(parts[0]) != os.path.normcase(RESET_FOLDERS[1]):
            return ""
        shown = shown_path(root, loaded)
    return f"; it holds the spend ledger ({shown}), so the day cap (max_cost_usd_per_day) starts again"


def _move_aside(
    root: Path, targets: Sequence[Path]
) -> tuple[list[Path], list[tuple[Path, str]], list[tuple[Path, Path, str]]]:
    """Rename every target to a .drivecars-reset-<name>-<stamp> folder inside the workspace: all of them, or none.
    Returns (the moved folders, [], []) when every move worked. A folder that cannot be moved (a file in it is held
    open, such as the state store by a reader) puts the ones already moved back and returns ([], what blocked it, []).
    When a folder cannot be put back either, the third list says where each such folder is now:
    (its own path, where it is now, why it could not be put back)."""
    stamp = _now().astimezone(UTC).strftime("%Y%m%dT%H%M%S")
    moved: list[tuple[Path, Path]] = []
    for target in targets:
        aside = root / f"{_ASIDE_PREFIX}{target.name}-{stamp}"
        number = 2
        while os.path.lexists(aside):
            aside, number = root / f"{_ASIDE_PREFIX}{target.name}-{stamp}-{number}", number + 1
        try:
            os.rename(target, aside)  # a link or junction is renamed itself, never followed
        except OSError as exc:
            blocked = [(target, _why(exc))]
            stranded: list[tuple[Path, Path, str]] = []
            for source, moved_to in reversed(moved):
                try:
                    os.rename(moved_to, source)
                except OSError as again:
                    stranded.append((source, moved_to, _why(again)))
            return [], blocked, stranded
        moved.append((target, aside))
    return [aside for _target, aside in moved], [], []


def _cmd_reset(args: argparse.Namespace) -> int:
    """Delete state/, runs/, outbox/ and alerts/ under the workspace, and nothing else. It refuses a folder that is not
    a workspace (no config/drivecars.yaml, exit 3). Without --yes it lists what it would delete and exits 64; its runs/
    line says the folder holds the spend ledger, so a reset also starts the day cap again.

    It first moves every folder aside (renamed inside the workspace), so a reset is all or nothing: if one cannot be
    moved (a file in it is held open), the others are moved back and nothing is deleted (exit 1). Then it deletes the
    moved folders, and what an earlier reset moved aside but could not delete; a link or junction is removed itself,
    never followed. Paths the config sets outside the four folders are left in place and listed (exit 10).

    With --yes it takes the single-run lock (a file in the workspace folder, outside the four folders) before it
    looks at anything else but whether this is a workspace, and holds it until after its last move and delete: exit 75
    when a run, approve, reject or approvals holds it, nothing deleted. The listing without --yes only reads and never
    takes it.

    If a folder cannot be moved and an earlier move cannot be undone either, the folders left under another name are
    listed with where they are and how to put them back (exit 1); "Nothing was deleted" is printed only when every
    move was undone."""
    root = _root(args)
    if not (root / "config" / "drivecars.yaml").is_file():
        _say("refused: this is not a drivecars workspace (there is no config/drivecars.yaml); nothing deleted")
        return EXIT_CONFIG_INVALID
    # Anything to move (a folder of the four, or one an earlier reset left aside) must not overlap a run, even when
    # there is no state/ and no lock file yet (a workspace with only runs/ and outbox/). Nothing to move: no lock file.
    work = any(os.path.lexists(root / name) for name in RESET_FOLDERS)
    work = work or any(_ASIDE.fullmatch(path.name) for path in root.iterdir())
    with _hold(root, "reset", create=work) if args.yes else nullcontext():
        return _reset(args, root)


def _reset(args: argparse.Namespace, root: Path) -> int:
    """The work of `reset`, under the single-run lock when --yes was given (see ``_cmd_reset``)."""
    left = _left_in_place(root)
    targets = [root / name for name in RESET_FOLDERS if os.path.lexists(root / name)]
    earlier = sorted(path for path in root.iterdir() if _ASIDE.fullmatch(path.name))
    if not args.yes:
        if not targets and not earlier:
            _say("reset would delete nothing: there is no state/, runs/, outbox/ or alerts/ folder")
        for target in [*targets, *earlier]:
            files, links = _count(target)
            link_note = f", {links} link(s) removed without following them" if links else ""
            again = ", left by an earlier reset" if target in earlier else ""
            ledger = _ledger_note(root) if target == root / RESET_FOLDERS[1] else ""  # the live runs/, not a leftover
            _say(f"would delete {_shown(target, root)}/ ({files} file(s){link_note}{again}){ledger}")
        _say_left(left, root)
        _say("Nothing was deleted. Run it again with --yes to delete these.")
        return EXIT_USAGE
    moved, blocked, stranded = _move_aside(root, targets)
    if stranded:
        _say("reset stopped half way: it could not move every folder aside, and these folders it had moved could not "
             "be put back, so they are under another name now:")  # fmt: skip
        for source, aside, why in stranded:
            _say(f"  {_shown(source, root)}/ is now {_shown(aside, root)}/ ({why}): rename it back to {_shown(source, root)}")
        for path, why in blocked:
            _say(f"This could not be moved: {_shown(path, root)}/ ({why})")
        _say("Their files are all still there. Rename each folder listed above back to its old name before anything "
             "else is run (a run now would start with no history). Then close what holds the other folder (a run in "
             "progress, the dashboard, an editor, a reader of the state store) and run reset --yes again.")  # fmt: skip
        return EXIT_CRASH
    if blocked:
        _say("Nothing was deleted: reset moves every folder aside before it deletes any, and this could not be moved:")
        for path, why in blocked:
            _say(f"  {_shown(path, root)}/: {why}")
        _say("Close what holds it (a run in progress, the dashboard, an editor, a reader of the state store), then run "
             "reset --yes again.")  # fmt: skip
        return EXIT_CRASH
    failed: list[tuple[Path, str]] = []
    for path in [*moved, *earlier]:
        _delete(path, failed)
    gone = [target for target, aside in zip(targets, moved, strict=True) if not os.path.lexists(aside)]
    if gone:
        _say("deleted: " + ", ".join(f"{_shown(target, root)}/" for target in gone))
    for path in earlier:
        if not os.path.lexists(path):
            _say(f"deleted: {_shown(path, root)}/ (left by an earlier reset)")
    if not targets and not earlier:
        _say("nothing to delete")
    _say_left(left, root)
    if failed:
        _say(f"could not delete {len(failed)} path(s) (the folders were already moved aside, so the workspace starts "
             "fresh); close what holds them and run reset --yes again to finish:")  # fmt: skip
        for path, why in failed:
            _say(f"  {_shown(path, root)}: {why}")
        return EXIT_CRASH
    return EXIT_REFUSED if left else EXIT_OK


# ---------------------------------------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------------------------------------

def _cmd_bots(args: argparse.Namespace) -> int:
    """`bots list|show|add|set|remove|test`: the bot management of drivecars.bots (read when a bots command runs)."""
    from drivecars import bots

    return bots.command(args)


def _cmd_eval(args: argparse.Namespace) -> int:
    """`eval [--bot NAME] [--k N] [--backend B] [--sweep KEY=A,B ...] [--yes]`: the bot eval set of drivecars.evals
    (read when the command runs)."""
    from drivecars import evals

    return evals.command(args)


def _cmd_dashboard(args: argparse.Namespace) -> int:
    """`dashboard [--port N]`: the live page on 127.0.0.1 (drivecars.dashboard.server). It only reads: it creates no
    state/, runs/ or alerts/, and makes no model call. Exit 0 after Ctrl+C, 1 when the port is taken, 3 when the
    workspace's config does not load."""
    from drivecars.dashboard import server

    root = _root(args)
    loaded = _load(root)
    port = args.port if args.port is not None else loaded.app.dashboard.port
    return server.serve(root, loaded, port=port, say=_say, warn=_warn, again=lambda *words: _again(args, *words))


_HANDLERS: dict[str, Callable[[argparse.Namespace], int]] = {
    "run": _cmd_run,
    "queue": _cmd_queue,
    "show": _cmd_show,
    "approve": _cmd_approve,
    "reject": _cmd_reject,
    "approvals": _cmd_approvals,
    "outbox": _cmd_outbox,
    "status": _cmd_status,
    "doctor": _cmd_doctor,
    "config": _cmd_config,
    "bots": _cmd_bots,
    "sources": _cmd_sources,
    "reset": _cmd_reset,
    "dashboard": _cmd_dashboard,
    "eval": _cmd_eval,
}


def main(argv: list[str] | None = None) -> int:
    _configure_console()
    parser = build_parser()
    args, rest = parser.parse_known_args(argv)
    if args.command is None:
        parser.print_help()
        return EXIT_USAGE
    handler = _HANDLERS.get(args.command)
    if handler is None:
        print(f"drivecars {args.command}: not implemented yet", file=sys.stderr)
        return EXIT_CRASH
    if rest:
        parser.error(f"unrecognized arguments: {' '.join(rest)[:200]}")
    try:
        return handler(args)
    except _Usage as exc:
        _warn(f"drivecars {args.command}: error: {exc}")
        return EXIT_USAGE
    except RunInProgress as exc:  # approve, reject, approvals and reset: nothing was changed
        _say(str(exc))
        return EXIT_BUSY
    except ConfigError as exc:
        _say("config: FAILED")
        for line in exc.lines:
            _say(line)
        return EXIT_CONFIG_INVALID
    except sqlite3.OperationalError as exc:
        _warn(f"drivecars {args.command}: the state store is busy or cannot be read ({show_value(str(exc), 80)}); "
              "if a run is in progress, try again when it ends")  # fmt: skip
        return EXIT_CRASH
    except Exception as exc:  # noqa: BLE001 - the last line of defence: one safe line, never a traceback
        from drivecars.pipeline import exception_text

        _warn(f"drivecars {args.command}: {exception_text(exc, _root(args))}")
        return exit_code_for(exc)
