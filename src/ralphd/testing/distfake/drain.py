"""The drain contract (PRD F): from a reachable state of a schedule, run to quiescence, free of faults.

A state is what a `driver.Driver` stands at after one of its transitions. A copy of it cannot be taken,
so `reach` makes one by replaying the schedule that led there, up to that transition: a schedule is
deterministic. `drain` then lifts every fault, starts what is down again (never an engine), and takes
the moves in this order, each a transition that the driver checks the invariants at. A move is made
only when nothing before it in the list is left to do:

1. a frame is delivered: what waits at the controller, then each `hello`, then what waits at a worker,
   each link in send order;
2. the controller sends: a welcome, with the resends, the commands and the queued jobs' assignments that
   follow it at once; a frame again; the assignments of the jobs queued;
3. a worker takes a step on a command: it handles one that arrived, or looks for the answer of one it
   carries out when that is due or anything was written since its last look;
4. a worker takes another step: it looks at what its engines wrote, sends the events a frame made room
   for, or sends a frame again; or one without a link dials;
5. a launcher answers the request that has waited longest, or looks at its engines;
6. an engine takes its next step;
7. the scan of a link just dialled begins;
8. the clocks go on to the next deadline that does anything.

A frame delivered is judged, recorded and acknowledged with that move; what else its reader does because
of it is a move of 2, 3 or 4. So is what a process does at a deadline, but for a heartbeat, the end of a
link that fell silent and the end of a hold an engine's script sets. A step a process is let take ends
where the process waits for another, for its turn or for the time.

Each node the controller does not refuse gets a link. What is no work is taken and not counted: a
heartbeat, a timer, a worker's look or a launcher's answer that changes nothing, a reconnect the stop
refuses, and a reconnect of an installation refused with what its run root still holds. A retry the
protocol has enabled counts, whether or not it changes anything.

Quiescence at transition `DRAIN_BOUND` passes; a transition past it fails the drain. At quiescence the
state must be settled (`settled`) and hold every cause that was due by the drain's end.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from typing import Any

from ralphd.dist.protocol import codec, engine_records, manifest
from ralphd.testing.distfake import observer as observed
from ralphd.testing.distfake import schedule as scheduling
from ralphd.testing.distfake.driver import CONTROLLER, Driver, Halted

DRAIN_BOUND = 400
# how long the clocks go on with nothing done before the drain calls what is left no work, in seconds:
# above every interval, deadline and timeout of the parts
QUIET_WINDOW = 60.0
# the moves one drain may make, counted or not
MOVES = 100_000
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
    """The nodes whose installation's last delivered `connect` or `hello` the rules refuse."""
    catalogue = driver.observer.catalogue()
    last = {
        record["frame"].get("identity"): record["frame"]
        for record in driver.tap.records
        if record["event"] == "delivery" and record["actor"] == CONTROLLER and record["type"] == "hello"
    }
    return {
        name
        for name, node in driver.nodes.items()
        for said in (driver.announced.get(node.identity), last.get(node.identity))
        if said is not None and said.get("name") == name and refused(catalogue, said)
    }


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
        link = driver.control.controller.links.get(driver.nodes[name].identity)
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
    def __init__(
        self, driver: Driver, bound: int, prefix: Sequence[scheduling.Step], stopped_dials_are_work: bool
    ) -> None:
        self.driver, self.bound = driver, bound
        self.stopped_dials_are_work = stopped_dials_are_work
        self.state, self.prefix = driver.transitions, tuple(prefix)
        self.moves: list[str] = []
        self._read = 0  # the tap's records counted
        self._work = 0  # those that are not a heartbeat's
        self._busy = driver.now  # when a transition was last taken
        self._dispatched: Any = None  # what the controller stood at when it had nothing to dispatch

    async def run(self) -> None:
        driver = self.driver
        try:
            await self._lift()
            before = self._state()
            for _ in range(MOVES):
                moved, surely = self._move()
                if moved is None:
                    deadline = driver._next_deadline()
                    if deadline is None or deadline > self._horizon():
                        return
                    driver._advance_clocks(deadline)
                    moved = f"clock {deadline:g}"
                await driver._quiet()
                driver._crashed()
                stands = self._state()
                if surely or stands != before:
                    await self._count(moved)
                    stands = self._state()
                before = stands
        finally:
            driver.unpaced()
        raise self.failed(f"no quiescence in {MOVES} moves")

    def failed(self, why: str) -> DrainFailed:
        return DrainFailed(why, self.moves, self.state, self.prefix)

    async def _count(self, label: str) -> None:
        """One transition of the drain: the driver checks the invariants at it."""
        self.moves.append(label)
        self._busy = self.driver.now
        if len(self.moves) > self.bound:
            raise self.failed(f"no quiescence within {self.bound} transitions")
        try:
            await self.driver._moved()
        except AssertionError as exc:
            raise self.failed(str(exc)) from exc

    async def _lift(self) -> None:
        """Take every fault away: what a fault kept is delivered, late where its link is gone, and what
        is down is started again, an engine never. From here on what a process does by itself takes its
        turn."""
        driver = self.driver
        driver._armed = None
        driver.plants.clear()  # an injection not yet delivered is none
        for node in driver.nodes.values():
            node.armed = {"worker": None, "launcher": None}
        driver.proxy.set_mode("pass")
        for name in driver.nodes:
            driver._release_delayed(name)
        driver.paced = True
        if driver.control is None:
            driver._start_controller()
            await self._count("the controller starts")
        for name, node in driver.nodes.items():
            if node.launcher is None:
                driver._start_launcher(node)
                await self._count(f"the launcher of {name} starts")
            if node.task is None:
                driver._start_worker(node)
                await self._count(f"the worker of {name} starts")
            node.gate.clear()
        await driver._quiet()

    def _horizon(self) -> float:
        """How far the clocks may go on for a deadline that does something: past what the parts wait
        for, and to where the script of an engine that holds ends its hold."""
        holds = [one.releases_at for one in self.driver.engines]
        return max(self._busy + QUIET_WINDOW, *(one for one in holds if one is not None), 0.0)

    def _move(self) -> tuple[str | None, bool]:
        """Make the first move there is, in the order of PRD F: its label, and whether it is a
        transition whatever it changes. A heartbeat, a worker's step and a launcher's answer to a worker
        that only asks are one only when they change something."""
        for move in (
            lambda: self._deliver("controller", hellos=False),
            lambda: self._deliver("controller", hellos=True),
            lambda: self._deliver("worker"),
            self._send,
            self._dispatch,
            self._command,
            self._step,
            self._reconnect,
            self._answer,
            self._look,
            self._engine,
            self._scan,
        ):
            label = move()
            if label is not None:
                unsure = move in (self._send, self._command, self._step, self._answer)
                return label, not unsure and not label.startswith("deliver heartbeat ")
        return None, False

    def _deliver(self, side: str, *, hellos: bool | None = None) -> str | None:
        driver = self.driver
        for wire in driver.wires:
            queue = wire.queued[side]
            if wire.ends[side].dead:
                queue.clear()
            if not queue:
                continue
            kind = _frame(queue[0]).get("type", "the link's end")
            if hellos is None or (kind == "hello") is hellos:
                driver._hand(wire, side)
                return f"deliver {kind} to the {side} of {wire.node}'s link"
        return None

    def _send(self) -> str | None:
        sent = self.driver.turn("send")
        return None if sent is None else f"the controller sends {sent[0]} {sent[1]}"

    def _dispatch(self) -> str | None:
        """The controller sends the assignments of the jobs queued."""
        driver = self.driver
        controller = driver.control.controller
        eligible = {(installation, link.link) for installation, link in controller.links.items() if link.eligible}
        stands = (driver.observer.admission()["generation"], eligible)
        if stands == self._dispatched:
            return None
        if driver.dispatch():
            return "the controller dispatches"
        self._dispatched = stands
        return None

    def _command(self) -> str | None:
        name = self.driver.command_turn()
        return None if name is None else f"{name} takes a step on a command"

    def _step(self) -> str | None:
        worked = self.driver.turn("work")
        return None if worked is None else " ".join(worked)

    def _reconnect(self) -> str | None:
        """Let one worker dial, but not under the stop, and not an installation whose last `hello` was
        refused and would be the same again."""
        driver = self.driver
        waiting = [name for name, node in driver.nodes.items() if node.dialling and not node.gate.is_set()]
        if not waiting or (driver.observer.catalogue().stop and not self.stopped_dials_are_work):
            return None
        turned_away = refused_nodes(driver)
        for name in waiting:
            node = driver.nodes[name]
            if name not in turned_away or node.said != driver.root_of(name):
                driver.let_dial(name)
                return f"{name} dials"
        return None

    def _answer(self) -> str | None:
        answered = self.driver.turn("launcher")
        return None if answered is None else "the launcher of {} answers a {}".format(*answered)

    def _look(self) -> str | None:
        return "a launcher looks" if self.driver._poll_launchers() else None

    def _engine(self) -> str | None:
        return "an engine steps" if self.driver._step_an_engine() else None

    def _scan(self) -> str | None:
        name = self.driver.scan_turn()
        return None if name is None else f"{name} scans"

    def _state(self) -> tuple[Any, ...]:
        """What a move that does something changes. A heartbeat, a timer nothing waits for and a read
        change none of it."""
        driver = self.driver
        fresh = driver.tap.since(self._read)
        for record in fresh:
            self._work += not (record["event"] in ("send", "delivery") and record.get("type") == "heartbeat")
        self._read += len(fresh)
        queued = sum(
            not _beat(message)
            for wire in driver.wires
            for side, queue in wire.queued.items()
            if not wire.ends[side].dead
            for message in queue
        )
        engines = tuple(
            (one.engine.held, len(os.listdir(inbox)) if os.path.isdir(inbox) else 0)
            for one in driver.engines if one.alive
            for inbox in (engine_records.inbox_dir(one.engine.run_dir, one.epoch),)
        )
        return self._work, queued, driver.tap.written, driver.observer.admission()["generation"], engines


async def drain(
    driver: Driver,
    *,
    bound: int = DRAIN_BOUND,
    prefix: Sequence[scheduling.Step] = (),
    rejected_stop_refused_reconnect_is_work: bool = False,
) -> list[str]:
    """Drain the state the driver stands at; the transitions taken, by their labels. `prefix` is the
    steps that led there, told with a failure.

    `DrainFailed` when an invariant breaks on the way, when the state is still busy after `bound`
    transitions, when it quiesces unsettled, or when a cause due by the drain's end is not there.

    `rejected_stop_refused_reconnect_is_work` takes the rule F.2 row 78 rejects, for its control: a
    dial the stop will refuse is let through and counted.
    """
    one = _Drain(driver, bound, prefix, rejected_stop_refused_reconnect_is_work)
    await one.run()
    durable = observed.read_durable(driver.observer, driver.run_roots())
    problems = [*driver.causes.drain_end(durable), *settled(driver)]
    if problems:
        raise one.failed("quiescent and not settled: " + "; ".join(problems))
    return one.moves
