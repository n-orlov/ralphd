"""A connection that goes while a delayed trim runs and a frame's handler waits for the launcher: the
worker's own link over a loopback websocket. From then on no number is taken and nothing is handed to the
link, whoever ended it, and the trim leaves a whole file.
"""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import frames, manifest, transport
from ralphd.dist.worker import link as worker_link
from ralphd.dist.worker.scan import Scanned
from ralphd.dist.worker.session import EVENT_WINDOW, Session
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.launcher_answers import reply
from ralphd.testing.distfake.relay import own_host
from tests.component.distributed.test_dist_worker_buffer_facts import RUN, Link, backlog, line
from tests.component.distributed.test_dist_worker_trim_pace import FIRST, Unsynced, copying, settled
from tests.event_wait import wait_for_event_async

pytestmark = pytest.mark.component

HELD = 4000
DEADLINE = 15
LAST = FIRST + HELD - 1
MIDDLE = FIRST + HELD // 2
BINDING = {"run": RUN, "epoch": 1, "assignment": "a-1"}


class Dialled:
    """What `stay_linked` asks of a scanner: a clock, dial attempts and a hello."""

    def __init__(self) -> None:
        self.clock = FakeClock()
        self.store = self
        self.node, self.identity = "node-a", "inst-a"

    async def dial(self, connect):
        return await connect(1)

    async def hello(self, attempt: int, send) -> Scanned:
        await send('{"type":"hello"}')
        return Scanned(None)


async def controller_end(connection, peers: list) -> None:
    """The opening, the welcome and a resumed assignment, whose predecessor the worker's handler asks the
    launcher about, and then nothing: no frame of the worker's is acknowledged."""
    await connection.recv()
    await connection.send(frames.encode_frame("proceed", catalogue=manifests.CATALOGUE).decode())
    await connection.recv()
    welcome = frames.encode_frame(
        "welcome", link=1, attempt=1, version=frames.PROTOCOL_VERSION, catalogue=manifests.CATALOGUE, generation=5,
        positions=[],
    )
    await connection.send(welcome.decode())
    resumed = frames.encode_frame(
        "assignment", link=1, attempt=1, number=1, **manifests.assignment_frame(2, epoch=2)
    )
    await connection.send(resumed.decode())
    peers.append(connection)
    await connection.wait_closed()


async def all_there_is_to_say(session: Session) -> None:
    """Each frame that a session sends by itself or for the ingestor and the commands."""
    await session.publish()
    await session.report({"id": 1, "kind": manifest.HISTORY_KIND, "body": {}})
    await session.live(BINDING)
    await session.result("c-1", BINDING, {"answer": "applied", "result": {}, "source": "live"})
    await session._repeat()
    await session._say_heartbeat()


@pytest.mark.parametrize("ended", ["aborted_by_the_controller", "closing_by_the_controller", "aborted_by_the_worker"])
async def test_a_connection_that_goes_during_a_trim_and_a_launcher_query_takes_no_further_number(
    tmp_path, monkeypatch, ended: str
) -> None:
    records, path = await backlog(tmp_path, HELD, first=FIRST, fs=Unsynced())
    ended_well = {"epoch": 1, "outcome": "succeeded", "evidence": "child"}
    await records.finish("a-1", {**ended_well, "assignment": "a-1", "final": LAST})
    links: list[worker_link.SocketLink] = []
    peers: list = []
    handed: list[str] = []
    asked, answered, read_out = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class Recorded(worker_link.SocketLink):
        def __init__(self, **options) -> None:
            super().__init__(**options)
            links.append(self)

        async def send(self, message: str) -> None:
            handed.append(message)
            await super().send(message)

        async def _read(self, *args) -> None:
            await super()._read(*args)
            read_out.set()

    async def query(run: str, assignment: str) -> dict:
        if run != RUN:  # the handler's: it waits, the report's query open beside it
            asked.set()
        await answered.wait()
        return reply("exited", outcome="succeeded", evidence="child")

    def session(send) -> Session:
        sessions.append(
            Session(
                store=records, launches=SimpleNamespace(revoke=lambda _: None, grant=lambda _: None),
                send=send, node="node-a", identity="inst-a", clock=scanner.clock,
                retransmit_interval=5, read_event=lambda record: {"n": record["seq"]}, read_launcher=query,
                heartbeat_interval=5,
            )
        )
        return sessions[-1]

    monkeypatch.setattr(worker_link, "SocketLink", Recorded)
    scanner, sessions = Dialled(), []
    async with transport.listen(lambda connection: controller_end(connection, peers), own_host(), 0) as server:
        config = {
            "controller_url": f"ws://{own_host()}:{server.sockets[0].getsockname()[1]}",
            "heartbeat_deadline": DEADLINE, "backoff_base": 1, "backoff_ceiling": 1,
        }
        saying: asyncio.Future | None = None
        linking = asyncio.ensure_future(worker_link.stay_linked(scanner, config, session, jitter=lambda: 0.0))
        try:
            await wait_for_event_async(lambda: asked.is_set() or None, what="the launcher query")
            (link,), (one,), (peer,) = links, sessions, peers
            assert one._number == EVENT_WINDOW  # the welcome's events are sent, and the handler waits
            await records.move_watermark(RUN, 1, MIDDLE)
            await copying(records, path)
            async with records.serializer.scan():  # no step of the trim runs until the link has ended
                before = len(handed), one._number
                if ended == "aborted_by_the_controller":
                    transport.abort(peer)
                    await wait_for_event_async(lambda: read_out.is_set() or None, what="the reader's end")
                elif ended == "closing_by_the_controller":
                    peer.transport.pause_reading()  # so the connection stays between its close and its end
                    peer.protocol.send_close(transport.REFUSED_CODE, "superseded")
                    peer.send_data()
                    await wait_for_event_async(
                        lambda: link.connection.state.name == "CLOSING" or None, what="the close"
                    )
                    assert not link.connection.transport.is_closing() and not read_out.is_set()
                else:
                    scanner.clock.advance(DEADLINE)
                    assert link.cause == transport.HEARTBEAT_TIMEOUT and not read_out.is_set()
                    before = len(handed), one._number
                assert not one._closed and records._trimming
            answered.set()
            one.window = 2 * EVENT_WINDOW  # there is room for more events
            saying = asyncio.ensure_future(all_there_is_to_say(one))
            # a send on the closing connection would wait for its end: the count tells of it at once
            await wait_for_event_async(
                lambda: saying.done() or (len(handed), one._number) != before or None, what="all that is said"
            )
            assert (len(handed), one._number) == before, handed[before[0] :]
            await saying

            transport.abort(peer)
            await wait_for_event_async(lambda: one._closed or None, what="the end of the session")
            await settled(records)
            assert (len(handed), one._number) == before, handed[before[0] :]
        finally:
            answered.set()
            for peer in peers:
                transport.abort(peer)
            for task in (linking, saying):
                if task is not None:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, *transport.LINK_ERRORS):
                        await task
    assert path.read_bytes() == b"".join(line(seq) for seq in range(MIDDLE, LAST + 1))
    assert [found.name for found in path.parent.iterdir()] == [path.name] and not records.found_unreadable()


async def test_an_acceptance_that_was_handed_over_grants_its_launch_though_the_link_then_ends(tmp_path) -> None:
    records, _ = await backlog(tmp_path, 1)
    granted: list[str] = []
    link = Link(records, sent=lambda frame_type: link.session.close() if frame_type == "accepted" else None)
    link.session.launches = SimpleNamespace(grant=granted.append)
    await link.welcome()
    await link.handle("assignment", number=1, **manifests.assignment_frame(2))
    assert granted == ["a-2"]
    assert link.sent[-1]["type"] == "accepted"  # and no link ack follows
