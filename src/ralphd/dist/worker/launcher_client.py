"""The worker's end of the launcher's Unix socket (PRD P.5, ``ralphd.dist.protocol.launcher_wire``).

Every answer says the wire's version; one that says none, or another, is no answer.

The first request on a connection asks which run root the launcher is on. The two must be the same
directory, by device and inode, holding the marker of this installation [``run_root_binding``];
otherwise the connection is closed with nothing else sent on it. One request is in flight at a time,
and a request that fails closes the connection: the next one connects and checks again.
"""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import Mapping
from typing import Any

from ralphd.dist.protocol import engine_records, launcher_wire, seam


class LauncherMismatch(Exception):
    """The launcher is not on this worker's run root."""


class LauncherClient:
    def __init__(
        self, *, socket_path: str | os.PathLike[str], run_root: str | os.PathLike[str], identity: str
    ) -> None:
        """`identity` is the installation's, which its run-root marker holds."""
        self.socket_path = os.fspath(socket_path)
        self.run_root = os.fspath(run_root)
        self.identity = identity
        self._streams: tuple[asyncio.StreamReader, asyncio.StreamWriter] | None = None
        self._turn = asyncio.Lock()

    async def bind(self) -> None:
        """A new connection to whatever launcher listens now, its run root checked.

        `LauncherMismatch` for another run root; `OSError`, `EOFError` or `CodecError` when the
        launcher cannot say, one of another wire version included.
        """
        async with self._turn:
            self._close()
            await self._connect()

    async def request(self, message: Mapping[str, Any]) -> Any:
        """The launcher's reply to one request, on a connection whose run root is checked."""
        async with self._turn:
            if self._streams is None:
                await self._connect()
            return await self._exchange(message)

    async def query(self, run: str, assignment: str) -> Any:
        return await self.request({"verb": "query", "run": run, "assignment": assignment})

    async def close(self) -> None:
        async with self._turn:
            self._close()

    async def _connect(self) -> None:
        mine = {**engine_records.run_root_place(self.run_root), "marker": self.identity}
        self._streams = await asyncio.open_unix_connection(self.socket_path, limit=sys.maxsize)
        try:
            reply = await self._exchange({"verb": "root", **mine})
            if isinstance(reply, dict) and reply.get("ok") is False:
                if reply.get("reason") in launcher_wire.DIFFERENT_ROOT:
                    raise LauncherMismatch(f"launcher_mismatch: the launcher refused {reply['reason']}")
            theirs = launcher_wire.decode_root_reply(reply)
            if seam.enabled("run_root_binding") and theirs != mine:
                raise LauncherMismatch("launcher_mismatch: the launcher is on another run root")
        except BaseException:
            self._close()
            raise

    async def _exchange(self, message: Mapping[str, Any]) -> Any:
        assert self._streams is not None
        reader, writer = self._streams
        try:
            writer.write(launcher_wire.line_of(message))
            await writer.drain()
            line = await reader.readline()
            if not line.endswith(b"\n"):
                raise EOFError("the launcher ended the connection")
            return launcher_wire.message_of(line)
        except BaseException:  # a reply may still come: nothing else is read from this connection
            self._close()
            raise

    def _close(self) -> None:
        streams, self._streams = self._streams, None
        if streams is not None:
            streams[1].close()
