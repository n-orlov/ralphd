"""The controller's answer to a finite read of a run's history (PRD E.4, E.5): a proxy of one call of
the run service to the worker that holds the run. The controller stores nothing of it.

The read is admitted in one step: the token judged again in a catalogue snapshot that also says which
node has the run and which of its assignments are accepted, and the call opened with nothing awaited
between [``authority_at_commit``]. So a revocation before that answers `401` and no frame is sent.

The catalogue alone says which assignments are accepted, and the call names those: a later one that is
committed and not yet accepted is not read, and a worker that lacks a named one's record answers
`history_incomplete`. With no welcomed link to the run's node the read is `node_unreachable`, whatever the
acceptance; with one and no accepted assignment it is `not_assigned`.

A worker that lacks an iteration's record or log before a later one names it, and the refusal says which.

**A `503` says that the history is unavailable** (E.5) [``history_unavailable_is_said``]: it has the
header ``X-History: unavailable`` and a body with ``"history": "unavailable"``, the reason, the node, the run
and the stale summary. Without a welcomed link, or with one lost before the head, the reason is the refusal
the node stands under when there is one.

The answer's head is sent once the worker's has come, with the exact length it announces. The body is
passed on as the client takes it, a frame's credit free only then. **The last byte, or for an empty
body the whole response, waits for the worker's `end`** [``last_byte_waits_for_end``]: on an `error`, a
lost link or a wrong length the client's connection is dropped without a clean end.

A window of the logs says in its head's headers the size of the stream, where it starts, the cursor after
it and whether it reaches the end. An artifact is answered as an attachment, with its entity tag, and the
one range a request asks for as `206`, unless its `If-Range` names another tag.

**An answer is cut** (B.4, E.2) when the token that asked for it is revoked or expires, looked at again
every `AUTHORITY_EVERY` seconds, and when its client has taken nothing for the download stall time since the
head: the call is disposed of, and the client's connection is dropped without a clean end. Before the
head, an end of the token is answered `401`.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from urllib.parse import quote

from ralphd.dist import admin
from ralphd.dist.controller import assignments, audit, authority, calling, reads
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Ledger, View
from ralphd.dist.protocol import codec, seam
from ralphd.dist.protocol.clock import Timer

# a history read's refusals whose status is not the one of the other writes and reads
STATUS: Mapping[str, int] = {"not_assigned": 404}
# the refusals for want of a link to the node, which the refusal the node stands under takes the place of
ABSENT: frozenset[str] = frozenset({"node_unreachable", calling.LINK_LOST})
# a worker that could not read the file, or one that answered what no finite read is
UNREADABLE = "history_unreadable"
UNSATISFIABLE = "range_not_satisfiable"
AUTHORITY_EVERY = 2.0  # seconds; an answer ends within 5 of its token's end (B.4)
# the reasons a worker, or the call itself, may end a call with before its head
ENDED: frozenset[str] = frozenset(
    {
        "not_found", "not_recorded", "history_incomplete", "bad_cursor", "busy", calling.WORKER_SILENT,
        calling.LINK_LOST, UNSATISFIABLE,
    }
)
_CURSOR = re.compile(r"[A-Za-z0-9_-]{1,1024}\Z")
_ENTITY_TAG = re.compile(r'"[0-9a-f]{32}"\Z')
# one range of bytes: a first and perhaps a last, or a suffix's length
_RANGE = re.compile(r"[Bb][Yy][Tt][Ee][Ss]=[ \t]*(?:([0-9]+)-([0-9]*)|-([0-9]+))[ \t]*\Z")
_FAR = codec.INT_LIMIT - 1  # past any file's end, and the most a frame carries

JSON = b"application/json"
TEXT = b"text/plain; charset=utf-8"
BYTES = b"application/octet-stream"

Send = Callable[[dict[str, Any]], Awaitable[None]]
Receive = Callable[[], Awaitable[Mapping[str, Any]]]


class Read:
    """One admitted-to-be read, which the web server runs as its response: `operation` of the worker for
    the run of `asked.target`, with `arguments` beside the run's."""

    def __init__(
        self,
        controller: Controller,
        ledger: Ledger,
        asked: audit.Request,
        operation: str,
        arguments: Mapping[str, Any],
    ) -> None:
        self.controller = controller
        self.ledger = ledger
        self.asked = asked
        self.operation = operation
        self.arguments = arguments
        self.node: str | None = None  # the run's, once the catalogue has said it
        self.installation: str | None = None  # the machine of that name that holds or held the run

    async def __call__(self, scope: Mapping[str, Any], receive: Receive, send: Send) -> None:
        if self.operation == "artifact":
            self.arguments = {**self.arguments, **_range_asked(scope["headers"])}
        try:
            call = self._admit()
        except admin.Refused as refused:
            await self._refuse(send, refused.reason)
            return
        leaving = asyncio.ensure_future(_leaving(receive, call))
        watch = _Watch(self, call, scope.get("ralphd.abort"))
        try:
            await self._answer(call, watch, send)
        finally:
            watch.stop()
            leaving.cancel()
            call.leave()
            self.controller.clients.leave()

    def _admit(self) -> calling.Call:
        """The call of this read, which holds a client's place and one of its link."""
        run = str(self.asked.target)

        def look(view: View) -> tuple[str, list[str]]:
            authority.still_holds(view, self.asked.principal, now=self.controller.clock.time())
            assignments.require_run(view, run)
            made = view.rows(
                "SELECT assignment_id, installation, delivery, node FROM assignments WHERE run_id = ? ORDER BY epoch",
                (run,),
            )
            if not made:
                raise admin.Refused("not_assigned")
            installation, node = made[-1][1], made[-1][3]
            named = [one for one, held_by, delivery, _ in made if delivery == "accepted" and held_by == installation]
            return node, installation, named

        node, installation, named = self.ledger.read(look)
        self.node, self.installation = node, installation
        link = self.controller.link_to(node, installation)
        if link is None or not link.eligible or link.service is None:
            raise admin.Refused("node_unreachable")
        if not named:
            raise admin.Refused("not_assigned")  # committed, and its acceptance not yet known
        self.controller.clients.enter()
        try:
            return link.service.open(self.operation, {**self.arguments, "run": run, "assignments": named})
        except admin.Refused:
            self.controller.clients.leave()
            raise

    async def _refuse(self, send: Send, reason: str, detail: str = "") -> None:
        await refuse(self.controller, self.ledger, self.asked, self.node, self.installation, send, reason, detail)

    async def _answer(self, call: calling.Call, watch: _Watch, send: Send) -> None:
        """The response of `call`. Returning with it unfinished drops the client's connection."""
        await _until(call, lambda: call.head is not None or call.outcome is not None)
        if watch.ended is not None:
            await self._refuse(send, watch.ended)
            return
        if call.head is None:
            reason, _, detail = str(call.outcome).partition(":")  # `history_incomplete:<iteration>`
            if reason not in ENDED:
                reason = UNREADABLE
            if call.outcome != calling.LEFT:
                await self._refuse(send, reason, detail)
            return
        length = call.head["length"]
        if length is None:  # no finite body is a follower's
            await self._refuse(send, UNREADABLE)
            return
        answer = self._headed(call.head["about"], length)
        if answer is None:
            await self._refuse(send, UNREADABLE)
            return
        status, content, said = answer
        held = seam.enabled("last_byte_waits_for_end")
        if not length:
            if held:
                await _until(call, lambda: call.outcome is not None)
                if watch.ended is not None:
                    await self._refuse(send, watch.ended)
                    return
                if call.outcome != calling.END:  # a head that announces what never comes: no end is clean
                    await send(_start(status, content, 1, said))
                    return
            await watch.send(send, _start(status, content, 0, said))
            await watch.send(send, {"type": "http.response.body", "body": b""})
            return
        await watch.send(send, _start(status, content, length, said))
        sent, last = 0, b""
        while True:
            await _until(call, lambda: bool(call.data) or call.outcome is not None)
            if watch.cut or not call.data:
                break
            body = call.data[0]
            if sent + len(last) + len(body) > length:
                return
            if held and sent + len(body) == length:
                body, last = body[:-1], body[-1:]
            if body:
                await watch.send(send, {"type": "http.response.body", "body": body, "more_body": True})
                sent += len(body)
            call.take()
        if not watch.cut and call.outcome == calling.END and sent + len(last) == length:
            await watch.send(send, {"type": "http.response.body", "body": last})

    def _headed(
        self, about: Mapping[str, Any], length: int
    ) -> tuple[int, bytes, list[tuple[bytes, bytes]]] | None:
        """The status, the content type and the further headers of the answer whose head the worker
        sent; None when that head is none of this operation's."""
        if self.operation == "logs":
            said = _window_headers(about, length)
            return None if said is None else (200, TEXT, said)
        if self.operation == "artifact":
            found = _download_headers(about, length, str(self.arguments["name"]))
            return None if found is None else (found[0], BYTES, found[1])
        return 200, TEXT if "name" in self.arguments else JSON, []


async def refuse(
    controller: Controller, ledger: Ledger, asked: audit.Request, node: str | None, installation: str | None,
    send: Send, reason: str, detail: str = "",
) -> None:
    """Say the refusal of a history request before the head of its answer, of the run of `asked.target`
    on `node`, with what the worker named beside its reason: the iteration whose record is missing, or the
    size that no part of the range asked for lies in. One with the status `503` says too that the history
    is unavailable, and of which node and run."""
    if reason in ABSENT and node is not None:
        reason = ledger.read(lambda view: reads.refusal_of(view, installation)) or reason
    controller.refusals.tally(ledger, asked, reason)
    status = STATUS.get(reason, admin.STATUS[reason])
    named, more = {}, []
    number = int(detail) if detail.isascii() and detail.isdigit() and len(detail) < 19 else None
    if number is not None and reason == "history_incomplete":
        named["iteration"] = number
    if number is not None and reason == UNSATISFIABLE:
        more.append((b"content-range", f"bytes */{number}".encode("ascii")))
    if status == 503 and seam.enabled("history_unavailable_is_said"):
        named |= {
            "history": "unavailable", "node": node, "run": str(asked.target),
            **ledger.read(lambda view: reads.stale(view, node, installation, controller)),
        }
        more.append((b"x-history", b"unavailable"))
    said = codec.canonical_dumps({**admin.refusal(reason), **named, "status": status})
    await send(_start(status, JSON, len(said), more))
    await send({"type": "http.response.body", "body": said})


class _Watch:
    """What cuts the answer of one read: the end of the token that asked, and a client that takes nothing
    of an answer it has the head of."""

    def __init__(self, read: Read, call: calling.Call, abort: Callable[[], None] | None) -> None:
        """`abort` drops the client's connection with what is buffered for it."""
        self.read = read
        self.call = call
        self.abort = abort
        self.clock = read.controller.clock
        self.cut = False
        self.ended: str | None = None  # why the token is no good any more
        self._started = False  # the head is given to the client's socket
        self._authority: Timer | None = None
        self._stall: Timer | None = None
        if read.asked.principal is not None and read.asked.principal.by_token:
            self._look_later()

    async def send(self, send: Send, message: dict[str, Any]) -> None:
        """Give the client's socket `message`. While it takes none of it, the call is lent no more
        credit."""
        if not self._started:
            self._started = True
            self._progress()
        waiting = False

        def blocked() -> None:
            nonlocal waiting
            waiting = True
            self.call.takes(False)

        handle = asyncio.get_running_loop().call_soon(blocked)  # runs only if the send does not return
        try:
            await send(message)
        finally:
            handle.cancel()
            if waiting:
                self.call.takes(True)
        self._progress()

    def stop(self) -> None:
        for timer in (self._authority, self._stall):
            if timer is not None:
                timer.cancel()

    def _progress(self) -> None:
        if self.cut:
            return
        if self._stall is not None:
            self._stall.cancel()
        self._stall = self.clock.call_later(self.read.controller.download_stall, self._cut)

    def _look_later(self) -> None:
        self._authority = self.clock.call_later(AUTHORITY_EVERY, self._look)

    def _look(self) -> None:
        def look(view: View) -> None:
            authority.still_holds(view, self.read.asked.principal, now=self.clock.time())

        try:
            self.read.ledger.read(look)
        except admin.Refused as refused:
            self.ended = refused.reason
            self._cut()
            return
        self._look_later()

    def _cut(self) -> None:
        self.cut = True
        self.stop()
        self.call.leave()  # disposed of, whatever the client still waits for
        if self._started and self.abort is not None:
            self.abort()


def _range_asked(headers: list[tuple[bytes, bytes]]) -> dict[str, Any]:
    """The one range that the request asks for, and its `If-Range`. Nothing of a request with no range or
    several, or one that is no range of bytes: it gets the whole file."""
    ranges = [value.decode("latin-1").strip() for name, value in headers if name == b"range"]
    found = _RANGE.match(ranges[0]) if len(ranges) == 1 else None
    if found is None:
        return {}
    first, last, suffix = (one and (one.lstrip("0") or "0") for one in found.groups())
    if first and last and (len(last), last) < (len(first), first):  # as numbers, however many digits
        return {}
    wanted = [None, _place(suffix)] if suffix else [_place(first), _place(last)]
    asked: dict[str, Any] = {"range": wanted}
    conditions = [value.decode("latin-1").strip() for name, value in headers if name == b"if-range"]
    if conditions:  # a weak tag, a date and two of them are no tag of a file's: the whole file then
        asked["if_range"] = conditions[0] if len(conditions) == 1 and len(conditions[0]) <= 64 else ""
    return asked


def _place(digits: str | None) -> int | None:
    """The number that `digits`, without leading zeros, say, or one past any file's end for a greater one."""
    if not digits:
        return None
    return min(int(digits), _FAR) if len(digits) <= len(str(_FAR)) else _FAR


def _download_headers(
    about: Mapping[str, Any], length: int, name: str
) -> tuple[int, list[tuple[bytes, bytes]]] | None:
    """The status and headers of the download of the artifact `name` whose head the worker sent; None for
    what is none."""
    tag, size, start, partial = (about.get(one) for one in ("etag", "size", "start", "partial"))
    if type(tag) is not str or not _ENTITY_TAG.match(tag) or type(size) is not int or type(start) is not int:
        return None
    if type(partial) is not bool or not 0 <= start <= size - length:
        return None
    if partial and not length or not partial and (start or length != size):
        return None
    headers = [
        (b"accept-ranges", b"bytes"),
        (b"etag", tag.encode("ascii")),
        (b"content-disposition", _attachment(name.rsplit("/", 1)[-1])),
    ]
    if partial:
        headers.append((b"content-range", f"bytes {start}-{start + length - 1}/{size}".encode("ascii")))
    return 206 if partial else 200, headers


def _attachment(name: str) -> bytes:
    """``Content-Disposition`` of a download named `name`: the name percent-encoded, and beside it, for a
    client that reads no other, one of the printable ASCII characters that need no escape."""
    plain = "".join(one if " " <= one <= "~" and one not in '"\\%' else "_" for one in name)
    said = f"attachment; filename=\"{plain}\"; filename*=UTF-8''{quote(name, safe='')}"
    return said.encode("ascii")


def _window_headers(about: Mapping[str, Any], length: int) -> list[tuple[bytes, bytes]] | None:
    """The headers that say what window of the logs the worker's head announces; None for what is none."""
    size, start, after, end = (about.get(name) for name in ("size", "start", "next", "end"))
    if type(size) is not int or type(start) is not int or not 0 <= start <= size - length:
        return None
    if type(after) is not str or not _CURSOR.match(after) or type(end) is not bool:
        return None
    return [
        (b"x-log-size", str(size).encode("ascii")),
        (b"x-log-start", str(start).encode("ascii")),
        (b"x-log-next", after.encode("ascii")),
        (b"x-log-eof", b"1" if end else b"0"),
    ]


def _start(
    status: int, content: bytes, length: int, more: list[tuple[bytes, bytes]] | None = None
) -> dict[str, Any]:
    headers = [
        (b"content-type", content),
        (b"content-length", str(length).encode("ascii")),
        (b"x-content-type-options", b"nosniff"),
        *(more or []),
    ]
    return {"type": "http.response.start", "status": status, "headers": headers}


async def _until(call: calling.Call, there: Callable[[], bool]) -> None:
    """Return once `there` holds of what `call` has for its client."""
    while True:
        call.changed.clear()
        if there():
            return
        await call.changed.wait()


async def _leaving(receive: Receive, call: calling.Call) -> None:
    """Give the call up once the client is gone."""
    while (await receive())["type"] != "http.disconnect":
        pass
    call.leave()
