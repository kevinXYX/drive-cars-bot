"""The console and the files a run leaves behind.

Console levels: ``quiet`` (0) prints the summary only; ``normal`` (1) adds the stage banners, every decision line and
the WARN lines; ``verbose`` (2) adds one line per bot call (model, effort, tokens, cost, latency); ``debug`` (3) adds
debug lines. The summary always ends with the next command to run. Console text is ASCII apart from values that came
from the data, and every such value is shown through ``show_value`` (one line, quoted when it holds anything odd).

Per run, written after commit into ``runs/<run_id>/`` (each file whole, through a temp file and ``os.replace``):
``report.md``, ``decisions.log``, ``queue.md`` (every pending item in full), ``handoffs.md``,
``notify/<approver>.md`` and ``llm_calls.jsonl`` (one row per bot call, with its ``attempt``: 0 the first try, 1 the retry
with the problems listed, 2 the escalation model). A run with retries after a refused answer counts them on the summary's
bot-calls line, in report.md and as the last line of decisions.log, and says nothing of retries when there were none.
Globally, ``runs/run_log.jsonl`` gets one line per run (B2), failed runs too, with 0 counts. A dry run writes only
``runs/<run_id>/dry_run.md``.

Queue bodies are shown inside a fence longer than any run of ``~`` in them, so a body cannot close it or add a
heading. Every other file or person value in a Markdown file goes through ``md`` (one line through ``neutral``, then
every character Markdown could turn into a link, an image, raw HTML, emphasis or a heading escaped once); code-owned
names such as the queue flags print plain. Warnings and problems pass ``neutral`` as a last guard on their way to the
console. It escapes hidden characters only and never a backslash, so text made safe earlier is not escaped twice and
the rendered report.md shows exactly what the console shows. No file names a seller's contact identity
(``meta.contact_key`` can hold a phone number in another pack), and no flagged listing's text is ever printed: the
queue bodies and the decision lines already leave it out.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import tempfile
import threading
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from drivecars.llm.base import LLMResult
from drivecars.rules import decision_line, show_value
from drivecars.store import QueueRow, ShortlistRow
from drivecars.words import Words, capitalized, hand_off_by

LEVELS: dict[str, int] = {"quiet": 0, "normal": 1, "verbose": 2, "debug": 3}
QUIET, NORMAL, VERBOSE, DEBUG = 0, 1, 2, 3
SUMMARY_BANNER = "== summary =="
_FILE_CHARS = re.compile(r"[^\w-]+")  # letters and digits of any script, _ and -: never a dot, a slash or a colon
_WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL", *(f"{d}{n}" for d in ("COM", "LPT") for n in ("1", "2", "3", "4", "5", "6", "7", "8",
                                                                             "9", "\u00b9", "\u00b2", "\u00b3"))}
)
_MD_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+!|~:])")
_MD_WWW = re.compile(r"(?i)(www)\.")
_LINE_ESCAPES = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}
_CODE_NAME = re.compile(r"[a-z][a-z0-9_]*", re.ASCII)
WARNING_CHARS = 500  # a warning or problem line, as a last guard
DECISION_CHARS = 2000  # a decision line in a Markdown file (decisions.log keeps each line whole)
TOKEN_KINDS = ("input", "output", "cache_write", "cache_read")
REFUSED_CODES = frozenset({"invalid_json", "schema_violation"})  # a failed call that still gave an answer the code refused


# ---------------------------------------------------------------------------------------------------------
# Console
# ---------------------------------------------------------------------------------------------------------


def _hidden(char: str) -> bool:
    """Not shown as itself: a C0 or C1 control, DEL, a format character (Cf: bidi overrides, zero-width characters)
    or the line and paragraph separators."""
    code = ord(char)
    return code < 0x20 or 0x7F <= code <= 0x9F or char in "  " or unicodedata.category(char) == "Cf"


def _escaped(char: str) -> str:
    code = ord(char)
    if char in _LINE_ESCAPES:
        return _LINE_ESCAPES[char]
    if code <= 0xFF:
        return f"\\x{code:02x}"
    return f"\\u{code:04x}" if code <= 0xFFFF else f"\\U{code:08x}"


def neutral(value: object) -> str:
    """The last guard for text a person reads (the console's WARN, warning and problem lines, and inside ``md``):
    each hidden character becomes an escape (\\n, \\r, \\t, \\xNN, \\uNNNN), and nothing else changes. A backslash is
    never touched, so text made safe earlier is not escaped twice: ``neutral(neutral(x)) == neutral(x)``."""
    text = "" if value is None else str(value)
    return "".join(_escaped(char) if _hidden(char) else char for char in text)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _guarded(text: object) -> str:
    """A warning or problem line: ``neutral``, cut to ``WARNING_CHARS``."""
    return _clip(neutral(text), WARNING_CHARS)


def md(value: object, limit: int = 160) -> str:
    """A file or person value for a Markdown file: one line (``neutral``, cut to ``limit``), then, once, every
    character Markdown could turn into a link, an image, emphasis, a table cell or a heading is backslash-escaped
    (the backslash too), and &, < and > become entities (no raw HTML, whatever the renderer). An escaped colon, and
    www followed by an escaped dot, are no longer autolinked. Rendered, it reads exactly as ``neutral`` shows it."""
    text = _MD_SPECIAL.sub(r"\\\1", _clip(neutral(value), limit))
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return _MD_WWW.sub(r"\1\\.", text)


def _code(value: object) -> str:
    """A code-owned name (a queue flag such as first_contact, a kind, a state) prints plain; anything else is a value."""
    return value if isinstance(value, str) and _CODE_NAME.fullmatch(value) else md(value, 40)


def format_bot_call(payload: Mapping[str, Any]) -> str:
    """One -v line for a finished bot call (the gateway's bot_call_finished payload)."""
    model = payload.get("gen_ai.response.model") or payload.get("gen_ai.request.model") or "?"
    effort = payload.get("effort") or "none"
    tokens_in = int(payload.get("gen_ai.usage.input_tokens") or 0)
    tokens_out = int(payload.get("gen_ai.usage.output_tokens") or 0)
    cost = float(payload.get("cost_usd") or 0.0)
    latency = int(payload.get("latency_ms") or 0)
    tail = ", cached" if payload.get("cached") else ""
    if not payload.get("ok"):
        tail += f", failed ({show_value(payload.get('error_code') or 'error', 40)})"
    return (
        f"  bot {show_value(payload.get('bot'), 40)} {show_value(payload.get('responsibility'), 20)}: "
        f"{show_value(model, 60)}, effort {show_value(effort, 20)}, tokens {tokens_in} in / {tokens_out} out, "
        f"${cost:.4f}, {latency} ms{tail}"
    )


class Console:
    """What a run prints. Safe to call from the bot workers' threads (``bot_call``)."""

    def __init__(self, level: int = NORMAL) -> None:
        self.level = level
        self._lock = threading.Lock()

    def _print(self, text: str) -> None:
        with self._lock:
            print(text, file=sys.stdout, flush=True)

    def banner(self, name: str) -> None:
        if self.level >= NORMAL:
            self._print(f"== {name} ==")

    def line(self, text: str) -> None:
        if self.level >= NORMAL:
            self._print(text)

    def warn(self, text: str) -> None:
        if self.level >= NORMAL:
            self._print(f"WARN: {_guarded(text)}")

    def bot_call(self, payload: Mapping[str, Any]) -> None:
        if self.level >= VERBOSE:
            self._print(format_bot_call(payload))

    def debug(self, text: str) -> None:
        if self.level >= DEBUG:
            self._print(f"debug: {text}")

    def summary(self, lines: Iterable[str]) -> None:
        """The summary block: always printed, whatever the level."""
        self._print("\n".join([SUMMARY_BANNER, *lines]))


# ---------------------------------------------------------------------------------------------------------
# What the files are made from
# ---------------------------------------------------------------------------------------------------------


@dataclass
class RunReport:
    """Everything the per-run files and the run log line need, gathered by the pipeline after commit."""

    run_id: str
    label: str
    run_date: str
    backend: str
    status: str
    exit_code: int
    started_at: str
    finished_at: str
    rules_hash: str = ""
    dry_run: bool = False
    committed: bool = False
    counts: dict[str, int] = field(default_factory=dict)
    calls: list[LLMResult] = field(default_factory=list)
    decisions: list[str] = field(default_factory=list)
    new_items: list[QueueRow] = field(default_factory=list)
    pending: list[QueueRow] = field(default_factory=list)
    shortlists: dict[str, list[ShortlistRow]] = field(default_factory=dict)
    alerts: list[str] = field(default_factory=list)  # display paths, already made safe
    warnings: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    mcp_calls: dict[str, int] | None = None  # MCP calls made, by tool; None when the run was not --via-mcp
    words: Words = field(default_factory=Words)  # the pack's words for the request, unit and counterparty
    root: Path | None = None  # the workspace: the folder a call's error text must not name (calls.jsonl)


def bot_usage(calls: Sequence[LLMResult]) -> tuple[dict[str, int], dict[str, dict[str, int]], dict[str, float]]:
    """Calls, tokens and cost per bot, in the order each bot first called."""
    count: dict[str, int] = {}
    tokens: dict[str, dict[str, int]] = {}
    cost: dict[str, float] = {}
    for call in calls:
        name = call.bot or "?"
        count[name] = count.get(name, 0) + 1
        used = tokens.setdefault(name, dict.fromkeys(TOKEN_KINDS, 0))
        used["input"] += call.usage.input_tokens
        used["output"] += call.usage.output_tokens
        used["cache_write"] += call.usage.cache_write_tokens
        used["cache_read"] += call.usage.cache_read_tokens
        cost[name] = round(cost.get(name, 0.0) + float(call.cost_usd or 0.0), 6)
    return count, tokens, cost


def refused_retries(calls: Sequence[LLMResult]) -> int:
    """How many calls retried an answer that was refused: a call whose attempt is one more than the earlier try of the
    same bot (attempt 1 the retry, 2 the escalation model), when that try gave an answer the code refused: a parsed answer
    (which only a refusal by the checks sends back for another try), text that was no JSON (``invalid_json``) or JSON that
    did not match the schema (``schema_violation``). A try that ended in any other error code (a timeout or other backend
    fault, claude's own spending cap ``budget_cap``, a usage limit, the model's own refusal, a cut-off reply) refused no
    answer, so the call after it is not counted. A task's tries sit next to each other in ``calls`` (the recorder keeps
    task order), and any other task starts again at attempt 0."""
    return sum(
        1
        for before, call in zip(calls, calls[1:], strict=False)
        if call.attempt == before.attempt + 1 and call.bot == before.bot and (before.ok or before.error_code in REFUSED_CODES)
    )


def retries_text(calls: Sequence[LLMResult]) -> str:
    """The count as words: N retries after a refused answer (1 retry for one), or an empty text when there were none."""
    n = refused_retries(calls)
    return f"{_plural(n, 'retry', 'retries')} after a refused answer" if n else ""


def run_log_record(report: RunReport) -> dict[str, Any]:
    """The B2 line: counts, then calls, tokens and cost per bot. A run that did not commit has 0 counts; the calls
    it really made (and paid for) are still listed, because that money was spent."""
    calls, tokens, cost = bot_usage(report.calls)
    mcp = {} if report.mcp_calls is None else {"mcp_calls": dict(report.mcp_calls)}  # only a --via-mcp run has the key
    return {
        "run_id": report.run_id,
        "label": report.label,
        "run_date": report.run_date,
        "backend": report.backend,
        "status": report.status,
        "exit_code": report.exit_code,
        "committed": report.committed,
        "dry_run": report.dry_run,
        "started_at": report.started_at,
        "finished_at": report.finished_at,
        "counts": dict(report.counts),
        "calls": calls,
        "tokens": tokens,
        "cost_usd": round(sum(cost.values()), 6),
        "cost_usd_by_bot": cost,
        "rules_hash": report.rules_hash,
        "alerts": list(report.alerts),
        **mcp,
    }


def _plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


def _nothing_new(report: RunReport) -> str:
    """": nothing new, N duplicates skipped" for a committed run that queued nothing because every event, listing
    change and reply in its inputs was already processed (N of them); "" otherwise."""
    counts = report.counts
    n = lambda key: int(counts.get(key, 0))  # noqa: E731 - a short local reader
    duplicates = n("events_duplicate") + n("changes_duplicate") + n("replies_duplicate")
    done = n("events_processed") + n("changes_applied") + n("replies_handled")
    if report.new_items or done or not duplicates:
        return ""
    return f": nothing new, {_plural(duplicates, 'duplicate')} skipped"


def summary_lines(report: RunReport, *, next_step: str, folder: str | None = None) -> list[str]:
    """The summary block (every console level prints it): what happened, what it cost, what to do next. The last
    line is always ``next_step``. Every line is code text or a value already made safe."""
    counts = report.counts
    n = lambda key: int(counts.get(key, 0))  # noqa: E731 - a short local reader
    head = f"run {report.run_id}: exit {report.exit_code} ({report.status})"
    lines = [head + (", dry run: everything was rolled back" if report.dry_run else "")]
    if report.committed or report.dry_run:
        lines.append(
            f"events: {n('events_processed')} processed, {n('events_ignored')} ignored, "
            f"{n('events_duplicate')} duplicate, {n('events_conflict')} conflicting"
        )
        lines.append(
            f"changes: {n('changes_applied')} applied, {n('changes_duplicate')} duplicate; "
            f"replies: {n('replies_handled')} handled, {n('replies_duplicate')} duplicate"
        )
        lines.append(
            f"{report.words.requests}: {n('deals_searched')} searched, {n('deals_held')} held, "
            f"{n('deals_failed')} failed"
        )
        by_kind: dict[str, int] = {}
        for row in report.new_items:
            by_kind[row.kind] = by_kind.get(row.kind, 0) + 1
        shown = report.words.label
        kinds = f" ({', '.join(f'{count} {shown(kind)}' for kind, count in by_kind.items())})" if by_kind else ""
        if report.dry_run:
            lines.append(f"would queue {_plural(len(report.new_items), 'new item')}{kinds}; nothing was saved")
        else:
            lines.append(f"{len(report.new_items)} new items pending approval{kinds}{_nothing_new(report)}")
        lines.append(
            f"withdrawn: {n('withdrawn')}; hand-offs: {n('handoffs')}; do-not-contact added: {n('dnc_added')}; "
            f"blocked drafts: {n('blocked')}; template fallbacks: {n('fallbacks')}"
        )
    calls, tokens, cost = bot_usage(report.calls)
    if calls:
        per_bot = ", ".join(f"{show_value(bot, 40)} {count}" for bot, count in calls.items())
        tokens_in = sum(t["input"] + t["cache_write"] + t["cache_read"] for t in tokens.values())
        tokens_out = sum(t["output"] for t in tokens.values())
        retries = retries_text(report.calls)
        lines.append(
            f"bot calls: {sum(calls.values())} ({per_bot}); tokens {tokens_in} in / {tokens_out} out; "
            f"cost ${sum(cost.values()):.4f}" + (f"; {retries}" if retries else "")
        )
    else:
        lines.append("bot calls: 0")
    if report.mcp_calls is not None:
        lines.append("mcp calls: " + ", ".join(f"{tool} {count}" for tool, count in report.mcp_calls.items()))
    lines += [f"warning: {_guarded(text)}" for text in report.warnings]
    lines += [f"problem: {_guarded(text)}" for text in report.problems]
    lines += [f"alert: {path}" for path in report.alerts]
    if folder:
        lines.append(f"files: {folder}")
    lines.append(next_step)
    return lines


# ---------------------------------------------------------------------------------------------------------
# Writing files
# ---------------------------------------------------------------------------------------------------------


def write_atomic(path: Path, text: str) -> Path:
    """Write ``text`` (UTF-8, LF) whole: a temp file in the same folder, then ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(text.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise
    return path


def append_run_log(path: Path, record: Mapping[str, Any]) -> None:
    """Append one line to runs/run_log.jsonl in a single write, flushed to disk."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, sort_keys=False, separators=(",", ":"), default=str) + "\n"
    with path.open("ab") as handle:
        handle.write(line.encode("utf-8"))
        handle.flush()
        os.fsync(handle.fileno())


def read_run_log(path: Path) -> list[dict[str, Any]]:
    """Every readable line of the run log (a damaged line is skipped)."""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    records = []
    for line in raw.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def file_name(name: str, taken: set[str]) -> str:
    """A safe file name for a person's name: letters and digits of any script (NFC), - and _ only (José 李 gives
    José_李), never a Windows device name, never one already ``taken`` (a short counter keeps two names that clean up
    the same apart)."""
    base = _FILE_CHARS.sub("_", unicodedata.normalize("NFC", name)).strip("-_")[:40].strip("-_") or "unnamed"
    if base.upper() in _WINDOWS_RESERVED:
        base = f"{base}_"
    candidate, n = base, 2
    while candidate.casefold() in taken:
        candidate, n = f"{base}-{n}", n + 1
    taken.add(candidate.casefold())
    return candidate


def _fenced(text: str) -> list[str]:
    longest = max((len(m) for m in re.findall(r"~+", text)), default=0)
    fence = "~" * max(3, longest + 1)
    return [fence, *text.splitlines(), fence]


def _meta(row: QueueRow) -> dict[str, Any]:
    return row.meta if isinstance(row.meta, dict) else {}


def _written_by(row: QueueRow) -> str:
    provenance = _meta(row).get("provenance")
    if not isinstance(provenance, dict):
        return "code"
    by = hand_off_by(provenance, _code, is_hand_off=row.kind == "handoff") or _code(provenance.get("bot") or "code")
    model = provenance.get("model_used")
    return f"{by} ({md(model, 60)})" if model else by


def _item_block(row: QueueRow, words: Words, *, new: bool = False) -> list[str]:
    flags = _meta(row).get("flags")
    shown_flags = ", ".join(_code(words.label(f)) for f in flags) if isinstance(flags, list) and flags else "none"
    target = row.target_item_id or ""
    listing = md(target) + (f" / {words.unit} {md(row.unit_key)}" if row.unit_key and row.unit_key != target else "")
    lines = [
        f"## {md(row.item_id, 20)} {_code(words.label(row.kind))}{' (new in this run)' if new else ''}",
        "",
        f"- {capitalized(words.request)}: {md(row.request_id or '-')}",
        f"- Approver: {md(row.approver or '-')}",
        f"- To: {md(row.recipient or '-')}",
    ]
    if target:
        lines.append(f"- Listing: {listing}")
    lines += [f"- Flags: {shown_flags}", f"- Written by: {_written_by(row)}", f"- State: {_code(row.state)}", ""]
    return [*lines, *_fenced(row.body), ""]


def _shortlist_lines(shortlists: Mapping[str, Sequence[ShortlistRow]], words: Words) -> list[str]:
    if not shortlists:
        return [f"No {words.request} was searched."]
    lines: list[str] = []
    for request, rows in shortlists.items():
        current = [r for r in rows if r.state == "current"]
        if not current:
            lines.append(f"- {md(request)}: no {words.units} on the shortlist")
            continue
        units = "; ".join(f"{r.rank}. {md(r.unit_key)}" for r in sorted(current, key=lambda r: r.rank or 0))
        lines.append(f"- {md(request)}: {units}")
    return lines


def _bot_lines(report: RunReport) -> list[str]:
    calls, tokens, cost = bot_usage(report.calls)
    if not calls:
        return ["No bot calls."]
    lines = ["| bot | calls | input tokens | output tokens | cache write | cache read | cost (USD) |", "|---|---|---|---|---|---|---|"]
    for name, n in calls.items():
        t = tokens[name]
        lines.append(
            f"| {_code(name)} | {n} | {t['input']} | {t['output']} | {t['cache_write']} | {t['cache_read']} "
            f"| {cost[name]:.4f} |"
        )
    lines.append(f"\nTotal: ${sum(cost.values()):.4f}")
    if retries := retries_text(report.calls):
        lines.append(f"\n{retries}")
    return lines


def _mcp_lines(report: RunReport) -> list[str]:
    """The "MCP calls" section of a ``run --via-mcp`` report: how many calls of each tool the run made."""
    if report.mcp_calls is None:
        return []
    return ["## MCP calls", "", *[f"- {_code(tool)}: {count}" for tool, count in report.mcp_calls.items()], ""]


def _report_md(report: RunReport) -> str:
    withdrawn = [line for line in report.decisions if line.startswith("[WITHDRAWN]") or line.startswith("[DROPPED]")]
    handoffs = [row for row in report.new_items if row.kind == "handoff"]
    lines = [
        f"# Run {md(report.run_id, 80)}",
        "",
        f"- Run date: {report.run_date}",
        f"- Backend: {md(report.backend, 40)}",
        f"- Started: {report.started_at}",
        f"- Finished: {report.finished_at}",
        f"- Exit code: {report.exit_code} ({report.status})",
        f"- Rules hash: {report.rules_hash}",
        "",
        "## Counts",
        "",
        *[f"- {report.words.label(name)}: {value}" for name, value in report.counts.items()],
        "",
        "## Shortlists",
        "",
        *_shortlist_lines(report.shortlists, report.words),
        "",
        "## New queue items",
        "",
        *([f"- {md(r.item_id, 20)} {_code(report.words.label(r.kind))} for {md(r.request_id or '-')} (approver {md(r.approver or '-')})"
           for r in report.new_items] or ["None."]),
        "",
        "## Hand-offs",
        "",
        *([f"- {md(r.item_id, 20)} for {md(r.request_id or '-')} to {md(r.approver or '-')}, listing "
           f"{md(r.target_item_id or '-')}" for r in handoffs] or ["None."]),
        "",
        "## Withdrawals",
        "",
        *([f"- {md(line, DECISION_CHARS)}" for line in withdrawn] or ["None."]),
        "",
        "## Warnings",
        "",
        *([f"- {md(w, WARNING_CHARS)}" for w in report.warnings] or ["None."]),
        "",
        "## Alerts",
        "",
        *([f"- {md(a, 200)}" for a in report.alerts] or ["None."]),
        "",
        "## Bot calls",
        "",
        *_bot_lines(report),
        "",
        *_mcp_lines(report),
    ]  # fmt: skip
    return "\n".join(lines)


def _queue_md(report: RunReport) -> str:
    new = {row.item_id for row in report.new_items}
    lines = [f"# Pending approval after {md(report.run_id, 80)}", "", f"{len(report.pending)} item(s) pending.", ""]
    for row in report.pending:
        lines += _item_block(row, report.words, new=row.item_id in new)
    return "\n".join(lines)


def _handoffs_md(report: RunReport) -> str:
    handoffs = [row for row in report.new_items if row.kind == "handoff"]
    lines = [f"# Hand-offs from {md(report.run_id, 80)}", "", f"{len(handoffs)} new hand-off(s).", ""]
    for row in handoffs:
        lines += _item_block(row, report.words, new=True)
    return "\n".join(lines)


def _notify_files(report: RunReport) -> dict[str, str]:
    """One file per approver with pending items: what is waiting for them, the new ones marked."""
    new = {row.item_id for row in report.new_items}
    by_person: dict[str, list[QueueRow]] = {}
    for row in report.pending:
        by_person.setdefault(row.approver or "-", []).append(row)
    taken: set[str] = set()
    out: dict[str, str] = {}
    for person in sorted(by_person, key=str.casefold):
        rows = by_person[person]
        fresh = sum(1 for row in rows if row.item_id in new)
        lines = [
            f"# Waiting for {md(person)}",
            "",
            f"{len(rows)} item(s) pending your approval, {fresh} new in run {md(report.run_id, 80)}.",
            "Approve or reject them with `python -m drivecars approve` or `python -m drivecars reject`.",
            "",
        ]
        for row in rows:
            lines += _item_block(row, report.words, new=row.item_id in new)
        out[file_name(person, taken)] = "\n".join(lines)
    return out


def _calls_jsonl(report: RunReport) -> str:
    rows = [
        json.dumps({"run_id": report.run_id, "seq": n, "attempt": call.attempt, **call.as_llm_call(report.root)}, ensure_ascii=False,
                   separators=(",", ":"))  # fmt: skip
        for n, call in enumerate(report.calls, 1)
    ]
    return "".join(f"{row}\n" for row in rows)


def retries_line(calls: Sequence[LLMResult]) -> str:
    """The decision line that counts the retries after a refused answer, or an empty text when there were none. It is
    the last decision line of decisions.log, dry_run.md and the console, so the console shows what decisions.log holds."""
    retries = retries_text(calls)
    return decision_line("RETRIES", "-", "bot calls", retries) if retries else ""


def decision_lines(report: RunReport) -> list[str]:
    """Every decision line of the run, then the retries line when there is one."""
    return [*report.decisions, *([line] if (line := retries_line(report.calls)) else [])]


def _decisions_log(report: RunReport) -> str:
    return "".join(f"{line}\n" for line in decision_lines(report))


def write_run_files(folder: Path, report: RunReport) -> list[Path]:
    """The per-run files, each written whole. Returns their paths."""
    written = [
        write_atomic(folder / "report.md", _report_md(report)),
        write_atomic(folder / "decisions.log", _decisions_log(report)),
        write_atomic(folder / "queue.md", _queue_md(report)),
        write_atomic(folder / "handoffs.md", _handoffs_md(report)),
        write_atomic(folder / "llm_calls.jsonl", _calls_jsonl(report)),
    ]
    for name, text in _notify_files(report).items():
        written.append(write_atomic(folder / "notify" / f"{name}.md", text))
    return written


def write_dry_run(folder: Path, report: RunReport) -> Path:
    """The one file a dry run leaves: what it would have decided and queued (nothing was kept)."""
    lines = [
        f"# Dry run {md(report.run_id, 80)}",
        "",
        f"- Run date: {report.run_date}",
        f"- Backend: {md(report.backend, 40)}",
        f"- Exit code: {report.exit_code} ({report.status})",
        "",
        f"Nothing was kept: the run rolled back, so the queue, the {report.words.requests} and the do-not-contact "
        "list are as they were.",
        "",
        "## Would queue",
        "",
    ]
    for row in report.new_items:
        lines += _item_block(row, report.words, new=True)
    if not report.new_items:
        lines += ["Nothing.", ""]
    lines += ["## Decisions", "", *([f"- {md(line, DECISION_CHARS)}" for line in decision_lines(report)] or ["None."]), ""]
    return write_atomic(folder / "dry_run.md", "\n".join(lines))
