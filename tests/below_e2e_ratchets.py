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
  it) whose delay can bind a non-zero literal value, worked out the way Python binds it
  (positionally, through `*` over a display, as `delay=`, or through a `**` mapping in which a
  later key replaces an earlier one, see `_values` and `_mapping`), and a use of `time.time`,
  `time.monotonic`, `datetime.now` or `datetime.utcnow` (called or passed along, never an
  assignment target);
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
from dataclasses import dataclass, field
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


class _Unknown:
    """A value the scan cannot work out from the source (a name, a call, a comprehension)."""

    def __repr__(self) -> str:
        return "UNKNOWN"


UNKNOWN = _Unknown()
_MAX_VALUES = 32
_FOLD = {
    ast.Add: lambda a, b: a + b, ast.Sub: lambda a, b: a - b, ast.Mult: lambda a, b: a * b,
    ast.Div: lambda a, b: a / b, ast.FloorDiv: lambda a, b: a // b, ast.Mod: lambda a, b: a % b,
    ast.Pow: lambda a, b: a ** b,
}


def _capped(values: set) -> frozenset:
    return frozenset(values) if len(values) <= _MAX_VALUES else frozenset({UNKNOWN})


def _may_be(values: frozenset, truthy: bool) -> bool:
    return any(v is UNKNOWN or bool(v) is truthy for v in values)


def _values(node: ast.AST | None) -> frozenset:
    """Every value `node` can evaluate to, as far as literals in the source decide it:
    constants, signed constants, arithmetic and string concatenation over them, both arms of
    a conditional, the operand an `or`/`and` can return, `(name := ...)`, `float(...)` or
    `int(...)` of a literal, an f-string of literals, and a constant index into a display.
    Anything else contributes UNKNOWN."""
    if node is None:
        return frozenset({UNKNOWN})
    if isinstance(node, ast.Constant):
        return frozenset({node.value})
    if isinstance(node, ast.NamedExpr):
        return _values(node.value)
    if isinstance(node, ast.IfExp):
        return _capped(set(_values(node.body)) | set(_values(node.orelse)))
    if isinstance(node, ast.BoolOp):
        # `a or b`: a non-last operand is the result only when truthy (falsy when `and`),
        # and the next operand is reached only when it may be falsy (truthy when `and`).
        stops_on = isinstance(node.op, ast.Or)
        found: set = set()
        for index, operand in enumerate(node.values):
            values = _values(operand)
            if index == len(node.values) - 1:
                found |= values
                break
            found |= {v for v in values if v is UNKNOWN or bool(v) is stops_on}
            if not _may_be(values, not stops_on):
                break
        return _capped(found)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        found = set()
        for v in _values(node.operand):
            if isinstance(v, (int, float)):
                found.add(-v if isinstance(node.op, ast.USub) else +v)
            else:
                found.add(UNKNOWN)
        return _capped(found)
    if isinstance(node, ast.BinOp) and type(node.op) in _FOLD:
        left, right = _values(node.left), _values(node.right)
        found = set()
        for a in left:
            for b in right:
                if a is UNKNOWN or b is UNKNOWN:
                    found.add(UNKNOWN)
                    continue
                try:
                    found.add(_FOLD[type(node.op)](a, b))
                except Exception:  # noqa: BLE001 - a TypeError or ZeroDivisionError binds nothing
                    pass
        return _capped(found)
    if isinstance(node, ast.JoinedStr):
        text = ""
        for part in node.values:
            if isinstance(part, ast.Constant):
                text += str(part.value)
                continue
            inner = _values(part.value) if isinstance(part, ast.FormattedValue) else {UNKNOWN}
            if part.conversion != -1 or part.format_spec is not None or len(inner) != 1 \
                    or UNKNOWN in inner:
                return frozenset({UNKNOWN})
            text += str(next(iter(inner)))
        return frozenset({text})
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id in ("float", "int") and len(node.args) == 1 and not node.keywords
            and not isinstance(node.args[0], ast.Starred)):
        convert = float if node.func.id == "float" else int
        found = set()
        for v in _values(node.args[0]):
            try:
                found.add(UNKNOWN if v is UNKNOWN else convert(v))
            except (TypeError, ValueError, OverflowError):
                pass
        return _capped(found)
    if isinstance(node, ast.Subscript):
        return _subscript_values(node)
    return frozenset({UNKNOWN})


_GAP = object()  # a run of elements of unknown length (a `*` over a name or a call)


def _display_slots(elts: Iterable[ast.AST]) -> list:
    """The elements a tuple or list display holds, in order, with a `*` over a literal tuple or
    list display, a one-element set display, or a str or bytes constant unpacked in place the way
    Python unpacks it (`(0, *(0.5,))` holds 0 then 0.5, `(0, *b"\\x01")` holds 0 then 1). Each slot
    is the set of values that element can take. A `*` over anything else is a _GAP: it may hold
    any number of elements, so a position past it is not known from the front."""
    slots: list = []
    for element in elts:
        if not isinstance(element, ast.Starred):
            slots.append(_values(element))
            continue
        inner = element.value
        if isinstance(inner, (ast.Tuple, ast.List)):
            slots.extend(_display_slots(inner.elts))
        elif isinstance(inner, ast.Set) and len(inner.elts) == 1 \
                and not isinstance(inner.elts[0], ast.Starred):
            slots.append(_values(inner.elts[0]))
        elif isinstance(inner, ast.Constant) and isinstance(inner.value, (str, bytes)):
            slots.extend(frozenset({item}) for item in inner.value)
        else:
            slots.append(_GAP)
    return slots


def _subscript_values(node: ast.Subscript) -> frozenset:
    """`(0, 0.5)[1]`, `[0.5][-1]`, `(0, 0.5)[True]`, `(0, *(0.5,))[True]` and `{'a': 0.5}['a']`:
    a constant index into a display (a bool index is the int it is, so `False` is 0 and `True`
    is 1, and a `*` over a literal display is unpacked first, see `_display_slots`)."""
    keys = _values(node.slice)
    if isinstance(node.value, (ast.Tuple, ast.List)):
        slots = _display_slots(node.value.elts)
        gaps = [i for i, slot in enumerate(slots) if slot is _GAP]
        found: set = set()
        for key in keys:
            # `True` and `False` are ints to Python: `(0, 0.5)[True]` is the element at 1.
            if not isinstance(key, int) or not -len(slots) <= key < len(slots):
                found.add(UNKNOWN)
            elif gaps and (key >= gaps[0] if key >= 0 else len(slots) + key <= gaps[-1]):
                found.add(UNKNOWN)  # the element sits past a run of unknown length
            else:
                found |= slots[key]
        return _capped(found)
    mapping = _mapping(node.value)
    if mapping is None:
        return frozenset({UNKNOWN})
    found = set()
    for key in keys:
        if key is UNKNOWN or key not in mapping.entries:
            found.add(UNKNOWN)
        else:
            found |= mapping.entries[key]
            if mapping.open:
                found.add(UNKNOWN)
    return _capped(found)


@dataclass
class _Mapping:
    """What a mapping expression holds: key -> every value it can carry there. A key in
    `maybe` may be absent (it came from a key that only may be this one, or from one arm of a
    conditional), so merging it in adds candidates and replaces nothing. `open` means a part is
    unknown (a `**name`, a non-literal key): it may add a key or replace a value with one the
    scan cannot see, so a known value stays a candidate but is never the only one."""

    entries: dict = field(default_factory=dict)
    maybe: set = field(default_factory=set)
    open: bool = False

    def _add(self, key: object, values: frozenset) -> None:
        if key not in self.entries:
            self.maybe.add(key)
        self.entries[key] = _capped(set(self.entries.get(key, ())) | set(values))

    def put(self, keys: frozenset, values: frozenset) -> None:
        known = [k for k in keys if k is not UNKNOWN]
        if len(keys) == 1 and known:
            # One literal key: the later value replaces the earlier one, as in Python.
            self.entries[known[0]] = values
            self.maybe.discard(known[0])
            return
        if UNKNOWN in keys:
            self.open = True
        for key in known:
            self._add(key, values)

    def merge(self, other: _Mapping | None) -> None:
        if other is None:
            self.open = True
            return
        for key, values in other.entries.items():
            if key in other.maybe:
                self._add(key, values)
            else:
                self.entries[key] = values
                self.maybe.discard(key)
        self.open = self.open or other.open


def _is_dict_call(node: ast.AST, attr: str | None = None) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if attr is None:
        return isinstance(func, ast.Name) and func.id == "dict"
    return (isinstance(func, ast.Attribute) and func.attr == attr
            and isinstance(func.value, ast.Name) and func.value.id == "dict")


def _pairs(node: ast.AST) -> _Mapping | None:
    """`[('delay', 0.5)]` given to `dict(...)`: a display of two-element displays."""
    if not isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return None
    found = _Mapping()
    for element in node.elts:
        if (isinstance(element, (ast.Tuple, ast.List)) and len(element.elts) == 2
                and not any(isinstance(e, ast.Starred) for e in element.elts)):
            found.put(_values(element.elts[0]), _values(element.elts[1]))
        else:
            found.open = True
    return found


def _keywords_mapping(keywords: Iterable[ast.keyword]) -> _Mapping:
    """The keyword arguments of a call, in order: `name=...` and `**mapping` entries."""
    found = _Mapping()
    for kw in keywords:
        if kw.arg is not None:
            found.put(frozenset({kw.arg}), _values(kw.value))
        else:
            found.merge(_mapping(kw.value))
    return found


def _mapping(node: ast.AST) -> _Mapping | None:
    """What a mapping expression holds, or None when the scan cannot tell: a dict display
    (later keys replace earlier ones, `**` entries merged in place), `dict(...)` of a mapping
    or of a display of pairs plus its keywords, `dict.fromkeys(display, value)`, `a | b`, and
    a conditional or `(name := ...)` over those."""
    if isinstance(node, ast.NamedExpr):
        return _mapping(node.value)
    if isinstance(node, ast.Dict):
        found = _Mapping()
        for key, value in zip(node.keys, node.values, strict=True):
            if key is None:
                found.merge(_mapping(value))
            else:
                found.put(_values(key), _values(value))
        return found
    if isinstance(node, ast.IfExp):
        arms = [_mapping(node.body), _mapping(node.orelse)]
        if arms[0] is None and arms[1] is None:
            return None
        found = _Mapping(open=any(a is None or a.open for a in arms))
        known = [a for a in arms if a is not None]
        for arm in known:
            for key, values in arm.entries.items():
                found.entries[key] = _capped(set(found.entries.get(key, ())) | set(values))
        for key in found.entries:
            if len(known) < 2 or any(key in a.maybe or key not in a.entries for a in known):
                found.maybe.add(key)
        return found
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        left, right = _mapping(node.left), _mapping(node.right)
        if left is None and right is None:
            return None
        found = _Mapping()
        found.merge(left)
        found.merge(right)
        return found
    if _is_dict_call(node):
        found = _Mapping()
        if len(node.args) > 1 or any(isinstance(a, ast.Starred) for a in node.args):
            found.open = True
        elif node.args:
            source = _mapping(node.args[0])
            found.merge(source if source is not None else _pairs(node.args[0]))
        found.merge(_keywords_mapping(node.keywords))
        return found
    if _is_dict_call(node, "fromkeys") and node.args and not node.keywords and len(node.args) <= 2 \
            and not any(isinstance(a, ast.Starred) for a in node.args):
        keys = node.args[0]
        value = _values(node.args[1]) if len(node.args) == 2 else frozenset({None})
        if not isinstance(keys, (ast.Tuple, ast.List, ast.Set)):
            return None
        found = _Mapping()
        for element in keys.elts:
            if isinstance(element, ast.Starred):
                found.open = True
            else:
                found.put(_values(element), value)
        return found
    return None


def _first_positional(args: Iterable[ast.AST]) -> frozenset:
    """Every value a call's first positional parameter can bind to, with `*` over a tuple,
    list or set display expanded in place (`*(), 0.5` and `*[0.5]` both bind 0.5). A `*`
    over anything else may be empty, so the first element after it is still a candidate."""
    found: set = set()
    for arg in args:
        if isinstance(arg, ast.Starred):
            if isinstance(arg.value, (ast.Tuple, ast.List, ast.Set)):
                inner = _first_positional(arg.value.elts)
                if inner:
                    return _capped(found | set(inner))
                continue
            found.add(UNKNOWN)
            continue
        return _capped(found | set(_values(arg)))
    return frozenset(found)


def _sleep_delays(args: list[ast.AST], keywords: _Mapping) -> frozenset:
    """Every value `asyncio.sleep(delay, result=None)` can bind `delay` to from these
    arguments, however it is spelled: positionally (starred displays expanded) or by
    keyword (directly or through a `**` mapping, with later keys replacing earlier ones)."""
    return _first_positional(args) | keywords.entries.get("delay", frozenset())


def _sleep_partial(node: ast.AST, aliases: dict[str, str]) -> bool:
    """`functools.partial(asyncio.sleep, ...)`."""
    return (isinstance(node, ast.Call) and _dotted(node.func, aliases) == "functools.partial"
            and bool(node.args) and not isinstance(node.args[0], ast.Starred)
            and _dotted(node.args[0], aliases) == "asyncio.sleep")


def _nonzero_number(value: object) -> bool:
    return value is not UNKNOWN and isinstance(value, (int, float)) and value != 0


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
    read: set[int] = set()
    for node in ast.walk(tree):  # breadth first: `partial(...)(...)` before its inner call
        if not isinstance(node, ast.Call) or id(node) in read:
            continue
        name = _dotted(node.func, aliases)
        if name == "time.sleep":
            found.append((node.lineno, "time.sleep"))
            called.add(id(node.func))
            continue
        # `asyncio.sleep(delay, result=None)`: the delay binds however it is spelled,
        # including through `functools.partial(asyncio.sleep, ...)`, where the keywords of a
        # call of the partial replace the partial's own.
        if name == "asyncio.sleep":
            delays = _sleep_delays(node.args, _keywords_mapping(node.keywords))
        elif _sleep_partial(node.func, aliases):
            inner = node.func
            read.add(id(inner))
            keywords = _keywords_mapping(inner.keywords)
            keywords.merge(_keywords_mapping(node.keywords))
            delays = _sleep_delays([*inner.args[1:], *node.args], keywords)
        elif _sleep_partial(node, aliases):
            delays = _sleep_delays(node.args[1:], _keywords_mapping(node.keywords))
        else:
            continue
        if any(_nonzero_number(d) for d in delays):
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
