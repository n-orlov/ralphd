"""The stream of a run's logs (PRD F.1), ``GET /api/v1/runs/{id}/logs/stream``: its messages, where it starts
and resumes, its ``end``, and what it says while the worker is away or when it cannot go on.

The controller, its API, node-a's worker and its launcher are the real ones in this process, the link a
loopback websocket; the run directory holds what the fake engine writes.
"""

from __future__ import annotations

import asyncio
import base64
import json
from typing import NamedTuple

import pytest

from ralphd.dist.protocol import codec, cursors, frames
from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import following, streaming
from ralphd.dist.controller.ledger import Decision, Write
from ralphd.dist.store import listing
from ralphd.dist.worker import following as worker_following
from ralphd.dist.worker import session
from tests.component.distributed.test_dist_api_gate import revoke
from tests.component.distributed.test_dist_history_acceptance import around, resumed  # noqa: F401 - a fixture
from tests.component.distributed.test_dist_history_follow import (
    engine_of, growing, log, logs_of, ran, ran_as_legacy, verdict,  # noqa: F401 - a fixture
)
from tests.component.distributed.test_dist_history_reads import reading, world  # noqa: F401
from tests.component.distributed.test_dist_worker_start import node  # noqa: F401 - a fixture
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

LIMIT = streaming.MESSAGE_BYTES


class Event(NamedTuple):
    """One event of a stream, or a comment, whose `name` is empty."""

    name: str
    id: str | None
    data: dict

    @property
    def bytes(self) -> bytes:
        said = self.data
        return said["text"].encode("utf-8") if "text" in said else base64.b64decode(said["base64"])


class Stream:
    """One client of a stream, which reads the chunks of its answer."""

    def __init__(self, reader, writer, status: int, headers: dict[str, str]) -> None:
        self.reader = reader
        self.writer = writer
        self.status = status
        self.headers = headers
        self.said = b""
        self.events: list[Event] = []
        self.ended = False  # the answer came to its clean end
        self._reading: asyncio.Task | None = None

    @classmethod
    async def open(
        cls, port: int, bearer: str, *, run: str = "run-1", of: str = "logs", query: str = "", headers=()
    ) -> Stream:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        more = "".join(f"{name}: {value}\r\n" for name, value in headers)
        writer.write(
            f"GET /api/v1/runs/{run}/{of}/stream{query} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            f"Authorization: Bearer {bearer}\r\n{more}\r\n".encode("latin-1")
        )
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), wait_bound())
        status, *lines = head.decode("latin-1").strip().split("\r\n")
        found = {name.lower(): value.strip() for name, _, value in (line.partition(":") for line in lines)}
        return cls(reader, writer, int(status.split()[1]), found)

    async def refusal(self) -> tuple[int, str]:
        body = await asyncio.wait_for(self.reader.readexactly(int(self.headers["content-length"])), wait_bound())
        self.writer.close()
        return self.status, codec.decode(body)["reason"]

    async def _chunk(self) -> bytes:
        size = int((await self.reader.readline()).strip() or b"0", 16)
        data = await self.reader.readexactly(size + 2)
        return data[:-2]

    async def message(self, step=None) -> Event | None:
        """The next event that is one of the stream's own: no comment."""
        while (event := await self.event(step)) is not None and not event.name:
            pass
        return event

    async def logged(self, step=None) -> Event:
        """The next log message, past what says why nothing came."""
        while (event := await self.message(step)).name == "source":
            pass
        assert event.name == "log", event
        return event

    async def event(self, step=None) -> Event | None:
        """The next event, None at the clean end of the answer; `step` is called while there is none."""
        while not self.events:
            if self.ended:
                return None
            if self._reading is None:
                self._reading = asyncio.ensure_future(self._chunk())
            task = self._reading

            def look():
                if task.done():
                    return True
                if step is not None:
                    step()
                return None

            await wait_for_event_async(look, what="the stream's next event")
            self._reading = None
            if not (chunk := task.result()):
                self.ended = True
            self.said += chunk
            while b"\n\n" in self.said:
                one, _, self.said = self.said.partition(b"\n\n")
                self.events.append(_parsed(one))
        return self.events.pop(0)

    def close(self) -> None:
        if self._reading is not None:
            self._reading.cancel()
        self.writer.close()


def _parsed(text: bytes) -> Event:
    fields = dict(line.split(b": ", 1) for line in text.split(b"\n"))
    if b"event" not in fields:
        assert fields == {b"": b"keep-alive"}, text
        return Event("", None, {})
    identity = fields.get(b"id")
    return Event(
        fields[b"event"].decode(), None if identity is None else identity.decode(), json.loads(fields[b"data"])
    )


@pytest.fixture
def clocks(world, node, growing, monkeypatch):  # noqa: F811
    """What moves the two clocks past a poll while a poll is all there is to wait for. The worker reports
    no engine's end meanwhile: these tests commit the verdicts themselves, when they choose."""

    async def unsaid(session_, record) -> None:
        pass

    monkeypatch.setattr(session.Session, "_report_finished", unsaid)
    followers: list[following.Follower] = []
    made = following.Follower.__init__

    def kept(follower, *args, **more):
        made(follower, *args, **more)
        followers.append(follower)

    monkeypatch.setattr(following.Follower, "__init__", kept)

    def step() -> None:
        open_ones = [one for one in followers if not one._closed]
        if all(one._call is None or one._ended for one in open_ones):
            world.controller.clock.advance(following.POLL_SECONDS)
        if growing.waiting:
            node.clock.advance(worker_following.POLL_SECONDS)

    step.followers = followers
    return step


async def reached(clocks, epoch: int) -> None:
    """Until the one follower has the final mark of `epoch`."""
    [follower] = clocks.followers

    def look():
        if follower._ended and follower._epoch == epoch:
            return True
        clocks()
        return None

    await wait_for_event_async(look, what="the final mark")


class Logs:
    """What a stream gave up to its ending."""

    def __init__(self) -> None:
        self.messages: list[Event] = []
        self.others: list[Event] = []

    @property
    def data(self) -> bytes:
        return b"".join(one.bytes for one in self.messages)

    @property
    def ending(self) -> Event:
        return self.others[-1]


async def whole(stream: Stream, step=None) -> Logs:
    """Every event of `stream` to its clean end."""
    found = Logs()
    while (event := await stream.message(step)) is not None:
        (found.messages if event.name == "log" else found.others).append(event)
    stream.close()
    return found


def settle(api_, epoch: int = 1, assignment: str = "a-1", outcome: str = "succeeded") -> None:
    api_.world.ledger.transition(lambda view: verdict("run-1", epoch, assignment, outcome))


def written_logs(api_, *contents: bytes, assignment: str = "a-1", epoch: int = 1) -> None:
    """The run directory of an engine whose iterations logged `contents`."""
    engine = engine_of(api_.run_dir, epoch=epoch, assignment=assignment, iterations=len(contents), log_bytes=0)
    engine.start()
    engine.finish("succeeded")
    numbers = sorted(int(one.name) for one in (api_.run_dir / "iterations").iterdir())
    for number, content in zip(numbers[-len(contents):], contents, strict=True):
        log(api_.run_dir, number).write_bytes(content)


def places(found: Logs) -> list[tuple[int, int]]:
    return [cursors.log_place(one.id, "run-1") for one in found.messages]


def checked(api_, found: Logs) -> None:
    """Each message's id is the place after its bytes, which are the file's there, and each is a whole
    number of lines or a part of one, and marked as `unfinished` when it is a part."""
    for message, (iteration, end) in zip(found.messages, places(found), strict=True):
        data = message.bytes
        assert message.data["iteration"] == iteration and data
        logged = log(api_.run_dir, iteration).read_bytes()
        assert logged[end - len(data) : end] == data
        assert len(data) <= LIMIT
        whole_lines = (b"\n" + logged)[end - len(data)] == ord("\n") and data.endswith(b"\n")
        assert message.data["unfinished"] is not whole_lines, message
        if message.data["unfinished"]:
            assert b"\n" not in data[:-1]


# short lines, then one of characters of three bytes each that no message and no data frame holds, then
# bytes that are no text, then a last line without a newline
MIXED = (
    b"one\ntwo\n" + "€".encode() * 20_000 + b"\n" + b"\xff\xfe raw\n" + b"x" * (LIMIT - 1) + b"\n"
    + b"and then " + "é".encode() * 10
)


async def test_the_messages_joined_are_the_log_cut_between_lines_and_characters(world, node, clocks) -> None:
    async with reading(world, node) as api_:
        written_logs(api_, MIXED, b"", b"last\n")
        await ran(api_)
        settle(api_)
        stream = await Stream.open(api_.port, api_.bearer)
        assert stream.status == 200
        assert stream.headers["content-type"] == "text/event-stream; charset=utf-8"

        found = await whole(stream, clocks)

        assert found.data == logs_of(api_.run_dir) == MIXED + b"last\n"
        checked(api_, found)
        assert [(one.name, one.id, one.data) for one in found.others] == [
            ("end", None, {"epoch": 1, "verdict": "succeeded"})
        ]
        said = [one.data for one in found.messages]
        assert said[0] == {"iteration": 1, "unfinished": False, "text": "one\ntwo\n"}
        # the long line: pieces cut between characters, each marked, the one that ends the line too, which
        # holds none of the lines that follow it, and each with its own id
        pieces = [one for one in found.messages if "€" in one.data.get("text", "")]
        assert len(pieces) > 2 and all(one.data["unfinished"] is True for one in pieces)
        assert b"".join(one.bytes for one in pieces) == "€".encode() * 20_000 + b"\n"
        assert len({one.id for one in found.messages}) == len(found.messages)
        # only what is no UTF-8 is sent as base64
        assert [b"\xff\xfe" in one.bytes for one in found.messages] == ["base64" in one.data for one in found.messages]
        assert said[-2]["unfinished"] is True and said[-2]["text"].startswith("and then ")
        # nothing for the empty iteration, and no id but a log message's
        assert {one["iteration"] for one in said} == {1, 3}
        await api_.freed()


WHOLE, PART = False, True  # whether a message is marked as unfinished


@pytest.mark.parametrize("data, part, inside, expected", [
    (b"a\nb\n", frames.LINE, False, [(b"a\nb\n", WHOLE)]),
    (b"a\nb", frames.LAST, False, [(b"a\n", WHOLE), (b"b", PART)]),
    # each piece of a line that no message holds, the one with its newline too, which holds no other line
    (b"a" * LIMIT + b"\n", frames.LINE, False, [(b"a" * LIMIT, PART), (b"\n", PART)]),
    (b"a" * 12_000 + b"\nb\nc\n", frames.LINE, False,
     [(b"a" * LIMIT, PART), (b"a" * (12_000 - LIMIT) + b"\n", PART), (b"b\nc\n", WHOLE)]),
    (b"a" * (LIMIT - 1) + b"\n" + b"b\n", frames.LINE, False, [(b"a" * (LIMIT - 1) + b"\n", WHOLE), (b"b\n", WHOLE)]),
    (b"a\n" + b"b" * LIMIT, frames.PIECE, False, [(b"a\n", WHOLE), (b"b" * LIMIT, PART)]),
    # the rest of a line that began in an earlier record, or before the place of a restart
    (b"a\nb\n", frames.LINE, True, [(b"a\n", PART), (b"b\n", WHOLE)]),
    (b"\nb\n", frames.LINE, True, [(b"\n", PART), (b"b\n", WHOLE)]),
    (b"a", frames.LAST, True, [(b"a", PART)]),
    (b"a" * LIMIT + b"b\nc\n", frames.LINE, True, [(b"a" * LIMIT, PART), (b"b\n", PART), (b"c\n", WHOLE)]),
    (b"ab\xe2\x82", frames.PIECE, False, [(b"ab", PART)]),  # the character's end is in the next record
    (b"ab\xe2\x82", frames.LAST, False, [(b"ab\xe2\x82", PART)]),  # there is none
    (b"\xf0\x9f\x98", frames.PIECE, True, []),
    (b"a" * (LIMIT - 2) + "\U0001f600".encode() + b"c\n", frames.LINE, False,
     [(b"a" * (LIMIT - 2), PART), ("\U0001f600".encode() + b"c\n", PART)]),
    # no UTF-8 is cut anywhere
    (b"\x80" * (LIMIT + 1), frames.LAST, False, [(b"\x80" * LIMIT, PART), (b"\x80", PART)]),
])
def test_a_record_is_cut_into_messages(
    data: bytes, part: str, inside: bool, expected: list[tuple[bytes, bool]]
) -> None:
    assert streaming._cut(data, part, inside) == expected


async def test_a_stream_starts_where_the_request_says(world, node, clocks) -> None:
    async with reading(world, node) as api_:
        written_logs(api_, MIXED, b"tail one\ntail two\n")
        await ran(api_)
        settle(api_)
        everything = logs_of(api_.run_dir)
        place = cursors.in_log("run-1", 1, 4)
        second = everything[4:]

        for start in ({"query": f"?cursor={place}"}, {"headers": [("Last-Event-ID", place)]},
                      {"query": f"?cursor={place}", "headers": [("Last-Event-ID", place)]},
                      {"query": "?tail=0", "headers": [("Last-Event-ID", place)]}):
            found = await whole(await Stream.open(api_.port, api_.bearer, **start), clocks)
            assert (found.data, found.ending.name) == (second, "end"), start
        for tail, expected in ((12, b"tail two\n"), (0, b"")):
            found = await whole(await Stream.open(api_.port, api_.bearer, query=f"?tail={tail}"), clocks)
            assert (found.data, found.ending.name) == (expected, "end"), tail
        found = await whole(await Stream.open(api_.port, api_.bearer, headers=[("Last-Event-ID", "")]), clocks)
        assert found.data == everything

        other = cursors.in_log("run-2", 1, 4)
        for asked, refused in (
            ({"query": f"?cursor={place}", "headers": [("Last-Event-ID", other)]}, (400, "bad_request")),
            ({"headers": [("Last-Event-ID", place), ("Last-Event-ID", place)]}, (400, "bad_request")),
            ({"query": f"?cursor={place}&tail=1"}, (400, "bad_request")),
            ({"query": "?iteration=1"}, (400, "bad_request")),
            ({"query": "?tail=-1"}, (400, "bad_limit")),
            ({"query": "?cursor="}, (400, "bad_cursor")),
            ({"query": f"?cursor={other}"}, (400, "bad_cursor")),
            ({"headers": [("Last-Event-ID", cursors.after_iteration("run-1", 1))]}, (400, "bad_cursor")),
            # an event's place is none of the logs'
            ({"query": f"?cursor={listing.encode_cursor('events', [1, 3], 'run-1')}"}, (400, "bad_cursor")),
            ({"run": "run-none"}, (404, "run_not_found")),
        ):
            stream = await Stream.open(api_.port, api_.bearer, **asked)
            assert await stream.refusal() == refused, asked
        stream = await Stream.open(api_.port, "nobody")
        assert (await stream.refusal())[0] == 401
        await api_.freed()


async def test_a_client_past_the_limit_is_refused_busy(world, node) -> None:
    async with reading(world, node) as api_:
        world.controller.clients.limit = 0

        stream = await Stream.open(api_.port, api_.bearer)

        body = await asyncio.wait_for(
            stream.reader.readexactly(int(stream.headers["content-length"])), wait_bound()
        )
        said = codec.decode(body)
        assert (stream.status, stream.headers["x-history"]) == (503, "unavailable")
        assert (said["reason"], said["node"], said["run"], said["stale"]) == ("busy", "node-a", "run-1", False)
        stream.close()
        await api_.freed()


async def test_a_restart_from_each_id_of_a_stream_gives_exactly_the_rest(world, node, clocks) -> None:
    async with reading(world, node) as api_:
        written_logs(api_, MIXED, b"", b"last\n" * 3000)
        await ran(api_)
        settle(api_)
        first = await whole(await Stream.open(api_.port, api_.bearer), clocks)
        everything = logs_of(api_.run_dir)
        assert first.data == everything and len(first.messages) > 8

        given = 0
        for message in first.messages:
            given += len(message.bytes)
            found = await whole(
                await Stream.open(api_.port, api_.bearer, headers=[("Last-Event-ID", message.id)]), clocks
            )

            assert found.data == everything[given:], places(first).index(cursors.log_place(message.id, "run-1"))
            checked(api_, found)  # what is left of a long line is marked as its pieces were
            assert found.ending.name == "end"
        await api_.freed()


async def test_end_waits_for_the_verdict_and_for_the_latest_epoch(world, node, around, clocks) -> None:
    async with around() as api_:
        _, second = resumed(world)
        await api_.accepted(second)
        written_logs(api_, b"second\n", epoch=2, assignment=second)
        await ran(api_, second, 2)
        stream = await Stream.open(api_.port, api_.bearer)
        assert (await stream.logged(clocks)).bytes == b"second\n"
        await reached(clocks, 2)
        reading_on = asyncio.ensure_future(stream.message())
        for _ in range(8):
            clocks()
            await asyncio.sleep(0)
        assert not reading_on.done()  # no verdict is committed

        # the verdict and the resumed run's next epoch, with no look of the stream between them
        world.ledger.transition(lambda view: verdict("run-1", 2, second, "failed"))
        _, third = resumed(world, 3)
        await api_.accepted(third)
        written_logs(api_, b"third\n", epoch=3, assignment=third)
        await ran(api_, third, 3)
        await wait_for_event_async(lambda: reading_on.done() or clocks(), what="the next epoch's first event")
        event = reading_on.result()
        while event.name == "source":
            event = await stream.message(clocks)
        assert (event.name, event.bytes) == ("log", b"third\n")
        await reached(clocks, 3)
        settle(api_, 3, third, "failed")

        rest = await whole(stream, clocks)

        assert rest.messages == []
        assert [(one.name, one.data) for one in rest.others if one.name != "source"] == [
            ("end", {"epoch": 3, "verdict": "failed"})
        ]
        await api_.freed()


def cursorless(events: list[Event]) -> list[tuple[str, dict]]:
    assert all(one.id is None for one in events)
    return [(one.name, one.data) for one in events]


async def test_a_stream_stays_open_while_the_worker_is_away(world, node, around, clocks) -> None:
    async with around() as api_:
        _, assignment = resumed(world)
        await api_.accepted(assignment)
        engine = engine_of(api_.run_dir, epoch=2, assignment=assignment, events=1, log_bytes=0)
        engine.start()
        number = max(int(one.name) for one in (api_.run_dir / "iterations").iterdir())
        with log(api_.run_dir, number).open("ab") as file:
            file.write(b"before\n")
        stream = await Stream.open(api_.port, api_.bearer)
        first = await stream.event(clocks)
        assert first.bytes == b"before\n"

        await api_.cut()
        away = await stream.message(clocks)
        with log(api_.run_dir, number).open("ab") as file:
            file.write(b"during\n")
        for _ in range(100):  # an idle stream is sent nothing but comments, however long the outage
            clocks()
            await asyncio.sleep(0)
        await api_.welcomed_again()
        back = await stream.message(clocks)
        after = await stream.message(clocks)

        assert cursorless([away, back]) == [("source", {"state": "offline"}), ("source", {"state": "online"})]
        assert (after.name, after.bytes) == ("log", b"during\n")
        engine.close()
        stream.close()
        await api_.freed()


async def test_an_idle_stream_is_sent_a_comment(world, node, clocks) -> None:
    async with reading(world, node) as api_:
        engine = engine_of(api_.run_dir, events=1, log_bytes=0)
        engine.start()
        stream = await Stream.open(api_.port, api_.bearer)

        started = world.controller.clock.monotonic()

        def a_second() -> None:
            if world.controller.clock.monotonic() < started + 3 * streaming.KEEP_ALIVE_SECONDS:
                world.controller.clock.advance(1)

        while (event := await stream.event(a_second)).name:  # the link may be given up meanwhile
            assert event.name == "source"

        assert event == Event("", None, {})
        assert world.controller.clock.monotonic() - started >= streaming.KEEP_ALIVE_SECONDS
        engine.close()
        stream.close()
        await api_.freed()


@pytest.mark.parametrize("found", ["bad_cursor", "history_incomplete", "not_recorded"])
async def test_what_the_worker_finds_late_is_one_last_error(world, node, around, clocks, found: str) -> None:
    async with around() as api_:
        _, second = resumed(world)
        await api_.accepted(second)
        written_logs(api_, b"one\n", b"two\n", epoch=2, assignment=second)
        await ran(api_, second, 2)
        asked = {}
        expected: dict = {"reason": found}
        if found == "bad_cursor":
            asked = {"headers": [("Last-Event-ID", cursors.in_log("run-1", 9, 0))]}
        elif found == "history_incomplete":
            first = min(int(one.name) for one in (api_.run_dir / "iterations").iterdir())
            log(api_.run_dir, first).unlink()
            expected["iteration"] = first
        else:
            ran_as_legacy(node, second)
        await api_.cut()
        stream = await Stream.open(api_.port, api_.bearer, **asked)
        assert stream.status == 200
        first_said = await stream.message(clocks)
        await api_.welcomed_again()

        rest = await whole(stream, clocks)

        assert cursorless([first_said]) == [("source", {"state": "offline"})]
        assert (rest.ending.name, rest.ending.data, rest.messages) == ("error", expected, [])
        assert [one.name for one in rest.others] == ["error"]
        await api_.freed()
        if found == "history_incomplete":  # an assignment's record that is lost is of no iteration
            api_.lose_record(second)
            rest = await whole(await Stream.open(api_.port, api_.bearer), clocks)
            assert (rest.messages, cursorless(rest.others)) == ([], [("error", {"reason": found})])
            await api_.freed()


@pytest.mark.parametrize("held", ["revoked", "expired"])
async def test_a_stream_of_a_token_that_no_longer_holds_ends(world, node, clocks, held: str) -> None:
    async with reading(world, node) as api_:
        engine = engine_of(api_.run_dir, events=1, log_bytes=0)
        engine.start()
        log(api_.run_dir, 1).write_bytes(b"one\n")
        stream = await Stream.open(api_.port, api_.bearer)
        assert (await stream.event(clocks)).bytes == b"one\n"
        if held == "revoked":
            revoke(world, api_.bearer)
        else:
            world.ledger.transition(lambda view: _expired())
        started = world.controller.clock.monotonic()

        def within_five_seconds() -> None:  # B.4's bound
            if world.controller.clock.monotonic() < started + 5:
                world.controller.clock.advance(following.POLL_SECONDS)

        rest = await whole(stream, within_five_seconds)

        assert cursorless(rest.others) == [("error", {"reason": held})]
        engine.close()
        await api_.freed()


def _expired() -> Decision:
    return Decision([Write("UPDATE api_tokens SET expires_at = 1", ())])


async def test_a_client_that_leaves_frees_its_call(world, node, clocks) -> None:
    async with reading(world, node) as api_:
        engine = engine_of(api_.run_dir, events=1, log_bytes=0)
        engine.start()
        log(api_.run_dir, 1).write_bytes(b"one\n")
        stream = await Stream.open(api_.port, api_.bearer)
        assert (await stream.event(clocks)).bytes == b"one\n"
        assert world.controller.clients.count == 1

        stream.close()

        await api_.freed()
        engine.close()
