"""The one writer of each side of a link, which shares the connection (PRD E.3)."""

from __future__ import annotations

import asyncio
import contextlib
import socket
import types
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import calling, credit, service, tls
from ralphd.dist.controller.controller import NodeLink
from ralphd.dist.protocol import calls, frames, seam, transport, writer
from ralphd.dist.worker import serving
from ralphd.dist.worker import start as worker_start
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from tests.component.distributed.test_dist_guards_writer import a1, drained, opened, said, scripted
from tests.component.distributed.test_dist_service_frames import linked
from tests.component.distributed.test_dist_tls import certificates  # noqa: F401 - fixtures
from tests.component.distributed.test_dist_worker_start import controller, node  # noqa: F401 - fixtures
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component


# --- the two queues ----------------------------------------------------------------------------------


class Waiting:
    """A service queue of scripted turns."""

    def __init__(self, *turns: str) -> None:
        self.turns = list(turns)
        self.wake = lambda: None

    def urgent(self) -> list[str] | None:
        return None

    def turn(self) -> list[str] | None:
        return [self.turns.pop(0)] if self.turns else None


class Barred:
    """A wire that takes a frame only when the test lets the send buffer drain."""

    def __init__(self) -> None:
        self.below = asyncio.Event()
        self.sent: list[str | bytes] = []

    async def writable(self) -> None:
        await self.below.wait()

    async def send(self, frame: str | bytes) -> None:
        self.sent.append(frame)


def order_of(control: list[str], *turns: str) -> list[str]:
    outbox = writer.Outbox()
    one = writer.Writer(None, outbox, Waiting(*turns))
    for frame in control:
        outbox.put_nowait(frame)
    return [frame for turn in drained(one) for frame in turn]


def test_after_32_of_a1_s_frames_in_a_row_one_service_frame_goes() -> None:
    row = [f"a1 {n}" for n in range(70)]

    order = order_of(row, "one", "two", "three", "four")

    assert order == [*row[:32], "one", *row[32:64], "two", *row[64:], "three", "four"]


def test_after_256_kib_of_a1_s_frames_in_a_row_one_service_frame_goes() -> None:
    large = [f"a1 {n}".ljust(64 * 1024) for n in range(9)]

    order = order_of(large, "one", "two", "three")

    assert order == [*large[:4], "one", *large[4:8], "two", large[8], "three"]


def test_the_256_kib_are_of_bytes_on_the_wire() -> None:
    wide = ["é" * (64 * 1024)] * 3  # 128 KiB each

    assert order_of(wide, "one") == [wide[0], wide[1], "one", wide[2]]


def test_a_row_ends_when_no_frame_of_a1_s_waits() -> None:
    outbox, waiting = writer.Outbox(), Waiting()
    one = writer.Writer(None, outbox, waiting)
    for n in range(20):
        outbox.put_nowait(f"before {n}")
    drained(one)
    waiting.turns = ["service"]
    assert drained(one) == [["service"]]
    after = [f"after {n}" for n in range(20)]
    for frame in after:
        outbox.put_nowait(frame)
    waiting.turns = ["last"]

    assert drained(one) == a1(*after, "last")


async def test_a_frame_is_chosen_only_once_the_send_buffer_takes_it() -> None:
    """What was queued meanwhile is judged with what waited before it."""
    outbox, wire = writer.Outbox(), Barred()
    waiting = Waiting("service")
    writing = asyncio.ensure_future(writer.Writer(wire, outbox, waiting).run())
    try:
        await asyncio.sleep(0)
        assert waiting.turns == ["service"] and not wire.sent  # nothing is taken from either queue
        outbox.put_nowait("a1's")
        wire.below.set()
        await wait_for_event_async(lambda: len(wire.sent) == 2 or None, what="both frames")
        assert wire.sent == ["a1's", "service"]
    finally:
        writing.cancel()


@pytest.mark.parametrize("buffered, waits", [(64 * 1024 - 1, 0), (64 * 1024, 1), (1 << 20, 1)])
async def test_the_wire_takes_a_frame_only_below_64_kib_buffered(buffered: int, waits: int) -> None:
    state = {"buffered": buffered, "drained": 0}

    async def drain() -> None:
        state["drained"] += 1
        state["buffered"] = 0

    connection = types.SimpleNamespace(
        transport=types.SimpleNamespace(
            get_write_buffer_size=lambda: state["buffered"], is_closing=lambda: False
        ),
        drain=drain,
    )

    await transport.Wire(connection).writable()

    assert (writer.BUFFER_LIMIT, state["drained"]) == (64 * 1024, waits)


# --- the send buffer of a real connection --------------------------------------------------------------


SOCKET_BUFFER = 64 * 1024  # of each socket, so that a paused peer soon leaves the rest in this process


def held(connection: Any) -> int:
    """The bytes of `connection` that this process still holds, asked of the TCP transport itself."""
    outer = connection.transport
    if outer.get_extra_info("ssl_object") is None:
        return outer.get_write_buffer_size()
    secured = outer._ssl_protocol
    return type(secured)._get_write_buffer_size(secured) + secured._transport.get_write_buffer_size()


class Watched(transport.Wire):
    """The production wire, which notes what the process holds as each frame is handed over."""

    def __init__(self, connection: Any) -> None:
        super().__init__(connection)
        self.found: list[int] = []

    async def send(self, frame: writer.Frame) -> None:
        self.found.append(held(self.connection))
        await super().send(frame)


@contextlib.asynccontextmanager
async def ends_of(certificates: Path, secured: bool, side: str) -> AsyncIterator[tuple[Any, Any]]:  # noqa: F811
    """Both ends of a connection of the production transport over loopback: that of `side`, which
    writes, and its peer, which reads nothing until it is told to."""
    accepted = asyncio.get_running_loop().create_future()

    async def handler(connection: Any) -> None:
        accepted.set_result(connection)
        await connection.wait_closed()

    named = {"cert": str(certificates / "loopback.pem"), "key": str(certificates / "loopback.key")}
    context = tls.server_context(named, "cert", "key") if secured else None
    async with transport.listen(handler, "127.0.0.1", 0, ssl=context) as server:
        url = f"{'wss' if secured else 'ws'}://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        trusted = transport.tls_context(url, str(certificates / "ca.pem") if secured else None)
        async with transport.dial(url, ssl=trusted) as dialled:
            pair = [await accepted, dialled]
            sender, peer = pair if side == "controller" else reversed(pair)
            sender.transport.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, SOCKET_BUFFER)
            peer.transport.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, SOCKET_BUFFER)
            peer.transport.pause_reading()
            try:
                yield sender, peer
            finally:
                for connection in pair:
                    transport.abort(connection)


SECURED = pytest.mark.parametrize("secured", [False, True], ids=["ws", "wss"])
SIDES = pytest.mark.parametrize("side", ["controller", "worker"])


@SECURED
@SIDES
@pytest.mark.parametrize(
    "bulk", [["e" * 900_000], ["e" * 30_000] * 40], ids=["one_large_event", "many_events"]
)
async def test_a_frame_waits_while_the_process_holds_64_kib(
    certificates, secured: bool, side: str, bulk: list[str]  # noqa: F811
) -> None:
    """A peer that stops reading holds back the next frame, whichever layer the bytes wait in."""
    async with ends_of(certificates, secured, side) as (sender, peer):
        outbox, wire = writer.Outbox(), Watched(sender)
        for frame in (*bulk, "heartbeat"):
            outbox.put_nowait(frame)
        writing = asyncio.ensure_future(writer.Writer(wire, outbox, Waiting()).run())
        try:
            total = len(bulk) + 1
            await wait_for_event_async(
                lambda: bool(sender.drain_waiters) or len(wire.found) == total or None, what="a full buffer"
            )
            handed = len(wire.found)
            assert handed < total and not outbox.empty()  # the heartbeat is not chosen yet
            if len(bulk) == 1:
                assert handed == 1 and held(sender) >= writer.BUFFER_LIMIT

            peer.transport.resume_reading()
            order = [await asyncio.wait_for(transport.recv_text(peer), wait_bound()) for _ in range(total)]
        finally:
            writing.cancel()

    assert order == [*bulk, "heartbeat"]
    assert len(wire.found) == total and max(wire.found) < writer.BUFFER_LIMIT


@SECURED
async def test_a_writer_that_waits_for_the_send_buffer_ends_with_the_connection(
    certificates, secured: bool  # noqa: F811
) -> None:
    async with ends_of(certificates, secured, "controller") as (sender, _):
        outbox = writer.Outbox()
        for frame in ("e" * 900_000, "heartbeat"):
            outbox.put_nowait(frame)
        writing = asyncio.ensure_future(writer.Writer(transport.Wire(sender), outbox, Waiting()).run())
        await wait_for_event_async(lambda: sender.drain_waiters or writing.done() or None, what="a full buffer")
        transport.abort(sender)

        with pytest.raises(transport.LINK_ERRORS):
            await asyncio.wait_for(writing, wait_bound())


async def test_a_wire_of_a_connection_already_lost_leaves_the_error_to_the_send(certificates) -> None:  # noqa: F811
    async with ends_of(certificates, True, "controller") as (sender, _):
        transport.abort(sender)
        await sender.wait_closed()
        wire = transport.Wire(sender)
        await wire.writable()

        with pytest.raises(transport.LINK_ERRORS):
            await wire.send("heartbeat")


# --- the calls take turns ----------------------------------------------------------------------------


def granted(call: serving.ServedCall, credit_: int) -> None:
    call.take(frames.Frame("grant", {"call": call.call, "credit": credit_}))


def test_calls_take_turns_of_one_frame_and_each_keeps_its_order() -> None:
    one, _, served = scripted()
    follower, finite, starved, silent = (opened(served) for _ in range(4))
    follower.head(None, {})
    follower.data(b"a")
    follower.mark("cursor", None)
    follower.data(b"b")
    follower.end()
    finite.head(100, {})
    finite.data(b"c")
    finite.data(b"d")
    starved.head(None, {})
    starved.data(b"never granted")
    granted(follower, 2)
    granted(finite, 2)
    # `silent` waits for the disk or for growth: nothing of it is queued

    order = drained(one)

    assert order == [
        ["head 1"], ["head 2"], ["head 3"],
        ["data 1"], ["data 2"],
        ["mark 1"], ["data 2"],
        ["data 1"], ["end 1"],
    ]
    assert len(served) == 3 and silent.call == 4
    granted(starved, 1)
    assert drained(one) == [["data 3"]]


def test_the_controller_s_calls_take_turns_and_a_cancel_goes_first() -> None:
    link = NodeLink(1, True, attempt=1, credit=credit.Account(32, 64))
    mine = calling.LinkCalls(link, clock=FakeClock(), limit=10, overdue=pytest.fail)
    outbox = writer.Outbox()
    one = writer.Writer(None, outbox, mine)

    def taken() -> list[str]:
        out = []
        while (chosen := one.next()) is not None:
            for text in chosen[0]:
                if not text.startswith("{"):
                    out.append(text)
                    continue
                frame = frames.decode_frame(text, sender=frames.CONTROLLER)
                out.append(f"{frame.type} {frame['call']}")
        return out

    first, second = mine.open("logs", {}), mine.open("status", {})
    outbox.put_nowait("a1's")
    assert taken() == ["a1's", "open 1", "open 2", "grant 1", "grant 2"]
    third = mine.open("status", {})
    second.leave()
    outbox.put_nowait("another")

    assert taken() == ["cancel 2", "another", "open 3", "grant 3"]
    assert (first.id, third.id) == (1, 3)


# --- one turn for an ending, and cancels at the first boundary ---------------------------------------


@pytest.mark.parametrize("body", [b"", b"the end"], ids=["an_empty_body", "a_last_data_frame"])
def test_the_body_s_last_frame_waits_for_its_ending_and_goes_with_it(body: bytes) -> None:
    one, outbox, served = scripted()
    call = opened(served)
    call.head(len(body), {})
    if body:
        drained(one)
        granted(call, 1)
        call.data(body)

    assert drained(one) == []  # the ending is not decided
    call.end()
    outbox.put_nowait("a1's")
    last = "data 1" if body else "head 1"

    assert drained(one) == [["a1's"], [last, "end 1"]]
    assert len(served) == 0
    call.cancel()  # its ending is sent: there is no second answer
    assert drained(one) == []


def test_data_short_of_the_announced_length_does_not_wait_for_an_ending() -> None:
    one, _, served = scripted()
    call = opened(served)
    call.head(8, {})
    granted(call, 2)
    call.data(b"four")
    assert drained(one) == [["head 1"], ["data 1"]]
    call.data(b"more")
    assert drained(one) == []
    call.error("busy")

    assert drained(one) == [["data 1", "error 1"]]


async def test_a_cancel_between_another_s_last_frame_and_its_ending_goes_after_the_ending() -> None:
    outbox, served = writer.Outbox(), serving.ServedCalls(calls.Calls(), lambda: {"link": 1, "attempt": 1})
    first, other, third = opened(served), opened(served), opened(served)
    sent: list[str] = []

    class Wire:
        async def writable(self) -> None:
            await asyncio.sleep(0)

        async def send(self, frame: str | bytes) -> None:
            sent.append(said(frame))
            if sent[-1] == "data 1":
                other.take(frames.Frame("cancel", {"call": 2}))
                outbox.put_nowait("a1's")

    for call in (first, other):
        call.head(1, {})
    third.head(None, {})
    granted(first, 1)
    first.data(b"x")
    first.end()
    writing = asyncio.ensure_future(writer.Writer(Wire(), outbox, served).run())
    try:
        await wait_for_event_async(lambda: len(sent) == 7 or None, what="every frame")
    finally:
        writing.cancel()

    assert sent == ["head 1", "head 2", "head 3", "data 1", "end 1", "error 2", "a1's"]


# --- a writer that sleeps ----------------------------------------------------------------------------


def _finite(call: serving.ServedCall, credit_: int) -> None:
    call.head(4, {})
    granted(call, credit_)


def _starved(ending: str) -> Callable[[serving.ServedCall], None]:
    """The credit is used up, and what is left of the body holds back the ending decided."""

    def before(call: serving.ServedCall) -> None:
        call.head(None, {})
        call.data(b"no credit")
        call.mark("cursor", None)
        call.end() if ending == "end" else call.error("busy")

    return before


def _cancel(call: serving.ServedCall) -> None:
    call.take(frames.Frame("cancel", {"call": call.call}))


@pytest.mark.parametrize(
    "before, event, expected",
    [
        (lambda call: None, lambda call: call.head(None, {}), ["head 1"]),
        (lambda call: _finite(call, 1), lambda call: call.data(b"x"), ["data 1"]),
        (lambda call: (_finite(call, 0), call.data(b"x")), lambda call: granted(call, 1), ["data 1"]),
        (lambda call: None, lambda call: call.mark("cursor", None), ["mark 1"]),
        (lambda call: None, lambda call: call.end(), ["end 1"]),
        (lambda call: None, lambda call: call.error("busy"), ["error 1"]),
        (lambda call: (_finite(call, 1), call.data(b"body")), lambda call: call.end(), ["data 1", "end 1"]),
        (lambda call: call.head(0, {}), lambda call: call.error("busy"), ["head 1", "error 1"]),
        (lambda call: None, _cancel, ["error 1"]),
        (lambda call: call.head(0, {}), _cancel, ["head 1", "error 1"]),
        (lambda call: (_finite(call, 1), call.data(b"body")), _cancel, ["error 1"]),
        (_starved("end"), _cancel, ["end 1"]),
        (_starved("error"), _cancel, ["error 1"]),
    ],
    ids=[
        "a_head", "data_with_credit", "a_grant", "a_mark", "an_end", "an_error", "the_end_a_last_frame_waits_for",
        "the_error_an_empty_body_waits_for", "a_cancel", "a_cancel_of_an_empty_body", "a_cancel_of_a_last_frame",
        "a_cancel_that_frees_an_end", "a_cancel_that_frees_an_error",
    ],
)
async def test_what_makes_a_frame_ready_wakes_the_writer(before, event, expected: list[str]) -> None:
    """On an idle link with nothing else to send, the frame goes at once: no other frame has to come."""
    served, wire = serving.ServedCalls(calls.Calls(), lambda: {"link": 1, "attempt": 1}), Barred()
    wire.below.set()
    one = writer.Writer(wire, writer.Outbox(), served)
    call = opened(served)
    before(call)
    writing = asyncio.ensure_future(one.run())
    try:
        await wait_for_event_async(lambda: bool(one._wake._waiters) or None, what="the writer asleep")
        assert one.next() is None
        wire.sent.clear()

        event(call)

        await wait_for_event_async(lambda: len(wire.sent) >= len(expected) or None, what="the frames")
        await wait_for_event_async(lambda: bool(one._wake._waiters) or None, what="the writer asleep again")
        assert [said(frame) for frame in wire.sent] == expected
    finally:
        writing.cancel()


# --- a client that never reads -----------------------------------------------------------------------


async def test_a_client_that_never_reads_holds_back_no_event(node, controller, monkeypatch) -> None:
    sessions: list = []

    class Kept(worker_start.Session):
        def __init__(self, **arguments) -> None:
            super().__init__(**arguments)
            sessions.append(self)

    monkeypatch.setattr(worker_start, "Session", Kept)
    buffered: list[int] = []
    send = transport.Wire.send

    async def measured(wire, frame) -> None:
        buffered.append(wire.connection.transport.get_write_buffer_size())
        await send(wire, frame)

    monkeypatch.setattr(transport.Wire, "send", measured)
    await node.take_assignments()

    async with linked(node, controller, monkeypatch) as ends:
        opened_: list[serving.ServedCall] = []

        def opener(frame: frames.Frame):
            opened_.append(ends.worker.served.add(frame["call"]))
            return opened_[-1].take

        ends.worker.opener = opener
        account = ends.link.credit
        call = ends.link.service.open("logs", {"run": "run-1"})
        await wait_for_event_async(lambda: opened_ or None, what="the open")
        opened_[0].head(None, {})
        for _ in range(100):
            opened_[0].data(bytes(frames.MAX_DATA_BYTES))
        lent = account.pool - account.places + 1
        await wait_for_event_async(lambda: len(call.data) == lent or None, what="all it has credit for")

        frame = manifests.assignment_frame(1)
        for seq in (1, 2):
            await sessions[-1]._send_numbered(
                "events", run="run-1", epoch=1, assignment=frame["assignment"],
                events=[{"seq": seq, "content": {"n": seq}}],
            )

        def committed() -> bool | None:
            rows = controller.ledger.read(
                lambda view: view.rows("SELECT seq FROM events WHERE run_id = 'run-1' ORDER BY seq")
            )
            return [seq for (seq,) in rows] == [1, 2] or None

        await wait_for_event_async(committed, what="the events behind the client's data")
        assert (len(call.data), account.untaken) == (lent, lent) and call.outcome is None
        assert not ends.disconnects()
        assert len(buffered) > lent and max(buffered) < writer.BUFFER_LIMIT


# --- what waits for a writer that is gone --------------------------------------------------------------


@pytest.mark.parametrize("gone", ["the_link_is_cut", "the_handler_refuses_a_frame"])
async def test_a_frame_still_waiting_when_the_link_ends_fails_its_sender(
    node, controller, monkeypatch, gone: str
) -> None:
    sessions: list = []

    class Kept(worker_start.Session):
        def __init__(self, **arguments) -> None:
            super().__init__(**arguments)
            sessions.append(self)

    monkeypatch.setattr(worker_start, "Session", Kept)
    async with linked(node, controller, monkeypatch) as ends:
        link, stuck = ends.worker, asyncio.Event()

        async def writable(wire) -> None:
            await stuck.wait()

        monkeypatch.setattr(transport.Wire, "writable", writable)
        sending = asyncio.ensure_future(link.send("never handed over"))
        await asyncio.sleep(0)
        assert not sending.done()
        if gone == "the_link_is_cut":
            link.abort()
        else:
            await ends.down("not a frame")

        with pytest.raises(transport.LINK_ERRORS):
            await asyncio.wait_for(sending, wait_bound())


# --- a full round longer than the call limit ---------------------------------------------------------

LIMIT = 10
FRAME_SECONDS = 0.5  # a round of 32 data frames takes 16 s
CALLS = 32


class Round:
    """Both ends of one link in memory, each with its writer. A data frame takes `FRAME_SECONDS` of
    the fake clock to reach the controller. Each call has a body of `body` frames, which its client
    takes as they come if `reads`."""

    def __init__(self, count: int = CALLS, body: int = 2, reads: bool = True) -> None:
        self.count, self.body, self.reads = count, body, reads
        self.answers: list[str] = []  # the text frames the worker sent
        self.clock = FakeClock()
        self.overdue: list[str] = []
        self.connection = object()
        self.link = NodeLink(1, True, attempt=1, connection=self.connection, credit=credit.Account(CALLS, 64))
        self.link.service = calling.LinkCalls(
            self.link, clock=self.clock, limit=LIMIT, overdue=self.overdue.append
        )
        self.controller = types.SimpleNamespace(links={"inst-a": self.link})
        self.table = calls.Calls()
        self.served = serving.ServedCalls(self.table, lambda: {"link": 1, "attempt": 1})
        self.opened: list[serving.ServedCall] = []
        self.down, self.up = writer.Outbox(), writer.Outbox()

    async def writable(self) -> None:
        await asyncio.sleep(0)

    def downward(self) -> object:
        round_ = self

        class Wire:
            writable = round_.writable

            async def send(self, text: str) -> None:
                frame = frames.decode_frame(text, sender=frames.CONTROLLER)
                if frame.type == "open":
                    call = round_.served.add(frame["call"])
                    round_.table.opened(frame["call"], call.take)
                    round_.opened.append(call)
                    call.head(round_.body * 100, {})
                    for _ in range(round_.body):
                        call.data(bytes(100))
                    call.end()
                else:
                    round_.table.take(frame["call"], frame)

        return Wire()

    def upward(self) -> object:
        round_ = self

        class Wire:
            writable = round_.writable

            async def send(self, frame: str | bytes) -> None:
                if isinstance(frame, bytes):
                    round_.clock.advance(FRAME_SECONDS)
                    kept = service.take_data(round_.controller, "inst-a", round_.connection, frame)
                    for call in mine if round_.reads else ():
                        while call.take() is not None:
                            pass
                else:
                    round_.answers.append(said(frame))
                    kept = service.take_text(round_.controller, None, "node-a", "inst-a", frame)
                assert kept

        mine = self.mine
        return Wire()

    @contextlib.asynccontextmanager
    async def writing(self):
        self.mine = [self.link.service.open("status", {}) for _ in range(self.count)]
        tasks = [
            asyncio.ensure_future(writer.Writer(self.downward(), self.down, self.link.service).run()),
            asyncio.ensure_future(writer.Writer(self.upward(), self.up, self.served).run()),
        ]
        try:
            yield self.mine
        finally:
            for task in tasks:
                task.cancel()


@pytest.mark.parametrize("pairs", [True, False], ids=["ordinary_turns", "endings_that_queue"])
async def test_a_full_round_longer_than_the_call_limit_ends_no_link(pairs: bool) -> None:
    """Ordinary turns alone never end a link: a call may miss its own deadline and be given up, and its
    cancel is answered at once. An ending that had to take a turn of its own would not come in time."""
    one = Round()
    with contextlib.nullcontext() if pairs else seam.disabled("endings_do_not_queue"):
        async with one.writing() as mine:

            def over() -> bool | None:
                return (all(call.ended for call in mine) or bool(one.overdue)) or None

            await wait_for_event_async(over, what="every call's ending")

    if not pairs:
        assert calling.ENDING_OVERDUE in one.overdue
        return
    assert one.overdue == [] and one.clock.monotonic() > LIMIT
    outcomes = [call.outcome for call in mine]
    assert set(outcomes) == {calling.END, calling.WORKER_SILENT}
    account = one.link.credit
    assert (account.free, account.taken_places, len(one.served)) == (64, 0, 0)


async def test_a_cancel_on_an_idle_link_is_answered_by_the_ending_that_waited_for_credit() -> None:
    """The whole body and its end are decided, and the client reads nothing: the worker's writer sleeps
    with its credit used up. The cancel drops the rest of the body, and the end is its answer at once,
    with no other frame on the link to wake the writer."""
    one = Round(count=1, body=100, reads=False)
    account = one.link.credit
    lent = account.pool - account.places + 1
    async with one.writing() as (call,):
        await wait_for_event_async(lambda: len(call.data) == lent or None, what="all it has credit for")
        assert call.charge.sent == 0 and one.opened[0].ending == "end"
        before = one.clock.monotonic()

        call.leave()

        await wait_for_event_async(lambda: call.ended or None, what="the answer to the cancel")
        assert one.clock.monotonic() == before
        one.clock.advance(2 * LIMIT)

    assert one.answers == ["head 1", "end 1"] and one.overdue == []
    assert call.outcome == calling.LEFT
    assert (account.free, account.taken_places, len(one.served)) == (64, 0, 0)


async def test_a_client_that_reads_again_wakes_both_writers() -> None:
    """The grant for what the client takes is the only frame to send on an idle link, and the data it
    allows is the only answer: the rest of the body comes."""
    one = Round(count=1, body=40, reads=False)
    async with one.writing() as (call,):
        lent = one.link.credit.pool - one.link.credit.places + 1
        await wait_for_event_async(lambda: len(call.data) == lent or None, what="all it has credit for")
        taken = 0
        while taken < 40:
            await wait_for_event_async(lambda: bool(call.data) or None, what="the next frame")
            while call.take() is not None:
                taken += 1
        await wait_for_event_async(lambda: call.ended or None, what="the ending")

    assert call.outcome == calling.END and one.overdue == []
