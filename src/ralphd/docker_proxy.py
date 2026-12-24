"""A small HTTP proxy from one unix socket to another, between a job and the docker daemon.

Standard library only, and nothing from ``ralphd.engine`` or ``ralphd.cli``: it runs as a process of
its own, as another user than the agent's where it can (PRD A.1, A.3).

* **Framing.** Every request of a kept-alive connection is parsed, not only the first. Bodies are
  streamed, never collected. A head the daemon could read otherwise than the proxy does (both
  ``Content-Length`` and ``Transfer-Encoding``, differing lengths, a bare line feed, a folded
  header) is refused and the connection closed.
* **Paths.** A target goes on byte for byte. It is decoded and normalised only to decide which rule
  applies.
* **Tunnels.** The connection becomes a two-way byte tunnel, with half-close, when the daemon answers
  ``101``, or answers an attach or exec start with a ``200`` that has no framing.

Each request gets a connection of its own to the daemon, closed after its answer.
"""

from __future__ import annotations

import json
import posixpath
import re
import select
import socket
import threading
from urllib.parse import unquote_to_bytes

#: The longest head (request or status line and headers) read, as Go's server limits it.
MAX_HEAD_BYTES = 1 << 20
_BLOCK = 1 << 16
#: How long a closing connection waits for a client that neither sends nor closes.
_LINGER_IDLE_S = 5.0

_REASONS = {400: "Bad Request", 431: "Request Header Fields Too Large", 502: "Bad Gateway"}
_TOKEN = re.compile(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_HEX = re.compile(rb"[0-9A-Fa-f]+")
_VERSION_PREFIX = re.compile(r"^/v[0-9.]+(?=/)")
_RAW_STREAM_ROUTE = re.compile(r"/containers/.+/attach|/exec/.+/start")


class _Refused(Exception):
    """A request (or a body) the proxy does not pass on."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status
        self.message = message


class _Stopped(Exception):
    """A read was interrupted by the thread that owns the connection."""


def versionless(path: str) -> str:
    """``path`` without its leading API version."""
    return _VERSION_PREFIX.sub("", path, count=1)


def normalised(path: str) -> str:
    """``path`` percent-decoded once, with dot segments and repeated slashes resolved."""
    decoded = unquote_to_bytes(path.encode("latin-1")).decode("latin-1")
    return "/" + posixpath.normpath(decoded).lstrip("/")


def create_route(method: str, path: str) -> str | None:
    """Which of the creating routes ``path`` spells as it stands, or None."""
    if method != "POST":
        return None
    path = versionless(path)
    if path == "/containers/create":
        return "container"
    if path == "/services/create" or re.fullmatch(r"/services/[^/]+/update", path):
        return "service"
    if path.startswith("/libpod/") and path.endswith(("/create", "/play/kube", "/kube/play")):
        return "libpod"
    return None


# -- reading -----------------------------------------------------------------------------------

class _Reader:
    """Buffered reads of one socket. While ``stop`` is set, a wait for bytes also watches it."""

    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.buffer = bytearray()
        self.stop: socket.socket | None = None

    def wait(self) -> None:
        """Block until the socket is readable; :class:`_Stopped` if ``stop`` fires first."""
        if self.stop is None:
            return
        poller = select.poll()
        poller.register(self.sock, select.POLLIN)
        poller.register(self.stop, select.POLLIN)
        if any(fd == self.stop.fileno() for fd, _ in poller.poll()):
            raise _Stopped

    def _fill(self) -> bool:
        self.wait()
        data = self.sock.recv(_BLOCK)
        self.buffer += data
        return bool(data)

    def some(self, limit: int = _BLOCK) -> bytes:
        """Up to ``limit`` bytes as soon as any are there; ``b""`` at the end of the stream."""
        if not self.buffer and not self._fill():
            return b""
        data = bytes(self.buffer[:limit])
        del self.buffer[:limit]
        return data

    def line(self, limit: int = MAX_HEAD_BYTES) -> bytes:
        """One line with its CRLF; ``b""`` if the stream ended before the line began."""
        searched = 0
        while (end := self.buffer.find(b"\n", searched)) < 0:
            searched = len(self.buffer)
            if searched > limit:
                raise _Refused("the head of the message is too long", 431)
            if not self._fill():
                if self.buffer:
                    raise _Refused("the stream ended inside a line")
                return b""
        line = bytes(self.buffer[:end + 1])
        if len(line) > limit:
            raise _Refused("the head of the message is too long", 431)
        if not line.endswith(b"\r\n") or b"\r" in line[:-2]:
            raise _Refused("a line does not end in CR LF")
        del self.buffer[:end + 1]
        return line


class _Head:
    """A request or status line with its headers, and the exact bytes they came in."""

    def __init__(self, lines: list[bytes]):
        self.raw = b"".join(lines)
        self.first = lines[0][:-2]
        self.headers: list[tuple[str, str]] = []
        for line in lines[1:-1]:
            name, colon, value = line[:-2].partition(b":")
            if not colon or not _TOKEN.fullmatch(name):
                raise _Refused("a header line is malformed")
            self.headers.append((name.decode("ascii").lower(), value.strip(b" \t").decode("latin-1")))

    def values(self, name: str) -> list[str]:
        """The comma-separated members of every ``name`` header."""
        return [member.strip() for key, value in self.headers if key == name
                for member in value.split(",")]

    def tokens(self, name: str) -> set[str]:
        return {value.lower() for value in self.values(name)}


def _read_head(reader: _Reader) -> _Head | None:
    lines: list[bytes] = []
    size = 0
    while True:
        line = reader.line(MAX_HEAD_BYTES - size)
        if not line:
            if lines:
                raise _Refused("the stream ended inside the head")
            return None
        size += len(line)
        lines.append(line)
        if line == b"\r\n":
            if len(lines) == 1:
                raise _Refused("an empty line where a request or status line was due")
            return _Head(lines)


def _framing(head: _Head) -> tuple[bool, int | None]:
    """``(chunked, Content-Length)`` of a message; refuses a head two readers could split."""
    codings = head.values("transfer-encoding")
    lengths = set(head.values("content-length"))
    if codings and lengths:
        raise _Refused("both Content-Length and Transfer-Encoding")
    if len(lengths) > 1:
        raise _Refused("differing Content-Length values")
    if codings and [c.lower() for c in codings] != ["chunked"]:
        raise _Refused("a Transfer-Encoding other than chunked")
    if not lengths:
        return bool(codings), None
    value = lengths.pop()
    if not re.fullmatch(r"[0-9]{1,18}", value):
        raise _Refused("a malformed Content-Length")
    return False, int(value)


def _copy_length(reader: _Reader, send, length: int) -> None:
    while length:
        data = reader.some(min(length, _BLOCK))
        if not data:
            raise EOFError
        send(data)
        length -= len(data)


def _copy_chunked(reader: _Reader, send) -> None:
    """Pass one chunked body on as it arrives, byte for byte, up to and with its last CRLF."""
    while True:
        line = reader.line()
        size = line.partition(b";")[0].strip(b" \t\r\n")
        if not _HEX.fullmatch(size):
            raise _Refused("a malformed chunk size")
        send(line)
        remaining = int(size, 16)
        if not remaining:
            break
        _copy_length(reader, send, remaining)
        end = reader.line()
        if end != b"\r\n":
            raise _Refused("a chunk is longer than its size")
        send(end)
    while True:  # the trailers, closed by an empty line
        line = reader.line()
        if not line:
            raise EOFError
        send(line)
        if line == b"\r\n":
            return


def _shutdown(sock: socket.socket, how: int = socket.SHUT_RDWR) -> None:
    try:
        sock.shutdown(how)
    except OSError:
        pass  # already gone


# -- one request -------------------------------------------------------------------------------

class _ClientSide(threading.Thread):
    """What the client does while the daemon answers one request.

    It streams the request's body, so that the answer is read at the same time, and then watches for
    the client closing, which it passes on as a half-close. It never reads past the body.
    """

    def __init__(self, reader: _Reader, upstream: socket.socket, chunked: bool, length: int | None):
        super().__init__(daemon=True)
        self._reader = reader
        self._upstream = upstream
        self._chunked = chunked
        self._length = length or 0
        self._wake, self._woken = socket.socketpair()
        reader.stop = self._woken
        #: Set once the body is through, or never will be.
        self.body_done = threading.Event()
        self.complete = False
        self.malformed = False
        #: The body can no longer be delivered, so the connection cannot be used again.
        self.broken = False

    def _send(self, data: bytes) -> None:
        if self.broken:
            return  # read the rest all the same: the client is still sending it
        try:
            self._upstream.sendall(data)
        except OSError:
            self.broken = True

    def run(self) -> None:
        try:
            if self._chunked:
                _copy_chunked(self._reader, self._send)
            else:
                _copy_length(self._reader, self._send, self._length)
            self.complete = True
            self.body_done.set()
            if not self._reader.buffer:
                self._reader.wait()
                if not self._reader.sock.recv(1, socket.MSG_PEEK):
                    _shutdown(self._upstream, socket.SHUT_WR)
        except _Stopped:
            pass
        except (_Refused, EOFError, OSError) as exc:
            self.malformed = isinstance(exc, _Refused)
            self.broken = True
            _shutdown(self._upstream, socket.SHUT_WR)
        finally:
            self.body_done.set()

    def stop(self) -> None:
        """Interrupt a wait for the client's bytes and give the reader back."""
        if self._reader.stop is None:
            return
        self._wake.send(b"x")
        self.join()
        self._reader.stop = None
        self._wake.close()
        self._woken.close()


class _Connection:
    """One client connection: its requests one after the other, then perhaps a tunnel."""

    def __init__(self, proxy: Proxy, client: socket.socket):
        self.proxy = proxy
        self.client = client
        self.reader = _Reader(client)

    def serve(self) -> None:
        try:
            while self._request():
                pass
        except OSError:
            pass  # either side went away

    def _linger(self) -> None:
        """End the answer and read what the client still sends, so that it can read the answer."""
        _shutdown(self.client, socket.SHUT_WR)
        self.client.settimeout(_LINGER_IDLE_S)
        while self.client.recv(_BLOCK):
            pass

    def _refuse(self, status: int, message: str) -> bool:
        body = json.dumps({"message": f"ralphd docker proxy: {message}"}).encode()
        self.client.sendall(
            f"HTTP/1.1 {status} {_REASONS[status]}\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
        self._linger()
        return False

    def _request(self) -> bool:
        """Answer the next request; False when the connection is finished."""
        try:
            head = _read_head(self.reader)
            if head is None:
                return False
            parts = head.first.split(b" ")
            if len(parts) != 3 or not _TOKEN.fullmatch(parts[0]):
                raise _Refused("a malformed request line")
            method, target, version = (part.decode("latin-1") for part in parts)
            if not target.startswith("/"):
                raise _Refused("the request target does not start with '/'")
            if any(c <= " " or c == "\x7f" for c in target):
                raise _Refused("a control character in the request target")
            if version not in ("HTTP/1.0", "HTTP/1.1"):
                raise _Refused("only HTTP/1.0 and HTTP/1.1 are passed on")
            chunked, length = _framing(head)
            if chunked and version == "HTTP/1.0":
                raise _Refused("Transfer-Encoding in an HTTP/1.0 request")  # the daemon ignores it
            path = target.partition("?")[0]
            decoded = normalised(path)
            meant = create_route(method, decoded)
            if meant is not None and meant != create_route(method, path):
                raise _Refused(f"{versionless(decoded)} has to be spelled plainly")
        except _Refused as refused:
            return self._refuse(refused.status, refused.message)

        upstream = self.proxy.connect()
        if upstream is None:
            return self._refuse(502, "the docker daemon cannot be reached")
        try:
            upstream.sendall(head.raw)
        except OSError:
            self.proxy.forget(upstream)
            return self._refuse(502, "the docker daemon closed the connection")
        side = _ClientSide(self.reader, upstream, chunked, length)
        side.start()
        try:
            raw_stream = method == "POST" and _RAW_STREAM_ROUTE.fullmatch(versionless(decoded))
            keep = self._answer(method, upstream, side, bool(raw_stream), head)
        finally:
            _shutdown(upstream)  # first: it ends a send of the body that the daemon no longer reads
            side.stop()
            self.proxy.forget(upstream)
        if keep is None:
            return False  # a tunnel has run to its end
        if not keep:
            self._linger()
        return keep

    def _answer(self, method: str, upstream: socket.socket, side: _ClientSide, raw_stream: bool,
                request: _Head) -> bool | None:
        """Pass the daemon's answer on. True to read another request, False to close, None after a
        tunnel."""
        reader = _Reader(upstream)
        continued = False
        while True:
            try:
                head = _read_head(reader)
                if head is None:
                    raise _Refused("the docker daemon closed without an answer")
                status = int(head.first.split(b" ")[1])
            except (_Refused, OSError, IndexError, ValueError):
                side.stop()
                if side.malformed:
                    return self._refuse(400, "a malformed request body")
                return self._refuse(502, "no answer from the docker daemon")
            self.client.sendall(head.raw)
            if status == 101:
                return self._tunnel(reader, side)
            if not 100 <= status < 200:
                break
            continued = True

        close = "close" in head.tokens("connection") or (
            head.first.startswith(b"HTTP/1.0") and "keep-alive" not in head.tokens("connection"))
        try:
            chunked, length = _framing(head)
            if method == "HEAD" or status in (204, 304):
                pass
            elif chunked:
                _copy_chunked(reader, self.client.sendall)
            elif length is not None:
                _copy_length(reader, self.client.sendall, length)
            elif raw_stream and status == 200:
                return self._tunnel(reader, side)
            else:  # the body ends where the daemon's connection does
                close = True
                while data := reader.some():
                    self.client.sendall(data)
        except (_Refused, EOFError):
            return False  # the answer is cut short: closing is what says so

        if "close" in request.tokens("connection") or (
                request.first.endswith(b"HTTP/1.0") and "keep-alive" not in request.tokens("connection")):
            close = True
        if not side.body_done.is_set():
            # Answered before the body was through. A client that was told to close, or still waits
            # for the "100 Continue", will not send it.
            if close or (request.tokens("expect") and not continued):
                return False
            side.body_done.wait()
        side.stop()
        return not close and side.complete and not side.broken

    def _tunnel(self, reader: _Reader, side: _ClientSide) -> None:
        """Copy bytes both ways, each direction until its own end, which is passed on."""
        side.stop()
        upstream = reader.sock

        def copy(source: _Reader, sink: socket.socket) -> None:
            try:
                while data := source.some():
                    sink.sendall(data)
                _shutdown(sink, socket.SHUT_WR)
            except OSError:
                _shutdown(self.client)
                _shutdown(upstream)

        to_daemon = threading.Thread(target=copy, args=(self.reader, upstream), daemon=True)
        to_daemon.start()
        copy(reader, self.client)
        to_daemon.join()


# -- the server --------------------------------------------------------------------------------

class Proxy:
    """Serve the listening unix socket ``listener`` with the daemon at the path ``upstream``.

    The listener is the caller's: it may be shared with the process that opened it, so it is neither
    shut down nor closed here.
    """

    def __init__(self, listener: socket.socket, upstream: str):
        self.listener = listener
        self.upstream = upstream
        self._lock = threading.Lock()
        self._sockets: set[socket.socket] = set()
        self._threads: set[threading.Thread] = set()
        self._closed = threading.Event()
        self._wake, self._woken = socket.socketpair()

    def connect(self) -> socket.socket | None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.connect(self.upstream)
        except OSError:
            sock.close()
            return None
        with self._lock:
            if self._closed.is_set():
                sock.close()
                return None
            self._sockets.add(sock)
        return sock

    def forget(self, sock: socket.socket) -> None:
        with self._lock:
            self._sockets.discard(sock)
        sock.close()

    def serve_forever(self) -> None:
        """Accept until :meth:`close`."""
        poller = select.poll()
        poller.register(self.listener, select.POLLIN)
        poller.register(self._woken, select.POLLIN)
        while not self._closed.is_set():
            poller.poll()
            if self._closed.is_set():
                return
            try:
                client, _ = self.listener.accept()
            except OSError:
                self._closed.wait(0.1)  # out of descriptors: do not spin
                continue
            client.setblocking(True)
            thread = threading.Thread(target=self._serve, args=(client,), daemon=True)
            with self._lock:
                if self._closed.is_set():
                    client.close()
                    return
                self._sockets.add(client)
                self._threads.add(thread)
                thread.start()  # under the lock: close() joins only what has started

    def _serve(self, client: socket.socket) -> None:
        try:
            _Connection(self, client).serve()
        finally:
            self.forget(client)
            with self._lock:
                self._threads.discard(threading.current_thread())

    def close(self) -> None:
        """Stop accepting and end every open connection. The thread in :meth:`serve_forever` has to
        be joined by the caller."""
        self._closed.set()
        self._wake.send(b"x")
        with self._lock:
            threads = list(self._threads)
            for sock in self._sockets:
                _shutdown(sock)
        for thread in threads:
            thread.join()
