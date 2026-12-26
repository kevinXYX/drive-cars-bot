"""The claude-code backend: headless Claude Code on the user's own login (so a subscription pays, not an API key).

One request is one ``claude -p`` process:

    claude -p --output-format json --model M [--effort E] --system-prompt-file F --tools "" --strict-mcp-config
           --setting-sources project --no-session-persistence --json-schema S --max-budget-usd CAP

* the user prompt goes on stdin, the system text in a file inside a fresh temp folder that is also the working folder;
* all tools are off and no MCP server is loaded, so the model can only answer;
* CLAUDECODE and CLAUDE_CODE_ENTRYPOINT are removed from the child's environment (they make a nested claude refuse
  to start), and so is ANTHROPIC_API_KEY, which would make Claude Code bill the API instead of the login;
* ``--bare`` is not used: bare mode only accepts an API key;
* the cost is the CLI's own ``total_cost_usd``, always an estimate. Without it, the tokens are priced from config.
  A call that ran but gave no cost (a timeout, a crash, no JSON) is charged ``estimate_request_cost``, never zero;
* the model that answered is the requested one when the CLI's ``modelUsage`` lists it (that map also lists side-call
  models, a small one first), else the listed model that wrote the most (``_model_used``).

Which program runs (``resolve_claude_exe``): on Windows an npm install leaves ``claude``, ``claude.cmd`` and
``claude.ps1`` shims that start Node, and a script must not be run (no shell is ever used). So the native
``claude.exe`` is looked up instead: the ``DRIVECARS_CLAUDE_EXE`` override, else the program the npm package's own
manifest names, else ``claude.exe`` on the PATH. Elsewhere ``which("claude")`` is used as it is.

``claude_version`` runs ``<program> --version`` for ``doctor`` (the same program and the same cleaned child environment
as a call, 10 s, no model), so a program too old for the configured models can be seen before a run.

Tests inject ``runner(argv, stdin, env, timeout) -> (stdout, stderr, returncode)`` and never start a real process.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, NamedTuple

from drivecars.config import AppConfig
from drivecars.llm.base import (
    Backend,
    BackendUnavailable,
    LLMResult,
    Request,
    Usage,
    backend_error_text,
    clip,
    failed,
    parse_structured,
    redact,
    schema_json,
)
from drivecars.llm.cost import estimate_request_cost, usage_cost

logger = logging.getLogger("drivecars.llm")

EXECUTABLE = "claude"
EXE_ENV = "DRIVECARS_CLAUDE_EXE"  # the full path of the native claude program, when it is not found on its own
NPM_PACKAGE = ("node_modules", "@anthropic-ai", "claude-code")
SHIM_SUFFIXES = ("", ".cmd", ".ps1", ".bat")  # what an npm install puts on the PATH: scripts that start Node
# Variables that make a child claude think it is nested inside another session, plus the API credentials: with
# either set, Claude Code bills the API instead of the user's login.
CHILD_ENV_DROP = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
MIN_BUDGET_USD = 0.0001
VERSION_TIMEOUT_S = 10.0  # ``claude --version`` (doctor): a program that does not answer in this time has no known version
_USAGE_LIMIT = re.compile(r"usage limit|limit reached|limit will reset|rate limit|quota", re.IGNORECASE)


class RunnerOutput(NamedTuple):
    """What a runner returns: the process's stdout, stderr and exit code."""

    stdout: str
    stderr: str
    returncode: int


Runner = Callable[[list[str], str, dict[str, str], float], RunnerOutput]


def run_subprocess(
    argv: list[str], stdin: str, env: Mapping[str, str], timeout: float, *, cwd: Path | str | None = None
) -> RunnerOutput:
    """The real runner: start the process, feed stdin, wait up to ``timeout`` seconds. Raises TimeoutExpired."""
    done = subprocess.run(  # noqa: S603 - argv is built here, never from model output
        argv,
        input=stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=dict(env),
        cwd=cwd,
        timeout=timeout,
        check=False,
    )
    return RunnerOutput(done.stdout or "", done.stderr or "", done.returncode)


def child_environment(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment a claude child process gets: ``environ`` (the process's own by default) without ``CHILD_ENV_DROP``."""
    return {k: v for k, v in (os.environ if environ is None else environ).items() if k not in CHILD_ENV_DROP}


def claude_version(
    exe: str,
    root: Path | str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    runner: Runner | None = None,
    timeout: float = VERSION_TIMEOUT_S,
) -> str:
    """What ``doctor`` says about the program's version: "version 2.1.353 (Claude Code)", from ``<exe> --version``, or
    "version unknown (<why>)" when it timed out, could not be started, exited with an error or printed nothing.

    ``exe`` is the program a call would start and the environment is the one a call gets (``child_environment``). No
    model is asked and nothing here raises. Whatever the program printed goes through ``backend_error_text``
    (``root`` is the workspace it scrubs). ``runner`` stands in for ``run_subprocess`` (tests).
    """
    run = runner if runner is not None else run_subprocess
    try:
        out = RunnerOutput(*run([exe, "--version"], "", child_environment(environ), timeout))
    except (subprocess.TimeoutExpired, TimeoutError):
        return f"version unknown (timed out after {timeout:g} s)"
    except OSError as exc:
        return f"version unknown (could not be started: {type(exc).__name__})"
    except Exception as exc:  # noqa: BLE001 - doctor never stops for a version line: say what kind of failure it was
        return f"version unknown ({type(exc).__name__})"
    printed = next((line.strip() for line in out.stdout.splitlines() if line.strip()), "")
    if out.returncode != 0:
        said = next((line.strip() for line in out.stderr.splitlines() if line.strip()), printed)
        return f"version unknown (exit code {out.returncode}{': ' + backend_error_text(said, root) if said else ''})"
    if not printed:
        return "version unknown (no output)"
    return f"version {backend_error_text(printed, root)}"


def _no_program(why: str) -> BackendUnavailable:
    return BackendUnavailable(
        f"claude-code backend: {why}: install Claude Code, or set {EXE_ENV} to the full path of claude.exe"
    )


def _native_from_npm(shim_dir: Path) -> str | None:
    """The native program the npm package beside a shim names in its manifest, if it is there. Never a script."""
    package = shim_dir.joinpath(*NPM_PACKAGE)
    try:
        manifest = json.loads((package / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    bin_field = manifest.get("bin") if isinstance(manifest, dict) else None
    entry = bin_field.get(EXECUTABLE) if isinstance(bin_field, dict) else bin_field
    if not isinstance(entry, str) or Path(entry).suffix.lower() != ".exe":
        return None
    root = package.resolve()
    candidate = (root / entry).resolve()
    if not candidate.is_relative_to(root) or not candidate.is_file():  # the manifest may not point outside its package
        return None
    return str(candidate)


def resolve_claude_exe(
    *,
    environ: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] = shutil.which,
    platform: str | None = None,
) -> str:
    """The program to start. Raises BackendUnavailable (exit 4) naming ``DRIVECARS_CLAUDE_EXE`` when there is none.

    The override wins (on Windows it must be a .exe). On POSIX, ``which("claude")`` is used as it is. On Windows
    ``which("claude")`` may be an npm shim (no suffix, .cmd or .ps1): the native program named by the package
    manifest beside it is used instead, else ``claude.exe`` from the PATH. A .cmd or .ps1 file is never returned.
    """
    env = os.environ if environ is None else environ
    windows = (sys.platform if platform is None else platform).startswith("win")
    override = env.get(EXE_ENV, "").strip()
    if override:
        if not Path(override).is_file():
            raise _no_program(f"{EXE_ENV} is set but is not a file")
        if windows and Path(override).suffix.lower() != ".exe":
            raise _no_program(f"{EXE_ENV} must name a .exe on Windows (a script such as .cmd is never run)")
        return override
    found = which(EXECUTABLE)
    if not windows:
        if found:
            return found
        raise _no_program("the claude program was not found on PATH")
    if found:
        suffix = Path(found).suffix.lower()
        if suffix == ".exe":
            return found
        if suffix in SHIM_SUFFIXES:
            native = _native_from_npm(Path(found).parent)
            if native is not None:
                return native
    exe = which(EXECUTABLE + ".exe")
    if exe and Path(exe).suffix.lower() == ".exe":
        return exe
    raise _no_program("no native claude.exe was found (only an npm script, or nothing, is on PATH)")


class ClaudeCodeBackend(Backend):
    name = "claude-code"
    family = "claude-code"

    def __init__(
        self,
        app: AppConfig,
        *,
        runner: Runner | None = None,
        exe: str | None = None,
        which: Callable[[str], str | None] = shutil.which,
        environ: Mapping[str, str] | None = None,
        platform: str | None = None,
    ) -> None:
        """``exe`` skips the lookup (tests); otherwise ``resolve_claude_exe`` finds the program or raises BackendUnavailable."""
        self._prices = app.prices_usd_per_mtok
        self._runner = runner
        self._environ = environ
        self._exe = exe if exe is not None else resolve_claude_exe(environ=environ, which=which, platform=platform)

    def __repr__(self) -> str:
        return "ClaudeCodeBackend()"

    def send(self, req: Request) -> LLMResult:
        env = child_environment(self._environ)
        budget = max(req.max_budget_usd if req.max_budget_usd is not None else 1.0, MIN_BUDGET_USD)
        with tempfile.TemporaryDirectory(prefix="drivecars-claude-", ignore_cleanup_errors=True) as folder:
            workdir = Path(folder)
            system_file = workdir / "system.txt"
            system_file.write_text(req.system, encoding="utf-8", newline="")
            argv = [self._exe, "-p", "--output-format", "json", "--model", req.model]
            if req.effort is not None:
                argv += ["--effort", req.effort]
            argv += [
                # --system-prompt-file is a hidden option (absent from --help, but accepted by 2.1.206); re-check it on upgrade
                "--system-prompt-file",
                str(system_file),
                "--tools",
                "",
                "--strict-mcp-config",
                "--setting-sources",
                "project",
                "--no-session-persistence",
                "--json-schema",
                schema_json(req.schema),
                "--max-budget-usd",
                f"{budget:.4f}",
            ]
            try:
                if self._runner is not None:
                    out = RunnerOutput(*self._runner(argv, req.user, env, req.timeout_s))
                else:
                    out = run_subprocess(argv, req.user, env, req.timeout_s, cwd=workdir)
            except (subprocess.TimeoutExpired, TimeoutError):
                # The model may have run to the end: charge the conservative estimate, not zero.
                return failed(
                    self.name,
                    "timeout",
                    f"claude did not answer within {req.timeout_s:g} s",
                    cost_usd=estimate_request_cost(self._prices, req),
                    cost_is_estimate=True,
                )
            except OSError as exc:
                return failed(self.name, "launch_failed", f"claude could not be started: {type(exc).__name__}")
        return self._read(out, req)

    def _read(self, out: RunnerOutput, req: Request) -> LLMResult:
        data = _result_object(out.stdout)
        estimate = estimate_request_cost(self._prices, req)
        if out.returncode != 0:
            return self._exit_error(out, data, estimate, req.model)
        if data is None:
            return failed(
                self.name, "cli_bad_output", "claude printed no JSON result", cost_usd=estimate, cost_is_estimate=True
            )
        usage = _usage(data.get("usage"))
        model_used = _model_used(data, req.model) or req.model
        amount, _ = usage_cost(self._prices, model_used, usage)
        reported = _reported_cost(data)
        if reported is not None:
            amount = reported
        shared: dict[str, Any] = {
            "model_used": model_used,
            "usage": usage,
            "cost_usd": amount,
            "cost_is_estimate": True,  # Claude Code's cost is its own estimate (a subscription is not billed per call)
            "api_request_id": _text(data, "session_id"),
        }
        stop = _text(data, "stop_reason") or "end_turn"
        shared["stop_reason"] = stop
        subtype = _text(data, "subtype") or ""
        if data.get("is_error") or subtype.startswith("error"):
            if subtype == "error_max_budget_usd":
                code = "budget_cap"
            else:
                code = "usage_limit" if _USAGE_LIMIT.search(f"{out.stderr} {_text(data, 'result') or ''}") else "cli_error"
            detail = clip(redact(_text(data, "result") or subtype or "unknown error"), 300)
            return failed(self.name, code, f"claude reported an error ({subtype or 'is_error'}): {detail}", **shared)
        if stop == "refusal":
            return failed(self.name, "refusal", "refusal", **shared)
        if stop == "max_tokens":
            return failed(self.name, "max_tokens", "max_tokens: the reply was cut off at the token limit", **shared)
        payload = data.get("structured_output")
        if payload is None:
            payload = data.get("result")
        parsed, parse_code, parse_error = parse_structured(payload, req.schema)
        if parsed is None:
            return failed(self.name, parse_code or "invalid_json", parse_error or "invalid reply", **shared)
        return LLMResult(
            parsed=parsed,
            ok=True,
            error=None,
            stop_reason=stop,
            model_used=model_used,
            usage=usage,
            cost_usd=amount,
            cost_is_estimate=True,
            latency_ms=0,
            backend=self.name,
            api_request_id=shared["api_request_id"],
        )

    def _exit_error(self, out: RunnerOutput, data: dict[str, Any] | None, estimate: float, requested: str) -> LLMResult:
        """A non-zero exit. The cost is claude's own figure when it printed one, else the estimate.

        A usage limit is refused up front like a 429, so with no figure it costs nothing. It is checked in stderr and
        in the result text together, because claude may say it in either place.
        """
        result_text = _text(data, "result") or ""
        limit = _USAGE_LIMIT.search(f"{out.stderr} {result_text}") is not None
        detail = clip(redact(out.stderr.strip() or result_text or out.stdout.strip()), 300)
        reported = _reported_cost(data)
        if reported is not None:
            charge, is_estimate = reported, True
        elif limit:
            charge, is_estimate = 0.0, False
        else:
            charge, is_estimate = estimate, True
        usage = _usage(data.get("usage") if data else None)
        return failed(
            self.name,
            "usage_limit" if limit else "cli_error",
            f"claude exited with code {out.returncode}: {detail}",
            model_used=_model_used(data, requested) if data else None,
            usage=usage,
            cost_usd=charge,
            cost_is_estimate=is_estimate,
            api_request_id=_text(data, "session_id"),
        )


def _reported_cost(data: Mapping[str, Any] | None) -> float | None:
    """The ``total_cost_usd`` claude printed, or None."""
    value = data.get("total_cost_usd") if data else None
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _result_object(stdout: str) -> dict[str, Any] | None:
    """The result object in claude's JSON output: the whole text, or its last line, or an event list's result."""
    text = stdout.strip()
    candidates = [text]
    if "\n" in text:
        candidates.append(text.splitlines()[-1].strip())
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
        if isinstance(value, list):
            results = [v for v in value if isinstance(v, dict) and v.get("type") == "result"]
            if results:
                return results[-1]
    return None


def _text(data: Mapping[str, Any] | None, key: str) -> str | None:
    value = data.get(key) if data else None
    return value if isinstance(value, str) and value else None


def _usage(raw: Any) -> Usage:
    def count(name: str) -> int:
        value = raw.get(name, 0) if isinstance(raw, dict) else 0
        return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0

    return Usage(
        input_tokens=count("input_tokens"),
        output_tokens=count("output_tokens"),
        cache_write_tokens=count("cache_creation_input_tokens"),
        cache_read_tokens=count("cache_read_input_tokens"),
    )


def _model_used(data: Mapping[str, Any], requested: str) -> str | None:
    """The model that answered, from claude's ``modelUsage`` (it lists side-call models too, a small one first).

    The requested model when it is listed; otherwise the listed model with the most output tokens (a missing or
    non-integer count is 0; a tie goes to the first). None when ``modelUsage`` is missing, empty or not a mapping:
    the caller then keeps the requested model."""
    usage = data.get("modelUsage")
    if not isinstance(usage, dict) or not usage:
        return None
    if requested in usage:
        return requested

    def written(entry: Any) -> int:
        count = entry.get("outputTokens") if isinstance(entry, dict) else None
        return count if isinstance(count, int) and not isinstance(count, bool) else 0

    return max(usage, key=lambda name: written(usage[name]))  # max keeps the first of equal counts
