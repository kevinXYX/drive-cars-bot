"""The lint and type tools are pinned in three places that must agree: the ``dev`` extra in pyproject.toml, the lock
``requirements-dev.lock`` (every package the two tools pull in, one exact version each) and the CI workflow."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
ENTRY = re.compile(r"([A-Za-z0-9._-]+)==([0-9][A-Za-z0-9.]*)(?: ; [^;]+)?")


def _name(raw: str) -> str:
    return re.sub(r"[-_.]+", "-", raw).lower()


def _pins(lines: list[str]) -> dict[str, str]:
    """``name==version`` lines as {name: version}, names in one spelling; anything else (comments aside) is a failure."""
    found: dict[str, str] = {}
    for line in lines:
        if not line.strip() or line.startswith("#"):
            continue
        match = ENTRY.fullmatch(line.strip())
        assert match, f"not a name==version line: {line!r}"
        found[_name(match.group(1))] = match.group(2)
    return found


def _lock(name: str) -> tuple[list[str], dict[str, str]]:
    lines = (REPO_ROOT / name).read_text(encoding="utf-8").splitlines()
    return lines, _pins(lines)


def _dev_extra() -> dict[str, str]:
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    return _pins(project["optional-dependencies"]["dev"])


def test_the_dev_extra_pins_each_tool_to_the_version_the_locks_hold() -> None:
    extra = _dev_extra()
    dev_lock = _lock("requirements-dev.lock")[1]
    runtime_lock = _lock("requirements.lock")[1]
    assert {"pytest", "ruff", "mypy"} <= extra.keys(), extra
    for tool in ("ruff", "mypy"):
        assert dev_lock.get(tool) == extra[tool], (tool, extra[tool], dev_lock.get(tool))
    assert runtime_lock["pytest"] == extra["pytest"]  # pytest has always been pinned in requirements.lock


def test_the_dev_lock_lists_one_version_per_package_and_not_drivecars() -> None:
    lines, entries = _lock("requirements-dev.lock")
    assert "drivecars" not in entries
    assert len([line for line in lines if line and not line.startswith("#")]) == len(entries)  # no package twice
    assert {"ruff", "mypy", "mypy-extensions", "pathspec", "typing-extensions"} <= entries.keys()
    assert lines[0].startswith("#") and any("Generated" in line for line in lines)  # the header says how and when


def test_the_workflow_installs_the_dev_extra_under_its_lock_and_runs_both_checks() -> None:
    workflow = (REPO_ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
    runs = [line.split("run:", 1)[1].strip() for line in workflow.splitlines() if "run:" in line]
    assert any("pip install" in r and "-c requirements-dev.lock" in r and '".[dev]"' in r for r in runs), runs
    assert "ruff check ." in runs and "mypy drivecars" in runs, runs
    assert "requirements-dev.lock" in workflow.split("cache-dependency-path:", 1)[1].split("- name:", 1)[0]
