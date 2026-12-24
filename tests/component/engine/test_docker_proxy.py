"""The docker proxy's framing, paths and tunnels (PRD A.1), on an in-process fake daemon.

The proxy and the daemon run on threads of this process, on unix sockets. Nothing here talks to a
docker daemon, and nothing sleeps: an order is shown with an event one side sets and the other waits
for.
"""

from __future__ import annotations

import ast
import hashlib
import shutil
import socket
import sys
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path

import pytest

from ralphd import docker_proxy
from tests import tier_layers
from tests.event_wait import scaled

REPO = Path(__file__).resolve().parents[3]
BOUND_S = 30.0


# --- the two ends --------------------------------------------------------------------------------

class Stream:
    """One end of a connection, read by lines, by counts and to the end."""

    def __init__(self, sock: socket.socket):
        sock.settimeout(scaled(BOUND_S))
        self.sock = sock
        self.buffer = b""

    def send(self, data: bytes) -> None:
        self.sock.sendall(data)

    def _more(self) -> bool:
        data = self.sock.recv(65536)
        self.buffer += data
        return bool(data)

    def until(self, mark: bytes) -> bytes:
        """Everything through the next ``mark``."""
        while mark not in self.buffer:
            assert self._more(), f"the stream ended before {mark!r}: {self.buffer[-200:]!r}"
        head, _, self.buffer = self.buffer.partition(mark)
        return head + mark

    def exactly(self, count: int) -> bytes:
        while len(self.buffer) < count:
            assert self._more(), f"the stream ended {count - len(self.buffer)} bytes short"
        data, self.buffer = self.buffer[:count], self.buffer[count:]
        return data

    def to_end(self) -> bytes:
        while self._more():
            pass
        data, self.buffer = self.buffer, b""
        return data

    def half_close(self) -> None:
        self.sock.shutdown(socket.SHUT_WR)

    def message(self) -> tuple[bytes, bytes]:
        """One request or response, ``(head, body)``, the body as it was framed."""
        head = self.until(b"\r\n\r\n")
        headers = dict(line.lower().split(b": ", 1) for line in head.split(b"\r\n")[1:-2])
        if headers.get(b"transfer-encoding") == b"chunked":
            body = b""
            while True:
                line = self.until(b"\r\n")
                size = int(line.split(b";")[0], 16)
                body += line
                if not size:
                    while (line := self.until(b"\r\n")) != b"\r\n":
                        body += line
                    return head, body + line
                body += self.exactly(size + 2)
        return head, self.exactly(int(headers.get(b"content-length", 0)))


def response(body: bytes = b"ok", status: str = "200 OK", extra: str = "") -> bytes:
    return f"HTTP/1.1 {status}\r\nContent-Length: {len(body)}\r\n{extra}\r\n".encode() + body


class FakeDaemon:
    """Accepts on a unix socket; ``handle`` answers each connection. The default one reads a whole
    request, records it and answers 200."""

    def __init__(self, path: str):
        self.requests: list[bytes] = []  # head and framed body, byte for byte
        self.connections = 0
        self.errors: list[BaseException] = []
        self.handle: Callable[[Stream], None] = self.answer
        self._threads: list[threading.Thread] = []
        self._socks: list[socket.socket] = []
        self._listener = socket.socket(socket.AF_UNIX)
        self._listener.bind(path)
        self._listener.listen(16)
        self._acceptor = threading.Thread(target=self._accept, daemon=True)
        self._acceptor.start()

    def answer(self, stream: Stream, reply: bytes | None = None) -> None:
        head, body = stream.message()
        self.requests.append(head + body)
        stream.send(response() if reply is None else reply)

    def _accept(self) -> None:
        while True:
            try:
                conn, _ = self._listener.accept()
            except OSError:
                return
            self.connections += 1
            self._socks.append(conn)
            thread = threading.Thread(target=self._run, args=(conn,), daemon=True)
            self._threads.append(thread)
            thread.start()

    def _run(self, conn: socket.socket) -> None:
        try:
            self.handle(Stream(conn))
        except BaseException as exc:  # reported by the fixture
            self.errors.append(exc)
        finally:
            conn.close()

    def close(self) -> None:
        self._listener.shutdown(socket.SHUT_RDWR)
        self._listener.close()
        self._acceptor.join()
        for thread in self._threads:
            thread.join(scaled(BOUND_S))
            assert not thread.is_alive(), "a daemon handler is still running"


class Rig:
    def __init__(self, where: str):
        self.daemon = FakeDaemon(f"{where}/daemon.sock")
        self.path = f"{where}/proxy.sock"
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(self.path)
        self.listener.listen(16)
        self.proxy = docker_proxy.Proxy(self.listener, f"{where}/daemon.sock")
        self.server = threading.Thread(target=self.proxy.serve_forever, daemon=True)
        self.server.start()
        self.clients: list[socket.socket] = []

    def client(self) -> Stream:
        sock = socket.socket(socket.AF_UNIX)
        sock.connect(self.path)
        self.clients.append(sock)
        return Stream(sock)

    def close(self) -> None:
        for sock in self.clients:
            sock.close()
        self.proxy.close()
        self.server.join(scaled(BOUND_S))
        assert not self.server.is_alive()
        self.listener.close()
        self.daemon.close()


@pytest.fixture
def rig():
    where = tempfile.mkdtemp(prefix="dp-")  # a unix socket's path is short
    rig = Rig(where)
    try:
        yield rig
        rig.close()
        assert rig.daemon.errors == []
    finally:
        shutil.rmtree(where, ignore_errors=True)


def refused(stream: Stream, status: bytes = b"400 Bad Request") -> bytes:
    """The proxy's own refusal, after which the connection is closed."""
    head, body = stream.message()
    assert head.startswith(b"HTTP/1.1 " + status + b"\r\n"), head
    assert b"Connection: close" in head
    assert stream.to_end() == b""
    return body


def get(path: str, extra: str = "") -> bytes:
    return f"GET {path} HTTP/1.1\r\nHost: docker\r\n{extra}\r\n".encode()


# --- the module itself ---------------------------------------------------------------------------

def test_the_module_imports_the_standard_library_only():
    tree = ast.parse(Path(docker_proxy.__file__).read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "a relative import reaches into ralphd"
            names.add(node.module)
    assert "socket" in names
    assert {name.split(".")[0] for name in names} - set(sys.stdlib_module_names) == set()


def test_the_area_table_places_the_module():
    table = tier_layers.load_area_table(REPO)
    assert table["src/ralphd/docker_proxy.py"] == "engine"


# --- framing -------------------------------------------------------------------------------------

def test_the_second_request_of_a_kept_alive_connection_is_parsed_too(rig):
    client = rig.client()
    first, second = get("/v1.44/_ping"), get("/v1.44/info")
    for request in (first, second):
        client.send(request)
        assert client.message() == (response()[:-2], b"ok")
    assert rig.daemon.requests == [first, second]

    client.send(b"POST /containers/cre%61te HTTP/1.1\r\nContent-Length: 0\r\n\r\n")
    refused(client)
    assert rig.daemon.requests == [first, second]


def test_pipelined_requests_are_parsed_one_by_one(rig):
    client = rig.client()
    client.send(get("/_ping") + get("http://d/containers/create"))
    assert client.message()[1] == b"ok"
    refused(client)
    assert rig.daemon.requests == [get("/_ping")]


@pytest.mark.parametrize("framing", ["content-length", "chunked"])
def test_a_body_and_a_chunked_answer_pass_byte_for_byte(rig, framing):
    body = b"hello world"
    if framing == "chunked":
        sent = b"POST /build HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n" \
               b"5;ext=1\r\nhello\r\n6\r\n world\r\n0\r\nX-Trailer: t\r\n\r\n"
    else:
        sent = b"POST /build HTTP/1.1\r\nContent-Length: 11\r\n\r\n" + body
    answer = (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
              b"3\r\none\r\n3\r\ntwo\r\n0\r\n\r\n")
    rig.daemon.handle = lambda stream: rig.daemon.answer(stream, answer)
    client = rig.client()
    for _ in range(2):  # and the connection is still in step afterwards
        client.send(sent)
        assert client.exactly(len(answer)) == answer
    assert rig.daemon.requests == [sent, sent]


@pytest.mark.parametrize("headers", [
    "Content-Length: 4\r\nTransfer-Encoding: chunked\r\n",
    "Content-Length: 4\r\nContent-Length: 5\r\n",
    "Content-Length: 4, 5\r\n",
    "content-length: 4\r\nCONTENT-LENGTH: 40\r\n",
    "Content-Length: +4\r\n",
    "Transfer-Encoding: gzip, chunked\r\n",
    "Transfer-Encoding: chunked\r\nTransfer-Encoding: chunked\r\n",
    "X-A: 1\nTransfer-Encoding: chunked\r\n",
    "Transfer-Encoding : chunked\r\n",
    "X-A: 1\r\n folded\r\n",
], ids=["both", "two-lengths", "a-list", "other-case", "signed", "coding", "chunked-twice",
        "bare-lf", "space-before-colon", "folded"])
def test_a_request_two_readers_could_split_is_refused_and_the_connection_closed(rig, headers):
    client = rig.client()
    client.send(f"POST /build HTTP/1.1\r\n{headers}\r\nabcd".encode())
    refused(client)
    assert (rig.daemon.connections, rig.daemon.requests) == (0, [])


def test_a_transfer_encoding_in_an_http_1_0_request_is_refused(rig):
    client = rig.client()
    client.send(b"POST /build HTTP/1.0\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n")
    refused(client)
    assert rig.daemon.connections == 0


@pytest.mark.parametrize("body", [b"zz\r\n", b"2\r\nabc\r\n", b"2\nab\r\n"],
                         ids=["size", "longer-than-its-size", "bare-lf"])
def test_a_malformed_chunked_body_ends_the_request_with_a_400(rig, body):
    def handle(stream):
        stream.until(b"\r\n\r\n")
        stream.to_end()  # the proxy ends the request it cannot pass on

    rig.daemon.handle = handle
    client = rig.client()
    client.send(b"POST /build HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n" + body)
    refused(client)


@pytest.mark.parametrize("framing", ["content-length", "chunked"])
def test_a_large_upload_on_another_route_is_streamed(rig, framing):
    """Over the 16 MiB a create body is held to: its first bytes are at the daemon while the client
    still has the rest to send."""
    first, rest = b"a" * 65536, b"b" * (17 * 1024 * 1024)
    if framing == "chunked":
        head = b"PUT /containers/x/archive HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n"
        early = b"%x\r\n%s\r\n" % (len(first), first)
        late = b"%x\r\n%s\r\n0\r\n\r\n" % (len(rest), rest)
    else:
        head = (b"PUT /containers/x/archive HTTP/1.1\r\nContent-Length: %d\r\n\r\n"
                % (len(first) + len(rest)))
        early, late = first, rest
    early_at_daemon = threading.Event()
    received = []

    def handle(stream):
        assert stream.until(b"\r\n\r\n") == head
        digest = hashlib.sha256(stream.exactly(len(early)))
        early_at_daemon.set()
        digest.update(stream.exactly(len(late)))
        received.append(digest.hexdigest())
        stream.send(response())

    rig.daemon.handle = handle
    client = rig.client()
    client.send(head + early)
    assert early_at_daemon.wait(scaled(BOUND_S)), "the first bytes were held back"
    client.send(late)
    assert client.message()[1] == b"ok"
    assert received == [hashlib.sha256(early + late).hexdigest()]


def test_a_streamed_answer_arrives_as_the_daemon_writes_it(rig):
    seen = threading.Event()

    def handle(stream):
        stream.message()
        stream.send(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n3\r\none\r\n")
        assert seen.wait(scaled(BOUND_S))
        stream.send(b"0\r\n\r\n")

    rig.daemon.handle = handle
    client = rig.client()
    client.send(get("/events"))
    client.until(b"3\r\none\r\n")
    seen.set()
    assert client.until(b"0\r\n\r\n") == b"0\r\n\r\n"


def test_a_client_that_goes_away_from_a_quiet_stream_is_seen_by_the_daemon(rig):
    gone = threading.Event()

    def handle(stream):
        stream.message()
        stream.send(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
        assert stream.to_end() == b""
        gone.set()

    rig.daemon.handle = handle
    client = rig.client()
    client.send(get("/events"))
    client.until(b"\r\n\r\n")
    client.sock.close()
    assert gone.wait(scaled(BOUND_S))


def test_an_answer_that_ends_with_the_connection_closes_the_clients(rig):
    rig.daemon.handle = lambda stream: (stream.message(), stream.send(b"HTTP/1.1 200 OK\r\n\r\nall"))
    client = rig.client()
    client.send(get("/containers/x/logs"))
    assert client.to_end() == b"HTTP/1.1 200 OK\r\n\r\nall"


@pytest.mark.parametrize("request_line", ["HEAD /_ping HTTP/1.1", "POST /containers/x/stop HTTP/1.1"])
def test_an_answer_without_a_body_keeps_the_connection(rig, request_line):
    status = "200 OK" if request_line.startswith("HEAD") else "204 No Content"
    answer = f"HTTP/1.1 {status}\r\nContent-Length: 2\r\n\r\n".encode()
    rig.daemon.handle = lambda stream: rig.daemon.answer(stream, answer)
    client = rig.client()
    for _ in range(2):
        client.send(f"{request_line}\r\n\r\n".encode())
        assert client.exactly(len(answer)) == answer
    assert len(rig.daemon.requests) == 2


def test_the_daemons_100_continue_reaches_a_client_that_waits_for_it(rig):
    def handle(stream):
        stream.until(b"\r\n\r\n")
        stream.send(b"HTTP/1.1 100 Continue\r\n\r\n")
        assert stream.exactly(4) == b"body"
        stream.send(response())

    rig.daemon.handle = handle
    client = rig.client()
    client.send(b"POST /build HTTP/1.1\r\nExpect: 100-continue\r\nContent-Length: 4\r\n\r\n")
    assert client.message()[0].startswith(b"HTTP/1.1 100 ")
    client.send(b"body")
    assert client.message()[1] == b"ok"


def test_an_answer_that_refuses_a_body_it_was_not_sent_closes_the_connection(rig):
    refusal = response(b"no", "401 Unauthorized")

    def handle(stream):
        stream.until(b"\r\n\r\n")
        stream.send(refusal)

    rig.daemon.handle = handle
    client = rig.client()
    client.send(b"POST /build HTTP/1.1\r\nExpect: 100-continue\r\nContent-Length: 4\r\n\r\n")
    assert client.to_end() == refusal


def test_a_daemon_that_cannot_be_reached_is_a_502(rig):
    rig.proxy.upstream += ".gone"
    client = rig.client()
    client.send(get("/_ping"))
    refused(client, b"502 Bad Gateway")


# --- paths and pass-through ----------------------------------------------------------------------

@pytest.mark.parametrize("target", [
    "http://d/containers/create",
    "http://d/v1.44/_ping",
    "*",
    "containers/create",
])
def test_a_target_that_does_not_start_with_a_slash_is_refused(rig, target):
    client = rig.client()
    client.send(f"POST {target} HTTP/1.1\r\nContent-Length: 2\r\n\r\n{{}}".encode())
    assert b"does not start with '/'" in refused(client)
    assert (rig.daemon.connections, rig.daemon.requests) == (0, [])


@pytest.mark.parametrize("target", [
    "/containers/cre%61te",
    "/v1.44/containers%2Fcreate",
    "/%76%31.44/containers/create",
    "/v1.44%2Fcontainers/create?name=x",
    "//containers/create",
    "/containers//create",
    "/containers/./create",
    "/images/%2E%2E/containers/create",
    "/containers/create/",
    "/services/cre%61te",
    "/services/abc/updat%65",
    "/libpod/containers/cre%61te",
    "/v4.0.0/libpod/play%2Fkube",
    "/libpod/kube%2Fplay",
])
def test_an_encoded_spelling_of_a_listed_route_is_refused(rig, target):
    client = rig.client()
    client.send(f"POST {target} HTTP/1.1\r\nContent-Length: 2\r\n\r\n{{}}".encode())
    refused(client)
    assert (rig.daemon.connections, rig.daemon.requests) == (0, [])


@pytest.mark.parametrize("request_bytes", [
    get("/v1.44/images/registry.example.invalid%2Fteam%2Fimage:1/json?x=%2F&y=a%20b"),
    (b"DELETE /v1.44/containers/abc123?force=1&v=1 HTTP/1.1\r\nHost: docker\r\n"
     b"X-Odd:   spaced  \r\n\r\n"),
    b"POST /v1.44/images/a%2Fb/push HTTP/1.1\r\nContent-Length: 0\r\n\r\n",
    get("/containers/cre%61te"),  # a GET creates nothing, so no rule applies to it
    b"POST /services/a%62/update HTTP/1.1\r\nContent-Length: 2\r\n\r\n{}",
    b"POST /containers/create%3F HTTP/1.1\r\nContent-Length: 0\r\n\r\n",
], ids=["image-path", "delete-container", "push", "get", "service-id", "encoded-question-mark"])
def test_other_requests_reach_the_daemon_byte_for_byte(rig, request_bytes):
    client = rig.client()
    client.send(request_bytes)
    assert client.message()[1] == b"ok"
    assert rig.daemon.requests == [request_bytes]


# --- tunnels -------------------------------------------------------------------------------------

UPGRADE = "Connection: Upgrade\r\nUpgrade: tcp\r\n"
SWITCH = (b"HTTP/1.1 101 UPGRADED\r\nConnection: Upgrade\r\nUpgrade: tcp\r\n"
          b"Content-Type: application/vnd.docker.raw-stream\r\n\r\n")
RAW = b"HTTP/1.1 200 OK\r\nContent-Type: application/vnd.docker.raw-stream\r\n\r\n"


def echo_after(answer: bytes):
    """A handler that switches to a raw stream and echoes it until the client's half-close."""
    def handle(stream):
        stream.message()
        stream.send(answer)
        stream.send(b"hello\n")
        while stream.buffer or stream._more():
            data, stream.buffer = stream.buffer, b""
            stream.send(data.upper())
        stream.send(b"bye")
    return handle


@pytest.mark.parametrize("path,answer,extra", [
    ("/v1.44/containers/abc/attach?stream=1", SWITCH, UPGRADE),
    ("/session", SWITCH.replace(b"tcp", b"h2c"), UPGRADE.replace("tcp", "h2c")),
    ("/v1.44/containers/abc/attach?stream=1", RAW, ""),
    ("/exec/abc/start", RAW, ""),
    ("/v1.44/exec/abc/start", RAW, ""),
], ids=["switch-attach", "switch-session", "raw-attach", "raw-exec", "raw-exec-versioned"])
def test_a_switch_and_a_raw_stream_become_a_two_way_tunnel(rig, path, answer, extra):
    rig.daemon.handle = echo_after(answer)
    client = rig.client()
    client.send(f"POST {path} HTTP/1.1\r\n{extra}Content-Length: 2\r\n\r\n{{}}".encode())
    assert client.exactly(len(answer)) == answer
    assert client.exactly(6) == b"hello\n"
    client.send(b"ping")  # not HTTP: nothing parses it now
    assert client.exactly(4) == b"PING"
    client.send(b"GET http://d/x HTTP/1.1\r\n\r\n")
    assert client.exactly(27) == b"GET HTTP://D/X HTTP/1.1\r\n\r\n"
    client.half_close()
    assert client.to_end() == b"bye"  # the other way stays open after the client's half-close


def test_bytes_still_reach_the_daemon_after_it_has_half_closed(rig):
    heard: list[bytes] = []
    done = threading.Event()

    def handle(stream):
        stream.message()
        stream.send(SWITCH + b"last")
        stream.half_close()
        heard.append(stream.to_end())
        done.set()

    rig.daemon.handle = handle
    client = rig.client()
    client.send(f"POST /exec/abc/start HTTP/1.1\r\n{UPGRADE}\r\n".encode())
    assert client.to_end() == SWITCH + b"last"  # the daemon's end of the stream is passed on
    client.send(b"typed after it")
    client.half_close()
    assert done.wait(scaled(BOUND_S))
    assert heard == [b"typed after it"]


def test_a_refused_upgrade_stays_http_and_the_next_request_is_parsed(rig):
    refusal = response(b'{"message":"No such container"}', "404 Not Found")
    replies = iter([refusal, response()])
    rig.daemon.handle = lambda stream: rig.daemon.answer(stream, next(replies))
    client = rig.client()
    attach = f"POST /containers/nope/attach HTTP/1.1\r\n{UPGRADE}Content-Length: 0\r\n\r\n".encode()
    client.send(attach)
    assert client.exactly(len(refusal)) == refusal
    client.send(get("/_ping"))
    assert client.message()[1] == b"ok"
    assert rig.daemon.requests == [attach, get("/_ping")]

    client.send(get("http://d/_ping"))  # still under the rules, so still no tunnel
    refused(client)


def test_a_200_without_framing_on_another_route_is_not_a_tunnel(rig):
    rig.daemon.handle = lambda stream: (stream.message(), stream.send(b"HTTP/1.1 200 OK\r\n\r\nx"))
    client = rig.client()
    client.send(b"POST /build HTTP/1.1\r\nContent-Length: 0\r\n\r\n")
    assert client.to_end() == b"HTTP/1.1 200 OK\r\n\r\nx"


def test_closing_the_proxy_ends_an_open_tunnel(rig):
    ended = threading.Event()

    def handle(stream):
        stream.message()
        stream.send(SWITCH)
        assert stream.to_end() == b""
        ended.set()

    rig.daemon.handle = handle
    client = rig.client()
    client.send(f"POST /exec/abc/start HTTP/1.1\r\n{UPGRADE}\r\n".encode())
    client.exactly(len(SWITCH))
    rig.proxy.close()
    assert client.to_end() == b""
    assert ended.wait(scaled(BOUND_S))
