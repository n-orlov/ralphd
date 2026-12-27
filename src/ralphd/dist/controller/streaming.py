"""The controller's live view of a run's logs (PRD F.1): a follower of the logs (``following``) passed on
to one client as server-sent events. The controller stores nothing of a viewer.

The request starts at the beginning, at a cursor (``Last-Event-ID`` or ``?cursor=``, which may not name
two places) or, with ``?tail=N`` and no ``Last-Event-ID``, near the end. It is admitted as the follower is,
and refused as any request before the head; after it the answer is a stream of these events:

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

``end`` and ``error`` end the stream, and nothing follows either. No event but ``log`` has an ``id``. A
stream that has had nothing to say for a while is sent a comment.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from ralphd.dist import admin
from ralphd.dist.controller import audit, following, history
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Ledger
from ralphd.dist.protocol import codec, cursors, frames, seam

# the most of a log that one message holds
MESSAGE_BYTES = 8 * 1024
# how long after the last thing sent a comment keeps the connection alive
KEEP_ALIVE_SECONDS = 15.0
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
            await send({
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"text/event-stream; charset=utf-8"),
                    (b"cache-control", b"no-store"),
                    (b"x-content-type-options", b"nosniff"),
                ],
            })
            await _Viewer(self, follower, send, leaving).run()
        finally:
            leaving.cancel()
            follower.close()


class _Viewer:
    """What one client of a stream is told, in order, until the stream has its ending or the client
    leaves."""

    def __init__(
        self, stream: LogStream, follower: following.Follower, send: Send, leaving: asyncio.Future[None]
    ) -> None:
        self.run_id = str(stream.asked.target)
        self.clock = stream.controller.clock
        self.follower = follower
        self.send = send
        self.leaving = leaving
        self.held = b""  # the start of a character whose end the next record has
        self.away = False  # the client was told that nothing can come
        self.ended: int | None = None  # the epoch whose final mark was reached
        self.sent = self.clock.monotonic()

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
                if self.clock.monotonic() - self.sent >= KEEP_ALIVE_SECONDS:
                    await self._write(b": keep-alive\n\n")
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

    async def _write(self, body: bytes, *, last: bool = False) -> None:
        await self.send({"type": "http.response.body", "body": body, "more_body": not last})
        self.sent = self.clock.monotonic()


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


async def _left(receive: Receive) -> None:
    """Return once the client is gone."""
    while (await receive())["type"] != "http.disconnect":
        pass
