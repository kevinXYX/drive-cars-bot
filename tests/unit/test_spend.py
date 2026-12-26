"""The spend ledger (runs/spend.jsonl): money that an eval or `bots test` spends counts toward the day cap.

A run's own spend is in the state store (committed runs) or in the run log (runs that rolled back). An eval and a
`bots test` write neither, so each charged call is appended to ``runs/spend.jsonl`` right after the call is charged and
before anything is graded, under the same OS file lock as the activity stream. The shared day-spend reader
(``cli._spent_report``) and the run's own seed read them with one reader (``spend.read_day``) and add today's lines on the
pack's calendar day. A line that cannot be read is counted as damaged, never skipped silently: when it is today's, or may
be, every command that shows or uses the day's spend says so (a WARN line, exit 10 where a command has warnings). A write
that fails after a call was charged never escapes: the line is held, written before the next one, and named in a WARN line
when it is still unwritten at the end.

Only the fake backend answers. A paid backend is a ``FakeBackend(cost_per_call=...)`` put in place of the real one
(``BotGateway._build``), and api and claude-code are stubbed at ``send`` with the list checked again at the end of each
test, so a call to a real paid backend fails the test.
"""

from __future__ import annotations

import errno
import itertools
import json
import re
import shutil
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from drivecars import cli, evals, spend
from drivecars.activity import StreamLocked
from drivecars.config import load_config
from drivecars.llm import BotGateway, FakeBackend
from drivecars.store import LlmCallRow, RunRow, Store

REPO_ROOT = Path(__file__).resolve().parents[2]
RunCli = Callable[..., tuple[int, str, str]]

FIXED = datetime(2026, 12, 21, 3, 15, 0, tzinfo=UTC)  # 13:15 on 21 December in Brisbane (UTC+10)
STAMP = "2026-12-21T03:15:00.000+00:00"
LEDGER = "runs/spend.jsonl"
DRIVECARS = "config/drivecars.yaml"
EVAL_TRIAGE = ("eval", "--backend", "api", "--yes", "--bot", "triage", "--k", "1")  # 12 cases, one call each
RUN_DAY1 = ("run", "--date", "2026-12-21", "--inbox", "data/day1", "--label", "run1", "--backend", "fake")
TODAY_TS = "2026-12-21T03:00:00.000+00:00"  # 13:00 on 21 December in Brisbane
YESTERDAY_TS = "2026-12-20T03:00:00.000+00:00"


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_now", lambda: FIXED)


@pytest.fixture(autouse=True)
def paid_backends_are_never_called(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """api and claude-code are stubbed at ``send``: a call fails the test, and the list is checked again at the end."""
    from drivecars.llm.api import ApiBackend
    from drivecars.llm.claude_code import ClaudeCodeBackend

    sent: list[str] = []

    def stub(name: str) -> Callable[..., Any]:
        def send(self: Any, req: Any) -> Any:
            sent.append(name)
            raise AssertionError(f"a test called the {name} backend")

        return send

    monkeypatch.setattr(ApiBackend, "send", stub("api"))
    monkeypatch.setattr(ClaudeCodeBackend, "send", stub("claude-code"))
    yield sent
    assert sent == [], f"paid backends were called: {sent}"


@pytest.fixture
def ws(workspace: Path) -> Path:
    shutil.copytree(REPO_ROOT / "evals", workspace / "evals")
    return workspace


def paid_as_fake(monkeypatch: pytest.MonkeyPatch, cost: float = 0.01) -> None:
    """"api" answers like the fake, at ``cost`` a call."""
    monkeypatch.setattr(BotGateway, "_build", lambda self, name: FakeBackend(cost_per_call=cost))


def ledger_lines_of(path: Path) -> list[dict[str, Any]]:
    """The whole lines of a ledger file that holds nothing else (an empty or missing file has none)."""
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.is_file() else []


def ledger_lines(ws: Path) -> list[dict[str, Any]]:
    return ledger_lines_of(ws / LEDGER)


def set_day_cap(ws: Path, cap: str) -> None:
    path = ws / DRIVECARS
    text = path.read_text(encoding="utf-8")
    assert text.count("max_cost_usd_per_day: 5.00") == 1
    path.write_text(text.replace("max_cost_usd_per_day: 5.00", f"max_cost_usd_per_day: {cap}"), encoding="utf-8")


@pytest.fixture
def tz(workspace: Path) -> Any:
    return load_config(workspace).pack.tzinfo


def good(ts: str, cost: float = 0.5) -> bytes:
    """One whole ledger line, as the writer makes it."""
    return (json.dumps({"ts": ts, "command": "eval", "bot": "triage", "model": "claude-haiku-5-5", "cost_usd": cost}) + chr(10)).encode("ascii")


def torn(ts: str) -> bytes:
    """A line a crash cut off: no closing brace and no newline."""
    return f'{{"ts": "{ts}", "command": "eval", "bot": "tri'.encode("ascii")


def bad_byte(ts: str) -> bytes:
    """A whole line with two bytes in it that are not UTF-8."""
    return torn(ts) + bytes([0xFF, 0xFE]) + b'age", "model": "m", "cost_usd": 0.25}' + bytes([10])


JUNK = bytes([0xFF, 0xFE]) + b" not a record" + bytes([10])  # no time to read at all


def put(path: Path, *chunks: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"".join(chunks))
    return path


def refuse_lock(fd: int) -> None:
    raise OSError(errno.EACCES, "Permission denied")


def stepping_clock() -> Callable[[], datetime]:
    ticks = (FIXED + timedelta(seconds=n) for n in itertools.count())
    return lambda: next(ticks)


UNWRITTEN = "runs/spend.jsonl not written ({why}): ${total} spent by this command is not recorded; other commands today won't count it"
DAMAGED = "runs/spend.jsonl: {n} damaged line(s) from today; today's spend may be higher than ${total}"


def write_ledger(path: Path, rows: list[tuple[str, float]], command: str = "eval") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps({"ts": ts, "command": command, "bot": "triage", "model": "claude-haiku-5-5", "cost_usd": cost}) for ts, cost in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------------------------------------
# The ledger file
# ---------------------------------------------------------------------------------------------------------


def test_a_call_that_cost_nothing_leaves_no_ledger(tmp_path: Path) -> None:
    ledger = spend.Ledger(tmp_path / "runs" / "spend.jsonl", "eval", clock=lambda: FIXED)
    ledger.record("triage", "claude-haiku-5-5", 0.0)
    assert not (tmp_path / "runs").exists()  # a fake run never creates runs/ for the ledger


def test_a_line_holds_the_utc_time_the_command_the_bot_the_model_and_the_cost(tmp_path: Path) -> None:
    path = tmp_path / "runs" / "spend.jsonl"
    spend.Ledger(path, "bots-test", clock=lambda: FIXED).record("triage", "claude-haiku-5-5", 0.0123)
    brisbane = FIXED.astimezone(timezone(timedelta(hours=10)))  # the same instant, written in the pack's zone
    spend.Ledger(path, "eval", clock=lambda: brisbane).record("matcher", "claude-opus-5-5", 0.5)
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert lines[0] == {"ts": STAMP, "command": "bots-test", "bot": "triage", "model": "claude-haiku-5-5", "cost_usd": 0.0123}
    assert lines[1]["command"] == "eval" and lines[1]["cost_usd"] == 0.5 and lines[1]["ts"] == STAMP  # always UTC
    assert path.read_bytes().endswith(b"\n") and b"\r" not in path.read_bytes()


def test_the_ledger_knows_only_the_three_commands_that_spend(tmp_path: Path) -> None:
    assert spend.COMMANDS == ("eval", "bots-test", "sources-add")
    with pytest.raises(ValueError, match="eval, bots-test, sources-add"):
        spend.Ledger(tmp_path / "spend.jsonl", "run", clock=lambda: FIXED)


def test_a_crash_that_left_half_a_line_does_not_spoil_the_next_line(workspace: Path) -> None:
    path = workspace / LEDGER
    path.parent.mkdir()
    path.write_bytes(b'{"ts": "2026-12-21T03:00:00.000+00:00", "command": "eval", "bot": "a", "mod')  # no newline: cut off
    spend.Ledger(path, "eval", clock=lambda: FIXED).record("triage", "claude-haiku-5-5", 0.5)
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2 and json.loads(lines[1])["cost_usd"] == 0.5  # the new line stands on its own
    day = spend.read_day(path, load_config(workspace).pack.tzinfo, FIXED)
    assert day.spent == pytest.approx(0.5) and day.damaged == 1  # and the cut-off line is counted, not hidden


def test_two_ledgers_on_one_file_keep_every_line_whole(tmp_path: Path) -> None:
    path = tmp_path / "spend.jsonl"
    first = spend.Ledger(path, "eval", clock=lambda: FIXED)
    second = spend.Ledger(path, "bots-test", clock=lambda: FIXED)  # as two commands at once would
    for n in range(20):
        (first if n % 2 == 0 else second).record("triage", "claude-haiku-5-5", 0.01)
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 20 and [line["command"] for line in lines[:4]] == ["eval", "bots-test", "eval", "bots-test"]


# ---------------------------------------------------------------------------------------------------------
# The day's spend, as a run and `status` read it
# ---------------------------------------------------------------------------------------------------------


def test_the_ledger_counts_for_the_pack_day_of_now_and_nothing_else(workspace: Path) -> None:
    tz = load_config(workspace).pack.tzinfo
    path = workspace / LEDGER
    write_ledger(path, [
        ("2026-12-20T13:59:59.000+00:00", 1.0),  # 23:59:59 on 20 December in Brisbane: yesterday
        ("2026-12-20T14:00:00.000+00:00", 0.25),  # midnight in Brisbane: today starts
        ("2026-12-21T03:00:00.000+00:00", 0.5),
        ("2026-12-21T13:59:59.000+00:00", 0.125),  # 23:59:59 on 21 December: still today
        ("2026-12-21T14:00:00.000+00:00", 2.0),  # midnight on 22 December: tomorrow
    ])  # fmt: skip
    with path.open("a", encoding="utf-8") as handle:  # lines that are not a call: skipped, never a crash
        handle.write('not json\n[]\n{"ts": "never", "cost_usd": 3}\n{"ts": "2026-12-21T03:00:00+00:00", "cost_usd": "lots"}\n')
        handle.write('{"ts": "2026-12-21T03:00:00+00:00", "cost_usd": -4}\n')
    day = spend.read_day(path, tz, FIXED)
    assert day.spent == pytest.approx(0.875)
    assert day.damaged == 5  # the five lines that are not a call: three have no readable time, two are dated today
    assert spend.read_day(workspace / "no" / "ledger.jsonl", tz, FIXED) == spend.LedgerDay(0.0, 0)


def test_spent_today_adds_committed_calls_rolled_back_runs_and_the_ledger(ws: Path, run_cli: RunCli) -> None:
    loaded = load_config(ws)
    db = ws / loaded.app.paths.state
    assert cli._spent_report(ws, loaded, db).total == 0.0  # no state, no run log, no ledger
    db.parent.mkdir()
    with Store(db) as store, store.transaction():
        store.insert_run(RunRow(run_id="today", run_date="2026-12-21", started_at="2026-12-21T01:00:00+00:00", status="ok"))
        store.add_llm_call(LlmCallRow(run_id="today", bot="writer", ok=True, cost_usd=0.10))
        store.insert_run(RunRow(run_id="old", run_date="2026-12-19", started_at="2026-12-19T22:00:00+00:00", status="ok"))
        store.add_llm_call(LlmCallRow(run_id="old", bot="writer", ok=True, cost_usd=0.90))  # an earlier day
    log = ws / "runs" / "run_log.jsonl"
    log.parent.mkdir()
    records = [
        {"run_id": "r1", "committed": False, "started_at": "2026-12-21T02:00:00+00:00", "cost_usd": 0.20},  # rolled back today
        {"run_id": "r2", "committed": False, "started_at": "2026-12-19T02:00:00+00:00", "cost_usd": 0.70},  # an earlier day
        {"run_id": "r3", "committed": True, "started_at": "2026-12-21T02:30:00+00:00", "cost_usd": 0.99},  # in the store already
    ]
    log.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    assert cli._spent_report(ws, loaded, db).total == pytest.approx(0.30)  # 0.10 committed + 0.20 rolled back
    write_ledger(ws / LEDGER, [("2026-12-21T02:45:00.000+00:00", 0.40), ("2026-12-20T02:45:00.000+00:00", 0.80)])
    assert cli._spent_report(ws, loaded, db).total == pytest.approx(0.70)  # and today's 0.40 from the ledger, not yesterday's
    code, out, _err = run_cli("status")
    assert code == 0 and "spend today: $0.7000 of the $5.00 day cap" in out


def test_a_run_is_seeded_with_the_ledgers_spend_of_the_day(ws: Path, run_cli: RunCli) -> None:
    set_day_cap(ws, "1.00")
    write_ledger(ws / LEDGER, [("2026-12-21T02:00:00.000+00:00", 0.95)])  # an eval earlier today
    code, out, err = run_cli("run", "--date", "2026-12-21", "--inbox", "data/day1", "--label", "run1", "--backend", "fake")
    assert code == 10, (out, err)  # $0.95 spent leaves no room for one worst-case call under the $1.00 day cap
    assert any("budget" in p.name for p in (ws / "alerts").iterdir())


# ---------------------------------------------------------------------------------------------------------
# An eval and `bots test` spend money
# ---------------------------------------------------------------------------------------------------------


def test_a_free_eval_writes_no_ledger(ws: Path, run_cli: RunCli) -> None:
    assert run_cli("eval", "--backend", "fake", "--bot", "triage", "--k", "1")[0] == 0
    assert not (ws / LEDGER).exists()


def test_every_charged_call_of_an_eval_is_a_ledger_line(ws: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch) -> None:
    paid_as_fake(monkeypatch)
    code, out, err = run_cli(*EVAL_TRIAGE)
    assert code == 0, (out, err)
    lines = ledger_lines(ws)
    assert len(lines) == 12
    assert {line["command"] for line in lines} == {"eval"} and {line["bot"] for line in lines} == {"triage"}
    assert {line["cost_usd"] for line in lines} == {0.01} and {line["ts"] for line in lines} == {STAMP}
    assert {line["model"] for line in lines} == {"fake"}  # the model the backend says answered (the stub's own name)
    code, out, _err = run_cli("status")
    assert "spend today: $0.1200 of the $5.00 day cap" in out


def test_an_evals_spend_lowers_the_room_the_next_eval_has_under_the_day_cap(
    ws: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    paid_as_fake(monkeypatch)
    assert run_cli(*EVAL_TRIAGE)[0] == 0  # $0.12 spent today
    set_day_cap(ws, "0.1201")
    code, out, _err = run_cli(*EVAL_TRIAGE)
    assert code == 5 and "budget" in out  # $0.0001 is left: no call fits under the cap, so every run fails
    second = json.loads((ws / "runs/evals/20261221T031500Z-2.json").read_text(encoding="utf-8"))
    assert second["combos"][0]["bots"][0]["cost_usd"] == 0.0
    assert len(ledger_lines(ws)) == 12  # nothing more was charged
    (ws / LEDGER).unlink()  # the same cap with no earlier spend: the calls are made
    code, out, _err = run_cli(*EVAL_TRIAGE)
    third = json.loads((ws / "runs/evals/20261221T031500Z-3.json").read_text(encoding="utf-8"))
    assert third["combos"][0]["bots"][0]["cost_usd"] > 0.0


def test_bots_test_spend_is_in_the_ledger_and_lowers_the_room_of_the_next_run(
    ws: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    paid_as_fake(monkeypatch)
    code, out, err = run_cli("bots", "test", "triage", "--backend", "api", "--yes")
    assert code == 0, (out, err)
    calls = int(re.search(r"total: (\d+) call\(s\)", out).group(1))  # type: ignore[union-attr]
    lines = ledger_lines(ws)
    assert len(lines) == calls >= 1
    assert {line["command"] for line in lines} == {"bots-test"} and {line["bot"] for line in lines} == {"triage"}
    assert all(line["ts"] == STAMP and line["cost_usd"] == 0.01 and line["model"] == "fake" for line in lines)
    spent = sum(line["cost_usd"] for line in lines)
    assert f"spend today: ${spent:.4f}" in run_cli("status")[1]
    set_day_cap(ws, f"{spent + 0.0001:.4f}")
    code, out, _err = run_cli(*EVAL_TRIAGE)
    assert code == 5 and "budget" in out  # the next run has that much less room
    code, out, _err = run_cli("bots", "test", "triage", "--backend", "api", "--yes")
    assert code == 10 and "NOT USED" in out  # and so does the next `bots test`
    assert len(ledger_lines(ws)) == calls  # neither charged anything


def test_a_free_bots_test_writes_no_ledger(ws: Path, run_cli: RunCli) -> None:
    assert run_cli("bots", "test", "triage", "--backend", "fake")[0] == 0
    assert not (ws / "runs").exists()


def test_spend_from_an_eval_that_crashes_part_way_is_still_counted(
    ws: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    paid_as_fake(monkeypatch)
    run_triage, grade = evals._RUNNERS["triage"]
    graded: list[str] = []

    def explode(case: Any, out: Any, ctx: Any) -> list[str]:
        graded.append(case.id)
        if len(graded) == 4:
            raise RuntimeError("the grader broke")  # the fourth call was charged before it was graded
        return grade(case, out, ctx)

    monkeypatch.setitem(evals._RUNNERS, "triage", (run_triage, explode))
    code, out, err = run_cli(*EVAL_TRIAGE)
    assert code == 1 and "RuntimeError" in err
    assert not (ws / "runs" / "evals").exists()  # no results file: the eval did not finish
    assert len(ledger_lines(ws)) == 4  # but the four calls it made are in the ledger
    code, out, _err = run_cli("status")
    assert "spend today: $0.0400 of the $5.00 day cap" in out
    assert cli._spent_report(ws, load_config(ws), ws / "state" / "drivecars.db").total == pytest.approx(0.04)


# ---------------------------------------------------------------------------------------------------------
# A damaged ledger: counted and dated, never raised and never skipped silently
# ---------------------------------------------------------------------------------------------------------


def test_a_line_with_a_bad_byte_is_damaged_and_never_a_crash(tmp_path: Path, tz: Any) -> None:
    path = put(tmp_path / "spend.jsonl", good(TODAY_TS, 0.5), bad_byte(TODAY_TS), good(TODAY_TS, 0.125))
    day = spend.read_day(path, tz, FIXED)  # UnicodeDecodeError before
    assert day.spent == pytest.approx(0.625) and day.damaged == 1


def test_a_half_written_last_line_is_counted_not_skipped_silently(tmp_path: Path, tz: Any) -> None:
    path = put(tmp_path / "spend.jsonl", good(TODAY_TS, 0.5), torn(TODAY_TS))
    day = spend.read_day(path, tz, FIXED)
    assert day.spent == pytest.approx(0.5) and day.damaged == 1  # today's spend may be higher: the cut line was a charge


def test_a_damaged_line_dated_yesterday_does_not_warn(tmp_path: Path, tz: Any) -> None:
    path = put(tmp_path / "spend.jsonl", good(YESTERDAY_TS, 1.0), bad_byte(YESTERDAY_TS), good(TODAY_TS, 0.25), torn(YESTERDAY_TS))
    day = spend.read_day(path, tz, FIXED)  # the cut-off line is last, but its own time says yesterday
    assert day.spent == pytest.approx(0.25) and day.damaged == 0


@pytest.mark.parametrize(
    ("ts", "damaged"),
    [("2026-12-20T13:59:59.000+00:00", 0),  # 23:59:59 on 20 December in Brisbane: yesterday
     ("2026-12-20T14:00:00.000+00:00", 1),  # midnight in Brisbane: today starts
     ("2026-12-21T13:59:59.000+00:00", 1),  # still today
     ("2026-12-21T14:00:00.000+00:00", 0)],  # tomorrow
)  # fmt: skip
def test_a_damaged_line_is_dated_by_its_own_time_on_the_pack_day(tmp_path: Path, tz: Any, ts: str, damaged: int) -> None:
    path = put(tmp_path / "spend.jsonl", bad_byte(ts), good(TODAY_TS, 0.5))
    assert spend.read_day(path, tz, FIXED).damaged == damaged


def test_an_undated_damaged_line_followed_by_yesterdays_line_does_not_warn(tmp_path: Path, tz: Any) -> None:
    path = put(tmp_path / "spend.jsonl", good(YESTERDAY_TS), JUNK, good(YESTERDAY_TS))
    assert spend.read_day(path, tz, FIXED).damaged == 0  # the lines are in time order: it is at most yesterday's


def test_an_undated_damaged_line_followed_by_todays_line_warns(tmp_path: Path, tz: Any) -> None:
    path = put(tmp_path / "spend.jsonl", good(YESTERDAY_TS), JUNK, good(TODAY_TS, 0.5))
    day = spend.read_day(path, tz, FIXED)
    assert day.spent == pytest.approx(0.5) and day.damaged == 1  # it may be from today


def test_an_undated_damaged_line_with_nothing_readable_after_it_may_be_todays(tmp_path: Path, tz: Any) -> None:
    assert spend.read_day(put(tmp_path / "a.jsonl", good(YESTERDAY_TS), JUNK), tz, FIXED).damaged == 1
    assert spend.read_day(put(tmp_path / "b.jsonl", JUNK), tz, FIXED).damaged == 1
    assert spend.read_day(put(tmp_path / "c.jsonl", JUNK, JUNK, good(YESTERDAY_TS)), tz, FIXED).damaged == 0  # two in a row


def test_a_line_cut_off_inside_its_time_is_dated_by_the_next_line(tmp_path: Path, tz: Any) -> None:
    cut = b'{"ts": "2026-12-21T03:1'  # the time itself is unreadable
    assert spend.read_day(put(tmp_path / "a.jsonl", cut, bytes([10]), good(YESTERDAY_TS)), tz, FIXED).damaged == 0
    assert spend.read_day(put(tmp_path / "b.jsonl", cut, bytes([10]), good(TODAY_TS)), tz, FIXED).damaged == 1


def test_a_line_that_is_not_a_charge_is_damaged_too(tmp_path: Path, tz: Any) -> None:
    rows = [bytes([10]), b"[]", b'{"ts": "never", "cost_usd": 3}', b'{"ts": "%s", "cost_usd": "lots"}' % TODAY_TS.encode(),
            b'{"ts": "%s", "cost_usd": -4}' % TODAY_TS.encode(), b'{"ts": "%s", "cost_usd": 1e999}' % TODAY_TS.encode()]  # fmt: skip
    path = put(tmp_path / "spend.jsonl", bytes([10]).join(rows), bytes([10]), good(TODAY_TS, 0.5))
    day = spend.read_day(path, tz, FIXED)
    assert day.spent == pytest.approx(0.5) and day.damaged == 5  # the blank line is nothing; the other five are damaged


def test_an_append_after_a_torn_line_reads_back_and_the_torn_line_counts_as_damaged(tmp_path: Path, tz: Any) -> None:
    path = put(tmp_path / "spend.jsonl", good(TODAY_TS, 0.25), torn(TODAY_TS))
    spend.Ledger(path, "eval", clock=lambda: FIXED).record("triage", "claude-haiku-5-5", 0.5)
    data = path.read_bytes()
    assert data.endswith(bytes([10])) and data.count(bytes([10])) == 3  # the new line starts on a line of its own
    assert json.loads(data.splitlines()[-1])["cost_usd"] == 0.5
    day = spend.read_day(path, tz, FIXED)
    assert day.spent == pytest.approx(0.75) and day.damaged == 1


def test_the_damaged_line_warning_names_the_count_and_the_spend() -> None:
    assert spend.damaged_warning(2, 0.5, LEDGER) == DAMAGED.format(n=2, total="0.5000")


def test_status_shows_the_damaged_ledger_warning_and_still_exits_0(ws: Path, run_cli: RunCli) -> None:
    put(ws / LEDGER, good(TODAY_TS, 0.5), bad_byte(TODAY_TS))
    code, out, err = run_cli("status")
    assert code == 0, (out, err)  # status keeps its rule: it reports and exits 0
    assert "spend today: $0.5000 of the $5.00 day cap" in out
    assert "WARN: " + DAMAGED.format(n=1, total="0.5000") in out


def test_a_damaged_line_from_an_earlier_day_never_warns(ws: Path, run_cli: RunCli) -> None:
    put(ws / LEDGER, good(YESTERDAY_TS, 0.5), bad_byte(YESTERDAY_TS), JUNK, good(YESTERDAY_TS, 0.5))
    for args in (("status",), RUN_DAY1):
        code, out, err = run_cli(*args)
        assert code == 0 and "damaged line(s)" not in out, (args, out, err)


def test_a_run_warns_about_a_damaged_ledger_and_exits_10(ws: Path, run_cli: RunCli) -> None:
    put(ws / LEDGER, good(TODAY_TS, 0.5), bad_byte(TODAY_TS))
    code, out, err = run_cli(*RUN_DAY1)  # a clean run exits 0 (the test above)
    assert code == 10, (out, err)
    assert "WARN: " + DAMAGED.format(n=1, total="0.5000") in out


def test_a_paid_eval_warns_about_a_damaged_ledger_and_exits_10(ws: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch) -> None:
    paid_as_fake(monkeypatch)
    put(ws / LEDGER, good(TODAY_TS, 0.5), bad_byte(TODAY_TS))
    code, out, err = run_cli(*EVAL_TRIAGE)
    assert code == 10, (out, err)
    assert "WARN: " + DAMAGED.format(n=1, total="0.5000") in out
    result = json.loads(next((ws / "runs" / "evals").glob("*.json")).read_text(encoding="utf-8"))
    assert result["exit_code"] == 10 and result["verdict"]["ok"] is True
    assert (ws / LEDGER).read_bytes().count(b'"model": "fake"') == 12  # the eval's own lines landed after the damaged one


def test_a_paid_bots_test_warns_about_a_damaged_ledger_and_exits_10(ws: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch) -> None:
    paid_as_fake(monkeypatch)
    put(ws / LEDGER, good(TODAY_TS, 0.5), bad_byte(TODAY_TS))
    code, out, err = run_cli("bots", "test", "triage", "--backend", "api", "--yes")
    assert code == 10 and "NOT USED" not in out, (out, err)
    assert "WARN: " + DAMAGED.format(n=1, total="0.5000") in out


# ---------------------------------------------------------------------------------------------------------
# A ledger that cannot be read at all: today's spend is not known, so no paid call is made
# ---------------------------------------------------------------------------------------------------------

UNREADABLE = re.compile(r"(?:\S+/)?spend\.jsonl cannot be read \([^)]+\): today's spend is not known, so no paid bot call is made")
PLACEHOLDER_KEY = "placeholder-not-a-key"  # preflight only checks that one is set; every paid backend is stubbed


def unreadable(path: Path) -> Path:
    """A folder where the ledger file should be: it is there, but it cannot be read (a permission problem reads alike)."""
    path.mkdir(parents=True)
    return path


def counted_paid(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """"api" answers like the fake at $0.01 a call; the list holds each call that reached it."""
    sent: list[str] = []

    class Counted(FakeBackend):
        def send(self, req: Any) -> Any:
            sent.append(req.bot)
            return super().send(req)

    monkeypatch.setattr(BotGateway, "_build", lambda self, name: Counted(cost_per_call=0.01))
    return sent


def test_a_ledger_that_cannot_be_read_at_all_is_an_unknown_day_never_a_crash(tmp_path: Path, tz: Any) -> None:
    day = spend.read_day(unreadable(tmp_path / "runs" / "spend.jsonl"), tz, FIXED)  # PermissionError or IsADirectoryError before
    assert (day.spent, day.damaged) == (0.0, 0) and day.unreadable
    assert spend.read_day(tmp_path / "none.jsonl", tz, FIXED) == spend.LedgerDay(0.0, 0, "")  # missing: an empty day
    text = spend.unreadable_warning(LEDGER, day.unreadable)
    assert UNREADABLE.match(text)
    assert text.endswith("(a command on the fake backend still runs)")  # eval and bots test refuse replay: never offered


def test_status_warns_when_the_ledger_cannot_be_read_and_still_exits_0(ws: Path, run_cli: RunCli) -> None:
    unreadable(ws / LEDGER)
    code, out, err = run_cli("status")
    assert code == 0, (out, err)  # status reports; it never fails on the ledger
    assert "spend today: $0.0000 of the $5.00 day cap" in out
    assert re.search(r"^WARN: " + UNREADABLE.pattern, out, re.M), out


def test_a_paid_run_is_refused_before_any_call_when_the_ledger_cannot_be_read(
    ws: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = counted_paid(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", PLACEHOLDER_KEY)
    unreadable(ws / LEDGER)
    code, out, err = run_cli("run", "--date", "2026-12-21", "--inbox", "data/day1", "--label", "run1", "--backend", "api")
    assert code == 2, (out, err)  # the input fail-safe: the day's spend is an input a paid run needs
    assert "run refused: " in out and UNREADABLE.search(out), out
    assert sent == []  # no bot call was made
    assert not (ws / "state" / "drivecars.db").exists()  # and no state was changed
    [alert] = (ws / "alerts").glob("*-unreadable-source.json")
    record = json.loads(alert.read_text(encoding="utf-8"))
    assert record["exit_code"] == 2 and record["files"] == [LEDGER] and record["state_changed"] is False
    last = json.loads((ws / "runs" / "run_log.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert last["exit_code"] == 2 and last["committed"] is False


def test_a_paid_dry_run_is_refused_too(ws: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch) -> None:
    sent = counted_paid(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", PLACEHOLDER_KEY)
    unreadable(ws / LEDGER)
    code, out, err = run_cli(*RUN_DAY1[:-1], "api", "--dry-run")  # a dry run makes its bot calls too
    assert code == 2 and sent == [], (out, err)


def test_a_free_run_goes_on_with_a_warning_when_the_ledger_cannot_be_read(ws: Path, run_cli: RunCli) -> None:
    unreadable(ws / LEDGER)
    code, out, err = run_cli(*RUN_DAY1)
    assert code == 10, (out, err)  # the fake backend spends nothing; the WARN makes it 10
    assert UNREADABLE.search(out) and "run refused" not in out


def test_a_paid_eval_is_refused_before_any_call_when_the_ledger_cannot_be_read(
    ws: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = counted_paid(monkeypatch)
    unreadable(ws / LEDGER)
    code, out, err = run_cli(*EVAL_TRIAGE)
    assert code == 2, (out, err)
    assert re.search(r"^refused: " + UNREADABLE.pattern + r".*; nothing was sent$", out, re.M), out
    assert "--backend fake" in out.splitlines()[-1]  # the free way to go on
    assert sent == [] and not (ws / "runs" / "evals").exists()


def test_a_paid_bots_test_is_refused_before_any_call_when_the_ledger_cannot_be_read(
    ws: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = counted_paid(monkeypatch)
    unreadable(ws / LEDGER)
    code, out, err = run_cli("bots", "test", "triage", "--backend", "api", "--yes")
    assert code == 2, (out, err)
    assert re.search(r"^refused: " + UNREADABLE.pattern + r".*; nothing was sent$", out, re.M), out
    assert sent == [] and "total:" not in out


def test_a_free_eval_and_a_free_bots_test_still_run_when_the_ledger_cannot_be_read(ws: Path, run_cli: RunCli) -> None:
    unreadable(ws / LEDGER)
    assert run_cli("eval", "--backend", "fake", "--bot", "triage", "--k", "1")[0] == 0
    code, out, _err = run_cli("bots", "test", "triage", "--backend", "fake")
    assert code == 0 and "WARN" not in out


def test_every_ledger_message_names_the_file_under_paths_runs(
    ws: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = ws / DRIVECARS
    text = config.read_text(encoding="utf-8")
    assert text.count("\n  runs: runs\n") == 1
    config.write_text(text.replace("\n  runs: runs\n", "\n  runs: out/runs\n"), encoding="utf-8")
    shown = "out/runs/spend.jsonl"
    put(ws / shown, good(TODAY_TS, 0.5), bad_byte(TODAY_TS))
    code, out, _err = run_cli("status")
    assert code == 0 and "WARN: " + DAMAGED.format(n=1, total="0.5000").replace(LEDGER, shown) in out, out
    code, out, _err = run_cli(*RUN_DAY1)
    assert code == 10 and "WARN: " + shown + ": 1 damaged line(s)" in out, out
    paid_as_fake(monkeypatch)
    monkeypatch.setattr(spend, "_lock", refuse_lock)
    code, out, _err = run_cli("bots", "test", "triage", "--backend", "api", "--yes")
    assert code == 10 and "WARN: " + shown + " not written (Permission denied)" in out, out
    (ws / shown).unlink()
    unreadable(ws / shown)
    code, out, _err = run_cli("status")
    assert code == 0 and "WARN: " + shown + " cannot be read (" in out, out
    assert "runs/spend.jsonl" not in out.replace(shown, "")  # never the default folder


def test_a_free_eval_and_a_free_bots_test_never_read_the_ledger(ws: Path, run_cli: RunCli) -> None:
    put(ws / LEDGER, good(TODAY_TS, 0.5), bad_byte(TODAY_TS))  # neither shows nor uses the day's spend
    assert run_cli("eval", "--backend", "fake", "--bot", "triage", "--k", "1")[0] == 0
    code, out, _err = run_cli("bots", "test", "triage", "--backend", "fake")
    assert code == 0 and "WARN" not in out


# ---------------------------------------------------------------------------------------------------------
# sources add: the mapper bot on a paid backend needs --yes, and its call counts toward the day budget
# ---------------------------------------------------------------------------------------------------------

# A semicolon file whose "Kilometres travelled" no header name or alias places: only the mapper can.
FEED = "in/feed_e.csv"
FEED_TEXT = (
    "ad_id;listed;title;Kilometres travelled;price;location;rego;seller_type;notes\n"
    "E-1;2026-12-18;2019 Toyota RAV4 GX;62000 km;37990;Brisbane QLD;123ABC;dealer;one owner\n"
    "E-2;2026-12-18;2018 Mazda CX-5 Maxx;78000 km;27500;Logan QLD;222STU;private;clean\n"
)
ADD_REFUSED = re.compile(
    r"^sources add: refused: the mapper bot on the api backend sends 1 column name\(s\) and 2 sample row\(s\) to a "
    r"model, so it needs --yes; nothing was sent$", re.M
)  # fmt: skip


TYPED = 'sources add "?' + re.escape(FEED) + '"?'  # the file as typed, quoted where the shell needs it


@pytest.fixture
def feed(ws: Path) -> Path:
    return put(ws / FEED, FEED_TEXT.encode("utf-8"))


def test_sources_add_on_a_paid_backend_without_yes_prints_the_free_part_and_sends_nothing(
    ws: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch, feed: Path
) -> None:
    sent = counted_paid(monkeypatch)
    config = (ws / "config" / "sources.yaml").read_bytes()
    code, out, err = run_cli("sources", "add", FEED)  # the config's backend is api
    assert code == 64 and err == "", (out, err)  # the refusal eval and bots test give
    assert sent == [] and not (ws / LEDGER).exists()  # nothing was sent, and nothing spent
    assert "found by the header names and aliases (no bot needed):" in out and "  price: price (money)" in out
    assert "left for the mapper bot: Kilometres travelled" in out
    assert ADD_REFUSED.search(out), out
    free, paid, trial = out.splitlines()[-3:]  # the free way that gives a correct entry, the paid one, a free trial
    assert re.fullmatch(r'Next \(free\): in config/sources\.yaml, under aliases:, add each of "Kilometres travelled" to '
                        r"the list of the field it holds \(a field with no list yet gets one: "
                        r"<field>: \[<column>\]; the fields still open: .*\bkm\b.*\), then run again: .*"
                        + TYPED, free), free  # fmt: skip
    assert re.fullmatch(r"  or ask the mapper bot, which costs money and counts toward the day budget: .*" + TYPED + " --yes",
                        paid), paid  # fmt: skip
    assert re.fullmatch(r"  or try it free on the fake backend, which leaves those columns out and saves nothing: .*"
                        + TYPED + " --backend fake", trial), trial  # fmt: skip
    assert (ws / "config" / "sources.yaml").read_bytes() == config


def test_the_fake_trial_line_never_carries_write_even_when_the_person_typed_it(
    ws: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch, feed: Path
) -> None:
    """The fake mapper places only a column already named like a field: a saved entry from it would leave km out."""
    sent = counted_paid(monkeypatch)
    config = (ws / "config" / "sources.yaml").read_bytes()
    code, out, err = run_cli("sources", "add", FEED, "--name", "feed", "--write")
    assert code == 64 and sent == [], (out, err)
    free, paid, trial = out.splitlines()[-3:]
    assert free.endswith(" --name feed") and "--write" not in free  # check the proposal before saving it
    assert paid.endswith(" --name feed --write --yes")  # the paid way keeps every flag the person typed
    assert trial.endswith(" --name feed --backend fake") and "--write" not in trial
    assert (ws / "config" / "sources.yaml").read_bytes() == config and not list((ws / "config").glob("*.bak-*"))


# The same cars with the whole vehicle in one "Car" column or the whole location in one "Where" column. Neither takes
# an alias (one on make would put "2019 Toyota RAV4 GX" in make), so the refusal says how to write the entry by hand.
WHOLE_FEED = "in/feed_w.csv"
WHOLE_HEADER = "ad_id;listed;{vehicle};odometer;price;{location};rego;seller_type;notes\n"
WHOLE_ROWS = (
    "W-1;2026-12-18;2019 Toyota RAV4 GX;62000 km;37990;Brisbane QLD;123ABC;dealer;one owner\n"
    "W-2;2026-12-18;2018 Mazda CX-5 Maxx;78000 km;27500;Logan QLD;222STU;private;clean\n"
)
BY_HAND = ("  but a column that holds {parts} together takes no alias: write the entry by hand under "
           "listing_sources in config/sources.yaml, with {composite}: {{column: <its name>, parse: {parser}}} "
           "in its fields:")  # fmt: skip
VEHICLE_BY_HAND = BY_HAND.format(parts="year, make, model and variant", composite="vehicle", parser="catalog_text")
LOCATION_BY_HAND = BY_HAND.format(parts="city and state", composite="location", parser="location")


@pytest.mark.parametrize(
    ("vehicle", "location", "left", "by_hand"),
    [
        ("Car", "location", "Car", [VEHICLE_BY_HAND]),
        ("title", "Where", "Where", [LOCATION_BY_HAND]),
        ("Car", "Where", "Car, Where", [VEHICLE_BY_HAND, LOCATION_BY_HAND]),
    ],
)
def test_a_column_holding_a_whole_vehicle_or_location_is_sent_to_the_entry_by_hand_not_to_an_alias(
    ws: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch, vehicle: str, location: str, left: str,
    by_hand: list[str],
) -> None:
    sent = counted_paid(monkeypatch)
    config = (ws / "config" / "sources.yaml").read_bytes()
    put(ws / WHOLE_FEED, (WHOLE_HEADER.format(vehicle=vehicle, location=location) + WHOLE_ROWS).encode("utf-8"))
    code, out, err = run_cli("sources", "add", WHOLE_FEED)  # the config's backend is api, and there is no --yes
    assert code == 64 and sent == [], (out, err)
    assert f"left for the mapper bot: {left}" in out, out
    lines = out.splitlines()
    alias_way = "Next (free): in config/sources.yaml, under aliases:"
    free = next(i for i, line in enumerate(lines) if line.startswith(alias_way))
    assert lines[free + 1 : free + 1 + len(by_hand)] == by_hand, lines[free:]  # right under the alias way
    assert lines[free + 1 + len(by_hand)].startswith("  or ask the mapper bot, which costs money"), lines[free:]
    assert (ws / "config" / "sources.yaml").read_bytes() == config


def test_the_free_way_the_refusal_names_places_the_column_with_no_bot(
    ws: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch, feed: Path
) -> None:
    """Followed as written (the column added to the km field's aliases), the command maps it by name, and no bot runs."""
    sent = counted_paid(monkeypatch)
    path = ws / "config" / "sources.yaml"
    text = path.read_text(encoding="utf-8")
    assert text.count("  km: [odometer,") == 1
    path.write_text(text.replace("  km: [odometer,", '  km: ["Kilometres travelled", odometer,'), encoding="utf-8")
    code, out, err = run_cli("sources", "add", FEED)  # the config's backend is still api, and there is still no --yes
    assert code == 0 and sent == [], (out, err)
    assert "km: Kilometres travelled (km) [name or alias]" in out and "km=62000" in out


def test_sources_add_yes_is_refused_before_any_call_when_the_ledger_cannot_be_read(
    ws: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch, feed: Path
) -> None:
    sent = counted_paid(monkeypatch)
    unreadable(ws / LEDGER)
    code, out, err = run_cli("sources", "add", FEED, "--yes")
    assert code == 2, (out, err)  # the input fail-safe, as a paid run, eval or bots test
    assert re.search(r"^sources add: refused: " + UNREADABLE.pattern + r".*; nothing was sent$", out, re.M), out
    assert "--backend fake" in out.splitlines()[-1]  # the free way to go on
    assert sent == [] and "mapper (" not in out
    alerts = ws / "alerts"
    assert not alerts.exists() or not any(alerts.iterdir())  # typed by a person: printed only; the next run alerts


def test_a_paid_mapper_call_is_one_ledger_line_under_sources_add(
    ws: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch, feed: Path
) -> None:
    sent = counted_paid(monkeypatch)
    code, out, err = run_cli("sources", "add", FEED, "--yes")
    assert code == 10, (out, err)  # the canned mapper leaves km out, so a run would not use rows for the deals that set max km
    assert "odometer not mapped for deals that set max km [rule: km]" in out
    assert sent == ["mapper"] and "mapper (mapper): 1 call(s), cost $0.0100" in out
    assert [(line["command"], line["bot"], line["cost_usd"]) for line in ledger_lines(ws)] == [("sources-add", "mapper", 0.01)]
    assert out.splitlines()[-1].endswith("--yes --write")  # saving asks the mapper again, so it needs --yes too
    assert cli._spent_report(ws, load_config(ws), ws / "state" / "drivecars.db").total == pytest.approx(0.01)


def test_a_ledger_already_at_the_day_cap_stops_the_mapper_before_anything_is_sent(
    ws: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch, feed: Path
) -> None:
    sent = counted_paid(monkeypatch)
    put(ws / LEDGER, good(TODAY_TS, 5.0))  # the whole $5.00 day cap, spent by an eval earlier today
    code, out, err = run_cli("sources", "add", FEED, "--yes")
    assert code == 10, (out, err)
    assert sent == [] and "mapper (mapper): 0 call(s), cost $0.0000" in out
    assert "WARN: a budget cap stopped the mapper bot (today's spend before it: $5.0000;" in out
    assert len(ledger_lines(ws)) == 1  # nothing new was spent


def test_a_paid_mapper_warns_about_the_ledger_and_exits_10(
    ws: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch, feed: Path
) -> None:
    sent = counted_paid(monkeypatch)
    put(ws / LEDGER, good(TODAY_TS, 0.5), bad_byte(TODAY_TS))
    code, out, err = run_cli("sources", "add", FEED, "--yes")
    assert code == 10 and "WARN: " + DAMAGED.format(n=1, total="0.5000") in out, (out, err)
    monkeypatch.setattr(spend, "_lock", refuse_lock)  # the next charged call cannot be written
    code, out, err = run_cli("sources", "add", FEED, "--yes")
    assert code == 10 and "WARN: " + UNWRITTEN.format(why="Permission denied", total="0.0100") in out, (out, err)
    assert sent == ["mapper", "mapper"]


# ---------------------------------------------------------------------------------------------------------
# A write that fails after a paid call: held, written before the next line, named when it is still unwritten
# ---------------------------------------------------------------------------------------------------------


def test_a_record_that_finds_the_file_locked_is_written_before_the_next_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = spend._lock
    attempts: list[int] = []

    def locked_twice(fd: int) -> None:
        attempts.append(fd)
        if len(attempts) <= 2:  # the record, then the warning's last try
            raise StreamLocked("the activity stream stayed locked by another run")
        real(fd)

    monkeypatch.setattr(spend, "_lock", locked_twice)
    path = tmp_path / "runs" / "spend.jsonl"
    ledger = spend.Ledger(path, "eval", clock=stepping_clock(), shown=LEDGER)
    ledger.record("triage", "claude-haiku-5-5", 0.25)  # nothing escapes
    assert ledger.warning() == UNWRITTEN.format(why="locked by another command", total="0.2500")
    assert len(attempts) == 2 and path.read_bytes() == b""  # opened twice, written never
    ledger.record("matcher", "claude-opus-5-5", 0.5)
    lines = ledger_lines_of(path)
    assert [(line["bot"], line["cost_usd"]) for line in lines] == [("triage", 0.25), ("matcher", 0.5)]  # in order
    assert lines[0]["ts"] < lines[1]["ts"]  # each keeps the time it was charged
    assert ledger.warning() is None  # everything is written: no warning


def test_the_warning_tries_the_held_lines_once_more_before_it_names_them(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = spend._lock
    attempts: list[int] = []

    def locked_once(fd: int) -> None:
        attempts.append(fd)
        if len(attempts) == 1:
            raise StreamLocked("the activity stream stayed locked by another run")
        real(fd)

    monkeypatch.setattr(spend, "_lock", locked_once)
    path = tmp_path / "runs" / "spend.jsonl"
    ledger = spend.Ledger(path, "eval", clock=lambda: FIXED, shown=LEDGER)
    ledger.record("triage", "claude-haiku-5-5", 0.25)  # held: the lock was taken
    assert ledger.warning() is None  # the last try wrote it, so nothing is unrecorded and nothing is said
    assert len(attempts) == 2 and [line["cost_usd"] for line in ledger_lines_of(path)] == [0.25]
    assert ledger.warning() is None and len(attempts) == 2  # nothing held: no further write


def test_records_that_cannot_be_written_are_held_in_order_and_summed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = spend._lock
    failing = [True]

    def lock(fd: int) -> None:
        if failing[0]:
            raise OSError(errno.ENOSPC, "No space left on device")
        real(fd)

    monkeypatch.setattr(spend, "_lock", lock)
    path = tmp_path / "spend.jsonl"
    ledger = spend.Ledger(path, "bots-test", clock=stepping_clock(), shown=LEDGER)
    for cost in (0.1, 0.2, 0.3):
        ledger.record("writer", "claude-haiku-5-5", cost)
    assert ledger.warning() == UNWRITTEN.format(why="No space left on device", total="0.6000")
    failing[0] = False
    ledger.record("writer", "claude-haiku-5-5", 0.4)
    assert [line["cost_usd"] for line in ledger_lines_of(path)] == [0.1, 0.2, 0.3, 0.4]
    assert ledger.warning() is None


def test_a_call_that_cost_nothing_is_never_held(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(spend, "_lock", refuse_lock)
    ledger = spend.Ledger(tmp_path / "spend.jsonl", "eval", clock=lambda: FIXED)
    ledger.record("triage", "fake", 0.0)
    assert ledger.warning() is None


def test_the_ledger_client_returns_the_result_when_the_write_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class Gateway:
        def call(self, bot: Any, system: str, user: str, schema: Any, **kwargs: Any) -> Any:
            return SimpleNamespace(bot="triage", model_used="claude-haiku-5-5", model_requested="x", cost_usd=0.25)

    monkeypatch.setattr(spend, "_lock", refuse_lock)
    ledger = spend.Ledger(tmp_path / "spend.jsonl", "eval", clock=lambda: FIXED, shown=LEDGER)
    result = spend.LedgerClient(Gateway(), ledger).call(SimpleNamespace(meta=SimpleNamespace(name="triage")), "s", "u", None)
    assert result.cost_usd == 0.25  # the call's result is kept
    assert ledger.warning() == UNWRITTEN.format(why="Permission denied", total="0.2500")


def test_an_eval_whose_first_ledger_write_is_locked_loses_nothing_and_says_nothing(
    ws: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    paid_as_fake(monkeypatch)
    real = spend._lock
    attempts: list[int] = []

    def locked_once(fd: int) -> None:
        attempts.append(fd)
        if len(attempts) == 1:
            raise StreamLocked("the activity stream stayed locked by another run")
        real(fd)

    monkeypatch.setattr(spend, "_lock", locked_once)
    code, out, err = run_cli(*EVAL_TRIAGE)
    assert code == 0 and "WARN" not in out, (out, err)
    assert len(ledger_lines(ws)) == 12  # both the held line and the new one landed


def test_an_eval_whose_ledger_writes_all_fail_still_finishes_and_names_the_total(
    ws: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    paid_as_fake(monkeypatch)
    monkeypatch.setattr(spend, "_lock", refuse_lock)
    code, out, err = run_cli(*EVAL_TRIAGE)
    assert code == 10, (out, err)  # the eval ran to its end and passed; the warning makes it exit 10
    assert "WARN: " + UNWRITTEN.format(why="Permission denied", total="0.1200") in out
    assert ledger_lines(ws) == []
    result = json.loads(next((ws / "runs" / "evals").glob("*.json")).read_text(encoding="utf-8"))
    assert result["exit_code"] == 10 and result["verdict"]["ok"] is True


def test_a_failed_eval_gate_still_exits_5_when_the_ledger_could_not_be_written(
    ws: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    paid_as_fake(monkeypatch)
    run_triage, _grade = evals._RUNNERS["triage"]
    monkeypatch.setitem(evals._RUNNERS, "triage", (run_triage, lambda case, out, ctx: ["the answer is wrong"]))
    monkeypatch.setattr(spend, "_lock", refuse_lock)
    code, out, err = run_cli(*EVAL_TRIAGE)
    assert code == 5, (out, err)
    assert "WARN: " + UNWRITTEN.format(why="Permission denied", total="0.1200") in out


def test_an_eval_that_crashes_still_says_what_the_ledger_could_not_record(
    ws: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    paid_as_fake(monkeypatch)
    run_triage, grade = evals._RUNNERS["triage"]
    graded: list[str] = []

    def explode(case: Any, out: Any, ctx: Any) -> list[str]:
        graded.append(case.id)
        if len(graded) == 4:
            raise RuntimeError("the grader broke")
        return grade(case, out, ctx)

    monkeypatch.setitem(evals._RUNNERS, "triage", (run_triage, explode))
    monkeypatch.setattr(spend, "_lock", refuse_lock)
    code, out, err = run_cli(*EVAL_TRIAGE)
    assert code == 1 and "RuntimeError" in err
    assert "WARN: " + UNWRITTEN.format(why="Permission denied", total="0.0400") in out


def test_a_bots_test_whose_ledger_write_fails_says_so_and_exits_10(
    ws: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    paid_as_fake(monkeypatch)
    monkeypatch.setattr(spend, "_lock", refuse_lock)
    code, out, err = run_cli("bots", "test", "triage", "--backend", "api", "--yes")
    calls = int(re.search(r"total: (\d+) call\(s\)", out).group(1))  # type: ignore[union-attr]
    assert code == 10 and "NOT USED" not in out, (out, err)  # the test itself passed; the warning makes it exit 10
    assert "WARN: " + UNWRITTEN.format(why="Permission denied", total=f"{0.01 * calls:.4f}") in out
    assert ledger_lines(ws) == []
