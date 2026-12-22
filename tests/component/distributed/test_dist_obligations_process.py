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

from ralphd.dist.launcher.launcher import effect_path
from ralphd.dist.lock import LockState, read_lock
from ralphd.dist.protocol import codec, engine_records, manifest, seam
from ralphd.dist.protocol.clock import SystemClock
from ralphd.dist.protocol.durable import Filesystem, read_record, write_record
from ralphd.dist.worker.launcher_client import LauncherClient
from ralphd.testing.distfake import children as fake
from ralphd.testing.distfake.engine import FakeEngine, read_counter, read_oracle
from ralphd.testing.distfake.proxy import Data
from tests.component.distributed import test_dist_abort_processes as chain
from tests.component.distributed import test_dist_launcher_processes as cells
from tests.event_wait import wait_bound, wait_for_event, wait_for_event_async

pytestmark = pytest.mark.component

MODULE = [sys.executable, "-m", "tests.component.distributed.test_dist_obligations_process"]

WRITTEN = "written"  # one line per `cancel` or `stop` a worker has written to the launcher's socket
DETACH = "detach"  # while it is there, the chain's engines detach, in the way it says
ENDED_AT_SPAWN = "ended-at-spawn"
EXIT_HELD = "exit-held"


# --- the processes ----------------------------------------------------------------------------------


def worker_process(directory: str, point: str) -> int:
    exchange = LauncherClient._exchange

    async def written(self: LauncherClient, message: Any) -> Any:
        verb = message["verb"]
        if verb not in ("cancel", "stop"):
            return await exchange(self, message)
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
    if point != EXIT_HELD:
        return chain.engine_process(directory, point, argument)
    launch = engine_records.read_launch_argument(argument)
    fs = HeldAtRelease(fake.Barrier(directory, EXIT_HELD))
    return asyncio.run(FakeEngine(launch.pop("run_dir"), clock=SystemClock(), fs=fs, **launch).run())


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
    """node-a's four processes, which also keeps each hello the relay was given."""

    module = MODULE

    def __init__(self, directory: Path, identity: str, point: str) -> None:
        self.hellos: list[dict] = []
        super().__init__(directory, identity, point)

    def _tap(self, data: Data) -> bool:
        frame = codec.decode(data)
        if frame["type"] == "hello":
            self.hellos.append(frame)
        return super()._tap(data)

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
            hello = one.hellos[before]

            unidentified = {"reading": "unidentified", "holder": None}
            logged = [e["body"] for e in hello["evidence"] if e["kind"] == manifest.OBSERVATION_KIND]
            # one per read of the scan that saw it
            assert logged and all(body == {"run": chain.FAULTED, "lock": unidentified} for body in logged)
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


def main(argv: list[str]) -> int:
    role, arguments = argv[0], argv[1:]
    roles = {
        "controller": chain.controller_process,
        "worker": worker_process,
        "launcher": launcher_process,
        "engine": engine_process,
    }
    return roles[role](*arguments)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
