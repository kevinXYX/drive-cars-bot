"""drivecars.safe_write: the backup-then-atomic-replace helper that ``sources add`` and the ``bots`` commands share."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from drivecars import onboard, safe_write


def names(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir())


def test_save_backup_never_overwrites_an_earlier_backup(tmp_path: Path) -> None:
    path = tmp_path / "x.yaml"
    path.write_bytes(b"one")
    first = safe_write.save_backup(path, b"one", "S")
    second = safe_write.save_backup(path, b"two", "S")
    assert (first.name, second.name) == ("x.yaml.bak-S", "x.yaml.bak-S-2")
    assert (first.read_bytes(), second.read_bytes()) == (b"one", b"two")


def test_atomic_write_replaces_the_file_and_leaves_no_temp_file(tmp_path: Path) -> None:
    path = tmp_path / "x.yaml"
    path.write_bytes(b"old")
    safe_write.atomic_write(path, b"new")
    assert path.read_bytes() == b"new" and names(tmp_path) == ["x.yaml"]


def test_a_failed_replace_leaves_the_file_unchanged_with_no_temp_file_or_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "x.yaml"
    path.write_bytes(b"old")

    def refuse(*_args: object) -> None:
        raise PermissionError("replace refused")

    monkeypatch.setattr(os, "replace", refuse)
    with pytest.raises(PermissionError):
        safe_write.replace_with_backup(path, b"new", "S")
    assert path.read_bytes() == b"old" and names(tmp_path) == ["x.yaml"]


def test_onboard_still_offers_the_helper_it_used_to_define() -> None:
    assert onboard.replace_with_backup is safe_write.replace_with_backup
