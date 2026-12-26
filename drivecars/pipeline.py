"""One run: ``run --date D --inbox DIR``, stage by stage, in one transaction.

1. Load the config (a ConfigError: alert, exit 3). The pause switch (``paused: true``, or a PAUSE file in the state
   folder) prints "paused" and exits 0 before anything else is read.
2. Preflight every input and the backend, a relative inbox read from the root (exit 2 or 4: alerts, a run_log line
   of 0s). Then the cost estimate: above ``limits.max_cost_usd_per_run`` the run is refused (exit 3) unless
   ``--force-budget`` is given. Up to here nothing is written to the state store; the activity stream (a plain
   file) already has the run's run_started, and a stop here adds its alerts and run_finished.
3. BEGIN IMMEDIATE, record the run, then the stages: CRM events, the do-not-contact file, listing changes, replies,
   deals (evaluate, rank, write, review, queue; each deal inside its own SAVEPOINT) and the queue's upkeep. COMMIT.
4. After commit: the outbox file (when internal items were auto-approved), the alerts the run raised, the per-run
   files, one runs/run_log.jsonl line and the summary. If one of them cannot be written (a locked outbox file, a
   full disk), the state is still saved: a ``files_failed`` alert, status files_failed and exit 10, never exit 1,
   which means rolled back. The Next line says how to rewrite the outbox (``python -m drivecars outbox``).

Any exception before COMMIT rolls everything back: a crash alert, exit 1 (exit 4 for BackendUnavailable), a run_log
line with 0 counts, and no per-run folder. A fatal bot failure (replay_miss), and any fallback when
``on_llm_failure`` is abort, stops the run the same way; a backend that stops answering (a usage limit, an open
circuit) leaves the remaining tasks to their templates, exit 10. A deal that raises (its evaluation included) rolls
back alone: a ``request_failed`` alert, a [FAILED] line, exit 10. Exit 10 means the run completed with warnings (a
fallback, a draft the review blocked or flagged, a quarantined row, an event conflict or an event older than the last
one applied to its deal (a close) or judged for it (any other change), an event dated after the run's date (held), a
budget stop, a failed deal, a file that could not be written after commit).
Every run, dry or stopped, gets one run_log line (``dry_run`` and ``committed`` say which).

``--via-mcp`` (bonus B1, drivecars/mcp_server.py): the run's hand-off writes are made through the MCP
server's ``create_handoff`` tool, called by a FastMCP client on the in-memory transport. Client and server are in
this process, on the run's own thread, and the tools are the run's own methods (``_RunTools``), so every write lands
on the run's store connection inside the run's transaction and a rollback takes it back. Without the flag the very
same methods are called directly, so the results are identical. The report and the run log count the MCP calls by
tool. Without the fastmcp package the run exits 4 before anything else. A run never writes a contact row: a contact
means a message was approved and sent, so ``approve --via-mcp`` records it, through ``log_contact`` (cli.py).

A real run (not a dry run) holds the single-run lock, .drivecars-run.lock (runlock.py), from before its run id is picked
until it returns, the files written after the commit included. When another command holds it the run stops at once,
changes nothing (no run_log line, no alert, no activity event) and exits 75.

File values (ids, names, exception text) reach warnings and messages through ``show_value`` or ``safe_text``, and an
exception's text has the workspace shown as "." and the home folder as "~" (``exception_text``).

Bot calls run in a pool of ``limits.parallel_bot_calls`` threads; code evaluates every deal first, and the results are
applied on the main thread in deal order, so the output and the queue numbers do not depend on timing. The clock is
read for timestamps only (``RunOptions.now``), never for ids, ages or decisions.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import traceback
import unicodedata
from collections import Counter
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, tzinfo
from functools import partial
from pathlib import Path
from typing import Any

from drivecars import bots as registry
from drivecars import mcp_server
from drivecars.activity import ActivityStream
from drivecars.alerts import (
    ALERT_KINDS,
    EVENT_DETAIL_LIMIT,
    LONG_DETAIL_LIMIT,
    LONG_MESSAGE_LIMIT,
    TEXT_LIMIT,
    AlertFiles,
    display_path,
    files_failed_step,
    next_command,
    quoted_arg,
    safe_path,
    safe_text,
    scrub_folders,
    write_alert,
)
from drivecars.config import (
    ATTENTION_FLAGS,
    COUNT_NAMES,
    DNC_ACTIONS,
    INTENT_ACTIONS,
    ConfigError,
    Loaded,
    load_config,
    sold_intent,
)
from drivecars.exitcodes import EXIT_BACKEND_UNAVAILABLE as EXIT_BACKEND
from drivecars.exitcodes import EXIT_BUSY, EXIT_CRASH, EXIT_OK, EXIT_WARNINGS
from drivecars.exitcodes import EXIT_CONFIG_INVALID as EXIT_CONFIG
from drivecars.exitcodes import EXIT_INPUT_FAILSAFE as EXIT_INPUT
from drivecars.inputs import listing_id_index, listing_id_key, resolve_listing_id
from drivecars.llm import ALERT_CIRCUIT_OPEN, BotGateway
from drivecars.llm.base import Backend, BackendUnavailable, LLMResult, RunContext, last_error_note
from drivecars.llm.cost import CHARS_PER_TOKEN, price_for
from drivecars.models import CHANGE_SOLD, ORIGIN_CHANGE, SOLD, Change, DncEntry, Event, Item, Reply, Request
from drivecars.preflight import (
    PreflightResult,
    config_failure,
    preflight,
    wired_backends,  # the set of backends preflight checked: the run builds the same ones
    write_preflight_alerts,
)
from drivecars.queue import (
    ENQUIRY,
    KINDS,
    STALE_DRAFT,
    ApprovalPolicy,
    auto_approve_internal,
    contact_key_of,
    edit_hint,
    enqueue,
    export_outbox,
    flag_stale_drafts,
    withdraw,
)
from drivecars.report import (
    DEBUG,
    LEVELS,
    NORMAL,
    Console,
    RunReport,
    append_run_log,
    bot_usage,
    read_run_log,
    retries_line,
    run_log_record,
    summary_lines,
    write_dry_run,
    write_run_files,
)
from drivecars.roles import (
    BLOCKED,
    FAILED,
    FALLBACK,
    NO_REQUEST,
    NOT_IN_FILES,
    TEMPLATE,
    Outcome,
    RankOutcome,
    ReviewOutcome,
    RoleContext,
    TriageOutcome,
    WriteOutcome,
    item_title,
    rank,
    render_criteria_request,
    review,
    triage,
    write,
)
from drivecars.rules import (
    CLOSE,
    CONFLICT,
    DEAL_AWAITING,
    DEAL_CLOSED,
    DEAL_OPEN,
    DUPLICATE,
    FLAGGED_ID,
    FLAGGED_VALUE,
    HOLD,
    IGNORE,
    LAST_JUDGED,
    OPEN,
    PROCESS,
    REQUEST_CRITERIA,
    RULE_CRITERIA,
    RULE_DNC,
    UPDATE,
    CarVerdict,
    ContactView,
    DealEvaluation,
    DealState,
    Decision,
    JudgedEvent,
    Policy,
    car_ref,
    evaluate_deal,
    key_flags,
    merge_cars,
    route,
    show_value,
    shown_id,
    shown_ref,
    triage_event,
    trigger_hash,
    withhold_flagged,
)
from drivecars.runlock import RunInProgress, RunLock, acquire
from drivecars.sources import QUOTE_REASON
from drivecars.spend import LEDGER, damaged_warning, read_day, unreadable_warning
from drivecars.store import (
    DecisionRow,
    DncRow,
    ItemRow,
    LlmCallRow,
    ProcessedInputRow,
    QueueRow,
    RequestRow,
    RunRow,
    ShortlistRow,
    Store,
    StoreError,
)
from drivecars.validators import draft_problems, draft_refusal, edit_validator, facts_digest, kept_facts
from drivecars.words import line_problem, render_line

RUN_LOG = "run_log.jsonl"
PAUSE_FILE = "PAUSE"
FREE_BACKENDS = ("fake", "replay")  # no money changes hands, so the cost estimate counts them as 0
TYPICAL_USER_TOKENS = 1_500  # the cost estimate: a typical data document
TYPICAL_OUTPUT_TOKENS = 800  # ... and a typical answer (capped by the bot's max_tokens)
NOTE_NEAR_MISSES = 10  # skipped cars listed in a note before "and N more"
NOTE_FLAGGED_MAX = 10  # flagged listings listed in a note before "and N more"
MUST_CHECK = "a person must check it"  # the end of the WARN line for a typed listing id that names no listing, or several
SEVERAL_LISTINGS = "id names several listings"  # in a hand-off summary instead of roles.NOT_IN_FILES (never longer)
_STOP_WARNINGS = {  # stops that hold for the rest of the run: one warning each, not one per deal
    "backend_circuit_open": "backend_circuit_open: the backend stopped answering, so no more bot calls were made "
    "this run and every remaining task used its template",
    "budget_exceeded": "budget_exceeded: a budget cap stopped the bot calls, so the remaining tasks used templates",
}
_LABEL_CHARS = re.compile(r"[^A-Za-z0-9_-]+")

COUNT_KEYS: tuple[str, ...] = COUNT_NAMES  # defined once, in config.py, with the other engine ids a pack may label

# Decision outcomes this module adds to the rules engine's and the roles' own.
QUEUED, WITHDRAWN, DROPPED, DNC, CHANGE, UNCHANGED, STALE, APPROVED = (
    "QUEUED", "WITHDRAWN", "DROPPED", "DNC", "CHANGE", "UNCHANGED", "STALE", "APPROVED",
)  # fmt: skip
# The line of an item that is no longer available is tagged with the pack's word for it (``Words.tag``: [SOLD], [LEASED]).
_HIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})  # control, format (bidi, zero-width), line separators


def _engine_name(table: Sequence[str], name: str) -> str:
    """A name the engine acts on, checked against config.py's table at import, so a rename cannot go unnoticed."""
    if name not in table:
        raise RuntimeError(f"{name!r} is not one of {', '.join(table)}; config.py and pipeline.py disagree")
    return name


MARK_SOLD = _engine_name(INTENT_ACTIONS, "mark_sold_and_withdraw")
NOTE, HANDOFF_ITEM, CRITERIA_ITEM = (_engine_name(KINDS, k) for k in ("internal_note", "handoff", "criteria_request"))
# The attention flags the pipeline puts on a queue item (a person reads each as the pack's label, ``Words.label``).
FLAG_FALLBACK, FLAG_UNSOLICITED, FLAG_REQUEST_CLOSED, FLAG_UNSURE, FLAG_REVIEW, FLAG_UNPRICED, FLAG_FIRST_CONTACT = (
    _engine_name(ATTENTION_FLAGS, f)
    for f in ("fallback", "unsolicited", "deal_closed", "unsure", "review_flag", "price_not_listed", "first_contact")
)
_engine_name(ATTENTION_FLAGS, STALE_DRAFT)  # the flag the queue's upkeep adds
STATUS = {EXIT_OK: "ok", EXIT_WARNINGS: "warnings", EXIT_CRASH: "crash", EXIT_INPUT: "input_failsafe",
          EXIT_CONFIG: "config_invalid", EXIT_BACKEND: "backend_unavailable"}  # fmt: skip


@dataclass(frozen=True)
class RunOptions:
    """One ``run`` command. A relative ``inbox`` is read from ``root`` (whatever the current folder), an absolute
    one as typed; messages and the Next hint show it as typed. ``root_arg`` is ``--root`` as typed: the hint repeats
    it, and with none typed the hint has no --root (it never shows a resolved folder).

    ``verbosity``: 0 quiet, 1 normal, 2 verbose, 3 debug; None takes the config's ``console.level``. ``backends``
    holds ready-made backends by name (tests pass the fake); ``now`` is the clock for timestamps only.
    """

    root: Path
    run_date: date
    inbox: str
    label: str | None = None
    backend: str | None = None
    use_cache: bool = True
    dry_run: bool = False
    force_budget: bool = False
    via_mcp: bool = False
    verbosity: int | None = None
    backends: Mapping[str, Backend] | None = None
    now: Callable[[], datetime] | None = None
    environ: Mapping[str, str] | None = None
    which: Callable[[str], str | None] = shutil.which
    root_arg: str | None = None


@dataclass(frozen=True)
class RunResult:
    exit_code: int
    run_id: str
    status: str
    counts: Mapping[str, int] = field(default_factory=dict)
    folder: Path | None = None


class _Abort(Exception):
    """A fatal bot failure, or a fallback under on_llm_failure: abort. The run rolls back and exits 1."""


class _DryRun(Exception):
    """Raised at the end of a dry run's transaction, so everything it did rolls back."""


# ---------------------------------------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------------------------------------


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _aware(moment: datetime) -> datetime:
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment


def _day_in(stamp: Any, tz: tzinfo) -> date | None:
    """The calendar day of an ISO timestamp in ``tz`` (a time with no zone is read as UTC)."""
    try:
        return _aware(datetime.fromisoformat(str(stamp))).astimezone(tz).date()
    except (TypeError, ValueError):
        return None


def _hash_keys(keys: Sequence[str]) -> str:
    """The shortlist hash: which cars are on it (membership, not order)."""
    return hashlib.sha256("\x1f".join(sorted(keys)).encode("utf-8")).hexdigest()[:32]


def _json_value(value: Any) -> Any:
    return value.isoformat() if isinstance(value, (date, datetime)) else value


def _last_event_at(row: RequestRow) -> datetime | None:
    """The time of the last event applied to a request, as ``_apply_event`` stored it (ISO, with its offset), or None
    for a request stored before it was kept. A value that does not read back stops the run (rolled back): guessing
    one could let an older event through."""
    return datetime.fromisoformat(row.last_event_at) if row.last_event_at is not None else None


def _request_of(row: RequestRow) -> Request:
    criteria = row.criteria if isinstance(row.criteria, dict) else {}
    return Request(
        id=row.request_id,
        pipeline=row.pipeline,
        stage=row.stage,
        status=row.status,
        owner=row.owner,
        customer=row.customer,
        criteria=dict(criteria),
        notes=row.notes,
    )


def _one_or_typed(typed: str, index: Mapping[str, Sequence[str]]) -> str:
    """The listing's own id when a typed id names exactly one listing (``resolve_listing_id``), else the id as typed."""
    matches = resolve_listing_id(typed, index)
    return matches[0] if len(matches) == 1 else typed


def _unit_of(item: Item) -> str:
    """The unit (car) key of a listing: its rego, else "<source>:<id>" (as ``rules.unit_key_of``)."""
    return item.unit_key or f"{item.source}:{item.id}"


def _more_line(left_out: int) -> str:
    """The last line of a capped list in a note (``NOTE_NEAR_MISSES``, ``NOTE_FLAGGED_MAX``): how many it left out."""
    return f"- and {left_out} more (see decisions.log)"


def _label(options: RunOptions) -> str:
    raw = options.label if options.label else Path(str(options.inbox)).name
    return _LABEL_CHARS.sub("-", raw or "").strip("-_")[:32].strip("-_") or "run"


def _new_run_id(
    runs_dir: Path, run_date: date, label: str, *, dry_run: bool, in_store: Callable[[str], bool] | None = None
) -> str:
    """``<date>-<label>``, with -2, -3 ... when a run log line, a run folder or (``in_store``) a runs row already has
    that id."""
    base = f"{run_date.isoformat()}-{label}" + ("-dry" if dry_run else "")
    taken = {str(record.get("run_id")) for record in read_run_log(runs_dir / RUN_LOG)}
    if runs_dir.is_dir():
        taken |= {path.name for path in runs_dir.iterdir()}
    candidate, n = base, 2
    while candidate in taken or (in_store is not None and in_store(candidate)):
        candidate, n = f"{base}-{n}", n + 1
    return candidate


def _store_run_ids(path: Path) -> frozenset[str]:
    """The run ids the store already has, read-only (none when there is no store, or it cannot be read: the writer's
    own open reports a damaged store properly)."""
    if not path.is_file():
        return frozenset()
    try:
        conn = Store.open_readonly(path)
    except (OSError, sqlite3.Error):
        return frozenset()
    try:
        return frozenset(row[0] for row in conn.execute("SELECT run_id FROM runs"))
    except sqlite3.Error:
        return frozenset()
    finally:
        conn.close()


def _exc_message(exc: BaseException, root: Path | str | None) -> str:
    """"<Type>: <message>" with no local folder in it (``scrub_folders``). An OSError's file names are written plainly,
    not through repr (which doubles every backslash, so ``safe_text`` would double them again), and on Windows with
    "/" like ``display_path``: "PermissionError: [Errno 13] Permission denied: './state/drivecars.db'". Not yet made
    safe: pass it through ``safe_text``."""
    if isinstance(exc, OSError) and (exc.filename is not None or exc.filename2 is not None):
        names = []
        for name in (exc.filename, exc.filename2):
            if name is None:
                continue
            shown = scrub_folders(str(name) if isinstance(name, int) else os.fsdecode(name), root)
            names.append(f"'{shown.replace(chr(92), '/') if os.name == 'nt' else shown}'")
        reason = exc.strerror or "error"
        head = f"[Errno {exc.errno}] {reason}" if exc.errno is not None else reason
        return f"{type(exc).__name__}: {head}: {' -> '.join(names)}"
    return scrub_folders(f"{type(exc).__name__}: {exc}", root)


def exception_text(exc: BaseException, root: Path | str | None = None, limit: int = 300) -> str:
    """"<Type>: <message>" for a person: no local folder in it (``_exc_message``), one safe line (``safe_text``)."""
    return safe_text(_exc_message(exc, root), limit)


def day_spent(source: Store | sqlite3.Connection, tz: tzinfo, now: datetime) -> float:
    """What the runs started earlier today (the pack's timezone day of ``now``) cost, from the llm_calls table."""
    conn = source.connection if isinstance(source, Store) else source
    today = _aware(now).astimezone(tz).date()
    rows = conn.execute(
        "SELECT r.started_at, COALESCE(SUM(c.cost_usd), 0) FROM llm_calls AS c"
        " JOIN runs AS r ON r.run_id = c.run_id GROUP BY c.run_id, r.started_at"
    ).fetchall()
    return float(sum(float(cost or 0.0) for started, cost in rows if _day_in(started, tz) == today))


def rolled_back_spend(run_log: Path, tz: tzinfo, now: datetime) -> float:
    """What today's runs that did not commit spent: their llm_calls rows were rolled back, the run log kept it."""
    today = _aware(now).astimezone(tz).date()
    total = 0.0
    for record in read_run_log(run_log):
        if record.get("committed") is False and _day_in(record.get("started_at"), tz) == today:
            try:
                total += float(record.get("cost_usd") or 0.0)
            except (TypeError, ValueError):
                continue
    return total


def _read_state(path: Path, tz: tzinfo, now: datetime) -> tuple[float, set[str], set[str]]:
    """Read-only, before the run takes the write lock: today's spend, the open deals and the replies handled."""
    if not path.is_file():
        return 0.0, set(), set()
    try:
        conn = Store.open_readonly(path)
    except (OSError, sqlite3.Error):
        return 0.0, set(), set()  # the writer's own open reports a damaged store properly
    try:
        spent = day_spent(conn, tz, now)
        deals = {r[0] for r in conn.execute("SELECT request_id FROM requests WHERE status IN (?, ?)", (DEAL_OPEN, DEAL_AWAITING))}
        replies = {r[0] for r in conn.execute("SELECT input_key FROM processed_inputs WHERE kind = 'reply'")}
    except sqlite3.Error:
        return 0.0, set(), set()
    finally:
        conn.close()
    return spent, deals, replies


def _input(result: PreflightResult, name: str) -> tuple[Any, ...] | None:
    """What preflight read for one input; None when the file was absent (an optional input)."""
    check = next((c for c in result.inputs if c.name == name), None)
    return check.data if check is not None and check.status == "ok" else None


def estimate_run_cost(
    loaded: Loaded, backend: str, result: PreflightResult, open_deals: set[str], handled_replies: set[str]
) -> tuple[float, int]:
    """(US dollars, calls): expected calls x typical tokens x price. A deal may need a rank and a
    write call (every open deal, plus every deal today's events could open), a reply a triage call, every draft a
    review per review bot. Free backends (fake, replay) cost 0."""
    team = registry.team(loaded)
    triggers = {p.strip().casefold() for p in loaded.rules.trigger.pipelines}
    events = _input(result, "events") or ()
    deals = set(open_deals) | {e.request_id for e in events if (e.pipeline or "").strip().casefold() in triggers}
    replies = [r for r in (_input(result, "replies") or ()) if r.key not in handled_replies]
    plan = [(team.rank, len(deals)), (team.write, len(deals)), (team.triage, len(replies))]
    plan += [(bot, 2 * len(deals)) for bot in team.review]
    total, calls = 0.0, 0
    for bot, n in plan:
        if n <= 0 or not bot.meta.enabled:
            continue
        calls += n
        if (bot.meta.backend or backend) in FREE_BACKENDS:
            continue
        price, _exact = price_for(loaded.app.prices_usd_per_mtok, bot.meta.model)
        tokens_in = math.ceil(len(registry.system_text(bot, loaded)) / CHARS_PER_TOKEN) + TYPICAL_USER_TOKENS
        tokens_out = min(bot.meta.max_tokens, TYPICAL_OUTPUT_TOKENS)
        total += n * (tokens_in * price.input + tokens_out * price.output) / 1_000_000
    return total, calls


def make_gateway(
    loaded: Loaded,
    root: Path,
    *,
    backend: str,
    use_cache: bool = True,
    day_spent: float = 0.0,
    backends: Mapping[str, Backend] | None = None,
) -> BotGateway:
    """The run's bot client, with every backend its bots use built now: a missing key or ``claude`` program raises
    BackendUnavailable here (exit 4), before the run takes the write lock."""
    gateway = BotGateway(loaded.app, root, backend=backend, use_cache=use_cache, day_spent=day_spent, backends=backends,
                         vocabulary=loaded.pack.vocabulary, sold_intent=sold_intent(loaded.rules),
                         business=loaded.pack.title)  # fmt: skip
    for name in wired_backends(loaded, backend):
        gateway.backend(name)
    return gateway


def _crash_details(exc: BaseException) -> list[str]:
    """Where it failed, inside this package only, as "drivecars/<file>:<line> in <function>" (no local folders)."""
    frames = [f for f in traceback.extract_tb(exc.__traceback__) if "drivecars" in Path(f.filename).parts]
    shown = []
    for frame in frames[-6:]:
        parts = Path(frame.filename).parts
        rel = "/".join(parts[len(parts) - 1 - parts[::-1].index("drivecars") :])
        shown.append(f"{rel}:{frame.lineno} in {frame.name}")
    return shown


# ---------------------------------------------------------------------------------------------------------
# The bot client the roles see: the gateway, plus a record of every call in task order
# ---------------------------------------------------------------------------------------------------------


class _Recorder:
    """Wraps the gateway and keeps every result, keyed by the task that made it, so the llm_calls rows come out in
    deal order whatever order the threads finished in.

    It names each call of a task for the gateway too: ``call-<phase>.<place>.<turn>`` (from 1: the pool phase, the task's
    place in it, and the call's turn within the task). The gateway's own counter would number the calls in the order the
    threads reach it, which differs between two runs of the same day; these ids, and so the bot events of the activity
    stream, do not."""

    def __init__(self, client: BotGateway) -> None:
        self._client = client
        self._local = threading.local()
        self._lock = threading.Lock()
        self._taken: list[tuple[tuple[int, int], int, LLMResult]] = []

    @contextmanager
    def task(self, key: tuple[int, int]) -> Iterator[None]:
        self._local.key, self._local.n, self._local.turn = key, 0, 0
        try:
            yield
        finally:
            self._local.key = None

    def call(self, bot: Any, system: str, user: str, schema: Any, *, run_ctx: RunContext | None = None,
             attempt: int = 0, n_items: int | None = None) -> LLMResult:  # fmt: skip
        task = getattr(self._local, "key", None)
        call_id = None  # outside a task (none in a run today): the gateway's own count
        if task is not None:
            self._local.turn = getattr(self._local, "turn", 0) + 1  # every call the gateway sees, a refused one too
            call_id = f"call-{task[0] + 1}.{task[1] + 1}.{self._local.turn}"
        result = self._client.call(bot, system, user, schema, run_ctx=run_ctx, attempt=attempt, n_items=n_items,
                                   call_id=call_id)  # fmt: skip
        if result.error_code == "circuit_open" and not result.models_tried:
            return result  # refused by the open circuit before any backend saw it: not a bot call, like a budget stop
        key = getattr(self._local, "key", None) or (-1, -1)
        n = getattr(self._local, "n", 0)
        self._local.n = n + 1
        with self._lock:
            self._taken.append((key, n, result))
        return result

    def drain(self) -> list[LLMResult]:
        with self._lock:
            taken, self._taken = self._taken, []
        return [result for _key, _n, result in sorted(taken, key=lambda entry: (entry[0], entry[1]))]


# ---------------------------------------------------------------------------------------------------------
# One deal on its way through the stages
# ---------------------------------------------------------------------------------------------------------


@dataclass
class _DealPlan:
    index: int
    row: RequestRow
    deal: Request
    evaluation: DealEvaluation | None = None
    ranking: RankOutcome | None = None
    writing: WriteOutcome | None = None
    reviewed: ReviewOutcome | None = None
    shortlist_hash: str | None = None
    unchanged: bool = False  # the same cars as the last note and nobody to enquire: no bot call at all
    note_needed: bool = False
    failed: BaseException | None = None
    lines: list[Decision] = field(default_factory=list)  # buffered; written once the deal's savepoint holds
    queued: list[QueueRow] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)
    dropped_keys: set[str] = field(default_factory=set)  # the cars taken off the shortlist this run
    warnings: list[str] = field(default_factory=list)  # buffered like the lines: kept only if the deal's savepoint holds

    def rolled_back(self, mark: int) -> None:
        """What the deal's savepoint undid: its lines from ``mark``, its queue items, drops and warnings."""
        del self.lines[mark:]
        self.queued.clear()
        self.dropped.clear()
        self.dropped_keys.clear()
        self.warnings.clear()

    @property
    def active(self) -> bool:
        held = self.evaluation is not None and self.evaluation.held
        return self.failed is None and not held and not self.unchanged


@dataclass(frozen=True)
class _HandoffDraft:
    """What the run knows about one reply it hands to a person. The ``create_handoff`` tool builds the queue item from
    it, the summary the caller passes, and nothing else: a reply key the run is not handling is refused."""

    reply: Reply
    item: Item | None
    row: RequestRow | None
    outcome: TriageOutcome
    notes: tuple[str, ...]
    closed: bool
    solicited: bool
    several: bool = False  # the typed id could name several listings (``_resolve_reply``): which one is not known

    @property
    def request_id(self) -> str:
        return self.row.request_id if self.row is not None and self.row.request_id else ""


class _RunTools:
    """The MCP server's three tools, bound to one run (its store connection, its context, its transaction).

    ``run --via-mcp`` serves these through ``mcp_server.build_server``; without the flag the run calls them directly.
    They are plain methods on the run's own thread: nothing here opens a connection, commits or takes a lock."""

    def __init__(self, run: _Run) -> None:
        self._run = run

    def read_listings(self, source: str) -> dict[str, Any]:
        return self._run.tool_read_listings(source)

    def log_contact(self, item_id: str) -> dict[str, Any]:
        # A contact row means a message was approved and sent: only approve (--via-mcp) writes it, never a run.
        raise mcp_server.ToolRefusal("log_contact is not available inside a run; it records the contact when an "
                                     "enquiry is approved (approve --via-mcp)")  # fmt: skip

    def create_handoff(self, reply_key: str, summary: str, request_id: str) -> dict[str, Any]:
        return self._run.tool_create_handoff(reply_key, summary, request_id)


def _refused(reason: str) -> dict[str, Any]:
    """The answer of a write tool when a guard refuses: nothing was written."""
    return {"ok": False, "item_id": None, "created": False, "reason": reason}


# ---------------------------------------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------------------------------------


class _Run:
    """The stages of one run, inside the store's transaction."""

    def __init__(
        self,
        *,
        options: RunOptions,
        loaded: Loaded,
        pre: PreflightResult,
        store: Store,
        gateway: BotGateway,
        activity: ActivityStream,
        console: Console,
        run_id: str,
        label: str,
        backend: str,
        clock: Callable[[], datetime],
        started: datetime,
        warnings: Sequence[str] = (),
    ) -> None:
        self.options = options
        self.loaded = loaded
        self.app = loaded.app
        self.policy = Policy.from_loaded(loaded)
        self.words = self.policy.words  # the pack's words for the request, unit, counterparty and sold
        self.pre = pre
        self.store = store
        self.activity = activity
        self.console = console
        self.run_id = run_id
        self.label = label
        self.backend = backend
        self.run_date = options.run_date
        self.clock = clock
        self.tz = loaded.pack.tzinfo
        self.started_at = _aware(started).astimezone(self.tz).isoformat(timespec="seconds")
        self.stamp = self.started_at  # decided_at of the run's own withdrawals and approvals
        self.root = Path(options.root)
        self.gateway = gateway
        self.recorder = _Recorder(gateway)
        self.ctx = RoleContext(
            loaded,
            self.recorder,
            options.run_date,
            RunContext(run_id=run_id, rules_hash=loaded.rules_hash, emit=self._on_bot_event),
        )
        self.approvals = ApprovalPolicy(
            recheck_on_approve=self.app.approvals.recheck_on_approve,
            stale_after_days=self.app.approvals.stale_after_days,
            auto_approve_internal=self.app.approvals.auto_approve_internal,
            words=self.words,
        )
        self.items: dict[str, Item] = {}
        self.counts: Counter[str] = Counter()
        self.warnings: list[str] = list(warnings)
        self.notices: list[str] = []  # the WARN lines that change no exit code (``_notice``)
        self.lines: list[str] = []
        self.new_items: list[QueueRow] = []
        self.calls: list[LLMResult] = []
        self.deferred: dict[str, list[str]] = {}
        self.older_sides: set[str] = set()  # which events refused an older event: LAST_APPLIED, LAST_JUDGED
        self.auto_approved: list[str] = []
        self.searched: list[str] = []  # the deals evaluated (not held) this run, for the report's shortlists
        self.tools = _RunTools(self)  # the MCP tools: called directly, or through the bridge with --via-mcp
        self.mcp: mcp_server.McpBridge | None = None  # set by the caller for --via-mcp, closed by it
        self._handoffs: dict[str, _HandoffDraft] = {}  # reply key -> the reply being handed off (create_handoff's context)
        self.exit_code = EXIT_OK
        self._phase = 0
        _ = self.ctx.policy, self.ctx.team  # built once, here, not by several bot threads at the same moment

    # -- output -----------------------------------------------------------------------------------------------

    def _on_bot_event(self, event_type: str, payload: dict[str, Any]) -> None:
        self.activity.call_event(event_type, payload)
        if event_type == "bot_call_finished":
            self.console.bot_call(payload)

    def _decide(self, decision: Decision) -> None:
        """One decision line: the decisions table, the console, decisions.log and the activity stream."""
        rid = None if decision.request_id == NO_REQUEST else decision.request_id
        self.store.add_decision(
            DecisionRow(run_id=self.run_id, request_id=rid, subject=decision.subject, outcome=decision.outcome,
                        reason=decision.reason, rule_id=decision.rule_id)  # fmt: skip
        )
        line = decision.line
        self.lines.append(line)
        self.console.line(line)
        self.activity.emit(
            "decision",
            {"outcome": decision.outcome, "request_id": rid, "subject": decision.subject, "rule_id": decision.rule_id,
             "line": line},  # fmt: skip
        )

    def _queued(self, row: QueueRow) -> None:
        self.new_items.append(row)
        self.activity.emit(
            "queue_item",
            {"item_id": row.item_id, "kind": self.words.label(row.kind), "request_id": row.request_id, "approver": row.approver,
             "target_item_id": row.target_item_id, "unit_key": row.unit_key, "state": row.state},  # fmt: skip
        )

    def _warn(self, text: str) -> None:
        if text not in self.warnings:
            self.warnings.append(text)
            self.console.warn(text)

    def _notice(self, text: str) -> None:
        """A WARN line that changes no exit code, like preflight's for a missing optional file: a listing id typed in a
        reply or change row that names no listing, or several (``_resolve_reply``, ``_change_sold``). The row itself
        is handled the safe way all the same. report.md's Warnings and the summary list it too (``report_warnings``);
        the warnings count and the exit code stay those of ``self.warnings``."""
        if text not in self.notices:
            self.notices.append(text)
            self.console.warn(text)

    @property
    def report_warnings(self) -> list[str]:
        """The warnings report.md and the summary list: the run's warnings, then the notices (``_notice``)."""
        return [*self.warnings, *self.notices]

    def _read_notice(self, what: str, row: Reply | DncEntry | Event | Change) -> None:
        """A notice (``_notice``) for a row of a file that keeps every row (``sources._keeps_every_row``) that was read in a
        way a person should check: with a quote that is never closed or badly placed (``row.lenient``: it was read as
        written, so its cells may be shifted), or over several lines (``row.last_line``: a row of its own may be inside
        it). Such a row is never dropped (a missed STOP, entry, Lost or sold fails open), so it is used as read. The
        notice names the whole range of lines, "replies.csv:5-6"; one row gives none when it is read the usual way."""
        if not (row.lenient or row.last_line):
            return
        first, last = row.row_ref.rpartition(":")[2], row.last_line
        where = safe_text(f"{row.row_ref}-{last}" if last else row.row_ref, 80)
        over = f" over lines {first} to {last}" if last else ""
        if row.lenient:
            why = f"{QUOTE_REASON}; it was read as written{over}, so its cells may be shifted"
            why += ", and a row on a later line may be inside it" if last else ""
        else:
            why = f"is one record{over} (a quoted cell holds a line break), so a row on a later line may be inside it"
        self._notice(f"{what} {where}: the row {why}; {MUST_CHECK}")

    def _stop_warnings(self, code: str, unknown: str) -> list[str]:
        """The warnings for an alert code a role raised: ``_STOP_WARNINGS``' text (``unknown`` for a code it has not).
        An open circuit says what each backend that opened one last said, one warning per backend: a backend has one
        cause per run, so each text is the same every time and ``_warn`` writes it once."""
        text = _STOP_WARNINGS.get(code, unknown)
        if code != ALERT_CIRCUIT_OPEN:
            return [text]
        return [text + last_error_note(backend, cause) for backend, cause in self.gateway.breaker.causes().items()] or [text]

    def _alert_later(self, kind: str, detail: str) -> None:
        """Alerts other than a crash are written after commit, one per kind, listing every detail."""
        self.deferred.setdefault(kind if kind in ALERT_KINDS else "llm_fallback", []).append(detail)

    def _record_calls(self) -> None:
        """The calls of the phase that just ran, in task order: the llm_calls table (outside any deal savepoint, so
        a failed deal's calls are still on record) and the run's own list."""
        for result in self.recorder.drain():
            self.calls.append(result)
            self.store.add_llm_call(LlmCallRow(run_id=self.run_id, **result.as_llm_call(self.root)))

    def _take(self, outcome: Outcome, sink: Callable[[Decision], None], *, buffered: bool, rid: str) -> None:
        """A role's outcome: its lines, its alerts and warnings; a fatal one (or a fallback under abort) stops."""
        for decision in outcome.decisions:
            sink(decision)
        shown = show_value(rid)
        for code in outcome.alerts:
            detail = next((d.line for d in outcome.decisions if d.outcome in (FALLBACK, FAILED)), None)
            self._alert_later(code, detail or f"{outcome.bot}: {code} ({shown})")
            if code != "llm_fallback":
                for text in self._stop_warnings(code, f"{code}: {outcome.bot} for {shown}"):
                    self._warn(text)
        if outcome.used_fallback:
            self.counts["fallbacks"] += 1
            self._warn(f"{outcome.bot} gave no usable answer for {shown}, so template text was used")
        stop = None
        if outcome.fatal:
            stop = f"{outcome.bot}: the call failed with {outcome.terminal} for {shown}, which is fatal (no retry, no template)"
        elif outcome.used_fallback and self.app.on_llm_failure == "abort":
            stop = f"{outcome.bot} fell back to a template for {shown} and on_llm_failure is abort"
        if stop is not None:
            if buffered:
                for decision in outcome.decisions:
                    self.console.line(decision.line)
            raise _Abort(stop)

    # -- the bot pool -------------------------------------------------------------------------------------------

    def _parallel(self, jobs: Sequence[Callable[[], Any]]) -> list[tuple[Any, BaseException | None]]:
        """Run the jobs in the pool; (result, error) per job, in job order. With ``cache_warmup: auto`` a phase of 3
        or more calls runs its first one alone, so the others can read the prompt cache it writes."""
        phase = self._phase
        self._phase += 1
        results: list[tuple[Any, BaseException | None]] = [(None, None)] * len(jobs)

        def one(index: int) -> None:
            with self.recorder.task((phase, index)):
                try:
                    results[index] = (jobs[index](), None)
                except Exception as exc:  # noqa: BLE001 - the caller decides: a failed deal, or a stop
                    results[index] = (None, exc)

        start = 0
        if self.app.limits.cache_warmup == "auto" and len(jobs) >= 3:
            one(0)
            start = 1
        rest = range(start, len(jobs))
        if len(rest) == 1 or self.app.limits.parallel_bot_calls == 1:
            for index in rest:
                one(index)
        elif rest:
            workers = min(self.app.limits.parallel_bot_calls, len(rest))
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="drivecars-bot") as pool:
                list(pool.map(one, rest))
        self.console.debug(f"phase {phase}: {len(jobs)} job(s)")
        return results

    # -- the run ------------------------------------------------------------------------------------------------

    def execute(self) -> None:
        """Every stage, inside the caller's transaction. Sets ``exit_code``."""
        self.store.insert_run(
            RunRow(run_id=self.run_id, label=self.label, run_date=self.run_date.isoformat(), started_at=self.started_at,
                   status="running", backend=self.backend, dry_run=self.options.dry_run,
                   rules_hash=self.loaded.rules_hash)  # fmt: skip
        )
        self._load_items()
        stages = (
            ("events", self._stage_events),
            ("do-not-contact", self._stage_dnc),
            ("changes", self._stage_changes),
            ("replies", self._stage_replies),
            (self.words.requests, self._stage_deals),
            ("queue", self._stage_queue),
        )
        for name, stage in stages:
            self.console.banner(name)
            with self.activity.stage(name):
                stage()
        self.exit_code = EXIT_WARNINGS if self.warnings else EXIT_OK
        calls, tokens, cost = bot_usage(self.calls)
        self.store.update_run(
            self.run_id,
            status=STATUS[self.exit_code],
            exit_code=self.exit_code,
            finished_at=_aware(self.clock()).astimezone(self.tz).isoformat(timespec="seconds"),
            counts=self.final_counts(),
            tokens=tokens,
            cost_usd=round(sum(cost.values()), 6),
        )

    def final_counts(self) -> dict[str, int]:
        counts = Counter(self.counts)
        counts["queued"] = len(self.new_items)
        for kind in KINDS:
            counts[f"queued_{kind}"] = sum(1 for row in self.new_items if row.kind == kind)
        counts["handoffs"] = counts[f"queued_{HANDOFF_ITEM}"]
        counts["withdrawn"] = sum(1 for line in self.lines if line.startswith(f"[{WITHDRAWN}]"))
        counts["blocked"] = sum(1 for line in self.lines if line.startswith(f"[{BLOCKED}]"))
        counts["warnings"] = len(self.warnings)
        counts["bot_calls"] = len(self.calls)
        return {key: int(counts.get(key, 0)) for key in COUNT_KEYS}

    def _load_items(self) -> None:
        """Today's listings from the source files, with the persisted overlay on top: listings added by a change,
        and the sold status set by a change or a reply."""
        items: dict[str, Item] = {}
        for check in self.pre.inputs:
            if check.kind != "source" or check.status != "ok":
                continue
            for item in check.data:
                if item.id in items:
                    self._warn(f"listing id {show_value(shown_id(item, self.policy))} is in more than one source file; the first one is used")
                    continue
                items[item.id] = item
        for row in self.store.list_items():
            if row.origin == ORIGIN_CHANGE and row.item_id not in items and isinstance(row.fields, dict) and row.fields.get("id"):
                items[row.item_id] = Item.from_dict(row.fields, self.loaded.pack)
            if row.status == SOLD and row.item_id in items and items[row.item_id].status != SOLD:
                items[row.item_id] = replace(items[row.item_id], status=SOLD)
        self.items = items

    # -- shared helpers -------------------------------------------------------------------------------------------

    def _enqueue(
        self,
        row: QueueRow,
        sink: Callable[[Decision], None],
        on_queued: Callable[[QueueRow], None],
        *,
        subject: str,
        facts: Any = None,
    ) -> QueueRow | None:
        """Queue one item through the same check an edited item gets (``validators.edit_validator``); a body that
        fails it is not queued (a BLOCKED line and a warning). Returns the item (new or the one already there)."""
        queued, created, blocked = self._store_row(row, facts)
        return self._announce(row.kind, row.request_id or NO_REQUEST, subject, queued, created, blocked, sink, on_queued)

    def _store_row(self, row: QueueRow, facts: Any = None) -> tuple[QueueRow | None, bool, str | None]:
        """Check a draft the way an edited item is checked, then queue it: (the item, created, why it was not queued)."""
        problems = edit_validator(self.policy.rules, facts)(row.kind, row.body)
        if problems:
            return None, False, f"{self.words.label(row.kind)} not queued: {problems[0]}"
        queued, created = enqueue(self.store, row, words=self.words)
        return queued, created, None

    def _announce(
        self,
        kind: str,
        rid: str,
        subject: str,
        queued: QueueRow | None,
        created: bool,
        blocked: str | None,
        sink: Callable[[Decision], None],
        on_queued: Callable[[QueueRow], None],
    ) -> QueueRow | None:
        """The decision line (and the warning, for a blocked draft) for what ``_store_row`` did."""
        shown = self.words.label(kind)
        if blocked is not None or queued is None:
            sink(Decision(BLOCKED, rid, subject, blocked or f"{shown} not queued"))
            self._warn(f"a {shown} for {show_value(rid)} failed the checks and was not queued")
            return None
        if created:
            to = show_value(queued.recipient or "-")
            sink(Decision(QUEUED, rid, str(queued.item_id), f"{shown} to {to} (approver {show_value(queued.approver or '-')})"))
            on_queued(queued)
        return queued

    # -- the MCP tools: the run's writes, called directly or through the in-process MCP client ----------------------

    def _tool(self, name: str, **arguments: str) -> dict[str, Any]:
        """One of the three tools: through the MCP client with --via-mcp, else the same method called directly."""
        if self.mcp is not None:
            return self.mcp.call(name, **arguments)
        result: dict[str, Any] = getattr(self.tools, name)(**arguments)
        return result

    def mcp_counts(self) -> dict[str, int] | None:
        """How many MCP calls of each tool this run made; None without --via-mcp."""
        return dict(self.mcp.calls) if self.mcp is not None else None

    def tool_read_listings(self, source: str) -> dict[str, Any]:
        """``read_listings``: the rows of one source as this run read them (the rows preflight kept)."""
        check = next((c for c in self.pre.inputs if c.kind == "source" and c.name == source), None)
        if check is None:
            raise mcp_server.unknown_source(self.loaded, source)
        if check.status != "ok":
            raise mcp_server.ToolRefusal(f"source {show_value(source, 40)} was not read in this run")
        context = [item for c in self.pre.inputs if c.kind == "source" and c.status == "ok" for item in c.data]
        return mcp_server.listing_view(self.loaded, source, check.data, check.invalid, run_date=self.run_date, context=context)

    def tool_create_handoff(self, reply_key: str, summary: str, request_id: str) -> dict[str, Any]:
        """``create_handoff``: queue the hand-off for a reply this run is handling. Refused (nothing written) for an
        unknown reply key, for a request that is not that reply's, for a summary that is not one plain line within the
        draft rule's length, and for a text the draft checks refuse (the same check an edited item gets)."""
        draft = self._handoffs.get(reply_key)
        if draft is None:
            return _refused("no reply with this key is being handled in this run")
        if request_id != draft.request_id:
            return _refused("request_id is not the request of this reply")
        limit = self.policy.rules.drafts.handoff_summary.max_chars
        if any(unicodedata.category(char) in _HIDDEN_CATEGORIES for char in summary):
            return _refused(f"{self.words.label(HANDOFF_ITEM)} not queued: the summary must be one plain line (no control or invisible characters)")
        if len(summary) > limit:
            return _refused(f"{self.words.label(HANDOFF_ITEM)} not queued: the summary is {len(summary)} characters long; the limit is {limit}")
        queued, created, blocked = self._store_row(self._handoff_row(draft, summary), None)
        if blocked is not None or queued is None:
            return _refused(blocked or f"{self.words.label(HANDOFF_ITEM)} not queued")
        return {"ok": True, "item_id": queued.item_id, "created": created, "reason": None}

    def _withdraw_pending(self, match: Callable[[QueueRow], bool], reason: str, sink: Callable[[Decision], None]) -> int:
        """Withdraw every pending seller enquiry ``match`` picks. Returns how many."""
        done = 0
        for row in self.store.list_queue(state="pending", kind=ENQUIRY):
            if not match(row):
                continue
            outcome = withdraw(self.store, str(row.item_id), reason=reason, at=self.stamp)
            if outcome.ok:
                done += 1
                listing = show_value(row.target_item_id or "-")
                sink(Decision(WITHDRAWN, row.request_id or NO_REQUEST, str(row.item_id), f"enquiry to {listing} withdrawn: {reason}"))
        return done

    def _mark_sold(self, item: Item) -> str:
        """Set a listing sold in the overlay (sold covers its whole car). Returns the car's key."""
        row = self.store.get_item(item.id)
        if row is None:
            self.store.insert_item(
                ItemRow(item_id=item.id, source=item.source, unit_key=item.unit_key, fields=item.to_dict(), status=SOLD,
                        origin=item.origin, updated_run=self.run_id)  # fmt: skip
            )
        elif row.status != SOLD:
            self.store.update_item(item.id, status=SOLD, updated_run=self.run_id)
        self.items[item.id] = replace(item, status=SOLD)
        return _unit_of(item)

    def _unit_listings(self, unit: str) -> set[str]:
        return {i.id for i in self.items.values() if _unit_of(i) == unit}

    def _meta(self, outcome: Outcome | None, by: str, *, flags: Sequence[str], **extra: Any) -> dict[str, Any]:
        """Queue meta: attention flags and provenance."""
        call = None
        if outcome is not None and by != TEMPLATE:
            call = next((c for c in reversed(outcome.calls) if c.ok), None)
        provenance = {
            "bot": by,
            "model_used": call.model_used if call else None,
            "effort": call.effort if call else None,
            "prompt_hash": call.prompt_hash if call else None,
            "rules_hash": self.loaded.rules_hash,
            "cached": bool(call.cached) if call else False,
            "fallback_used": by == TEMPLATE and outcome is not None and outcome.used_fallback,
        }
        return {"flags": list(dict.fromkeys(flags)), "provenance": provenance, "run_id": self.run_id, **extra}

    # -- display, for the code-written parts of notes and hand-offs ----------------------------------------------

    def _field_text(self, item: Item, name: str) -> str:
        value = item.fields.get(name)
        if value is None and name == self.policy.rules.merge.key:
            value = item.unit_key
        if value is None or (isinstance(value, str) and not value.strip()):
            return ""
        definition = self.policy.item_def(name)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if definition is not None and definition.type == "int":
                return str(int(value))
            key = (definition.format or definition.type) if definition is not None else None
            template = self.policy.pack.display.get(key) if key and key != "item_title" else None
            if template:
                try:
                    return template.format(value=value)
                except (ValueError, TypeError, KeyError, IndexError):
                    pass
            return f"{value:,}"
        if isinstance(value, (date, datetime)):
            return value.isoformat()
        return show_value(value)

    def _title(self, item: Item) -> str:
        """The item as the pack's display.item_title shows it, each field as ``_field_text`` shows it."""
        template = self.policy.pack.display.get("item_title", "")
        if line_problem(template, self.policy.pack.item_fields) is None:
            text = render_line(template, lambda name: self._field_text(item, name))
            if text:
                return text
        return item_title(item, self.policy)

    def _line(self, name: str, item: Item) -> str:
        """One of the pack's display lines for an item (display.note_line, note_listed or note_flagged)."""

        def value(field: str) -> str:
            if field == "id":
                return show_value(item.id)
            if field == "item_title":
                return self._title(item)
            if field == "price":
                return self._price(item)
            return self._field_text(item, field)

        return render_line(self.policy.pack.display[name], value)

    def _price(self, item: Item) -> str:
        for name in self.policy.price_fields:
            if isinstance(item.fields.get(name), (int, float)):
                return self._field_text(item, name)
        return "price not listed"

    def _car_ref(self, verdict: CarVerdict) -> str:
        return car_ref(verdict.car, self.policy)

    def _shown_ref(self, listing_id: str) -> str:
        """A listing id for a line or a queue item: its stand-in when a flag matched the id (``rules.shown_ref``)."""
        return shown_ref(listing_id, self.policy)

    def _is_listing(self, stored: str | None, listing_id: str) -> bool:
        """A queue item's target names this listing: it is the id itself, or the stand-in a hand-off stores for a
        flagged id (``_shown_ref``). Only where a hand-off row can be read (``_stop_keys_on_record``,
        ``_contact_status``); the state keeps raw ids everywhere else, so those compare plainly, and no id read from a
        file starts like a stand-in (``parse.clean_id``)."""
        if stored is None:
            return False
        return stored == listing_id or (stored.startswith(FLAGGED_ID) and stored == self._shown_ref(listing_id))

    def _in_listings(self, stored: str | None, listing_ids: Collection[str]) -> bool:
        """``_is_listing`` for any of these listing ids."""
        return any(self._is_listing(stored, listing_id) for listing_id in listing_ids)

    def _key_flagged(self, unit: str) -> bool:
        """A flag matched the merge key's value on one of today's listings with this unit key (``rules.key_flags``)."""
        return bool(key_flags((item for item in self.items.values() if _unit_of(item) == unit), self.policy))

    def _shown_unit(self, unit: str) -> str:
        """A unit key for a line: FLAGGED_VALUE when a flag matched it (``_key_flagged``), else the key."""
        return FLAGGED_VALUE if self._key_flagged(unit) else show_value(unit)

    def _kept_ref(self, ref: str) -> str | None:
        """Another listing's id or rego as the facts kept with an enquiry hold it (``validators.kept_facts``): as the
        writer saw it, so no flagged value is stored raw. A flagged merge key is left out (the writer saw "(flagged)"),
        and a flagged id is its stand-in (``_shown_ref``), which a draft that names it still names."""
        return None if self._key_flagged(ref) else self._shown_ref(ref)

    def _handoff_unit(self, item: Item) -> str | None:
        """The unit key a hand-off carries: none when a flag matched the merge key, or the id a "<source>:<id>" key
        is made of."""
        unit = _unit_of(item)
        if self._key_flagged(unit) or (item.unit_key is None and shown_id(item, self.policy) != item.id):
            return None
        return unit

    # -- events ---------------------------------------------------------------------------------------------------

    def _stage_events(self) -> None:
        events = _input(self.pre, "events")
        if events is None:
            self.console.line("no events file in the inbox")
            return
        rules_now = trigger_hash(self.policy)
        # The payload hash of the copy of each id that counts as the first: the one recorded as processed, else the
        # first one judged here. A copy refused as older, or held as dated after the run's date, is no first copy, so a
        # later one is judged on its own time.
        first_seen: dict[str, str] = {}
        for event in events:
            seen = first_seen.get(event.event_id)
            again: str | None = None
            if seen is None:
                done = self.store.get_processed("event", event.event_id)
                seen = done.payload_hash if done is not None else None
                again = self._judged_again(done, event, rules_now) if done is not None else None
            row = self.store.get_request(event.request_id)
            state = DealState(row.status, row.criteria_requested, _last_event_at(row)) if row is not None else None
            last_judged, last_applied = self._last_events(event)
            decided = triage_event(event, state, self.policy, seen_payload=None if again else seen, judged_again=again,
                                   last_judged=last_judged, last_applied=last_applied, run_date=self.run_date)  # fmt: skip
            refused = decided.older_than is not None or decided.after_run_date is not None
            if event.event_id not in first_seen and (seen is not None or not refused):
                first_seen[event.event_id] = seen if seen is not None else event.payload_hash
            self._decide(decided.decision)
            if decided.outcome == CONFLICT and decided.after_run_date is not None:
                # Dated after the run's date: held. Not applied, never judged by the trigger and not marked processed
                # (an event judged again keeps its row as it was), so no later time check counts it; a run dated on
                # or after its date judges it when its file carries it again.
                self.counts["events_conflict"] += 1
                self._alert_later("event_after_run_date", decided.line)
                self._warn(f"event {show_value(event.event_id)} for {self.words.request} {show_value(event.request_id)} "
                           f"is dated after this run's date ({self.run_date.isoformat()}); it was held, not applied")  # fmt: skip
                self._read_notice("event", event)
                continue
            if decided.outcome == CONFLICT and decided.older_than is not None:
                # Older than the last event applied to its deal (a close) or judged for it (any other change): not
                # applied, and not marked processed (so it never counts as judged), so a copy with its time corrected is
                # judged afresh (the same copy again gives this line and alert again).
                side = decided.older_side or LAST_JUDGED
                self.counts["events_conflict"] += 1
                self.older_sides.add(side)
                self._alert_later("event_out_of_order", decided.line)
                self._warn(f"event {show_value(event.event_id)} is older than the last event {side} "
                           f"{self.words.request} {show_value(event.request_id)}; it was not applied")  # fmt: skip
                self._read_notice("event", event)
                continue
            if decided.outcome == CONFLICT:
                self.counts["events_conflict"] += 1
                self._alert_later("event_conflict", decided.line)
                self._warn(f"event {show_value(event.event_id)} came again with different content; the first one was used")
                continue
            if decided.outcome == DUPLICATE:
                self.counts["events_duplicate"] += 1
                continue
            self.counts["events_processed" if decided.outcome == PROCESS else "events_ignored"] += 1
            self._read_notice("event", event)
            self._apply_event(decided.action, event, decided.request, row)
            # An ignored event keeps the trigger rules it was judged under, so a change of them judges it again; every
            # judged event keeps its request and time, which the older-event check reads.
            judged = {"outcome": decided.outcome, "trigger_hash": rules_now if decided.outcome == IGNORE else None,
                      "request_id": event.request_id, "event_at": event.time.isoformat()}  # fmt: skip
            if again:
                self.store.update_processed("event", event.event_id, run_id=self.run_id, **judged)
            else:
                self.store.mark_processed("event", event.event_id, run_id=self.run_id, payload_hash=event.payload_hash,
                                          **judged)  # fmt: skip

    def _last_events(self, event: Event) -> tuple[JudgedEvent | None, JudgedEvent | None]:
        """The newest events already judged for the event's request id, other than the event itself (one judged again
        is compared with the others): any, applied or ignored (for an open, a reopen or an update), and applied only
        (for a close), from the request, time and outcome kept with each recorded event. A row recorded before they
        were kept does not count; a value that does not read back stops the run (rolled back)."""
        judged: JudgedEvent | None = None
        applied: JudgedEvent | None = None
        for done in self.store.list_processed(kind="event", request_id=event.request_id):
            if done.input_key == event.event_id or done.event_at is None:
                continue
            seen = JudgedEvent(datetime.fromisoformat(done.event_at), done.input_key)
            if judged is None or seen.at > judged.at:
                judged = seen
            if done.outcome == PROCESS and (applied is None or seen.at > applied.at):
                applied = seen
        return judged, applied

    def _judged_again(self, done: ProcessedInputRow, event: Event, rules_now: str) -> str | None:
        """Why an event recorded as processed is judged again (a ``rules.JUDGED_AGAIN`` key), or None for a duplicate or
        a conflict. Only the same content that was only ignored, under other trigger rules than ``rules_now`` or under
        rules not kept with it (a row recorded before they were, whose run's decision line says it was ignored)."""
        if done.payload_hash != event.payload_hash:
            return None
        if done.outcome == IGNORE:
            return None if done.trigger_hash == rules_now else "changed" if done.trigger_hash else "unknown"
        if done.outcome is None and self._ignored_by_its_run(done, event):
            return "unknown"
        return None

    def _ignored_by_its_run(self, done: ProcessedInputRow, event: Event) -> bool:
        """A row recorded before outcomes were kept: the run that recorded it ignored it. Its decision line in that run
        (the event's request, its id as lines show it, PROCESS or IGNORE: one per run) says so; none, or both, is taken
        as acted on, so the event stays a duplicate as before."""
        if done.run_id is None:
            return False
        shown = show_value(event.event_id)
        outcomes = {d.outcome for d in self.store.list_decisions(run_id=done.run_id, request_id=event.request_id)
                    if d.subject == shown and d.outcome in (PROCESS, IGNORE)}  # fmt: skip
        return outcomes == {IGNORE}

    def _apply_event(self, action: str, event: Any, request: Request | None, row: RequestRow | None) -> None:
        if action in (OPEN, REQUEST_CRITERIA, UPDATE) and request is not None:
            status = DEAL_AWAITING if action == REQUEST_CRITERIA else DEAL_OPEN
            values: dict[str, Any] = {
                "pipeline": request.pipeline,
                "stage": request.stage,
                "status": status,
                "customer": request.customer,
                "owner": request.owner,
                "criteria": {k: _json_value(v) for k, v in request.criteria.items()},
                "notes": request.notes,
                "updated_run": self.run_id,
                "last_event_at": event.time.isoformat(),
            }
            if row is None:
                self.store.insert_request(RequestRow(request_id=request.id, opened_run=self.run_id, **values))
            elif action == UPDATE:
                self.store.update_request(request.id, **values)
            else:  # a closed deal back in the trigger stage: a new search, so a new note
                self.store.update_request(request.id, last_note_hash=None, **values)
        elif action == CLOSE and row is not None:
            self.store.update_request(row.request_id, status=DEAL_CLOSED, stage=event.to_stage, updated_run=self.run_id,
                                      last_event_at=event.time.isoformat())  # fmt: skip
            stage = show_value(event.to_stage)
            self._withdraw_pending(lambda r: r.request_id == row.request_id,
                                   f"the {self.words.request} moved to {stage}", self._decide)  # fmt: skip
            # Its search stops, so its shortlist is no longer current (status and the reports show current rows only);
            # a closed deal back in the trigger stage is searched afresh and ranks its cars again.
            for entry in self.store.list_shortlist(request_id=row.request_id, state="current"):
                self.store.update_shortlist(row.request_id, entry.unit_key, state="withdrawn", updated_run=self.run_id)

    # -- the do-not-contact file -------------------------------------------------------------------------------

    def _stage_dnc(self) -> None:
        entries = _input(self.pre, "dnc") or ()
        for entry in entries:
            if not entry.key or self.store.get_dnc(entry.key) is not None:
                continue
            logged = entry.logged_at.isoformat() if entry.logged_at is not None else self.stamp
            self.store.add_dnc(DncRow(key=entry.key, kind="unit", note=entry.note, logged_at=logged, origin="file"))
            self.counts["dnc_added"] += 1
            unit = self._shown_unit(entry.key)
            self._decide(Decision(DNC, NO_REQUEST, f"{self.policy.word('unit')} {unit}",
                                  f"added from the do-not-contact file ({entry.row_ref}); permanent", (RULE_DNC,)))  # fmt: skip
            self._withdraw_pending(lambda r, key=entry.key: r.unit_key == key, f"{unit} is on do-not-contact", self._decide)  # type: ignore[misc]  # mypy cannot infer a lambda that binds its values as default arguments
            self._read_notice("do-not-contact", entry)

    # -- listing changes ----------------------------------------------------------------------------------------

    def _stage_changes(self) -> None:
        changes = _input(self.pre, "changes")
        if changes is None:
            self.console.line("no changes file in the inbox")
            return
        known = self._change_listing_index()
        for change in changes:
            if self.store.get_processed("change", change.key) is not None:
                subject = f"change {show_value(self._shown_ref(_one_or_typed(change.item_id, known.get(change.source, {}))))}"
                self.counts["changes_duplicate"] += 1
                self._decide(Decision(DUPLICATE, NO_REQUEST, subject, f"already applied ({change.row_ref}), so it is skipped"))
                continue
            self._read_notice("change", change)
            index = known.setdefault(change.source, {})
            applied = self._change_sold(change, index) if change.kind == CHANGE_SOLD else self._change_new(change, index)
            if not applied:  # an id that could name several listings: nothing applied, so the next run reads it again
                continue
            self.store.mark_processed("change", change.key, run_id=self.run_id, payload_hash=change.key)
            self.counts["changes_applied"] += 1

    def _change_listing_index(self) -> dict[str, dict[str, list[str]]]:
        """Per source code, the listing ids a change row of that source can name (``resolve_listing_id``): today's
        listings of the source with the overlay, and the overlay's listings stored under it (``_stored_listings``)."""
        ids: dict[str, list[str]] = {}
        for item in self.items.values():
            ids.setdefault(item.source, []).append(item.id)
        for row in self._stored_listings():
            if row.source is not None:
                ids.setdefault(row.source, []).append(row.item_id)
        return {code: listing_id_index(found) for code, found in ids.items()}

    def _stored_listings(self) -> list[ItemRow]:
        """The overlay rows that are listings (they keep the listing's fields). The row a sold change writes for an id
        that matched nothing is only a placeholder under the id as typed: no listing, so no id-matching index holds it,
        or the same listing spelled exactly would later look like one of two."""
        return [row for row in self.store.list_items() if isinstance(row.fields, dict) and row.fields.get("id")]

    def _typed_names(self, matches: Sequence[str]) -> str:
        return ", ".join(show_value(self._shown_ref(listing_id)) for listing_id in matches)

    def _change_sold(self, change: Change, index: Mapping[str, Sequence[str]]) -> bool:
        """A sold row. Its id is resolved among the listings of the row's source: one match is that listing; none keeps
        the row as typed (a placeholder, sold for a listing with exactly that id) and adds a WARN line; several mark nothing (it never picks one): a
        line, a WARN line, and False, so the row is not marked applied. True when the row was applied."""
        sold = self.words.sold
        matches = resolve_listing_id(change.item_id, index)
        typed = show_value(self._shown_ref(change.item_id))
        where = f"change {safe_text(change.row_ref, 80)}: listing id {typed}"
        source = show_value(change.source)
        if len(matches) > 1:
            names = self._typed_names(matches)
            why = f"{sold} ({change.row_ref}); the id could name any of {names}, so none is marked {sold}"
            self._decide(Decision(CHANGE, NO_REQUEST, f"change {typed}", why))
            self._notice(f"{where} could name any of {names} in source {source}, so none was marked {sold}; {MUST_CHECK}")
            return False
        if matches:
            change = replace(change, item_id=matches[0])
        subject = f"change {show_value(self._shown_ref(change.item_id))}"
        item = self.items.get(change.item_id)
        if item is None or item.source != change.source:  # every row that matched nothing comes here
            if self.store.get_item(change.item_id) is None:
                self.store.insert_item(ItemRow(item_id=change.item_id, source=change.source, status=SOLD, origin="file",
                                               updated_run=self.run_id))  # fmt: skip
            else:
                self.store.update_item(change.item_id, status=SOLD, updated_run=self.run_id)
            sold = self.words.sold
            why = f"{sold} ({change.row_ref}); not in today's files, so it is kept as {sold} for when it appears"
            self._decide(Decision(CHANGE, NO_REQUEST, subject, why))
            if not matches:
                self._notice(f"{where} names no listing of source {source}; it is kept as {sold} for a listing with "
                             f"exactly this id, and {MUST_CHECK}")  # fmt: skip
            reason = f"listing {show_value(self._shown_ref(change.item_id))} is {sold}"
            self._withdraw_pending(lambda r: r.target_item_id == change.item_id, reason, self._decide)
            return True
        unit = self._mark_sold(item)
        listings = self._unit_listings(unit)
        sold = self.words.sold
        whole = f"; {self.words.unit} {self._shown_unit(unit)} is {sold} as a whole" if len(listings) > 1 else ""
        self._decide(Decision(CHANGE, NO_REQUEST, subject, f"{sold} ({change.row_ref}){whole}"))
        reason = f"{self.words.unit} {self._shown_unit(unit)} is {sold}"
        self._withdraw_pending(lambda r: r.unit_key == unit or r.target_item_id in listings, reason, self._decide)
        return True

    def _change_new(self, change: Change, index: dict[str, list[str]]) -> bool:
        """A new listing row. Its id is resolved among the listings of the row's source like a sold row's: one match
        means the listing is already known (as that id); several add a WARN line and go on as no match (known only
        when an id is written exactly like it); none is a new listing, added (and to ``index``). Always True."""
        item = change.item
        if item is None:
            return True
        matches = resolve_listing_id(item.id, index)
        known = matches[0] if len(matches) == 1 else None
        if known is None and (item.id in self.items or self.store.get_item(item.id) is not None):
            known = item.id
        if known is not None:
            subject = f"change {show_value(self._shown_ref(known))}"
            self._decide(Decision(CHANGE, NO_REQUEST, subject, f"new listing already known ({change.row_ref}); kept as it is"))
        else:
            self.store.insert_item(
                ItemRow(item_id=item.id, source=item.source, unit_key=item.unit_key, fields=item.to_dict(), status=item.status,
                        origin=ORIGIN_CHANGE, updated_run=self.run_id)  # fmt: skip
            )
            self.items[item.id] = item
            index.setdefault(listing_id_key(item.id), []).append(item.id)
            subject = f"change {show_value(self._shown_ref(item.id))}"
            self._decide(Decision(CHANGE, NO_REQUEST, subject, f"new listing added ({change.row_ref})"))
        if len(matches) > 1:
            where = f"change {safe_text(change.row_ref, 80)}: new listing id {show_value(self._shown_ref(item.id))}"
            done = "it was not added again" if known is not None else "it was added as a new listing"
            self._notice(f"{where} could name any of {self._typed_names(matches)} in source {show_value(change.source)}; "
                         f"{done}, and {MUST_CHECK}")  # fmt: skip
        return True

    # -- replies ----------------------------------------------------------------------------------------------------

    def _deal_for_listing(self, listing_id: str) -> tuple[RequestRow | None, bool]:
        """(the deal, solicited): the deal a listing was contacted for (its approved enquiry's, from contacts), else
        the deal its drafted enquiry was for (for routing only). Solicited only when an enquiry was sent: a contacts
        row. A reply to an enquiry still pending, or never drafted, is unsolicited."""
        contacts = [c for c in self.store.list_contacts() if c.item_id == listing_id and c.request_id]
        rid = contacts[-1].request_id if contacts else None
        if rid is None:
            drafted = [r for r in self.store.list_queue(kind=ENQUIRY) if r.target_item_id == listing_id and r.request_id]
            rid = drafted[-1].request_id if drafted else None
        return (self.store.get_request(rid) if rid else None), bool(contacts)

    def _stage_replies(self) -> None:
        replies = _input(self.pre, "replies")
        if replies is None:
            self.console.line("no replies file in the inbox")
            return
        # (the key as read, the reply with its listing id resolved, the listing, the deal, solicited, the matches)
        fresh: list[tuple[str, Reply, Item | None, RequestRow | None, bool, tuple[str, ...]]] = []
        keys: set[str] = set()
        known = self._reply_listing_index()
        for reply in replies:
            if reply.key in keys or self.store.get_processed("reply", reply.key) is not None:
                self.counts["replies_duplicate"] += 1
                why = f"already handled ({reply.row_ref}), so it is skipped"
                shown = show_value(self._shown_ref(_one_or_typed(reply.listing_id, known)))
                self._decide(Decision(DUPLICATE, NO_REQUEST, f"reply {shown}", why))
                continue
            keys.add(reply.key)
            self._read_notice("reply", reply)
            fresh.append((reply.key, *self._resolve_reply(reply, known)))
        jobs = [
            partial(triage, reply, self.ctx, item=item, deal=_request_of(row) if row is not None else None)
            for _key, reply, item, row, _solicited, _matches in fresh
        ]
        results = self._parallel(jobs)
        self._record_calls()
        for (key, reply, item, row, solicited, matches), (outcome, error) in zip(fresh, results, strict=False):
            if error is not None:
                raise error  # a shared stage is all or nothing
            rid = row.request_id if row is not None else NO_REQUEST
            self._take(outcome, self._decide, buffered=False, rid=rid)
            self._apply_reply(reply, item, row, outcome, solicited=solicited, matches=matches)
            # the key as read: the same row again is a duplicate whatever today's listings resolve it to
            self.store.mark_processed("reply", key, run_id=self.run_id, payload_hash=key)
            self.counts["replies_handled"] += 1

    def _reply_listing_index(self) -> dict[str, list[str]]:
        """The listing ids a reply can name (``resolve_listing_id``): today's listings with the overlay, and the
        listings the state has an enquiry or a contact for, so a reply naming one that left today's files is still
        found. A hand-off's stand-in for a flagged id is never one (the state keeps raw ids everywhere else)."""
        ids = [*self.items, *(row.item_id for row in self._stored_listings())]
        ids += [c.item_id for c in self.store.list_contacts() if c.item_id]
        ids += [r.target_item_id for r in self.store.list_queue(kind=ENQUIRY) if r.target_item_id]
        return listing_id_index(i for i in ids if not i.startswith(FLAGGED_ID))

    def _resolve_reply(
        self, reply: Reply, known: Mapping[str, Sequence[str]]
    ) -> tuple[Reply, Item | None, RequestRow | None, bool, tuple[str, ...]]:
        """(the reply, its listing, the deal, solicited, the matches) for a reply's typed listing id. Exactly one match:
        the reply carries that listing's own id from here on (triage, do-not-contact, withdrawals, the hand-off and
        every line), with the listing and its deal. None: the reply as typed, today's path for an unknown listing.
        Two or more: the same, and no deal either (it never picks one); ``_stop`` blocks every one of them."""
        matches = resolve_listing_id(reply.listing_id, known)
        if len(matches) == 1:
            reply = replace(reply, listing_id=matches[0])
            return reply, self.items.get(reply.listing_id), *self._deal_for_listing(reply.listing_id), matches
        if not matches:
            return reply, None, *self._deal_for_listing(reply.listing_id), matches
        return reply, None, None, False, matches

    def _unmatched_warning(self, reply: Reply, matches: Sequence[str], *, stop: bool) -> str:
        """The WARN line for a reply whose typed listing id named no listing, or several (``_notice``)."""
        where = f"reply {safe_text(reply.row_ref, 80)}: listing id {show_value(self._shown_ref(reply.listing_id))}"
        if not matches:
            return f"{where} names no known listing, so it was handled as an unknown listing; {MUST_CHECK}"
        blocked = (f"; the {self.policy.word('unit')} of each is on do-not-contact and their unsent enquiries are withdrawn"
                   if stop else "")  # fmt: skip
        return (f"{where} could name any of {self._typed_names(matches)}, so none was picked and it was handled as an "
                f"unknown listing{blocked}; {MUST_CHECK}")  # fmt: skip

    def _apply_reply(self, reply: Reply, item: Item | None, row: RequestRow | None, outcome: TriageOutcome, *,
                     solicited: bool, matches: Sequence[str]) -> None:  # fmt: skip
        """What a triaged reply does. ``matches``: the listings its typed id named (``_resolve_reply``); for none or
        several, a WARN line, and a stop also blocks every one of several."""
        actions = set(outcome.actions)
        rid = row.request_id if row is not None else NO_REQUEST
        subject = f"reply {show_value(self._shown_ref(reply.listing_id))}"
        notes: list[str] = []
        sold_unknown = False
        stop = bool(actions & set(DNC_ACTIONS))
        several = len(matches) > 1
        if len(matches) != 1:
            self._notice(self._unmatched_warning(reply, matches, stop=stop))
        if several:  # the hand-off says what is known, and claims nothing about any one of them
            notes.append(f"The listing id {show_value(self._shown_ref(reply.listing_id))} could name any of "
                         f"{self._typed_names(matches)}, so none was picked: check which one this reply is about.")  # fmt: skip
        if stop:
            notes.append(self._stop(reply, item, rid, subject, others=matches if len(matches) > 1 else ()))
        if MARK_SOLD in actions:
            if item is None:
                sold_unknown = True
                why = f"the listing is not in today's files, so it cannot be marked {self.words.sold}; handed to a person"
                self._decide(Decision(self.words.tag(), rid, subject, why))
            else:
                unit = self._mark_sold(item)
                listings = self._unit_listings(unit)
                shown = show_value(shown_id(item, self.policy))
                said = f"listing {shown} marked {self.words.sold}, as its {self.words.counterparty} said"
                self._decide(Decision(self.words.tag(), rid, subject, said))
                reason = f"the {self.words.counterparty} of {shown} said it is {self.words.sold}"
                self._withdraw_pending(lambda r: r.unit_key == unit or r.target_item_id in listings, reason, self._decide)
        closed = row is not None and row.status == DEAL_CLOSED
        if outcome.handoff or closed or not solicited or sold_unknown:
            self._handoff(reply, item, row, outcome, notes, closed=closed, solicited=solicited, several=several)

    def _stop(self, reply: Reply, item: Item | None, rid: str, subject: str, *, others: Sequence[str] = ()) -> str:
        """A stop: the car and the seller go on do-not-contact for good, and their pending enquiries are withdrawn.
        For a listing not in today's files, the seller is blocked under every source's code (it fails closed).
        ``others``: the listings a typed id could name when it named several (``_resolve_reply``); none is picked, so
        the car of every one goes on do-not-contact too and their pending enquiries are withdrawn (it fails closed)."""
        keys: list[tuple[str, str]] = []
        if item is not None:
            if item.unit_key:
                keys.append((item.unit_key, "unit"))
            keys.append((item.contact_key, "identity"))
        else:
            keys += self._stop_keys_on_record(reply.listing_id)
        first: dict[str, str] = {}
        for key, kind in [*keys, *(pair for other in others for pair in self._car_keys(other))]:
            first.setdefault(key, kind)  # each key once, with its first kind (the key is the row's key)
        keys = list(first.items())
        note = f"asked us to stop ({reply.listing_id} reply, {reply.row_ref})"
        logged = reply.received_at.isoformat() if reply.received_at is not None else self.stamp
        for key, kind in keys:
            row = DncRow(key=key, kind=kind, item_id=reply.listing_id, note=note, logged_at=logged, origin="reply")
            _row, created = self.store.add_dnc(row)
            if created:
                self.counts["dnc_added"] += 1
        units = {key for key, kind in keys if kind == "unit"}
        people = {key for key, kind in keys if kind == "identity"}
        unit_word = self.policy.word("unit")
        shown_units = sorted(units)
        blocked = (f"{unit_word} {', '.join(self._shown_unit(u) for u in shown_units)} and " if shown_units else "") + (
            f"the {self.words.counterparty}"
        )
        every = f"(permanent, every {self.words.request})"
        self._decide(Decision(DNC, rid, subject, f"{blocked} added to do-not-contact {every}", (RULE_DNC,)))
        named = {reply.listing_id, *others}
        withdrawn = self._withdraw_pending(
            lambda r: r.unit_key in units or contact_key_of(r) in people or r.target_item_id in named,
            f"the {self.words.counterparty} asked us to stop",
            self._decide,
        )
        enquiries = "enquiry" if withdrawn == 1 else "enquiries"
        return f"Added to do-not-contact {every}: {blocked}. {withdrawn} pending {enquiries} withdrawn."

    def _car_keys(self, listing_id: str) -> list[tuple[str, str]]:
        """The do-not-contact keys for the car of one of several listings a stop could name: its rego from today's
        files, else the regos on record (``_stop_keys_on_record``). A listing of today's files with no rego gives its
        seller's key instead, and one on record with none gives every key on record, so the stop still holds."""
        item = self.items.get(listing_id)
        if item is not None:
            return [(item.unit_key, "unit")] if item.unit_key else [(item.contact_key, "identity")]
        on_record = self._stop_keys_on_record(listing_id)
        return [(key, kind) for key, kind in on_record if kind == "unit"] or on_record

    def _stop_keys_on_record(self, listing_id: str) -> list[tuple[str, str]]:
        """The do-not-contact keys for a stop whose listing is not in today's files (it fails closed): the seller under
        every source's code and the contact keys on record, and the car's key from the contacts, the queue and the
        overlay. A unit key that is also an identity key stays an identity (the key is the row's key)."""
        contacts = [c for c in self.store.list_contacts() if c.item_id == listing_id]
        rows = [r for r in self.store.list_queue() if self._is_listing(r.target_item_id, listing_id)]  # a hand-off's stand-in too
        people = [f"{src.code}:{listing_id}" for src in self.loaded.sources.listing_sources.values()]
        people += [c.contact_key for c in contacts if c.contact_key]
        people += [k for r in rows if (k := contact_key_of(r))]
        known = self.store.get_item(listing_id)
        units = [c.unit_key for c in contacts if c.unit_key]
        units += [r.unit_key for r in rows if r.unit_key]
        units += [known.unit_key] if known is not None and known.unit_key else []
        people = list(dict.fromkeys(people))
        return [(key, "identity") for key in people] + [(key, "unit") for key in dict.fromkeys(units) if key not in people]

    def _handoff(self, reply: Reply, item: Item | None, row: RequestRow | None, outcome: TriageOutcome,
                 notes: Sequence[str], *, closed: bool, solicited: bool, several: bool = False) -> None:  # fmt: skip
        """Queue the reply for a person, through the ``create_handoff`` tool: the run notes what it knows about the
        reply, then calls the tool (directly, or through the MCP client with --via-mcp) with the reply's key, its
        one-line summary and the deal. The tool builds the item and applies the draft checks; this method then writes
        the decision line for what came back."""
        draft = _HandoffDraft(reply, item, row, outcome, tuple(notes), closed, solicited, several)
        self._handoffs[reply.key] = draft
        summary = outcome.summary
        if several:  # the summary's "not in today's files" is not known here: say what is, no longer than it
            summary = summary.replace(f"({NOT_IN_FILES})", f"({SEVERAL_LISTINGS})")
        done = self._tool("create_handoff", reply_key=reply.key, summary=summary, request_id=draft.request_id)
        queued = self.store.get_queue_item(str(done["item_id"])) if done.get("ok") else None
        reason = None if queued is not None else str(done.get("reason") or f"{self.words.label(HANDOFF_ITEM)} not queued")
        self._announce(HANDOFF_ITEM, draft.request_id or NO_REQUEST, f"handoff {show_value(self._shown_ref(reply.listing_id))}", queued,
                       bool(done.get("created")), reason, self._decide, self._queued)  # fmt: skip

    def _handoff_row(self, draft: _HandoffDraft, summary: str) -> QueueRow:
        """The hand-off's queue item: code text plus the checked one-line summary; the reply itself is never copied
        (the body points at its row in the replies file)."""
        reply, item, row, outcome = draft.reply, draft.item, draft.row, draft.outcome
        policy = self.policy
        seller = policy.word("counterparty")
        approver = route(row.owner, policy) if row is not None else policy.no_owner_recipient
        listing = show_value(self._shown_ref(reply.listing_id))
        head = f"Reply from the {seller} of {listing}"
        if item is not None:  # a value a flag matched is never shown (withhold_flagged)
            head += f" ({self._title(withhold_flagged(item, policy))}, listed {self._price(item)})"
        head += f", about {show_value(row.request_id)}." if row is not None else "."
        lines = [head]
        if summary:
            lines.append(f"Summary: {summary}")
        unsure = f"; unsure: {', '.join(outcome.unsure)}" if outcome.unsure else ""
        lines.append(f"Intents: {', '.join(outcome.intents) or 'unclear'}{unsure}.")
        if not draft.solicited and not draft.several:  # with several listings, whether one was sent to is not known
            lines.append("No outbound record: no enquiry to this listing was sent, so the reply is unsolicited.")
        if draft.closed and row is not None:
            stage = show_value(row.stage or "-")
            lines.append(f"The {self.words.request} is closed (stage {stage}): no new enquiry goes out for it.")
        lines += list(draft.notes)
        lines.append(f"Nothing was sent to the {seller}. Read the reply ({safe_text(reply.row_ref, 80)}) and answer it yourself.")
        flags = [
            *([FLAG_FALLBACK] if outcome.used_fallback else []),
            *([FLAG_UNSOLICITED] if not draft.solicited else []),
            *([FLAG_REQUEST_CLOSED] if draft.closed else []),
            *([FLAG_UNSURE] if outcome.unsure else []),
        ]
        meta = self._meta(outcome, outcome.summary_by or outcome.bot, flags=flags, reply_ref=reply.row_ref)
        meta["provenance"].update(text_by=outcome.text_by, intents_by=outcome.intents_by)  # the label's two parts (words.hand_off_by)
        return QueueRow(
            idem_key=f"handoff:{reply.key}",
            kind=HANDOFF_ITEM,
            request_id=row.request_id if row is not None else None,
            recipient=approver,
            approver=approver,
            # a flagged id never shows: the hand-off row stores its stand-in, and _is_listing matches it
            target_item_id=self._shown_ref(reply.listing_id),
            unit_key=self._handoff_unit(item) if item is not None else None,
            body="\n".join(lines),
            meta=meta,
            created_run=self.run_id,
        )

    # -- deals ------------------------------------------------------------------------------------------------------

    def _contact_view(self) -> ContactView:
        enquiries = self.store.list_queue(kind=ENQUIRY)
        return ContactView(
            dnc_units=frozenset(r.key for r in self.store.list_dnc(kind="unit")),
            dnc_identities=frozenset(r.key for r in self.store.list_dnc(kind="identity")),
            contacted=frozenset(c.contact_key for c in self.store.list_contacts()),
            pending=frozenset(k for r in enquiries if r.state == "pending" and (k := contact_key_of(r))),
            enquired={r.unit_key: r.request_id or "" for r in enquiries if r.unit_key},
        )

    def _run_phase(self, plans: Sequence[_DealPlan], make: Callable[[_DealPlan], Callable[[], Any]], name: str) -> None:
        """One bot phase over some deals: the calls in the pool, then each outcome taken in deal order."""
        if not plans:
            return
        results = self._parallel([make(plan) for plan in plans])
        self._record_calls()
        for plan, (outcome, error) in zip(plans, results, strict=False):
            if isinstance(error, BackendUnavailable):
                raise error
            if error is not None:
                plan.failed = error
                continue
            setattr(plan, name, outcome)
            self._take(outcome, plan.lines.append, buffered=True, rid=plan.deal.id)

    def _stage_deals(self) -> None:
        rows = [row for row in self.store.list_requests() if row.status in (DEAL_OPEN, DEAL_AWAITING)]
        if not rows:
            self.console.line(f"no open {self.words.requests}")
            return
        policy = self.policy
        plans = [_DealPlan(n, row, _request_of(row)) for n, row in enumerate(rows, 1)]
        cars = merge_cars(self.items.values(), policy)
        base = self._contact_view()
        size = policy.rules.shortlist.size
        for plan in plans:
            try:
                evaluation = plan.evaluation = evaluate_deal(plan.deal, cars, base, self.run_date, policy)
            except (StoreError, BackendUnavailable, _Abort):
                raise
            except Exception as exc:  # noqa: BLE001 - this deal fails alone
                plan.failed = exc
                continue
            if evaluation.held:
                self.counts["deals_held"] += 1
                continue
            self.counts["deals_searched"] += 1
            self.searched.append(plan.deal.id)
            if len(evaluation.to_rank) <= size and not any(v.targets for v in evaluation.to_rank):
                keys = [v.car.key for v in evaluation.to_rank]
                digest = _hash_keys(keys)
                current = sorted(r.unit_key for r in self.store.list_shortlist(request_id=plan.deal.id, state="current"))
                if digest == plan.row.last_note_hash and sorted(keys) == current:
                    plan.unchanged, plan.shortlist_hash = True, digest

        self._run_phase([p for p in plans if p.active], lambda p: partial(rank, p.evaluation, p.deal, self.ctx), "ranking")  # type: ignore[arg-type]  # every plan that is still active was evaluated above
        self._settle(plans, cars, base)
        writers = [p for p in plans if p.active and p.ranking is not None and (p.note_needed or self._targets(p))]
        self._run_phase(writers, lambda p: partial(write, p.deal, p.evaluation, p.ranking, self.ctx), "writing")  # type: ignore[arg-type]  # the writers list keeps only plans that were evaluated and ranked
        if self.ctx.team.review:
            reviewed = [p for p in writers if p.active and p.writing is not None]
            self._run_phase(reviewed, lambda p: partial(review, self._drafts(p), self.ctx), "reviewed")

        for plan in plans:
            if plan.failed is not None:
                self._deal_failed(plan, plan.failed)
                continue
            mark = len(plan.lines)
            try:
                with self.store.savepoint(f"deal_{plan.index}"):
                    self._apply_deal(plan)
            except (StoreError, BackendUnavailable, _Abort):
                raise
            except Exception as exc:  # noqa: BLE001 - one deal rolls back; the others carry on
                plan.rolled_back(mark)
                self._deal_failed(plan, exc)
                continue
            self._flush(plan)

    def _targets(self, plan: _DealPlan) -> list[CarVerdict]:
        ranked = plan.ranking.ranked if plan.ranking is not None else ()
        return [r.verdict for r in ranked if r.verdict.targets]

    def _settle(self, plans: Sequence[_DealPlan], cars: Sequence[Any], base: ContactView) -> None:
        """Deal by deal, in order: evaluate again with the enquiries the earlier deals of this run will draft, so two
        deals never both write to one car or one seller; then fix each shortlist's hash."""
        units: dict[str, str] = {}
        people: set[str] = set()
        for plan in plans:
            if not plan.active or plan.ranking is None:
                continue
            view = base
            if units or people:
                view = ContactView(
                    dnc_units=base.dnc_units,
                    dnc_identities=base.dnc_identities,
                    contacted=base.contacted,
                    pending=base.pending | people,
                    enquired={**base.enquired, **units},
                )
            try:
                evaluation = evaluate_deal(plan.deal, cars, view, self.run_date, self.policy)
                by_key = {v.car.key: v for v in evaluation.eligible}
                ranked = tuple(replace(r, verdict=by_key[r.key]) for r in plan.ranking.ranked if r.key in by_key)
            except (StoreError, BackendUnavailable, _Abort):
                raise
            except Exception as exc:  # noqa: BLE001 - this deal fails alone; the later deals see no draft of it
                plan.failed = exc
                continue
            plan.evaluation = evaluation
            plan.ranking = replace(plan.ranking, ranked=ranked)
            plan.shortlist_hash = _hash_keys([r.key for r in ranked])
            plan.note_needed = plan.shortlist_hash != plan.row.last_note_hash
            for verdict in self._targets(plan):
                units[verdict.car.unit_key or verdict.car.key] = plan.deal.id
                target = next((i for i in verdict.usable if i.id == verdict.targets[0]), None)
                if target is not None:
                    people.add(target.contact_key)

    def _drafts(self, plan: _DealPlan) -> list[Any]:
        assert plan.writing is not None
        return [d for d in plan.writing.drafts() if d.kind != NOTE or plan.note_needed]

    def _review_verdicts(self, plan: _DealPlan) -> dict[tuple[str, str | None], str]:
        if plan.reviewed is None:
            return {}
        return {(r.draft.kind, r.draft.listing): r.verdict for r in plan.reviewed.reviews}

    def _flush(self, plan: _DealPlan) -> None:
        assert plan.evaluation is not None
        for decision in (*plan.evaluation.decisions, *plan.lines):
            self._decide(decision)
        for row in plan.queued:
            self._queued(row)
        for text in plan.warnings:
            self._warn(text)

    def _deal_failed(self, plan: _DealPlan, exc: BaseException) -> None:
        if plan.evaluation is not None:
            self._flush(plan)
        text = scrub_folders(f"{type(exc).__name__}: {exc}", self.root)[:200]
        failure = Decision(FAILED, plan.deal.id, self.words.request,
                           f"rolled back ({text}); the other {self.words.requests} carried on")  # fmt: skip
        self._decide(failure)
        self._alert_later("request_failed", failure.line)
        self._warn(f"{show_value(plan.deal.id)} failed and was rolled back")
        self.counts["deals_failed"] += 1

    def _apply_deal(self, plan: _DealPlan) -> None:
        """One deal's writes (the caller holds a savepoint): its shortlist, then its note and enquiries."""
        assert plan.evaluation is not None
        deal = plan.deal
        if plan.evaluation.held:
            self._apply_held(plan)
            return
        if plan.unchanged:
            why = (f"the same {self.words.units} as the last note and no {self.words.unit} to enquire about, "
                   "so no bot call and no new note")  # fmt: skip
            plan.lines.append(Decision(UNCHANGED, deal.id, "shortlist", why))
            return
        assert plan.ranking is not None
        ranked = plan.ranking.ranked
        keys = [r.key for r in ranked]
        eligible = {v.car.key for v in plan.evaluation.eligible}
        unit_word = self.policy.word("unit")
        current = {row.unit_key: row for row in self.store.list_shortlist(request_id=deal.id)}
        for key, row in current.items():
            if row.state != "current" or key in keys:
                continue
            self.store.update_shortlist(deal.id, key, state="withdrawn", updated_run=self.run_id)
            verdict = plan.evaluation.verdict(key)
            ref = self._car_ref(verdict) if verdict is not None else f"{unit_word} {show_value(key)}"
            if key in eligible:
                why = f"ranked below the top {len(ranked)}"
            elif verdict is not None:
                why = f"no longer fits ({verdict.outcome}: {verdict.decision.reason})"
            else:
                why = "no longer in any listing file"
            plan.dropped.append(f"{ref}: {why}")
            plan.dropped_keys.add(key)
            plan.lines.append(Decision(DROPPED, deal.id, ref, f"off the shortlist: {why}"))
            if key not in eligible:
                self._withdraw_pending(lambda r, k=key: r.request_id == deal.id and r.unit_key == k,  # type: ignore[misc]  # mypy cannot infer a lambda that binds its values as default arguments
                                       f"{ref} no longer fits {deal.id}", plan.lines.append)  # fmt: skip
        for rank_no, ranked_car in enumerate(ranked, 1):
            old = current.get(ranked_car.key)
            if old is None:
                self.store.insert_shortlist(
                    ShortlistRow(request_id=deal.id, unit_key=ranked_car.key, rank=rank_no, reason=ranked_car.reason,
                                 state="current", updated_run=self.run_id)  # fmt: skip
                )
            elif (old.rank, old.reason, old.state) != (rank_no, ranked_car.reason, "current"):
                self.store.update_shortlist(deal.id, ranked_car.key, rank=rank_no, reason=ranked_car.reason,
                                            state="current", updated_run=self.run_id)  # fmt: skip
        if plan.writing is None:
            return  # same cars as the last note and nobody to enquire: nothing new to write
        self._queue_drafts(plan)

    def _apply_held(self, plan: _DealPlan) -> None:
        """A deal with missing criteria: ask its owner once, ever (``criteria:<deal>``)."""
        assert plan.evaluation is not None
        deal, row = plan.deal, plan.row
        if not plan.evaluation.missing:
            return  # crossed limits: the HOLD line says which; a person fixes the CRM
        if row.criteria_requested:
            asked = self.store.get_queue_item_by_idem(f"criteria:{deal.id}")
            sent = f" ({asked.item_id})" if asked is not None else ""
            plan.lines.append(Decision(HOLD, deal.id, "criteria request", f"already asked{sent}; no second request", (RULE_CRITERIA,)))
            return
        approver = route(deal.owner, self.policy)
        queue_row = QueueRow(
            idem_key=f"criteria:{deal.id}",
            kind=CRITERIA_ITEM,
            request_id=deal.id,
            recipient=approver,
            approver=approver,
            body=render_criteria_request(deal, self.loaded),
            meta=self._meta(None, TEMPLATE, flags=[]),
            created_run=self.run_id,
        )
        if self._enqueue(queue_row, plan.lines.append, plan.queued.append, subject="criteria request") is not None:
            self.store.update_request(deal.id, criteria_requested=True, updated_run=self.run_id)

    def _queue_drafts(self, plan: _DealPlan) -> None:
        writing = plan.writing
        assert writing is not None and plan.ranking is not None and plan.evaluation is not None
        deal = plan.deal
        approver = route(deal.owner, self.policy)
        verdicts = self._review_verdicts(plan)
        note_verdict = verdicts.get((NOTE, None), "pass")
        shown_deal = show_value(deal.id)
        drafted = {  # the enquiries that will be queued, so the note claims no enquiry that is kept out
            e.target.item.id
            for e in writing.enquiries
            if verdicts.get((ENQUIRY, e.target.item.id), "pass") != "block"
            and not edit_validator(self.policy.rules, e.target.facts)(ENQUIRY, e.text)
        }
        if plan.note_needed and note_verdict == "block":
            plan.warnings.append(f"the review blocked the {self.words.label(NOTE)} for {shown_deal}; it was not queued")
        elif plan.note_needed and note_verdict == "flag":
            plan.warnings.append(
                f"the review flagged the {self.words.label(NOTE)} for {shown_deal}; "
                f"it was queued with {self.words.label(FLAG_REVIEW)}"
            )
        if plan.note_needed and note_verdict != "block":
            # note_needed compares with the deal's latest note (last_note_hash). The key also counts the deal's notes
            # so far (any state), so a shortlist back to an earlier set (A, B, A) gets a new note, while the same
            # day run again (no change since the latest note) queues none.
            earlier = len(self.store.list_queue(kind=NOTE, request_id=deal.id))
            flags = [*([FLAG_FALLBACK] if writing.note_by == TEMPLATE and writing.used_fallback else []),
                     *([FLAG_REVIEW] if note_verdict == "flag" else [])]  # fmt: skip
            note = QueueRow(
                idem_key=f"note:{deal.id}:{earlier}:{plan.shortlist_hash}",
                kind=NOTE,
                request_id=deal.id,
                recipient=approver,
                approver=approver,
                body=self._note_body(plan, drafted),
                meta=self._meta(writing, writing.note_by, flags=flags, shortlist_hash=plan.shortlist_hash),
                created_run=self.run_id,
            )
            if self._enqueue(note, plan.lines.append, plan.queued.append, subject="note") is not None:
                self.store.update_request(deal.id, last_note_hash=plan.shortlist_hash, updated_run=self.run_id)
        enquired_before = {contact_key_of(r) for r in self.store.list_queue(kind=ENQUIRY)}
        for enquiry in writing.enquiries:
            target = enquiry.target
            item, verdict = target.item, target.verdict
            seen = verdicts.get((ENQUIRY, item.id), "pass")
            if seen != "pass":
                queued_with = f"it was queued with {self.words.label(FLAG_REVIEW)}"
                verb, then = ("blocked", "it was not queued") if seen == "block" else ("flagged", queued_with)
                plan.warnings.append(f"the review {verb} the {self.words.label(ENQUIRY)} to {show_value(item.id)} for {shown_deal}; {then}")
            if seen == "block":
                continue
            flags = [
                *([FLAG_FALLBACK] if enquiry.by == TEMPLATE and writing.used_fallback else []),
                *([FLAG_REVIEW] if seen == "flag" else []),
                *([FLAG_UNPRICED] if self._price(item) == "price not listed" else []),
                *([FLAG_FIRST_CONTACT] if item.contact_key not in enquired_before else []),
            ]
            unit = verdict.car.unit_key or verdict.car.key
            queue_row = QueueRow(
                idem_key=f"enquiry:{unit}",
                kind=ENQUIRY,
                request_id=deal.id,
                recipient=f"{self.policy.word('counterparty')} of {item.id}",
                approver=approver,
                target_item_id=item.id,
                unit_key=unit,
                body=enquiry.text,
                meta=self._meta(writing, enquiry.by, flags=flags, contact_key=item.contact_key,
                                facts_digest=facts_digest(target.facts), inbox=str(self.options.inbox)),
                created_run=self.run_id,
                check_facts=kept_facts(target.facts, self.policy.rules, shown=self._kept_ref),
            )
            self._enqueue(queue_row, plan.lines.append, plan.queued.append,
                          subject=f"enquiry {show_value(item.id)}", facts=target.facts)  # fmt: skip

    def _contact_status(self, verdict: CarVerdict, drafted: set[str]) -> str:
        unit = verdict.car.unit_key or verdict.car.key
        ids = set(verdict.car.ids)
        rows = [r for r in self.store.list_queue() if r.unit_key == unit or self._in_listings(r.target_item_id, ids)]
        parts = [f"enquiry {r.item_id} ({r.state})" for r in rows if r.kind == ENQUIRY]
        handoffs = [str(r.item_id) for r in rows if r.kind == HANDOFF_ITEM]
        if handoffs:
            parts.append(f"handed off ({', '.join(handoffs)})")
        if verdict.targets and verdict.targets[0] in drafted:
            parts.append(f"enquiry to {show_value(verdict.targets[0])} drafted in this run (awaiting approval)")
        elif verdict.targets:
            parts.append(f"an enquiry to {show_value(verdict.targets[0])} was not queued in this run (see decisions.log)")
        elif not parts and verdict.no_enquiry:
            parts.append(verdict.no_enquiry)
        return "; ".join(parts) or "no enquiry"

    def _note_body(self, plan: _DealPlan, drafted: set[str]) -> str:
        """The internal note: the writer's (or the template's) summary, then the facts in code text. A flagged
        listing shows its catalog fields and why it was flagged, never its own text or a value a flag matched. Each thing is
        said once: an empty shortlist is the summary's to say, and a car withdrawn from the shortlist is not also
        listed as skipped."""
        assert plan.writing is not None and plan.ranking is not None and plan.evaluation is not None
        deal, evaluation = plan.deal, plan.evaluation
        ranked = plan.ranking.ranked
        shown_deal = show_value(deal.id)
        empty = f"No {self.words.units} fit {shown_deal} today; the search continues with each daily run."
        lines = [plan.writing.note_summary.strip() or (f"Shortlist for {shown_deal}." if ranked else empty), ""]
        if ranked:
            lines.append(f"Shortlist for {show_value(deal.id)} ({len(ranked)}):")
            for n, ranked_car in enumerate(ranked, 1):
                verdict = ranked_car.verdict
                usable = sorted(verdict.usable, key=lambda i: (self._price(i) == "price not listed", i.id))
                first = usable[0] if usable else verdict.car.items[0]
                lines.append(f"{n}. {self._car_ref(verdict)}: {self._line('note_line', first)}")
                listed = [f"{self._price(i)} ({self._line('note_listed', i)})" for i in usable]
                lines.append(f"   Listed: {'; '.join(listed)}")
                if ranked_car.reason:
                    lines.append(f"   Why: {ranked_car.reason}")
                lines.append(f"   Checks: {verdict.decision.reason}")
                lines.append(f"   Contact: {self._contact_status(verdict, drafted)}")
        if plan.dropped:
            lines += ["", "Withdrawn from the shortlist:", *(f"- {text}" for text in plan.dropped)]
        if evaluation.flagged:
            lines += ["", "Flagged, not contacted:"]
            flagged = [(verdict, item) for verdict in evaluation.flagged for item in verdict.car.items]
            for verdict, item in flagged[:NOTE_FLAGGED_MAX]:
                held = withhold_flagged(item, self.policy)
                lines.append(f"- {show_value(held.id)} ({self._line('note_flagged', held)}): {verdict.decision.reason}")
            if len(flagged) > NOTE_FLAGGED_MAX:
                lines.append(_more_line(len(flagged) - NOTE_FLAGGED_MAX))
        near = [v for v in evaluation.skipped if not v.result.alone and v.car.key not in plan.dropped_keys]
        if near:
            lines += ["", "Skipped (close, but failed a check):"]
            lines += [f"- {self._car_ref(v)}: {v.decision.reason}" for v in near[:NOTE_NEAR_MISSES]]
            if len(near) > NOTE_NEAR_MISSES:
                lines.append(_more_line(len(near) - NOTE_NEAR_MISSES))
        return "\n".join(lines)

    # -- the queue's upkeep -------------------------------------------------------------------------------------

    def _auto_check(self, row: QueueRow) -> list[str]:
        """auto-approve's check of an internal item it would approve, older ones included: the draft checks a run
        applies to its kind (``validators.draft_problems``), under the run's rules, refused as approve refuses it."""
        problems = draft_problems(row.kind, row.body, self.policy.rules)
        return [draft_refusal(row, problems)] if problems else []

    def _stage_queue(self) -> None:
        for item_id in flag_stale_drafts(self.store, run_date=self.run_date, policy=self.approvals):
            row = self.store.get_queue_item(item_id)
            rid = row.request_id if row is not None and row.request_id else NO_REQUEST
            days = self.approvals.stale_after_days
            self._decide(Decision(STALE, rid, item_id, f"pending for more than {days} day(s): flagged {self.words.label(STALE_DRAFT)}"))
        for outcome in auto_approve_internal(self.store, policy=self.approvals, at=self.stamp, draft_check=self._auto_check):
            if outcome.ok and outcome.item_id:
                self.auto_approved.append(outcome.item_id)
                why = "internal item auto-approved (approvals.auto_approve_internal)"
                self._decide(Decision(APPROVED, NO_REQUEST, outcome.item_id, why))
            elif outcome.item_id:
                row = self.store.get_queue_item(outcome.item_id)
                reason = outcome.reason or ""
                if row is not None:  # the fix command ready to paste: --root as typed (the item keeps placeholders)
                    reason = reason.replace(edit_hint(row), next_command(self.options.root_arg, edit_hint(row)))
                self._warn(f"{outcome.item_id} was not auto-approved (approvals.auto_approve_internal), so it stays "
                           f"pending: {reason}")  # fmt: skip
        pending = len(self.store.list_queue(state="pending"))
        self.console.line(f"{pending} item(s) pending approval in all")


# ---------------------------------------------------------------------------------------------------------
# run(): the stops before the transaction, the transaction, and what comes after it
# ---------------------------------------------------------------------------------------------------------


@dataclass
class _Frame:
    """What every exit path needs to report a run."""

    options: RunOptions
    console: Console
    clock: Callable[[], datetime]
    root: Path
    runs_dir: Path
    alerts_dir: Path
    run_id: str
    label: str
    backend: str
    started: datetime
    rules_hash: str = ""
    tz: tzinfo | None = None  # the pack's timezone, as the store's runs row uses; UTC before the config loads
    activity: ActivityStream | None = None  # open from just after the run id is known until the run returns

    def stamp(self, moment: datetime) -> str:
        return _aware(moment).astimezone(self.tz or UTC).isoformat(timespec="seconds")

    def shown(self, path: Path) -> str:
        return safe_path(display_path(path, self.root), 160)

    def command(self, *words: str) -> str:
        """Another drivecars command for a Next line, with --root only when one was typed, exactly as typed."""
        return next_command(self.options.root_arg, *words)

    def again(self, *, dry_run: bool | None = None) -> str:
        """The command again, as typed: --root (only when one was typed, exactly as typed: never a resolved folder),
        the date, the inbox (quoted), --backend, --label and the flags given. ``dry_run`` overrides --dry-run (False:
        the same run for real)."""
        options = self.options
        parts = ["run", f"--date {options.run_date.isoformat()}", f"--inbox {quoted_arg(str(options.inbox))}"]
        if options.backend:
            parts.append(f"--backend {safe_text(options.backend, 40)}")
        if options.label:
            parts.append(f"--label {quoted_arg(options.label) if _LABEL_CHARS.search(options.label) else options.label}")
        if not options.use_cache:
            parts.append("--no-cache")
        if options.force_budget:
            parts.append("--force-budget")
        if options.via_mcp:
            parts.append("--via-mcp")
        if options.dry_run if dry_run is None else dry_run:
            parts.append("--dry-run")
        return next_command(options.root_arg, *parts)


def _report(frame: _Frame, exit_code: int, status: str, **values: Any) -> RunReport:
    if frame.options.via_mcp and values.get("mcp_calls") is None:  # a --via-mcp run that stopped before its first call
        values["mcp_calls"] = dict.fromkeys(mcp_server.TOOL_NAMES, 0)
    return RunReport(
        run_id=frame.run_id,
        label=frame.label,
        run_date=frame.options.run_date.isoformat(),
        backend=frame.backend,
        status=status,
        exit_code=exit_code,
        started_at=frame.stamp(frame.started),
        finished_at=frame.stamp(frame.clock()),
        rules_hash=frame.rules_hash,
        dry_run=frame.options.dry_run,
        counts=values.pop("counts", None) or dict.fromkeys(COUNT_KEYS, 0),
        root=Path(frame.options.root),
        **values,
    )


def _stopped(frame: _Frame, exit_code: int, status: str, problems: Sequence[str], alerts: Sequence[AlertFiles],
             *, calls: Sequence[LLMResult] = (), next_step: str | None = None,
             mcp_calls: dict[str, int] | None = None) -> RunResult:  # fmt: skip
    """A run that stopped before (or without) committing: the run log line (0 counts; a dry run's too, so its id is
    never handed on and its spend counts toward the day), the activity stream's alert events and run_finished, the
    summary. ``mcp_calls``: the MCP calls the run made before it stopped (they were rolled back, but they were made)."""
    report = _report(frame, exit_code, status, problems=list(problems), calls=list(calls),
                     alerts=[frame.shown(a.md_path) for a in alerts], mcp_calls=mcp_calls)  # fmt: skip
    append_run_log(frame.runs_dir / RUN_LOG, run_log_record(report))
    if frame.activity is not None:
        for alert in alerts:
            frame.activity.emit("alert", {"kind": _alert_kind(alert), "file": frame.shown(alert.md_path)})
        frame.activity.run_finished({"exit_code": exit_code, "status": status, "committed": False})
    step = next_step or f"Next: fix the problem above (the alert says how), then run again: {frame.again()}"
    frame.console.summary(summary_lines(report, next_step=step))
    return RunResult(exit_code, frame.run_id, status, report.counts)


def _alert_kind(alert: AlertFiles) -> str:
    try:
        kind = json.loads(alert.json_path.read_text(encoding="utf-8")).get("kind")
    except (OSError, ValueError, AttributeError):
        kind = None
    return safe_text(kind, 40) if isinstance(kind, str) and kind else "alert"


@contextmanager
def _activity_for(frame: _Frame, path: Path) -> Iterator[ActivityStream]:
    """The run's activity stream, from just after its id is known: run_started now, closed when the run returns."""
    options = frame.options
    stream = ActivityStream(path, frame.run_id, clock=frame.clock)
    frame.activity = stream
    try:
        stream.run_started({"run_date": options.run_date.isoformat(), "label": frame.label, "backend": frame.backend,
                            "dry_run": options.dry_run, "rules_hash": frame.rules_hash})  # fmt: skip
        yield stream
    finally:
        stream.close()


class _ConsoleLog(logging.Handler):
    """At debug level, the package's own log records print as debug lines (they hold code text: error codes and
    exception names; each is made safe all the same)."""

    def __init__(self, console: Console) -> None:
        super().__init__(logging.DEBUG)
        self.console = console

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.console.debug(f"{record.name}: {safe_text(record.getMessage(), 300)}")
        except Exception:  # noqa: BLE001 - logging must never break the run
            self.handleError(record)


@contextmanager
def _debug_log(console: Console) -> Iterator[Callable[[], None]]:
    """Yields ``enable``: once the console level is known, at debug (-vv) it routes the "drivecars" logger to the
    console for this run. The handler and the logger's level are put back afterwards."""
    log = logging.getLogger("drivecars")
    handler = _ConsoleLog(console)
    saved = log.level
    attached = False

    def enable() -> None:
        nonlocal attached
        if console.level >= DEBUG and not attached:
            log.addHandler(handler)
            log.setLevel(logging.DEBUG)
            attached = True

    try:
        yield enable
    finally:
        if attached:
            log.removeHandler(handler)
            log.setLevel(saved)


def run(options: RunOptions) -> RunResult:
    """One run. Never raises for a problem it can report; returns the exit code (see the module docstring)."""
    console = Console(options.verbosity if options.verbosity is not None else NORMAL)
    if options.via_mcp and mcp_server.fastmcp_missing():  # first of all: no lock, no run id, no file, no state
        print(mcp_server.missing_line("--via-mcp"), flush=True)
        return RunResult(EXIT_BACKEND, "", STATUS[EXIT_BACKEND])
    with _debug_log(console) as enable_debug:
        return _run(options, console, enable_debug)


def _run(options: RunOptions, console: Console, enable_debug: Callable[[], None]) -> RunResult:
    """A real run holds the single-run lock (runlock.py) from before it picks its run id until it returns, the files
    it writes after the commit included. A dry run never takes it. When another command holds it, the run stops at
    once with exit 75: it writes no run log line, no alert and no activity event, and changes nothing."""
    try:
        with ExitStack() as held:
            return _run_locked(options, console, enable_debug, held)
    except RunInProgress as busy:
        console.summary([str(busy)])
        return RunResult(EXIT_BUSY, "", "run_in_progress")


def _hold_run_lock(
    options: RunOptions, clock: Callable[[], datetime], held: ExitStack, tz: tzinfo | None = None
) -> RunLock | None:
    """Take the single-run lock (None for a dry run, which never does) and let ``held`` let it go when the run
    returns. Raises ``RunInProgress`` when another command holds it."""
    if options.dry_run:
        return None
    lock = acquire(options.root, "run", now=lambda: _aware(clock()).astimezone(tz))
    held.enter_context(lock)
    return lock


def _run_locked(options: RunOptions, console: Console, enable_debug: Callable[[], None], held: ExitStack) -> RunResult:
    clock = options.now or _utc_now
    root = Path(options.root)
    started = clock()
    label = _label(options)
    if (root / "state" / PAUSE_FILE).exists():
        console.summary(["paused: a state/PAUSE file is present, so nothing ran. Delete it to resume."])
        return RunResult(EXIT_OK, "", "paused")
    try:
        loaded = load_config(root)
    except ConfigError as exc:
        runs_dir, alerts_dir = root / "runs", root / "alerts"  # the config's own paths cannot be trusted
        lock = _hold_run_lock(options, clock, held)  # before the run id is picked
        frame = _Frame(options, console, clock, root, runs_dir, alerts_dir,
                       _new_run_id(runs_dir, options.run_date, label, dry_run=options.dry_run), label,
                       options.backend or "-", started)  # fmt: skip
        if lock is not None:
            lock.note_run(frame.run_id)
        with _activity_for(frame, root / "state" / "activity.jsonl"):
            failed = config_failure(exc)
            alerts = [] if options.dry_run else write_preflight_alerts(
                failed, alerts_dir, run=frame.run_id, run_date=options.run_date, now=clock()
            )
            return _stopped(frame, EXIT_CONFIG, STATUS[EXIT_CONFIG], [str(p) for p in failed.problems], alerts)
    app = loaded.app
    if options.verbosity is None:
        console.level = LEVELS[app.console.level]
    enable_debug()
    if app.paused or ((root / app.paths.state).parent / PAUSE_FILE).exists():
        why = "paused: true in config/drivecars.yaml" if app.paused else "a PAUSE file is in the state folder"
        console.summary([f"paused: {why}, so nothing ran."])
        return RunResult(EXIT_OK, "", "paused")

    backend = options.backend or app.backend
    runs_dir, alerts_dir = root / app.paths.runs, root / app.paths.alerts
    db_path = root / app.paths.state
    lock = _hold_run_lock(options, clock, held, loaded.pack.tzinfo)  # before the run id is picked
    in_store = _store_run_ids(db_path)  # read-only: a run id the store has but the run log and runs/ lost
    frame = _Frame(options, console, clock, root, runs_dir, alerts_dir,
                   _new_run_id(runs_dir, options.run_date, label, dry_run=options.dry_run, in_store=in_store.__contains__),
                   label, backend, started, loaded.rules_hash, loaded.pack.tzinfo)  # fmt: skip
    if lock is not None:
        lock.note_run(frame.run_id)
    with _activity_for(frame, root / app.paths.activity) as activity:
        return _checked_run(frame, loaded, activity, db_path)


def _checked_run(frame: _Frame, loaded: Loaded, activity: ActivityStream, db_path: Path) -> RunResult:
    """Preflight, the cost estimate and the backend, then the transaction."""
    options, console, clock, root = frame.options, frame.console, frame.clock, frame.root
    app, backend, alerts_dir, runs_dir = loaded.app, frame.backend, frame.alerts_dir, frame.runs_dir

    # Preflight: a relative inbox is read from the root, whatever the current folder.
    inbox = Path(options.inbox)
    checked = preflight(
        inbox if inbox.is_absolute() else root / inbox,
        loaded,
        backend,
        environ=options.environ,
        which=options.which,
        min_parse_rate=app.inputs.min_parse_rate,
        optional=tuple(app.inputs.optional),
    )
    for warning in checked.warnings:
        console.line(warning)
    if not checked.ok:
        alerts = [] if options.dry_run else write_preflight_alerts(
            checked, alerts_dir, run=frame.run_id, run_date=options.run_date, now=clock()
        )
        return _stopped(frame, checked.exit_code, STATUS.get(checked.exit_code, "stopped"), [str(p) for p in checked.problems], alerts)
    warnings = ["rows were quarantined in preflight (see the WARN lines)"] if checked.exit_code == EXIT_WARNINGS else []

    # The cost estimate and today's earlier spend, read-only: nothing is written to the store before the run starts.
    tz = loaded.pack.tzinfo
    spent, open_deals, handled = _read_state(db_path, tz, clock())
    spent += rolled_back_spend(runs_dir / RUN_LOG, tz, clock())
    ledger = read_day(runs_dir / LEDGER, tz, clock())  # what evals and `bots test` spent today (see drivecars.spend)
    shown_ledger = frame.shown(runs_dir / LEDGER)
    if ledger.unreadable:  # the whole ledger: today's spend is not known, so the day cap cannot hold for a paid call
        unknown = unreadable_warning(shown_ledger, ledger.unreadable)
        paid = [name for name in wired_backends(loaded, backend) if name not in FREE_BACKENDS]
        if paid:  # refused before any bot call and any state change: the input fail-safe
            refused = f"run refused: {unknown}"
            alerts = [] if options.dry_run else [write_alert(
                "unreadable_source", alerts_dir, run=frame.run_id, run_date=options.run_date, message=refused,
                files=[shown_ledger], exit_code=EXIT_INPUT, now=clock(),
                next_step=f"Make {shown_ledger} readable again (close what holds it, check its permissions), check it "
                          f"with '{frame.command('status')}', then run again.",
            )]  # fmt: skip
            return _stopped(frame, EXIT_INPUT, STATUS[EXIT_INPUT], [refused], alerts)
        warnings.append(unknown)  # a free run spends nothing: it goes on, and says so
    spent += ledger.spent
    if ledger.damaged:  # lines of today that cannot be read: the day's spend may be higher than it looks
        warnings.append(damaged_warning(ledger.damaged, spent, shown_ledger))
    estimate, expected = estimate_run_cost(loaded, backend, checked, open_deals, handled)
    cap = app.limits.max_cost_usd_per_run
    console.debug(f"cost estimate ${estimate:.4f} for about {expected} bot call(s); spent today ${spent:.4f}")
    if estimate > cap:
        over = f"the estimated cost ${estimate:.2f} (about {expected} bot calls) is over limits.max_cost_usd_per_run ${cap:.2f}"
        if not options.force_budget:
            alerts = []
            if not options.dry_run:
                alerts = [write_alert(
                    "budget_exceeded", alerts_dir, run=frame.run_id, run_date=options.run_date,
                    message=f"run refused: {over}", severity="error", exit_code=EXIT_CONFIG, now=clock(),
                    next_step="Raise limits.max_cost_usd_per_run in config/drivecars.yaml, or run again with "
                              "--force-budget (the cap still stops bot calls during the run).",
                )]  # fmt: skip
            return _stopped(frame, EXIT_CONFIG, "over_budget", [f"run refused: {over}"], alerts)
        warnings.append(f"{over}; --force-budget was given, so the run went on (the cap still stops bot calls)")

    try:
        gateway = make_gateway(loaded, root, backend=backend, use_cache=options.use_cache, day_spent=spent,
                               backends=options.backends)  # fmt: skip
    except BackendUnavailable as exc:
        message = f"backend unavailable: {scrub_folders(str(exc), root)}"
        alerts = [] if options.dry_run else [write_alert("backend_unavailable", alerts_dir, run=frame.run_id,
                                                         run_date=options.run_date, message=message,
                                                         exit_code=EXIT_BACKEND, now=clock())]  # fmt: skip
        return _stopped(frame, EXIT_BACKEND, STATUS[EXIT_BACKEND], [safe_text(message)], alerts)

    with ExitStack() as cleanup:  # closed in reverse: the store, then any throwaway folder
        store_path = db_path
        if options.dry_run and not db_path.exists():
            # A dry run in a workspace with no store yet works on a throwaway one outside the workspace, deleted at
            # the end, so it leaves no database behind (the Store needs WAL, which an in-memory database lacks).
            scratch = tempfile.TemporaryDirectory(prefix="drivecars-dry-", ignore_cleanup_errors=True)
            store_path = Path(cleanup.enter_context(scratch)) / db_path.name
        try:
            store = Store(store_path)
        except (OSError, sqlite3.Error, StoreError) as exc:
            return _crashed(frame, exc, [])
        cleanup.callback(store.close)
        runner = _Run(options=options, loaded=loaded, pre=checked, store=store, gateway=gateway, activity=activity,
                      console=console, run_id=frame.run_id, label=frame.label, backend=backend, clock=clock,
                      started=frame.started, warnings=warnings)  # fmt: skip
        if options.via_mcp:  # the in-process client of this run's own tools; closed first (the stack unwinds in reverse)
            try:
                runner.mcp = mcp_server.McpBridge(runner.tools)
            except Exception as exc:  # noqa: BLE001 - nothing was written yet: a crash alert, exit 1
                return _crashed(frame, exc, [])
            cleanup.callback(runner.mcp.close)
        for warning in warnings:
            console.warn(warning)
        return _transaction(frame, runner, store, activity)


def _transaction(frame: _Frame, runner: _Run, store: Store, activity: ActivityStream) -> RunResult:
    options = frame.options
    try:
        with store.transaction():
            runner.execute()
            if options.dry_run:
                raise _DryRun
    except _DryRun:
        return _after_dry_run(frame, runner, activity)
    except BackendUnavailable as exc:
        return _crashed(frame, exc, runner.calls + runner.recorder.drain(), kind="backend_unavailable",
                        mcp_calls=runner.mcp_counts())  # fmt: skip
    except _Abort as exc:
        return _crashed(frame, exc, runner.calls + runner.recorder.drain(), aborted=True, mcp_calls=runner.mcp_counts())
    except Exception as exc:  # noqa: BLE001 - anything else: rolled back, crash alert, exit 1
        return _crashed(frame, exc, runner.calls + runner.recorder.drain(), mcp_calls=runner.mcp_counts())
    return _after_commit(frame, runner, store, activity)


def _crashed(frame: _Frame, exc: BaseException, calls: Sequence[LLMResult], *, kind: str = "crash",
             aborted: bool = False, mcp_calls: dict[str, int] | None = None) -> RunResult:  # fmt: skip
    """Rolled back: an alert (crash, or backend_unavailable), the run log line with 0 counts, exit 1 (or 4). The
    message keeps the exception's type and shows no local folder; it is made safe once (``safe_text``, as the alert
    does), since the console's last guard escapes only hidden characters."""
    code = EXIT_BACKEND if kind == "backend_unavailable" else EXIT_CRASH
    message = scrub_folders(str(exc), frame.root) if aborted else _exc_message(exc, frame.root)
    message = f"backend unavailable: {scrub_folders(str(exc), frame.root)}" if kind == "backend_unavailable" else message
    alerts: list[AlertFiles] = []
    if not frame.options.dry_run:
        details = [] if aborted else _crash_details(exc)
        alerts.append(write_alert(kind, frame.alerts_dir, run=frame.run_id, run_date=frame.options.run_date,
                                  message=message, details=details, state_changed=False, drafts_created=0,
                                  exit_code=code, now=frame.clock()))  # fmt: skip
    label = "crash" if kind == "crash" else kind
    step = f"Next: read the alert, fix the cause, then run again: {frame.again()}"
    return _stopped(frame, code, STATUS[code], [f"{label}: {safe_text(message)}; everything was rolled back"], alerts,
                    calls=calls, next_step=step, mcp_calls=mcp_calls)  # fmt: skip


def _write_deferred_alerts(frame: _Frame, runner: _Run) -> list[AlertFiles]:
    older = " or ".join(sorted(runner.older_sides or {LAST_JUDGED}))  # "applied to" (a close), "judged for" (the rest)
    messages = {
        "llm_fallback": "bot answers could not be used, so template text was used",
        "budget_exceeded": "the call or cost cap stopped bot calls during the run",
        "backend_circuit_open": "the backend stopped answering (repeated failures, or a usage limit), so no more bot "
        "calls were made this run and the remaining tasks used their templates",
        "event_conflict": "an event id came again with different content; the first one was kept",
        "event_out_of_order": f"an event was older than the last event {older} its {runner.words.request}, so it was not applied",
        "event_after_run_date": f"an event was dated after this run's date, so it was held and its {runner.words.request} "
        "was not changed",
        "request_failed": f"a {runner.words.request} failed and was rolled back; the other {runner.words.requests} carried on",
    }
    written = []
    for kind, details in runner.deferred.items():
        # Only two kinds quote what a backend said, so only they get the wider cuts: the circuit-open message (each
        # backend's last error) and the llm_fallback details (decision lines that end with the last call's text). An
        # older or held event's line ends with what happens next, so those two kinds keep the whole line too.
        message_limit = LONG_MESSAGE_LIMIT if kind == ALERT_CIRCUIT_OPEN else TEXT_LIMIT
        detail_limit = (LONG_DETAIL_LIMIT if kind == "llm_fallback"
                        else EVENT_DETAIL_LIMIT if kind in ("event_out_of_order", "event_after_run_date") else TEXT_LIMIT)  # fmt: skip
        message = safe_text(f"{len(details)} time(s): {messages.get(kind, kind)}", message_limit)
        if kind == ALERT_CIRCUIT_OPEN:  # what each backend that opened a circuit last said (cleaned when it was kept)
            message += "".join(last_error_note(backend, cause) for backend, cause in runner.gateway.breaker.causes().items())
        # Made safe here, once (``escaped``): the backend's text is already, and must not have its backslashes doubled.
        files = write_alert(kind, frame.alerts_dir, run=frame.run_id, run_date=frame.options.run_date, message=message,
                            details=[safe_text(detail, detail_limit) for detail in details], escaped=True,
                            message_limit=message_limit, detail_limit=detail_limit, state_changed=True,
                            drafts_created=len(runner.new_items), exit_code=runner.exit_code,
                            words={"request": runner.words.request, "requests": runner.words.requests},
                            now=frame.clock())  # fmt: skip
        runner.activity.emit("alert", {"kind": kind, "file": frame.shown(files.md_path)})
        written.append(files)
    return written


def _shortlists(store: Store, deals: Sequence[str]) -> dict[str, list[ShortlistRow]]:
    return {deal: store.list_shortlist(request_id=deal) for deal in deals}


def _after_commit(frame: _Frame, runner: _Run, store: Store, activity: ActivityStream) -> RunResult:
    """Committed: the outbox file, the alerts, the per-run files, the run log line and the summary. A file that
    cannot be written here leaves the saved state as it is: a files_failed alert, exit 10 (exit 1 means rolled
    back), and a Next line to rewrite the outbox."""
    exit_code = runner.exit_code
    folder = frame.runs_dir / frame.run_id
    try:
        if runner.auto_approved:
            export_outbox(store, frame.root / runner.app.paths.outbox)
        alerts = _write_deferred_alerts(frame, runner)
        report = _report(
            frame, exit_code, STATUS[exit_code], committed=True, counts=runner.final_counts(), calls=list(runner.calls),
            decisions=list(runner.lines), new_items=list(runner.new_items), pending=store.list_queue(state="pending"),
            shortlists=_shortlists(store, runner.searched), alerts=[frame.shown(a.md_path) for a in alerts],
            warnings=runner.report_warnings, mcp_calls=runner.mcp_counts(), words=runner.words,
        )  # fmt: skip
        write_run_files(folder, report)
        append_run_log(frame.runs_dir / RUN_LOG, run_log_record(report))
    except Exception as exc:  # noqa: BLE001 - the state is committed; say so, and that the files are incomplete
        message = f"the run committed, but its files could not all be written: {_exc_message(exc, frame.root)}"
        counts = runner.final_counts()
        problems = [message]
        step = (f"Next: {frame.command('outbox')} (rewrites the outbox file from the saved state; close whatever "
                "holds the file first), then check the run with: " + frame.command("status"))  # fmt: skip
        try:
            files = write_alert("files_failed", frame.alerts_dir, run=frame.run_id, run_date=frame.options.run_date,
                                message=message, details=_crash_details(exc), state_changed=True,
                                drafts_created=len(runner.new_items), exit_code=EXIT_WARNINGS, now=frame.clock(),
                                next_step=files_failed_step(frame.options.root_arg))  # fmt: skip
            activity.emit("alert", {"kind": "files_failed", "file": frame.shown(files.md_path)})
        except Exception as again:  # noqa: BLE001 - the run log line and the summary still go out
            problems.append(f"the alert could not be written either: {scrub_folders(type(again).__name__, frame.root)}")
        record = _report(frame, EXIT_WARNINGS, "files_failed", committed=True, counts=counts, calls=list(runner.calls),
                         problems=problems, warnings=runner.report_warnings,
                         mcp_calls=runner.mcp_counts())  # fmt: skip
        try:
            append_run_log(frame.runs_dir / RUN_LOG, run_log_record(record))
        except OSError:
            pass  # the same disk failure: the summary below still says what happened
        activity.run_finished({"exit_code": EXIT_WARNINGS, "status": "files_failed", "committed": True})
        frame.console.summary([f"error: {safe_text(message, 500)}", "the run's changes are saved", step])
        return RunResult(EXIT_WARNINGS, frame.run_id, "files_failed", counts, folder)
    step = f"Next: {frame.command('status')}"
    if runner.new_items:
        step = f"Next: {frame.command('queue')} (then approve or reject the new items)"
    lines = summary_lines(report, next_step=step, folder=frame.shown(folder))
    if retries := retries_line(report.calls):  # the last decision line: the console shows what decisions.log holds
        frame.console.line(retries)
    frame.console.summary(lines)
    activity.run_finished({"exit_code": exit_code, "status": STATUS[exit_code], "committed": True,
                           "queued": len(runner.new_items)})  # fmt: skip
    return RunResult(exit_code, frame.run_id, STATUS[exit_code], report.counts, folder)


def _after_dry_run(frame: _Frame, runner: _Run, activity: ActivityStream) -> RunResult:
    """Rolled back on purpose: only runs/<run>/dry_run.md, its run_log line and the activity stream are written."""
    exit_code = runner.exit_code
    folder = frame.runs_dir / frame.run_id
    report = _report(frame, exit_code, STATUS[exit_code], counts=runner.final_counts(), calls=list(runner.calls),
                     decisions=list(runner.lines), new_items=list(runner.new_items),
                     warnings=runner.report_warnings, mcp_calls=runner.mcp_counts(),
                     words=runner.words)  # fmt: skip
    path = write_dry_run(folder, report)
    append_run_log(frame.runs_dir / RUN_LOG, run_log_record(report))  # committed false: its spend counts toward the day
    lines = summary_lines(report, next_step=f"Next: run it for real: {frame.again(dry_run=False)}", folder=frame.shown(path))
    if retries := retries_line(report.calls):  # the last decision line, as in dry_run.md
        frame.console.line(retries)
    frame.console.summary(lines)
    activity.run_finished({"exit_code": exit_code, "status": "dry_run", "committed": False,
                           "would_queue": len(runner.new_items)})  # fmt: skip
    return RunResult(exit_code, frame.run_id, "dry_run", report.counts, folder)
