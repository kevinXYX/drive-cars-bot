"""The single-run lock: an OS file lock on .drivecars-run.lock in the workspace folder.

`run`, `approve`, `reject`, `approvals` and `reset` take it (a run for the whole run, reset from before its checks to
after its last move and delete). While another process holds it they stop at once, print who holds it, change nothing
and exit 75. A dry run and the commands that only read never take it. Most tests here use
two real processes (a child holds the lock, or two runs start together), because an in-process second lock only proves
that two handles in one process clash.

Every test works in the ``workspace`` fixture on the fake backend: nothing reaches a network or a real Claude program.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import textwrap
import time
from collections.abc import Callable, Iterator
from datetime import date
from pathlib import Path

import pytest

from drivecars import cli, pipeline, runlock
from drivecars.queue import ALL, ApprovalPolicy, approve
from drivecars.store import Store

RunCli = Callable[..., tuple[int, str, str]]
StartHolder = Callable[..., "subprocess.Popen[str]"]

REPO_ROOT = Path(__file__).resolve().parents[2]
D1, D2 = "2026-12-21", "2026-12-22"
RUN1 = ("run", "--date", D1, "--inbox", "data/day1", "--label", "run1", "--backend", "fake")
RUN2 = ("run", "--date", D2, "--inbox", "data/day2", "--label", "run2", "--backend", "fake")
BUSY = "another run is in progress"

HOLDER = textwrap.dedent(
    """
    import sys
    from pathlib import Path
    from drivecars import runlock

    lock = runlock.acquire(Path(sys.argv[1]), sys.argv[2])
    if sys.argv[3]:
        lock.note_run(sys.argv[3])
    print("held", flush=True)
    sys.stdin.read()  # holds the lock until the test closes this pipe or kills the process
    """
)
HELD = textwrap.dedent(
    """
    import os
    import sys
    import time
    from pathlib import Path
    from drivecars import activity, cli

    mode, signals = sys.argv[1], Path(sys.argv[2])


    def hold_until_told() -> None:
        # This process holds the lock now: say so, then wait for the test's "go" file (generous timeout: a slow
        # machine, a busy disk), never a fixed sleep.
        (signals / f"held-{os.getpid()}").write_text("held", encoding="utf-8")
        deadline = time.monotonic() + 170
        while not (signals / "go").exists():
            if time.monotonic() > deadline:
                sys.exit(99)
            time.sleep(0.05)


    if mode == "run":
        original_started = activity.ActivityStream.run_started

        def started(self, payload):  # the run id is picked and noted, and the run has not started its work
            hold_until_told()
            original_started(self, payload)

        activity.ActivityStream.run_started = started
    else:  # reset: after its checks, just before it moves the first folder aside
        original_move = cli._move_aside

        def move(*args):
            hold_until_told()
            return original_move(*args)

        cli._move_aside = move
    sys.exit(cli.main(sys.argv[3:]))
    """
)


# ---------------------------------------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------------------------------------


def _env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key != "ANTHROPIC_API_KEY"}
    env["PYTHONPATH"] = str(REPO_ROOT)
    return env


def drivecars(ws: Path, *argv: str) -> subprocess.CompletedProcess[str]:
    """One drivecars command in its own process."""
    return subprocess.run(
        [sys.executable, "-m", "drivecars", "--root", str(ws), *argv],
        cwd=ws, env=_env(), capture_output=True, text=True, encoding="utf-8", timeout=180,
    )  # fmt: skip


def spawn_held(ws: Path, signals: Path, mode: str, *argv: str) -> subprocess.Popen[str]:
    """A drivecars command that, once it holds the lock, writes ``signals/held-<pid>`` and waits for ``signals/go``.
    ``mode`` "run": after its run id is picked and noted. ``mode`` "reset": after its checks, before its first move."""
    script = signals / "held.py"
    if not script.exists():  # once per signals folder: a second write could truncate it while a child is starting
        script.write_text(HELD, encoding="utf-8")
    return subprocess.Popen(
        [sys.executable, str(script), mode, str(signals), "--root", str(ws), *argv],
        cwd=ws, env=_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
    )  # fmt: skip


def wait_until(condition: Callable[[], bool], what: str, timeout: float = 180.0) -> None:
    """Poll until ``condition`` is true, or fail after a generous ``timeout`` (a child's start-up can be slow)."""
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.05)


def lock_file(ws: Path) -> Path:
    return ws / runlock.LOCK_NAME


def db(ws: Path) -> Path:
    return ws / "state" / "drivecars.db"


def checksum(ws: Path) -> str:
    with Store(db(ws)) as store:
        return store.state_checksum()


def tree(ws: Path) -> dict[str, str]:
    """Every file the commands write (state/, runs/, outbox/, alerts/) by relative name and content hash. The database
    files (the state checksum covers them) are left out. The lock file is in the workspace folder, so it is not here."""
    seen: dict[str, str] = {}
    for folder in ("state", "runs", "outbox", "alerts"):
        base = ws / folder
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if path.name.startswith("drivecars.db"):
                continue
            name = path.relative_to(ws).as_posix()
            seen[name] = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "folder"
    return seen


def approve_all(ws: Path) -> None:
    with Store(db(ws)) as store:
        outcomes = approve(store, ALL, by="approver", at="2026-12-21T18:00:00+10:00", policy=ApprovalPolicy())
    assert all(o.ok for o in outcomes), [o.message for o in outcomes if not o.ok]


def options(ws: Path, **kw: object) -> pipeline.RunOptions:
    kw.setdefault("backend", "fake")
    kw.setdefault("label", "test")
    return pipeline.RunOptions(root=ws, run_date=date.fromisoformat(D1), inbox="data/day1", **kw)  # type: ignore[arg-type]


@pytest.fixture
def holder(workspace: Path, tmp_path_factory: pytest.TempPathFactory) -> Iterator[StartHolder]:
    """Starts a child process that takes the lock, writes its run id and holds on until it is killed."""
    script = tmp_path_factory.mktemp("holder") / "holder.py"
    script.write_text(HOLDER, encoding="utf-8")
    started: list[subprocess.Popen[str]] = []

    def start(command: str = "run", run_id: str = "2026-12-21-held") -> subprocess.Popen[str]:
        proc = subprocess.Popen(
            [sys.executable, str(script), str(workspace), command, run_id],
            cwd=workspace, env=_env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8",
        )  # fmt: skip
        started.append(proc)
        assert proc.stdout is not None
        line = proc.stdout.readline()
        assert line.strip() == "held", line + (proc.stderr.read() if proc.poll() is not None and proc.stderr else "")
        return proc

    yield start
    for proc in started:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=60)
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe is not None:
                pipe.close()


def assert_refused(done: subprocess.CompletedProcess[str], holder_text: str) -> None:
    assert done.returncode == 75, (done.stdout, done.stderr)
    assert BUSY in done.stdout and "nothing was changed" in done.stdout and "try again when it finishes" in done.stdout
    assert "started" in done.stdout and holder_text in done.stdout
    assert done.stderr == ""
    assert "Traceback" not in done.stdout


# ---------------------------------------------------------------------------------------------------------
# Two processes: a second run, approve, reject, approvals and reset stop and change nothing
# ---------------------------------------------------------------------------------------------------------


def test_a_run_while_another_process_holds_the_lock_exits_75_and_changes_nothing(
    workspace: Path, run_cli: RunCli, holder: StartHolder
) -> None:
    assert run_cli(*RUN1)[0] == 0
    approve_all(workspace)
    before = (checksum(workspace), tree(workspace))
    holder("run", "2026-12-21-held-by-test")
    done = drivecars(workspace, *RUN2)
    assert_refused(done, "run 2026-12-21-held-by-test")
    assert (checksum(workspace), tree(workspace)) == before  # no run folder, no run log line, no activity, no alert


def test_a_run_in_a_fresh_workspace_is_refused_without_writing_anything(workspace: Path, holder: StartHolder) -> None:
    holder("run", "2026-12-21-held-by-test")
    before = tree(workspace)
    done = drivecars(workspace, *RUN1)
    assert_refused(done, "run 2026-12-21-held-by-test")
    assert tree(workspace) == before and not db(workspace).exists()
    assert not (workspace / "runs").exists() and not (workspace / "alerts").exists()


def test_a_broken_config_does_not_get_round_the_lock(workspace: Path, holder: StartHolder) -> None:
    (workspace / "config" / "drivecars.yaml").write_text("backend: [\n", encoding="utf-8")
    holder("run", "2026-12-21-held-by-test")
    done = drivecars(workspace, *RUN1)
    assert_refused(done, "run 2026-12-21-held-by-test")
    assert not (workspace / "alerts").exists() and not (workspace / "runs").exists()


def _decisions_csv(ws: Path) -> str:
    (ws / "decisions.csv").write_text("item_id,decision,by,note\nQ1,approve,approver,\n", encoding="utf-8")
    return "decisions.csv"


COMMANDS: dict[str, Callable[[Path], tuple[str, ...]]] = {
    "approve": lambda ws: ("approve", "--all", "--by", "approver"),
    "approve_ids": lambda ws: ("approve", "Q1", "--by", "approver", "--note", "ok"),
    "reject": lambda ws: ("reject", "Q1", "--by", "approver", "--reason", "not needed"),
    "approvals": lambda ws: ("approvals", _decisions_csv(ws)),
    "reset": lambda ws: ("reset", "--yes"),
}


@pytest.mark.parametrize("name", list(COMMANDS))
def test_a_command_that_changes_state_is_refused_while_another_process_holds_the_lock(
    workspace: Path, run_cli: RunCli, holder: StartHolder, name: str
) -> None:
    assert run_cli(*RUN1)[0] == 0
    argv = COMMANDS[name](workspace)
    before = (checksum(workspace), tree(workspace))
    holder("run", "2026-12-21-held-by-test")
    done = drivecars(workspace, *argv)
    assert_refused(done, "run 2026-12-21-held-by-test")
    assert (checksum(workspace), tree(workspace)) == before
    assert (workspace / "state").is_dir() and (workspace / "runs").is_dir()  # reset moved and deleted nothing
    assert not [p for p in workspace.iterdir() if p.name.startswith(".drivecars-reset-")]


def test_a_holder_that_is_not_a_run_is_named_by_its_command(workspace: Path, run_cli: RunCli, holder: StartHolder) -> None:
    assert run_cli(*RUN1)[0] == 0
    holder("approve", "")
    done = drivecars(workspace, *RUN2)
    assert_refused(done, "approve command")


def test_the_flags_before_the_command_do_not_get_round_the_lock(
    workspace: Path, run_cli: RunCli, holder: StartHolder
) -> None:
    assert run_cli(*RUN1)[0] == 0
    holder("run", "2026-12-21-held-by-test")
    done = drivecars(workspace, "-q", *RUN2)  # quiet still prints the one line that says why it stopped
    assert_refused(done, "run 2026-12-21-held-by-test")


# ---------------------------------------------------------------------------------------------------------
# A crashed or killed run frees the lock; two runs started together
# ---------------------------------------------------------------------------------------------------------


def test_a_killed_holder_leaves_the_file_behind_and_the_next_run_goes_ahead(
    workspace: Path, run_cli: RunCli, holder: StartHolder
) -> None:
    assert run_cli(*RUN1)[0] == 0
    approve_all(workspace)
    proc = holder("run", "2026-12-21-held-by-test")
    assert drivecars(workspace, *RUN2).returncode == 75
    proc.kill()  # hard: no cleanup runs in the holder
    proc.wait(timeout=60)
    lock = lock_file(workspace)
    assert lock.is_file()  # left behind; the operating system freed the lock
    done = drivecars(workspace, *RUN2)
    assert done.returncode == 0, (done.stdout, done.stderr)
    assert BUSY not in done.stdout
    assert runlock.read_holder(lock)["run_id"] == "2026-12-22-run2"  # the new run wrote its own id over the old


def test_two_runs_started_together_one_goes_ahead_and_the_other_exits_75(
    workspace: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    signals = tmp_path_factory.mktemp("signals")
    procs = (spawn_held(workspace, signals, "run", *RUN1), spawn_held(workspace, signals, "run", *RUN1))
    wait_until(lambda: any(proc.poll() is not None for proc in procs), "the run that lost the lock to exit")
    # The winner is still holding the lock (it waits for "go"), so whoever has exited had to be refused.
    wait_until(lambda: len(list(signals.glob("held-*"))) == 1, "the winner to say it holds the lock")
    (signals / "go").write_text("go", encoding="utf-8")
    outputs = [proc.communicate(timeout=180) for proc in procs]
    codes = sorted(proc.returncode for proc in procs)
    assert codes in ([0, 75], [10, 75]), outputs
    refused = [out for (out, _err), proc in zip(outputs, procs, strict=True) if proc.returncode == 75]
    assert len(refused) == 1 and BUSY in refused[0] and "nothing was changed" in refused[0]
    # The winner has noted its run id before it signals, so that is what the loser read (the first form is the
    # moment between taking the lock and noting the id).
    assert "run 2026-12-21-run1" in refused[0] or "run, id not picked yet" in refused[0], refused[0]
    log = (workspace / "runs" / "run_log.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["run_id"] for line in log] == ["2026-12-21-run1"]  # one run, not two ids or a crash
    assert all("Traceback" not in err for _out, err in outputs)


def test_reset_while_a_run_holds_the_lock_exits_75_and_deletes_nothing(
    workspace: Path, run_cli: RunCli, tmp_path_factory: pytest.TempPathFactory
) -> None:
    assert run_cli(*RUN1)[0] == 0
    approve_all(workspace)
    signals = tmp_path_factory.mktemp("signals")
    running = spawn_held(workspace, signals, "run", *RUN2)
    wait_until(lambda: any(signals.glob("held-*")) or running.poll() is not None, "the run to hold the lock")
    assert running.poll() is None
    before = (checksum(workspace), tree(workspace))
    done = drivecars(workspace, "reset", "--yes")
    assert_refused(done, "run 2026-12-22-run2")
    assert (checksum(workspace), tree(workspace)) == before
    assert (workspace / "state").is_dir() and (workspace / "runs").is_dir()
    assert not [p for p in workspace.iterdir() if p.name.startswith(".drivecars-reset-")]
    (signals / "go").write_text("go", encoding="utf-8")
    out, err = running.communicate(timeout=180)
    assert running.returncode == 0, (out, err)  # the run carried on and finished as if nobody had asked


def test_a_run_started_while_reset_holds_the_lock_exits_75_and_changes_nothing(
    workspace: Path, run_cli: RunCli, tmp_path_factory: pytest.TempPathFactory
) -> None:
    assert run_cli(*RUN1)[0] == 0
    approve_all(workspace)
    signals = tmp_path_factory.mktemp("signals")
    resetting = spawn_held(workspace, signals, "reset", "reset", "--yes")
    wait_until(lambda: any(signals.glob("held-*")) or resetting.poll() is not None, "reset to hold the lock")
    assert resetting.poll() is None
    before = (checksum(workspace), tree(workspace))
    done = drivecars(workspace, *RUN2)
    assert_refused(done, "reset command")
    assert (checksum(workspace), tree(workspace)) == before  # no run log line, no new state/ beside the old one
    assert (workspace / "state").is_dir() and (workspace / "runs").is_dir()
    (signals / "go").write_text("go", encoding="utf-8")
    out, err = resetting.communicate(timeout=180)
    assert resetting.returncode == 0, (out, err)
    assert not (workspace / "state").exists() and not (workspace / "runs").exists()
    assert lock_file(workspace).is_file()  # reset never touches the lock file
    assert drivecars(workspace, *RUN1).returncode == 0  # and the next run starts from nothing, as it should


def test_reset_of_a_workspace_with_runs_and_outbox_but_no_state_still_takes_the_lock(
    workspace: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    (workspace / "runs" / "old-run").mkdir(parents=True)
    (workspace / "runs" / "old-run" / "report.md").write_text("an old report", encoding="utf-8")
    (workspace / "outbox").mkdir()
    (workspace / "outbox" / "outbox.jsonl").write_text("{}\n", encoding="utf-8")
    assert not (workspace / "state").exists() and not lock_file(workspace).exists()  # no state/, no lock file yet
    signals = tmp_path_factory.mktemp("signals")
    resetting = spawn_held(workspace, signals, "reset", "reset", "--yes")
    wait_until(lambda: any(signals.glob("held-*")) or resetting.poll() is not None, "reset to hold the lock")
    assert resetting.poll() is None and lock_file(workspace).is_file()  # it took the lock, creating the file
    before = tree(workspace)
    done = drivecars(workspace, *RUN1)
    assert_refused(done, "reset command")
    assert tree(workspace) == before and not (workspace / "state").exists()  # the refused run made nothing
    (signals / "go").write_text("go", encoding="utf-8")
    out, err = resetting.communicate(timeout=180)
    assert resetting.returncode == 0, (out, err)
    assert not (workspace / "runs").exists() and not (workspace / "outbox").exists()


# ---------------------------------------------------------------------------------------------------------
# What never takes the lock
# ---------------------------------------------------------------------------------------------------------


def test_a_dry_run_while_the_lock_is_held_still_works_and_adds_only_its_own_files(
    workspace: Path, run_cli: RunCli, holder: StartHolder
) -> None:
    assert run_cli(*RUN1)[0] == 0
    approve_all(workspace)
    holder("run", "2026-12-21-held-by-test")
    lock_text, sums, names = lock_file(workspace).read_bytes(), checksum(workspace), set(tree(workspace))
    done = drivecars(workspace, *RUN2, "--dry-run")
    assert done.returncode == 0, (done.stdout, done.stderr)
    assert BUSY not in done.stdout and "dry run" in done.stdout
    assert lock_file(workspace).read_bytes() == lock_text  # the holder's record, untouched
    assert checksum(workspace) == sums
    added = set(tree(workspace)) - names
    assert added and all(name.startswith(("runs/", "state/llm_cache/")) for name in added), added


def test_a_dry_run_in_a_fresh_workspace_never_creates_the_lock_file(workspace: Path) -> None:
    result = pipeline.run(options(workspace, dry_run=True))
    assert result.exit_code == 0 and result.status == "dry_run"
    assert not lock_file(workspace).exists()


def test_the_commands_that_only_read_work_while_the_lock_is_held(
    workspace: Path, run_cli: RunCli, holder: StartHolder
) -> None:
    assert run_cli(*RUN1)[0] == 0
    holder("run", "2026-12-21-held-by-test")
    before = tree(workspace)
    for argv in (("status",), ("queue",), ("queue", "--all"), ("show", "Q1"), ("doctor", "--backend", "fake"),
                 ("sources", "check", "--inbox", "data/day2")):  # fmt: skip
        code, out, err = run_cli(*argv)
        assert code in (0, 10) and BUSY not in out + err, (argv, code, out, err)
    assert tree(workspace) == before


@pytest.mark.parametrize(
    "argv",
    [("status",), ("queue",), ("show", "Q1"), ("doctor", "--backend", "fake"),
     ("sources", "check", "--inbox", "data/day1"), ("approve", "Q1", "--by", "approver"),
     ("reject", "Q1", "--by", "approver", "--reason", "x"), ("reset", "--yes"), ("reset",)],
)  # fmt: skip
def test_a_workspace_that_never_ran_gets_no_state_folder_and_no_lock_file_from_any_other_command(
    workspace: Path, run_cli: RunCli, argv: tuple[str, ...]
) -> None:
    code, out, err = run_cli(*argv)
    assert code != 75 and BUSY not in out + err
    assert not (workspace / "state").exists() and not lock_file(workspace).exists()


# ---------------------------------------------------------------------------------------------------------
# In process: when the lock is taken and let go, what the holder's text may do
# ---------------------------------------------------------------------------------------------------------


def test_the_run_takes_the_lock_before_it_picks_its_run_id(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str | None] = []
    real = pipeline._new_run_id

    def spy(*args: object, **kw: object) -> str:
        try:
            runlock.acquire(workspace, "probe").release()
            seen.append(None)  # the lock was free: a bug
        except runlock.RunInProgress as busy:
            seen.append(str(busy))
        return real(*args, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(pipeline, "_new_run_id", spy)
    assert pipeline.run(options(workspace)).exit_code == 0
    (workspace / "config" / "drivecars.yaml").write_text("backend: [\n", encoding="utf-8")
    assert pipeline.run(options(workspace, label="again")).exit_code == 3  # the config-failure branch picks an id too
    assert len(seen) == 2 and all(text is not None and BUSY in text for text in seen), seen


def test_the_lock_is_held_while_the_files_after_the_commit_are_written(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str | None] = []
    real = pipeline.write_run_files

    def spy(*args: object, **kw: object) -> object:
        try:
            runlock.acquire(workspace, "probe").release()
            seen.append(None)
        except runlock.RunInProgress as busy:
            seen.append(str(busy))
        return real(*args, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(pipeline, "write_run_files", spy)
    result = pipeline.run(options(workspace))
    assert result.exit_code == 0
    assert len(seen) == 1 and seen[0] is not None and f"run {result.run_id}" in seen[0], seen
    runlock.acquire(workspace, "after").release()  # and it was let go when the run returned


def test_a_busy_run_returns_75_before_it_writes_anything(workspace: Path) -> None:
    held = runlock.acquire(workspace, "approve")
    assert held is not None
    try:
        result = pipeline.run(options(workspace))
    finally:
        held.release()
    assert (result.exit_code, result.status, result.run_id) == (75, "run_in_progress", "")
    assert not (workspace / "state").exists() and not (workspace / "runs").exists()  # only the lock file was made
    assert not (workspace / "alerts").exists()


def test_the_lock_is_let_go_when_a_run_crashes(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pipeline, "write_run_files", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    assert pipeline.run(options(workspace)).exit_code == 10  # committed, files not written
    runlock.acquire(workspace, "after").release()


def test_the_holders_text_is_untrusted_and_shown_through_show_value(workspace: Path) -> None:
    held = runlock.acquire(workspace, "run")
    assert held is not None
    try:
        hostile = {"started": "now\nSTOP: forged line", "run_id": "x\x1b[31m\r\nfake", "command": "run"}
        lock_file(workspace).write_bytes(json.dumps(hostile).encode("utf-8"))
        with pytest.raises(runlock.RunInProgress) as busy:
            runlock.acquire(workspace, "approve")
    finally:
        held.release()
    text = str(busy.value)
    assert text.startswith(BUSY) and "\n" not in text and "\r" not in text and "\x1b" not in text
    assert "forged line" in text and text.endswith("nothing was changed; try again when it finishes")


@pytest.mark.parametrize(
    "content",
    [b"", b"not json", b"[1, 2]", b'{"started": 5, "run_id": ["a"], "command": null}', b"\xff\xfe\x00" * 800,
     b"{" + b'"started": "' + b"a" * 100_000 + b'"}'],
)  # fmt: skip
def test_a_holder_text_that_cannot_be_read_gives_a_plain_message(workspace: Path, content: bytes) -> None:
    held = runlock.acquire(workspace, "run")
    assert held is not None
    try:
        lock_file(workspace).write_bytes(content)
        with pytest.raises(runlock.RunInProgress) as busy:
            runlock.acquire(workspace, "run")
    finally:
        held.release()
    text = str(busy.value)
    assert text.startswith(BUSY) and "\n" not in text and len(text) < 400
    assert text.endswith("nothing was changed; try again when it finishes")


def test_the_lock_can_be_taken_again_after_it_is_let_go_and_note_run_updates_the_record(workspace: Path) -> None:
    first = runlock.acquire(workspace, "run")
    assert first is not None
    first.note_run("2026-12-21-first")
    record = runlock.read_holder(lock_file(workspace))
    assert record["run_id"] == "2026-12-21-first" and record["command"] == "run" and record["started"]
    first.release()
    first.release()  # letting go twice is fine
    second = runlock.acquire(workspace, "approve")
    assert second is not None
    assert runlock.read_holder(lock_file(workspace))["run_id"] == ""  # the old id is gone
    second.release()


def test_a_command_in_a_workspace_that_never_ran_takes_no_lock_and_creates_nothing(workspace: Path) -> None:
    assert runlock.acquire(workspace, "approve", create=False) is None
    assert not (workspace / "state").exists() and not lock_file(workspace).exists()
    (workspace / "state").mkdir()  # a workspace that has run before (state/ exists): the lock is taken, and created
    held = runlock.acquire(workspace, "approve", create=False)
    assert held is not None and lock_file(workspace).is_file() and not (workspace / "state" / ".drivecars-run.lock").exists()
    held.release()


def test_the_lock_file_is_in_the_workspace_folder_outside_everything_reset_deletes(workspace: Path) -> None:
    assert runlock.LOCK_NAME == ".drivecars-run.lock"
    assert runlock.LOCK_NAME not in cli.RESET_FOLDERS and "/" not in runlock.LOCK_NAME and "\\" not in runlock.LOCK_NAME
    runlock.acquire(workspace, "run").release()
    assert lock_file(workspace).is_file() and not (workspace / "state").exists()


def test_the_exit_code_is_75_in_the_cli_and_the_lock_module() -> None:
    assert cli.EXIT_BUSY == runlock.EXIT_BUSY == 75


# ---------------------------------------------------------------------------------------------------------
# reset: the lock is held until after its last move and delete; a rollback that cannot finish says where things are
# ---------------------------------------------------------------------------------------------------------


def test_reset_holds_the_lock_from_its_first_check_to_after_its_last_delete(
    workspace: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert run_cli(*RUN1)[0] == 0
    seen: dict[str, list[str | None]] = {"check": [], "delete": []}

    def probe(where: str) -> None:
        try:
            runlock.acquire(workspace, "probe").release()
            seen[where].append(None)  # the lock was free: a bug
        except runlock.RunInProgress as busy:
            seen[where].append(str(busy))

    real_left, real_delete = cli._left_in_place, cli._delete
    monkeypatch.setattr(cli, "_left_in_place", lambda root: (probe("check"), real_left(root))[1])
    monkeypatch.setattr(cli, "_delete", lambda path, failed: (probe("delete"), real_delete(path, failed))[1])
    assert run_cli("reset", "--yes")[0] == 0
    assert seen["check"] and seen["delete"]
    assert all(text is not None and "reset command" in text for texts in seen.values() for text in texts), seen
    assert not (workspace / "state").exists()
    runlock.acquire(workspace, "after").release()  # let go when reset returned


def _flaky_rename(monkeypatch: pytest.MonkeyPatch, fail: Callable[[str], bool]) -> dict[str, bool]:
    """Make os.rename raise PermissionError for the folders ``fail`` names, until ``armed["on"]`` is set false."""
    real = os.rename
    armed = {"on": True}

    def rename(src: object, dst: object, *args: object, **kw: object) -> None:
        if armed["on"] and fail(Path(str(src)).name):
            raise PermissionError(13, "Access is denied")
        real(src, dst, *args, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "rename", rename)
    return armed


def test_reset_that_cannot_undo_a_move_says_which_folder_is_where_and_not_that_nothing_was_deleted(
    workspace: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert run_cli(*RUN1)[0] == 0
    queued = checksum(workspace)
    # state/ moves aside first; runs/ cannot be moved; and state/ cannot be put back.
    armed = _flaky_rename(monkeypatch, lambda name: name == "runs" or name.startswith(".drivecars-reset-state-"))
    code, out, _err = run_cli("reset", "--yes")
    assert code == 1
    aside = [p for p in workspace.iterdir() if p.name.startswith(".drivecars-reset-state-")]
    assert len(aside) == 1 and not (workspace / "state").exists() and (workspace / "runs").is_dir()
    assert f"state/ is now {aside[0].name}/" in out and "rename it back to state" in out
    assert "This could not be moved: runs/ (Access is denied)" in out
    assert "nothing was deleted" not in out.lower()
    assert "Their files are all still there" in out
    armed["on"] = False
    with Store(aside[0] / "drivecars.db") as store:  # the files really are all there
        assert store.state_checksum() == queued
    os.rename(aside[0], workspace / "state")  # the person puts it back, as the message says
    assert checksum(workspace) == queued


def test_reset_that_undoes_every_move_says_nothing_was_deleted(
    workspace: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert run_cli(*RUN1)[0] == 0
    queued = checksum(workspace)
    armed = _flaky_rename(monkeypatch, lambda name: name == "runs")
    code, out, _err = run_cli("reset", "--yes")
    assert code == 1 and "Nothing was deleted" in out and "runs/: Access is denied" in out
    assert "is now" not in out and not [p for p in workspace.iterdir() if p.name.startswith(".drivecars-reset-")]
    armed["on"] = False
    assert checksum(workspace) == queued  # state/ was moved back
