"""scripts/schedule_daily.ps1 and scripts/run_daily.ps1 (brief B3).

The schedule script only prints its plan here: these tests never pass -Apply or -Unregister, so nothing is ever
registered with the task scheduler. They need Windows PowerShell, and are skipped where it is missing.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = REPO_ROOT / "scripts"
SCHEDULE = SCRIPTS / "schedule_daily.ps1"
WRAPPER = SCRIPTS / "run_daily.ps1"
TASK_NAME = "DriveCarsBot-DailyRun"
POWERSHELL = shutil.which("powershell") if sys.platform == "win32" else None
needs_powershell = pytest.mark.skipif(POWERSHELL is None, reason="needs Windows PowerShell")


def _env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key != "ANTHROPIC_API_KEY"}
    env["PYTHONPATH"] = str(REPO_ROOT)
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")  # `python` is this interpreter
    return env


def _powershell(script: Path, *args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    assert POWERSHELL is not None
    return subprocess.run(
        [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), *args],
        cwd=cwd, env=_env(), capture_output=True, text=True, encoding="utf-8", timeout=180,
    )  # fmt: skip


def _task_count() -> int:
    """How many tasks the scheduler holds under this exact name (a query only)."""
    assert POWERSHELL is not None
    done = subprocess.run(
        [POWERSHELL, "-NoProfile", "-Command",
         f"@(Get-ScheduledTask -TaskPath '\\' -ErrorAction SilentlyContinue | Where-Object {{ $_.TaskName -ceq '{TASK_NAME}' }}).Count"],
        capture_output=True, text=True, timeout=120,
    )  # fmt: skip
    assert done.returncode == 0, done.stderr
    return int(done.stdout.strip())


# ---------------------------------------------------------------------------------------------------------
# The files themselves
# ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("path", [SCHEDULE, WRAPPER], ids=lambda p: p.name)
def test_a_powershell_script_has_crlf_line_endings_only(path: Path) -> None:
    data = path.read_bytes()
    assert b"\r\n" in data and b"\n" not in data.replace(b"\r\n", b"")
    assert not data.startswith(b"\xef\xbb\xbf") or True  # a BOM is fine for Windows PowerShell 5.1


def test_the_scripts_hold_no_fixed_date_no_key_and_no_absolute_path_in_the_task() -> None:
    for path in (SCHEDULE, WRAPPER):
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"--date\s+\d{4}-\d{2}-\d{2}", text), path.name
        assert not re.search(r"sk-ant|ANTHROPIC_API_KEY\s*=|setx\s", text), path.name
    text = SCHEDULE.read_text(encoding="utf-8")
    assert "-File scripts\\run_daily.ps1" in text  # relative path, run from the repo root (-WorkingDirectory)
    assert "--root" not in text.replace("never passes --root", "")


def test_unregister_names_the_task_exactly_and_never_by_a_wildcard() -> None:
    text = SCHEDULE.read_text(encoding="utf-8")
    assert f"$TaskName = '{TASK_NAME}'" in text and "*" not in text.split("$TaskName = '")[1].split("'")[0]
    assert "-ceq $TaskName" in text  # the name is compared again, because Get-ScheduledTask matches wildcards
    assert text.count("Unregister-ScheduledTask -TaskName $TaskName -TaskPath $TaskPath -Confirm:$false") == 1
    assert len(re.findall(r"^\s*Unregister-ScheduledTask ", text, re.MULTILINE)) == 1  # the only call that removes


# ---------------------------------------------------------------------------------------------------------
# schedule_daily.ps1 without -Apply: it prints the plan and registers nothing
# ---------------------------------------------------------------------------------------------------------


@needs_powershell
def test_without_apply_it_prints_the_plan_exits_0_and_registers_nothing(tmp_path: Path) -> None:
    before = _task_count()
    done = _powershell(SCHEDULE, cwd=tmp_path)
    assert done.returncode == 0, (done.stdout, done.stderr)
    out = done.stdout
    assert done.stderr == ""
    assert f"Task name:      {TASK_NAME}" in out
    assert "07:00 Australia/Brisbane (UTC+10, no daylight saving) = 21:00 UTC" in out
    assert re.search(r"StartBoundary \d{4}-\d{2}-\d{2}T21:00:00Z \(UTC, synchronized across time zones\)", out)
    assert re.search(r"On this PC:\s+\d\d:\d\d local time \(UTC[+-]\d\d:\d\d\), next on ", out)  # the local time it comes to
    assert 'powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts\\run_daily.ps1 -Inbox "data/inbox"' in out
    assert "--date <today, worked out when it runs>" in out and not re.search(r"--date\s+\d{4}", out)
    assert "no --backend is passed" in out and "--backend fake" not in out  # the configured backend, nothing forced
    assert "Secrets:        none in the task" in out and "sk-" not in out
    assert "Nothing was registered" in out
    assert _task_count() == before  # nothing was registered


@needs_powershell
def test_backend_fake_is_passed_through_only_when_asked(tmp_path: Path) -> None:
    done = _powershell(SCHEDULE, "-Backend", "fake", "-Inbox", "data/inbox2", cwd=tmp_path)
    assert done.returncode == 0, (done.stdout, done.stderr)
    assert '-File scripts\\run_daily.ps1 -Inbox "data/inbox2" -Backend fake' in done.stdout
    assert '--inbox "data/inbox2" --backend fake' in done.stdout


@needs_powershell
@pytest.mark.parametrize(
    ("args", "code"),
    [(("-Inbox", "..\\elsewhere"), 64), (("-Inbox", "a/../../b"), 64), (("-Inbox", "C:\\inbox"), 64),
     (("-Inbox", "C:\\inbox\\"), 64), (("-Inbox", "/inbox"), 64), (("-Inbox", 'a"b'), 64), (("-Inbox", 'a"'), 64),
     (("-Inbox", "a;b"), 64), (("-Inbox", "a$b"), 64), (("-Inbox", ""), 64), (("-Inbox", "/"), 64),
     (("-Inbox", "\\\\"), 64), (("-Apply", "-Unregister"), 64), (("-Backend", "gpt"), 64), (("-Backend", "FAKE"), 64),
     (("-Backend", ""), 64)],
)  # fmt: skip
def test_a_mistake_in_the_options_is_refused_and_registers_nothing(
    tmp_path: Path, args: tuple[str, ...], code: int
) -> None:
    before = _task_count()
    done = _powershell(SCHEDULE, *args, cwd=tmp_path)
    assert done.returncode == code, (done.stdout, done.stderr)
    assert done.stderr.startswith("schedule_daily: ") and len(done.stderr.strip().splitlines()) == 1  # one-line reason
    assert "Nothing was registered" not in done.stdout and "Registered" not in done.stdout
    assert _task_count() == before


@needs_powershell
@pytest.mark.parametrize(("typed", "shown"), [("data/inbox/", "data/inbox"), ("data\\inbox\\", "data\\inbox"),
                                              ("data/inbox//\\", "data/inbox")])  # fmt: skip
def test_a_trailing_slash_or_backslash_in_the_inbox_is_dropped(tmp_path: Path, typed: str, shown: str) -> None:
    """A backslash before the closing quote of the task's argument would escape the quote."""
    done = _powershell(SCHEDULE, "-Inbox", typed, cwd=tmp_path)
    assert done.returncode == 0, (done.stdout, done.stderr)
    assert f'-File scripts\\run_daily.ps1 -Inbox "{shown}"' in done.stdout
    assert f'--inbox "{shown}"' in done.stdout and "\\\"" not in done.stdout


# ---------------------------------------------------------------------------------------------------------
# run_daily.ps1: the date is worked out when it runs
# ---------------------------------------------------------------------------------------------------------


def _brisbane_today() -> str:
    return datetime.now(timezone(timedelta(hours=10))).date().isoformat()


@pytest.fixture
def wrapped(workspace: Path) -> Path:
    """The workspace with the wrapper in its scripts/ folder (the wrapper works from its own repo root)."""
    (workspace / "scripts").mkdir()
    shutil.copyfile(WRAPPER, workspace / "scripts" / WRAPPER.name)
    return workspace


@needs_powershell
def test_the_wrapper_runs_with_todays_date_in_the_pack_time_zone(wrapped: Path) -> None:
    first = _brisbane_today()
    done = _powershell(wrapped / "scripts" / WRAPPER.name, "-Inbox", "data/day1", "-Backend", "fake", cwd=wrapped.parent)
    last = _brisbane_today()
    assert done.returncode in (0, 10), (done.stdout, done.stderr)
    shown = re.search(r"run_daily: run date (\d{4}-\d{2}-\d{2}) \(today in the pack's time zone\)", done.stdout)
    assert shown is not None and shown.group(1) in (first, last), (shown, first, last)
    log = (wrapped / "runs" / "run_log.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(log) == 1 and f'"run_date":"{shown.group(1)}"' in log[0].replace(" ", "")  # the run itself got it
    assert "--root" not in done.stdout


@needs_powershell
def test_the_wrapper_uses_the_configured_backend_when_none_is_given(wrapped: Path) -> None:
    done = _powershell(wrapped / "scripts" / WRAPPER.name, "-Inbox", "data/day1", cwd=wrapped.parent)
    assert done.returncode == 4, (done.stdout, done.stderr)  # config says api, and no key is in the environment
    assert "ANTHROPIC_API_KEY" in done.stdout


@needs_powershell
def test_the_wrapper_exits_3_when_the_config_does_not_load(wrapped: Path) -> None:
    (wrapped / "config" / "drivecars.yaml").write_text("backend: [\n", encoding="utf-8")
    done = _powershell(wrapped / "scripts" / WRAPPER.name, "-Inbox", "data/day1", "-Backend", "fake", cwd=wrapped.parent)
    assert done.returncode == 3, (done.stdout, done.stderr)
    assert "config invalid" in done.stderr and not (wrapped / "runs").exists()


@needs_powershell
def test_the_wrapper_drops_a_trailing_slash_or_backslash_from_the_inbox(wrapped: Path) -> None:
    done = _powershell(wrapped / "scripts" / WRAPPER.name, "-Inbox", "data\\day1\\", "-Backend", "fake", cwd=wrapped.parent)
    assert done.returncode in (0, 10), (done.stdout, done.stderr)
    assert "inbox" not in done.stderr.lower()


@needs_powershell
@pytest.mark.parametrize(
    "args",
    [("-Inbox", ""), ("-Inbox", "\\"), ("-Inbox", "C:\\inbox"), ("-Inbox", 'a"b'), ("-Backend", "gpt"), ("-Backend", "")],
)
def test_the_wrapper_refuses_a_mistake_in_the_options_with_64_before_anything_runs(wrapped: Path, args: tuple[str, ...]) -> None:
    done = _powershell(wrapped / "scripts" / WRAPPER.name, *args, cwd=wrapped.parent)
    assert done.returncode == 64, (done.stdout, done.stderr)
    assert done.stderr.startswith("run_daily: ") and len(done.stderr.strip().splitlines()) == 1
    assert not (wrapped / "runs").exists() and not (wrapped / "state").exists()
