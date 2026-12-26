"""Smoke tests for the package skeleton and the test harness."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from drivecars import __version__
from drivecars.cli import COMMANDS, main

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_help_lists_the_commands(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    for name in ("run", "approve", "approvals", "bots", "dashboard"):
        assert name in out
    assert {"run", "queue", "approve", "reject", "approvals", "outbox", "reset"} <= set(COMMANDS)


def test_version_flag(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == f"drivecars {__version__}"


def test_no_command_prints_help_and_exits_64(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 64
    assert "usage: drivecars" in capsys.readouterr().out


def test_module_entry_point_runs() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "drivecars", "--help"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "approve" in result.stdout


def test_workspace_is_isolated(workspace: Path) -> None:
    assert "ANTHROPIC_API_KEY" not in os.environ
    assert (workspace / "data" / "day1" / "source_a_dealer.csv").is_file()
    assert (workspace / "data" / "day2" / "replies.csv").is_file()
    assert Path.cwd() == workspace


def test_run_cli_returns_code_and_output(run_cli: Callable[..., tuple[int, str, str]]) -> None:
    code, out, err = run_cli()
    assert code == 64
    assert "usage: drivecars" in out
    assert err == ""
