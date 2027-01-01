"""Heartbeats, half-open links, backoff and the handshake timeout (PRD Decision 6, B.2, B.3).

The half-open cases join a worker's real start sequence (and the real launcher) to the controller's
real start sequence through the frame relay, whose `stall` and `blackhole` modes leave both sockets up
and keep each side's end of stream and errors from the other. Both ends run on one fake clock, so a
deadline passes when the test says so and nothing here waits one out.
"""

from __future__ import annotations

import asyncio
import contextlib
import random
import socket
import tempfile
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs, opening

needs.require_websockets()

from ralphd.dist.controller import assignments, commands, links
from ralphd.dist.controller import start as controller_start
from ralphd.dist.protocol import codec, frames, transport
from ralphd.dist.worker import link as worker_link
from ralphd.dist.worker import start as worker_start
from ralphd.dist.worker.scan import Scanned
from ralphd.dist.worker.worker import Worker
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.proxy import FrameProxy, of_type
from ralphd.testing.distfake.relay import FrameRelay, own_host
from tests.component.distributed.test_dist_worker_start import Admitting, Node
from tests.event_wait import wait_for_event_async
from tests.component.distributed import journalled

pytestmark = pytest.mark.component

INTERVAL = 2
DEADLINE = 6
BASE, CEILING = 1, 16
# as close to a deadline as a test gets without passing it
SHORT = 0.001


class Watched(FakeClock):
    """The fake clock, telling what was slept and what is armed."""

    def __init__(self) -> None:
        super().__init__()
        self.slept: list[float] = []

    async def sleep(self, delay: float) -> None:
        self.slept.append(delay)
        await super().sleep(delay)

    def due(self, delay: float) -> int:
        """How many timers are armed to run exactly `delay` from now."""
        return sum(not timer.cancelled and at == self.monotonic() + delay for at, _, timer in self._armed)


class Beating(Node):
    """node-a with a heartbeat each `INTERVAL` and a deadline of `DEADLINE`."""

    def __init__(self, path: Path, short: Path) -> None:
        super().__init__(path, short)
        self.clock = Watched()

    def config(self, url: str) -> dict:
        config = super().config(url)
        config.update(
            heartbeat_interval=INTERVAL, heartbeat_deadline=DEADLINE, backoff_base=BASE, backoff_ceiling=CEILING
        )
        return config


@pytest.fixture
def node(tmp_path):
    with tempfile.TemporaryDirectory(prefix="hb-") as short:
        one = Beating(tmp_path, Path(short))
        yield one
        for launcher in one.launchers:
            launcher.close()


@pytest.fixture
def controller(tmp_path, monkeypatch, node):
    monkeypatch.setattr(assignments, "resends_for", lambda view, manifest: [])
    monkeypatch.setattr(commands, "deliveries", lambda view, installation: [])
    one = Admitting(tmp_path, monkeypatch)
    one.controller.clock = node.clock
    yield one
    one.conn.close()


class Ends:
    """Both ends of the links made while it is in place: the worker's links and sessions, and the
    connections the controller admitted."""

    def __init__(self, monkeypatch) -> None:
        self.links: list[worker_link.SocketLink] = []
        self.sessions: list = []
        self.connections: list = []
        self.handling = asyncio.Event()  # cleared, the worker's handler is stuck in its next frame
        self.handling.set()
        ends = self

        class Link(worker_link.SocketLink):
            def __init__(self, **kwargs) -> None:
                super().__init__(**kwargs)
                ends.links.append(self)

        class Session(worker_start.Session):
            def __init__(self, **kwargs) -> None:
                super().__init__(**kwargs)
                ends.sessions.append(self)

            async def handle(self, message: str) -> None:
                await ends.handling.wait()
                await super().handle(message)

        accept = links.accept_hello

        def accepted(controller, ledger, message, connection):
            self.connections.append(connection)
            return accept(controller, ledger, message, connection)

        monkeypatch.setattr(worker_link, "SocketLink", Link)
        monkeypatch.setattr(worker_start, "Session", Session)
        monkeypatch.setattr(links, "accept_hello", accepted)


class Cluster:
    """The controller's start sequence, a relay in front of it and node-a's worker behind that."""

    def __init__(self, node: Beating, controller: Admitting, ends: Ends) -> None:
        self.node = node
        self.clock: Watched = node.clock
        self.controller = controller
        self.ends = ends
        self.proxy = FrameProxy(seed=53, clock=node.clock)
        self.heard: dict[str, list[str]] = {frames.WORKER: [], frames.CONTROLLER: []}

    def tap(self) -> None:
        """Keep the type of every frame either end gives the relay. A `pass` removes the tap."""
        for sender, kept in self.heard.items():

            def keep(data, kept=kept) -> bool:
                kept.append(codec.decode(data)["type"])
                return False  # the rule takes nothing

            self.proxy.set_mode("drop", sender=sender, match=keep)

    @property
    def link(self):
        """The controller's link of node-a."""
        return self.controller.controller.links.get("inst-a")

    def disconnects(self) -> list:
        return self.rows("SELECT node, link, cause FROM node_disconnects ORDER BY id")

    def rows(self, sql: str) -> list:
        return self.controller.ledger.read(lambda view: view.rows(sql))

    def runs(self) -> list:
        """Everything a lost link must leave alone."""
        return [
            self.rows(f"SELECT * FROM {table} ORDER BY rowid")
            for table in ("runs", "assignments", "verdicts", "holds", "stop", "completion_pending")
        ]

    def files(self) -> list[bytes]:
        """The catalogue, its ``-wal`` and its ``-shm``, byte for byte."""
        return [Path(f"{self.node.path / 'catalogue.db'}{suffix}").read_bytes() for suffix in ("", "-wal", "-shm")]

    async def welcomed(self, number: int = 1) -> None:
        """Wait for a link of an id of at least `number` that both ends hold."""

        def both():
            link = self.link
            if link is None or not link.eligible or link.link < number:
                return None
            sessions = self.ends.sessions
            return True if sessions and sessions[-1]._link == (link.link, link.attempt) else None

        await wait_for_event_async(both, what="a welcomed link")

    async def beat(self) -> None:
        """One heartbeat interval: both ends hear the other's."""
        self.clock.advance(INTERVAL)
        now = self.clock.monotonic()
        await wait_for_event_async(
            lambda: (self.ends.links[-1].heard == now and self.link.heard == now) or None, what="both heartbeats"
        )


@contextlib.asynccontextmanager
async def clustered(node: Beating, controller: Admitting, monkeypatch, capsys):
    one = Cluster(node, controller, Ends(monkeypatch))
    config = {
        "listen_host": own_host(),
        "listen_port": 0,
        "catalogue": str(node.path / "catalogue.db"), **journalled.directories(str(node.path / "catalogue.db")),
        "admin_socket": str(node.socket.parent / "admin.sock"),
        "heartbeat_interval": INTERVAL,
        "heartbeat_deadline": DEADLINE,
    }
    serving = asyncio.ensure_future(
        controller_start.serve_forever(controller.controller, config, controller.ledger)
    )
    printed: list[str] = []

    def listening():
        printed.append(capsys.readouterr().out)
        found = "".join(printed).partition(f"controller: listening on {own_host()}:")[2]
        return int(found.split()[0]) if "\n" in found else None

    try:
        port = await wait_for_event_async(listening, what="the controller to listen")
        async with node.launching(), FrameRelay(one.proxy, f"ws://{own_host()}:{port}", name="node-a") as relay:
            one.url = relay.url
            yield one
    finally:
        serving.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await serving


def said(capsys, seen: list[str]) -> str:
    """Everything written to stderr since `seen` began."""
    seen.append(capsys.readouterr().err)
    return "".join(seen)


def no_close_frame(connection) -> bool:
    return connection.protocol.close_sent is None and connection.protocol.close_rcvd is None


async def test_heartbeats_both_ways_keep_an_idle_link_up(node, controller, monkeypatch, capsys) -> None:
    await node.take_assignments()
    async with clustered(node, controller, monkeypatch, capsys) as cluster:
        cluster.tap()
        async with node.running(cluster.url):
            await cluster.welcomed()
            number = cluster.link.link
            for _ in range(3 * DEADLINE // INTERVAL):
                await cluster.beat()
            assert cluster.link.link == number and cluster.link.eligible
            assert len(cluster.ends.links) == 1 and cluster.ends.links[0].cause is None
            assert cluster.disconnects() == []
            for sender in (frames.WORKER, frames.CONTROLLER):
                assert cluster.heard[sender].count("heartbeat") == 3 * DEADLINE // INTERVAL


@pytest.mark.parametrize("mode", ["stall", "blackhole"])
async def test_a_half_open_link_is_detected_by_both_sides_and_ends_no_run(
    node, controller, monkeypatch, capsys, mode
) -> None:
    await node.take_assignments()
    err: list[str] = []
    async with clustered(node, controller, monkeypatch, capsys) as cluster, node.running(cluster.url):
        await cluster.welcomed()
        for _ in range(3):
            await cluster.beat()
        before = cluster.runs()
        number = cluster.link.link
        [mine], [theirs] = cluster.ends.links, cluster.ends.connections
        activated = cluster.clock.monotonic()
        cluster.proxy.set_mode(mode)

        cluster.clock.advance(DEADLINE - SHORT)  # the heartbeats go out and are not delivered
        assert mine.cause is None and cluster.link.link == number
        assert cluster.disconnects() == []

        cluster.clock.advance(activated + DEADLINE + INTERVAL - cluster.clock.monotonic())
        assert mine.cause == "heartbeat_timeout"
        await wait_for_event_async(lambda: cluster.disconnects() or None, what="the controller's detection")

        assert cluster.disconnects() == [("node-a", number, "heartbeat_timeout")]
        assert cluster.link is None or cluster.link.link != number
        assert no_close_frame(mine.connection) and no_close_frame(theirs)
        assert f"worker: link {number} ended: heartbeat_timeout" in said(capsys, err)
        assert f"controller: link {number} of node-a ended: heartbeat_timeout" in said(capsys, err)
        assert cluster.runs() == before  # a link ended, and nothing else

        cluster.proxy.set_mode("pass")

        def again():
            cluster.clock.advance(0.25)
            link = cluster.link
            return True if link is not None and link.eligible and link.link > number else None

        await wait_for_event_async(again, what="the worker to be linked again")
        assert cluster.runs() == before


@pytest.mark.parametrize("mode", ["stall", "blackhole"])
async def test_a_half_open_link_is_detected_by_both_sides_behind_a_stuck_handler(
    node, controller, monkeypatch, capsys, mode
) -> None:
    """However many frames wait for the worker's handler, it hears the controller and its silence."""
    await node.take_assignments()
    async with clustered(node, controller, monkeypatch, capsys) as cluster, node.running(cluster.url):
        await cluster.welcomed()
        await cluster.beat()
        before = cluster.runs()
        number = cluster.link.link
        [mine] = cluster.ends.links
        cluster.ends.handling.clear()
        # past the frames it holds and the library's own buffer, and for many deadlines: a live link
        for _ in range(2 * worker_link.INBOX + 4):
            await cluster.beat()
        assert mine.cause is None and cluster.link.link == number and cluster.disconnects() == []
        silent = cluster.clock.monotonic()
        cluster.proxy.set_mode(mode)

        cluster.clock.advance(DEADLINE - SHORT)
        assert mine.cause is None and cluster.disconnects() == []
        cluster.clock.advance(silent + DEADLINE + INTERVAL - cluster.clock.monotonic())
        assert mine.cause == "heartbeat_timeout"
        await wait_for_event_async(lambda: mine.connection.transport.is_closing() or None, what="the abort")
        await wait_for_event_async(lambda: cluster.disconnects() or None, what="the controller's detection")
        assert cluster.disconnects() == [("node-a", number, "heartbeat_timeout")]
        assert no_close_frame(mine.connection)
        assert cluster.runs() == before

        cluster.proxy.set_mode("pass")
        cluster.ends.handling.set()

        def again():
            cluster.clock.advance(0.25)
            link = cluster.link
            return True if link is not None and link.eligible and link.link > number else None

        await wait_for_event_async(again, what="the worker to be linked again")
        assert cluster.runs() == before


async def test_a_withheld_welcome_is_a_handshake_timeout_at_both_ends(node, controller, monkeypatch, capsys) -> None:
    await node.take_assignments()
    err: list[str] = []
    async with clustered(node, controller, monkeypatch, capsys) as cluster:
        # the opening passes, and the welcome is held
        cluster.proxy.set_mode("delay", sender=frames.CONTROLLER, match=of_type("welcome"))
        async with node.running(cluster.url):
            await controller.welcomed()  # the welcome is sent, and held on the way
            cluster.proxy.set_mode("stall")
            before = cluster.runs()
            [mine] = cluster.ends.links
            number = cluster.link.link

            cluster.clock.advance(DEADLINE - SHORT)
            assert mine.cause is None and cluster.disconnects() == []
            cluster.clock.advance(2 * SHORT)  # past it, however the sum rounds

            assert mine.cause == "handshake_timeout" and not mine.welcomed
            await wait_for_event_async(lambda: cluster.disconnects() or None, what="the controller's detection")
            assert cluster.disconnects() == [("node-a", number, "handshake_timeout")]
            assert "worker: link ended: handshake_timeout" in said(capsys, err)
            assert cluster.runs() == before


def readings(monkeypatch) -> list[str]:
    """Every text frame either end, or the relay between them, has read from here on."""
    read: list[str] = []
    receive = transport.recv_text

    async def recorded(connection) -> str:
        message = await receive(connection)
        read.append(message)
        return message

    monkeypatch.setattr(transport, "recv_text", recorded)
    return read


def failures(monkeypatch) -> list[int]:
    """What the worker counts, at each backoff from here on, as failed in a row; no wait is jittered."""
    counted: list[int] = []

    def whole(delay, draw):
        def waited(count: int) -> float:
            counted.append(count)
            return delay(count)

        return waited

    monkeypatch.setattr(worker_link, "jittered", whole)
    return counted


@contextlib.asynccontextmanager
async def relinked(node, cluster: Cluster, monkeypatch):
    """The worker on its second link, whose `welcome` the relay keeps, with nothing more delivered
    either way; `late(sender)` hands the peer of `sender` a frame of the first link on the second."""
    read, failed = readings(monkeypatch), failures(monkeypatch)

    async def kept(count: int):
        def both():
            found = [one for one in cluster.proxy.held() if of_type("welcome")(one.data)]
            return found if len(found) == count and cluster.link is not None and cluster.link.eligible else None

        return await wait_for_event_async(both, what=f"welcome {count} to be kept")

    keep = {"sender": frames.CONTROLLER, "match": of_type("welcome"), "count": 1}
    cluster.proxy.set_mode("delay", **keep)
    async with node.running(cluster.url):
        [first] = await kept(1)
        old = frames.peek_envelope(first.data)
        cluster.proxy.set_mode("cut")
        cluster.proxy.set_mode("pass")
        cluster.proxy.set_mode("delay", **keep)
        await wait_for_event_async(lambda: failed or None, what="the backoff")
        cluster.clock.advance(BASE)  # the whole of it: the next dial is now
        second = (await kept(2))[1]
        assert first.link.superseded and not second.link.superseded
        cluster.proxy.set_mode("stall")

        async def late(sender: str) -> None:
            message = first.data
            if sender == frames.WORKER:
                message = frames.encode_frame("heartbeat", link=old[0], attempt=old[1]).decode()
            before = read.count(message)
            peer = frames.WORKER if sender == frames.CONTROLLER else frames.CONTROLLER
            second.link.sinks[peer].frame(message)
            await wait_for_event_async(lambda: read.count(message) > before or None, what="the late frame")

        yield second, late, failed


async def test_a_superseded_links_frame_does_not_count_in_the_handshake(
    node, controller, judging, monkeypatch, capsys
) -> None:
    """Its `welcome` is not the current link's: neither end is past its handshake, or heard, by it."""
    await node.take_assignments()
    err: list[str] = []
    async with clustered(node, controller, monkeypatch, capsys) as cluster:
        async with relinked(node, cluster, monkeypatch) as (_, late, failed):
            before, binding = cluster.runs(), node.records.binding()
            mine, number = cluster.ends.links[-1], cluster.link.link
            judging.counting = False
            heard, files = cluster.link.heard, cluster.files()

            cluster.clock.advance(DEADLINE - 1)
            await late(frames.CONTROLLER)
            await late(frames.WORKER)

            assert not mine.welcomed and mine.number is None and mine.heard is None
            assert cluster.link.heard == heard
            assert mine.cause is None and cluster.link.link == number and cluster.files() == files
            said(capsys, err)
            err.clear()
            cluster.clock.advance(1 + SHORT)

            assert mine.cause == "handshake_timeout"
            assert "worker: link ended: handshake_timeout" in said(capsys, err)
            ended = ("node-a", number, "handshake_timeout")
            await wait_for_event_async(lambda: ended in cluster.disconnects() or None, what="the controller's end")
            await wait_for_event_async(lambda: len(failed) == 2 or None, what="the next backoff")
            assert failed == [1, 2]  # and the link carried no frame: the backoff goes on growing
            assert cluster.runs() == before and node.records.binding() == binding


async def test_a_superseded_links_frame_is_no_sign_of_life(node, controller, judging, monkeypatch, capsys) -> None:
    await node.take_assignments()
    async with clustered(node, controller, monkeypatch, capsys) as cluster:
        async with relinked(node, cluster, monkeypatch) as (welcome, late, _):
            mine, number = cluster.ends.links[-1], cluster.link.link
            await late(frames.CONTROLLER)  # ahead of the link's own
            assert not mine.welcomed
            cluster.proxy.set_mode("pass")
            cluster.proxy.release(welcome)
            await cluster.welcomed(number)
            assert mine.number == number and mine.welcomed
            await cluster.beat()
            judging.counting = False
            before, spoken, files = cluster.runs(), cluster.clock.monotonic(), cluster.files()
            cluster.proxy.set_mode("stall")

            for _ in range(DEADLINE - 1):
                cluster.clock.advance(1)
                await late(frames.CONTROLLER)
                await late(frames.WORKER)
            assert mine.heard == spoken == cluster.link.heard
            assert mine.cause is None and cluster.link.link == number and cluster.files() == files
            cluster.clock.advance(1 + SHORT)

            assert mine.cause == "heartbeat_timeout"
            ended = ("node-a", number, "heartbeat_timeout")
            await wait_for_event_async(lambda: ended in cluster.disconnects() or None, what="the controller's end")
            assert cluster.runs() == before


async def test_a_connection_that_says_no_hello_is_cut_at_the_deadline(node, controller, monkeypatch, capsys) -> None:
    err: list[str] = []
    async with clustered(node, controller, monkeypatch, capsys) as cluster:
        async with transport.dial(cluster.url) as silent:
            await wait_for_event_async(lambda: cluster.clock.due(DEADLINE) or None, what="the wait for a hello")
            cluster.clock.advance(DEADLINE - SHORT)
            assert "handshake_timeout" not in said(capsys, err)
            cluster.clock.advance(2 * SHORT)  # past it, however the sum rounds
            with pytest.raises(transport.LINK_ERRORS):
                await transport.recv_text(silent)
            assert silent.protocol.close_rcvd is None
        assert "controller: a connection ended: handshake_timeout" in said(capsys, err)
        assert cluster.disconnects() == []  # no node to record it for


# ---- the worker's handshake and backoff ---------------------------------------------------------


class Dialling:
    """What `stay_linked` asks of a scanner: a clock, dial attempts and a hello."""

    def __init__(self) -> None:
        self.clock = Watched()
        self.store = self
        self.attempts = 0
        self.node, self.identity = "node-a", "inst-a"  # what the opening says

    async def dial(self, connect):
        self.attempts += 1
        return await connect(self.attempts)

    async def hello(self, attempt: int, send) -> Scanned:
        await send('{"type":"hello"}')
        return Scanned(None)


@contextlib.asynccontextmanager
async def redialling(url: str, draw=lambda: 0.0):
    scanner = Dialling()
    config = {
        "controller_url": url, "heartbeat_deadline": DEADLINE, "backoff_base": BASE, "backoff_ceiling": CEILING
    }

    class Unheard:
        async def handle(self, message: str) -> None:
            raise AssertionError(message)

        def close(self) -> None:
            pass

    task = asyncio.ensure_future(worker_link.stay_linked(scanner, config, lambda send: Unheard(), jitter=draw))
    try:
        yield scanner
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def refused_url() -> str:
    """A URL nothing listens on."""
    with socket.socket() as unused:
        unused.bind((own_host(), 0))
        return f"ws://{own_host()}:{unused.getsockname()[1]}"


async def backoffs(url: str, draw, count: int) -> list[float]:
    """The first `count` waits between dials of `url`, none of them cut short."""
    async with redialling(url, draw) as scanner:
        for n in range(1, count + 1):
            await wait_for_event_async(lambda: len(scanner.clock.slept) == n or None, what=f"backoff {n}")
            assert scanner.attempts == n
            delay = scanner.clock.slept[-1]
            scanner.clock.advance(delay - SHORT)
            for _ in range(20):
                await asyncio.sleep(0)
            assert scanner.attempts == n  # not before the whole wait
            scanner.clock.advance(2 * SHORT)  # past it, however the sum rounds
        return scanner.clock.slept[:count]


async def test_reconnects_back_off_exponentially_with_jitter_and_a_ceiling(capsys) -> None:
    count = 9
    nominal = [min(CEILING, BASE * 2**n) for n in range(count)]
    seed = 530
    print(f"jitter seed {seed}")
    delays = await backoffs(refused_url(), random.Random(seed).random, count)
    drawn = random.Random(seed)
    assert delays == [whole * (1 - drawn.random() / 2) for whole in nominal]
    assert all(whole / 2 < delay <= whole for delay, whole in zip(delays, nominal, strict=True))
    assert delays[:4] == sorted(delays[:4])  # growing
    assert max(delays) <= CEILING < BASE * 2 ** (count - 1)  # capped
    assert len(set(delays[4:])) > 1  # and jittered there too
    assert await backoffs(refused_url(), random.Random(seed + 1).random, count) != delays


def test_a_worker_draws_its_jitter_at_random_unless_it_is_given() -> None:
    assert Worker(clock=FakeClock(), store=None).jitter is random.random


@pytest.mark.parametrize("scheme", ["ws", "wss"])  # stalled in the upgrade, and in TLS before it
async def test_a_stalled_upgrade_ends_in_a_handshake_timeout(capsys, scheme) -> None:
    opened: list = []
    closed: list = []

    async def silent(reader, writer) -> None:
        opened.append(writer)
        with contextlib.suppress(OSError):
            await reader.read()  # to the end of the stream, answering nothing
        closed.append(writer)
        writer.close()

    server = await asyncio.start_server(silent, own_host(), 0)
    err: list[str] = []
    try:
        async with redialling(f"{scheme}://{own_host()}:{server.sockets[0].getsockname()[1]}") as scanner:
            await wait_for_event_async(lambda: opened or None, what="the dial")
            scanner.clock.advance(DEADLINE - SHORT)
            assert "handshake_timeout" not in said(capsys, err) and scanner.clock.slept == []
            scanner.clock.advance(2 * SHORT)  # past it, however the sum rounds
            await wait_for_event_async(lambda: closed or None, what="the dial to be given up")
            await wait_for_event_async(lambda: scanner.clock.slept or None, what="the backoff")
            assert "worker: link ended: handshake_timeout" in said(capsys, err)
            assert "worker: link failed: handshake_timeout" in said(capsys, err)
            assert scanner.clock.slept == [BASE]
            scanner.clock.advance(BASE)
            await wait_for_event_async(lambda: len(opened) == 2 or None, what="the next dial")
    finally:
        server.close()


async def test_one_timeout_covers_the_upgrade_the_hello_and_the_welcome(capsys) -> None:
    """Time spent before the hello is time the welcome no longer has."""
    heard: list = []

    async def mute(connection) -> None:
        heard.append(connection)
        with contextlib.suppress(*transport.LINK_ERRORS):
            await opening.answer(connection)
            await connection.recv()
            await connection.wait_closed()

    err: list[str] = []
    async with transport.listen(mute, own_host(), 0) as server:
        url = f"ws://{own_host()}:{server.sockets[0].getsockname()[1]}"
        scanner = Dialling()
        release = asyncio.Event()
        sent = scanner.hello

        async def slow(attempt: int, send) -> Scanned:
            await release.wait()
            return await sent(attempt, send)

        scanner.hello = slow
        config = {"controller_url": url, "heartbeat_deadline": DEADLINE, "backoff_base": 1, "backoff_ceiling": 1}

        class Unheard:
            async def handle(self, message: str) -> None:
                raise AssertionError(message)

            def let_go(self) -> None:
                pass

            def close(self) -> None:
                pass

        task = asyncio.ensure_future(
            worker_link.stay_linked(scanner, config, lambda send: Unheard(), jitter=lambda: 0.0)
        )
        try:
            await wait_for_event_async(lambda: heard or None, what="the dial")
            scanner.clock.advance(DEADLINE - 1)  # a long scan
            release.set()
            for _ in range(20):
                await asyncio.sleep(0)
            scanner.clock.advance(1)
            await wait_for_event_async(lambda: scanner.clock.slept or None, what="the backoff")
            assert "worker: link ended: handshake_timeout" in said(capsys, err)
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


async def test_a_slow_handler_is_no_silence_and_a_silent_peer_cuts_a_stuck_one() -> None:
    peers: list = []

    async def peer(connection) -> None:
        peers.append(connection)
        await connection.wait_closed()

    clock = Watched()
    handled: list[str] = []
    stuck = asyncio.Event()

    async def handle(message: str) -> None:
        handled.append(message)
        await stuck.wait()

    async with transport.listen(peer, own_host(), 0) as server:
        link = worker_link.SocketLink(clock=clock, deadline=DEADLINE, attempt=1)
        await link.open(f"ws://{own_host()}:{server.sockets[0].getsockname()[1]}")
        serving = asyncio.ensure_future(link.serve(handle))
        try:
            await wait_for_event_async(lambda: peers or None, what="the peer")
            for n in range(5):
                await peers[0].send(f"frame {n}")
                now = clock.monotonic()
                await wait_for_event_async(lambda: link.heard == now or None, what="the frame")
                clock.advance(DEADLINE - 1)
            assert link.cause is None and handled == ["frame 0"]
            clock.advance(1)
            assert link.cause == "heartbeat_timeout"
            await wait_for_event_async(lambda: link.connection.transport.is_closing() or None, what="the abort")
            assert no_close_frame(link.connection)
            stuck.set()
            assert await serving is True
            assert handled == [f"frame {n}" for n in range(5)]
        finally:
            stuck.set()
            serving.cancel()


async def test_a_backlog_keeps_every_frame_in_order_but_no_repeat_of_one_that_waits(monkeypatch) -> None:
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

    clock = Watched()
    handled: list[str] = []
    stuck = asyncio.Event()

    async def handle(message: str) -> None:
        handled.append(message)
        await stuck.wait()

    async with transport.listen(peer, own_host(), 0) as server:
        link = worker_link.SocketLink(clock=clock, deadline=DEADLINE, attempt=1)
        await link.open(f"ws://{own_host()}:{server.sockets[0].getsockname()[1]}")
        serving = asyncio.ensure_future(link.serve(handle))
        try:
            await wait_for_event_async(lambda: peers or None, what="the peer")
            distinct = [f"frame {n}" for n in range(4 * worker_link.INBOX)]
            for message in distinct:
                await peers[0].send(message)
            for _ in range(5):  # what a controller retransmits
                for message in distinct[1:]:
                    await peers[0].send(message)
            await peers[0].send("last")
            await wait_for_event_async(lambda: read[-1:] == ["last"] or None, what="the last frame")
            assert handled == ["frame 0"]
            stuck.set()
            await wait_for_event_async(lambda: handled[-1] == "last" or None, what="the backlog")
            assert handled == [*distinct, "last"]
            await peers[0].send(distinct[1])  # a repeat of one that waits no more is a frame like any other
            await wait_for_event_async(lambda: handled[-1] == distinct[1] or None, what="the repeat")
        finally:
            stuck.set()
            link.abort()
            await serving


# ---- versioning ---------------------------------------------------------------------------------


async def test_an_unsupported_version_is_refused_with_its_reason_and_waits_out_the_backoff(
    node, controller, monkeypatch, capsys
) -> None:
    accept = links.accept_hello

    def newer(controller, ledger, message, connection):
        hello = codec.decode(message) | {"version": frames.PROTOCOL_VERSION + 1}
        return accept(controller, ledger, codec.canonical_dumps(hello).decode(), connection)

    monkeypatch.setattr(links, "accept_hello", newer)
    err: list[str] = []
    async with node.launching(), controller.listening() as url, node.running(url):
        for n, delay in enumerate((BASE, 2 * BASE, 4 * BASE), 1):
            await wait_for_event_async(lambda: len(node.clock.slept) == n or None, what=f"backoff {n}")
            assert node.clock.slept[-1] == delay  # the node's jitter draws nothing off
            assert [(a.outcome, a.reason) for a in controller.admissions] == [("refused", "unsupported_version")] * n
            assert said(capsys, err).count("worker: link refused: unsupported_version") == n
            node.clock.advance(delay - SHORT)
            for _ in range(20):
                await asyncio.sleep(0)
            assert len(controller.admissions) == n
            node.clock.advance(2 * SHORT)  # past it, however the sum rounds


@pytest.mark.parametrize("load", [worker_start.load_config, controller_start.load_config])
def test_a_deadline_no_longer_than_the_interval_is_a_bad_config(tmp_path, node, load) -> None:
    if load is worker_start.load_config:
        config = node.config("ws://127.0.0.1:1")
    else:
        config = {
            "listen_host": own_host(), "listen_port": 0, "catalogue": str(tmp_path / "c.db"), **journalled.directories(str(tmp_path / "c.db")),
            "admin_socket": str(tmp_path / "a.sock"), "heartbeat_interval": 2, "heartbeat_deadline": 6,
        }
    path = tmp_path / "config.json"
    path.write_bytes(codec.canonical_dumps(config | {"heartbeat_deadline": config["heartbeat_interval"] + 1}))
    load(str(path))
    path.write_bytes(codec.canonical_dumps(config | {"heartbeat_deadline": config["heartbeat_interval"]}))
    with pytest.raises((worker_start.BadConfig, controller_start.BadConfig), match="heartbeat_deadline"):
        load(str(path))
