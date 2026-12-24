"""The two ends around the docker proxy under test: a fake daemon and a client, on unix sockets and
threads of this process. Nothing here talks to a docker daemon, and nothing sleeps.
"""

from __future__ import annotations

import shutil
import socket
import tempfile
import threading
from collections.abc import Callable, Iterator

from ralphd import docker_proxy
from tests.event_wait import scaled

BOUND_S = 30.0
RULES = docker_proxy.Rules(run_id="r1", proxy_socket="/srv/sockets/r1/docker.sock")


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
    def __init__(self, where: str, rules: docker_proxy.Rules = RULES):
        self.reports: list[tuple[str, dict]] = []
        self.daemon = FakeDaemon(f"{where}/daemon.sock")
        self.path = f"{where}/proxy.sock"
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(self.path)
        self.listener.listen(16)
        self.proxy = docker_proxy.Proxy(
            self.listener, f"{where}/daemon.sock", rules,
            lambda event, data: self.reports.append((event, data)))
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


def running(rules: docker_proxy.Rules = RULES) -> Iterator[Rig]:
    """A :class:`Rig` for the body of a fixture, closed and checked after the test."""
    where = tempfile.mkdtemp(prefix="dp-")  # a unix socket's path is short
    rig = Rig(where, rules)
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
