"""The controller's live view of a run (PRD F.1), two streams of server-sent events: of its logs, a
follower of the logs (``following``) passed on to one client, and of its engines' events, read from the
catalogue alone, for which no worker is asked. The controller stores nothing of a viewer.

A request starts at the beginning, at a cursor (``Last-Event-ID`` or ``?cursor=``, which may not name two
places) or, with ``?tail=N`` and no ``Last-Event-ID``, near the end. It is refused as any request before
the head; after it the answer of the log stream is a stream of these events:

* ``log``: ``{"iteration", "unfinished", "text" | "base64"}``, bytes of one iteration's log, whose ``id`` is
  the cursor after them [``stream_resumes_exactly``]. The bytes of all of them, joined, are the log's. A
  message holds whole lines, or a part of one that ``unfinished`` marks: a piece of a line that no message
  holds whole, cut between characters, the piece with the line's newline too, or a last line that ended
  without a newline.
* ``source``: ``{"state"}``, ``offline`` or ``waiting`` while nothing can come, and ``online`` once before
  what comes again.
* ``end``: ``{"epoch", "verdict"}``, once the catalogue has the verdict of the epoch whose final mark was
  reached and that epoch is still the run's latest, judged in one read.
* ``error``: ``{"reason", "iteration"?}``, the stream cannot go on.

The stream of the engines' events has these:

* ``event``: ``{"run_id", "epoch", "seq", "content"}``, one committed event, as the listing of the events
  says it. Its ``id`` is the listing's cursor after it, made from the event's own (epoch, seq).
* ``end``: ``{"epoch", "verdict"}``, once the catalogue has the verdict of the run's latest epoch and
  every event it committed was sent, judged in one read.
* ``error``: ``{"reason"}``, the token holds no longer.

``end`` and ``error`` end a stream, and nothing follows either. No event but ``log`` and ``event`` has an
``id``. A stream that has had nothing to say for a while is sent a comment.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from ralphd.dist import admin
from ralphd.dist.controller import assignments, audit, authority, following, history
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Ledger, View
from ralphd.dist.protocol import codec, cursors, frames, seam
from ralphd.dist.store import listing

# the most of a log that one message holds
MESSAGE_BYTES = 8 * 1024
# how long after the last thing sent a comment keeps the connection alive
KEEP_ALIVE_SECONDS = 15.0
# the most events that one read of the catalogue takes for a viewer, and the size of their contents after
# which it takes no other
PAGE_EVENTS = 100
PAGE_BYTES = 64 * 1024
ONLINE = "online"

Send = Callable[[dict[str, Any]], Awaitable[None]]
Receive = Callable[[], Awaitable[Mapping[str, Any]]]


class LogStream:
    """One request for the stream of the logs of the run of `asked.target`, which the web server runs as
    its response."""

    def __init__(
        self,
        controller: Controller,
        ledger: Ledger,
        asked: audit.Request,
        *,
        cursor: str | None = None,
        tail: int | None = None,
    ) -> None:
        self.controller = controller
        self.ledger = ledger
        self.asked = asked
        self.cursor = cursor
        self.tail = tail

    async def __call__(self, scope: Mapping[str, Any], receive: Receive, send: Send) -> None:
        try:
            follower = following.Follower(
                self.controller, self.ledger, self.asked, cursor=self.cursor, tail=self.tail
            )
        except admin.Refused as refused:
            node = self.ledger.read(  # whom a `503` says it of
                lambda view: view.one(
                    "SELECT node FROM assignments WHERE run_id = ? ORDER BY epoch DESC LIMIT 1",
                    (str(self.asked.target),),
                )
            )
            node = None if node is None else node[0]
            await history.refuse(self.controller, self.ledger, self.asked, node, send, refused.reason)
            return
        leaving = asyncio.ensure_future(_left(receive))
        try:
            await _begin(send)
            await _Viewer(self, follower, send, leaving).run()
        finally:
            leaving.cancel()
            follower.close()


class EventStream:
    """One request for the stream of the events of the run of `asked.target`, which the web server runs
    as its response. It holds one of the controller's places for clients."""

    def __init__(
        self,
        controller: Controller,
        ledger: Ledger,
        asked: audit.Request,
        *,
        cursor: str | None = None,
        tail: int | None = None,
    ) -> None:
        self.controller = controller
        self.ledger = ledger
        self.asked = asked
        self.cursor = cursor
        self.tail = tail

    async def __call__(self, scope: Mapping[str, Any], receive: Receive, send: Send) -> None:
        try:
            after = self._admit()
        except admin.Refused as refused:
            await history.refuse(self.controller, self.ledger, self.asked, None, send, refused.reason)
            return
        leaving = asyncio.ensure_future(_left(receive))
        try:
            await _begin(send)
            await _Events(self, after, send, leaving).run()
        finally:
            leaving.cancel()
            self.controller.clients.leave()

    def _admit(self) -> tuple[int, int]:
        """The (epoch, seq) that the stream begins after, (0, 0) for the start of the history, once the
        request is judged and has a client's place."""
        run = str(self.asked.target)

        def look(view: View) -> tuple[int, int]:
            authority.still_holds(view, self.asked.principal, now=self.controller.clock.time())
            assignments.require_run(view, run)
            if self.cursor is not None:
                try:
                    epoch, seq = listing.decode_cursor(self.cursor, "events", run)
                except listing.ListingRefused as refused:
                    raise admin.Refused(refused.reason) from None
                return epoch, seq
            if self.tail is None:
                return 0, 0
            found = view.one(
                "SELECT epoch, seq FROM events WHERE run_id = ? ORDER BY epoch DESC, seq DESC LIMIT 1 OFFSET ?",
                (run, self.tail),
            )
            return (0, 0) if found is None else (found[0], found[1])

        after = self.ledger.read(look)
        self.controller.clients.enter()
        return after


class _Told:
    """What one client of a stream is sent."""

    def __init__(self, stream: LogStream | EventStream, send: Send, leaving: asyncio.Future[None]) -> None:
        self.run_id = str(stream.asked.target)
        self.clock = stream.controller.clock
        self.send = send
        self.leaving = leaving
        self.sent = self.clock.monotonic()

    async def _failed(self, reason: str, iteration: int | None = None) -> None:
        said: dict[str, Any] = {"reason": reason}
        if iteration is not None:
            said["iteration"] = iteration
        await self._event("error", said, last=True)

    async def _event(
        self, name: str, data: Mapping[str, Any], *, cursor: str | None = None, last: bool = False
    ) -> None:
        identity = b"" if cursor is None else b"id: " + cursor.encode("ascii") + b"\n"
        said = b"event: " + name.encode("ascii") + b"\ndata: " + codec.canonical_dumps(data) + b"\n\n"
        await self._write(identity + said, last=last)

    async def _keep_alive(self) -> None:
        if self.clock.monotonic() - self.sent >= KEEP_ALIVE_SECONDS:
            await self._write(b": keep-alive\n\n")

    async def _write(self, body: bytes, *, last: bool = False) -> None:
        await self.send({"type": "http.response.body", "body": body, "more_body": not last})
        self.sent = self.clock.monotonic()


class _Events(_Told):
    """What one client of an event stream is told, in order, until the stream has its ending or the client
    leaves. Each read of the catalogue judges the token again."""

    def __init__(
        self, stream: EventStream, after: tuple[int, int], send: Send, leaving: asyncio.Future[None]
    ) -> None:
        super().__init__(stream, send, leaving)
        self.stream = stream
        self.after = after  # the (epoch, seq) up to which the client was sent the history

    async def run(self) -> None:
        wake = asyncio.Event()
        self.leaving.add_done_callback(lambda _: wake.set())
        try:
            while not self.leaving.done():
                looked = self.clock.monotonic()
                events, ending = self._read()
                for epoch, seq, content in events:
                    # a client that takes its events slowly has the token judged again between them
                    if self.leaving.done() or self.clock.monotonic() - looked >= history.AUTHORITY_EVERY:
                        break
                    self.after = (epoch, seq)
                    said = {"run_id": self.run_id, "epoch": epoch, "seq": seq, "content": content}
                    cursor = listing.encode_cursor("events", [epoch, seq], self.run_id)
                    await self._event("event", said, cursor=cursor)
                if events:
                    await asyncio.sleep(0)  # a long history leaves the loop its other work
                    continue
                if ending is not None:
                    await self._event("end", {"epoch": ending[0], "verdict": ending[1]}, last=True)
                    return
                await self._keep_alive()
                timer = self.clock.call_later(following.POLL_SECONDS, wake.set)
                try:
                    await wake.wait()
                finally:
                    timer.cancel()
                wake.clear()
        except admin.Refused as refused:  # the token is no good any more
            await self._failed(refused.reason)

    def _read(self) -> tuple[list[tuple[int, int, str]], tuple[int, str] | None]:
        """In one read, the next events, and, when there are none, the run's latest epoch with its
        verdict, if it has one."""

        def look(view: View) -> tuple[list[tuple[int, int, str]], tuple[int, str] | None]:
            authority.still_holds(view, self.stream.asked.principal, now=self.clock.time())
            events: list[tuple[int, int, str]] = []
            size = 0
            for row in view.execute(
                "SELECT epoch, seq, content FROM events WHERE run_id = ? AND (epoch, seq) > (?, ?)"
                " ORDER BY epoch, seq LIMIT ?",
                (self.run_id, *self.after, PAGE_EVENTS),
            ):
                events.append(row)
                size += len(row[2])
                if size >= PAGE_BYTES:
                    break
            if events:
                return events, None
            found = view.one(
                "SELECT epoch, outcome FROM verdicts WHERE run_id = ?"
                " AND epoch = (SELECT MAX(epoch) FROM assignments WHERE run_id = ?)",
                (self.run_id, self.run_id),
            )
            return events, None if found is None else (found[0], found[1])

        return self.stream.ledger.read(look)


class _Viewer(_Told):
    """What one client of a log stream is told, in order, until the stream has its ending or the client
    leaves."""

    def __init__(
        self, stream: LogStream, follower: following.Follower, send: Send, leaving: asyncio.Future[None]
    ) -> None:
        super().__init__(stream, send, leaving)
        self.follower = follower
        self.held = b""  # the start of a character whose end the next record has
        self.away = False  # the client was told that nothing can come
        self.ended: int | None = None  # the epoch whose final mark was reached

    async def run(self) -> None:
        wake = asyncio.Event()
        self.leaving.add_done_callback(lambda _: wake.set())
        looked = self.sent
        waiting: asyncio.Future[following.Item] | None = None
        try:
            while True:
                if waiting is None:
                    waiting = asyncio.ensure_future(self.follower.next())
                    waiting.add_done_callback(lambda _: wake.set())
                wake.clear()
                if self.leaving.done():
                    return
                if self.clock.monotonic() - looked >= history.AUTHORITY_EVERY:
                    looked = self.clock.monotonic()
                    self.follower.verdict(None)  # judges the token again
                if waiting.done():
                    item, waiting = waiting.result(), None
                    if isinstance(item, following.Failed):
                        await self._failed(item.reason, item.iteration)
                        return
                    await self._tell(item)
                    continue
                if self.ended is not None and (verdict := self.follower.verdict(self.ended)) is not None:
                    await self._event("end", {"epoch": self.ended, "verdict": verdict}, last=True)
                    return
                await self._keep_alive()
                timer = self.clock.call_later(following.POLL_SECONDS, wake.set)
                try:
                    await wake.wait()
                finally:
                    timer.cancel()
        except admin.Refused as refused:  # the token is no good any more
            await self._failed(refused.reason)
        finally:
            if waiting is not None:
                waiting.cancel()
                await asyncio.wait({waiting})

    async def _tell(self, item: following.Item) -> None:
        if isinstance(item, following.Source):
            self.away = True
            await self._event("source", {"state": item.state})
            return
        if self.away:
            self.away = False
            await self._event("source", {"state": ONLINE})
        if isinstance(item, following.Mark):
            if item.epoch is not None:
                self.ended = item.epoch
            return
        assert isinstance(item, frames.Record)
        offset = item.offset - len(self.held)
        data = self.held + item.data
        messages = _cut(data, item.part, item.inside)
        self.held = data[sum(len(message) for message, _ in messages) :]
        for message, unfinished in messages:
            offset += len(message)
            after = cursors.in_log(self.run_id, item.iteration, offset)
            if not seam.enabled("stream_resumes_exactly"):
                after = item.next
            said = {"iteration": item.iteration, "unfinished": unfinished}
            try:
                said["text"] = message.decode("utf-8")
            except UnicodeDecodeError:
                said["base64"] = base64.b64encode(message).decode("ascii")
            await self._event("log", said, cursor=after)


def _cut(data: bytes, part: str, inside: bool) -> list[tuple[bytes, bool]]:
    """The messages that `data` makes now, each whole lines, or a part of one line, for which it says True.
    `data` begins `inside` a line, or at one's start, and ends where a record of the kind `part` does. What
    no message takes of a piece of a line, the start of its last character, waits for the next record."""
    made: list[tuple[bytes, bool]] = []
    at = 0
    while at < len(data):
        window = data[at : at + MESSAGE_BYTES]
        # what is left of a line that began before is a message of its own
        size = (window.find(b"\n") if inside else window.rfind(b"\n")) + 1
        unfinished = inside or not size
        inside = not size
        if not size:
            more = at + len(window) < len(data) or part == frames.PIECE
            size = len(window) - (_begun(window) if more else 0)
        if not size:
            break
        made.append((data[at : at + size], unfinished))
        at += size
    return made


def _begun(data: bytes) -> int:
    """How many bytes at the end of `data` are the start of a UTF-8 character that they do not finish."""
    for back in range(1, min(4, len(data) + 1)):
        byte = data[-back]
        if byte & 0xC0 != 0x80:  # the character's first byte
            length = 4 if byte >= 0xF0 else 3 if byte >= 0xE0 else 2 if byte >= 0xC0 else 1
            return back if length > back else 0
    return 0


async def _begin(send: Send) -> None:
    """The head of a stream's answer."""
    await send({
        "type": "http.response.start",
        "status": 200,
        "headers": [
            (b"content-type", b"text/event-stream; charset=utf-8"),
            (b"cache-control", b"no-store"),
            (b"x-content-type-options", b"nosniff"),
        ],
    })


async def _left(receive: Receive) -> None:
    """Return once the client is gone."""
    while (await receive())["type"] != "http.disconnect":
        pass
