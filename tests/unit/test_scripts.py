"""scripts/make_run3_inbox.py (the Run 3 inbox is Day 2 without Source C, and making it twice changes nothing),
scripts/run_all.ps1 (the three runs on the fake backend, and a hand-back that holds no local path) and
scripts/demo_reset.ps1 (a clean demo workspace, and the commands to type next).

run_all.ps1 and demo_reset.ps1 are exercised on a private copy of the config and the two data days, never on this
repo's own state, and only on the fake backend; a test that names a paid backend puts a stub `python` first on PATH
and checks the stub's call log. Those tests need Windows PowerShell and are skipped where it is missing.
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest

from drivecars import runlock
from drivecars.config import load_config
from drivecars.mcp_server import missing_line
from drivecars.preflight import preflight

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "make_run3_inbox.py"
SOURCE_C = "source_c_classifieds.csv"


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("make_run3_inbox", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


script = _load_script()


def _tree(folder: Path) -> dict[str, str]:
    """name -> sha256 of every file in a folder (it holds no sub-folders)."""
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(folder.iterdir()) if p.is_file()}


def _make_link(kind: str, link: Path, target: Path) -> None:
    """A junction (Windows only; it needs no privilege) or a symbolic link at `link` that points at the folder `target`.
    The test is skipped where the system refuses it."""
    if kind == "junction":
        if sys.platform != "win32":
            pytest.skip("junctions exist on Windows only")
        args = ["cmd", "/c", "mklink", "/J", str(link), str(target)]
        if subprocess.run(args, capture_output=True, text=True, check=False).returncode != 0:
            pytest.skip("cannot make a junction here")
        return
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("cannot make a symbolic link here")


@pytest.fixture
def day2(tmp_path: Path) -> Path:
    """A private copy of the Day 2 files, so no test can change the repo's own data."""
    folder = tmp_path / "d2"
    folder.mkdir()
    for path in (REPO_ROOT / "data" / "day2").iterdir():
        (folder / path.name).write_bytes(path.read_bytes())
    return folder


def test_the_default_dropped_file_is_source_c_as_config_names_it() -> None:
    sources = (REPO_ROOT / "config" / "sources.yaml").read_text(encoding="utf-8")
    assert script.DEFAULT_DROP == SOURCE_C
    assert f"file: {SOURCE_C}" in sources


def test_the_inbox_is_day2_without_source_c_and_every_other_file_is_a_byte_copy(day2: Path, tmp_path: Path) -> None:
    dest = tmp_path / "r3"
    kept = script.make_run3_inbox(day2, dest)
    expected = {name: digest for name, digest in _tree(day2).items() if name != SOURCE_C}
    assert SOURCE_C in _tree(day2)
    assert _tree(dest) == expected
    assert kept == sorted(expected)
    assert len(kept) == 7


def test_making_it_twice_gives_the_same_inbox_and_leaves_day2_alone(day2: Path, tmp_path: Path) -> None:
    dest = tmp_path / "r3"
    day2_before = _tree(day2)
    first = script.make_run3_inbox(day2, dest)
    after_first = _tree(dest)
    second = script.make_run3_inbox(day2, dest)
    assert first == second
    assert _tree(dest) == after_first
    assert _tree(day2) == day2_before


def test_a_stale_destination_is_repaired(day2: Path, tmp_path: Path) -> None:
    dest = tmp_path / "r3"
    script.make_run3_inbox(day2, dest)
    good = _tree(dest)
    (dest / "replies.csv").write_text("changed", encoding="utf-8")
    (dest / SOURCE_C).write_bytes((day2 / SOURCE_C).read_bytes())  # Source C came back
    (dest / "stray.txt").write_text("left over", encoding="utf-8")
    script.make_run3_inbox(day2, dest)
    assert _tree(dest) == good


@pytest.mark.parametrize("where", ["same", "inside_source", "source_inside"])
def test_a_destination_that_overlaps_the_source_is_refused_and_nothing_changes(
    day2: Path, tmp_path: Path, where: str
) -> None:
    before = {p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")}
    day2_before = _tree(day2)
    dest = {"same": day2, "inside_source": day2 / "run3", "source_inside": tmp_path}[where]
    with pytest.raises(script.InboxError, match="separate"):
        script.make_run3_inbox(day2, dest)
    assert {p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")} == before
    assert _tree(day2) == day2_before


def test_a_destination_with_a_folder_in_it_is_refused_and_the_folder_stays(day2: Path, tmp_path: Path) -> None:
    dest = tmp_path / "r3"
    (dest / "precious").mkdir(parents=True)
    (dest / "precious" / "keep.txt").write_text("mine", encoding="utf-8")
    (dest / "stray.txt").write_text("left over", encoding="utf-8")
    with pytest.raises(script.InboxError, match="folder"):
        script.make_run3_inbox(day2, dest)
    assert (dest / "precious" / "keep.txt").read_text(encoding="utf-8") == "mine"
    assert (dest / "stray.txt").exists()  # refused before anything was removed or copied
    assert not (dest / "replies.csv").exists()


@pytest.mark.parametrize("kind", ["junction", "symlink"])
def test_a_destination_that_is_a_link_is_refused_and_what_it_points_at_is_left_alone(
    day2: Path, tmp_path: Path, kind: str
) -> None:
    """Listing a link lists the folder it points at, so the clean-up would delete that folder's files."""
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "keep.txt").write_bytes(b"not part of the inbox\n")
    (target / "stray.csv").write_bytes(b"not part of it either\n")
    link = tmp_path / "r3"
    _make_link(kind, link, target)
    kept, day2_before = _tree(target), _tree(day2)
    with pytest.raises(script.InboxError, match="link"):
        script.make_run3_inbox(day2, link)
    assert _tree(target) == kept  # no file removed, none copied in
    assert _tree(day2) == day2_before
    failed = _run_script("--src", str(day2), "--dest", str(link), cwd=tmp_path)
    assert failed.returncode == 1 and "link" in failed.stderr
    assert _tree(target) == kept


def test_a_missing_day2_folder_or_a_missing_dropped_file_is_refused(day2: Path, tmp_path: Path) -> None:
    with pytest.raises(script.InboxError, match="does not exist"):
        script.make_run3_inbox(tmp_path / "nowhere", tmp_path / "r3")
    with pytest.raises(script.InboxError, match="nothing to leave out"):
        script.make_run3_inbox(day2, tmp_path / "r3", "no_such_file.csv")
    assert not (tmp_path / "r3").exists()


@pytest.mark.parametrize("drop", ["", "sub/source_c_classifieds.csv", "..\\source_c_classifieds.csv"])
def test_the_dropped_file_must_be_one_file_name(day2: Path, tmp_path: Path, drop: str) -> None:
    if drop == "..\\source_c_classifieds.csv" and sys.platform != "win32":
        pytest.skip("a backslash is only a separator on Windows")
    with pytest.raises(script.InboxError, match="file name"):
        script.make_run3_inbox(day2, tmp_path / "r3", drop)


def test_the_made_inbox_is_one_the_run_stops_on_before_any_state_change(workspace: Path) -> None:
    """End to end on the preflight: the inbox this script makes fails with the input fail-safe (exit 2)."""
    dest = workspace / "data" / "run3"
    script.make_run3_inbox(workspace / "data" / "day2", dest)
    checked = preflight(dest, load_config(workspace), "fake")
    assert checked.exit_code == 2
    assert [problem.kind for problem in checked.problems] == ["missing_source"]
    assert SOURCE_C in checked.problems[0].message


def _run_script(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8", timeout=60
    )


def test_the_command_line_makes_the_inbox_and_exits_0(day2: Path, tmp_path: Path) -> None:
    dest = tmp_path / "r3"
    done = _run_script("--src", str(day2), "--dest", str(dest), cwd=tmp_path)
    assert done.returncode == 0, done.stderr
    assert "7 files" in done.stdout
    assert SOURCE_C not in _tree(dest)


def test_the_command_line_exits_1_when_it_cannot_and_64_on_a_usage_mistake(day2: Path, tmp_path: Path) -> None:
    failed = _run_script("--src", str(tmp_path / "nowhere"), "--dest", str(tmp_path / "r3"), cwd=tmp_path)
    assert failed.returncode == 1
    assert "does not exist" in failed.stderr
    assert not (tmp_path / "r3").exists()
    mistake = _run_script("--bogus", cwd=tmp_path)
    assert mistake.returncode == 64


# ---------------------------------------------------------------------------------------------------------
# scripts/run_all.ps1
# ---------------------------------------------------------------------------------------------------------

RUN_ALL = REPO_ROOT / "scripts" / "run_all.ps1"
POWERSHELL = shutil.which("powershell") if sys.platform == "win32" else None
needs_powershell = pytest.mark.skipif(POWERSHELL is None, reason="needs Windows PowerShell")
# A drive-letter path, a user-profile folder or a profile-data folder: none may reach the hand-back.
LOCAL_PATH = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]|\bUsers\b|AppData", re.IGNORECASE)


def test_run_all_has_crlf_line_endings_and_no_root_key_or_drive_letter() -> None:
    data = RUN_ALL.read_bytes()
    assert b"\r\n" in data and b"\n" not in data.replace(b"\r\n", b"")
    text = data.decode("utf-8")
    assert "--root" not in text.replace("never passes --root", "")  # run from the repo root, so no transcript shows a folder
    assert not re.search(r"sk-ant|ANTHROPIC_API_KEY\s*=|setx\s", text)
    assert not LOCAL_PATH.search(text)
    for inbox in ("data/day1", "data/day2", "data/run3"):  # relative, as typed: the transcripts show them
        assert f"'--inbox', '{inbox}'" in text


@pytest.fixture
def short_dir() -> Iterator[Path]:
    """A folder with a short path: the response cache adds about 90 characters to each file name, and a long
    --basetemp would push a Windows path over its limit."""
    with tempfile.TemporaryDirectory(prefix="dc", ignore_cleanup_errors=True) as name:
        yield Path(name)


def _copy_for_run_all(root: Path) -> Path:
    """What run_all.ps1 needs, in a private repo-shaped folder: scripts/, the config and the two data days. The
    package itself comes from PYTHONPATH, and python from PATH (there is no .venv in the copy)."""
    repo = root / "r"
    for name in ("config", "skills", "bots"):
        shutil.copytree(REPO_ROOT / name, repo / name)
    for name in ("day1", "day2"):
        shutil.copytree(REPO_ROOT / "data" / name, repo / "data" / name)
    (repo / "scripts").mkdir()
    for name in ("run_all.ps1", "make_run3_inbox.py"):
        shutil.copyfile(REPO_ROOT / "scripts" / name, repo / "scripts" / name)
    return repo


def _run_ps1(
    repo: Path, name: str, *args: str, cwd: Path, stub: Path | None = None, shadow: Path | None = None
) -> subprocess.CompletedProcess[str]:
    """Runs scripts\\<name> with no one to answer a question (stdin is closed). `stub` is a folder put first on PATH;
    `shadow` is a folder put first on PYTHONPATH (it can hide a package from the python the script starts)."""
    assert POWERSHELL is not None
    env = {key: value for key, value in os.environ.items() if key != "ANTHROPIC_API_KEY"}
    env["PYTHONPATH"] = str(REPO_ROOT) if shadow is None else str(shadow) + os.pathsep + str(REPO_ROOT)
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")  # `python` is this interpreter
    if stub is not None:
        env["PATH"] = str(stub) + os.pathsep + env["PATH"]
    return subprocess.run(
        [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(repo / "scripts" / name), *args],
        cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8", timeout=420, stdin=subprocess.DEVNULL,
    )  # fmt: skip


def _run_all(
    repo: Path, *args: str, cwd: Path, stub: Path | None = None, shadow: Path | None = None
) -> subprocess.CompletedProcess[str]:
    return _run_ps1(repo, "run_all.ps1", *args, cwd=cwd, stub=stub, shadow=shadow)


def _files(folder: Path) -> list[str]:
    return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*"))


@needs_powershell
@pytest.mark.parametrize(
    "out_dir",
    [
        "{tmp}\\outside",  # a drive path: built inside the test's own folder, never on a real drive root
        "..\\elsewhere", "a/../b", ".",
        "state", "data/results", "scripts", "tests",  # the folders the script deletes, reads from, or that hold the code
        ".\\state", "./runs",  # what tab completion writes
        "state.", "runs.", "outbox .",  # Windows drops a trailing dot or space, so these would be the same folders
    ],
)  # fmt: skip
def test_run_all_refuses_a_hand_back_folder_it_should_not_use_and_changes_nothing(short_dir: Path, out_dir: str) -> None:
    repo = _copy_for_run_all(short_dir)
    before = _files(repo)
    done = _run_all(repo, "-Backend", "fake", "-OutDir", out_dir.replace("{tmp}", str(short_dir)), cwd=short_dir)
    assert done.returncode == 1, (done.stdout, done.stderr)
    assert "run_all: FAILED: -OutDir" in done.stdout
    assert _files(repo) == before  # no reset, no run, no new folder
    assert not (short_dir / "outside").exists() and not (short_dir / "elsewhere").exists()  # nothing written beside the repo


@needs_powershell
@pytest.mark.parametrize(
    "out_dir",
    [
        "nul", "con", "COM1",
        "handback\\nul", "handback\\Con",  # a device name inside the one folder that is allowed
        "NUL.txt", "Lpt9.log", "aux.tar.gz",  # Windows reads the name before the first dot, so an extension does not help
    ],
)  # fmt: skip
def test_run_all_refuses_a_windows_device_name_before_it_runs_the_reset(short_dir: Path, out_dir: str) -> None:
    repo = _copy_for_run_all(short_dir)
    earlier = {  # what `reset --yes` would delete, and an earlier hand-back
        "state/drivecars.db": b"state\n",
        "runs/run_log.jsonl": b"{}\n",
        "outbox/outbox.jsonl": b"{}\n",
        "alerts/earlier.md": b"alert\n",
        "handback/backend.txt": b"backend: api\n",
        "handback/run1/console.txt": b"an earlier run 1\n",
    }
    for name, data in earlier.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_bytes(data)
    before = _files(repo)
    done = _run_all(repo, "-Backend", "fake", "-OutDir", out_dir, cwd=short_dir)
    assert done.returncode == 1, (done.stdout[-2000:], done.stderr)
    assert "run_all: FAILED: -OutDir" in done.stdout and "device name" in done.stdout
    assert "Reset:" not in done.stdout  # the step that deletes state, runs, outbox and alerts never started
    assert _files(repo) == before  # nothing created and nothing removed
    assert {name: (repo / name).read_bytes() for name in earlier} == earlier  # byte for byte


@needs_powershell
@pytest.mark.parametrize("out_dir", ["handback\\console", "handback\\com10", "handback\\nullable"])
def test_run_all_lets_a_name_that_only_looks_like_a_device_name_past_the_guard(short_dir: Path, out_dir: str) -> None:
    repo = _copy_for_run_all(short_dir)
    with runlock.acquire(repo, "run"):  # the reset stops on the lock (exit 75): cheap proof that the guard let it through
        done = _run_all(repo, "-Backend", "fake", "-OutDir", out_dir, cwd=short_dir)
    assert done.returncode == 1, (done.stdout[-2000:], done.stderr)
    assert "reset exited 75" in done.stdout
    assert "-OutDir" not in done.stdout


@needs_powershell
@pytest.mark.parametrize("backend", ["claude-code", "api"])
def test_run_all_with_a_paid_backend_and_no_one_to_answer_says_it_is_cancelled_before_the_reset(short_dir: Path, backend: str) -> None:
    """No -Yes and no console to ask on (stdin closed, as under a tool with no terminal): the script must stop with its own
    message, not with an error from an empty answer. `python` is a stub that answers `doctor` and nothing else (exit 99), so
    no model, key or `claude` program is reached, whatever the script does: the call log shows what it asked for."""
    repo = _copy_for_run_all(short_dir)
    stub = short_dir / "stub"
    stub.mkdir()
    (stub / "python.cmd").write_bytes(b'@echo off\r\necho %*>>"%~dp0calls.log"\r\nif "%~3"=="doctor" exit /b 0\r\nexit /b 99\r\n')
    earlier = {"state/drivecars.db": b"state\n", "handback/backend.txt": b"backend: fake\n", "handback/run1/console.txt": b"earlier\n"}
    for name, data in earlier.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_bytes(data)
    before = _files(repo)
    done = _run_all(repo, "-Backend", backend, cwd=short_dir, stub=stub)
    assert done.returncode == 1, (done.stdout[-2000:], done.stderr)
    assert "run_all: FAILED: cancelled: nothing was run and nothing was changed" in done.stdout
    assert "null-valued" not in done.stdout
    assert "Reset:" not in done.stdout
    assert (stub / "calls.log").read_text(encoding="utf-8").splitlines() == [f"-m drivecars doctor --backend {backend}"]  # no reset, no run
    assert _files(repo) == before
    assert {name: (repo / name).read_bytes() for name in earlier} == earlier


@needs_powershell
def test_run_all_removes_a_linked_run3_folder_itself_and_never_what_it_points_at(short_dir: Path) -> None:
    """The clean-up at the end of the script runs whatever happened. Here a paid backend with no one to answer ends the
    script at once (the stub `python` answers `doctor` and the call log shows nothing more was asked for)."""
    repo = _copy_for_run_all(short_dir)
    target = short_dir / "elsewhere"
    target.mkdir()
    (target / "keep.txt").write_bytes(b"not part of the repo\n")
    (target / "two.csv").write_bytes(b"a,b\n1,2\n")
    link = repo / "data" / "run3"
    _make_link("junction", link, target)
    kept = _tree(target)
    stub = _stub_python(short_dir, doctor=0, reset=0)
    done = _run_all(repo, "-Backend", "claude-code", cwd=short_dir, stub=stub)
    assert done.returncode == 1, (done.stdout[-2000:], done.stderr)
    assert "run_all: FAILED: cancelled" in done.stdout
    assert _calls(stub) == ["-m drivecars doctor --backend claude-code"]
    assert not os.path.lexists(link)  # the link itself is gone
    assert _tree(target) == kept  # and what it pointed at is byte for byte as it was


@needs_powershell
@pytest.mark.parametrize("name", ["run1", "run2", "run3"])
def test_run_all_removes_a_linked_hand_back_folder_itself_and_never_what_it_points_at(short_dir: Path, name: str) -> None:
    """The earlier hand-back's run folders are deleted before a new one is made. A link there goes, not what it points at.
    The stub `python` answers `reset` and nothing else (exit 99), so the script stops at Run 1, right after the deletion."""
    repo = _copy_for_run_all(short_dir)
    target = short_dir / "elsewhere"
    target.mkdir()
    (target / "keep.txt").write_bytes(b"not part of the repo\n")
    (target / "two.csv").write_bytes(b"a,b\n1,2\n")
    link = repo / "handback" / name
    link.parent.mkdir()
    _make_link("junction", link, target)
    kept = _tree(target)
    stub = _stub_python(short_dir, doctor=0, reset=0)
    done = _run_all(repo, "-Backend", "fake", cwd=short_dir, stub=stub)
    assert done.returncode == 1, (done.stdout[-2000:], done.stderr)
    assert "Run 1 exited 99" in done.stdout
    assert _calls(stub)[0] == "-m drivecars reset --yes"
    assert not os.path.isjunction(link)  # the link is gone (Run 1 makes its own folder again)
    assert _tree(target) == kept  # and what it pointed at is byte for byte as it was


@needs_powershell
def test_run_all_can_refresh_a_hand_back_kept_under_handback(short_dir: Path) -> None:
    repo = _copy_for_run_all(short_dir)
    for _ in range(2):  # a new top-level folder works once; a folder under handback works every time
        done = _run_all(repo, "-Backend", "fake", "-OutDir", "handback\\api", cwd=short_dir)
        assert done.returncode == 0, (done.stdout[-3000:], done.stderr)
        for line in ("Run 1: exit 0", "Run 2: exit 0", "Run 3: exit 2"):
            assert line in done.stdout
        assert (repo / "handback" / "api" / "run1" / "console.txt").is_file()


@needs_powershell
def test_run_all_stops_when_the_reset_cannot_finish_and_leaves_the_earlier_hand_back_as_it_was(short_dir: Path) -> None:
    repo = _copy_for_run_all(short_dir)
    handback = repo / "handback"
    (handback / "run1").mkdir(parents=True)
    earlier = {
        "backend.txt": b"backend: api\n",
        "approve_all.txt": b"an earlier approve\r\n",
        "outbox.jsonl": b'{"earlier": 1}\n',
        "run_log.jsonl": b'{"earlier": 2}\n',
        "run1/console.txt": b"an earlier run 1\n",
    }
    for name, data in earlier.items():
        (handback / name).write_bytes(data)
    with runlock.acquire(repo, "run"):  # another command holds the single-run lock, so `reset --yes` exits 75
        done = _run_all(repo, "-Backend", "fake", cwd=short_dir)
    assert done.returncode == 1, (done.stdout[-2000:], done.stderr)
    assert "reset exited 75" in done.stdout
    assert {name: (handback / name).read_bytes() for name in earlier} == earlier  # every file, byte for byte
    assert _files(handback) == sorted([*earlier, "run1"])  # nothing added, nothing removed
    assert not (repo / "state").exists() and not (repo / "runs").exists()  # and no run was started


@needs_powershell
def test_run_all_from_another_folder_makes_the_hand_back_and_it_holds_no_local_path(short_dir: Path) -> None:
    repo = _copy_for_run_all(short_dir)
    elsewhere = short_dir / "elsewhere"
    elsewhere.mkdir()
    done = _run_all(repo, "-Backend", "fake", cwd=elsewhere)
    assert done.returncode == 0, (done.stdout[-3000:], done.stderr)
    for line in ("Run 1: exit 0", "Run 2: exit 0", "Run 3: exit 2"):
        assert line in done.stdout
    handback = repo / "handback"
    files = {p.relative_to(handback).as_posix() for p in handback.rglob("*") if p.is_file()}
    assert {
        "backend.txt", "approve_all.txt", "outbox.jsonl", "run_log.jsonl",
        "run1/console.txt", "run1/report.md", "run1/decisions.log", "run1/queue.md", "run1/handoffs.md",
        "run2/console.txt", "run2/report.md", "run2/decisions.log", "run2/queue.md", "run2/handoffs.md", "run3/console.txt",
    } <= files  # fmt: skip
    assert any(name.startswith("run3/alerts/") and name.endswith(".md") for name in files)
    assert {name for name in files if name.startswith("run3/")} == {name for name in files if name.startswith("run3/alerts/")} | {"run3/console.txt"}
    assert (handback / "backend.txt").read_text(encoding="utf-8") == "backend: fake\n"
    assert "exit code: 2" in (handback / "run3" / "console.txt").read_text(encoding="utf-8")
    assert not (repo / "data" / "run3").exists()  # the Run 3 inbox is removed again
    _assert_no_local_path(handback, short_dir)
    for path in handback.rglob("*"):  # without -ViaMcp nothing mentions MCP: no flag in a transcript, no call count, no Result line
        if path.is_file():
            assert "mcp" not in path.read_text(encoding="utf-8").lower(), path.name
    assert "mcp" not in done.stdout.lower()


def _assert_no_local_path(handback: Path, short_dir: Path) -> None:
    user = Path.home().name
    for path in handback.rglob("*"):
        if path.is_file():
            text = path.read_text(encoding="utf-8")
            assert str(short_dir) not in text, path.name
            assert not LOCAL_PATH.search(text), (path.name, LOCAL_PATH.search(text))
            assert not re.search(rf"[\\/]{re.escape(user)}(?![A-Za-z0-9])", text, re.IGNORECASE), (path.name, user)  # a profile folder


# The six commands run_all.ps1 runs, as the stub `python` logs them (`-m drivecars ...`, and the Run 3 inbox script).
RUN_ALL_CALLS = [
    "-m drivecars reset --yes",
    "-m drivecars run --date 2026-12-21 --inbox data/day1 --label run1 --backend fake",
    '-m drivecars approve --all --by "assumed approved per brief"',
    "-m drivecars run --date 2026-12-22 --inbox data/day2 --label run2 --backend fake",
    "scripts/make_run3_inbox.py",
    "-m drivecars run --date 2026-12-22 --inbox data/run3 --label run3 --backend fake",
]
VIA_MCP_FLAGGED = [1, 2, 3, 5]  # the three runs and the approval: positions in RUN_ALL_CALLS
MCP_RESULT_LINE = "  MCP was on (-ViaMcp): "


def _stub_python_for_run_all(root: Path, fail_approve: bool = False) -> Path:
    """A `python` that logs each call to calls.log and answers like a good set of runs: every command exits 0 except Run 3
    (its label is run3), which exits 2. With `fail_approve`, `approve` prints the line the engine prints when fastmcp is
    missing and exits 4. No model, key or engine is reached, so the log shows exactly what the script asked for."""
    stub = root / "stub"
    stub.mkdir()
    lines = [
        "@echo off",
        'echo %*>>"%~dp0calls.log"',
        'if not "%~3"=="run" goto other',
        'set "ARGS=%*"',
        'if not "%ARGS:--label run3=%"=="%ARGS%" exit /b 2',
        ":other",
    ]
    if fail_approve:
        lines += [f'if "%~3"=="approve" echo {missing_line("--via-mcp")}', 'if "%~3"=="approve" exit /b 4']
    lines.append("exit /b 0")
    (stub / "python.cmd").write_bytes(("\r\n".join(lines) + "\r\n").encode("ascii"))
    return stub


@needs_powershell
@pytest.mark.parametrize("via_mcp", [False, True])
def test_run_all_adds_via_mcp_to_the_three_runs_and_the_approval_only_with_the_switch(short_dir: Path, via_mcp: bool) -> None:
    """The stub `python` logs the command lines: with -ViaMcp exactly the three runs and the approval end in --via-mcp and
    nothing else about them changes; without it no command line has the flag. The Result block says so only with the switch."""
    repo = _copy_for_run_all(short_dir)
    stub = _stub_python_for_run_all(short_dir)
    done = _run_all(repo, "-Backend", "fake", *(["-ViaMcp"] if via_mcp else []), cwd=short_dir, stub=stub)
    assert done.returncode == 0, (done.stdout[-2000:], done.stderr)
    calls = _calls(stub)
    assert [call.removesuffix(" --via-mcp") for call in calls] == RUN_ALL_CALLS  # nothing else in a command line changes
    assert [i for i, call in enumerate(calls) if call.endswith(" --via-mcp")] == (VIA_MCP_FLAGGED if via_mcp else [])
    assert all(call.count("--via-mcp") <= 1 for call in calls)
    shown = {  # the first line of each transcript is the command, as typed
        "run1": calls[1], "approve_all.txt": calls[2], "run2": calls[3], "run3": calls[5],
    }  # fmt: skip
    for name, call in shown.items():
        path = repo / "handback" / (name if name.endswith(".txt") else f"{name}/console.txt")
        first = path.read_text(encoding="utf-8").splitlines()[0]
        assert first == "> python " + call, (name, first)
    mcp_lines = [line for line in done.stdout.splitlines() if "mcp" in line.lower()]
    if via_mcp:
        [line] = mcp_lines  # one line in the Result block, and only one
        assert line.startswith(MCP_RESULT_LINE) and "create_handoff" in line and "log_contact" in line, line
        assert not re.search(r"\d", line), line  # no number that the output above does not print
        assert done.stdout.index(line) > done.stdout.index("== Result ==")
    else:
        assert mcp_lines == []


@needs_powershell
def test_run_all_stops_the_way_any_failed_step_does_when_the_approval_exits_4_for_a_missing_fastmcp(short_dir: Path) -> None:
    repo = _copy_for_run_all(short_dir)
    stub = _stub_python_for_run_all(short_dir, fail_approve=True)
    done = _run_all(repo, "-Backend", "fake", "-ViaMcp", cwd=short_dir, stub=stub)
    assert done.returncode == 1, (done.stdout[-2000:], done.stderr)
    assert "run_all: FAILED: approve --all exited 4 (expected 0); stopping. See handback\\approve_all.txt" in done.stdout
    assert missing_line("--via-mcp") in done.stdout  # the engine's own install line is on the screen...
    assert missing_line("--via-mcp") in (repo / "handback" / "approve_all.txt").read_text(encoding="utf-8")  # ...and in the transcript
    assert [i for i, call in enumerate(_calls(stub)) if call.endswith(" --via-mcp")] == [1, 2]  # run 1 and the approval; nothing after
    assert len(_calls(stub)) == 3 and "== Result ==" not in done.stdout


@needs_powershell
def test_run_all_stops_the_way_any_failed_step_does_when_run_1_exits_4_for_a_missing_fastmcp(short_dir: Path) -> None:
    """The real engine, with fastmcp hidden from it (a folder first on PYTHONPATH whose `fastmcp` cannot be imported)."""
    repo = _copy_for_run_all(short_dir)
    shadow = short_dir / "shadow"
    (shadow / "fastmcp").mkdir(parents=True)
    (shadow / "fastmcp" / "__init__.py").write_text('raise ImportError("hidden for this test")\n', encoding="utf-8")
    done = _run_all(repo, "-Backend", "fake", "-ViaMcp", cwd=short_dir, shadow=shadow)
    assert done.returncode == 1, (done.stdout[-2000:], done.stderr)
    assert "run_all: FAILED: Run 1 exited 4 (expected 0 or 10); stopping. See handback\\run1\\console.txt" in done.stdout
    assert missing_line("--via-mcp") in done.stdout
    transcript = (repo / "handback" / "run1" / "console.txt").read_text(encoding="utf-8").splitlines()
    assert transcript[0].endswith("--label run1 --backend fake --via-mcp") and transcript[-1] == "exit code: 4"
    assert missing_line("--via-mcp") in transcript
    assert not (repo / "handback" / "run2").exists() and not (repo / "handback" / "approve_all.txt").exists()
    assert "== Result ==" not in done.stdout


@needs_powershell
@pytest.mark.skipif(importlib.util.find_spec("fastmcp") is None, reason="needs the optional fastmcp package")
def test_run_all_with_via_mcp_runs_the_three_runs_and_the_approval_through_the_server(short_dir: Path) -> None:
    repo = _copy_for_run_all(short_dir)
    done = _run_all(repo, "-Backend", "fake", "-ViaMcp", cwd=short_dir)
    assert done.returncode == 0, (done.stdout[-3000:], done.stderr)
    for line in ("Run 1: exit 0", "Run 2: exit 0", "Run 3: exit 2"):
        assert line in done.stdout
    assert len([line for line in done.stdout.splitlines() if line.startswith(MCP_RESULT_LINE)]) == 1
    handback = repo / "handback"
    approve = (handback / "approve_all.txt").read_text(encoding="utf-8").splitlines()
    assert approve[0] == '> python -m drivecars approve --all --by "assumed approved per brief" --via-mcp'
    [counted] = [line for line in approve if line.startswith("mcp calls: ")]
    assert re.fullmatch(r"mcp calls: log_contact [1-9]\d*", counted), counted
    for name in ("run1", "run2", "run3"):
        first = (handback / name / "console.txt").read_text(encoding="utf-8").splitlines()[0]
        assert first.endswith(f"--label {name} --backend fake --via-mcp"), first
    run2 = (handback / "run2" / "console.txt").read_text(encoding="utf-8")
    assert re.search(r"^mcp calls: read_listings \d+, log_contact 0, create_handoff [1-9]\d*$", run2, re.MULTILINE), run2
    assert "exit code: 2" in (handback / "run3" / "console.txt").read_text(encoding="utf-8")
    _assert_no_local_path(handback, short_dir)


def test_run_all_documents_the_via_mcp_switch_and_the_readme_names_it() -> None:
    text = RUN_ALL.read_text(encoding="utf-8")
    assert "[switch]$ViaMcp" in text and ".PARAMETER ViaMcp" in text
    assert re.search(r"\.EXAMPLE\r?\n[^\r\n]*run_all\.ps1 -Backend fake -ViaMcp\r?\n", text)
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "-ViaMcp" in readme and "run_all.ps1" in readme
    assert any("-ViaMcp" in line and "--via-mcp" in line for line in readme.splitlines())


# ---------------------------------------------------------------------------------------------------------
# scripts/demo_reset.ps1
# ---------------------------------------------------------------------------------------------------------

DEMO_RESET = REPO_ROOT / "scripts" / "demo_reset.ps1"
CANCELLED = "demo_reset: cancelled: nothing was changed"
# What `reset --yes` deletes, and the Run 3 inbox the script removes.
CLEARED = {
    "state/drivecars.db": b"state\n",
    "runs/run_log.jsonl": b"{}\n",
    "outbox/outbox.jsonl": b"{}\n",
    "alerts/earlier.md": b"alert\n",
    "data/run3/source_a.csv": b"a,b\n1,2\n",
    "data/run3/notes.txt": b"the Run 3 inbox\n",
}
# An earlier hand-back, which the script must leave alone. (Day 1, Day 2, config, bots, skills and packs come with the copy.)
KEPT = {
    "handback/backend.txt": b"backend: claude-code\n",
    "handback/outbox.jsonl": b'{"earlier": 1}\n',
    "handback/run1/console.txt": b"an earlier run 1\r\n",
}
KEPT_FOLDERS = ("handback", "data/day1", "data/day2", "config", "bots", "skills", "packs")


def _copy_for_demo_reset(root: Path) -> Path:
    repo = _copy_for_run_all(root)
    shutil.copytree(REPO_ROOT / "packs", repo / "packs")
    shutil.copyfile(DEMO_RESET, repo / "scripts" / "demo_reset.ps1")
    return repo


def _demo_reset(repo: Path, *args: str, cwd: Path, stub: Path | None = None) -> subprocess.CompletedProcess[str]:
    return _run_ps1(repo, "demo_reset.ps1", *args, cwd=cwd, stub=stub)


def _put(repo: Path, files: dict[str, bytes]) -> None:
    for name, data in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_bytes(data)


def _bytes_of(repo: Path, folders: tuple[str, ...] = KEPT_FOLDERS) -> dict[str, bytes]:
    """path -> bytes of every file under the folders that the script must leave alone."""
    files = (path for name in folders for path in sorted((repo / name).rglob("*")) if path.is_file())
    return {path.relative_to(repo).as_posix(): path.read_bytes() for path in files}


def _stub_python(root: Path, doctor: int, reset: int) -> Path:
    """A `python` that answers `doctor` and `reset` with the given exit codes and anything else with 99 (a model is never
    reached, whatever the script does). Each call is logged to calls.log beside it."""
    stub = root / "stub"
    stub.mkdir()
    lines = [
        "@echo off",
        'echo %*>>"%~dp0calls.log"',
        f'if "%~3"=="doctor" exit /b {doctor}',
        f'if "%~3"=="reset" exit /b {reset}',
        "exit /b 99",
    ]
    (stub / "python.cmd").write_bytes(("\r\n".join(lines) + "\r\n").encode("ascii"))
    return stub


def _calls(stub: Path) -> list[str]:
    log = stub / "calls.log"
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def _next_commands(backend: str) -> list[str]:
    return [
        f"python -m drivecars run --date 2026-12-21 --inbox data/day1 --label run1 --backend {backend}",
        "python -m drivecars queue",
        'python -m drivecars approve --all --by "assumed approved per brief"',
        f"python -m drivecars run --date 2026-12-22 --inbox data/day2 --label run2 --backend {backend}",
        "python -m drivecars queue",
        "python scripts\\make_run3_inbox.py",
        f"python -m drivecars run --date 2026-12-22 --inbox data/run3 --label run3 --backend {backend}",
    ]


def _printed_commands(stdout: str) -> list[str]:
    return [line.strip() for line in stdout.splitlines() if line.strip().startswith("python ")]


def test_demo_reset_is_crlf_ascii_with_short_lines_and_runs_only_doctor_and_reset() -> None:
    data = DEMO_RESET.read_bytes()
    assert b"\r\n" in data and b"\n" not in data.replace(b"\r\n", b"") and b"\r" not in data.replace(b"\r\n", b"")
    assert data.isascii()
    text = data.decode("ascii")
    assert max(len(line) for line in text.splitlines()) <= 130
    assert "--root" not in text.replace("never passes --root", "")  # run from the repo root, so nothing shows a folder
    assert not re.search(r"sk-ant|ANTHROPIC_API_KEY\s*=|setx\s", text)
    assert not LOCAL_PATH.search(text)
    # the only commands it runs itself; the run, approve and queue commands are printed for a person to type
    assert re.findall(r"Invoke-Python @\((.*?)\)", text) == [
        "'-m', 'drivecars', 'doctor', '--backend', $Backend",
        "'-m', 'drivecars', 'reset', '--yes'",
    ]


@needs_powershell
def test_demo_reset_on_the_fake_backend_clears_the_workspace_and_leaves_the_rest_alone(short_dir: Path) -> None:
    """Run from another folder (the script moves to the repo root itself), with the real reset on the fake backend."""
    repo = _copy_for_demo_reset(short_dir)
    _put(repo, {**CLEARED, **KEPT})
    kept = _bytes_of(repo)
    for folder in KEPT_FOLDERS:  # the copy holds config, both data days, a pack and an earlier hand-back
        assert any(name.startswith(f"{folder}/") for name in kept), folder
    elsewhere = short_dir / "elsewhere"
    elsewhere.mkdir()
    done = _demo_reset(repo, "-Backend", "fake", "-Yes", cwd=elsewhere)
    assert done.returncode == 0, (done.stdout[-2000:], done.stderr)
    for name in ("state", "runs", "outbox", "alerts"):
        assert not (repo / name).exists(), name
    assert not (repo / "data" / "run3").exists()
    assert _bytes_of(repo) == kept  # handback, Day 1, Day 2, config, bots, skills and packs: byte for byte
    assert "demo_reset: ready" in done.stdout and "FAILED" not in done.stdout
    assert _printed_commands(done.stdout) == _next_commands("fake")
    assert "python -m drivecars run --date 2026-12-21 --inbox data/day1 --label run1 --backend fake" in done.stdout


@needs_powershell
def test_demo_reset_without_yes_and_no_one_to_answer_says_it_is_cancelled_and_deletes_nothing(short_dir: Path) -> None:
    """Stdin is closed, so the answer is empty. The default backend is fake, which the real `doctor` checks."""
    repo = _copy_for_demo_reset(short_dir)
    _put(repo, {**CLEARED, **KEPT})
    before = _files(repo)
    contents = {name: (repo / name).read_bytes() for name in {**CLEARED, **KEPT}}
    done = _demo_reset(repo, cwd=short_dir)
    assert done.returncode == 1, (done.stdout[-2000:], done.stderr)
    assert CANCELLED in done.stdout
    assert "null-valued" not in done.stdout and "FAILED" not in done.stdout
    assert "demo_reset: ready" not in done.stdout and not _printed_commands(done.stdout)
    assert _files(repo) == before
    assert {name: (repo / name).read_bytes() for name in contents} == contents


@needs_powershell
@pytest.mark.parametrize("backend", ["claude-code", "api"])
def test_demo_reset_stops_when_doctor_fails_and_changes_nothing(short_dir: Path, backend: str) -> None:
    """The stub's doctor exits 4 (backend unavailable), and the call log shows that nothing else was asked for."""
    repo = _copy_for_demo_reset(short_dir)
    _put(repo, {**CLEARED, **KEPT})
    before = _files(repo)
    contents = {name: (repo / name).read_bytes() for name in {**CLEARED, **KEPT}}
    stub = _stub_python(short_dir, doctor=4, reset=0)
    done = _demo_reset(repo, "-Backend", backend, "-Yes", cwd=short_dir, stub=stub)
    assert done.returncode == 1, (done.stdout[-2000:], done.stderr)
    assert "demo_reset: FAILED: doctor exited 4; nothing was changed" in done.stdout
    assert "demo_reset: ready" not in done.stdout and not _printed_commands(done.stdout)
    assert _calls(stub) == [f"-m drivecars doctor --backend {backend}"]  # no reset, no run
    assert _files(repo) == before
    assert {name: (repo / name).read_bytes() for name in contents} == contents


@needs_powershell
@pytest.mark.parametrize("backend", ["claude-code", "api"])
def test_demo_reset_with_a_paid_backend_calls_doctor_then_reset_and_prints_the_commands_for_that_backend(
    short_dir: Path, backend: str
) -> None:
    """The stub answers doctor 0 and reset 0 (its reset deletes nothing), so the script's own removal of data\\run3 shows."""
    repo = _copy_for_demo_reset(short_dir)
    _put(repo, {**CLEARED, **KEPT})
    kept = _bytes_of(repo)
    stub = _stub_python(short_dir, doctor=0, reset=0)
    done = _demo_reset(repo, "-Backend", backend, "-Yes", cwd=short_dir, stub=stub)
    assert done.returncode == 0, (done.stdout[-2000:], done.stderr)
    assert _calls(stub) == [f"-m drivecars doctor --backend {backend}", "-m drivecars reset --yes"]  # exactly these two, in order
    assert "demo_reset: ready" in done.stdout
    assert _printed_commands(done.stdout) == _next_commands(backend)
    assert not (repo / "data" / "run3").exists()
    assert _bytes_of(repo) == kept


@needs_powershell
def test_demo_reset_stops_when_the_reset_cannot_finish_and_keeps_the_run3_inbox(short_dir: Path) -> None:
    """The stub's reset exits 75 (another command holds the lock): the script stops and keeps the Run 3 inbox."""
    repo = _copy_for_demo_reset(short_dir)
    _put(repo, {**CLEARED, **KEPT})
    before = _files(repo)
    contents = {name: (repo / name).read_bytes() for name in {**CLEARED, **KEPT}}
    stub = _stub_python(short_dir, doctor=0, reset=75)
    done = _demo_reset(repo, "-Backend", "claude-code", "-Yes", cwd=short_dir, stub=stub)
    assert done.returncode == 1, (done.stdout[-2000:], done.stderr)
    assert "demo_reset: FAILED: reset exited 75" in done.stdout
    assert "demo_reset: ready" not in done.stdout and not _printed_commands(done.stdout)
    assert _calls(stub) == ["-m drivecars doctor --backend claude-code", "-m drivecars reset --yes"]
    assert (repo / "data" / "run3" / "source_a.csv").read_bytes() == CLEARED["data/run3/source_a.csv"]
    assert _files(repo) == before
    assert {name: (repo / name).read_bytes() for name in contents} == contents


@needs_powershell
def test_demo_reset_removes_a_linked_run3_folder_itself_and_never_what_it_points_at(short_dir: Path) -> None:
    repo = _copy_for_demo_reset(short_dir)
    target = short_dir / "elsewhere"
    target.mkdir()
    (target / "keep.txt").write_bytes(b"not part of the repo\n")
    link = repo / "data" / "run3"
    _make_link("junction", link, target)
    kept = _tree(target)
    stub = _stub_python(short_dir, doctor=0, reset=0)
    done = _demo_reset(repo, "-Backend", "fake", "-Yes", cwd=short_dir, stub=stub)
    assert done.returncode == 0, (done.stdout[-2000:], done.stderr)
    assert not os.path.lexists(link)
    assert _tree(target) == kept


@needs_powershell
def test_demo_reset_removes_a_run3_that_is_a_plain_file(short_dir: Path) -> None:
    repo = _copy_for_demo_reset(short_dir)
    _put(repo, {**KEPT, "data/run3": b"not a folder\n"})
    kept = _bytes_of(repo)
    stub = _stub_python(short_dir, doctor=0, reset=0)
    done = _demo_reset(repo, "-Backend", "fake", "-Yes", cwd=short_dir, stub=stub)
    assert done.returncode == 0, (done.stdout[-2000:], done.stderr)
    assert not os.path.lexists(repo / "data" / "run3")
    assert "demo_reset: ready" in done.stdout
    assert _bytes_of(repo) == kept


@needs_powershell
def test_demo_reset_stops_with_the_reason_when_run3_holds_a_folder_and_touches_nothing_else(short_dir: Path) -> None:
    """A folder inside data\\run3 is not the script's to delete: it stops, says why, and the folder's files stay."""
    repo = _copy_for_demo_reset(short_dir)
    inner = {"data/run3/precious/keep.txt": b"mine\n", "data/run3/precious/deeper/two.csv": b"a,b\n"}
    _put(repo, {**CLEARED, **KEPT, **inner})
    outside = {name: data for name, data in CLEARED.items() if not name.startswith("data/")}  # the stub's reset leaves these
    kept = _bytes_of(repo)
    stub = _stub_python(short_dir, doctor=0, reset=0)
    done = _demo_reset(repo, "-Backend", "fake", "-Yes", cwd=short_dir, stub=stub)
    assert done.returncode == 1, (done.stdout[-2000:], done.stderr)
    failed = next(line for line in done.stdout.splitlines() if line.startswith("demo_reset: FAILED:"))
    assert "could not remove data\\run3; delete it yourself" in failed
    assert re.search(r"Reason: \S", failed), failed  # the system's own words follow, on the same line
    assert str(short_dir) not in done.stdout  # and they name no local folder
    assert "demo_reset: ready" not in done.stdout and not _printed_commands(done.stdout)
    assert {name: (repo / name).read_bytes() for name in inner} == inner  # the sub-folder, with what is in it
    assert {name: (repo / name).read_bytes() for name in outside} == outside  # state, runs, outbox, alerts
    assert _bytes_of(repo) == kept  # handback, both data days, config, bots, skills and packs


@needs_powershell
def test_demo_reset_shows_the_path_from_the_repo_root_when_a_run3_file_cannot_be_removed(short_dir: Path) -> None:
    """A file that is open elsewhere cannot be deleted on Windows, and the system's reason names the file's full path. The
    failure line must show it from the repo root (.\\data\\run3\\...), never the folder this copy sits in."""
    repo = _copy_for_demo_reset(short_dir)
    held = repo / "data" / "run3" / "held.csv"
    _put(repo, {"data/run3/held.csv": b"a,b\n"})
    stub = _stub_python(short_dir, doctor=0, reset=0)
    with held.open("rb"):  # while it is open here, the delete is refused (a sharing violation)
        done = _demo_reset(repo, "-Backend", "fake", "-Yes", cwd=short_dir, stub=stub)
    assert done.returncode == 1, (done.stdout[-2000:], done.stderr)
    failed = next(line for line in done.stdout.splitlines() if line.startswith("demo_reset: FAILED:"))
    assert "could not remove data\\run3; delete it yourself. Reason: " in failed
    assert ".\\data\\run3\\held.csv" in failed, failed  # the path as the repo root sees it
    assert str(repo) not in done.stdout and str(short_dir) not in done.stdout and str(repo).lower() not in done.stdout.lower()
    assert failed == failed.strip()  # no trailing blank from the end of the system's message
    assert held.read_bytes() == b"a,b\n"
