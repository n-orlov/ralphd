"""A worker's start (PRD P.14) and the run-root binding it makes with its launcher (P.5).

The worker's state directory and run root are real, its launcher is the real one served in this
process on a Unix socket, and its controller is the real hello admission on a real catalogue behind a
loopback websocket, one that reissues no launch authority. Time is the fake clock.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import os
import socket
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import assignments, commands, links, opening
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Ledger
from ralphd.dist.launcher.launcher import Launcher, state_path
from ralphd.dist.launcher.server import serve
from ralphd.dist.lock import try_lock_directory
from ralphd.dist.protocol import codec, engine_records, launcher_wire, seam, transport, upgrade
from ralphd.dist.protocol.durable import write_record
from ralphd.dist.store import catalogue as store
from ralphd.dist.worker import start as worker_start
from ralphd.dist.worker.launcher_client import LauncherClient, LauncherMismatch
from ralphd.dist.worker.link import Renewal
from ralphd.dist.worker.records import WorkerRecords
from ralphd.dist.worker.worker import Worker
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.relay import own_host
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

BOUND = {"run": "run-1", "epoch": 1, "assignment": "a-1", "kind": "note", "arguments": "{}", "principal": {"id": "local", "name": "local"}}
ANSWER = {"answer": "ok", "result": None, "source": "engine"}


class KeptLink(Renewal):
    def __call__(self) -> None:
        return None


class Node:
    """node-a's installation, provisioned, bound and handed the three seeded assignments, and its
    launcher behind a socket that keeps what it was asked.

    With no `identity` it is a fresh one, made by ``--init``'s own code.
    """

    def __init__(
        self,
        path: Path,
        short: Path,
        *,
        engine_command: tuple[str, ...] = ("/bin/true",),
        identity: str | None = "inst-a",
    ) -> None:
        self.engine_command = list(engine_command)
        self.path = path
        self.state = path / "state"
        self.run_root = path / "runs"
        self.socket = short / "launcher.sock"
        self.config_file = path / "worker.json"
        if identity is None:
            identity = worker_start.init_installation(str(self.state), str(self.run_root))
        else:
            self.state.mkdir(mode=0o700)
            self.run_root.mkdir(mode=0o700)
            write_record(self.state / worker_start.IDENTITY_FILE, {"identity": identity})
            write_record(engine_records.run_root_marker_path(self.run_root), {"identity": identity})
            upgrade.write_mark(str(self.state / upgrade.STATE_MARK))
            upgrade.write_mark(str(self.run_root / upgrade.RUN_ROOT_MARK))
        self.identity = identity
        self.records = WorkerRecords(self.state)
        self.clock = FakeClock()
        self.backoffs = self.awaited = 0  # the link's backoffs entered, and those `backoff` has seen
        self.asked: list[dict] = []
        self.launchers: list[Launcher] = []
        self.launcher = self.open_launcher(self.run_root)

    def open_launcher(self, run_root: Path) -> Launcher:
        launcher = Launcher(
            run_root=str(run_root), engine_command=self.engine_command, launch_timeout=10, clock=FakeClock()
        )
        launcher.open()
        self.launchers.append(launcher)
        return launcher

    def handle(self, line: bytes) -> dict:
        """What `serve` calls: the current launcher, with the request kept."""
        self.asked.append(codec.decode(line))
        return self.launcher.handle(line)

    def verbs(self) -> set[str]:
        return {request["verb"] for request in self.asked}

    async def take_assignments(self) -> None:
        await self.records.bind(manifests.CATALOGUE, 5)
        for n in (1, 2, 3):
            (self.run_root / f"run-{n}").mkdir()
            await self.records.accept(manifests.assignment_frame(n))

    def config(self, url: str) -> dict:
        config = {
            "node": "node-a",
            "controller_url": url,
            "state_dir": str(self.state),
            "run_root": str(self.run_root),
            "launcher_socket": str(self.socket),
            # past anything a test moves the clock by: `Admitting` sends no heartbeat to be heard by
            "heartbeat_interval": 1000,
            "heartbeat_deadline": 3000,
            "backoff_base": 1,
            "backoff_ceiling": 4,
            "retransmit_interval": 5,
        }
        self.config_file.write_bytes(codec.canonical_dumps(config))
        return worker_start.load_config(str(self.config_file))

    @contextlib.asynccontextmanager
    async def launching(self):
        server = await serve(self, str(self.socket))
        async with server:
            yield

    @contextlib.asynccontextmanager
    async def running(self, url: str):
        """The start sequence of the checked installation, until the block ends.

        The worker keeps its link whatever its launcher reads: an engine of ``/bin/true`` is
        ``ambiguous`` as soon as it has exited, at a moment no test chooses."""
        installation = worker_start.check_installation(str(self.state), str(self.run_root))
        worker = Worker(clock=self.clock, store=self.records, jitter=self.jitter)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(worker_start, "Renewal", KeptLink)
            task = asyncio.ensure_future(worker_start.serve_forever(worker, self.config(url), installation))
            try:
                yield task
            finally:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    def jitter(self) -> float:
        """No part off a backoff. The link draws it as it goes to sleep, with nothing awaited between,
        so a draw says that sleep's timer is armed."""
        self.backoffs += 1
        return 0.0

    async def backoff(self) -> float:
        """Wait for the worker to be backing off, and say for how long. An ingestion's pause is a
        timer too, so a near deadline alone does not say the link is asleep."""

        def wait() -> float | None:
            if self.backoffs == self.awaited:
                return None
            due = self.clock.next_deadline()
            left = None if due is None else due - self.clock.monotonic()
            return left if left is not None and left <= 4 else None  # not a link's own deadlines

        left = await wait_for_event_async(wait, what="the worker to back off")
        self.awaited = self.backoffs
        return left


@pytest.fixture
def node(tmp_path):
    with tempfile.TemporaryDirectory(prefix="ws-") as short:
        one = Node(tmp_path, Path(short))
        seam.reset_hits()
        yield one
        for launcher in one.launchers:
            launcher.close()


class Admitting:
    """The controller's end: the real hello admission, keeping each hello and what it came to."""

    def __init__(self, path: Path, monkeypatch, *, seed: bool = True) -> None:
        """Without `seed` the catalogue is a new one: no node is registered and nothing handed out."""
        database = path / "catalogue.db"
        database.touch()
        store.create_catalogue(database, manifests.CATALOGUE).close()
        if seed:
            conn = sqlite3.connect(database, isolation_level=None)
            manifests.seed_catalogue(conn, bindings=["c-1", "c-2"])
            conn.close()
        self.conn = store.open_connection(database)
        self.ledger = Ledger(self.conn, die=pytest.fail)
        self.controller = Controller(clock=FakeClock(), node_auth="none")
        self.hellos: list[dict] = []
        self.admissions: list = []
        self.at_receipt = lambda: None
        self.seen: list = []
        real = links.accept_hello

        def accept(controller, ledger, message, connection):
            self.seen.append(self.at_receipt())
            admission, link = real(controller, ledger, message, connection)
            self.hellos.append(codec.decode(message))
            self.admissions.append(admission)
            return admission, link

        monkeypatch.setattr(links, "accept_hello", accept)
        self.connects: list[tuple] = []  # the name, identity and refusal of each `connect` that arrived
        judge = opening._judge

        def judged(view, stage1, node_auth):
            found = judge(view, stage1, node_auth)
            self.connects.append((stage1["name"], stage1["identity"], found.reason))
            return found

        monkeypatch.setattr(opening, "_judge", judged)

    @contextlib.asynccontextmanager
    async def listening(self, port: int = 0):
        handler = functools.partial(links.serve_link, self.controller, self.ledger, wait_bound())
        async with transport.listen(handler, own_host(), port) as server:
            yield f"ws://{own_host()}:{server.sockets[0].getsockname()[1]}"

    def eligible(self) -> bool:
        return any(link.eligible for link in self.controller.links.values() if link.node == "node-a")

    async def welcomed(self) -> None:
        await wait_for_event_async(lambda: self.eligible() or None, what="the node to be eligible")

    def holds(self) -> list:
        return self.ledger.read(lambda view: view.rows("SELECT run_id, cause FROM holds"))


@pytest.fixture
def controller(tmp_path, monkeypatch):
    # it admits and welcomes and hands out nothing: what a start does by itself is what shows
    monkeypatch.setattr(assignments, "resends_for", lambda view, manifest: [])
    monkeypatch.setattr(commands, "deliveries", lambda view, installation: [])
    one = Admitting(tmp_path, monkeypatch)
    yield one
    one.conn.close()


def command_states(hello: dict) -> dict[str, str]:
    return {command["command"]: command["state"] for entry in hello["entries"] for command in entry.get("commands", ())}


async def test_a_start_marks_begun_commands_unfinished_then_scans_and_says_hello(node, controller) -> None:
    await node.take_assignments()
    await node.records.begin_command("c-1", BOUND)
    await node.records.answer_command("c-2", BOUND, ANSWER)
    controller.at_receipt = lambda: node.records.command("c-1")["state"]

    async with node.launching(), controller.listening() as url, node.running(url):
        await controller.welcomed()

    assert controller.seen == ["unfinished"]  # durable before the hello arrived
    [hello] = controller.hellos
    assert command_states(hello) == {"c-1": "unfinished", "c-2": "done"}
    assert (hello["scan"], hello["attempt"], hello["identity"]) == ("ok", 1, "inst-a")
    assert controller.holds() == []
    assert node.asked[0]["verb"] == "root" and node.verbs() == {"root", "query"}
    assert seam.hits()["run_root_binding"] > 0 and seam.hits()["unfinished_is_final"] > 0


async def test_the_session_of_a_link_knows_the_attempt_of_its_hello(node, controller, monkeypatch) -> None:
    """Which is what every frame of the link names, a superseded link's naming another."""
    attempts: list = []

    class Kept(worker_start.Session):
        def __init__(self, **arguments) -> None:
            attempts.append(arguments["attempt"])
            super().__init__(**arguments)

    monkeypatch.setattr(worker_start, "Session", Kept)
    await node.take_assignments()

    async with node.launching(), controller.listening() as url, node.running(url):
        await controller.welcomed()

    [hello] = controller.hellos
    assert attempts == [hello["attempt"]]


async def test_a_start_starts_no_pending_record(node, controller) -> None:
    await node.take_assignments()

    async with node.launching(), controller.listening() as url, node.running(url):
        await controller.welcomed()

    assert "start" not in node.verbs()
    assert [record["state"] for record in node.records.assignments()] == ["pending"] * 3
    assert not os.path.exists(state_path(node.run_root, "a-1"))
    [hello] = controller.hellos
    assert [entry["launcher"]["state"] for entry in hello["entries"]] == ["none"] * 3


async def test_a_start_unfinishes_an_orphan_begin_and_leaves_what_it_cannot_read(node) -> None:
    await node.records.bind(manifests.CATALOGUE, 5)
    await node.records.begin_command("c-orphan", {**BOUND, "assignment": "a-gone"})
    await node.records.begin_command("c-torn", BOUND)
    torn = node.state / "commands" / f"{hashlib.sha256(b'c-torn').hexdigest()}.json"
    torn.write_bytes(b'{"command":')

    await node.records.unfinish_begun()

    assert node.records.command("c-orphan")["state"] == "unfinished"
    assert torn.read_bytes() == b'{"command":'


async def test_a_command_log_that_cannot_be_listed_refuses_the_start(node) -> None:
    await node.records.bind(manifests.CATALOGUE, 5)
    (node.state / "commands").write_bytes(b"")

    async with node.launching():
        with pytest.raises(worker_start.StartRefused) as refused:
            async with asyncio.timeout(wait_bound()), node.running("ws://127.0.0.1:1") as task:
                await task

    assert refused.value.reason == "installation_inconsistent"
    assert node.asked == []


def _locked(node: Node):
    return try_lock_directory(node.state)


def _other_marker(node: Node):
    write_record(engine_records.run_root_marker_path(node.run_root), {"identity": "inst-b"})


def _no_identity(node: Node):
    (node.state / worker_start.IDENTITY_FILE).unlink()


def _torn_binding(node: Node):
    (node.state / worker_start.BINDING_FILE).write_bytes(b'{"catalogue":')


@pytest.mark.parametrize(
    ("break_it", "reason"),
    [
        (_locked, "worker_locked"),
        (_other_marker, "installation_mismatch"),
        (_no_identity, "installation_missing"),
        (_torn_binding, "installation_inconsistent"),
    ],
)
def test_a_refused_start_changes_no_command_and_runs_nothing(node, capsys, break_it, reason) -> None:
    asyncio.run(node.take_assignments())
    asyncio.run(node.records.begin_command("c-1", BOUND))
    node.config("ws://127.0.0.1:1")
    held = break_it(node)
    reached: list = []

    async def reach(worker, config, installation) -> None:
        reached.append(installation)

    try:
        assert worker_start.main([str(node.config_file)], serve=reach) == worker_start.EXIT_REFUSED
    finally:
        if held is not None:
            held.release()

    assert capsys.readouterr().err.startswith(f"worker: {reason}: ")
    assert reached == [] and node.records.command("c-1")["state"] == "begin"


async def test_the_worker_command_dials_and_says_hello(node, controller) -> None:
    await node.take_assignments()
    async with node.launching(), controller.listening() as url:
        node.config(url)
        child = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "ralphd.dist.worker", str(node.config_file), stdout=asyncio.subprocess.DEVNULL
        )
        try:
            await controller.welcomed()
        finally:
            child.kill()
            await child.wait()

    assert [admission.outcome for admission in controller.admissions] == ["admitted"]
    assert node.asked[0]["verb"] == "root"


def _on_another_run_root(node: Node) -> None:
    other = node.path / "other"
    other.mkdir()
    write_record(engine_records.run_root_marker_path(other), {"identity": "inst-a"})
    upgrade.write_mark(str(other / upgrade.RUN_ROOT_MARK))
    node.launcher = node.open_launcher(other)


def _under_another_marker(node: Node) -> None:
    # after the worker's own checks: the same directory, now another installation's
    write_record(engine_records.run_root_marker_path(node.run_root), {"identity": "inst-b"})


def _without_a_marker(node: Node) -> None:
    os.unlink(engine_records.run_root_marker_path(node.run_root))


@pytest.mark.parametrize("break_it", [_on_another_run_root, _under_another_marker, _without_a_marker])
async def test_a_launcher_on_another_run_root_is_asked_nothing_and_the_node_is_not_eligible(
    node, controller, break_it
) -> None:
    await node.take_assignments()
    installation = worker_start.check_installation(str(node.state), str(node.run_root))
    good = node.launcher
    break_it(node)

    async with node.launching(), controller.listening() as url:
        worker = Worker(clock=node.clock, store=node.records, jitter=node.jitter)
        task = asyncio.ensure_future(worker_start.serve_forever(worker, node.config(url), installation))
        try:
            assert await node.backoff() == 1
            await wait_for_event_async(lambda: controller.admissions or None, what="the hello")

            [admission], [hello] = controller.admissions, controller.hellos
            assert (admission.outcome, admission.reason, admission.welcome) == ("withdrawn", "launcher_mismatch", None)
            assert (hello["scan"], hello["entries"], hello["evidence"]) == ("launcher_mismatch", [], [])
            assert not controller.eligible() and controller.holds() == []
            assert node.verbs() == {"root"} and node.records.evidence() == []

            write_record(engine_records.run_root_marker_path(node.run_root), {"identity": "inst-a"})
            node.launcher = good  # and once the launcher is right, the next scan is accepted
            node.clock.advance(1)
            await controller.welcomed()
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    assert controller.hellos[-1]["attempt"] == 2


@pytest.mark.parametrize("field", ["device", "inode", "marker"])
def test_the_launcher_refuses_a_root_that_is_not_its_own(node, field: str) -> None:
    mine = {**engine_records.run_root_place(node.run_root), "marker": "inst-a"}
    assert node.launcher.handle({"verb": "root", **mine}) == {"ok": True, **mine}

    other = {"verb": "root", **mine, field: mine[field] + "0"}

    assert node.launcher.handle(other) == {"ok": False, "reason": "launcher_mismatch"}


@pytest.mark.parametrize("field", ["device", "inode", "marker"])
async def test_the_worker_checks_the_launchers_answer_and_sends_nothing_more(node, field: str) -> None:
    received: list[dict] = []

    async def answer(reader, writer) -> None:
        """A launcher that agrees to anything and names a run root of its own."""
        while line := await reader.readline():
            request = codec.decode(line)
            received.append(request)
            reply = {"ok": True, **{name: request[name] for name in ("device", "inode", "marker")}}
            reply[field] += "0"
            writer.write(launcher_wire.line_of(reply))
        writer.close()

    server = await asyncio.start_unix_server(answer, str(node.socket))
    async with server:
        client = LauncherClient(socket_path=node.socket, run_root=node.run_root, identity="inst-a")
        try:
            for call in (client.bind, functools.partial(client.query, "run-1", "a-1")):
                with pytest.raises(LauncherMismatch):
                    await asyncio.wait_for(call(), wait_bound())
        finally:  # the server's end waits for every connection to close
            await client.close()

    assert [request["verb"] for request in received] == ["root", "root"]


async def test_a_failed_dial_and_a_link_that_ends_are_redialled_after_a_growing_backoff(node, controller) -> None:
    await node.take_assignments()
    with socket.socket() as taken:  # bound and not listening: every dial is refused
        taken.bind((own_host(), 0))
        port = taken.getsockname()[1]
        async with node.launching(), node.running(f"ws://{own_host()}:{port}"):
            waited = []
            for _ in range(4):
                waited.append(await node.backoff())
                if len(waited) < 4:
                    node.clock.advance(waited[-1])
            assert waited == [1, 2, 4, 4]

            taken.close()
            async with controller.listening(port):
                node.clock.advance(4)
                await controller.welcomed()
                assert controller.hellos[-1]["attempt"] == 5

                transport.abort(controller.controller.links["inst-a"].connection)
                assert await node.backoff() == 1  # a link that carried the welcome starts over
                node.clock.advance(1)
                await wait_for_event_async(
                    lambda: len(controller.hellos) == 2 or None, what="the hello of the next link"
                )
                await controller.welcomed()

    assert controller.hellos[-1]["attempt"] == 6
