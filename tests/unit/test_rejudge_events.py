"""Events the trigger ignored are judged again after a trigger change.

An event the trigger ignores (another pipeline, another stage, nothing done) is still recorded as processed, so before
this change the same event came back as a DUPLICATE for ever: after a live rule change (Stage 2 edits the rules and
reruns the same data) it was never judged under the new rules. Now an ignored event is recorded with a hash of the
trigger rules it was judged under (``rules.trigger_hash``: the pipelines and stages as the engine compares them, as sets
of trimmed, case-folded names, and close_on_other_stage). The same event again (same id and content):

* acted on before: a DUPLICATE, as before;
* only ignored, under other trigger rules: judged again under today's, through every check a new event meets (the
  older-event check included), with a line that says so first; still ignored, it gets the new hash;
* only ignored, under the same trigger rules: a DUPLICATE, as before.

An event recorded before this change has no outcome kept with it: the run that recorded it says in its decision lines
whether it was ignored, and one it ignored is judged again the next time it is read (the line says the rules it was
ignored under are not known). With those lines gone from the state, it stays a DUPLICATE.

A re-judged event meets the older-event check (``test_event_order``) as a new one does: an open, a reopen or an update
against the newest other event judged for its deal, applied or ignored, so an ignored event acted on after a rule
change can never overtake a newer one, such as Day 2's Lost; a close only against the events applied to it, so a
newer ignored event (even one dated a year ahead) never keeps a deal open. Every run here is on the fake backend. The
names are the fictional pack's.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from _inputs import copy_inputs
from drivecars import pipeline
from drivecars import rules as engine
from drivecars.config import load_config
from drivecars.exitcodes import EXIT_OK, EXIT_WARNINGS
from drivecars.queue import ALL, ApprovalPolicy, approve
from drivecars.rules import DEAL_CLOSED, IGNORE, PROCESS, Policy, triage_event
from drivecars.store import GUARD_TRIGGERS, Store
from test_rules import event, policy, with_rules
from test_store import ATTACKS, _attack_seed

D1, D2, D3 = "2026-12-21", "2026-12-22", "2026-12-23"
SKILL = Path("skills") / "drive-cars" / "SKILL.md"
B2C_ONLY = "  pipelines: [B2C]  "
AGAIN = "judged again: the trigger rules changed since it was ignored [rule: events]; "
NOT_KNOWN = "judged again: it was ignored before the trigger rules it was judged under were kept [rule: events]; "
EV03 = "moved to Conditional Pending, not Sourcing; not tracked, so nothing to stop or withdraw [rule: trigger]"
EV04_IGNORED = "[IGNORE] BR-77 EV-04: pipeline Partnership is not B2C [rule: trigger]"
EV04_ASK = "no make, model or budget: ask Mark for the criteria; no search [rule: criteria]"
SAME = "already processed with the same content, so it is skipped [rule: events]"
DUPLICATES = [f"[DUPLICATE] {deal} {ev}: {SAME}" for deal, ev in
              (("DC-601", "EV-01"), ("DC-602", "EV-02"), ("DC-602", "EV-02"))]  # fmt: skip
LATER_DUPLICATES = [f"[DUPLICATE] {deal} {ev}: {SAME}" for deal, ev in (("DC-605", "EV-05"), ("DC-606", "EV-06"), ("DC-607", "EV-07"))]
EV04_ROW = "EV-04,2026-12-21T08:20+10:00,Partnership,BR-77,Prospect Finance Broker,Sourcing,Coast Finance Pty Ltd,Mark,,,,,,,,\n"
# A Partnership event for DC-607 after EV-07 on Day 1: ignored then (not a trigger pipeline), older than Day 2's Lost.
EV20_ROW = "EV-20,2026-12-21T09:00+10:00,Partnership,DC-607,New,Sourcing,Grace H.,Daynan,Mazda,CX-5,,2019,,80000,30000,\n"
# The review's probes: a newer event for DC-607 on Day 1 that is ignored (another pipeline, or no criteria while it
# searches), then on Day 2 a late Lost dated between EV-07 and it, and Day 2's own Lost (EV-08).
EV35_ROW = "EV-35,2026-12-21T10:00+10:00,Partnership,DC-607,New,Sourcing,Grace H.,Daynan,Mazda,CX-5,,2019,,80000,30000,\n"
EV31_ROW = "EV-31,2026-12-21T10:00+10:00,B2C,DC-607,Sourcing,Sourcing,Grace H.,Daynan,,,,,,,,\n"
LATE_LOST = "EV-32,2026-12-21T09:30+10:00,B2C,DC-607,Sourcing,Lost,Grace H.,Daynan,Mazda,CX-5,,2019,,80000,30000,late export\n"
EV08_LOST = "[PROCESS] DC-607 EV-08: moved to Lost, out of Sourcing: search stopped, unsent enquiries withdrawn [rule: trigger]"
OLDER_THAN_EV08 = "older than the last event judged for this deal (EV-08 at '2026-12-22T09:00:00+10:00'); not applied (alert) [rule: events]"
# DC-601 (opened by EV-01 at 08:02) moved to another stage later on Day 1.
EV30_ROW = "EV-30,2026-12-21T09:00+10:00,B2C,DC-601,Sourcing,Conditional Pending,Amelia R.,Jack,Toyota,RAV4,hybrid,2019,2022,90000,38000,\n"
CLOSE_ON, CLOSE_OFF = "  close_on_other_stage: true", "  close_on_other_stage: false"
LATE_CLOSE = "[PROCESS] DC-607 EV-32: moved to Lost, out of Sourcing: search stopped, unsent enquiries withdrawn [rule: trigger]"
EV08_CLOSED = "[IGNORE] DC-607 EV-08: moved to Lost; the deal is already closed [rule: trigger]"
# The re-review's probes: a newer event for DC-607 on Day 1 that is ignored and itself says the deal left Sourcing
# (another pipeline's Lost; On Hold while close_on_other_stage is off), and one from another pipeline dated a year ahead.
EV60_ROW = "EV-60,2026-12-21T10:00+10:00,Partnership,DC-607,Sourcing,Lost,Grace H.,Daynan,Mazda,CX-5,,2019,,80000,30000,\n"
EV63_ROW = "EV-63,2026-12-21T10:00+10:00,B2C,DC-607,Sourcing,On Hold,Grace H.,Daynan,Mazda,CX-5,,2019,,80000,30000,\n"
EV71_ROW = "EV-71,2026-12-21T11:00+10:00,B2C,DC-607,Sourcing,Sourcing,Grace H.,Daynan,,,,,,,,\n"  # no criteria: kept as they are
EV68_ROW = "EV-68,2027-12-21T10:00+10:00,Partnership,DC-607,New,Sourcing,Grace H.,Daynan,Mazda,CX-5,,2019,,80000,30000,\n"
OLD_PROCESSED = """
CREATE TABLE processed_inputs (
    kind TEXT NOT NULL CHECK (kind IN ('event', 'change', 'reply')),
    input_key TEXT NOT NULL,
    run_id TEXT,
    payload_hash TEXT,
    PRIMARY KEY (kind, input_key)
)
"""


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


def set_pipelines(ws: Path, value: str, old: str = B2C_ONLY) -> None:
    edit(ws, SKILL, old, f"  pipelines: {value}  ")


def edit(ws: Path, rel: Path, old: str, new: str) -> None:
    path = ws / rel
    raw = path.read_bytes()
    assert raw.count(old.encode()) == 1, (rel, old)
    path.write_bytes(raw.replace(old.encode(), new.encode()))


def day1_with(ws: Path, name: str, *rows: str, day: str = "day1") -> str:
    """Day 1's folder (or ``day``'s) with these event rows added at the end: an inbox to run again."""
    folder = ws / "data" / name
    shutil.copytree(ws / "data" / day, folder)
    events = folder / "crm_events.csv"
    raw = events.read_bytes()
    events.write_bytes(raw + (b"" if raw.endswith(b"\n") else b"\n") + "".join(rows).encode("utf-8"))
    return f"data/{name}"


def judged(ws: Path, key: str) -> tuple[str | None, str | None]:
    """The deal and the time kept with a judged event."""
    with Store(db(ws)) as store:
        row = store.get_processed("event", key)
    assert row is not None, key
    return row.request_id, row.event_at


def deal_rows(ws: Path, request_id: str) -> tuple[Any, ...]:
    """A deal's request row and its queue items, to show that nothing was applied to it."""
    with Store(db(ws)) as store:
        return store.get_request(request_id), [r for r in store.list_queue() if r.request_id == request_id]


def later_inbox(ws: Path, name: str, *rows: str) -> str:
    """Day 2's folder with no replies or changes and only these event rows: an inbox for a later day."""
    folder = ws / "data" / name
    shutil.copytree(ws / "data" / "day2", folder)
    for gone in ("replies.csv", "listing_changes.csv"):
        (folder / gone).unlink()
    events = folder / "crm_events.csv"
    header = events.read_bytes().split(b"\n", 1)[0] + b"\n"
    events.write_bytes(header + "".join(rows).encode("utf-8"))
    return f"data/{name}"


def unsent_enquiries(ws: Path, request_id: str) -> list[Any]:
    return [r.item_id for r in deal_rows(ws, request_id)[1] if r.kind == "seller_enquiry" and r.state == "pending"]


def decisions(result: pipeline.RunResult) -> list[str]:
    assert result.folder is not None
    return (result.folder / "decisions.log").read_text(encoding="utf-8").splitlines()


def event_lines(lines: list[str]) -> list[str]:
    return [line for line in lines if line.split(" ", 1)[0] in ("[PROCESS]", "[IGNORE]", "[DUPLICATE]", "[CONFLICT]")]


def console_lines(out: str) -> list[str]:
    return [line for line in out.splitlines() if line.startswith("[")]


def processed(ws: Path, key: str) -> tuple[Any, ...]:
    with Store(db(ws)) as store:
        row = store.get_processed("event", key)
    assert row is not None, key
    return row.run_id, row.outcome, row.trigger_hash


def queue_kinds(ws: Path) -> list[tuple[str, str | None, str]]:
    with Store(db(ws)) as store:
        return [(r.kind, r.request_id, r.state) for r in store.list_queue()]


def hash_now(ws: Path) -> str:
    """The trigger hash of the workspace's rules as they are now."""
    return engine.trigger_hash(Policy.from_loaded(load_config(ws)))


def checksum(ws: Path) -> str:
    with Store(db(ws)) as store:
        return store.state_checksum()


def alert_details(ws: Path, slug: str) -> list[list[str]]:
    folder = ws / "alerts"
    found = sorted(folder.glob(f"*-{slug}.json")) if folder.is_dir() else []
    return [json.loads(path.read_text(encoding="ascii"))["details"] for path in found]


def columns(path: Path, table: str = "processed_inputs") -> list[str]:
    conn = sqlite3.connect(path)
    try:
        return [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]
    finally:
        conn.close()


def make_pre_p4_state(path: Path) -> None:
    """Turn a state file into one the code before this change made: processed_inputs without outcome and trigger_hash,
    rows kept. A plain connection, as any other program would use."""
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.execute("BEGIN")
        conn.execute("ALTER TABLE processed_inputs RENAME TO processed_p4")
        conn.execute(OLD_PROCESSED)
        conn.execute("INSERT INTO processed_inputs (kind, input_key, run_id, payload_hash) "
                     "SELECT kind, input_key, run_id, payload_hash FROM processed_p4")  # fmt: skip
        conn.execute("DROP TABLE processed_p4")
        conn.execute("COMMIT")
    finally:
        conn.close()
    assert columns(path) == ["kind", "input_key", "run_id", "payload_hash"]


@pytest.fixture(scope="module")
def after_day1(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The brief's Run 1 (nothing approved): made once, copied by each test (``ws``)."""
    base = tmp_path_factory.mktemp("after_day1") / "ws"
    copy_inputs(base)
    with pytest.MonkeyPatch.context() as mp:
        mp.delenv("ANTHROPIC_API_KEY", raising=False)
        assert run(base, "run1").exit_code == EXIT_OK
    return base


@pytest.fixture
def ws(after_day1: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    dest = tmp_path / "ws"
    shutil.copytree(after_day1, dest)
    return dest


# ---------------------------------------------------------------------------------------------------------
# The trigger hash and the event decision
# ---------------------------------------------------------------------------------------------------------


def trigger(pol: Any, **update: Any) -> Any:
    return with_rules(pol, trigger=pol.rules.trigger.model_copy(update=update))


def test_the_trigger_hash_follows_what_the_trigger_does_and_nothing_else() -> None:
    base = policy()
    same = engine.trigger_hash(base)
    assert engine.trigger_hash(trigger(base, pipelines=[" b2c ", "B2C"], to_stage=["SOURCING"])) == same  # sets, case and spaces
    both = engine.trigger_hash(trigger(base, pipelines=["B2C", "Partnership"]))
    assert both != same
    assert engine.trigger_hash(trigger(base, pipelines=["partnership", "  B2c"])) == both  # another order and case
    assert engine.trigger_hash(trigger(base, to_stage=["Sourcing", "Re-Sourcing"])) != same
    assert engine.trigger_hash(trigger(base, close_on_other_stage=False)) != same
    size = base.rules.shortlist.model_copy(update={"size": 3})
    ask = base.rules.criteria.model_copy(update={"ask_once": False})
    assert engine.trigger_hash(with_rules(base, shortlist=size, criteria=ask)) == same  # rules outside rules.trigger


def test_a_rejudged_event_says_so_first_then_gives_the_outcome() -> None:
    pol = trigger(policy(), pipelines=["B2C", "Partnership"])
    ev04 = event("EV-04", "BR-77", pipeline="Partnership", owner="Mark", from_stage="Prospect Finance Broker", criteria={})
    changed = triage_event(ev04, None, pol, judged_again="changed")
    assert (changed.outcome, changed.line) == (PROCESS, f"[PROCESS] BR-77 EV-04: {AGAIN}{EV04_ASK}")
    unknown = triage_event(ev04, None, policy(), judged_again="unknown")
    assert (unknown.outcome, unknown.line) == (IGNORE, f"[IGNORE] BR-77 EV-04: {NOT_KNOWN}pipeline Partnership is not B2C [rule: trigger]")
    with pytest.raises(ValueError, match="judged_again"):
        triage_event(ev04, None, pol, judged_again="sometimes")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="seen_payload"):
        triage_event(ev04, None, pol, seen_payload=ev04.payload_hash, judged_again="changed")


# ---------------------------------------------------------------------------------------------------------
# Through a run
# ---------------------------------------------------------------------------------------------------------


def test_day1_records_how_each_event_was_judged(ws: Path) -> None:
    now = engine.trigger_hash(policy())
    assert processed(ws, "EV-01") == ("2026-12-21-run1", PROCESS, None)
    assert processed(ws, "EV-03") == ("2026-12-21-run1", IGNORE, now)
    assert processed(ws, "EV-04") == ("2026-12-21-run1", IGNORE, now)
    # every judged event keeps its deal and its time, an ignored one too: the older-event check reads them
    assert judged(ws, "EV-01") == ("DC-601", "2026-12-21T08:02:00+10:00")
    assert judged(ws, "EV-03") == ("DC-603", "2026-12-21T08:15:00+10:00")


def test_after_adding_partnership_the_day1_rerun_judges_the_ignored_events_again(ws: Path) -> None:
    set_pipelines(ws, "[B2C, Partnership]")
    result = run(ws, "run1b")

    assert result.exit_code == EXIT_OK
    assert event_lines(decisions(result)) == [
        *DUPLICATES,
        f"[IGNORE] DC-603 EV-03: {AGAIN}{EV03}",
        f"[PROCESS] BR-77 EV-04: {AGAIN}{EV04_ASK}",
        *LATER_DUPLICATES,
    ]
    assert ("criteria_request", "BR-77", "pending") in queue_kinds(ws)  # Mark is asked for BR-77's criteria
    assert processed(ws, "EV-03") == ("2026-12-21-run1b", IGNORE, hash_now(ws))  # still ignored: the new hash
    assert processed(ws, "EV-04") == ("2026-12-21-run1b", PROCESS, None)
    assert processed(ws, "EV-01") == ("2026-12-21-run1", PROCESS, None)
    counts = result.counts
    assert (counts["events_processed"], counts["events_ignored"], counts["events_duplicate"]) == (1, 1, 6)

    third = run(ws, "run1c")  # EV-03's new hash is stored, EV-04 was acted on: every line a duplicate
    assert third.exit_code == EXIT_OK
    assert [line.split(":", 1)[0].split(" ", 1)[0] for line in event_lines(decisions(third))] == ["[DUPLICATE]"] * 8


def test_the_same_rerun_without_the_rule_change_is_every_line_a_duplicate(ws: Path) -> None:
    result = run(ws, "run1b")
    assert result.exit_code == EXIT_OK
    assert [line.split(" ", 1)[0] for line in event_lines(decisions(result))] == ["[DUPLICATE]"] * 8
    assert processed(ws, "EV-03")[0] == "2026-12-21-run1"  # nothing recorded again


def test_the_same_event_twice_in_one_file_after_the_change_is_judged_once(ws: Path) -> None:
    set_pipelines(ws, "[B2C, Partnership]")
    result = run(ws, "run1b", inbox=day1_with(ws, "day1x", EV04_ROW))
    lines = [line for line in event_lines(decisions(result)) if " EV-04:" in line]
    assert lines == [f"[PROCESS] BR-77 EV-04: {AGAIN}{EV04_ASK}", f"[DUPLICATE] BR-77 EV-04: {SAME}"]
    assert [k for k in queue_kinds(ws) if k[1] == "BR-77"] == [("criteria_request", "BR-77", "pending")]


def test_a_dry_run_of_the_change_gives_the_same_lines_and_changes_nothing(
    ws: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    set_pipelines(ws, "[B2C, Partnership]")
    real_ws = tmp_path / "real"
    shutil.copytree(ws, real_ws)
    before = checksum(ws)
    capsys.readouterr()
    dry = run(ws, "run1b", dry_run=True)
    dry_out = capsys.readouterr().out
    real = run(real_ws, "run1b")
    real_out = capsys.readouterr().out

    assert dry.exit_code == real.exit_code == EXIT_OK
    assert console_lines(dry_out) == console_lines(real_out)
    assert f"[PROCESS] BR-77 EV-04: {AGAIN}{EV04_ASK}" in console_lines(dry_out)
    assert checksum(ws) == before
    assert processed(ws, "EV-04") == ("2026-12-21-run1", IGNORE, engine.trigger_hash(policy()))


@pytest.mark.parametrize(
    ("rel", "old", "new"),
    [
        (SKILL, "  size: 5", "  size: 3"),  # the shortlist, outside rules.trigger
        (SKILL, "    limit: max_km\n    if_missing: fail", "    limit: max_km\n    if_missing: pass"),  # the km check
        (SKILL, B2C_ONLY, "  pipelines: [' b2c ', B2C]  "),  # the same pipelines, recased, spaced and repeated
        (SKILL, "  to_stage: Sourcing  ", "  to_stage: [sourcing, SOURCING]  "),  # the same stage as a list
    ],
)
def test_a_change_that_leaves_the_trigger_acting_the_same_keeps_ignored_events_duplicates(
    ws: Path, rel: Path, old: str, new: str
) -> None:
    edit(ws, rel, old, new)
    result = run(ws, "run1b")
    assert [line.split(" ", 1)[0] for line in event_lines(decisions(result))] == ["[DUPLICATE]"] * 8


def test_a_reordered_and_recased_list_after_a_change_stays_a_duplicate(ws: Path) -> None:
    set_pipelines(ws, "[B2C, Partnership]")
    assert run(ws, "run1b").exit_code == EXIT_OK
    set_pipelines(ws, "[partnership, ' b2c']", old="  pipelines: [B2C, Partnership]  ")
    result = run(ws, "run1c")
    assert [line.split(" ", 1)[0] for line in event_lines(decisions(result))] == ["[DUPLICATE]"] * 8


def test_a_rejudged_event_older_than_its_deals_last_event_is_refused_with_the_alert(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    inbox = day1_with(workspace, "day1x", EV20_ROW)
    first = run(workspace, "run1", inbox=inbox)
    assert first.exit_code == EXIT_OK
    assert "[IGNORE] DC-607 EV-20: pipeline Partnership is not B2C [rule: trigger]" in decisions(first)
    approve_all(workspace)
    assert run(workspace, "run2", D2, "data/day2").exit_code == EXIT_OK  # EV-08: DC-607 Lost at 12-22 09:00
    set_pipelines(workspace, "[B2C, Partnership]")
    capsys.readouterr()

    result = run(workspace, "run3", D3, inbox)

    out = capsys.readouterr().out
    older = f"[CONFLICT] DC-607 EV-20: {AGAIN}{OLDER_THAN_EV08}"
    assert result.exit_code == EXIT_WARNINGS
    assert older in event_lines(decisions(result))
    assert alert_details(workspace, "event-out-of-order") == [[older]]
    assert "WARN: event EV-20 is older than the last event judged for deal DC-607; it was not applied" in out
    with Store(db(workspace)) as store:
        lost = store.get_request("DC-607")
        assert lost is not None and (lost.status, lost.stage) == (DEAL_CLOSED, "Lost")
        assert store.get_processed("event", "EV-20") is not None
    assert processed(workspace, "EV-20")[:2] == ("2026-12-21-run1", IGNORE)  # not applied, so not recorded again


def test_a_refused_rejudge_is_refused_with_its_alert_again_on_each_rerun_and_nothing_is_applied(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    inbox = day1_with(workspace, "day1x", EV20_ROW)
    assert run(workspace, "run1", inbox=inbox).exit_code == EXIT_OK
    approve_all(workspace)
    assert run(workspace, "run2", D2, "data/day2").exit_code == EXIT_OK
    set_pipelines(workspace, "[B2C, Partnership]")
    assert run(workspace, "run3", D3, inbox).exit_code == EXIT_WARNINGS
    before = deal_rows(workspace, "DC-607")
    older = f"[CONFLICT] DC-607 EV-20: {AGAIN}{OLDER_THAN_EV08}"

    for label in ("run3b", "run3c"):  # two reruns: the same line, alert and WARN each time
        capsys.readouterr()
        again = run(workspace, label, D3, inbox)
        out = capsys.readouterr().out
        assert again.exit_code == EXIT_WARNINGS
        assert [line for line in event_lines(decisions(again)) if " EV-20:" in line] == [older]
        assert "WARN: event EV-20 is older than the last event judged for deal DC-607; it was not applied" in out
        assert deal_rows(workspace, "DC-607") == before  # still Lost, no new item

    assert alert_details(workspace, "event-out-of-order") == [[older]] * 3  # Run 3's, then one per rerun
    assert processed(workspace, "EV-20")[:2] == ("2026-12-21-run1", IGNORE)


@pytest.mark.parametrize(
    ("row", "ignored"),
    [
        pytest.param(EV35_ROW, "[IGNORE] DC-607 EV-35: pipeline Partnership is not B2C [rule: trigger]", id="another-pipeline"),
        pytest.param(EV31_ROW, "[IGNORE] DC-607 EV-31: already searching; this event has no make, model or budget, so the "
                               "current criteria stay [rule: criteria]", id="no-criteria"),  # fmt: skip
    ],
)
def test_a_newer_ignored_event_counts_so_a_trigger_change_never_reopens_a_lost_deal(
    workspace: Path, row: str, ignored: str, capsys: pytest.CaptureFixture[str]
) -> None:
    event_id = row.split(",", 1)[0]
    day1 = day1_with(workspace, "day1x", row)  # DC-607's newest event on Day 1 (10:00), ignored
    first = run(workspace, "run1", inbox=day1)
    assert first.exit_code == EXIT_OK and ignored in event_lines(decisions(first))
    approve_all(workspace)
    second = run(workspace, "run2", D2, day1_with(workspace, "day2x", LATE_LOST, day="day2"))
    assert second.exit_code == EXIT_OK
    # a close counts only the events applied: the late Lost (09:30) closes DC-607, and Day 2's own Lost is judged too
    assert event_lines(decisions(second))[:2] == [LATE_CLOSE, EV08_CLOSED]
    set_pipelines(workspace, "[B2C, Partnership]")
    before = deal_rows(workspace, "DC-607")
    capsys.readouterr()

    third = run(workspace, "run3", D3, day1)

    out = capsys.readouterr().out
    refused = f"[CONFLICT] DC-607 {event_id}: {AGAIN}{OLDER_THAN_EV08}"
    assert third.exit_code == EXIT_WARNINGS
    assert refused in event_lines(decisions(third))
    assert alert_details(workspace, "event-out-of-order")[-1] == [refused]
    assert f"WARN: event {event_id} is older than the last event judged for deal DC-607; it was not applied" in out
    assert deal_rows(workspace, "DC-607") == before  # no search reopened, no note, no criteria request
    lost = before[0]
    assert lost is not None and (lost.status, lost.stage) == (DEAL_CLOSED, "Lost")


# ---------------------------------------------------------------------------------------------------------
# A close fails closed: only an event applied to the deal refuses it
# ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("row", "close_off", "ignored", "lost_at"),
    [
        pytest.param(EV60_ROW, False, "[IGNORE] DC-607 EV-60: pipeline Partnership is not B2C [rule: trigger]",
                     "2026-12-21T09:30+10:00", id="another-pipeline-says-lost"),  # fmt: skip
        pytest.param(EV63_ROW, True, "[IGNORE] DC-607 EV-63: moved to On Hold; close_on_other_stage is off, so the search "
                     "goes on [rule: trigger]", "2026-12-21T09:30+10:00", id="close-on-other-stage-was-off"),  # fmt: skip
        pytest.param(EV71_ROW, False, "[IGNORE] DC-607 EV-71: already searching; this event has no make, model or budget, so "
                     "the current criteria stay [rule: criteria]", "2026-12-21T10:00+10:00", id="criteria-kept"),  # fmt: skip
    ],
)
def test_a_newer_ignored_event_never_refuses_a_late_close(
    workspace: Path, row: str, close_off: bool, ignored: str, lost_at: str
) -> None:
    if close_off:
        edit(workspace, SKILL, CLOSE_ON, CLOSE_OFF)
    first = run(workspace, "run1", inbox=day1_with(workspace, "day1x", row))  # nothing approved: enquiries unsent
    assert first.exit_code == EXIT_OK and ignored in event_lines(decisions(first))
    if close_off:
        edit(workspace, SKILL, CLOSE_OFF, CLOSE_ON)
    unsent = unsent_enquiries(workspace, "DC-607")
    assert unsent

    late = LATE_LOST.replace("2026-12-21T09:30+10:00", lost_at)  # older than the ignored event, newer than EV-07
    second = run(workspace, "run2", D2, later_inbox(workspace, "day2x", late))

    assert second.exit_code == EXIT_OK
    assert event_lines(decisions(second)) == [LATE_CLOSE]
    closed, items = deal_rows(workspace, "DC-607")
    assert closed is not None and (closed.status, closed.stage) == (DEAL_CLOSED, "Lost")
    assert {r.state for r in items if r.item_id in unsent} == {"withdrawn"}
    assert alert_details(workspace, "event-out-of-order") == []


def test_a_future_dated_ignored_event_never_keeps_a_deal_open_but_still_refuses_its_reopening(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    real = triage_event
    with pytest.MonkeyPatch.context() as mp:  # the code before the date check (test_future_events.py) judged it and kept it
        mp.setattr(pipeline, "triage_event", lambda *args, run_date=None, **kw: real(*args, **kw))
        first = run(workspace, "run1", inbox=day1_with(workspace, "day1x", EV68_ROW))  # a typo: 2027
    assert "[IGNORE] DC-607 EV-68: pipeline Partnership is not B2C [rule: trigger]" in event_lines(decisions(first))
    approve_all(workspace)

    second = run(workspace, "run2", D2, "data/day2")  # the brief's Day 2: EV-08 closes DC-607

    assert second.exit_code == EXIT_OK and EV08_LOST in event_lines(decisions(second))
    closed = deal_rows(workspace, "DC-607")[0]
    assert closed is not None and (closed.status, closed.stage) == (DEAL_CLOSED, "Lost")
    reopen = "EV-73,2026-12-23T09:00+10:00,B2C,DC-607,Lost,Sourcing,Grace H.,Daynan,Mazda,CX-5,,2019,,80000,30000,\n"
    before = deal_rows(workspace, "DC-607")
    capsys.readouterr()
    third = run(workspace, "run3", D3, later_inbox(workspace, "day3", reopen))
    out = capsys.readouterr().out
    refused = ("[CONFLICT] DC-607 EV-73: older than the last event judged for this deal (EV-68 at "
               "'2027-12-21T10:00:00+10:00'); not applied (alert) [rule: events]")  # fmt: skip
    assert third.exit_code == EXIT_WARNINGS and event_lines(decisions(third)) == [refused]
    assert alert_details(workspace, "event-out-of-order") == [[refused]]
    assert "WARN: event EV-73 is older than the last event judged for deal DC-607; it was not applied" in out
    assert deal_rows(workspace, "DC-607") == before  # the open side still refuses (a row kept before the date check stays)


def test_a_rejudged_event_is_compared_with_the_other_events_judged_for_its_deal_not_with_itself(workspace: Path) -> None:
    inbox = day1_with(workspace, "day1x", EV20_ROW)  # 09:00, after EV-07 (08:55): DC-607's newest judged event
    assert run(workspace, "run1", inbox=inbox).exit_code == EXIT_OK
    assert judged(workspace, "EV-20") == ("DC-607", "2026-12-21T09:00:00+10:00")
    set_pipelines(workspace, "[B2C, Partnership]")

    result = run(workspace, "run1b", inbox=inbox)

    assert result.exit_code == EXIT_OK
    update = f"[PROCESS] DC-607 EV-20: {AGAIN}already searching; criteria re-read from this event [rule: trigger]; salesman Daynan"
    assert update in event_lines(decisions(result))
    assert processed(workspace, "EV-20") == ("2026-12-21-run1b", PROCESS, None)
    assert alert_details(workspace, "event-out-of-order") == []


def test_turning_close_on_other_stage_on_judges_the_move_it_ignored_again_and_closes_the_deal(workspace: Path) -> None:
    edit(workspace, SKILL, CLOSE_ON, "  close_on_other_stage: false")
    inbox = day1_with(workspace, "day1x", EV30_ROW)
    first = run(workspace, "run1", inbox=inbox)
    kept = "[IGNORE] DC-601 EV-30: moved to Conditional Pending; close_on_other_stage is off, so the search goes on [rule: trigger]"
    assert first.exit_code == EXIT_OK and kept in event_lines(decisions(first))
    enquiries = [r.item_id for r in deal_rows(workspace, "DC-601")[1] if r.kind == "seller_enquiry" and r.state == "pending"]
    assert enquiries  # DC-601's enquiries wait for approval
    edit(workspace, SKILL, "  close_on_other_stage: false", CLOSE_ON)

    result = run(workspace, "run1b", inbox=inbox)

    assert result.exit_code == EXIT_OK
    assert event_lines(decisions(result)) == [
        *DUPLICATES,
        f"[IGNORE] DC-603 EV-03: {AGAIN}{EV03}",
        f"[IGNORE] BR-77 EV-04: {AGAIN}pipeline Partnership is not B2C [rule: trigger]",
        *LATER_DUPLICATES,
        f"[PROCESS] DC-601 EV-30: {AGAIN}moved to Conditional Pending, out of Sourcing: search stopped, unsent enquiries "
        "withdrawn [rule: trigger]",
    ]
    closed, items = deal_rows(workspace, "DC-601")
    assert closed is not None and (closed.status, closed.stage) == (DEAL_CLOSED, "Conditional Pending")
    assert {r.state for r in items if r.item_id in enquiries} == {"withdrawn"}
    assert processed(workspace, "EV-30") == ("2026-12-21-run1b", PROCESS, None)


# ---------------------------------------------------------------------------------------------------------
# A P3 leftover: the copy that was processed is the first copy
# ---------------------------------------------------------------------------------------------------------


def test_a_later_rerun_of_a_stale_and_a_corrected_copy_gives_a_duplicate_and_a_true_id_conflict(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(workspace, "run1").exit_code == EXIT_OK
    approve_all(workspace)
    assert run(workspace, "run2", D2, "data/day2").exit_code == EXIT_OK
    stale = "EV-41,2026-12-20T09:00+10:00,B2C,DC-609,Sourcing,Lost,Olivia Q.,Jack,Toyota,RAV4,hybrid,2021,,80000,40000,stale event\n"
    corrected = stale.replace("2026-12-20T09:00+10:00", "2026-12-23T09:00+10:00")
    folder = workspace / "data" / "day3"
    shutil.copytree(workspace / "data" / "day2", folder)
    for gone in ("replies.csv", "listing_changes.csv"):
        (folder / gone).unlink()
    header = (folder / "crm_events.csv").read_bytes().split(b"\n", 1)[0] + b"\n"
    (folder / "crm_events.csv").write_bytes(header + (corrected + stale).encode("utf-8"))
    run(workspace, "run3", D3, "data/day3")  # the stale copy refused, the corrected one applied (DC-609 closed)
    with Store(db(workspace)) as store:
        before = (store.get_request("DC-609"), store.list_queue())
    capsys.readouterr()

    again = run(workspace, "run3b", D3, "data/day3")

    out = capsys.readouterr().out
    assert event_lines(decisions(again)) == [
        "[CONFLICT] DC-609 EV-41: already processed with different content; the first one wins (alert) [rule: events]",
        f"[DUPLICATE] DC-609 EV-41: {SAME}",
    ]
    assert "WARN: event EV-41 came again with different content; the first one was used" in out
    assert alert_details(workspace, "event-conflict") == [[event_lines(decisions(again))[0]]]
    assert alert_details(workspace, "event-out-of-order") == [[  # only Run 3's, for the stale copy then
        "[CONFLICT] DC-609 EV-41: older than the last event applied to this deal (EV-09 at '2026-12-22T09:15:00+10:00'); "
        "not applied (alert) [rule: events]"
    ]]
    with Store(db(workspace)) as store:
        assert (store.get_request("DC-609"), store.list_queue()) == before  # nothing applied


# ---------------------------------------------------------------------------------------------------------
# A P3 leftover: the request_failed alert speaks the pack's words
# ---------------------------------------------------------------------------------------------------------


def test_the_request_failed_alert_names_the_deal_in_the_packs_word(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = pipeline._Run._apply_deal

    def flaky(self: Any, plan: Any) -> None:
        real(self, plan)
        if plan.deal.id == "DC-602":
            raise RuntimeError("injected deal failure")

    monkeypatch.setattr(pipeline._Run, "_apply_deal", flaky)
    assert run(workspace, "run1").exit_code == EXIT_WARNINGS
    [page] = [p.read_text(encoding="utf-8") for p in (workspace / "alerts").glob("*-request-failed.md")]
    assert "One deal failed and was rolled back. The other deals carried on." in page
    assert "request" not in page.split("## What happened", 1)[1].split("## Which file", 1)[0]


# ---------------------------------------------------------------------------------------------------------
# A state file made before this change
# ---------------------------------------------------------------------------------------------------------


def test_a_state_made_before_this_change_gives_the_baseline_run2(workspace: Path, tmp_path_factory: pytest.TempPathFactory) -> None:
    control = tmp_path_factory.mktemp("control") / "ws"
    shutil.copytree(workspace, control)
    for ws_ in (workspace, control):
        assert run(ws_, "run1").exit_code == EXIT_OK
        approve_all(ws_)
    make_pre_p4_state(db(workspace))

    result = run(workspace, "run2", D2, "data/day2")
    expected = run(control, "run2", D2, "data/day2")

    assert result.exit_code == expected.exit_code == EXIT_OK
    assert decisions(result) == decisions(expected)
    assert queue_kinds(workspace) == queue_kinds(control)
    assert columns(db(workspace)) == columns(db(control))  # the columns were added on open
    assert processed(workspace, "EV-08") == ("2026-12-22-run2", PROCESS, None)
    assert processed(workspace, "EV-03") == ("2026-12-21-run1", None, None)  # recorded before: no outcome known


def test_events_ignored_before_this_change_are_judged_again_once_when_read(ws: Path) -> None:
    make_pre_p4_state(db(ws))
    result = run(ws, "run1b")  # the same rules: the run that recorded them says EV-03 and EV-04 were ignored

    assert event_lines(decisions(result)) == [
        *DUPLICATES,
        f"[IGNORE] DC-603 EV-03: {NOT_KNOWN}{EV03}",
        f"[IGNORE] BR-77 EV-04: {NOT_KNOWN}pipeline Partnership is not B2C [rule: trigger]",
        *LATER_DUPLICATES,
    ]
    now = engine.trigger_hash(policy())
    assert processed(ws, "EV-04") == ("2026-12-21-run1b", IGNORE, now)
    assert judged(ws, "EV-04") == ("BR-77", "2026-12-21T08:20:00+10:00")  # judged again: its deal and time kept now
    assert processed(ws, "EV-01") == ("2026-12-21-run1", None, None)  # acted on: a duplicate, its row as it was
    third = run(ws, "run1c")
    assert [line.split(" ", 1)[0] for line in event_lines(decisions(third))] == ["[DUPLICATE]"] * 8


def test_events_ignored_before_this_change_stay_duplicates_once_their_runs_lines_are_gone(ws: Path) -> None:
    make_pre_p4_state(db(ws))
    conn = sqlite3.connect(db(ws), isolation_level=None)  # the decisions table has no guard: any program can empty it
    try:
        conn.execute("DELETE FROM decisions")
    finally:
        conn.close()

    result = run(ws, "run1b")  # nothing says EV-03 and EV-04 were only ignored: taken as acted on

    assert [line.split(" ", 1)[0] for line in event_lines(decisions(result))] == ["[DUPLICATE]"] * 8
    assert processed(ws, "EV-04") == ("2026-12-21-run1", None, None)


def test_an_older_state_file_gets_the_columns_on_open_and_keeps_its_rows(tmp_path: Path) -> None:
    path = tmp_path / "state" / "drivecars.db"
    with Store(path) as store:
        store.mark_processed("event", "EV-01", run_id="run1", payload_hash="h1")
    fresh = columns(path)
    make_pre_p4_state(path)
    with Store(path) as store:
        old = store.get_processed("event", "EV-01")
        assert old is not None and (old.payload_hash, old.outcome, old.trigger_hash, old.request_id, old.event_at) == (
            "h1", None, None, None, None)  # fmt: skip
        store.update_processed("event", "EV-01", run_id="run2", outcome=IGNORE, trigger_hash="t1", request_id="DC-601",
                               event_at="2026-12-21T08:02:00+10:00")  # fmt: skip
    with Store(path) as reopened:
        row = reopened.get_processed("event", "EV-01")
        assert row is not None and (row.run_id, row.payload_hash, row.outcome, row.trigger_hash, row.request_id, row.event_at) == (
            "run2", "h1", IGNORE, "t1", "DC-601", "2026-12-21T08:02:00+10:00")  # fmt: skip
        assert [r.input_key for r in reopened.list_processed(kind="event", request_id="DC-601")] == ["EV-01"]
    assert columns(path) == fresh and fresh[-4:] == ["outcome", "trigger_hash", "request_id", "event_at"]


@pytest.mark.parametrize(("sql", "message"), [pytest.param(sql, message, id=name) for name, sql, message in ATTACKS])
def test_the_guards_hold_on_an_upgraded_state_file_through_a_plain_connection(tmp_path: Path, sql: str, message: str) -> None:
    path = tmp_path / "state" / "drivecars.db"
    with Store(path):
        pass
    make_pre_p4_state(path)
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
