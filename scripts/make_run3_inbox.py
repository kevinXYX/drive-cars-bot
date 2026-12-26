"""Make the Run 3 inbox: a copy of the Day 2 inbox with Source C left out (standard library only).

Run 3 of the test is Day 2 again with one listing source file removed, and it must fail cleanly (exit 2, an alert,
no state change). This script builds that inbox from data/day2 into data/run3, which git ignores.

    python scripts/make_run3_inbox.py
    python scripts/make_run3_inbox.py --src data/day2 --dest data/run3 --drop source_c_classifieds.csv

A relative path is read from the repo root (the folder above scripts/), whatever the current folder is, and every
path is printed as typed. The script can be run any number of times and always leaves the same result: it copies the
Day 2 files over the destination, removes any other file there, and never touches the Day 2 folder. It refuses a
destination that holds a sub-folder, that is a symbolic link or a junction (a listing of a link lists the folder it
points at, so the clean-up would delete that folder's files), or that is the source or inside it (or the source inside
it), and it never deletes a folder.

Exit codes: 0 done, 1 the inbox could not be made (a line says why), 64 a mistake on the command line.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path
from typing import NoReturn

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SRC = "data/day2"
DEFAULT_DEST = "data/run3"
DEFAULT_DROP = "source_c_classifieds.csv"  # Source C's file name in config/sources.yaml
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 64  # a mistake on the command line (exit 2 is the run's input fail-safe, so it is never used here)


class InboxError(Exception):
    """The inbox could not be made; the message says why."""


def make_run3_inbox(src: Path, dest: Path, drop: str = DEFAULT_DROP) -> list[str]:
    """Copy every file of ``src`` except ``drop`` into ``dest``; returns the copied file names, sorted.

    ``dest`` ends up holding exactly those files (a stale or changed file there is replaced or removed). Nothing in
    ``src`` is changed, and no folder is deleted.
    """
    if not drop or Path(drop).name != drop:
        raise InboxError(f"--drop must be one file name, not a path: {drop!r}")
    if not src.is_dir():
        raise InboxError("the Day 2 folder does not exist")
    if dest.is_symlink() or os.path.isjunction(dest):
        raise InboxError("the destination is a link (a symbolic link or a junction); give a real folder, not a link to one")
    src_real, dest_real = src.resolve(), dest.resolve()
    if dest_real == src_real or src_real in dest_real.parents or dest_real in src_real.parents:
        raise InboxError("the source and destination folders must be separate: neither may be, or sit inside, the other")
    names = sorted(entry.name for entry in src.iterdir() if entry.is_file())
    if drop not in names:
        raise InboxError(f"{drop} is not in the Day 2 folder, so there is nothing to leave out")
    keep = [name for name in names if name != drop]
    try:
        dest.mkdir(parents=True, exist_ok=True)
        stale = list(dest.iterdir())
        for entry in stale:
            if entry.is_dir():
                raise InboxError(f"the destination holds a folder ({entry.name}); this script only manages files")
        for entry in stale:
            if entry.name not in keep:
                entry.unlink()
        for name in keep:
            shutil.copyfile(src / name, dest / name)  # bytes as they are: line endings and any BOM stay
    except OSError as exc:
        raise InboxError(f"could not write the destination: {exc.strerror or type(exc).__name__}") from exc
    return keep


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(EXIT_USAGE, f"{self.prog}: error: {message}\n")


def _from_root(typed: str) -> Path:
    path = Path(typed)
    return path if path.is_absolute() else ROOT / path


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(description="Make the Run 3 inbox: Day 2 without Source C.", allow_abbrev=False)
    parser.add_argument("--src", default=DEFAULT_SRC, help=f"the Day 2 folder (default: {DEFAULT_SRC})")
    parser.add_argument("--dest", default=DEFAULT_DEST, help=f"the folder to make (default: {DEFAULT_DEST})")
    parser.add_argument("--drop", default=DEFAULT_DROP, help=f"the file to leave out (default: {DEFAULT_DROP})")
    args = parser.parse_args(argv)
    try:
        kept = make_run3_inbox(_from_root(args.src), _from_root(args.dest), args.drop)
    except InboxError as exc:
        print(f"make_run3_inbox: {exc} (--src {args.src}, --dest {args.dest})", file=sys.stderr)
        return EXIT_FAILED
    print(f"Run 3 inbox ready: {args.dest} ({len(kept)} files from {args.src}, without {args.drop})")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
