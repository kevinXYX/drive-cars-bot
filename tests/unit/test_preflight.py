"""Preflight, alerts and the exit codes.

Preflight runs before any state change and before any bot call. It reads every input through the source readers, lists
every problem it finds in one pass, and decides the exit code: 2 for the input fail-safe, 3 for config, 4 for an
unavailable backend. Alerts are small json and md files; they never overwrite an earlier alert and never carry a
secret or a whole file.

Every test builds its own inbox from the shipped day 1 or day 2 data, and passes a fake environment, so no test
looks at the real environment or starts a program.
"""

from __future__ import annotations

import csv
import dataclasses
import errno
import io
import json
import os
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import anthropic
import pytest

from drivecars import alerts as alerts_module
from drivecars import sources
from drivecars.alerts import (
    ALERT_KINDS,
    MAX_DETAIL_LINES,
    AlertFiles,
    display_path,
    safe_path,
    safe_text,
    write_alert,
)
from drivecars.cli import EXIT_CONFIG_INVALID as CLI_EXIT_CONFIG_INVALID
from drivecars.config import ConfigError, Loaded, load_config
from drivecars.llm.budget import ALERT_BUDGET_EXCEEDED, ALERT_CIRCUIT_OPEN
from drivecars.preflight import (
    EXIT_BACKEND_UNAVAILABLE,
    EXIT_CONFIG,
    EXIT_INPUT_FAILSAFE,
    EXIT_OK,
    EXIT_WARNINGS,
    MIN_PARSE_RATE,
    PreflightResult,
    Problem,
    config_failure,
    preflight,
    write_preflight_alerts,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
DAY1 = REPO_ROOT / "data" / "day1"
DAY2 = REPO_ROOT / "data" / "day2"
NOW = datetime(2026, 12, 22, 9, 30, 0, tzinfo=UTC)

# Made-up absolute paths that exist nowhere. A test that compares a displayed path uses these and never tmp_path:
# the length of pytest's temp folder must not change what a test sees (a long path gets clipped).
FAKE_ROOT = Path(REPO_ROOT.anchor) / "no-such-drivecars-root"
OUTSIDE = Path(REPO_ROOT.anchor) / "no-such-drivecars-inbox"

# Made up, but shaped like a real key, so the redaction patterns see it. It is never a working credential.
FAKE_KEY = "sk-" + "ant-test-" + "NOTAREALKEY1234567890"

SOURCE_C = "source_c_classifieds.csv"
HEADER_A = "ad_id,listed,title,odometer,price,location,rego,seller_type,notes"
GOOD_A = [
    'A-101,2026-12-15,2021 Toyota RAV4 GX Hybrid,"62,000 km","$37,990",Brisbane QLD,123ABC,dealer,',
    'A-102,2026-12-18,2019 Toyota RAV4 Cruiser Hybrid,"90,000 km","$36,500",Gold Coast QLD,456DEF,dealer,',
    'A-104,2026-12-17,2020 Mazda CX-5 Touring,"65,000 km","$29,990",Brisbane QLD,321JKL,dealer,',
]
BAD_A = "A-900,only,three,fields"  # 4 cells where the header has 9: quarantined as invalid


def no_claude(_name: str) -> str | None:
    return None


@pytest.fixture(scope="module")
def loaded() -> Loaded:
    return load_config(REPO_ROOT)


@pytest.fixture
def inbox(tmp_path: Path) -> Path:
    """A copy of the day 2 inbox: every file present."""
    folder = tmp_path / "inbox"
    folder.mkdir()
    for path in DAY2.iterdir():
        (folder / path.name).write_bytes(path.read_bytes())
    return folder


@pytest.fixture
def day1(tmp_path: Path) -> Path:
    """A copy of the day 1 inbox: no changes file and no replies file."""
    folder = tmp_path / "day1"
    folder.mkdir()
    for path in DAY1.iterdir():
        (folder / path.name).write_bytes(path.read_bytes())
    return folder


def check(
    folder: Path,
    loaded: Loaded,
    backend: str | None = "fake",
    *,
    environ: dict[str, str] | None = None,
    which: Callable[[str], str | None] = no_claude,
    **kwargs: Any,
) -> PreflightResult:
    """Run preflight with a fake environment (nothing from the real one) and no claude program on the PATH."""
    return preflight(folder, loaded, backend, environ={} if environ is None else environ, which=which, **kwargs)


def messages(result: PreflightResult) -> list[str]:
    return [p.message for p in result.problems]


def with_source(loaded: Loaded, key: str, **update: Any) -> Loaded:
    cfg = loaded.sources.listing_sources[key].model_copy(update=update)
    new = loaded.sources.model_copy(update={"listing_sources": {**loaded.sources.listing_sources, key: cfg}})
    return dataclasses.replace(loaded, sources=new)


def with_bot(loaded: Loaded, name: str, **update: Any) -> Loaded:
    bot = loaded.bots[name]
    bots = {**loaded.bots, name: dataclasses.replace(bot, meta=bot.meta.model_copy(update=update))}
    return dataclasses.replace(loaded, bots=bots)


def csv_text(rows: list[list[str]]) -> str:
    out = io.StringIO()
    csv.writer(out, lineterminator="\n").writerows(rows)
    return out.getvalue()


def write_source_a(inbox: Path, rows: list[str]) -> None:
    (inbox / "source_a_dealer.csv").write_text("\n".join([HEADER_A, *rows]) + "\n", encoding="utf-8")


def alerts_json(files: AlertFiles) -> dict[str, Any]:
    return json.loads(files.json_path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------------------------------------
# The core input checks
# ----------------------------------------------------------------------------------------------------------------


def test_source_c_missing_exits_2_with_the_alert_message(inbox: Path, loaded: Loaded, tmp_path: Path) -> None:
    (inbox / SOURCE_C).unlink()
    result = check(inbox, loaded)
    assert not result.ok
    assert result.exit_code == 2
    assert messages(result) == ["missing_source: source_c (source_c_classifieds.csv)"]
    assert result.problems[0].kind == "missing_source"
    assert result.problems[0].reason == "file not found"

    made = write_preflight_alerts(result, tmp_path / "alerts", run="run3", run_date="2026-12-22", now=NOW)
    assert len(made) == 1
    data = alerts_json(made[0])
    assert data["kind"] == "missing_source"
    assert data["message"] == "missing_source: source_c (source_c_classifieds.csv)"
    assert data["files"] == ["source_c_classifieds.csv"]
    assert data["exit_code"] == 2
    assert data["state_changed"] is False
    assert data["drafts_created"] == 0
    md = made[0].md_path.read_text(encoding="utf-8")
    assert "source_c_classifieds.csv" in md
    assert "No drafts created, no state changed." in md.splitlines()


def test_header_only_source_a_exits_2(inbox: Path, loaded: Loaded) -> None:
    write_source_a(inbox, [])
    result = check(inbox, loaded)
    assert result.exit_code == 2
    assert messages(result) == ["unreadable_source: source_a (source_a_dealer.csv)"]
    assert "header but no" in result.problems[0].reason


def test_invalid_utf8_exits_2(inbox: Path, loaded: Loaded) -> None:
    (inbox / "source_b_private.csv").write_bytes(b"post_id,posted\nB-1,\xff\xfe\xfa\n")
    result = check(inbox, loaded)
    assert result.exit_code == 2
    assert messages(result) == ["unreadable_source: source_b (source_b_private.csv)"]
    assert "UTF-8" in result.problems[0].reason


def test_bom_prefixed_files_are_ok(inbox: Path, loaded: Loaded) -> None:
    for path in inbox.iterdir():
        path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())
    result = check(inbox, loaded)
    assert result.ok and result.exit_code == EXIT_OK and result.problems == ()
    assert all(item.status == "ok" for item in result.inputs)


def test_no_replies_file_on_day_1_is_ok_with_a_warning(day1: Path, loaded: Loaded) -> None:
    assert not (day1 / "replies.csv").exists()
    result = check(day1, loaded)
    assert result.ok and result.problems == ()
    assert result.exit_code == EXIT_OK  # an absent optional file is a note, not a reason for exit 10
    assert any(w.startswith("WARN") and "replies" in w and "replies.csv" in w for w in result.warnings)
    assert any("changes" in w and "listing_changes.csv" in w for w in result.warnings)
    by_name = {item.name: item for item in result.inputs}
    assert by_name["replies"].status == "absent" and by_name["changes"].status == "absent"


def test_api_backend_without_a_key_exits_4(inbox: Path, loaded: Loaded) -> None:
    result = check(inbox, loaded, "api", environ={})
    assert not result.ok
    assert result.exit_code == 4
    assert messages(result) == ["ANTHROPIC_API_KEY: missing"]
    assert result.problems[0].kind == "backend_unavailable"
    assert result.problems[0].exit_code == EXIT_BACKEND_UNAVAILABLE


# ---------------------------------------------------------------------------------------------------------
# The shipped data
# ---------------------------------------------------------------------------------------------------------


def test_day_2_inbox_is_clean_and_counts_every_input(inbox: Path, loaded: Loaded) -> None:
    result = check(inbox, loaded)
    assert result.ok and result.exit_code == 0 and result.warnings == () and result.problems == ()
    counts = {item.name: item.rows for item in result.inputs}
    assert counts == {
        "source_a": 5, "source_b": 3, "source_c": 3, "source_d": 2,
        "events": 2, "changes": 2, "replies": 3, "dnc": 1,
    }  # fmt: skip
    assert {item.kind for item in result.inputs} == {"source", "events", "changes", "replies", "dnc"}
    assert all(item.invalid == 0 and item.blank == 0 and item.status == "ok" for item in result.inputs)
    assert result.backend_checks == ()


def test_day_1_inbox_reads_eight_event_rows(day1: Path, loaded: Loaded) -> None:
    result = check(day1, loaded)
    by_name = {item.name: item for item in result.inputs}
    assert by_name["events"].rows == 8
    assert by_name["dnc"].rows == 1
    assert [item.name for item in result.inputs if item.required and item.status != "ok"] == []


def test_preflight_keeps_what_it_read_so_the_run_need_not_read_twice(inbox: Path, loaded: Loaded) -> None:
    result = check(inbox, loaded)
    by_name = {item.name: item for item in result.inputs}
    assert [item.id for item in by_name["source_a"].data][:2] == ["A-101", "A-102"]
    assert len(by_name["replies"].data) == 3
    assert by_name["source_a"].path == inbox / "source_a_dealer.csv"


@pytest.mark.parametrize(
    ("key", "file"),
    [
        ("source_a", "source_a_dealer.csv"),
        ("source_b", "source_b_private.csv"),
        ("source_c", "source_c_classifieds.csv"),
        ("source_d", "source_d_wholesale.csv"),
    ],
)
def test_any_one_source_missing_exits_2(inbox: Path, loaded: Loaded, key: str, file: str) -> None:
    (inbox / file).unlink()
    result = check(inbox, loaded)
    assert result.exit_code == 2
    assert messages(result) == [f"missing_source: {key} ({file})"]


# ---------------------------------------------------------------------------------------------------------
# Every failing input in one run
# ---------------------------------------------------------------------------------------------------------


def test_every_failing_input_is_listed_in_one_run(inbox: Path, loaded: Loaded) -> None:
    (inbox / "source_a_dealer.csv").unlink()
    (inbox / "source_b_private.csv").write_text("post_id,posted,text,price_aud,area,rego\n", encoding="utf-8")
    (inbox / SOURCE_C).write_bytes(b"\xff\xfe\x00bad")
    (inbox / "seller_dnc.csv").unlink()
    result = check(inbox, loaded)
    assert result.exit_code == 2
    assert messages(result) == [
        "missing_source: source_a (source_a_dealer.csv)",
        "unreadable_source: source_b (source_b_private.csv)",
        "unreadable_source: source_c (source_c_classifieds.csv)",
        "missing_source: dnc (seller_dnc.csv)",
    ]
    assert all(p.reason and "\n" not in p.reason for p in result.problems)  # a one-line reason for each


def test_events_and_dnc_are_required(inbox: Path, loaded: Loaded) -> None:
    (inbox / "crm_events.csv").unlink()
    (inbox / "seller_dnc.csv").unlink()
    result = check(inbox, loaded)
    assert result.exit_code == 2
    assert messages(result) == [
        "missing_source: events (crm_events.csv)",
        "missing_source: dnc (seller_dnc.csv)",
    ]


def test_an_optional_file_that_is_present_but_unreadable_stops_the_run(inbox: Path, loaded: Loaded) -> None:
    # Only an absent optional file is skipped; one that is there and broken could be hiding a STOP.
    (inbox / "replies.csv").write_bytes(b"reply_to_listing,received_at,message\nA-1,x,\xff\xfe\n")
    result = check(inbox, loaded)
    assert result.exit_code == 2
    assert messages(result) == ["unreadable_source: replies (replies.csv)"]


def test_optional_inputs_can_be_made_required(day1: Path, loaded: Loaded) -> None:
    result = check(day1, loaded, optional=())
    assert result.exit_code == 2
    assert messages(result) == [
        "missing_source: changes (listing_changes.csv)",
        "missing_source: replies (replies.csv)",
    ]


def test_a_missing_inbox_folder_is_one_clear_problem(tmp_path: Path, loaded: Loaded) -> None:
    result = check(tmp_path / "nowhere", loaded)
    assert result.exit_code == 2
    assert len(result.problems) == 1
    assert result.problems[0].kind == "missing_source"
    assert result.problems[0].message.startswith("missing_source: inbox (")
    assert result.inputs == ()


def test_an_inbox_that_is_a_file_is_refused(inbox: Path, loaded: Loaded) -> None:
    result = check(inbox / "replies.csv", loaded)
    assert result.exit_code == 2 and result.problems[0].message.startswith("missing_source: inbox (")


def test_the_inbox_may_be_given_as_text(inbox: Path, loaded: Loaded) -> None:
    assert check(str(inbox), loaded).ok


# ---------------------------------------------------------------------------------------------------------
# What makes a file unreadable
# ---------------------------------------------------------------------------------------------------------


def test_a_zero_byte_file_is_unreadable(inbox: Path, loaded: Loaded) -> None:
    (inbox / "source_d_wholesale.csv").write_bytes(b"")
    result = check(inbox, loaded)
    assert result.exit_code == 2
    assert messages(result) == ["unreadable_source: source_d (source_d_wholesale.csv)"]
    assert "no header" in result.problems[0].reason


def test_nul_bytes_are_unreadable(inbox: Path, loaded: Loaded) -> None:
    (inbox / "source_a_dealer.csv").write_bytes(b"ad_id,listed\x00,title\n")
    result = check(inbox, loaded)
    assert result.exit_code == 2 and "NUL" in result.problems[0].reason


def test_a_header_without_the_columns_the_config_needs_is_unreadable(inbox: Path, loaded: Loaded) -> None:
    (inbox / "source_a_dealer.csv").write_text("id,date,thing\nA-1,2026-12-15,x\n", encoding="utf-8")
    result = check(inbox, loaded)
    assert result.exit_code == 2
    assert messages(result) == ["unreadable_source: source_a (source_a_dealer.csv)"]
    assert "missing or unclear column" in result.problems[0].reason


def test_a_folder_where_a_file_belongs_is_unreadable(inbox: Path, loaded: Loaded) -> None:
    (inbox / "source_b_private.csv").unlink()
    (inbox / "source_b_private.csv").mkdir()
    result = check(inbox, loaded)
    assert result.exit_code == 2
    assert messages(result) == ["unreadable_source: source_b (source_b_private.csv)"]
    assert "not a file" in result.problems[0].reason


def test_a_file_over_the_size_limit_is_unreadable(inbox: Path, loaded: Loaded, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sources, "MAX_FILE_BYTES", 50)
    result = check(inbox, loaded)
    assert result.exit_code == 2
    assert all(p.kind == "unreadable_source" and "limit" in p.reason for p in result.problems)
    assert len(result.problems) == 8  # every input is over 50 bytes, and each is listed


def test_a_header_with_only_blank_rows_counts_as_empty(inbox: Path, loaded: Loaded) -> None:
    write_source_a(inbox, [",,,,,,,,", ",,,,,,,,"])
    result = check(inbox, loaded)
    assert result.exit_code == 2
    assert messages(result) == ["unreadable_source: source_a (source_a_dealer.csv)"]
    assert "no usable rows" in result.problems[0].reason


def test_empty_file_allow_makes_a_header_only_source_ok(inbox: Path, loaded: Loaded) -> None:
    write_source_a(inbox, [])
    relaxed = with_source(loaded, "source_a", empty_file="allow")
    result = check(inbox, relaxed)
    assert result.ok and result.exit_code == 0
    assert {item.name: item.rows for item in result.inputs}["source_a"] == 0


def test_empty_file_allow_with_only_blank_rows_is_ok(inbox: Path, loaded: Loaded) -> None:
    write_source_a(inbox, [",,,,,,,,"])
    result = check(inbox, with_source(loaded, "source_a", empty_file="allow"))
    assert result.ok and result.warnings == ()


def test_a_header_only_events_file_is_just_nothing_today(inbox: Path, loaded: Loaded) -> None:
    header = (inbox / "crm_events.csv").read_text(encoding="utf-8").splitlines()[0]
    (inbox / "crm_events.csv").write_text(header + "\n", encoding="utf-8")
    (inbox / "seller_dnc.csv").write_text("rego,seller_note,logged_at\n", encoding="utf-8")
    result = check(inbox, loaded)
    assert result.ok and result.exit_code == 0
    assert {item.name: item.rows for item in result.inputs}["events"] == 0


def test_a_wildcard_reads_every_matching_file(inbox: Path, loaded: Loaded) -> None:
    result = check(inbox, with_source(loaded, "source_a", file="source_a_*.csv"))
    assert result.ok and result.exit_code == 0
    assert {i.name: i.rows for i in result.inputs}["source_a"] == 5  # source_a_dealer.csv is the one match


def test_a_wildcard_that_matches_no_file_is_a_missing_source_not_a_crash(inbox: Path, loaded: Loaded) -> None:
    result = check(inbox, with_source(loaded, "source_a", file="no_such_*.csv"))
    assert result.exit_code == 2  # a run stops (the input fail-safe); `sources check` and `sources add` give 2 for it too
    assert messages(result) == ["missing_source: source_a (no_such_*.csv)"]
    assert "no file matches" in result.problems[0].reason


# ---------------------------------------------------------------------------------------------------------
# The row parse rate
# ---------------------------------------------------------------------------------------------------------


def test_a_few_bad_rows_are_quarantined_with_a_warning_and_exit_10(inbox: Path, loaded: Loaded) -> None:
    write_source_a(inbox, [*GOOD_A, BAD_A])
    result = check(inbox, loaded)
    assert result.ok and result.problems == ()
    assert result.exit_code == EXIT_WARNINGS == 10
    item = {i.name: i for i in result.inputs}["source_a"]
    assert (item.rows, item.invalid, item.blank) == (3, 1, 0)
    assert [e.ref for e in item.row_errors] == ["source_a_dealer.csv:5"]
    warning = next(w for w in result.warnings if "source_a" in w)
    assert "1 of 4 rows" in warning and "source_a_dealer.csv:5" in warning and "fields" in warning


def test_blank_rows_never_count_against_the_parse_rate(inbox: Path, loaded: Loaded) -> None:
    write_source_a(inbox, [*GOOD_A, *[",,,,,,,,"] * 30])
    result = check(inbox, loaded)
    assert result.ok and result.exit_code == 0 and result.warnings == ()
    item = {i.name: i for i in result.inputs}["source_a"]
    assert (item.rows, item.invalid, item.blank) == (3, 0, 30)


def test_exactly_half_readable_passes_and_less_fails(inbox: Path, loaded: Loaded) -> None:
    assert MIN_PARSE_RATE == 0.5
    write_source_a(inbox, [GOOD_A[0], BAD_A])
    assert check(inbox, loaded).exit_code == 10
    write_source_a(inbox, [GOOD_A[0], BAD_A, BAD_A.replace("A-900", "A-901")])
    result = check(inbox, loaded)
    assert result.exit_code == 2
    assert messages(result) == ["unreadable_source: source_a (source_a_dealer.csv)"]
    assert "1 of 3 rows" in result.problems[0].reason


def test_a_file_where_no_row_reads_fails(inbox: Path, loaded: Loaded) -> None:
    write_source_a(inbox, [BAD_A, BAD_A.replace("A-900", "A-901")])
    result = check(inbox, loaded)
    assert result.exit_code == 2
    assert "0 of 2 rows" in result.problems[0].reason


def test_the_rate_is_a_parameter(inbox: Path, loaded: Loaded) -> None:
    write_source_a(inbox, [*GOOD_A, BAD_A])
    assert check(inbox, loaded, min_parse_rate=1.0).exit_code == 2
    assert check(inbox, loaded, min_parse_rate=0.75).exit_code == 10


def test_the_rate_applies_to_the_events_file_too(inbox: Path, loaded: Loaded) -> None:
    header = (inbox / "crm_events.csv").read_text(encoding="utf-8").splitlines()[0].split(",")
    row = [""] * len(header)
    row[0], row[1], row[2] = "EV-X", "2026-12-22T09:00+10:00", "B2C"  # no deal id: quarantined
    (inbox / "crm_events.csv").write_text(csv_text([header, row, [*row[:-1], "x"]]), encoding="utf-8")
    result = check(inbox, loaded)
    assert result.exit_code == 2
    assert messages(result) == ["unreadable_source: events (crm_events.csv)"]


def test_a_malformed_reply_row_is_quarantined_not_fatal(inbox: Path, loaded: Loaded) -> None:
    with (inbox / "replies.csv").open("a", encoding="utf-8", newline="") as handle:
        handle.write("A-103,only two cells\n")
    result = check(inbox, loaded)
    assert result.ok and result.exit_code == 10
    assert any("replies" in w and "quarantined" in w for w in result.warnings)


def test_warning_text_from_a_file_is_one_safe_line(inbox: Path, loaded: Loaded) -> None:
    # A cell that cannot be read is echoed into the quarantine reason; the warning must stay one short, safe line.
    path = inbox / "crm_events.csv"
    rows = list(csv.reader(path.read_text(encoding="utf-8").splitlines()))
    bad = list(rows[1])
    bad[0] = "EV-HOSTILE"
    bad[rows[0].index("year_min")] = "\x1b[31m" + "x" * 500 + "\u202e\n# forged"
    path.write_text(csv_text([*rows, bad]), encoding="utf-8")
    result = check(inbox, loaded)
    assert result.ok and result.exit_code == 10
    warning = next(w for w in result.warnings if "events" in w)
    assert "1 of 3 rows" in warning
    assert "\n" not in warning and "\x1b" not in warning and "\u202e" not in warning
    assert len(warning) <= 320


# ---------------------------------------------------------------------------------------------------------
# The backend
# ---------------------------------------------------------------------------------------------------------


def test_api_backend_with_a_key_passes_and_says_only_set(inbox: Path, loaded: Loaded, monkeypatch: pytest.MonkeyPatch) -> None:
    def never(*_a: Any, **_k: Any) -> None:
        raise AssertionError("preflight must not build an API client")

    monkeypatch.setattr(anthropic, "Anthropic", never)
    result = check(inbox, loaded, "api", environ={"ANTHROPIC_API_KEY": FAKE_KEY})
    assert result.ok and result.exit_code == 0
    assert result.backend_checks == ("ANTHROPIC_API_KEY: set",)
    assert FAKE_KEY not in repr(result)


@pytest.mark.parametrize("value", ["", "   ", "\t\n"])
def test_a_blank_key_counts_as_missing(inbox: Path, loaded: Loaded, value: str) -> None:
    result = check(inbox, loaded, "api", environ={"ANTHROPIC_API_KEY": value})
    assert result.exit_code == 4 and messages(result) == ["ANTHROPIC_API_KEY: missing"]


def test_the_key_value_never_reaches_a_message_log_or_alert(
    inbox: Path, loaded: Loaded, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (inbox / SOURCE_C).unlink()
    with caplog.at_level("DEBUG"):
        result = check(inbox, loaded, "api", environ={"ANTHROPIC_API_KEY": FAKE_KEY})
        made = write_preflight_alerts(result, tmp_path / "alerts", run="r", run_date="2026-12-22", now=NOW)
    assert result.exit_code == 2  # the input problem, with the key present
    blob = repr(result) + caplog.text
    for files in made:
        blob += files.json_path.read_text(encoding="utf-8") + files.md_path.read_text(encoding="utf-8")
    assert FAKE_KEY not in blob and "NOTAREALKEY" not in blob


def test_missing_key_alert_says_exactly_the_message(inbox: Path, loaded: Loaded, tmp_path: Path) -> None:
    result = check(inbox, loaded, "api", environ={})
    (made,) = write_preflight_alerts(result, tmp_path / "alerts", run="run1", run_date="2026-12-21", now=NOW)
    data = alerts_json(made)
    assert data["kind"] == "backend_unavailable"
    assert data["message"] == "ANTHROPIC_API_KEY: missing"
    assert data["exit_code"] == 4
    assert data["files"] == []
    assert any("ANTHROPIC_API_KEY: missing" in line for line in data["details"])


@pytest.mark.parametrize("backend", ["fake", "replay"])
def test_fake_and_replay_need_nothing(inbox: Path, loaded: Loaded, backend: str) -> None:
    result = check(inbox, loaded, backend, environ={})
    assert result.ok and result.backend_checks == ()


def test_no_backend_argument_uses_the_configured_one(inbox: Path, loaded: Loaded) -> None:
    assert loaded.app.backend == "api"  # the shipped default
    result = check(inbox, loaded, None, environ={})
    assert result.exit_code == 4 and messages(result) == ["ANTHROPIC_API_KEY: missing"]


def test_an_unknown_backend_is_a_programming_error(inbox: Path, loaded: Loaded) -> None:
    with pytest.raises(ValueError, match="unknown backend"):
        check(inbox, loaded, "gpt")


def test_claude_code_without_the_program_exits_4(inbox: Path, loaded: Loaded) -> None:
    result = check(inbox, loaded, "claude-code", environ={})
    assert not result.ok
    assert result.exit_code == 4  # "backend unavailable (key missing, claude missing)"
    assert messages(result) == ["claude: not found"]
    assert result.problems[0].kind == "backend_unavailable"
    assert result.problems[0].exit_code == EXIT_BACKEND_UNAVAILABLE
    assert "DRIVECARS_CLAUDE_EXE" in result.problems[0].reason


def test_every_way_the_program_can_be_missing_exits_4(inbox: Path, loaded: Loaded, tmp_path: Path) -> None:
    not_a_file = {"DRIVECARS_CLAUDE_EXE": str(tmp_path / "nope.exe")}
    for environ in ({}, not_a_file):
        result = check(inbox, loaded, "claude-code", environ=environ)
        assert result.exit_code == 4 and messages(result) == ["claude: not found"]
        assert "DRIVECARS_CLAUDE_EXE" in result.problems[0].reason
        assert str(tmp_path) not in result.problems[0].reason


@pytest.mark.skipif(not sys.platform.startswith("win"), reason="the npm-script rule is a Windows rule")
def test_a_script_on_the_path_is_not_a_program_and_exits_4(inbox: Path, loaded: Loaded, tmp_path: Path) -> None:
    script = tmp_path / "claude.cmd"
    script.write_text("echo hi", encoding="utf-8")
    result = check(inbox, loaded, "claude-code", environ={}, which=lambda name: str(script) if name == "claude" else None)
    assert result.exit_code == 4 and messages(result) == ["claude: not found"]


def test_preflight_never_returns_3(inbox: Path, loaded: Loaded) -> None:
    seen = set()
    for backend, environ in (("fake", {}), ("api", {}), ("claude-code", {}), ("api", {"ANTHROPIC_API_KEY": FAKE_KEY})):
        seen.add(check(inbox, loaded, backend, environ=environ).exit_code)
        (inbox / SOURCE_C).rename(inbox / "moved.csv")
        seen.add(check(inbox, loaded, backend, environ=environ).exit_code)
        (inbox / "moved.csv").rename(inbox / SOURCE_C)
    assert seen <= {0, 2, 4}


def test_claude_code_with_the_program_passes_without_printing_its_path(inbox: Path, loaded: Loaded, tmp_path: Path) -> None:
    exe = tmp_path / "claude.exe"
    exe.write_bytes(b"")
    result = check(inbox, loaded, "claude-code", environ={"DRIVECARS_CLAUDE_EXE": str(exe)})
    assert result.ok and result.backend_checks == ("claude: found",)
    assert str(exe) not in repr(result)


def test_a_bot_with_its_own_backend_is_checked_too(inbox: Path, loaded: Loaded) -> None:
    result = check(inbox, with_bot(loaded, "writer", backend="api"), "fake", environ={})
    assert result.exit_code == 4 and messages(result) == ["ANTHROPIC_API_KEY: missing"]


def test_a_disabled_or_unwired_bots_backend_is_ignored(inbox: Path, loaded: Loaded) -> None:
    relaxed = with_bot(loaded, "mapper", backend="api")  # the map bot is used by "sources add", not by a run
    relaxed = with_bot(relaxed, "tone_check", backend="api", enabled=False)
    assert loaded.app.pipeline.review == [] and check(inbox, relaxed, "fake").ok
    assert check(inbox, with_bot(loaded, "writer", backend="api", enabled=False), "fake").ok


def test_input_problems_come_first_when_the_backend_fails_too(inbox: Path, loaded: Loaded) -> None:
    (inbox / SOURCE_C).unlink()
    result = check(inbox, loaded, "api", environ={})
    assert result.exit_code == 2  # the input fail-safe wins; the backend problem is still listed
    assert messages(result) == ["missing_source: source_c (source_c_classifieds.csv)", "ANTHROPIC_API_KEY: missing"]


def test_two_backends_down_are_both_listed_under_exit_4(inbox: Path, loaded: Loaded) -> None:
    mixed = with_bot(loaded, "writer", backend="api")
    result = check(inbox, mixed, "claude-code", environ={})
    assert result.exit_code == 4
    assert sorted(messages(result)) == ["ANTHROPIC_API_KEY: missing", "claude: not found"]
    assert {p.exit_code for p in result.problems} == {4}


# ---------------------------------------------------------------------------------------------------------
# Preflight changes nothing
# ---------------------------------------------------------------------------------------------------------


def test_preflight_writes_nothing_and_leaves_the_inbox_alone(
    inbox: Path, loaded: Loaded, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "cwd"
    work.mkdir()
    monkeypatch.chdir(work)
    (inbox / SOURCE_C).unlink()
    before = {p.name: p.read_bytes() for p in inbox.iterdir()}
    check(inbox, loaded, "api", environ={})
    assert {p.name: p.read_bytes() for p in inbox.iterdir()} == before
    assert list(work.iterdir()) == []  # no state/, alerts/ or temp files


def test_preflight_does_not_import_the_store() -> None:
    code = "import sys, drivecars.preflight, drivecars.alerts; sys.exit(int('drivecars.store' in sys.modules))"
    done = subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT, capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr


def test_alerts_module_has_no_heavy_imports() -> None:
    # The crash alert must still be writable when config, pydantic or the SDK fail to import.
    code = (
        "import sys, drivecars.alerts;"
        "bad = [m for m in ('anthropic', 'pydantic', 'yaml', 'drivecars.config', 'drivecars.llm') if m in sys.modules];"
        "sys.exit(len(bad))"
    )
    done = subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT, capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr


# ---------------------------------------------------------------------------------------------------------
# Exit codes and kinds
# ---------------------------------------------------------------------------------------------------------


def test_exit_codes_are_the_contract() -> None:
    assert (EXIT_OK, EXIT_WARNINGS, EXIT_INPUT_FAILSAFE, EXIT_CONFIG, EXIT_BACKEND_UNAVAILABLE) == (0, 10, 2, 3, 4)
    assert EXIT_CONFIG == CLI_EXIT_CONFIG_INVALID


def test_the_planned_alert_kinds_are_all_known() -> None:
    planned = {
        "missing_source", "unreadable_source", "config_invalid", "backend_unavailable",
        "llm_fallback", "budget_exceeded", "event_conflict", "crash",
    }  # fmt: skip
    assert planned <= set(ALERT_KINDS)
    # the names the bot client layer and the run raise must be writable
    assert {ALERT_BUDGET_EXCEEDED, ALERT_CIRCUIT_OPEN, "request_failed"} <= set(ALERT_KINDS)


def test_config_failure_gives_exit_3_and_one_problem_per_message(tmp_path: Path) -> None:
    error = ConfigError(
        "config/bots.yaml",
        "bots.writer.effort",
        "must be one of low, medium, high, xhigh, max",
        also=["config/pack.yaml: item_fields.km.type: unknown type"],
    )
    result = config_failure(error)
    assert not result.ok and result.exit_code == 3 and result.inputs == ()
    assert [p.kind for p in result.problems] == ["config_invalid", "config_invalid"]
    assert messages(result) == ["config_invalid: config/bots.yaml", "config_invalid: config/pack.yaml"]
    assert result.problems[0].reason == "bots.writer.effort: must be one of low, medium, high, xhigh, max"
    assert all(p.exit_code == 3 for p in result.problems)

    (made,) = write_preflight_alerts(result, tmp_path / "a", run="run1", run_date="2026-12-21", now=NOW)
    data = alerts_json(made)
    assert data["kind"] == "config_invalid" and data["exit_code"] == 3
    assert len(data["details"]) == 2 and data["files"] == ["config/bots.yaml", "config/pack.yaml"]


def test_a_clean_result_writes_no_alerts(inbox: Path, loaded: Loaded, tmp_path: Path) -> None:
    result = check(inbox, loaded)
    assert write_preflight_alerts(result, tmp_path / "alerts", run="run2", run_date="2026-12-22", now=NOW) == []
    assert not (tmp_path / "alerts").exists()


def test_warnings_alone_write_no_alerts(day1: Path, loaded: Loaded, tmp_path: Path) -> None:
    result = check(day1, loaded)
    assert result.warnings
    assert write_preflight_alerts(result, tmp_path / "alerts", run="run1", run_date="2026-12-21", now=NOW) == []


def test_one_alert_per_kind_with_every_problem_inside(inbox: Path, loaded: Loaded, tmp_path: Path) -> None:
    (inbox / "source_a_dealer.csv").unlink()
    (inbox / "source_d_wholesale.csv").unlink()
    (inbox / SOURCE_C).write_bytes(b"\xff\xff")
    result = check(inbox, loaded, "api", environ={})
    made = write_preflight_alerts(result, tmp_path / "alerts", run="run3", run_date="2026-12-22", now=NOW)
    by_kind = {alerts_json(m)["kind"]: alerts_json(m) for m in made}
    assert set(by_kind) == {"missing_source", "unreadable_source", "backend_unavailable"}
    missing = by_kind["missing_source"]
    assert missing["files"] == ["source_a_dealer.csv", "source_d_wholesale.csv"]
    assert len(missing["details"]) == 2
    assert missing["message"].startswith("2 problems: missing_source: source_a")
    assert all(d["exit_code"] == 2 for d in by_kind.values())  # the run's exit code, on every alert


# ---------------------------------------------------------------------------------------------------------
# write_alert
# ---------------------------------------------------------------------------------------------------------


def alert(directory: Path, kind: str = "missing_source", **kwargs: Any) -> AlertFiles:
    options: dict[str, Any] = {"run": "run3", "run_date": "2026-12-22", "message": "m", "now": NOW}
    options.update(kwargs)
    return write_alert(kind, directory, **options)


def test_write_alert_writes_a_json_and_an_md_file(tmp_path: Path) -> None:
    made = alert(
        tmp_path / "alerts",
        message="missing_source: source_c (source_c_classifieds.csv)",
        details=["missing_source: source_c (source_c_classifieds.csv) - file not found"],
        files=["source_c_classifieds.csv"],
        exit_code=2,
    )
    assert made.json_path.parent == made.md_path.parent == tmp_path / "alerts"
    assert made.json_path.suffix == ".json" and made.md_path.suffix == ".md"
    assert made.json_path.stem == made.md_path.stem
    assert made.json_path.name == "20261222T093000Z-run3-missing-source.json"
    data = alerts_json(made)
    assert list(data) == [
        "kind", "severity", "run", "run_date", "written_at", "message", "details", "files",
        "state_changed", "drafts_created", "exit_code", "next_step",
    ]  # fmt: skip
    assert data["kind"] == "missing_source" and data["severity"] == "error"
    assert data["run"] == "run3" and data["run_date"] == "2026-12-22"
    assert data["written_at"] == "2026-12-22T09:30:00+00:00"
    assert data["state_changed"] is False and data["drafts_created"] == 0 and data["exit_code"] == 2
    assert data["next_step"]


def test_the_md_file_is_for_a_person(tmp_path: Path) -> None:
    made = alert(
        tmp_path,
        message="missing_source: source_c (source_c_classifieds.csv)",
        details=["a detail line"],
        files=["source_c_classifieds.csv"],
        exit_code=2,
    )
    md = made.md_path.read_text(encoding="utf-8")
    for heading in ("## What happened", "## Which file", "## Details", "## State", "## What to do next"):
        assert heading in md
    assert md.startswith("# Alert: missing_source")
    assert "source_c_classifieds.csv" in md and "a detail line" in md
    assert "Exit code: 2" in md and "run3" in md and "2026-12-22" in md
    assert ALERT_KINDS["missing_source"].next_step in md
    assert md.endswith("\n")


def test_an_alert_with_no_files_says_so(tmp_path: Path) -> None:
    md = alert(tmp_path, "crash", exit_code=1).md_path.read_text(encoding="utf-8")
    assert "No file is involved" in md


def test_state_and_drafts_are_stated_in_the_alert(tmp_path: Path) -> None:
    made = alert(tmp_path, "request_failed", state_changed=True, drafts_created=3)
    data = alerts_json(made)
    assert data["state_changed"] is True and data["drafts_created"] == 3
    md = made.md_path.read_text(encoding="utf-8")
    assert "3 drafts created, state changed." in md.splitlines()
    assert "No drafts created, no state changed." not in md
    one = alert(tmp_path, "request_failed", drafts_created=1).md_path.read_text(encoding="utf-8")
    assert "1 draft created, no state changed." in one.splitlines()
    zero_changed = alert(tmp_path, "request_failed", state_changed=True).md_path.read_text(encoding="utf-8")
    assert "No drafts created, state changed." in zero_changed.splitlines()


def test_the_run_date_may_be_a_date(tmp_path: Path) -> None:
    assert alerts_json(alert(tmp_path, run_date=date(2026, 12, 21)))["run_date"] == "2026-12-21"


def test_severity_and_next_step_can_be_overridden(tmp_path: Path) -> None:
    data = alerts_json(alert(tmp_path, severity="warning", next_step="Call the maintainer."))
    assert data["severity"] == "warning" and data["next_step"] == "Call the maintainer."
    with pytest.raises(ValueError, match="severity"):
        alert(tmp_path, severity="catastrophic")


def test_the_alerts_folder_is_created_when_missing(tmp_path: Path) -> None:
    made = alert(tmp_path / "deep" / "er" / "alerts")
    assert made.json_path.is_file() and made.md_path.is_file()


def test_an_earlier_alert_is_never_overwritten(tmp_path: Path) -> None:
    first = alert(tmp_path, message="first")
    first_bytes = first.json_path.read_bytes()
    second = alert(tmp_path, message="second")  # same kind, same run, same second
    third = alert(tmp_path, message="third")
    paths = {first.json_path, second.json_path, third.json_path}
    assert len(paths) == 3
    assert first.json_path.read_bytes() == first_bytes
    assert [alerts_json(a)["message"] for a in (first, second, third)] == ["first", "second", "third"]
    assert second.json_path.stem == second.md_path.stem == first.json_path.stem + "-2"


def test_a_taken_md_name_moves_on_and_leaves_no_orphan_json(tmp_path: Path) -> None:
    taken = tmp_path / "20261222T093000Z-run3-missing-source.md"
    taken.write_text("someone else's file", encoding="utf-8")
    made = alert(tmp_path)
    assert taken.read_text(encoding="utf-8") == "someone else's file"
    assert made.json_path.stem.endswith("-2")
    assert sorted(p.name for p in tmp_path.iterdir() if p.suffix == ".json") == [made.json_path.name]


def test_no_temp_files_are_left_and_a_failed_write_leaves_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    alert(tmp_path)
    assert sorted(p.suffix for p in tmp_path.iterdir()) == [".json", ".md"]

    def broken(_fd: int) -> None:
        raise OSError("disk full")

    other = tmp_path / "other"
    monkeypatch.setattr("os.fsync", broken)
    with pytest.raises(OSError, match="disk full"):
        alert(other)
    assert list(other.iterdir()) == []  # no partial alert and no temp file


def test_an_unknown_kind_is_refused_and_writes_nothing(tmp_path: Path) -> None:
    for kind in ("nonsense", "../../escape", "missing_source/../x", "MISSING_SOURCE", "", "missing-source"):
        with pytest.raises(ValueError, match="unknown alert kind"):
            alert(tmp_path / "alerts", kind)
    with pytest.raises(ValueError, match="unknown alert kind"):
        alert(tmp_path / "alerts", None)  # type: ignore[arg-type]
    assert list(tmp_path.iterdir()) == []  # the kind is checked before the folder is created


def test_the_file_name_comes_from_the_kind_table_not_from_the_caller(tmp_path: Path) -> None:
    for kind, spec in ALERT_KINDS.items():
        made = alert(tmp_path, kind)
        assert made.json_path.name == f"20261222T093000Z-run3-{spec.slug}.json"
        assert set(spec.slug) <= set("abcdefghijklmnopqrstuvwxyz-")


@pytest.mark.parametrize("run", ["../../evil", "..\\..\\evil", "a/b", "c:\\x", "run 1*?", "", "...", "\x00", "r" * 500])
def test_a_hostile_run_label_stays_inside_the_alerts_folder(tmp_path: Path, run: str) -> None:
    folder = tmp_path / "alerts"
    made = alert(folder, run=run)
    assert made.json_path.parent == folder and made.md_path.parent == folder
    assert [p.parent for p in tmp_path.rglob("*") if p.is_file()] == [folder, folder]
    assert len(made.json_path.name) < 100
    assert alerts_json(made)["run"] == safe_text(run, 80)  # the label itself is kept, made safe, in the record


def test_a_file_name_stays_short_so_a_deep_workspace_stays_under_the_windows_path_limit(tmp_path: Path) -> None:
    longest = max(len(spec.slug) for spec in ALERT_KINDS.values())
    for kind in ALERT_KINDS:
        made = alert(tmp_path, kind, run="r" * 500)
        assert len(made.json_path.name) <= len("20261222T093000Z-") + 24 + 1 + longest + len(".json")
        assert len(made.md_path.name) <= 17 + 24 + 1 + longest + len(".md")


def test_hostile_text_becomes_one_safe_line_in_both_files(tmp_path: Path) -> None:
    nasty = "bad\n# Forged heading\r\x1b[31mred\x1b[0m \u202eevil \x00 end"
    made = alert(tmp_path, message=nasty, details=[nasty, "~~~~", "x" * 5000], files=[nasty])
    data = alerts_json(made)
    for text in [data["message"], *data["details"], *data["files"]]:
        assert text.isprintable() and "\n" not in text and "\x1b" not in text and "\u202e" not in text
        assert len(text) <= 300
    md = made.md_path.read_text(encoding="utf-8")
    assert "\x1b" not in md and "\r" not in md and "\u202e" not in md and "\x00" not in md
    assert not any(line.startswith("# Forged") for line in md.splitlines())
    assert "\\n# Forged heading" in md  # shown escaped, so a person sees what the file held


def test_content_cannot_close_the_code_fence_in_the_md(tmp_path: Path) -> None:
    md = alert(tmp_path, details=["~~~", "~~~~", "ok"]).md_path.read_text(encoding="utf-8")
    assert "~~~~~\n~~~\n~~~~\nok\n~~~~~" in md  # the fence is longer than any tilde run inside it


def test_long_lists_and_long_lines_are_clipped(tmp_path: Path) -> None:
    details = [f"line {i}" for i in range(MAX_DETAIL_LINES + 25)]
    data = alerts_json(alert(tmp_path, details=details))
    assert len(data["details"]) == MAX_DETAIL_LINES + 1
    assert data["details"][-1] == "... and 25 more"
    assert alerts_json(alert(tmp_path, message="m" * 5000))["message"].endswith("...")


def test_a_bare_string_is_one_detail_not_a_list_of_characters(tmp_path: Path) -> None:
    assert alerts_json(alert(tmp_path, details="just one line"))["details"] == ["just one line"]  # type: ignore[arg-type]


def test_secrets_are_redacted_wherever_they_appear(tmp_path: Path) -> None:
    made = alert(tmp_path, message=f"key {FAKE_KEY} here", details=[f"header {FAKE_KEY!r}"], files=[FAKE_KEY])
    blob = made.json_path.read_text(encoding="utf-8") + made.md_path.read_text(encoding="utf-8")
    assert "NOTAREALKEY" not in blob and "[redacted]" in blob


def test_a_secret_in_a_file_header_does_not_reach_the_alert(inbox: Path, loaded: Loaded, tmp_path: Path) -> None:
    # resolve_columns echoes the header names it finds; a key pasted into a header must not leave the process.
    (inbox / "source_a_dealer.csv").write_text(f"{FAKE_KEY},listed,thing\nA-1,x,y\n", encoding="utf-8")
    result = check(inbox, loaded)
    made = write_preflight_alerts(result, tmp_path / "alerts", run="run3", run_date="2026-12-22", now=NOW)
    blob = repr(result) + "".join(m.json_path.read_text(encoding="utf-8") + m.md_path.read_text(encoding="utf-8") for m in made)
    assert result.exit_code == 2 and "NOTAREALKEY" not in blob


def test_the_alert_never_holds_a_whole_file(inbox: Path, loaded: Loaded, tmp_path: Path) -> None:
    rows = [f"A-{n},{'z' * 400}" for n in range(200)]
    (inbox / "source_a_dealer.csv").write_text("\n".join(["id,x", *rows]) + "\n", encoding="utf-8")
    result = check(inbox, loaded)
    (made,) = write_preflight_alerts(result, tmp_path / "alerts", run="r", run_date="2026-12-22", now=NOW)
    assert len(made.json_path.read_text(encoding="utf-8")) < 4000
    assert "zzzzzzzzzzzzzzzzzzzzzzzz" not in made.md_path.read_text(encoding="utf-8")


def test_the_json_is_plain_ascii(tmp_path: Path) -> None:
    made = alert(tmp_path, message="caf\u00e9 \u4e2d\u6587")
    raw = made.json_path.read_bytes()
    assert raw.isascii() and json.loads(raw)["message"] == "caf\u00e9 \u4e2d\u6587"


def test_safe_text() -> None:
    assert safe_text("plain") == "plain"
    assert safe_text("a\nb\tc") == "a\\nb\\tc"
    assert safe_text("a\\nb") == "a\\\\nb"  # a typed backslash and n ...
    assert safe_text("a\\nb") != safe_text("a\nb")  # ... differs from a real newline
    assert safe_text("C:\\tmp") != safe_text("C:\ttmp")
    assert safe_text("\\\n") == "\\\\\\n"  # backslash then newline: the backslash is doubled, the newline escaped
    assert safe_text("x" * 20, 10) == "xxxxxxx..."
    assert safe_text(None) == "None"
    assert safe_text(f"k={FAKE_KEY}") == "k=[redacted]"
    assert safe_text("e\u0301") == "e\u0301"  # a printable combining mark is kept


def test_a_typed_backslash_n_and_a_real_newline_differ_in_both_files(tmp_path: Path) -> None:
    typed = alert(tmp_path / "typed", message="a\\nb")
    real = alert(tmp_path / "real", message="a\nb")
    assert alerts_json(typed)["message"] == "a\\\\nb"
    assert alerts_json(real)["message"] == "a\\nb"
    assert alerts_json(typed)["message"] != alerts_json(real)["message"]
    assert typed.md_path.read_text(encoding="utf-8") != real.md_path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------------------------------------
# The no-hard-link route and failed writes
# ---------------------------------------------------------------------------------------------------------


def no_hard_links(*_a: Any, **_k: Any) -> None:
    raise OSError(errno.EINVAL, "this file system has no hard links")


def test_without_hard_links_alerts_still_get_distinct_names_and_leave_no_temp_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "link", no_hard_links)
    first = alert(tmp_path, message="first")
    first_bytes = (first.json_path.read_bytes(), first.md_path.read_bytes())
    second = alert(tmp_path, message="second")
    third = alert(tmp_path, message="third")
    assert len({first.json_path, second.json_path, third.json_path}) == 3
    assert (first.json_path.read_bytes(), first.md_path.read_bytes()) == first_bytes
    assert [alerts_json(a)["message"] for a in (first, second, third)] == ["first", "second", "third"]
    assert sorted(p.suffix for p in tmp_path.iterdir()) == [".json"] * 3 + [".md"] * 3
    assert all(p.stat().st_size > 0 for p in tmp_path.iterdir())


def test_without_hard_links_a_failed_move_leaves_no_empty_file_and_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_a: Any, **_k: Any) -> None:
        raise OSError(errno.EIO, "disk error")

    monkeypatch.setattr(os, "link", no_hard_links)
    monkeypatch.setattr(os, "replace", broken)
    with pytest.raises(OSError, match="disk error"):
        alert(tmp_path)
    assert list(tmp_path.iterdir()) == []  # no 0-byte alert and no temp file


def test_a_failed_md_write_removes_the_json_and_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = alerts_module._publish
    calls: list[Path] = []

    def md_fails(data: bytes, directory: Path, destination: Path) -> bool:
        calls.append(destination)
        if destination.suffix == ".md":
            raise OSError(errno.ENOSPC, "no space left")
        return real(data, directory, destination)

    monkeypatch.setattr(alerts_module, "_publish", md_fails)
    with pytest.raises(OSError, match="no space left"):
        alert(tmp_path)
    assert [c.suffix for c in calls] == [".json", ".md"]
    assert list(tmp_path.iterdir()) == []  # the json written a moment before is gone: no alert with only one file


def test_a_failed_md_write_leaves_earlier_alerts_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    earlier = alert(tmp_path, message="earlier")
    before = (earlier.json_path.read_bytes(), earlier.md_path.read_bytes())
    real = alerts_module._publish

    def md_fails(data: bytes, directory: Path, destination: Path) -> bool:
        if destination.suffix == ".md":
            raise OSError(errno.EACCES, "denied")
        return real(data, directory, destination)

    monkeypatch.setattr(alerts_module, "_publish", md_fails)
    with pytest.raises(OSError, match="denied"):
        alert(tmp_path, message="later")
    assert (earlier.json_path.read_bytes(), earlier.md_path.read_bytes()) == before
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([earlier.json_path.name, earlier.md_path.name])


# ---------------------------------------------------------------------------------------------------------
# Paths are shown relative to the workspace root, and never resolved
# ---------------------------------------------------------------------------------------------------------


def test_display_path(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: Any, **_k: Any) -> None:
        raise AssertionError("a path must never be resolved for display")

    monkeypatch.setattr(Path, "resolve", boom)
    assert display_path(FAKE_ROOT / "data" / "day2", FAKE_ROOT) == "data/day2"
    assert display_path(FAKE_ROOT, FAKE_ROOT) == "."
    assert display_path(OUTSIDE / "day2", FAKE_ROOT) == str(OUTSIDE / "day2")  # absolute, outside the root: as given
    assert display_path(str(FAKE_ROOT / "data"), None) == str(FAKE_ROOT / "data")  # no root: as given
    assert display_path(Path("data") / "day2", FAKE_ROOT) == "data/day2"  # relative: forward slashes on every OS
    assert display_path(Path("data") / "day2", None) == "data/day2"
    assert display_path("data/day2", None) == "data/day2"
    assert display_path("data/../day2", FAKE_ROOT) == "data/../day2"


@pytest.mark.skipif(not sys.platform.startswith("win"), reason="a backslash separates folders only on Windows")
def test_display_path_reads_a_backslash_relative_path_as_a_path() -> None:
    assert display_path("data\\day2", FAKE_ROOT) == "data/day2"


def test_an_absolute_inbox_inside_the_root_is_shown_relative(loaded: Loaded, tmp_path: Path) -> None:
    inside = loaded.root / "data" / "nowhere"
    result = check(inside, loaded)
    assert result.exit_code == 2
    assert messages(result) == ["missing_source: inbox (data/nowhere)"]
    assert result.problems[0].file == "data/nowhere"
    (made,) = write_preflight_alerts(result, tmp_path / "alerts", run="run3", run_date="2026-12-22", now=NOW)
    blob = made.json_path.read_text(encoding="utf-8") + made.md_path.read_text(encoding="utf-8")
    assert "data/nowhere" in blob
    assert str(loaded.root) not in blob and loaded.root.as_posix() not in blob
    assert str(loaded.root) not in repr(result)


def test_an_inbox_outside_the_root_is_shown_as_given(loaded: Loaded) -> None:
    result = check(OUTSIDE, loaded)
    assert messages(result) == [f"missing_source: inbox ({OUTSIDE})"]  # backslashes of a Windows path stay single
    assert result.problems[0].file == str(OUTSIDE)
    relative = check(Path("no") / "such" / "inbox", loaded)
    assert messages(relative) == ["missing_source: inbox (no/such/inbox)"]  # relative: forward slashes


def test_a_long_inbox_path_is_clipped_from_the_left_and_keeps_its_end(loaded: Loaded) -> None:
    long_inbox = OUTSIDE / ("a" * 50) / ("b" * 50) / ("c" * 50) / "the-inbox"
    assert len(str(long_inbox)) > 150
    result = check(long_inbox, loaded)
    shown = result.problems[0].file
    assert len(shown) == 120  # the limit is unchanged
    assert shown.startswith("...") and shown.endswith(str(Path("c" * 50) / "the-inbox"))
    assert shown[3:] == str(long_inbox)[-117:]
    assert messages(result) == [f"missing_source: inbox ({shown})"]


def test_the_alert_does_not_escape_a_problem_a_second_time(loaded: Loaded, tmp_path: Path) -> None:
    long_inbox = OUTSIDE / ("a" * 60) / ("b" * 60) / "the-inbox"
    result = check(long_inbox, loaded)
    (made,) = write_preflight_alerts(result, tmp_path / "alerts", run="run3", run_date="2026-12-22", now=NOW)
    data = alerts_json(made)
    assert data["files"] == [result.problems[0].file]  # a path: its backslashes and its end are kept
    assert data["files"][0].startswith("...") and data["files"][0].endswith("the-inbox")
    assert data["message"] == result.problems[0].message
    assert data["details"] == [str(result.problems[0])]


def test_a_backslash_in_a_reason_is_escaped_once_on_its_way_to_the_alert(tmp_path: Path) -> None:
    reason = safe_text("bad\\header\nsecond line")  # what preflight builds: escaped once
    assert reason == "bad\\\\header\\nsecond line"
    problem = Problem("unreadable_source", "unreadable_source: source_a (a.csv)", reason, 2, "a.csv")
    result = PreflightResult(False, 2, (problem,), ())
    (made,) = write_preflight_alerts(result, tmp_path / "alerts", run="run3", run_date="2026-12-22", now=NOW)
    data = alerts_json(made)
    assert data["details"] == [str(problem)]  # the alert adds no second layer of escaping
    assert data["message"] == problem.message and data["files"] == ["a.csv"]


def test_a_result_repr_carries_no_local_path(inbox: Path, loaded: Loaded) -> None:
    result = check(inbox, loaded)
    assert result.ok and str(inbox) not in repr(result) and inbox.as_posix() not in repr(result)
    assert result.inputs[0].path == inbox / "source_a_dealer.csv"  # still there for the run to use


def test_safe_path_keeps_separators_but_escapes_control_characters() -> None:
    assert safe_path("C:\\work\\in") == "C:\\work\\in"
    assert safe_path("a\nb\x1b") == "a\\nb\\x1b"
    assert safe_path(f"x/{FAKE_KEY}") == "x/[redacted]"


def test_safe_path_clips_from_the_left_and_safe_text_from_the_right() -> None:
    path = "/".join(["folder"] * 30) + "/inbox"
    assert safe_path(path, 40) == "..." + path[-37:]
    assert len(safe_path(path, 40)) == 40 and safe_path(path, 40).endswith("/folder/inbox")
    assert safe_path("x" * 5000, 50) == "..." + "x" * 47
    assert safe_path(path, len(path)) == path  # at the limit: not clipped
    assert safe_text(path, 40) == path[:37] + "..."  # text keeps its start
    assert safe_path("D:\\" + "q" * 500 + "\\inbox", 30).endswith("q\\inbox")


def test_a_key_shape_at_the_cut_is_still_redacted() -> None:
    # A small limit cuts the raw text inside the key. Redacting first means the cut then sees "[redacted]", not the
    # key's last characters (cutting first would drop the "sk-ant-" and leave "...67890" unredacted).
    assert safe_path(FAKE_KEY, 8) == "...cted]"
    assert "NOTAREAL" not in safe_path("p" * 300 + FAKE_KEY, 40) + safe_text(FAKE_KEY + "t" * 300, 40)


def test_file_names_from_the_config_keep_their_backslashes(inbox: Path, loaded: Loaded) -> None:
    name = "sub\\source_a_dealer.csv"
    odd = with_source(loaded, "source_a", file=name)  # model_copy skips the config's own check
    result = check(inbox, odd)
    assert messages(result) == [f"missing_source: source_a ({name})"]
    assert result.problems[0].file == name
    optional = check(inbox, odd, optional=("source_a", "changes", "replies"))
    assert any(f"{name} not found" in w for w in optional.warnings)


def test_config_files_in_a_config_failure_keep_their_backslashes() -> None:
    name = "config\\bots.yaml"
    result = config_failure(ConfigError(name, "bots.writer.effort", "must be one of low, medium"))
    assert messages(result) == [f"config_invalid: {name}"]
    assert result.problems[0].file == name


def test_files_in_an_alert_keep_their_backslashes_and_their_end(tmp_path: Path) -> None:
    made = alert(tmp_path, files=["C:\\inbox\\" + "d" * 400 + "\\file.csv", "plain\\name.csv"], message="C:\\x")
    data = alerts_json(made)
    assert data["files"][1] == "plain\\name.csv"
    assert data["files"][0].startswith("...") and data["files"][0].endswith("\\file.csv") and len(data["files"][0]) == 300
    assert data["message"] == "C:\\\\x"  # a raw message is escaped once, by write_alert
    assert alerts_json(alert(tmp_path, message="C:\\\\x", escaped=True))["message"] == "C:\\\\x"  # an escaped one is not
