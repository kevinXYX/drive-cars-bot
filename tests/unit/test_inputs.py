"""A test workspace is a copy of the repo's inputs, never of what a local run left beside them (data/run3, backups)."""

from __future__ import annotations

from pathlib import Path

import pytest

import _inputs

# One file per input folder, plus what a local run leaves in them: the run scripts' data/run3 inbox and the backups
# the edit commands keep. A run3 folder deeper down is an input like any other.
REPO_FILES = {
    "config/drivecars.yaml": "app: {}\n",
    "config/sources.yaml.bak-20261221T030405Z": "the edit commands' backup\n",
    "skills/drive-cars/SKILL.md": "skill\n",
    "bots/writer.md": "writer\n",
    "bots/writer.md.bak-20261221T030405Z-2": "a second backup made in the same second\n",
    "data/day1/source_a.csv": "day one\n",
    "data/day2/run3/source_a.csv": "an input folder that happens to be called run3\n",
    "data/run3/source_a.csv": "the run scripts' inbox\n",
}
KEPT = sorted(["config/drivecars.yaml", "skills/drive-cars/SKILL.md", "bots/writer.md", "data/day1/source_a.csv",
               "data/day2/run3/source_a.csv"])  # fmt: skip


def made_up_repo(root: Path) -> Path:
    for rel, text in REPO_FILES.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
    return root


def files(root: Path) -> list[str]:
    return sorted(path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file())


def test_the_workspace_fixture_leaves_out_a_local_runs_leftovers(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    monkeypatch.setattr(_inputs, "SOURCE", made_up_repo(tmp_path_factory.mktemp("repo")))
    workspace: Path = request.getfixturevalue("workspace")
    assert files(workspace) == KEPT


def test_a_copy_from_any_source_leaves_them_out_and_a_missing_folder_is_refused_unless_allowed(tmp_path: Path) -> None:
    pack = made_up_repo(tmp_path / "packs" / "some_pack")
    assert files(_inputs.copy_inputs(tmp_path / "ws", source=pack)) == KEPT
    with pytest.raises(FileNotFoundError):
        _inputs.copy_inputs(tmp_path / "ws2", ["evals"], source=pack)
    assert files(_inputs.copy_inputs(tmp_path / "ws3", ["evals", "bots"], source=pack, missing_ok=True)) == [
        "bots/writer.md"
    ]
