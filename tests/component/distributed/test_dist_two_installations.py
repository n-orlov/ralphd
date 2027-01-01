"""Two installations on one controller (PRD E.1, P.4 ownership and launcher isolation).

Run healthy at once, each installation is told of its own runs, resent its own assignments and handed
its own commands, and neither is held for what only the other reports. Those tests run the real
controller and two real workers on hand-moved links (``tests.component.distributed.test_dist_links``).

A launcher that dies and restarts changes nothing on the other node [``launcher_scoped``]. That test
runs the controller, both workers, both launchers and their engines as real processes. Run as a
program (``launcher <config> <hits> [disabled id ...]``), this module is one of the launchers: the
package's own, writing down the guards its start reached.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import start
from ralphd.dist.launcher import server
from ralphd.dist.protocol import codec, engine_records, launcher_wire, seam
from ralphd.dist.store import consistency
from ralphd.dist.worker import start as worker_start
from ralphd.testing.distfake import children as fake
from ralphd.testing.distfake.engine import read_oracle
from ralphd.testing.distfake.proxy import Data, FrameProxy
from ralphd.testing.distfake.relay import FrameRelay, own_host
from tests.component.distributed.test_dist_links import ANSWERS, Answering, decoded
from tests.event_wait import wait_bound, wait_for_event_async
from tests.component.distributed import journalled

pytestmark = pytest.mark.component

HOLDS = "SELECT run_id, cause FROM holds ORDER BY run_id, cause"
STOP = "SELECT cause FROM stop"
VERDICTS = "SELECT run_id, outcome FROM verdicts ORDER BY run_id"


# --- two workers on hand-moved links ----------------------------------------------------------------


def second(wire: Answering, path: Path) -> Answering:
    """node-b's installation beside node-a's `wire`, on the same controller."""
    return Answering(path, node="node-b", identity="inst-b", controlling=wire.controlling)


@contextlib.contextmanager
def installations(path: Path):
    """node-a's and node-b's workers on one controller, whose catalogue is consistent at the end."""
    seam.reset_hits()
    a = Answering(path)
    b = second(a, path / "node-b")
    try:
        yield a, b
    finally:
        b.close()
        a.close()
    assert consistency.classify_with_consistency(path / "catalogue.db").ok


@pytest.fixture
def pair(tmp_path):
    with installations(tmp_path) as two:
        yield two


async def assigned_to_each(a: Answering, b: Answering) -> None:
    """Both nodes linked, run-1 assigned to node-a and run-2 to node-b, and each accepted."""
    for wire in (a, b):
        await wire.connect()
        await wire.pump()
    await a.controlling.submit("run-1", "node-a")
    await a.controlling.submit("run-2", "node-b")
    for wire in (a, b):
        await wire.pump()


async def running_on_each(a: Answering, b: Answering) -> None:
    """Each node's engine has emitted events, three of run-1's and two of run-2's, all committed."""
    for wire, run, events in ((a, "run-1", 3), (b, "run-2", 2)):
        wire.engine(run, events)
        await wire.ingest()
        await wire.pump()
    assert (a.committed("run-1"), b.committed("run-2")) == ([1, 2, 3], [1, 2])


def told(messages) -> list[tuple[str, str]]:
    return [(one["type"], one["run"]) for one in map(decoded, messages)]


def positions(welcome: str) -> list[str]:
    return [one["run"] for one in decoded(welcome)["positions"]]


async def test_two_installations_run_healthy_at_once(pair) -> None:
    a, b = pair
    a.reads_launcher = b.reads_launcher = True
    for wire in (a, b):
        await wire.connect()
        await wire.pump()
    await a.controlling.submit("run-1", "node-a")
    await a.controlling.submit("run-2", "node-b")
    for wire, run in ((a, "run-1"), (b, "run-2")):
        down = wire.take_down()
        assert told(down) == [("assignment", run)]
        for message in down:
            await wire.give_down(message)
        await wire.pump()

    a.bind_command("c-1", "run-1")
    b.bind_command("c-2", "run-2")
    for wire, command, run in ((a, "c-1", "run-1"), (b, "c-2", "run-2")):
        down = wire.take_down()
        assert [(one["command"], one["run"]) for one in map(decoded, down)] == [(command, run)]
        for message in down:
            await wire.give_down(message)
        await wire.pump()
    assert all(answer is not None for _, answer in a.rows(ANSWERS))

    await running_on_each(a, b)
    for wire, run in ((a, "run-1"), (b, "run-2")):
        await wire.connect()
        welcome, *after = wire.take_down()
        assert positions(welcome) == [run] and after == []
        await wire.give_down(welcome)
        await wire.pump()
        assert [record["run"] for record in wire.records.assignments()] == [run]

    for wire, run in ((a, "run-1"), (b, "run-2")):
        wire.end(run)
        await wire.ingest()
        await wire.pump()

    assert a.rows(VERDICTS) == [("run-1", "succeeded"), ("run-2", "succeeded")]
    assert a.rows(HOLDS) == [] and a.rows(STOP) == []
    assert seam.hits()["missing_check_own_only"] > 0 and seam.hits()["welcome_names_own_only"] > 0


async def test_what_one_installation_is_owed_waits_for_its_own_link(pair) -> None:
    a, b = pair
    await assigned_to_each(a, b)
    await a.controlling.submit("run-3", "node-a")
    a.take_down()  # its assignment is lost: committed `sent`, no record of it
    a.bind_command("c-1", "run-1")
    a.take_down()  # and so is the command

    await b.connect()

    welcome, *after = b.take_down()
    assert positions(welcome) == ["run-2"] and told(after) == [("resend", "run-2")]
    for message in (welcome, *after):
        await b.give_down(message)
    await b.pump()
    assert [record["run"] for record in b.records.assignments()] == ["run-2"]
    assert b.rows(HOLDS) == [] and b.rows(ANSWERS) == [("c-1", None)]

    await a.connect()

    welcome, *after = a.take_down()
    assert positions(welcome) == ["run-1"]
    assert told(after) == [("resend", "run-1"), ("resend", "run-3"), ("command", "run-1")]
    for message in (welcome, *after):
        await a.give_down(message)
    await a.pump()
    assert sorted(record["run"] for record in a.records.assignments()) == ["run-1", "run-3"]
    assert a.rows(HOLDS) == [] and a.rows(STOP) == []


# --- one node's launcher killed, real processes -----------------------------------------------------


REPOSITORY = Path(__file__).resolve().parents[3]
MODULE = [sys.executable, "-m", "tests.component.distributed.test_dist_two_installations"]
ENGINE = [sys.executable, "-m", "ralphd.testing.distfake.children", "engine"]
HITS = "guard-hits"
SCRIPT = {"events": 2, "hold_at": 1, "hold_timeout": 120}


def launcher_process(config: str, hits: str, *disabled: str) -> int:
    """``python -m ralphd.dist.launcher``, its start writing down the guards it reached."""
    opened = server.Launcher.open

    def open_and_tell(self) -> None:
        opened(self)
        Path(hits).write_bytes(codec.canonical_dumps(seam.hits()))

    server.Launcher.open = open_and_tell
    with seam.disabled(*disabled):
        return server.main([config])


def _default_sigint() -> None:
    signal.signal(signal.SIGINT, signal.SIG_DFL)


class Host:
    """One installation on this machine: its state directory, its run root (beside the other's), its
    launcher and worker processes, and its link through a relay of its own."""

    def __init__(self, directory: Path, name: str, processes: list[subprocess.Popen]) -> None:
        self.name = name
        self.directory = directory / name  # its configs, logs and engine list
        self.root = directory / f"runs-{name}"
        self.socket = directory / f"{name}.sock"
        self.processes = processes
        self.proxy = FrameProxy(seed=70)
        self.welcomes: list[dict] = []
        self.launcher: subprocess.Popen | None = None
        self.directory.mkdir()
        self.identity = worker_start.init_installation(str(self.directory / "state"), str(self.root))
        (self.directory / "launcher.json").write_bytes(codec.canonical_dumps({
            "socket": str(self.socket),
            "run_root": str(self.root),
            "engine_command": [*ENGINE, str(self.directory)],
            "launch_timeout": 600,
        }))
        self._tap_welcomes()

    def _tap(self, data: Data) -> bool:
        frame = codec.decode(data)
        if frame["type"] == "welcome":
            self.welcomes.append(frame)
        return False  # nothing is dropped

    def _tap_welcomes(self) -> None:
        self.proxy.set_mode("drop", match=self._tap)

    def spawn(self, role: str, argv: list[str]) -> subprocess.Popen:
        with open(self.directory / f"{role}.log", "ab") as log:
            process = subprocess.Popen(
                argv, cwd=REPOSITORY, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log,
                preexec_fn=_default_sigint,  # noqa: PLW1509
            )
        self.processes.append(process)
        return process

    def log(self, role: str) -> str:
        return (self.directory / f"{role}.log").read_text(errors="replace")

    async def start_launcher(self) -> dict[str, int]:
        """A launcher process of the node, once it listens: the guards its start reached."""
        hits = self.directory / HITS
        hits.unlink(missing_ok=True)
        self.launcher = process = self.spawn(
            "launcher", [*MODULE, "launcher", str(self.directory / "launcher.json"), str(hits)]
        )

        def listening() -> bool | None:
            assert process.poll() is None, self.log("launcher")
            with socket.socket(socket.AF_UNIX) as probe:
                try:
                    probe.connect(str(self.socket))
                except (FileNotFoundError, ConnectionRefusedError):
                    return None
            return True

        await wait_for_event_async(listening, what=f"{self.name}'s launcher to listen")
        return codec.decode(hits.read_bytes())

    def kill_launcher(self) -> None:
        assert self.launcher.poll() is None, self.log("launcher")
        self.launcher.kill()
        self.launcher.wait(wait_bound())

    def start_worker(self, url: str) -> None:
        config = self.directory / "worker.json"
        config.write_bytes(codec.canonical_dumps({
            "node": self.name,
            "controller_url": url,
            "state_dir": str(self.directory / "state"),
            "run_root": str(self.root),
            "launcher_socket": str(self.socket),
            "heartbeat_interval": 1,
            "heartbeat_deadline": 600,
            "backoff_base": 1,
            "backoff_ceiling": 1,
            "retransmit_interval": 5,
        }))
        self.spawn("worker", [sys.executable, "-m", "ralphd.dist.worker", str(config)])

    async def welcomed(self, count: int = 1) -> None:
        await wait_for_event_async(
            lambda: len(self.welcomes) >= count or None, what=f"{self.name}'s welcome {count}"
        )

    async def reconnect(self) -> None:
        """Cut the node's link and wait for its worker's next one to be welcomed."""
        before = len(self.welcomes)
        self.proxy.set_mode("cut")
        self.proxy.set_mode("pass")
        self._tap_welcomes()
        await self.welcomed(before + 1)

    def query(self, run: str, assignment: str) -> dict:
        """What the node's launcher says of the assignment."""
        with socket.socket(socket.AF_UNIX) as asked:
            asked.settimeout(wait_bound())
            asked.connect(str(self.socket))
            asked.sendall(launcher_wire.line_of({"verb": "query", "run": run, "assignment": assignment}))
            with asked.makefile("rb") as replies:
                return launcher_wire.message_of(replies.readline())

    async def state(self, run: str, assignment: str, state: str) -> dict:
        """Wait for the node's launcher to answer `state` for the assignment."""

        def answered() -> dict | None:
            found = self.query(run, assignment)
            return found if found["state"] == state else None

        return await wait_for_event_async(answered, what=f"{self.name}'s launcher to answer {state}")

    def records_of_the_launcher(self) -> dict[str, bytes]:
        """Every file its launchers keep, but the count of launchers that opened the run root."""
        kept = self.root / ".launcher"
        return {
            str(path.relative_to(kept)): path.read_bytes()
            for path in sorted(kept.rglob("*"))
            if path.is_file() and path.name != "generation.json"
        }

    def engines(self) -> list[tuple[int, int]]:
        return fake.engines_of(self.directory)

    async def at_hold(self, run: str) -> None:
        await wait_for_event_async(
            lambda: any(one["record"] == "event" for one in read_oracle(self.root / run)) or None,
            what=f"{run}'s engine to reach its hold",
        )

    def release_engine(self, run: str, assignment: str) -> None:
        engine_records.send_command(
            self.root / run, inbox=1, command=f"release-{run}", assignment=assignment, epoch=1, kind="release"
        )


class Cluster:
    """The controller process and the two hosts."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.processes: list[subprocess.Popen] = []
        self.catalogue = directory / "catalogue.db"
        journalled.init_catalogue(str(self.catalogue))
        self.a = Host(directory, "node-a", self.processes)
        self.b = Host(directory, "node-b", self.processes)

    async def start_controller(self) -> int:
        config = self.directory / "controller.json"
        config.write_bytes(codec.canonical_dumps({
            "listen_host": own_host(),
            "listen_port": 0,
            "catalogue": str(self.catalogue), **journalled.directories(str(self.catalogue)),
            "admin_socket": str(self.directory / "admin.sock"),
            "heartbeat_interval": 1,
            "heartbeat_deadline": 600,
            "auth": "none",
            "node_auth": "none",
        }))
        with open(self.directory / "controller.log", "ab") as log:
            process = subprocess.Popen(  # noqa: ASYNC220
                [sys.executable, "-m", "ralphd.dist.controller", str(config)], cwd=REPOSITORY,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=log,
                preexec_fn=_default_sigint,  # noqa: PLW1509
            )
        self.processes.append(process)
        said = await asyncio.wait_for(asyncio.to_thread(process.stdout.readline), wait_bound())
        assert said.startswith(b"controller: listening on "), said
        return int(said.rsplit(b":", 1)[1])

    async def admin(self, verb: str, **arguments: Any) -> None:
        reader, writer = await asyncio.open_unix_connection(str(self.directory / "admin.sock"))
        try:
            writer.write(socket_line.line({"verb": verb, **arguments}) + b"\n")
            reply = codec.decode(await asyncio.wait_for(reader.readline(), wait_bound()))
            assert reply["ok"], reply
        finally:
            writer.close()

    def rows(self, sql: str) -> list[tuple]:
        observer = sqlite3.connect(f"file:{self.catalogue}?mode=ro", uri=True, isolation_level=None)
        try:
            return observer.execute(sql).fetchall()
        finally:
            observer.close()

    async def assigned(self, run: str, host: Host) -> str:
        """`run` submitted to `host`'s node: its assignment's id, once accepted."""
        await self.admin("submit", run=run, payload=SCRIPT, node=host.name)

        def accepted() -> str | None:
            found = self.rows(
                f"SELECT assignment_id FROM assignments WHERE run_id = '{run}' AND delivery = 'accepted'"
            )
            return found[0][0] if found else None

        return await wait_for_event_async(accepted, what=f"{run}'s acceptance")

    def close(self) -> None:
        for process in self.processes:
            process.kill()
            process.wait(wait_bound())
            if process.stdout is not None:
                process.stdout.close()
        # an engine is its launcher's child, not the test's: ended by the identity it wrote down
        for host in (self.a, self.b):
            for pid, started in host.engines():
                if engine_records.proc_running(pid, started):
                    with contextlib.suppress(ProcessLookupError):
                        os.kill(pid, signal.SIGKILL)


@contextlib.asynccontextmanager
async def cluster():
    """A controller and both nodes, registered, linked and welcomed."""
    with tempfile.TemporaryDirectory(prefix="two-") as short:  # a socket path is short
        one = Cluster(Path(short))
        try:
            port = await one.start_controller()
            url = f"ws://{own_host()}:{port}"
            async with (
                FrameRelay(one.a.proxy, url, name="node-a") as relay_a,
                FrameRelay(one.b.proxy, url, name="node-b") as relay_b,
            ):
                for host, relay in ((one.a, relay_a), (one.b, relay_b)):
                    await one.admin("register", node=host.name, identity=host.identity)
                    await host.start_launcher()
                    host.start_worker(relay.url)
                    await host.welcomed()
                yield one
        finally:
            one.close()


async def test_launcher_crash_never_touches_another_node() -> None:
    """node-a's launcher has spawned an engine and has neither matched nor reaped it when node-b's
    launcher is killed and started again."""
    async with cluster() as one:
        a, b = one.a, one.b
        os.mkfifo(a.directory / fake.GATE_FIFO)  # node-a's engine waits before it takes its run's lock
        on_b = await one.assigned("run-2", b)
        await b.at_hold("run-2")
        await b.state("run-2", on_b, "live")
        on_a = await one.assigned("run-1", a)
        await a.state("run-1", on_a, "starting")
        await wait_for_event_async(lambda: a.engines() or None, what="node-a's engine at the gate")
        # a request node-a's launcher has begun to read
        reader, writer = await asyncio.open_unix_connection(str(a.socket))
        line = launcher_wire.line_of({"verb": "query", "run": "run-1", "assignment": on_a})
        writer.write(line[:10])
        await writer.drain()
        before = a.records_of_the_launcher()

        b.kill_launcher()
        hits = await b.start_launcher()

        assert hits["launcher_scoped"] > 0 and hits["launcher_start_reconcile"] > 0
        await a.reconnect()  # node-a's next hello says what its launcher holds now
        assert one.rows(HOLDS) == [], "J5: another node's launcher restart holds this node's run"
        assert a.records_of_the_launcher() == before
        writer.write(line[10:])
        reply = launcher_wire.message_of(await asyncio.wait_for(reader.readline(), wait_bound()))
        writer.close()
        assert (reply["state"], reply["lock"]) == ("starting", "free")
        assert len(a.engines()) == 1

        await wait_for_event_async(
            lambda: fake.open_fifo(a.directory / fake.GATE_FIFO, b"go"), what="node-a's engine at the gate"
        )
        await a.at_hold("run-1")
        await a.state("run-1", on_a, "live")
        a.release_engine("run-1", on_a)
        b.release_engine("run-2", on_b)
        await wait_for_event_async(
            lambda: one.rows(VERDICTS) == [("run-1", "succeeded"), ("run-2", "succeeded")] or None,
            what="both verdicts",
        )

        # node-a's launcher kept its child's status; node-b's next one adopted its engine
        assert a.query("run-1", on_a)["evidence"] == "child"
        assert b.query("run-2", on_b)["evidence"] == "record"
        assert (len(a.engines()), len(b.engines())) == (1, 1)
        assert one.rows(HOLDS) == [] and one.rows(STOP) == []


def main(argv: list[str]) -> int:
    role, arguments = argv[0], argv[1:]
    return {"launcher": launcher_process}[role](*arguments)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
