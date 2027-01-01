"""The schedule driver (PRD F.1): the real controller and two nodes in one process, fault by fault.

The test that composes it hands it the real modules (`Parts`), a directory and a way to replace a
module's attribute for the test's length. The driver starts a controller on a new catalogue and, for
each node of `schedule.NODES`, a worker (its own ``serve_forever``) and a launcher on a run root, and
then executes `schedule.Step`s on them.

* **Links** are in memory, through a `proxy.FrameProxy`. A frame stands queued until the driver hands
  it to its end; a worker's dial waits until a `reconnect` step lets it through.
* **Clocks** are fake, one per process, all reading the same time. Time passes only in `advance` and
  `reconnect`, deadline by deadline.
* **Engines** are `engine.FakeEngine`s, each beside a stand-in process (``cat``) that shares its run
  lock, so the launcher sees a pid, a lock holder and a signal as it would of a process of its own.
* **A process death** discards that process's objects, its clock and its timers with them, and opens
  new ones from what is on disk. At a barrier the death happens where the step says.

After each step the driver settles: it delivers, steps engines and polls launchers, one **transition**
at a time and in that order, until nothing is left to do. After every transition it looks at what is
durable and asks the oracles J1 to J8; `OracleFailed` names what they found. J7 is asked after each of
the controller's commits too. The locks the tap tells of are compared with the kernel's as well.

`patch` replaces what makes a run of the real parts differ from another: ``uuid.uuid4`` draws from
the seed, a signal to an engine's stand-in ends its engine at once, and the worker's dial and
launcher connection are the driver's.
"""

from __future__ import annotations

import asyncio
import os
import random
import signal
import sqlite3
import subprocess
import uuid
from collections import Counter, deque
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from websockets.exceptions import ConnectionClosedError
from websockets.protocol import State

from ralphd.dist.lock import LockState, RunLock, read_lock
from ralphd.dist.protocol import codec, engine_records, transport
from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake import injections
from ralphd.testing.distfake import observer as observed
from ralphd.testing.distfake import schedule as scheduling
from ralphd.testing.distfake import tap as tapped
from ralphd.testing.distfake.causes import Causes
from ralphd.testing.distfake.children import BarrierFilesystem
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.engine import FakeEngine, record_kill
from ralphd.testing.distfake.fs import StandInLock
from ralphd.testing.distfake.oracles import (
    Epochs,
    Standing,
    Streams,
    Verdicts,
    j1_one_launch,
    j3_commands_once,
    j8_abort_gate,
)
from ralphd.testing.distfake.proxy import FrameProxy, LinkRefused, of_opening, of_type, peer_of

CONTROLLER = tapped.CONTROLLER

HEARTBEAT, DEADLINE, RETRANSMIT = 5, 15, 5
BACKOFF_BASE, BACKOFF_CEILING = 1, 4
LAUNCH_TIMEOUT = 30
# when an engine nobody finishes ends its hold by itself, in seconds: past what most schedules advance
HOLD_TIMEOUT = 120
# how far past a step's last move the clocks go on by themselves, in seconds
SETTLE_TIME = 1.0
# the moves one settle may take, and the turns of the event loop one move may
MOVES = 2000
TURNS = 10_000

ACKS = ("link_ack", "event_ack", "evidence_ack")
DATA = ("assignment", "resend", "command", "lookup", "accepted", "live", "events", "finished", "result", "evidence")

# whose turns there are to wait for: the controller's sends, a worker's steps on a command, its other
# steps, a launcher's answers
STAGES = ("send", "command", "work", "launcher")

_CLOSED = None  # a queue item: the connection is gone, or its peer sends nothing more


@dataclass(frozen=True)
class Parts:
    """The real modules and classes the composing test hands the driver."""

    controller: type  # controller.controller.Controller
    ledger: type  # controller.ledger.Ledger
    links: Any  # controller.links
    admin_server: Any  # controller.admin_server
    controller_start: Any  # controller.start
    assignments: Any  # controller.assignments
    launcher: Any  # launcher.launcher
    worker: type  # worker.worker.Worker
    worker_start: Any  # worker.start
    records: type  # worker.records.WorkerRecords
    launches: type  # worker.launch.Launches
    init_catalogue: Callable[[str], object]  # a fresh catalogue with its journal and mark


class ProcessDied(BaseException):
    """A process dies here. No handler of the code under test takes it for an error of its own."""


class OracleFailed(AssertionError):
    pass


class Halted(BaseException):
    """The driver stands at the transition it was told to halt at (`Driver.halt_at`). No handler of
    the code under test takes it for an error."""


def default_script() -> dict[str, Any]:
    return {"events": 3, "hold_at": 1, "hold_timeout": HOLD_TIMEOUT}


class Driver:
    def __init__(
        self,
        parts: Parts,
        directory: str | os.PathLike[str],
        *,
        seed: int,
        patch: Callable[[Any, str, Any], None],
    ) -> None:
        self.parts = parts
        self.directory = Path(directory)
        self.patch = patch
        self.chance = random.Random(seed)
        self.now = 0.0
        self.world = FakeClock()  # the tap's
        self.engine_clock = FakeClock()
        self.proxy = FrameProxy(seed=seed % 2**32)
        # in a directory of its own, so that the journal's and the mark's, which lie beside that one, are
        # within the driver's
        self.catalogue = str(self.directory / "data" / "catalogue.db")
        self.done: Counter[str] = Counter()  # the steps that did something
        self.reached: Counter[str] = Counter()  # the barriers a process died at
        self.transitions = 0
        self.halt_at: int | None = None  # raise `Halted` after this transition, its checks made
        # False, set before `start`: nothing is synced to disk, neither by `os.fsync` nor by the
        # catalogue. A process death here discards objects and loses nothing that was written.
        self.synced = True
        # False, set before `start`: a replay that only observes. No oracle is asked after a transition
        self.judging = True
        self.control: _Control | None = None
        self.nodes: dict[str, _Node] = {name: _Node(name, self.directory / name) for name in scheduling.NODES}
        self.retired: list[Path] = []  # the run roots of installations replaced
        self.engines: list[_Engine] = []
        self.announced: dict[str, dict[str, Any]] = {}  # each installation's last `connect` the controller got
        self.wires: list[_Wire] = []
        self.foreign: dict[tuple[str, str], RunLock] = {}  # (run, node) -> an unrelated holder's lock
        self.requests: list[dict[str, Any]] = []  # the commands and aborts asked
        self.retried: list[tuple[str, ...]] = []  # the ids of each retry, two of a concurrent one
        self.asked: list[asyncio.Task[dict[str, Any]]] = []
        self.rules: list[Any] = []  # the frame faults set, each with how often it was `applied`
        # node -> the (kind, run) evidence the manifest of its next `hello` is to carry
        self.plants: dict[str, list[tuple[str, str]]] = {}
        self.planted: list[injections.Planted] = []  # the evidence that was in fact put there
        self.late = 0  # the delayed frames that arrived over a later link than they were sent on
        self._commands = 0
        self._armed: str | None = None  # the controller's barrier
        self._dying: list[tuple[str, str | None]] = []  # (role, node) to kill at the next move
        self.tap: Any = None
        self.observer: Any = None
        self.standing: Standing | None = None  # J7, asked after each commit too
        self._found: list[str] = []  # what it found between two looks
        # True: what a process would do next by itself waits for its turn, which the drain gives it
        # (`turn`, `command_turn`, `scan_turn`)
        self.paced = False
        self.turns: dict[str, deque[_Turn]] = {stage: deque() for stage in STAGES}
        self._failed: list[Exception] = []  # what failed in a worker's step taken at its turn

    # ---- the composition -------------------------------------------------------------------------

    async def start(self) -> None:
        """A new catalogue with both nodes registered, every process running and every node linked."""
        ids = random.Random(self.chance.random())
        self.patch(uuid, "uuid4", lambda: uuid.UUID(int=ids.getrandbits(128), version=4))
        if not self.synced:
            self.patch(os, "fsync", lambda fd: None)
        self.patch(transport, "dial", self._dial)
        self.patch(signal, "pidfd_send_signal", self._signalling(signal.pidfd_send_signal))
        self.patch(self.parts.worker_start, "LauncherClient", self._client)
        self.patch(self.parts.worker_start, "Launches", self._launches)
        self._real_commands = self.parts.worker_start.Commands
        self.patch(self.parts.worker_start, "Commands", self._command_work)
        self._real_ingestor = self.parts.worker_start.Ingestor
        self.patch(self.parts.worker_start, "Ingestor", self._ingestion)
        self._real_session = self.parts.worker_start.Session
        self.patch(self.parts.worker_start, "Session", self._session)
        delivery = self.parts.links.delivery
        self.patch(delivery, "retransmit", self._retransmitting(delivery.retransmit))

        Path(self.catalogue).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = self.parts.controller_start.take_lock(self.catalogue)
        try:
            self.parts.init_catalogue(self.catalogue)
        finally:
            lock.release()
        self.observer = observed.Observer(self.catalogue)
        self.tap = tapped.Tap(clock=self.world, snapshot=self.observer.admission, observer=self.observer)
        self._start_controller()
        self._oracles()
        for node in self.nodes.values():
            node.identity = self.parts.worker_start.init_installation(str(node.state), str(node.run_root))
            await self._ask("register", node=node.name, identity=node.identity)
            self._start_launcher(node)
            self._start_worker(node)
        await self.settle()
        await self._step_reconnect(tuple(self.nodes))
        await self.settle()

    def _oracles(self) -> None:
        self.streams, self.epochs = Streams(), Epochs()
        self.causes = Causes(self.observer.catalogue())
        self.verdicts, self.standing = Verdicts(), Standing()
        self._looked = 0  # the tap's records the epochs oracle has read

    async def replace_installation(self, name: str) -> None:
        """A fresh installation takes the node's name, and dials. The registered one is gone, its
        engines left to run in its run root, which the oracles go on reading."""
        node = self.nodes[name]
        await self._stop_worker(node)
        self._stop_launcher(node)
        self.tap.died(f"worker:{name}")
        self.tap.died(f"launcher:{name}")
        self.retired.append(node.run_root)
        fresh = self.directory / name / f"installation-{len(self.retired)}"
        node.state, node.run_root = fresh / "state", fresh / "runs"
        node.identity = self.parts.worker_start.init_installation(str(node.state), str(node.run_root))
        self._start_launcher(node)
        self._start_worker(node)
        await self._moved()
        await self.settle()
        await self._step_reconnect((name,))
        await self.settle()

    def run_roots(self) -> list[Path]:
        """Every run root there has been."""
        return [*(node.run_root for node in self.nodes.values()), *self.retired]

    async def close(self) -> None:
        for task in self.asked:
            task.cancel()
        if self.control is not None:
            await self._stop_controller()
        for node in self.nodes.values():
            await self._stop_worker(node)
            self._stop_launcher(node)
        await asyncio.gather(*self.asked, return_exceptions=True)
        for engine in self.engines:
            engine.discard()
        for held in self.foreign.values():
            held.release()
        if self.observer is not None:
            self.observer.close()

    # ---- running steps ---------------------------------------------------------------------------

    async def run(self, steps: Iterable[scheduling.Step]) -> None:
        for one in steps:
            await self.apply(one)

    async def run_schedule(
        self, schedule: scheduling.Schedule, steps: Iterable[scheduling.Step], node: str
    ) -> None:
        """Run a seeded schedule; `ScheduleFailed` names it, the steps run and the pytest id `node`
        that replays it."""
        ran: list[scheduling.Step] = []
        for one in steps:
            ran.append(one)
            try:
                await self.apply(one)
            except (Exception, ProcessDied) as exc:
                why = f"{type(exc).__name__}: {exc}"
                raise scheduling.ScheduleFailed(schedule, ran, node, why) from exc

    async def apply(self, one: scheduling.Step) -> bool:
        """Execute one step and settle. Whether it did anything: one that finds nothing to act on
        does nothing.

        Injected evidence that was lost with the controller, dead at its armed barrier before it committed
        a cause, is told to the next one: the evidence stands, whoever died."""
        armed, put = self._armed, len(self.planted)
        acted = await getattr(self, f"_step_{one.name}")(*one.args)
        if acted:
            self.done[one.name] += 1
        await self._moved()
        await self.settle()
        if armed is not None and self._armed is None and len(self.planted) > put:
            if lost := injections.unraised(self.observer.catalogue(), self.planted[put:]):
                await injections.tell_again(self, lost)
                await self._moved()
                await self.settle()
        return bool(acted)

    async def settle(self, *, horizon: float | None = None) -> None:
        """Make every move there is to make, one at a time, looking after each.

        With nothing left to do, the clocks go on to a timer due within `SETTLE_TIME` of the call
        (a worker's look for a command's reply, an ingestion's next pass), or to `horizon`.
        """
        until = self.now + SETTLE_TIME if horizon is None else horizon
        for _ in range(MOVES):
            await self._quiet()
            if self._dying:
                await self._bury()
            elif not (self._deliver() or self._step_an_engine() or self._poll_launchers()):
                deadline = self._next_deadline()
                if deadline is None or deadline > until:
                    self._crashed()
                    return
                self._advance_clocks(deadline)
            await self._moved()
        raise AssertionError(f"the schedule never fell quiet in {MOVES} moves")

    async def _quiet(self) -> None:
        """Turn the event loop until nothing but this task is ready to run."""
        loop = asyncio.get_running_loop()
        for _ in range(TURNS):
            await asyncio.sleep(0)
            if not loop._ready:
                return
        raise AssertionError("the event loop never fell quiet")

    async def _moved(self) -> None:
        """End one transition: bury what it killed, so the look that follows knows of the death."""
        await self._quiet()
        if self._dying:
            await self._bury()
        self._transition()

    def _transition(self) -> None:
        self.transitions += 1
        problems, self._found = [*self._found, *self.look()], []
        if problems:
            raise OracleFailed(f"after transition {self.transitions}: " + "; ".join(problems))
        self._check_locks()
        if self.transitions == self.halt_at:
            self.halt_at = None
            raise Halted

    def _check_locks(self) -> None:
        """Fail where the tap, all that J5 knows a lock by, tells another holder than the kernel does."""
        if not self.judging:
            return  # no oracle reads the tap's locks
        told = {where for where, _ in self.causes.held}
        for run_root in self.run_roots():
            for run in _names(run_root):
                if run.startswith("."):
                    continue  # the launcher's own, and the marker
                run_dir = os.path.normpath(run_root / run)
                if (read_lock(run_dir) is LockState.HELD) != (run_dir in told):
                    raise AssertionError(
                        f"after transition {self.transitions}: the tap has the lock of {run_dir}"
                        f" {'held' if run_dir in told else 'free'}, and it is not"
                    )

    def look(self) -> list[str]:
        """What the oracles find in what is durable now; nothing where the driver is not `judging`."""
        if not self.judging:
            return []
        durable = observed.read_durable(self.observer, self.run_roots())
        records = self.tap.records
        fresh, self._looked = records[self._looked:], len(records)
        return [
            *j1_one_launch(durable, records),
            *self.streams.observe(durable),
            *j3_commands_once(durable, records),
            *self.epochs.observe(durable.catalogue, fresh),
            *self.causes.observe(durable, records),
            *self.verdicts.observe(durable, records),
            *self.standing.observe(durable, records),
            *j8_abort_gate(records),
        ]

    async def _bury(self) -> None:
        """Kill what a barrier has marked and open it again from what is on disk."""
        while self._dying:
            role, name = self._dying.pop(0)
            if role == CONTROLLER:
                await self._restart_controller()
            elif role == "worker":
                await self._restart_worker(self.nodes[name])
            else:
                self._restart_launcher(self.nodes[name])

    def _die(self, role: str, name: str | None = None) -> None:
        if (role, name) not in self._dying:
            self._dying.append((role, name))

    def _reach_worker(self, node: _Node, barrier: str) -> None:
        """Mark the node's worker dying when it is to die at `barrier`."""
        if node.armed["worker"] == barrier:
            node.armed["worker"] = None
            self.reached[barrier] += 1
            self._die("worker", node.name)

    def _crashed(self) -> None:
        """A process or a link handler that ended by an error of its own fails the schedule."""
        for error in self._failed:
            raise AssertionError(f"a process failed by itself: {error!r}") from error
        ran = [node.task for node in self.nodes.values() if node.task is not None]
        if self.control is not None:
            ran += self.control.tasks + self.asked
        for task in ran:
            if task.done() and not task.cancelled() and task.exception() is not None:
                if task in self.asked and isinstance(task.exception(), ProcessDied):
                    continue  # its controller died in it: the reply is lost
                raise AssertionError(f"a process failed by itself: {task.exception()!r}") from task.exception()

    # ---- moves -----------------------------------------------------------------------------------

    def _deliver(self) -> bool:
        """Hand the oldest queued frame to its end: the controller's first, each link in send order."""
        for side in ("controller", "worker"):
            for wire in self.wires:
                queue, end = wire.queued[side], wire.ends[side]
                if end.dead:
                    queue.clear()
                if queue:
                    self._hand(wire, side)
                    return True
        return False

    def _hand(self, wire: _Wire, side: str) -> None:
        """Hand the oldest frame queued to the `side` end of a link to that end."""
        message = wire.queued[side].popleft()
        end = wire.ends[side]
        if message is _CLOSED:
            end.lost()
        else:
            actor = CONTROLLER if side == "controller" else f"worker:{wire.node}"
            self.tap.delivered(actor, message, injected=message in wire.forged)
            end.inbox.put_nowait(message)

    async def _turn(self, stage: str, node: str, what: str) -> None:
        """Wait for the turn of `stage`, one of `STAGES`, to do `what`."""
        if self.paced:
            turn = _Turn(node, what)
            self.turns[stage].append(turn)
            await turn.come

    def turn(self, stage: str) -> tuple[str, str] | None:
        """Let what has waited longest for a turn of `stage` go on; its node and what it does."""
        while self.turns[stage]:
            turn = self.turns[stage].popleft()
            if turn.waits:
                turn.come.set_result(None)
                return turn.node, turn.what
        return None

    def command_turn(self) -> str | None:
        """Let a worker take one step on a command: handle one that arrived, or look for the answer of
        one it carries out, when its next look is due or anything was written since its last; its node."""
        if (taken := self.turn("command")) is not None:
            return taken[0]
        for node in self.nodes.values():
            for look in node.looks:
                if (look.due or look.written != self.tap.written) and not look.woken.done():
                    look.woken.set_result(None)
                    return node.name
        return None

    def dispatch(self) -> bool:
        """The controller dispatches what is queued, as it does after a submission or a welcome; whether
        there was anything."""
        written = len(self.tap.records)
        self.parts.assignments.dispatch(self.control.controller, self.control.ledger)
        return len(self.tap.records) != written

    def let_dial(self, name: str) -> None:
        """Let the node's worker dial."""
        self.nodes[name].gate.set()

    def scan_turn(self) -> str | None:
        """Let the scan of one new link begin; its node."""
        for node in self.nodes.values():
            if node.scan is not None and not node.scan.is_set():
                node.scan.set()
                return node.name
        return None

    def unpaced(self) -> None:
        """Nothing waits for a turn any more."""
        self.paced = False
        for stage in STAGES:
            while self.turn(stage) is not None:
                pass
        while self.command_turn() is not None or self.scan_turn() is not None:
            pass

    def _step_an_engine(self) -> bool:
        for engine in self.engines:
            if engine.step():
                self.nodes[engine.node].wake()
                return True
        return False

    def _poll_launchers(self) -> bool:
        for node in self.nodes.values():
            if node.launcher is None:
                continue
            written = len(self.tap.records)
            try:
                node.launcher.poll()
            except ProcessDied:
                self._die("launcher", node.name)
                return True
            if len(self.tap.records) != written:
                node.wake()
                return True
        return False

    # ---- time ------------------------------------------------------------------------------------

    def _clocks(self) -> list[FakeClock]:
        found = [self.world, self.engine_clock]
        if self.control is not None:
            found.append(self.control.clock)
        for node in self.nodes.values():
            found += [clock for clock in (node.clock, node.launcher_clock) if clock is not None]
        return found

    def _next_deadline(self) -> float | None:
        found = [clock.next_deadline() for clock in self._clocks()]
        return min((one for one in found if one is not None), default=None)

    def _advance_clocks(self, target: float) -> None:
        self.now = target
        for clock in self._clocks():
            try:
                clock.advance(max(0.0, target - clock.monotonic()))
            except ProcessDied:
                pass  # marked by whoever raised it

    async def _pass_time(self, until: float) -> None:
        """Move every clock to `until`, settling at each deadline on the way."""
        for _ in range(MOVES):
            deadline = self._next_deadline()
            target = until if deadline is None or deadline > until else deadline
            self._advance_clocks(target)
            await self._moved()
            await self.settle(horizon=self.now)
            if target >= until:
                return
        raise AssertionError("time never got there")

    def _clock(self) -> FakeClock:
        return FakeClock(start=self.now)

    # ---- the controller ---------------------------------------------------------------------------

    def _start_controller(self) -> None:
        parts, driver = self.parts, self

        class Trapped(sqlite3.Connection):
            writing: set[str] = set()
            decided = False  # whether the change in progress has passed its "before" point

            def reach_before(self) -> None:
                if not self.decided:
                    self.decided = True
                    driver._reach_commit("before", self.writing)

            def execute(self, sql, *parameters):
                if sql.startswith("BEGIN"):
                    self.writing, self.decided = set(), False
                else:
                    self.writing = self.writing | _commit_of(sql)
                if sql != "COMMIT":
                    return super().execute(sql, *parameters)
                self.reach_before()
                done = super().execute(sql, *parameters)
                driver._committed()
                driver._reach_commit("after", self.writing)
                return done

        def connect(*args, **options):
            options.setdefault("check_same_thread", False)
            return sqlite3.connect(*args, factory=Trapped, **options)

        lock = parts.controller_start.take_lock(self.catalogue)
        conn = parts.controller_start.open_catalogue(self.catalogue, connect=connect)
        if not self.synced:
            conn.execute("PRAGMA synchronous=OFF")
        clock = self._clock()
        controller = parts.controller(clock=clock, retransmit_interval=RETRANSMIT, node_auth="none")
        self.tap.links(controller)
        # counted, so that J5 knows of a commit that wrote nothing in a delivery the controller died in
        ledger = parts.ledger(observed.counted(conn), die=self._commit_failed)
        # a change is decided once it is in the journal and counted by the mark (P.2.2): a death "before"
        # it comes ahead of that, one between the mark and the catalogue being a crash point's own test
        append = ledger._journal

        def dying_before(*args):
            conn.reach_before()
            return append(*args)

        ledger._journal = dying_before
        admin = parts.admin_server.Admin(controller, ledger, catalogue=self.catalogue)
        self.control = _Control(lock, conn, clock, controller, ledger, admin)
        self.tap.started(CONTROLLER)

    def _reach_commit(self, side: str, writing: set[str]) -> None:
        if self._armed is None:
            return
        armed_side, _, what = self._armed.partition("_")
        if side == armed_side and what in writing:
            self.reached[self._armed] += 1
            self._armed = None
            self._die(CONTROLLER)
            raise ProcessDied(f"at {side}_{what}")

    def _committed(self) -> None:
        """J7 after one commit: a delivery that releases several frames commits each in turn, and one
        that holds a run comes after those applied before it."""
        if self.standing is not None:
            durable = observed.Durable(self.observer.catalogue())
            self._found += self.standing.observe(durable, self.tap.records)

    def _commit_failed(self, detail: str) -> None:
        if (CONTROLLER, None) not in self._dying:
            raise AssertionError(f"a commit failed by itself: {detail}")
        raise ProcessDied(detail)

    async def _stop_controller(self) -> None:
        control, self.control = self.control, None
        control.conn.close()  # what was not committed is rolled back
        control.controller.links = {}  # what runs as the tasks are cancelled finds no link
        for task in control.tasks:
            task.cancel()
        for task in self.asked:  # a request in flight loses its reply
            task.cancel()
        await asyncio.gather(*control.tasks, *self.asked, return_exceptions=True)
        control.lock.release()
        for wire in self.wires:
            wire.queued["controller"].clear()
            wire.ends["controller"].abort()

    async def _restart_controller(self) -> None:
        await self._stop_controller()
        self.tap.died(CONTROLLER)
        self._start_controller()

    async def _ask(self, verb: str, **arguments: Any) -> dict[str, Any] | None:
        """One admin request; its reply, or ``None`` while it waits or when it was lost."""
        line = socket_line.line({"verb": verb, **arguments})
        task = asyncio.ensure_future(self.control.admin.handle(line))
        self.asked.append(task)
        await self._quiet()
        return _result(task)

    def replies(self) -> list[dict[str, Any]]:
        """Each admin reply that came."""
        return [found for found in map(_result, self.asked) if found is not None]

    # ---- the launchers and their engines -----------------------------------------------------------

    def _start_launcher(self, node: _Node) -> None:
        actor = f"launcher:{node.name}"
        module = self.parts.launcher
        node.run_root.mkdir(parents=True, exist_ok=True)
        node.launcher_clock = self._clock()
        states = os.path.join(os.path.abspath(node.run_root), module.STATE_DIR)
        barrier = _Barrier(self, node)
        launcher = module.Launcher(
            run_root=node.run_root,
            engine_command=["engine"],
            launch_timeout=LAUNCH_TIMEOUT,
            clock=node.launcher_clock,
            fs=self.tap.filesystem(actor, BarrierFilesystem(states, module.NEVER_STARTED, barrier)),
            spawn=self.tap.spawn(actor, self._spawning(node, barrier)),
        )
        try:
            launcher.open()
        except ProcessDied:  # in its reconciliation
            self._die("launcher", node.name)
            return
        node.launcher = self.tap.launcher(actor, launcher)
        self.tap.started(actor)

    def _stop_launcher(self, node: _Node) -> None:
        launcher, node.launcher = node.launcher, None
        node.launcher_clock = None
        if launcher is not None:
            launcher.close()

    def _restart_launcher(self, node: _Node) -> None:
        self._stop_launcher(node)
        self.tap.died(f"launcher:{node.name}")
        self._start_launcher(node)

    def _spawning(self, node: _Node, barrier: _Barrier) -> Callable[[Sequence[str]], Any]:
        def spawn(argv: Sequence[str]) -> Any:
            barrier.reach("spawn")
            launch = engine_records.read_launch_argument(argv[-1])
            engine = _Engine(self, node.name, launch, list(argv))
            self.engines.append(engine)
            self._reach_worker(node, "before_source")  # it starts, and writes its source, at a later move
            barrier.reach("spawned")
            return engine

        return spawn

    def _signalling(self, real: Callable[..., Any]) -> Callable[..., Any]:
        def send(handle: int, number: int, *rest: Any) -> None:
            with open(f"/proc/self/fdinfo/{handle}", encoding="ascii") as info:
                pid = next(int(line.split()[1]) for line in info if line.startswith("Pid:"))
            real(handle, number, *rest)
            for engine in self.engines:
                if engine.pid == pid:
                    engine.signalled(number)

        return send

    def engine_of(self, run: str) -> _Engine | None:
        """The run's engine that has not ended, when there is one."""
        return next((one for one in reversed(self.engines) if one.run == run and one.alive), None)

    # ---- the workers -------------------------------------------------------------------------------

    def _start_worker(self, node: _Node) -> None:
        actor, start = f"worker:{node.name}", self.parts.worker_start
        records = self.tap.store(actor, self.parts.records(node.state, fs=self.tap.filesystem(actor)))
        node.store = records
        records.begin_command = self._beginning(node, records.begin_command)
        node.clock = self._clock()
        node.lock = start.sole_worker(str(node.state))
        node.lock.__enter__()
        installation = start.check_installation(str(node.state), str(node.run_root))
        worker = self.parts.worker(clock=node.clock, store=records, jitter=lambda: 0.0)
        config = {
            "node": node.name,
            "controller_url": f"ws://{node.name}.invalid:1",
            "state_dir": str(node.state),
            "run_root": str(node.run_root),
            "launcher_socket": node.name,
            "ca_file": None,
            "heartbeat_interval": HEARTBEAT,
            "heartbeat_deadline": DEADLINE,
            "backoff_base": BACKOFF_BASE,
            "backoff_ceiling": BACKOFF_CEILING,
            "retransmit_interval": RETRANSMIT,
        }
        node.gate = asyncio.Event()
        self.tap.started(actor)
        node.task = asyncio.ensure_future(start.serve_forever(worker, config, installation))

    def _beginning(self, node: _Node, begin: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        """A worker armed with `AFTER_BEGIN` dies with its ``begin`` of a command durable and nothing
        of the command done."""

        async def begun(*arguments: Any) -> Any:
            logged = await begin(*arguments)
            if node.armed["worker"] == scheduling.AFTER_BEGIN:
                self._reach_worker(node, scheduling.AFTER_BEGIN)
                raise ProcessDied(f"the worker of {node.name} after its begin")
            return logged

        return begun

    async def _stop_worker(self, node: _Node) -> None:
        task, node.task = node.task, None
        if task is None:
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        node.lock.__exit__(None, None, None)
        node.clock, node.wake_ingestor = None, None

    async def _restart_worker(self, node: _Node) -> None:
        await self._stop_worker(node)
        self.tap.died(f"worker:{node.name}")
        self._start_worker(node)

    def _launches(self, **options: Any) -> Any:
        node = self._node_of(options["store"])
        node.wake_ingestor = options.get("taken")
        return self.tap.launches(f"worker:{node.name}", self.parts.launches(**options))

    def _command_work(self, **options: Any) -> Any:
        """A worker's command work, on a clock whose sleeps `command_turn` ends early. A command that
        arrived is handled at its turn."""
        node = self._node_of(options["store"])
        node.looks = []
        commands = self._real_commands(**{**options, "clock": _Looking(self, node, options["clock"])})
        received = commands._received

        async def at_its_turn(*frame: Any) -> Any:
            await self._turn("command", node.name, "handles a command")
            return await received(*frame)

        commands._received = at_its_turn
        return commands

    def _ingestion(self, **options: Any) -> Any:
        """A worker's ingestion, each look of which waits for its turn."""
        node = self._node_of(options["store"])
        ingestor = self._real_ingestor(**options)
        ingest = ingestor.ingest

        async def at_its_turn() -> bool:
            if self.paced:
                await self._turn("work", node.name, "ingests")
                ingestor._wake.clear()  # this look comes after every wake so far
            return await ingest()

        ingestor.ingest = at_its_turn
        return ingestor

    def _session(self, **options: Any) -> Any:
        """A link's session. What it says of its own on a frame (the events the frame made room for, a
        frame asked for again) and what it repeats at an interval waits for the worker's turn; the
        acknowledgement of a frame does not."""
        node = self._node_of(options["store"])
        session = self._real_session(**options)
        handle, publish, repeat = session.handle, session.publish, session._repeat
        handling: asyncio.Task[Any] | None = None
        publishing = False

        async def later(what: str, step: Callable[[], Awaitable[None]]) -> None:
            nonlocal publishing
            await self._turn("work", node.name, what)
            if step is publish:
                publishing = False
            try:
                await step()
            except (*transport.LINK_ERRORS, transport.TransportRefusal):
                pass  # the link is over, as whoever serves it finds
            except Exception as exc:
                self._failed.append(exc)

        async def handled(message: str) -> None:
            nonlocal handling
            if self.paced and of_type("nack")(message):
                session._spawn(later("sends again", lambda: handle(message)))
                return
            handling = asyncio.current_task()
            try:
                await handle(message)
            finally:
                handling = None

        async def published() -> None:
            nonlocal publishing
            if not self.paced or asyncio.current_task() is not handling:
                await publish()
            elif not publishing:
                publishing = True
                session._spawn(later("publishes", publish))

        async def repeated() -> None:
            await self._turn("work", node.name, "repeats")
            await repeat()

        session.handle, session.publish, session._repeat = handled, published, repeated
        return session

    def _node_of(self, store: Any) -> _Node:
        return next(one for one in self.nodes.values() if str(one.state) == store.state_dir)

    def _client(self, *, socket_path: str, run_root: str, identity: str) -> _Client:
        return _Client(self, self.nodes[os.fspath(socket_path)], identity)

    # ---- the links ---------------------------------------------------------------------------------

    async def _dial(self, url: str, **options: Any) -> Any:
        node = self.nodes[url.removeprefix("ws://").partition(".")[0]]
        node.dialling = True
        try:
            await node.gate.wait()
        finally:
            node.dialling = False
        node.gate.clear()
        if self.control is None:
            raise ConnectionRefusedError("no controller")
        wire = _Wire(self, node.name)
        try:
            wire.link = self.proxy.open(node.name, wire.ends["worker"], wire.ends["controller"])
        except LinkRefused as exc:
            raise ConnectionRefusedError(str(exc)) from None
        self.wires.append(wire)
        control = self.control
        serving = self.parts.links.serve_link(
            control.controller, control.ledger, DEADLINE,
            _Welcoming(self, node.name, self.tap.connection(wire.ends["controller"])), interval=HEARTBEAT,
        )
        control.tasks.append(asyncio.ensure_future(serving))
        if self.paced:
            node.scan = asyncio.Event()
            try:
                await node.scan.wait()
            finally:
                node.scan = None
        return wire.ends["worker"]

    def _retransmitting(self, retransmit: Callable[..., bool]) -> Callable[..., bool]:
        """The controller's retransmissions, for a nack or at an interval: sends, each at its turn."""

        def sending(controller: Any, ledger: Any, link: Any, numbers: Iterable[int]) -> bool:
            if not self.paced:
                return retransmit(controller, ledger, link, numbers)

            async def later() -> None:
                await self._turn("send", link.node, "a retransmission")
                retransmit(controller, ledger, link, numbers)

            self.control.tasks.append(asyncio.ensure_future(later()))
            return True

        return sending

    def root_of(self, name: str) -> tuple[Any, ...]:
        """What a node's run root holds and which of its locks are held: what a `hello`'s entries are
        read from."""
        root = self.nodes[name].run_root
        found: list[tuple[Any, ...]] = []
        for directory, _, names in os.walk(root):
            for one in names:
                status = os.stat(os.path.join(directory, one))
                found.append((directory, one, status.st_ino, status.st_size))
        for run in _names(root):
            if not run.startswith(".") and os.path.isdir(root / run):
                found.append((run, read_lock(root / run)))
        return tuple(sorted(found, key=repr))

    def wire(self, node: str) -> _Wire | None:
        """The node's newest link, while both its ends stand."""
        found = next((one for one in reversed(self.wires) if one.node == node), None)
        return None if found is None or any(end.dead for end in found.ends.values()) else found

    # ---- the steps: links --------------------------------------------------------------------------

    async def _step_cut(self, node: str) -> bool:
        standing = self.wire(node) is not None
        self.proxy.set_mode("cut", name=node)
        return standing

    async def _step_stall(self, node: str, sender: str) -> bool:
        self.proxy.set_mode("stall", name=node, sender=sender)
        return self.wire(node) is not None

    async def _step_blackhole(self, node: str, sender: str) -> bool:
        self.proxy.set_mode("blackhole", name=node, sender=sender)
        return self.wire(node) is not None

    async def _step_half_close(self, node: str, sender: str) -> bool:
        standing = self.wire(node) is not None
        self.proxy.set_mode("half-close", name=node, sender=sender)
        return standing

    async def _step_restore(self, node: str | None) -> bool:
        """Lift every fault of the node's links, or of all: what a stall or a reorder kept arrives."""
        self.proxy.set_mode("pass", name=node)
        return True

    async def _step_reconnect(self, order: Sequence[str]) -> bool:
        """Let each node without a link dial, in this order; then what was delayed arrives, late."""
        linked = False
        for name in order:
            node = self.nodes[name]
            if self.wire(name) is None:
                node.gate.set()
                limit = self.now + BACKOFF_CEILING + DEADLINE
                for _ in range(MOVES):
                    await self.settle(horizon=self.now)
                    if not node.gate.is_set() or self.now >= limit:
                        break
                    deadline = self._next_deadline()
                    await self._pass_time(limit if deadline is None else min(deadline, limit))
                linked = linked or self.wire(name) is not None
            self._release_delayed(name)
        return linked

    def _release_delayed(self, node: str) -> None:
        """Deliver what a delay rule kept: over the node's link of now when that is a later one, as a
        frame of the link it was sent on."""
        current = self.wire(node)
        for held in self.proxy.held():
            if held.why != "delay" or held.link.name != node:
                continue
            self.proxy.release(held)
            if current is not None and current.link is not held.link:
                current.queued[peer_of(held.sender)].append(held.data)
                self.late += 1

    def _fault(self, mode: str, node: str, types: tuple[str, ...], count: int = 1) -> bool:
        options = {"window": count} if mode == "reorder" else {}
        self.rules.append(self.proxy.set_mode(mode, name=node, match=of_type(*types), count=count, **options))
        return True

    async def _step_duplicate_frame(self, node: str) -> bool:
        return self._fault("duplicate", node, DATA)

    async def _step_duplicate_ack(self, node: str) -> bool:
        return self._fault("duplicate", node, ACKS)

    async def _step_reorder_frame(self, node: str) -> bool:
        return self._fault("reorder", node, DATA, count=2)

    async def _step_reorder_ack(self, node: str) -> bool:
        return self._fault("reorder", node, ACKS, count=2)

    async def _step_delay_frame(self, node: str) -> bool:
        return self._fault("delay", node, DATA)

    async def _step_delay_ack(self, node: str) -> bool:
        return self._fault("delay", node, ACKS)

    async def _step_drop_frame(self, node: str) -> bool:
        return self._fault("drop", node, DATA)

    async def _step_drop_ack(self, node: str) -> bool:
        return self._fault("drop", node, ACKS)

    # ---- the steps: processes ----------------------------------------------------------------------

    async def _step_kill_controller(self) -> bool:
        await self._restart_controller()
        return True

    async def _step_kill_controller_at(self, barrier: str) -> bool:
        """The controller dies at the next commit the barrier names; `reached` counts the death."""
        self._armed = barrier
        return True

    async def _step_kill_worker(self, node: str, barrier: str | None) -> bool:
        if barrier is None:
            await self._restart_worker(self.nodes[node])
        else:
            self.nodes[node].armed["worker"] = barrier
        return True

    async def _step_kill_launcher(self, node: str, barrier: str | None) -> bool:
        if barrier is None:
            self._restart_launcher(self.nodes[node])
        else:
            self.nodes[node].armed["launcher"] = barrier
        return True

    # ---- the steps: engines, locks and sources -----------------------------------------------------

    async def _step_kill_engine(self, run: str) -> bool:
        engine = next((one for one in reversed(self.engines) if one.run == run and one.killable), None)
        if engine is None:
            return False
        engine.signalled(signal.SIGKILL, send=True)
        self.nodes[engine.node].wake()
        return True

    async def _step_detach_engine(self, run: str) -> bool:
        engine = self.engine_of(run)
        if engine is None:
            return False
        engine.detach()
        self.nodes[engine.node].wake()
        return True

    async def _step_take_lock(self, run: str, node: str) -> bool:
        if (run, node) in self.foreign:
            return False
        # tapped as every other process's lock is: J5 reads who holds one from the tap alone
        held = self.tap.filesystem(f"holder:{node}").lock(str(self.nodes[node].run_root / run))
        if held is None:
            return False
        self.foreign[run, node] = held
        return True

    async def _step_release_lock(self, run: str, node: str) -> bool:
        held = self.foreign.pop((run, node), None)
        if held is None:
            return False
        held.release()
        return True

    async def _step_truncate_source(self, run: str) -> bool:
        """Cut the run's latest source to half its length."""
        for node in self.nodes.values():
            events = engine_records.events_dir(node.run_root / run)
            epochs = sorted(
                (int(name.split(".")[0]) for name in _names(events) if name.split(".")[0].isdigit()), reverse=True
            )
            for epoch in epochs:
                path = engine_records.source_path(node.run_root / run, epoch)
                if os.path.exists(path) and os.path.getsize(path):
                    os.truncate(path, os.path.getsize(path) // 2)
                    node.wake()
                    return True
        return False

    async def _step_finish(self, run: str) -> bool:
        """End the hold of the run's engine; settling then runs it to its exit."""
        engine = self.engine_of(run)
        if engine is None:
            return False
        engine.release()
        return True

    # ---- the steps: the operator -------------------------------------------------------------------

    async def _step_submit(
        self, run: str, node: str | None, held: bool = False, script: dict[str, Any] | None = None
    ) -> bool:
        """A submission. `held` leaves the job queued, its dispatch to a later `dispatch` step (or
        the next welcome): the two are separate commits."""
        arguments = {"run": run, "payload": script or default_script(), "node": node}
        if not held:
            reply = await self._ask("submit", **arguments)
            return reply is not None and reply["ok"]
        module = self.parts.assignments
        dispatch, module.dispatch = module.dispatch, lambda controller, ledger: None
        try:  # a submission awaits nothing, so nothing else runs meanwhile
            reply = await self.control.admin.handle(socket_line.line({"verb": "submit", **arguments}))
        except ProcessDied:
            return False
        finally:
            module.dispatch = dispatch
        return reply["ok"]

    async def _step_dispatch(self) -> bool:
        try:
            return self.dispatch()
        except ProcessDied:
            return True

    async def _step_resume(self, run: str) -> bool:
        reply = await self._ask("resume", run=run)
        return reply is not None and reply["ok"]

    async def _step_abort(self, run: str) -> bool:
        return await self._command({"verb": "abort", "run": run})

    async def _step_note(self, run: str) -> bool:
        return await self._command({"verb": "command", "run": run, "kind": "note", "arguments": {}})

    async def _command(self, request: dict[str, Any]) -> bool:
        self._commands += 1
        request = {**request, "id": f"c-{self._commands}"}
        verb = request.pop("verb")
        reply = await self._ask(verb, **request)
        if reply is not None and not reply["ok"]:
            return False  # nothing was bound
        self.requests.append({"verb": verb, **request})
        return True

    async def _again(self, requests: Sequence[dict[str, Any]]) -> bool:
        for request in requests:
            arguments = dict(request)
            await self._ask(arguments.pop("verb"), **arguments)
        return True

    async def _step_retry(self) -> bool:
        if not self.requests:
            return False
        chosen = self.chance.choice(self.requests)
        self.retried.append((chosen["id"],))
        return await self._again([chosen])

    async def _step_retry_concurrent(self) -> bool:
        """Two retries at once: of two ids when two were asked, else twice the one."""
        if not self.requests:
            return False
        chosen = self.chance.sample(self.requests, 2) if len(self.requests) > 1 else self.requests * 2
        self.retried.append(tuple(one["id"] for one in chosen))
        lines = [socket_line.line(one) for one in chosen]
        self.asked += [asyncio.ensure_future(self.control.admin.handle(line)) for line in lines]
        return True

    async def _step_advance(self, seconds: float) -> bool:
        await self._pass_time(self.now + seconds)
        return True

    # ---- the steps: injected evidence --------------------------------------------------------------

    async def _step_inject(
        self, kind: str, run: str, node: str | None = None, second: str | None = None, second_run: str | None = None
    ) -> bool:
        """The evidence of `kind` of `run`, and of a `second` kind in the same manifest (`injections`)."""
        plants = [(kind, run)] if second is None else [(kind, run), (second, second_run)]
        return await injections.inject(self, node, plants)


def _result(task: asyncio.Task[Any]) -> Any:
    if not task.done() or task.cancelled() or task.exception() is not None:
        return None
    return task.result()


def _names(directory: str | os.PathLike[str]) -> list[str]:
    try:
        return os.listdir(directory)
    except FileNotFoundError:
        return []


def _commit_of(sql: str) -> set[str]:
    """Which of `schedule.COMMITS` a statement makes its transaction."""
    for start, what in (
        ("INSERT INTO jobs", "submission"),
        ("INSERT INTO assignments", "assignment"),
        ("UPDATE assignments SET delivery", "accept"),
        ("INSERT INTO events", "event"),
        ("INSERT OR REPLACE INTO command_bindings", "binding"),
        ("INSERT OR IGNORE INTO completion_pending", "completion"),
        ("INSERT OR IGNORE INTO verdicts", "verdict"),
        ("INSERT INTO holds", "hold"),
        ("INSERT INTO stop", "stop"),
    ):
        if sql.startswith(start):
            return {what}
    return set()


@dataclass
class _Control:
    lock: RunLock
    conn: Any
    clock: FakeClock
    controller: Any
    ledger: Any
    admin: Any

    def __post_init__(self) -> None:
        self.tasks: list[asyncio.Task[None]] = []  # one per connection served


class _Node:
    def __init__(self, name: str, directory: Path) -> None:
        self.name = name
        self.state = directory / "state"
        self.run_root = directory / "runs"
        self.identity = ""
        self.clock: FakeClock | None = None  # the worker's
        self.launcher_clock: FakeClock | None = None
        self.launcher: Any = None
        self.task: asyncio.Task[None] | None = None  # the worker's process
        self.store: Any = None  # the worker's records
        self.lock: Any = None
        self.gate: asyncio.Event | None = None  # set: the worker's next dial goes through
        self.dialling = False  # a dial waits for it
        self.looks: list[_Look] = []  # its worker's waits for a command's answer
        self.scan: asyncio.Event | None = None  # a new link whose scan waits for its turn (`paced`)
        self.said: tuple[Any, ...] | None = None  # `root_of` it as its last `hello` was sent
        self.wake_ingestor: Callable[[], None] | None = None
        self.armed: dict[str, str | None] = {"worker": None, "launcher": None}

    def wake(self) -> None:
        if self.wake_ingestor is not None:
            self.wake_ingestor()


class _Barrier:
    """The points of one node's launcher, and of its engines' starts, a process may die at.

    The launcher's own death raises out of what it was doing. The worker's marks it dying: the
    launcher goes on, and the worker never gets the reply.
    """

    def __init__(self, driver: Driver, node: _Node) -> None:
        self.driver, self.node = driver, node

    def reach(self, name: str) -> None:
        if name == "unconfirmed":
            self.driver._reach_worker(self.node, "in_decision")
        if self.node.armed["launcher"] == name:
            self.node.armed["launcher"] = None
            self.driver.reached[name] += 1
            self.driver._die("launcher", self.node.name)
            raise ProcessDied(f"the launcher of {self.node.name} at {name}")


class _Turn:
    """What a process waits to do."""

    def __init__(self, node: str, what: str) -> None:
        self.node, self.what = node, what
        self.come: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    @property
    def waits(self) -> bool:
        return not self.come.done()  # else its process is gone


class _Welcoming:
    """The controller's end of a link, over which a welcome waits for the controller's turn to send, and
    with it all the controller sends after it: resends, commands and the assignments of queued jobs."""

    def __init__(self, driver: Driver, node: str, inner: Any) -> None:
        self._driver, self._node, self._inner = driver, node, inner

    async def send(self, message: str, *args: Any, **options: Any) -> None:
        if of_type("welcome")(message):
            await self._driver._turn("send", self._node, "a welcome")
        await self._inner.send(message, *args, **options)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _Look:
    """One wait of a worker for a command's answer: what ends it, and what was written as it began."""

    def __init__(self, written: int) -> None:
        self.written = written
        self.due = False  # its time came, and it waits for `Driver.command_turn`
        self.woken: asyncio.Future[None] = asyncio.get_running_loop().create_future()


class _Looking:
    """The clock a worker's command work sleeps on between two looks for an answer. A sleep ends at its
    time or before it, at `Driver.command_turn`; a paced one only there."""

    def __init__(self, driver: Driver, node: _Node, inner: FakeClock) -> None:
        self.driver, self.node, self.inner = driver, node, inner

    async def sleep(self, delay: float) -> None:
        look = _Look(self.driver.tap.written)

        def ring() -> None:
            if self.driver.paced:
                look.due = True
            elif not look.woken.done():
                look.woken.set_result(None)

        timer = self.inner.call_later(delay, ring)
        self.node.looks.append(look)
        try:
            await look.woken
        finally:
            self.node.looks.remove(look)
            timer.cancel()


class _Client:
    """A worker's connection to its node's launcher, without the socket."""

    def __init__(self, driver: Driver, node: _Node, identity: str) -> None:
        self.driver, self.node, self.identity = driver, node, identity
        self.request = driver.tap.request(f"worker:{node.name}", self._request)

    async def bind(self) -> None:
        place = engine_records.run_root_place(str(self.node.run_root))
        reply = await self._request({"verb": "root", **place, "marker": self.identity})
        if not reply.get("ok"):
            raise ConnectionRefusedError(f"the launcher refused: {reply}")

    async def query(self, run: str, assignment: str) -> Any:
        return await self._request({"verb": "query", "run": run, "assignment": assignment})

    async def close(self) -> None:
        return None

    async def _request(self, message: Any) -> Any:
        await asyncio.sleep(0)
        driver, node = self.driver, self.node
        await driver._turn("launcher", node.name, message["verb"])
        worker = ("worker", node.name)
        if message["verb"] == "start":
            driver._reach_worker(node, "before_start")
        if worker in driver._dying:
            raise ProcessDied(f"the worker of {node.name}")
        if node.launcher is None or ("launcher", node.name) in driver._dying:
            raise ConnectionRefusedError("no launcher")
        try:
            reply = node.launcher.handle(codec.canonical_dumps(message))
        except ProcessDied:
            raise EOFError("the launcher ended the connection") from None
        if worker in driver._dying:
            raise ProcessDied(f"the worker of {node.name}")
        return codec.decode(codec.canonical_dumps(reply))


class _Engine:
    """A `FakeEngine` beside its stand-in process: what the launcher's spawn returns.

    The engine starts at its first step. `pid` and `poll` are what a launcher asks of a child.
    """

    def __init__(self, driver: Driver, node: str, launch: dict[str, Any], argv: list[str]) -> None:
        self.driver, self.node = driver, node
        run_dir = launch.pop("run_dir")
        self.run = os.path.basename(run_dir)
        self.assignment, self.epoch = launch["assignment"], launch["epoch"]
        self.lock = StandInLock(run_dir)
        self.process = _stand_in(self.lock.fd)
        self.detached: subprocess.Popen | None = None
        self.pid = self.process.pid
        self.status: int | None = None
        self.started = False
        fs = driver.tap.filesystem(f"engine:{self.assignment}", self.lock)
        self.engine = FakeEngine(
            run_dir, clock=driver.engine_clock, fs=fs, pid=self.pid, argv=argv, **launch
        )

    @property
    def alive(self) -> bool:
        return self.status is None and not self.engine.done

    @property
    def releases_at(self) -> float | None:
        """When an engine that holds releases itself, as its script says."""
        timer = self.engine._timer
        return timer.deadline if self.alive and self.engine.held and timer is not None else None

    @property
    def killable(self) -> bool:
        return self.alive or (self.detached is not None and self.detached.returncode is None)

    def step(self) -> bool:
        if not self.alive:
            return False
        if not self.started:
            self.started = True
            # a worker to die here is dead when the source and its zero mark appear
            self.driver._reach_worker(self.driver.nodes[self.node], "before_mark")
            if not self.engine.start():
                self._end(3)
            return True
        stepped = self.engine.step()
        if self.engine.done:
            self._end(0)
        return stepped

    def release(self) -> None:
        self.engine.release()

    def poll(self) -> int | None:
        return self.status

    def signalled(self, number: int, *, send: bool = False) -> None:
        """The process is ended by signal `number`, which `send` sends it."""
        if not self.killable:
            return
        if send:
            os.kill(self.pid if self.detached is None else self.detached.pid, number)
        if self.detached is not None:
            self.detached.wait()
            record_kill(
                self.engine.run_dir, assignment=self.assignment, epoch=self.epoch, clock=self.engine.clock
            )
            self.engine._lock.release()  # the process left behind had it, as the engine's own in the tap
        else:
            self.process.communicate()
            self.status = -number
            self.engine.kill()
        self.lock.discard()

    def detach(self) -> None:
        """The process ends with status 0 and another, which no record names, keeps the run's lock.
        An engine not yet started takes it first."""
        if not self.started:
            self.step()
        if not self.alive:
            return
        self.detached = _stand_in(self.lock.fd)
        self.engine.done = True
        self.process.communicate()
        self.status = 0

    def _end(self, status: int) -> None:
        self.process.communicate()
        self.status = status
        self.lock.discard()

    def discard(self) -> None:
        for process in (self.process, self.detached):
            if process is not None and process.returncode is None:
                process.kill()
                process.communicate()
        self.lock.discard()


def _stand_in(descriptor: int) -> subprocess.Popen:
    """A process that shares the descriptor and ends when its input does."""
    return subprocess.Popen(
        ["cat"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, pass_fds=[descriptor]
    )


class _Wire:
    def __init__(self, driver: Driver, node: str) -> None:
        self.node = node
        self.link: Any = None
        self.attempt: int | None = None  # that of the hello sent on it
        self.ends = {side: _End(self, side, driver) for side in ("worker", "controller")}
        self.queued: dict[str, deque[Any]] = {side: deque() for side in self.ends}  # to that end
        self.forged: set[str] = set()


class _End:
    """One end of a link: the websocket its owner holds, and the proxy's sink that delivers to it."""

    def __init__(self, wire: _Wire, side: str, driver: Driver) -> None:
        self.wire, self.side, self.driver = wire, side, driver
        self.inbox: asyncio.Queue[Any] = asyncio.Queue()
        self.dead = False
        self.transport = self

    # the proxy's side
    def frame(self, data: Any) -> None:
        if of_opening(data) and not self.wire.queued[self.side] and not self.dead:
            if self.side == "controller" and of_type("connect")(data):
                said = codec.decode(data)
                self.driver.announced[said["identity"]] = said
            self.inbox.put_nowait(data)  # the opening passes: no schedule has a move for it
        else:
            self.wire.queued[self.side].append(data)

    def eof(self) -> None:
        self.wire.queued[self.side].append(_CLOSED)

    def closed(self) -> None:
        self.wire.queued[self.side].append(_CLOSED)

    def lost(self) -> None:
        """This end learns that the link is gone."""
        self.abort()

    # the owner's side
    async def send(self, data: str, *args: Any, **options: Any) -> None:
        if self.dead:
            raise ConnectionClosedError(None, None)
        if self.side == "worker":
            self.driver.tap.sent(f"worker:{self.wire.node}", data)
            if of_type("connect")(data):  # where a refused installation's dial ends
                self.driver.nodes[self.wire.node].said = self.driver.root_of(self.wire.node)
            if of_type("hello")(data):
                self.wire.attempt = codec.decode(data)["attempt"]
                self.driver.nodes[self.wire.node].said = self.driver.root_of(self.wire.node)
                if plants := self.driver.plants.pop(self.wire.node, None):
                    catalogue = self.driver.observer.catalogue()
                    data, put = injections.altered(data, catalogue, self.wire.node, plants)
                    self.driver.planted += [
                        injections.Planted(*one, self.wire.node, injections.HELLO, bool(catalogue.stop)) for one in put
                    ]
                    self.wire.forged.add(data)
        self.wire.link.send(self.side, data)

    async def recv(self) -> str:
        message = await self.inbox.get()
        if message is _CLOSED:
            self.inbox.put_nowait(_CLOSED)
            raise ConnectionClosedError(None, None)
        return message

    def abort(self) -> None:
        if not self.dead:
            self.dead = True
            self.inbox.put_nowait(_CLOSED)
            self.wire.link.close(self.side)

    def is_closing(self) -> bool:
        return self.dead

    @property
    def state(self) -> State:
        return State.CLOSED if self.dead else State.OPEN

    async def close(self, *args: Any) -> None:
        self.abort()
