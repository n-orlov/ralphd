"""A link that ends lets go of its open report query (PRD C.2): the next scan and `welcome` complete
though the launcher never answered it, and its answer, when it comes, is worth nothing. The worker's own
link loop, scanner, session and launcher client, over a loopback websocket and a launcher's socket.

The report's query fails once, and its repeat is held open. Then the connection goes, while the handler
has handled an acknowledgement, while it waits for the launcher itself for a resumed assignment, or
beside a look of the ingestor.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import tempfile

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec, engine_records, frames, transport
from ralphd.dist.worker import link as worker_link
from ralphd.dist.worker.ingest import Ingestor
from ralphd.dist.worker.launch import Launches
from ralphd.dist.worker.launcher_client import LauncherClient
from ralphd.dist.worker.records import WorkerRecords
from ralphd.dist.worker.scan import Scanner
from ralphd.dist.worker.session import Session
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.launcher_answers import reply
from ralphd.testing.distfake.relay import own_host
from tests.event_wait import wait_for_event_async

pytestmark = pytest.mark.component

IDENTITY = "inst-a"
REPORTED = "a-1"  # the finished assignment


class Launcher:
    """A launcher's end of its socket. Each query for the finished assignment is answered as the next
    word of `script` says, and as ended once that is empty: refused, or held, with no answer at all."""

    def __init__(self, run_root: str) -> None:
        self.root = {**engine_records.run_root_place(run_root), "marker": IDENTITY}
        self.script: list[str] = []
        self.asked: list[str] = []  # the assignments queried
        self.held: list[asyncio.StreamWriter] = []
        self.dropped: list[asyncio.StreamWriter] = []  # those of them whose client went

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while line := await reader.readline():
            request = codec.decode(line)
            if request["verb"] == "root":
                answer = {"ok": True, **self.root}
            else:
                assignment = request["assignment"]
                self.asked.append(assignment)
                word = self.script.pop(0) if assignment == REPORTED and self.script else None
                if word == "held":
                    self.held.append(writer)
                    await reader.read()  # to the end of the connection
                    self.dropped.append(writer)
                    return  # the writer is left, for a late answer
                if word == "refused":
                    answer = {"ok": False, "reason": "unknown_run"}
                elif assignment == REPORTED:
                    answer = reply("exited", outcome="succeeded", evidence="child")
                else:
                    answer = reply("none")
            writer.write(codec.canonical_dumps(answer) + b"\n")
        writer.close()


class Controller:
    """The controller's end of each link: the opening, then a welcome, and what a test says."""

    def __init__(self, launcher: Launcher) -> None:
        self.launcher = launcher
        self.links: list = []  # the connections, welcomed
        self.got: list[list[dict]] = []  # the frames of each, after its hello

    async def serve(self, connection) -> None:
        with contextlib.suppress(*transport.LINK_ERRORS):
            await connection.recv()
            await connection.send(frames.encode_frame("proceed", catalogue=manifests.CATALOGUE).decode())
            hello = codec.decode(await connection.recv())
            if not self.links:  # the scan has had its answers: now the report's
                self.launcher.script = ["refused", "held"]
            number = len(self.links) + 1
            got: list[dict] = []
            self.links.append((connection, hello["attempt"]))
            self.got.append(got)
            await connection.send(frames.encode_frame(
                "welcome", link=number, attempt=hello["attempt"], version=frames.PROTOCOL_VERSION,
                catalogue=manifests.CATALOGUE, generation=5, positions=[],
            ).decode())
            async for message in connection:
                got.append(codec.decode(message))

    async def send(self, frame_type: str, **fields) -> None:
        connection, attempt = self.links[-1]
        sent = frames.encode_frame(frame_type, link=len(self.links), attempt=attempt, **fields)
        await connection.send(sent.decode())

    def kinds(self, link: int) -> list[str]:
        return [one["type"] for one in self.got[link - 1]] if len(self.got) >= link else []


class Worker:
    def __init__(self, root, run_root: str, socket_path: str) -> None:
        self.records = WorkerRecords(root / "state")
        self.run_root = run_root
        self.clock = FakeClock()
        self.client = LauncherClient(socket_path=socket_path, run_root=run_root, identity=IDENTITY)
        self.sessions: list[Session] = []
        self.ingestor = Ingestor(
            store=self.records, query=self.client.query, report=self.report, run_root=run_root,
            clock=self.clock, buffered=self.publish,
        )

    async def report(self, entry) -> None:
        await self.sessions[-1].report(entry)

    async def publish(self) -> None:
        await self.sessions[-1].publish()

    def session(self, send) -> Session:
        self.sessions.append(Session(
            store=self.records,
            launches=Launches(store=self.records, request=self.client.request, clock=self.clock, delay=float),
            send=send, node="node-a", identity=IDENTITY, clock=self.clock, retransmit_interval=5,
            read_event=lambda event: {"n": event["seq"]}, read_launcher=self.client.query,
            attempt=self.records.attempt(),
        ))
        return self.sessions[-1]


async def until(check, what: str):
    return await wait_for_event_async(lambda: check() or None, what=what)


@contextlib.asynccontextmanager
async def linked(root, *, events: bool):
    """A worker with one finished assignment, and with `events` another one with an event to send,
    linked to its controller."""
    (root / "state").mkdir()
    (root / "runs").mkdir()
    run_root = str(root / "runs")
    with tempfile.TemporaryDirectory() as short:  # a socket's path has little room
        socket_path = os.path.join(short, "launcher.sock")
        launcher = Launcher(run_root)
        serving = await asyncio.start_unix_server(launcher.serve, socket_path)
        controller = Controller(launcher)
        worker = Worker(root, run_root, socket_path)
        await worker.records.bind(manifests.CATALOGUE, 5)
        await worker.records.accept(manifests.assignment_frame(1))
        done = {"assignment": REPORTED, "epoch": 1, "outcome": "succeeded", "evidence": "child", "final": 0}
        await worker.records.finish(REPORTED, done)
        if events:
            await worker.records.accept(manifests.assignment_frame(2))
            await worker.records.buffer_event({
                "run": "run-2", "epoch": 1, "seq": 1, "device": "1", "inode": "2", "start": 0, "end": 1,
                "sha256": "0" * 64, "chain": "0" * 64,
            })
        scanner = Scanner(
            store=worker.records, bind=worker.client.bind, query=worker.client.query, run_root=run_root,
            node="node-a", identity=IDENTITY, clock=worker.clock,
        )
        try:
            async with transport.listen(controller.serve, own_host(), 0) as server:
                config = {
                    "controller_url": f"ws://{own_host()}:{server.sockets[0].getsockname()[1]}",
                    "heartbeat_deadline": 1000, "backoff_base": 1, "backoff_ceiling": 1,
                }
                linking = asyncio.ensure_future(
                    worker_link.stay_linked(scanner, config, worker.session, jitter=lambda: 0.0)
                )
                try:
                    yield worker, controller, launcher
                finally:
                    linking.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await linking
        finally:
            for writer in launcher.held:
                writer.close()
            await worker.client.close()
            serving.close()


async def held_repeat(worker: Worker, launcher: Launcher, controller: Controller) -> None:
    """The report's query fails, and at the next interval its repeat is open."""
    await until(lambda: worker.sessions and worker.sessions[0]._failed, "the query that fails")
    assert not launcher.held
    worker.clock.advance(5)
    await until(lambda: launcher.held, "the repeat")
    assert "finished" not in controller.kinds(1)


async def next_link(worker: Worker, launcher: Launcher, controller: Controller) -> None:
    """The connection goes; the worker dials again, scans and is welcomed, and reports."""
    (connection, _), old = controller.links[0], worker.sessions[0]
    number = old._number
    transport.abort(connection)
    await until(lambda: launcher.dropped, "the launcher to see its client go")

    def reported() -> bool:
        worker.clock.advance(1)  # the backoff before the next dial
        return "finished" in controller.kinds(2)

    await until(reported, "the report on the next link")
    assert old._closed and launcher.held == launcher.dropped

    launcher.held[0].write(codec.canonical_dumps(reply("exited", outcome="succeeded", evidence="child")) + b"\n")
    for _ in range(20):
        await asyncio.sleep(0)
    await old.publish()
    assert old._number == number and "finished" not in controller.kinds(1)
    assert controller.kinds(2).count("finished") == 1


async def test_the_link_ends_after_the_handler_took_an_ack_beside_the_open_repeat(tmp_path) -> None:
    async with linked(tmp_path, events=True) as (worker, controller, launcher):
        await held_repeat(worker, launcher, controller)
        event = next(one for one in controller.got[0] if one["type"] == "events")  # repeated at the interval too
        await controller.send("link_ack", dispositions=[{"number": event["number"], "disposition": "applied"}])
        await until(lambda: worker.sessions[0]._in_window == 0, "the ack to take effect")
        assert not launcher.dropped, "the query is still open"

        await next_link(worker, launcher, controller)


async def test_the_link_ends_while_the_handler_waits_behind_the_open_repeat(tmp_path) -> None:
    """The handler asks about a resumed assignment's predecessor, which the client's one request at a
    time puts behind the report's query. It returns, and so the link is closed, only once that query is
    given up: at the connection's end, before `close` is reached."""
    async with linked(tmp_path, events=False) as (worker, controller, launcher):
        await held_repeat(worker, launcher, controller)
        await controller.send("assignment", number=1, **manifests.assignment_frame(3, epoch=2))
        await until(lambda: worker.client._turn._waiters, "the handler to wait for the client")
        assert "a-3" not in launcher.asked and not worker.sessions[0]._closed

        await next_link(worker, launcher, controller)
        assert "a-3" in launcher.asked, "the handler's own query went, on a connection of its own"


async def test_the_link_ends_beside_a_look_of_the_ingestor(tmp_path) -> None:
    async with linked(tmp_path, events=False) as (worker, controller, launcher):
        await held_repeat(worker, launcher, controller)
        for _ in range(2):
            look = asyncio.ensure_future(worker.ingestor.ingest())
            await until(look.done, "the ingestor's look, beside the open query")
            await look
        assert not launcher.dropped, "the query is still open"

        await next_link(worker, launcher, controller)
