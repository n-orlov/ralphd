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
* ``dropped``: ``{}``, the client took nothing for too long. Sent only if its socket takes it.

The stream of the engines' events has these:

* ``event``: ``{"run_id", "epoch", "seq", "content"}``, one committed event, as the listing of the events
  says it. Its ``id`` is the listing's cursor after it, made from the event's own (epoch, seq).
* ``end``: ``{"epoch", "verdict"}``, once the catalogue has the verdict of the run's latest epoch and
  every event it committed was sent, judged in one read.
* ``error``: ``{"reason"}``, the token holds no longer.
* ``dropped``: as in the log stream.

``end``, ``error`` and ``dropped`` end a stream, and nothing follows any of them: the connection is closed
after it. A stream has one ending, the first that is decided. No event but ``log`` and ``event`` has an
``id``. A stream that has had nothing to say for a while is sent a comment.

The token is judged again as time goes, whatever the stream waits for: its client's socket too. One that holds
no longer ends the stream with ``error``, and a client that has not taken all of it soon after loses its
connection with whatever is buffered for it, an ending sent before included.

**A viewer that stalls is dropped** (F.2). The stall time runs only while bytes of the answer wait to be
sent and the client's socket takes none of them [``stall_is_blocked_output``], so a stream with nothing
to say never stalls. After it the viewer's call is given up and its buffer dropped at once, ``dropped`` is
what it is told, if its socket takes that soon, and its connection ends. Where an ending was decided before,
the stall only closes the connection. While the client takes nothing, its call is lent no more credit, and
no record or event is read for it: what the controller holds for one viewer has a fixed bound.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
from collections import deque
from collections.abc import Awaitable, Callable, Iterator, Mapping
from typing import Any

from ralphd.dist import admin
from ralphd.dist.controller import assignments, audit, authority, following, history
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Ledger, View
from ralphd.dist.protocol import codec, cursors, frames, seam
from ralphd.dist.store import listing

# the most of a log that one message holds
MESSAGE_BYTES = 8 * 1024
# how long a client whose token holds no longer has to take what it is still sent; with the time between two
# looks at the token, `history.AUTHORITY_EVERY`, it is within the 5 seconds of B.4
LAST_WORD_SECONDS = 2.0
# how often a viewer's socket is looked at, for the stall time
STALL_LOOK_SECONDS = 0.5
# how long after the last thing sent a comment keeps the connection alive
KEEP_ALIVE_SECONDS = 15.0
# the most events that one read of the catalogue takes for a viewer, and the size of their contents after
# which it takes no other
PAGE_EVENTS = 100
PAGE_BYTES = 64 * 1024
ONLINE = "online"

Send = Callable[[dict[str, Any]], Awaitable[None]]
Receive = Callable[[], Awaitable[Mapping[str, Any]]]


async def _at_once() -> None:
    """The room of a client whose connection buffers whatever it is sent."""


class _Dropped(Exception):
    """The viewer is dropped for taking nothing: no more of the history is sent to it."""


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
            of = self.ledger.read(  # whom a `503` says it of
                lambda view: view.one(
                    "SELECT node, installation FROM assignments WHERE run_id = ? ORDER BY epoch DESC LIMIT 1",
                    (str(self.asked.target),),
                )
            )
            node, installation = (None, None) if of is None else of
            await history.refuse(
                self.controller, self.ledger, self.asked, node, installation, send, refused.reason
            )
            return
        leaving = asyncio.ensure_future(_left(receive))
        try:
            token = _Token(self, scope)
            with token.judged():
                await _begin(send)
                stall = _Stall(token)
                stall.watch()
                await _Viewer(self, follower, stall, send, leaving).run()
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
            await history.refuse(self.controller, self.ledger, self.asked, None, None, send, refused.reason)
            return
        leaving = asyncio.ensure_future(_left(receive))
        try:
            token = _Token(self, scope)
            with token.judged():
                await _begin(send)
                stall = _Stall(token)
                stall.watch()
                await _Events(self, after, stall, send, leaving).run()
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


class _Token:
    """Whether the token of a stream's request still holds, judged on a timer of its own: a client that
    takes nothing holds a send up, and not this."""

    def __init__(self, stream: LogStream | EventStream, scope: Mapping[str, Any]) -> None:
        self.principal = stream.asked.principal
        self.clock = stream.controller.clock
        self.ledger = stream.ledger
        self.lapsed: str | None = None  # why it is no good any more
        self.wake = asyncio.Event()  # the stream has something to do before its next poll
        self.told: _Told | None = None  # whom the stream tells
        self._answered = False
        self._abort: Callable[[], None] = scope.get("ralphd.abort", lambda: None)
        self._gone: Callable[[], bool] = scope.get("ralphd.gone", lambda: True)
        # returns once the connection buffers at once what it is sent
        self.room: Callable[[], Awaitable[None]] = scope.get("ralphd.room", _at_once)
        # the bytes of the answer that the client's socket has not taken
        self.waiting: Callable[[], int] | None = scope.get("ralphd.waiting")
        self.stall = stream.controller.viewer_stall  # the seconds it may take none of them

    @contextlib.contextmanager
    def judged(self) -> Iterator[None]:
        """Judge the token while the answer is given in this context, and after it until the connection is
        over: the answer's last bytes may still wait for the client."""
        if self.principal is not None and self.principal.by_token:
            self._look_later()
        try:
            yield
        finally:
            self._answered = True

    def over(self) -> bool:
        """Whether the answer is given and its connection is over."""
        return self._answered and self._gone()

    def cut(self, within: float | None = None) -> None:
        """Drop the client's connection with whatever is buffered for it, at once or after `within`."""
        if within is None:
            self._abort()
        else:
            self.clock.call_later(within, self._abort)

    def _look_later(self) -> None:
        self.clock.call_later(history.AUTHORITY_EVERY, self._look)

    def _look(self) -> None:
        if self.over():
            return

        def look(view: View) -> None:
            authority.still_holds(view, self.principal, now=self.clock.time())

        try:
            self.ledger.read(look)
        except admin.Refused as refused:
            self.lapsed = refused.reason
            self.give_up()
            self.cut(LAST_WORD_SECONDS)
            return
        self._look_later()

    def give_up(self) -> None:
        """Free at once what is held for the client, which is sent no more of the history. The stream is
        woken for its ending."""
        if self.told is not None:
            self.told.release()
        self.wake.set()


class _Stall:
    """Whether the viewer of a stream takes what it is sent, looked at on a timer of its own, and whether
    the stream has its ending: a viewer that stalls is dropped, which is the ending unless one was decided."""

    def __init__(self, token: _Token) -> None:
        self.token = token
        self.clock = token.clock
        self.decided = False  # the stream has its ending
        self.dropped = False  # and it is ``dropped``
        self._left = 0  # the bytes that waited for the socket when they were last counted
        self._since: float | None = None  # when the stall time began

    def watch(self) -> None:
        """Look at the viewer's socket from now until its connection is over."""
        if self.token.waiting is not None:
            self._look_later()

    def noticed(self) -> None:
        """Run or end the stall time: it runs while bytes wait for the client's socket and it has taken none
        since they were last counted. Also called before more is written, which would hide what it took."""
        if self.token.waiting is None:
            return
        waiting = self.token.waiting()
        runs = waiting > 0 and waiting >= self._left
        self._left = waiting
        if not runs and seam.enabled("stall_is_blocked_output"):
            self._since = None
        elif self._since is None:
            self._since = self.clock.monotonic()

    def wrote(self) -> None:
        """Count what waits once more has been written."""
        if self.token.waiting is not None:
            self._left = self.token.waiting()

    def _look_later(self) -> None:
        self.clock.call_later(STALL_LOOK_SECONDS, self._look)

    def _look(self) -> None:
        if self.token.over():
            return
        self.noticed()
        if self._since is not None and self.clock.monotonic() - self._since >= self.token.stall:
            self._stalled()
            return
        self._look_later()

    def _stalled(self) -> None:
        """Drop the viewer, whose socket has taken nothing for the stall time. If the stream had no ending,
        that is its ending, which has a while to be taken."""
        if self.decided or self.token.lapsed is not None:
            self.token.cut()
        else:
            self.decided = self.dropped = True
            self.token.cut(LAST_WORD_SECONDS)
        self.token.give_up()


class _Told:
    """What one client of a stream is sent, for as long as its token holds and it takes it. All that the
    stream holds of the history is in `buffer`, or in what `release` gives up beside it: nothing else may
    keep any of it while the client is waited for."""

    def __init__(
        self,
        stream: LogStream | EventStream,
        stall: _Stall,
        send: Send,
        leaving: asyncio.Future[None],
    ) -> None:
        self.run_id = str(stream.asked.target)
        self.clock = stream.controller.clock
        self.send = send
        self.leaving = leaving
        self.sent = self.clock.monotonic()
        self.buffer: deque[bytes] = deque()  # the messages that the client is to be sent next
        self.stall = stall
        self.token = stall.token
        self.wake = self.token.wake
        leaving.add_done_callback(lambda _: self.wake.set())
        self.token.told = self

    def release(self) -> None:
        """Give up what is held for the client, but for what its connection has buffered."""
        self.buffer.clear()

    def _takes(self, taking: bool) -> None:
        """Whether the client's socket takes what it is sent."""

    def _say(self, name: str, data: Mapping[str, Any], cursor: str | None = None) -> None:
        self.buffer.append(_message(name, data, cursor))

    def _keep_alive(self) -> None:
        if self.clock.monotonic() - self.sent >= KEEP_ALIVE_SECONDS:
            self.buffer.append(b": keep-alive\n\n")

    def _goes_on(self) -> None:
        """Raise what ends the stream once the viewer is dropped or its token holds no longer."""
        if self.stall.dropped:
            raise _Dropped
        if self.token.lapsed is not None:
            raise admin.Refused(self.token.lapsed)

    async def _next(self) -> None:
        """Send the first message of the buffer, which it stays in until the client has room for it. It is
        not sent once the stream does not go on, also when that is found while it waits."""
        self.stall.noticed()
        await self._room()
        self.stall.noticed()
        self._goes_on()
        await self._write(self.buffer.popleft())

    async def _end(self, name: str, data: Mapping[str, Any]) -> None:
        """Send the stream's ending. Decided before a token's end or a stall is found, it stays the ending;
        freeing what is held for the client does not wait for it to arrive."""
        self.stall.noticed()
        if self.stall.dropped:  # the ending was decided, whatever else there is to say now
            name, data = "dropped", {}
        self.stall.decided = True
        self.release()
        await self._write(_message(name, data), last=True)

    async def _write(self, body: bytes, *, last: bool = False) -> None:
        await self.send({"type": "http.response.body", "body": body, "more_body": not last})
        self.sent = self.clock.monotonic()
        self.stall.wrote()

    async def _room(self) -> None:
        """Wait until what is sent next is buffered at once. While that takes, the client takes nothing."""
        blocked = False

        def block() -> None:
            nonlocal blocked
            blocked = True
            self._takes(False)

        handle = asyncio.get_running_loop().call_soon(block)  # runs only if there is a wait
        try:
            await self.token.room()
        finally:
            handle.cancel()
            if blocked:
                self._takes(True)


class _Events(_Told):
    """What one client of an event stream is told, in order, until the stream has its ending or the client
    leaves. Each read of the catalogue judges the token again."""

    def __init__(
        self,
        stream: EventStream,
        after: tuple[int, int],
        stall: _Stall,
        send: Send,
        leaving: asyncio.Future[None],
    ) -> None:
        super().__init__(stream, stall, send, leaving)
        self.stream = stream
        self.after = after  # the (epoch, seq) up to which the history was read for the client

    async def run(self) -> None:
        try:
            while not self.leaving.done():
                self._goes_on()
                if self.buffer:
                    await self._next()
                    continue
                ending = self._read()
                if self.buffer:
                    await asyncio.sleep(0)  # a long history leaves the loop its other work
                    continue
                if ending is not None:
                    await self._end("end", {"epoch": ending[0], "verdict": ending[1]})
                    return
                self._keep_alive()
                if self.buffer:
                    continue
                timer = self.clock.call_later(following.POLL_SECONDS, self.wake.set)
                try:
                    await self.wake.wait()
                finally:
                    timer.cancel()
                self.wake.clear()
        except _Dropped:
            await self._end("dropped", {})
        except admin.Refused as refused:  # the token is no good any more
            await self._end("error", {"reason": refused.reason})
        finally:
            self.release()

    def _read(self) -> tuple[int, str] | None:
        """In one read, put the next events in the buffer, and, when there are none, give the run's latest
        epoch with its verdict, if it has one."""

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

        events, ending = self.stream.ledger.read(look)
        for epoch, seq, content in events:
            self.after = (epoch, seq)
            said = {"run_id": self.run_id, "epoch": epoch, "seq": seq, "content": content}
            self._say("event", said, listing.encode_cursor("events", [epoch, seq], self.run_id))
        return ending


class _Viewer(_Told):
    """What one client of a log stream is told, in order, until the stream has its ending or the client
    leaves."""

    def __init__(
        self,
        stream: LogStream,
        follower: following.Follower,
        stall: _Stall,
        send: Send,
        leaving: asyncio.Future[None],
    ) -> None:
        super().__init__(stream, stall, send, leaving)
        self.follower = follower
        self.held = b""  # the start of a character whose end the next record has
        self.away = False  # the client was told that nothing can come
        self.ended: int | None = None  # the epoch whose final mark was reached
        self.waiting: asyncio.Future[following.Item] | None = None  # for the follower's next item

    def release(self) -> None:
        super().release()
        self.held = b""
        if self.waiting is not None:
            if self.waiting.done():
                self.waiting = None
            else:
                self.waiting.cancel()  # a follower that goes on would open its call again
        self.follower.dispose()

    def _takes(self, taking: bool) -> None:
        self.follower.takes(taking)

    async def run(self) -> None:
        try:
            while not self.leaving.done():
                self._goes_on()
                if self.buffer:
                    await self._next()
                    continue
                if self.waiting is None:
                    self.waiting = asyncio.ensure_future(self.follower.next())
                    self.waiting.add_done_callback(lambda _: self.wake.set())
                self.wake.clear()
                if self.waiting.done():
                    if (failed := self._tell()) is not None:
                        said: dict[str, Any] = {"reason": failed.reason}
                        if failed.iteration is not None:
                            said["iteration"] = failed.iteration
                        await self._end("error", said)
                        return
                    continue
                if self.ended is not None and (verdict := self.follower.verdict(self.ended)) is not None:
                    await self._end("end", {"epoch": self.ended, "verdict": verdict})
                    return
                self._keep_alive()
                if self.buffer:
                    continue
                timer = self.clock.call_later(following.POLL_SECONDS, self.wake.set)
                try:
                    await self.wake.wait()
                finally:
                    timer.cancel()
        except _Dropped:
            await self._end("dropped", {})
        except admin.Refused as refused:  # the token is no good any more
            await self._end("error", {"reason": refused.reason})
        finally:
            self.release()
            if self.waiting is not None:
                await asyncio.wait({self.waiting})

    def _tell(self) -> following.Failed | None:
        """Put in the buffer what the follower's next item says, or give the item that ends the stream."""
        assert self.waiting is not None
        item, self.waiting = self.waiting.result(), None
        if isinstance(item, following.Failed):
            return item
        if isinstance(item, following.Source):
            self.away = True
            self._say("source", {"state": item.state})
            return None
        if self.away:
            self.away = False
            self._say("source", {"state": ONLINE})
        if isinstance(item, following.Mark):
            if item.epoch is not None:
                self.ended = item.epoch
            return None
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
            self._say("log", said, after)
        return None


def _message(name: str, data: Mapping[str, Any], cursor: str | None = None) -> bytes:
    """One server-sent event."""
    identity = b"" if cursor is None else b"id: " + cursor.encode("ascii") + b"\n"
    return identity + b"event: " + name.encode("ascii") + b"\ndata: " + codec.canonical_dumps(data) + b"\n\n"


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
            (b"connection", b"close"),  # the end of a stream is the end of its connection
            (b"x-content-type-options", b"nosniff"),
        ],
    })


async def _left(receive: Receive) -> None:
    """Return once the client is gone."""
    while (await receive())["type"] != "http.disconnect":
        pass
