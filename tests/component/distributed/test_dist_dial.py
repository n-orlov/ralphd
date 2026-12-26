"""What the worker's transport does on a dial (PRD Decision 8): nothing in clear off loopback, on the
worker's first dial and on every later one, no redirect followed and no proxy of the environment.
What a `wss://` dial verifies is in `test_dist_tls.py`.
"""

from __future__ import annotations

import asyncio
import functools

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from websockets.exceptions import InvalidStatus
from websockets.proxy import get_proxy
from websockets.uri import parse_uri

from ralphd.dist.controller import links
from ralphd.dist.protocol import loopback, transport
from ralphd.testing.distfake.relay import own_host
from tests.component.distributed.test_dist_guards_dial import (
    NAME,
    Probe,
    connected_away,
    dialled,
    resolve_to_loopback,
)
from tests.component.distributed.test_dist_worker_start import (  # noqa: F401 - fixtures
    Admitting,
    Node,
    controller,
    node,
)
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

REFUSED = "worker: link failed: plaintext_off_loopback: "


class Said:
    """What the worker has printed."""

    def __init__(self, capsys) -> None:
        self.capsys = capsys
        self.text = ""

    async def times(self, line: str, count: int) -> None:
        def reached() -> bool | None:
            self.text += self.capsys.readouterr().err
            return self.text.count(line) >= count or None

        await wait_for_event_async(reached, what=f"{count} of {line!r}")


@pytest.mark.parametrize("literal", ["127.0.0.1", "127.255.0.9", "::1"])
def test_a_loopback_literal(literal: str) -> None:
    assert loopback.is_loopback_literal(literal)


@pytest.mark.parametrize(
    "host",
    ["0.0.0.0", "::", "10.0.0.1", "192.0.2.1", "128.0.0.1", "::ffff:192.0.2.1", "fe80::1", "127.1",
     "localhost", "localhost.", NAME, ""],
)
def test_what_is_no_loopback_literal(host: str) -> None:
    assert not loopback.is_loopback_literal(host)


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "LocalHost"])
async def test_a_plain_dial_on_loopback_connects(host: str) -> None:
    async with transport.listen(lambda connection: connection.wait_closed(), "127.0.0.1", 0) as server:
        assert await dialled(f"ws://{host}:{server.sockets[0].getsockname()[1]}") == "connected"


@pytest.mark.parametrize("target", ["literal", "name", "localhost"])
async def test_a_worker_sends_nothing_off_loopback_on_its_first_dial_or_the_next(
    node, capsys, monkeypatch, target: str
) -> None:
    host = {"literal": "0.0.0.0", "name": NAME, "localhost": "localhost"}[target]
    said = Said(capsys)
    async with node.launching(), Probe.listening() as probe:
        resolve_to_loopback(monkeypatch, NAME, "localhost")
        if target == "localhost":
            connected_away(monkeypatch, probe.port)
        async with node.running(f"ws://{host}:{probe.port}"):
            for dial in (1, 2, 3):
                await said.times(REFUSED, dial)
                node.clock.advance(await node.backoff())
        sent = await probe.received()

    assert b"".join(sent) == b""
    # `localhost` is connected before what it leads to is known, and the others not at all
    assert bool(sent) == (target == "localhost")


async def test_a_reconnect_that_leads_off_loopback_sends_nothing(node, controller, capsys, monkeypatch) -> None:
    """The same URL, `ws://localhost`: welcomed on loopback, and then led elsewhere."""
    handler = functools.partial(links.serve_link, controller.controller, controller.ledger, wait_bound())
    said = Said(capsys)
    async with node.launching():
        server = await transport.listen(handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        resolve_to_loopback(monkeypatch, "localhost")
        async with node.running(f"ws://localhost:{port}"):
            await controller.welcomed()
            connected_away(monkeypatch, port)
            server.close()
            await server.wait_closed()
            async with Probe.listening(port=port) as probe:
                for dial in (1, 2):
                    node.clock.advance(await node.backoff())
                    await said.times(REFUSED, dial)
                sent = await probe.received()

    assert sent and b"".join(sent) == b""
    assert len(controller.hellos) == 1


def moved(status: int, location: str) -> bytes:
    head = f"HTTP/1.1 {status} Moved\r\nLocation: {location}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
    return head.encode("ascii")


@pytest.mark.parametrize("where", ["same-server", "same-host", "another-host"])
@pytest.mark.parametrize("status", [301, 302, 307, 308])
async def test_a_redirect_is_not_followed(status: int, where: str) -> None:
    host = own_host()
    async with Probe.listening(host) as redirecting:
        async with Probe.listening(host if where != "another-host" else "127.0.0.1") as target:
            location = "/ws/elsewhere" if where == "same-server" else f"ws://{target.host}:{target.port}/ws/worker"
            redirecting.reply = moved(status, location)

            with pytest.raises(InvalidStatus) as refused:
                async with transport.dial(f"ws://{host}:{redirecting.port}/ws/worker", open_timeout=wait_bound()):
                    pass

            assert refused.value.response.status_code == status
            assert len(await redirecting.received()) == 1
            assert await target.received() == []


PROXY_VARIABLES = ("http_proxy", "https_proxy", "ws_proxy", "wss_proxy", "all_proxy")


@pytest.mark.parametrize("scheme", ["ws", "wss"])
async def test_the_proxies_of_the_environment_are_ignored(monkeypatch, scheme: str) -> None:
    async with Probe.listening() as proxy:
        for name in PROXY_VARIABLES:
            monkeypatch.setenv(name, f"http://127.0.0.1:{proxy.port}")
            monkeypatch.setenv(name.upper(), f"http://127.0.0.1:{proxy.port}")
        for name in ("no_proxy", "NO_PROXY"):
            monkeypatch.delenv(name, raising=False)
        async with transport.listen(lambda connection: connection.wait_closed(), own_host(), 0) as server:
            url = f"{scheme}://{own_host()}:{server.sockets[0].getsockname()[1]}"
            assert get_proxy(parse_uri(url)) is not None  # the library would have taken one

            # the listener speaks no TLS, so the `wss://` dial fails at the listener, not at a proxy
            came_to = await asyncio.wait_for(dialled(url), wait_bound())

        assert (came_to == "connected") == (scheme == "ws")
        assert await proxy.received() == []
