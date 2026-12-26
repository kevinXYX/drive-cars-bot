"""Run a group of hostile-input cases in ONE child process, so that a regression fails a test and cannot hang it.

A regex that goes quadratic or worse cannot be interrupted from inside its own process, so a timing assertion in
the test process only helps once the call has returned. Each group of cases (a dict of name -> zero-argument call,
built by a module-level function in a test module) is run by one child process under a wall-clock limit instead.
The child prints ``READY`` once it has started (its imports and the group's set-up), then ``START <name>`` before each
case and ``DONE <seconds>`` after it, and ``END`` after the last, so when a limit is hit the parent knows which case was
running and fails with its name. One child per group, not per case, keeps the extra suite time to a few seconds.

A busy machine (another test suite running beside this one) must never fail a test, so nothing it slows is held
against a case. Each case is timed inside the child, after the start-up, by the processor time it used
(``time.process_time``): a regex that goes quadratic burns processor time, while waiting for a busy processor or disk
burns none. A case's limit keeps about 25 times its slowest time on an idle machine, as the client may run the suite
on a slower one. The wall-clock limits only catch a hang, so they are wide. A case that never returns is cut off
``case_deadline`` seconds after its ``START`` (60; the slowest case takes 0.4 s on an idle machine), and named. The
cases together have ``group_limit`` from ``READY`` to ``END``, and the start-up (until ``READY``) and the child's exit
(after ``END``) have ``startup_limit`` each: neither is ever a case's time. A run beside a full suite once took over
120 s to start a child that takes 4 s on an idle machine.

Usage in a test module::

    def audit_cases() -> dict[str, Callable[[], Any]]: ...

    def test_audit() -> None:
        _timing.assert_fast(__name__, "audit_cases")
"""

from __future__ import annotations

import math
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
CASE_LIMIT = 1.0  # processor seconds a case may use (a test passes its own limit, about 25x its slowest idle case)
CASE_DEADLINE = 60.0  # seconds of wall clock a case may run before it is cut off as hung (the slowest idle one: 0.4)
GROUP_LIMIT = 300.0  # seconds all the cases of a group may take, READY to END (the slowest idle group takes 2.6)
STARTUP_LIMIT = 600.0  # seconds the child may take to start (about 4.5 on an idle machine), and again to exit

# The child imports the test module, builds the group, says it is ready, and runs each case, reporting as it goes. A
# case that raises is reported and the group goes on: a crash is a failure, not a reason to stop looking.
_CHILD = """
import importlib, sys, time
tests_dir, repo_root, module, factory = sys.argv[1:5]
sys.path[:0] = [repo_root, tests_dir]
cases = getattr(importlib.import_module(module), factory)()
print("READY", flush=True)
for name, call in cases.items():
    print("START\\t" + name, flush=True)
    started = time.process_time()
    try:
        call()
    except BaseException as exc:
        print("ERROR\\t" + type(exc).__name__ + ": " + str(exc)[:200].replace("\\n", " "), flush=True)
    print("DONE\\t%.4f" % (time.process_time() - started), flush=True)
print("END", flush=True)
"""


def _kill_tree(process: subprocess.Popen[str]) -> None:
    """Kill the child and anything it started (on Windows a venv's python.exe is a launcher for the real one)."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], capture_output=True, check=False)
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.kill()


def _read_lines(stream: Any, into: queue.Queue[str | None]) -> None:
    """Pass each line of the child's stdout on as it comes, then None at its end."""
    for line in stream:
        into.put(line.rstrip("\n"))
    into.put(None)


def _finish(process: subprocess.Popen[str], readers: list[threading.Thread]) -> None:
    """Wait for the child (ended or killed) and its pipe readers, then close the pipes."""
    process.wait()
    for reader in readers:
        reader.join(timeout=10)
    for stream in (process.stdout, process.stderr):
        if stream is not None:
            stream.close()


def run_group(
    module: str,
    factory: str,
    *,
    case_deadline: float = CASE_DEADLINE,
    group_limit: float = GROUP_LIMIT,
    startup_limit: float = STARTUP_LIMIT,
    timings: dict[str, float] | None = None,
) -> list[tuple[str, float, str]]:
    """Run ``module.factory()``'s cases in a child. Returns (name, processor seconds, error) per case, in order.

    Calls ``pytest.fail`` when the child is not ready within ``startup_limit`` seconds; naming the case that was running
    when ``case_deadline`` seconds had passed since it started, or ``group_limit`` since the child was ready; or when
    the child has not exited ``startup_limit`` seconds after its last case. ``timings``, when given, gets the
    ``time.monotonic()`` of each step: ``started``, ``ready``, ``end`` (the last case done) and ``failed`` (after the
    child was killed and waited for), so a test can time the harness without its start-up.
    """
    command = [sys.executable, "-c", _CHILD, str(HERE), str(REPO_ROOT), module, factory]
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=REPO_ROOT,
        start_new_session=os.name != "nt",
    )
    # Both pipes are read by threads (one left unread could fill and stall the child), so this thread can wait on
    # the clock: first for READY, then for the end of the cases.
    lines: queue.Queue[str | None] = queue.Queue()
    errors: list[str] = []
    readers = [
        threading.Thread(target=_read_lines, args=(process.stdout, lines), daemon=True),
        threading.Thread(target=lambda: errors.append(process.stderr.read() if process.stderr else ""), daemon=True),
    ]
    for reader in readers:
        reader.start()
    out: list[str] = []
    marks = {} if timings is None else timings
    marks["started"] = time.monotonic()
    phase, timed_out = "start-up", False
    group_end = case_end = math.inf
    deadline = marks["started"] + startup_limit
    try:
        while (line := lines.get(timeout=max(deadline - time.monotonic(), 0.0))) is not None:
            now = time.monotonic()
            if line == "READY" and phase == "start-up":  # the cases' clock starts now: the start-up never counts
                phase, marks["ready"], group_end = "cases", now, now + group_limit
            elif line == "END" and phase == "cases":  # the last case is done: the child's exit is no case's time
                phase, marks["end"], deadline = "exit", now, now + startup_limit
            else:
                out.append(line)
                if phase == "cases" and line.startswith("START\t"):
                    case_end = now + case_deadline
                elif phase == "cases" and line.startswith("DONE\t"):
                    case_end = math.inf
            if phase == "cases":
                deadline = min(group_end, case_end)
    except queue.Empty:
        timed_out = True
        _kill_tree(process)
    _finish(process, readers)
    if timed_out:
        marks["failed"] = time.monotonic()
        running = next((entry[6:] for entry in reversed(out) if entry.startswith("START\t")), "(none)")
        if phase == "start-up":
            pytest.fail(f"{module}.{factory}: the child did not finish its start-up in {startup_limit:.0f}s")
        if phase == "exit":
            pytest.fail(f"{module}.{factory}: the child did not exit in {startup_limit:.0f}s after its last case")
        if case_end <= group_end:
            pytest.fail(f"{module}.{factory}: no answer {case_deadline:.0f}s after the case started, stuck in case {running!r}")
        pytest.fail(f"{module}.{factory}: no answer {group_limit:.0f}s after the start-up, stuck in case {running!r}")
    err = "".join(errors)
    results: list[tuple[str, float, str]] = []
    name, error = "", ""
    for line in out:
        kind, _, rest = line.partition("\t")
        if kind == "START":
            name, error = rest, ""
        elif kind == "ERROR":
            error = rest
        elif kind == "DONE":
            results.append((name, float(rest), error))
    if process.returncode != 0:
        pytest.fail(f"{module}.{factory}: the child exited with {process.returncode}\n{err[-1500:]}")
    return results


def stuck_cases() -> dict[str, Callable[[], Any]]:
    """Cases for the harness's own test: one that returns, then one that never does."""
    return {"the quick one": lambda: None, "the stuck one": lambda: time.sleep(600)}


def spinning_cases() -> dict[str, Callable[[], Any]]:
    """Cases for the harness's own test: one that returns, then one that keeps the processor busy and never returns."""

    def spin() -> None:
        while True:
            pass

    return {"the quick one": lambda: None, "the spinning one": spin}


def raising_cases() -> dict[str, Callable[[], Any]]:
    def boom() -> None:
        raise RuntimeError("boom")

    return {"fine": lambda: None, "broken": boom}


def slow_cases() -> dict[str, Callable[[], Any]]:
    """One case that keeps the processor busy for 0.2 s."""

    def busy() -> None:
        until = time.process_time() + 0.2
        while time.process_time() < until:
            pass

    return {"slow": busy}


def waiting_cases() -> dict[str, Callable[[], Any]]:
    """One case that only waits 0.3 s, as a case does while a busy machine runs something else: no processor time."""
    return {"waiting": lambda: time.sleep(0.3)}


def slow_start_cases() -> dict[str, Callable[[], Any]]:
    """A start-up and an exit that each take longer than the cases' limit (as on a loaded machine), and one quick case."""
    import atexit

    time.sleep(3)
    atexit.register(time.sleep, 3)
    return {"quick": lambda: None}


def endless_start_cases() -> dict[str, Callable[[], Any]]:
    """A start-up that never ends."""
    time.sleep(600)
    return {}


def assert_fast(module: str, factory: str, *, limit: float = CASE_LIMIT) -> None:
    """Fail unless every case of the group finishes without an error in under ``limit`` seconds of processor time."""
    results = run_group(module, factory)
    assert results, f"{module}.{factory} has no cases"
    slow = [f"{name!r} took {seconds:.2f}s" for name, seconds, _ in results if seconds >= limit]
    broken = [f"{name!r} raised {error}" for name, _, error in results if error]
    assert not slow and not broken, "; ".join([*slow, *broken])
