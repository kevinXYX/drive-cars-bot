"""Fixtures for the golden integration tests.

The tests drive the public entry point, ``drivecars.cli.main``, in-process on the fake backend, inside a temp
workspace that holds copies of config/, skills/, bots/ and data/. Each command runs from the workspace folder
and never passes --root, as scripts/run_all.ps1 does, so no console line carries the workspace's absolute path
unless the code leaks it.

The fake backend is wrapped so that every bot input (system text and user message) is recorded; the injection
tests read the record.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from _inputs import copy_inputs
from drivecars.cli import main
from drivecars.llm.base import LLMResult, Request, schema_json
from drivecars.llm.fake import FakeBackend
from drivecars.store import QueueRow, Store

REPO_ROOT = Path(__file__).resolve().parents[2]
COPIED_DIRS = ("config", "skills", "bots", "data")  # the inputs; everything else in a workspace is run output
DB_PREFIX = "state/drivecars.db"  # the SQLite file and its -wal and -shm; the state checksum covers them


@dataclass(frozen=True, slots=True)
class CliResult:
    argv: tuple[str, ...]
    code: int
    out: str
    err: str

    @property
    def text(self) -> str:
        return self.out + self.err


@dataclass(frozen=True, slots=True)
class BotInput:
    bot: str
    responsibility: str
    system: str
    user: str
    schema: str = ""  # the answer schema as JSON: its property names are read by the model too


# The workspace whose command is running: the patched fake backend records into its list.
_sink: list[BotInput] | None = None


class Workspace:
    """A temp copy of the pack's config, skills, bots and data, and the CLI run inside it."""

    def __init__(self, root: Path, root_arg: str | None = None) -> None:
        self.root = root
        self.root_arg = root_arg  # given: every command passes --root <root_arg> and runs from the folder above the root
        self.bot_inputs: list[BotInput] = []
        self.results: list[CliResult] = []  # every command's console text, for the path and injection checks

    # -- the CLI ------------------------------------------------------------------------------------------

    def cli(self, *argv: str) -> CliResult:
        """One command through ``main``: the exit code and the console text. Runs from the workspace folder, or
        (with ``root_arg``) from the folder above it, with ``--root`` naming the workspace."""
        global _sink
        out, err = io.StringIO(), io.StringIO()
        before, _sink = Path.cwd(), self.bot_inputs
        os.chdir(self.root.parent if self.root_arg else self.root)
        if self.root_arg:
            argv = ("--root", self.root_arg, *argv)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                try:
                    code = main(list(argv))
                except SystemExit as exc:  # argparse: a command-line mistake
                    code = exc.code if isinstance(exc.code, int) else 1
        finally:
            os.chdir(before)
            _sink = None
        result = CliResult(tuple(argv), code, out.getvalue(), err.getvalue())
        self.results.append(result)
        return result

    # -- files --------------------------------------------------------------------------------------------

    def run_dirs(self) -> set[str]:
        runs = self.root / "runs"
        return {p.name for p in runs.iterdir() if p.is_dir()} if runs.is_dir() else set()

    def new_run_dir(self, before: set[str]) -> Path | None:
        """The one run folder created since ``before`` (a ``run_dirs`` snapshot); None when there is not exactly one."""
        new = self.run_dirs() - before
        return self.root / "runs" / next(iter(new)) if len(new) == 1 else None

    def inbox_without(self, day: str, name: str, target: str) -> str:
        """A copy of data/<day> without one file, as data/<target>; returns the inbox as typed on the command line."""
        shutil.copytree(self.root / "data" / day, self.root / "data" / target)
        (self.root / "data" / target / name).unlink()
        return f"data/{target}"

    def snapshot(self) -> dict[str, str]:
        """A hash of every file in the workspace except the state database (the state checksum covers that)."""
        seen: dict[str, str] = {}
        for path in sorted(self.root.rglob("*")):
            rel = path.relative_to(self.root).as_posix()
            if path.is_file() and not rel.startswith(DB_PREFIX):
                seen[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
        return seen

    def output_files(self, *, with_db: bool = False) -> dict[str, str]:
        """Every file a command wrote (reports, alerts, activity, outbox; the database too with ``with_db``), as text."""
        found: dict[str, str] = {}
        for path in sorted(self.root.rglob("*")):
            rel = path.relative_to(self.root).as_posix()
            if not path.is_file() or rel.split("/")[0] in COPIED_DIRS:
                continue
            if rel.startswith(DB_PREFIX) and not with_db:
                continue
            found[rel] = path.read_bytes().decode("utf-8", errors="replace")
        return found

    def console_text(self) -> str:
        return "\n".join(result.text for result in self.results)

    # -- state --------------------------------------------------------------------------------------------

    @property
    def db(self) -> Path:
        return self.root / "state" / "drivecars.db"

    def store(self) -> Store:
        return Store(self.db)

    def checksum(self) -> str:
        with self.store() as store:
            return store.state_checksum()

    def queue(self) -> list[QueueRow]:
        if not self.db.exists():
            return []
        with self.store() as store:
            return store.list_queue()

    def outbox_bytes(self) -> bytes:
        path = self.root / "outbox" / "outbox.jsonl"
        return path.read_bytes() if path.is_file() else b""

    def outbox_lines(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.outbox_bytes().decode("utf-8").splitlines() if line.strip()]

    def run_log(self) -> list[dict[str, Any]]:
        path = self.root / "runs" / "run_log.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.is_file() else []


WorkspaceFactory = Callable[[], Workspace]


@pytest.fixture(scope="module")
def workspace_factory(tmp_path_factory: pytest.TempPathFactory) -> Iterator[WorkspaceFactory]:
    """Makes a fresh workspace per call. No API key is in the environment, and every bot call is recorded."""
    original = FakeBackend.send

    def recording_send(self: FakeBackend, req: Request) -> LLMResult:
        if _sink is not None:
            _sink.append(BotInput(req.bot, req.responsibility, req.system, req.user, schema_json(req.schema)))
        return original(self, req)

    def make() -> Workspace:
        root = tmp_path_factory.mktemp("dc_integration_ws")
        copy_inputs(root, COPIED_DIRS)  # without a local run's leftovers (data/run3, *.bak-* backups)
        return Workspace(root)

    with pytest.MonkeyPatch.context() as patch:
        patch.delenv("ANTHROPIC_API_KEY", raising=False)
        patch.setattr(FakeBackend, "send", recording_send)
        yield make


PackWorkspaceFactory = Callable[[str], Workspace]


@pytest.fixture(scope="module")
def pack_workspace_factory(
    tmp_path_factory: pytest.TempPathFactory, workspace_factory: WorkspaceFactory
) -> PackWorkspaceFactory:
    """Makes a fresh workspace from ``packs/<name>`` per call. Every command passes ``--root`` and runs from the
    folder above the workspace, so nothing depends on the working directory. ``workspace_factory`` is requested only
    for its patch: no API key in the environment, and every bot call recorded."""

    def make(name: str) -> Workspace:
        root = tmp_path_factory.mktemp("dc_pack_ws")
        copy_inputs(root, COPIED_DIRS, source=REPO_ROOT / "packs" / name)
        return Workspace(root, root_arg=str(root))

    return make
