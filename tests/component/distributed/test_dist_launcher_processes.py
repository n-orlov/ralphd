"""P.5's table against real processes: the launcher killed at each step, and others on a run's lock
(PRD E.2 launcher cells).

A cell is a state of the table and a column of it, `start` or `cancel or stop`. Its path is the
requests that bring one assignment from ``none`` to the state, then the cell's own request, and
`CELLS` lists the barriers that path reaches (tests/unit/test_dist_launcher_cells.py holds the list
to the table). For each pair a real launcher process is killed at the barrier, with the record of that step
on disk and none after it, a second launcher opens the run root, and the cell's request is sent to it.

Run as a program (``<config> <dir> <barrier>``), this module is that launcher process: the package's
launcher and server over the barriers of `ralphd.testing.distfake.children`.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

import pytest

from ralphd.dist.launcher.launcher import (
    NEVER_STARTED,
    STATE_DIR,
    Launcher,
    effect_path,
    spawn_engine,
    state_path,
)
from ralphd.dist.launcher.server import load_config, serve_forever
from ralphd.dist.lock import LockState, read_lock
from ralphd.dist.protocol import engine_records, launcher_wire, upgrade
from ralphd.dist.protocol.clock import SystemClock
from ralphd.dist.protocol.durable import Filesystem, write_record
from ralphd.testing.distfake import children as fake
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.engine import read_oracle
from tests.event_wait import wait_bound, wait_for_event

pytestmark = pytest.mark.component

# the barriers, in the order a launcher passes them on a path
BARRIERS = ("starting", "spawned", "live", "exit_record", "exited", "unconfirmed", "decided")

_SPAWN = ("starting", "spawned")
_LIVE = (*_SPAWN, "live")
_EXITED = (*_LIVE, "exit_record", "exited")
_NEVER = ("unconfirmed", "decided")  # the two writes of a never-started decision

# (state, column) -> the barriers the cell's path reaches; `end` is `cancel` or `stop`
CELLS: dict[tuple[str, str], tuple[str, ...]] = {
    ("none", "start"): (*_SPAWN, *_NEVER),  # a sound payload, and one that is refused
    ("none", "end"): _NEVER,
    ("starting", "start"): _SPAWN,
    ("starting", "end"): _SPAWN,
    ("live", "start"): _LIVE,
    ("live", "end"): _LIVE,
    ("exited", "start"): _EXITED,
    ("exited", "end"): _EXITED,
    ("cancelled", "start"): _NEVER,
    ("cancelled", "end"): _NEVER,
    ("refused", "start"): _NEVER,
    ("refused", "end"): _NEVER,
    ("ambiguous", "start"): _SPAWN,  # its engine never starts, or ends before it is identified
    ("ambiguous", "end"): _SPAWN,
}
PAIRS = [(state, column, barrier) for (state, column), reached in CELLS.items() for barrier in reached]

# the barriers the launcher is stopped at inside a request or a look, its reply never sent
HELD_AT = ("starting", "unconfirmed", "decided", "exit_record")

MARKER = "install-1"
PAYLOAD = '{"events":2,"hold_at":1,"hold_timeout":120}'
UNUSABLE = "x"
FAKE = [sys.executable, "-m", "ralphd.testing.distfake.children"]
REPOSITORY = Path(__file__).resolve().parents[3]
SERVE = [sys.executable, "-m", "tests.component.distributed.test_dist_launcher_processes"]


def start(assignment: str = "a-1", payload: str = PAYLOAD) -> dict:
    return {"verb": "start", "run": "run-1", "assignment": assignment, "epoch": 1, "payload": payload}


def end(verb: str = "cancel", assignment: str = "a-1", command: str = "c-1") -> dict:
    return {"verb": verb, "run": "run-1", "assignment": assignment, "epoch": 1, "command": command}


QUERY = {"verb": "query", "run": "run-1", "assignment": "a-1"}


class Connection:
    def __init__(self, path: Path) -> None:
        self.socket = socket.socket(socket.AF_UNIX)
        self.socket.settimeout(wait_bound())
        self.socket.connect(str(path))
        self.replies = self.socket.makefile("rb")

    def send(self, request: dict) -> None:
        self.socket.sendall(launcher_wire.line_of(request))

    def reply(self) -> dict:
        return launcher_wire.message_of(self.replies.readline())

    def close(self) -> None:
        self.replies.close()
        self.socket.close()


def serve(config_path: str, directory: str, barrier_name: str) -> None:
    """The launcher process: the package's launcher, stopped at the named barrier."""
    config = load_config(config_path)
    barrier = fake.Barrier(directory, barrier_name)

    def spawn_at_barrier(argv: list[str]) -> Any:
        barrier.reach("spawn")  # the spawn has begun and no engine process is there yet
        return spawn_engine(argv)

    states = os.path.join(os.path.abspath(config["run_root"]), STATE_DIR)
    launcher = Launcher(
        run_root=config["run_root"],
        engine_command=config["engine_command"],
        launch_timeout=config["launch_timeout"],
        clock=SystemClock(),
        fs=fake.BarrierFilesystem(states, NEVER_STARTED, barrier),
        spawn=spawn_at_barrier,
    )
    launcher.open()
    asyncio.run(serve_forever(launcher, config["socket"]))


def _default_sigint() -> None:
    signal.signal(signal.SIGINT, signal.SIG_DFL)


def spawn(argv: list[str], **kwargs: Any) -> subprocess.Popen:
    """A child of the test, with SIGINT's disposition reset: the test signals it."""
    return subprocess.Popen(argv, preexec_fn=_default_sigint, **kwargs)  # noqa: PLW1509


class Node:
    """A run root, the gate its engines wait behind and every process the test started."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.root = directory / "runs"
        self.run_dir = self.root / "run-1"
        self.socket = directory / "s"
        self.gate = directory / fake.GATE_FIFO
        self.processes: list[subprocess.Popen] = []
        self.connections: list[Connection] = []
        self.launchers: list[Launcher] = []
        self.spawned_by_restart: list[list[str]] = []
        self.root.mkdir(mode=0o700)
        write_record(engine_records.run_root_marker_path(self.root), {"identity": MARKER})
        upgrade.write_mark(str(self.root / upgrade.RUN_ROOT_MARK))
        os.mkfifo(self.gate)
        os.mkfifo(directory / fake.RELEASE_FIFO)
        config = {
            "socket": str(self.socket),
            "run_root": str(self.root),
            "engine_command": [*FAKE, "engine", str(directory)],
            "launch_timeout": 600,
        }
        (directory / "config.json").write_text(json.dumps(config))

    # ---- the killed launcher and its engines -----------------------------------------------------

    def serve(self, barrier: str = "none") -> subprocess.Popen:
        """A launcher process of the run root, stopped at `barrier` when it gets there."""
        with open(self.directory / "launcher.log", "ab") as log:
            process = spawn(
                [*SERVE, str(self.directory / "config.json"), str(self.directory), barrier],
                cwd=REPOSITORY,
                stderr=log,
            )
        self.processes.append(process)

        def listening() -> bool | None:
            assert process.poll() is None, (self.directory / "launcher.log").read_text()
            try:
                self.connect()
            except (FileNotFoundError, ConnectionRefusedError):
                return None
            return True

        wait_for_event(listening, what="the launcher to listen")
        return process

    def connect(self) -> Connection:
        self.connections.append(Connection(self.socket))
        return self.connections[-1]

    def ask(self, request: dict) -> dict:
        connection = self.connect()
        try:
            connection.send(request)
            return connection.reply()
        finally:  # a wait asks many times over: each question's socket goes with its answer
            self.connections.remove(connection)
            connection.close()

    def answered(self, state: str) -> dict:
        def check() -> dict | None:
            answer = self.ask(QUERY)
            return answer if answer["state"] == state else None

        return wait_for_event(check, what=f"the launcher to answer {state}")

    def reached(self, barrier: str) -> None:
        path = self.directory / fake.REACHED_FILE
        wait_for_event(
            lambda: (path.exists() and path.read_text() == barrier) or None, what=f"the {barrier} barrier"
        )

    def release_barrier(self) -> None:
        wait_for_event(lambda: fake.open_fifo(self.directory / fake.RELEASE_FIFO), what="the barrier")

    def open_gate(self, order: bytes = b"go") -> None:
        wait_for_event(lambda: fake.open_fifo(self.gate, order), what="an engine at the gate")

    def engine_holds(self) -> None:
        """Past the gate, the engine is at its hold: lock taken, identity written, one event out."""
        wait_for_event(
            lambda: any(r["record"] == "event" for r in read_oracle(self.run_dir)) or None,
            what="the engine to reach its hold",
        )

    def release_engine(self, assignment: str = "a-1") -> None:
        engine_records.send_command(
            self.run_dir, inbox=1, command=f"release-{assignment}", assignment=assignment, epoch=1,
            kind="release",
        )

    def engine_dies_at_the_gate(self) -> None:
        """The one engine ends before it takes the lock or writes a record, and is seen to."""
        self.open_gate(b"die")
        [engine] = self.engines()
        wait_for_event(
            lambda: not engine_records.proc_running(*engine) or None, what="the engine to end"
        )

    def lock_freed(self) -> None:
        wait_for_event(
            lambda: read_lock(self.run_dir) is LockState.FREE or None, what="the run's lock to be free"
        )

    def engines(self) -> list[tuple[int, int]]:
        return fake.engines_of(self.directory)

    def kill(self, process: subprocess.Popen) -> None:
        process.kill()
        process.wait(wait_bound())

    # ---- the next launcher -------------------------------------------------------------------------

    def restart(self, fs: Filesystem | None = None) -> Launcher:
        """The next launcher of the run root, in this process; it may spawn nothing."""
        launcher = Launcher(
            run_root=self.root,
            engine_command=["engine"],
            launch_timeout=600,
            clock=FakeClock(),
            spawn=self.spawned_by_restart.append,
            **({} if fs is None else {"fs": fs}),
        )
        launcher.open()
        self.launchers.append(launcher)
        return launcher

    def recorded(self, assignment: str = "a-1") -> str:
        path = Path(state_path(self.root, assignment))
        if not path.exists():
            return "none"
        record = json.loads(path.read_bytes())
        return record["state"] if record["confirmed"] else "none"

    def close(self) -> None:
        for connection in self.connections:
            connection.close()
        for launcher in self.launchers:
            launcher.close()
        for process in self.processes:
            self.kill(process)
            for pipe in (process.stdin, process.stdout):
                if pipe is not None:
                    pipe.close()
        # an engine whose launcher was killed is nobody's child here: it is told to end, and seen to
        if self.run_dir.is_dir():
            for assignment in ("a-1", "a-2"):
                self.release_engine(assignment)

        def ended() -> bool | None:
            fake.open_fifo(self.gate, b"die")
            return not any(engine_records.proc_running(*one) for one in self.engines()) or None

        wait_for_event(ended, what="every engine to end")


@pytest.fixture
def node():
    with tempfile.TemporaryDirectory(prefix="dist-") as directory:  # a socket path is short
        node = Node(Path(directory))
        try:
            yield node
        finally:
            node.close()


# ---- the launcher killed at each barrier of each cell's path --------------------------------------


def durable_at(state: str, column: str, barrier: str) -> str:
    """The assignment's state on disk when the launcher is killed at `barrier`."""
    if barrier == "decided":
        return "cancelled" if state == "cancelled" or (state == "none" and column == "end") else "refused"
    return {"spawned": "starting", "unconfirmed": "none", "exit_record": "live"}.get(barrier, barrier)


def settles(state: str, column: str, barrier: str) -> str:
    """What the next launcher makes of the assignment once the last one was killed at `barrier`."""
    if barrier == "starting":
        return "ambiguous"  # no engine was spawned, and none may be again
    if barrier in ("spawned", "live"):
        return state if state in ("exited", "ambiguous") else "live"
    if barrier in ("exit_record", "exited"):
        return "exited"
    cancelling = state == "cancelled" or (state == "none" and column == "end")
    if barrier == "unconfirmed":
        return "cancelled" if cancelling else "none"  # its `begin` is finished; a `refused` is not
    return "cancelled" if cancelling else "refused"


def answer_of(state: str, settled: str, barrier: str) -> dict:
    """The fields of a `cancel` or `stop` reply to command ``c-1`` at the settled state."""
    if settled == "none":
        return {"state": "cancelled", "effect": "cancelled", "acting": None}
    if settled == "live":
        return {"state": "live", "effect": "signalled", "acting": None}
    if settled == "cancelled":
        if state == "cancelled":  # `c-0` decided it
            return {"state": settled, "effect": "none", "acting": "c-0"}
        # `c-1` itself: finished by the launcher's start, or left a `begin` beside the decision
        effect = "cancelled" if barrier == "unconfirmed" else "uncertain"
        return {"state": settled, "effect": effect, "acting": None}
    return {"state": settled, "effect": "none", "acting": None}


def _verbs(pair: tuple[str, str, str]):
    state, column, barrier = pair
    for verb in ("start",) if column == "start" else ("cancel", "stop"):
        yield pytest.param(state, column, barrier, verb, id=f"{state}-{verb}-{barrier}")


@pytest.mark.parametrize("state, column, barrier, verb", [one for pair in PAIRS for one in _verbs(pair)])
def test_the_launcher_killed_at_a_barrier_of_a_cells_path(
    node, state: str, column: str, barrier: str, verb: str
) -> None:
    refusing = state == "refused" or (state == "none" and column == "start" and barrier in _NEVER)
    ending = end(verb) if column == "end" else None
    if refusing:
        path, request = start(payload=UNUSABLE), ending or start(payload=UNUSABLE)
    elif state == "cancelled":
        path, request = end("cancel" if ending is None else verb, command="c-0"), ending or start()
    elif state == "none":
        path = request = ending or start()
    else:
        path, request = start(), ending or start()

    first = node.serve(barrier if barrier in HELD_AT else "none")
    if barrier in ("starting", "unconfirmed", "decided"):
        node.connect().send(path)
        node.reached(barrier)
    else:
        assert node.ask(path)["state"] == "starting"
        if barrier == "spawned":
            if state == "starting":  # the cell's request at its state, before the kill
                before = node.ask(request)
                assert before["state"] == state
                if column == "end":
                    assert before["effect"] == "not_acted"
        else:
            node.open_gate()
            node.answered("live")
            if barrier == "live" and (state, column) == ("live", "start"):
                assert node.ask(request)["state"] == "live"
            elif barrier in ("exit_record", "exited"):
                node.release_engine()
                if barrier == "exit_record":
                    node.reached(barrier)
                else:
                    node.answered("exited")
                    assert node.ask(request)["state"] == "exited"
    node.kill(first)
    assert node.recorded() == durable_at(state, column, barrier)

    if barrier == "spawned" and state == "ambiguous":  # nobody saw the engine end
        node.engine_dies_at_the_gate()
    elif barrier == "spawned":  # the engine runs on without its launcher
        node.open_gate()
        node.engine_holds()
    if barrier in ("spawned", "live") and state == "exited":
        node.release_engine()
        node.lock_freed()

    again = node.restart()

    settled = settles(state, column, barrier)
    assert node.recorded() == settled
    reply = again.handle(request)
    if column == "end" and (state, barrier) == ("starting", "spawned"):
        # `c-1` was answered `not_acted` before the kill and keeps it; with no `begin`, `c-2` may act
        assert (reply["state"], reply["effect"]) == ("live", "not_acted")
        assert read_lock(node.run_dir) is LockState.HELD
        reply = again.handle(end(verb, command="c-2"))
        assert (reply["effect"], reply["acting"]) == ("signalled", None)
    elif column == "end":
        expected = answer_of(state, settled, barrier)
        assert {name: reply[name] for name in expected} == expected
    else:
        assert reply["state"] == ("refused" if settled == "none" else settled)
    if settled == "exited":
        evidence = "child" if barrier == "exited" else "record"
        assert (reply["outcome"], reply["evidence"]) == ("succeeded", evidence)
    if settled == "ambiguous":
        assert reply["reason"] == "no_exit_record"
    if reply["state"] == "live" and column == "start":
        assert again.handle(QUERY)["holder"] == {"assignment": "a-1", "epoch": 1, "marker": MARKER}
    if reply.get("effect") == "signalled":  # the adopted engine got the signal and left no exit record
        node.lock_freed()
        assert [r["record"] for r in read_oracle(node.run_dir)][-1] == "kill"
        assert again.handle(QUERY)["reason"] == "no_exit_record"

    assert node.spawned_by_restart == []
    assert len(node.engines()) == (barrier not in ("starting", *_NEVER))


@pytest.mark.parametrize("request_", [start(), end("cancel"), end("stop")], ids=["start", "cancel", "stop"])
def test_an_ambiguity_the_killed_launcher_recorded_is_kept_by_the_next(node, request_: dict) -> None:
    first = node.serve()
    node.ask(start())
    node.engine_dies_at_the_gate()
    before = node.answered("ambiguous")
    replied = node.ask(request_)
    node.kill(first)
    assert node.recorded() == "ambiguous"

    again = node.restart()

    assert before["reason"] == replied["reason"] == "identity_unmatched"
    assert again.handle(QUERY) == before
    assert again.handle(request_) == replied
    assert replied.get("effect", "none") == "none"
    assert node.spawned_by_restart == [] and len(node.engines()) == 1


# ---- two requests during a spawn, and a second launcher -------------------------------------------


def test_two_start_requests_during_a_spawn_give_one_engine(node) -> None:
    node.serve("spawn")
    first, second = node.connect(), node.connect()
    first.send(start())
    node.reached("spawn")
    second.send(start())  # sent while the spawn is under way

    node.release_barrier()

    assert first.reply()["state"] == "starting"
    assert second.reply()["state"] in ("starting", "live")
    node.open_gate()
    node.engine_holds()
    node.release_engine()
    node.answered("exited")
    assert len(node.engines()) == 1
    assert [r["record"] for r in read_oracle(node.run_dir)].count("start") == 1


def test_a_start_that_arrives_on_another_thread_waits_out_the_spawn(node) -> None:
    spawning, proceed, waiting = threading.Event(), threading.Event(), threading.Event()
    argvs: list[list[str]] = []

    class Running:
        pid = os.getpid()

        def poll(self) -> None:
            return None

    def slow(argv: list[str]) -> Running:
        argvs.append(argv)
        spawning.set()
        assert proceed.wait(wait_bound())
        return Running()

    launcher = Launcher(
        run_root=node.root, engine_command=["engine"], launch_timeout=600, clock=FakeClock(), spawn=slow
    )
    launcher.open()
    node.launchers.append(launcher)
    serial = launcher.serial

    class Watched:
        def __enter__(self) -> None:
            if serial.locked():
                waiting.set()
            serial.acquire()

        def __exit__(self, *exc: object) -> None:
            serial.release()

    launcher.serial = Watched()
    replies: list[dict] = []
    threads = [threading.Thread(target=lambda: replies.append(launcher.handle(start()))) for _ in range(2)]
    threads[0].start()
    assert spawning.wait(wait_bound())
    threads[1].start()
    assert waiting.wait(wait_bound())
    proceed.set()
    for thread in threads:
        thread.join(wait_bound())

    assert [reply["state"] for reply in replies] == ["starting", "starting"]
    assert len(argvs) == 1


def test_a_second_launcher_process_exits_launcher_locked(node) -> None:
    node.serve("spawn")
    node.connect().send(start())
    node.reached("spawn")  # the first is in the middle of a request

    second = spawn(
        [sys.executable, "-m", "ralphd.dist.launcher", str(node.directory / "config.json")],
        stderr=subprocess.PIPE,
    )
    node.processes.append(second)
    _, stderr = second.communicate(timeout=wait_bound())

    assert second.returncode == 1 and b"launcher_locked" in stderr


# ---- others on the run's lock ---------------------------------------------------------------------


class Holder:
    """A process competing for the run's lock; `held` says whether it got it."""

    def __init__(self, node: Node) -> None:
        self.process = spawn(
            [*FAKE, "hold", str(node.run_dir)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
        )
        node.processes.append(self.process)
        self.pid = self.process.pid
        self.held = self.process.stdout.readline().strip() == "held"

    def never_signalled(self) -> bool:
        self.process.stdin.write("still here\n")
        self.process.stdin.flush()
        return self.process.stdout.readline() == "still here\n" and self.process.poll() is None


@pytest.fixture
def signals(monkeypatch) -> list[int]:
    """Every signal this process's launcher sends, by either call; each is still sent."""
    sent: list[int] = []
    kill, pidfd = os.kill, signal.pidfd_send_signal
    monkeypatch.setattr(os, "kill", lambda pid, number: (sent.append(number), kill(pid, number))[1])
    monkeypatch.setattr(
        signal, "pidfd_send_signal", lambda fd, number: (sent.append(number), pidfd(fd, number))[1]
    )
    return sent


class Racing(Filesystem):
    """Runs `race` once, just before the run's lock is first taken or just after it is."""

    def __init__(self, race, *, after: bool) -> None:
        self.race, self.after = race, after

    def lock(self, run_dir: str):
        race = self.race
        if race is not None and not self.after:
            self.race = None
            race()
        lock = super().lock(run_dir)
        if race is not None and self.after:
            self.race = None
            race()
        return lock


DECISIONS = {
    "cancel": (end("cancel"), "cancelled"),
    "stop": (end("stop"), "cancelled"),
    "refusal": (start(payload=UNUSABLE), "refused"),
    "begin-at-launcher-start": (None, "cancelled"),
}


@pytest.mark.parametrize("wins", [True, False], ids=["racer-first", "launcher-first"])
@pytest.mark.parametrize("decision", DECISIONS)
def test_a_process_racing_for_the_lock_at_a_never_started_decision(
    node, signals, decision: str, wins: bool
) -> None:
    request, decided = DECISIONS[decision]
    racers: list[Holder] = []
    racing = Racing(lambda: racers.append(Holder(node)), after=not wins)
    if request is None:  # a `begin` alone, which the launcher's start finishes
        node.restart().close()
        begin = Path(effect_path(node.root, "a-1", "c-1"))
        begin.parent.mkdir()
        about = {"assignment": "a-1", "run": "run-1", "epoch": 1, "command": "c-1"}
        write_record(begin, {**about, "effect": "begin", "acting": None})
        launcher = node.restart(fs=racing)
    else:
        launcher = node.restart(fs=racing)
        launcher.handle(request)

    [racer] = racers
    assert racer.held is wins
    assert node.recorded() == ("ambiguous" if wins else decided)
    if request is not None:
        assert launcher.handle(request)["state"] == node.recorded()
    assert racer.never_signalled() and signals == []


def other_engine(node: Node) -> None:
    """A real engine of assignment ``a-2`` of the same run, holding its lock."""
    argument = engine_records.launch_argument(
        run_dir=str(node.run_dir), assignment="a-2", epoch=1, marker=MARKER, payload=PAYLOAD
    )
    os.unlink(node.gate)  # no gate for this one
    node.processes.append(spawn([*FAKE, "engine", str(node.directory), argument]))
    node.engine_holds()


def unrelated_process(node: Node) -> Holder:
    holder = Holder(node)
    assert holder.held
    return holder


def recycled_pid(node: Node) -> Holder:
    """The lock's holder has the pid of ``a-1``'s identity record, and another start time."""
    holder = unrelated_process(node)
    write_record(
        engine_records.identity_path(node.run_dir),
        {
            "pid": holder.pid,
            "start_time": engine_records.proc_start_time(holder.pid) - 1,
            "argv": ["engine"],
            "assignment": "a-1",
            "epoch": 1,
            "marker": MARKER,
            "exit": None,
        },
    )
    return holder


@pytest.mark.parametrize(
    "found, request_",
    [
        ("none", start()),
        ("none", start(payload=UNUSABLE)),
        ("none", end("cancel")),
        ("none", end("stop")),
        ("starting", end("cancel")),
        ("starting", end("stop")),
        ("live", end("cancel")),
        ("live", end("stop")),
    ],
    ids=[
        "start", "refusal", "cancel", "stop",
        "starting-cancel", "starting-stop", "live-cancel", "live-stop",
    ],
)
@pytest.mark.parametrize("holds", [unrelated_process, other_engine, recycled_pid])
def test_a_lock_that_another_holds_is_ambiguous_and_its_holder_never_signalled(
    node, signals, holds, found: str, request_: dict
) -> None:
    holder = holds(node)
    if found != "none":  # a row an earlier launcher left
        node.restart().close()
        row = {"assignment": "a-1", "run": "run-1", "epoch": 1, "state": found, "reason": None,
               "confirmed": True, "outcome": None, "evidence": None, "mark": None}
        write_record(state_path(node.root, "a-1"), row)

    launcher = node.restart()
    reply = launcher.handle(request_)

    assert (reply["state"], reply["reason"]) == ("ambiguous", "lock_held")
    assert launcher.handle(QUERY)["state"] == "ambiguous"
    assert signals == [] and node.spawned_by_restart == []
    if holder is not None:
        assert holder.never_signalled()
    else:  # the other engine runs on, and ends by itself
        assert engine_records.proc_running(*node.engines()[0])
        node.release_engine("a-2")
        node.lock_freed()
        assert [r["record"] for r in read_oracle(node.run_dir)][-1] == "exit"


if __name__ == "__main__":
    serve(*sys.argv[1:])
