"""Every text file in the repo has the line endings ``.gitattributes`` asks for: LF, and CRLF only for ``*.ps1``.

A file with CRLF in a tree that says LF reads as changed in every line on the next checkout, and one with LF where
Windows PowerShell scripts need CRLF can break there. The check reads the raw bytes (a text-mode read would hide the
difference) and skips what is not source: the virtual environment, git's own folder and the caches (at any depth), the
run folders (state, runs, outbox, alerts and handback) at the repo root only, so a pack's own state/ is still checked,
and binary files: by extension, or a NUL byte anywhere in the file, which is how git's ``text=auto`` tells.
"""

from __future__ import annotations

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
# Folders that hold no source, at any depth: the environment, git, and the caches of Python, pytest and the checkers.
SKIP_DIRS = frozenset({".venv", ".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})
SKIP_DIR_SUFFIXES = (".egg-info",)
# What a run writes into the repo root. Only the root's own folders of these names are skipped: a pack may hold a state/.
RUN_DIRS = frozenset({"state", "runs", "outbox", "alerts", "handback"})
BINARY_SUFFIXES = frozenset({".xlsx", ".sqlite", ".db", ".png", ".jpg", ".jpeg", ".gif", ".zip", ".pdf", ".ico", ".woff",
                             ".woff2"})  # fmt: skip


def read_rules(root: Path) -> tuple[str, dict[str, str]]:
    """``.gitattributes`` as (the ending of every file, the ending of each suffix that differs).

    Only the two pattern shapes the file uses are understood, ``*`` and ``*.ext``; any other pattern with an ``eol=``
    stops the test, so a new rule is read here on purpose and never skipped by accident."""
    default: str | None = None
    by_suffix: dict[str, str] = {}
    for line in (root / ".gitattributes").read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if not parts or parts[0].startswith("#"):
            continue
        pattern, attributes = parts[0], parts[1:]
        eols = [a.removeprefix("eol=") for a in attributes if a.startswith("eol=")]
        if not eols:
            continue
        assert eols[0] in ("lf", "crlf"), f".gitattributes: eol={eols[0]} is not understood by this test"
        if pattern == "*":
            default = eols[0]
        elif pattern.startswith("*.") and not set("*?[]/") & set(pattern[2:]):
            by_suffix[pattern[1:].lower()] = eols[0]
        else:
            raise AssertionError(f".gitattributes: the pattern {pattern!r} is not understood by this test")
    assert default is not None, ".gitattributes has no `*` line with eol="
    return default, by_suffix


def text_files(root: Path) -> list[Path]:
    """Every file under ``root`` that is not in a skipped folder and has no binary suffix, sorted."""
    found: list[Path] = []
    for folder, dirs, names in os.walk(root):
        at_root = Path(folder) == root
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.endswith(SKIP_DIR_SUFFIXES) and not (at_root and d in RUN_DIRS)]
        found += [Path(folder) / n for n in names if Path(n).suffix.lower() not in BINARY_SUFFIXES]
    return sorted(found)


def violations(root: Path, rules: tuple[str, dict[str, str]]) -> list[str]:
    """One line per text file whose line endings break the rules, counted from the bytes."""
    default, by_suffix = rules
    broken: list[str] = []
    for path in text_files(root):
        data = path.read_bytes()
        if b"\x00" in data:  # binary whatever its name, as git's text=auto reads it: git leaves its line endings alone
            continue
        crlf, cr, lf = data.count(b"\r\n"), data.count(b"\r"), data.count(b"\n") - data.count(b"\r\n")
        want = by_suffix.get(path.suffix.lower(), default)
        # LF: no CR byte at all. CRLF: every line ends in CRLF, no bare LF and no lone CR.
        if (want == "lf" and cr) or (want == "crlf" and (lf or cr != crlf)):
            broken.append(f"{path.relative_to(root).as_posix()}: {crlf} CRLF, {lf} bare LF, {cr - crlf} lone CR; wants {want.upper()}")
    return broken


def test_gitattributes_asks_for_lf_and_crlf_for_powershell_scripts_only() -> None:
    assert read_rules(REPO_ROOT) == ("lf", {".ps1": "crlf"})


def test_every_text_file_in_the_repo_has_the_line_endings_gitattributes_asks_for() -> None:
    found = violations(REPO_ROOT, read_rules(REPO_ROOT))
    assert not found, "line endings that break .gitattributes:\n" + "\n".join(found)


def test_the_check_finds_a_wrong_ending_and_skips_what_is_not_source(tmp_path: Path) -> None:
    """The check is not a stub: a CRLF Python file fails it, and only the files that break the rules are named."""
    (tmp_path / ".gitattributes").write_bytes((REPO_ROOT / ".gitattributes").read_bytes())
    wrong = {
        "bad.py": b"x = 1\r\ny = 2\r\n",  # CRLF where LF is wanted
        "mixed.md": b"one\ntwo\r\nthree\n",  # LF with one CRLF line
        "lone.txt": b"one\rtwo\n",  # a lone CR
        "bad.ps1": b"Write-Host 1\nWrite-Host 2\r\n",  # a script with a bare LF
        "lone.ps1": b"Write-Host 1\r\rWrite-Host 2\r\n",  # a script with a lone CR
    }
    fine = {
        "good.py": b"x = 1\ny = 2\n",
        "good.ps1": b"Write-Host 1\r\nWrite-Host 2\r\n",
        "no_newline.txt": b"no line break at all",
        "empty.py": b"",
    }
    skipped = {  # CRLF everywhere below, none of it checked
        "state/a.txt": b"a\r\n",
        "runs/run1/a.txt": b"a\r\n",
        "outbox/a.jsonl": b"a\r\n",
        "alerts/a.txt": b"a\r\n",
        "handback/run1/a.txt": b"a\r\n",
        ".venv/Lib/site.py": b"a\r\n",
        ".git/config": b"a\r\n",
        "pkg/__pycache__/a.txt": b"a\r\n",
        ".pytest_cache/a.txt": b"a\r\n",
        ".mypy_cache/a.json": b"a\r\n",
        ".ruff_cache/a.txt": b"a\r\n",
        "drivecars.egg-info/PKG-INFO": b"a\r\n",
        "data/book.xlsx": b"PK\r\n\x00\x01",
        "data/state.sqlite": b"\r\n\x00",
    }
    for rel, data in {**wrong, **fine, **skipped}.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    found = violations(tmp_path, read_rules(tmp_path))

    assert sorted(line.split(":")[0] for line in found) == sorted(wrong)
    assert next(line for line in found if line.startswith("bad.py")) == "bad.py: 2 CRLF, 0 bare LF, 0 lone CR; wants LF"
    assert next(line for line in found if line.startswith("bad.ps1")) == "bad.ps1: 1 CRLF, 1 bare LF, 0 lone CR; wants CRLF"


def test_a_run_folder_name_is_skipped_only_at_the_repo_root(tmp_path: Path) -> None:
    """A pack's own state/ folder holds source, so the check goes into it; the root's run folders are still skipped."""
    (tmp_path / ".gitattributes").write_bytes((REPO_ROOT / ".gitattributes").read_bytes())
    crlf = b"x = 1\r\n"
    skipped = [  # the root's own run folders (and whatever is inside them), and the environment, git and caches anywhere
        "state/a.py", "runs/a.py", "outbox/a.py", "alerts/a.py", "handback/a.py", "state/inner/state/a.py",
        "packs/x/.venv/a.py", "packs/x/.git/a.py", "packs/x/__pycache__/a.py", "packs/x/.ruff_cache/a.py",
    ]  # fmt: skip
    caught = [f"packs/x/{name}/a.py" for name in ("state", "runs", "outbox", "alerts", "handback")]
    for rel in [*skipped, *caught]:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_bytes(crlf)

    found = violations(tmp_path, read_rules(tmp_path))

    assert sorted(line.split(":")[0] for line in found) == sorted(caught)


def test_a_file_with_a_nul_byte_is_binary_whatever_its_extension(tmp_path: Path) -> None:
    """Git's text=auto leaves a file with a NUL byte alone, so the check does too; the same text without a NUL is checked."""
    (tmp_path / ".gitattributes").write_bytes((REPO_ROOT / ".gitattributes").read_bytes())
    (tmp_path / "blob.unknown").write_bytes(b"a\r\nb\x00c\r\n")  # an extension on no list, but a NUL byte: skipped
    (tmp_path / "late.py").write_bytes(b"x = 1\r\n" * 100 + b"\x00")  # the NUL comes last: still skipped
    (tmp_path / "text.unknown").write_bytes(b"a\r\nb c\r\n")  # the same without a NUL: text, and wrong

    found = violations(tmp_path, read_rules(tmp_path))

    assert [line.split(":")[0] for line in found] == ["text.unknown"]
