"""The witnesses of the guards of the run service's frames: ``service_changes_nothing`` and
``service_passes_the_backlog`` (PRD E.1)."""

from __future__ import annotations

import asyncio

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import frames, transport
from ralphd.dist.worker import link as worker_link
from ralphd.testing.distfake import nominated
from ralphd.testing.distfake.clock import FakeClock
from tests.component.distributed.test_dist_service_frames import (  # noqa: F401 - fixtures
    controller,
    hold_and_stop,
    linked,
    node,
    opening_frame,
    worker_files,
)
from tests.event_wait import wait_for_event_async

pytestmark = pytest.mark.component

DEADLINE = 6


@pytest.mark.parametrize("variant", ["under_a_hold_and_the_stop"])
async def test_guard_service_changes_nothing(variant: str, node, controller, monkeypatch) -> None:
    async with linked(node, controller, monkeypatch) as ends:
        answered: list = []
        ends.link.calls.issue(answered.append)
        hold_and_stop(controller)
        generation = controller.ledger.read(lambda view: view.generation)
        kept = worker_files(node)
        took: list[str] = []
        for name in ("transition", "read"):
            def recorded(*args, real=getattr(controller.ledger, name), name=name):
                took.append(name)
                return real(*args)

            monkeypatch.setattr(controller.ledger, name, recorded)

        with nominated.transition():
            await ends.down(opening_frame(ends, 1))
            await ends.down(ends.text("grant", call=1, credit=2))
            await ends.down(ends.text("cancel", call=1))
            await ends.up(ends.text("head", call=1, length=None, about={}))
            await ends.up(ends.text("mark", call=1, cursor="c", complete=None))
            await ends.up(frames.encode_data(1, b"body"))
            await ends.up(ends.text("error", call=1, reason="busy"))
            await ends.up(ends.text("end", call=1))
            await wait_for_event_async(lambda: len(answered) == 5 or None, what="the worker's frames")
            await wait_for_event_async(lambda: len(ends.taken) == 2 or None, what="the controller's frames")

        assert took == [], "service: a frame of the run service took the ledger lock"
        monkeypatch.undo()
        assert controller.ledger.read(lambda view: view.generation) == generation
        assert worker_files(node) == kept


@pytest.mark.parametrize("variant", ["two_grants_and_a_cancel"])
async def test_guard_service_passes_the_backlog(variant: str, monkeypatch) -> None:
    peers: list = []
    read: list[str] = []
    receive = transport.recv_text

    async def recorded(connection) -> str:
        read.append(await receive(connection))
        return read[-1]

    monkeypatch.setattr(transport, "recv_text", recorded)

    async def peer(connection) -> None:
        peers.append(connection)
        await connection.wait_closed()

    handled: list[str] = []
    stuck = asyncio.Event()

    async def handle(message: str) -> None:
        handled.append(message)
        await stuck.wait()

    def text(frame_type: str, **fields) -> str:
        return frames.encode_frame(frame_type, link=1, attempt=1, **fields).decode()

    async with transport.listen(peer, "127.0.0.1", 0) as server:
        link = worker_link.SocketLink(clock=FakeClock(), deadline=DEADLINE, attempt=1)
        applied: list[tuple] = []
        link.opener = lambda opening: lambda frame: applied.append((frame.type, frame.fields.get("credit")))
        await link.open(f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}")
        try:
            await wait_for_event_async(lambda: peers or None, what="the peer")
            await peers[0].send(text("welcome", version=frames.PROTOCOL_VERSION, catalogue="c", generation=1, positions=[]))
            serving = asyncio.ensure_future(link.serve(handle, await link.welcome()))
            await wait_for_event_async(lambda: handled or None, what="the handler to block")
            for n in range(1, worker_link.INBOX + 1):
                await peers[0].send(text("nack", missing=n))
            grant = text("grant", call=1, credit=2)
            with nominated.transition():
                opening = text("open", call=1, operation="logs", arguments={}, budget=1)
                for message in (opening, grant, grant, text("cancel", call=1)):
                    await peers[0].send(message)
                last = text("heartbeat")
                await peers[0].send(last)
                await wait_for_event_async(lambda: read[-1:] == [last] or None, what="the last frame")
            assert applied == [("grant", 2), ("grant", 2), ("cancel", None)], (
                "service: two equal grants and a cancel were not each applied once behind a blocked handler"
            )
            assert len(handled) == 1
            stuck.set()
        finally:
            stuck.set()
            link.abort()
        await serving
