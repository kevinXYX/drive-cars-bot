"""Exit codes are a contract, so they are written down once, in ``drivecars.exitcodes``.

Every module that returns or records an exit code imports its names from there: no module assigns an ``EXIT_*`` name
of its own, imports one from anywhere else, or writes the number itself where an exit code goes (a ``return`` of a
function that gives exit codes, a status table keyed by them, an ``exit_code=`` argument, a comparison with a code).
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from drivecars import exitcodes

REPO_ROOT = Path(__file__).resolve().parents[2]
# The modules that give or record exit codes: the five that had their own copies, and the others that did too.
MODULES = ("cli", "pipeline", "onboard", "preflight", "bots", "evals", "mcp_server", "runlock", "dashboard/server",
           "dashboard/snapshot")  # fmt: skip
CONTRACT = {
    "EXIT_OK": 0,
    "EXIT_WARNINGS": 10,
    "EXIT_CRASH": 1,
    "EXIT_INPUT_FAILSAFE": 2,
    "EXIT_CONFIG_INVALID": 3,
    "EXIT_BACKEND_UNAVAILABLE": 4,
    "EXIT_EVAL_GATE": 5,
    "EXIT_BUSY": 75,
    "EXIT_USAGE": 64,
}
NUMBERS = frozenset(CONTRACT.values())


def test_the_module_holds_the_contract_values_and_nothing_else() -> None:
    assert {name: value for name, value in vars(exitcodes).items() if name.startswith("EXIT_")} == CONTRACT


def _number(node: ast.AST | None) -> bool:
    return isinstance(node, ast.Constant) and type(node.value) is int and node.value in NUMBERS


def _holds_number(node: ast.AST) -> bool:
    """An exit number, or a tuple, set or list that holds one (``code in (0, 10)``)."""
    if isinstance(node, (ast.Tuple, ast.Set, ast.List)):
        return any(_number(element) for element in node.elts)
    return _number(node)


def _gives_exit_codes(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """A function returns exit codes when it returns an EXIT_* name somewhere or its docstring says it does."""
    returned = (n.value for n in ast.walk(function) if isinstance(n, ast.Return) and n.value is not None)
    if any(isinstance(v, ast.Name) and v.id.startswith("EXIT_") for v in returned):
        return True
    return "exit code" in (ast.get_docstring(function) or "").lower()


def literal_exit_numbers(source: str) -> list[str]:
    """Where a module writes an exit code itself instead of naming it from drivecars.exitcodes."""
    tree = ast.parse(source)
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for name in (n for target in targets for n in ast.walk(target)):
                if isinstance(name, ast.Name) and name.id.startswith("EXIT_"):
                    found.append(f"line {node.lineno}: {name.id} is assigned here")
        elif isinstance(node, ast.ImportFrom) and node.module != "drivecars.exitcodes":
            for alias in node.names:
                if alias.name.startswith("EXIT_") or (alias.asname or "").startswith("EXIT_"):
                    found.append(f"line {node.lineno}: {alias.name} is imported from {node.module}")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and _gives_exit_codes(node):
            for ret in ast.walk(node):
                if isinstance(ret, ast.Return) and _number(ret.value):
                    found.append(f"line {ret.lineno}: {node.name} returns the number {ret.value.value}")  # type: ignore[union-attr]
        elif isinstance(node, ast.Dict) and sum(_number(key) for key in node.keys) >= 2:
            found.append(f"line {node.lineno}: a table keyed by exit numbers")
        elif isinstance(node, ast.keyword) and (node.arg or "").endswith("code") and _number(node.value):
            found.append(f"line {node.value.lineno}: {node.arg}= is given a number")
        elif isinstance(node, ast.Compare):
            sides = [node.left, *node.comparators]
            if any("code" in ast.unparse(side).lower() for side in sides) and any(_holds_number(side) for side in sides):
                found.append(f"line {node.lineno}: a code is compared with a number")
    return found


@pytest.mark.parametrize("module", MODULES)
def test_no_module_writes_an_exit_number_of_its_own(module: str) -> None:
    source = (REPO_ROOT / "drivecars" / f"{module}.py").read_text(encoding="utf-8")
    assert literal_exit_numbers(source) == []


def test_the_scan_finds_each_way_of_writing_an_exit_number() -> None:
    """The check above would pass on a scan that finds nothing: each shape it looks for is found."""
    source = '''
from drivecars.runlock import EXIT_BUSY
from drivecars.exitcodes import EXIT_OK, EXIT_WARNINGS as EXIT_REFUSED
EXIT_CRASH = 1
EXIT_A, EXIT_B = 2, 3
STATUS = {0: "ok", 10: "warnings"}
def command() -> int:
    if broken:
        return 1
    return EXIT_OK
def serve() -> int:
    """Returns the exit code."""
    return 4
def counted() -> int:
    return 3
write_alert(kind, exit_code=2)
if code == 64:
    pass
finished = payload.get("exit_code") in (0, 10)
refused = code not in {2, 3}
small = count in (1, 2)
'''
    found = literal_exit_numbers(source)
    lines = sorted({int(item.split(":")[0].removeprefix("line ")) for item in found})
    # Not 3 (the right import), not 15 and not 21 (counts, not codes).
    assert lines == [2, 4, 5, 6, 9, 13, 16, 17, 19, 20], found
    assert len([item for item in found if item.startswith("line 5:")]) == 2  # both names of the tuple
