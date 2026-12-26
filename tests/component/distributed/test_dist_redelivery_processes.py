"""An assignment redelivered across a killed or reconnected worker starts one engine (PRD E.2).

The worker and the launcher are real processes of the package's own code, the engines are the fake
engine, the controller is the real link server in this process, and the link runs through the frame
relay, which cuts it. Two runs are assigned to node-a: ``run-2`` is healthy and running when
``run-1`` is submitted, and ``run-1``'s start is stopped at one of these points, where the worker is
killed or its link cut:

* ``start``: the worker has its ``pending`` record and has not yet asked for the start;
* ``source``: the engine holds the run's lock and has no source;
* ``mark``: the source is there and the zero mark is not;
* ``decision``: the launcher holds the run's lock in its decision, with ``starting`` durable.

A lost launcher reply is one the launcher never sends (``lose``), or one a killed worker never reads
(``reply``).

A worker writes a record ``live`` once it reads the engine so, and a ``live`` record is not
redelivered. To redeliver a ``pending`` record beside a running engine, ``run-1``'s worker cannot make
that write until the test lets it.

Run as a program, this module is one of those processes: ``worker <dir> <point>``, ``launcher <dir>
<point>``, or ``engine <dir> <point> <launch argument>``. A process stops only at its own point, only
for ``run-1`` and only once the test has armed it. Each process's waits (backoff, the pause between
two reads of a scan) take a hundredth of the time asked.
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
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller.admin_server import Admin
from ralphd.dist.launcher.launcher import (
    NEVER_STARTED,
    STATE_DIR,
    Launcher,
    spawn_engine,
    state_path,
)
from ralphd.dist.launcher.server import load_config, serve_forever
from ralphd.dist.lock import LockState, read_lock
from ralphd.dist.protocol import codec, engine_records
from ralphd.dist.protocol.clock import SystemClock, Timer
from ralphd.dist.protocol.durable import Filesystem
from ralphd.dist.worker import start as worker_start
from ralphd.dist.worker.launcher_client import LauncherClient
from ralphd.dist.worker.records import WorkerRecords
from ralphd.dist.worker.worker import Worker
from ralphd.testing.distfake import children as fake
from ralphd.testing.distfake.engine import FakeEngine, read_oracle
from ralphd.testing.distfake.proxy import Data, FrameProxy
from ralphd.testing.distfake.relay import FrameRelay
from tests.component.distributed.test_dist_worker_start import Admitting
from tests.event_wait import wait_bound, wait_for_event, wait_for_event_async

pytestmark = pytest.mark.component

REPOSITORY = Path(__file__).resolve().parents[3]
MODULE = [sys.executable, "-m", "tests.component.distributed.test_dist_redelivery_processes"]

FAULTED = "run-1"
HEALTHY = "run-2"
SCRIPTS = {
    FAULTED: {"events": 2, "hold_at": 1, "hold_timeout": 120},
    HEALTHY: {"events": 3, "hold_at": 1, "hold_timeout": 120},
}
ARMED = "armed"  # once it is there, a process stops at its point
SPAWNS = "spawns"  # one line per engine the launcher spawned: run, pid, start time
ASKED = "asked"  # one line per `start` the launcher was asked: the run
LIVE = "live-allowed"  # once it is there, a worker may write `run-1`'s record ``live``


# --- the processes ----------------------------------------------------------------------------------


class Armed(fake.Barrier):
    def reach(self, name: str) -> None:
        if os.path.exists(os.path.join(self.directory, ARMED)):
            super().reach(name)


class Quick(SystemClock):
    """The real clock, with every wait a hundredth of what was asked."""

    def call_later(self, delay: float, callback: Callable[[], object]) -> Timer:
        return super().call_later(delay / 100, callback)

    async def sleep(self, delay: float) -> None:
        woken: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.call_later(delay, lambda: woken.done() or woken.set_result(None))
        await woken


def append(directory: str, name: str, line: str) -> None:
    with open(os.path.join(directory, name), "a", encoding="ascii") as handle:
        handle.write(line + "\n")


def lines(directory: str | os.PathLike[str], name: str) -> list[str]:
    try:
        return (Path(directory) / name).read_text(encoding="ascii").splitlines()
    except FileNotFoundError:
        return []


class HeldPending(WorkerRecords):
    """Records whose ``live`` write of `FAULTED` fails, and is tried again, until `LIVE` is there."""

    def __init__(self, directory: str) -> None:
        super().__init__(os.path.join(directory, "state"))
        self.gate = os.path.join(directory, LIVE)

    async def mark_live(self, assignment):
        if self.assignment(assignment)["run"] == FAULTED and not os.path.exists(self.gate):
            raise OSError("the test holds this record pending")
        return await super().mark_live(assignment)


def worker_process(directory: str, point: str) -> None:
    """The worker's start, as ``python -m ralphd.dist.worker`` makes it, over the ``start`` point."""
    barrier = Armed(directory, point)

    class Stopping(LauncherClient):
        async def request(self, message):
            if message["verb"] == "start" and message["run"] == FAULTED:
                # in a thread, so that the stopped worker still sees its link end and redials
                await asyncio.to_thread(barrier.reach, "start")
            return await super().request(message)

    worker_start.LauncherClient = Stopping
    config = worker_start.load_config(os.path.join(directory, "worker.json"))
    with worker_start.sole_worker(config["state_dir"]):
        installation = worker_start.check_installation(config["state_dir"], config["run_root"])
        worker = Worker(clock=Quick(), store=HeldPending(directory))
        asyncio.run(worker_start.serve_forever(worker, config, installation))


def launcher_process(directory: str, point: str) -> None:
    """The package's launcher over the ``decision`` and ``reply`` points and the lost reply."""
    config = load_config(os.path.join(directory, "config.json"))
    barrier = Armed(directory, "starting" if point == "decision" else point)
    states = os.path.join(config["run_root"], STATE_DIR)

    def spawn(argv: list[str]) -> Any:
        process = spawn_engine(argv)
        run = os.path.basename(engine_records.read_launch_argument(argv[-1])["run_dir"])
        append(directory, SPAWNS, f"{run} {process.pid} {engine_records.proc_start_time(process.pid)}")
        return process

    class Answering(Launcher):
        lose = point == "lose"

        def handle(self, request):
            reply = super().handle(request)
            asked = codec.decode(request)
            if asked["verb"] == "start":
                append(directory, ASKED, asked["run"])
                if asked["run"] == FAULTED:
                    barrier.reach("reply")
                    if self.lose:
                        self.lose = False
                        raise ConnectionResetError("the reply is lost")  # the server closes, unsent
            return reply

    launcher = Answering(
        run_root=config["run_root"],
        engine_command=config["engine_command"],
        launch_timeout=config["launch_timeout"],
        clock=SystemClock(),
        fs=fake.BarrierFilesystem(states, NEVER_STARTED, barrier),
        spawn=spawn,
    )
    launcher.open()
    asyncio.run(serve_forever(launcher, config["socket"]))


class EngineFiles(Filesystem):
    """The real filesystem, telling `barrier` how far the engine has come with its source."""

    def __init__(self, barrier: fake.Barrier, run_dir: str, epoch: int) -> None:
        self.barrier = barrier
        self.source = engine_records.source_path(run_dir, epoch)
        self.mark = engine_records.mark_path(run_dir, epoch)

    def create(self, path: str) -> int:
        if path == self.source:
            self.barrier.reach("source")
        return super().create(path)

    def rename(self, source: str, target: str) -> None:
        if target == self.mark:
            self.barrier.reach("mark")
        super().rename(source, target)


def engine_process(directory: str, point: str, argument: str) -> int:
    launch = engine_records.read_launch_argument(argument)
    run_dir = launch.pop("run_dir")
    barrier = Armed(directory, point if os.path.basename(run_dir) == FAULTED else "none")
    files = EngineFiles(barrier, run_dir, launch["epoch"])
    return asyncio.run(FakeEngine(run_dir, clock=SystemClock(), fs=files, **launch).run())


# --- the test's side --------------------------------------------------------------------------------


def _default_sigint() -> None:
    signal.signal(signal.SIGINT, signal.SIG_DFL)


class Cluster:
    """node-a's installation with its worker and launcher processes, its controller and the link."""

    def __init__(self, directory: Path, controller: Admitting, identity: str, point: str) -> None:
        self.directory = directory
        self.controller = controller
        self.identity = identity
        self.point = point
        self.root = directory / "runs"
        self.proxy = FrameProxy(seed=41)
        self.tapped: list[str] = []  # the types of the frames since the last reconnect
        self.processes: list[subprocess.Popen] = []
        self.worker: subprocess.Popen | None = None

    def spawn(self, role: str, point: str) -> subprocess.Popen:
        with open(self.directory / f"{role}.log", "ab") as log:
            process = subprocess.Popen(
                [*MODULE, role, str(self.directory), point], cwd=REPOSITORY, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=log, preexec_fn=_default_sigint,  # noqa: PLW1509
            )
        self.processes.append(process)
        return process

    def kill(self, process: subprocess.Popen) -> None:
        process.kill()
        process.wait(wait_bound())

    # ---- what the test does -----------------------------------------------------------------------

    async def admin(self, verb: str, **arguments: Any) -> dict:
        served = Admin(self.controller.controller, self.controller.ledger, catalogue=str(self.directory / "catalogue.db"))
        reply = await served.handle(socket_line.line({"verb": verb, **arguments}))
        assert reply["ok"], reply
        return reply

    async def submit(self, run: str) -> None:
        await self.admin("submit", run=run, payload=SCRIPTS[run])

    def start_worker(self, point: str) -> None:
        self.worker = self.spawn("worker", point)

    async def hello_after(self, count: int, *, ok: bool = True) -> dict:
        """The first hello past `count` whose scan did, or did not, succeed."""

        def found() -> dict | None:
            return next((h for h in self.controller.hellos[count:] if (h["scan"] == "ok") is ok), None)

        return await wait_for_event_async(found, what=f"a hello whose scan {'did' if ok else 'did not'} succeed")

    def cut(self) -> int:
        """Cut the link, restore it at once and return how many hellos had arrived before."""
        count = len(self.controller.hellos)
        self.proxy.set_mode("cut")
        self.proxy.set_mode("pass")
        self.tapped = []
        self.proxy.set_mode("drop", match=self._tap)
        return count

    def _tap(self, data: Data) -> bool:
        self.tapped.append(codec.decode(data)["type"])
        return False  # nothing is dropped

    async def linked(self, count: int) -> None:
        """Wait until the worker has dialled its `count`-th link."""
        await wait_for_event_async(lambda: len(self.proxy.links) >= count or None, what=f"link {count}")

    async def reached(self) -> None:
        path = self.directory / fake.REACHED_FILE
        await wait_for_event_async(lambda: path.exists() or None, what=f"the {self.point} point")

    def release_barrier(self) -> None:
        wait_for_event(lambda: fake.open_fifo(self.directory / fake.RELEASE_FIFO), what="the stopped process")

    # ---- what the node shows ----------------------------------------------------------------------

    def run_dir(self, run: str) -> Path:
        return self.root / run

    def spawned(self, run: str) -> int:
        return sum(line.split()[0] == run for line in lines(self.directory, SPAWNS))

    def asked(self, run: str) -> int:
        return lines(self.directory, ASKED).count(run)

    def oracle(self, run: str, record: str) -> list[dict]:
        return [one for one in read_oracle(self.run_dir(run)) if one["record"] == record]

    def assignment(self, run: str) -> str:
        [(assignment,)] = self.controller.ledger.read(
            lambda view: view.rows("SELECT assignment_id FROM assignments WHERE run_id = ?", (run,))
        )
        return assignment

    async def at_hold(self, run: str) -> None:
        await wait_for_event_async(lambda: self.oracle(run, "event") or None, what=f"{run}'s engine to hold")

    async def finish(self, run: str) -> None:
        """Release the engine of `run` from its hold and see it exit, having emitted every event."""
        engine_records.send_command(
            self.run_dir(run), inbox=1, command=f"release-{run}", assignment=self.assignment(run), epoch=1,
            kind="release",
        )
        await wait_for_event_async(lambda: self.oracle(run, "exit") or None, what=f"{run}'s engine to exit")
        assert [one["seq"] for one in self.oracle(run, "event")] == list(range(1, SCRIPTS[run]["events"] + 1))
        assert [one["outcome"] for one in self.oracle(run, "exit")] == ["succeeded"]

    async def reported(self, *, redelivered: bool = True) -> dict[str, tuple[str, str, str]]:
        """Reconnect, and return each run's (record state, launcher state, lock reading) as the next
        hello gives them, once the launcher has been asked again for what was redelivered."""
        asked = self.asked(FAULTED)
        hello = await self.hello_after(self.cut())
        if redelivered:
            await wait_for_event_async(lambda: self.asked(FAULTED) > asked or None, what="the redelivered start")
        return {
            entry["run"]: (entry["state"], entry["launcher"]["state"], entry["lock"]["reading"])
            for entry in hello["entries"]
        }

    async def recorded(self, states: dict[str, str]) -> None:
        """Wait until the worker's records are in `states`, by run."""
        records = WorkerRecords(self.directory / "state")
        await wait_for_event_async(
            lambda: {record["run"]: record["state"] for record in records.assignments()} == states or None,
            what=f"the records to be {states}",
        )

    async def let_live(self) -> None:
        """Let the worker write `FAULTED`'s record ``live``, and wait until every record is written so
        or, its engine having exited, holds its completion tuple."""
        (self.directory / LIVE).touch()
        records = WorkerRecords(self.directory / "state")
        await wait_for_event_async(
            lambda: all(record["state"] in ("live", "finished") for record in records.assignments()) or None,
            what="every record to be written live",
        )

    async def assert_one_engine_and_no_hold(self) -> None:
        """Both engines are reported, re-adopted while running and then ended, and each run had one.
        A ``pending`` record is redelivered by resend, beside its running engine too."""
        await self.at_hold(FAULTED)
        assert (await self.reported())[FAULTED] == ("pending", "live", "own")
        assert "resend" in self.tapped

        await self.let_live()
        await self.recorded({FAULTED: "live", HEALTHY: "finished"})
        ended = await self.reported(redelivered=False)
        assert ended == {FAULTED: ("live", "live", "own"), HEALTHY: ("finished", "exited", "free")}
        await self.finish(FAULTED)
        await self.recorded(dict.fromkeys(SCRIPTS, "finished"))
        ended = await self.reported(redelivered=False)
        assert ended == {run: ("finished", "exited", "free") for run in SCRIPTS}

        for run in SCRIPTS:
            assert (self.spawned(run), len(self.oracle(run, "start")), len(self.oracle(run, "lock"))) == (1, 1, 1)
        rows = self.controller.ledger.read(
            lambda view: view.rows("SELECT run_id, delivery FROM assignments ORDER BY run_id")
        )
        assert rows == [(FAULTED, "accepted"), (HEALTHY, "accepted")]
        assert self.controller.holds() == []
        assert self.controller.ledger.read(lambda view: view.rows("SELECT * FROM stop")) == []

    def close(self) -> None:
        for process in self.processes:
            self.kill(process)
        # an engine is nobody's child once its launcher is gone: end what is left, and see it end
        engines = [(int(pid), int(start)) for _, pid, start in (one.split() for one in lines(self.directory, SPAWNS))]
        for pid, start in engines:
            if engine_records.proc_running(pid, start):
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
        wait_for_event(
            lambda: not any(engine_records.proc_running(*one) for one in engines) or None,
            what="every engine to end",
        )


@contextlib.asynccontextmanager
async def cluster(monkeypatch, point: str):
    """A registered node-a, its processes up and welcomed, with `HEALTHY` running."""
    with tempfile.TemporaryDirectory(prefix="dr-") as short:  # a socket path is short
        directory = Path(short)
        identity = worker_start.init_installation(str(directory / "state"), str(directory / "runs"))
        os.mkfifo(directory / fake.RELEASE_FIFO)
        (directory / "config.json").write_bytes(codec.canonical_dumps({
            "socket": str(directory / "s"),
            "run_root": str(directory / "runs"),
            "engine_command": [*MODULE, "engine", short, point],
            "launch_timeout": 600,
        }))
        controller = Admitting(directory, monkeypatch, seed=False)
        one = Cluster(directory, controller, identity, point)
        try:
            await one.admin("register", node="node-a", identity=identity)
            async with controller.listening() as url, FrameRelay(one.proxy, url, name="node-a") as relay:
                (directory / "worker.json").write_bytes(codec.canonical_dumps({
                    "node": "node-a",
                    "controller_url": relay.url,
                    "state_dir": str(directory / "state"),
                    "run_root": str(directory / "runs"),
                    "launcher_socket": str(directory / "s"),
                    # the worker's clock is `Quick`: a heartbeat a second, and a deadline past the whole test
                    "heartbeat_interval": 100,
                    "heartbeat_deadline": 6000,
                    "backoff_base": 1,
                    "backoff_ceiling": 4,
                    "retransmit_interval": 5,
                }))
                one.spawn("launcher", point)
                one.start_worker(point)
                await controller.welcomed()
                await one.submit(HEALTHY)
                await one.at_hold(HEALTHY)
                (directory / ARMED).touch()
                yield one
        finally:
            one.close()
            controller.conn.close()


def assert_stopped_at(one: Cluster) -> None:
    """The faulted run is where the point says it is."""
    run_dir, assignment = one.run_dir(FAULTED), one.assignment(FAULTED)
    state = Path(state_path(one.root, assignment))
    source = os.path.exists(engine_records.source_path(run_dir, 1))
    mark = os.path.exists(engine_records.mark_path(run_dir, 1))
    record = WorkerRecords(one.directory / "state").assignments()
    assert [r["state"] for r in record if r["run"] == FAULTED] == ["pending"]
    if one.point == "start":
        assert not state.exists() and one.spawned(FAULTED) == 0 and read_lock(run_dir) is LockState.FREE
    elif one.point == "decision":
        assert json.loads(state.read_bytes())["state"] == "starting"
        assert one.spawned(FAULTED) == 0 and read_lock(run_dir) is LockState.HELD
    else:
        assert (source, mark) == (one.point == "mark", False) and read_lock(run_dir) is LockState.HELD
        assert not os.path.exists(engine_records.identity_path(run_dir))


@pytest.mark.parametrize("fault", ["kill", "reconnect"])
@pytest.mark.parametrize("point", ["start", "source", "mark", "decision"])
async def test_a_worker_killed_or_reconnected_at_a_point_of_the_start(monkeypatch, point: str, fault: str) -> None:
    async with cluster(monkeypatch, point) as one:
        await one.submit(FAULTED)
        await one.reached()
        assert_stopped_at(one)
        links = len(one.proxy.links)

        if fault == "kill":
            count = len(one.controller.hellos)
            one.kill(one.worker)
            one.start_worker("none")
        else:
            count = one.cut()
        await one.finish(HEALTHY)  # it goes on while the other run's start is stopped

        if point in ("source", "mark"):
            # the engine holds the lock and has not said who it is: no scan settles, so none counts
            failed = await one.hello_after(count, ok=False)
            assert failed["entries"] == []
            one.release_barrier()
        elif point == "decision":
            await one.linked(links + 1)  # its scan's questions wait behind the decision
            one.release_barrier()
        elif fault == "reconnect":
            await one.hello_after(count)
            await wait_for_event_async(lambda: "accepted" in one.tapped or None, what="the redelivery")
            assert one.spawned(FAULTED) == 0
            one.release_barrier()

        await one.assert_one_engine_and_no_hold()


@pytest.mark.parametrize("restart", [False, True], ids=["the-same-worker", "a-restarted-worker"])
async def test_a_lost_launcher_reply(monkeypatch, restart: bool) -> None:
    point = "reply" if restart else "lose"
    async with cluster(monkeypatch, point) as one:
        await one.submit(FAULTED)

        if restart:
            await one.reached()  # the engine is spawned and the reply not yet sent
            assert one.spawned(FAULTED) == 1
            one.kill(one.worker)
            one.release_barrier()
            one.start_worker("none")
        else:
            await wait_for_event_async(lambda: one.asked(FAULTED) >= 2 or None, what="the start to be asked again")
        await one.finish(HEALTHY)

        await one.assert_one_engine_and_no_hold()


def main(argv: list[str]) -> int:
    role, arguments = argv[0], argv[1:]
    return {"worker": worker_process, "launcher": launcher_process, "engine": engine_process}[role](*arguments) or 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
