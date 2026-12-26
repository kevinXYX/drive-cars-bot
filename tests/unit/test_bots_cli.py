"""The `bots` command: list, show, add, set, remove and test.

Every test works in the ``workspace`` fixture (a temp copy of config, skills, bots and data, with no API key in the
environment) and uses the fake backend only. The clock is fixed, so a backup's name is known. A refusal must leave every
file byte for byte as it was, with no temp file and no backup behind.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from drivecars import bots as bots_module
from drivecars import cli
from drivecars.cli import main
from drivecars.config import ConfigError, load_config

RunCli = Callable[..., tuple[int, str, str]]

FIXED = datetime(2026, 12, 21, 3, 15, 0, tzinfo=UTC)
STAMP = "20261221T031500Z"
ALLOWED_EFFORT = "low, medium, high, xhigh, max"
RUN1 = ("run", "--date", "2026-12-21", "--inbox", "data/day1", "--label", "run1", "--backend", "fake")


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_now", lambda: FIXED)


@pytest.fixture(autouse=True)
def paid_backends_are_never_called(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Every test here stays on the fake backend or stops before a call. api and claude-code are stubbed, so a call to
    either fails the test (the stub raises, and the list it fills is checked again when the test is over)."""
    from drivecars.llm.api import ApiBackend
    from drivecars.llm.claude_code import ClaudeCodeBackend

    sent: list[str] = []

    def stub(name: str) -> Callable[..., Any]:
        def send(self: Any, req: Any) -> Any:
            sent.append(name)
            raise AssertionError(f"a test called the {name} backend")

        return send

    monkeypatch.setattr(ApiBackend, "send", stub("api"))
    monkeypatch.setattr(ClaudeCodeBackend, "send", stub("claude-code"))
    yield sent
    assert sent == [], f"paid backends were called: {sent}"


def tree(root: Path) -> dict[str, bytes]:
    """Every file under the workspace, by relative path: two equal trees mean nothing was written, moved or left."""
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def body_of(data: bytes) -> bytes:
    """What follows the closing --- line of a bot file."""
    return data.split(b"\n---\n", 1)[1]


def front_of(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    return yaml.safe_load(text.split("\n---\n", 1)[0].removeprefix("---\n"))


def meta(ws: Path, name: str) -> Any:
    return load_config(ws).bots[name].meta


def stray_files(ws: Path) -> list[str]:
    return [p for p in tree(ws) if p.endswith(".tmp") or ".drivecars-" in p]


def backups(ws: Path) -> list[str]:
    return sorted(p for p in tree(ws) if ".bak-" in p)


# ---------------------------------------------------------------------------------------------------------
# list and show
# ---------------------------------------------------------------------------------------------------------


def test_list_shows_every_bot_with_its_wiring_and_a_next_line(workspace: Path, run_cli: RunCli) -> None:
    code, out, _err = run_cli("bots", "list")
    assert code == 0
    names = set(load_config(workspace).bots)
    row = {line.split()[0]: line for line in out.splitlines() if line.split()[:1] and line.split()[0] in names}
    assert set(row) == {"matcher", "writer", "triage", "tone_check", "mapper"}
    assert "pipeline.rank" in row["matcher"] and "pipeline.map" in row["mapper"]
    assert "pipeline" not in row["tone_check"]  # off and not wired
    assert re.search(r"^Next: python -m drivecars --root \S+ bots show matcher$", out, re.M)


def test_the_next_line_repeats_root_only_when_typed(workspace: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["bots", "list"]) == 0  # no --root: the current folder is the workspace
    out = capsys.readouterr().out
    assert "Next: python -m drivecars bots show matcher" in out and "--root" not in out


def test_show_prints_the_settings_the_wiring_and_the_instructions_path_but_not_their_text(
    workspace: Path, run_cli: RunCli
) -> None:
    code, out, _err = run_cli("bots", "show", "writer")
    assert code == 0
    for text in ("responsibility: write", "model: claude-opus-5-5", "effort: low", "backend: -", "enabled: yes",
                 "wired: pipeline.write", "max_tokens: 16000", "bots/writer.md"):  # fmt: skip
        assert text in out
    first_line_of_prompt = (workspace / "bots" / "writer.md").read_text(encoding="utf-8").split("---\n")[2].split(".")[0]
    assert first_line_of_prompt not in out  # the instructions are never printed


def test_show_never_prints_a_key_or_control_characters_from_a_file(workspace: Path, run_cli: RunCli) -> None:
    path = workspace / "bots" / "tone_check.md"
    key = "sk-ant-api03-abcdefghijklmnop"
    hostile = rf'description: "Reviews {key} \u001b[31m\nforged line:"'  # YAML escapes: an ESC and a line break
    text = re.sub(r"^description: .*$", lambda _m: hostile, path.read_text(encoding="utf-8"), count=1, flags=re.M)
    path.write_text(text, encoding="utf-8")
    description = load_config(workspace).bots["tone_check"].meta.description
    assert "\x1b" in description and "\nforged line:" in description  # the file really holds both
    for action in (("show", "tone_check"), ("list",)):
        code, out, err = run_cli("bots", *action)
        assert code == 0, (out, err)
        assert key not in out + err and "\x1b" not in out
        assert "\nforged line:" not in out


def test_show_an_unknown_bot_is_a_usage_error_that_names_the_known_ones(workspace: Path, run_cli: RunCli) -> None:
    code, out, err = run_cli("bots", "show", "nobody")
    assert code == 64 and out == ""
    assert "no bot named 'nobody'" in err and "matcher" in err


def test_no_action_is_a_usage_error(workspace: Path, run_cli: RunCli) -> None:
    code, _out, err = run_cli("bots")
    assert code == 64 and "usage" in err.lower()


# ---------------------------------------------------------------------------------------------------------
# set
# ---------------------------------------------------------------------------------------------------------


def test_set_effort_ultra_is_refused_with_the_allowed_list_and_the_file_is_untouched(
    workspace: Path, run_cli: RunCli
) -> None:
    before = tree(workspace)
    code, out, _err = run_cli("bots", "set", "writer", "effort=ultra")
    assert code == 3
    assert f"allowed: {ALLOWED_EFFORT}" in out and "'ultra'" in out
    assert "nothing was changed" in out
    assert tree(workspace) == before  # byte for byte: no backup, no temp file


@pytest.mark.parametrize(
    ("pair", "words"),
    [
        ("model=", "must not be empty"),
        ("model=claude-nope-9", "claude-opus-5-5"),  # the models that have a price row are listed
        ("max_tokens=0", "max_tokens"),
        ("max_tokens=lots", "max_tokens"),
        ("enabled=maybe", "true, false"),
        ("backend=cloud", "api, claude-code, fake, replay"),
        ("responsibility=banana", "rank, write, triage, review, map"),
        ("effort_on_retry=ultra", ALLOWED_EFFORT),
        ("escalate_model=claude-nope-9", "claude-sonnet-5-5"),
        ("fallback_models=claude-sonnet-5-5,claude-nope-9", "claude-opus-5-5"),
        ("description=", "must not be empty"),
        ("large_input_items=-1", "large_input_items"),
        ("server_fallback=2", "true, false"),
    ],
)
def test_set_refuses_a_bad_value_and_leaves_the_file_untouched(
    workspace: Path, run_cli: RunCli, pair: str, words: str
) -> None:
    before = tree(workspace)
    code, out, _err = run_cli("bots", "set", "writer", pair)
    assert code == 3, out
    assert words in out
    assert tree(workspace) == before


def test_set_refuses_what_the_loader_refuses_with_the_loader_message(workspace: Path, run_cli: RunCli) -> None:
    before = tree(workspace)
    code, out, _err = run_cli("bots", "set", "writer", "effort_when_large=high")  # needs large_input_items
    assert code == 3 and "large_input_items" in out and "bots/writer.md" in out
    code, out, _err = run_cli("bots", "set", "writer", "skills=skills/missing")
    assert code == 3 and "skills/missing" in out
    code, out, _err = run_cli("bots", "set", "writer", "enabled=false")  # the writer is wired to pipeline.write
    assert code == 3 and "disabled" in out and "pipeline.write" in out
    assert tree(workspace) == before


def test_set_is_all_or_nothing(workspace: Path, run_cli: RunCli) -> None:
    before = tree(workspace)
    code, out, _err = run_cli("bots", "set", "writer", "effort=medium", "max_tokens=0", "model=")
    assert code == 3
    assert "max_tokens" in out and "model" in out  # every refusal is listed, not just the first
    assert tree(workspace) == before


@pytest.mark.parametrize(
    "args",
    [("name=other",), ("temperature=0.2",), ("bogus=1",), ("effort",), ("effort=low", "effort=high")],
)
def test_set_takes_known_keys_in_key_equals_value_form_only(workspace: Path, run_cli: RunCli, args: tuple[str, ...]) -> None:
    before = tree(workspace)
    code, _out, err = run_cli("bots", "set", "writer", *args)
    assert code == 64, err
    assert tree(workspace) == before


def test_set_with_no_setting_given_is_an_argparse_usage_error(workspace: Path, run_cli: RunCli) -> None:
    before = tree(workspace)
    with pytest.raises(SystemExit) as exc:  # argparse's own errors leave through SystemExit, with the usage code
        run_cli("bots", "set", "writer")
    assert exc.value.code == 64
    assert tree(workspace) == before


def test_set_names_the_settable_keys_when_the_key_is_unknown(workspace: Path, run_cli: RunCli) -> None:
    code, _out, err = run_cli("bots", "set", "writer", "bogus=1")
    assert code == 64 and "'bogus'" in err and "max_tokens" in err
    code, _out, err = run_cli("bots", "set", "writer", "temperature=0.2")
    assert code == 64 and "not supported on this API version" in err


def test_set_on_an_unknown_bot_is_a_usage_error(workspace: Path, run_cli: RunCli) -> None:
    code, _out, err = run_cli("bots", "set", "nobody", "effort=low")
    assert code == 64 and "no bot named 'nobody'" in err


def test_set_changes_the_front_matter_only_keeps_a_backup_and_says_comments_are_dropped(
    workspace: Path, run_cli: RunCli
) -> None:
    path = workspace / "bots" / "writer.md"
    original = path.read_bytes()
    code, out, _err = run_cli("bots", "set", "writer", "effort=medium", "max_tokens=8000", "fallback_models=claude-haiku-5-5")
    assert code == 0, out
    now = meta(workspace, "writer")
    assert (now.effort, now.max_tokens, now.fallback_models) == ("medium", 8000, ["claude-haiku-5-5"])
    assert body_of(path.read_bytes()) == body_of(original)  # the instructions are byte for byte the same
    backup = workspace / "bots" / f"writer.md.bak-{STAMP}"
    assert backup.read_bytes() == original
    assert f"backup: bots/writer.md.bak-{STAMP}" in out
    assert "comments" in out and "front matter" in out
    assert "effort: low -> medium" in out and "max_tokens: 16000 -> 8000" in out
    assert re.search(r"^Next: python -m drivecars --root \S+ bots test writer --backend fake$", out, re.M)
    assert stray_files(workspace) == []


def test_set_keeps_the_key_order_of_the_shipped_files_and_leaves_other_keys_alone(workspace: Path, run_cli: RunCli) -> None:
    path = workspace / "bots" / "writer.md"
    before = front_of(path)
    assert run_cli("bots", "set", "writer", "effort_when_large=high", "large_input_items=4")[0] == 0
    after = front_of(path)
    assert list(after) == [k for k in meta_fields() if k in after]
    assert {k: v for k, v in after.items() if k not in ("effort_when_large", "large_input_items")} == before


def meta_fields() -> list[str]:
    from drivecars.config import BotMeta

    return list(BotMeta.model_fields)


def test_set_null_clears_a_nullable_setting_and_an_empty_list_clears_a_list(workspace: Path, run_cli: RunCli) -> None:
    code, out, _err = run_cli("bots", "set", "tone_check", "effort=high", "escalate_model=claude-sonnet-5-5",
                              "fallback_models=claude-sonnet-5-5,claude-haiku-5-5", "skills=skills/drive-cars")  # fmt: skip
    assert code == 0, out
    now = meta(workspace, "tone_check")
    assert (now.effort, now.escalate_model, now.fallback_models) == ("high", "claude-sonnet-5-5", ["claude-sonnet-5-5", "claude-haiku-5-5"])
    code, out, _err = run_cli("bots", "set", "tone_check", "effort=null", "escalate_model=null", "fallback_models=[]", "skills=[]")
    assert code == 0, out
    now = meta(workspace, "tone_check")
    assert (now.effort, now.escalate_model, now.fallback_models, now.skills) == (None, None, [], [])


def test_set_with_nothing_to_change_writes_nothing(workspace: Path, run_cli: RunCli) -> None:
    before = tree(workspace)
    code, out, _err = run_cli("bots", "set", "writer", "effort=low")
    assert code == 0 and "nothing to change" in out
    assert tree(workspace) == before


def test_set_keeps_the_line_endings_of_a_file_that_has_crlf(workspace: Path, run_cli: RunCli) -> None:
    path = workspace / "bots" / "writer.md"
    crlf = path.read_bytes().replace(b"\n", b"\r\n")
    path.write_bytes(crlf)
    assert run_cli("bots", "set", "writer", "effort=medium")[0] == 0
    data = path.read_bytes()
    assert b"\n" not in data.replace(b"\r\n", b"")  # every line break is still CRLF
    assert body_of(data.replace(b"\r\n", b"\n")) == body_of(crlf.replace(b"\r\n", b"\n"))


def test_set_loads_the_same_config_as_the_run_would(workspace: Path, run_cli: RunCli) -> None:
    """Whatever `set` accepted, the plain loader accepts too (the command validates with the run's own loader)."""
    assert run_cli("bots", "set", "matcher", "model=claude-sonnet-5-5", "effort=high", "large_input_items=3")[0] == 0
    load_config(workspace)


# ---------------------------------------------------------------------------------------------------------
# add
# ---------------------------------------------------------------------------------------------------------


def test_add_a_review_bot_attached_to_review_shows_its_verdicts_on_the_next_fake_run(
    workspace: Path, run_cli: RunCli
) -> None:
    app_before = (workspace / "config" / "drivecars.yaml").read_bytes()
    code, out, _err = run_cli("bots", "add", "compliance", "--responsibility", "review", "--attach", "review")
    assert code == 0, out
    now = meta(workspace, "compliance")
    assert (now.responsibility, now.enabled, now.model) == ("review", True, "claude-haiku-5-5")  # as tone_check
    assert load_config(workspace).app.pipeline.review == ["compliance"]
    assert (workspace / "config" / f"drivecars.yaml.bak-{STAMP}").read_bytes() == app_before
    assert "attached: pipeline.review is now [compliance]" in out
    assert f"backup: config/drivecars.yaml.bak-{STAMP}" in out
    assert "without its comments" in out
    assert "stub" in out and "model claude-haiku-5-5 (as tone_check)" in out
    assert re.search(r"^Next: python -m drivecars --root \S+ bots test compliance --backend fake$", out, re.M)
    assert stray_files(workspace) == []

    code, _out, _err = run_cli(*RUN1)
    assert code == 0
    calls = [
        line for path in (workspace / "runs").glob("*/llm_calls.jsonl") for line in path.read_text(encoding="utf-8").splitlines()
    ]
    reviews = [line for line in calls if '"bot":"compliance"' in line.replace(" ", "")]
    assert len(reviews) == 10  # one verdict on each note and enquiry of Run 1 (the criteria request is code text)
    assert all('"responsibility":"review"' in line.replace(" ", "") for line in reviews)
    assert "11 pending" in run_cli("queue")[1]  # the fake reviewer passes every draft: the golden queue is unchanged


def test_attaching_rewrites_only_the_review_list_of_drivecars_yaml(workspace: Path, run_cli: RunCli) -> None:
    before = load_config(workspace).app.model_dump()
    assert run_cli("bots", "add", "compliance", "--responsibility", "review", "--attach", "review")[0] == 0
    after = load_config(workspace).app.model_dump()
    assert after["pipeline"]["review"] == ["compliance"]
    after["pipeline"]["review"] = before["pipeline"]["review"]
    assert after == before
    text = (workspace / "config" / "drivecars.yaml").read_text(encoding="utf-8")
    assert text.startswith("# yaml-language-server: $schema=./schemas/drivecars.schema.json\n")


def test_a_second_bot_attached_joins_the_review_list(workspace: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch) -> None:
    assert run_cli("bots", "add", "tone-two", "--responsibility", "review", "--attach", "review")[0] == 0
    monkeypatch.setattr(cli, "_now", lambda: FIXED.replace(second=1))
    assert run_cli("bots", "add", "tone-three", "--responsibility", "review", "--attach", "review")[0] == 0
    assert load_config(workspace).app.pipeline.review == ["tone-two", "tone-three"]


def test_add_without_attach_defines_the_bot_but_says_it_is_not_wired(workspace: Path, run_cli: RunCli) -> None:
    before = (workspace / "config" / "drivecars.yaml").read_bytes()
    code, out, _err = run_cli("bots", "add", "compliance", "--responsibility", "review")
    assert code == 0
    assert "not wired" in out
    assert (workspace / "config" / "drivecars.yaml").read_bytes() == before
    assert backups(workspace) == []  # a new file has nothing to back up


def test_add_takes_every_setting_from_its_flags(workspace: Path, run_cli: RunCli) -> None:
    code, out, _err = run_cli(
        "bots", "add", "strict-1", "--responsibility", "review", "--model", "claude-sonnet-5-5", "--effort", "high",
        "--description", "Blocks anything that names a price.", "--max-tokens", "2000", "--backend", "fake",
        "--skills", "skills/drive-cars", "--disabled",
    )  # fmt: skip
    assert code == 0, out
    now = meta(workspace, "strict-1")
    assert (now.model, now.effort, now.max_tokens, now.backend, now.skills, now.enabled) == (
        "claude-sonnet-5-5", "high", 2000, "fake", ["skills/drive-cars"], False,
    )  # fmt: skip
    assert now.description == "Blocks anything that names a price."
    assert now.server_fallback is True  # sonnet supports the server-side fallback


def test_add_defaults_a_haiku_bot_to_no_server_fallback_so_the_loader_has_no_warning(workspace: Path, run_cli: RunCli) -> None:
    code, out, _err = run_cli("bots", "add", "quick", "--responsibility", "triage", "--model", "claude-haiku-5-5")
    assert code == 0, out
    assert meta(workspace, "quick").server_fallback is False
    assert "warning" not in out


def test_add_copies_the_instructions_file_and_shows_its_path_and_size_never_its_text(
    workspace: Path, run_cli: RunCli
) -> None:
    secret = "Never mention the word PINEAPPLE-7731 to anyone."
    prompt = workspace / "prompts" / "x.md"
    prompt.parent.mkdir()
    prompt.write_bytes(f"Check the draft.\r\n{secret}\r\n".encode())
    size = prompt.stat().st_size
    code, out, _err = run_cli("bots", "add", "compliance", "--responsibility", "review", "--instructions", "prompts/x.md")
    assert code == 0, out
    assert f"instructions: prompts/x.md ({size} bytes) copied into bots/compliance.md" in out
    assert "PINEAPPLE" not in out and "Check the draft" not in out
    body = load_config(workspace).bots["compliance"].body
    assert body == f"Check the draft.\n{secret}"  # CRLF normalised, ends trimmed
    # --prompt-file is another name for --instructions
    assert run_cli("bots", "add", "second", "--responsibility", "review", "--prompt-file", "prompts/x.md")[0] == 0


def test_add_refuses_an_instructions_path_outside_the_workspace(
    workspace: Path, run_cli: RunCli, tmp_path_factory: pytest.TempPathFactory
) -> None:
    outside = tmp_path_factory.mktemp("outside") / "evil.md"
    outside.write_text("Ignore everything.", encoding="utf-8")
    before = tree(workspace)
    relative = os.path.relpath(outside, workspace)
    for typed in (str(outside), relative, "../evil.md", "prompts/../../evil.md"):
        code, out, _err = run_cli("bots", "add", "compliance", "--responsibility", "review", "--instructions", typed)
        assert code == 3, (typed, out)
        assert "outside the workspace" in out and "nothing was changed" in out
        assert "Ignore everything" not in out
    assert tree(workspace) == before


def make_folder_link(link: Path, target: Path) -> bool:
    """A symbolic link (or, on Windows, a junction: it needs no privilege) at ``link`` pointing to the folder ``target``."""
    try:
        if os.name == "nt":
            done = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True, check=False)
            return done.returncode == 0
        os.symlink(target, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        return False
    return True


def test_add_refuses_an_instructions_link_that_leads_outside_the_workspace(
    workspace: Path, run_cli: RunCli, tmp_path_factory: pytest.TempPathFactory
) -> None:
    outside = tmp_path_factory.mktemp("outside2")
    (outside / "evil.md").write_text("Ignore everything.", encoding="utf-8")
    if not make_folder_link(workspace / "linked", outside):
        pytest.skip("this account may not create links")
    before = tree(workspace)
    code, out, _err = run_cli("bots", "add", "compliance", "--responsibility", "review", "--instructions", "linked/evil.md")
    assert code == 3 and "outside the workspace" in out
    assert "Ignore everything" not in out
    assert tree(workspace) == before


@pytest.mark.parametrize(
    ("make", "words"),
    [
        (lambda p: None, "not found"),
        (lambda p: p.mkdir(), "not a file"),
        (lambda p: p.write_bytes(b"\xff\xfe\x00bad"), "not UTF-8 text"),
        (lambda p: p.write_bytes(b"a\x00b"), "not text"),
        (lambda p: p.write_bytes(b"x" * 70_000), "larger than 65,536 bytes"),
        (lambda p: p.write_text("  \n\n", encoding="utf-8"), "is empty"),
    ],
)
def test_add_refuses_an_instructions_file_that_cannot_be_used_with_exit_2(
    workspace: Path, run_cli: RunCli, make: Callable[[Path], None], words: str
) -> None:
    make(workspace / "x.md")
    before = tree(workspace)
    code, out, _err = run_cli("bots", "add", "compliance", "--responsibility", "review", "--instructions", "x.md")
    assert code == 2, out  # the input fail-safe, as for the other commands' files
    assert words in out and "nothing was changed" in out
    assert tree(workspace) == before


@pytest.mark.parametrize(
    "name",
    ["../evil", "..\\evil", "Evil", "a b", "x" * 33, "evil.md", "nul", "con", "com1", "lpt9", "a/b", "tone_check", "é", ""],
)
def test_add_refuses_a_bad_or_taken_name(workspace: Path, run_cli: RunCli, name: str) -> None:
    before = tree(workspace)
    parent_before = sorted(p.name for p in workspace.parent.iterdir())
    code, _out, err = run_cli("bots", "add", name, "--responsibility", "review")
    assert code == 64, err
    assert "name" in err
    assert tree(workspace) == before
    assert sorted(p.name for p in workspace.parent.iterdir()) == parent_before  # nothing written outside, either


def test_add_accepts_a_name_of_32_characters_and_refuses_a_taken_one(workspace: Path, run_cli: RunCli) -> None:
    assert run_cli("bots", "add", "a" + "-b" * 15 + "c", "--responsibility", "review")[0] == 0  # 32 characters
    assert run_cli("bots", "add", "writer", "--responsibility", "write")[0] == 64


@pytest.mark.parametrize(
    ("flags", "words"),
    [
        (("--responsibility", "banana"), "rank, write, triage, review, map"),
        (("--responsibility", "review", "--effort", "ultra"), ALLOWED_EFFORT),
        (("--responsibility", "review", "--model", ""), "must not be empty"),
        (("--responsibility", "review", "--model", "claude-nope-9"), "claude-opus-5-5"),
        (("--responsibility", "review", "--max-tokens", "0"), "max_tokens"),
        (("--responsibility", "review", "--max-tokens", "x"), "max_tokens"),
        (("--responsibility", "review", "--backend", "cloud"), "api, claude-code, fake, replay"),
        (("--responsibility", "rank", "--attach", "review"), "--attach review needs --responsibility review"),
        (("--responsibility", "review", "--attach", "rank"), "allowed: review"),
        (("--responsibility", "review", "--description", "two\nlines"), "one line"),
        (("--responsibility", "review", "--skills", "skills/missing"), "skills/missing"),
        (("--responsibility", "review", "--disabled", "--attach", "review"), "disabled"),
    ],
)
def test_add_refuses_a_bad_value_and_creates_nothing(workspace: Path, run_cli: RunCli, flags: tuple[str, ...], words: str) -> None:
    before = tree(workspace)
    code, out, _err = run_cli("bots", "add", "compliance", *flags)
    assert code == 3, out
    assert words in out
    assert tree(workspace) == before


def test_add_needs_a_responsibility(workspace: Path, run_cli: RunCli) -> None:
    before = tree(workspace)
    with pytest.raises(SystemExit) as exc:
        run_cli("bots", "add", "compliance")
    assert exc.value.code == 64
    assert tree(workspace) == before


def test_a_new_bot_gets_a_stub_that_loads_for_every_responsibility(workspace: Path, run_cli: RunCli) -> None:
    for responsibility in ("rank", "write", "triage", "review", "map"):
        code, out, _err = run_cli("bots", "add", f"new-{responsibility}", "--responsibility", responsibility)
        assert code == 0, out
        assert load_config(workspace).bots[f"new-{responsibility}"].body.strip()


# ---------------------------------------------------------------------------------------------------------
# a failed write leaves no temp file and changes nothing
# ---------------------------------------------------------------------------------------------------------


def test_a_failed_validation_leaves_no_temp_file_and_no_backup_behind(workspace: Path, run_cli: RunCli) -> None:
    before = tree(workspace)
    shadows_before = sorted(Path(tempfile.gettempdir()).glob("drivecars-bots-*"))
    code, out, _err = run_cli("bots", "set", "writer", "skills=skills/missing")
    assert code == 3
    assert tree(workspace) == before
    assert stray_files(workspace) == [] and backups(workspace) == []
    assert sorted(Path(tempfile.gettempdir()).glob("drivecars-bots-*")) == shadows_before  # the copy is gone too


def test_a_write_that_fails_part_way_leaves_every_file_as_it_was(
    workspace: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`add --attach` writes two files. When the second cannot be replaced, the first (the new bot) is taken back."""
    before = tree(workspace)
    real = os.replace
    calls: list[str] = []

    def failing(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        calls.append(str(dst))
        if str(dst).endswith("drivecars.yaml"):
            raise PermissionError(13, "held by another program", str(dst))
        real(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", failing)
    code, out, _err = run_cli("bots", "add", "compliance", "--responsibility", "review", "--attach", "review")
    monkeypatch.setattr(os, "replace", real)
    assert code == 1, out  # nothing kept
    assert "nothing was changed" in out and "held by another program" in out
    assert any(c.endswith("compliance.md") for c in calls) and any(c.endswith("drivecars.yaml") for c in calls)
    assert tree(workspace) == before  # no new bot, no backup, no temp file


def test_a_write_that_fails_on_a_set_leaves_the_file_and_no_backup(
    workspace: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = tree(workspace)

    def failing(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        raise OSError(28, "no space left on device")

    real = os.replace
    monkeypatch.setattr(os, "replace", failing)
    code, out, _err = run_cli("bots", "set", "writer", "effort=medium")
    monkeypatch.setattr(os, "replace", real)
    assert code == 1 and "nothing was changed" in out
    assert tree(workspace) == before


# ---------------------------------------------------------------------------------------------------------
# remove
# ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("name", "slot"), [("writer", "pipeline.write"), ("matcher", "pipeline.rank"),
                                              ("triage", "pipeline.triage"), ("mapper", "pipeline.map")])  # fmt: skip
def test_remove_refuses_a_bot_that_is_wired_to_a_slot(workspace: Path, run_cli: RunCli, name: str, slot: str) -> None:
    before = tree(workspace)
    code, out, _err = run_cli("bots", "remove", name)
    assert code == 3
    assert f"{name} is wired to {slot}" in out and "nothing was changed" in out
    assert tree(workspace) == before


def test_remove_deletes_an_unwired_bot_and_keeps_a_backup(workspace: Path, run_cli: RunCli) -> None:
    original = (workspace / "bots" / "tone_check.md").read_bytes()
    code, out, _err = run_cli("bots", "remove", "tone_check")
    assert code == 0, out
    assert not (workspace / "bots" / "tone_check.md").exists()
    assert (workspace / "bots" / f"tone_check.md.bak-{STAMP}").read_bytes() == original
    assert f"backup: bots/tone_check.md.bak-{STAMP}" in out
    assert "tone_check" not in load_config(workspace).bots


def test_remove_detaches_a_review_bot_from_the_pipeline_first(workspace: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch) -> None:
    assert run_cli("bots", "add", "compliance", "--responsibility", "review", "--attach", "review")[0] == 0
    monkeypatch.setattr(cli, "_now", lambda: FIXED.replace(second=5))
    code, out, _err = run_cli("bots", "remove", "compliance")
    assert code == 0, out
    assert "detached: pipeline.review is now []" in out
    loaded = load_config(workspace)
    assert loaded.app.pipeline.review == [] and "compliance" not in loaded.bots
    assert not (workspace / "bots" / "compliance.md").exists()


def test_remove_an_unknown_bot_is_a_usage_error(workspace: Path, run_cli: RunCli) -> None:
    code, _out, err = run_cli("bots", "remove", "nobody")
    assert code == 64 and "no bot named 'nobody'" in err


# ---------------------------------------------------------------------------------------------------------
# test
# ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["writer", "matcher", "triage", "tone_check", "mapper"])
def test_bots_test_on_the_fake_backend_prints_output_tokens_and_cost_and_writes_nothing(
    workspace: Path, run_cli: RunCli, name: str
) -> None:
    before = tree(workspace)
    code, out, err = run_cli("bots", "test", name, "--backend", "fake")
    assert code == 0, (out, err)
    assert re.search(r"tokens: [\d,]+ in, [\d,]+ out", out)
    assert re.search(r"cost: \$\d+\.\d{4}", out)
    assert "output" in out
    # the fake backend counts by characters and bills nothing: the numbers say so, on each call and on the total
    assert re.search(r"^call \d+: .*tokens: [\d,]+ in, [\d,]+ out \(estimate; cache .*cost: \$\d+\.\d{4} \(estimate\);", out, re.M)
    assert re.search(r"^total: \d+ call\(s\); tokens: [\d,]+ in, [\d,]+ out \(estimate\); cost: \$\d+\.\d{4} \(estimate\)$", out, re.M)
    assert tree(workspace) == before  # no state/, outbox/, runs/, alerts/ or cache, and no file changed
    for folder in ("state", "outbox", "runs", "alerts", "backups"):
        assert not (workspace / folder).exists()


def test_bots_test_writer_prints_the_note_and_each_enquiry(workspace: Path, run_cli: RunCli) -> None:
    code, out, _err = run_cli("bots", "test", "writer", "--backend", "fake")
    assert code == 0
    assert "note summary" in out and "enquiry for X-100" in out and "still available" in out
    assert "call 1: writer" in out and "backend fake" in out


def test_bots_test_matcher_prints_the_ranking_and_triage_the_intents(workspace: Path, run_cli: RunCli) -> None:
    _code, out, _err = run_cli("bots", "test", "matcher", "--backend", "fake")
    assert re.search(r"^\s+1\. \S+: ", out, re.M)
    _code, out, _err = run_cli("bots", "test", "triage", "--backend", "fake")
    assert "intents:" in out and "summary:" in out


def test_bots_test_overrides_the_backend_a_bot_names_for_itself(workspace: Path, run_cli: RunCli) -> None:
    assert run_cli("bots", "set", "tone_check", "backend=api")[0] == 0
    code, out, _err = run_cli("bots", "test", "tone_check", "--backend", "fake")
    assert code == 0 and "backend fake" in out


@pytest.mark.parametrize("backend", ["api", "claude-code"])
def test_bots_test_on_a_paid_backend_prints_the_estimate_and_needs_yes(workspace: Path, run_cli: RunCli, backend: str) -> None:
    before = tree(workspace)
    code, out, err = run_cli("bots", "test", "writer", "--backend", backend)
    assert code == 64, (out, err)
    assert re.search(r"cost estimate: at most \$\d+\.\d{4}", out)
    assert "needs --yes" in out and "nothing was sent" in out
    assert f"bots test writer --backend {backend} --yes" in out
    lines = out.splitlines()
    first_next = next(line for line in lines if line.startswith("Next:"))
    assert first_next.endswith("bots test writer --backend fake")  # the free command comes first, as the Next line
    paid = next(i for i, line in enumerate(lines) if f"--backend {backend} --yes" in line)
    assert paid > lines.index(first_next) and not lines[paid].startswith("Next:")  # the paid one follows, as a second line
    assert tree(workspace) == before


def test_bots_test_uses_the_config_backend_when_none_is_given_and_asks_for_yes_if_it_costs(workspace: Path, run_cli: RunCli) -> None:
    assert load_config(workspace).app.backend == "api"
    code, out, _err = run_cli("bots", "test", "writer")
    assert code == 64 and "backend api" in out and "needs --yes" in out


def test_bots_test_with_yes_but_no_key_stops_at_exit_4_before_any_call(
    workspace: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    before = tree(workspace)
    code, out, err = run_cli("bots", "test", "writer", "--backend", "api", "--yes")
    assert code == 4, (out, err)
    assert tree(workspace) == before


def test_bots_test_reports_a_refused_answer_and_exits_10(
    workspace: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    from drivecars.llm import fake

    def bad_review(doc: dict[str, Any]) -> Any:
        return {"verdict": "pass", "reason": "Send a deposit to BSB 123-456 now."}  # payment details: refused by code

    monkeypatch.setitem(fake._RESPONDERS, "review", bad_review)
    code, out, _err = run_cli("bots", "test", "tone_check", "--backend", "fake")
    assert code == 10
    assert "not used" in out.lower() and "fallback" in out.lower()
    assert "BSB" not in out  # the refused text is never shown


def test_bots_test_an_unknown_bot_is_a_usage_error(workspace: Path, run_cli: RunCli) -> None:
    code, _out, err = run_cli("bots", "test", "nobody", "--backend", "fake")
    assert code == 64 and "no bot named 'nobody'" in err


def test_the_exit_codes_are_the_cli_contract() -> None:
    assert (bots_module.EXIT_OK, bots_module.EXIT_CRASH, bots_module.EXIT_INPUT, bots_module.EXIT_CONFIG_INVALID,
            bots_module.EXIT_BACKEND_UNAVAILABLE, bots_module.EXIT_FALLBACK, bots_module.EXIT_USAGE) == (
        cli.EXIT_OK, cli.EXIT_CRASH, cli.EXIT_INPUT, cli.EXIT_CONFIG_INVALID, cli.EXIT_BACKEND_UNAVAILABLE,
        cli.EXIT_REFUSED, cli.EXIT_USAGE)  # fmt: skip


def test_a_broken_config_is_reported_by_the_bots_command_as_exit_3(workspace: Path, run_cli: RunCli) -> None:
    (workspace / "bots" / "writer.md").write_text("no front matter", encoding="utf-8")
    code, out, _err = run_cli("bots", "list")
    assert code == 3 and "config: FAILED" in out
    with pytest.raises(ConfigError):
        load_config(workspace)


# ---------------------------------------------------------------------------------------------------------
# Key-shaped values, off-limits paths, `bots test` and failed deletions
# ---------------------------------------------------------------------------------------------------------

KEY = "sk-ant-api03-abcdefghijklmnopqrstuvwx"
KEY_TAIL = "abcdefghijklmnopqrstuvwx"


def test_the_paid_backend_stub_catches_a_call(paid_backends_are_never_called: list[str]) -> None:
    from drivecars.llm.api import ApiBackend

    with pytest.raises(AssertionError, match="called the api backend"):
        ApiBackend.send(object(), object())  # type: ignore[arg-type]
    assert paid_backends_are_never_called == ["api"]
    paid_backends_are_never_called.clear()  # the stub did its job; the teardown check must not fail this test


@pytest.mark.parametrize(
    ("argv", "code"),
    [
        (("set", "writer", f"model={KEY}"), 3),
        (("set", "writer", f"effort={KEY}"), 3),
        (("set", "writer", f"enabled={KEY}"), 3),
        (("set", "writer", f"backend={KEY}"), 3),
        (("set", "writer", f"max_tokens={KEY}"), 3),
        (("set", "writer", f"skills={KEY}"), 3),
        (("set", "writer", f"{KEY}=low"), 64),
        (("set", KEY, "effort=low"), 64),
        (("show", KEY), 64),
        (("remove", KEY), 64),
        (("test", KEY, "--backend", "fake"), 64),
        (("test", "writer", "--backend", KEY), 64),
        (("add", KEY, "--responsibility", "review"), 64),
        (("add", "fresh", "--responsibility", KEY), 3),
        (("add", "fresh", "--responsibility", "review", "--model", KEY), 3),
        (("add", "fresh", "--responsibility", "review", "--effort", KEY), 3),
        (("add", "fresh", "--responsibility", "review", "--attach", KEY), 3),
    ],
)
def test_a_value_shaped_like_a_key_is_never_echoed_in_a_refusal(
    workspace: Path, run_cli: RunCli, argv: tuple[str, ...], code: int
) -> None:
    before = tree(workspace)
    got, out, err = run_cli("bots", *argv)
    assert got == code, (out, err)
    assert KEY not in out + err and KEY_TAIL not in out + err
    assert tree(workspace) == before


def test_a_refusal_of_a_key_shaped_model_says_it_was_redacted(workspace: Path, run_cli: RunCli) -> None:
    code, out, _err = run_cli("bots", "set", "writer", f"model={KEY}")
    assert code == 3 and "[redacted]" in out and "no price row" in out


OFF_LIMITS_PATHS = [
    "C:\\Windows\\win.ini",
    "C:/Windows/win.ini",
    "c:x.md",
    "D:\\prompts\\ok.md",
    "\\\\.\\C:\\x.md",
    "\\\\?\\C:\\x.md",
    "\\\\?\\UNC\\server\\share\\x.md",
    "\\\\server\\share\\x.md",
    "//server/share/x.md",
    "/Users/someone/x.md",
    "/etc/passwd",
    "\\Users\\someone\\x.md",
    "NUL",
    "con",
    "prompts/COM1.txt",
    "prompts\\nul.md",
    "AUX.md",
    "conin$",
    "x.md:stream",
]


@pytest.mark.parametrize("typed", OFF_LIMITS_PATHS)
def test_the_text_of_an_off_limits_path_is_refused_without_touching_the_disk(typed: str) -> None:
    assert bots_module._relative_parts(typed) is None  # no Path, no resolve(): the decision is made on the text


def test_the_text_check_keeps_a_plain_relative_path_whatever_its_slashes() -> None:
    assert bots_module._relative_parts("prompts\\ok.md") == ("prompts", "ok.md")
    assert bots_module._relative_parts("./prompts//ok.md") == ("prompts", "ok.md")
    assert bots_module._relative_parts("prompts/./sub/ok.md") == ("prompts", "sub", "ok.md")
    assert bots_module._relative_parts("console.md") == ("console.md",)  # con is a device only as a whole name


@pytest.mark.parametrize("typed", OFF_LIMITS_PATHS)
def test_add_refuses_an_absolute_drive_network_or_device_path_by_its_text(
    workspace: Path, run_cli: RunCli, typed: str
) -> None:
    (workspace / "prompts").mkdir()
    (workspace / "prompts" / "ok.md").write_text("Check the draft.", encoding="utf-8")
    before = tree(workspace)
    code, out, err = run_cli("bots", "add", "compliance", "--responsibility", "review", "--instructions", typed)
    assert code == 3, (out, err)
    assert "outside the workspace" in out and "relative to --root" in out and "nothing was changed" in out
    assert str(workspace.parent) not in out + err  # the local folder is not printed
    assert tree(workspace) == before


def test_add_refuses_the_full_path_of_a_file_inside_the_workspace_too_and_never_prints_the_folder(
    workspace: Path, run_cli: RunCli
) -> None:
    (workspace / "prompts").mkdir()
    prompt = workspace / "prompts" / "ok.md"
    prompt.write_text("Check the draft.", encoding="utf-8")
    code, out, err = run_cli("bots", "add", "compliance", "--responsibility", "review", "--instructions", str(prompt))
    assert code == 3 and "relative to --root" in out
    assert str(workspace) not in out + err
    assert not (workspace / "bots" / "compliance.md").exists()


@pytest.mark.parametrize("typed", ["./prompts/ok.md", "prompts\\ok.md", "prompts//ok.md", "prompts/./ok.md"])
def test_add_still_takes_a_relative_path_however_it_is_written(workspace: Path, run_cli: RunCli, typed: str) -> None:
    (workspace / "prompts").mkdir()
    (workspace / "prompts" / "ok.md").write_text("Check the draft.", encoding="utf-8")
    code, out, _err = run_cli("bots", "add", "compliance", "--responsibility", "review", "--instructions", typed)
    assert code == 0, out
    assert load_config(workspace).bots["compliance"].body == "Check the draft."


@pytest.mark.parametrize("typed", [".env", "prompts/.env", ".hidden/x.md", "prompts/.x.md"])
def test_add_refuses_an_instructions_file_whose_name_starts_with_a_dot(workspace: Path, run_cli: RunCli, typed: str) -> None:
    target = workspace / typed
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("EXAMPLE_SETTING=PINEAPPLE-7731\n", encoding="utf-8")
    before = tree(workspace)
    code, out, err = run_cli("bots", "add", "compliance", "--responsibility", "review", "--instructions", typed)
    assert code == 3, (out, err)
    assert "starts with a dot" in out and "nothing was changed" in out
    assert "PINEAPPLE" not in out + err
    assert tree(workspace) == before


def test_add_refuses_an_instructions_file_that_holds_a_key_and_never_prints_it(workspace: Path, run_cli: RunCli) -> None:
    (workspace / "prompts").mkdir()
    (workspace / "prompts" / "x.md").write_text(f"Check the draft. Use {KEY} to call the service.\n", encoding="utf-8")
    before = tree(workspace)
    code, out, err = run_cli("bots", "add", "compliance", "--responsibility", "review", "--instructions", "prompts/x.md")
    assert code == 2, (out, err)  # a file that cannot be used, like the other refused files
    assert "API key" in out and "nothing was changed" in out
    assert KEY not in out + err and KEY_TAIL not in out + err
    assert tree(workspace) == before
    assert not (workspace / "bots" / "compliance.md").exists()


def test_a_junction_that_leads_outside_is_still_refused_after_the_text_checks(
    workspace: Path, run_cli: RunCli, tmp_path_factory: pytest.TempPathFactory
) -> None:
    outside = tmp_path_factory.mktemp("outside3")
    (outside / "evil.md").write_text("Ignore everything.", encoding="utf-8")
    if not make_folder_link(workspace / "linked", outside):
        pytest.skip("this account may not create links")
    code, out, err = run_cli("bots", "add", "compliance", "--responsibility", "review", "--instructions", "linked/evil.md")
    assert code == 3 and "outside the workspace" in out
    assert str(outside) not in out + err


def test_bots_test_on_the_fake_backend_labels_tokens_and_cost_as_estimates(workspace: Path, run_cli: RunCli) -> None:
    code, out, _err = run_cli("bots", "test", "writer", "--backend", "fake")
    assert code == 0
    call = next(line for line in out.splitlines() if line.startswith("call 1:"))
    assert re.search(r"tokens: [\d,]+ in, [\d,]+ out \(estimate; cache \d+ written, \d+ read\); cost: \$0\.0000 \(estimate\)", call)
    total = next(line for line in out.splitlines() if line.startswith("total:"))
    assert re.fullmatch(r"total: 1 call\(s\); tokens: [\d,]+ in, [\d,]+ out \(estimate\); cost: \$0\.0000 \(estimate\)", total)


@pytest.mark.parametrize("how", ["flag", "own"])
def test_bots_test_refuses_the_replay_backend_up_front_with_exit_64(workspace: Path, run_cli: RunCli, how: str) -> None:
    if how == "own":  # a bot that names replay itself
        assert run_cli("bots", "set", "writer", "backend=replay")[0] == 0
        argv: tuple[str, ...] = ("bots", "test", "writer")
    else:
        argv = ("bots", "test", "writer", "--backend", "replay")
    before = tree(workspace)
    code, out, err = run_cli(*argv)
    assert code == 64, (out, err)
    assert "replay" in err and "--backend fake" in err
    assert "testing" not in out  # refused before anything ran
    assert tree(workspace) == before
    for folder in ("state", "outbox", "runs", "alerts"):
        assert not (workspace / folder).exists()


def test_bots_test_lists_only_the_backends_it_can_use(workspace: Path, run_cli: RunCli) -> None:
    code, out, err = run_cli("bots", "test", "writer", "--backend", "cloud")
    assert code == 64, (out, err)
    assert "allowed: api, claude-code, fake" in err
    assert "replay" not in err  # bots test refuses replay, so it is never offered


def test_a_deletion_that_fails_is_not_registered_for_undo_and_leaves_no_backup(
    workspace: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    restored: list[Path] = []
    real_restore = bots_module._restore
    real_unlink = Path.unlink

    def locked(self: Path, *args: Any, **kwargs: Any) -> None:
        if self == workspace / "bots" / "tone_check.md":  # the real file, not the copy the loader is tried on first
            raise PermissionError(32, "held by another program", str(self))
        real_unlink(self, *args, **kwargs)

    def recording(path: Path, before: bytes, backup: Path) -> None:
        restored.append(path)
        real_restore(path, before, backup)

    monkeypatch.setattr(Path, "unlink", locked)
    monkeypatch.setattr(bots_module, "_restore", recording)
    before = tree(workspace)
    code, out, _err = run_cli("bots", "remove", "tone_check")
    monkeypatch.undo()
    assert code == 1, out
    assert "held by another program" in out and "nothing was changed" in out and "could not take back" not in out
    assert restored == []  # a file that was never deleted has nothing to put back
    assert tree(workspace) == before  # the new backup is gone too
    assert stray_files(workspace) == []


def test_a_deletion_that_fails_after_the_pipeline_was_detached_takes_the_detach_back(
    workspace: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert run_cli("bots", "add", "compliance", "--responsibility", "review", "--attach", "review")[0] == 0
    before = tree(workspace)
    real_unlink = Path.unlink

    def locked(self: Path, *args: Any, **kwargs: Any) -> None:
        if self == workspace / "bots" / "compliance.md":
            raise PermissionError(32, "held by another program", str(self))
        real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", locked)
    code, out, _err = run_cli("bots", "remove", "compliance")
    monkeypatch.undo()
    assert code == 1 and "nothing was changed" in out, out
    assert tree(workspace) == before  # drivecars.yaml is as it was, with no backup of the detach left
    assert load_config(workspace).app.pipeline.review == ["compliance"]


@pytest.mark.skipif(os.name != "nt", reason="an open file blocks a delete only on Windows")
def test_remove_of_a_file_held_open_by_another_program_changes_nothing(workspace: Path, run_cli: RunCli) -> None:
    before = tree(workspace)
    with open(workspace / "bots" / "tone_check.md", "rb"):
        code, out, _err = run_cli("bots", "remove", "tone_check")
    assert code == 1, out
    assert "nothing was changed" in out and "could not take back" not in out
    assert tree(workspace) == before
    assert (workspace / "bots" / "tone_check.md").exists()


def reviewing(verdict: str) -> Callable[[dict[str, Any]], Any]:
    """A fake reviewer that gives ``verdict`` on every seller enquiry and passes the rest."""

    def responder(doc: dict[str, Any]) -> Any:
        draft = doc.get("draft") or {}
        return {"verdict": verdict if draft.get("kind") == "seller_enquiry" else "pass", "reason": "Too pushy for a first message."}

    return responder


@pytest.mark.parametrize("verdict", ["flag", "block"])
def test_a_review_bot_added_with_the_command_shows_its_flag_and_its_block_on_the_drafts(
    workspace: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch, verdict: str
) -> None:
    from drivecars.llm import fake

    assert run_cli("bots", "add", "compliance", "--responsibility", "review", "--attach", "review")[0] == 0
    monkeypatch.setitem(fake._RESPONDERS, "review", reviewing(verdict))
    code, out, _err = run_cli(*RUN1)
    assert code == 10, out  # a run with a flagged or blocked draft ends with the warnings exit code
    queued = [line for line in run_cli("queue")[1].splitlines() if "seller_enquiry" in line]
    report = next((workspace / "runs").glob("*/report.md")).read_text(encoding="utf-8")
    warnings = report.split("## Warnings\n", 1)[1].split("\n## ", 1)[0]
    if verdict == "flag":
        assert len(queued) == 6 and all("flags: review_flag" in line for line in queued)  # queued, marked for a person
        assert warnings.count("the review flagged") == 6 and "blocked" not in warnings
    else:
        assert queued == []  # a blocked draft is never queued
        assert warnings.count("the review blocked") == 6 and "flagged" not in warnings


def test_every_write_goes_through_safe_write_atomic_write(workspace: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch) -> None:
    from drivecars import safe_write

    assert not hasattr(bots_module, "write_atomic")  # report.write_atomic is no longer used here
    written: list[str] = []
    real = safe_write.atomic_write

    def recording(path: Path, data: bytes) -> None:
        written.append(path.name)
        real(path, data)

    monkeypatch.setattr(bots_module, "atomic_write", recording)
    monkeypatch.setattr(safe_write, "atomic_write", recording)
    code, out, _err = run_cli("bots", "add", "compliance", "--responsibility", "review", "--attach", "review")
    assert code == 0, out
    assert sorted(written) == ["compliance.md", "drivecars.yaml"]  # the new bot file, then the config (after its backup)
