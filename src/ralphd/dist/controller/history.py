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

The answer's head is sent once the worker's has come, with the exact length it announces. The body is
passed on as the client takes it, a frame's credit free only then. **The last byte, or for an empty
body the whole response, waits for the worker's `end`** [``last_byte_waits_for_end``]: on an `error`, a
lost link or a wrong length the client's connection is dropped without a clean end.

A window of the logs says in its head's headers the size of the stream, where it starts, the cursor after
it and whether it reaches the end.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from ralphd.dist import admin
from ralphd.dist.controller import assignments, audit, authority, calling
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Ledger, View
from ralphd.dist.protocol import codec, seam

# a history read's refusals whose status is not the one of the other writes and reads
STATUS: Mapping[str, int] = {"not_assigned": 404}
# a worker that could not read the file, or one that answered what no finite read is
UNREADABLE = "history_unreadable"
# the reasons a worker, or the call itself, may end a call with before its head
ENDED: frozenset[str] = frozenset(
    {
        "not_found", "not_recorded", "history_incomplete", "bad_cursor", "busy", calling.WORKER_SILENT,
        calling.LINK_LOST,
    }
)
_CURSOR = re.compile(r"[A-Za-z0-9_-]{1,1024}\Z")

JSON = b"application/json"
TEXT = b"text/plain; charset=utf-8"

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

    async def __call__(self, scope: Mapping[str, Any], receive: Receive, send: Send) -> None:
        try:
            call = self._admit()
        except admin.Refused as refused:
            await self._refuse(send, refused.reason)
            return
        leaving = asyncio.ensure_future(_leaving(receive, call))
        try:
            await self._answer(call, send)
        finally:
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
                "SELECT assignment_id, node, delivery FROM assignments WHERE run_id = ? ORDER BY epoch", (run,)
            )
            if not made:
                raise admin.Refused("not_assigned")
            node = made[-1][1]
            return node, [one for one, held_by, delivery in made if delivery == "accepted" and held_by == node]

        node, named = self.ledger.read(look)
        link = self.controller.links.get(node)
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

    async def _answer(self, call: calling.Call, send: Send) -> None:
        """The response of `call`. Returning with it unfinished drops the client's connection."""
        await _until(call, lambda: call.head is not None or call.outcome is not None)
        if call.head is None:
            reason, _, missing = str(call.outcome).partition(":")  # `history_incomplete:<iteration>`
            if reason not in ENDED:
                reason = UNREADABLE
            if call.outcome != calling.LEFT:
                await self._refuse(send, reason, missing)
            return
        length = call.head["length"]
        if length is None:  # no finite body is a follower's
            await self._refuse(send, UNREADABLE)
            return
        content = TEXT if "name" in self.arguments or self.operation == "logs" else JSON
        said: list[tuple[bytes, bytes]] | None = []
        if self.operation == "logs":
            said = _window_headers(call.head["about"], length)
            if said is None:
                await self._refuse(send, UNREADABLE)
                return
        held = seam.enabled("last_byte_waits_for_end")
        if not length:
            if held:
                await _until(call, lambda: call.outcome is not None)
                if call.outcome != calling.END:  # a head that announces what never comes: no end is clean
                    await send(_start(200, content, 1, said))
                    return
            await send(_start(200, content, 0, said))
            await send({"type": "http.response.body", "body": b""})
            return
        await send(_start(200, content, length, said))
        sent, last = 0, b""
        while True:
            await _until(call, lambda: bool(call.data) or call.outcome is not None)
            if not call.data:
                break
            body = call.data[0]
            if sent + len(last) + len(body) > length:
                return
            if held and sent + len(body) == length:
                body, last = body[:-1], body[-1:]
            if body:
                await send({"type": "http.response.body", "body": body, "more_body": True})
                sent += len(body)
            call.take()
        if call.outcome == calling.END and sent + len(last) == length:
            await send({"type": "http.response.body", "body": last})

    async def _refuse(self, send: Send, reason: str, missing: str = "") -> None:
        """Say the refusal, with the iteration whose record is `missing` when the worker named one."""
        self.controller.refusals.tally(self.ledger, self.asked, reason)
        status = STATUS.get(reason, admin.STATUS[reason])
        named = {}
        if reason == "history_incomplete" and missing.isascii() and missing.isdigit() and len(missing) < 10:
            named["iteration"] = int(missing)
        said = codec.canonical_dumps({**admin.refusal(reason), **named, "status": status})
        await send(_start(status, JSON, len(said)))
        await send({"type": "http.response.body", "body": said})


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
