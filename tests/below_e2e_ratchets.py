"""The fake-clock and nested-pytest ratchets (PRD A.5): below e2e, a test module sleeps on
the real clock, reads it, or starts a nested pytest only if a checked-in, shrink-only
allowlist names the module.

Stdlib only, like tests/tier_layers.py, so the guard modules and the planted trees they are
proven against can import it. The behaviour is described in docs/testing.md ("The fake-clock
and nested-pytest ratchets").

What is scanned: the test modules under tests/unit/ and tests/component/. A module under
tests/e2e/ is outside the scan, so an entry whose module moved there is stale.

What counts, found on the syntax tree (a docstring or a string literal is prose, a comment is
not code), with `import` aliases resolved:

* fake clock: a call to `time.sleep`, a call to `asyncio.sleep` (or a `functools.partial` of
  it) whose delay is a non-zero numeric literal or arithmetic over literals, however the delay
  is bound (positionally, through `*` over a tuple, list or set display, as `delay=`, or
  through a `**{...}` or `**dict(...)` mapping), and a use of `time.time`, `time.monotonic`, `datetime.now` or
  `datetime.utcnow` (called or passed along, never an assignment target);
* nested pytest: a call to `pytest.main`, a call to `pytester.runpytest_subprocess`, a
  subprocess-starting call whose arguments name `pytest` (a list element, or a shell
  string running it), and a list or tuple literal holding `"-m", "pytest"` side by side.

Per ratchet, two files carry the facts, as for the STUB_* ratchet:

* `tests/data/ratchets/<name>-launch.txt` is the frozen seed: the modules the scan flags at
  the launch tree (the tree before any module moved). Its digest is pinned by the guard.
* `tests/data/ratchets/<name>-allowlist.txt` is what is exempt now. It starts equal to the
  seed and only shrinks: every entry is a seed module, or the module the rename map
  (tests/data/layers/rename-map.json) carries a seed module to.

The rename map moves an entry with its module, so a moved module needs no edit here, and the
same offence in a module the map does not carry is a new offender.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from tests import tier_layers

DATA_DIR = Path("tests") / "data" / "ratchets"

_CLOCK_USES = {
    "time.time", "time.monotonic", "datetime.datetime.now", "datetime.datetime.utcnow",
}
_SPAWNERS = {
    "run", "call", "check_call", "check_output", "Popen", "system", "popen",
    "create_subprocess_exec", "create_subprocess_shell", "spawnv", "spawnvp",
    "execv", "execvp", "posix_spawn", "getoutput", "getstatusoutput",
}
_SHELL_PYTEST = re.compile(r"(^|[\s;&|/])(py\.?test|-m\s+pytest)(\s|$)")


def _aliases(tree: ast.AST) -> dict[str, str]:
    """local name -> the dotted name it stands for, from the module's imports."""
    found: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found[alias.asname or alias.name.split(".")[0]] = (
                    alias.name if alias.asname else alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for alias in node.names:
                found[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return found


def _dotted(node: ast.AST, aliases: dict[str, str]) -> str | None:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name) or node.id not in aliases:
        return None
    head = aliases[node.id]
    return ".".join([head, *reversed(parts)])


_FOLD = {
    ast.Add: lambda a, b: a + b, ast.Sub: lambda a, b: a - b, ast.Mult: lambda a, b: a * b,
    ast.Div: lambda a, b: a / b, ast.FloorDiv: lambda a, b: a // b, ast.Mod: lambda a, b: a % b,
}


def _number(node: ast.AST) -> float | None:
    """The value of a numeric literal, a signed one, or arithmetic over literals; else None."""
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        inner = _number(node.operand)
        return None if inner is None else (-inner if isinstance(node.op, ast.USub) else inner)
    if isinstance(node, ast.BinOp) and type(node.op) in _FOLD:
        left, right = _number(node.left), _number(node.right)
        if left is None or right is None:
            return None
        try:
            return float(_FOLD[type(node.op)](left, right))
        except (ArithmeticError, ValueError):
            return None
    if (isinstance(node, ast.Constant) and isinstance(node.value, (int, float))
            and not isinstance(node.value, bool)):
        return float(node.value)
    return None


def _first_positional(args: Iterable[ast.AST]) -> ast.AST | None:
    """The expression a call's first positional parameter binds to, with `*` over a tuple,
    list or set display expanded in place (`*(), 0.5` and `*[0.5]` both bind 0.5). A `*`
    over anything else may be empty, so the first element after it is still a candidate."""
    for arg in args:
        if isinstance(arg, ast.Starred):
            if isinstance(arg.value, (ast.Tuple, ast.List, ast.Set)):
                found = _first_positional(arg.value.elts)
                if found is not None:
                    return found
            continue
        return arg
    return None


def _keyword_values(keywords: Iterable[ast.keyword], name: str) -> list[ast.AST]:
    """The expressions a call passes for keyword parameter `name`: `name=...`, and the
    `name` entry of a `**{...}` display or a `**dict(...)` call, nested ones included."""
    found: list[ast.AST] = []
    for kw in keywords:
        if kw.arg == name:
            found.append(kw.value)
        elif kw.arg is None:
            mapping = kw.value
            if isinstance(mapping, ast.Dict):
                for key, value in zip(mapping.keys, mapping.values, strict=True):
                    if key is None:
                        found += _keyword_values([ast.keyword(arg=None, value=value)], name)
                    elif isinstance(key, ast.Constant) and key.value == name:
                        found.append(value)
            elif (isinstance(mapping, ast.Call) and isinstance(mapping.func, ast.Name)
                    and mapping.func.id == "dict"):
                found += _keyword_values(mapping.keywords, name)
    return found


def _sleep_delays(args: list[ast.AST], keywords: list[ast.keyword]) -> list[ast.AST]:
    """Every expression `asyncio.sleep(delay, result=None)` can bind `delay` to from these
    arguments, however it is spelled: positionally (starred displays expanded) or by
    keyword (directly or through a `**` mapping display)."""
    first = _first_positional(args)
    return ([] if first is None else [first]) + _keyword_values(keywords, "delay")


def _parse(source: str) -> tuple[ast.AST, dict[str, str]] | None:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    return tree, _aliases(tree)


def fake_clock_offences(source: str) -> list[tuple[int, str]]:
    """(line, what) for each real sleep or real-clock use in a module's source."""
    parsed = _parse(source)
    if parsed is None:
        return []
    tree, aliases = parsed
    stored = {id(n) for n in ast.walk(tree)
              if isinstance(n, (ast.Attribute, ast.Name)) and isinstance(n.ctx, (ast.Store, ast.Del))}
    found: list[tuple[int, str]] = []
    called: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _dotted(node.func, aliases)
        if name == "time.sleep":
            found.append((node.lineno, "time.sleep"))
            called.add(id(node.func))
        elif name == "asyncio.sleep" or (
                name == "functools.partial" and node.args
                and _dotted(node.args[0], aliases) == "asyncio.sleep"):
            # `asyncio.sleep(delay, result=None)`: the delay binds however it is spelled,
            # including through `functools.partial(asyncio.sleep, ...)`.
            args = node.args if name == "asyncio.sleep" else node.args[1:]
            if any(_number(d) for d in _sleep_delays(args, node.keywords)):
                found.append((node.lineno, "asyncio.sleep with a non-zero literal"))
                called.add(id(node.func))
    for node in ast.walk(tree):
        if id(node) in stored or id(node) in called:
            continue
        if isinstance(node, (ast.Attribute, ast.Name)):
            name = _dotted(node, aliases)
            if name in _CLOCK_USES:
                found.append((node.lineno, name.replace("datetime.datetime", "datetime")))
            elif name == "time.sleep":
                found.append((node.lineno, "time.sleep"))
    return sorted(set(found))


def _names_pytest(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
            text = sub.value
            if text in ("pytest", "py.test") or _SHELL_PYTEST.search(text):
                return True
    return False


def nested_pytest_offences(source: str) -> list[tuple[int, str]]:
    """(line, what) for each nested pytest start in a module's source."""
    parsed = _parse(source)
    if parsed is None:
        return []
    tree, aliases = parsed
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = _dotted(node.func, aliases) or ""
            last = (node.func.attr if isinstance(node.func, ast.Attribute)
                    else name.rsplit(".", 1)[-1])
            if name == "pytest.main":
                found.append((node.lineno, "pytest.main"))
            elif last == "runpytest_subprocess":
                found.append((node.lineno, "pytester.runpytest_subprocess"))
            elif name and last in _SPAWNERS and any(_names_pytest(a) for a in [*node.args, *(k.value for k in node.keywords)]):
                found.append((node.lineno, f"{last} running pytest in a subprocess"))
        elif isinstance(node, (ast.List, ast.Tuple)):
            values = [e.value if isinstance(e, ast.Constant) else None for e in node.elts]
            if any(a == "-m" and b == "pytest" for a, b in zip(values, values[1:], strict=False)):
                found.append((node.lineno, "a `-m pytest` command line"))
    return sorted(set(found))


@dataclass(frozen=True)
class Ratchet:
    name: str
    offences: Callable[[str], list[tuple[int, str]]]
    remedy: str

    @property
    def allowlist_file(self) -> str:
        return f"{self.name}-allowlist.txt"

    @property
    def launch_file(self) -> str:
        return f"{self.name}-launch.txt"


FAKE_CLOCK = Ratchet(
    "fake-clock", fake_clock_offences,
    "drive the code with a fake clock instead of the real one")
NESTED_PYTEST = Ratchet(
    "nested-pytest", nested_pytest_offences,
    "a test never starts a second collection: drive the code under test directly")
RATCHETS = (FAKE_CLOCK, NESTED_PYTEST)


def scanned_modules(root: Path) -> list[str]:
    """The test modules the ratchets look at: those under tests/unit/ and tests/component/.
    tests/e2e/ is outside the scan."""
    return [m for m in tier_layers.list_test_modules(Path(root))
            if tier_layers.layer_of(m) in ("unit", "component")]


def offenders(root: Path, ratchet: Ratchet) -> dict[str, list[tuple[int, str]]]:
    """scanned module -> what it does, for the modules that offend."""
    root = Path(root)
    found = {}
    for module in scanned_modules(root):
        hits = ratchet.offences((root / module).read_text(encoding="utf-8", errors="replace"))
        if hits:
            found[module] = hits
    return found


def _lines(root: Path, name: str) -> list[str]:
    return tier_layers.read_lines(Path(root) / DATA_DIR / name)


def allowlist(root: Path, ratchet: Ratchet) -> list[str]:
    return _lines(root, ratchet.allowlist_file)


def launch_modules(root: Path, ratchet: Ratchet) -> list[str]:
    return _lines(root, ratchet.launch_file)


def ratchet_problems(root: Path, ratchet: Ratchet, entries: Iterable[str] | None = None) -> list[str]:
    """Every way the tree at `root` departs from `ratchet`: an offending module that is not
    allowed (under its own name or through the rename map), an entry whose module left the
    scan or no longer offends, and an entry that is neither a launch module nor the
    rename-map image of one."""
    root = Path(root)
    entries = list(allowlist(root, ratchet) if entries is None else entries)
    rename_map = tier_layers.load_rename_map(root)
    launch = launch_modules(root, ratchet)
    launch_images = set(launch) | {tier_layers.map_id(m, rename_map) for m in launch}
    scanned = set(scanned_modules(root))
    seen = offenders(root, ratchet)
    problems: list[str] = []
    allowed: dict[str, str] = {}
    for entry in entries:
        allowed[tier_layers.map_id(entry, rename_map)] = entry
        if entry not in launch_images:
            problems.append(
                f"{entry}: on the {ratchet.name} allowlist but not a launch module (the list "
                "only shrinks: an entry is never added)")
    for module, hits in sorted(seen.items()):
        if module in allowed:
            continue
        what = ", ".join(sorted({w for _, w in hits}))
        line = min(n for n, _ in hits)
        problems.append(
            f"{module}:{line}: {what}, and the module is not on the {ratchet.name} allowlist "
            f"({ratchet.remedy})")
    for module, entry in sorted(allowed.items()):
        if module in seen:
            continue
        where = entry if entry == module else f"{entry} (now {module})"
        if module not in scanned:
            problems.append(
                f"{where}: on the {ratchet.name} allowlist but the module left the scan (moved "
                "to tests/e2e/ or deleted): remove the entry")
        else:
            problems.append(
                f"{where}: on the {ratchet.name} allowlist but the module no longer offends: "
                "remove the entry")
    return problems
