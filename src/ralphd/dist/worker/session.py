"""The frames of one link from the controller (PRD P.2 line 2, P.4).

The first is the `welcome`: the worker writes its catalogue id and generation durably before it
applies or answers anything [``welcome_binding``], and one bound to another catalogue ends the link
[``welcome_catalogue_check``]. An `assignment` or `resend` is then handled in this order: the ``pending`` record,
durable; ``accepted``; launch authority, and with it the launcher's start
(``ralphd.dist.worker.launch``). Frames of the types nothing here handles yet are read and let go.

A frame that does not decode, comes before the welcome, is not for this installation or cannot be
recorded is `Unacceptable`: it changes no record and ends the link.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from ralphd.dist.protocol import codec, frames, manifest, seam
from ralphd.dist.protocol.durable import UnreadableRecord
from ralphd.dist.worker.launch import Launches
from ralphd.dist.worker.records import RecordConflict, ScanFailed, WorkerRecords


class Unacceptable(Exception):
    """A frame the worker does not act on; the link it came over ends."""


class Session:
    def __init__(
        self,
        *,
        store: WorkerRecords,
        launches: Launches,
        send: Callable[[str], Awaitable[None]],
        node: str,
        identity: str,
    ) -> None:
        """One link's, `send` writing to it; `node` and `identity` are this installation's."""
        self.store = store
        self.launches = launches
        self.send = send
        self.node = node
        self.identity = identity
        self._link: tuple[int, int] | None = None  # link id and attempt, of the welcome
        self._catalogue: str | None = None  # the welcome's
        self._number = 0  # of the last numbered frame sent
        self._reported: set[int] = set()  # the evidence entries sent on this link

    async def handle(self, message: str) -> None:
        try:
            frame = frames.decode_frame(message, sender=frames.CONTROLLER)
            if frame.type == "welcome":
                await self._welcome(frame)
                return
            if self._link is None:
                raise Unacceptable(f"a {frame.type} frame before the welcome")
            if (frame.link, frame.attempt) != self._link:
                return  # of another link: dropped
            if frame.type in ("assignment", "resend"):
                await self._assigned(frame)
        except (codec.CodecError, frames.FrameRefusal, RecordConflict, ScanFailed, UnreadableRecord) as exc:
            # an unreadable record is left as it is: the next scan meets it and fails
            raise Unacceptable(str(exc)) from None

    async def report(self, entry: Mapping[str, Any]) -> None:
        """Send one logged evidence entry on this link, once; nothing before the welcome."""
        if self._link is None or entry["id"] in self._reported:
            return
        self._reported.add(entry["id"])
        await self._send_numbered("evidence", **{name: entry[name] for name in ("id", "kind", "body")})

    async def _send_numbered(self, frame_type: str, **fields: Any) -> None:
        """The next numbered frame of this welcomed link; its number is taken as it is handed over."""
        assert self._link is not None
        link, attempt = self._link
        self._number += 1
        message = frames.encode_frame(frame_type, link=link, attempt=attempt, number=self._number, **fields)
        await self.send(message.decode("utf-8"))

    async def _welcome(self, frame: frames.Frame) -> None:
        if self._link is not None:
            raise Unacceptable("a second welcome")
        catalogue = frame["catalogue"]
        bound = self.store.binding()["catalogue"]
        if bound not in (None, catalogue):
            if seam.enabled("welcome_catalogue_check"):
                raise Unacceptable(f"catalogue_mismatch: bound to {bound}, welcomed by {catalogue}")
        elif seam.enabled("welcome_binding"):
            await self.store.bind(catalogue, frame["generation"])
        self._catalogue = catalogue
        self._link = (frame.link, frame.attempt)

    async def _assigned(self, frame: frames.Frame) -> None:
        if (frame["node"], frame["installation"]) != (self.node, self.identity):
            raise Unacceptable(f"assignment {frame['assignment']} is another installation's")
        if frame["catalogue"] != self._catalogue:  # the bound one, since the welcome
            raise Unacceptable(f"assignment {frame['assignment']} is of another catalogue")
        if manifest.record_digest(frame["payload"].encode("utf-8"), frame["sha256"]) != frame["sha256"]:
            raise Unacceptable(f"the payload of assignment {frame['assignment']} does not match its digest")
        await self.store.accept(frame.fields)
        await self._send_numbered("accepted", **{name: frame[name] for name in ("run", "epoch", "assignment")})
        self.launches.grant(frame["assignment"])
