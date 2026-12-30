"""The worker's link to its controller: one outbound websocket, redialled for as long as it runs.

Each connection begins with the opening (`SocketLink.authenticate`), then a scan and its `hello`
(``ralphd.dist.worker.scan``). The controller's
frames are then handled one at a time, in the order received (``ralphd.dist.worker.session``).

One handshake timeout, the heartbeat deadline in length, runs from the dial until the `welcome` is
received: TCP, TLS, the upgrade, the opening, the scan, the `hello` and the `welcome`
(``handshake_timeout``).
From then on the controller has the heartbeat deadline to be heard from, by any frame
(``heartbeat_timeout``). A frame of a superseded link, a `welcome` too, is dropped as it is read: it
is not this link's welcome, the controller is not heard by it, and it moves neither deadline. Any
other frame in the place of the `welcome` ends the link, which was then never welcomed
(`SocketLink.welcome`).

Frames are read apart from their handling and reading never waits for it, however far it is behind,
so a handler that is slow is no silence of the controller's and one stuck in a send to a dead peer is
cut. The frames read before a link ended are still handled; what handles them sends nothing and takes no
number once the connection is gone (`SocketLink.over`). As soon as the reader meets that end, the
session lets go of what it only awaits for the link (`SocketLink.lost`), for a handler may wait for it.
A link that misses either deadline is aborted, without a close handshake. It ends the link and nothing
else.

The run service's frames do not wait for the handler [``service_passes_the_backlog``]: from the welcome
on, the reader gives each that is not of a superseded link to the call it names
(``ralphd.dist.protocol.calls``), in the order they came and none of them left out, a repeat too. One
for a call that is over is dropped; one for a call never opened on the link, or that does not decode,
ends the link.

A link that ends, and a dial that fails, is followed by another after a backoff that doubles from
`base` to `ceiling` seconds (`backoff`), less a drawn part of up to half of it (`jittered`), and
starts over once a link was welcomed. One refusal ends the dialling until the worker is restarted:
``manifest_too_large``, the answer to a notice (PRD C.3), which the same records would get again.
"""

from __future__ import annotations

import asyncio
import ssl
import sys
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Protocol

from ralphd.dist.protocol import calls, codec, frames, seam, transport, writer
from ralphd.dist.worker import reading, serving
from ralphd.dist.protocol.clock import Clock
from ralphd.dist.protocol.durable import UnreadableRecord
from ralphd.dist.worker.keys import NodeKey
from ralphd.dist.worker.scan import Scanner, greet
from ralphd.dist.worker.session import Unacceptable

_ENDED = (*transport.LINK_ERRORS, transport.TransportRefusal, Unacceptable)
# the frames read and not yet handled; past them a repeat of one still waiting is not kept, so what the
# controller retransmits, and its heartbeats, do not pile up behind a handler that is stuck
INBOX = 16

# `handle(message)`: one frame of the link
Handle = Callable[[str], Awaitable[None]]


class OtherCatalogue(Exception):
    """An enrolment stopped before its token was sent: the controller is not the token's, or not the
    worker's."""


class Linked(Protocol):
    """What holds one link's end of the protocol (``ralphd.dist.worker.session.Session``)."""

    over: Callable[[], bool]  # given by the link: whether its connection is gone (`SocketLink.over`)

    async def handle(self, message: str) -> None: ...

    def let_go(self) -> None:
        """The connection has ended, though frames may still be handled: give up what is only awaited
        for it."""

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
        self, *, clock: Clock, deadline: float, attempt: int, context: ssl.SSLContext | None = None,
        readers: reading.Readers | None = None,
    ) -> None:
        """A link not yet dialled (`open`), the frames of which name the dial `attempt`. A handshake
        or a heartbeat that takes `deadline` seconds aborts it, as does a close the peer has not
        answered within them. A `wss://` URL is dialled with `context`, or with one over the system
        store (``transport.tls_context``). `readers` answers the run service's calls."""
        self.context = context
        self.readers = readers
        self.connection: Any = None
        self.clock = clock
        self.deadline = deadline
        self.attempt = attempt
        self.watch = transport.Deadline(clock, deadline, self._missed)
        self.number: int | None = None  # the link id, of the welcome
        self.welcomed = False
        self.proven: NodeKey | None = None  # the key this link's `proof` was made with, if any
        self.cause: str | None = None  # why this end aborted it for silence
        self.lost: Callable[[], None] = lambda: None  # told when the reader meets the connection's end
        self.heard: float | None = None  # when its last frame came, from the welcome on, on the clock
        self.calls = calls.Calls()  # the run service's on this link
        self.served = serving.ServedCalls(self.calls, lambda: {"link": self.number, "attempt": self.attempt})
        # a1's frames while the writer runs, and who waits for each to be handed over
        self._outbox: writer.Outbox | None = None
        self._sending: deque[asyncio.Future[None]] = deque()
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
        self.cause = transport.HEARTBEAT_TIMEOUT if self.heard is not None else transport.HANDSHAKE_TIMEOUT
        number = "" if self.number is None else f" {self.number}"
        print(f"worker: link{number} ended: {self.cause}", file=sys.stderr, flush=True)
        if self.connection is not None:
            transport.abort(self.connection)
        elif self._dialling is not None:
            self._dialling.cancel()

    async def send(self, message: str) -> None:
        """Send one of a1's frames, and return once it is handed to the socket: through the link's
        writer while that runs, and at once before (the opening and the `hello`) and after."""
        if self._outbox is None:
            await transport.send_text(self.connection, message)
            return
        handed = asyncio.get_running_loop().create_future()
        self._sending.append(handed)
        self._outbox.put_nowait(message)
        await handed

    def opener(self, opening: frames.Frame) -> calls.Take:
        """What takes the grants and the cancel of the call `opening` starts, which `readers` answers.
        A call of an operation nothing serves sends only the answer to its cancel."""
        served = self.served.add(opening["call"])
        if self.readers is not None:
            self.readers.serve(served, opening["operation"], opening["arguments"], opening["budget"])
        return served.take

    def _handed(self) -> None:
        handed = self._sending.popleft()
        if not handed.done():
            handed.set_result(None)

    def _start_writer(self) -> asyncio.Task[None]:
        """The link's writer (``ralphd.dist.protocol.writer``), from here until it is cancelled."""
        self._outbox = writer.Outbox()
        writing = writer.Writer(transport.Wire(self.connection), self._outbox, self.served, sent=self._handed)
        return asyncio.ensure_future(self._write(writing))

    async def _write(self, writing: writer.Writer) -> None:
        try:
            await writing.run()
        except transport.LINK_ERRORS as exc:
            self._drop_writer(exc)
        except Exception:
            self._drop_writer()
            self.abort()
            raise

    def _drop_writer(self, lost: Exception | None = None) -> None:
        """No writer runs: what still waits to be handed over fails with `lost`."""
        self._outbox = None
        while self._sending:
            if not (handed := self._sending.popleft()).done():
                handed.set_exception(lost or ConnectionResetError("the link is over"))

    async def authenticate(
        self, *, node: str, identity: str, key: NodeKey | None, bound: str | None = None
    ) -> None:
        """The opening (PRD C.2), before the `hello`: `connect`, naming `key`, and the `proof` of it
        when the controller challenges. Its answer names its catalogue. When that is another than the
        one the worker is `bound` to, both ids are logged and the opening goes on, a challenge proven
        for the catalogue it names: the `hello` then brings the controller to its stop
        ``catalogue_mismatch`` [``mismatch_reaches_the_stop``]. All of it is inside the handshake
        timeout, which no frame here moves. A refusal is the close of the connection
        (``transport.refusal_reason``)."""
        try:
            stage1 = frames.encode_frame(
                "connect", version=frames.PROTOCOL_VERSION, name=node, identity=identity,
                key=None if key is None else key.key_id,
            ).decode()
            await self.send(stage1)
            answer = await self._opening("challenge", "proceed")
            if bound is not None and answer["catalogue"] != bound:
                print(
                    f"worker: the controller has catalogue {answer['catalogue']!r},"
                    f" this worker is bound to catalogue {bound!r}",
                    file=sys.stderr, flush=True,
                )
                if not seam.enabled("mismatch_reaches_the_stop"):
                    raise Unacceptable("a controller of another catalogue")
            if answer.type == "proceed":
                return
            if key is None:
                raise Unacceptable("challenged, and there is no key")
            signature = key.sign_proof(
                version=frames.PROTOCOL_VERSION, catalogue=answer["catalogue"], random=answer["random"],
                stage1=stage1,
            )
            await self.send(frames.encode_frame("proof", signature=signature).decode())
            await self._opening("proceed")
            self.proven = key
        except transport.LINK_ERRORS:
            if self.watch.passed:
                raise TimeoutError(transport.HANDSHAKE_TIMEOUT) from None
            raise

    async def enrol(
        self, *, node: str, identity: str, key: NodeKey, token: str, catalogue: str, bound: str | None
    ) -> None:
        """An enrolment of `key` in place of the opening (PRD C.4): `join`, and the `enrol` of the key
        with `token`, the controller's `enrolled` being its end. The token is sent only to the
        `catalogue` it names, which is the one the worker is `bound` to if it is bound; else
        `OtherCatalogue`, with no frame holding the token sent [``token_withheld_on_mismatch``]. A
        refusal is the close of the connection, as for `authenticate`, and all of it is inside the
        handshake timeout, which no frame here moves."""
        try:
            stage1 = frames.encode_frame(
                "join", version=frames.PROTOCOL_VERSION, name=node, identity=identity, key=key.key_id
            ).decode()
            await self.send(stage1)
            asked = await self._opening("challenge")
            offered = asked["catalogue"]
            another = offered != catalogue or bound not in (None, offered)
            if another and seam.enabled("token_withheld_on_mismatch"):
                raise OtherCatalogue(
                    f"the controller has catalogue {offered!r}, the token is for {catalogue!r}"
                    + ("" if bound is None else f" and this worker is bound to {bound!r}")
                )
            signature = key.sign_enrol(
                version=frames.PROTOCOL_VERSION, catalogue=offered, random=asked["random"], stage1=stage1
            )
            sent = frames.encode_frame("enrol", public_key=key.public_key, signature=signature, token=token)
            await self.send(sent.decode())
            await self._opening("enrolled")
        except transport.LINK_ERRORS:
            if self.watch.passed:
                raise TimeoutError(transport.HANDSHAKE_TIMEOUT) from None
            raise

    async def _opening(self, *expected: str) -> frames.Frame:
        """The controller's next frame of the opening, one of the `expected` types."""
        message = await transport.recv_text(self.connection)
        if not frames.fits_the_opening(message):
            raise Unacceptable("a frame of the opening is too long")
        try:
            frame = frames.decode_frame(message, sender=frames.CONTROLLER)
        except (codec.CodecError, frames.FrameRefusal) as exc:
            raise Unacceptable(str(exc)) from None
        if frame.type not in expected:
            raise Unacceptable(f"a {frame.type} frame in the opening")
        return frame

    async def welcome(self) -> str:
        """The `welcome` that answers the `hello` sent on this link: it alone ends the handshake
        timeout, and a heartbeat's runs from it. Any other frame of the link in its place ends the
        link."""
        try:
            while frames.is_superseded(
                message := await transport.recv_text(self.connection), link=None, attempt=self.attempt
            ):
                pass
        except transport.LINK_ERRORS:
            if self.watch.passed:
                raise TimeoutError(transport.HANDSHAKE_TIMEOUT) from None
            raise
        if self.watch.passed:  # read behind the abort
            raise TimeoutError(transport.HANDSHAKE_TIMEOUT)
        try:
            frame = frames.decode_frame(message, sender=frames.CONTROLLER)
        except (codec.CodecError, frames.FrameRefusal) as exc:
            raise Unacceptable(str(exc)) from None
        if frame.type != "welcome":
            raise Unacceptable(f"a {frame.type} frame before the welcome")
        self.welcomed = True
        self.number = frame.link
        self._heard()
        return message

    def _heard(self) -> None:
        self.watch.arm()
        self.heard = self.clock.monotonic()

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

    def over(self) -> bool:
        """Whether the connection is gone or going, at either end's wish. It is true before the reader
        has met the end, and while a handler that waits keeps `serve` from returning."""
        return self.connection.transport.is_closing() or self.connection.state.name != "OPEN"

    async def serve(self, handle: Handle, *first: str) -> bool:
        """Hand every frame of this link to `handle` until it ends, `first` (its `welcome`) before
        those still to be read; whether there was any."""
        inbox: asyncio.Queue[str | Exception] = asyncio.Queue()
        waiting = set(first)  # what is in it
        for message in first:
            inbox.put_nowait(message)
        heard = False
        writing = self._start_writer()
        incoming = asyncio.ensure_future(self._read(inbox, waiting))
        try:
            while True:
                message = await inbox.get()
                if isinstance(message, Exception):
                    raise message
                waiting.discard(message)
                heard = True
                if frames.service_type(message) is None:
                    await handle(message)
                else:  # held here only without ``service_passes_the_backlog``
                    self._serve_call(message)
        except _ENDED as exc:
            # a refused frame or connection, or a record that could not be written: not only a link
            # that closed
            if (reason := transport.refusal_reason(exc)) is not None:
                print(f"worker: link refused: {reason}", file=sys.stderr, flush=True)
            elif isinstance(exc, (Unacceptable, OSError, transport.TransportRefusal)):
                print(f"worker: link ended: {exc}", file=sys.stderr, flush=True)
            return heard
        finally:
            incoming.cancel()
            writing.cancel()
            self._drop_writer()  # here, for a writer cancelled before it ran too
            self.served.close()
            self.watch.cancel()

    async def _read(self, inbox: asyncio.Queue[str | Exception], waiting: set[str]) -> None:
        """Read the link's frames into `inbox`, then what ended it. A heartbeat's deadline runs from
        each frame to the next, whatever the handler does. A superseded link's frame is none of them. So
        nothing here may wait but the reading."""
        try:
            while True:
                message = await transport.recv_text(self.connection)
                if frames.is_superseded(message, link=self.number, attempt=self.attempt):
                    continue
                self._heard()
                if frames.service_type(message) is not None and seam.enabled("service_passes_the_backlog"):
                    self._serve_call(message)
                    continue
                if inbox.qsize() >= INBOX and message in waiting:
                    continue
                waiting.add(message)
                inbox.put_nowait(message)
        except Exception as exc:  # the handler raises it, after the frames already read
            self.watch.cancel()  # the connection is over: no silence is left to find
            if isinstance(exc, Unacceptable):
                self.abort()  # a frame of the run service's that ends the link does so now
            self.lost()  # at once: the handler may be waiting for what the session is to let go of
            inbox.put_nowait(exc)

    def _serve_call(self, message: str) -> None:
        """One text frame of the run service's, to the call it names."""
        try:
            frame = frames.decode_frame(message, sender=frames.CONTROLLER)
            if frame.type == "open":
                self.calls.opened(frame["call"], self.opener(frame))
            else:
                self.calls.take(frame["call"], frame)
        except (codec.CodecError, frames.FrameRefusal, calls.CallError) as exc:
            raise Unacceptable(str(exc)) from None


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
    readers: reading.Readers | None = None,
    keys: Callable[[], Sequence[NodeKey]] = tuple,
    bound: Callable[[], str | None] = lambda: None,
    promote: Callable[[NodeKey | None], bool] = lambda proven: False,
) -> None:
    """Dial the configured controller, pass the opening as `scanner`'s node and identity, say hello
    and serve the link until cancelled. `jitter` draws
    from [0, 1) for each backoff, `context` is what a `wss://` controller is verified with and
    `renewal` is told of each link. `readers` answers the run service's calls of every link.

    `keys` gives the node's keys, the current one first, read at each dial. A dial proves the first of
    them; after each that ends before its welcome the next one takes a turn. None is ever deleted.
    `bound` gives the catalogue the worker is bound to, read at each dial too.
    `promote` is told, at each `welcome`, the key the link proved, and says whether that key has
    now become the current one (``ralphd.dist.worker.keys.promote``).

    It returns only when the controller refuses ``manifest_too_large``."""
    clock = scanner.clock
    delay = jittered(backoff(config["backoff_base"], config["backoff_ceiling"]), jitter)
    deadline = config["heartbeat_deadline"]

    current: SocketLink | None = None
    turn = 0  # the dials in a row that ended before their welcome

    async def dial(attempt: int) -> SocketLink:
        nonlocal current, turn
        if current is not None:
            turn = 0 if current.welcomed else turn + 1
        current = SocketLink(
            clock=clock, deadline=deadline, attempt=attempt, context=context, readers=readers
        )
        if renewal is not None:
            renewal.link = current
        try:
            held, catalogue = keys(), bound()
        except (OSError, UnreadableRecord) as exc:
            raise Unacceptable(f"the node key or the binding cannot be read: {exc}") from None
        await current.open(config["controller_url"])
        await current.authenticate(
            node=scanner.node, identity=scanner.identity, key=held[turn % len(held)] if held else None,
            bound=catalogue,
        )
        return current

    failures = 0
    try:
        while True:
            try:
                link = await greet(scanner, dial, delay=delay)
                linked = session(link.send)
                linked.over = link.over
                link.lost = linked.let_go
                try:
                    welcome = await link.welcome()
                    failures = 0
                    try:
                        if promote(link.proven):
                            print("worker: the candidate key is now the current one", file=sys.stderr, flush=True)
                    except (OSError, UnreadableRecord) as exc:
                        raise Unacceptable(f"the candidate key cannot be made current: {exc}") from None
                    await link.serve(linked.handle, welcome)
                finally:
                    linked.close()
            except _ENDED as exc:
                if (reason := transport.refusal_reason(exc)) == frames.MANIFEST_TOO_LARGE:
                    print(
                        f"worker: error: link refused: {reason}: the records of this installation no longer fit"
                        " one manifest; not dialling again until the worker is restarted, engines run on",
                        file=sys.stderr, flush=True,
                    )
                    return
                elif reason is not None:
                    print(f"worker: link refused: {reason}", file=sys.stderr, flush=True)
                else:
                    print(f"worker: link failed: {exc}", file=sys.stderr, flush=True)
                failures += 1
            if current is not None:
                current.abort()
            await clock.sleep(delay(max(failures, 1)))
    finally:
        if current is not None:
            current.abort()
