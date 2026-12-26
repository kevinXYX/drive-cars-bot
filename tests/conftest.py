"""Shared fixtures: an isolated workspace per test and an in-process CLI runner."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from _inputs import copy_inputs

WORKSPACE_DIRS = ("config", "skills", "bots", "data")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Skip tests marked live unless the run selects them with -m live."""
    if "live" in (config.option.markexpr or ""):
        return
    skip_live = pytest.mark.skip(reason="calls a real Claude backend; run with -m live")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip_live)


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A temp copy of the repo's config, skills, bots and data, with no API key in the environment.

    A local run's leftovers (data/run3, *.bak-* backups) are not copied: see ``_inputs``.
    """
    copy_inputs(tmp_path, WORKSPACE_DIRS, missing_ok=True)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def run_cli(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> Callable[..., tuple[int, str, str]]:
    """Run the CLI in-process against the workspace. Returns (exit code, stdout, stderr)."""
    from drivecars.cli import main

    def _run(*argv: str) -> tuple[int, str, str]:
        code = main(["--root", str(workspace), *argv])
        out, err = capsys.readouterr()
        return code, out, err

    return _run
