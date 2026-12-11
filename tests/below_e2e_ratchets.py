"""The fake-clock and nested-pytest ratchets (PRD A.5): below e2e, a test module sleeps on
the real clock, reads it, or starts a nested pytest only if a checked-in, shrink-only
allowlist names the module.

Stdlib only, like tests/tier_layers.py, so the guard modules and the planted trees they are
proven against can import it. The behaviour is described in docs/testing.md ("The fake-clock
and nested-pytest ratchets").

What is scanned: the test modules under tests/unit/ and tests/component/. A module under
tests/e2e/ is outside the scan, so an entry whose module moved there is stale.

What counts, found on the syntax tree (a docstring or a string literal is prose, a comment is
not code), with `import` aliases resolved (a name that two imports anywhere in the module
bind stands for both, so an unrelated local import never hides an alias):

* fake clock: a call to `time.sleep`, a call to `asyncio.sleep` (or a `functools.partial` of
  it, called straight away), and a use of `time.time`, `time.monotonic`, `datetime.now` or
  `datetime.utcnow` (called or passed along, never an assignment target). A delay given to
  `asyncio.sleep`, positionally or as `delay=`, is legal only when the scan PROVES it is zero
  (or that none is given) from exactly three static forms, and anything else is flagged:

  - form A: an int or float literal (a bool is not one), optionally behind one unary + or -;
  - form B: a module-level name in the same module, bound once to a form A literal, and never
    rebound in that module (no second binding in any scope, no `global` or `nonlocal`, no
    `from x import *`);
  - form C: a plain name whose only binding in its own scope (a function, a lambda, a
    comprehension or the module) is one assignment to a form A literal or a form B name.

  A chained assignment (`d = e = 0`) is one assignment of the value to each plain-name target,
  for forms B and C alike. A name is looked up in the scope Python evaluates it in: a function's defaults, decorators
  and annotations, a lambda's defaults, a class's decorators, bases and keywords, and a
  comprehension's first iterable belong to the enclosing scope, not to the node's own. A class
  body is never a form C scope, and no name read in a class body is provable, since the
  metaclass supplies that namespace. A type parameter counts as a binding on both sides.
  Inside a class Python mangles a `__name` (not a `__dunder__`) to `_Class__name`, so a
  `__name` read there is never provable, and a binding of one there counts under both
  spellings.

  A nonzero form A, B or C delay is flagged as a non-zero literal. Every other delay is flagged
  as one the scan cannot prove zero: a subscript, a call, an attribute read, `*` or `**`
  unpacking at the call site, a conditional, boolean, binary or comparison expression, a
  comprehension, a lambda, an f-string, a walrus, a function parameter, a name with more than
  one binding. The scan never works a value out the way Python would, so a new spelling needs
  no new case: it is outside forms A to C and is flagged. A use of `asyncio.sleep` that is not
  a call (bound to another name, passed along, an uncalled partial) is flagged too, and there
  is no per-line exemption: the only exemption is the shrink-only allowlist;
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


def _aliases(tree: ast.AST) -> dict[str, set[str]]:
    """local name -> every dotted name an import anywhere in the module binds it to. A name two
    imports bind (say `import asyncio` at the top and `import json as asyncio` in some
    function) stands for both, so neither import hides the other."""
    return _aliases_of(ast.walk(tree))


def _aliases_of(nodes: Iterable[ast.AST]) -> dict[str, set[str]]:
    """`_aliases` over the given nodes (the imports among them count)."""
    found: dict[str, set[str]] = {}
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.setdefault(alias.asname or alias.name.split(".")[0], set()).add(
                    alias.name if alias.asname else alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for alias in node.names:
                found.setdefault(alias.asname or alias.name, set()).add(
                    f"{node.module}.{alias.name}")
    return found


def _dotted(node: ast.AST, aliases: dict[str, set[str]]) -> set[str]:
    """Every dotted name `node` can stand for through the module's imports (none when its head
    is no imported name)."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name) or node.id not in aliases:
        return set()
    return {".".join([head, *reversed(parts)]) for head in aliases[node.id]}


_ASYNC_SLEEP = {"asyncio.sleep", "asyncio.tasks.sleep"}
_ZERO, _NONZERO, _UNPROVABLE = "zero", "nonzero", "unprovable"
_SCOPES = (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef,
           ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_NONZERO_LABEL = "asyncio.sleep with a non-zero literal"
_UNPROVABLE_LABEL = "asyncio.sleep with a delay the scan cannot prove zero"
_NOT_A_CALL_LABEL = "asyncio.sleep used other than as a direct call"


def _literal(node: ast.AST) -> str | None:
    """Form A: an int or float literal (a bool is not one), optionally behind one unary + or -.
    Returns _ZERO or _NONZERO, or None when `node` is not form A."""
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        node = node.operand
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        return _ZERO if node.value == 0 else _NONZERO
    return None


def _evaluated_outside(node: ast.AST) -> list[ast.AST]:
    """The parts of a scope node that Python evaluates in the ENCLOSING scope, where the node
    stands: a function's decorators, defaults and annotations, a lambda's defaults, a class's
    decorators, bases and keywords, and a comprehension's first iterable. A name in one of
    them is looked up there, never in the node's own scope."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        args = node.args
        parts = [*args.defaults, *(d for d in args.kw_defaults if d is not None)]
        if isinstance(node, ast.Lambda):
            return parts
        params = [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]
        parts += [p.annotation for p in params if p is not None and p.annotation is not None]
        return [*node.decorator_list, *parts, *([node.returns] if node.returns else [])]
    if isinstance(node, ast.ClassDef):
        return [*node.decorator_list, *node.bases, *node.keywords]
    if isinstance(node, _COMPREHENSIONS):
        return [node.generators[0].iter]
    return []


def _spellings(name: str, cls: str | None) -> list[str]:
    """The names a binding of `name` can write: inside a class Python mangles a `__name` (not
    a `__dunder__`) to `_Class__name`, so there it counts as a binding of both spellings."""
    stripped = (cls or "").lstrip("_")
    if not stripped or not name.startswith("__") or name.endswith("__") or "." in name:
        return [name]
    return [name, f"_{stripped}{name}"]


class _Bindings:
    """Every way a name gets bound in the module, per scope, found without evaluating anything:
    `scope node -> name -> [value of the one simple assignment, or None for any other binding]`,
    the scope each node sits in, and the names a `global` or `nonlocal` statement touches (those
    are never provable) plus whether a `from x import *` rebinds the module namespace."""

    def __init__(self, tree: ast.AST) -> None:
        self.table: dict[int, dict[str, list[ast.AST | None]]] = {}
        self.scope_of: dict[int, ast.AST] = {}
        self.declared: set[str] = set()
        self.star_import = False
        self.parents: dict[int, ast.AST] = {}
        self._simple: dict[int, ast.AST] = {}
        self._outside: set[int] = set()
        self.mangled: set[int] = set()  # nodes in a class, where Python mangles `__name`
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                self.parents[id(child)] = node
            if isinstance(node, ast.Assign):
                # `d = e = 0` gives each plain-name target the one value
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        self._simple[id(target)] = node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None \
                    and isinstance(node.target, ast.Name):
                self._simple[id(node.target)] = node.value
        self._visit(tree, tree)

    def _bind(self, scope: ast.AST, name: str, value: ast.AST | None = None,
              cls: str | None = None) -> None:
        for spelling in _spellings(name, cls):
            held = self.table.setdefault(id(scope), {}).setdefault(spelling, [])
            if value is None or not any(v is value for v in held):
                # `d = d = 0` is one assignment, so its second target adds no binding
                held.append(value)

    def _visit(self, node: ast.AST, scope: ast.AST, cls: str | None = None) -> None:
        self.scope_of[id(node)] = scope
        if cls is not None:
            self.mangled.add(id(node))
        inner, inner_cls = scope, cls
        if isinstance(node, _SCOPES) and node is not scope:
            inner = node
            if isinstance(node, ast.ClassDef):
                inner_cls = node.name
            # what Python evaluates where the scope node stands belongs to the enclosing scope
            for part in _evaluated_outside(node):
                self._outside.add(id(part))
                self._visit(part, scope, cls)
            for param in getattr(node, "type_params", None) or ():
                # a type parameter: bound on both sides, so no name it shadows is provable
                self._bind(scope, param.name, cls=cls)
                self._bind(inner, param.name, cls=inner_cls)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            self._bind(scope, node.name, cls=cls)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            args = node.args
            for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]:
                if arg is not None:
                    self._bind(inner, arg.arg, cls=cls)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            target = scope
            while isinstance(target, _COMPREHENSIONS) and self._walrus(node):
                target = self.scope_of[id(target)]
            self._bind(target, node.id, self._simple.get(id(node)), cls)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name == "*":
                    self.star_import = True
                else:
                    self._bind(scope, alias.asname or alias.name.split(".")[0], cls=cls)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            self._bind(scope, node.name, cls=cls)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            self._bind(scope, node.name, cls=cls)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            self._bind(scope, node.rest, cls=cls)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            for name in node.names:
                self.declared.update(_spellings(name, cls))
        for child in ast.iter_child_nodes(node):
            if id(child) not in self._outside:
                self._visit(child, inner, inner_cls)

    def _private_in_class(self, node: ast.AST) -> bool:
        """A `__name` read inside a class: Python mangles it, so it is never provable."""
        return isinstance(node, ast.Name) and len(_spellings(node.id, "C")) > 1 \
            and id(node) in self.mangled

    def _walrus(self, node: ast.AST) -> bool:
        return isinstance(self.parents.get(id(node)), ast.NamedExpr)

    def _owner(self, name: str, scope: ast.AST) -> ast.AST | None:
        """The nearest scope that binds `name` (class bodies are skipped unless the use is in
        one), or None when no scope does."""
        first = True
        while True:
            if (first or not isinstance(scope, ast.ClassDef)) and name in self.table.get(id(scope), {}):
                return scope
            first = False
            parent = self.scope_of.get(id(scope), scope)
            if parent is scope:
                return None
            scope = parent

    def _form_b(self, name: str, tree: ast.AST) -> str:
        """A module-level name bound once, to a form A literal, and bound nowhere else in the
        module (no other scope, no `global`/`nonlocal`, no star import)."""
        held = self.table.get(id(tree), {}).get(name, [])
        if (name in self.declared or self.star_import or len(held) != 1 or held[0] is None
                or any(name in names for key, names in self.table.items() if key != id(tree))):
            return _UNPROVABLE
        return _literal(held[0]) or _UNPROVABLE

    def delay(self, node: ast.AST, tree: ast.AST) -> str:
        """Form A, B or C gives _ZERO or _NONZERO. Everything else is _UNPROVABLE."""
        literal = _literal(node)
        if literal is not None:
            return literal
        if not isinstance(node, ast.Name) or node.id in self.declared \
                or self._private_in_class(node):
            return _UNPROVABLE
        start = self.scope_of.get(id(node), tree)
        owner = self._owner(node.id, start)
        if owner is None or isinstance(owner, ast.ClassDef) or isinstance(start, ast.ClassDef):
            # unbound, or bound in or read from a class body, whose namespace (looked up first
            # for every name read there) the metaclass supplies
            return _UNPROVABLE
        if owner is tree:
            form_b = self._form_b(node.id, tree)
            if form_b != _UNPROVABLE or self.star_import:
                return form_b
        held = self.table[id(owner)][node.id]
        if len(held) != 1 or held[0] is None:
            return _UNPROVABLE
        # Form C: the one assignment in its own scope is a form A literal or a form B name.
        literal = _literal(held[0])
        if literal is not None:
            return literal
        if isinstance(held[0], ast.Name) and not self._private_in_class(held[0]):
            return self._form_b(held[0].id, tree)
        return _UNPROVABLE


def _worst(results: Iterable[str]) -> str:
    results = list(results)
    if _NONZERO in results:
        return _NONZERO
    return _UNPROVABLE if _UNPROVABLE in results else _ZERO


def _call_delay(args: list[ast.AST], keywords: list[ast.keyword], bindings: _Bindings,
                tree: ast.AST) -> str:
    """Whether the delay `asyncio.sleep(delay, result=None)` gets from these arguments is
    provably zero, or provably absent. Unpacking at the call site is unprovable."""
    if any(isinstance(a, ast.Starred) for a in args) or any(k.arg is None for k in keywords):
        return _UNPROVABLE
    candidates = [*args[:1], *(k.value for k in keywords if k.arg == "delay")]
    return _worst(bindings.delay(c, tree) for c in candidates)


def _sleep_partial(node: ast.AST, aliases: dict[str, set[str]]) -> bool:
    """`functools.partial(asyncio.sleep, ...)`."""
    return (isinstance(node, ast.Call) and "functools.partial" in _dotted(node.func, aliases)
            and bool(node.args) and not isinstance(node.args[0], ast.Starred)
            and bool(_dotted(node.args[0], aliases) & _ASYNC_SLEEP))


def _parse(source: str) -> tuple[ast.AST, dict[str, str]] | None:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    return tree, _aliases(tree)


def fake_clock_offences(source: str) -> list[tuple[int, str]]:
    """(line, what) for each real sleep or real-clock use in a module's source."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    # One walk sorts the nodes the two passes below read (and the imports, for the aliases); the
    # scope tables are built only for a module that calls asyncio.sleep, the one place a delay
    # has to be proved.
    calls: list[ast.Call] = []
    named: list[ast.AST] = []
    imports: list[ast.AST] = []
    stored: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            imports.append(node)
        elif isinstance(node, ast.Call):
            calls.append(node)
            named.append(node)
        elif isinstance(node, (ast.Attribute, ast.Name)):
            if isinstance(node.ctx, (ast.Store, ast.Del)):
                stored.add(id(node))
            else:
                named.append(node)
    aliases = _aliases_of(imports)
    tables: list[_Bindings] = []

    def bindings() -> _Bindings:
        if not tables:
            tables.append(_Bindings(tree))
        return tables[0]

    found: list[tuple[int, str]] = []
    handled: set[int] = set()  # nodes that name the sleep and are accounted for already
    called_partials: set[int] = set()
    for node in calls:
        names = _dotted(node.func, aliases)
        if "time.sleep" in names:
            found.append((node.lineno, "time.sleep"))
        if names & _ASYNC_SLEEP:
            handled.add(id(node.func))
            verdict = _call_delay(node.args, node.keywords, bindings(), tree)
        elif "time.sleep" in names:
            handled.add(id(node.func))
            continue
        elif _sleep_partial(node.func, aliases):
            # `functools.partial(asyncio.sleep, ...)(...)`: both calls bind the delay.
            inner = node.func
            called_partials.add(id(inner))
            handled.add(id(inner.args[0]))
            verdict = _call_delay([*inner.args[1:], *node.args], [*inner.keywords, *node.keywords],
                                  bindings(), tree)
        else:
            continue
        if verdict != _ZERO:
            found.append((node.lineno, _NONZERO_LABEL if verdict == _NONZERO else _UNPROVABLE_LABEL))
    for node in named:
        if id(node) in handled:
            continue
        if isinstance(node, ast.Call) and _sleep_partial(node, aliases) \
                and id(node) not in called_partials:
            found.append((node.lineno, _NOT_A_CALL_LABEL))
        elif isinstance(node, (ast.Attribute, ast.Name)):
            names = _dotted(node, aliases)
            for name in names & _CLOCK_USES:
                found.append((node.lineno, name.replace("datetime.datetime", "datetime")))
            if "time.sleep" in names:
                found.append((node.lineno, "time.sleep"))
            if names & _ASYNC_SLEEP:
                found.append((node.lineno, _NOT_A_CALL_LABEL))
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
            names = _dotted(node.func, aliases)
            lasts = ({node.func.attr} if isinstance(node.func, ast.Attribute)
                     else {n.rsplit(".", 1)[-1] for n in names})
            if "pytest.main" in names:
                found.append((node.lineno, "pytest.main"))
            elif "runpytest_subprocess" in lasts:
                found.append((node.lineno, "pytester.runpytest_subprocess"))
            elif names and lasts & _SPAWNERS and any(
                    _names_pytest(a) for a in [*node.args, *(k.value for k in node.keywords)]):
                last = sorted(lasts & _SPAWNERS)[0]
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
