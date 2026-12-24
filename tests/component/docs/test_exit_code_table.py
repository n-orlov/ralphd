"""SPEC.md holds one table of the engine's exit codes, and it names the codes the engine has.

The codes above 2 are the `EXIT_*` constants of `engine/main.py`; 0, 1 and 2 are written as
numbers there, so the module's source is read for those.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from ralphd.engine import main as engine_main

ROOT = Path(__file__).resolve().parents[3]
HEADING = "#### The engine's exit codes"
UNNAMED = {0, 1, 2}


def _table_codes() -> list[int]:
    """The first column of the first table under the heading."""
    spec = (ROOT / "SPEC.md").read_text(encoding="utf-8")
    assert spec.count(HEADING + "\n") == 1, "one section on the engine's exit codes"
    section = re.split(r"^#{1,4} ", spec.split(HEADING + "\n")[1], flags=re.M)[0]
    tables = re.findall(r"(?:^\|.*\n)+", section, flags=re.M)
    assert len(tables) == 1, "one table of exit codes"
    header, _rule, *rows = tables[0].splitlines()
    assert [cell.strip() for cell in header.strip("|").split("|")] == ["code", "meaning"]
    return [int(row.strip("|").split("|")[0].strip().strip("`")) for row in rows]


def _constants() -> dict[str, int]:
    return {name: value for name, value in vars(engine_main).items()
            if name.startswith("EXIT_")}


def test_the_table_lists_the_exit_constants_and_the_three_unnamed_codes():
    constants = _constants()
    assert constants, "engine/main.py names no EXIT_* constant"
    assert not UNNAMED & set(constants.values())
    assert len(set(constants.values())) == len(constants)
    assert _table_codes() == sorted(UNNAMED | set(constants.values()))


def test_every_code_the_engine_writes_as_a_number_is_0_1_or_2():
    source = Path(engine_main.__file__).read_text(encoding="utf-8")
    functions = {node.name: node for node in ast.walk(ast.parse(source))
                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    written = {
        constant.value
        for name in ("_amain", "_end_startup_without_docker_proxy")
        for node in ast.walk(functions[name])
        if isinstance(node, ast.Return) and node.value is not None
        for constant in ast.walk(node.value)
        if isinstance(constant, ast.Constant) and type(constant.value) is int
    }
    assert written == UNNAMED
