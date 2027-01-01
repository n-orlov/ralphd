"""A viewer of a stream that stalls (PRD F.2): what it is, what the controller drops of it and tells it, how
an ending decided before stays the only one (B.4), and what the controller holds for one viewer.

The API, its web server and the sockets are real; the link's worker and launcher, where there is one, are
the real ones in this process. The clock of the controller is the fake one, so the stall time passes only
when a test lets it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import ssl
import tracemalloc
from types import SimpleNamespace

import pytest

from ralphd.dist.protocol import codec, frames
from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import api, api_listener, first_admin, following, start, streaming
from tests.component.distributed.test_dist_api_gate import CAP, revoke, token
from tests.component.distributed.test_dist_history_follow import engine_of, growing, log, ran  # noqa: F401 - a fixture
from tests.component.distributed.test_dist_history_reads import reading, world  # noqa: F401 - a fixture
from tests.component.distributed.test_dist_stream_events import (
    CLEAN_END,
    asked_with,
    came_of,
    commit,
    quiet_client,
    served,
    settled,
    turns,
)
from tests.component.distributed.test_dist_stream_logs import (
    Stream,
    clocks,  # noqa: F401 - a fixture
    settle,
    written_logs,
)
from tests.component.distributed.test_dist_tls import certificates  # noqa: F401 - a fixture
from tests.component.distributed.test_dist_admin import short  # noqa: F401 - a fixture
from tests.component.distributed.test_dist_worker_start import node  # noqa: F401 - a fixture
from tests.event_wait import wait_bound, wait_for_event_async
from tests.component.distributed import journalled

pytestmark = pytest.mark.component

# more than the sockets of a connection hold between them
MUCH = 16 * 1024 * 1024
LOGGED = b"".join(b"%07d " % number + b"x" * 1015 + b"\n" for number in range(MUCH // 1024))
EVENTS = 256
SAID = re.compile(rb"(?:id: (\S+)\n)?event: (\w+)\ndata: (.*)\n\n")


def messages(came: bytes) -> list[tuple[str | None, str, dict]]:
    """The whole events in `came`, the body of an answer in chunks, each one chunk."""
    return [
        (identity.decode() or None, name.decode(), json.loads(data)) for identity, name, data in SAID.findall(came)
    ]


async def logged(reader: asyncio.StreamReader, size: int) -> bytes:
    """The next `size` bytes of the log that a stream's answer says, read as fast as it comes."""
    came, got = b"", bytearray()
    while len(got) < size:
        came += await reader.read(1 << 20)
        end = 0
        for found in SAID.finditer(came):
            assert found[2] == b"log", found[0]
            got += json.loads(found[3])["text"].encode()
            end = found.end()
        came = came[end:]
    return bytes(got)


@pytest.fixture
def stalls(monkeypatch) -> list[tuple[float, streaming._Stall]]:
    """When each viewer was dropped or closed for stalling, on the controller's clock."""
    found: list[tuple[float, streaming._Stall]] = []
    stalled = streaming._Stall._stalled

    def seen(stall) -> None:
        found.append((stall.clock.monotonic(), stall))
        stalled(stall)

    monkeypatch.setattr(streaming._Stall, "_stalled", seen)
    return found


async def stall(world, stalls: list) -> None:
    """Lets the clock pass, half a second at a time, until a viewer is found stalled."""

    def step():
        if stalls:
            return True
        world.controller.clock.advance(streaming.STALL_LOOK_SECONDS)
        return None

    await wait_for_event_async(step, what="the viewer to stall")


@contextlib.asynccontextmanager
async def logging(world, node, stack):
    """The API over a run whose one iteration has logged `LOGGED` and whose engine runs on."""
    api_ = await stack.enter_async_context(reading(world, node))
    engine = engine_of(api_.run_dir, events=1, log_bytes=0)
    engine.start()
    stack.callback(engine.close)
    log(api_.run_dir, 1).write_bytes(LOGGED)
    yield api_


def quiet_charge(follower):
    return None if follower._call is None else follower._call.charge


@contextlib.asynccontextmanager
async def secured(world, certificates):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificates / "loopback.pem", certificates / "loopback.key")
    gate = api.Gate(world.controller, world.ledger, host="127.0.0.1", names=(), max_body=CAP)
    listener = await api_listener.open_listener(api.create_app(gate, None), "127.0.0.1", 0, ssl=context)
    try:
        trusting = ssl.create_default_context(cafile=certificates / "ca.pem")
        yield int(listener.url.rsplit(":", 1)[1]), token(world, "viewer"), trusting
    finally:
        await listener.close()


# -- a viewer that takes nothing -----------------------------------------------------------------------


@pytest.mark.parametrize("over", ["tcp", "tls"])
@pytest.mark.parametrize("seconds, taken", [(5, "nothing"), (12, "nothing"), (5, "reads_on")])
async def test_a_viewer_is_dropped_once_its_socket_has_taken_nothing_for_the_stall_time(
    world, certificates, stalls, over: str, seconds: int, taken: str  # noqa: F811
) -> None:
    world.controller.viewer_stall = seconds
    for _ in range(16):
        commit(world, EVENTS // 16, size=MUCH // EVENTS)
    async with contextlib.AsyncExitStack() as stack:
        if over == "tls":
            port, bearer, context = await stack.enter_async_context(secured(world, certificates))
        else:
            port, bearer = await stack.enter_async_context(served(world))
            context = None
        began = world.controller.clock.monotonic()
        reader = await quiet_client(stack, port, bearer, "events", context=context)

        await stall(world, stalls)

        [(at, viewer)] = stalls
        assert at - began >= seconds and viewer.dropped
        if taken == "nothing":
            for _ in range(8):  # the client takes nothing of its last message either, and is cut off
                world.controller.clock.advance(0.5)
                await turns()
        came = await came_of(reader)
        await wait_for_event_async(lambda: not world.controller.clients.count or None, what="the viewer to be freed")

    said = messages(came)
    if taken == "reads_on":
        assert said.pop() == (None, "dropped", {}) and came.endswith(CLEAN_END)
    else:
        assert not came.endswith(CLEAN_END)
    assert {name for _, name, _ in said} == {"event"} and 0 < len(said) < EVENTS
    assert [data["seq"] for _, _, data in said] == list(range(1, len(said) + 1))


@pytest.mark.parametrize("taken", ["nothing", "reads_on"])
async def test_a_dropped_viewer_resumes_from_its_last_id_to_the_whole_log(
    world, node, clocks, stalls, taken: str  # noqa: F811
) -> None:
    async with contextlib.AsyncExitStack() as stack, logging(world, node, stack) as api_:
        reader = await quiet_client(stack, api_.port, api_.bearer, "logs")
        [follower] = clocks.followers
        calls: list = []

        def full():
            if (charge := quiet_charge(follower)) is not None and not charge.taking:
                calls.append(follower._call)
                return True
            clocks()
            return None

        await wait_for_event_async(full, what="the client's socket to be full")

        await stall(world, stalls)

        # at once: its call is given up with what was buffered for it, whatever the client still waits for
        [(_, viewer)] = stalls
        [call] = calls
        told = viewer.token.told
        assert viewer.dropped and not told.buffer and not told.held and call.given_up and not call.data
        assert told.waiting is None or told.waiting.cancelled() or told.waiting.cancelling()
        if taken == "nothing":
            for _ in range(8):
                world.controller.clock.advance(0.5)
                await turns()
            await api_.freed()
        came = await came_of(reader)
        await api_.freed()
        said = messages(came)
        first = [one for one in said if one[1] == "log"]
        rest = [(name, data) for _, name, data in said[len(first):]]
        assert rest == ([] if taken == "nothing" else [("dropped", {})])
        assert came.endswith(CLEAN_END) is (taken == "reads_on")

        got = bytearray("".join(data["text"] for _, _, data in first).encode())
        assert LOGGED.startswith(got) and len(got) < len(LOGGED)
        stream = await Stream.open(api_.port, api_.bearer, headers=[("Last-Event-ID", first[-1][0])])
        got += await asyncio.wait_for(logged(stream.reader, len(LOGGED) - len(got)), wait_bound())
        stream.close()
        await api_.freed()

    assert got == LOGGED


@pytest.mark.parametrize("cut", ["stall", "revocation"])
async def test_the_history_held_for_a_viewer_is_freed_before_its_last_message_is_taken(
    world, stalls, cut: str
) -> None:
    size = 4 * 1024 * 1024  # of an event: a page is one, and the sockets take less than all of the first two
    for _ in range(4):
        commit(world, 1, size=size)
    async with contextlib.AsyncExitStack() as stack:
        port, bearer = await stack.enter_async_context(served(world))
        tracemalloc.start()
        stack.callback(tracemalloc.stop)

        def held() -> float:
            """The events' worth of memory in use, those that the connection has buffered too."""
            return tracemalloc.get_traced_memory()[0] / size

        reader = await quiet_client(stack, port, bearer, "events")
        await turns()
        # one waits for the client behind the one that the connection has not sent whole
        await wait_for_event_async(lambda: held() > 1.9 or None, what="the client's socket to be full")
        if cut == "stall":
            await stall(world, stalls)
        else:
            revoke(world, bearer)
            world.controller.clock.advance(2)
        await turns()

        assert held() < 1.5  # with nothing read by the client
        said = messages(await came_of(reader))
        await wait_for_event_async(lambda: not world.controller.clients.count or None, what="the viewer to be freed")

    assert said[-1][1:] == (("dropped", {}) if cut == "stall" else ("error", {"reason": "revoked"}))
    assert [data["seq"] for _, _, data in said[:-1]] == list(range(1, len(said)))


@pytest.mark.parametrize("over", ["tcp", "tls"])
async def test_a_viewer_whose_socket_takes_some_within_each_stall_time_is_not_dropped(
    world, certificates, stalls, over: str  # noqa: F811
) -> None:
    for _ in range(16):
        commit(world, EVENTS // 16, size=MUCH // EVENTS)
    settled(world)
    async with contextlib.AsyncExitStack() as stack:
        if over == "tls":
            port, bearer, context = await stack.enter_async_context(secured(world, certificates))
        else:
            port, bearer = await stack.enter_async_context(served(world))
            context = None
        reader = await quiet_client(stack, port, bearer, "events", context=context)
        came = b""
        for _ in range(5):  # four seconds with nothing read, then a little of it: twenty seconds in all
            for _ in range(8):
                world.controller.clock.advance(0.5)
                await turns()
            came += await asyncio.wait_for(reader.readexactly(MUCH // 32), wait_bound())
        came += await came_of(reader)

    assert not stalls
    assert [name for _, name, _ in messages(came)][-2:] == ["event", "end"]


# -- an ending that waits ------------------------------------------------------------------------------


class Blocked:
    """A client's side of an answer, which takes nothing of the message that `ending` is in, and the
    connection that holds it until it is cut."""

    def __init__(self, clock, ending: bytes) -> None:
        self.clock = clock
        self.ending = ending
        self.sent: list[bytes] = []
        self.aborted: list[float] = []
        self.gone = asyncio.Event()
        self.scope = {
            "ralphd.abort": self.abort,
            "ralphd.gone": self.gone.is_set,
            "ralphd.waiting": lambda: 100 if self.holds() else 0,
        }

    def holds(self) -> bool:
        return not self.gone.is_set() and any(self.ending in one for one in self.sent)

    def abort(self) -> None:
        self.aborted.append(self.clock.monotonic())
        self.gone.set()

    async def send(self, message) -> None:
        self.sent.append(message.get("body", b""))
        if self.holds():
            await self.gone.wait()

    async def receive(self):
        await asyncio.Event().wait()


@pytest.mark.parametrize("cut", ["stall", "revocation"])
@pytest.mark.parametrize("ending", ["events_end", "log_end", "log_error"])
async def test_an_ending_that_waits_is_the_only_one_and_its_connection_is_closed(
    world, node, clocks, monkeypatch, ending: str, cut: str  # noqa: F811
) -> None:
    async with contextlib.AsyncExitStack() as stack:
        if ending == "events_end":
            commit(world, 1)
            settled(world)
        else:
            api_ = await stack.enter_async_context(reading(world, node))
            written_logs(api_, b"one\n")
            await ran(api_)
            settle(api_)
        if ending == "log_error":

            async def failed(follower) -> following.Failed:
                return following.Failed("history_incomplete", 3)

            monkeypatch.setattr(following.Follower, "next", failed)
        bearer = token(world, "viewer")
        clock = world.controller.clock
        name = b"event: error" if ending == "log_error" else b"event: end"
        client = Blocked(clock, name)
        made = streaming.EventStream if ending == "events_end" else streaming.LogStream
        stream = made(world.controller, world.ledger, asked_with(bearer))
        run = asyncio.ensure_future(stream(client.scope, client.receive, client.send))

        def blocked():
            if client.holds():
                return True
            clocks()
            return None

        await wait_for_event_async(blocked, what="the ending")
        if ending != "events_end":  # the worker's call is given up while the ending still waits
            account = world.controller.links.get("inst-a").service.credit
            await wait_for_event_async(lambda: not account.taken_places or None, what="the call to be over")
        assert not run.done() and not client.aborted
        began = clock.monotonic()
        if cut == "revocation":
            revoke(world, bearer)

        for _ in range(14):
            clock.advance(0.5)
            await turns()
        await asyncio.wait_for(run, wait_bound())

        assert not world.controller.clients.count
        assert client.aborted[0] - began <= (5.5 if cut == "stall" else 5)
        said = [(event, data) for _, event, data in messages(b"".join(client.sent))]
        assert [event for event, _ in said if event in ("end", "error", "dropped")] == [name.decode()[7:]]
        assert client.sent[-1].startswith(name + b"\n")


# -- what is held for one viewer -----------------------------------------------------------------------


async def test_a_viewer_that_takes_nothing_is_lent_no_more_credit(
    world, node, clocks, monkeypatch  # noqa: F811
) -> None:
    waits: list[bool] = []  # one for each wait for room, True while it lasts
    room = streaming._Told._room

    async def watched(told) -> None:
        waits.append(True)
        number = len(waits) - 1
        try:
            await room(told)
        finally:
            waits[number] = False

    monkeypatch.setattr(streaming._Told, "_room", watched)
    async with contextlib.AsyncExitStack() as stack, logging(world, node, stack) as api_:
        account = world.controller.links.get("inst-a").service.credit
        other = account.open()  # another call's client that takes: it holds its share of the pool
        reader = await quiet_client(stack, api_.port, api_.bearer, "logs")
        [follower] = clocks.followers
        seen = None

        def full():
            nonlocal seen
            charge, before = quiet_charge(follower), seen
            seen = None
            if charge is not None and waits and waits[-1] and charge.held and not charge.unsent + charge.sent:
                seen = (len(waits), charge.held, follower._call.received)
                if seen == before:
                    return True
            clocks()
            return None

        await wait_for_event_async(full, what="the viewer's buffer to be full")
        charge, call = quiet_charge(follower), follower._call
        bound = account.pool - account.places + 1
        held = charge.holding
        assert 1 <= held < bound and len(call.data) == charge.held == held

        account.give_up(other)  # what it held is free, and is not lent to the viewer
        world.controller.clock.advance(following.POLL_SECONDS)
        await turns()

        assert (charge.unsent, charge.sent, charge.held) == (0, 0, held)
        assert account.free == account.pool - held
        assert sum(map(len, call.data)) <= bound * frames.MAX_DATA_BYTES
        assert not charge.taking

        reader.feed_eof()


def test_a_start_gives_the_viewers_the_configured_stall_time(short) -> None:  # noqa: F811
    journalled.init_catalogue(str(short / "catalogue.db"))
    secrets = short / "secrets"
    secrets.mkdir(mode=0o700)
    config = short / "controller.json"
    config.write_bytes(codec.canonical_dumps({
        "listen_host": "127.0.0.1", "listen_port": 0, "catalogue": str(short / "catalogue.db"), **journalled.directories(str(short / "catalogue.db")),
        "admin_socket": str(short / "admin.sock"), "heartbeat_interval": 5, "heartbeat_deadline": 15,
        "auth": "token", "node_auth": "none", first_admin.KEY: str(secrets / "first-admin"),
        "viewer_stall_timeout": 7,
    }))
    given: list[float] = []

    async def serve(controller, configured, ledger) -> None:
        given.append(controller.viewer_stall)

    assert start.main([str(config)], serve=serve) == 0
    assert given == [7]


def test_what_waits_beneath_tls_counts_as_not_taken() -> None:
    """A moment no socket can be held at: TLS has passed its bytes to the TCP transport, which has not
    passed them to the kernel."""

    def holding(size: int, **extra) -> SimpleNamespace:
        return SimpleNamespace(get_write_buffer_size=lambda: size, get_extra_info=extra.get)

    over_tls = holding(3, ssl_object=object())
    over_tls._ssl_protocol = SimpleNamespace(_transport=holding(40))

    assert (api_listener._untaken(holding(5)), api_listener._untaken(over_tls)) == (5, 43)
