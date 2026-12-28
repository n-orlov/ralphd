"""The frame fault proxy over real websockets on loopback: a worker end dials a `FrameRelay`, which dials
a stand-in controller, and the proxy's modes act on those sockets."""

from __future__ import annotations

import asyncio
import os

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from websockets.exceptions import ConnectionClosed

from ralphd.dist.protocol import frames, transport
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.proxy import FrameProxy
from ralphd.testing.distfake.relay import LATE, FrameRelay, PacedRelay, own_host
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

W, C = frames.WORKER, frames.CONTROLLER


async def _wait(awaitable):
    return await asyncio.wait_for(awaitable, wait_bound())


async def _until(condition, what: str) -> None:
    await wait_for_event_async(lambda: condition() or None, what=what, interval=0.01)


class Controller:
    """A websocket server that queues what each connection reads, `None` when the connection ends."""

    def __init__(self) -> None:
        self.links: asyncio.Queue = asyncio.Queue()

    async def handle(self, connection) -> None:
        got: asyncio.Queue = asyncio.Queue()
        self.links.put_nowait((connection, got))
        try:
            while True:
                got.put_nowait(await transport.recv_text(connection))
        except ConnectionClosed:
            got.put_nowait(None)


@pytest.fixture
async def rig():
    controller, proxy = Controller(), FrameProxy(seed=11)
    async with transport.listen(controller.handle, "127.0.0.1", 0) as server:
        target = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        async with FrameRelay(proxy, target, name="node-a") as relay:
            opened = []

            async def connect():
                """A worker connection and the controller's side of it, both ready."""
                worker = await _wait(transport.dial(relay.url))
                opened.append(worker)
                connection, got = await _wait(controller.links.get())
                await transport.send_text(worker, "ready")
                assert await _wait(got.get()) == "ready"
                return worker, connection, got

            yield proxy, connect, controller, relay
            for worker in opened:
                transport.abort(worker)
        for _ in range(controller.links.qsize()):
            transport.abort(controller.links.get_nowait()[0])
        server.close(close_connections=False)
        for connection in list(server.connections):
            transport.abort(connection)


async def _read(connection, count: int) -> list[str]:
    return [await _wait(transport.recv_text(connection)) for _ in range(count)]


async def _queued(got: asyncio.Queue, count: int) -> list:
    return [await _wait(got.get()) for _ in range(count)]


async def test_frames_pass_and_drop_and_duplicate_reach_the_sockets(rig):
    proxy, connect, _, _ = rig
    worker, connection, got = await connect()
    proxy.set_mode("drop", sender=W, match=lambda data: data == "f2")
    proxy.set_mode("duplicate", sender=W, match=lambda data: data == "f3")
    for data in ("f1", "f2", "f3", "f4"):
        await transport.send_text(worker, data)
    assert await _queued(got, 4) == ["f1", "f3", "f3", "f4"]
    await transport.send_text(connection, "g1")
    assert await _read(worker, 1) == ["g1"]


async def test_a_stalled_close_is_held_until_pass(rig):
    proxy, connect, _, _ = rig
    worker, _, got = await connect()
    proxy.set_mode("stall", sender=W)
    await transport.send_text(worker, "f1")
    transport.abort(worker)
    link = proxy.links[0]
    await _until(lambda: W in link.gone, "the relay reads the worker's abort")
    assert got.empty()
    proxy.set_mode("pass")
    assert await _queued(got, 2) == ["f1", None]


async def test_half_close_delivers_what_was_sent_then_ends_the_stream(rig):
    proxy, connect, _, _ = rig
    worker, _, got = await connect()
    proxy.set_mode("stall")
    await transport.send_text(worker, "f1")
    await transport.send_text(worker, "f2")
    link = proxy.links[0]
    await _until(lambda: len(proxy.held()) == 2, "both frames are stalled")
    proxy.set_mode("half-close", sender=W)
    proxy.set_mode("pass")
    assert await _queued(got, 3) == ["f1", "f2", None]
    assert W in link.ended
    with pytest.raises(ConnectionClosed):
        await _wait(transport.recv_text(worker))


async def test_a_held_frame_arrives_on_the_superseded_link_after_a_reconnect(rig):
    proxy, connect, _, _ = rig
    old_worker, _, old_got = await connect()
    proxy.set_mode("delay", sender=W, count=1)
    await transport.send_text(old_worker, "late")
    await _until(proxy.held, "the frame is delayed")
    proxy.set_mode("cut", notify=(W,))
    with pytest.raises(ConnectionClosed):
        await _wait(transport.recv_text(old_worker))
    proxy.set_mode("pass")
    new_worker, _, new_got = await connect()
    assert proxy.links[0].superseded
    proxy.release(proxy.held()[0])
    assert await _queued(old_got, 1) == ["late"]
    await transport.send_text(new_worker, "fresh")
    assert await _queued(new_got, 1) == ["fresh"]


async def test_a_cut_ends_both_sockets_and_refuses_new_ones(rig):
    proxy, connect, controller, relay = rig
    worker, _, got = await connect()
    proxy.set_mode("cut")
    assert await _queued(got, 1) == [None]
    with pytest.raises(ConnectionClosed):
        await _wait(transport.recv_text(worker))
    refused = await _wait(transport.dial(relay.url))  # accepted by the relay, then aborted
    with pytest.raises(ConnectionClosed):
        await _wait(transport.recv_text(refused))
    assert controller.links.empty() and len(proxy.links) == 1
    proxy.set_mode("pass")
    await connect()


async def test_a_late_dial_to_a_closed_relay_reaches_no_other_process(rig, monkeypatch):
    """The port of a closed relay is soon another server's; its address is no other process's."""
    *_, relay = rig
    assert relay.url.startswith(f"ws://{own_host()}:")
    elsewhere = Controller()
    async with transport.listen(elsewhere.handle, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        with pytest.raises(OSError):
            await _wait(transport.dial(f"ws://{own_host()}:{port}"))
    assert elsewhere.links.empty()
    hosts = set()
    for pid in (1, 255, 256, 65535, 65536, 4194303):  # up to the highest id Linux gives
        monkeypatch.setattr(os, "getpid", lambda pid=pid: pid)
        hosts.add(own_host())
    assert len(hosts) == 6 and "127.0.0.1" not in hosts


async def test_a_paced_link_keeps_its_rate_through_a_stall_and_makes_up_no_idle_time():
    """The relay's process stands still past the time of every frame that waits: all of them are then
    delivered at once. A frame sent after a time with nothing to send still takes its own time."""
    clock, controller, size = FakeClock(), Controller(), 100
    async with transport.listen(controller.handle, "127.0.0.1", 0) as server:
        target = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        async with PacedRelay(FrameProxy(seed=11), target, name="node-a", clock=clock) as relay:
            worker = await _wait(transport.dial(relay.url))
            try:
                _, got = await _wait(controller.links.get())
                relay.rate = 10 * size  # a frame takes a tenth of a second
                for n in range(5):
                    await transport.send_text(worker, str(n) * size)
                await _until(lambda: clock.next_deadline() is not None, "the first frame to be on the link")
                assert not relay.carried
                clock.advance(1.0)  # one stall, past the time of all five
                await _until(lambda: len(relay.carried) == 5 or clock.next_deadline() is not None, "the frames")
                assert len(relay.carried) == 5, "what the stall lost is not made up"
                assert [(await _wait(got.get()))[0] for _ in range(5)] == ["0", "1", "2", "3", "4"]

                clock.advance(5.0)  # nothing waits to be sent
                await transport.send_text(worker, "5" * size)
                await _until(lambda: clock.next_deadline() is not None, "the next frame to be on the link")
                assert clock.next_deadline() == pytest.approx(clock.monotonic() + 0.1 - LATE)
                assert len(relay.carried) == 5
                clock.advance(0.1)
                assert (await _wait(got.get()))[0] == "5"
            finally:
                relay.rate = None
                clock.advance(60.0)  # a frame still on the link would hold its direction for ever
                transport.abort(worker)
                server.close(close_connections=False)
                for connection in list(server.connections):
                    transport.abort(connection)
