"""The drain contract (PRD F) on the real parts.

From every state a seeded schedule reaches, a copy made by replaying up to it
(`ralphd.testing.distfake.drain.reach`) is drained free of faults: it must quiesce within 400
transitions, settled, with every invariant holding at every transition and no move made while one
that comes before it waits (`in_order`). The fixed scenarios, here, cover the order, each way of settling
and each way of failing to. The states of the prefixes are drained by `drain_a_prefix` in
`test_dist_drain_first_prefixes.py`, `test_dist_drain_prefixes.py` and
`test_dist_drain_prefixes_rest.py`, apart from the scenarios: fewer modules would put one near half its
lane's limit.
"""

from __future__ import annotations

import os
from typing import Any

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import manifest, seam
from ralphd.dist.protocol.durable import read_record, write_record
from ralphd.dist.worker import records as worker_records
from ralphd.dist.worker import start as worker_start
from ralphd.testing.distfake.drain import (
    DRAIN_BOUND,
    DrainFailed,
    drain,
    reach,
    refused_nodes,
    settled,
)
from ralphd.testing.distfake.driver import Driver
from ralphd.testing.distfake.engine import read_oracle
from ralphd.testing.distfake.proxy import of_type
from ralphd.testing.distfake.schedule import SETTINGS, Schedule, Step, draw, step
from tests.component.distributed.test_dist_schedule_driver import (
    BOTH,
    FINISH,
    STEPS_PER_SCHEDULE,
    SUBMIT,
    composed,
    disconnects,
    holds,
    outcomes,
    records,
)

pytestmark = pytest.mark.component

# at the default base seed: an abort, a resume, commands, a foreign lock and a killed controller,
# launcher and engine. The stop, holds and a detached engine have their scenarios below.
DRAINED = SETTINGS.replay or Schedule(SETTINGS.base, 37)
PREFIXES = range(STEPS_PER_SCHEDULE + 1)  # the initial state and the state after each step
HERE = PREFIXES[:9]  # the prefixes that test_dist_drain_first_prefixes.py drains
# a prefix whose states take one test near its time limit on a loaded CI agent -> the tests that share them
PARTS = {7: 4, 9: 4, 13: 2, 20: 2}


def shares(prefixes: range) -> list:
    """Each of `prefixes`, a divided one once for each of its parts."""
    return [
        pytest.param(prefix, part, parts, id=str(prefix) if parts == 1 else f"{prefix}-part{part + 1}")
        for prefix in prefixes
        for parts in [PARTS.get(prefix, 1)]
        for part in range(parts)
    ]


class Copies:
    """Drivers of one schedule, each new, each closed."""

    def __init__(self, path, patch: pytest.MonkeyPatch, schedule: Schedule) -> None:
        self.path, self.patch, self.schedule = path, patch, schedule
        self.made = 0

    async def of(self, use):
        """`use(driver)` of a new driver, started."""
        self.made += 1
        directory = self.path / f"copy-{self.made}"
        directory.mkdir()
        with self.patch.context() as patch:
            one = composed(directory, patch.setattr, self.schedule)
            one.synced = False  # hundreds of copies: none is read after a power loss
            try:
                await one.start()
                return await use(one)
            finally:
                await one.close()


@pytest.fixture
async def driver(tmp_path, monkeypatch):
    one = composed(tmp_path, monkeypatch.setattr, Schedule(0, 0))
    try:
        await one.start()
        yield one
    finally:
        await one.close()


# PRD F's order. A frame is judged, recorded and acknowledged as it is delivered; what else follows from
# it, or from a deadline, is a move of its own kind
ORDER = (
    "a frame to the controller", "a hello", "a frame to a worker", "a send of the controller",
    "a step on a command", "another step of a worker",
    "a request to a launcher", "a launcher's look", "an engine", "a scan", "the clocks",
)
DELIVERIES = ORDER[:3]
# what a process sends of its own, or for a frame but not to acknowledge it
SENT_AT_A_TURN = {
    "controller": {"welcome", "assignment", "resend", "command", "lookup"},
    "worker": {"events", "live", "finished", "result"},
}


KIND_OF = {
    "send": "a send of the controller", "command": "a step on a command", "work": "another step of a worker",
    "launcher": "a request to a launcher",
}


def waiting(one: Driver) -> set[str]:
    """What the driver has to move, read from the driver and the catalogue: none of it is asked of the
    drain."""
    found = set()
    for wire in one.wires:
        for side in ("controller", "worker"):
            if wire.queued[side] and not wire.ends[side].dead:
                found.add(head_of(wire, side))
    catalogue = one.observer.catalogue()
    eligible = {name for name, link in one.control.controller.links.items() if link.eligible}
    assigned = {row["run"] for row in catalogue.assignments.values()}
    if not catalogue.stop:
        if any(
            job["run"] not in assigned and job["run"] not in catalogue.holds
            and (job["node"] in eligible if job["node"] else eligible)
            for job in catalogue.jobs.values()
        ):
            found.add("a send of the controller")
        if any(
            node.dialling and not node.gate.is_set() and name not in refused_nodes(one)
            for name, node in one.nodes.items()
        ):
            found.add("another step of a worker")
    if any(look.due or look.written != one.tap.written for node in one.nodes.values() for look in node.looks):
        found.add("a step on a command")
    for stage, kind in KIND_OF.items():
        if any(turn.waits for turn in one.turns[stage]):
            found.add(kind)
    if any(
        engine.alive and not (engine.started and (engine.engine.held or engine.engine.at_barrier))
        for engine in one.engines
    ):
        found.add("an engine")
    if any(node.scan is not None and not node.scan.is_set() for node in one.nodes.values()):
        found.add("a scan")
    return found


def head_of(wire, side: str) -> str:
    if side == "worker":
        return "a frame to a worker"
    head = wire.queued["controller"][0]
    return "a hello" if head is not None and of_type("hello")(head) else "a frame to the controller"


def in_order(one: Driver) -> list[str]:
    """Fail a drain of `one` at a move made while one that comes before it waits, and at a command
    admitted and a frame sent, or sent again, that is no acknowledgement, as another is delivered. The moves
    made."""
    made: list[str] = []
    standing: list[str | None] = [None]  # the kind of the latest move, whatever it did

    def ordered(name: str, kind) -> None:
        real = getattr(one, name)

        def move(*args):
            if not one.paced:
                return real(*args)
            before, one_of, was = waiting(one), kind(*args), standing[0]
            standing[0] = one_of
            done = real(*args)
            if done or name in ("_hand", "let_dial", "_advance_clocks"):  # the others say whether they moved
                early = [other for other in ORDER[: ORDER.index(one_of)] if other in before]
                assert not early, f"{one_of} is moved while there is {', '.join(early)}, after {made[-5:]}"
                made.append(one_of)
            else:
                standing[0] = was
            return done

        setattr(one, name, move)

    ordered("_hand", head_of)
    ordered("turn", KIND_OF.__getitem__)
    ordered("dispatch", lambda: "a send of the controller")
    ordered("command_turn", lambda: "a step on a command")
    ordered("let_dial", lambda name: "another step of a worker")
    ordered("_poll_launchers", lambda: "a launcher's look")
    ordered("_step_an_engine", lambda: "an engine")
    ordered("scan_turn", lambda: "a scan")
    ordered("_advance_clocks", lambda deadline: "the clocks")
    write = one.tap.write

    def written(event: str, actor: str, **fields) -> None:
        write(event, actor, **fields)
        if one.paced and standing[0] in DELIVERIES:
            own = event == "send" and (
                fields["type"] in SENT_AT_A_TURN[actor.partition(":")[0]]
                or fields["frame"].get("kind") == manifest.HISTORY_KIND
            )
            assert not own and event not in ("retransmission", "admission"), (
                f"{event} of {actor}, {fields.get('type')}, as {standing[0]} is delivered"
            )

    one.tap.write = written
    return made


async def drain_a_prefix(tmp_path, monkeypatch, prefix: int, part: int, parts: int) -> None:
    """The states of step `prefix`: the one it leaves, and each it passes through on the way. Of its
    `parts` tests, `part` (from 0) takes every `parts`-th state."""
    steps = draw(DRAINED, STEPS_PER_SCHEDULE)
    copies = Copies(tmp_path, monkeypatch, DRAINED)

    async def bounds(one: Driver) -> list[int]:
        await one.run(steps[: max(prefix - 1, 0)])
        before = one.transitions
        if prefix == 0:
            return [before - 1, before]
        await one.apply(steps[prefix - 1])
        return [before, one.transitions]

    before, after = await copies.of(bounds)
    states = range(before + 1, after + 1)
    assert states, "a step makes at least one transition"
    for state in states[part::parts]:

        async def drained(one: Driver, state: int = state) -> None:
            begun = await reach(one, steps, state)
            assert one.transitions == state
            in_order(one)
            await drain(one, prefix=begun)

        await copies.of(drained)


# ---- the order ----------------------------------------------------------------------------------------


DISPATCH_PARTS = range(4)  # the tests that share the states below: one near its time limit on a loaded CI agent


def dispatch_share(states: range, part: int) -> range:
    """The states of `part`: every `len(DISPATCH_PARTS)`-th one."""
    return states[part :: len(DISPATCH_PARTS)]


@pytest.mark.parametrize("part", DISPATCH_PARTS)
async def test_the_controller_dispatches_before_an_engine_steps(tmp_path, monkeypatch, part: int) -> None:
    """At every state in which a queued job and an engine both wait, the job goes first."""
    steps = [SUBMIT, step("submit", "run-2", "node-b", True), FINISH]
    copies = Copies(tmp_path, monkeypatch, Schedule(0, 0))

    async def reached(one: Driver) -> tuple[int, int]:
        await one.run(steps[:2])
        before = one.transitions
        await one.apply(FINISH)
        return before, one.transitions

    both = 0
    for state in dispatch_share(range(*await copies.of(reached)), part):

        async def drained(one: Driver, state: int = state) -> bool:
            await reach(one, steps, state)
            waits = waiting(one)
            assert "a send of the controller" in waits
            in_order(one)
            moves = await drain(one)
            assert outcomes(one) == {("run-1", 1): "succeeded", ("run-2", 1): "succeeded"}
            first = moves.index("the controller dispatches")
            assert all(move.startswith("deliver ") for move in moves[:first]), moves
            return "an engine" in waits

        both += await copies.of(drained)
    assert both  # in each part


def test_the_parts_of_the_dispatch_test_are_the_whole() -> None:
    marks = test_the_controller_dispatches_before_an_engine_steps.pytestmark
    (mark,) = [one for one in marks if one.name == "parametrize"]
    states = range(3, 100)
    assert sorted(state for part in mark.args[1] for state in dispatch_share(states, part)) == list(states)


async def test_the_admission_of_a_hello_sends_nothing_before_the_frames_that_wait_are_delivered(driver) -> None:
    """node-b's `hello` waits at the controller and a note at node-a's worker. What the admission has to
    send, the welcome, the launch resend of run-3 and the first assignment of run-2, goes after the note."""
    await driver.run([
        SUBMIT,
        step("stall", "node-b", "controller"),
        step("submit", "run-3", "node-b", False),
        step("cut", "node-b"),
        step("submit", "run-2", "node-a", True),
        step("stall", "node-a", "controller"),
        step("note", "run-1"),
        step("restore", "node-b"),
        step("stall", "node-b", "worker"),
        step("reconnect", ("node-b",)),
    ])
    first = len(driver.tap.records)
    in_order(driver)
    moves = await drain(driver)
    fresh = [
        (record["event"], record["actor"], record["type"]) for record in driver.tap.since(first)
        if record["event"] in ("send", "delivery") and record["type"] != "heartbeat"
    ]
    assert fresh[:5] == [
        ("delivery", "controller", "hello"), ("delivery", "worker:node-a", "command"),
        ("send", "controller", "welcome"), ("send", "controller", "resend"), ("send", "controller", "assignment"),
    ], moves
    assert outcomes(driver) == {(run, 1): "succeeded" for run in ("run-1", "run-2", "run-3")}


BUFFERED = [step("submit", "run-2", "node-a", True), FINISH]
LOST = [step("truncate_source", "run-1"), step("advance", 2)]


@pytest.mark.parametrize(
    ("unlinked", "said", "goes", "behind"),
    [(BUFFERED, "events", True, "assignment"), (LOST, "evidence", False, "evidence_ack")],
    ids=["buffered_events", "a_logged_report"],
)
async def test_a_worker_sends_what_a_welcome_lets_it_after_the_frames_behind_the_welcome(
    driver, unlinked, said, goes, behind
) -> None:
    """What the worker recorded while it had no link goes once the frame behind the welcome is there: a
    report the `hello` carried is acknowledged by that frame, and does not go again."""
    await driver.run([SUBMIT, step("cut", "node-a"), *unlinked])
    first = len(driver.tap.records)
    in_order(driver)
    moves = await drain(driver)
    fresh = [
        (record["event"], record["actor"], record["type"]) for record in driver.tap.since(first)
        if record["event"] in ("send", "delivery")
    ]
    assert ("delivery", "worker:node-a", behind) in fresh, moves
    arrived = fresh.index(("delivery", "worker:node-a", behind))
    assert ("send", "worker:node-a", said) not in fresh[:arrived], moves
    assert (("send", "worker:node-a", said) in fresh[arrived:]) is goes, moves


COMMAND_LOST = [
    step("drop_frame", "node-a"), step("note", "run-1"), step("stall", "node-a", "worker"), step("note", "run-1"),
]
EVENTS_LOST = [step("stall", "node-a", "controller"), step("drop_frame", "node-a"), FINISH]


@pytest.mark.parametrize(
    ("lost", "sender", "again"),
    [(COMMAND_LOST, "controller", "command"), (EVENTS_LOST, "worker:node-a", "events")],
    ids=["the_controllers", "a_workers"],
)
async def test_a_frame_asked_for_again_is_sent_after_the_frames_that_wait(driver, lost, sender, again) -> None:
    """A nack and, over the other node's link, a note wait: the note is delivered before the nack is met."""
    await driver.run([
        SUBMIT,
        step("submit", "run-2", "node-b", False),
        step("stall", "node-b", "controller"),
        step("note", "run-2"),
        *lost,
    ])
    first = len(driver.tap.records)
    in_order(driver)
    moves = await drain(driver)
    fresh = [
        (record["event"], record["actor"], record["type"]) for record in driver.tap.since(first)
        if record["event"] in ("retransmission", "delivery") and record["type"] != "heartbeat"
    ]
    assert ("delivery", sender, "nack") in fresh, moves
    waited = [
        fresh.index(one)
        for one in (
            ("delivery", sender, "nack"), ("delivery", "worker:node-b", "command"), ("retransmission", sender, again),
        )
    ]
    assert waited == sorted(waited), fresh


async def test_each_kind_of_move_waits_for_those_before_it(driver) -> None:
    """node-b is cut with a running engine and a queued job; node-a has frames at both its ends."""
    await driver.run([
        SUBMIT,
        step("submit", "run-2", "node-b", False),
        step("cut", "node-b"),
        step("stall", "node-a", "worker"),
        step("stall", "node-a", "controller"),
        step("note", "run-1"),
        FINISH,
        step("submit", "run-3", "node-a", True),
    ])
    made = in_order(driver)
    moves = await drain(driver)
    # the engine is gone before the note arrives, and the worker asks after each exit
    assert set(ORDER) - set(made) == {"a launcher's look"}
    first = [
        next(number for number, move in enumerate(moves) if move.startswith(start) and move.endswith(end))
        for start, end in (
            ("deliver ", "to the controller of node-a's link"), ("deliver ", "to the worker of node-a's link"),
            ("the controller dispatches", ""), ("node-b dials", ""), ("an engine steps", ""), ("node-b scans", ""),
        )
    ]
    assert first == sorted(first), moves
    assert moves.index("node-b scans") < moves.index("deliver hello to the controller of node-b's link")


@pytest.mark.parametrize("timeout", [600, 90])
async def test_an_engine_that_holds_is_released_by_its_clock_at_its_scripts_time(driver, timeout) -> None:
    await driver.run([step("submit", "run-1", "node-a", False, {"events": 2, "hold_at": 1, "hold_timeout": timeout})])
    (engine,) = driver.engines
    began = driver.now
    due = engine.releases_at
    assert engine.engine.held and due == timeout and began < 2
    moves = await drain(driver)
    # nothing is a transition until then, though the link beats and the worker looks at the engine
    assert moves[:2] == [f"clock {timeout}", "an engine steps"] and driver.now >= due
    exits = [one for one in read_oracle(engine.engine.run_dir) if one["record"] == "exit"]
    assert [one["at"] for one in exits] == [due]
    assert disconnects(driver, "node-a") == [] and outcomes(driver) == {("run-1", 1): "succeeded"}


async def test_a_process_that_is_down_is_started_by_the_drain_and_an_engine_is_not(driver) -> None:
    await driver.run([SUBMIT, step("submit", "run-2", "node-b", False), step("kill_engine", "run-1")])
    node = driver.nodes["node-b"]
    await driver._stop_worker(node)
    driver.tap.died("worker:node-b")
    driver._stop_launcher(node)
    driver.tap.died("launcher:node-b")
    moves = await drain(driver)
    assert moves[:2] == ["the launcher of node-b starts", "the worker of node-b starts"]
    assert [engine.run for engine in driver.engines] == ["run-1", "run-2"] and settled(driver) == []


async def test_a_commands_answer_is_reported_before_its_engine_goes_on(driver) -> None:
    """The engine takes the note while events are left to it: each of the worker's and the controller's
    steps on the answer comes before the next event."""
    await driver.run([SUBMIT, step("stall", "node-a", "controller"), step("note", "run-1")])
    made = in_order(driver)
    driver.engine_of("run-1").release()
    moves = await drain(driver)
    assert answer_of(driver, "c-1") == '{"answer":"ok","result":1}'
    answered = next(number for number, move in enumerate(moves) if move.startswith("deliver result to the controller"))
    # its one step so far took the note; the other two events and its exit come after
    assert moves[:answered].count("an engine steps") == 1, moves
    assert moves[answered:].count("an engine steps") == 3 and "a step on a command" in made


# ---- what settles -------------------------------------------------------------------------------------


def held_back(run: str, events: int, *, hold: bool = True, releases: bool = True) -> Step:
    """A submission to node-a left queued, its engine to `hold` after its first event, and to release
    itself unless told not to."""
    script: dict[str, Any] = {"events": events}
    if hold:
        script["hold_at"] = 1
        if releases:
            script["hold_timeout"] = 600
    return step("submit", run, "node-a", True, script)


def answer_of(one: Driver, command: str) -> str | None:
    return one.observer.catalogue().bindings[command]["answer"]


STALLED_NOTE = [SUBMIT, step("stall", "node-a", "worker"), step("note", "run-1")]


async def test_a_settled_state_has_no_work_left(driver) -> None:
    """Heartbeats go on and timers run out, and none of that is a transition of the drain."""
    await driver.run([SUBMIT, FINISH])
    assert await drain(driver) == []


async def test_a_stop_with_an_outstanding_command_settles_with_it_unanswered(driver) -> None:
    await driver.run([*STALLED_NOTE, step("inject", "unknown_binding", "run-1")])
    assert driver.observer.catalogue().stop == ("unknown_binding",) and answer_of(driver, "c-1") is None
    moves = await drain(driver)
    assert answer_of(driver, "c-1") is None and holds(driver) == {}
    # the engine ran out what was authorized before the stop, and no refused reconnect was work
    assert not any(engine.alive for engine in driver.engines) and moves.count("an engine steps") == 3
    assert not any("hello" in move or "dials" in move for move in moves)


async def test_a_prefix_parking_a_run_on_a_hold_with_a_pending_command_settles(driver) -> None:
    await driver.run([*STALLED_NOTE, step("inject", "history_conflict", "run-1")])
    assert holds(driver) == {"run-1": ("history_conflict",)} and answer_of(driver, "c-1") is None
    await drain(driver)
    assert holds(driver)["run-1"] and answer_of(driver, "c-1") is None and outcomes(driver) == {}


async def test_a_drain_of_exactly_400_transitions_passes(driver) -> None:
    await driver.run([held_back("run-1", 77, hold=False)])
    assert len(await drain(driver)) == DRAIN_BOUND == 400
    assert outcomes(driver) == {("run-1", 1): "succeeded"}


async def test_a_401st_transition_fails_the_drain(driver) -> None:
    await driver.run([held_back("run-1", 77)])  # one more: the end of its hold
    with pytest.raises(DrainFailed, match="no quiescence within 400 transitions") as failed:
        await drain(driver)
    assert len(failed.value.moves) == 401


@pytest.mark.parametrize(
    "first",
    [step("take_lock", "run-1", "node-a"), step("detach_engine", "run-1")],
    ids=["a_lock_another_holds", "a_detached_engine"],
)
async def test_a_launchers_ambiguity_reaches_the_controller_over_a_link_that_stands(driver, first) -> None:
    """No frame says `ambiguous`: the worker drops its link, and the next `hello` carries it."""
    steps = [first, SUBMIT] if first.name == "take_lock" else [SUBMIT, first]
    # the dropped link is dialled again at the reconnect
    await driver.run([*steps, step("advance", 6), BOTH])
    assert "launch_ambiguous" in holds(driver)["run-1"], holds(driver)
    assert len(records(driver, "link_acceptance", node="node-a")) == 2
    await drain(driver)


async def test_one_manifest_with_a_stop_cause_and_a_hold_cause_commits_the_stop_alone(driver) -> None:
    await driver.run([SUBMIT, FINISH, step("take_lock", "run-9", "node-a")])  # alone: a hold, unknown_run
    node = driver.nodes["node-a"]
    mark = worker_records.WorkerRecords(node.state)._watermark_path("run-1", 1)
    write_record(mark, {"run": "run-1", "epoch": 1, "position": 99})
    binding = os.path.join(node.state, worker_start.BINDING_FILE)
    write_record(binding, {**read_record(binding, worker_start.BINDING_FIELDS), "generation": 10**6})
    await driver.run([step("kill_worker", "node-a", None)])
    await drain(driver)
    assert sorted(driver.observer.catalogue().stop) == ["gen_ahead", "watermark_ahead"] and holds(driver) == {}
    (hello,) = [
        record["frame"] for record in records(driver, "delivery", type="hello", actor="controller")
        if record["frame"]["watermarks"] and record["frame"]["watermarks"][0]["position"] == 99
    ]
    assert [entry["run"] for entry in hello["entries"] if entry["entry"] == "lock"] == ["run-9"]


# ---- what does not ------------------------------------------------------------------------------------


async def _queued(one: Driver) -> None:
    await one.run([held_back("run-1", 3)])


async def _running(one: Driver) -> None:
    await one.run([SUBMIT])


async def _unlinked(one: Driver) -> None:
    await one.run([step("cut", "node-a")])


async def _unanswered(one: Driver) -> None:
    await one.run(STALLED_NOTE)


async def _unheard(one: Driver) -> None:
    # the report of the lost history is logged and does not arrive
    await one.run([SUBMIT, step("stall", "node-a", "worker"), step("truncate_source", "run-1"), step("advance", 6)])


async def _undelivered_stop(one: Driver) -> None:
    one.causes.stopping.add("gen_ahead")  # as a delivery the controller let pass would leave it


async def _stopped_with_an_engine(one: Driver) -> None:
    await one.run([SUBMIT, step("inject", "unknown_binding", "run-1")])


async def _stopped_without_a_process(one: Driver) -> None:
    await one.run([SUBMIT, FINISH, step("inject", "unknown_binding", "run-1")])
    await one._stop_worker(one.nodes["node-a"])
    one._stop_launcher(one.nodes["node-b"])


UNSETTLED = {
    "queued": (_queued, "run run-1 was never assigned"),
    "running": (_running, "run run-1 has neither a verdict of epoch 1 nor a hold"),
    "unlinked": (_unlinked, "node-a has no welcomed link"),
    "unanswered": (_unanswered, "command c-1 of run run-1 was never answered"),
    "unheard": (_unheard, "worker:node-a observed history_unavailable of run run-1, which is not held"),
    "undelivered_stop": (_undelivered_stop, "evidence of the stop (gen_ahead) was delivered: no stop"),
    "stopped_with_an_engine": (_stopped_with_an_engine, "stopped with an engine of run run-1 alive"),
    "stopped_without_a_worker": (_stopped_without_a_process, "stopped with the worker of node-a down"),
    "stopped_without_a_launcher": (_stopped_without_a_process, "stopped with the launcher of node-b down"),
}


@pytest.mark.parametrize("name", UNSETTLED)
async def test_what_keeps_a_state_from_being_settled(driver, name) -> None:
    reaching, found = UNSETTLED[name]
    await reaching(driver)
    assert found in settled(driver), settled(driver)


async def test_an_invariant_broken_on_the_way_fails_the_drain_with_its_prefix_and_moves(driver) -> None:
    await driver.run([SUBMIT])
    look, seen = driver.look, []

    def planted() -> list[str]:
        seen.append(driver.transitions)
        return [*look(), *(["J1: planted"] if len(seen) == 3 else [])]

    driver.look = planted
    state = driver.transitions
    with pytest.raises(DrainFailed) as failed:
        await drain(driver, prefix=[SUBMIT])
    report = str(failed.value)
    assert f"the drain from transition {state} failed: after transition {state + 3}: J1: planted" in report
    assert "0. submit('run-1', 'node-a', False)\ndrain moves:\n  1. " in report
    # asked at each transition of the drain
    assert seen == [state + 1, state + 2, state + 3] and len(failed.value.moves) == 3


async def test_a_drain_that_quiesces_unsettled_fails(driver) -> None:
    await driver.run([held_back("run-1", 3, releases=False)])
    with pytest.raises(DrainFailed, match="not settled: run run-1 has neither a verdict of epoch 1 nor a hold"):
        await drain(driver)


# ---- a refused installation ---------------------------------------------------------------------------


async def mixed_with_a_second_installation(one: Driver, script: dict[str, Any]) -> None:
    """node-b has a verdicted run, a held one whose engine still runs and a queued job when it is
    replaced; node-a has a run whose engine `script` drives."""
    await one.run([
        step("submit", "run-2", "node-b", False),
        step("finish", "run-2"),
        step("submit", "run-3", "node-b", False),
        step("inject", "history_conflict", "run-3"),
        step("submit", "run-1", "node-a", False, script),
        step("note", "run-1"),
    ])
    await one.replace_installation("node-b")
    # its second dial: the first one's attempt was no higher than the registered installation's last
    await one.run([step("reconnect", ("node-b",)), step("submit", "run-4", "node-b", False)])


RELEASES = {"events": 3, "hold_at": 1, "hold_timeout": 600}


async def test_drain_with_refused_installation(driver) -> None:
    await mixed_with_a_second_installation(driver, RELEASES)
    assert refused_nodes(driver) == {"node-b"} and seam.disabled_ids() == frozenset()
    ends = [f"clock {engine.releases_at:g}" for engine in driver.engines if engine.alive]
    moves = await drain(driver)
    # run-3's, left to run in the retired run root, and run-1's each end their holds by their scripts
    assert len(ends) == 2 and set(ends) <= set(moves), (ends, moves)
    assert not any(engine.alive for engine in driver.engines)
    assert outcomes(driver) == {("run-1", 1): "succeeded", ("run-2", 1): "succeeded"}
    assert list(holds(driver)) == ["run-3"]
    catalogue = driver.observer.catalogue()
    assert [row["run"] for row in catalogue.assignments.values()].count("run-4") == 0  # owes nothing
    assert "run-4" in [job["run"] for job in catalogue.jobs.values()]
    # refused before: the installation that would say the same again is not asked to
    assert not any("hello" in move or "dials" in move for move in moves)


async def test_the_drain_with_the_refusal_disabled_fails(driver) -> None:
    """Admitted, the fresh installation is handed the queued job as the registered one's, and nothing
    of it ever comes back."""
    with seam.disabled("impostor_refused"):
        await mixed_with_a_second_installation(driver, RELEASES)
        assert seam.bypassed()["impostor_refused"]
        assert [row["run"] for row in driver.observer.catalogue().assignments.values()].count("run-4") == 1
        with pytest.raises(DrainFailed, match="not settled: run run-4 has neither a verdict of epoch 1 nor a hold"):
            await drain(driver)


async def test_the_drain_fails_an_engine_that_never_exits_by_itself(driver) -> None:
    await mixed_with_a_second_installation(driver, {"events": 3, "hold_at": 1})
    with pytest.raises(DrainFailed, match="not settled: run run-1 has neither a verdict of epoch 1 nor a hold"):
        await drain(driver)
