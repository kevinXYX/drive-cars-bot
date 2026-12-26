"""Copy the repo's input folders into a test workspace, leaving out what a local run left behind.

The run scripts write ``data/run3`` (the third run's inbox, made from day2), and the commands that edit config or a
bot file keep a ``<name>.bak-<stamp>`` copy beside it. Both are git-ignored, but they sit inside the folders the
tests copy. A workspace that took them would not be the repo's: a test that makes its own ``data/run3`` would fail
on the leftover, and a test that lists backups would find one it did not make. So the copy leaves them out.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable, Iterable
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1]  # the repo; a test may point it at a made-up one
INPUT_DIRS = ("config", "skills", "bots", "data")  # the inputs; everything else in a workspace is run output
RUN_OUTPUT_INBOXES = ("run3",)  # inbox folders the run scripts write directly under data/
BACKUP_MARK = ".bak-"  # in the name of every backup the edit commands keep


def leftovers(data_dir: Path) -> Callable[[str, list[str]], set[str]]:
    """A ``shutil.copytree`` ignore: backups anywhere, and the run scripts' inboxes directly under ``data_dir``."""

    def ignore(directory: str, names: list[str]) -> set[str]:
        skipped = {name for name in names if BACKUP_MARK in name}
        if Path(directory) == data_dir:
            skipped |= {name for name in names if name in RUN_OUTPUT_INBOXES}
        return skipped

    return ignore


def copy_inputs(
    dest: Path, names: Iterable[str] = INPUT_DIRS, *, source: Path | None = None, missing_ok: bool = False
) -> Path:
    """Copy each ``source/<name>`` folder (``SOURCE`` by default) to ``dest/<name>``, without the leftovers.

    A folder that does not exist raises, unless ``missing_ok``. Returns ``dest``.
    """
    top = SOURCE if source is None else source
    for name in names:
        src = top / name
        if missing_ok and not src.is_dir():
            continue
        shutil.copytree(src, dest / name, ignore=leftovers(top / "data"))
    return dest
