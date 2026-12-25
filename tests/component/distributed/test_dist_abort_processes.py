"""Abort effects against a killed launcher, worker and controller (PRD C.2, P.5, P.12).

The controller, the worker, the launcher and the engine are real processes, on the harness of
``test_dist_ledger_barriers``. The launcher's two external requests, the worker's ``start`` and the
``cancel`` or ``stop`` of an abort, are put in either order by holding the launcher inside the first.

How often an assignment was acted on is counted over every command id from three places: the effect
records, the signals the launcher processes sent and the kills the engine recorded.

Each process has barriers the test arms by name, one at a time, each reached once:

* launcher: ``spawn`` (``starting`` durable, no engine yet), the states of
  ``ralphd.testing.distfake.children.BarrierFilesystem``, ``effect:<effect>:<id>`` (that effect
  record durable, no reply sent), ``before_signal``, ``after_signal`` and ``request:<verb>`` (a
  ``cancel`` or ``stop`` read and nothing done);
* worker: ``before_begin:<id>``, ``after_begin:<id>``, ``ask:<verb>`` (a ``start``, ``cancel`` or
  ``stop`` not yet sent) and ``answered:<verb>`` (its reply read and nothing done);
* controller: ``after_binding_commit``, ``after_forward`` and ``after_answer_commit``.

Run as a program, this module is the controller (``controller <dir> <point> <config>``), the worker or
the launcher (``<role> <dir> <point>``) or the engine (``engine <dir> <point> <launch argument>``).
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import start
from ralphd.dist.launcher.launcher import (
    EFFECTS_DIR,
    NEVER_STARTED,
    STATE_DIR,
    Launcher,
    spawn_engine,
)
from ralphd.dist.launcher.server import load_config, serve_forever
from ralphd.dist.lock import LockState, read_lock
from ralphd.dist.protocol import codec, engine_records, transport
from ralphd.dist.protocol.clock import SystemClock
from ralphd.dist.worker import start as worker_start
from ralphd.dist.worker.launcher_client import LauncherClient
from ralphd.dist.worker.records import WorkerRecords
from ralphd.dist.worker.worker import Worker
from ralphd.testing.distfake import children as fake
from tests.component.distributed.test_dist_ledger_barriers import Node, node
from tests.component.distributed.test_dist_redelivery_processes import (
    ASKED,
    FAULTED,
    HEALTHY,
    REPOSITORY,
    SCRIPTS,
    SPAWNS,
    Armed,
    Quick,
    _default_sigint,
    append,
    lines,
)
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

MODULE = [sys.executable, "-m", "tests.component.distributed.test_dist_abort_processes"]

HELD_RECORDS = "records-held"  # while it is there, a worker cannot write ``live`` or ``never_started``
REFUSED_LIVE = "refused-live"  # one line per ``live`` write refused: the assignment
SIGNALS = "signals"  # one line per signal a launcher sent: its number
REQUESTS = "requests"  # one line per ``start``, ``cancel`` or ``stop`` a launcher read: verb, command id

AFTER_BINDING = "after_binding_commit"
AFTER_FORWARD = "after_forward"
AFTER_ANSWER = "after_answer_commit"


# --- the processes ----------------------------------------------------------------------------------


class Hold:
    """A process's barriers: the test arms one by name, and the process stops the first time it
    reaches it."""

    def __init__(self, directory: str, role: str) -> None:
        self.armed = Path(directory) / f"arm-{role}"
        self.reached = Path(directory) / f"reached-{role}"
        self.release = Path(directory) / f"release-{role}"

    def reach(self, name: str) -> None:
        try:
            if self.armed.read_text(encoding="ascii") != name:
                return
            self.armed.unlink()
        except FileNotFoundError:
            return
        self.reached.write_text(name, encoding="ascii")
        with open(self.release, "rb") as release:
            release.read()


def controller_process(directory: str, point: str, config: str) -> int:
    """``python -m ralphd.dist.controller`` over its binding, forward and answer barriers."""
    barrier = Armed(directory, point)

    class Trapped(sqlite3.Connection):
        writing: str | None = None  # which boundary the running transaction is

        def execute(self, sql, *parameters):
            if sql.startswith("BEGIN"):
                self.writing = None
            elif sql.startswith("INSERT OR REPLACE INTO command_bindings"):
                self.writing = "binding"
            elif sql.startswith("UPDATE command_bindings SET answer"):
                self.writing = "answer"
            done = super().execute(sql, *parameters)
            if sql == "COMMIT" and self.writing is not None:
                barrier.reach(f"after_{self.writing}_commit")
            return done

    send = transport.send_text

    async def send_text(connection: Any, data: Any) -> None:
        await send(connection, data)
        if codec.decode(data)["type"] == "command":
            barrier.reach(AFTER_FORWARD)

    transport.send_text = send_text
    connect = functools.partial(sqlite3.connect, factory=Trapped, check_same_thread=False)
    return start.main([config], connect=connect)


def worker_process(directory: str, point: str) -> int:
    """The worker's start, as ``python -m ralphd.dist.worker`` makes it, over its barriers."""
    hold = Hold(directory, "worker")

    async def reach(name: str) -> None:  # in a thread, so that the stopped worker keeps its link
        await asyncio.to_thread(hold.reach, name)

    def held() -> bool:
        return os.path.exists(os.path.join(directory, HELD_RECORDS))

    class Records(WorkerRecords):
        async def mark_live(self, assignment):
            if held():
                self._marking.add(assignment)  # as a failed write is remembered
                append(directory, REFUSED_LIVE, assignment)
                raise OSError("the test holds this record pending")
            return await super().mark_live(assignment)

        async def never_start(self, *args, **kwargs):
            if held():
                raise OSError("the test holds this record pending")
            return await super().never_start(*args, **kwargs)

        async def begin_command(self, command, *args, **kwargs):
            await reach(f"before_begin:{command}")
            done = await super().begin_command(command, *args, **kwargs)
            await reach(f"after_begin:{command}")
            return done

    class Client(LauncherClient):
        async def request(self, message):
            verb = message["verb"]
            if verb != "query":
                await reach(f"ask:{verb}")
            reply = await super().request(message)
            if verb != "query":
                await reach(f"answered:{verb}")
            return reply

    worker_start.LauncherClient = Client
    config = worker_start.load_config(os.path.join(directory, "worker.json"))
    with worker_start.sole_worker(config["state_dir"]):
        installation = worker_start.check_installation(config["state_dir"], config["run_root"])
        worker = Worker(clock=Quick(), store=Records(os.path.join(directory, "state")))
        asyncio.run(worker_start.serve_forever(worker, config, installation))
    return 0


def launcher_process(directory: str, point: str) -> int:
    """The package's launcher over its barriers, keeping what it was asked and what it signalled."""
    config = load_config(os.path.join(directory, "config.json"))
    hold = Hold(directory, "launcher")
    effects = os.path.join(config["run_root"], EFFECTS_DIR)

    class Files(fake.BarrierFilesystem):
        effect: str | None = None  # the effect record not yet synced

        def rename(self, source: str, target: str) -> None:
            super().rename(source, target)
            if os.path.dirname(os.path.dirname(target)) == effects:
                self.effect = target

        def fsync_dir(self, path: str) -> None:
            super().fsync_dir(path)
            if self.effect is not None and os.path.dirname(self.effect) == path:
                record, self.effect = json.loads(Path(self.effect).read_bytes()), None
                hold.reach(f"effect:{record['effect']}:{record['command']}")

    send = signal.pidfd_send_signal

    def signalling(handle: int, number: int, *args: Any) -> None:
        hold.reach("before_signal")
        send(handle, number, *args)
        append(directory, SIGNALS, str(int(number)))
        hold.reach("after_signal")

    signal.pidfd_send_signal = signalling

    def spawn(argv: list[str]) -> Any:
        hold.reach("spawn")
        process = spawn_engine(argv)
        run = os.path.basename(engine_records.read_launch_argument(argv[-1])["run_dir"])
        append(directory, SPAWNS, f"{run} {process.pid} {engine_records.proc_start_time(process.pid)}")
        return process

    class Asked(Launcher):
        def handle(self, request):
            asked = codec.decode(request)
            if asked["verb"] == "start":
                append(directory, ASKED, asked["run"])
                append(directory, REQUESTS, "start")
            elif asked["verb"] in ("cancel", "stop"):
                append(directory, REQUESTS, f"{asked['verb']} {asked['command']}")
                hold.reach(f"request:{asked['verb']}")
            return super().handle(request)

    launcher = Asked(
        run_root=config["run_root"],
        engine_command=config["engine_command"],
        launch_timeout=config["launch_timeout"],
        clock=SystemClock(),
        fs=Files(os.path.join(config["run_root"], STATE_DIR), NEVER_STARTED, hold),
        spawn=spawn,
    )
    launcher.open()
    asyncio.run(serve_forever(launcher, config["socket"]))
    return 0


def engine_process(directory: str, point: str, argument: str) -> int:
    """The fake engine, behind the gate while the test has one."""
    return fake.gated_engine(directory, argument)


# --- the test's side --------------------------------------------------------------------------------


class Aborting(Node):
    """node-a's processes and its controller, with the test's hands on each."""

    module = MODULE

    def __init__(self, directory: Path, identity: str, point: str) -> None:
        super().__init__(directory, identity, point)
        self.launcher: subprocess.Popen | None = None

    # ---- the processes ----------------------------------------------------------------------------

    def spawn(self, role: str, point: str) -> subprocess.Popen:
        with open(self.directory / f"{role}.log", "ab") as log:
            process = subprocess.Popen(
                [*self.module, role, str(self.directory), point], cwd=REPOSITORY, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=log, preexec_fn=_default_sigint,  # noqa: PLW1509
            )
        self.processes.append(process)
        if role == "launcher":
            self.launcher = process
        return process

    def arm(self, role: str, name: str) -> None:
        """Have the `role` process stop the next time it reaches `name`."""
        release = self.directory / f"release-{role}"
        if not release.exists():
            os.mkfifo(release)
        (self.directory / f"reached-{role}").unlink(missing_ok=True)
        staged = self.directory / f"arming-{role}"
        staged.write_text(name, encoding="ascii")
        staged.rename(self.directory / f"arm-{role}")

    async def held(self, role: str, name: str) -> None:
        path = self.directory / f"reached-{role}"
        await wait_for_event_async(
            lambda: (path.exists() and path.read_text(encoding="ascii") == name) or None,
            what=f"the {role} at {name}",
        )

    async def go_on(self, role: str) -> None:
        await wait_for_event_async(
            lambda: fake.open_fifo(self.directory / f"release-{role}"), what=f"the stopped {role}"
        )

    def kill_launcher(self) -> None:
        assert self.launcher.poll() is None, self.log("launcher")
        self.kill(self.launcher)

    async def start_launcher(self) -> None:
        """The next launcher, once it listens: it has then settled what the last one left."""
        process = self.spawn("launcher", "none")

        def listening() -> bool | None:
            assert process.poll() is None, self.log("launcher")
            with socket.socket(socket.AF_UNIX) as probe:
                try:
                    probe.connect(str(self.directory / "s"))
                except (FileNotFoundError, ConnectionRefusedError):
                    return None
            return True

        await wait_for_event_async(listening, what="the launcher to listen")

    def kill_worker(self) -> None:
        assert self.worker.poll() is None, self.log("worker")
        self.kill(self.worker)

    async def restart_worker(self) -> None:
        """Start the next worker and wait for a link it dialled itself to be welcomed. The welcome of
        a `hello` the killed one sent may still be on its way through the relay."""
        dialled = WorkerRecords(self.directory / "state").attempt()
        self.start_worker("none")
        await wait_for_event_async(
            lambda: any(one["attempt"] > dialled for one in self.welcomes) or None, what="the next welcome"
        )

    # ---- the run and its engine -------------------------------------------------------------------

    async def submitted(self) -> None:
        """`FAULTED` submitted and its assignment accepted, however far its start has got."""
        await self.admin("submit", run=FAULTED, payload=SCRIPTS[FAULTED], node="node-a")
        await wait_for_event_async(
            lambda: [row[-1] for row in self.assignments()] == ["accepted"] or None, what="the acceptance"
        )

    def hold_records(self) -> None:
        (self.directory / HELD_RECORDS).touch()

    def release_records(self) -> None:
        (self.directory / HELD_RECORDS).unlink()

    async def seen_live(self) -> None:
        """Wait until the worker has read the engine ``live`` and been refused the write: its record
        stays ``pending`` whatever the engine does from here."""
        await wait_for_event_async(lambda: lines(self.directory, REFUSED_LIVE) or None, what="a live write")

    def gate_engine(self) -> None:
        os.mkfifo(self.directory / fake.GATE_FIFO)

    async def open_gate(self) -> None:
        gate = self.directory / fake.GATE_FIFO
        await wait_for_event_async(lambda: fake.open_fifo(gate, b"go"), what="an engine at the gate")

    def foreign_lock(self) -> subprocess.Popen:
        """Another process holds the run's lock, for as long as it lives."""
        process = subprocess.Popen(
            [sys.executable, "-m", "ralphd.testing.distfake.children", "hold", str(self.run_dir(FAULTED))],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, preexec_fn=_default_sigint,  # noqa: PLW1509
        )
        self.processes.append(process)
        assert process.stdout.readline().strip() == "held"
        return process

    # ---- the aborts -------------------------------------------------------------------------------

    async def abort(self, command: str = "c-1") -> None:
        """Ask for an abort and wait until it is bound; its answer is the catalogue's to tell."""
        await self.request("abort", id=command, run=FAULTED)
        await wait_for_event_async(lambda: command in self.bound() or None, what=f"{command} to be bound")

    def bound(self) -> dict[str, str | None]:
        rows = self.rows("SELECT command_id, answer FROM command_bindings ORDER BY rowid")
        return {command: None if answer is None else codec.decode(answer)["answer"] for command, answer in rows}

    async def answers(self, *commands: str) -> list[str]:
        def found() -> list[str] | None:
            answers = [self.bound().get(command) for command in commands]
            return None if None in answers else answers

        return await wait_for_event_async(found, what=f"the answers of {', '.join(commands)}")

    def logged(self, command: str = "c-1") -> str | None:
        found = WorkerRecords(self.directory / "state").command(command)
        return None if found is None else found["state"]

    async def has_logged(self, state: str, command: str = "c-1") -> None:
        await wait_for_event_async(lambda: self.logged(command) == state or None, what=f"{command} {state}")

    async def running(self, *, adopted: bool = False) -> None:
        """`FAULTED`'s engine holding, ``live`` at the launcher and in the worker's record; `adopted`
        by a launcher that did not start it."""
        await self.submitted()
        await self.at_hold(FAULTED)
        await self.recorded({FAULTED: "live"})
        if adopted:
            self.kill_launcher()
            await self.start_launcher()
        assert self.state()["state"] == "live"

    async def process_ended(self) -> None:
        """Wait until the one engine's process is over, reaped or not."""
        [(_, pid, started)] = [line.split() for line in lines(self.directory, SPAWNS)]
        await wait_for_event_async(
            lambda: not engine_records.proc_running(int(pid), int(started)) or None, what="the engine's process"
        )

    async def engine_ended(self) -> None:
        await wait_for_event_async(
            lambda: (self.kills() and read_lock(self.run_dir(FAULTED)) is LockState.FREE) or None,
            what="the signalled engine to end",
        )

    # ---- what was done ----------------------------------------------------------------------------

    def effects(self) -> dict[str, tuple[str, str | None]]:
        """The assignment's effect records, by command id: the effect and the acting id it names."""
        records = [json.loads(path.read_bytes()) for path in (self.root / EFFECTS_DIR).glob("*/*.json")]
        assert {one["assignment"] for one in records} <= {self.assignment(FAULTED)}
        return {one["command"]: (one["effect"], one["acting"]) for one in records}

    async def has_effect(self, effect: str, command: str = "c-1") -> None:
        await wait_for_event_async(
            lambda: self.effects().get(command, (None,))[0] == effect or None, what=f"{command}'s {effect}"
        )

    def state(self) -> dict | None:
        """The launcher's state record of the assignment."""
        records = [json.loads(path.read_bytes()) for path in (self.root / STATE_DIR).glob("*.json")]
        assert len(records) <= 1
        return records[0] if records else None

    def signals(self) -> int:
        return len(lines(self.directory, SIGNALS))

    def ends(self) -> list[str]:
        """Every ``cancel`` and ``stop`` a launcher read."""
        return [one for one in lines(self.directory, REQUESTS) if one != "start"]

    def requests(self) -> list[str]:
        """What the launchers read, a request repeated at once given once."""
        read = lines(self.directory, REQUESTS)
        return [one for at, one in enumerate(read) if at == 0 or one != read[at - 1]]

    async def taken(self, request: str) -> None:
        """Wait until a launcher has read `request` and answered what came with it: it takes one
        request at a time, so it has once it answers a later one."""
        await wait_for_event_async(lambda: request in self.requests() or None, what=f"the {request}")
        reader, writer = await asyncio.open_unix_connection(str(self.directory / "s"))
        try:
            query = {"verb": "query", "run": FAULTED, "assignment": self.assignment(FAULTED)}
            writer.write(codec.canonical_dumps(query) + b"\n")
            assert codec.decode(await asyncio.wait_for(reader.readline(), wait_bound()))["ok"]
        finally:
            writer.close()

    def kills(self) -> int:
        return len(self.oracle(FAULTED, "kill"))

    def verdicts(self) -> list[tuple]:
        return self.rows("SELECT run_id, outcome FROM verdicts")

    async def verdict(self, outcome: str) -> None:
        await wait_for_event_async(
            lambda: self.verdicts() == [(FAULTED, outcome)] or None, what=f"the verdict {outcome}"
        )


@contextlib.asynccontextmanager
async def installed(point: str = "none"):
    """A registered and welcomed node-a; `point` is the controller's barrier."""
    async with node(point, kind=Aborting, engine=MODULE) as (one, port):
        yield one, port


# --- (1) each effect's answer, with both orders of the external requests ----------------------------

# (the request the launcher takes first, how the assignment stands) ->
# (c-1's answer, its effect record, signals sent, engines spawned)
ORDERS = {
    ("abort", "free"): ("cancelled", "cancelled", 0, 0),
    ("abort", "lock-held"): ("indeterminate", "uncertain", 0, 0),
    ("start", "starting"): ("already_exited", "not_acted", 0, 1),
    ("start", "live"): ("stopped", "signalled", 1, 1),
    ("start", "exited"): ("already_exited", "none", 0, 1),
    ("start", "lock-held"): ("indeterminate", "none", 0, 0),
}


async def abort_first(one: Aborting, stands: str) -> None:
    """The launcher is inside the `cancel` when the worker's `start` of the assignment is sent."""
    if stands == "lock-held":
        one.foreign_lock()
    one.arm("worker", "ask:start")
    await one.submitted()
    await one.held("worker", "ask:start")
    barrier = "unconfirmed" if stands == "free" else "ambiguous"
    one.arm("launcher", barrier)
    await one.abort()
    await one.held("launcher", barrier)  # inside the decision
    await one.go_on("worker")
    await one.go_on("launcher")


async def start_first(one: Aborting, stands: str) -> None:
    """The launcher is inside what the `start` began when the abort's request is sent."""
    if stands == "lock-held":
        one.foreign_lock()
    if stands == "starting":
        one.gate_engine()
    else:
        one.hold_records()  # a `pending` record beside whatever the engine does
    barrier = {"starting": "spawn", "live": "live", "exited": "exit_record", "lock-held": "ambiguous"}[stands]
    one.arm("launcher", barrier)
    await one.submitted()
    if stands == "exited":
        await one.seen_live()
        await one.finish(FAULTED)
    await one.held("launcher", barrier)
    if stands == "exited":
        await one.process_ended()  # the record is read before the engine has let go of everything
    await one.abort()
    await one.has_logged("begin")  # the worker sends next, to a launcher that is still inside
    await one.go_on("launcher")


@pytest.mark.parametrize(("first", "stands"), ORDERS, ids=[f"{first}-first-{stands}" for first, stands in ORDERS])
async def test_each_effects_answer_in_either_order_of_the_requests(first: str, stands: str) -> None:
    answer, effect, signals, engines = ORDERS[first, stands]
    async with installed() as (one, _):
        await (abort_first if first == "abort" else start_first)(one, stands)
        if stands == "starting":
            await one.has_effect("not_acted")
            assert one.bound() == {"c-1": None}
            await one.open_gate()
            await one.at_hold(FAULTED)
            await one.finish(FAULTED)

        assert await one.answers("c-1") == [answer]

        await one.taken("start")
        verbs = [line.split()[0] for line in one.requests()]
        assert verbs[0] == ("start" if first == "start" else "cancel")
        assert {"start", "cancel"} <= set(verbs) <= {"start", "cancel", "stop"}  # `stop` once ``live``
        assert one.effects() == {"c-1": (effect, None)}
        assert (one.signals(), one.kills(), one.spawned(FAULTED)) == (signals, signals, engines)
        assert one.asked(FAULTED) == 1
        if stands == "lock-held":
            assert one.state()["state"] == "ambiguous" and one.verdicts() == []


async def test_an_abort_whose_effect_is_uncertain_is_indeterminate() -> None:
    """``uncertain``: the launcher dies with the `begin` durable and nothing done, and the next one
    reads the worker's retry of it."""
    async with installed() as (one, _):
        await one.submitted()
        await one.at_hold(FAULTED)
        one.arm("launcher", "effect:begin:c-1")
        await one.abort()
        await one.held("launcher", "effect:begin:c-1")
        one.kill_launcher()
        await one.start_launcher()

        assert await one.answers("c-1") == ["indeterminate"]
        assert one.effects() == {"c-1": ("uncertain", None)}
        assert (one.signals(), one.kills()) == (0, 0)
        await one.finish(FAULTED)
        assert one.spawned(FAULTED) == 1


@pytest.mark.parametrize("after", ["cancel", "signal", "natural-exit"])
async def test_a_second_abort_is_already_exited(after: str) -> None:
    """A second abort after the first one's cancel, after its signal and after an exit of the
    engine's own: its record is still ``pending`` and no verdict refuses it."""
    async with installed() as (one, _):
        one.hold_records()
        if after == "cancel":
            one.arm("worker", "ask:start")  # never let go: nothing is started
            await one.submitted()
            await one.held("worker", "ask:start")
            await one.abort("c-1")
            await one.has_effect("cancelled")
            await one.abort("c-2")
            first, effects = "cancelled", {"c-1": ("cancelled", None), "c-2": ("none", "c-1")}
        elif after == "signal":
            await one.submitted()
            await one.seen_live()
            one.arm("launcher", "after_signal")
            await one.abort("c-1")
            await one.held("launcher", "after_signal")
            await one.abort("c-2")
            await one.go_on("launcher")
            first, effects = "stopped", {"c-1": ("signalled", None), "c-2": ("none", "c-1")}
        else:
            one.gate_engine()
            await one.submitted()
            await wait_for_event_async(lambda: one.asked(FAULTED) or None, what="the start")
            await one.abort("c-1")  # at `starting`: not acted on
            await one.has_effect("not_acted")
            await one.open_gate()
            await one.seen_live()
            await one.finish(FAULTED)
            assert await one.answers("c-1") == ["already_exited"]
            await one.abort("c-2")
            first, effects = "already_exited", {"c-1": ("not_acted", None), "c-2": ("none", None)}

        assert await one.answers("c-1", "c-2") == [first, "already_exited"]
        assert one.effects() == effects
        sent = 1 if after == "signal" else 0
        assert (one.signals(), one.kills()) == (sent, sent)
        assert one.spawned(FAULTED) == (0 if after == "cancel" else 1)
        assert [record["state"] for record in one.records()] == ["pending"] and one.verdicts() == []


# --- (2) the launcher killed around an effect -------------------------------------------------------

# where the launcher is killed with c-1's abort in hand -> (signals sent, c-1's effect record after)
LAUNCHER_KILLS = {
    "effect:begin:c-1": (0, "uncertain"),  # between `begin` and the effect
    "before_signal": (0, "uncertain"),
    "after_signal": (1, "uncertain"),
    "effect:signalled:c-1": (1, "signalled"),  # between the effect and the reply: the retry repeats it
}


@pytest.mark.parametrize("engine", ["child", "adopted"])
@pytest.mark.parametrize("point", LAUNCHER_KILLS)
async def test_the_launcher_killed_around_an_effect_never_acts_twice(point: str, engine: str) -> None:
    """A competing id is bound while the launcher holds c-1. Whatever is left, both are sent to the
    next launcher: one id acted, and there is one signal or none."""
    signals, effect = LAUNCHER_KILLS[point]
    async with installed() as (one, _):
        await one.running(adopted=engine == "adopted")
        one.arm("launcher", point)
        await one.abort("c-1")
        await one.held("launcher", point)
        await one.abort("c-2")
        await one.has_logged("begin", "c-2")
        one.kill_launcher()
        assert one.signals() == signals
        if signals:
            await one.engine_ended()
        await one.start_launcher()

        assert await one.answers("c-1", "c-2") == ["indeterminate", "indeterminate"]
        assert one.effects() == {"c-1": (effect, None), "c-2": ("none", "c-1")}
        assert (one.signals(), one.kills()) == (signals, signals)
        assert one.ends().count("stop c-1") >= 2  # sent again with its id
        if signals:
            assert one.state()["state"] == "ambiguous"  # no exit record, and nobody's child
        else:
            await one.finish(FAULTED)
            assert (one.signals(), one.kills()) == (0, 0)
        assert one.spawned(FAULTED) == 1


# --- (3) the launcher killed inside a never-started decision ----------------------------------------


async def cancelling(one: Aborting, point: str) -> None:
    """c-1's `cancel` of an assignment at ``none``, the launcher stopped at `point`; the worker's
    own `start` is not yet sent."""
    one.arm("worker", "ask:start")
    await one.submitted()
    await one.held("worker", "ask:start")
    one.arm("launcher", point)
    await one.abort()
    await one.held("launcher", point)


async def late_start(one: Aborting) -> None:
    """The `start` the worker held reaches the next launcher, and nothing comes of it."""
    await one.go_on("worker")
    await one.taken("start")
    assert one.spawned(FAULTED) == 0 and one.signals() == 0


@pytest.mark.parametrize("lock", ["free", "held"])
async def test_abort_begin_at_none_reconciled(lock: str) -> None:
    """The next launcher finishes the decision of a `begin` alone under the run's lock: taken,
    ``cancelled`` and the run has its verdict; another's, ``ambiguous``."""
    async with installed() as (one, _):
        await cancelling(one, "effect:begin:c-1")
        assert one.state() is None and one.effects() == {"c-1": ("begin", None)}
        if lock == "held":
            one.foreign_lock()
        one.kill_launcher()
        await one.start_launcher()

        state, answer, effect = {
            "free": ("cancelled", "cancelled", "cancelled"),
            "held": ("ambiguous", "indeterminate", "uncertain"),
        }[lock]
        assert one.state()["state"] == state
        assert await one.answers("c-1") == [answer]
        assert one.effects() == {"c-1": (effect, None)}
        await late_start(one)
        if lock == "free":
            await one.verdict("aborted")
        else:
            assert one.state()["state"] == "ambiguous" and one.verdicts() == []


@pytest.mark.parametrize(
    ("point", "answers", "effect"),
    [
        ("unconfirmed", ["cancelled", "already_exited"], "cancelled"),
        # decided, and the effect not yet recorded: nobody can say which id decided it
        ("decided", ["indeterminate", "indeterminate"], "uncertain"),
        # the reply lost: the retry repeats it
        ("effect:cancelled:c-1", ["cancelled", "already_exited"], "cancelled"),
    ],
    ids=["unconfirmed", "decided", "recorded"],
)
async def test_the_launcher_killed_in_a_never_started_decision(
    point: str, answers: list[str], effect: str
) -> None:
    async with installed() as (one, _):
        await cancelling(one, point)
        await one.abort("c-2")
        await one.has_logged("begin", "c-2")
        one.kill_launcher()
        await one.start_launcher()

        assert await one.answers("c-1", "c-2") == answers
        assert one.effects() == {"c-1": (effect, None), "c-2": ("none", "c-1")}
        assert one.state()["state"] == "cancelled"
        await late_start(one)
        await one.verdict("aborted")


# --- (3) the worker killed, and killed again --------------------------------------------------------


@pytest.mark.parametrize("second", ["unsent", "lost"])
@pytest.mark.parametrize("first", ["before_begin:c-1", "after_begin:c-1"], ids=["before-begin", "after-begin"])
async def test_the_worker_killed_around_its_begin_and_again_after_the_restart(first: str, second: str) -> None:
    """The second worker is killed before it sends the abort, or after the launcher that read it
    died with nothing done. The third sends it again, and it acts once."""
    async with installed() as (one, _):
        await one.running()
        one.arm("worker", first)
        await one.abort()
        await one.held("worker", first)
        assert one.logged() == (None if first.startswith("before") else "begin")
        one.kill_worker()
        assert one.ends() == []

        if second == "unsent":
            one.arm("worker", "ask:stop")
            await one.restart_worker()
            await one.held("worker", "ask:stop")
            assert one.ends() == []
            one.kill_worker()
        else:
            one.arm("launcher", "request:stop")
            one.start_worker("none")  # an abort sent at a start holds the hello up behind it
            await one.held("launcher", "request:stop")
            one.kill_launcher()
            one.kill_worker()
            await one.start_launcher()
        assert one.effects() == {} and one.signals() == 0

        one.arm("worker", "ask:stop")  # the third's: welcomed and answering before it acts
        await one.restart_worker()
        await one.held("worker", "ask:stop")
        assert await one.answers("c-1") == ["indeterminate"]
        assert one.effects() == {} and one.signals() == 0
        await one.go_on("worker")
        await one.has_effect("signalled")
        await one.engine_ended()
        assert one.logged() == "unfinished"
        assert one.effects() == {"c-1": ("signalled", None)}
        assert (one.signals(), one.kills(), one.spawned(FAULTED)) == (1, 1, 1)


async def test_the_worker_killed_after_the_launcher_took_the_abort_acts_no_more() -> None:
    async with installed() as (one, _):
        await one.running()
        one.arm("worker", "answered:stop")
        await one.abort()
        await one.held("worker", "answered:stop")
        one.kill_worker()
        await one.engine_ended()

        await one.restart_worker()
        assert await one.answers("c-1") == ["indeterminate"]
        one.kill_worker()
        await one.restart_worker()
        await one.recorded({FAULTED: "finished"})
        await one.verdict("aborted")

        assert one.logged() == "unfinished" and one.ends() == ["stop c-1"]  # nothing was left to end
        assert one.effects() == {"c-1": ("signalled", None)}
        assert (one.signals(), one.kills(), one.spawned(FAULTED)) == (1, 1, 1)


# --- (4) the controller killed with a `pending` record ----------------------------------------------


@pytest.mark.parametrize("point", [AFTER_BINDING, AFTER_FORWARD, AFTER_ANSWER])
async def test_the_controller_killed_with_a_pending_record_resends_no_launch(point: str) -> None:
    """Killed after the binding, the forward and the answer: no welcome sends the assignment again,
    and the launcher is asked to start it no more."""
    async with installed(point) as (one, port):
        if point == AFTER_ANSWER:
            one.hold_records()
            await one.submitted()
            await one.seen_live()
        else:
            one.gate_engine()  # the launch stays ``starting``, and the abort unanswered
            await one.submitted()
            await wait_for_event_async(lambda: one.asked(FAULTED) or None, what="the start")
        await one.request("abort", id="c-1", run=FAULTED)
        await one.at_barrier()
        one.kill_controller()
        assert [record["state"] for record in one.records()] == ["pending"]
        assert one.bound() == {"c-1": "stopped" if point == AFTER_ANSWER else None}
        before, welcomed, asked = len(one.sent), len(one.welcomes), one.asked(FAULTED)
        assert asked == 1

        await one.start_controller("none", port)
        await wait_for_event_async(lambda: len(one.welcomes) > welcomed or None, what="the next welcome")
        # a resend would be queued ahead of the work submitted after the welcome
        await one.admin("submit", run=HEALTHY, payload=SCRIPTS[HEALTHY], node="node-a")
        await wait_for_event_async(lambda: len(one.sent) > before or None, what="the other assignment")
        assert [(frame["type"], frame["run"]) for frame in one.sent[before:]] == [("assignment", HEALTHY)]

        if point != AFTER_ANSWER:
            await one.has_effect("not_acted")
            assert [record["state"] for record in one.records() if record["run"] == FAULTED] == ["pending"]
            await one.open_gate()
            await one.at_hold(FAULTED)
            await one.finish(FAULTED)
            assert await one.answers("c-1") == ["already_exited"]
        else:
            assert one.bound() == {"c-1": "stopped"}
            one.release_records()
            await one.verdict("aborted")

        assert (one.asked(FAULTED), one.spawned(FAULTED), len(one.oracle(FAULTED, "start"))) == (1, 1, 1)
        assert {frame["type"] for frame in one.sent if frame["run"] == FAULTED} == {"assignment"}
        assert one.rows("SELECT * FROM holds") == [] and one.rows("SELECT * FROM stop") == []


def main(argv: list[str]) -> int:
    role, arguments = argv[0], argv[1:]
    roles = {
        "controller": controller_process,
        "worker": worker_process,
        "launcher": launcher_process,
        "engine": engine_process,
    }
    return roles[role](*arguments)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
