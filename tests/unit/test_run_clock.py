"""`run` takes its clock from ``cli._now``, the one clock the other commands use, so a test that freezes it freezes the run.

A run stamps its own rows and activity events and reads "today" (the day's spend) from the clock it is given. ``cli._now``
is the clock for decision times and "today"; it defaults to the wall clock, so a real run is unchanged. Each test puts a
fixed instant years away from today in ``cli._now`` and leaves ``pipeline._utc_now`` (the pipeline's own fallback) alone,
so a run that ignored ``cli._now`` would stamp the real date and the test would fail on any day.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from drivecars import cli
from drivecars.store import Store

RunCli = Callable[..., tuple[int, str, str]]

CLOCK = datetime(2031, 3, 4, 5, 6, 0, tzinfo=UTC)  # 15:06 on 4 March 2031 in Brisbane (UTC+10)
DAY = "2031-03-04"
RUN_DAY1 = ("run", "--date", "2026-12-21", "--inbox", "data/day1", "--label", "run1", "--backend", "fake")


@pytest.fixture(autouse=True)
def cli_clock_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only ``cli._now`` is frozen. The pipeline's own fallback is the real clock, and the test says so."""
    monkeypatch.setattr(cli, "_now", lambda: CLOCK)


def test_a_run_stamps_its_rows_and_decisions_with_the_cli_clock(workspace: Path, run_cli: RunCli) -> None:
    code, out, err = run_cli(*RUN_DAY1)
    assert code in (0, 10), (out, err)
    with Store(workspace / "state" / "drivecars.db") as store:
        runs = store.list_runs()
    assert len(runs) == 1
    assert (runs[0].started_at or "").startswith(DAY) and (runs[0].finished_at or "").startswith(DAY), runs[0]
    events: list[dict[str, Any]] = [
        json.loads(line) for line in (workspace / "state" / "activity.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    decisions = [event for event in events if event["type"] == "decision"]
    assert decisions  # the run decided something
    assert {event["ts"][:10] for event in events} == {DAY}, sorted({event["ts"] for event in events})[:3]


def test_a_run_counts_todays_spend_on_the_cli_clocks_day(workspace: Path, run_cli: RunCli) -> None:
    path = workspace / "config" / "drivecars.yaml"
    text = path.read_text(encoding="utf-8")
    assert text.count("max_cost_usd_per_day: 5.00") == 1
    path.write_text(text.replace("max_cost_usd_per_day: 5.00", "max_cost_usd_per_day: 1.00"), encoding="utf-8")
    ledger = workspace / "runs" / "spend.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    line = {"ts": "2031-03-04T02:00:00.000+00:00", "command": "eval", "bot": "triage", "model": "claude-haiku-5-5", "cost_usd": 0.95}
    ledger.write_text(json.dumps(line) + "\n", encoding="utf-8")  # an eval earlier on the clock's own day
    code, out, err = run_cli(*RUN_DAY1)
    assert code == 10, (out, err)  # $0.95 spent leaves no room for one worst-case call under the $1.00 day cap
    assert any("budget" in p.name for p in (workspace / "alerts").iterdir())
