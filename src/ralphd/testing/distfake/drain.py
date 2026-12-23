"""The drain contract (PRD F): from a reachable state of a schedule, run to quiescence, free of faults.

A state is what a `driver.Driver` stands at after one of its transitions. A copy of it cannot be taken,
so `reach` makes one by replaying the schedule that led there, up to that transition: a schedule is
deterministic. `drain` then lifts every fault and takes the moves in this order, each a transition that
the driver checks the invariants at:

1. a frame is delivered: what waits at the controller, then each `hello`, then what waits at a worker,
   each link in send order (what a worker or the controller then sends and does, it does at once);
2. a launcher looks at its engines;
3. an engine takes its next step;
4. the controller dispatches what is queued;
5. the clocks go on to the next deadline that does anything.

Each node the controller does not refuse gets a link: its worker's dial is let through. What is no work
is taken and not counted: a heartbeat, a timer that changes nothing, a reconnect the stop refuses, and
a reconnect of an installation refused with what its run root still holds. A retry the protocol has
enabled counts, whether or not it changes anything. An engine that holds gets no more than it would
give itself: once nothing else moves, one whose script releases itself is released.

Quiescence at transition `DRAIN_BOUND` passes; a transition past it fails the drain. At quiescence the
state must be settled (`settled`) and hold every cause that was due by the drain's end.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from typing import Any

from ralphd.dist.lock import read_lock
from ralphd.dist.protocol import codec, manifest
from ralphd.testing.distfake import observer as observed
from ralphd.testing.distfake import schedule as scheduling
from ralphd.testing.distfake.driver import CONTROLLER, Driver, Halted

DRAIN_BOUND = 400
# how long the clocks go on with nothing done before the drain calls what is left no work, in seconds:
# above every interval, deadline and timeout of the parts
QUIET_WINDOW = 60.0
# the deadlines and heartbeats one drain may take, counted or not
STEPS = 100_000
# the evidence a worker logs that says something of a run contradicts itself
CONTRADICTIONS: tuple[str, ...] = (
    manifest.OBSERVATION_KIND, manifest.HISTORY_KIND, manifest.PREDECESSOR_KIND, manifest.ACK_REFUSAL_KIND,
)


class DrainFailed(AssertionError):
    def __init__(self, why: str, moves: Sequence[str], state: int, prefix: Sequence[scheduling.Step]) -> None:
        steps = "".join(f"  {number}. {one!r}\n" for number, one in enumerate(prefix))
        listed = "\n".join(f"  {number}. {one}" for number, one in enumerate(moves, 1))
        super().__init__(
            f"the drain from transition {state} failed: {why}\nsteps begun:\n{steps}drain moves:\n{listed}"
        )
        self.why = why
        self.moves = tuple(moves)


async def reach(driver: Driver, steps: Sequence[scheduling.Step], state: int) -> list[scheduling.Step]:
    """Bring a driver just started to transition `state` of the schedule `steps`; the steps begun.

    `state` is at least the driver's transitions as it stands, the initial state of the schedule."""
    if state < driver.transitions:
        raise ValueError(f"transition {state} is before the initial state, {driver.transitions}")
    begun: list[scheduling.Step] = []
    if state == driver.transitions:
        return begun
    driver.halt_at = state
    for one in steps:
        begun.append(one)
        try:
            await driver.apply(one)
        except Halted:
            return begun
    raise ValueError(f"the schedule ends at transition {driver.transitions}, before {state}")


def _beat(message: Any) -> bool:
    """Whether a queued item is a heartbeat."""
    if not isinstance(message, str):
        return False
    try:
        found = codec.decode(message)
    except codec.CodecError:
        return False
    return isinstance(found, dict) and found.get("type") == "heartbeat"


def _frame(message: Any) -> dict[str, Any]:
    if not isinstance(message, str):
        return {}
    try:
        found = codec.decode(message)
    except codec.CodecError:
        return {}
    return found if isinstance(found, dict) else {}


def refused(catalogue: observed.Catalogue, hello: dict[str, Any]) -> bool:
    """Whether the admission rules refuse the installation that says `hello`, for as long as it says
    it: an unknown name, another identity, or entries of one bound to no catalogue (P.7 step 1)."""
    registered = catalogue.nodes.get(hello.get("name"))
    return registered != hello.get("identity") or (hello.get("catalogue") is None and bool(hello.get("entries")))


def refused_nodes(driver: Driver) -> set[str]:
    """The nodes whose last delivered `hello` the rules refuse."""
    catalogue = driver.observer.catalogue()
    last = {
        record["frame"].get("name"): record["frame"]
        for record in driver.tap.records
        if record["event"] == "delivery" and record["actor"] == CONTROLLER and record["type"] == "hello"
    }
    return {name for name, hello in last.items() if name in driver.nodes and refused(catalogue, hello)}


def settled(driver: Driver) -> list[str]:
    """What keeps the state the driver stands at from being settled (PRD F)."""
    catalogue = driver.observer.catalogue()
    if catalogue.stop:
        return _settled_stopped(driver)
    found: list[str] = []
    turned_away = refused_nodes(driver)
    if driver.causes.stopping:
        found.append(f"evidence of the stop ({', '.join(sorted(driver.causes.stopping))}) was delivered: no stop")
    for name in sorted(set(driver.nodes) - turned_away):
        link = driver.control.controller.links.get(name)
        if driver.wire(name) is None or link is None or not link.eligible:
            found.append(f"{name} has no welcomed link")
    for run, node in sorted((job["run"], job["node"]) for job in catalogue.jobs.values()):
        if run in catalogue.holds:
            continue
        epochs = [row["epoch"] for row in catalogue.assignments.values() if row["run"] == run]
        if not epochs:
            if node not in turned_away and not (node is None and turned_away >= set(driver.nodes)):
                found.append(f"run {run} was never assigned")
        elif (run, max(epochs)) not in catalogue.verdicts:
            found.append(f"run {run} has neither a verdict of epoch {max(epochs)} nor a hold")
    for command, binding in sorted(catalogue.bindings.items()):
        if binding["answer"] is None and binding["run"] not in catalogue.holds:
            found.append(f"command {command} of run {binding['run']} was never answered")
    for record in driver.tap.records:
        if record["event"] != "evidence_write" or record["kind"] not in CONTRADICTIONS:
            continue
        node = record["actor"].partition(":")[2]
        if node not in turned_away and record["run"] not in catalogue.holds:
            found.append(f"{record['actor']} observed {record['kind']} of run {record['run']}, which is not held")
    return list(dict.fromkeys(found))


def _settled_stopped(driver: Driver) -> list[str]:
    """Settled under the stop: nothing is left that could act later. Holds, answers and links are not
    required: the node may not commit them, and a reconnect is refused."""
    found = []
    for name, node in sorted(driver.nodes.items()):
        if node.task is None or node.task.done():
            found.append(f"stopped with the worker of {name} down")
        if node.launcher is None:
            found.append(f"stopped with the launcher of {name} down")
    found += [f"stopped with an engine of run {one.run} alive" for one in driver.engines if one.alive]
    return found


class _Drain:
    def __init__(self, driver: Driver, bound: int, prefix: Sequence[scheduling.Step]) -> None:
        self.driver, self.bound = driver, bound
        self.state, self.prefix = driver.transitions, tuple(prefix)
        self.moves: list[str] = []
        self._read = 0  # the tap's records counted
        self._work = 0  # those that are not a heartbeat's
        self._refusals: dict[str, Any] = {}  # node -> its run root as its hello was refused

    async def run(self) -> None:
        driver = self.driver
        self._lift()
        busy = driver.now
        for _ in range(STEPS):
            await driver._quiet()
            if driver._dying:
                await driver._bury()
            self._gate()
            await driver._quiet()
            driver._crashed()
            moved = self._deliver() or self._launcher() or self._engine() or self._dispatch()
            if moved:
                if moved != "heartbeat":
                    await self._count(moved)
                    busy = driver.now
                continue
            before = self._state()
            deadline = driver._next_deadline()
            if deadline is None or deadline > busy + QUIET_WINDOW:
                released = self._release()
                if released is None:
                    return
                await self._count(released)
                busy = driver.now
                continue
            driver._advance_clocks(deadline)
            await driver._quiet()
            self._gate()
            await driver._quiet()
            if self._state() != before:
                await self._count(f"clock {driver.now:g}")
                busy = driver.now
        raise self.failed(f"no quiescence in {STEPS} steps of the clocks")

    def failed(self, why: str) -> DrainFailed:
        return DrainFailed(why, self.moves, self.state, self.prefix)

    async def _count(self, label: str) -> None:
        """One transition of the drain: the driver checks the invariants at it."""
        self.moves.append(label)
        if len(self.moves) > self.bound:
            raise self.failed(f"no quiescence within {self.bound} transitions")
        try:
            await self.driver._moved()
        except AssertionError as exc:
            raise self.failed(str(exc)) from exc

    def _lift(self) -> None:
        """Take every fault away: what a fault kept is delivered, late where its link is gone."""
        driver = self.driver
        driver._armed = None
        for node in driver.nodes.values():
            node.armed = {"worker": None, "launcher": None}
        driver.proxy.set_mode("pass")
        for name in driver.nodes:
            driver._release_delayed(name)

    def _root(self, name: str) -> tuple[Any, ...]:
        """What a node's run root holds and who has its locks: what a `hello`'s entries are read from."""
        root = self.driver.nodes[name].run_root
        found: list[tuple[Any, ...]] = []
        for directory, _, names in os.walk(root):
            for one in names:
                status = os.stat(os.path.join(directory, one))
                found.append((directory, one, status.st_ino, status.st_size))
        for run in sorted(os.listdir(root)):
            if not run.startswith(".") and os.path.isdir(root / run):
                found.append((run, read_lock(root / run)))
        return tuple(sorted(found, key=repr))

    def _gate(self) -> None:
        """Let each node without a link dial, those the controller would turn away apart."""
        driver = self.driver
        stopped = bool(driver.observer.catalogue().stop)
        turned_away = refused_nodes(driver)
        for name, node in driver.nodes.items():
            if name not in turned_away:
                self._refusals.pop(name, None)
            elif name not in self._refusals:
                self._refusals[name] = self._root(name)
            if stopped or (name in self._refusals and self._refusals[name] == self._root(name)):
                node.gate.clear()
            elif driver.wire(name) is None:
                node.gate.set()

    def _deliver(self) -> str | None:
        driver = self.driver
        for side, hellos in (("controller", False), ("controller", True), ("worker", None)):
            for wire in driver.wires:
                queue = wire.queued[side]
                if wire.ends[side].dead:
                    queue.clear()
                if not queue:
                    continue
                frame = _frame(queue[0])
                if hellos is not None and (frame.get("type") == "hello") is not hellos:
                    continue
                driver._hand(wire, side)
                kind = frame.get("type", "the link's end")
                return "heartbeat" if kind == "heartbeat" else f"deliver {kind} to the {side} of {wire.node}'s link"
        return None

    def _launcher(self) -> str | None:
        return "a launcher looks" if self.driver._poll_launchers() else None

    def _engine(self) -> str | None:
        return "an engine steps" if self.driver._step_an_engine() else None

    def _dispatch(self) -> str | None:
        driver = self.driver
        written = len(driver.tap.records)
        driver.parts.assignments.dispatch(driver.control.controller, driver.control.ledger)
        return "the controller dispatches" if len(driver.tap.records) != written else None

    def _release(self) -> str | None:
        """The self-release of an engine that holds, its script's own."""
        for engine in self.driver.engines:
            if engine.alive and engine.engine.held and engine.engine.script.hold_timeout is not None:
                engine.release()
                return f"the engine of run {engine.run} releases itself"
        return None

    def _state(self) -> tuple[Any, ...]:
        """What a deadline that does something changes."""
        driver = self.driver
        records = driver.tap.records
        for record in records[self._read:]:
            self._work += not (record["event"] in ("send", "delivery") and record.get("type") == "heartbeat")
        self._read = len(records)
        queued = sum(
            not _beat(message)
            for wire in driver.wires
            for side, queue in wire.queued.items()
            if not wire.ends[side].dead
            for message in queue
        )
        engines = tuple((one.alive, one.engine.count, one.engine.held) for one in driver.engines)
        return self._work, queued, driver.observer.admission()["generation"], engines


async def drain(driver: Driver, *, bound: int = DRAIN_BOUND, prefix: Sequence[scheduling.Step] = ()) -> list[str]:
    """Drain the state the driver stands at; the transitions taken, by their labels. `prefix` is the
    steps that led there, told with a failure.

    `DrainFailed` when an invariant breaks on the way, when the state is still busy after `bound`
    transitions, when it quiesces unsettled, or when a cause due by the drain's end is not there.
    """
    one = _Drain(driver, bound, prefix)
    await one.run()
    durable = observed.read_durable(driver.observer, driver.run_roots())
    problems = [*driver.causes.drain_end(durable), *settled(driver)]
    if problems:
        raise one.failed("quiescent and not settled: " + "; ".join(problems))
    return one.moves
