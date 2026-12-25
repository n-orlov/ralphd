"""The worker's link to its controller: one outbound websocket, redialled for as long as it runs.

Each connection begins with a scan and its `hello` (``ralphd.dist.worker.scan``). The controller's
frames are then handled one at a time, in the order received (``ralphd.dist.worker.session``).

One handshake timeout, the heartbeat deadline in length, runs from the dial until the `welcome` is
received: TCP, TLS, the upgrade, the scan, the `hello` and the `welcome` (``handshake_timeout``).
From then on the controller has the heartbeat deadline to be heard from, by any frame
(``heartbeat_timeout``). A frame of a superseded link, a `welcome` too, is dropped as it is read: it
is not this link's welcome, the controller is not heard by it, and it moves neither deadline.

Frames are read apart from their handling and reading never waits for it, however far it is behind,
so a handler that is slow is no silence of the controller's and one stuck in a send to a dead peer is
cut. A link that misses either deadline is aborted, without a close handshake. It ends the link and
nothing else.

A link that ends, and a dial that fails, is followed by another after a backoff that doubles from
`base` to `ceiling` seconds (`backoff`), less a drawn part of up to half of it (`jittered`), and
starts over once a link has carried a frame.
"""

from __future__ import annotations

import asyncio
import ssl
import sys
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from ralphd.dist.protocol import codec, frames, transport
from ralphd.dist.protocol.clock import Clock
from ralphd.dist.worker.scan import Scanner, greet
from ralphd.dist.worker.session import Unacceptable

_ENDED = (*transport.LINK_ERRORS, transport.TransportRefusal, Unacceptable)
# the frames read and not yet handled; past them a repeat of one still waiting is not kept, so what the
# controller retransmits, and its heartbeats, do not pile up behind a handler that is stuck
INBOX = 16

# `handle(message)`: one frame of the link
Handle = Callable[[str], Awaitable[None]]


class Linked(Protocol):
    """What holds one link's end of the protocol (``ralphd.dist.worker.session.Session``)."""

    async def handle(self, message: str) -> None: ...

    def close(self) -> None:
        """The link is over: send nothing more on it."""


# `session(send)`: what handles the frames of a new link that `send` writes to
NewSession = Callable[[Callable[[str], Awaitable[None]]], Linked]


def backoff(base: float, ceiling: float) -> Callable[[int], float]:
    """The wait after the `n`-th failure in a row."""

    def delay(failures: int) -> float:
        return min(ceiling, base * 2 ** min(failures - 1, 32))

    return delay


def jittered(delay: Callable[[int], float], draw: Callable[[], float]) -> Callable[[int], float]:
    """`delay` less a part of up to half of it, drawn by `draw` from [0, 1) each time, so workers
    that lost one controller together do not all return together."""

    def drawn(failures: int) -> float:
        return delay(failures) * (1 - draw() / 2)

    return drawn


class SocketLink:
    def __init__(
        self, *, clock: Clock, deadline: float, attempt: int, context: ssl.SSLContext | None = None
    ) -> None:
        """A link not yet dialled (`open`), the frames of which name the dial `attempt`. A handshake
        or a heartbeat that takes `deadline` seconds aborts it, as does a close the peer has not
        answered within them. A `wss://` URL is dialled with `context`, or with one over the system
        store (``transport.tls_context``)."""
        self.context = context
        self.connection: Any = None
        self.clock = clock
        self.deadline = deadline
        self.attempt = attempt
        self.watch = transport.Deadline(clock, deadline, self._missed)
        self.number: int | None = None  # the link id, of the welcome
        self.welcomed = False
        self.cause: str | None = None  # why this end aborted it for silence
        self.heard: float | None = None  # when its last frame came, on the clock
        self._dialling: asyncio.Future[Any] | None = None

    async def open(self, url: str) -> None:
        """Dial `url` and start the handshake timeout, which the welcome ends."""
        self.watch.arm()
        self._dialling = asyncio.ensure_future(transport.dial(url, ssl=self.context))
        try:
            self.connection = await self._dialling
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if not self.watch.passed or (current is not None and current.cancelling()):
                self.watch.cancel()
                raise
            raise TimeoutError(transport.HANDSHAKE_TIMEOUT) from None
        except BaseException:
            self.watch.cancel()
            raise
        if self.watch.passed:
            transport.abort(self.connection)
            raise TimeoutError(transport.HANDSHAKE_TIMEOUT)

    def _missed(self) -> None:
        self.cause = transport.HEARTBEAT_TIMEOUT if self.welcomed else transport.HANDSHAKE_TIMEOUT
        number = "" if self.number is None else f" {self.number}"
        print(f"worker: link{number} ended: {self.cause}", file=sys.stderr, flush=True)
        if self.connection is not None:
            transport.abort(self.connection)
        elif self._dialling is not None:
            self._dialling.cancel()

    async def send(self, message: str) -> None:
        await transport.send_text(self.connection, message)

    async def close(self) -> None:
        self.watch.cancel()
        timer = self.clock.call_later(self.deadline, self.abort)
        try:
            await self.connection.close()
        finally:
            timer.cancel()

    def abort(self) -> None:
        self.watch.cancel()
        if self.connection is not None:
            transport.abort(self.connection)

    async def serve(self, handle: Handle) -> bool:
        """Hand every frame of this link to `handle` until it ends; whether any came."""
        inbox: asyncio.Queue[str | Exception] = asyncio.Queue()
        waiting: set[str] = set()  # what is in it
        reading = asyncio.ensure_future(self._read(inbox, waiting))
        heard = False
        try:
            while True:
                message = await inbox.get()
                if isinstance(message, Exception):
                    raise message
                waiting.discard(message)
                heard = True
                await handle(message)
        except _ENDED as exc:
            # a refused frame or connection, or a record that could not be written: not only a link
            # that closed
            if (reason := transport.refusal_reason(exc)) is not None:
                print(f"worker: link refused: {reason}", file=sys.stderr, flush=True)
            elif isinstance(exc, (Unacceptable, OSError, transport.TransportRefusal)):
                print(f"worker: link ended: {exc}", file=sys.stderr, flush=True)
            return heard
        finally:
            reading.cancel()
            self.watch.cancel()

    async def _read(self, inbox: asyncio.Queue[str | Exception], waiting: set[str]) -> None:
        """Read the link's frames into `inbox`, then what ended it. The deadline runs from each frame
        to the next, whatever the handler does: the handshake's until the first, a heartbeat's after
        it. A superseded link's frame is none of them. So nothing here may wait but the reading."""
        try:
            while True:
                message = await transport.recv_text(self.connection)
                if frames.is_superseded(message, link=self.number, attempt=self.attempt):
                    continue
                self.watch.arm()
                self.heard = self.clock.monotonic()
                if not self.welcomed:
                    self._welcome(message)
                if inbox.qsize() >= INBOX and message in waiting:
                    continue
                waiting.add(message)
                inbox.put_nowait(message)
        except Exception as exc:  # the handler raises it, after the frames already read
            self.watch.cancel()  # the connection is over: no silence is left to find
            inbox.put_nowait(exc)

    def _welcome(self, message: str) -> None:
        """The first frame ends the handshake; one that is no welcome ends the link when handled."""
        self.welcomed = True
        try:
            self.number = frames.peek_envelope(message)[0]
        except codec.CodecError:
            pass


class Renewal:
    """Ends the link the worker has, for a new `hello` to carry what no frame tells. A link still being
    dialled stands: its `hello` is not read yet."""

    def __init__(self) -> None:
        self.link: SocketLink | None = None

    def __call__(self) -> None:
        if self.link is not None and self.link.connection is not None:
            self.link.abort()


async def stay_linked(
    scanner: Scanner,
    config: dict[str, Any],
    session: NewSession,
    *,
    jitter: Callable[[], float],
    context: ssl.SSLContext | None = None,
    renewal: Renewal | None = None,
) -> None:
    """Dial the configured controller, say hello and serve the link until cancelled. `jitter` draws
    from [0, 1) for each backoff, `context` is what a `wss://` controller is verified with and
    `renewal` is told of each link."""
    clock = scanner.clock
    delay = jittered(backoff(config["backoff_base"], config["backoff_ceiling"]), jitter)
    deadline = config["heartbeat_deadline"]

    current: SocketLink | None = None

    async def dial(attempt: int) -> SocketLink:
        nonlocal current
        current = SocketLink(clock=clock, deadline=deadline, attempt=attempt, context=context)
        if renewal is not None:
            renewal.link = current
        await current.open(config["controller_url"])
        return current

    failures = 0
    try:
        while True:
            try:
                link = await greet(scanner, dial, delay=delay)
                linked = session(link.send)
                try:
                    failures = 0 if await link.serve(linked.handle) else failures + 1
                finally:
                    linked.close()
            except _ENDED as exc:
                print(f"worker: link failed: {exc}", file=sys.stderr, flush=True)
                failures += 1
            if current is not None:
                current.abort()
            await clock.sleep(delay(max(failures, 1)))
    finally:
        if current is not None:
            current.abort()
