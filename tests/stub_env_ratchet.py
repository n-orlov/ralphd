"""The STUB_* ratchet (PRD B.4): no test module sets a `STUB_*` variable unless the checked-in,
shrink-only allowlist names it.

Stdlib only, like tests/tier_layers.py, so the guard module and the planted trees it is proven
against can import it. The behaviour is described in docs/testing.md ("The STUB_* ratchet").

What counts as setting a variable: a string literal in the module's code (a docstring is prose,
a comment is not code) that contains a name of the form STUB_<UPPERCASE>, except where the
literal is only read: the key of `.get(...)`/`.pop(...)`/`getenv(...)`, a subscript load, or the
left side of an `in` test. A dictionary key, a `setenv` or `environ[...] =` target, a
`-e NAME=value` string and a list of names to scrub all count.

Three files carry the facts:

* `tests/data/ratchets/stub-env-launch.txt` is the frozen seed: the test modules that set a
  STUB_* variable at the launch sha. Its digest is pinned by the guard module.
* `tests/data/ratchets/stub-env-allowlist.txt` is what is exempt now. It starts equal to the
  seed and may only shrink: every entry must be a seed module, or the module the rename map
  (tests/data/layers/rename-map.json) carries a seed module to.
* the rename map moves an entry with its module, so a moved module needs no edit here, and the
  same content under a name the map does not carry is a new offender. A module split across
  layers (a `module::name` key) keeps its one entry for every half the map carries it to.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterable
from pathlib import Path

from tests import tier_layers

DATA_DIR = Path("tests") / "data" / "ratchets"
ALLOWLIST_FILE = "stub-env-allowlist.txt"
LAUNCH_FILE = "stub-env-launch.txt"

# The proof of the stub shims sets STUB_* by definition (it runs the shim with a setting and
# reads what mockagent served). It is the only module exempt besides the allowlist.
SHIM_PROOF_MODULES = ("tests/component/engine/test_stub_shims.py",)

_NAME = re.compile(r"\bSTUB_[A-Z][A-Z0-9_]*")
_READ_METHODS = {"get", "pop", "getenv"}


def _docstrings(tree: ast.AST) -> set[int]:
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if (body and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                found.add(id(body[0].value))
    return found


def _is_read(node: ast.Constant, parent: ast.AST | None) -> bool:
    if isinstance(parent, ast.Call) and parent.args and parent.args[0] is node:
        func = parent.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        return name in _READ_METHODS
    if isinstance(parent, ast.Subscript) and parent.slice is node:
        return isinstance(parent.ctx, ast.Load)
    if isinstance(parent, ast.Compare) and parent.left is node:
        return all(isinstance(op, (ast.In, ast.NotIn)) for op in parent.ops)
    return False


def stub_variables(source: str) -> set[str]:
    """The STUB_* names a module's source sets (see the module docstring)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    skip = _docstrings(tree)
    parents = {id(child): parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    names: set[str] = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
            continue
        if id(node) in skip or _is_read(node, parents.get(id(node))):
            continue
        names.update(_NAME.findall(node.value))
    return names


def setters(root: Path) -> dict[str, set[str]]:
    """test module path -> the STUB_* names it sets, for the modules that set one."""
    root = Path(root)
    found = {}
    for module in tier_layers.list_test_modules(root):
        names = stub_variables((root / module).read_text(encoding="utf-8"))
        if names:
            found[module] = names
    return found


def _lines(root: Path, name: str) -> list[str]:
    return tier_layers.read_lines(Path(root) / DATA_DIR / name)


def allowlist(root: Path) -> list[str]:
    return _lines(root, ALLOWLIST_FILE)


def launch_modules(root: Path) -> list[str]:
    return _lines(root, LAUNCH_FILE)


def stub_env_problems(root: Path, entries: Iterable[str] | None = None) -> list[str]:
    """Every way the tree at `root` departs from the ratchet: a module that sets a STUB_*
    variable and is not allowed (under its own name or through the rename map), an entry
    whose module no longer sets one (or no longer exists), and an entry that is neither a
    launch module nor the rename-map image of one."""
    root = Path(root)
    entries = list(allowlist(root) if entries is None else entries)
    rename_map = tier_layers.load_rename_map(root)
    launch = launch_modules(root)
    launch_images = set(launch) | {tier_layers.map_id(m, rename_map) for m in launch}
    seen = setters(root)
    problems: list[str] = []
    allowed: dict[str, str] = {}
    images: dict[str, set[str]] = {}
    for entry in entries:
        # A module split across layers is carried to every half the map names: the allowlist
        # holds the one entry, the offence is the same nodes, and no module is added.
        images[entry] = {tier_layers.map_id(entry, rename_map),
                         *tier_layers.split_images(entry, rename_map)}
        for image in images[entry]:
            allowed[image] = entry
        if entry not in launch_images:
            problems.append(
                f"{entry}: on the STUB_* allowlist but not a launch module (the list only "
                "shrinks: an entry is never added)")
    for module, names in sorted(seen.items()):
        if module in allowed or module in SHIM_PROOF_MODULES:
            continue
        problems.append(
            f"{module}: sets {', '.join(sorted(names))}, and is not on the STUB_* allowlist "
            "(drive mockagent with a scenario instead)")
    for entry in sorted(images):
        module = tier_layers.map_id(entry, rename_map)
        if not images[entry] & set(seen):
            where = entry if entry == module else f"{entry} (now {module})"
            problems.append(
                f"{where}: on the STUB_* allowlist but the module sets no STUB_* variable "
                "any more (remove the entry)")
    return problems
