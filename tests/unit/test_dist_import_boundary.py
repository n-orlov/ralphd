"""The package boundary of v1.0 (PRD Decision 1, requirement A.1).

The source tree is parsed (never imported) and every crossing Decision 1 forbids is a failure:

* `ralphd.dist` imports nothing from `ralphd.engine`, `ralphd.cli`, `ralphd.harness` or
  `ralphd.testing`;
* `ralphd.dist` imports no third-party module but `websockets`;
* nothing under `src/ralphd/` outside `dist/` and `testing/distfake/` imports `ralphd.dist`;
* `ralphd.testing.distfake` imports from `ralphd.dist` only its protocol and lock modules.

Planted fixtures prove the scanner reports each crossing and stays quiet on the legal forms.
"""

from __future__ import annotations

import ast
import importlib
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src" / "ralphd"

DIST = "ralphd.dist"
DISTFAKE = "ralphd.testing.distfake"
FORBIDDEN_FROM_DIST = ("ralphd.engine", "ralphd.cli", "ralphd.harness", "ralphd.testing")
THIRD_PARTY_ALLOWED = frozenset({"websockets"})
# What the fake-engine support package may take from ralphd.dist: the protocol package and the
# lock module (and the package root they live in).
DISTFAKE_MAY_IMPORT = (f"{DIST}.protocol", f"{DIST}.lock")

SUBPACKAGES = ("protocol", "store", "controller", "worker", "launcher")
IMPORTABLE = (
    "ralphd.dist",
    *(f"ralphd.dist.{name}" for name in SUBPACKAGES),
    "ralphd.dist.admin",
    "ralphd.testing.distfake",
)


def _under(name: str, prefix: str) -> bool:
    return name == prefix or name.startswith(prefix + ".")


def _module_name(root: Path, path: Path) -> str:
    parts = list(path.relative_to(root.parent).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _package_of(module: str, path: Path) -> str:
    return module if path.name == "__init__.py" else module.rpartition(".")[0]


def _imports(tree: ast.AST, module: str, path: Path) -> list[tuple[int, str, str]]:
    """Every import in the tree as (line, absolute target, top-level name for third-party checks).

    `from ralphd.dist import lock` names the target `ralphd.dist.lock`: a package's submodule is
    what the line imports. Relative imports resolve against the file's own package. A literal
    `importlib.import_module("x")` or `__import__("x")` is an import too.
    """
    found: list[tuple[int, str, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append((node.lineno, alias.name, alias.name.partition(".")[0]))
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = _package_of(module, path).split(".")
                base = base[: len(base) - (node.level - 1)]
                target = ".".join([*base, *([node.module] if node.module else [])])
                top = "ralphd"
            else:
                target = node.module or ""
                top = target.partition(".")[0]
            targets = [target]
            if target in ("ralphd", DIST, DISTFAKE, "ralphd.testing"):
                targets = [f"{target}.{alias.name}" for alias in node.names if alias.name != "*"] or [target]
            for one in targets:
                found.append((node.lineno, one, top))
        elif isinstance(node, ast.Call) and node.args:
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            arg = node.args[0]
            if name in ("import_module", "__import__") and isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                found.append((node.lineno, arg.value, arg.value.partition(".")[0]))
    return found


def crossings(root: Path) -> list[str]:
    """Every Decision 1 crossing in the package tree at `root` (the `ralphd` directory)."""
    problems: list[str] = []
    for path in sorted(root.rglob("*.py")):
        module = _module_name(root, path)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        where = path.relative_to(root.parent).as_posix()
        in_dist = _under(module, DIST)
        in_distfake = _under(module, DISTFAKE)
        for line, target, top in _imports(tree, module, path):
            here = f"{where}:{line} imports {target}"
            if in_dist:
                for forbidden in FORBIDDEN_FROM_DIST:
                    if _under(target, forbidden):
                        problems.append(f"{here}: dist must not import {forbidden}")
                if top != "ralphd" and top not in THIRD_PARTY_ALLOWED and top not in sys.stdlib_module_names:
                    problems.append(f"{here}: third-party module {top} is not allowed under dist")
            elif _under(target, DIST) and not in_distfake:
                problems.append(f"{here}: {DIST} is imported from outside dist/ and testing/distfake/")
            if in_distfake and _under(target, DIST) and target != DIST:
                if not any(_under(target, ok) for ok in DISTFAKE_MAY_IMPORT):
                    problems.append(f"{here}: distfake may import only the dist protocol and lock modules")
    return problems


def test_the_real_tree_crosses_no_boundary() -> None:
    assert crossings(SRC) == []


def test_the_skeleton_has_every_subpackage_and_the_support_package() -> None:
    for name in SUBPACKAGES:
        assert (SRC / "dist" / name / "__init__.py").is_file(), name
    assert (SRC / "dist" / "admin.py").is_file()
    assert (SRC / "testing" / "distfake" / "__init__.py").is_file()


@pytest.mark.parametrize("name", IMPORTABLE)
def test_every_skeleton_module_imports(name: str) -> None:
    assert importlib.import_module(name).__name__ == name


# ---- planted fixtures --------------------------------------------------------------------------


def _tree(tmp_path: Path, files: dict[str, str]) -> Path:
    root = tmp_path / "ralphd"
    for rel, text in {"__init__.py": "", "dist/__init__.py": "", "testing/__init__.py": "", **files}.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return root


def test_a_clean_tree_with_every_legal_form_reports_nothing(tmp_path: Path) -> None:
    root = _tree(
        tmp_path,
        {
            "dist/protocol/__init__.py": "",
            "dist/lock.py": "import os\n",
            "dist/store/__init__.py": "import sqlite3\nimport websockets\nfrom websockets.asyncio import client\n"
            "from .. import protocol\nfrom ..protocol import frames\nfrom ralphd.dist import lock\n",
            "testing/distfake/__init__.py": "from ralphd.dist.protocol import frames\nfrom ralphd.dist import lock\n"
            "import ralphd.dist.lock\n",
            "engine/__init__.py": "from ralphd.testing import distfake\nimport ralphd.cli\n",
        },
    )
    assert crossings(root) == []


@pytest.mark.parametrize(
    "line",
    [
        "import ralphd.engine",
        "from ralphd.engine import loop",
        "from ralphd import cli",
        "from ralphd.harness.run import x",
        "import ralphd.testing.mockagent",
        "from ralphd.testing import distfake",
        "from ... import engine",
        "import importlib\nimportlib.import_module('ralphd.engine.x')",
    ],
)
def test_dist_importing_engine_cli_harness_or_testing_is_a_crossing(tmp_path: Path, line: str) -> None:
    root = _tree(tmp_path, {"engine/__init__.py": "", "dist/controller/__init__.py": line + "\n"})
    found = crossings(root)
    assert found, line
    assert all("dist must not import" in problem for problem in found), found


@pytest.mark.parametrize(
    "line",
    [
        "import ralphd.dist",
        "from ralphd.dist import controller",
        "from ralphd.dist.protocol import frames",
        "from ralphd import dist",
        "from ..dist import lock",
        "import importlib\nimportlib.import_module('ralphd.dist.admin')",
    ],
)
def test_dist_imported_from_outside_dist_and_distfake_is_a_crossing(tmp_path: Path, line: str) -> None:
    root = _tree(tmp_path, {"engine/loop.py": line + "\n"})
    found = crossings(root)
    assert found, line
    assert all("imported from outside" in problem for problem in found), found


def test_testing_modules_other_than_distfake_may_not_import_dist(tmp_path: Path) -> None:
    root = _tree(tmp_path, {"testing/mockagent/__init__.py": "from ralphd.dist.protocol import frames\n"})
    assert any("imported from outside" in problem for problem in crossings(root))


@pytest.mark.parametrize("line", ["import requests", "from yaml import safe_load", "import numpy.linalg", "__import__('attr')"])
def test_a_third_party_import_under_dist_is_a_crossing(tmp_path: Path, line: str) -> None:
    root = _tree(tmp_path, {"dist/worker/__init__.py": line + "\n"})
    found = crossings(root)
    assert found, line
    assert all("third-party" in problem for problem in found), found


def test_websockets_the_stdlib_and_ralphd_itself_are_not_third_party(tmp_path: Path) -> None:
    root = _tree(tmp_path, {"dist/worker/__init__.py": "import websockets\nimport json\nimport ralphd\nfrom . import x\n"})
    assert crossings(root) == []


@pytest.mark.parametrize(
    "line",
    [
        "from ralphd.dist.controller import ledger",
        "import ralphd.dist.store",
        "from ralphd.dist import admin",
        "from ralphd.dist.launcher.server import Launcher",
        "from ralphd.dist.worker import x",
    ],
)
def test_distfake_importing_a_dist_module_but_protocol_and_lock_is_a_crossing(tmp_path: Path, line: str) -> None:
    root = _tree(tmp_path, {"testing/distfake/engine.py": line + "\n"})
    found = crossings(root)
    assert found, line
    assert all("distfake may import only" in problem for problem in found), found


def test_a_crossing_names_the_file_and_the_line(tmp_path: Path) -> None:
    root = _tree(tmp_path, {"dist/store/__init__.py": "x = 1\nimport requests\n"})
    assert crossings(root) == [
        "ralphd/dist/store/__init__.py:2 imports requests: third-party module requests is not allowed under dist"
    ]
