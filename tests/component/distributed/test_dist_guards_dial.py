"""The witness of ``no_plaintext_off_loopback``: the adapter's real dial, against a listener that
keeps every byte sent to it.

Three URLs lead to that listener and none of them may send it one: an address that is no loopback
literal (``0.0.0.0``, which Linux connects to this host), a name that resolves to loopback and is not
``localhost``, and ``localhost`` where the address connected to is not loopback (the socket is made to
report one of the documentation range). Each is dialled twice, as a link is redialled.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import transport
from ralphd.testing.distfake import nominated
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

NAME = "controller.example"
AWAY = "192.0.2.1"  # of the documentation range: no host of this one
_MARK = b"mark"


class Probe:
    """A TCP listener that keeps what each connection sends first and then closes it, after `reply`
    when something was sent."""

    def __init__(self, reply: bytes) -> None:
        self.reply = reply
        self.port = 0
        self.host = ""
        self._accepted = 0
        self._sent: list[bytes] = []

    @classmethod
    @contextlib.asynccontextmanager
    async def listening(cls, host: str = "127.0.0.1", port: int = 0, reply: bytes = b""):
        probe = cls(reply)
        async with await asyncio.start_server(probe._take, host, port) as server:
            probe.host, probe.port = host, server.sockets[0].getsockname()[1]
            yield probe

    async def _take(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._accepted += 1
        try:
            sent = await reader.read(65536)
        except ConnectionError:
            sent = b""
        if sent and sent != _MARK and self.reply:
            writer.write(self.reply)
        self._sent.append(sent)
        writer.close()

    async def received(self) -> list[bytes]:
        """What each connection made so far sent. A connection of its own, taken after them all, says
        that every earlier one has been accepted."""
        before = self._sent.count(_MARK)
        reader, writer = await asyncio.open_connection(self.host, self.port)
        writer.write(_MARK)
        await reader.read()
        writer.close()
        await wait_for_event_async(
            lambda: (self._sent.count(_MARK) > before and len(self._sent) == self._accepted) or None,
            what="every connection to the probe to be read",
        )
        return [sent for sent in self._sent if sent != _MARK]


def resolve_to_loopback(patch: pytest.MonkeyPatch, *names: str) -> None:
    """Have each of `names` resolve to 127.0.0.1."""
    real = socket.getaddrinfo

    def getaddrinfo(host, port, *args, **kwargs):
        return real("127.0.0.1" if host in names else host, port, *args, **kwargs)

    patch.setattr(socket, "getaddrinfo", getaddrinfo)


def connected_away(patch: pytest.MonkeyPatch, port: int) -> None:
    """Have a socket connected to `port` report that the address it is connected to is `AWAY`."""
    real = socket.socket.getpeername

    def getpeername(self):
        peer = real(self)
        return (AWAY, *peer[1:]) if isinstance(peer, tuple) and peer[1] == port else peer

    patch.setattr(socket.socket, "getpeername", getpeername, raising=False)


async def dialled(url: str) -> str:
    """What one dial of `url` comes to: the refusal's reason, what else failed, or ``connected``."""
    try:
        with nominated.transition():
            dial = transport.dial(url, open_timeout=wait_bound())
        async with dial:
            return "connected"
    except transport.TransportRefusal as refusal:
        return refusal.reason
    except transport.LINK_ERRORS as error:
        return type(error).__name__


@pytest.mark.parametrize("variant", ["every_way_off_loopback"])
async def test_guard_no_plaintext_off_loopback(variant: str) -> None:
    """Refusal: a plain `ws://` dial that leads anywhere but to loopback."""
    async with Probe.listening() as probe:
        with pytest.MonkeyPatch.context() as patch:
            resolve_to_loopback(patch, NAME, "localhost")
            connected_away(patch, probe.port)
            reasons = [
                await dialled(f"ws://{host}:{probe.port}/ws/worker")
                for host in ("0.0.0.0", NAME, "localhost")
                for _ in ("the first dial", "the one after it")
            ]
        sent = b"".join(await probe.received())

    assert (sent, reasons) == (b"", ["plaintext_off_loopback"] * 6), (
        "refusal: a plain ws:// dial off loopback sent bytes or was not refused plaintext_off_loopback"
    )
