"""The `covers` guard (PRD A.4): which SPEC clause a test owns, and the shrink-only list of
clauses nothing owns yet.

Stdlib only, like tests/tier_layers.py, so the guard module and the planted trees it is
proven against can import it. The behaviour is described in docs/testing.md ("`covers` and
its guard").

* A SPEC clause is a numbered heading of SPEC.md (outside a code fence): `### 4.2 Iterations`
  is `SPEC §4.2`.
* An owner is a test module that applies `covers("<clause>")` (tests/covers.py) without
  `reference=True`, found on the syntax tree (a decorator, `pytestmark`, `marks=`). The
  layer of an owner is its module's layer after the rename map (`flat` while the module has
  not moved).
* A clause with owners at two different layers fails. A `reference=True` use is not an owner,
  at any layer, so a higher layer can point at a clause a lower layer owns.
* A `SPEC §` clause no heading carries fails (a typo or a removed section). Any other clause
  string is a PRD requirement id and is not checked against SPEC.
* `tests/data/ratchets/covers-baseline.txt` lists the clauses with no owner today. It may only
  shrink: it names clauses of the frozen seed `covers-launch.txt` (the clauses unowned at the
  launch tree, digest pinned by the guard), an owned clause leaves it, and a clause no one
  owns that it does not list fails.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from tests import tier_layers

DATA_DIR = Path("tests") / "data" / "ratchets"
BASELINE_FILE = "covers-baseline.txt"
LAUNCH_FILE = "covers-launch.txt"
SPEC_FILE = "SPEC.md"
PREFIX = "SPEC §"

_HEADING = re.compile(r"^#{2,6}\s+(\d+(?:\.\d+)*)\.?\s+(.*\S)\s*$")


def spec_clauses(root: Path) -> dict[str, str]:
    """clause id (`SPEC §4.2`) -> its heading text, for SPEC.md under `root`."""
    path = Path(root) / SPEC_FILE
    if not path.is_file():
        return {}
    found: dict[str, str] = {}
    fenced = False
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        match = None if fenced else _HEADING.match(line)
        if match:
            found.setdefault(f"{PREFIX}{match.group(1)}", match.group(2))
    return found


@dataclass(frozen=True)
class Use:
    module: str
    line: int
    clause: str
    reference: bool


def covers_uses(source: str, module: str = "") -> list[Use]:
    """Each clause a module's `covers(...)` calls name."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if name != "covers":
            continue
        reference = any(
            k.arg == "reference" and isinstance(k.value, ast.Constant) and k.value.value is True
            for k in node.keywords)
        for arg in node.args:
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                found.append(Use(module, node.lineno, arg.value.strip(), reference))
    return found


def all_uses(root: Path) -> list[Use]:
    root = Path(root)
    uses: list[Use] = []
    for module in tier_layers.list_test_modules(root):
        uses.extend(covers_uses((root / module).read_text(encoding="utf-8", errors="replace"), module))
    return uses


def layer_after_move(module: str, rename_map: dict[str, str]) -> str:
    return tier_layers.layer_of(tier_layers.map_id(module, rename_map)) or "flat"


def _lines(root: Path, name: str) -> list[str]:
    return tier_layers.read_lines(Path(root) / DATA_DIR / name)


def baseline(root: Path) -> list[str]:
    return _lines(root, BASELINE_FILE)


def launch_clauses(root: Path) -> list[str]:
    return _lines(root, LAUNCH_FILE)


def owners(root: Path) -> dict[str, dict[str, set[str]]]:
    """clause -> layer -> the modules owning it there."""
    rename_map = tier_layers.load_rename_map(Path(root))
    found: dict[str, dict[str, set[str]]] = {}
    for use in all_uses(root):
        if not use.reference:
            layer = layer_after_move(use.module, rename_map)
            found.setdefault(use.clause, {}).setdefault(layer, set()).add(use.module)
    return found


def unowned(root: Path) -> list[str]:
    own = owners(root)
    return [c for c in spec_clauses(root) if c not in own]


def covers_problems(root: Path, entries: Iterable[str] | None = None) -> list[str]:
    """Every way the tree at `root` departs from the `covers` rule: a clause owned at two
    layers, a `SPEC §` clause SPEC does not have, an unowned clause the baseline does not
    list, and a baseline entry that is owned now, is not a SPEC clause any more or was not
    unowned at the launch tree."""
    root = Path(root)
    entries = list(baseline(root) if entries is None else entries)
    clauses = spec_clauses(root)
    own = owners(root)
    problems: list[str] = []
    for use in all_uses(root):
        if use.clause.startswith(PREFIX) and use.clause not in clauses:
            problems.append(
                f"{use.module}:{use.line}: covers({use.clause!r}) names no numbered heading of SPEC.md")
    for clause, layers in sorted(own.items()):
        if len(layers) > 1:
            where = "; ".join(f"{layer}: {', '.join(sorted(mods))}" for layer, mods in sorted(layers.items()))
            problems.append(
                f"{clause}: owned at {len(layers)} layers ({where}): keep one owner, and make the "
                "others covers(..., reference=True)")
    listed = set(entries)
    launch = set(launch_clauses(root))
    for clause, heading in clauses.items():
        if clause not in own and clause not in listed:
            problems.append(
                f"{clause} ({heading}): no test owns it and it is not in the baseline "
                "(add @covers on the test that owns it: the baseline never grows)")
    for entry in sorted(listed):
        if entry not in launch:
            problems.append(
                f"{entry}: in the covers baseline but not unowned at the launch tree (the list "
                "only shrinks: an entry is never added)")
        elif entry in own:
            problems.append(f"{entry}: in the covers baseline but a test owns it now (remove the entry)")
        elif entry not in clauses:
            problems.append(f"{entry}: in the covers baseline but SPEC has no such clause (remove the entry)")
    return problems
