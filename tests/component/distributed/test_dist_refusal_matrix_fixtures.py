"""The delivery milestone the refusal matrix rests on (PRD D.3 rows 11 to 38).

`deliveries` records what reaches the controller and the worker, and a matrix module imports it. It also
has the oracle J5 judge each delivery to the controller (`Judging`): what the matrix delivers commits
the causes `ralphd.testing.distfake.causes` requires of it and no other. The tests here hold each row's test to naming its evidence (`ralphd.testing.distfake.arrivals`) before it
asserts the refusal, by reading the matrix modules' source.

That reading follows every path through a test, its helpers and dispatched cases included, from one
delivery to the next. Each path calls `assert_delivered` and asserts after it, and what was delivered
last is named before

- any assertion between that delivery and its naming, whatever it says: a precondition is asserted
  before the delivery it is one of. Only that the delivery was taken may be asserted at once (`taken`);
- any assertion of what a receiver returned for it;
- any assertion that names a hold, a stop, a class or a refusal, also when another delivery or no
  naming follows it (an absence compared with ``[]`` is then a precondition).

No path may use ``pytest.raises``: its block delivers what is refused and asserts the refusal at once,
so a test catches the exception, names the evidence and then asserts what it caught.
"""

from __future__ import annotations

import ast
import asyncio
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist import admin
from ralphd.dist.controller import (
    admin_server,
    assignments,
    classification,
    links,
    manifest_transition,
)
from ralphd.dist.protocol import causes, codec, frames, seam
from ralphd.dist.worker import session
from ralphd.testing.distfake import arrivals
from ralphd.testing.distfake.causes import Causes
from ralphd.testing.distfake.observer import Catalogue, Durable, Observer
from tests.component.distributed.test_dist_links import Wire, assigned, changed, decoded

pytestmark = pytest.mark.component

# every way a message reaches the controller (the first four) or the worker: (owner, name, position of the
# message)
RECEIVERS = (
    (links, "accept_hello", 2),
    (links, "receive", 4),
    (manifest_transition, "apply_hello", 1),
    (assignments, "receive_frame", 4),
    (admin_server.Admin, "handle", 1),
    (session.Session, "handle", 1),
)


class Judging:
    """J5 over every delivery one test makes to its controller, whichever of its receivers it is handed to.

    The catalogue is read before and after each, so what the test commits by itself in between is
    nobody's delivery. `found` keeps what J5 names, but for a delivery made with a guard disabled, which
    is followed and not judged.
    """

    def __init__(self, catalogue: Path) -> None:
        self.catalogue = catalogue
        self.found: list[str] = []
        self.judged = 0
        self.causes = Causes(Catalogue())
        self.tap: list[dict[str, object]] = []
        self.controller: object = None
        self.links: dict[str, tuple[int, int]] = {}  # node -> the link and attempt J5 was told of
        self._inside = False

    def watch(self, patch: pytest.MonkeyPatch) -> None:
        for owner, name, position in RECEIVERS[:4]:
            patch.setattr(owner, name, self._watched(name, getattr(owner, name), position))

    def _watched(self, name, real, position):
        def receive(*args):
            if self._inside:
                return real(*args)  # passed on by the receiver that is being judged
            self._inside = True
            try:
                return self._judge(name, args, args[position], lambda: real(*args))
            finally:
                self._inside = False

        return receive

    def _write(self, event: str, **fields: object) -> None:
        self.tap.append({"event": event, "actor": "controller", **fields})

    def _follow(self, controller) -> None:
        """Tell J5 of the links as they stand: a test installs and drops some by itself."""
        if controller is not self.controller:
            self._write("process_death")
            self.controller, self.links = controller, {}
        standing = {node: (one.link, one.attempt) for node, one in controller.links.items()}
        for node, (link, attempt) in self.links.items():
            if standing.get(node) != (link, attempt):
                self._write("link_end", node=node, link=link, attempt=attempt)
        for node, (link, attempt) in standing.items():
            if self.links.get(node) != (link, attempt):
                self._write("link_acceptance", node=node, link=link, attempt=attempt)
        self.links = standing

    def _judge(self, name: str, args: tuple, message: str | bytes, call):
        fields = arrivals.fields_of(message) if isinstance(message, str) else {}
        observer = Observer(self.catalogue)
        try:
            alone = name in ("apply_hello", "receive_frame")  # of no link, or outside its link's order
            causes, tap = (Causes(Catalogue()), []) if alone else (self.causes, self.tap)
            if name == "receive_frame":
                tap += [
                    {"event": "link_acceptance", "actor": "controller", "node": node, "link": one.link,
                     "attempt": one.attempt}
                    for node, one in args[0].links.items()
                ]
                if type(fields.get("number")) is int:
                    fields = {**fields, "number": 1}
            elif not alone:
                self._follow(args[0])
            causes.before = observer.catalogue()
            answer = call()
            tap.append({"event": "delivery", "actor": "controller", "frame": fields})
            problems = causes.observe(Durable(observer.catalogue()), tap)
        finally:
            observer.close()
        if not seam.disabled_ids():
            self.judged += 1
            self.found += [f"{problem}: {message!r}" for problem in problems]
        return answer


@pytest.fixture(autouse=True)
def deliveries(monkeypatch, tmp_path):
    judging = Judging(tmp_path / "catalogue.db")
    with arrivals.recording(monkeypatch, RECEIVERS):
        judging.watch(monkeypatch)
        yield judging
    assert judging.found == []


# D.3's table, rows 11 to 38: the test each row names
ROWS = {
    11: ("test_stop_on_generation_ahead",),
    12: ("test_stop_on_unknown_assignment",),
    13: ("test_stop_on_watermark_ahead",),
    14: ("test_stop_on_unknown_command_binding",),
    15: ("test_stop_on_catalogue_mismatch",),
    16: ("test_stop_is_terminal",),
    17: ("test_hold_unknown_run",),
    18: ("test_hold_conflicting_copy",),
    19: ("test_hold_foreign_lock_holder",),
    20: ("test_hold_history_conflict",),
    21: ("test_hold_completion_conflict",),
    22: ("test_hold_completion_unproven",),
    23: ("test_hold_holder_record_missing",),
    24: ("test_hold_rolled_back_record",),
    25: ("test_hold_stale_epoch_live",),
    26: ("test_hold_launch_ambiguous",),
    27: ("test_hold_execution_mismatch",),
    28: ("test_hold_history_unavailable",),
    29: ("test_hold_command_unproven",),
    30: ("test_hold_command_conflict",),
    31: ("test_hold_persists", "test_hold_blocks_each_operation"),
    32: ("test_stale_and_historical_frames",),
    33: ("test_refuse_impostor_hello",),
    34: ("test_non_authoritative_report_withdraws_eligibility",),
    35: ("test_long_outage_never_authorizes_replacement",),
    36: ("test_classification_order",),
    37: ("test_mixed_manifest",),
    38: ("test_pending_record_needs_fresh_authority",),
}
NAMED = tuple(name for names in ROWS.values() for name in names)

CALL = "assert_delivered"
# what delivers a message: the receivers above, and the harnesses' ways to them
# by their methods' names. A function that calls one of these is found by reading it
DELIVERS = frozenset({name for _, name, _ in RECEIVERS}) | {
    "give_up", "give_down", "pump", "connect", "send", "send_text", "running", "ask", "ingestor.ingest",
}
# what a refusal assertion names: the holds' and the stop's tables and readers, what a close, an
# exception or a classification said, and the refusals' words, every class, cause and reason the
# package gives among them
REFUSAL_NAMES = frozenset({
    "HOLDS", "HOLD_ROWS", "STOP", "HELD", "STOPPED", "CONFLICT", "LOST", "holds", "stop",
    "closed", "refused", "refusal", "Unacceptable", "ends_link",
})
REFUSAL_WORDS = frozenset({
    "refused", "stopped", "held", "dropped", "withdrawn",
    *causes.STOP_CAUSES, *causes.HOLD_CAUSES, *classification.CLASSES,
    *admin.REFUSAL_REASONS, *frames.REFUSAL_REASONS, *manifest_transition.REFUSAL_REASONS,
}) - {"succeeded", "ordinary"}  # an outcome too, and the class of what is not refused

# how far a path has come: nothing named, the evidence named, an assertion made after that
UNNAMED, NAMED_EVIDENCE, ASSERTED = 0, 1, 2

Function = ast.FunctionDef | ast.AsyncFunctionDef


Line = tuple[str, int]  # of a module, by its file's name


class Passage(NamedTuple):
    """Where one path through a test stands."""

    level: int = UNNAMED
    unnamed: bool = True  # nothing is named of what was delivered last
    asserted: frozenset[Line] = frozenset()  # the assertions made since that delivery
    results: frozenset[tuple[str, str]] = frozenset()  # (function, name) given what an unnamed delivery returned


Passages = frozenset[Passage]


class Callee(NamedTuple):
    """A function a call may run, and the module that defines it."""

    module: Module
    function: Function


@dataclass
class Scope:
    """One function being walked."""

    name: str
    stack: tuple[Function, ...]
    local: dict[str, list[Callee]] = field(default_factory=dict)  # what a local name may call
    exits: set[Passage] = field(default_factory=set)


def called(call: ast.Call) -> str:
    match call.func:
        case ast.Attribute(attr=name) | ast.Name(id=name):
            return name
    return ""


def delivers(call: ast.Call) -> bool:
    match call.func:
        case ast.Attribute(attr=name, value=ast.Attribute(attr=owner)):
            return name in DELIVERS or f"{owner}.{name}" in DELIVERS
    return called(call) in DELIVERS


def delivery(expression: ast.expr | None) -> bool:
    """`expression` is itself a call that delivers, awaited or not."""
    if isinstance(expression, ast.Await):
        expression = expression.value
    return isinstance(expression, ast.Call) and delivers(expression)


def taken(test: ast.expr) -> bool:
    """`test` says that the delivery was taken, not what was refused of it: ``wire.give_up(frame)`` is
    true on a link that stands, and a `hello` is ``admitted``."""
    match test:
        case ast.Compare(ops=[ast.Eq()], left=ast.Attribute(attr="outcome"), comparators=[ast.Constant("admitted")]):
            return True
    return delivery(test)


def refuses(expression: ast.expr) -> bool:
    if isinstance(expression, ast.Compare) and any(
        isinstance(one, ast.List) and not one.elts for one in expression.comparators
    ):
        return False  # nothing yet: a precondition
    if isinstance(expression, ast.Name):
        return expression.id in REFUSAL_NAMES
    if isinstance(expression, ast.Attribute) and expression.attr in REFUSAL_NAMES:
        return True
    if isinstance(expression, ast.Constant):
        return isinstance(expression.value, str) and expression.value in REFUSAL_WORDS
    return any(refuses(one) for one in ast.iter_child_nodes(expression) if isinstance(one, ast.expr))


SIBLINGS = "tests.component.distributed."


class Library:
    """The modules a walk reads: the `sources` given, and the test modules they import helpers from."""

    def __init__(self, sources: dict[str, str]) -> None:
        self.sources = dict(sources)
        self.modules: dict[str, Module] = {}
        self.early: set[Line] = set()  # refusal assertions made with their evidence not named

    def module(self, path: str) -> Module:
        if path not in self.modules:
            if path not in self.sources:
                self.sources[path] = (Path(__file__).parent / path).read_text(encoding="utf-8")
            self.modules[path] = Module(path, self)
        return self.modules[path]


class Module:
    """One module's functions and tables, and the paths through a test of it."""

    def __init__(self, path: str, library: Library) -> None:
        tree = ast.parse(library.sources[path])
        self.path, self.library = path, library
        self.functions: dict[str, Function] = {one.name: one for one in tree.body if isinstance(one, Function)}
        self.imports: dict[str, tuple[str, str]] = {
            name.asname or name.name: (f"{one.module.removeprefix(SIBLINGS)}.py", name.name)
            for one in tree.body
            if isinstance(one, ast.ImportFrom) and (one.module or "").startswith(SIBLINGS)
            for name in one.names
        }
        self.tables: dict[str, list[ast.expr]] = {}
        for one in tree.body:
            if isinstance(one, ast.Assign):
                targets = one.targets
            elif isinstance(one, ast.AugAssign | ast.AnnAssign):
                targets = [one.target]
            else:
                continue
            for target in targets:
                if isinstance(target, ast.Name) and one.value is not None:
                    self.tables.setdefault(target.id, []).append(one.value)

    def named(self, name: str) -> list[Callee]:
        """The function this module calls `name`: its own, or one of another test module."""
        if name in self.functions:
            return [Callee(self, self.functions[name])]
        if name in self.imports:
            path, original = self.imports[name]
            return self.library.module(path).named(original)
        return []

    def referenced(self, expression: ast.expr, seen: frozenset[str] = frozenset()) -> list[Callee]:
        """The functions `expression` names, through the module's tables."""
        found: list[Callee] = []
        for node in ast.walk(expression):
            if not isinstance(node, ast.Name):
                continue
            found += self.named(node.id)
            if node.id in self.tables and node.id not in seen:
                for value in self.tables[node.id]:
                    found += self.referenced(value, seen | {node.id})
        return found

    def callees(self, func: ast.expr, scope: Scope) -> list[Callee]:
        """The functions a call of `func` may run."""
        if isinstance(func, ast.Name):
            return scope.local[func.id] if func.id in scope.local else self.named(func.id)
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            return scope.local.get(func.value.id, [])  # a case's own function, as in `one.deliver`
        if isinstance(func, ast.Subscript | ast.IfExp):
            return self.referenced(func)
        return []

    def run(self, function: Function, paths: Passages, stack: tuple[Function, ...] = ()) -> Passages:
        """Every way out of `function`, entered on `paths`."""
        nested = {one.name: one for one in function.body if isinstance(one, Function)}
        last = function.body[-1]
        if isinstance(last, ast.Return) and isinstance(last.value, ast.Name) and last.value.id in nested:
            return self.run(nested[last.value.id], paths, stack)  # a factory of cases
        scope = Scope(function.name, (*stack, function))
        for decorator in function.decorator_list:
            match decorator:
                case ast.Call(func=ast.Attribute(attr="parametrize"), args=[ast.Constant(value=str(names)), values, *_]):
                    for name in names.split(","):
                        if found := self.referenced(values) if isinstance(values, ast.List) else []:
                            scope.local[name.strip()] = found
        end = self.block(function.body, paths, scope)
        return end | scope.exits

    def block(self, body: list[ast.stmt], paths: Passages, scope: Scope) -> Passages:
        """The paths that come out below `body`: none when each has left the function."""
        for statement in body:
            if not paths:
                break
            paths = self.statement(statement, paths, scope)
        return paths

    def statement(self, node: ast.stmt, paths: Passages, scope: Scope) -> Passages:
        if isinstance(node, Function):
            scope.local[node.name] = [Callee(self, node)]
            return paths
        if isinstance(node, ast.If):
            paths = self.calls(node.test, paths, scope)
            return self.block(node.body, paths, scope) | self.block(node.orelse, paths, scope)
        if isinstance(node, ast.For | ast.AsyncFor | ast.While):
            paths = self.calls(node.test if isinstance(node, ast.While) else node.iter, paths, scope)
            once = self.block(node.body, paths, scope)  # a body runs at least once, or again after itself
            return self.block(node.orelse, once | self.block(node.body, once, scope), scope)
        if isinstance(node, ast.With | ast.AsyncWith):
            for item in node.items:
                paths = self.calls(item.context_expr, paths, scope)
            return self.block(node.body, paths, scope)
        if isinstance(node, ast.Try):
            done = self.block(node.body, paths, scope)
            for handler in node.handlers:  # entered from the body's start or its end
                done |= self.block(handler.body, paths | done, scope)
            return self.block([*node.orelse, *node.finalbody], done, scope)
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.expr):
                paths = self.calls(child, paths, scope)
        if isinstance(node, ast.Return):
            scope.exits |= paths
            return frozenset()
        if isinstance(node, ast.Raise):
            return frozenset()
        if isinstance(node, ast.Assert):
            return frozenset(self.asserts(node, path, scope) for path in paths)
        if isinstance(node, ast.Assign):
            return self.bind(node, paths, scope)
        return paths

    def asserts(self, node: ast.Assert, path: Passage, scope: Scope) -> Passage:
        if not path.unnamed:
            return path._replace(level=ASSERTED)
        if taken(node.test):
            return path
        names = {(scope.name, one.id) for one in ast.walk(node.test) if isinstance(one, ast.Name)}
        if refuses(node.test) or names & path.results:
            self.library.early.add((self.path, node.lineno))
        return path._replace(asserted=path.asserted | {(self.path, node.lineno)})

    def bind(self, node: ast.Assign, paths: Passages, scope: Scope) -> Passages:
        """Local names given a table's case, one function or another, or what a delivery returned."""
        names = [one.id for target in node.targets for one in ast.walk(target) if isinstance(one, ast.Name)]
        if isinstance(node.value, ast.Subscript | ast.IfExp) and (found := self.referenced(node.value)):
            scope.local.update(dict.fromkeys(names, found))
        value = node.value
        while isinstance(value, ast.Attribute):
            value = value.value  # `receive_frame(...).kind`
        given = frozenset((scope.name, name) for name in names)
        if delivery(value):
            return frozenset(one._replace(results=one.results | given) for one in paths)
        return frozenset(one._replace(results=one.results - given) for one in paths)

    def calls(self, expression: ast.AST, paths: Passages, scope: Scope) -> Passages:
        """The paths after the calls of `expression`, each after its arguments."""
        if isinstance(expression, ast.Lambda):
            return paths
        for child in ast.iter_child_nodes(expression):
            paths = self.calls(child, paths, scope)
        if not isinstance(expression, ast.Call):
            return paths
        name = called(expression)
        if name == CALL and isinstance(expression.func, ast.Name):
            for path in paths:
                self.library.early |= path.asserted  # each came between the delivery and its name
            return frozenset(Passage(max(path.level, NAMED_EVIDENCE), unnamed=False) for path in paths)
        if name == "raises":
            # whatever was named before: what it refuses is delivered in its own block
            self.library.early.add((self.path, expression.lineno))
            return paths
        if delivers(expression):
            return frozenset(Passage(path.level, results=path.results) for path in paths)
        ran = [one for one in self.callees(expression.func, scope) if one.function not in scope.stack]
        if not ran:
            return paths
        return frozenset().union(*(one.module.run(one.function, paths, scope.stack) for one in ran))


def problems(sources: dict[str, str], names: tuple[str, ...] = NAMED) -> list[str]:
    """What is wrong with the tests `names` in `sources`, module name to source."""
    found: list[str] = []
    for name in names:
        library = Library(sources)
        homes = [module for path in sources if name in (module := library.module(path)).functions]
        if not homes:
            found.append(f"{name}: no such test")
        for home in homes:
            ends = home.run(home.functions[name], frozenset({Passage()}))
            if any(end.level != ASSERTED for end in ends):
                found.append(f"{name}: a path of {home.path} does not call {CALL} and then assert")
        found += [
            f"{name}: {path}:{line} asserts a refusal before {CALL}"
            for path, line in sorted(library.early)
            if path in sources  # another module's helper judges no evidence of these tests
        ]
    return found


def matrix_sources() -> dict[str, str]:
    modules = sorted(Path(__file__).parent.glob("test_dist_refusal_matrix*.py"))
    return {path.name: path.read_text(encoding="utf-8") for path in modules if path != Path(__file__)}


def of_the_rows(sources: dict[str, str]) -> tuple[str, ...]:
    """The rows' tests, and every other test of the modules that names evidence itself."""
    library = Library(sources)
    others = {
        name
        for path in sources
        for name, function in library.module(path).functions.items()
        if name.startswith("test_") and name not in NAMED
        and any(isinstance(one, ast.Call) and called(one) == CALL for one in ast.walk(function))
    }
    return (*NAMED, *sorted(others))


def test_every_row_from_11_to_38_names_its_evidence_before_its_refusal() -> None:
    assert list(ROWS) == list(range(11, 39))
    sources = matrix_sources()
    assert problems(sources, of_the_rows(sources)) == []


def test_a_row_test_that_names_no_evidence_is_found() -> None:
    """Every row's test, its modules' delivery calls taken out."""
    stripped = {path: source.replace(f"{CALL}(", "str(") for path, source in matrix_sources().items()}

    found = problems(stripped)

    assert {line.partition(":")[0] for line in found} == set(NAMED)


def test_an_assertion_before_any_of_the_modules_calls_is_found() -> None:
    """One that says nothing the walk knows, planted before every `assert_delivered`."""
    call = re.compile(rf"^( *)(?:\w+ = )?{CALL}\(", re.MULTILINE)
    planted = {path: call.sub(r"\1assert planted\n\g<0>", source) for path, source in matrix_sources().items()}

    found = "\n".join(problems(planted, of_the_rows(planted)))

    missed = [
        f"{path}:{line}"
        for path, source in planted.items()
        for line, text in enumerate(source.splitlines(), 1)
        if text.strip() == "assert planted" and f"{path}:{line} " not in found
    ]
    assert missed == []


def test_the_first_class_asserted_before_its_frame_is_named_is_found() -> None:
    """Row 36's first case with its order broken."""
    path, first = "test_dist_refusal_matrix_frames.py", '    assert classified(wire, late.encode()) == "framing"'
    sources = matrix_sources()
    broken = """
    framed = assignments.receive_frame(wire.controller, wire.ledger, "node-a", "inst-a", late.encode())
    assert framed.kind == "framing"
    assert_delivered(late.encode())
"""
    assert sources[path].count(first) == 1

    sources[path] = sources[path].replace(first, broken.strip("\n"))
    [found] = problems(sources, ("test_classification_order",))

    assert found.startswith(f"test_classification_order: {path}:")


PLANTED = """
HOLDS = "SELECT run_id, cause FROM holds"


async def sends(wire):
    wire.send(FRAME)


async def named_case(wire):
    wire.send(FRAME)
    assert_delivered(FRAME)
    assert wire.rows(HOLDS) == [("run-1", "history_conflict")]


async def unnamed_case(wire):
    wire.send(FRAME)
    assert wire.rows(HOLDS) == [("run-1", "history_conflict")]


def factory(kind):
    async def case(wire):
        wire.send(kind)

    return case


ALL_NAMED = {"one": named_case}
ONE_UNNAMED = {"one": named_case, "two": unnamed_case}
A_FACTORY_UNNAMED = {"one": named_case, "two": factory("events")}


async def test_named(wire):
    await sends(wire)
    wire.pump()
    assert wire.rows(HOLDS) == []
    assert wire.give_up(FRAME)
    assert_delivered(FRAME)
    assert wire.rows(HOLDS) == [("run-1", "history_conflict")]


async def test_dispatched(wire, name):
    await ALL_NAMED[name](wire)


async def test_lacking_the_call(wire):
    await sends(wire)
    assert wire.rows(HOLDS) == [("run-1", "history_conflict")]


async def test_called_after_the_refusal(wire):
    await sends(wire)
    assert wire.rows(HOLDS) == [("run-1", "history_conflict")]
    assert_delivered(FRAME)
    assert wire.linked


async def test_called_last(wire):
    await sends(wire)
    assert wire.closed == "identity_mismatch"
    assert_delivered(FRAME)


async def test_an_absence_between(wire):
    await sends(wire)
    assert wire.rows(HOLDS) == []
    assert_delivered(FRAME)
    assert wire.linked


async def test_an_unworded_assertion_between(wire):
    said = wire.receive_frame(FRAME)
    assert said.number == 1
    assert_delivered(FRAME)
    assert wire.linked


async def test_a_class_asserted_before_the_call(wire):
    framed = wire.give(FRAME)
    assert framed.kind == "framing"
    wire.send(OTHER)
    assert_delivered(OTHER)
    assert wire.linked


async def test_a_reply_asserted_before_another_delivery(wire):
    said = wire.receive_frame(FRAME)
    assert said.number == 1
    wire.send(OTHER)
    assert_delivered(OTHER)
    assert wire.linked


async def test_a_second_evidence_not_named(wire):
    wire.send(FRAME)
    assert_delivered(FRAME)
    assert wire.rows(HOLDS) == [("run-1", "history_conflict")]
    wire.send(OTHER)
    assert wire.rows(HOLDS) == [("run-1", "history_conflict")]


async def test_a_nested_function_asserts(wire):
    def look():
        assert wire.closed == "identity_mismatch"

    wire.send(FRAME)
    look()
    assert_delivered(FRAME)
    assert wire.linked


async def test_a_second_pass_asserts(wire):
    for frame in FRAMES:
        assert wire.closed == ""
        wire.send(frame)
    assert_delivered(frame)
    assert wire.linked


async def test_caught_before_the_assertion(wire):
    [refusal] = await asyncio.gather(wire.give_down(FRAME), return_exceptions=True)
    assert_delivered(FRAME)
    assert isinstance(refusal, Unacceptable)


async def test_raises_on_a_later_delivery(wire):
    wire.send(FRAME)
    assert_delivered(FRAME)
    with pytest.raises(Unacceptable, match="older epoch"):
        await wire.give_down(FRAME)


async def test_raises_before_the_call(wire):
    with pytest.raises(Unacceptable, match="older epoch"):
        await wire.give_down(FRAME)
    assert_delivered(FRAME)
    assert wire.records.assignments() == []


async def test_raises_around_the_call(wire):
    with raises(Unacceptable):
        assert_delivered(FRAME)
        await wire.give_down(FRAME)
    assert wire.records.assignments() == []


async def raising_case(wire):
    with pytest.raises(Unacceptable):
        await wire.give_down(FRAME)


async def test_a_helper_raises_before_the_call(wire):
    await raising_case(wire)
    assert_delivered(FRAME)
    assert wire.linked


async def test_closed_before_the_call(wire):
    closed = await wire.closing(FRAME)
    assert closed == ""
    assert_delivered(FRAME)
    assert wire.linked


async def test_called_on_one_branch(wire, frame):
    if frame:
        assert_delivered(FRAME)
        assert wire.linked
        return
    assert wire.linked


async def test_one_case_lacks_the_call(wire, name):
    await ONE_UNNAMED[name](wire)


async def test_one_factory_case_lacks_the_call(wire, name):
    case = A_FACTORY_UNNAMED[name]
    await case(wire)
"""


@pytest.mark.parametrize(
    "name",
    ["test_named", "test_dispatched", "test_caught_before_the_assertion"],
)
def test_a_planted_test_that_names_its_evidence_passes(name: str) -> None:
    assert problems({"planted.py": PLANTED}, (name,)) == []


@pytest.mark.parametrize(
    "name",
    [
        "test_lacking_the_call",
        "test_called_after_the_refusal",
        "test_called_last",
        "test_raises_before_the_call",
        "test_raises_around_the_call",
        "test_raises_on_a_later_delivery",
        "test_a_helper_raises_before_the_call",
        "test_closed_before_the_call",
        "test_called_on_one_branch",
        "test_one_case_lacks_the_call",
        "test_one_factory_case_lacks_the_call",
        "test_an_absence_between",
        "test_an_unworded_assertion_between",
        "test_a_class_asserted_before_the_call",
        "test_a_reply_asserted_before_another_delivery",
        "test_a_second_evidence_not_named",
        "test_a_nested_function_asserts",
        "test_a_second_pass_asserts",
        "test_that_is_not_there",
    ],
)
def test_a_planted_test_without_the_call_in_time_is_found(name: str) -> None:
    found = problems({"planted.py": PLANTED}, (name,))

    assert found and all(line.startswith(f"{name}: ") for line in found)


def test_every_early_refusal_is_named_by_its_line() -> None:
    """The one path is asserted on after the call too, so only the order is at fault."""
    [found] = problems({"planted.py": PLANTED}, ("test_raises_before_the_call",))

    line = PLANTED[: PLANTED.index("test_raises_before_the_call")].count("\n") + 2
    assert found == f"test_raises_before_the_call: planted.py:{line} asserts a refusal before {CALL}"


HELLO = {"type": "hello", "name": "node-a", "attempt": 2}
FINISHED = {"type": "finished", "link": 3, "attempt": 2, "number": 4, "run": "run-1"}


class Receiver:
    def take(self, message: str) -> None:
        pass

    async def await_it(self, message: str) -> None:
        pass


async def test_evidence_is_delivered_only_once_its_receiver_has_it(monkeypatch) -> None:
    hello, finished = (codec.canonical_dumps(one).decode() for one in (HELLO, FINISHED))
    receiver = Receiver()
    with arrivals.recording(monkeypatch, [(Receiver, "take", 1), (Receiver, "await_it", 1)]):
        with pytest.raises(AssertionError, match="arrived 0 times"):
            arrivals.assert_delivered(finished)
        pending = receiver.await_it(hello)
        with pytest.raises(AssertionError, match="arrived 0 times"):  # not yet run
            arrivals.assert_delivered(correlation=arrivals.hello_id("node-a", 2))
        await pending
        receiver.take(finished)

        assert arrivals.assert_delivered(correlation=arrivals.hello_id("node-a", 2)) == HELLO
        assert arrivals.assert_delivered(link=3, number=4, run="run-1") == FINISHED
        assert arrivals.assert_delivered(finished) == FINISHED

        for wrong in (
            {"link": 3, "number": 5},
            {"link": 4, "number": 4},
            {"link": 3, "number": 4, "run": "run-2"},
            {"correlation": arrivals.hello_id("node-a", 3)},
            {"correlation": arrivals.hello_id("node-a", 2), "times": 2},
        ):
            with pytest.raises(AssertionError, match="arrived 0 times|arrived 1 times"):
                arrivals.assert_delivered(**wrong)
        with pytest.raises(AssertionError, match="arrived 0 times"):  # that number, saying something else
            arrivals.assert_delivered(codec.canonical_dumps({**FINISHED, "run": "run-2"}).decode())
        for unnamed in ({}, {"link": 3}, {"link": 3, "number": 4, "correlation": ("x",)}):
            with pytest.raises(TypeError):
                arrivals.assert_delivered(**unnamed)


async def test_a_message_is_named_as_it_was_handed_over(monkeypatch) -> None:
    """Binary bytes are not the text frame they spell, and true is not the number 1."""
    text = codec.canonical_dumps(FINISHED).decode()
    one = {**FINISHED, "number": 1}
    unreadable = text + "}"
    receiver = Receiver()
    with arrivals.recording(monkeypatch, [(Receiver, "take", 1)]):
        receiver.take(text.encode())
        receiver.take(text.encode())
        arrivals.assert_delivered(text.encode(), times=2)
        for named in ({"message": text, "times": 2}, {"link": 3, "number": 4, "times": 2}):
            with pytest.raises(AssertionError, match="arrived 0 times, not 2"):
                arrivals.assert_delivered(**named)
        receiver.take(text)
        assert arrivals.assert_delivered(link=3, number=4) == FINISHED
        assert (arrivals.times_arrived(text), arrivals.times_arrived(text.encode())) == (1, 2)

        for other in (True, 1.0):
            receiver.take(json.dumps({**one, "number": other}))
        with pytest.raises(AssertionError, match="arrived 0 times"):
            arrivals.assert_delivered(link=3, number=1)
        receiver.take(codec.canonical_dumps(one).decode())
        assert arrivals.assert_delivered(link=3, number=1, attempt=2) == one
        with pytest.raises(AssertionError, match="arrived 0 times"):
            arrivals.assert_delivered(link=3, number=1, attempt=True)

        receiver.take(codec.canonical_dumps({**HELLO, "attempt": True}).decode())
        with pytest.raises(AssertionError, match="arrived 0 times"):
            arrivals.assert_delivered(correlation=arrivals.hello_id("node-a", 1))

        receiver.take(unreadable)  # no JSON: named as it is
        assert arrivals.assert_delivered(unreadable) == {}


async def test_a_message_handed_on_inside_a_receiver_arrives_once(monkeypatch) -> None:
    finished = codec.canonical_dumps(FINISHED).decode()
    later: list[asyncio.Task] = []

    class Chain:
        def outer(self, message: str) -> None:
            self.inner(message)

        def inner(self, message: str) -> None:
            pass

        async def awaited(self, message: str) -> None:
            await asyncio.sleep(0)
            self.outer(message)
            later.append(asyncio.create_task(self.on_its_own(message)))

        async def on_its_own(self, message: str) -> None:
            self.inner(message)

    chain = Chain()
    with arrivals.recording(monkeypatch, [(Chain, name, 1) for name in ("outer", "inner", "awaited")]):
        chain.outer(finished)
        arrivals.assert_delivered(finished)
        with pytest.raises(AssertionError, match="arrived 1 times, not 2"):
            arrivals.assert_delivered(finished, times=2)

        chain.inner(finished)  # the inner receiver called by itself is a delivery
        arrivals.assert_delivered(finished, times=2)
        with pytest.raises(AssertionError, match="arrived 2 times, not 1"):  # a repeat has to be said
            arrivals.assert_delivered(finished)

        await chain.awaited(finished)
        arrivals.assert_delivered(finished, times=3)
        await later[0]  # begun inside a receiver that has returned since
        arrivals.assert_delivered(finished, times=4)


async def test_one_frame_given_to_the_controller_arrives_once(tmp_path) -> None:
    """The link's receiver hands a frame to the classification, which is watched too: one delivery."""
    wire = Wire(tmp_path)
    try:
        await assigned(wire, "run-1")
        wire.engine("run-1", 1)
        await wire.ingest()
        [sent] = wire.take_up()

        assert wire.give_up(sent)
        named = decoded(sent)
        arrivals.assert_delivered(link=named["link"], number=named["number"], type="events")
        with pytest.raises(AssertionError, match="arrived 1 times, not 2"):
            arrivals.assert_delivered(sent, times=2)

        assert wire.give_up(sent)
        arrivals.assert_delivered(sent, times=2)
        with pytest.raises(AssertionError, match="arrived 2 times, not 1"):
            arrivals.assert_delivered(sent)
    finally:
        wire.close()


async def test_j5_judges_each_delivery_to_the_controller(monkeypatch, tmp_path, deliveries) -> None:
    """One that commits another cause than it calls for is found, but with a guard disabled."""
    wire = Wire(tmp_path)
    try:
        await assigned(wire, "run-1")
        wire.engine("run-1", 1)
        await wire.ingest()
        [sent] = wire.take_up()
        before = deliveries.judged
        assert before > 0 and deliveries.found == []

        # an epoch never issued, read by a controller that no longer sees that
        monkeypatch.setattr(assignments, "_never_issued", lambda view, frame: None)
        assert wire.give_up(changed(sent, epoch=2))

        assert deliveries.judged == before + 1
        [missing, extra] = deliveries.found
        assert "the stop's unknown_assignment was required" in missing
        assert "execution_mismatch of run run-1 was committed and no delivery permits it" in extra
        with seam.disabled("hold_admission"):
            deliveries.found.clear()
            wire.give_up(changed(sent, epoch=2))
        assert deliveries.judged == before + 1 and deliveries.found == []
    finally:
        wire.close()
