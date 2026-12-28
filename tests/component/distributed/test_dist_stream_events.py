"""The stream of a run's events (PRD F.1), ``GET /api/v1/runs/{id}/events/stream``: its messages, where it
starts and resumes, its ``end``, and how it and the log stream end once their token holds no longer (B.4).

The controller and its API are the real ones in this process, over a seeded catalogue to which the tests
commit the events and verdicts. No worker is linked, but for the log stream of the last tests.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket

import pytest

from ralphd.dist.protocol import codec, cursors
from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import audit, events, following, streaming
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Decision, Ledger, Write
from ralphd.dist.store import catalogue, listing
from ralphd.testing.distfake.clock import FakeClock
from tests.component.distributed.test_dist_api_gate import ask, listening, revoke, token
from tests.component.distributed.test_dist_history_acceptance import resumed
from tests.component.distributed.test_dist_history_follow import engine_of, log, verdict
from tests.component.distributed.test_dist_history_reads import reading, world  # noqa: F401 - a fixture
from tests.component.distributed.test_dist_stream_logs import Event, Stream, cursorless
from tests.component.distributed.test_dist_worker_start import node  # noqa: F401 - a fixture
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component


def commit(world, count: int, *, run: str = "run-1", epoch: int = 1, size: int = 0) -> None:
    """The next `count` events of (`run`, `epoch`), committed as an `events` frame commits them."""

    def decide(view) -> Decision:
        first = events.committed_position(view, run, epoch) + 1
        told = [{"seq": seq, "content": {"n": seq, "pad": "x" * size}} for seq in range(first, first + count)]
        return Decision(events.commit_writes(view, {"run": run, "epoch": epoch, "events": told}))

    world.ledger.transition(decide)


def settled(world, outcome: str = "succeeded", *, run: str = "run-1", epoch: int = 1, assignment="a-1") -> None:
    world.ledger.transition(lambda view: verdict(run, epoch, assignment, outcome))


def cursor_of(epoch: int, seq: int, run: str = "run-1") -> str:
    return listing.encode_cursor("events", [epoch, seq], run)


def stepping(world, until: float | None = None):
    """Moves the controller's clock past a poll while a stream is waited for, up to `until`."""

    def step() -> None:
        if until is None or world.controller.clock.monotonic() < until:
            world.controller.clock.advance(following.POLL_SECONDS)

    return step


async def turns() -> None:
    for _ in range(50):
        await asyncio.sleep(0)


@contextlib.asynccontextmanager
async def served(world):
    async with listening(world) as port:
        yield port, token(world, "viewer")


async def opened(port: int, bearer: str, **more) -> Stream:
    stream = await Stream.open(port, bearer, of="events", **more)
    assert stream.status == 200 and stream.headers["content-type"].startswith("text/event-stream")
    return stream


async def told(stream: Stream, count: int, step=None) -> list[Event]:
    return [await stream.message(step) for _ in range(count)]


async def rest(stream: Stream, step=None) -> list[Event]:
    """Every event of `stream` to its clean end."""
    found = []
    while (event := await stream.message(step)) is not None:
        found.append(event)
    stream.close()
    return found


async def left(world) -> None:
    await wait_for_event_async(lambda: not world.controller.clients.count or None, what="the streams to be over")


def positions(found: list[Event]) -> list[tuple[int, int]]:
    assert all(one.name == "event" for one in found), found
    return [(one.data["epoch"], one.data["seq"]) for one in found]


def restarted(world, path) -> None:
    """The controller started again over its catalogue: nothing it held in memory is left."""
    world.conn.close()
    world.conn = catalogue.open_connection(path / "catalogue.db")
    world.ledger = Ledger(world.conn, die=pytest.fail)
    world.controller = Controller(clock=FakeClock(), node_auth="none")
    world.controller.auth = "token"


# -- the messages --------------------------------------------------------------------------------------


@pytest.mark.parametrize("page", ["count", "bytes"])
async def test_each_event_is_sent_with_the_cursor_of_its_own_position(world, monkeypatch, page: str) -> None:
    monkeypatch.setattr(streaming, "PAGE_EVENTS", 3 if page == "count" else 100)
    monkeypatch.setattr(streaming, "PAGE_BYTES", 1 << 20 if page == "count" else 250)
    commit(world, 7, size=100)
    settled(world)
    async with served(world) as (port, bearer):
        assert world.controller.links.get("node-a") is None
        found = await rest(await opened(port, bearer), stepping(world))
        status, listed = await ask(port, "/api/v1/events?run=run-1", bearer=bearer)
        _, first_page = await ask(port, "/api/v1/events?run=run-1&limit=3", bearer=bearer)
        await left(world)

    said, end = found[:-1], found[-1]
    assert positions(said) == [(1, seq) for seq in range(1, 8)]
    assert [one.id for one in said] == [cursor_of(1, seq) for seq in range(1, 8)]
    assert status == 200 and [one.data for one in said] == listed["items"]
    assert first_page["cursor"] == said[2].id
    assert (end.name, end.id, end.data) == ("end", None, {"epoch": 1, "verdict": "succeeded"})


async def test_a_run_that_no_node_has_yet_is_answered(world) -> None:
    world.ledger.transition(
        lambda view: Decision([Write("INSERT INTO jobs VALUES ('job-q', x'', '', 'node-a', 'run-q', 1)", ())])
    )
    async with served(world) as (port, bearer):
        stream = await opened(port, bearer, run="run-q")
        comment = await stream.event(stepping(world))

        assert comment == Event("", None, {})
        stream.close()
        await left(world)


@pytest.mark.parametrize("given", ["cursor", "Last-Event-ID"])
@pytest.mark.parametrize("found", ["a_log_cursor", "another_runs", "no_cursor"])
async def test_what_is_no_event_cursor_of_the_run_is_refused(world, given: str, found: str) -> None:
    cursor = {
        "a_log_cursor": cursors.in_log("run-1", 1, 0), "another_runs": cursor_of(1, 1, "run-2"),
        "no_cursor": "nothing",
    }[found]
    commit(world, 2)
    asked = {"query": f"?cursor={cursor}"} if given == "cursor" else {"headers": [(given, cursor)]}
    async with served(world) as (port, bearer):
        stream = await Stream.open(port, bearer, of="events", **asked)

        assert await stream.refusal() == (400, "bad_cursor")
        assert not world.controller.clients.count


@pytest.mark.parametrize(
    "asked, refused",
    [
        ({"run": "run-9"}, (404, "run_not_found")),
        ({"query": "?tail=-1"}, (400, "bad_limit")),
        ({"query": "?tail=1&cursor=x"}, (400, "bad_request")),
        ({"query": "?cursor=x", "headers": [("Last-Event-ID", "y")]}, (400, "bad_request")),
    ],
)
async def test_a_stream_is_refused_before_it_begins(world, asked: dict, refused: tuple) -> None:
    async with served(world) as (port, bearer):
        stream = await Stream.open(port, bearer, of="events", **asked)

        assert await stream.refusal() == refused
        assert not world.controller.clients.count


async def test_a_stream_starts_near_the_end(world) -> None:
    commit(world, 4)
    async with served(world) as (port, bearer):
        last = await opened(port, bearer, query="?tail=2")
        assert positions(await told(last, 2)) == [(1, 3), (1, 4)]
        none = await opened(port, bearer, query="?tail=0")
        resuming = await opened(port, bearer, query="?tail=1", headers=[("Last-Event-ID", cursor_of(1, 1))])
        more = await opened(port, bearer, query="?tail=9")
        assert positions(await told(resuming, 3)) == [(1, 2), (1, 3), (1, 4)]
        assert positions(await told(more, 4)) == [(1, seq) for seq in range(1, 5)]

        commit(world, 1)

        assert positions(await told(none, 1, stepping(world))) == [(1, 5)]
        for stream in (last, none, resuming, more):
            stream.close()
        await left(world)


async def test_a_client_past_the_limit_is_refused_busy(world) -> None:
    world.controller.clients.limit = 1
    async with served(world) as (port, bearer):
        first = await opened(port, bearer)

        second = await Stream.open(port, bearer, of="events")

        assert await second.refusal() == (503, "busy")
        assert world.controller.clients.count == 1
        first.close()
        await left(world)


# -- resuming ------------------------------------------------------------------------------------------


async def test_it_resumes_from_each_id_across_a_restart_and_a_resume(world, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(streaming, "PAGE_EVENTS", 2)
    commit(world, 3)
    async with served(world) as (port, bearer):
        stream = await opened(port, bearer)
        recorded = await told(stream, 3)
        settled(world, "failed")
        _, second = resumed(world)  # no look of the stream comes between the two: it stays open
        commit(world, 3, epoch=2)
        recorded += await told(stream, 3, stepping(world))
        settled(world, epoch=2, assignment=second)
        ending = await rest(stream, stepping(world))
        await left(world)
    assert positions(recorded) == [(epoch, seq) for epoch in (1, 2) for seq in (1, 2, 3)]
    assert cursorless(ending) == [("end", {"epoch": 2, "verdict": "succeeded"})]

    restarted(world, tmp_path)

    async with listening(world) as port:
        for given, message in enumerate(recorded, start=1):
            for asked in ({"headers": [("Last-Event-ID", message.id)]}, {"query": f"?cursor={message.id}"}):
                found = await rest(await opened(port, bearer, **asked), stepping(world))

                assert found == [*recorded[given:], *ending], (given, asked)
        await left(world)


async def test_an_ended_stream_is_continued_by_a_request_after_a_resume(world, tmp_path) -> None:
    commit(world, 2)
    settled(world, "failed")
    async with served(world) as (port, bearer):
        first = await rest(await opened(port, bearer), stepping(world))
        await left(world)
    assert positions(first[:-1]) == [(1, 1), (1, 2)]
    _, second = resumed(world)
    commit(world, 2, epoch=2)
    settled(world, epoch=2, assignment=second)

    restarted(world, tmp_path)

    async with listening(world) as port:
        for message, after in ((first[0], [(1, 2)]), (first[1], [])):
            found = await rest(
                await opened(port, bearer, headers=[("Last-Event-ID", message.id)]), stepping(world)
            )

            assert positions(found[:-1]) == [*after, (2, 1), (2, 2)]
            assert cursorless(found[-1:]) == [("end", {"epoch": 2, "verdict": "succeeded"})]
        await left(world)


# -- the end -------------------------------------------------------------------------------------------


async def test_end_comes_after_the_last_event_of_a_settled_epoch(world, monkeypatch) -> None:
    monkeypatch.setattr(streaming, "PAGE_EVENTS", 2)
    commit(world, 1)
    async with served(world) as (port, bearer):
        stream = await opened(port, bearer)
        first = await told(stream, 1)
        next_ = asyncio.ensure_future(stream.message())
        for _ in range(8):
            world.controller.clock.advance(following.POLL_SECONDS)
            await turns()
        assert not next_.done()  # no verdict is committed

        commit(world, 5)
        settled(world, "aborted")
        await wait_for_event_async(lambda: next_.done() or stepping(world)(), what="the next event")
        found = [*first, next_.result(), *await rest(stream, stepping(world))]

        assert positions(found[:-1]) == [(1, seq) for seq in range(1, 7)]
        assert cursorless(found[-1:]) == [("end", {"epoch": 1, "verdict": "aborted"})]
        await left(world)


async def test_an_epoch_without_events_ends_with_no_new_cursor(world) -> None:
    settled(world, run="run-2", assignment="a-2")
    commit(world, 2)
    settled(world, "failed")
    _, second = resumed(world)
    settled(world, "aborted", epoch=2, assignment=second)
    async with served(world) as (port, bearer):
        empty = await rest(await opened(port, bearer, run="run-2"), stepping(world))
        both = await rest(await opened(port, bearer), stepping(world))
        at_end = await rest(
            await opened(port, bearer, headers=[("Last-Event-ID", cursor_of(1, 2))]), stepping(world)
        )
        await left(world)

    assert cursorless(empty) == [("end", {"epoch": 1, "verdict": "succeeded"})]
    assert positions(both[:-1]) == [(1, 1), (1, 2)]
    # the earlier epoch's verdict ends nothing: the one end is the latest epoch's
    assert cursorless(both[-1:]) == cursorless(at_end) == [("end", {"epoch": 2, "verdict": "aborted"})]


async def test_an_open_stream_goes_on_into_a_newer_epoch(world) -> None:
    commit(world, 1)
    async with served(world) as (port, bearer):
        stream = await opened(port, bearer)
        await told(stream, 1)

        settled(world, "failed")
        _, second = resumed(world)
        next_ = asyncio.ensure_future(stream.message())
        for _ in range(8):
            world.controller.clock.advance(following.POLL_SECONDS)
            await turns()
        assert not next_.done()  # the latest epoch has no verdict
        commit(world, 1, epoch=2)
        await wait_for_event_async(lambda: next_.done() or stepping(world)(), what="the next event")
        settled(world, epoch=2, assignment=second)

        assert positions([next_.result()]) == [(2, 1)]
        assert cursorless(await rest(stream, stepping(world))) == [("end", {"epoch": 2, "verdict": "succeeded"})]
        await left(world)


# -- a token that holds no longer ------------------------------------------------------------------------


@contextlib.asynccontextmanager
async def following_stream(world, node, of: str):
    """An open stream of `of` that has sent its first message and has no ending in sight, its token, and
    what moves the clocks while it is waited for."""
    if of == "events":
        commit(world, 1)
        async with served(world) as (port, bearer):
            stream = await opened(port, bearer)
            await told(stream, 1)
            yield stream, bearer
            stream.close()
            await left(world)
        return
    async with reading(world, node) as api_:
        engine = engine_of(api_.run_dir, events=1, log_bytes=0)
        engine.start()
        log(api_.run_dir, 1).write_bytes(b"one\n")
        stream = await Stream.open(api_.port, api_.bearer)
        assert (await stream.logged(stepping(world))).bytes == b"one\n"
        yield stream, api_.bearer
        engine.close()
        stream.close()
        await api_.freed()


@pytest.mark.parametrize("of", ["events", "logs"])
async def test_a_revocation_closes_a_stream_within_five_seconds(world, node, of: str) -> None:
    async with following_stream(world, node, of) as (stream, bearer):
        revoke(world, bearer)
        bound = world.controller.clock.monotonic() + 5

        found = await rest(stream, stepping(world, bound))

        assert cursorless([one for one in found if one.name != "source"]) == [("error", {"reason": "revoked"})]


@pytest.mark.parametrize("of", ["events", "logs"])
async def test_the_expiry_closes_a_stream_within_five_seconds(world, node, of: str) -> None:
    async with following_stream(world, node, of) as (stream, _):
        clock = world.controller.clock
        expires = int(clock.time()) + 4
        world.ledger.transition(lambda view: Decision([Write("UPDATE api_tokens SET expires_at = ?", (expires,))]))
        next_ = asyncio.ensure_future(stream.message())
        while clock.time() + following.POLL_SECONDS < expires:
            clock.advance(following.POLL_SECONDS)
            await turns()
        assert not next_.done()  # the token still holds
        bound = clock.monotonic() + (expires - clock.time()) + 5

        await wait_for_event_async(lambda: next_.done() or stepping(world, bound)(), what="the ending")

        assert cursorless([next_.result()]) == [("error", {"reason": "expired"})]
        assert await rest(stream, stepping(world)) == []


def asked_with(bearer: str) -> audit.Request:
    ident = bearer.split("_")[3]
    return audit.Request(audit.Principal(ident, ident, "viewer", None, by_token=True), "api", "events", "run-1")


async def test_a_revocation_stops_the_events_of_a_page_that_is_taken_slowly(world) -> None:
    commit(world, 10)
    bearer = token(world, "viewer")
    sent: list[bytes] = []

    async def send(message) -> None:
        if body := message.get("body"):
            if not sent:
                revoke(world, bearer)
            sent.append(body)
            world.controller.clock.advance(1)  # the client takes a second for each

    async def receive():
        await asyncio.Event().wait()

    run = streaming.EventStream(world.controller, world.ledger, asked_with(bearer))({}, receive, send)
    await asyncio.wait_for(run, wait_bound())

    assert [one.split(b"\n")[-4] for one in sent[:-1]] == [b"event: event"] * 2
    assert sent[-1].startswith(b"event: error\n")
    assert codec.decode(sent[-1].split(b"data: ")[1].strip()) == {"reason": "revoked"}
    assert not world.controller.clients.count


# more than the sockets of a connection hold between them
UNREAD = 16 * 1024 * 1024


async def quiet_client(stack, port: int, bearer: str, of: str, *, context=None) -> asyncio.StreamReader:
    """The reader of a client of the stream of `of` that has read the head of its answer, and takes no more
    than it is asked for; `stack` closes it."""
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 64 * 1024)
    sock.setblocking(False)
    await asyncio.get_running_loop().sock_connect(sock, ("127.0.0.1", port))
    named = {} if context is None else {"ssl": context, "server_hostname": "127.0.0.1"}
    reader, writer = await asyncio.open_connection(sock=sock, **named)
    stack.callback(writer.close)
    writer.write(
        f"GET /api/v1/runs/run-1/{of}/stream HTTP/1.1\r\nHost: 127.0.0.1\r\n"
        f"Authorization: Bearer {bearer}\r\n\r\n".encode()
    )
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), wait_bound())
    assert head.startswith(b"HTTP/1.1 200 ")
    return reader


async def came_of(reader: asyncio.StreamReader) -> bytes:
    """All that still comes of the answer, up to the connection's end."""
    came = bytearray()
    with contextlib.suppress(ConnectionResetError):
        while more := await asyncio.wait_for(reader.read(1 << 20), wait_bound()):
            came += more
    return bytes(came)


@contextlib.asynccontextmanager
async def unread(world, node, monkeypatch, of: str):
    """An open stream of `of` whose client has read its head and reads no more, once the controller finds
    the client's socket full: its token, the message that waits for the client, what waits until nothing is
    held for it, and what then reads on: all that came of the body, up to the connection's end."""
    held: list[bytes] = []  # what a send has not taken yet, whenever the loop does something else
    write = streaming._Told._write

    async def watched(told, body, **more):
        held.append(body)
        try:
            await write(told, body, **more)
        finally:
            held.pop()

    monkeypatch.setattr(streaming._Told, "_write", watched)
    async with contextlib.AsyncExitStack() as stack:
        if of == "events":
            for _ in range(16):
                commit(world, 16, size=UNREAD // 256)
            port, bearer = await stack.enter_async_context(served(world))
            over = left
        else:
            api_ = await stack.enter_async_context(reading(world, node))
            port, bearer = api_.port, api_.bearer
            engine = engine_of(api_.run_dir, events=1, log_bytes=0)
            engine.start()
            stack.callback(engine.close)
            log(api_.run_dir, 1).write_bytes((b"x" * 1023 + b"\n") * (UNREAD // 1024))

            async def over(_) -> None:
                await api_.freed()

        reader = await quiet_client(stack, port, bearer, of)
        await wait_for_event_async(lambda: held or None, what="the client's socket to be full")

        yield bearer, held[-1], lambda: over(world), lambda: came_of(reader)


CLEAN_END = b"\r\n0\r\n\r\n"  # of an answer in chunks


@pytest.mark.parametrize("end", ["revocation", "expiry"])
@pytest.mark.parametrize("of", ["events", "logs"])
async def test_a_client_that_reads_nothing_is_cut_off_within_five_seconds(
    world, node, monkeypatch, of: str, end: str
) -> None:
    async with unread(world, node, monkeypatch, of) as (bearer, _, over, rest_of_it):
        clock = world.controller.clock
        if end == "revocation":
            revoke(world, bearer)
        else:
            expires = (int(clock.time()) + 1,)
            world.ledger.transition(lambda view: Decision([Write("UPDATE api_tokens SET expires_at = ?", expires)]))
            clock.advance(1)
        for _ in range(10):
            clock.advance(0.5)
            await turns()

        await over()  # with nothing read by the client
        came = await rest_of_it()

    assert len(came) < UNREAD
    assert b"event: error" not in came and b"event: end" not in came and not came.endswith(CLEAN_END)


@pytest.mark.parametrize("of", ["events", "logs"])
async def test_a_client_that_reads_on_in_time_is_told_that_its_token_ended(
    world, node, monkeypatch, of: str
) -> None:
    async with unread(world, node, monkeypatch, of) as (bearer, waiting, over, rest_of_it):
        assert waiting.startswith(b"id: ")  # history
        revoke(world, bearer)
        world.controller.clock.advance(2)  # the controller has seen it

        came = await rest_of_it()
        await over()

    assert len(came) < UNREAD and came.count(b"\nevent: ") > 1
    # and nothing more of the history, the message that was waiting neither
    assert waiting.partition(b"\n")[0] not in came
    last = came.removesuffix(CLEAN_END).split(b"event: ")[-1]
    assert came.endswith(CLEAN_END)
    assert last == b'error\ndata: {"reason":"revoked"}\n\n'


@pytest.mark.parametrize("taken", ["blocked", "buffered", "whole"])
async def test_a_revocation_while_the_end_waits_closes_the_connection_and_sends_no_other(world, taken: str) -> None:
    commit(world, 1)
    settled(world)
    bearer = token(world, "viewer")
    sent: list[bytes] = []
    aborted: list[float] = []
    dropped = asyncio.Event()
    clock = world.controller.clock

    async def send(message) -> None:
        sent.append(message.get("body", b""))
        if taken == "blocked" and b"event: end" in sent[-1]:
            await dropped.wait()

    async def receive():
        await asyncio.Event().wait()

    def abort() -> None:
        aborted.append(clock.monotonic())
        dropped.set()

    scope = {"ralphd.abort": abort, "ralphd.gone": lambda: taken == "whole" or dropped.is_set()}
    stream = streaming.EventStream(world.controller, world.ledger, asked_with(bearer))
    run = asyncio.ensure_future(stream(scope, receive, send))
    await wait_for_event_async(lambda: any(b"event: end" in one for one in sent) or None, what="the end")
    await turns()
    assert run.done() == (taken != "blocked")
    clock.advance(3)
    assert not aborted  # its token holds

    revoke(world, bearer)
    revoked = clock.monotonic()
    clock.advance(5)
    await asyncio.wait_for(run, wait_bound())

    assert not world.controller.clients.count
    assert [one for one in sent if b"event: e" in one][-1].startswith(b"event: end\n") and len(sent) == 3
    if taken == "whole":
        assert not aborted and clock.next_deadline() is None  # nothing looks at the token any more
    else:
        assert len(aborted) == 1 and aborted[0] <= revoked + 5
