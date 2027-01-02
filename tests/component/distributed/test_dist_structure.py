"""F.2's structural test: `ralphd.dist`'s source read as text, never run.

Three things hold of it:

* each required entry point (`ENTRIES`) reaches each guard it is required to, along the calls
  `CALLS` declares, and `CALLS` names every place the seam is asked about a guard;
* each function that writes a P.1 table is called only from a ledger transition (`HANDED`, `CALLERS`,
  `CALLBACKS`), and no write statement stands outside a `Write` but the migrations' and the ledger's own.
  Those are called only where `ALONE` says, and the ledger's commit only under its lock;
* the removal of any declared call, planted in a copy of its module, is reported.

The last part holds this wave's checks (G.2): the new tables' writers, a principal for every write, a
policy action for every route and verb, no way to a1's admission but the opening, and Decision 1's imports.

The planted cases are many, so they are spread over modules that import the tables from here, each well
under half its lane's limit: the removed calls here, the callees only named in
`test_dist_structure_named.py` and `test_dist_structure_named_rest.py`, the removed guard asks in
`test_dist_structure_asks.py`.

The tables are written by hand. A call that moves is moved here too: nothing derives them from the
source they are checked against.

A call is a function's own body calling its callee. A body that hands it on as a callback says so in
the tables (`&name`), and the function of the package it is handed to calls it by an edge of its own,
`.name`. One that only names it, or looks it up and stops there, does neither (`Resolver.calls_of`). A
nested function is a function of its own. Where the source does not say which class a receiver is, a
method is known by its name alone. Who may write is judged more strictly: naming a writer is enough.
"""

from __future__ import annotations

import ast
import builtins
import functools
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from ralphd.dist.controller import policy
from ralphd.dist.controller.guards import GUARDS
from ralphd.dist.store import schema2
from ralphd.dist.store.catalogue import CATALOGUE_TABLES
from ralphd.testing.distfake import needs
from tests.unit.test_dist_import_boundary import THIRD_PARTY_ALLOWED, _imports

pytestmark = pytest.mark.component

SOURCE = Path(__file__).resolve().parents[3] / "src" / "ralphd" / "dist"
PACKAGE = "ralphd.dist"
WRITE = "controller.ledger.Write"
TRANSITION = "controller.ledger.Ledger.transition"
LEDGER_LOCKED = "controller.ledger.Ledger._locked"
LEDGER_COMMIT = "controller.ledger.Ledger._commit"

# ---- reading the source -------------------------------------------------------------------------------

REMOVED = "__removed__"
_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef)


def module_name(path: Path) -> str:
    return ".".join(path.relative_to(SOURCE).with_suffix("").parts).removesuffix(".__init__")


MODULE_NAMES = frozenset(module_name(path) for path in SOURCE.rglob("*.py"))


@dataclass
class Function:
    """What one function's own body says; a nested function is a function of its own. A module's and a
    class's own statements, and a table (a dict a module or an ``__init__`` holds), are read as one too."""

    refs: Counter = field(default_factory=Counter)  # names of the package, or `.name` for any other
    # how often it calls each, `&name` how often it hands one on, `table[1]` for a column
    called: Counter = field(default_factory=Counter)
    asks: Counter = field(default_factory=Counter)  # guard id -> how often the seam is asked about it
    transition_refs: set[str] = field(default_factory=set)  # those a ledger transition is handed to call
    other_refs: set[str] = field(default_factory=set)  # those read anywhere else
    unlocked_refs: set[str] = field(default_factory=set)  # those not called under the ledger's lock
    keyword_refs: Counter = field(default_factory=Counter)  # (callee, keyword, value)
    names_write: bool = False  # anywhere but in an annotation
    runs_unsaid: bool = False  # a statement the source does not show to be a read


def own_nodes(node: ast.AST) -> Iterator[ast.AST]:
    """`node` and everything below it that is not a function or a class of its own."""
    yield node
    for child in ast.iter_child_nodes(node):
        if not isinstance(child, (*_DEFS, ast.ClassDef)):
            yield from own_nodes(child)


def scopes(tree: ast.Module, module: str) -> dict[str, tuple[list[ast.AST], str | None]]:
    """Qualified name -> the statements (or table) that are its own, and the class it is inside. Two
    definitions of one name are read as one."""
    found: dict[str, tuple[list[ast.AST], str | None]] = {}

    def define(name: str, nodes: list[ast.AST], inside: str | None) -> None:
        found[name] = ([*found.get(name, ([], None))[0], *nodes], inside)

    def visit(body: list[ast.stmt], qual: str, inside: str | None, in_class: bool) -> None:
        own: list[ast.AST] = []
        stack: list[ast.AST] = list(reversed(body))
        while stack:
            node = stack.pop()
            if isinstance(node, _DEFS):
                name = f"{qual}.{node.name}"
                # defaults and decorators are the function's own references too
                arguments = node.args
                defaults = [*node.decorator_list, *arguments.defaults, *(d for d in arguments.kw_defaults if d)]
                define(name, [*defaults, *node.body], inside)
                visit_nested(node.body, name, inside)
                if in_class and node.name == "__init__":
                    for target, value in tables(node.body, "self"):
                        found[f"{qual}.{target}"] = (value, inside)
            elif isinstance(node, ast.ClassDef):
                own += [*node.bases, *(keyword.value for keyword in node.keywords), *node.decorator_list]
                visit(node.body, f"{qual}.{node.name}", f"{qual}.{node.name}", True)
            else:
                if node in body:
                    own.append(node)
                stack.extend(ast.iter_child_nodes(node))  # a definition under an `if` or a `try`
        define(f"{qual}.<body>", own, inside)

    def visit_nested(body: list[ast.stmt], qual: str, inside: str | None) -> None:
        stack: list[ast.AST] = list(body)
        while stack:
            node = stack.pop()
            if isinstance(node, _DEFS):
                defaults = [*node.decorator_list, *node.args.defaults, *(d for d in node.args.kw_defaults if d)]
                define(f"{qual}.{node.name}", [*defaults, *node.body], inside)
                visit_nested(node.body, f"{qual}.{node.name}", inside)
            elif isinstance(node, ast.ClassDef):
                visit([node], qual, inside, False)
            else:
                stack.extend(ast.iter_child_nodes(node))

    visit(tree.body, module, None, False)
    for target, value in tables(tree.body, None):
        found[f"{module}.{target}"] = (value, None)
    return found


def tables(body: list[ast.stmt], owner: str | None) -> Iterator[tuple[str, list[ast.AST]]]:
    """The dict displays assigned to a module's names, or to `owner`'s attributes: each as its name and
    the dict, and where every value is a tuple also as `name[i]` and its column `i`, one every row has."""
    for statement in body:
        if isinstance(statement, (ast.Assign, ast.AnnAssign)) and isinstance(statement.value, ast.Dict):
            for target in statement.targets if isinstance(statement, ast.Assign) else [statement.target]:
                if owner is None and isinstance(target, ast.Name):
                    name = target.id
                elif owner and isinstance(target, ast.Attribute) and getattr(target.value, "id", None) == owner:
                    name = target.attr
                else:
                    continue
                yield name, [statement.value]
                rows = [row.elts for row in statement.value.values if isinstance(row, ast.Tuple)]
                if rows and len(rows) == len(statement.value.values):
                    yield from ((f"{name}[{i}]", list(column)) for i, column in enumerate(zip(*rows, strict=False)))


def imports(tree: ast.Module) -> dict[str, str]:
    """Local name -> what it is of the package, relative to it."""
    found = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"line {node.lineno}: a relative import is not followed"
            assert node.names[0].name != "*", f"line {node.lineno}: what a star import names is not said"
        elif isinstance(node, ast.Import):
            unnamed = [a.name for a in node.names if a.name.startswith(f"{PACKAGE}.") and not a.asname]
            assert not unnamed, f"line {node.lineno}: {unnamed} is imported under no name that is followed"
        if isinstance(node, ast.ImportFrom) and f"{node.module}.".startswith(f"{PACKAGE}."):
            base = node.module[len(PACKAGE) + 1 :]
            for alias in node.names:
                found[alias.asname or alias.name] = f"{base}.{alias.name}".lstrip(".")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith(f"{PACKAGE}.") and alias.asname:
                    found[alias.asname] = alias.name[len(PACKAGE) + 1 :]
    return found


def class_name(node: ast.AST | None) -> ast.AST | None:
    """The one class an annotation or a constructor call names, `X | None` being X; None otherwise."""
    if isinstance(node, ast.Call):
        node = node.func
    if isinstance(node, ast.BinOp):
        sides = [s for s in (node.left, node.right) if not (isinstance(s, ast.Constant) and s.value is None)]
        node = sides[0] if len(sides) == 1 else None
    last = node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")
    return node if last.lstrip("_")[:1].isupper() else None


Way = tuple[str, list[ast.Call]]
_Found = tuple[bool, str, list[ast.Call]]


class Resolver:
    """How one module's names read."""

    def __init__(self, tree: ast.Module, module: str) -> None:
        self.scopes = scopes(tree, module)
        self.module = module
        self.imported = imports(tree)
        self._own: dict[str, list[ast.AST]] = {}
        self.parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        self.defined = set(self.scopes) | {name.rpartition(".")[0] for name in self.scopes}
        self.tables = {name for name, (body, _) in self.scopes.items() if [type(one) for one in body] == [ast.Dict]}
        self.held: dict[str, dict[str, str]] = {}  # function or class -> name or attribute -> its class
        for node in ast.walk(tree):
            if isinstance(node, _DEFS):
                for name, (body, inside) in self.scopes.items():
                    if name.rpartition(".")[2] == node.name and any(one is node.body[-1] for one in body):
                        self.hold(node, name, inside)

    def hold(self, function: ast.FunctionDef | ast.AsyncFunctionDef, name: str, inside: str | None) -> None:
        local = self.held.setdefault(name, {})
        arguments = function.args
        for argument in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs):
            if (named := class_name(argument.annotation)) is not None:
                local[argument.arg] = self.spelled(named)
        for node in (one for statement in function.body for one in own_nodes(statement)):
            if not isinstance(node, (ast.Assign, ast.AnnAssign)):
                continue
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                named = class_name(node.value if isinstance(node, ast.Assign) else node.annotation)
                if isinstance(target, ast.Name) and named is not None:
                    local[target.id] = self.spelled(named)
                elif inside and isinstance(target, ast.Attribute) and getattr(target.value, "id", None) == "self":
                    given = local.get(node.value.id) if isinstance(node.value, ast.Name) else None
                    held = self.spelled(named) if isinstance(node.value, ast.Call) and named is not None else given
                    if held:
                        self.held.setdefault(inside, {})[target.attr] = held

    def spelled(self, node: ast.AST) -> str:
        if isinstance(node, ast.Attribute):
            return f"{self.name(node.value.id, f'{self.module}.<body>')}.{node.attr}"
        return self.name(node.id, f"{self.module}.<body>")

    def type_of(self, node: ast.AST, scope: str) -> str | None:
        """The class of a name, or of an attribute of `self`, where the source says."""
        inside = self.scopes[scope][1]
        if isinstance(node, ast.Attribute):
            own = getattr(node.value, "id", None) == "self" and inside is not None
            return self.held.get(inside, {}).get(node.attr) if own else None
        outer = scope
        while isinstance(node, ast.Name) and outer != self.module:
            if node.id in self.held.get(outer, {}):
                return self.held[outer][node.id]
            outer = outer.rpartition(".")[0]
        return None

    def name(self, name: str, scope: str) -> str:
        """A bare name read in `scope`: a function around it, the module's, an import, else `.name`."""
        outer = scope.removesuffix(".<body>")
        while outer != self.module:
            if f"{outer}.{name}" in self.defined and f"{outer}.<body>" not in self.scopes:
                return f"{outer}.{name}"
            outer = outer.rpartition(".")[0]
        if f"{self.module}.{name}" in self.defined:
            return f"{self.module}.{name}"
        return self.imported.get(name, f".{name}")

    def reference(self, node: ast.AST, scope: str) -> str | None:
        """What a load of a name or of an attribute refers to, None for any other node."""
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            return self.name(node.id, scope)
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
            inside = self.scopes[scope][1]
            if isinstance(node.value, ast.Name):
                if node.value.id == "self" and inside is not None:
                    own = f"{inside}.{node.attr}"
                    return own if own in self.scopes else f".{node.attr}"
                held = self.name(node.value.id, scope)
                if held in MODULE_NAMES or held in self.defined:
                    return f"{held}.{node.attr}"
            held = self.type_of(node.value, scope)
            return f"{held}.{node.attr}" if held and not held.startswith(".") else f".{node.attr}"
        return None

    def own(self, scope: str) -> list[ast.AST]:
        """The nodes of `scope` as they were when it was first asked for."""
        if scope not in self._own:
            roots = [root for root in self.scopes[scope][0] if not isinstance(root, (*_DEFS, ast.ClassDef))]
            self._own[scope] = [node for root in roots for node in own_nodes(root)]
        return self._own[scope]

    def calls_of(self, node: ast.AST, scope: str) -> list[Way]:
        """Each way `scope` calls the function `node` refers to, or hands it on: what `Function.called`
        says of it, and the calls that takes, any `partial` first and the one that runs a lambda last. The
        value is followed through a lookup, a dict display, a `partial`, a lambda, a parameter's default
        and a name bound once. Anywhere else it is only named, and that is no call."""
        name = self.reference(node, scope)
        if scope.partition("[")[0] in self.tables:
            return [(name, [])] if self._is_entry(node, scope) else []
        return [(f"{'&' * handed}{name}{column}", calls)
                for handed, column, calls in self._follow(node, scope, name in self.tables, False)]

    def _is_entry(self, node: ast.AST, scope: str) -> bool:
        """Whether a table holds `node`, itself or within a `partial` or a tuple: what its readers call."""
        parent = self.parents[node]
        while isinstance(parent, ast.Tuple) or (_is_partial(parent) and parent.func is not node):
            node, parent = parent, self.parents[parent]
        return isinstance(parent, ast.Dict) and node in parent.values

    def _follow(self, node: ast.AST, scope: str, table: bool, looked_up: bool) -> Iterator[_Found]:
        """(whether it is handed on and not called, the column looked up, the calls)"""
        parent = self.parents.get(node)
        if isinstance(parent, ast.keyword):
            node, parent = parent, self.parents[parent]
        if isinstance(parent, ast.Call):
            if parent.func is not node and _is_partial(parent):
                for handed, column, calls in self._follow(parent, scope, table, looked_up):
                    yield handed, column, [parent, *calls]
            elif table and not (looked_up and parent.func is node):
                return  # a table is called by calling what is looked up in it
            elif parent.func is node or getattr(parent.func, "id", None) not in dir(builtins):
                around = parent
                while around in self.parents and not isinstance(around, (*_DEFS, ast.Lambda)):
                    around = self.parents[around]
                if isinstance(around, ast.Lambda):  # nothing is called before the lambda is
                    for _, _, calls in self._follow(around, scope, False, False):
                        yield parent.func is not node, "", [parent, *calls]
                else:
                    yield parent.func is not node, "", [parent]
        elif isinstance(parent, ast.Subscript) and parent.value is node:
            yield from self._follow(parent, scope, table, True)
        elif isinstance(parent, ast.Dict) and node in parent.values:
            yield from self._follow(parent, scope, True, False)
        elif isinstance(parent, (ast.Assign, ast.AnnAssign)) and parent.value is node:
            for target in parent.targets if isinstance(parent, ast.Assign) else [parent.target]:
                if isinstance(target, ast.Name):
                    yield from self._loads(target.id, scope, 1, table, looked_up)
                elif isinstance(target, ast.Tuple) and looked_up:
                    for i, one in enumerate(target.elts):
                        if isinstance(one, ast.Name):
                            for handed, _, calls in self._loads(one.id, scope, 1, table, looked_up):
                                yield handed, f"[{i}]", calls
        elif isinstance(parent, ast.arguments):
            positional = [*parent.posonlyargs, *parent.args]
            defaults = [*zip(reversed(positional), reversed(parent.defaults))]
            defaults += zip(parent.kwonlyargs, parent.kw_defaults)
            for argument in (argument for argument, default in defaults if default is node):
                yield from self._loads(argument.arg, scope, 0, table, looked_up)

    def _loads(self, name: str, scope: str, bound: int, table: bool, looked_up: bool) -> Iterator[_Found]:
        """Follow each read of a local name that `scope` binds `bound` times and no more."""
        found = [node for node in self.own(scope) if isinstance(node, ast.Name) and node.id == name]
        reads = [node for node in found if isinstance(node.ctx, ast.Load)]
        if len(found) - len(reads) == bound:
            for node in reads:
                yield from self._follow(node, scope, table, looked_up)


def _is_partial(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", None)) == "partial"


def asked(node: ast.AST) -> list[ast.Constant]:
    """The ids a call of the seam's `enabled` asks about, one for each branch of a conditional."""
    if not isinstance(node, ast.Call) or getattr(node.func, "attr", getattr(node.func, "id", None)) != "enabled":
        return []
    argument = node.args[0]
    choices = [argument.body, argument.orelse] if isinstance(argument, ast.IfExp) else [argument]
    assert all(isinstance(one, ast.Constant) for one in choices), f"line {node.lineno}: the guard id is not written out"
    return choices


def handed_on(argument: ast.AST) -> Iterator[ast.AST]:
    """The nodes of an argument that run only once its receiver calls it: a name, a lambda's body, or what
    a `partial` is of. `f(view)` runs `f` before the receiver is called."""
    if isinstance(argument, (ast.Name, ast.Attribute)):
        yield argument
    elif isinstance(argument, ast.Lambda):
        yield from own_nodes(argument.body)
    elif _is_partial(argument) and argument.args:
        yield from handed_on(argument.args[0])


def looked_up_by_name(node: ast.AST) -> list[str]:
    """`.name` of each attribute `getattr` and its like are asked for by a written name, `.?` for another."""
    if not isinstance(node, ast.Call):
        return []
    function = getattr(node.func, "attr", getattr(node.func, "id", None))
    if function not in ("getattr", "attrgetter", "methodcaller"):
        return []
    named = node.args[1:2] if function == "getattr" else node.args[:1] if function == "methodcaller" else node.args
    return [f".{part}" for one in named for part in (statement_text(one) or "?").split(".")]


def is_locked(node: ast.AST, resolver: Resolver, scope: str) -> bool:
    """Whether `node` is called right there, inside a `with` that holds the ledger's lock."""
    call = resolver.parents[node]
    if not isinstance(call, ast.Call) or call.func is not node:
        return False
    child, parent = call, resolver.parents.get(call)
    while parent is not None and not isinstance(parent, (*_DEFS, ast.Lambda)):
        if isinstance(parent, ast.With) and child in parent.body:
            entered = [one.context_expr for one in parent.items]
            called = [resolver.reference(one.func, scope) for one in entered if isinstance(one, ast.Call)]
            if LEDGER_LOCKED in called:
                return True
        child, parent = parent, resolver.parents.get(parent)
    return False


Read = tuple[dict[str, Function], list[tuple[str, str, bool]], dict[str, str]]


def read_module(module: str, source: str) -> Read:
    """The module's functions, its write statements as (scope, table, whether a `Write` holds it), and
    what its imported names are."""
    tree = ast.parse(source, filename=module)
    resolver = Resolver(tree, module)
    functions: dict[str, Function] = {}
    statements: list[tuple[str, str, bool]] = []
    annotations = {id(one) for node in ast.walk(tree) if isinstance(node, ast.AnnAssign)
                   for one in ast.walk(node.annotation)}
    for name in resolver.scopes:
        found = functions[name] = Function()
        held: set[int] = set()  # the string nodes that are a `Write`'s statement
        handed: set[int] = set()  # the nodes a transition is handed to call
        for node in resolver.own(name):
            if (reference := resolver.reference(node, name)) is not None:
                found.refs[reference] += 1
                found.called.update(called for called, _ in resolver.calls_of(node, name))
                (found.transition_refs if id(node) in handed else found.other_refs).add(reference)
                if not is_locked(node, resolver, name):
                    found.unlocked_refs.add(reference)
                if reference.rpartition(".")[2] == "Write" and id(node) not in annotations:
                    found.names_write = True
                if reference == ".execute" and getattr(resolver.parents[node], "func", None) is not node:
                    found.runs_unsaid = True
            for reference in looked_up_by_name(node):
                found.refs[reference] += 1
                found.other_refs.add(reference)
            found.asks.update(one.value for one in asked(node))
            if isinstance(node, ast.Call):
                callee = resolver.reference(node.func, name)
                if callee == WRITE and node.args:
                    held.add(id(node.args[0]))
                elif callee == TRANSITION:
                    handed.update(id(one) for argument in node.args for one in handed_on(argument))
                elif callee == ".execute" and not (node.args and _READS.match(statement_text(node.args[0]))):
                    found.runs_unsaid = True
                for keyword in node.keywords:
                    value = resolver.reference(keyword.value, name)
                    if callee is not None and value is not None:
                        found.keyword_refs[callee, keyword.arg, value] += 1
            text = statement_text(node)
            if text and (match := _WRITES.match(text)):
                statements.append((name, match["table"] or "?", id(node) in held))
    return functions, statements, {f"{module}.{local}": full for local, full in resolver.imported.items()}


def statement_text(node: ast.AST) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(part.value if isinstance(part, ast.Constant) else "{}" for part in node.values)
    return ""


_WRITES = re.compile(
    r"\s*(?:INSERT(?:\s+OR\s+\w+)?\s+INTO|REPLACE\s+INTO|DELETE\s+FROM|UPDATE(?:\s+OR\s+\w+)?)"
    r"\s+(?:[\"`\[]?(?:main|\{\})[\"`\]]?\s*\.\s*)?[\"`\[]?(?:(?P<table>\w+)|\{\})",
    re.IGNORECASE,
)
_READS = re.compile(r"\s*(?:SELECT|PRAGMA|BEGIN|COMMIT|ROLLBACK)\b", re.IGNORECASE)


class Package:
    """`ralphd.dist` as read: each module parsed once, and a changed one again on its own."""

    def __init__(self, sources: dict[str, str], read: dict | None = None) -> None:
        self.sources = sources
        self.read = read or {module: read_module(module, source) for module, source in sources.items()}
        self.functions = {name: one for functions, _, _ in self.read.values() for name, one in functions.items()}
        self.statements = [one for _, statements, _ in self.read.values() for one in statements]
        self.imported = {local: full for _, _, imported in self.read.values() for local, full in imported.items()}
        self.referrers: dict[str, set[str]] = {}
        for name, one in self.functions.items():
            for reference in one.refs:
                self.referrers.setdefault(self.defined_as(reference), set()).add(name)

    def changed(self, module: str, source: str) -> Package:
        sources = {**self.sources, module: source}
        return Package(sources, {**self.read, module: read_module(module, source)})

    def defined_as(self, reference: str) -> str:
        """`reference` under its own module's name, whichever module it is taken from."""
        parts = reference.split(".")
        for n in range(len(parts), 1, -1):
            if (full := self.imported.get(".".join(parts[:n]))) is not None:
                return self.defined_as(".".join([full, *parts[n:]]))
        return reference

    def is_method(self, name: str) -> bool:
        return f"{name.rpartition('.')[0]}.<body>" in self.functions and name.rpartition(".")[0] not in self.sources

    def names(self, reference: str, callee: str) -> bool:
        """Whether `reference` can be `callee`: by name alone for a method of an object whose class the
        source does not say, and for a `.name` callee (a callback or a field). `&` marks both or neither."""
        if reference.startswith("&") != callee.startswith("&"):
            return False
        reference, callee = reference.removeprefix("&"), callee.removeprefix("&")
        if reference == callee:
            return True
        if callee.startswith("."):
            return reference.endswith(callee)
        holder, _, method = reference.rpartition(".")
        unsaid = not holder or holder in INTERFACES
        return unsaid and method == callee.rpartition(".")[2] and self.is_method(callee)

    def calls(self, caller: str, callee: str) -> int:
        """In how many places."""
        called = self.functions.get(caller, Function()).called
        return sum(times for reference, times in called.items() if self.names(reference, callee))

    def who_calls(self, callee: str) -> set[str]:
        """Every function that so much as names it."""
        found = set(self.referrers.get(callee, ()))
        holder, _, last = callee.rpartition(".")
        if f"{holder}.<body>" in self.functions:  # not a nested function: what holds it may be unsaid
            found |= self.referrers.get(f".{last}", set())
        return found - {callee}


def package_sources() -> dict[str, str]:
    return {module_name(path): path.read_text(encoding="utf-8") for path in sorted(SOURCE.rglob("*.py"))}


# ---- what is required ---------------------------------------------------------------------------------

# caller: what its own body calls. A name is a sibling's in the caller's module unless it starts with a
# module's; `.name` is a callback or a field, whoever holds it; `!id` is a guard the caller asks the seam
# about. `name*2` is called in two places, `!id*2` asked about in two. `&name` is one it does not call but
# hands on, to a function that is declared too when it is the package's. `Class._name` of a dict is the
# table itself, `_name[1]` the second column of one whose values are tuples
CALLS: dict[str, str] = {
    # -- the controller: a worker's connection, its hello --
    "controller.start.main": "&serve_forever _start _recover _init controller.config.load_config",
    "controller.start._start": "check_actions check_worker_listener check_directories _judged"
    " _settle open_catalogue _records _serve",
    "controller.start._serve": ".serve controller.first_admin.start_step controller.refusals.Refusals.write_counts",
    "controller.start._settle": "store.startup.start store.startup.apply_last_entry",
    "controller.start._recover": "check_directories _judged open_for_recovery _settle _records"
    " controller.first_admin.recover",
    "controller.start._make_stores": "store.initialise.perform",
    "store.reading._catalogue": "_fits !predecessor_fits",
    "controller.start._init": "_judged _make_stores",
    "controller.start._judged": "journal_lock &journal_lock _judge*2 store.initialise.made_locked",
    "store.initialise.made_locked": ".lock protocol.private.problem",
    "controller.start._judge": "store.reading.read store.startup.decide store.startup.start !classify_before_write"
    " !offline_same_table",
    "store.reading.read": "_catalogue !unreadable_mark_refuses !crash_never_refuses",
    "controller.start.journal_lock": "!journal_lock",
    "controller.first_admin.start_step": "_commit !no_token_per_restart",
    "controller.first_admin.recover": "_commit",
    "controller.first_admin._commit": "&_commit.record controller.ledger.Ledger.transition",
    "controller.first_admin._commit.record": "controller.tokens.row_of controller.audit.acceptance_rows",
    "controller.start.check_actions": "controller.policy.unlisted !unlisted_route_refused",
    "controller.start.check_worker_listener": "!offloopback_needs_node_key",
    "protocol.transport.dial": "!no_plaintext_off_loopback",
    # -- the client of the API, a process of its own --
    "client.cli.main": "_whoami _read _write",
    "client.cli._write": "_session client.actions.perform",
    "client.cli._session": "client.selection.select client.session.Session",
    "client.cli._whoami": "_session client.session.Session.get",
    "client.cli._read": "_session client.views.runs client.views.status client.views.tasks client.views.logs"
    " client.views.iteration client.views.docs client.views.cost client.views.artifacts client.views.events"
    " client.views.nodes client.views.wait _audit",
    "client.cli._audit": "client.views.audit",
    "client.views.runs": "_all",
    "client.views.status": "client.session.Session.get*2",
    "client.views.wait": "client.follow.Following.run client.session.Session.get",
    "client.views.tasks": "client.session.Session.get",
    "client.views.logs": "_tail _windows client.follow.Following.run",
    "client.follow.Following.run": "Following._stream",
    "client.views._tail": "_window",
    "client.views._windows": "_window",
    "client.views._window": "client.session.Session.open",
    "client.views.iteration": "client.session.Session.pages _window _windows",
    "client.views.docs": "client.session.Session.get client.session.Session.open",
    "client.views.cost": "client.session.Session.get",
    "client.views.artifacts": "client.pull.names_of client.pull.pull _show",
    "client.views._show": "client.pull.download",
    "client.views.events": "_all",
    "client.views.nodes": "client.session.Session.get",
    "client.views.audit": "_all",
    "client.views._all": "client.session.Session.pages",
    "client.follow.Following._stream": "client.session.Session.open",
    "client.actions.perform": "_tokens client.writes.send",
    "client.actions._tokens": "client.session.Session.pages",
    "client.writes.send": "client.session.Session.reach client.session.Session.send",
    "client.pull.pull": "names_of _file",
    "client.pull._file": "download",
    "client.pull.download": "client.session.Session.open",
    "client.pull.names_of": "client.session.Session.pages",
    "client.selection.select": "!token_stays_with_context",
    "client.session.Session.get": "Session.open",
    "client.session.Session.pages": "Session.get",
    "client.session.Session.open": "Session.reach Session.send",
    "client.session.Session.reach": "Session._same_controller client.connection.Connection.reach",
    "client.session.Session.send": "client.connection.Connection.open",
    "client.connection.Connection.reach": "Connection.connect",
    "client.session.Session._same_controller": "client.connection.Connection.ask",
    "client.connection.Connection.ask": "Connection.open Connection.read",
    "client.connection.Connection.open": "Connection.connect",
    "client.connection.Connection.connect": "!no_plaintext_off_loopback",
    "controller.start.check_directories": "protocol.private.problem",
    "protocol.private.problem": "!private_directories",
    "protocol.names.too_long": "!node_names_are_bounded",
    "controller.start.serve_forever": "&controller.links.serve_link controller.admin_server.serve"
    " protocol.transport.listen",
    "protocol.transport.listen": "&.handler &listen.refuse_browser",
    "controller.links.serve_link": "controller.opening.Openings.accepted _serve controller.opening.Openings.lost",
    "controller.manifest_transition.apply_hello": "&apply_hello.decide controller.ledger.Ledger.transition"
    " protocol.frames.decode_frame",
    "controller.manifest_transition.apply_hello.decide":
        "_judge controller.manifest_entries.welcome_positions controller.delivery.contacted",
    "controller.manifest_transition._judge": "header_stop_causes entry_stop_causes self_conflicts"
    " protocol.manifest.digest_verifies controller.manifest_entries.judge_entries controller.stop_holds.stop_writes"
    " !impostor_refused _still_proven !key_current_at_admission !first_binding_needs_empty_manifest !hello_newer_only !stop_admission"
    " !failed_scan_counts_attempt !withdraw_on_failed_scan !header_before_withdrawal !stop_records_every_cause"
    " !manifest_self_consistent",
    "controller.manifest_transition.header_stop_causes": "_bound_as",
    "controller.manifest_transition.entry_stop_causes": "_bound_as protocol.equality.same_assignment",
    "controller.manifest_transition._bound_as": "protocol.equality.same_binding",
    "controller.manifest_entries.welcome_positions": "!welcome_names_own_only",
    # -- P.7 steps 6-11 --
    "controller.manifest_entries.judge_entries": "_Entries.judge_records _Entries.judge_owners _Entries.judge_locks"
    " _Entries.judge_reports _Entries.judge_commands _Entries.judge_missing _Entries.judge_own_causes _Entries.apply"
    " controller.stop_holds.hold_writes !causes_before_apply",
    "controller.manifest_entries._Entries.judge_records": "controller.compat.judge _Entries.apply"
    " !owned_by_reporter !causes_before_apply",
    "controller.manifest_entries._Entries.judge_owners": "!owned_by_reporter*2",
    "controller.manifest_entries._Entries.judge_locks": "_Entries.judge_holder*2",
    "controller.manifest_entries._Entries.judge_holder": "!owned_by_reporter !other_root_is_copy"
    " !observation_beside_any_record",
    "controller.manifest_entries._Entries.judge_reports": "history_holds predecessor_holds ack_refusal_holds",
    "controller.manifest_entries._Entries.judge_commands": "!owned_by_reporter !settled_orphan_record_missing",
    "controller.manifest_entries._Entries.judge_missing": "!missing_check_own_only !missing_record_after_tuple"
    " !missing_record_holds",
    "controller.manifest_entries._Entries.judge_own_causes": "_Entries.judge_tuple _Entries.judge_result"
    " _Entries.judge_own_causes.judged &_Entries.judge_own_causes.judged",
    "controller.manifest_entries._Entries.judge_own_causes.judged": "!every_entry_cause",
    "controller.manifest_entries._Entries.judge_result": ".judged",
    "controller.manifest_entries._Entries.judge_tuple": "controller.completion.tuple_causes"
    " controller.compat.tuple_agrees !entry_agrees_with_launcher",
    "controller.manifest_entries._Entries.apply": "_settling_tuple controller.completion.commit_writes",
    "controller.manifest_entries._settling_tuple": "!live_vs_never_started",
    "controller.manifest_entries.history_holds": "_report_holds",
    "controller.manifest_entries.predecessor_holds": "_report_holds",
    "controller.manifest_entries._report_holds": "!owned_by_reporter",
    "controller.manifest_entries.ack_refusal_holds": "!owned_by_reporter",
    "controller.compat.judge": "_launcher_cause*2 _is_free !live_vs_completion_pending !first_tuple_final"
    " !readopt_pending_live !live_vs_never_started !unlisted_pair_holds",
    "controller.compat._launcher_cause": "!entry_agrees_with_launcher",
    "controller.compat._is_free": "!lock_read_by_holder",
    "controller.stop_holds.stop_writes": "!stop_terminal",
    "controller.stop_holds.hold_writes": "!holds_never_lift",
    # -- the controller: a worker's frames --
    "controller.links.receive": "_take",
    "controller.links._take": "_decoded _control controller.assignments.receive_frame*2"
    " protocol.ordering.Inbound.offer protocol.ordering.Inbound.next !dispose_refused_frames",
    "controller.links._decoded": "protocol.frames.decode_frame",
    "controller.links._control": "controller.delivery.retransmit",
    "controller.delivery.commit_contact.record": "contacted",
    "controller.delivery.commit_contact": "&commit_contact.record controller.ledger.Ledger.transition",
    "controller.delivery.record_contact": "commit_contact",
    "controller.assignments.receive_frame": "&receive_frame.stops &receive_frame.holds &receive_frame.duplicate"
    " &receive_frame.ordinary controller.classification.receive",
    "controller.classification.receive": "&receive.decide controller.ledger.Ledger.transition",
    "controller.classification.receive.decide": "classify .ordinary",
    "controller.classification.classify": "_decode*2 .stop_evidence*2 .contradictions*2 .duplicate"
    " controller.stop_holds.stop_writes*3 controller.stop_holds.hold_writes*2 !stop_admission"
    " !held_evidence_still_judged !hold_admission",
    "controller.classification._decode": "protocol.frames.decode_frame",
    "controller.assignments.receive_frame.stops": "_answers_binding",
    "controller.assignments._answers_binding": "protocol.equality.same_target",
    "controller.assignments.receive_frame.holds": "_REPORTS[1] _finished_holds controller.events.contradiction"
    " !owned_by_reporter",
    "controller.assignments._REPORTS[1]": "controller.manifest_entries.history_holds"
    " controller.manifest_entries.predecessor_holds controller.manifest_entries.ack_refusal_holds",
    "controller.assignments.receive_frame.duplicate": "controller.events.repeats protocol.equality.same_tuple",
    "controller.assignments._finished_holds": "controller.completion.tuple_causes !owned_by_reporter"
    " !tuple_validated !frame_agrees_with_launcher",
    "controller.completion.tuple_causes": "protocol.equality.same_tuple !tuple_validated*2 !final_not_below_buffered"
    " !first_tuple_final",
    "controller.events.contradiction": "protocol.equality.same_event !seq_gap_is_contradiction !nothing_above_final",
    # -- the controller: the welcome, dispatch and sends --
    "controller.links.admit": "welcome controller.manifest_transition.welcomed controller.assignments.resends_for"
    " controller.assignments.hand_out"
    " controller.commands.hand_out controller.assignments.dispatch controller.ledger.Ledger.read*2",
    "controller.assignments.dispatch": "_assign hand_out controller.ledger.Ledger.transition",
    "controller.assignments._assign": "!stop_admission !hold_admission !owner_check",
    "controller.ledger.Ledger.transition": "Ledger._locked*2 Ledger._commit*2 !ledger_atomic",
    "controller.ledger.Ledger._commit": ".decide Ledger._commit Ledger._journal*2 store.startup.set_position"
    " !tried_before_journal !no_credential_journalled !second_change_fatal",
    "controller.ledger.Ledger._journal": "Ledger._move_mark*2 !journal_first",
    "controller.ledger.Ledger._move_mark": "!mark_before_effect",
    "controller.ledger.Ledger.read": "Ledger._locked .look",
    "controller.assignments.resends_for": "_may_resend",
    "controller.assignments._may_resend": "_abort_bars superseded !resend_only_if_assignable",
    "controller.assignments._abort_bars": "!abort_bars_launch",
    "controller.assignments.superseded": "!epoch_check",
    "controller.assignments.hand_out": "&hand_out.queue controller.ledger.Ledger.read",
    "controller.assignments.hand_out.queue": "sendable &_still controller.delivery.send_numbered !send_revalidates",
    "controller.assignments._still": "sendable _abort_bars",
    "controller.assignments.sendable": "_may_resend superseded",
    "controller.delivery.send_numbered": "arm",
    "controller.delivery.arm": "&_interval protocol.clock.SystemClock.call_later",
    "controller.delivery.record_disconnect": "&record_disconnect.decide controller.ledger.Ledger.transition",
    "controller.delivery.record_disconnect.decide": "_dial_is_due contacted !refused_dials_are_bounded",
    "protocol.clock.SystemClock.call_later": "&.callback",
    "controller.delivery._interval": "retransmit",
    "controller.delivery.retransmit": "&retransmit.look controller.ledger.Ledger.read",
    "controller.delivery.retransmit.look": ".still !end_link_on_dead_frame",
    "controller.commands.hand_out": "&hand_out.queue controller.ledger.Ledger.read",
    "controller.commands.hand_out.queue": "_chosen _passes &_still controller.delivery.send_numbered"
    " !send_revalidates",
    "controller.commands._still": "_chosen _passes",
    "controller.commands._chosen": "controller.assignments.superseded !stop_admission !hold_admission"
    " !command_state_at_send",
    "controller.commands._passes": "controller.assignments.sendable",
    # -- the controller: the admin verbs --
    "controller.admin_server.serve": "&_connection",
    "controller.admin_server._connection": "Admin.handle",
    "controller.admin_server.Admin.handle": "Admin._authenticate Admin._verbs",
    "controller.admin_server.Admin._authenticate": "&Admin._authenticate.judged controller.ledger.Ledger.read"
    " Admin._tally",
    "controller.admin_server.Admin._authenticate.judged": "controller.credentials.judge !socket_needs_principal",
    "controller.admin_server.Admin._snapshot": "&Admin._snapshot.judged controller.ledger.Ledger.read",
    "controller.admin_server.Admin._snapshot.judged": "controller.authority.still_holds .look",
    "controller.admin_server.Admin._list": "Admin._asked Admin._snapshot controller.reads.page",
    "controller.admin_server.Admin._nodes": "Admin._asked Admin._snapshot controller.reads.nodes",
    "controller.admin_server.Admin._catalogue": "Admin._asked Admin._snapshot &controller.reads.catalogue",
    "controller.admin_server.Admin._asked": "Admin._authorize",
    "controller.credentials.judge": "_refused*5 controller.authority.standing controller.tokens.match",
    "controller.credentials._refused": "!one_credential",
    "controller.authority.still_holds": "standing !authority_at_commit",
    "controller.admin_server.Admin._authorize": "controller.policy.action_of controller.policy.allowed",
    "controller.admin_server.Admin._read": "controller.writes.refused Admin._tally",
    "controller.admin_server.Admin._tally": "controller.refusals.Refusals.tally",
    # -- the controller: counted refusals --
    "controller.refusals.Refusals.tally": "Refusals.write_counts Refusals._commit Refusals._arm",
    "controller.refusals.Refusals.write_counts": "Refusals._commit",
    "controller.refusals.Refusals._arm": "&Refusals._due protocol.clock.SystemClock.call_later",
    "controller.refusals.Refusals._due": "Refusals._arm Refusals.write_counts",
    "controller.refusals.Refusals._commit": "&Refusals._commit.decide controller.ledger.Ledger.transition",
    "controller.refusals.Refusals._commit.decide": "controller.audit.refusal_rows",
    "controller.admin_server.Admin._verbs": "Admin._write",
    "controller.admin_server.Admin._write": "Admin._written Admin.perform !authorized_is_performed",
    "controller.admin_server.Admin.perform": "Admin._effects Admin._bound",
    "controller.admin_server.Admin._effects": "Admin._register Admin._submit Admin._resume Admin._backup",
    "controller.admin_server.Admin._register": "&Admin._register.register Admin._commit controller.delivery.key_changed",
    "controller.admin_server.Admin._register.register": "_refuse_under_stop controller.enrolment.close_open"
    " !key_change_closes_tokens",
    "controller.admin_server._refuse_under_stop": "!stop_admission",
    "controller.admin_server.Admin._written": "Admin._authorize typed controller.writes.refused",
    "controller.admin_server.typed": "_request",
    "controller.admin_server._request": "protocol.names.too_long*3",
    "controller.writes.refused": "&refused.row controller.ledger.Ledger.transition",
    "controller.writes.refused.row": "controller.audit.refusal_rows",
    "controller.admin_server.Admin._commit": "&Admin._commit.decide controller.writes.commit",
    "controller.admin_server.Admin._commit.decide": "controller.writes.earlier .effect controller.audit.replay_rows"
    " controller.audit.acceptance_rows",
    "controller.writes.commit": "&commit.decide commit.decide"
    " controller.ledger.Ledger.transition*3 !judged_in_one_step",
    "controller.writes.commit.decide": "controller.authority.still_holds .judge controller.audit.refusal_rows",
    "controller.writes.earlier": "!request_bound_once !retry_same_principal",
    "controller.audit.acceptance_rows": "_row",
    "controller.audit.replay_rows": "_row",
    "controller.audit.refusal_rows": "_row",
    "controller.audit.backup_started": "_row",
    "controller.admin_server.Admin._backup": "&Admin._backup.begin controller.writes.commit",
    "controller.admin_server.Admin._backup.begin": "controller.writes.earlier controller.audit.replay_rows"
    " controller.audit.backup_started",
    "controller.audit._row": "audit_row !audit_with_write",
    "controller.audit.audit_row": "!journal_repeats_catalogue",
    "controller.admin_server.Admin._submit": "&Admin._submit.submit Admin._commit"
    " controller.assignments.dispatch",
    "controller.admin_server.Admin._submit.submit": "_refuse_under_stop !hold_admission !owner_check",
    "controller.admin_server.Admin._resume": "&Admin._resume.resume Admin._commit"
    " controller.assignments.hand_out",
    "controller.admin_server.Admin._resume.resume": "controller.assignments.resume_decision",
    "controller.assignments.resume_decision":
        "require_run !stop_admission !hold_admission !owner_check !resume_needs_verdict",
    "controller.admin_server.Admin._bound": "controller.commands.bind",
    "controller.commands.bind": "&bind.decide controller.writes.commit hand_out",
    "controller.commands.bind.decide": "_bind",
    "controller.commands._bind": "controller.writes.earlier protocol.equality.same_binding !id_bound_once"
    " controller.assignments.require_run !stop_admission !hold_admission !abort_needs_live_link"
    " !command_refused_offline"
    " controller.audit.replay_rows controller.audit.acceptance_rows",
    # -- the controller: the token writes --
    "controller.api._create_token": "controller.tokens.create",
    "controller.api._revoke_token": "controller.tokens.revoke",
    # -- the controller: the writes the API shares with the socket, and its node writes --
    "controller.api._perform": "controller.admin_server.Admin.perform",
    "controller.api._submit_asked": "_as_line",
    "controller.api._resume_asked": "_as_line",
    "controller.api._abort_asked": "_as_line",
    "controller.api._command_asked": "_as_line",
    "controller.api._as_line": "controller.admin_server.typed",
    "controller.api._issue_enrolment": "controller.enrolment.issue",
    "controller.api._revoke_node": "controller.enrolment.revoke",
    "controller.api._enrolment_asked": "controller.enrolment.shape",
    "controller.tokens.create": "&create.judge controller.writes.commit",
    "controller.tokens.create.judge": "controller.writes.earlier controller.audit.replay_rows"
    " controller.policy.grants*3 !no_wider_delegation mint row_of controller.audit.acceptance_rows",
    "controller.tokens.revoke": "&revoke.judge controller.writes.commit",
    "controller.tokens.revoke.judge": "controller.writes.earlier controller.audit.replay_rows"
    " controller.audit.acceptance_rows",
    # -- the controller's start over a version 1 catalogue --
    "controller.start.open_catalogue": "store.upgrading.inspect_upgrade &store.upgrading.check_migrated"
    " store.catalogue.migrate",
    "store.upgrading.check_migrated": "store.consistency.check_consistency",
    "store.upgrading.inspect_upgrade": "&inspect_upgrade.then store.consistency.inspect",
    "store.upgrading.inspect_upgrade.then": "judge",
    "store.upgrading.judge": "refused_causes",
    "store.upgrading.refused_causes": "!upgrade_needs_drain",
    # -- the protocol's own decisions --
    "protocol.equality.same_assignment": "_same",
    "protocol.equality.same_binding": "_same",
    "protocol.equality.same_target": "_same",
    "protocol.equality.same_tuple": "_same",
    "protocol.equality._same": "!record_equality",
    "protocol.equality.same_event": "!record_equality",
    "protocol.frames.decode_frame": "!codec_before_compare",
    "protocol.manifest.digest_verifies": "!manifest_digest_check",
    "protocol.manifest.record_digest": "!payload_digest_check",
    "protocol.ordering.Inbound.offer": "!link_order",
    "protocol.ordering.Inbound.next": "!link_order",
    # -- the worker: start, link and scan --
    "worker.start.main":
        "load_config check_directories sole_worker check_installation make_ready serve_forever identify join",
    "worker.start.identify": "sole_worker check_installation require_format worker.keys.registrable",
    "worker.start.require_format": "worker.records.WorkerRecords.require_format",
    "worker.records.WorkerRecords.require_format": "&WorkerRecords._require_format worker.serializer.Serializer.write",
    "worker.records.WorkerRecords._require_format": "protocol.upgrade.admit",
    "protocol.upgrade.admit": "judge",
    "protocol.upgrade.judge": "look",
    "protocol.upgrade.look": "!format_value_read",
    "worker.start.join": "sole_worker check_installation require_format worker.join.enrol",
    "worker.join.enrol":
        "worker.keys.new_candidate*2 _offer !dead_candidate_replaced worker.keys.promote",
    "worker.join._offer": "worker.link.SocketLink.open worker.link.SocketLink.enrol",
    "worker.link.SocketLink.enrol": "!token_withheld_on_mismatch",
    "worker.start.load_config": "protocol.names.too_long",
    "worker.start.check_directories": "protocol.private.problem",
    "worker.start.check_installation": "_identity*2",
    "worker.start._identity": "protocol.names.too_long",
    "worker.start.sole_worker": "!worker_locked",
    "worker.start.make_ready": "require_format",
    "worker.start.serve_forever": "make_ready &serve_forever.session worker.link.stay_linked"
    " worker.records.WorkerRecords.complete_from_authority worker.records.WorkerRecords.unfinish_begun"
    " &worker.launcher_client.LauncherClient.bind worker.commands.Commands.reissue worker.ingest.Ingestor.run"
    " worker.launch.Launches.run &worker.keys.promote",
    "worker.keys.promote": "!promote_only_proven",
    "worker.start.serve_forever.session": "worker.session.Session",
    "worker.link.stay_linked": "worker.scan.greet &stay_linked.dial .session SocketLink.serve &worker.session.Session.handle",
    "worker.link.stay_linked.dial": "SocketLink.open SocketLink.authenticate",
    "worker.link.SocketLink.open": "protocol.transport.dial",
    "worker.link.SocketLink.serve": ".handle SocketLink._read SocketLink._serve_call SocketLink._start_writer",
    "worker.scan.greet": "Scanner.hello",
    "worker.scan.Scanner.hello": "Scanner._scan",
    "worker.scan.Scanner._scan": ".bind worker.records.Scan.complete Scanner._until_stable Scanner._entries !failed_scan_header_only"
    " !oversize_evidence_kept Scanner._fitted",
    "worker.scan.Scanner._until_stable": "Scanner._read*2 !scan_until_stable",
    "worker.scan.Scanner._read": "Scanner._observe",
    "worker.scan.Scanner._observe": "!log_every_foreign_lock !evidence_logged_before_send",
    "worker.scan.Scanner._entries": "protocol.manifest.record_digest !orphan_command_entries",
    "worker.launcher_client.LauncherClient.bind": "LauncherClient._connect",
    "worker.launcher_client.LauncherClient._connect": "!run_root_binding",
    "worker.records.WorkerRecords.unfinish_begun": "&WorkerRecords._unfinish_begun worker.serializer.Serializer.write",
    "worker.serializer.Serializer.write": ".step",
    "worker.records.WorkerRecords._unfinish_begun": "!unfinished_is_final",
    "worker.records.superseded": "!epoch_check",
    # -- the worker: the controller's frames --
    "worker.session.Session.handle": "Session._welcome Session._numbered Session._link_acked Session._event_acked"
    " protocol.frames.decode_frame Session._superseded",
    "worker.session.Session._welcome": "Session._committed !welcome_catalogue_check !welcome_binding",
    "worker.session.Session._numbered": "Session._apply protocol.frames.decode_frame protocol.ordering.Inbound.offer"
    " protocol.ordering.Inbound.next",
    "worker.session.Session._apply": "Session._assigned Session._commanded",
    "worker.session.Session._assigned": "protocol.manifest.record_digest worker.records.WorkerRecords.accept"
    " !worker_refuses_live_predecessor",
    "worker.records.WorkerRecords.accept": "WorkerRecords._accept worker.serializer.Serializer.write",
    "worker.records.WorkerRecords._accept": "superseded protocol.equality.same_assignment"
    " WorkerRecords._store_authority WorkerRecords._stop_due",
    # the authority directory, of a worker that keeps one
    "worker.records.WorkerRecords._store_authority": "protocol.authority_dir.Held.assign worker.needs.Needs.bar",
    "protocol.authority_dir.Held.assign":
        "Held.fence Held.read Held.refusals Held.retirements protocol.equality.same_assignment !epoch_floor",
    "protocol.authority_dir.Held.fence": "Held.read Held.listed",
    "protocol.authority_dir.Held.read": "protocol.authority_dir.AuthorityDir.read",
    "protocol.authority_dir.Held.refusals": "Held.read Held.listed",
    "protocol.authority_dir.Held.listed": "Held._each",
    "protocol.authority_dir.Held.retirements": "Held.read Held._each",
    "protocol.authority_dir.Held._each": "Held._matching !unread_authority_bars",
    "protocol.authority_dir.Held._matching": "Held._listing",
    "protocol.authority_dir.Held._listing": "Held._names",
    "protocol.authority_dir.Held._names": "!listing_never_proves_absence",
    "protocol.authority_dir.AuthorityDir.read": "AuthorityDir.path_of AuthorityDir._read_at",
    "protocol.authority_dir.AuthorityDir._read_at": "AuthorityDir._file_at",
    "protocol.authority_dir.AuthorityDir._file_at": "!unread_permit_never_unconsumed !unread_authority_bars",
    "protocol.authority_dir.AuthorityDir.path_of": "!authority_outside_run",
    "protocol.authority_dir.AuthorityDir.locked": "!authority_lock",
    # a request for a start, of a worker that keeps one
    "worker.launch.Launches._ask": "worker.records.WorkerRecords.number_request",
    "worker.records.WorkerRecords.number_request":
        "WorkerRecords._number_request worker.serializer.Serializer.write",
    "worker.records.WorkerRecords._number_request":
        "protocol.authority_dir.AuthorityDir.locked protocol.authority_dir.Held.request",
    "protocol.authority_dir.Held.request":
        "Held.read Held.permit Held.bar Held.write !request_number",
    "protocol.authority_dir.Held.permit": "protocol.authority_dir.AuthorityDir.read !unread_permit_never_unconsumed",
    "protocol.authority_dir.Held.bar": "Held.retirements Held.refusals Held.fence",
    "protocol.authority_dir.Held.write": "protocol.authority_dir.AuthorityDir.read Held.permit",
    # a refusal, and the stops that are owed, of a worker that keeps one
    "worker.records.WorkerRecords.refuse": "WorkerRecords._refuse worker.serializer.Serializer.write",
    "worker.records.WorkerRecords._refuse":
        "protocol.authority_dir.AuthorityDir.locked protocol.authority_dir.Held.refuse WorkerRecords._revoke*2"
        " WorkerRecords._owe WorkerRecords._stop_due !refusal_one_write",
    "worker.records.WorkerRecords.retire": "WorkerRecords._retire worker.serializer.Serializer.write",
    "worker.records.WorkerRecords._retire":
        "protocol.authority_dir.AuthorityDir.locked protocol.authority_dir.Held.retire WorkerRecords._revoke*2"
        " WorkerRecords._owe WorkerRecords._stop_due worker.needs.Needs.retired !refusal_one_write",
    "worker.records.WorkerRecords._revoke": "protocol.authority_dir.Held.revoke",
    "worker.records.WorkerRecords.owed_stops": "&WorkerRecords._stops worker.serializer.Serializer.write",
    "worker.records.WorkerRecords._stops":
        "WorkerRecords._find_owed WorkerRecords._lower_owed WorkerRecords._owe WorkerRecords._revoke"
        " protocol.authority_dir.AuthorityDir.locked",
    "worker.records.WorkerRecords._find_owed":
        "protocol.authority_dir.AuthorityDir.locked protocol.authority_dir.Held.refused"
        " protocol.authority_dir.Held.followed protocol.authority_dir.Held.refusals WorkerRecords._owe_stored",
    "worker.records.WorkerRecords._owe_stored": "WorkerRecords._owe*2",
    # the records completed from the authority directory, of a worker that keeps one
    "worker.records.WorkerRecords.complete_from_authority":
        "&WorkerRecords._complete_from_authority worker.serializer.Serializer.write",
    "worker.records.Scan.complete": "&WorkerRecords._complete_from_authority worker.serializer.ScanTurn.write",
    "worker.records.WorkerRecords._complete_from_authority":
        "protocol.authority_dir.AuthorityDir.locked worker.needs.Needs.look WorkerRecords._complete_records"
        " WorkerRecords._take_up !authority_completes_records",
    "worker.records.WorkerRecords._complete_records":
        "WorkerRecords._command_logs WorkerRecords._answer_abort WorkerRecords._says_unreadable",
    "worker.records.WorkerRecords._answer_abort": "WorkerRecords._abort_proof",
    "worker.records.WorkerRecords._abort_proof":
        "protocol.authority_dir.AuthorityDir.locked protocol.authority_dir.Held.stored_refusals"
        " protocol.authority_dir.Held.permit",
    "worker.records.WorkerRecords._take_up":
        "WorkerRecords._owe_stored protocol.authority_dir.AuthorityDir.locked WorkerRecords._revoke",
    "worker.records.WorkerRecords.abort_proven": "WorkerRecords._abort_proof worker.serializer.Serializer.write",
    "worker.needs.Needs.bar": "!barred_acceptance_needs_file",
    "worker.needs.Needs.retired": "!need_ends",
    "worker.needs.Needs.look":
        "protocol.authority_dir.Held.survey protocol.authority_dir.Held.read protocol.authority_dir.Held.fence"
        " protocol.authority_dir.Held.permit protocol.authority_dir.Held.look Needs.retired !need_ends*2"
        " !needed_file_fails_scan",
    "protocol.authority_dir.Held.survey": "Held._listed_or*3 Held._read_or*2",
    "protocol.authority_dir.Held._listed_or": "Held._matching",
    "protocol.authority_dir.Held.stored_refusals": "Held.read Held._readable",
    "protocol.authority_dir.Held.look": "Held._matching",
    "worker.records.WorkerRecords._lower_owed":
        "protocol.authority_dir.AuthorityDir.locked protocol.authority_dir.Held.assignments",
    "protocol.authority_dir.Held.refuse": "Held._beside",
    "protocol.authority_dir.Held.retire": "Held._beside",
    "protocol.authority_dir.Held.revoke": "Held.permit Held.write",
    "protocol.authority_dir.Held.refused": "Held.read Held._matching Held._readable*2",
    "protocol.authority_dir.Held.assignments": "Held._readable",
    "protocol.authority_dir.Held.followed": "Held._matching*2 Held._readable",
    "protocol.authority_dir.Held._readable": "Held._matching",
    "worker.launch.Launches.send_stops":
        "worker.records.WorkerRecords.owed_stops Launches._stop &Launches._tell_again protocol.clock.SystemClock.call_later",
    "worker.launch.Launches._tell_again": "!stop_owed",
    "worker.session.Session._link_acked": "Session._arm",
    "worker.session.Session._event_acked": "Session._committed Session._arm",
    "worker.session.Session._committed": "Session._refuse_position !ack_range_check",
    "worker.session.Session._refuse_position": "!ack_refusal_reported",
    "worker.session.Session._arm": "Session._waiting &Session._interval protocol.clock.SystemClock.call_later",
    "worker.session.Session._waiting": "!event_ack_recovery",
    "worker.session.Session._interval": "Session._repeat",
    "worker.session.Session._repeat": "!event_ack_recovery",
    # -- the worker: commands, ingestion and launches --
    "worker.session.Session._commanded": "worker.commands.Commands.receive",
    "worker.commands.Commands.receive": "Commands._received",
    "worker.commands.Commands._received": "Commands._unlogged Commands._start Commands._proven"
    " protocol.equality.same_binding"
    " !unfinished_is_final",
    "worker.commands.Commands._unlogged": "Commands._start Commands._proven _negative worker.records.superseded"
    " !command_admission"
    " !durable_negative_answer",
    "worker.commands._negative": "!finished_record_answer",
    "worker.commands.Commands._start": "Commands._execute worker.records.WorkerRecords.refuse",
    "worker.commands.Commands._execute": "Commands._end Commands._apply Commands._proven",
    "worker.commands.Commands._proven": "worker.records.WorkerRecords.abort_proven",
    "worker.commands.Commands._end": "Commands._ask_end*2 !answer_from_evidence",
    "worker.commands.Commands._apply": "!answer_from_evidence",
    "worker.commands.Commands.reissue": "Commands._reissue !abort_reissued_at_start !reissue_every_start",
    "worker.commands.Commands._reissue": "Commands._ask_end",
    "worker.commands.Commands._ask_end": "!abort_request_retried",
    "worker.ingest.Ingestor.run": "Ingestor.ingest",
    "worker.ingest.Ingestor.ingest": "Ingestor._take_turns",
    "worker.ingest.Ingestor._take_turns": "Ingestor._turn",
    "worker.ingest.Ingestor._turn": "Ingestor._go_on Ingestor._take Ingestor._write_completion",
    "worker.ingest.Ingestor._take": "read_history Ingestor._lose Ingestor._accept Ingestor._complete",
    "worker.ingest.Ingestor._go_on": "Ingestor._buffer Ingestor._verify",
    "worker.ingest.Ingestor._verify": "Ingestor._lose Ingestor._accept",
    "worker.ingest.Ingestor._accept": "Ingestor._buffer",
    "worker.ingest.Ingestor._buffer": "Ingestor._complete",
    "worker.ingest.read_history": "_verification",
    "worker.ingest._verification": "_check_length*2 !mark_required !ingest_within_mark"
    " !prefix_verified_before_send",
    "worker.ingest._check_length": "!final_mark_equals_source",
    "worker.ingest.Ingestor._complete": "worker.completion.construct Ingestor._write_completion",
    "worker.ingest.Ingestor._write_completion": "worker.records.WorkerRecords.finish",
    "worker.records.WorkerRecords.finish": "WorkerRecords._complete worker.serializer.Serializer.write",
    "worker.records.WorkerRecords._complete": "WorkerRecords._move",
    "worker.records.WorkerRecords._move": "protocol.equality.same_tuple",
    "worker.completion.construct": "!never_started_tuple !completion_built_from_evidence",
    "worker.launch.Launches.run": "Launches.send_stops Launches.start_pending",
    "worker.launch.Launches.start_pending": "worker.records.superseded Launches._ask !no_start_without_frame",
    # -- the launcher --
    "launcher.server.main": "check_directories serve_forever launcher.launcher.Launcher.open",
    "launcher.server.check_directories": "protocol.private.problem",
    "launcher.server.serve_forever": "serve _poll_forever",
    "launcher.server.serve": "&_connection",
    "launcher.server._connection": "launcher.launcher.Launcher.handle",
    "launcher.server._poll_forever": "launcher.launcher.Launcher.poll",
    "launcher.launcher.Launcher.open": "Launcher._taken Launcher._reconcile Launcher._carry_stops !launcher_start_reconcile",
    "launcher.launcher.Launcher._taken": "Launcher._require_format*2",
    "launcher.launcher.Launcher._require_format": "protocol.upgrade.judge",
    "launcher.launcher.Launcher._reconcile": "Launcher._reconcile_run_root*2 !launcher_scoped",
    "launcher.launcher.Launcher._reconcile_run_root": "Launcher._settle_row Launcher._finish_begin",
    "launcher.launcher.Launcher._settle_row": "Launcher._observe_adopted",
    "launcher.launcher.Launcher._finish_begin": "Launcher._finish",
    "launcher.launcher.Launcher._finish": "Launcher._never_start",
    "launcher.launcher.Launcher.handle": "Launcher._handle*2 !launcher_probe_serialized",
    "launcher.launcher.Launcher.poll": "Launcher._observe Launcher._go_on Launcher._settle_consuming Launcher._carry_stops",
    "launcher.launcher.Launcher._carry_stops": "Launcher._take_up_stop Launcher._carry_stop",
    "launcher.launcher.Launcher._take_up_stop": "Launcher._finish Launcher._observe !unfinished_stop_goes_on",
    "launcher.launcher.Launcher._carry_stop": "Launcher._observe Launcher._stop",
    "launcher.launcher.Launcher._stop": "Launcher._kill Launcher._signal",
    "launcher.launcher.Launcher._kill": "Launcher._signal Launcher._send",
    "launcher.launcher.Launcher._handle":
        "Launcher._root Launcher._numbered Launcher._observe Launcher._start Launcher._end",
    # a numbered start (P.5.7, P.5.9), of a launcher that takes them
    "launcher.launcher.Launcher._numbered":
        "Launcher._require_current*3 Launcher._carry_out",
    "launcher.launcher.Launcher._carry_out": "Launcher._observe Launcher._arm Launcher._commit",
    "launcher.launcher.Launcher._require_current": "Launcher._while_current",
    "launcher.launcher.Launcher._while_current":
        "protocol.authority_dir.AuthorityDir.locked protocol.authority_dir.Held.permit !request_bound",
    "launcher.launcher.Launcher._arm": "Launcher._require_current Launcher._kill_lower Launcher._ready",
    "launcher.launcher.Launcher._go_on": "Launcher._ready Launcher._kill_lower",
    "launcher.launcher.Launcher._kill_lower": "Launcher._require_current Launcher._send Launcher._while_current",
    "launcher.launcher.Launcher._ready": "Launcher._require_current*2 Launcher._decide_never_started",
    "launcher.launcher.Launcher._commit":
        "Launcher._settle_consuming Launcher._while_current Launcher._end_failed protocol.authority_dir.Held.bar"
        " protocol.authority_dir.Held.write !spawn_checks_refusals !permit_consumed_once",
    "launcher.launcher.Launcher._settle_consuming": "Launcher._require_current Launcher._end_failed",
    "launcher.launcher.Launcher._end_failed": "Launcher._decide_never_started",
    "launcher.launcher.Launcher._root": "!run_root_binding",
    "launcher.launcher.Launcher._observe": "Launcher._child_exit Launcher._unmatched_exit Launcher._observe_adopted"
    " !unmatched_exit_ambiguous",
    "launcher.launcher.Launcher._child_exit": "!signal_proves_abort",
    "launcher.launcher.Launcher._end": "Launcher._never_start*2 Launcher._stop*2 Launcher._cancel_waiting"
    " !retry_keeps_command_id !abort_effect_per_id !unfinished_stop_goes_on",
    "launcher.launcher.Launcher._cancel_waiting": "Launcher._decide_never_started",
    "launcher.launcher.Launcher._signal": "Launcher._send",
    "launcher.launcher.Launcher._send": "!pidfd_signal",
    "launcher.launcher.Launcher._never_start": "Launcher._end_before_start",
    "launcher.launcher.Launcher._start": "Launcher._decide_never_started !starting_before_spawn",
    "launcher.launcher.Launcher._end_before_start": "Launcher._decide_never_started !probe_before_never_started",
    "launcher.launcher.Launcher._decide_never_started": "!lock_held_across_decision",
    # -- the opening of a link (PRD C.2), at both ends --
    "controller.links._serve": "controller.opening.hear accept_hello admit receive controller.delivery.end_link"
    " controller.opening.count*3 controller.opening.Openings.welcomed controller.service.take_data _deliver"
    " controller.delivery.record_contact controller.delivery.commit_contact"
    " controller.controller.of_current_connection protocol.frames.is_superseded controller.service.is_welcomed",
    # -- the connection of a frame (P.4.1), at both ends --
    "controller.controller.of_current_connection": "!current_connection_only",
    "protocol.frames.is_superseded": "!current_connection_only",
    "controller.service.is_welcomed": "controller.controller.of_current_connection",
    "worker.session.Session._superseded": "!current_connection_only protocol.frames.is_superseded",
    # -- the run service's frames (PRD E.1) --
    "controller.links.receive": "_take controller.service.take_text",
    "controller.service.take_text": "controller.assignments.receive_frame !service_changes_nothing"
    " controller.credit.Account.ended protocol.frames.is_superseded",
    # -- the run service's credit (PRD E.2) --
    "controller.service.take_data": "controller.service.is_welcomed controller.credit.Account.received",
    "controller.credit.Account.received": "Account._lend !credit_bounds_sender !credit_conserved",
    "controller.credit.Account.ended": "Account._end Account._lend",
    "controller.credit.Account._end": "Account._release !credit_freed_when_consumed",
    "controller.credit.Account._lend": "Account._grant_one !credit_reserved_per_call",
    "worker.link.SocketLink._read": "SocketLink._serve_call !service_passes_the_backlog protocol.frames.is_superseded",
    # -- the run service's calls: their deadlines, disposal and one ending (E.1, E.2) --
    "controller.links.accept_hello": "controller.delivery.record_disconnect controller.delivery.drop_link"
    " controller.manifest_transition.apply_hello &_call_overdue",
    "controller.links._call_overdue": "controller.delivery.end_link",
    "controller.calling.LinkCalls.open": "Call._arm",
    "controller.calling.Call._arm": "&Call._due protocol.clock.SystemClock.call_later",
    "controller.calling.Call._due": "Call._dispose !cancel_is_bounded !unsent_open_is_bounded",
    "controller.calling.Call.leave": "Call._dispose",
    "controller.calling.Call._dispose": "!abandoned_call_is_disposed",
    "controller.config.load_config": "!call_limit_covers_heartbeat",
    # -- the worker's reading for a call (E.2) --
    "worker.link.SocketLink._serve_call": "SocketLink.opener",
    "worker.link.SocketLink.opener": "worker.reading.Readers.serve",
    "worker.reading.Readers.serve": "_Reading.run",
    "worker.reading._Reading.run": "_Reading._send",
    "worker.reading._Reading._send": "_Reading._step*2",
    "worker.reading._Reading._step": "Pool.drop !disk_read_is_bounded",
    "worker.reading.Pool.drop": "!hung_read_keeps_its_thread",
    # -- the history reads (E.4) --
    "controller.history.Read.__call__": "Read._admit Read._answer Read._refuse controller.calling.Call.leave _leaving",
    "controller.history.Read._refuse": "controller.history.refuse",
    "controller.history.refuse": "!history_unavailable_is_said",
    "controller.history.Read._answer": "!last_byte_waits_for_end",
    "controller.history._leaving": "controller.calling.Call.leave",
    "controller.history.Read._admit":
        "&Read._admit.look controller.ledger.Ledger.read controller.calling.LinkCalls.open",
    "controller.history.Read._admit.look": "controller.authority.still_holds",
    "worker.history.File.head": "Run.open",
    "worker.history.File.check": "_again",
    "worker.history._again": "Run.open",
    "worker.history.Window._open": "_sized _line_start _offset _after",
    "worker.history._sized": "_latest _record _found",
    "worker.history._found": "Run.open",
    "worker.history._line_start": "_log_file",
    "worker.history.Window.read": "_log_file Window.check",
    "worker.history.Window.check": "_log_file",
    "worker.history._log_file": "_again",
    "worker.history._listing": "Run.open",
    "worker.history._page": "_latest _record",
    "worker.history._cost": "_latest _record",
    "worker.history._latest": "_numbered",
    "worker.history._numbered": "worker.confine.list_confined",
    "worker.history._record": "_content _last_epoch",
    "worker.history._last_epoch": "worker.confine.list_confined",
    "worker.history._content": "Run.open",
    "worker.history.Run.open": "worker.confine.open_confined",
    # the follower of a run's logs, at both ends
    "worker.following.Following._open": "worker.history._numbered worker.history._sized worker.history._line_start"
    " Following._placed Following._before",
    "worker.following.Following._placed":
        "worker.history._numbered worker.history._record worker.history._found",
    "worker.following.Following._before": "worker.history._found",
    "worker.following.Following.read": "Following._look",
    "worker.following.Following._look":
        "worker.history._numbered worker.history._record Following._frame Following._over",
    "worker.following.Following._frame": "worker.history.Run.open Following._cut",
    "worker.following.Following._over": "!log_end_is_proven",
    "controller.following.Follower.__init__": "Follower._look",
    "controller.following.Follower.next": "Follower._step controller.calling.Call.take",
    "controller.following.Follower.close": "controller.calling.Call.leave",
    "controller.following.Follower._step":
        "Follower._open Follower._over Follower._moved_on Follower._give_up Follower._wait",
    "controller.following.Follower._over": "Follower._moved_on Follower._give_up",
    "controller.following.Follower._moved_on": "Follower._look !late_error_is_for_its_epoch",
    "controller.following.Follower._open": "Follower._look Follower._say controller.calling.LinkCalls.open",
    "controller.following.Follower._give_up": "controller.calling.Call.leave",
    "controller.following.Follower._look":
        "&Follower._look.look controller.ledger.Ledger.read",
    "controller.following.Follower._look.look": "controller.authority.still_holds",
    # the log stream of the API
    "controller.streaming.LogStream.__call__":
        "controller.following.Follower controller.following.Follower.close controller.history.refuse"
        " _Token.judged _Stall _Stall.watch _Viewer.run",
    "controller.streaming._Token.judged": "_Token._look_later",
    "controller.streaming._Token._look_later": "&_Token._look protocol.clock.SystemClock.call_later",
    "controller.streaming._Token._look": "&_Token._look.look controller.ledger.Ledger.read _Token._look_later",
    "controller.streaming._Token._look.look": "controller.authority.still_holds",
    "controller.streaming._Viewer.run":
        "controller.following.Follower.next controller.following.Follower.verdict _Viewer._tell",
    "controller.streaming._Viewer._tell": "_cut !stream_resumes_exactly",
    "controller.following.Follower.verdict": "&Follower.verdict.look controller.ledger.Ledger.read",
    "controller.following.Follower.verdict.look": "controller.authority.still_holds",
    # the event stream of the API
    "controller.streaming.EventStream.__call__":
        "EventStream._admit controller.history.refuse _Token.judged _Stall _Stall.watch _Events.run",
    # the stall of a stream's viewer, which a timer of its own looks at
    "controller.streaming._Stall.watch": "_Stall._look_later",
    "controller.streaming._Stall._look_later": "&_Stall._look protocol.clock.SystemClock.call_later",
    "controller.streaming._Stall._look": "_Stall.noticed _Stall._stalled _Stall._look_later",
    "controller.streaming._Stall.noticed": "!stall_is_blocked_output",
    "controller.streaming.EventStream._admit": "&EventStream._admit.look controller.ledger.Ledger.read",
    "controller.streaming.EventStream._admit.look":
        "controller.authority.still_holds controller.assignments.require_run",
    "controller.streaming._Events.run": "_Events._read",
    "controller.streaming._Events._read": "&_Events._read.look controller.ledger.Ledger.read",
    "controller.streaming._Events._read.look": "controller.authority.still_holds",
    "worker.confine.open_confined": "_walk !path_confined",
    "worker.confine.list_confined": "!path_confined",
    # -- the one writer of each side (E.3) --
    "controller.links._deliver": "protocol.writer.Writer.run",
    "worker.link.SocketLink._start_writer": "SocketLink._write",
    "worker.link.SocketLink._write": "protocol.writer.Writer.run",
    "protocol.writer.Writer.run": "Writer.next",
    "protocol.writer.Writer.next": "!control_before_bulk !bulk_not_starved",
    "controller.calling.LinkCalls.urgent": "Call.hand !endings_do_not_queue",
    "worker.serving.ServedCalls.urgent": "ServedCall.turn ServedCalls._hand !endings_do_not_queue",
    "worker.serving.ServedCalls.turn": "ServedCall.turn ServedCalls._hand",
    "worker.serving.ServedCall.turn": "ServedCall.pop*2 !endings_do_not_queue",
    "worker.serving.ServedCall.ready": "!endings_do_not_queue",
    "worker.serving.ServedCall.take": "ServedCall.cancel",
    "worker.serving.ServedCall.cancel": "ServedCall._decide",
    "worker.serving.ServedCall._decide": "!call_ends_once",
    "controller.opening.Openings.accepted": "count",
    "controller.opening.count": "controller.refusals.Refusals.tally",
    "controller.opening.hear": "_stages count",
    "controller.opening._stages": "_staged*3 _judge _proves _send*4 controller.delivery.record_disconnect"
    " controller.ledger.Ledger.read*2 controller.enrolment.enrol",
    # -- enrolment (PRD C.4, C.5) --
    "controller.enrolment.enrol": "_offered_key &enrol.decide enrol.decide controller.ledger.Ledger.transition*3"
    " controller.delivery.key_changed !enrol_atomic",
    "controller.enrolment.enrol.decide": "_presented controller.enrolment.close_open controller.audit.replay_rows"
    " controller.audit.acceptance_rows !stop_admission !dead_key_stays_dead !key_change_closes_tokens",
    "controller.enrolment.issue": "&issue.judge controller.writes.commit",
    "controller.enrolment.issue.judge": "controller.writes.earlier controller.audit.replay_rows"
    " controller.enrolment.close_open controller.audit.acceptance_rows !stop_admission !one_open_token",
    "controller.enrolment.shape": "protocol.names.too_long",
    "controller.enrolment.revoke": "&revoke.judge controller.writes.commit controller.delivery.key_changed",
    "controller.enrolment.revoke.judge": "controller.writes.earlier controller.audit.replay_rows"
    " controller.enrolment.close_open controller.audit.acceptance_rows !key_change_closes_tokens",
    "controller.delivery.key_changed": "drop_link !key_change_ends_link",
    "controller.opening._staged": "_version_1_hello protocol.frames.fits_the_opening protocol.frames.decode_frame",
    "controller.opening._judge": "!impostor_refused",
    "protocol.frames.fits_the_opening": "!opening_always_fits",
    "protocol.transport.listen.refuse_browser": ".browser",
    "worker.link.SocketLink.authenticate": "SocketLink._opening*2 !mismatch_reaches_the_stop",
    "worker.link.SocketLink._opening": "protocol.frames.fits_the_opening protocol.frames.decode_frame",
    "worker.scan.Scanner._fitted": "!oversize_notice_is_fixed_size",
    "protocol.clock.ControllerTime.now": "!controller_time",
}

# the required entry points, each with the guards it has to reach: what the outside world drives
ENTRIES: dict[str, str] = {
    # a reading of the controller's time, which no process takes yet
    "protocol.clock.ControllerTime.now":
        "controller_time",
    # a command of the client
    "client.cli.main":
        "no_plaintext_off_loopback token_stays_with_context",
    # the controller process
    "controller.start.main":
        "abort_bars_launch abort_needs_live_link audit_with_write journal_repeats_catalogue authority_at_commit authorized_is_performed bulk_not_starved control_before_bulk causes_before_apply "
        "call_limit_covers_heartbeat classify_before_write unreadable_mark_refuses codec_before_compare command_refused_offline credit_bounds_sender credit_conserved credit_freed_when_consumed credit_reserved_per_call "
        "dead_key_stays_dead enrol_atomic key_change_closes_tokens key_change_ends_link "
        "command_state_at_send current_connection_only dispose_refused_frames hello_newer_only end_link_on_dead_frame "
        "entry_agrees_with_launcher epoch_check every_entry_cause failed_scan_counts_attempt final_not_below_buffered "
        "first_binding_needs_empty_manifest first_tuple_final frame_agrees_with_launcher header_before_withdrawal "
        "held_evidence_still_judged hold_admission holds_never_lift id_bound_once impostor_refused "
        "journal_lock judged_in_one_step key_current_at_admission ledger_atomic "
        "journal_first mark_before_effect no_credential_journalled second_change_fatal tried_before_journal "
        "crash_never_refuses offline_same_table predecessor_fits "
        "link_order live_vs_completion_pending live_vs_never_started lock_read_by_holder manifest_digest_check "
        "manifest_self_consistent missing_check_own_only missing_record_after_tuple missing_record_holds "
        "no_token_per_restart node_names_are_bounded nothing_above_final observation_beside_any_record offloopback_needs_node_key "
        "one_credential "
        "opening_always_fits other_root_is_copy "
        "owned_by_reporter owner_check private_directories "
        "readopt_pending_live record_equality refused_dials_are_bounded request_bound_once resend_only_if_assignable resume_needs_verdict retry_same_principal send_revalidates "
        "seq_gap_is_contradiction service_changes_nothing settled_orphan_record_missing socket_needs_principal stop_admission stop_records_every_cause stop_terminal "
        "tuple_validated unlisted_pair_holds unlisted_route_refused upgrade_needs_drain welcome_names_own_only "
        "withdraw_on_failed_scan",
    # a worker's connection
    "controller.links.serve_link":
        "abort_bars_launch causes_before_apply codec_before_compare command_state_at_send current_connection_only dispose_refused_frames credit_bounds_sender credit_conserved credit_freed_when_consumed credit_reserved_per_call "
        "dead_key_stays_dead enrol_atomic key_change_closes_tokens key_change_ends_link stop_admission "
        "hello_newer_only end_link_on_dead_frame entry_agrees_with_launcher epoch_check every_entry_cause "
        "failed_scan_counts_attempt final_not_below_buffered first_binding_needs_empty_manifest first_tuple_final "
        "frame_agrees_with_launcher header_before_withdrawal held_evidence_still_judged hold_admission "
        "holds_never_lift impostor_refused key_current_at_admission ledger_atomic link_order live_vs_completion_pending live_vs_never_started "
        "lock_read_by_holder manifest_digest_check manifest_self_consistent missing_check_own_only "
        "missing_record_after_tuple missing_record_holds nothing_above_final observation_beside_any_record "
        "opening_always_fits "
        "other_root_is_copy owned_by_reporter owner_check readopt_pending_live record_equality refused_dials_are_bounded "
        "resend_only_if_assignable send_revalidates seq_gap_is_contradiction service_changes_nothing settled_orphan_record_missing "
        "stop_admission stop_records_every_cause stop_terminal tuple_validated unlisted_pair_holds "
        "welcome_names_own_only withdraw_on_failed_scan",
    # an operator's request
    "controller.admin_server.Admin.handle":
        "abort_bars_launch abort_needs_live_link audit_with_write journal_repeats_catalogue authority_at_commit authorized_is_performed "
        "command_refused_offline command_state_at_send judged_in_one_step one_credential socket_needs_principal "
        "end_link_on_dead_frame key_change_closes_tokens key_change_ends_link "
        "epoch_check hold_admission id_bound_once ledger_atomic node_names_are_bounded owner_check record_equality "
        "request_bound_once resend_only_if_assignable retry_same_principal "
        "resume_needs_verdict send_revalidates stop_admission",
    # the reads, which the verb table holds as functions to run, one of them bound to its kind
    "controller.admin_server.Admin._list": "authority_at_commit",
    "controller.admin_server.Admin._nodes": "authority_at_commit",
    "controller.admin_server.Admin._catalogue": "authority_at_commit",
    # an operator's line that is refused before it is a request; `handle` declares what a request comes to
    "controller.admin_server.Admin._read":
        "audit_with_write journal_repeats_catalogue ledger_atomic",
    # the token writes, which the API alone offers
    "controller.api._create_token":
        "audit_with_write journal_repeats_catalogue authority_at_commit judged_in_one_step ledger_atomic no_wider_delegation request_bound_once"
        " retry_same_principal",
    "controller.api._revoke_token":
        "audit_with_write journal_repeats_catalogue authority_at_commit judged_in_one_step ledger_atomic request_bound_once retry_same_principal",
    # the writes the API shares with the socket: its shapes, and what performs them
    "controller.api._submit_asked": "node_names_are_bounded",
    "controller.api._resume_asked": "node_names_are_bounded",
    "controller.api._abort_asked": "node_names_are_bounded",
    "controller.api._command_asked": "node_names_are_bounded",
    "controller.api._perform":
        "abort_bars_launch abort_needs_live_link audit_with_write journal_repeats_catalogue authority_at_commit command_refused_offline "
        "command_state_at_send end_link_on_dead_frame epoch_check hold_admission id_bound_once judged_in_one_step "
        "ledger_atomic owner_check record_equality request_bound_once resend_only_if_assignable "
        "resume_needs_verdict retry_same_principal send_revalidates stop_admission",
    # the issue of an enrolment token, which the API alone offers, and its shape
    "controller.api._issue_enrolment":
        "audit_with_write journal_repeats_catalogue authority_at_commit judged_in_one_step ledger_atomic one_open_token request_bound_once retry_same_principal"
        " stop_admission",
    "controller.api._enrolment_asked":
        "node_names_are_bounded",
    # a node's revocation, which the API alone offers
    "controller.api._revoke_node":
        "audit_with_write journal_repeats_catalogue authority_at_commit judged_in_one_step key_change_closes_tokens key_change_ends_link ledger_atomic"
        " request_bound_once retry_same_principal",
    # the offline recovery of an admin token
    "controller.first_admin.recover":
        "audit_with_write journal_repeats_catalogue ledger_atomic",
    # a refusal that is counted: of a read, or of a line by a caller who presents a credential
    "controller.admin_server.Admin._tally":
        "audit_with_write journal_repeats_catalogue ledger_atomic",
    # the retransmission timer
    "controller.delivery._interval":
        "end_link_on_dead_frame",
    # the run service's calls, which no route makes yet: a call, its client leaving, and a controller's frame
    # a history read of the API, and the operations of a worker that answer it
    # a follower of a run's logs, which the log stream of the API makes, and the worker's body that answers it
    "controller.streaming.LogStream.__call__":
        "abandoned_call_is_disposed authority_at_commit cancel_is_bounded history_unavailable_is_said "
        "late_error_is_for_its_epoch stall_is_blocked_output stream_resumes_exactly unsent_open_is_bounded",
    "controller.streaming.EventStream.__call__":
        "authority_at_commit history_unavailable_is_said stall_is_blocked_output",
    "controller.following.Follower.verdict": "authority_at_commit",
    "controller.following.Follower.__init__": "authority_at_commit",
    "controller.following.Follower.next":
        "abandoned_call_is_disposed authority_at_commit cancel_is_bounded late_error_is_for_its_epoch "
        "unsent_open_is_bounded",
    "controller.following.Follower.close": "abandoned_call_is_disposed",
    "worker.following.Following._open": "path_confined",
    "worker.following.Following.read": "log_end_is_proven path_confined",
    "controller.history.Read.__call__":
        "abandoned_call_is_disposed authority_at_commit cancel_is_bounded history_unavailable_is_said "
        "last_byte_waits_for_end unsent_open_is_bounded",
    "worker.history.File.head": "path_confined",
    "worker.history.File.check": "path_confined",
    "worker.history._listing": "path_confined",
    "worker.history._page": "path_confined",
    "worker.history._cost": "path_confined",
    "worker.history.Window._open": "path_confined",
    "worker.history.Window.read": "path_confined",
    "worker.history.Window.check": "path_confined",
    "worker.serving.ServedCall.take": "call_ends_once",
    # what each side's writer takes the run service's frames from
    "controller.calling.LinkCalls.urgent": "endings_do_not_queue",
    "worker.serving.ServedCalls.urgent": "endings_do_not_queue",
    "worker.serving.ServedCalls.turn": "endings_do_not_queue",
    "worker.serving.ServedCall.ready": "endings_do_not_queue",
    # the worker process
    "worker.start.main":
        "abort_reissued_at_start abort_request_retried ack_range_check ack_refusal_reported answer_from_evidence "
        "codec_before_compare command_admission completion_built_from_evidence durable_negative_answer epoch_check "
        "event_ack_recovery evidence_logged_before_send failed_scan_header_only final_mark_equals_source "
        "finished_record_answer format_value_read ingest_within_mark link_order mismatch_reaches_the_stop log_every_foreign_lock mark_required "
        "never_started_tuple no_plaintext_off_loopback no_start_without_frame node_names_are_bounded opening_always_fits "
        "orphan_command_entries oversize_evidence_kept oversize_notice_is_fixed_size "
        "payload_digest_check private_directories promote_only_proven "
        "dead_candidate_replaced token_withheld_on_mismatch "
        "prefix_verified_before_send record_equality reissue_every_start run_root_binding scan_until_stable "
        "service_passes_the_backlog control_before_bulk bulk_not_starved "
        "disk_read_is_bounded hung_read_keeps_its_thread "
        "unfinished_is_final welcome_binding welcome_catalogue_check worker_locked worker_refuses_live_predecessor",
    # a dial
    "worker.scan.Scanner.hello":
        "authority_completes_records need_ends needed_file_fails_scan "
        "evidence_logged_before_send failed_scan_header_only log_every_foreign_lock orphan_command_entries "
        "oversize_evidence_kept oversize_notice_is_fixed_size payload_digest_check scan_until_stable",
    # a controller's frame
    "worker.session.Session.handle":
        "abort_request_retried ack_range_check ack_refusal_reported answer_from_evidence authority_outside_run "
        "barred_acceptance_needs_file "
        "codec_before_compare epoch_floor "
        "command_admission current_connection_only durable_negative_answer epoch_check event_ack_recovery finished_record_answer link_order "
        "payload_digest_check record_equality unfinished_is_final welcome_binding welcome_catalogue_check "
        "worker_refuses_live_predecessor",
    # a start with marked aborts
    "worker.commands.Commands.reissue":
        "abort_reissued_at_start abort_request_retried reissue_every_start",
    # ingestion
    "worker.ingest.Ingestor.run":
        "completion_built_from_evidence final_mark_equals_source ingest_within_mark mark_required never_started_tuple "
        "prefix_verified_before_send record_equality",
    # launches, and the stops that are owed
    "worker.launch.Launches.run":
        "authority_lock epoch_check listing_never_proves_absence no_start_without_frame request_number "
        "stop_owed unread_authority_bars unread_permit_never_unconsumed",
    # the installation's retirement at a worker, which no frame brings yet
    "worker.records.WorkerRecords.retire": "need_ends refusal_one_write",
    # the launcher process
    "launcher.server.main":
        "abort_effect_per_id format_value_read launcher_probe_serialized launcher_scoped launcher_start_reconcile "
        "lock_held_across_decision permit_consumed_once pidfd_signal private_directories probe_before_never_started request_bound "
        "retry_keeps_command_id run_root_binding signal_proves_abort spawn_checks_refusals starting_before_spawn "
        "unfinished_stop_goes_on unmatched_exit_ambiguous",
    # a launcher start
    "launcher.launcher.Launcher.open":
        "format_value_read launcher_scoped launcher_start_reconcile lock_held_across_decision probe_before_never_started "
        "unfinished_stop_goes_on",
    # a worker's request
    "launcher.launcher.Launcher.handle":
        "abort_effect_per_id launcher_probe_serialized lock_held_across_decision permit_consumed_once pidfd_signal "
        "probe_before_never_started request_bound retry_keeps_command_id run_root_binding signal_proves_abort "
        "spawn_checks_refusals starting_before_spawn unfinished_stop_goes_on unmatched_exit_ambiguous",
    # a look at the launcher's children
    "launcher.launcher.Launcher.poll":
        "request_bound signal_proves_abort unfinished_stop_goes_on unmatched_exit_ambiguous",
}

# -- the one transition a caller who was not authenticated reaches (B.7), in the module that has it --
COUNTED = "controller.refusals.Refusals._commit.decide"
# the one function it, or anything else of its module, may come to that writes, and what that writes
COUNTED_WRITES = ("controller.audit.audit_row", "audit_log")

# -- what writes the catalogue: each function that constructs a `Write`, and each that calls one --

# handed to `.transition(` by the one function that calls it
HANDED: dict[str, str] = {
    "controller.admin_server.Admin._copy.finish": "controller.admin_server.Admin._copy",
    "controller.assignments._assign": "controller.assignments.dispatch",
    "controller.classification.receive.decide": "controller.classification.receive",
    "controller.delivery.commit_contact.record": "controller.delivery.commit_contact",
    "controller.delivery.record_disconnect.decide": "controller.delivery.record_disconnect",
    "controller.enrolment.enrol.decide": "controller.enrolment.enrol",
    "controller.first_admin._commit.record": "controller.first_admin._commit",
    "controller.manifest_transition.apply_hello.decide": "controller.manifest_transition.apply_hello",
    "controller.manifest_transition.welcomed.decide": "controller.manifest_transition.welcomed",
    "controller.refusals.Refusals._commit.decide": "controller.refusals.Refusals._commit",
    "controller.start.recover_backups.record": "controller.start.recover_backups",
    "controller.writes.commit.decide": "controller.writes.commit",
    "controller.writes.refused.row": "controller.writes.refused",
}
# called only by the writers named
CALLERS: dict[str, str] = {
    "controller.classification.classify": "receive.decide",
    "controller.delivery.contacted": "commit_contact.record record_disconnect.decide"
    " controller.manifest_transition.apply_hello.decide",
    "controller.manifest_transition._judge": "apply_hello.decide",
    "controller.manifest_entries.judge_entries": "controller.manifest_transition._judge",
    "controller.manifest_entries._Entries.apply": "_Entries.judge_records judge_entries",
    "controller.manifest_entries._Entries.judge_records": "judge_entries",
    "controller.stop_holds.stop_writes": "controller.classification.classify controller.manifest_transition._judge",
    "controller.manifest_transition._manifest_size": "controller.manifest_transition._judge apply_hello.decide"
    " welcomed.decide",
    "controller.stop_holds.hold_writes": "controller.classification.classify"
    " controller.manifest_entries.judge_entries",
    "controller.completion.advertise_writes": "controller.manifest_entries._Entries.apply",
    "controller.completion.commit_writes": "controller.manifest_entries._Entries.apply"
    " controller.assignments._finished_writes",
    "controller.completion.reached_writes": "controller.events.commit_writes",
    "controller.completion._verdict": "commit_writes reached_writes",
    "controller.events.commit_writes": "controller.assignments.receive_frame.ordinary",
    "controller.assignments._finished_writes": "receive_frame.ordinary",
    "controller.assignments._result_writes": "receive_frame.ordinary",
    "controller.commands._bind": "controller.commands.bind.decide",
    "controller.assignments.resume_decision": "controller.admin_server.Admin._resume.resume",
    # the audit log's rows, backup's journal and a command's answer
    "controller.audit.audit_row": "_row",
    "controller.audit._row": "acceptance_rows replay_rows refusal_rows backup_started backup_finished",
    "controller.audit.binding_row": "acceptance_rows backup_started",
    "controller.audit.acceptance_rows": "controller.admin_server.Admin._commit.decide controller.commands._bind"
    " controller.tokens.create.judge controller.tokens.revoke.judge controller.first_admin._commit.record"
    " controller.enrolment.issue.judge controller.enrolment.enrol.decide controller.enrolment.revoke.judge",
    "controller.audit.replay_rows": "controller.admin_server.Admin._commit.decide"
    " controller.admin_server.Admin._backup.begin controller.commands._bind"
    " controller.tokens.create.judge controller.tokens.revoke.judge"
    " controller.enrolment.issue.judge controller.enrolment.enrol.decide controller.enrolment.revoke.judge",
    "controller.tokens.row_of": "create.judge controller.first_admin._commit.record",
    "controller.enrolment.close_open": "controller.admin_server.Admin._register.register"
    " controller.enrolment.issue.judge controller.enrolment.enrol.decide controller.enrolment.revoke.judge",
    "controller.audit.refusal_rows": "controller.writes.commit.decide controller.writes.refused.row"
    " controller.refusals.Refusals._commit.decide",
    "controller.audit.backup_started": "controller.admin_server.Admin._backup.begin",
    "controller.audit.backup_finished": "backups_unfinished controller.admin_server.Admin._copy.finish",
    "controller.audit.backups_unfinished": "controller.start.recover_backups.record",
    "controller.audit.answer_writes": "controller.assignments._result_writes"
    " controller.manifest_entries._Entries.apply",
}
# handed by the first function to the second as that keyword, which only writers there call
CALLBACKS: dict[str, tuple[str, str, str]] = {
    "controller.assignments.receive_frame.ordinary": (
        "controller.assignments.receive_frame", "controller.classification.receive", "ordinary",
    ),
    **{
        f"controller.{function}.{name}": (f"controller.{function}", f"controller.{receiver}", parameter)
        for function, name, receiver, parameter in (
            ("admin_server.Admin._commit", "decide", "writes.commit", "judge"),
            ("admin_server.Admin._backup", "begin", "writes.commit", "judge"),
            ("commands.bind", "decide", "writes.commit", "judge"),
            ("tokens.create", "judge", "writes.commit", "judge"),
            ("tokens.revoke", "judge", "writes.commit", "judge"),
            ("enrolment.issue", "judge", "writes.commit", "judge"),
            ("enrolment.revoke", "judge", "writes.commit", "judge"),
            ("admin_server.Admin._register", "register", "admin_server.Admin._commit", "effect"),
            ("admin_server.Admin._submit", "submit", "admin_server.Admin._commit", "effect"),
            ("admin_server.Admin._resume", "resume", "admin_server.Admin._commit", "effect"),
        )
    },
}
# an attribute of this class is one of any class that has its methods
INTERFACES = {"protocol.clock.Clock"}
# the fake engine stands for the engine, so no line of the package asks about these
ENGINE_GUARDS = {"source_before_identity"}
# the statements no `Write` holds: the ledger's own generation, and what runs before there is a ledger.
# They write no other table that their own source names; the start table's row 14 runs those of the
# journal's last entry, and it and `--init` write the position of the last entry a catalogue holds
OUTSIDE_THE_LEDGER = (
    LEDGER_COMMIT, "store.catalogue.create_catalogue", "store.catalogue.migrate", "store.startup.apply_entry",
    "store.startup.set_position", "store.from_b1._migrate.record")  # the last the upgrade's migration
# the statements that the upgrade of b1's catalogue puts into the journal: it runs none of them
JOURNAL_ONLY = ("store.from_b1.entry_of", "store.from_b1._inserts")
# those, what else could write past a transition, and the only functions that may name each. `.name` is an
# attribute of whatever holds it
ALONE: dict[str, str] = {
    LEDGER_COMMIT: "Ledger.transition Ledger._commit",  # the latter for a second change
    "controller.ledger.Ledger._abandon": "Ledger._commit",
    "controller.ledger._anything": "Ledger._commit Ledger._abandon",
    "controller.ledger.Ledger": "controller.start._serve controller.start._recover"
    " controller.start.<body>",  # the last in a type
    ".set_authorizer": "controller.ledger.Ledger.__init__ controller.ledger.Ledger._commit"
    " controller.ledger.Ledger._abandon",
    "._conn": "controller.ledger.View.execute controller.ledger.View.catalogue_id controller.ledger.View.generation"
    " controller.ledger.Ledger.read controller.ledger.Ledger.transition controller.ledger.Ledger._commit"
    " controller.ledger.Ledger._abandon",
    ".executescript": "",
    ".executemany": "",
    ".backup": "store.backup.backup controller.start._as_started",  # the latter of a private copy, into memory
    ".?": "",
    "store.catalogue.create_catalogue": "store.initialise._make_catalogue"
    " store.reading._made",
    "store.catalogue.migrate": "create_catalogue controller.start.open_catalogue store.from_b1._migrate",
    "store.catalogue.open_connection": "create_catalogue controller.start.open_catalogue"
    " controller.start.open_for_recovery store.backup.backup store.reading._fits"
    " controller.start._settle store.from_b1._finish store.from_b1._check_repeats",  # the latter on a private copy
    "controller.start.open_catalogue": "_start",
    # the latter two on a private copy
    "store.startup.apply_entry": "apply_last_entry store.reading._fits controller.start._as_started",
    "store.startup.set_position": "apply_entry store.initialise._make_catalogue store.reading._made"
    " controller.ledger.Ledger._commit store.from_b1._finish",
    "store.startup.apply_last_entry": "controller.start._settle",
}
# what runs a statement its own source does not show to be a read: a `Write`'s, a `View`'s (which SQLite
# holds to reads), the schema's, and a read put together or handed in
RUNS_UNSAID = {
    LEDGER_COMMIT, "controller.ledger.View.execute", "store.catalogue.create_catalogue", "store.catalogue.migrate",
    "store.catalogue._pragma", "store.catalogue._probe_writable", "store.listing.list_page",
    "store.startup.apply_entry", "store.startup.set_position", "store.from_b1._migrate.record",
}


# ---- the checks -------------------------------------------------------------------------------------


def module_of(scope: str, package: Package) -> str:
    parts = scope.removeprefix("&").split(".")
    return next(m for n in range(len(parts), 0, -1) if (m := ".".join(parts[:n])) in package.sources)


def spelled(caller: str, item: str, package: Package) -> str:
    """A table's name for a callee, in full."""
    if item.startswith("&"):
        return f"&{spelled(caller, item[1:], package)}"
    if item.startswith(".") or any(item.startswith(f"{module}.") for module in package.sources if "." in module):
        return item
    return f"{module_of(caller, package)}.{item}"


def declared_calls(package: Package) -> dict[tuple[str, str], int]:
    """(caller, callee) -> in how many places it calls it, or more."""
    found = {}
    for caller, listed in CALLS.items():
        for item in listed.split():
            if not item.startswith("!"):
                callee, _, times = item.partition("*")
                found[caller, spelled(caller, callee, package)] = int(times or 1)
    return found


def declared_asks() -> dict[tuple[str, str], int]:
    """(caller, guard) -> how many times it asks."""
    found = {}
    for caller, listed in CALLS.items():
        for item in listed.split():
            if item.startswith("!"):
                guard, _, times = item[1:].partition("*")
                found[caller, guard] = int(times or 1)
    return found


def call_problems(package: Package) -> list[str]:
    """What `CALLS` says and the source does not, and each ask of the seam `CALLS` does not say."""
    found = []
    for (caller, callee), listed in declared_calls(package).items():
        if (there := package.calls(caller, callee)) < listed:
            found.append(f"{caller} no longer calls {callee}" + f" in {listed} places but {there}" * bool(there))
    declared = declared_asks()
    asks = {(name, guard): times for name, one in package.functions.items() for guard, times in one.asks.items()}
    for caller, guard in sorted(set(declared) | set(asks)):
        there, listed = asks.get((caller, guard), 0), declared.get((caller, guard), 0)
        if there != listed:
            found.append(f"{caller} asks about {guard} {there} times, not {listed}")
    return found


def reached(package: Package, entry: str) -> set[str]:
    """The guards `entry` comes to along the declared calls the source still makes."""
    callees: dict[str, list[str]] = {}
    for caller, callee in declared_calls(package):
        if package.calls(caller, callee):
            callees.setdefault(caller, []).append(callee.removeprefix("&"))
    asks = declared_asks()
    seen, waiting = set(), [entry]
    while waiting:
        name = waiting.pop()
        if name not in seen:
            seen.add(name)
            waiting += callees.get(name, [])
    return {guard for caller, guard in asks if caller in seen and package.functions.get(caller, Function()).asks[guard]}


def reach_problems(package: Package) -> list[str]:
    found = []
    for entry, guards in ENTRIES.items():
        there = reached(package, entry)
        found += [f"{entry} no longer reaches {guard}" for guard in guards.split() if guard not in there]
    return found


def write_problems(package: Package) -> list[str]:
    """Each way a P.1 table could be written outside a ledger transition."""
    found = []
    for scope, table, held in package.statements:
        own = table == "catalogue_meta" and scope in OUTSIDE_THE_LEDGER
        if (table in CATALOGUE_TABLES or table == "?") and not held and not own and scope not in JOURNAL_ONLY:
            found.append(f"{scope} writes {table} outside a Write")
    declared = {*HANDED, *CALLERS, *CALLBACKS}
    for name, one in package.functions.items():
        if one.names_write and name not in declared:
            found.append(f"{name} constructs a Write and is declared no writer")
        if one.runs_unsaid and name not in RUNS_UNSAID:
            found.append(f"{name} runs a statement not shown to be a read")
    for writer, caller in HANDED.items():
        holder = package.functions.get(caller, Function())
        if not (package.calls(caller, writer) or package.calls(caller, f"&{writer}")):
            found.append(f"{caller} no longer calls {writer}")
        if writer not in holder.transition_refs:
            found.append(f"{caller} hands {writer} to no transition")
        elsewhere = package.who_calls(writer) - {caller}
        if writer in holder.other_refs:
            elsewhere.add(caller)
        found += [f"{other} calls {writer} outside a transition" for other in sorted(elsewhere)]
    for writer, callers in CALLERS.items():
        listed = {spelled(writer, caller, package) for caller in callers.split()}
        found += [f"{caller} no longer calls {writer}" for caller in sorted(listed) if not package.calls(caller, writer)]
        found += [f"{other} calls {writer} outside a transition" for other in sorted(package.who_calls(writer) - listed)]
    for writer, (holder, receiver, parameter) in CALLBACKS.items():
        keywords = package.functions.get(holder, Function()).keyword_refs
        if (receiver, parameter, writer) not in keywords:
            found.append(f"{holder} no longer calls {writer}")
        if package.functions.get(holder, Function()).refs[writer] > keywords[receiver, parameter, writer]:
            found.append(f"{holder} calls {writer} outside a transition")
        found += [f"{other} calls {writer} outside a transition"
                  for other in sorted(package.who_calls(writer) - {holder})]
        users = {name for name, one in package.functions.items()
                 if (name == receiver or name.startswith(f"{receiver}.")) and f".{parameter}" in one.refs}
        if not any(package.calls(user, f".{parameter}") for user in users):
            found.append(f"{receiver} no longer calls its {parameter}")
        found += [f"{user} calls {writer} outside a transition" for user in sorted(users - declared)]
    for callee, callers in ALONE.items():
        listed = {spelled(callee, caller, package) for caller in callers.split()}
        found += [f"{other} calls {callee} and may not" for other in sorted(package.who_calls(callee) - listed)]
    if LEDGER_COMMIT in package.functions.get(TRANSITION, Function()).unlocked_refs:
        found.append(f"{TRANSITION} calls {LEDGER_COMMIT} without the lock")
    return found


def counted_problems(package: Package) -> list[str]:
    """Each way the counted refusals' transition could write anything but audit rows of refusals."""
    module = COUNTED.partition(".Refusals.")[0]
    own = [name for name in package.functions if name.startswith(f"{module}.")]
    found = [f"{name} hands a transition {reference}" for name in own
             for reference in sorted(package.functions[name].transition_refs)
             if reference in package.functions and reference != COUNTED]
    seen: set[str] = set()
    waiting = list(own)
    while waiting:  # everything the module so much as names, the ledger's own writes apart
        name = waiting.pop()
        if name in seen or name.startswith("controller.ledger."):
            continue
        seen.add(name)
        waiting += [full for reference in package.functions[name].refs
                    if (full := package.defined_as(reference.removeprefix("&"))) in package.functions]
    writer, table = COUNTED_WRITES
    found += [f"{name} constructs a Write" for name in sorted(seen) if package.functions[name].names_write
              and name != writer]
    found += [f"{scope} writes {written}" for scope, written, _ in package.statements
              if scope in seen and (scope, written) != COUNTED_WRITES]
    if writer not in seen or (writer, table) not in {(scope, written) for scope, written, _ in package.statements}:
        found.append(f"{COUNTED} no longer comes to {writer}")
    return found


@functools.cache
def whole_package() -> Package:
    return Package(package_sources())


@pytest.fixture(scope="module")
def package() -> Package:
    return whole_package()


def test_each_declared_call_is_there_and_each_guard_asked_is_declared(package: Package) -> None:
    assert call_problems(package) == []


def test_each_entry_point_reaches_its_guards(package: Package) -> None:
    assert reach_problems(package) == []


def test_each_writer_of_a_catalogue_table_is_called_only_from_a_transition(package: Package) -> None:
    assert write_problems(package) == []


def test_the_transition_without_a_principal_writes_counted_refusal_rows_alone(package: Package) -> None:
    assert counted_problems(package) == []


@pytest.mark.parametrize(
    "before, after, reported",
    [
        pytest.param(
            "        def decide(view: View) -> Decision:\n",
            "        def decide(view: View) -> Decision:\n            Write('DELETE FROM holds')\n",
            "controller.refusals.Refusals._commit.decide writes holds",
            id="a_write_of_its_own",
        ),
        pytest.param(
            "                for one in counted\n",
            "                for one in counted if audit.binding_row(one.request, state='final', outcome=1, generation=1)\n",
            "controller.audit.binding_row writes request_bindings",
            id="a_request_binding",
        ),
        pytest.param(
            "        ledger.transition(decide)\n",
            "        ledger.transition(decide)\n        ledger.transition(audit.backups_unfinished)\n",
            "controller.refusals.Refusals._commit hands a transition controller.audit.backups_unfinished",
            id="a_second_transition",
        ),
    ],
)
def test_a_write_planted_in_the_counted_transition_is_rejected(
    package: Package, before: str, after: str, reported: str
) -> None:
    source = package.sources["controller.refusals"]
    assert source.count(before) == 1
    assert reported in counted_problems(package.changed("controller.refusals", source.replace(before, after)))


def test_every_guard_is_required_of_an_entry_point(package: Package) -> None:
    required = {guard for guards in ENTRIES.values() for guard in guards.split()}
    assert required == {guard for _, guard in declared_asks()} == set(GUARDS) - ENGINE_GUARDS
    assert not ENGINE_GUARDS & {guard for one in package.functions.values() for guard in one.asks}


def test_every_declared_caller_is_reached_from_an_entry_point(package: Package) -> None:
    calls = declared_calls(package)
    seen: set[str] = set()
    waiting = list(ENTRIES)
    while waiting:
        name = waiting.pop()
        if name not in seen:
            seen.add(name)
            waiting += [callee.removeprefix("&") for caller, callee in calls if caller == name]
    assert sorted(set(CALLS) - seen) == []


def test_every_declared_writer_leads_to_a_transition(package: Package) -> None:
    """The callers of a writer are writers themselves, and none only of each other."""
    led = {*HANDED, *CALLBACKS}
    while more := {writer for writer, callers in CALLERS.items() if writer not in led
                   and {spelled(writer, caller, package) for caller in callers.split()} <= led}:
        led |= more
    assert sorted(set(CALLERS) - led) == []


# ---- the planted removals ------------------------------------------------------------------------------


def planted(package: Package, scope: str, change) -> Package:
    """The package with `change` made to the nodes of `scope` in a copy of its module, which alone is
    read again. `change` returns how much it changed."""
    module = module_of(scope, package)
    tree = ast.parse(package.sources[module])
    resolver = Resolver(tree, module)
    assert change(resolver, resolver.own(scope)), "nothing was planted"
    copy = package.changed(module, ast.unparse(tree))
    assert [name for name in copy.read if copy.read[name] is not package.read[name]] == [module]
    return copy


def referring(package: Package, resolver: Resolver, scope: str, callee: str) -> list[ast.AST]:
    """The nodes of `scope` that name `callee`, or the table it is a column of."""
    named = callee.removeprefix("&").partition("[")[0]
    return [node for node in resolver.own(scope)
            if (ref := resolver.reference(node, scope)) is not None and package.names(ref, named)]


def without_call(package: Package, scope: str, callee: str) -> Package:
    """`scope` no longer names `callee`."""
    def change(resolver: Resolver, nodes: list[ast.AST]) -> int:
        calls = referring(package, resolver, scope, callee)
        for node in calls:
            setattr(node, "id" if isinstance(node, ast.Name) else "attr", REMOVED)
        return len(calls)

    return planted(package, scope, change)


def uncall(resolver: Resolver, call: ast.Call, arguments: bool = True) -> None:
    """Put the callee of `call`, and its arguments with it, still evaluated, where the call was."""
    left: ast.expr = call.func
    if arguments:
        left = ast.Tuple([call.func, *call.args, *(keyword.value for keyword in call.keywords)], ast.Load())
    parent = resolver.parents[call]
    for name, value in ast.iter_fields(parent):
        if value is call:
            setattr(parent, name, left)
        elif isinstance(value, list):
            value[:] = [left if one is call else one for one in value]
    resolver.parents[left] = parent
    resolver.parents.update((child, left) for child in ast.iter_child_nodes(left))


@functools.cache
def parsed(module: str, source: str) -> Resolver:
    return Resolver(ast.parse(source), module)


def ways(package: Package, resolver: Resolver, scope: str, callee: str) -> list[list[ast.Call]]:
    """The calls of each way of `scope` to `callee`: of those that hand it on, for an `&` callee."""
    return [calls for node in referring(package, resolver, scope, callee)
            for called, calls in resolver.calls_of(node, scope) if called.startswith("&") or not callee.startswith("&")]


def calls_on_the_way(package: Package, scope: str, callee: str) -> int:
    """How many calls the longest way from the name of `callee` takes to be a call of it."""
    module = module_of(scope, package)
    resolver = parsed(module, package.sources[module])
    return max(map(len, ways(package, resolver, scope, callee)))


def with_name_only(
    package: Package, scope: str, callee: str, which: int, arguments: bool, place: slice = slice(None)
) -> Package:
    """`scope` names `callee` as before, but on each way to a call of it (or those of `place`) the call
    numbered `which` (or the last) is not made: its own callee stands there instead, with or without its
    arguments."""
    def change(resolver: Resolver, nodes: list[ast.AST]) -> int:
        cut = {id(call): call for calls in ways(package, resolver, scope, callee)[place]
               for call in [calls[min(which, len(calls) - 1)]]}
        for call in cut.values():
            uncall(resolver, call, arguments)
        return len(cut)

    return planted(package, scope, change)


def without_asking(package: Package, scope: str, guard: str, which: int) -> Package:
    """The guard's id and the seam's function are still there, and the one is not called with the other."""
    def change(resolver: Resolver, nodes: list[ast.AST]) -> int:
        asks = [node for node in nodes for one in asked(node) if one.value == guard]
        uncall(resolver, asks[which])
        return 1

    return planted(package, scope, change)


def without_ask(package: Package, scope: str, guard: str, which: int) -> Package:
    def change(resolver: Resolver, nodes: list[ast.AST]) -> int:
        asks = [one for node in nodes for one in asked(node) if one.value == guard]
        asks[which].value = REMOVED
        return 1

    return planted(package, scope, change)


def without_transition(package: Package, scope: str, writer: str) -> Package:
    def change(resolver: Resolver, nodes: list[ast.AST]) -> int:
        handing = [
            node for node in nodes
            if isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "transition"
            and any(resolver.reference(one, scope) == writer for arg in node.args for one in own_nodes(arg))
        ]
        for node in handing:
            node.func.attr = REMOVED
        return len(handing)

    return planted(package, scope, change)


def required_calls() -> list:
    """Every declared call, the writers' among them, as (caller, callee)."""
    sources = whole_package()
    found = list(declared_calls(sources))
    found += [(caller, writer) for writer, caller in HANDED.items()]
    found += [(spelled(writer, caller, sources), writer)
              for writer, callers in CALLERS.items() for caller in callers.split()]
    found += [(holder, writer) for writer, (holder, _, _) in CALLBACKS.items()]
    return [pytest.param(caller, callee, id=f"{caller}>{callee}") for caller, callee in sorted(set(found))]


def calls_to_cut() -> list:
    """Each required call with each call on the way to it. A table's entry has none: it is called where
    the table is read."""
    found = []
    for param in required_calls():
        caller, callee = param.values
        found += [pytest.param(caller, callee, which, id=f"{param.id}-{which}")
                  for which in range(calls_on_the_way(whole_package(), caller, callee))]
    return found


@pytest.mark.parametrize("caller, callee", required_calls())
def test_a_removed_call_is_reported(package: Package, caller: str, callee: str) -> None:
    copy = without_call(package, caller, callee)
    assert f"{caller} no longer calls {callee}" in call_problems(copy) + write_problems(copy)


def check_a_callee_only_named(package: Package, caller: str, callee: str, which: int) -> None:
    """One call on the way to `callee` planted as its name only, with its arguments and without them."""
    for arguments in (True, False):
        copy = with_name_only(package, caller, callee, which, arguments)
        assert f"{caller} no longer calls {callee}" in call_problems(copy) + write_problems(copy)


@pytest.mark.parametrize(
    "caller, callee, times, place",
    [pytest.param(caller, callee, times, place, id=f"{caller}>{callee}-{place}")
     for (caller, callee), times in declared_calls(whole_package()).items() if times > 1 for place in range(times)],
)
def test_a_call_removed_in_one_place_is_reported(
    package: Package, caller: str, callee: str, times: int, place: int
) -> None:
    copy = with_name_only(package, caller, callee, 0, True, slice(place, place + 1))
    assert f"{caller} no longer calls {callee} in {times} places but {times - 1}" in call_problems(copy)


def test_only_a_table_entry_is_called_elsewhere(package: Package) -> None:
    cut = {param.values[:2] for param in calls_to_cut()}
    entries = {param.values[0] for param in required_calls() if param.values not in cut}
    assert entries == {
        "controller.admin_server.Admin._verbs", "controller.admin_server.Admin._effects",
        "controller.assignments._REPORTS[1]",
    }


def test_what_a_callback_is_handed_to_is_declared(package: Package) -> None:
    """A call on the way to a declared one goes to a function outside the package, or is declared too."""
    found = []
    # `HANDED` says of its callers that they call the ledger's transition
    declared = {*declared_calls(package), *((one, "controller.ledger.Ledger.transition") for one in HANDED.values())}
    for param in required_calls():
        caller, callee = param.values
        resolver = parsed(module_of(caller, package), package.sources[module_of(caller, package)])
        for node in referring(package, resolver, caller, callee):
            for call in (one for _, calls in resolver.calls_of(node, caller) for one in calls):
                receiver = resolver.reference(call.func, caller)
                local = isinstance(call.func, ast.Name) and str(receiver).startswith(".")  # `partial`, a parameter
                own = str(receiver).rpartition(".")[2] == caller.rpartition(".")[2]  # what it wraps, of the same name
                if call.func is node or receiver is None or local or own:
                    continue
                named = {name for name in package.functions if package.names(receiver, name)}
                if named and not any((caller, name) in declared for name in named):
                    found.append(f"{caller} hands {callee} to {receiver}")
    assert found == []


def test_a_verb_looked_up_and_not_run_is_reported(package: Package) -> None:
    source = package.sources["controller.admin_server"]
    ran = "await self._verbs[verb](arguments, principal)"
    assert source.count(ran) == 1
    entry = "controller.admin_server.Admin.handle"
    for left in ("self._verbs[verb]", "(self._verbs[verb], arguments)", "dict(self._verbs, verb=arguments)"):
        copy = package.changed("controller.admin_server", source.replace(ran, left))
        assert call_problems(copy) == [f"{entry} no longer calls controller.admin_server.Admin._verbs"]
        # the judgement of the credential, and the count of its refusal, come before any verb is looked up
        before = {
            "audit_with_write", "journal_repeats_catalogue", "ledger_atomic", "one_credential", "socket_needs_principal",
        }
        lost = {f"{entry} no longer reaches {guard}" for guard in set(ENTRIES[entry].split()) - before}
        assert lost <= set(reach_problems(copy))


@pytest.mark.parametrize("writer", sorted(HANDED))
def test_a_removed_transition_is_reported(package: Package, writer: str) -> None:
    caller = HANDED[writer]
    assert f"{caller} hands {writer} to no transition" in write_problems(without_transition(package, caller, writer))


def test_a_receiver_that_drops_its_callback_is_reported(package: Package) -> None:
    for _, receiver, parameter in CALLBACKS.values():
        copy = without_call(package, f"{receiver}.decide", f".{parameter}")
        assert f"{receiver} no longer calls its {parameter}" in write_problems(copy)


def test_an_entry_point_cut_off_from_a_guard_is_reported(package: Package) -> None:
    copy = without_call(package, "controller.assignments.dispatch", "controller.assignments._assign")
    # `submit` comes to it on its own way, a worker's link only through the dispatch
    assert reach_problems(copy) == ["controller.links.serve_link no longer reaches owner_check"]
    # the identity is judged at the `connect` and at the `hello`, so both ways are cut
    copy = without_call(package, "controller.links._serve", "controller.links.accept_hello")
    copy = without_call(copy, "controller.opening._stages", "controller.opening._judge")
    assert "controller.links.serve_link no longer reaches impostor_refused" in reach_problems(copy)


def appended(package: Package, module: str, code: str) -> Package:
    return package.changed(module, f"{package.sources[module]}\n\n{code}\n")


@pytest.mark.parametrize(
    "module, code, reported",
    [
        pytest.param(
            "controller.events",
            "def sneak(view, run):\n    return completion.reached_writes(view, run, 1, 1)",
            "controller.events.sneak calls controller.completion.reached_writes outside a transition",
            id="a_writer_called_outside",
        ),
        pytest.param(
            "controller.commands",
            "def sneak(view, controller):\n    return _bind(view, controller, 'c', 'r', 'k', '{}')",
            "controller.commands.sneak calls controller.commands._bind outside a transition",
            id="a_transition_function_called_directly",
        ),
        pytest.param(
            "controller.delivery",
            "def sneak(conn):\n    conn.execute('DELETE FROM holds')",
            "controller.delivery.sneak writes holds outside a Write",
            id="a_statement_of_its_own",
        ),
        pytest.param(
            "store.listing",
            "def sneak(conn, table):\n    conn.execute(f'UPDATE {table} SET run_id = 1')",
            "store.listing.sneak writes ? outside a Write",
            id="a_statement_of_an_unsaid_table",
        ),
        pytest.param(
            "controller.delivery",
            "def sneak():\n    return Write('DELETE FROM holds')",
            "controller.delivery.sneak constructs a Write and is declared no writer",
            id="an_undeclared_writer",
        ),
        pytest.param(
            "controller.start",
            "def sneak(conn):\n    store.migrate(conn)",
            "controller.start.sneak calls store.catalogue.migrate and may not",
            id="a_migration_beside_the_ledger",
        ),
        pytest.param(
            "controller.links",
            "def sneak(ledger, decide):\n    return ledger._commit(decide)",
            "controller.links.sneak calls controller.ledger.Ledger._commit and may not",
            id="the_ledgers_commit_called_by_another",
        ),
        pytest.param(
            "controller.links",
            "def sneak(ledger, decide):\n    return getattr(ledger, '_commit')(decide)",
            "controller.links.sneak calls controller.ledger.Ledger._commit and may not",
            id="the_ledgers_commit_looked_up",
        ),
        pytest.param(
            "controller.ledger",
            "class Sneak(Ledger):\n    def write(self, decide):\n        return self._commit(decide)",
            "controller.ledger.Sneak.write calls controller.ledger.Ledger._commit and may not",
            id="the_ledgers_commit_inherited",
        ),
        pytest.param(
            "controller.ledger",
            "def sneak(ledger):\n    ledger._conn.set_authorizer(_anything)",
            "controller.ledger.sneak calls controller.ledger._anything and may not",
            id="the_ledgers_connection_opened_to_writes",
        ),
        pytest.param(
            "controller.links",
            "def sneak(ledger):\n    return ledger._conn",
            "controller.links.sneak calls ._conn and may not",
            id="the_ledgers_connection_taken",
        ),
        pytest.param(
            "controller.links",
            "from ralphd.dist.controller.ledger import Ledger as Other\n\ndef sneak(conn):\n    return Other(conn)",
            "controller.links.sneak calls controller.ledger.Ledger and may not",
            id="a_second_ledger",
        ),
        pytest.param(
            "controller.admin_server",
            "def sneak(catalogue):\n    return store.open_connection(catalogue)",
            "controller.admin_server.sneak calls store.catalogue.open_connection and may not",
            id="a_connection_of_its_own",
        ),
        pytest.param(
            "controller.links",
            "from ralphd.dist.controller.manifest_entries import hold_writes\n\n"
            "def sneak(view):\n    return hold_writes(view, [])",
            "controller.links.sneak calls controller.stop_holds.hold_writes outside a transition",
            id="a_writer_taken_from_a_module_that_imports_it",
        ),
        pytest.param(
            "controller.links",
            "if True:\n    def sneak(view):\n        return commands._bind(view)",
            "controller.links.sneak calls controller.commands._bind outside a transition",
            id="a_definition_under_a_condition",
        ),
        pytest.param(
            "controller.links",
            "def f(view):\n    class Sneak:\n        def write(self):\n            return commands._bind(view)",
            "controller.links.f.Sneak.write calls controller.commands._bind outside a transition",
            id="a_class_in_a_function",
        ),
        pytest.param(
            "controller.links",
            "def sneak(view):\n    return commands._bind(view)\n\ndef sneak(view):\n    return None",
            "controller.links.sneak calls controller.commands._bind outside a transition",
            id="a_name_defined_twice",
        ),
        pytest.param(
            "controller.delivery",
            "def sneak(sql):\n    make = Write\n    return make(sql)",
            "controller.delivery.sneak constructs a Write and is declared no writer",
            id="an_undeclared_writer_by_another_name",
        ),
        pytest.param(
            "store.listing",
            "def sneak(conn):\n    conn.execute('UPDATE main.\"holds\" SET cause = 1')",
            "store.listing.sneak writes holds outside a Write",
            id="a_statement_naming_the_schema",
        ),
        pytest.param(
            "store.listing",
            "def sneak(conn, table):\n    conn.execute('UPDATE ' + table + ' SET run_id = 1')",
            "store.listing.sneak runs a statement not shown to be a read",
            id="a_statement_put_together",
        ),
        pytest.param(
            "store.listing",
            "def sneak(conn):\n    run = conn.execute\n    run('DROP TABLE ' + 'holds')",
            "store.listing.sneak runs a statement not shown to be a read",
            id="a_statement_run_by_another_name",
        ),
    ],
)
def test_a_planted_write_outside_a_transition_is_reported(
    package: Package, module: str, code: str, reported: str
) -> None:
    assert reported in write_problems(appended(package, module, code))


COMMITS = "controller.ledger.Ledger.{} calls controller.ledger.Ledger._commit "


@pytest.mark.parametrize(
    "module, before, after, reported",
    [
        pytest.param(
            "controller.ledger",
            "        with self._locked():\n            return look(View(self._conn, self._reading()))",
            "        self._commit(look)\n        with self._locked():\n            return look(View(self._conn, self._reading()))",
            COMMITS.format("read") + "and may not",
            id="a_commit_from_a_read",
        ),
        pytest.param(
            "controller.ledger",
            "        with self._locked():\n            return look(View(self._conn, self._reading()))",
            "        with self._locked():\n            self._commit(look)\n            return look(View(self._conn, self._reading()))",
            COMMITS.format("read") + "and may not",
            id="a_commit_from_a_read_under_the_lock",
        ),
        pytest.param(
            "controller.ledger",
            "        decision = decide(View(self._conn, self._reading()))\n",
            "        decision = decide(View(self._conn, self._reading()))\n        self._commit(decide)\n",
            COMMITS.format("transition") + "without the lock",
            id="a_commit_before_the_lock",
        ),
        pytest.param(
            "controller.ledger",
            "                return self._commit(decide)\n",
            "                commit = self._commit\n            return commit(decide)\n",
            COMMITS.format("transition") + "without the lock",
            id="a_commit_after_the_lock",
        ),
        pytest.param(
            "controller.ledger",
            "                    generation += 1\n",
            "                    generation += 1\n                    conn.execute('DELETE FROM holds')\n",
            "controller.ledger.Ledger._commit writes holds outside a Write",
            id="another_table_written_by_the_ledger",
        ),
        pytest.param(
            "controller.delivery",
            "    ledger.transition(decide)\n",
            "    ledger.transition(lambda view, made=decide(None): made)\n    ledger.transition(decide)\n",
            "controller.delivery.record_disconnect calls controller.delivery.record_disconnect.decide"
            " outside a transition",
            id="a_transition_function_called_on_the_way_to_one",
        ),
        pytest.param(
            "controller.delivery",
            "    ledger.transition(decide)\n",
            "    ledger.transition(decide(None))\n    ledger.transition(decide)\n",
            "controller.delivery.record_disconnect calls controller.delivery.record_disconnect.decide"
            " outside a transition",
            id="a_transition_function_called_as_the_argument",
        ),
        pytest.param(
            "controller.assignments",
            "        ordinary=ordinary",
            "        ordinary=ordinary if ordinary(None, None) else ordinary",
            "controller.assignments.receive_frame calls controller.assignments.receive_frame.ordinary"
            " outside a transition",
            id="a_callback_called_by_its_holder",
        ),
    ],
)
def test_a_write_planted_beside_the_declared_ones_is_reported(
    package: Package, module: str, before: str, after: str, reported: str
) -> None:
    source = package.sources[module]
    assert source.count(before) == 1
    assert reported in write_problems(package.changed(module, source.replace(before, after)))


def test_a_planted_ask_no_table_names_is_reported(package: Package) -> None:
    copy = appended(package, "controller.delivery", "def sneak():\n    return seam.enabled('stop_admission')")
    assert call_problems(copy) == ["controller.delivery.sneak asks about stop_admission 1 times, not 0"]


# ---- this wave's five checks (PRD G.2) -----------------------------------------------------------------
#
# Table writers (`write_problems` above, over the five new tables too), principals (the tables of
# `test_dist_structure_principals`), the policy table, the way to a1's admission and Decision 1's imports.

# ---- the new tables ------------------------------------------------------------------------------------


def test_each_new_table_is_a_catalogue_table_that_only_declared_writers_write(package: Package) -> None:
    writers = {*HANDED, *CALLERS, *CALLBACKS}
    for table in schema2.TABLES:
        found = [(scope, held) for scope, written, held in package.statements if written == table]
        assert table in CATALOGUE_TABLES and found, table
        assert [scope for scope, held in found if not held or scope not in writers] == [], table


@pytest.mark.parametrize("table", schema2.TABLES)
def test_a_planted_write_of_a_new_table_is_reported(package: Package, table: str) -> None:
    copy = appended(package, "controller.reads", f"def sneak(conn):\n    conn.execute('DELETE FROM {table}')")
    assert f"controller.reads.sneak writes {table} outside a Write" in write_problems(copy)


# ---- principals ----------------------------------------------------------------------------------------


def test_every_write_transition_takes_a_principal_but_d1s_named_exceptions(package: Package) -> None:
    from tests.component.distributed.test_dist_structure_principals import principal_problems

    assert principal_problems(package) == []


def test_a_planted_transition_with_no_principal_is_reported(package: Package) -> None:
    from tests.component.distributed.test_dist_structure_principals import principal_problems

    copy = appended(package, "controller.delivery", "def sneak(ledger, decide):\n    ledger.transition(decide)")
    assert principal_problems(copy) == [
        "controller.delivery.sneak commits a transition and is not said to have a principal"
    ]


# ---- every route and verb is in the policy table -------------------------------------------------------

API, ADMIN = "controller.api", "controller.admin_server"
# what adds a route to an application beside the one loop over `ROUTES`
_ADDS_A_ROUTE = frozenset({"add_route", "add_api_route", "add_websocket_route", "add_api_websocket_route",
                           "include_router", "mount"})
_DECORATES_A_ROUTE = frozenset({"get", "post", "put", "patch", "delete", "route", "api_route", "websocket"})


def _done(action: object) -> bool:
    return action in policy.ACTIONS and action not in policy.RESERVED


def _stored(tree: ast.Module, name: str) -> list[ast.AST]:
    """What is assigned or added to a name, or to an attribute of that name."""
    found = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                of = target.value if isinstance(target, ast.Subscript) else target
                if getattr(of, "id", getattr(of, "attr", None)) == name:
                    found.append(node.value)
    return found


def read_routes(source: str) -> tuple[dict[str, object], list[str]]:
    """`ROUTES` as the source writes it: ``METHOD path`` -> action, a route of `kinds` once for each."""
    tree = ast.parse(source)
    constants = {node.targets[0].id: node.value.value for node in tree.body
                 if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
                 and isinstance(node.value, ast.Constant)}
    tables = _stored(tree, "ROUTES")
    if len(tables) != 1 or not isinstance(tables[0], ast.Tuple):
        return {}, [f"{API}.ROUTES is not one tuple written out"]
    found: dict[str, object] = {}
    problems = []
    for row in tables[0].elts:
        if not (isinstance(row, ast.Call) and getattr(row.func, "id", None) == "Route" and len(row.args) >= 3):
            problems.append(f"{API}.ROUTES holds {ast.unparse(row)}, which is no route written out")
            continue
        method, path, action = (
            constants.get(one.id) if isinstance(one, ast.Name) else getattr(one, "value", None)
            for one in row.args[:3]
        )
        kinds = any(one.arg == "kinds" and getattr(one.value, "value", None) is True for one in row.keywords)
        for kind in policy.KINDS if kinds else (None,):
            name = f"{method} {path.replace('{kind:any}', kind) if kind else path}"
            found[name] = kind or action
    return found, problems


def read_verbs(source: str) -> tuple[list[str], list[str]]:
    """The verbs of the admin socket's table of what it dispatches."""
    tree = ast.parse(source)
    tables = _stored(tree, "_verbs")
    changed = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
               and getattr(node.func, "attr", None) in ("update", "setdefault", "__setitem__")
               and getattr(node.func.value, "attr", None) == "_verbs"]
    if (len(tables) != 1 or changed or not isinstance(tables[0], ast.Dict)
            or not all(isinstance(key, ast.Constant) for key in tables[0].keys)):
        return [], [f"{ADMIN}: the verbs are not one table written out"]
    return [key.value for key in tables[0].keys], []


def policy_problems(package: Package) -> list[str]:
    """Each route and verb, as the source writes them, that has no action in the policy table, and each
    route served beside the table."""
    routes, found = read_routes(package.sources[API])
    verbs, unread = read_verbs(package.sources[ADMIN])
    found += unread
    found += [f"{API}: {name} names no action of the policy" for name, action in routes.items() if not _done(action)]
    for verb in verbs:
        asked = policy.KINDS if verb == "command" else (policy.VERB_ACTIONS.get(verb),)
        if not all(map(_done, asked)):
            found.append(f"{ADMIN}: the verb {verb} names no action of the policy")
    served = []
    for module, source in package.sources.items():
        if not module.startswith("controller."):
            continue
        tree = ast.parse(source)
        found += [f"{module} changes {name}, another module's table"
                  for name, owner in (("ROUTES", API), ("_verbs", ADMIN)) if module != owner and _stored(tree, name)]
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                attr = getattr(node.func, "attr", None)
                of = getattr(getattr(node.func, "value", None), "attr", None)
                if attr in _ADDS_A_ROUTE or (of == "routes" and attr in ("append", "insert", "extend")):
                    served.append(module)
                if getattr(node.func, "attr", getattr(node.func, "id", None)) == "create_app" and (
                        len(node.args) > 1 or node.keywords):
                    found.append(f"{module} serves routes that are not ROUTES")
            elif isinstance(node, _DEFS):
                found += [f"{module}.{node.name} is a route ROUTES does not hold" for one in node.decorator_list
                          if isinstance(one, ast.Call) and getattr(one.func, "attr", None) in _DECORATES_A_ROUTE]
    if served != [API]:  # the one `append` of `create_app`
        found.append(f"routes are added in {sorted(served)}, not by create_app alone")
    return found


def test_every_route_and_verb_is_in_the_policy_table(package: Package) -> None:
    needs.require_websockets()
    from ralphd.dist.controller import admin_server, api

    assert policy_problems(package) == []
    # the reading sees every route and verb the running code dispatches
    assert read_routes(package.sources[API])[0] == api.dispatched()
    assert sorted(read_verbs(package.sources[ADMIN])[0]) == sorted(admin_server.dispatched())


_FIRST_ROUTE = '    Route(READ, "/healthz", "healthz", _healthz),\n'


@pytest.mark.parametrize("module, before, after, reported", [
    pytest.param(
        API, _FIRST_ROUTE, _FIRST_ROUTE + '    Route(READ, "/planted", "planted", _healthz),\n',
        f"{API}: GET /planted names no action of the policy", id="a_route_of_no_action",
    ),
    pytest.param(
        API, _FIRST_ROUTE, _FIRST_ROUTE + '    Route("DELETE", "/planted", "delete", _healthz),\n',
        f"{API}: DELETE /planted names no action of the policy", id="a_route_of_the_reserved_action",
    ),
    pytest.param(
        API, "        app.router.routes.append(served)\n",
        "        app.router.routes.append(served)\n    app.add_api_route('/planted', _healthz)\n",
        f"routes are added in ['{API}', '{API}'], not by create_app alone", id="a_route_beside_the_table",
    ),
    pytest.param(
        ADMIN, '            "runs": functools', '            "purge": self._write,\n            "runs": functools',
        f"{ADMIN}: the verb purge names no action of the policy", id="a_verb_of_no_action",
    ),
    pytest.param(
        ADMIN, "        # what performs each action", "        self._verbs['purge'] = self._write\n        # what performs",
        f"{ADMIN}: the verbs are not one table written out", id="a_verb_added_to_the_table",
    ),
    pytest.param(
        "controller.start", "def check_actions() -> None:\n",
        "def check_actions() -> None:\n    api.ROUTES = ()\n",
        "controller.start changes ROUTES, another module's table", id="the_routes_changed_elsewhere",
    ),
])
def test_a_planted_route_or_verb_without_a_policy_row_is_reported(
    package: Package, module: str, before: str, after: str, reported: str
) -> None:
    source = package.sources[module]
    assert source.count(before) == 1
    assert reported in policy_problems(package.changed(module, source.replace(before, after)))


# ---- no path but C.2's opening reaches a1's admission --------------------------------------------------

# what admits a worker's link, back to the listener: each is named by these alone
ADMISSION: dict[str, set[str]] = {
    "controller.manifest_transition.apply_hello": {"controller.links.accept_hello"},
    "controller.manifest_transition.welcomed": {"controller.links.admit"},
    "controller.links.accept_hello": {"controller.links._serve"},
    "controller.links.admit": {"controller.links._serve"},
    "controller.links._serve": {"controller.links.serve_link"},
    "controller.links.serve_link": {"controller.start.serve_forever"},
    "controller.opening.hear": {"controller.links._serve"},
    "controller.opening._stages": {"controller.opening.hear"},
}
NODE_LINK = "controller.controller.NodeLink"  # its annotations name it; only the admission makes one


def _function_of(source: str, name: str) -> ast.AsyncFunctionDef | None:
    return next((node for node in ast.parse(source).body
                 if isinstance(node, ast.AsyncFunctionDef) and node.name == name), None)


def _given_by(function: ast.AsyncFunctionDef | None, taken_by: str | None) -> bool:
    """Whether the function's own statements take a value from the opening, `await` of `taken_by`, first in a
    ``try`` whose every handler returns, then return when it is ``None``, before anything uses it: and, for
    ``_serve``, that what `accept_hello` is given is that value."""
    if function is None:
        return False
    body = function.body
    for at, statement in enumerate(body):
        if isinstance(statement, ast.Try):
            break
    else:
        return False
    first, after = statement.body[0], body[at + 1:]
    if not (isinstance(first, ast.Assign) and isinstance(first.value, ast.Await)
            and isinstance(first.value.value, ast.Call) and ast.unparse(first.value.value.func) == taken_by
            and isinstance(first.targets[0], ast.Name)):
        return False
    name = first.targets[0].id
    if not all(isinstance(handler.body[-1], ast.Return) for handler in statement.handlers):
        return False
    refused = statement.body[1] if len(statement.body) > 1 else after[0] if after else None
    return (isinstance(refused, ast.If) and ast.unparse(refused.test) == f"{name} is None"
            and isinstance(refused.body[-1], ast.Return))


def _admits_what_the_opening_gave(source: str) -> bool:
    function = _function_of(source, "_serve")
    if not _given_by(function, "opening.hear"):
        return False
    assert function is not None
    at = next(i for i, one in enumerate(function.body) if isinstance(one, ast.Try))
    message = function.body[at].body[0].targets[0].id
    admissions = [node for node in ast.walk(function)
                  if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "accept_hello"]
    if len(admissions) != 1:
        return False
    for statement in function.body[at + 2:]:  # after the `try` and the `if`, up to the admission
        if admissions[0] in ast.walk(statement):
            given = admissions[0].args
            return len(given) == 4 and getattr(given[2], "id", None) == message
        if any(isinstance(node, ast.Name) and node.id == message and isinstance(node.ctx, ast.Store)
               for node in ast.walk(statement)):
            return False
    return False


def admission_problems(package: Package) -> list[str]:
    """Each way to a1's admission that does not come through the opening of C.2."""
    found = []
    for callee, callers in ADMISSION.items():
        found += [f"{other} reaches {callee}, past the opening" for other in sorted(package.who_calls(callee) - callers)]
        found += [f"{caller} no longer calls {callee}" for caller in sorted(callers)
                  if not (package.calls(caller, callee) or package.calls(caller, f"&{callee}"))]
    found += [f"{name} makes a node's link, past the opening" for name in sorted(package.functions)
              if package.calls(name, NODE_LINK) and name != "controller.links.accept_hello"]
    if not _admits_what_the_opening_gave(package.sources["controller.links"]):
        found.append("controller.links._serve admits a message that the opening did not give")
    if not _given_by(_function_of(package.sources["controller.opening"], "hear"), "_stages"):
        found.append("controller.opening.hear gives a message before the stages are passed")
    return found


def test_no_path_but_the_opening_reaches_a1s_admission(package: Package) -> None:
    assert admission_problems(package) == []


@pytest.mark.parametrize("code, reported", [
    pytest.param(
        "def sneak(controller, ledger, message, connection):\n"
        "    return links.accept_hello(controller, ledger, message, connection)",
        "controller.service.sneak reaches controller.links.accept_hello, past the opening", id="an_admission",
    ),
    pytest.param(
        "def sneak(ledger, message):\n    return manifest_transition.apply_hello(ledger, message, None, 0)",
        "controller.service.sneak reaches controller.manifest_transition.apply_hello, past the opening",
        id="a_hello_applied",
    ),
    pytest.param(
        "def sneak(controller, ledger, connection):\n    return getattr(links, '_serve')(controller, ledger)",
        "controller.service.sneak reaches controller.links._serve, past the opening", id="looked_up_by_name",
    ),
    pytest.param(
        "def sneak(controller, node):\n    controller.links[node] = NodeLink(1, eligible=True, installation=manifests.NODES[node])",
        "controller.service.sneak makes a node's link, past the opening", id="a_link_of_its_own",
    ),
])
def test_a_planted_way_past_the_opening_is_reported(package: Package, code: str, reported: str) -> None:
    imports_ = (
        "from ralphd.dist.controller import links, manifest_transition\n"
        "from ralphd.dist.controller.controller import NodeLink\n\n"
    )
    assert reported in admission_problems(appended(package, "controller.service", imports_ + code))


_HEARD = "message = await opening.hear(controller, ledger, connection, watch, deadline)\n"
_NONE_HEARD = "    if message is None:\n        return\n    admission, link = accept_hello("
_NOT_GIVEN = "controller.links._serve admits a message that the opening did not give"


@pytest.mark.parametrize("module, before, after, reported", [
    pytest.param(
        "controller.links", _HEARD, "message = await transport.recv_text(connection)\n", _NOT_GIVEN,
        id="a_hello_that_was_not_opened",
    ),
    pytest.param(
        "controller.links", _NONE_HEARD, "    admission, link = accept_hello(", _NOT_GIVEN,
        id="a_refusal_not_heeded",
    ),
    pytest.param(
        "controller.links", "    admission, link = accept_hello(",
        "    message = await transport.recv_text(connection)\n    admission, link = accept_hello(", _NOT_GIVEN,
        id="another_message_in_its_place",
    ),
    pytest.param(
        "controller.links", "            message = await transport.recv_text(connection)\n",
        "            message = await transport.recv_text(connection)\n"
        "            accept_hello(controller, ledger, message, connection)\n",
        _NOT_GIVEN, id="a_second_admission_of_a_later_frame",
    ),
    pytest.param(
        "controller.opening", "        if proceeded is None:\n", "        if proceeded == 0:\n",
        "controller.opening.hear gives a message before the stages are passed", id="stages_not_heeded",
    ),
])
def test_a_planted_hole_in_the_opening_is_reported(
    package: Package, module: str, before: str, after: str, reported: str
) -> None:
    source = package.sources[module]
    assert source.count(before) == 1
    assert reported in admission_problems(package.changed(module, source.replace(before, after)))


# ---- fastapi, uvicorn and cryptography stay where Decision 1 puts them ---------------------------------


def import_problems(package: Package) -> list[str]:
    """Each import under `dist` of a module Decision 1 puts elsewhere, by the rule the unit layer states."""
    found = []
    for module, source in package.sources.items():
        full = f"{PACKAGE}.{module}".removesuffix(".__init__")
        for _, target, top in _imports(ast.parse(source), full, SOURCE / f"{module}.py"):
            allowed = THIRD_PARTY_ALLOWED.get(top)
            if allowed and not any(full == one or full.startswith(f"{one}.") for one in allowed):
                found.append(f"{module} imports {target}, which Decision 1 puts elsewhere")
    return found


def test_fastapi_uvicorn_and_cryptography_stay_where_decision_1_puts_them(package: Package) -> None:
    assert {"fastapi", "uvicorn", "cryptography"} <= set(THIRD_PARTY_ALLOWED)
    assert import_problems(package) == []


@pytest.mark.parametrize("module, line, target", [
    ("worker.link", "import fastapi", "fastapi"),
    ("protocol.frames", "def sneak():\n    import uvicorn", "uvicorn"),
    ("client.cli", "from cryptography.hazmat import primitives", "cryptography.hazmat"),
    ("launcher.server", "import importlib\nimportlib.import_module('cryptography')", "cryptography"),
])
def test_a_planted_import_out_of_its_place_is_reported(
    package: Package, module: str, line: str, target: str
) -> None:
    reported = f"{module} imports {target}, which Decision 1 puts elsewhere"
    assert import_problems(appended(package, module, line)) == [reported]
