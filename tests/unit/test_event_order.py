"""An older CRM event never undoes a newer one.

The events of one file are applied in time order (``inputs.read_events`` sorts them), but nothing held the order across
runs: a late or backdated export on Day 3 (EV-40, 21 Dec, DC-607 back to Sourcing; EV-41, 20 Dec, DC-609 to Lost)
reopened the deal Day 2 had closed and closed the one Day 2 had opened. The state now keeps, with each event it judged
(applied or ignored), the deal and the time of the event (``processed_inputs.request_id`` and ``event_at``), and per
deal the time of the last event that opened, updated or closed it (``requests.last_event_at``). An event that would
open, reopen or update the deal (or ask for its criteria) and is older than the newest event already judged for that
deal id, applied or ignored, is not applied; nor is a close (a move out of Sourcing) older than the newest event
applied to the deal. Its line is a CONFLICT that names that event and its time ("judged for" or "applied to", by the
side that refused it), and the run writes an event-out-of-order alert and a WARN line (exit 10), like an event id that
comes again with other content. It is not marked processed, so a copy with its time corrected is judged afresh. An
ignored event counts for an open: otherwise a newer event the trigger ignored, then acted on after a rule change,
could be overtaken by an older one (a late Lost) and reopen a lost deal. It never counts for a close, so closes fail
closed: no ignored event keeps a deal open.

What stays as it was: an equal time is applied (file order); a redelivered event (same id and content) is a DUPLICATE
and an event the trigger ignores stays ignored, with no time alert for either; a deal with no event judged before takes
its first event whatever its time. On a state file made before these were kept (which gets the columns on open), the
applied time kept on the request counts when there is one, with no event id to name, and a deal with neither is
handled as before. Times are compared as instants, read the way the events reader reads them (the pack's timezone for a
time with no offset, a date alone at midnight), never as text.

Every run here is on the fake backend. The names are the fictional pack's.
"""

from __future__ import annotations

import dataclasses
import json
import re
import shutil
import sqlite3
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from _inputs import copy_inputs
from drivecars import pipeline
from drivecars import rules as engine
from drivecars.alerts import ALERT_KINDS, write_alert
from drivecars.exitcodes import EXIT_OK, EXIT_WARNINGS
from drivecars.queue import ALL, ApprovalPolicy, approve
from drivecars.rules import (
    CLOSE,
    CONFLICT,
    DEAL_AWAITING,
    DEAL_CLOSED,
    DEAL_OPEN,
    DUPLICATE,
    IGNORE,
    NOTHING,
    OPEN,
    PROCESS,
    DealState,
    triage_event,
)
from drivecars.store import GUARD_TRIGGERS, RequestRow, Store
from test_rules import BRISBANE, event, policy
from test_store import ATTACKS, _attack_seed

D1, D2, D3, D4 = "2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24"
HEADER = (
    "event_id,time,pipeline,deal_id,from_stage,to_stage,customer,salesman,make,model,variant_keywords,year_min,year_max,"
    "max_km,budget,notes\n"
)
# V4's Day 3 rows (probe P8): both are dated before the Day 2 events of their deals (EV-08 09:00, EV-09 09:15).
EV40 = "EV-40,2026-12-21T07:00+10:00,B2C,DC-607,New,Sourcing,Grace H.,Daynan,Mazda,CX-5,,2019,,80000,30000,late copy of an old event\n"
EV41 = "EV-41,2026-12-20T09:00+10:00,B2C,DC-609,Sourcing,Lost,Olivia Q.,Jack,Toyota,RAV4,hybrid,2021,,80000,40000,stale event\n"
EV07 = "EV-07,2026-12-21T08:55+10:00,B2C,DC-607,Assigned,Sourcing,Grace H.,Daynan,Mazda,CX-5,,2019,,80000,30000,\n"  # Day 1's row
# The time of the newest event judged for each deal after Day 2 (EV-08 closed DC-607, EV-09 opened DC-609), as the
# state keeps it and the lines show it: the event's id, then its time ("EV-08 at '...'"), or the time alone when no
# event id was kept with it (a state made before the time of each judged event was kept).
EV08_AT, EV09_AT = "2026-12-22T09:00:00+10:00", "2026-12-22T09:15:00+10:00"
# An open, a reopen or an update counts every event judged for the deal (applied or ignored); a close (a move out of
# Sourcing) only the events applied to it, so an ignored event never keeps a deal open. The line says which.
OLDER = "older than the last event judged for this deal ({at}); not applied (alert) [rule: events]"
OLDER_CLOSE = "older than the last event applied to this deal ({at}); not applied (alert) [rule: events]"
LINE_40 = "[CONFLICT] DC-607 EV-40: " + OLDER.format(at=f"EV-08 at '{EV08_AT}'")  # a reopen
LINE_41 = "[CONFLICT] DC-609 EV-41: " + OLDER_CLOSE.format(at=f"EV-09 at '{EV09_AT}'")  # a close
WARN_40 = "WARN: event EV-40 is older than the last event judged for deal DC-607; it was not applied"
WARN_41 = "WARN: event EV-41 is older than the last event applied to deal DC-609; it was not applied"
CLOSE_41 = "[PROCESS] DC-609 EV-41: moved to Lost, out of Sourcing: search stopped, unsent enquiries withdrawn [rule: trigger]"
OPEN_603 = "[PROCESS] DC-603 EV-90: B2C to Sourcing: search opened [rule: trigger]; salesman Daynan"
SLUG = "event-out-of-order"
WHAT = ("An event is dated before an event already recorded for its {word}, so it was not applied. A close is refused "
        "only by a newer event applied to it; an open, a reopen, an update or a criteria request by any newer event judged "
        "for it, applied or ignored.")  # fmt: skip
# processed_inputs as the code before the time of each judged event was kept made it (P3's and earlier).
OLD_PROCESSED = """
CREATE TABLE processed_inputs (
    kind TEXT NOT NULL CHECK (kind IN ('event', 'change', 'reply')),
    input_key TEXT NOT NULL,
    run_id TEXT,
    payload_hash TEXT,
    PRIMARY KEY (kind, input_key)
)
"""
REHEARSAL = Path(__file__).resolve().parents[2] / "packs" / "rehearsal"
# The requests table as the code before this change made it: no last_event_at column.
OLD_REQUESTS = """
CREATE TABLE requests (
    request_id TEXT NOT NULL PRIMARY KEY,
    pipeline TEXT,
    stage TEXT,
    status TEXT NOT NULL DEFAULT 'open'
        CHECK (status IN ('open', 'awaiting_criteria', 'closed')),
    customer TEXT,
    owner TEXT,
    criteria_json TEXT,
    notes TEXT,
    opened_run TEXT,
    updated_run TEXT,
    last_note_hash TEXT,
    criteria_requested INTEGER DEFAULT 0
)
"""
OLD_COLUMNS = ("request_id, pipeline, stage, status, customer, owner, criteria_json, notes, opened_run, updated_run, "
               "last_note_hash, criteria_requested")  # fmt: skip


# ---------------------------------------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------------------------------------


def run(ws: Path, label: str, run_date: str = D1, inbox: str = "data/day1", **kw: Any) -> pipeline.RunResult:
    options = pipeline.RunOptions(root=ws, run_date=date.fromisoformat(run_date), inbox=inbox, label=label,
                                  backend="fake", **kw)  # fmt: skip
    return pipeline.run(options)


def db(ws: Path) -> Path:
    return ws / "state" / "drivecars.db"


def approve_all(ws: Path) -> None:
    with Store(db(ws)) as store:
        outcomes = approve(store, ALL, by="approver", at="2026-12-21T18:00:00+10:00", policy=ApprovalPolicy())
    assert all(o.ok for o in outcomes), [o.message for o in outcomes if not o.ok]


def inbox(ws: Path, name: str, *rows: str) -> str:
    """Day 2's folder with no replies or changes and these event rows: an inbox for a later day."""
    folder = ws / "data" / name
    shutil.copytree(ws / "data" / "day2", folder)
    for gone in ("replies.csv", "listing_changes.csv"):
        (folder / gone).unlink()
    (folder / "crm_events.csv").write_bytes((HEADER + "".join(rows)).encode("utf-8"))
    return f"data/{name}"


def row(event_id: str, time: str, deal: str, from_stage: str, to_stage: str, *, pipeline_name: str = "B2C",
        budget: str = "30000") -> str:  # fmt: skip
    """An event row for a deal searching for a Mazda CX-5 (Daynan's), at ``time`` exactly as typed."""
    return f"{event_id},{time},{pipeline_name},{deal},{from_stage},{to_stage},Grace H.,Daynan,Mazda,CX-5,,2019,,80000,{budget},\n"


def deal(ws: Path, request_id: str) -> RequestRow:
    with Store(db(ws)) as store:
        found = store.get_request(request_id)
    assert found is not None, request_id
    return found


def queue_view(ws: Path) -> list[tuple[Any, ...]]:
    with Store(db(ws)) as store:
        return [(r.item_id, r.kind, r.request_id, r.target_item_id, r.state, r.body) for r in store.list_queue()]


def checksum(ws: Path) -> str:
    with Store(db(ws)) as store:
        return store.state_checksum()


def decisions(result: pipeline.RunResult) -> list[str]:
    assert result.folder is not None
    return (result.folder / "decisions.log").read_text(encoding="utf-8").splitlines()


def event_lines(lines: list[str]) -> list[str]:
    return [line for line in lines if line.split(" ", 1)[0] in ("[PROCESS]", "[IGNORE]", "[DUPLICATE]", "[CONFLICT]")]


def console_lines(out: str) -> list[str]:
    return [line for line in out.splitlines() if line.startswith("[")]


def older_warnings(out: str) -> list[str]:
    return [line for line in out.splitlines() if line.startswith("WARN: ") and "is older than the last event" in line]


def alert_details(ws: Path) -> list[list[str]]:
    folder = ws / "alerts"
    found = sorted(folder.glob(f"*-{SLUG}.json")) if folder.is_dir() else []
    return [json.loads(path.read_text(encoding="ascii"))["details"] for path in found]


def alert_pages(ws: Path, slug: str = SLUG) -> list[str]:
    folder = ws / "alerts"
    return [path.read_text(encoding="utf-8") for path in sorted(folder.glob(f"*-{slug}.md"))] if folder.is_dir() else []


def columns(path: Path, table: str = "requests") -> list[str]:
    conn = sqlite3.connect(path)
    try:
        return [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]
    finally:
        conn.close()


def make_old_state(path: Path) -> None:
    """Turn a state file into one the code before this change made: its requests table without last_event_at and its
    processed_inputs without the deal and time of each event (``make_applied_time_state``), rows kept. A plain
    connection, as any other program would use."""
    make_applied_time_state(path)
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.execute("BEGIN")
        conn.execute("ALTER TABLE requests RENAME TO requests_p3")
        conn.execute(OLD_REQUESTS)
        conn.execute(f"INSERT INTO requests ({OLD_COLUMNS}) SELECT {OLD_COLUMNS} FROM requests_p3")
        conn.execute("DROP TABLE requests_p3")
        conn.execute("COMMIT")
    finally:
        conn.close()
    assert "last_event_at" not in columns(path)


def make_applied_time_state(path: Path) -> None:
    """Turn a state file into one that kept only the time of the last event applied to each deal: processed_inputs
    as the code before the deal and time of each judged event were kept made it, rows kept. A plain connection."""
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.execute("BEGIN")
        conn.execute("ALTER TABLE processed_inputs RENAME TO processed_new")
        conn.execute(OLD_PROCESSED)
        conn.execute("INSERT INTO processed_inputs (kind, input_key, run_id, payload_hash) "
                     "SELECT kind, input_key, run_id, payload_hash FROM processed_new")  # fmt: skip
        conn.execute("DROP TABLE processed_new")
        conn.execute("COMMIT")
    finally:
        conn.close()
    assert columns(path, "processed_inputs") == ["kind", "input_key", "run_id", "payload_hash"]


@pytest.fixture(scope="module")
def after_day2(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The brief's Run 1, every Day 1 draft approved, then Run 2: made once, copied by each test (``ws``)."""
    base = tmp_path_factory.mktemp("after_day2") / "ws"
    copy_inputs(base)
    with pytest.MonkeyPatch.context() as mp:
        mp.delenv("ANTHROPIC_API_KEY", raising=False)
        assert run(base, "run1").exit_code == EXIT_OK
        approve_all(base)
        assert run(base, "run2", D2, "data/day2").exit_code == EXIT_OK
    return base


@pytest.fixture
def ws(after_day2: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    dest = tmp_path / "ws"
    shutil.copytree(after_day2, dest)
    return dest


# ---------------------------------------------------------------------------------------------------------
# The event decision
# ---------------------------------------------------------------------------------------------------------

T = datetime(2026, 12, 22, 9, 0, tzinfo=BRISBANE)


def at(moment: datetime, ev: Any) -> Any:
    return dataclasses.replace(ev, time=moment)


def test_an_event_older_than_the_last_one_applied_is_a_conflict_that_names_its_time() -> None:
    reopen = at(T - timedelta(minutes=1), event("EV-40", "DC-607", owner="Daynan"))
    d = triage_event(reopen, DealState(DEAL_CLOSED, last_event_at=T), policy())
    assert (d.outcome, d.action, d.request, d.older_than) == (CONFLICT, NOTHING, None, T)
    assert d.line == "[CONFLICT] DC-607 EV-40: " + OLDER.format(at="'2026-12-22T09:00:00+10:00'")
    close = at(T - timedelta(days=2), event("EV-41", "DC-609", "Lost"))
    for status in (DEAL_OPEN, DEAL_AWAITING):
        assert triage_event(close, DealState(status, last_event_at=T), policy()).outcome == CONFLICT
    update = at(T - timedelta(seconds=1), event("EV-42", "DC-601"))
    assert triage_event(update, DealState(DEAL_OPEN, last_event_at=T), policy()).outcome == CONFLICT
    ask = at(T - timedelta(hours=1), event("EV-43", "DC-607", owner="Daynan", criteria={}))
    assert triage_event(ask, DealState(DEAL_CLOSED, last_event_at=T), policy()).outcome == CONFLICT


def test_an_equal_or_later_time_and_a_deal_with_no_stored_time_are_judged_as_before() -> None:
    reopen = event("EV-40", "DC-607", owner="Daynan")
    for moment in (T, T + timedelta(seconds=1), T.astimezone(UTC)):
        d = triage_event(at(moment, reopen), DealState(DEAL_CLOSED, last_event_at=T), policy())
        assert (d.outcome, d.action, d.older_than) == (PROCESS, OPEN, None)
    early = at(T - timedelta(days=30), reopen)
    assert triage_event(early, DealState(DEAL_CLOSED), policy()).action == OPEN  # no stored time: as before
    assert triage_event(early, None, policy()).action == OPEN  # a deal never seen before: whatever its time
    close = at(T - timedelta(days=30), event("EV-41", "DC-609", "Lost"))
    assert triage_event(close, DealState(DEAL_OPEN), policy()).action == CLOSE


def test_instants_are_compared_not_the_text_of_the_times() -> None:
    reopen = event("EV-70", "DC-607", owner="Daynan")
    # 08:30 at +08:00 is 10:30 in Brisbane: later than 09:00 although its text sorts first
    later = at(datetime(2026, 12, 22, 8, 30, tzinfo=timezone(timedelta(hours=8))), reopen)
    assert triage_event(later, DealState(DEAL_CLOSED, last_event_at=T), policy()).action == OPEN
    # 12:00 at +14:00 is 08:00 in Brisbane: older than 09:00 although its text sorts last
    older = at(datetime(2026, 12, 22, 12, 0, tzinfo=timezone(timedelta(hours=14))), reopen)
    assert triage_event(older, DealState(DEAL_CLOSED, last_event_at=T), policy()).outcome == CONFLICT
    # the stored time in another offset: the same instant as the event is not older
    utc = DealState(DEAL_CLOSED, last_event_at=T.astimezone(UTC))
    assert triage_event(at(T, reopen), utc, policy()).action == OPEN


def test_a_duplicate_and_an_ignored_event_come_before_the_time_check() -> None:
    old = T - timedelta(days=1)
    first = at(old, event("EV-07", "DC-607", owner="Daynan"))
    stored = DealState(DEAL_CLOSED, last_event_at=T)
    assert triage_event(first, stored, policy(), seen_payload=first.payload_hash).outcome == DUPLICATE
    changed = dataclasses.replace(first, owner="Someone else")
    c = triage_event(changed, stored, policy(), seen_payload=first.payload_hash)
    assert c.outcome == CONFLICT and c.older_than is None and "the first one wins" in c.line
    ignored = [
        at(old, event("EV-42", "DC-607", "Won", owner="Daynan")),  # moved on, and the deal is already closed
        at(old, event("EV-43", "DC-607", pipeline="Partnership", owner="Daynan")),  # not a trigger pipeline
    ]
    for ev in ignored:
        d = triage_event(ev, stored, policy())
        assert (d.outcome, d.action, d.older_than) == (IGNORE, NOTHING, None), d.line
    blank = at(old, event("EV-44", "DC-601", criteria={}))  # already searching, and no criteria: the search goes on
    d = triage_event(blank, DealState(DEAL_OPEN, last_event_at=T), policy())
    assert (d.outcome, d.older_than) == (IGNORE, None)


def test_a_stored_time_must_carry_its_zone() -> None:
    with pytest.raises(ValueError, match="zone"):
        DealState(DEAL_OPEN, last_event_at=datetime(2026, 12, 22, 9, 0))
    with pytest.raises(ValueError, match="zone"):
        engine.JudgedEvent(datetime(2026, 12, 22, 9, 0), "EV-08")


def test_the_newest_event_judged_for_the_deal_counts_whether_it_was_applied_or_ignored() -> None:
    lost = engine.JudgedEvent(T, "EV-08")
    reopen = at(T - timedelta(minutes=1), event("EV-40", "DC-607", owner="Daynan"))
    named = "[CONFLICT] DC-607 EV-40: " + OLDER.format(at="EV-08 at '2026-12-22T09:00:00+10:00'")
    # a deal seen only through ignored events has no request, but the time of the newest one judged
    d = triage_event(reopen, None, policy(), last_judged=lost)
    assert (d.outcome, d.action, d.request, d.older_than, d.line) == (CONFLICT, NOTHING, None, T, named)
    # with a request too, the newer of the two counts: the time applied (kept on the request) and the newest judged
    assert triage_event(reopen, DealState(DEAL_CLOSED, last_event_at=T - timedelta(hours=1)), policy(), last_judged=lost).line == named
    assert triage_event(reopen, DealState(DEAL_CLOSED, last_event_at=T), policy(), last_judged=lost).line == named  # the same instant: named
    later = DealState(DEAL_CLOSED, last_event_at=T + timedelta(hours=1))  # kept before the judged times: no id to name
    assert triage_event(at(T, reopen), later, policy(), last_judged=lost).line == (
        "[CONFLICT] DC-607 EV-40: " + OLDER.format(at="'2026-12-22T10:00:00+10:00'"))  # fmt: skip
    for moment in (T, T + timedelta(seconds=1)):  # an equal or later time is applied
        assert triage_event(at(moment, reopen), None, policy(), last_judged=lost).action == OPEN
    # a close counts only the events applied: a newer ignored one never refuses it
    close = at(T - timedelta(minutes=1), event("EV-41", "DC-609", "Lost"))
    applied = engine.JudgedEvent(T - timedelta(hours=1), "EV-09")
    assert triage_event(close, DealState(DEAL_OPEN), policy(), last_judged=lost, last_applied=applied).action == CLOSE
    refused = triage_event(close, DealState(DEAL_OPEN), policy(), last_judged=lost, last_applied=lost)
    assert (refused.outcome, refused.older_than, refused.line) == (
        CONFLICT, T, "[CONFLICT] DC-609 EV-41: " + OLDER_CLOSE.format(at="EV-08 at '2026-12-22T09:00:00+10:00'"))  # fmt: skip
    kept = DealState(DEAL_OPEN, last_event_at=T)  # the time applied kept on the request counts for a close too
    assert triage_event(close, kept, policy(), last_judged=lost, last_applied=applied).line == (
        "[CONFLICT] DC-609 EV-41: " + OLDER_CLOSE.format(at="'2026-12-22T09:00:00+10:00'"))  # fmt: skip
    # an event that is ignored or a duplicate stays so, whatever its time
    other = at(T - timedelta(days=1), event("EV-43", "DC-607", pipeline="Partnership", owner="Daynan"))
    assert triage_event(other, None, policy(), last_judged=lost).outcome == IGNORE
    assert triage_event(reopen, None, policy(), seen_payload=reopen.payload_hash, last_judged=lost).outcome == DUPLICATE


# ---------------------------------------------------------------------------------------------------------
# Through a run
# ---------------------------------------------------------------------------------------------------------


def test_day2_keeps_the_time_of_the_last_event_applied_to_each_deal(ws: Path) -> None:
    assert deal(ws, "DC-607").last_event_at == EV08_AT  # closed by EV-08
    assert deal(ws, "DC-609").last_event_at == EV09_AT  # opened by EV-09
    assert deal(ws, "DC-601").last_event_at == "2026-12-21T08:02:00+10:00"  # opened by EV-01 on Day 1
    assert deal(ws, "DC-606").last_event_at == "2026-12-21T08:40:00+10:00"  # the criteria request is a change too


def test_day3_events_older_than_day2_leave_dc607_lost_and_dc609_open(ws: Path, capsys: pytest.CaptureFixture[str]) -> None:
    before = queue_view(ws)
    capsys.readouterr()
    result = run(ws, "run3", D3, inbox(ws, "day3", EV40, EV41))
    out = capsys.readouterr().out

    assert result.exit_code == EXIT_WARNINGS  # as for any run with an alert
    lost, still_open = deal(ws, "DC-607"), deal(ws, "DC-609")
    assert (lost.status, lost.stage, lost.last_event_at) == (DEAL_CLOSED, "Lost", EV08_AT)
    assert (still_open.status, still_open.stage, still_open.last_event_at) == (DEAL_OPEN, "Sourcing", EV09_AT)
    assert queue_view(ws) == before  # no new note for DC-607, nothing of DC-609's withdrawn
    lines = decisions(result)
    assert event_lines(lines) == [LINE_41, LINE_40]  # in time order: 20 Dec, then 21 Dec
    assert event_lines(console_lines(out)) == [LINE_41, LINE_40]
    assert older_warnings(out) == [WARN_41, WARN_40]
    assert alert_details(ws) == [[LINE_41, LINE_40]]  # one alert, a line per event
    [page] = alert_pages(ws)
    assert WHAT.format(word="deal") in page
    assert "2 time(s): an event was older than the last event applied to or judged for its deal" in page  # both sides
    assert result.counts["events_conflict"] == 2 and result.counts["events_processed"] == 0
    assert not [line for line in lines if line.startswith(("[MATCH] DC-607", "[SKIP] DC-607", "[WITHDRAWN] DC-609"))]


def test_a_refused_event_is_judged_again_and_applies_once_its_time_is_corrected(
    ws: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run(ws, "run3", D3, inbox(ws, "day3", EV40, EV41))
    capsys.readouterr()
    again = run(ws, "run3b", D3, "data/day3")  # not marked processed: the same file gives the same lines
    assert again.exit_code == EXIT_WARNINGS and event_lines(decisions(again)) == [LINE_41, LINE_40]
    corrected = EV41.replace("2026-12-20T09:00+10:00", "2026-12-23T09:00+10:00")
    fixed = run(ws, "run4", D4, inbox(ws, "day4", corrected))
    assert fixed.exit_code == EXIT_OK
    assert event_lines(decisions(fixed)) == [CLOSE_41]
    closed = deal(ws, "DC-609")
    assert (closed.status, closed.last_event_at) == (DEAL_CLOSED, "2026-12-23T09:00:00+10:00")


def test_a_stale_and_a_corrected_copy_of_one_event_in_one_file_are_each_judged_on_their_own_time(
    ws: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    corrected = EV41.replace("2026-12-20T09:00+10:00", "2026-12-23T09:00+10:00")
    capsys.readouterr()
    result = run(ws, "run3", D3, inbox(ws, "day3", corrected, EV41))  # the corrected copy first in the file
    out = capsys.readouterr().out

    assert result.exit_code == EXIT_WARNINGS
    assert event_lines(decisions(result)) == [LINE_41, CLOSE_41]  # in time order: the stale copy (20 Dec) first
    assert older_warnings(out) == [WARN_41] and alert_details(ws) == [[LINE_41]]
    assert "the first one" not in out and alert_pages(ws, "event-conflict") == []  # no id conflict: the refused copy is no first
    assert (result.counts["events_conflict"], result.counts["events_processed"]) == (1, 1)
    closed = deal(ws, "DC-609")
    assert (closed.status, closed.last_event_at) == (DEAL_CLOSED, "2026-12-23T09:00:00+10:00")


@pytest.mark.parametrize("order", ["39000 then 37000", "37000 then 39000"])
def test_two_events_for_one_deal_at_the_same_instant_apply_in_file_order(ws: Path, order: str) -> None:
    first, second = order.split(" then ")
    # the same instant written two ways: 10:00 in Brisbane and midnight UTC
    rows = (row("EV-50", "2026-12-23T10:00+10:00", "DC-607", "Sourcing", "Sourcing", budget=first),
            row("EV-51", "2026-12-23T00:00Z", "DC-607", "Sourcing", "Sourcing", budget=second))  # fmt: skip
    result = run(ws, "run3", D3, inbox(ws, "day3", *rows))
    assert result.exit_code == EXIT_OK
    lines = event_lines(decisions(result))
    assert [line.split(":", 1)[0] for line in lines] == ["[PROCESS] DC-607 EV-50", "[PROCESS] DC-607 EV-51"]
    reopened = deal(ws, "DC-607")
    assert (reopened.status, reopened.criteria["budget"]) == (DEAL_OPEN, int(second))  # the later row in the file wins
    assert reopened.last_event_at == "2026-12-23T00:00:00+00:00"


def test_an_event_at_the_same_instant_as_the_last_one_applied_is_applied(ws: Path) -> None:
    same = row("EV-52", "2026-12-21T23:00:00Z", "DC-607", "Lost", "Sourcing")  # EV-08's instant, written in UTC
    result = run(ws, "run3", D3, inbox(ws, "day3", same))
    assert result.exit_code == EXIT_OK
    assert event_lines(decisions(result)) == ["[PROCESS] DC-607 EV-52: B2C to Sourcing: search reopened [rule: trigger]; salesman Daynan"]
    assert deal(ws, "DC-607").status == DEAL_OPEN and alert_details(ws) == []


def test_an_old_dated_event_for_a_deal_not_seen_before_is_applied(ws: Path) -> None:
    result = run(ws, "run3", D3, inbox(ws, "day3", row("EV-60", "2026-12-01T09:00+10:00", "DC-700", "New", "Sourcing")))
    assert result.exit_code == EXIT_OK
    assert event_lines(decisions(result)) == ["[PROCESS] DC-700 EV-60: B2C to Sourcing: search opened [rule: trigger]; salesman Daynan"]
    new = deal(ws, "DC-700")
    assert (new.status, new.last_event_at) == (DEAL_OPEN, "2026-12-01T09:00:00+10:00")


@pytest.mark.parametrize(("time", "refused"), [("2026-12-21T08:00+10:00", True), ("2026-12-21T08:20+10:00", False)])
def test_a_deal_seen_only_through_an_ignored_event_refuses_an_older_event(
    ws: Path, time: str, refused: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    # Day 1's EV-03 moved DC-603 to Conditional Pending at 08:15: ignored (not tracked), but judged, with its time kept
    capsys.readouterr()
    result = run(ws, "run3", D3, inbox(ws, "day3", row("EV-90", time, "DC-603", "Sourcing", "Sourcing")))
    out = capsys.readouterr().out
    [line] = event_lines(decisions(result))
    if refused:
        assert line == "[CONFLICT] DC-603 EV-90: " + OLDER.format(at="EV-03 at '2026-12-21T08:15:00+10:00'")
        assert result.exit_code == EXIT_WARNINGS and alert_details(ws) == [[line]]
        assert older_warnings(out) == ["WARN: event EV-90 is older than the last event judged for deal DC-603; it was not applied"]
        with Store(db(ws)) as store:  # no search: not tracked, and not marked processed
            assert store.get_request("DC-603") is None and store.get_processed("event", "EV-90") is None
        assert not [x for x in decisions(result) if x.startswith(("[MATCH] DC-603", "[SKIP] DC-603"))]
    else:
        assert line == OPEN_603
        assert result.exit_code == EXIT_OK and alert_details(ws) == []
        assert deal(ws, "DC-603").status == DEAL_OPEN


def test_a_state_that_kept_only_the_applied_times_uses_them_and_names_no_event(ws: Path) -> None:
    make_applied_time_state(db(ws))  # requests.last_event_at kept, no deal or time with each judged event
    rows = (EV40, row("EV-90", "2026-12-21T08:00+10:00", "DC-603", "Sourcing", "Sourcing"))
    result = run(ws, "run3", D3, inbox(ws, "day3", *rows))
    assert event_lines(decisions(result)) == [
        "[CONFLICT] DC-607 EV-40: " + OLDER.format(at=f"'{EV08_AT}'"),  # the time applied to DC-607, no event id kept
        OPEN_603,  # EV-03 was judged before its time was kept: not known, so taken as before
    ]
    assert deal(ws, "DC-603").status == DEAL_OPEN


@pytest.mark.parametrize(
    ("time", "outcome"),
    [
        ("2026-12-22T08:30+08:00", PROCESS),  # 10:30 in Brisbane: newer, although its text sorts before 09:00
        ("2026-12-22T12:00+14:00", CONFLICT),  # 08:00 in Brisbane: older, although its text sorts after 09:00
        ("2026-12-22T08:59", CONFLICT),  # no offset: the pack's timezone, so 08:59 in Brisbane
        ("22/12/2026 09:01", PROCESS),  # day first, no offset: 09:01 in Brisbane
        ("2026-12-22", CONFLICT),  # a date alone: midnight in Brisbane
    ],
)
def test_mixed_offsets_the_instant_decides_not_the_text(ws: Path, time: str, outcome: str) -> None:
    result = run(ws, "run3", D3, inbox(ws, "day3", row("EV-70", time, "DC-607", "Lost", "Sourcing")))
    [line] = event_lines(decisions(result))
    assert line.startswith(f"[{outcome}] DC-607 EV-70: ")
    if outcome == CONFLICT:
        assert line == "[CONFLICT] DC-607 EV-70: " + OLDER.format(at=f"EV-08 at '{EV08_AT}'")
        assert (result.exit_code, deal(ws, "DC-607").status) == (EXIT_WARNINGS, DEAL_CLOSED)
    else:
        assert (result.exit_code, deal(ws, "DC-607").status) == (EXIT_OK, DEAL_OPEN)


def test_a_redelivered_day1_event_on_day3_is_a_duplicate_with_no_time_alert(
    ws: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ignored = (row("EV-42", "2026-12-21T10:00+10:00", "DC-607", "Sourcing", "Won"),  # older, but the trigger ignores it
               row("EV-43", "2026-12-21T10:05+10:00", "DC-607", "New", "Sourcing", pipeline_name="Partnership"))  # fmt: skip
    capsys.readouterr()
    result = run(ws, "run3", D3, inbox(ws, "day3", EV07, *ignored, EV40))
    out = capsys.readouterr().out
    assert event_lines(decisions(result)) == [  # in time order: EV-40 (07:00) is the earliest
        LINE_40,
        "[DUPLICATE] DC-607 EV-07: already processed with the same content, so it is skipped [rule: events]",
        "[IGNORE] DC-607 EV-42: moved to Won; the deal is already closed [rule: trigger]",
        "[IGNORE] DC-607 EV-43: pipeline Partnership is not B2C [rule: trigger]",
    ]
    assert alert_details(ws) == [[LINE_40]] and older_warnings(out) == [WARN_40]  # EV-40 alone has a time alert
    assert result.counts["events_duplicate"] == 1 and result.counts["events_ignored"] == 2


def test_a_dry_run_of_the_day3_case_gives_the_same_lines_and_changes_nothing(
    ws: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = inbox(ws, "day3", EV40, EV41)
    real_ws = tmp_path / "real"
    shutil.copytree(ws, real_ws)
    before = checksum(ws)
    capsys.readouterr()
    dry = run(ws, "run3", D3, folder, dry_run=True)
    dry_out = capsys.readouterr().out
    real = run(real_ws, "run3", D3, folder)
    real_out = capsys.readouterr().out

    assert dry.exit_code == real.exit_code == EXIT_WARNINGS
    assert console_lines(dry_out) == console_lines(real_out)
    assert event_lines(console_lines(dry_out)) == [LINE_41, LINE_40]
    assert older_warnings(dry_out) == older_warnings(real_out) == [WARN_41, WARN_40]
    assert checksum(ws) == before  # the dry run changed nothing
    assert alert_details(ws) == [] and alert_details(real_ws) == [[LINE_41, LINE_40]]


def test_the_alert_names_the_request_in_the_packs_word(tmp_path: Path) -> None:
    made = write_alert("event_out_of_order", tmp_path / "a", run="run3", run_date=D3, message="m", words={"request": "booking"})
    assert WHAT.format(word="booking") in made.md_path.read_text(encoding="utf-8")
    plain = write_alert("event_out_of_order", tmp_path / "b", run="run3", run_date=D3, message="m")  # no pack: the engine's noun
    assert WHAT.format(word="request") in plain.md_path.read_text(encoding="utf-8")
    for spec in ALERT_KINDS.values():  # every noun a kind's text names in braces is one write_alert fills
        assert set(re.findall(r"\{([^}]*)\}", spec.what + spec.next_step)) <= {"request", "requests"}, spec.slug


def test_the_alerts_general_text_names_every_act_the_judged_side_refuses() -> None:
    """The text says a close is refused only by a newer event applied to it, and that an open, a reopen, an update or a
    criteria request is refused by any newer event judged for it (the criteria request was left out once), without
    saying "older than a newer event" over again."""
    spec = ALERT_KINDS["event_out_of_order"]
    close, judged = spec.what.split("; ", 1)
    assert "A close is refused only by a newer event applied to it" in close
    for act in ("an open", "a reopen", "an update", "a criteria request"):
        assert act in judged, act
    assert judged.endswith("by any newer event judged for it, applied or ignored.")
    assert "older than a newer" not in spec.what + spec.next_step


def test_the_second_pack_gets_its_own_word_in_the_line_and_the_alert(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    root = copy_inputs(tmp_path / "ws", source=REHEARSAL)
    pack = root / "config" / "pack.yaml"
    text = pack.read_text(encoding="utf-8")
    for old, new in (("  request: request ", "  request: tenancy "), ("  request_plural: requests ", "  request_plural: tenancies ")):
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    pack.write_text(text, encoding="utf-8")
    assert run(root, "run1").exit_code in (EXIT_OK, EXIT_WARNINGS)
    folder = root / "data" / "dayx"
    shutil.copytree(root / "data" / "day1", folder)
    events = folder / "tenant_events.csv"
    header = events.read_bytes().split(b"\n", 1)[0] + b"\n"
    events.write_bytes(header + b"EV-50,2026-12-20T09:00+10:00,Tenant,TR-101,Searching,Lost,Priya N.,Hannah,West End,2,1,700,1,,2027-01-15,\n")

    result = run(root, "run2", D2, "data/dayx")

    line = ("[CONFLICT] TR-101 EV-50: older than the last event applied to this tenancy (EV-01 at '2026-12-21T08:02:00+10:00'); "
            "not applied (alert) [rule: events]")  # a close  # fmt: skip
    assert result.exit_code == EXIT_WARNINGS and line in decisions(result)
    [page] = alert_pages(root)
    assert WHAT.format(word="tenancy") in page and "1 time(s): an event was older than the last event applied to its tenancy, so" in page


# ---------------------------------------------------------------------------------------------------------
# A state file made before this change
# ---------------------------------------------------------------------------------------------------------


def test_a_state_made_before_this_change_gives_the_baseline_run2(workspace: Path, after_day2: Path) -> None:
    assert run(workspace, "run1").exit_code == EXIT_OK
    approve_all(workspace)
    make_old_state(db(workspace))

    result = run(workspace, "run2", D2, "data/day2")

    control = after_day2 / "runs" / "2026-12-22-run2"  # the same runs, all with this code
    assert result.exit_code == EXIT_OK
    assert decisions(result) == (control / "decisions.log").read_text(encoding="utf-8").splitlines()
    assert queue_view(workspace) == queue_view(after_day2)
    assert columns(db(workspace)) == columns(db(after_day2))  # the column was added on open
    assert deal(workspace, "DC-607").last_event_at == EV08_AT  # kept from the first event applied after it
    assert deal(workspace, "DC-601").last_event_at is None  # stored before: no time known
    # a deal with no stored time is handled as before; one with a time refuses an older event
    rows = (row("EV-80", "2026-12-20T09:00+10:00", "DC-601", "Sourcing", "Sourcing", budget="38000"), EV40)
    day3 = run(workspace, "run3", D3, inbox(workspace, "day3", *rows))
    assert event_lines(decisions(day3)) == [
        "[PROCESS] DC-601 EV-80: already searching; criteria re-read from this event [rule: trigger]; salesman Daynan",
        LINE_40,
    ]


def test_an_older_state_file_gets_the_column_on_open_and_keeps_its_rows(tmp_path: Path) -> None:
    path = tmp_path / "state" / "drivecars.db"
    with Store(path) as store:
        store.insert_request(RequestRow(request_id="DC-601", status=DEAL_OPEN, owner="Jack"))
    fresh = columns(path)
    make_old_state(path)
    with Store(path) as store:
        old = store.get_request("DC-601")
        assert old is not None and (old.owner, old.last_event_at) == ("Jack", None)
        store.update_request("DC-601", last_event_at=EV08_AT)
    with Store(path) as reopened:  # a second open adds nothing
        stored = reopened.get_request("DC-601")
        assert stored is not None and stored.last_event_at == EV08_AT
    assert columns(path) == fresh and fresh[-1] == "last_event_at"


@pytest.mark.parametrize(("sql", "message"), [pytest.param(sql, message, id=name) for name, sql, message in ATTACKS])
def test_the_guards_hold_on_an_upgraded_state_file_through_a_plain_connection(tmp_path: Path, sql: str, message: str) -> None:
    path = tmp_path / "state" / "drivecars.db"
    with Store(path):
        pass
    make_old_state(path)
    with Store(path) as store:  # the upgrade on open
        _attack_seed(store)
        before = store.state_checksum()
    conn = sqlite3.connect(path, isolation_level=None)  # a fresh plain connection: no pragmas
    try:
        installed = dict(conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'trigger'").fetchall())
        assert installed == {guard.name: guard.sql for guard in GUARD_TRIGGERS}
        with pytest.raises(sqlite3.IntegrityError, match=message):
            conn.execute(sql)
    finally:
        conn.close()
    with Store(path) as store:
        assert store.state_checksum() == before
