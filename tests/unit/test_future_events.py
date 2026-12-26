"""An event dated after the run's date is held.

The time checks (an older event never undoes a newer one, ``test_event_order.py``; an ignored event is judged again
after a trigger change, ``test_rejudge_events.py``) count the time of every event a run judges. So one event dated
ahead by mistake (a year typo: 2027-12-21 for 2026-12-21) was applied or ignored, kept, and then refused the deal's
real events until that date came: the only way out was editing the database or ``reset --yes``. Now an event whose
time falls after the end of the run's date (the date the stale check counts from), in the pack's timezone, is held:
it is not applied, the trigger never judges it, it is not marked processed and no later time check counts it. Its line
is a CONFLICT that shows its time and says that a run dated on or after its date judges it when its file carries the
event again (that run may apply it, ignore it or refuse it as older); the run writes an event-after-run-date alert (a
line per held event, never cut short) and a WARN line, so it exits 10.

The check runs right after the duplicate check (a redelivered event is a DUPLICATE, and an id that came again with
other content a conflict, whatever its time), on the instant the events reader gives (the pack's timezone for a time
with no offset, a date alone at midnight). The day ends at midnight in the pack's timezone: 23:59 is the run's date,
00:00 the next day. An event stored before this check with a date after its run's (applied or ignored) stays as it is.

Every run here is on the fake backend. The names are the fictional pack's.
"""

from __future__ import annotations

import dataclasses
import json
import shutil
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from _inputs import copy_inputs
from drivecars import alerts, pipeline
from drivecars import rules as engine
from drivecars.alerts import ALERT_KINDS, TEXT_LIMIT, safe_text, write_alert
from drivecars.exitcodes import EXIT_OK, EXIT_WARNINGS
from drivecars.parse import parse_datetime
from drivecars.rules import (
    CONFLICT,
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
from drivecars.store import Store
from test_event_order import (
    REHEARSAL,
    approve_all,
    checksum,
    console_lines,
    db,
    deal,
    decisions,
    event_lines,
    inbox,
    queue_view,
    row,
    run,
)
from test_rejudge_events import AGAIN, EV68_ROW, day1_with, later_inbox, set_pipelines
from test_rules import BRISBANE, event, policy

D1, D2, D3, D30 = "2026-12-21", "2026-12-22", "2026-12-23", "2026-12-30"
RUN2 = date(2026, 12, 22)
SLUG = "event-after-run-date"
HELD = ("dated {at}, after this run's date ({run}): held, not applied (alert); a run dated on or after {day} judges it "
        "when its file carries the event again [rule: events]")  # fmt: skip
WARN = "WARN: event {ev} for {word} {deal} is dated after this run's date ({run}); it was held, not applied"
WHAT = "An event is dated after this run's date, so it was held: it was not applied or recorded, and its {word} was not changed."
MESSAGE = "an event was dated after this run's date, so it was held and its {word} was not changed"
# The planner's example: the brief's Run 2 plus an event closing DC-603, dated 2026-12-30. DC-603 is not tracked (Day 1's
# EV-03 moved it to Conditional Pending, ignored), so on or after that date the trigger judges it and ignores it; EV-92
# closes DC-601, which Day 1 opened, so on or after that date it closes the deal.
EV91 = "EV-91,2026-12-30T10:00+10:00,B2C,DC-603,Sourcing,Lost,Noah P.,Caleb,Hyundai,Tucson,,2019,,90000,32000,\n"
EV92 = "EV-92,2026-12-30T10:00+10:00,B2C,DC-601,Sourcing,Lost,Amelia R.,Jack,Toyota,RAV4,hybrid,2019,2022,90000,38000,\n"
HELD_91 = "[CONFLICT] DC-603 EV-91: " + HELD.format(at="'2026-12-30T10:00:00+10:00'", run=D2, day=D30)
HELD_92 = "[CONFLICT] DC-601 EV-92: " + HELD.format(at="'2026-12-30T10:00:00+10:00'", run=D2, day=D30)
IGNORED_91 = "[IGNORE] DC-603 EV-91: moved to Lost, not Sourcing; not tracked, so nothing to stop or withdraw [rule: trigger]"
CLOSED_92 = "[PROCESS] DC-601 EV-92: moved to Lost, out of Sourcing: search stopped, unsent enquiries withdrawn [rule: trigger]"
EV01_AT = "2026-12-21T08:02:00+10:00"  # DC-601's last event applied after Day 1 (EV-01 opened it)
UPDATED_601 = "[PROCESS] DC-601 EV-95: already searching; criteria re-read from this event [rule: trigger]; salesman Daynan"


# ---------------------------------------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------------------------------------


def day2_with(ws: Path, name: str, *rows: str) -> str:
    """The brief's Day 2 folder (replies and changes included) with these event rows added at the end."""
    return day1_with(ws, name, *rows, day="day2")


def held_warnings(out: str) -> list[str]:
    return [line for line in out.splitlines() if line.startswith("WARN: ") and "is dated after this run's date" in line]


def alert_details(ws: Path, slug: str = SLUG) -> list[list[str]]:
    folder = ws / "alerts"
    found = sorted(folder.glob(f"*-{slug}.json")) if folder.is_dir() else []
    return [json.loads(path.read_text(encoding="ascii"))["details"] for path in found]


def alert_pages(ws: Path, slug: str = SLUG) -> list[str]:
    folder = ws / "alerts"
    return [path.read_text(encoding="utf-8") for path in sorted(folder.glob(f"*-{slug}.md"))] if folder.is_dir() else []


def processed(ws: Path, key: str) -> Any:
    with Store(db(ws)) as store:
        return store.get_processed("event", key)


def request(ws: Path, request_id: str) -> Any:
    with Store(db(ws)) as store:
        return store.get_request(request_id)


def without_the_guard(mp: pytest.MonkeyPatch) -> None:
    """The code before this change: every event judged with no run date, so none is held (a state it made)."""
    real = engine.triage_event
    mp.setattr(pipeline, "triage_event", lambda *args, run_date=None, **kw: real(*args, **kw))


@pytest.fixture(scope="module")
def after_day1(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The brief's Run 1 and every Day 1 draft approved: made once, copied by each test (``ws``)."""
    base = tmp_path_factory.mktemp("after_day1_approved") / "ws"
    copy_inputs(base)
    with pytest.MonkeyPatch.context() as mp:
        mp.delenv("ANTHROPIC_API_KEY", raising=False)
        assert run(base, "run1").exit_code == EXIT_OK
        approve_all(base)
    return base


@pytest.fixture
def ws(after_day1: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    dest = tmp_path / "ws"
    shutil.copytree(after_day1, dest)
    return dest


# ---------------------------------------------------------------------------------------------------------
# The event decision
# ---------------------------------------------------------------------------------------------------------

AHEAD = datetime(2026, 12, 30, 10, 0, tzinfo=BRISBANE)


def at(moment: datetime, ev: Any) -> Any:
    return dataclasses.replace(ev, time=moment)


def test_an_event_dated_after_the_run_date_is_held_before_the_trigger_judges_it() -> None:
    cases = [
        (at(AHEAD, event("EV-91", "DC-603", "Lost")), None),  # a close of a deal not tracked: the trigger would ignore it
        (at(AHEAD, event("EV-92", "DC-601", "Lost")), DealState(DEAL_OPEN)),  # a close
        (at(AHEAD, event("EV-93", "DC-700")), None),  # an open
        (at(AHEAD, event("EV-94", "DC-700", pipeline="Partnership")), None),  # another pipeline: the trigger would ignore it
        (at(AHEAD, event("EV-95", "DC-607")), DealState(DEAL_CLOSED)),  # a reopen
    ]
    for ev, state in cases:
        d = triage_event(ev, state, policy(), run_date=RUN2)
        assert (d.outcome, d.action, d.request, d.older_than, d.after_run_date) == (CONFLICT, NOTHING, None, None, RUN2)
        held = HELD.format(at="'2026-12-30T10:00:00+10:00'", run=D2, day=D30)
        assert d.line == f"[CONFLICT] {ev.request_id} {ev.event_id}: {held}"
        assert d.decision.rule_ids == ("events",)
        assert triage_event(ev, state, policy(), run_date=AHEAD.date()).after_run_date is None  # a run on that date


@pytest.mark.parametrize(
    ("text", "held_day"),
    [
        ("2026-12-22T23:59", None),  # the last minute of the run's date, pack time
        ("2026-12-22T23:59:59.999999", None),
        ("2026-12-23T00:00", D3),  # the first instant of the next day, pack time
        ("2026-12-22T14:30Z", D3),  # still the 22nd in UTC, but 00:30 on the 23rd in Brisbane
        ("2026-12-23T01:00+14:00", None),  # the 23rd where it was written, but 21:00 on the 22nd in Brisbane
        ("2026-12-23", D3),  # a date alone: midnight, pack time
        ("23/12/2026", D3),  # day first, a date alone
        ("2027-12-21T09:00+10:00", "2027-12-21"),  # a year typo
    ],
)
def test_the_day_ends_at_midnight_in_the_packs_timezone(text: str, held_day: str | None) -> None:
    moment = parse_datetime(text, BRISBANE)  # as the events reader reads the time
    assert moment is not None
    d = triage_event(at(moment, event("EV-95", "DC-700")), None, policy(), run_date=RUN2)
    if held_day is None:
        assert (d.outcome, d.action, d.after_run_date) == (PROCESS, OPEN, None)
    else:
        assert (d.outcome, d.after_run_date) == (CONFLICT, RUN2)
        assert d.line == "[CONFLICT] DC-700 EV-95: " + HELD.format(at=repr(moment.isoformat()), run=D2, day=held_day)


def test_a_duplicate_and_an_id_conflict_come_before_the_date_check() -> None:
    ev = at(AHEAD, event("EV-91", "DC-603", "Lost"))
    same = triage_event(ev, None, policy(), seen_payload=ev.payload_hash, run_date=RUN2)
    assert (same.outcome, same.after_run_date) == (DUPLICATE, None)
    other = triage_event(ev, None, policy(), seen_payload="another payload", run_date=RUN2)
    assert (other.outcome, other.after_run_date) == (CONFLICT, None) and "the first one wins" in other.line


def test_the_date_check_comes_before_the_time_check() -> None:
    ev = at(AHEAD, event("EV-95", "DC-607"))
    newer = engine.JudgedEvent(AHEAD + timedelta(days=400), "EV-68")  # an older event would be refused by it
    d = triage_event(ev, DealState(DEAL_CLOSED, last_event_at=newer.at), policy(), last_judged=newer, run_date=RUN2)
    assert (d.outcome, d.older_than, d.after_run_date) == (CONFLICT, None, RUN2) and "older than" not in d.line


def test_an_event_judged_again_says_so_first_then_is_held() -> None:
    ev = at(AHEAD, event("EV-94", "DC-700", pipeline="Partnership"))
    d = triage_event(ev, None, policy(), judged_again="changed", run_date=RUN2)
    assert d.line == ("[CONFLICT] DC-700 EV-94: " + AGAIN
                      + HELD.format(at="'2026-12-30T10:00:00+10:00'", run=D2, day=D30))  # fmt: skip


def test_a_time_at_the_edge_of_the_calendar_is_held_without_an_error() -> None:
    edge = datetime(9999, 12, 31, 23, 0, tzinfo=UTC)  # 10000-01-01 in Brisbane: no such date
    d = triage_event(at(edge, event("EV-95", "DC-700")), None, policy(), run_date=RUN2)
    assert (d.outcome, d.after_run_date) == (CONFLICT, RUN2)
    assert d.line.endswith("a run dated on or after 9999-12-31 judges it when its file carries the event again [rule: events]")
    last = triage_event(at(edge, event("EV-95", "DC-700")), None, policy(), run_date=date.max)
    assert (last.outcome, last.after_run_date) == (PROCESS, None)  # nothing is after the last day


# ---------------------------------------------------------------------------------------------------------
# Through a run
# ---------------------------------------------------------------------------------------------------------


def test_run2_with_an_event_dated_30_dec_holds_it_and_a_run_on_that_date_judges_it(
    ws: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    control = tmp_path / "control"
    shutil.copytree(ws, control)
    plain = run(control, "run2", D2, "data/day2")
    folder = day2_with(ws, "day2x", EV91)
    capsys.readouterr()
    result = run(ws, "run2", D2, folder)
    out = capsys.readouterr().out

    assert (plain.exit_code, result.exit_code) == (EXIT_OK, EXIT_WARNINGS)
    lines = decisions(result)
    assert HELD_91 in lines and [line for line in lines if line != HELD_91] == decisions(plain)  # the rest as the brief's
    assert event_lines(console_lines(out))[-1] == HELD_91  # in time order: last
    assert held_warnings(out) == [WARN.format(ev="EV-91", word="deal", deal="DC-603", run=D2)]
    assert "events: 2 processed, 0 ignored, 0 duplicate, 1 conflicting" in out
    assert (result.counts["events_conflict"], result.counts["events_processed"]) == (1, 2)
    assert alert_details(ws) == [[HELD_91]]  # one alert, a line per held event
    [page] = alert_pages(ws)
    assert WHAT.format(word="deal") in page and "1 time(s): " + MESSAGE.format(word="deal") in page
    assert request(ws, "DC-603") is None and processed(ws, "EV-91") is None  # unchanged, and nothing stored for it
    assert queue_view(ws) == queue_view(control)

    later = run(ws, "run30", D30, folder)  # the same file, on the event's own date

    assert IGNORED_91 in decisions(later) and HELD_91 not in decisions(later)
    assert processed(ws, "EV-91").outcome == IGNORE and request(ws, "DC-603") is None
    assert alert_details(ws) == [[HELD_91]]  # no second alert


def test_a_held_close_of_a_tracked_deal_closes_it_on_a_run_dated_that_day(ws: Path) -> None:
    folder = day2_with(ws, "day2x", EV92)
    result = run(ws, "run2", D2, folder)
    assert result.exit_code == EXIT_WARNINGS and HELD_92 in decisions(result)
    kept = deal(ws, "DC-601")
    assert (kept.status, kept.stage, kept.last_event_at) == (DEAL_OPEN, "Sourcing", EV01_AT)
    assert [line for line in decisions(result) if line.startswith("[RANKED] DC-601")]  # it was searched as usual
    assert processed(ws, "EV-92") is None

    later = run(ws, "run30", D30, folder)

    assert CLOSED_92 in decisions(later)
    closed = deal(ws, "DC-601")
    assert (closed.status, closed.stage, closed.last_event_at) == (DEAL_CLOSED, "Lost", "2026-12-30T10:00:00+10:00")


@pytest.mark.parametrize(
    ("time", "shown", "held_day"),
    [
        ("2026-12-22T23:59", None, None),  # pack time, the run's date: applied
        ("2026-12-23T00:00", "2026-12-23T00:00:00+10:00", D3),  # pack time, the next day: held
        ("2026-12-22T14:30Z", "2026-12-22T14:30:00+00:00", D3),  # the 22nd in UTC, the 23rd in Brisbane: held
        ("2026-12-23T01:00+14:00", None, None),  # the 23rd where written, the 22nd in Brisbane: applied
        ("2026-12-23", "2026-12-23T00:00:00+10:00", D3),  # a date alone: held
        ("2027-12-21T09:00+10:00", "2027-12-21T09:00:00+10:00", "2027-12-21"),  # a year typo: held
    ],
)
def test_on_the_22_dec_run_the_boundaries_are_read_as_the_events_reader_reads_times(
    ws: Path, time: str, shown: str | None, held_day: str | None, capsys: pytest.CaptureFixture[str]
) -> None:
    before = deal(ws, "DC-601")
    capsys.readouterr()
    result = run(ws, "run2", D2, inbox(ws, "day2x", row("EV-95", time, "DC-601", "Sourcing", "Sourcing")))
    out = capsys.readouterr().out
    [line] = event_lines(decisions(result))
    if held_day is None:
        assert line == UPDATED_601
        assert result.exit_code == EXIT_OK and alert_details(ws) == [] and held_warnings(out) == []
        assert processed(ws, "EV-95") is not None
    else:
        assert line == "[CONFLICT] DC-601 EV-95: " + HELD.format(at=f"'{shown}'", run=D2, day=held_day)
        assert result.exit_code == EXIT_WARNINGS and alert_details(ws) == [[line]]
        assert held_warnings(out) == [WARN.format(ev="EV-95", word="deal", deal="DC-601", run=D2)]
        assert deal(ws, "DC-601") == before and processed(ws, "EV-95") is None


def test_a_held_event_the_trigger_would_ignore_is_not_stored_so_a_later_open_is_not_refused(ws: Path) -> None:
    other = "EV-96,2027-12-21T10:00+10:00,Partnership,DC-700,New,Sourcing,Grace H.,Daynan,Mazda,CX-5,,2019,,80000,30000,\n"
    first = run(ws, "run2", D2, inbox(ws, "day2x", other))
    assert event_lines(decisions(first)) == [
        "[CONFLICT] DC-700 EV-96: " + HELD.format(at="'2027-12-21T10:00:00+10:00'", run=D2, day="2027-12-21")
    ]
    assert processed(ws, "EV-96") is None and request(ws, "DC-700") is None

    opened = run(ws, "run3", D3, inbox(ws, "day3", row("EV-97", "2026-12-23T09:00+10:00", "DC-700", "New", "Sourcing")))

    assert opened.exit_code == EXIT_OK
    assert event_lines(decisions(opened)) == [
        "[PROCESS] DC-700 EV-97: B2C to Sourcing: search opened [rule: trigger]; salesman Daynan"
    ]
    assert deal(ws, "DC-700").status == DEAL_OPEN


def test_a_year_typo_no_longer_blocks_the_deals_real_events(ws: Path, capsys: pytest.CaptureFixture[str]) -> None:
    typo = row("EV-98", "2027-12-22T09:00+10:00", "DC-601", "Sourcing", "Sourcing")  # meant 2026-12-22
    first = run(ws, "run2", D2, inbox(ws, "day2x", typo))
    assert first.exit_code == EXIT_WARNINGS and event_lines(decisions(first))[0].startswith("[CONFLICT] DC-601 EV-98: dated ")
    corrected = row("EV-98", "2026-12-22T10:00+10:00", "DC-601", "Sourcing", "Sourcing")
    lost = row("EV-99", "2026-12-23T09:00+10:00", "DC-601", "Sourcing", "Lost")
    capsys.readouterr()

    later = run(ws, "run3", D3, inbox(ws, "day3", corrected, lost))
    out = capsys.readouterr().out

    assert event_lines(decisions(later)) == [
        "[PROCESS] DC-601 EV-98: already searching; criteria re-read from this event [rule: trigger]; salesman Daynan",
        "[PROCESS] DC-601 EV-99: moved to Lost, out of Sourcing: search stopped, unsent enquiries withdrawn [rule: trigger]",
    ]
    assert "the first one" not in out and alert_details(ws, "event-conflict") == []  # the held copy was never the first
    closed = deal(ws, "DC-601")
    assert (closed.status, closed.last_event_at) == (DEAL_CLOSED, "2026-12-23T09:00:00+10:00")


def test_a_future_dated_other_pipeline_event_is_held_and_the_deals_reopening_is_not_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    root = tmp_path / "fresh"
    copy_inputs(root)
    first = run(root, "run1", inbox=day1_with(root, "day1x", EV68_ROW))  # a typo: 2027
    held = "[CONFLICT] DC-607 EV-68: " + HELD.format(at="'2027-12-21T10:00:00+10:00'", run=D1, day="2027-12-21")
    assert held in event_lines(decisions(first)) and processed(root, "EV-68") is None
    approve_all(root)
    assert run(root, "run2", D2, "data/day2").exit_code == EXIT_OK  # EV-08 closes DC-607
    reopen = "EV-73,2026-12-23T09:00+10:00,B2C,DC-607,Lost,Sourcing,Grace H.,Daynan,Mazda,CX-5,,2019,,80000,30000,\n"

    third = run(root, "run3", D3, later_inbox(root, "day3", reopen))

    assert third.exit_code == EXIT_OK
    assert event_lines(decisions(third)) == [
        "[PROCESS] DC-607 EV-73: B2C to Sourcing: search reopened [rule: trigger]; salesman Daynan"
    ]
    assert deal(root, "DC-607").status == DEAL_OPEN


def test_the_same_held_event_twice_in_one_file_is_held_twice_never_a_duplicate(ws: Path) -> None:
    typo = row("EV-98", "2027-12-22T09:00+10:00", "DC-601", "Sourcing", "Sourcing")
    result = run(ws, "run2", D2, inbox(ws, "day2x", typo, typo))
    line = "[CONFLICT] DC-601 EV-98: " + HELD.format(at="'2027-12-22T09:00:00+10:00'", run=D2, day="2027-12-22")
    assert event_lines(decisions(result)) == [line, line]
    assert alert_details(ws) == [[line, line]] and result.counts["events_conflict"] == 2


def test_a_dry_run_of_run2_with_the_held_event_gives_the_same_lines_and_changes_nothing(
    ws: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = day2_with(ws, "day2x", EV91)
    real_ws = tmp_path / "real"
    shutil.copytree(ws, real_ws)
    before = checksum(ws)
    capsys.readouterr()
    dry = run(ws, "run2", D2, folder, dry_run=True)
    dry_out = capsys.readouterr().out
    real = run(real_ws, "run2", D2, folder)
    real_out = capsys.readouterr().out

    assert dry.exit_code == real.exit_code == EXIT_WARNINGS
    assert console_lines(dry_out) == console_lines(real_out) and HELD_91 in console_lines(dry_out)
    assert held_warnings(dry_out) == held_warnings(real_out) == [WARN.format(ev="EV-91", word="deal", deal="DC-603", run=D2)]
    assert checksum(ws) == before  # the dry run changed nothing
    assert alert_details(ws) == [] and alert_details(real_ws) == [[HELD_91]]


# ---------------------------------------------------------------------------------------------------------
# Events stored before this check
# ---------------------------------------------------------------------------------------------------------


def test_an_applied_event_stored_before_this_check_with_a_later_date_stays_as_it_is(ws: Path) -> None:
    typo = row("EV-98", "2027-12-22T09:00+10:00", "DC-601", "Sourcing", "Sourcing")
    with pytest.MonkeyPatch.context() as mp:
        without_the_guard(mp)
        first = run(ws, "run2", D2, inbox(ws, "day2x", typo))
    assert UPDATED_601.replace("EV-95", "EV-98") in decisions(first)
    assert deal(ws, "DC-601").last_event_at == "2027-12-22T09:00:00+10:00"
    lost = row("EV-99", "2026-12-23T09:00+10:00", "DC-601", "Sourcing", "Lost")

    later = run(ws, "run3", D3, inbox(ws, "day3", typo, lost))

    assert event_lines(decisions(later)) == [  # its time still counts: the real Lost is refused, as before
        "[CONFLICT] DC-601 EV-99: older than the last event applied to this deal (EV-98 at '2027-12-22T09:00:00+10:00'); "
        "not applied (alert) [rule: events]",
        "[DUPLICATE] DC-601 EV-98: already processed with the same content, so it is skipped [rule: events]",
    ]
    assert deal(ws, "DC-601").last_event_at == "2027-12-22T09:00:00+10:00" and processed(ws, "EV-98").outcome == PROCESS


def test_an_ignored_event_stored_before_this_check_with_a_later_date_stays_as_it_is(ws: Path) -> None:
    other = "EV-96,2027-12-21T10:00+10:00,Partnership,DC-700,New,Sourcing,Grace H.,Daynan,Mazda,CX-5,,2019,,80000,30000,\n"
    folder = inbox(ws, "day2x", other)
    with pytest.MonkeyPatch.context() as mp:
        without_the_guard(mp)
        assert "[IGNORE] DC-700 EV-96: pipeline Partnership is not B2C [rule: trigger]" in decisions(run(ws, "run2", D2, folder))
    stored = processed(ws, "EV-96")
    assert (stored.outcome, stored.event_at) == (IGNORE, "2027-12-21T10:00:00+10:00")

    again = run(ws, "run2b", D2, folder)  # the same rules: a duplicate, as before
    assert event_lines(decisions(again)) == [
        "[DUPLICATE] DC-700 EV-96: already processed with the same content, so it is skipped [rule: events]"
    ]
    set_pipelines(ws, "[B2C, Partnership]")
    rejudged = run(ws, "run3", D3, folder)  # judged again under the new rules: held now, and its row left as it was

    held = "[CONFLICT] DC-700 EV-96: " + AGAIN + HELD.format(at="'2027-12-21T10:00:00+10:00'", run=D3, day="2027-12-21")
    assert rejudged.exit_code == EXIT_WARNINGS and event_lines(decisions(rejudged)) == [held]
    assert processed(ws, "EV-96") == stored and request(ws, "DC-700") is None


# ---------------------------------------------------------------------------------------------------------
# Pack words
# ---------------------------------------------------------------------------------------------------------


def test_the_alert_names_the_request_in_the_packs_word(tmp_path: Path) -> None:
    assert ALERT_KINDS["event_after_run_date"].slug == SLUG
    made = write_alert("event_after_run_date", tmp_path / "a", run="run2", run_date=D2, message="m", words={"request": "booking"})
    assert WHAT.format(word="booking") in made.md_path.read_text(encoding="utf-8")
    plain = write_alert("event_after_run_date", tmp_path / "b", run="run2", run_date=D2, message="m")
    assert WHAT.format(word="request") in plain.md_path.read_text(encoding="utf-8")


def test_the_second_pack_gets_its_own_word_in_the_line_the_warning_and_the_alert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    root = copy_inputs(tmp_path / "ws", source=REHEARSAL)
    pack = root / "config" / "pack.yaml"
    text = pack.read_text(encoding="utf-8")
    for old, new in (
        ("  request: request ", "  request: tenancy "),
        ("  request_plural: requests ", "  request_plural: tenancies "),
    ):
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    pack.write_text(text, encoding="utf-8")
    folder = root / "data" / "dayx"
    shutil.copytree(root / "data" / "day1", folder)
    events = folder / "tenant_events.csv"
    raw = events.read_bytes()
    assert raw.endswith(b"\n")
    events.write_bytes(
        raw + b"EV-50,2026-12-22T09:00+10:00,Tenant,TR-101,Searching,Lost,Priya N.,Hannah,West End,2,1,700,1,,2027-01-15,\n"
    )
    capsys.readouterr()

    result = run(root, "run1", D1, "data/dayx")
    out = capsys.readouterr().out

    line = "[CONFLICT] TR-101 EV-50: " + HELD.format(at="'2026-12-22T09:00:00+10:00'", run=D1, day=D2)
    assert result.exit_code == EXIT_WARNINGS and line in decisions(result)
    assert held_warnings(out) == [WARN.format(ev="EV-50", word="tenancy", deal="TR-101", run=D1)]
    [page] = alert_pages(root)
    assert WHAT.format(word="tenancy") in page and "1 time(s): " + MESSAGE.format(word="tenancy") in page
    assert request(root, "TR-101").status == DEAL_OPEN  # opened by EV-01 in the same run, and not closed


# ---------------------------------------------------------------------------------------------------------
# The alert keeps each event line whole
# ---------------------------------------------------------------------------------------------------------

# Ids at the length a line shows them (``show_value`` cuts a value at 60 characters), with a colon, so each is quoted:
# 62 characters in the line. The end of a held line says when the event is judged, so the alert must not cut it.
LONG_DEAL = "DC:" + "6" * 57
LONG_EVENTS = ("EV:" + "A" * 57, "EV:" + "B" * 57)
LONGEST_TIME = datetime(9999, 12, 31, 23, 59, 59, 999999, tzinfo=timezone(-timedelta(hours=23, minutes=59, seconds=59, microseconds=999999)))  # fmt: skip


def long_policy() -> engine.Policy:
    """The fictional pack with a 40-character label for the events rule and a 40-character word for a request (the
    longest a label and a business word may be)."""
    pol = policy()
    vocabulary = pol.pack.vocabulary.model_copy(update={"request": "r" * 40})
    pack = pol.pack.model_copy(update={"labels": {**pol.pack.labels, "events": "E" * 40}, "vocabulary": vocabulary})
    return dataclasses.replace(pol, pack=pack)


def test_the_longest_held_and_older_lines_fit_the_event_alert_detail_limit() -> None:
    pol = long_policy()
    ahead = at(LONGEST_TIME, event(LONG_EVENTS[0], LONG_DEAL))
    held = triage_event(ahead, None, pol, judged_again="unknown", run_date=RUN2)  # the longer judged-again reason
    last = engine.JudgedEvent(LONGEST_TIME, LONG_EVENTS[1])
    older = triage_event(at(LONGEST_TIME - timedelta(microseconds=1), event(LONG_EVENTS[0], LONG_DEAL)), None, pol,
                         judged_again="unknown", last_judged=last)  # fmt: skip
    assert held.after_run_date == RUN2 and older.older_than == LONGEST_TIME
    for line in (held.line, older.line):
        assert f"'{LONG_DEAL}'" in line and line.endswith(f"[rule: {'E' * 40}]"), line
        assert len(line) > TEXT_LIMIT  # the cut every other alert detail gets would lose the end
        limit = alerts.EVENT_DETAIL_LIMIT  # the cut for these two kinds
        assert len(line) <= limit and safe_text(line, limit) == line, len(line)


def test_a_held_event_judged_again_with_long_ids_keeps_its_whole_line_in_the_alert(ws: Path) -> None:
    ahead = row(LONG_EVENTS[0], "2027-12-21T10:00+10:00", LONG_DEAL, "New", "Sourcing", pipeline_name="Partnership")
    folder = inbox(ws, "day2x", ahead)
    with pytest.MonkeyPatch.context() as mp:
        without_the_guard(mp)  # ignored and kept, as before this check
        run(ws, "run2", D2, folder)
    set_pipelines(ws, "[B2C, Partnership]")

    result = run(ws, "run3", D3, folder)

    [line] = event_lines(decisions(result))
    assert line == (f"[CONFLICT] '{LONG_DEAL}' '{LONG_EVENTS[0]}': " + AGAIN
                    + HELD.format(at="'2027-12-21T10:00:00+10:00'", run=D3, day="2027-12-21"))  # fmt: skip
    assert len(line) > TEXT_LIMIT and alert_details(ws) == [[line]]  # whole: it still says when it is judged


def test_an_older_event_judged_again_with_long_ids_keeps_its_whole_line_in_the_alert(ws: Path) -> None:
    first, second = LONG_EVENTS
    rows = (row(first, "2026-12-22T09:00+10:00", LONG_DEAL, "New", "Sourcing", pipeline_name="Partnership"),
            row(second, "2026-12-22T10:00+10:00", LONG_DEAL, "Sourcing", "Conditional Pending", pipeline_name="Partnership"))  # fmt: skip
    folder = inbox(ws, "day2x", *rows)
    run(ws, "run2", D2, folder)  # both ignored: another pipeline
    set_pipelines(ws, "[B2C, Partnership]")

    result = run(ws, "run2b", D2, folder)

    line = (f"[CONFLICT] '{LONG_DEAL}' '{first}': " + AGAIN + f"older than the last event judged for this deal ('{second}' "
            "at '2026-12-22T10:00:00+10:00'); not applied (alert) [rule: events]")  # fmt: skip
    assert line in event_lines(decisions(result))
    assert len(line) > TEXT_LIMIT and alert_details(ws, "event-out-of-order") == [[line]]
