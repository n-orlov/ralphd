"""The delivery milestone the refusal matrix rests on (PRD D.3 rows 11 to 38).

`deliveries` records what reaches the controller and the worker, and a matrix module imports it. The
tests here hold each row's test to naming its evidence (`ralphd.testing.distfake.arrivals`) before it
asserts the refusal, by reading the matrix modules' source.

In that reading, a refusal assertion is an ``assert`` that names a hold, a stop or a refusal (an
absence compared with ``[]`` is a precondition). A test passes when every path through it, the module's
own helpers and dispatched cases included, has called `assert_delivered` before any refusal assertion
and asserts after the call. No path may use ``pytest.raises``: its block delivers what is refused and
asserts the refusal at once, so a test catches the exception, names the evidence and then asserts what
it caught.
"""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist import admin
from ralphd.dist.controller import admin_server, assignments, links, manifest_transition
from ralphd.dist.protocol import causes, codec, frames
from ralphd.dist.worker import session
from ralphd.testing.distfake import arrivals
from tests.component.distributed.test_dist_links import Wire, assigned, decoded

pytestmark = pytest.mark.component

# every way a message reaches the controller or the worker: (owner, name, position of the message)
RECEIVERS = (
    (links, "accept_hello", 2),
    (links, "receive", 4),
    (manifest_transition, "apply_hello", 1),
    (assignments, "receive_frame", 4),
    (admin_server.Admin, "handle", 1),
    (session.Session, "handle", 1),
)


@pytest.fixture(autouse=True)
def deliveries(monkeypatch):
    with arrivals.recording(monkeypatch, RECEIVERS):
        yield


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
# what a refusal assertion names: the holds' and the stop's tables and readers, what a close or an
# exception said, and the refusals' words, every cause and reason the package gives among them
REFUSAL_NAMES = frozenset({
    "HOLDS", "HOLD_ROWS", "STOP", "HELD", "STOPPED", "CONFLICT", "LOST", "holds", "stop",
    "closed", "refused", "refusal", "Unacceptable",
})
REFUSAL_WORDS = frozenset({
    "refused", "stopped", "held", "dropped", "withdrawn",
    *causes.STOP_CAUSES, *causes.HOLD_CAUSES,
    *admin.REFUSAL_REASONS, *frames.REFUSAL_REASONS, *manifest_transition.REFUSAL_REASONS,
}) - {"succeeded"}  # why a resume is refused, and an outcome

# how far a path has come: nothing named, the evidence named, an assertion made after that
UNNAMED, NAMED_EVIDENCE, ASSERTED = 0, 1, 2

Function = ast.FunctionDef | ast.AsyncFunctionDef


def raises(call: ast.Call) -> bool:
    """`call` is ``pytest.raises``, by either of its names."""
    match call.func:
        case ast.Attribute(attr="raises") | ast.Name(id="raises"):
            return True
    return False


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


class Module:
    """One module's functions and tables, and the paths through a test of it."""

    def __init__(self, source: str) -> None:
        tree = ast.parse(source)
        self.functions: dict[str, Function] = {one.name: one for one in tree.body if isinstance(one, Function)}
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
        self.early: list[int] = []  # the lines of refusal assertions made with their evidence not named

    def referenced(self, expression: ast.expr, seen: frozenset[str] = frozenset()) -> list[str]:
        """The module's functions `expression` names, through its tables."""
        found: list[str] = []
        for node in ast.walk(expression):
            if not isinstance(node, ast.Name):
                continue
            if node.id in self.functions:
                found.append(node.id)
            elif node.id in self.tables and node.id not in seen:
                for value in self.tables[node.id]:
                    found += self.referenced(value, seen | {node.id})
        return found

    def callees(self, func: ast.expr, local: dict[str, list[str]]) -> list[str]:
        """The functions a call of `func` may run."""
        if isinstance(func, ast.Name):
            return local.get(func.id, [func.id] if func.id in self.functions else [])
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            return local.get(func.value.id, [])  # a case's own function, as in `one.deliver`
        if isinstance(func, ast.Subscript | ast.IfExp):
            return self.referenced(func)
        return []

    def run(self, function: Function, state: int, stack: frozenset[str]) -> int:
        """The least any path through `function`, entered at `state`, leaves with."""
        nested = {one.name: one for one in function.body if isinstance(one, Function)}
        last = function.body[-1]
        if isinstance(last, ast.Return) and isinstance(last.value, ast.Name) and last.value.id in nested:
            return self.run(nested[last.value.id], state, stack)  # a factory of cases
        local: dict[str, list[str]] = {}
        for decorator in function.decorator_list:
            match decorator:
                case ast.Call(func=ast.Attribute(attr="parametrize"), args=[ast.Constant(value=str(names)), values, *_]):
                    for name in names.split(","):
                        if found := self.referenced(values) if isinstance(values, ast.List) else []:
                            local[name.strip()] = found
        exits: list[int] = []
        end = self.block(function.body, state, local, exits, stack | {function.name})
        if end is not None:
            exits.append(end)
        return min(exits, default=state)

    def block(self, body, state: int, local, exits: list[int], stack) -> int | None:
        """The state after `body`, None when every path through it has left the function."""
        for statement in body:
            state = self.statement(statement, state, local, exits, stack)
            if state is None:
                return None
        return state

    def statement(self, node: ast.stmt, state: int, local, exits: list[int], stack) -> int | None:
        if isinstance(node, Function):
            return state
        if isinstance(node, ast.If):
            state = self.calls(node.test, state, local, stack)
            branches = [self.block(one, state, local, exits, stack) for one in (node.body, node.orelse)]
            return min((one for one in branches if one is not None), default=None)
        if isinstance(node, ast.For | ast.AsyncFor | ast.While):
            state = self.calls(node.test if isinstance(node, ast.While) else node.iter, state, local, stack)
            return self.block([*node.body, *node.orelse], state, local, exits, stack)  # a body runs at least once
        if isinstance(node, ast.With | ast.AsyncWith):
            for item in node.items:
                state = self.calls(item.context_expr, state, local, stack)
            return self.block(node.body, state, local, exits, stack)
        if isinstance(node, ast.Try):
            for handler in node.handlers:
                self.block(handler.body, state, local, exits, stack)
            return self.block([*node.body, *node.orelse, *node.finalbody], state, local, exits, stack)
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.expr):
                state = self.calls(child, state, local, stack)
        if isinstance(node, ast.Return):
            exits.append(state)
            return None
        if isinstance(node, ast.Raise):
            return None
        if isinstance(node, ast.Assert):
            if state == UNNAMED and refuses(node.test):
                self.early.append(node.lineno)
            return state if state == UNNAMED else ASSERTED
        if isinstance(node, ast.Assign):
            self.bind(node, local)
        return state

    def bind(self, node: ast.Assign, local: dict[str, list[str]]) -> None:
        """A local name given a table's case, or one function or another."""
        if not isinstance(node.value, ast.Subscript | ast.IfExp):
            return
        if found := self.referenced(node.value):
            for target in node.targets:
                for name in ast.walk(target):
                    if isinstance(name, ast.Name):
                        local[name.id] = found

    def calls(self, expression: ast.expr, state: int, local, stack) -> int:
        """The state after the calls of `expression`, each after its arguments."""
        if isinstance(expression, ast.Lambda):
            return state
        for child in ast.iter_child_nodes(expression):
            if isinstance(child, ast.expr):
                state = self.calls(child, state, local, stack)
            elif isinstance(child, ast.keyword | ast.comprehension):
                for inner in ast.iter_child_nodes(child):
                    state = self.calls(inner, state, local, stack)
        if not isinstance(expression, ast.Call):
            return state
        if isinstance(expression.func, ast.Name) and expression.func.id == CALL:
            return max(state, NAMED_EVIDENCE)
        if raises(expression):
            # whatever was named before: what it refuses is delivered in its own block
            self.early.append(expression.lineno)
            return state if state == UNNAMED else ASSERTED
        ran = [
            self.run(self.functions[name], state, stack)
            for name in self.callees(expression.func, local)
            if name not in stack
        ]
        return min(ran, default=state)


def problems(sources: dict[str, str], names: tuple[str, ...] = NAMED) -> list[str]:
    """What is wrong with the tests `names` in `sources`, module name to source."""
    found: list[str] = []
    for name in names:
        homes = [(path, module) for path, source in sources.items() if name in (module := Module(source)).functions]
        if not homes:
            found.append(f"{name}: no such test")
        for path, module in homes:
            end = module.run(module.functions[name], UNNAMED, frozenset())
            found += [
                f"{name}: {path}:{line} asserts a refusal before {CALL}" for line in sorted(set(module.early))
            ]
            if end != ASSERTED:
                found.append(f"{name}: a path of {path} does not call {CALL} and then assert")
    return found


def matrix_sources() -> dict[str, str]:
    modules = sorted(Path(__file__).parent.glob("test_dist_refusal_matrix*.py"))
    return {path.name: path.read_text(encoding="utf-8") for path in modules if path != Path(__file__)}


def test_every_row_from_11_to_38_names_its_evidence_before_its_refusal() -> None:
    assert list(ROWS) == list(range(11, 39))
    assert problems(matrix_sources()) == []


def test_a_row_test_that_names_no_evidence_is_found() -> None:
    """Every row's test, its modules' delivery calls taken out."""
    stripped = {path: source.replace(f"{CALL}(", "str(") for path, source in matrix_sources().items()}

    found = problems(stripped)

    assert {line.partition(":")[0] for line in found} == set(NAMED)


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
    assert wire.rows(HOLDS) == []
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
