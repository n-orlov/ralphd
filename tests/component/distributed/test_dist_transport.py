"""The websocket adapter over loopback (PRD Decisions 3 and 5, requirements A.2 and B.3).

A real `websockets` server and client on 127.0.0.1: compression is not negotiated whichever side
would have offered or accepted it, a binary frame is refused in both directions with the transport
aborted, the library's keepalive and close timeouts are off, and a URL or TLS context the protocol
does not carry is refused. A module that needs `websockets` skips with a reason that names the
`dist` extra when the library is hidden (the skip helper is tested here with the import blocked).
"""

from __future__ import annotations

import asyncio
import ssl
import sys

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from websockets.asyncio.server import serve as raw_serve
from websockets.exceptions import ConnectionClosed

from ralphd.dist.protocol import transport


async def _one_handler_server(handler, *, compression="deflate"):
    """A raw (not adapter) server, so the test controls what the server side would offer."""
    server = await raw_serve(handler, "127.0.0.1", 0, compression=compression)
    port = server.sockets[0].getsockname()[1]
    return server, f"ws://127.0.0.1:{port}"


async def test_compression_is_not_negotiated_even_with_a_server_that_would_accept_it():
    seen: dict = {}

    async def handler(connection):
        seen["offered"] = connection.request.headers.get("Sec-WebSocket-Extensions")
        seen["server_extensions"] = list(connection.protocol.extensions)
        await connection.send("ready")
        await connection.wait_closed()

    server, url = await _one_handler_server(handler, compression="deflate")
    async with server, transport.dial(url) as client:
        assert await transport.recv_text(client) == "ready"
        assert client.response.headers.get("Sec-WebSocket-Extensions") is None
        assert list(client.protocol.extensions) == []
    assert seen["offered"] is None
    assert seen["server_extensions"] == []


async def test_the_adapter_server_does_not_accept_compression_a_client_offers():
    seen: dict = {}

    async def handler(connection):
        seen["extensions"] = list(connection.protocol.extensions)
        await connection.wait_closed()

    from websockets.asyncio.client import connect

    async with transport.listen(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with connect(f"ws://127.0.0.1:{port}", compression="deflate", proxy=None) as client:
            assert client.response.headers.get("Sec-WebSocket-Extensions") is None
            assert list(client.protocol.extensions) == []
    assert seen["extensions"] == []


async def test_a_text_frame_round_trips_unchanged():
    async def handler(connection):
        await transport.send_text(connection, await transport.recv_text(connection))

    async with transport.listen(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with transport.dial(f"ws://127.0.0.1:{port}") as client:
            await transport.send_text(client, '{"type":"hello"}')
            assert await transport.recv_text(client) == '{"type":"hello"}'


async def test_a_worker_receives_a_frame_of_any_size_and_the_controller_a_bounded_one():
    """An assignment carries its payload whole; what a worker sends is bounded."""
    text = "x" * (6 * transport.MAX_FRAME_BYTES)

    async def handler(connection):
        await transport.send_text(connection, text)
        try:
            await transport.recv_text(connection)
        except ConnectionClosed:
            pass

    async with transport.listen(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with transport.dial(f"ws://127.0.0.1:{port}") as client:
            assert await transport.recv_text(client) == text
            await transport.send_text(client, "x" * (transport.MAX_FRAME_BYTES + 1))
            with pytest.raises(ConnectionClosed) as closed:
                await transport.recv_text(client)
            assert closed.value.rcvd is not None and closed.value.rcvd.code == 1009  # message too big


async def test_a_binary_frame_from_the_worker_is_refused_and_the_transport_aborted():
    outcome: asyncio.Future = asyncio.get_running_loop().create_future()

    async def handler(connection):
        try:
            await transport.recv_text(connection)
        except transport.TransportRefusal as refusal:
            outcome.set_result(refusal.reason)
        else:
            outcome.set_result("accepted")

    async with transport.listen(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with transport.dial(f"ws://127.0.0.1:{port}") as client:
            await client.send(b"\x00\x01binary")
            assert await outcome == "binary_frame"
            with pytest.raises(ConnectionClosed):
                await client.recv()


async def test_a_binary_frame_from_the_controller_is_refused_by_the_worker():
    async def handler(connection):
        await connection.send(b"\xff\xfe")
        await connection.wait_closed()

    server, url = await _one_handler_server(handler)
    async with server, transport.dial(url) as client:
        with pytest.raises(transport.TransportRefusal) as caught:
            await transport.recv_text(client)
        assert caught.value.reason == "binary_frame"
        with pytest.raises(ConnectionClosed):
            await client.recv()


async def test_the_librarys_keepalive_and_close_timeouts_are_off():
    async def handler(connection):
        await connection.wait_closed()

    async with transport.listen(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with transport.dial(f"ws://127.0.0.1:{port}") as client:
            assert client.ping_interval is None
            assert client.ping_timeout is None
            assert client.close_timeout is None
        for connection in server.connections:
            assert connection.ping_interval is None
            assert connection.close_timeout is None


@pytest.mark.parametrize("url", ["http://127.0.0.1:1", "ftp://x", "127.0.0.1:80", "ws://", ""])
def test_a_url_that_is_not_ws_or_wss_is_refused(url):
    with pytest.raises(transport.TransportRefusal) as caught:
        transport.dial(url)
    assert caught.value.reason == "bad_url"


def test_a_tls_context_that_verifies_nothing_is_refused_for_wss():
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with pytest.raises(transport.TransportRefusal) as caught:
        transport.dial("wss://controller.example/", ssl=context)
    assert caught.value.reason == "unverified_tls"


def test_a_tls_context_for_a_plain_ws_url_is_refused():
    with pytest.raises(transport.TransportRefusal) as caught:
        transport.dial("ws://controller.example/", ssl=ssl.create_default_context())
    assert caught.value.reason == "unverified_tls"


def test_a_verifying_context_is_accepted_for_wss():
    assert transport.check_context("wss://controller.example/", ssl.create_default_context())


def test_a_module_needing_websockets_skips_naming_the_dist_extra_when_it_is_hidden(monkeypatch):
    monkeypatch.setitem(sys.modules, "websockets", None)  # `import websockets` now raises ImportError
    assert needs.websockets_missing()
    with pytest.raises(pytest.skip.Exception) as caught:
        needs.require_websockets()
    assert "dist" in caught.value.msg
    assert "websockets" in caught.value.msg


def test_websockets_is_not_reported_missing_when_it_imports():
    assert not needs.websockets_missing()
