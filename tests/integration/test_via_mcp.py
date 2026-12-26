"""``run --via-mcp`` (bonus B1): the same results as a plain run, with the writes made through an MCP
client inside the run's own transaction.

Day 1, approve-all and Day 2 run twice on the fake backend, once plainly and once with --via-mcp, and the state, the
queue, the outbox and every report are compared (timestamps aside). Then the failure cases: a crash after an MCP
write rolls everything back. A run never writes a contact row (a contact means a message was approved and sent);
``approve --via-mcp`` records each approved contact through the MCP tool log_contact, in approve's own transaction.
The server needs the optional fastmcp package, so these tests are skipped without it (CI installs it).
"""

from __future__ import annotations

import importlib.util
import json
import re
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import pytest

from drivecars import mcp_server, pipeline

if TYPE_CHECKING:
    from conftest import CliResult, Workspace, WorkspaceFactory

pytestmark = pytest.mark.skipif(importlib.util.find_spec("fastmcp") is None, reason="needs the optional fastmcp package")

APPROVER = "Casey Approver"  # a made-up person
RUN1 = ("run", "--date", "2026-12-21", "--inbox", "data/day1", "--label", "run1", "--backend", "fake")
RUN2 = ("run", "--date", "2026-12-22", "--inbox", "data/day2", "--label", "run2", "--backend", "fake")
CLOCK_STAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?")  # seconds: from the clock
CLOCK_NAME = re.compile(r"\d{8}T\d{6}Z?")
LATENCY = re.compile(r'("latency_ms":\s*)[-0-9.eE+]+')  # measured per call: never the same twice
TRACE_IDS = re.compile(r'"((?:parent_)?(?:trace|span)_id)":("[0-9a-f]+"|null)')  # random per run (the activity stream)
MCP_LINE = re.compile(r"^mcp calls: .*\n?", re.MULTILINE)
MCP_SECTION = re.compile(r"\n## MCP calls\n.*\Z", re.DOTALL)  # the last section of report.md
NO_CALLS = {"read_listings": 0, "log_contact": 0, "create_handoff": 0}


@dataclass
class Played:
    ws: Workspace
    run1: CliResult
    approve: CliResult
    run2: CliResult


def play(ws: Workspace, *, via: bool) -> Played:
    flag = ("--via-mcp",) if via else ()
    run1 = ws.cli(*RUN1, *flag)
    approve = ws.cli("approve", "--all", "--by", APPROVER)
    run2 = ws.cli(*RUN2, *flag)
    return Played(ws, run1, approve, run2)


def state(ws: Workspace) -> dict[str, list[dict[str, Any]]]:
    """Every table of the database, rows in insertion order, clock stamps and latencies left out."""
    conn = sqlite3.connect(str(ws.db))
    conn.row_factory = sqlite3.Row
    try:
        names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        dump: dict[str, list[dict[str, Any]]] = {}
        for name in names:
            rows = [dict(row) for row in conn.execute(f'SELECT * FROM "{name}" ORDER BY rowid')]  # noqa: S608 - names from sqlite_master
            dump[name] = [{k: _scrub(v) for k, v in row.items() if k != "latency_ms"} for row in rows]
        return dump
    finally:
        conn.close()


def _scrub(value: Any) -> Any:
    return CLOCK_STAMP.sub("<ts>", value) if isinstance(value, str) else value


def files(ws: Workspace) -> dict[str, str]:
    """Every output file as text, clock stamps scrubbed (also from the file names), the MCP-only lines left out."""
    found: dict[str, str] = {}
    for rel, text in ws.output_files().items():
        if rel == "runs/run_log.jsonl":
            text = "\n".join(json.dumps(_log_line(json.loads(line)), sort_keys=True) for line in text.splitlines())
        if rel == "state/activity.jsonl":
            text = _activity(text)
        text = MCP_SECTION.sub("", text)
        found[CLOCK_NAME.sub("<stamp>", rel)] = _clean(text)
    return found


def _clean(text: str) -> str:
    """Clock stamps, random trace ids and measured latencies replaced, so two identical runs read the same."""
    return TRACE_IDS.sub(r'"\1":"<id>"', LATENCY.sub(r"\g<1>0", CLOCK_STAMP.sub("<ts>", text)))


def _activity(text: str) -> str:
    """The activity stream as a set of events: the bots of one deal run on a thread pool, so the order of two events
    (and so their ``seq``) can differ between two identical runs, with or without --via-mcp."""
    events = [json.loads(line) for line in text.splitlines()]
    kept = ({k: v for k, v in e.items() if k != "seq"} for e in events)
    lines = (_clean(json.dumps(e, separators=(",", ":"))) for e in kept)
    return "\n".join(sorted(lines)) + "\n"  # scrubbed first: the random ids and latencies would decide the order


def _log_line(record: dict[str, Any]) -> dict[str, Any]:
    return {k: _scrub(v) for k, v in record.items() if k != "mcp_calls"}


def console(result: CliResult) -> str:
    return CLOCK_STAMP.sub("<ts>", MCP_LINE.sub("", result.out.replace("\r\n", "\n")))


@pytest.fixture(scope="module")
def plain(workspace_factory: WorkspaceFactory) -> Played:
    return play(workspace_factory(), via=False)


@pytest.fixture(scope="module")
def via(workspace_factory: WorkspaceFactory) -> Played:
    return play(workspace_factory(), via=True)


# ---------------------------------------------------------------------------------------------------------
# The same results
# ---------------------------------------------------------------------------------------------------------


def test_both_flows_ran_the_golden_days_cleanly(plain: Played, via: Played) -> None:
    for flow in (plain, via):
        assert (flow.run1.code, flow.approve.code, flow.run2.code) == (0, 0, 0), flow.run2.text
        assert [r.item_id for r in flow.ws.queue()] == [f"Q{n}" for n in range(1, 19)]


def test_via_mcp_gives_the_same_state_queue_and_outbox_as_a_plain_run(plain: Played, via: Played) -> None:
    assert state(via.ws) == state(plain.ws)
    assert [(r.item_id, r.kind, r.state, r.body, r.idem_key) for r in via.ws.queue()] == [
        (r.item_id, r.kind, r.state, r.body, r.idem_key) for r in plain.ws.queue()
    ]
    assert _scrub(via.ws.outbox_bytes().decode("utf-8")) == _scrub(plain.ws.outbox_bytes().decode("utf-8"))


def test_via_mcp_gives_the_same_reports_logs_and_console_text_as_a_plain_run(plain: Played, via: Played) -> None:
    assert files(via.ws) == files(plain.ws)
    for a, b in ((via.run1, plain.run1), (via.run2, plain.run2)):
        assert console(a) == console(b)
        assert a.err == b.err


def test_the_via_mcp_hand_offs_are_the_two_the_plain_run_makes(via: Played) -> None:
    handoffs = [r for r in via.ws.queue() if r.kind == "handoff"]
    assert [r.item_id for r in handoffs] == ["Q12", "Q13"]
    assert all(r.idem_key.startswith("handoff:") and r.created_run for r in handoffs)


# ---------------------------------------------------------------------------------------------------------
# The count of MCP calls
# ---------------------------------------------------------------------------------------------------------


def test_the_run_log_report_and_summary_say_how_many_mcp_calls_of_each_kind_were_made(plain: Played, via: Played) -> None:
    log = via.ws.run_log()
    assert [line["label"] for line in log if "mcp_calls" in line] == ["run1", "run2"]
    assert log[0]["mcp_calls"] == NO_CALLS  # day 1: no reply, and a run never logs a contact (approval does)
    assert log[1]["mcp_calls"] == {**NO_CALLS, "create_handoff": 2}  # the two hand-offs of day 2
    assert not any("mcp_calls" in line for line in plain.ws.run_log())  # a plain run has no such key
    run2_dir = next(p for p in (via.ws.root / "runs").iterdir() if p.is_dir() and p.name.endswith("run2"))
    report = (run2_dir / "report.md").read_text(encoding="utf-8")
    assert "## MCP calls" in report and "create_handoff: 2" in report and "log_contact: 0" in report
    assert "mcp calls: read_listings 0, log_contact 0, create_handoff 2" in via.run2.out
    assert "mcp calls" not in plain.run2.out
    plain_dir = next(p for p in (plain.ws.root / "runs").iterdir() if p.is_dir() and p.name.endswith("run2"))
    assert "MCP" not in (plain_dir / "report.md").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------------------------------------
# Inside a run: thread, guards, rollback
# ---------------------------------------------------------------------------------------------------------


def test_the_tools_run_on_the_runs_own_thread_and_every_guard_still_applies(
    workspace_factory: WorkspaceFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = workspace_factory()
    assert ws.cli(*RUN1).code == 0 and ws.cli("approve", "--all", "--by", APPROVER).code == 0
    seen: list[tuple[str, int]] = []
    probes: list[tuple[str, Any]] = []
    original_call = mcp_server.McpBridge.call
    original_handoff = pipeline._RunTools.create_handoff

    def create_handoff(self: Any, reply_key: str, summary: str, request_id: str) -> dict[str, Any]:
        seen.append(("create_handoff", threading.get_ident()))  # sqlite3 objects need the thread that made them
        return original_handoff(self, reply_key, summary, request_id)

    def call(self: Any, tool: str, **arguments: str) -> dict[str, Any]:
        if tool == "create_handoff" and not probes:
            probes.append(("started", None))
            good = {"reply_key": arguments["reply_key"], "summary": arguments["summary"], "request_id": arguments["request_id"]}
            for label, bad in (
                ("unknown reply key", {**good, "reply_key": "0" * 16}),
                ("wrong request", {**good, "request_id": "DC-999"}),
                ("two lines", {**good, "summary": "first line\nsecond line"}),
                ("control character", {**good, "summary": "a\x1b[31mred"}),
                ("too long", {**good, "summary": "long " * 200}),
                ("bank details", {**good, "summary": "pay to BSB 123-456 account number 12345678"}),
            ):
                probes.append((label, original_call(self, "create_handoff", **bad)))
            for item_id in ("Q999", "Q1", "Q2"):  # whatever the id: a run never logs a contact
                with pytest.raises(mcp_server.McpToolError, match="not available inside a run"):
                    original_call(self, "log_contact", item_id=item_id)
            probes.append(("read_listings", original_call(self, "read_listings", source="source_a")))
            with pytest.raises(mcp_server.McpToolError, match="unknown source"):
                original_call(self, "read_listings", source="source_z")
        return original_call(self, tool, **arguments)

    monkeypatch.setattr(pipeline._RunTools, "create_handoff", create_handoff)
    monkeypatch.setattr(mcp_server.McpBridge, "call", call)
    result = ws.cli(*RUN2, "--via-mcp")
    assert result.code == 0, result.text
    assert seen and {thread for _, thread in seen} == {threading.get_ident()}, seen
    refused = {label: reply for label, reply in probes[1:]}
    for label in ("unknown reply key", "wrong request", "two lines", "control character", "too long", "bank details"):
        assert refused[label]["ok"] is False and refused[label]["reason"], (label, refused[label])
    assert refused["read_listings"]["rows_total"] > 0
    handoffs = [r for r in ws.queue() if r.kind == "handoff"]
    assert len(handoffs) == 2 and len(ws.queue()) == 18  # none of the refused calls queued or changed anything
    line = ws.run_log()[-1]
    assert line["mcp_calls"]["create_handoff"] == 2 + 6 and line["mcp_calls"]["log_contact"] == 3


@pytest.mark.parametrize("flag", [(), ("--via-mcp",)], ids=["direct", "via mcp"])
def test_log_contact_inside_a_run_is_refused_and_writes_nothing(
    workspace_factory: WorkspaceFactory, monkeypatch: pytest.MonkeyPatch, flag: tuple[str, ...]
) -> None:
    ws = workspace_factory()
    assert ws.cli(*RUN1, *flag).code == 0  # day 1: six enquiries are pending and no contact exists
    enquiry = next(str(r.item_id) for r in ws.queue() if r.kind == "seller_enquiry")
    original_call = mcp_server.McpBridge.call
    original_handoff = pipeline._RunTools.create_handoff
    refusals: list[str] = []

    def probe(call: Callable[[], Any]) -> None:
        with pytest.raises(mcp_server.ToolRefusal if not flag else mcp_server.McpToolError) as refused:
            call()
        refusals.append(str(refused.value))

    def create_handoff(self: Any, reply_key: str, summary: str, request_id: str) -> dict[str, Any]:
        if not flag and not refusals:  # a run without the flag calls the same methods directly
            probe(lambda: self.log_contact(enquiry))
        return original_handoff(self, reply_key, summary, request_id)

    def call(self: Any, tool: str, **arguments: str) -> dict[str, Any]:
        if tool == "create_handoff" and not refusals:
            probe(lambda: original_call(self, "log_contact", item_id=enquiry))
        return original_call(self, tool, **arguments)

    monkeypatch.setattr(pipeline._RunTools, "create_handoff", create_handoff)
    monkeypatch.setattr(mcp_server.McpBridge, "call", call)
    result = ws.cli(*RUN2, *flag)
    assert result.code == 0, result.text
    assert len(refusals) == 1 and "not available inside a run" in refusals[0] and "approve --via-mcp" in refusals[0]
    assert state(ws)["contacts"] == []  # the refused call wrote no contact row, and the run wrote none either
    pending = next(str(r.item_id) for r in ws.queue() if r.kind == "seller_enquiry" and r.state == "pending")
    assert ws.cli("approve", pending, "--by", APPROVER).code == 0  # the contact is written when it is approved
    assert [c["queue_item_id"] for c in state(ws)["contacts"]] == [pending]


def test_a_crash_after_an_mcp_hand_off_rolls_the_whole_run_back(
    workspace_factory: WorkspaceFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = workspace_factory()
    assert ws.cli(*RUN1, "--via-mcp").code == 0 and ws.cli("approve", "--all", "--by", APPROVER).code == 0
    before = ws.checksum()

    def boom(self: Any) -> None:
        raise RuntimeError("injected failure after the writes")

    monkeypatch.setattr(pipeline._Run, "_stage_queue", boom)
    result = ws.cli(*RUN2, "--via-mcp")
    assert result.code == 1, result.text
    assert "rolled back" in result.out
    assert ws.checksum() == before  # the two hand-offs the MCP tool wrote are gone with everything else
    assert len(ws.queue()) == 11
    line = ws.run_log()[-1]
    assert line["committed"] is False and line["exit_code"] == 1
    assert line["mcp_calls"] == {**NO_CALLS, "create_handoff": 2}  # the calls were made; the line says so


# ---------------------------------------------------------------------------------------------------------
# A run writes no contact row; approve --via-mcp records each contact through log_contact
# ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("flag", [(), ("--via-mcp",)], ids=["plain", "via mcp"])
def test_a_run_writes_no_contact_row_and_without_approvals_the_handoffs_stay_unsolicited(
    workspace_factory: WorkspaceFactory, flag: tuple[str, ...]
) -> None:
    ws = workspace_factory()
    assert ws.cli(*RUN1, *flag).code == 0
    assert ws.cli(*RUN2, *flag).code == 0  # nothing was approved in between
    assert state(ws)["contacts"] == []  # a contact row means a message was approved and sent
    rows = {r.item_id: r for r in ws.queue()}
    assert [i for i, r in rows.items() if r.kind == "handoff"][:2] == ["Q12", "Q13"]
    for item_id in ("Q12", "Q13"):
        assert "unsolicited" in rows[item_id].meta["flags"], rows[item_id].meta
        assert "No outbound record" in rows[item_id].body  # no enquiry was sent, so the reply has no outbound record
    if flag:
        assert [line["mcp_calls"]["log_contact"] for line in ws.run_log()] == [0, 0]


def test_approve_via_mcp_gives_the_same_rows_outbox_and_text_as_a_plain_approve(
    workspace_factory: WorkspaceFactory,
) -> None:
    plain_ws, via_ws = workspace_factory(), workspace_factory()
    for each in (plain_ws, via_ws):
        assert each.cli(*RUN1).code == 0
    plain_run = plain_ws.cli("approve", "--all", "--by", APPROVER)
    via_run = via_ws.cli("approve", "--all", "--by", APPROVER, "--via-mcp")
    assert plain_run.code == via_run.code == 0, via_run.text
    assert len(state(via_ws)["contacts"]) == 6  # one for each seller enquiry, recorded by the log_contact tool
    assert state(via_ws) == state(plain_ws)  # every table: queue, outbox, contacts
    assert _scrub(via_ws.outbox_bytes().decode("utf-8")) == _scrub(plain_ws.outbox_bytes().decode("utf-8")) != ""
    assert console(via_run) == console(plain_run) and via_run.err == plain_run.err
    assert "mcp calls: log_contact 6" in via_run.out and "mcp calls" not in plain_run.out


def test_approve_via_mcp_calls_log_contact_only_for_the_enquiries_it_approved(workspace_factory: WorkspaceFactory) -> None:
    ws = workspace_factory()
    assert ws.cli(*RUN1).code == 0
    enquiry = next(r.item_id for r in ws.queue() if r.kind == "seller_enquiry")
    note = next(r.item_id for r in ws.queue() if r.kind != "seller_enquiry")
    result = ws.cli("approve", str(enquiry), str(note), "Q99", "--by", APPROVER, "--via-mcp")
    assert result.code == 10 and "Q99 refused" in result.out, result.text  # the unknown id is refused, the rest applied
    assert "mcp calls: log_contact 1" in result.out  # the note makes no contact; the refused id made no call
    assert [c["queue_item_id"] for c in state(ws)["contacts"]] == [enquiry]


def test_approve_edit_via_mcp_records_the_contact_through_log_contact(workspace_factory: WorkspaceFactory) -> None:
    plain_ws, via_ws = workspace_factory(), workspace_factory()
    for each in (plain_ws, via_ws):
        assert each.cli(*RUN1).code == 0
        row = next(r for r in each.queue() if r.item_id == "Q2")
        (each.root / "edit.txt").write_text(row.body.replace("Thanks,", "Many thanks,") + "\n", encoding="utf-8")
    edit = ("approve", "--edit", "Q2", "--body-file", "edit.txt", "--inbox", "data/day1", "--by", APPROVER)
    plain_run, via_run = plain_ws.cli(*edit), via_ws.cli(*edit, "--via-mcp")
    assert plain_run.code == via_run.code == 0, via_run.text
    assert [c["queue_item_id"] for c in state(via_ws)["contacts"]] == ["Q2"]
    assert state(via_ws) == state(plain_ws)
    assert _scrub(via_ws.outbox_bytes().decode("utf-8")) == _scrub(plain_ws.outbox_bytes().decode("utf-8")) != ""
    assert "mcp calls: log_contact 1" in via_run.out and console(via_run) == console(plain_run)


def test_a_crash_right_after_an_mcp_contact_write_exits_1_and_leaves_the_database_as_it_was(
    workspace_factory: WorkspaceFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = workspace_factory()
    assert ws.cli(*RUN1).code == 0
    before, outbox_before = ws.checksum(), ws.outbox_bytes()
    original_call = mcp_server.McpBridge.call
    written: list[Any] = []

    def call(self: Any, tool: str, **arguments: str) -> dict[str, Any]:
        done = original_call(self, tool, **arguments)
        written.append(done)  # the contact is in approve's transaction now ...
        raise RuntimeError("injected failure right after the write")  # ... and the process fails

    monkeypatch.setattr(mcp_server.McpBridge, "call", call)
    result = ws.cli("approve", "--all", "--by", APPROVER, "--via-mcp")
    assert result.code == 1, result.text
    assert written and written[0]["ok"] is True and written[0]["created"] is True  # the write really happened
    assert ws.checksum() == before  # every table as it was: no approval, no outbox row, no contact
    assert ws.outbox_bytes() == outbox_before
    assert all(r.state == "pending" for r in ws.queue())
    with ws.store() as store:
        assert store.list_contacts() == []


# ---------------------------------------------------------------------------------------------------------
# Dry run, and the stops before any write
# ---------------------------------------------------------------------------------------------------------


def test_a_dry_run_with_via_mcp_is_still_a_dry_run(workspace_factory: WorkspaceFactory) -> None:
    ws, twin = workspace_factory(), workspace_factory()
    for each in (ws, twin):
        assert each.cli(*RUN1).code == 0 and each.cli("approve", "--all", "--by", APPROVER).code == 0
    before, twin_before = ws.checksum(), twin.checksum()
    dry = ws.cli(*RUN2, "--dry-run", "--via-mcp")
    plain = twin.cli(*RUN2, "--dry-run")
    assert dry.code == plain.code == 0, dry.text
    assert ws.checksum() == before and twin.checksum() == twin_before  # nothing was kept
    assert "dry run: everything was rolled back" in dry.out and "would queue 7 new items" in dry.out
    [dry_file] = list((ws.root / "runs").glob("*/dry_run.md"))
    [twin_file] = list((twin.root / "runs").glob("*/dry_run.md"))
    assert sorted(p.name for p in dry_file.parent.iterdir()) == ["dry_run.md"]
    assert dry_file.read_text(encoding="utf-8") == twin_file.read_text(encoding="utf-8")
    line = ws.run_log()[-1]
    assert line["dry_run"] is True and line["committed"] is False
    assert line["mcp_calls"] == {**NO_CALLS, "create_handoff": 2}


def test_a_run_that_stops_on_a_missing_source_with_via_mcp_makes_no_mcp_call(workspace_factory: WorkspaceFactory) -> None:
    ws = workspace_factory()
    assert ws.cli(*RUN1, "--via-mcp").code == 0
    before = ws.checksum()
    inbox = ws.inbox_without("day2", "source_c_classifieds.csv", "run3")
    result = ws.cli("run", "--date", "2026-12-22", "--inbox", inbox, "--label", "run3", "--backend", "fake", "--via-mcp")
    assert result.code == 2, result.text
    assert ws.checksum() == before
    assert ws.run_log()[-1]["mcp_calls"] == NO_CALLS


def test_the_next_line_of_a_stopped_via_mcp_run_repeats_the_flag(workspace_factory: WorkspaceFactory) -> None:
    ws = workspace_factory()
    inbox = ws.inbox_without("day1", "source_c_classifieds.csv", "gap")
    result = ws.cli("run", "--date", "2026-12-21", "--inbox", inbox, "--label", "gap", "--backend", "fake", "--via-mcp")
    assert result.code == 2
    assert "--via-mcp" in result.out.splitlines()[-1]  # run it again the same way, or it moves to the plain path
