"""The process obligations of a distributed run, on real child processes (PRD E.5, P.15).

The launcher and every engine are processes of their own, on a real temporary run root and with real
kernel locks. The tests of the launcher alone talk to it over its socket. Those that need what the
worker and the controller make of a process run all four, on the harness of
``test_dist_abort_processes``.

Run as a program, this module is one of those processes: ``controller``, ``worker <dir> <point>``,
``launcher <dir> <how>`` or ``engine <dir> <point> <launch argument>``, each that harness's own, with:

* a worker that stops at ``writing:<verb>`` before a ``cancel`` or ``stop`` is written to the
  launcher's socket, and records each one it has written there;
* a launcher that records its ``os.kill`` too, that answers no spawn until the engine has ended
  (``how`` is ``ended-at-spawn``) or runs with the guard ``how`` disabled;
* an engine that detaches, while ``<dir>/detach`` says how, or that stops between its exit record and
  its lock's release (``point`` is ``exit-held``).

For the crashes between paired steps, each process also has barriers between the two:

* controller: ``before_send``, an assignment committed and its frame not sent;
* worker: ``tuple_written`` and ``done_written`` (durable, nothing sent), ``logged:<kind>`` (that
  evidence durable, not sent), ``probed`` (a scan's first read made, its second not), ``marked_one``
  and ``marked_all`` (a start's ``begin`` entries becoming ``unfinished``, no abort sent again);
  while ``<dir>/ends-lost`` is there, no ``cancel`` or ``stop`` reaches the launcher;
* engine: the one ``<dir>/source-step`` names, a point of ``test_dist_redelivery_processes``:
  ``source``, neither its source nor its zero mark made, or ``mark``, the source made and not the mark.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.launcher.launcher import STATE_DIR, effect_path
from ralphd.dist.lock import LockState, read_lock
from ralphd.dist.protocol import codec, engine_records, manifest, seam, transport
from ralphd.dist.protocol.clock import SystemClock
from ralphd.dist.protocol.durable import Filesystem, read_record, write_record
from ralphd.dist.worker.launcher_client import LauncherClient
from ralphd.dist.worker.records import WorkerRecords
from ralphd.dist.worker.scan import Scanner
from ralphd.testing.distfake import children as fake
from ralphd.testing.distfake.engine import FakeEngine, read_counter, read_oracle
from ralphd.testing.distfake.proxy import Data
from tests.component.distributed import test_dist_abort_processes as chain
from tests.component.distributed import test_dist_launcher_processes as cells
from tests.component.distributed import test_dist_redelivery_processes as redelivery
from tests.event_wait import wait_bound, wait_for_event, wait_for_event_async

pytestmark = pytest.mark.component

MODULE = [sys.executable, "-m", "tests.component.distributed.test_dist_obligations_process"]

WRITTEN = "written"  # one line per `cancel` or `stop` a worker has written to the launcher's socket
DETACH = "detach"  # while it is there, the chain's engines detach, in the way it says
ENDED_AT_SPAWN = "ended-at-spawn"
EXIT_HELD = "exit-held"
ENDS_LOST = "ends-lost"
SOURCE_STEP = "source-step"

BEFORE_SEND = "before_send"
TUPLE_WRITTEN = "tuple_written"
DONE_WRITTEN = "done_written"
LOGGED = "logged"
PROBED = "probed"
MARKED_ONE = "marked_one"
MARKED_ALL = "marked_all"


# --- the processes ----------------------------------------------------------------------------------


def controller_process(directory: str, point: str, config: str) -> int:
    hold, send = chain.Hold(directory, "controller"), transport.send_text

    async def send_text(connection: Any, data: Any) -> None:
        if codec.decode(data)["type"] == "assignment":
            hold.reach(BEFORE_SEND)
        await send(connection, data)

    transport.send_text = send_text
    return chain.controller_process(directory, point, config)


def between_the_workers_steps(directory: str) -> None:
    """Barriers that stop the whole worker, its event loop with it, between a step and the next."""
    hold = chain.Hold(directory, "worker")
    complete, log, log_evidence = WorkerRecords._complete, WorkerRecords._log, WorkerRecords._log_evidence
    unfinish, unfinish_begun, read = WorkerRecords._unfinish, WorkerRecords._unfinish_begun, Scanner._read

    def completed(self: WorkerRecords, *args: Any) -> Any:
        record = complete(self, *args)
        hold.reach(TUPLE_WRITTEN)
        return record

    def logged(self: WorkerRecords, command: str, binding: Any, state: str, *args: Any) -> Any:
        record = log(self, command, binding, state, *args)
        if state == "done":
            hold.reach(DONE_WRITTEN)
        return record

    def evidence_logged(self: WorkerRecords, kind: str, body: Any) -> int:
        identity = log_evidence(self, kind, body)
        hold.reach(f"{LOGGED}:{kind}")
        return identity

    def marked(self: WorkerRecords, command: str) -> Any:
        record = unfinish(self, command)
        hold.reach(MARKED_ONE)
        return record

    def all_marked(self: WorkerRecords) -> set[str]:
        commands = unfinish_begun(self)
        hold.reach(MARKED_ALL)
        return commands

    async def probed(self: Scanner, *args: Any) -> Any:
        found = await read(self, *args)
        hold.reach(PROBED)
        return found

    WorkerRecords._complete, WorkerRecords._log, WorkerRecords._log_evidence = completed, logged, evidence_logged
    WorkerRecords._unfinish, WorkerRecords._unfinish_begun, Scanner._read = marked, all_marked, probed


def worker_process(directory: str, point: str) -> int:
    between_the_workers_steps(directory)
    exchange = LauncherClient._exchange

    async def written(self: LauncherClient, message: Any) -> Any:
        verb = message["verb"]
        if verb not in ("cancel", "stop"):
            return await exchange(self, message)
        if os.path.exists(os.path.join(directory, ENDS_LOST)):
            raise ConnectionResetError("the test loses this request unsent")
        await asyncio.to_thread(chain.Hold(directory, "worker").reach, f"writing:{verb}")
        writer = self._streams[1]
        drain = writer.drain

        async def drained() -> None:
            await drain()  # the request is the kernel's now, whoever reads it
            chain.append(directory, WRITTEN, f"{verb} {message['command']}")

        writer.drain = drained
        try:
            return await exchange(self, message)
        finally:
            writer.drain = drain

    LauncherClient._exchange = written
    return chain.worker_process(directory, point)


def launcher_process(directory: str, how: str) -> int:
    kill, spawn = os.kill, chain.spawn_engine

    def killing(pid: int, number: int) -> None:
        chain.append(directory, chain.SIGNALS, str(int(number)))
        kill(pid, number)

    def ended_at_spawn(argv: list[str]) -> subprocess.Popen:
        process = spawn(argv)
        os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)  # ended, and still to be reaped
        return process

    os.kill = killing
    if how == ENDED_AT_SPAWN:
        chain.spawn_engine = ended_at_spawn
    guards = () if how in ("none", ENDED_AT_SPAWN) else (how,)
    with seam.disabled(*guards):
        return chain.launcher_process(directory, "none")


class HeldAtRelease(Filesystem):
    """The real filesystem, stopping before the run's lock is given up."""

    def __init__(self, barrier: fake.Barrier) -> None:
        self.barrier = barrier

    def unlock(self, lock: Any) -> None:
        self.barrier.reach(EXIT_HELD)
        super().unlock(lock)


def engine_process(directory: str, point: str, argument: str) -> int:
    how = Path(directory) / DETACH
    if how.exists():
        return fake.detaching_engine(directory, how.read_text(encoding="ascii"), argument)
    step = Path(directory) / SOURCE_STEP
    if point != EXIT_HELD and not step.exists():
        return chain.engine_process(directory, point, argument)
    launch = engine_records.read_launch_argument(argument)
    run_dir = launch.pop("run_dir")
    if step.exists():
        barrier = fake.Barrier(directory, step.read_text(encoding="ascii"))
        fs = redelivery.EngineFiles(barrier, run_dir, launch["epoch"])
    else:
        fs = HeldAtRelease(fake.Barrier(directory, EXIT_HELD))
    return asyncio.run(FakeEngine(run_dir, clock=SystemClock(), fs=fs, **launch).run())


# --- a launcher and its engines ---------------------------------------------------------------------


class Host(cells.Node):
    """A run root with real launcher processes, stopped where the test arms them."""

    def serve(self, how: str = "none") -> subprocess.Popen:
        with open(self.directory / "launcher.log", "ab") as log:
            process = cells.spawn(
                [*MODULE, "launcher", str(self.directory), how], cwd=cells.REPOSITORY, stderr=log
            )
        self.processes.append(process)

        def listening() -> bool | None:
            assert process.poll() is None, (self.directory / "launcher.log").read_text()
            try:
                self.ask(cells.QUERY)
            except (FileNotFoundError, ConnectionRefusedError):
                return None
            return True

        wait_for_event(listening, what="the launcher to listen")
        return process

    def arm(self, name: str) -> None:
        release = self.directory / "release-launcher"
        if not release.exists():
            os.mkfifo(release)
        (self.directory / "reached-launcher").unlink(missing_ok=True)
        (self.directory / "arm-launcher").write_text(name, encoding="ascii")

    def held(self, name: str) -> None:
        path = self.directory / "reached-launcher"
        wait_for_event(
            lambda: (path.exists() and path.read_text(encoding="ascii") == name) or None,
            what=f"the launcher at {name}",
        )

    def go_on(self) -> None:
        wait_for_event(lambda: fake.open_fifo(self.directory / "release-launcher"), what="the stopped launcher")

    def running(self, payload: str = cells.PAYLOAD) -> tuple[subprocess.Popen, tuple[int, int]]:
        """A launcher and its child engine, matched and at its hold: the launcher, and the engine's
        pid and start time."""
        launcher = self.serve()
        self.ask(cells.start(payload=payload))
        self.open_gate()
        self.answered("live")
        self.engine_holds()
        [engine] = self.engines()
        return launcher, engine

    def identity(self) -> dict:
        found = read_record(engine_records.identity_path(self.run_dir), engine_records.IDENTITY_FIELDS)
        assert found is not None
        return found

    def name_in_identity(self, pid: int, start_time: int) -> None:
        write_record(
            engine_records.identity_path(self.run_dir), {**self.identity(), "pid": pid, "start_time": start_time}
        )

    def signals(self) -> list[str]:
        return chain.lines(self.directory, chain.SIGNALS)


@pytest.fixture
def host() -> Iterator[Host]:
    with tempfile.TemporaryDirectory(prefix="dist-") as directory:  # a socket path is short
        host = Host(Path(directory))
        try:
            yield host
        finally:
            host.close()


def kill_engine(pid: int, start_time: int) -> None:
    """SIGKILL the engine that was spawned as that pid with that start time, and no other process."""
    handle = os.pidfd_open(pid)
    try:
        assert engine_records.proc_start_time(pid) == start_time
        signal.pidfd_send_signal(handle, signal.SIGKILL)
    finally:
        os.close(handle)


def fields(reply: dict, *names: str) -> tuple:
    return tuple(reply[name] for name in names)


# --- (1) a dead holder, an exit before identity, a recycled pid -------------------------------------


def test_a_sigkilled_engine_leaves_its_lock_free_and_a_record_naming_its_assignment(host) -> None:
    _, (pid, started) = host.running()
    before = host.ask(cells.QUERY)
    assert before["lock"] == "held" and before["holder"]["assignment"] == "a-1"

    kill_engine(pid, started)
    host.lock_freed()

    identity = host.identity()
    assert (identity["assignment"], identity["pid"], identity["exit"]) == ("a-1", pid, None)
    after = host.answered("exited")
    assert fields(after, "lock", "holder", "outcome", "evidence") == ("free", None, "failed", "child")


@pytest.mark.parametrize("outcome", ["succeeded", "failed"])
def test_a_fast_clean_exit_before_the_identity_is_matched_is_exited(host, outcome: str) -> None:
    os.unlink(host.gate)  # nothing holds the engine back
    host.serve(ENDED_AT_SPAWN)  # and the launcher's first look comes after its end
    host.arm("live")

    host.ask(cells.start(payload=json.dumps({"events": 0, "outcome": outcome})))
    reply = host.answered("exited")

    assert fields(reply, "outcome", "evidence", "lock") == (outcome, "child", "free")
    assert host.identity()["exit"]["assignment"] == "a-1"
    assert not (host.directory / "reached-launcher").exists()  # never matched: never written ``live``
    assert len(host.engines()) == 1


@pytest.mark.parametrize("verb", ["cancel", "stop"])
def test_a_pid_recycled_before_the_look_is_never_signalled(host, verb: str) -> None:
    """The record's pid is another process's now, and that process has the run's lock."""
    launcher, (pid, started) = host.running()
    host.kill(launcher)
    kill_engine(pid, started)
    host.lock_freed()
    other = cells.Holder(host)
    assert other.held
    host.name_in_identity(other.pid, engine_records.proc_start_time(other.pid) - 1)

    host.serve()
    reply = host.ask(cells.end(verb))

    assert fields(reply, "state", "reason", "effect") == ("ambiguous", "lock_held", "none")
    assert host.signals() == []
    assert other.never_signalled()


@pytest.mark.parametrize("verb", ["cancel", "stop"])
def test_a_pid_recycled_between_the_look_and_the_signal_is_never_signalled(host, verb: str) -> None:
    """The adopted engine is seen ``live``; by the time of the signal its pid is another process's."""
    launcher, (pid, started) = host.running()
    host.kill(launcher)
    host.serve()
    assert host.ask(cells.QUERY)["state"] == "live"
    other = cells.Holder(host)  # the engine has the lock: this one only runs

    host.arm("effect:begin:c-1")
    connection = host.connect()
    connection.send(cells.end(verb))
    host.held("effect:begin:c-1")
    host.name_in_identity(other.pid, engine_records.proc_start_time(other.pid) - 1)
    host.go_on()
    reply = connection.reply()

    assert fields(reply, "state", "effect") == ("live", "uncertain")
    assert host.signals() == []
    assert other.never_signalled()
    assert engine_records.proc_running(pid, started)


# --- (1) an engine that detaches --------------------------------------------------------------------


class Obliged(chain.Aborting):
    """node-a's four processes, which also keeps each hello the relay was given and every frame's
    type."""

    module = MODULE

    def __init__(self, directory: Path, identity: str, point: str) -> None:
        self.hellos: list[dict] = []
        self.types: list[str] = []
        super().__init__(directory, identity, point)

    def _tap(self, data: Data) -> bool:
        frame = codec.decode(data)
        self.types.append(frame["type"])
        if frame["type"] == "hello":
            self.hellos.append(frame)
        return super()._tap(data)

    def scanned(self, before: int) -> dict:
        """The first hello past `before` whose scan succeeded. A failed scan sends its header alone,
        reports nothing and is made again on another dial (P.6)."""
        after = self.hellos[before:]
        found = next((hello for hello in after if hello["scan"] == "ok"), None)
        assert found is not None, (after, self.log("worker"), self.log("launcher"))
        return found

    def causes(self) -> list[tuple]:
        return self.rows("SELECT run_id, cause FROM holds ORDER BY run_id, cause")

    def detached(self) -> list[tuple[int, int]]:
        return fake.engines_of(self.directory, fake.DETACHED_FILE)


def installed() -> contextlib.AbstractAsyncContextManager:
    return chain.node("none", kind=Obliged, engine=MODULE)


async def end_detached(one: Obliged) -> None:
    def ended() -> bool | None:
        fake.open_fifo(one.directory / fake.DETACHED_FIFO)
        return not any(engine_records.proc_running(*left) for left in one.detached()) or None

    await wait_for_event_async(ended, what="the detached process to end")


@pytest.mark.parametrize(
    ("when", "reason"), [("unidentified", "identity_unmatched"), ("identified", "lock_held")]
)
async def test_a_detaching_engine_is_ambiguous_and_logged_as_an_unidentified_holder(
    when: str, reason: str
) -> None:
    """It detaches before its identity record, or once the launcher has matched it."""
    async with installed() as (one, _):
        (one.directory / DETACH).write_text(when, encoding="ascii")
        os.mkfifo(one.directory / fake.DETACHED_FIFO)
        if when == "identified":
            one.gate_engine()
        try:
            await one.submitted()
            if when == "identified":
                await wait_for_event_async(
                    lambda: (one.state() or {}).get("state") == "live" or None, what="the child to be matched"
                )
                await one.open_gate()
            await wait_for_event_async(
                lambda: (one.state() or {}).get("state") == "ambiguous" or None, what="the child's end"
            )
            [(pid, started)] = await wait_for_event_async(lambda: one.detached() or None, what="the detached")

            assert one.state()["reason"] == reason
            [(_, child, _)] = [line.split() for line in chain.lines(one.directory, chain.SPAWNS)]
            assert pid != int(child) and engine_records.proc_running(pid, started)
            assert read_lock(one.run_dir(chain.FAULTED)) is LockState.HELD

            before = len(one.hellos)
            one.kill_worker()
            await one.restart_worker()
            hello = one.scanned(before)

            unidentified = {"reading": "unidentified", "holder": None}
            logged = [e["body"] for e in hello["evidence"] if e["kind"] == manifest.OBSERVATION_KIND]
            # one per read of the scan that saw it
            seen = one.hellos[before:], one.log("worker"), one.log("launcher")
            assert logged and all(body == {"run": chain.FAULTED, "lock": unidentified} for body in logged), seen
            [entry] = hello["entries"]
            assert entry["lock"] == unidentified and entry["launcher"]["state"] == "ambiguous"
            await wait_for_event_async(lambda: one.causes() or None, what="the hold")
            assert (chain.FAULTED, "launch_ambiguous") in one.causes()
            assert one.verdicts() == [] and one.spawned(chain.FAULTED) == 1
            assert one.signals() == 0 and engine_records.proc_running(pid, started)
        finally:
            await end_detached(one)


# --- (2) the engine as a child, and the two ways its exit is shown ----------------------------------


def reply_of(run_dir: Path, command: str) -> tuple[str, Any] | None:
    found = read_record(engine_records.reply_path(run_dir, 1, command), engine_records.REPLY_FIELDS)
    return None if found is None else (found["answer"], codec.decode(found["result"]))


def test_the_engine_as_a_child_applies_no_command_of_another_nor_after_its_exit_record(tmp_path) -> None:
    run_dir = tmp_path / "run-1"
    os.mkfifo(tmp_path / fake.RELEASE_FIFO)
    argument = engine_records.launch_argument(
        run_dir=str(run_dir), assignment="a-1", epoch=1, marker=cells.MARKER, payload=cells.PAYLOAD
    )
    engine = cells.spawn([*MODULE, "engine", str(tmp_path), EXIT_HELD, argument], cwd=cells.REPOSITORY)

    def send(command: str, kind: str = "note", assignment: str = "a-1", epoch: int = 1) -> None:
        engine_records.send_command(
            run_dir, inbox=1, command=command, assignment=assignment, epoch=epoch, kind=kind
        )

    def answer(command: str) -> tuple[str, Any]:
        return wait_for_event(lambda: reply_of(run_dir, command), what=f"the reply to {command}")

    try:
        wait_for_event(
            lambda: any(r["record"] == "event" for r in read_oracle(run_dir)) or None, what="the hold"
        )
        send("another-assignment", assignment="a-2")
        send("another-epoch", epoch=2)
        send("its-own")
        assert answer("another-assignment") == ("refused", "other_assignment")
        assert answer("another-epoch") == ("refused", "other_epoch")
        assert answer("its-own") == ("ok", 1)
        send("release", kind="release")

        reached = tmp_path / fake.REACHED_FILE
        wait_for_event(lambda: reached.exists() or None, what="the exit record, the lock still held")
        identity = read_record(engine_records.identity_path(run_dir), engine_records.IDENTITY_FIELDS)
        assert identity["exit"] is not None and engine.poll() is None
        assert read_lock(run_dir) is LockState.HELD
        send("too-late")
        wait_for_event(lambda: fake.open_fifo(tmp_path / fake.RELEASE_FIFO), what="the stopped engine")

        assert engine.wait(wait_bound()) == 0
    finally:
        engine.kill()
        engine.wait(wait_bound())

    assert reply_of(run_dir, "too-late") is None
    assert read_counter(run_dir) == 1
    records = read_oracle(run_dir)
    assert [r["command"] for r in records if r["record"] == "command"] == ["its-own", "release"]
    assert records[-1]["record"] == "exit"


@pytest.mark.parametrize(
    ("engine", "end", "expected"),
    [
        ("child", "exits", ("exited", None, "aborted", "child")),
        ("child", "killed", ("exited", None, "failed", "child")),  # `waitpid` alone says so
        ("adopted", "exits", ("exited", None, "aborted", "record")),
        ("adopted", "killed", ("ambiguous", "no_exit_record", None, None)),  # and nobody's child
    ],
)
def test_a_childs_end_and_an_adopted_engines_are_separate_evidence(
    host, engine: str, end: str, expected: tuple
) -> None:
    launcher, (pid, started) = host.running(
        payload='{"events":2,"hold_at":1,"hold_timeout":120,"outcome":"aborted"}'
    )
    if engine == "adopted":
        host.kill(launcher)
        host.serve()
        assert host.ask(cells.QUERY)["state"] == "live"

    if end == "exits":
        host.release_engine()
    else:
        kill_engine(pid, started)
    reply = host.answered(expected[0])

    assert fields(reply, "state", "reason", "outcome", "evidence") == expected


# --- (3) the lock at a never-started decision -------------------------------------------------------


class Waiter:
    """A process that waits for the run's lock."""

    def __init__(self, host: Host) -> None:
        self.process = cells.spawn(
            [*cells.FAKE, "wait", str(host.run_dir)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
        )
        host.processes.append(self.process)
        assert self.process.stdout.readline() == "waiting\n"

        def blocked() -> bool | None:
            with open("/proc/locks", encoding="ascii") as locks:
                waiting = [line.split() for line in locks if "->" in line]
            return any(str(self.process.pid) in line for line in waiting) or None

        wait_for_event(blocked, what="the other process to be blocked on the lock")

    def taken(self) -> bool:
        return self.process.stdout.readline() == "held\n"


DECISIONS = {
    "cancel": (cells.end("cancel"), "cancelled"),
    "stop": (cells.end("stop"), "cancelled"),
    "refusal": (cells.start(payload=cells.UNUSABLE), "refused"),
}


@pytest.mark.parametrize("barrier", ["unconfirmed", "decided"])
@pytest.mark.parametrize("decision", DECISIONS)
@pytest.mark.parametrize("takes", ["tries", "waits"])
def test_another_acquisition_at_a_never_started_decision_fails_or_waits(
    host, takes: str, decision: str, barrier: str
) -> None:
    request, decided = DECISIONS[decision]
    host.serve()
    host.arm(barrier)
    connection = host.connect()
    connection.send(request)
    host.held(barrier)  # inside the decision

    if takes == "tries":
        assert not cells.Holder(host).held
        host.go_on()
    else:
        waiter = Waiter(host)
        assert host.recorded() == ("none" if barrier == "unconfirmed" else decided)
        host.go_on()
        assert waiter.taken()
        assert host.recorded() == decided  # durable before the lock was anyone else's

    assert connection.reply()["state"] == decided
    assert host.recorded() == decided
    assert host.engines() == []


@pytest.mark.parametrize("decision", DECISIONS)
def test_with_the_hold_disabled_the_other_acquisition_lands(host, decision: str) -> None:
    """What the case above keeps out: the decision is written while the lock is another's."""
    request, decided = DECISIONS[decision]
    host.serve("lock_held_across_decision")
    host.arm("unconfirmed")
    connection = host.connect()
    connection.send(request)
    host.held("unconfirmed")

    other = cells.Holder(host)
    assert other.held
    host.go_on()

    assert connection.reply()["state"] == decided == host.recorded()
    assert other.never_signalled()


# --- (3) a launcher's retry, and a crash that leaves no evidence ------------------------------------


async def test_a_launcher_killed_with_a_request_unread_takes_the_retry_as_the_same_command() -> None:
    async with installed() as (one, _):
        await one.running()
        one.arm("worker", "writing:stop")
        await one.abort("c-1")
        await one.held("worker", "writing:stop")
        one.launcher.send_signal(signal.SIGSTOP)  # it reads nothing from here
        await one.go_on("worker")
        await wait_for_event_async(lambda: chain.lines(one.directory, WRITTEN) or None, what="the request")
        assert one.ends() == [] and one.effects() == {}

        one.kill_launcher()
        await one.start_launcher()
        await one.engine_ended()
        await wait_for_event_async(
            lambda: one.effects().get("c-1", ("begin",))[0] != "begin" or None, what="the effect"
        )

        written = chain.lines(one.directory, WRITTEN)
        assert len(written) >= 2 and set(written) == {"stop c-1"}
        assert set(one.ends()) == {"stop c-1"}
        assert one.effects() == {"c-1": ("signalled", None)}
        assert os.path.exists(effect_path(one.root, one.assignment(chain.FAULTED), "c-1"))
        assert (one.signals(), one.kills(), one.spawned(chain.FAULTED)) == (1, 1, 1)


@pytest.mark.parametrize("record", ["live", "pending"])
async def test_a_matched_child_dying_unrecorded_with_its_launcher_unreaping_is_launch_ambiguous(
    record: str,
) -> None:
    """With the worker's record ``pending`` the assignment is one a welcome would otherwise resend."""
    async with installed() as (one, _):
        if record == "pending":
            one.hold_records()
        await one.submitted()
        await one.at_hold(chain.FAULTED)
        if record == "live":
            await one.recorded({chain.FAULTED: "live"})
        else:
            await one.seen_live()
        assert one.state()["state"] == "live"  # the launcher has matched its child
        [(_, pid, started)] = [line.split() for line in chain.lines(one.directory, chain.SPAWNS)]

        one.launcher.send_signal(signal.SIGSTOP)  # it cannot reap from here
        kill_engine(int(pid), int(started))
        await one.process_ended()
        await wait_for_event_async(
            lambda: read_lock(one.run_dir(chain.FAULTED)) is LockState.FREE or None, what="the lock"
        )
        assert engine_records.proc_start_time(int(pid)) == int(started)  # ended and not reaped
        assert one.state()["state"] == "live"
        one.kill_launcher()
        await one.start_launcher()

        assert (one.state()["state"], one.state()["reason"]) == ("ambiguous", "no_exit_record")
        one.kill_worker()
        await one.restart_worker()
        await wait_for_event_async(lambda: one.causes() or None, what="the hold")
        # a resend would be queued ahead of the work submitted after the welcome
        await one.admin("submit", run=chain.HEALTHY, payload=chain.SCRIPTS[chain.HEALTHY], node="node-a")
        await one.at_hold(chain.HEALTHY)

        assert one.causes() == [(chain.FAULTED, "launch_ambiguous")]
        assert one.verdicts() == []
        assert (one.asked(chain.FAULTED), one.spawned(chain.FAULTED)) == (1, 1)
        assert len(one.oracle(chain.FAULTED, "start")) == 1


# --- (4) a crash between each pair of steps ---------------------------------------------------------


async def both_running(one: Obliged) -> None:
    await one.running()
    await one.admin("submit", run=chain.HEALTHY, payload=chain.SCRIPTS[chain.HEALTHY], node="node-a")
    await one.at_hold(chain.HEALTHY)
    await one.recorded({chain.FAULTED: "live", chain.HEALTHY: "live"})


async def lock_given_up(one: Obliged, run: str) -> None:
    """An engine writes its exit record while it still has its lock."""
    await wait_for_event_async(
        lambda: read_lock(one.run_dir(run)) is LockState.FREE or None, what=f"{run}'s lock"
    )


async def outcomes(one: Obliged, expected: dict[str, str]) -> None:
    await wait_for_event_async(
        lambda: dict(one.verdicts()) == expected or None, what=f"the verdicts {expected}"
    )
    assert len(one.verdicts()) == len(expected)


def one_engine_each_and_no_hold(one: Obliged, *runs: str) -> None:
    for run in runs:
        assert (one.asked(run), one.spawned(run), len(one.oracle(run, "start"))) == (1, 1, 1)
    assert one.causes() == [] and one.rows("SELECT * FROM stop") == []


async def between_a_commit_and_its_send(one: Obliged, port: int) -> None:
    one.arm("controller", BEFORE_SEND)
    await one.request("submit", run=chain.FAULTED, payload=chain.SCRIPTS[chain.FAULTED], node="node-a")
    await one.held("controller", BEFORE_SEND)
    [committed] = one.assignments()
    assert (one.sent, one.records()) == ([], [])
    one.kill_controller()
    await one.start_controller("none", port)

    await one.at_hold(chain.FAULTED)
    assert one.sent[0]["type"] == "resend"
    await one.finish(chain.FAULTED)
    await outcomes(one, {chain.FAULTED: "succeeded"})
    [accepted] = one.assignments()
    assert accepted[:-1] == committed[:-1] and accepted[-1] == "accepted"
    one_engine_each_and_no_hold(one, chain.FAULTED)


async def between_a_start_marking_and_sending_again(one: Obliged, port: int) -> None:
    await one.running()
    one.arm("worker", "after_begin:c-1")
    await one.abort("c-1")
    await one.held("worker", "after_begin:c-1")
    one.kill_worker()
    one.arm("worker", MARKED_ALL)
    one.start_worker("none")
    await one.held("worker", MARKED_ALL)
    assert (one.logged(), one.ends(), one.signals()) == ("unfinished", [], 0)
    one.kill_worker()
    await one.restart_worker()  # which marks nothing

    await outcomes(one, {chain.FAULTED: "aborted"})
    assert await one.answers("c-1") == ["indeterminate"]
    assert set(one.ends()) == {"stop c-1"}
    assert (one.signals(), one.kills()) == (1, 1)
    one_engine_each_and_no_hold(one, chain.FAULTED)


async def between_a_tuple_and_its_send(one: Obliged, port: int) -> None:
    await one.running()
    one.arm("worker", TUPLE_WRITTEN)
    await one.finish(chain.FAULTED)
    await one.held("worker", TUPLE_WRITTEN)
    [record] = one.records()
    assert record["state"] == "finished" and record["completion"]["outcome"] == "succeeded"
    assert "finished" not in one.types and one.verdicts() == []
    one.kill_worker()
    before = len(one.hellos)
    await one.restart_worker()

    [entry] = one.scanned(before)["entries"]
    assert entry["completion"] == record["completion"]
    await outcomes(one, {chain.FAULTED: "succeeded"})
    assert one.records()[0]["completion"] == record["completion"]
    one_engine_each_and_no_hold(one, chain.FAULTED)


async def between_an_answer_and_its_send(one: Obliged, port: int) -> None:
    await one.running()
    one.arm("worker", DONE_WRITTEN)
    await one.request("command", id="c-1", run=chain.FAULTED, kind="note", arguments={})
    await one.held("worker", DONE_WRITTEN)
    assert one.logged() == "done" and one.bound() == {"c-1": None}
    assert "result" not in one.types and read_counter(one.run_dir(chain.FAULTED)) == 1
    one.kill_worker()
    await one.restart_worker()

    assert await one.answers("c-1") == ["ok"]
    await one.finish(chain.FAULTED)  # the engine takes every waiting command before it exits
    await outcomes(one, {chain.FAULTED: "succeeded"})
    assert read_counter(one.run_dir(chain.FAULTED)) == 1
    one_engine_each_and_no_hold(one, chain.FAULTED)


async def between_an_evidence_write_and_its_report(one: Obliged, port: int) -> None:
    """The source is replaced, and put back once the worker has logged it: only the log says so."""
    await one.running()
    source = Path(engine_records.source_path(str(one.run_dir(chain.FAULTED)), 1))
    kept, other = source.with_name("kept"), source.with_name("other")
    other.write_bytes(source.read_bytes())
    one.arm("worker", f"{LOGGED}:{manifest.HISTORY_KIND}")
    os.link(source, kept)
    os.replace(other, source)
    await one.held("worker", f"{LOGGED}:{manifest.HISTORY_KIND}")
    assert "evidence" not in one.types and one.causes() == []
    one.kill_worker()
    os.replace(kept, source)
    [logged] = WorkerRecords(one.directory / "state").evidence()
    before = len(one.hellos)
    await one.restart_worker()

    assert [(e["id"], e["kind"]) for e in one.scanned(before)["evidence"]] == [(logged["id"], logged["kind"])]
    await wait_for_event_async(lambda: one.causes() or None, what="the hold")
    assert one.causes() == [(chain.FAULTED, "history_unavailable")] and one.verdicts() == []
    await wait_for_event_async(
        lambda: one.types.count("evidence_ack") or None, what="the evidence to be acknowledged"
    )
    assert one.spawned(chain.FAULTED) == 1


async def between_a_probe_and_its_second_read(one: Obliged, port: int) -> None:
    """The engine ends between the two, so what the first read said is out of date."""
    await one.running()
    one.kill_worker()
    before = len(one.hellos)
    one.arm("worker", PROBED)
    one.start_worker("none")
    await one.held("worker", PROBED)
    assert len(one.hellos) == before and one.state()["state"] == "live"
    one.kill_worker()
    await one.finish(chain.FAULTED)
    await lock_given_up(one, chain.FAULTED)
    await one.restart_worker()

    hello = one.scanned(before)
    [entry] = hello["entries"]
    assert (hello["scan"], entry["launcher"]["state"], entry["lock"]["reading"]) == ("ok", "exited", "free")
    await outcomes(one, {chain.FAULTED: "succeeded"})
    one_engine_each_and_no_hold(one, chain.FAULTED)


async def engine_stopped(one: Obliged, run: str, step: str) -> tuple[int, int]:
    """Submit `run`, whose engine stops at `step`: the engine's pid and start time."""
    (one.directory / SOURCE_STEP).write_text(step, encoding="ascii")
    reached = one.directory / fake.REACHED_FILE
    reached.unlink(missing_ok=True)
    await one.admin("submit", run=run, payload=chain.SCRIPTS[run], node="node-a")
    await wait_for_event_async(
        lambda: (reached.exists() and reached.read_text(encoding="ascii") == step) or None,
        what=f"{run}'s engine at {step}",
    )
    (one.directory / SOURCE_STEP).unlink()
    return spawned_engine(one, run)


def spawned_engine(one: Obliged, run: str) -> tuple[int, int]:
    [(pid, started)] = [
        (int(line.split()[1]), int(line.split()[2]))
        for line in chain.lines(one.directory, chain.SPAWNS)
        if line.split()[0] == run
    ]
    return pid, started


def source_files(one: Obliged, run: str) -> tuple[bytes | None, dict | None, bool]:
    """The bytes of the source, the mark, and whether there is an identity record."""
    run_dir = str(one.run_dir(run))
    source = Path(engine_records.source_path(run_dir, 1))
    return (
        source.read_bytes() if source.exists() else None,
        read_record(engine_records.mark_path(run_dir, 1), engine_records.MARK_FIELDS),
        os.path.exists(engine_records.identity_path(run_dir)),
    )


def launcher_state(one: Obliged, run: str) -> dict:
    records = [json.loads(path.read_bytes()) for path in (one.root / STATE_DIR).glob("*.json")]
    [found] = [record for record in records if record["run"] == run]
    return found


async def between_a_source_and_its_zero_mark(one: Obliged, port: int) -> None:
    """The worker and the controller die there. The mark is the engine's to write, and it does."""
    await engine_stopped(one, chain.FAULTED, "mark")
    assert source_files(one, chain.FAULTED) == (b"", None, False)
    one.kill_worker()
    one.kill_controller()
    before = len(one.hellos)
    await one.start_controller("none", port)
    one.start_worker("none")

    # a source with no mark is not read, as an empty one or any other: the scan has no answer yet
    await wait_for_event_async(lambda: one.hellos[before:] or None, what="the next worker's hello")
    assert one.hellos[before]["scan"] != "ok" and one.hellos[before]["entries"] == []
    assert source_files(one, chain.FAULTED) == (b"", None, False)
    one.release_barrier()
    await one.at_hold(chain.FAULTED)
    await one.recorded({chain.FAULTED: "live"})
    await one.finish(chain.FAULTED)

    await outcomes(one, {chain.FAULTED: "succeeded"})
    source, mark, _ = source_files(one, chain.FAULTED)
    status = os.stat(engine_records.source_path(str(one.run_dir(chain.FAULTED)), 1))
    assert (mark["device"], mark["inode"]) == (str(status.st_dev), str(status.st_ino))
    assert (mark["length"], mark["count"]) == (len(source), chain.SCRIPTS[chain.FAULTED]["events"])
    assert one.rows("SELECT seq FROM events ORDER BY seq") == [(1,), (2,)]
    one_engine_each_and_no_hold(one, chain.FAULTED)


async def between_an_engines_own_source_and_zero_mark(one: Obliged, port: int) -> None:
    """The engine itself dies there, and no other may write its mark: the two are atomic.

    A source without its mark counts for nothing: whatever reads the run finds just what it finds of
    an engine that died with neither. With both made, the same death settles the run at 0 events.
    """
    neither, both = chain.HEALTHY, "run-3"
    for run, step, files in (
        (chain.FAULTED, "mark", (b"", None, False)),
        (neither, "source", (None, None, False)),
    ):
        engine = await engine_stopped(one, run, step)
        assert source_files(one, run) == files
        kill_engine(*engine)
        await wait_for_event_async(
            lambda run=run: launcher_state(one, run)["state"] != "starting" or None, what=f"{run}'s child to end"
        )
    one.kill_worker()
    before = len(one.hellos)
    await one.restart_worker()
    await wait_for_event_async(lambda: len(one.causes()) >= 2 or None, what="the holds")

    await one.admin("submit", run=both, payload={"events": 1, "hold_at": 0, "hold_timeout": 120}, node="node-a")
    await wait_for_event_async(
        lambda: next((r for r in one.records() if (r["run"], r["state"]) == (both, "live")), None),
        what="the engine with both to be live",
    )
    source, mark, identified = source_files(one, both)
    assert (source, mark["length"], mark["count"], identified) == (b"", 0, 0, True)
    kill_engine(*spawned_engine(one, both))
    await outcomes(one, {both: "failed"})

    hello = one.scanned(before)
    assert hello["scan"] == "ok"

    def seen(run: str) -> dict[str, Any]:
        """All that the launcher, the worker, its hello and the catalogue have of `run`, less what
        its assignment frame told it apart by."""
        names = {"assignment", "run", "job", "generation", "payload", "sha256"}
        assignment = one.assignment(run)
        [record] = [r for r in one.records() if r["run"] == run]
        return {
            "launcher": {k: v for k, v in launcher_state(one, run).items() if k not in names},
            "lock": read_lock(one.run_dir(run)),
            "record": {k: v for k, v in record.items() if k not in names},
            "hello": [
                {k: v for k, v in entry.items() if k not in names}
                for entry in hello["entries"]
                if entry["assignment"] == assignment
            ],
            "events": one.rows(f"SELECT * FROM events WHERE run_id = '{run}'"),
            "causes": [cause for held, cause in one.causes() if held == run],
            "engines": (one.asked(run), one.spawned(run), len(one.oracle(run, "start"))),
        }

    half = seen(chain.FAULTED)
    assert half == seen(neither)
    assert len(half["hello"]) == 1 and half["events"] == []
    assert (half["causes"], half["engines"]) == (["launch_ambiguous"], (1, 1, 1))
    assert hello["evidence"] == [] and "evidence" not in one.types  # nothing of a history cut short
    assert source_files(one, chain.FAULTED) == (b"", None, False)

    [completion] = [r["completion"] for r in one.records() if r["run"] == both]
    assert (completion["outcome"], completion["final"]) == ("failed", 0)
    assert {run for run, _ in one.causes()} == {chain.FAULTED, neither}
    assert one.rows("SELECT * FROM stop") == []


async def between_the_rows_of_a_launcher_start(one: Obliged, port: int) -> None:
    await both_running(one)
    one.kill_launcher()
    for run in (chain.FAULTED, chain.HEALTHY):
        await one.finish(run)
        await lock_given_up(one, run)

    def rows() -> list[str]:
        records = (one.root / STATE_DIR).glob("*.json")
        return sorted(json.loads(path.read_bytes())["state"] for path in records)

    one.arm("launcher", "exited")
    one.spawn("launcher", "none")
    await one.held("launcher", "exited")
    assert rows() == ["exited", "live"]
    one.kill_launcher()
    await one.start_launcher()

    assert rows() == ["exited", "exited"]
    await outcomes(one, {chain.FAULTED: "succeeded", chain.HEALTHY: "succeeded"})
    one_engine_each_and_no_hold(one, chain.FAULTED, chain.HEALTHY)


async def between_the_entries_of_a_worker_start(one: Obliged, port: int) -> None:
    await both_running(one)
    (one.directory / ENDS_LOST).touch()
    await one.abort("c-1")
    await one.request("abort", id="c-2", run=chain.HEALTHY)
    await one.has_logged("begin", "c-1")
    await one.has_logged("begin", "c-2")
    one.kill_worker()
    (one.directory / ENDS_LOST).unlink()
    one.arm("worker", MARKED_ONE)
    one.start_worker("none")
    await one.held("worker", MARKED_ONE)
    assert sorted([one.logged("c-1"), one.logged("c-2")]) == ["begin", "unfinished"]
    assert (one.ends(), one.signals()) == ([], 0)
    one.kill_worker()
    await one.restart_worker()

    await outcomes(one, {chain.FAULTED: "aborted", chain.HEALTHY: "aborted"})
    assert await one.answers("c-1", "c-2") == ["indeterminate", "indeterminate"]
    assert set(one.ends()) == {"stop c-1", "stop c-2"} and one.signals() == 2
    one_engine_each_and_no_hold(one, chain.FAULTED, chain.HEALTHY)


PAIRS = {
    "ledger-commit-and-send": between_a_commit_and_its_send,
    "worker-start": between_a_start_marking_and_sending_again,
    "tuple-and-send": between_a_tuple_and_its_send,
    "answer-and-send": between_an_answer_and_its_send,
    "evidence-write": between_an_evidence_write_and_its_report,
    "probe-and-second-read": between_a_probe_and_its_second_read,
    "source-and-zero-mark": between_a_source_and_its_zero_mark,
    "source-and-zero-mark-engine-killed": between_an_engines_own_source_and_zero_mark,
    "multi-entry-launcher-start": between_the_rows_of_a_launcher_start,
    "multi-entry-worker-start": between_the_entries_of_a_worker_start,
}


@pytest.mark.parametrize("pair", PAIRS)
async def test_crash_between_paired_writes(pair: str) -> None:
    async with installed() as (one, port):
        await PAIRS[pair](one, port)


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
