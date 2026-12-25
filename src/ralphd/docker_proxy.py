"""A small HTTP proxy from one unix socket to another, between a job and the docker daemon.

Standard library only, and nothing from ``ralphd.engine`` or ``ralphd.cli``: it runs as a process of
its own, as another user than the agent's where it can (PRD A.1, A.3).

* **Framing.** Every request of a kept-alive connection is parsed, not only the first. The body
  of a container create is collected, up to a limit, before anything goes to the daemon; all other
  bodies are streamed, never collected. A head the daemon could read otherwise than the proxy does
  (both ``Content-Length`` and ``Transfer-Encoding``, differing lengths, a bare line feed, a folded
  header) is refused and the connection closed.
* **Paths.** A target goes on byte for byte. It is decoded and normalised only to decide which rule
  applies.
* **Tunnels.** The connection becomes a two-way byte tunnel, with half-close, when the daemon answers
  ``101``, or answers an attach or exec start with a ``200`` that has no framing.
* **Creates.** A container create is the one request that is rewritten: its body gets the run's
  labels, and under a strict ``docker_reap`` its mounts of the docker socket are led to this proxy's
  own socket. The creates that cannot be labelled are reported, or refused under a strict value.

Each request gets a connection of its own to the daemon, closed after its answer. The proxy writes
no file: what it has to report goes down a pipe to the engine, one JSON object per line.
"""

from __future__ import annotations

import argparse
import json
import os
import posixpath
import re
import select
import socket
import threading
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import quote, unquote_to_bytes

#: The longest head (request or status line and headers) read, as Go's server limits it.
MAX_HEAD_BYTES = 1 << 20
_BLOCK = 1 << 16
#: How long a closing connection waits for a client that neither sends nor closes.
_LINGER_IDLE_S = 5.0
#: The largest body of a container create, which is collected in order to be rewritten.
MAX_CREATE_BYTES = 16 << 20
#: The values of ``docker_reap``; all but the first are strict.
REAP_VALUES = ("caller", "all", "all-but-kept")
#: The prefix of an installation that sets none, and of every older one.
DEFAULT_PREFIX = "ralphd"
#: Where docker clients look for the socket, whatever its path on the host.
_SOCKET_PATHS = ("/var/run/docker.sock", "/run/docker.sock")

_REASONS = {400: "Bad Request", 403: "Forbidden", 413: "Content Too Large",
            431: "Request Header Fields Too Large", 502: "Bad Gateway"}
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


@dataclass(frozen=True)
class Rules:
    """What the proxy does to the creates of one run."""

    run_id: str
    #: The host path of the proxy's own listening socket.
    proxy_socket: str
    #: The host path of the daemon's socket, when the launcher said it.
    host_socket: str | None = None
    prefix: str = DEFAULT_PREFIX
    #: The run's ``docker_reap``.
    reap: str = "caller"

    def __post_init__(self):
        if self.reap not in REAP_VALUES:
            raise ValueError(f"unknown docker_reap value: {self.reap!r}")

    @property
    def strict(self) -> bool:
        return self.reap != "caller"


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


def _copy_chunked(reader: _Reader, send, data=None) -> None:
    """Pass one chunked body on as it arrives, byte for byte, up to and with its last CRLF. With
    ``data``, the chunks' own bytes go there and ``send`` gets only what frames them."""
    while True:
        line = reader.line()
        size = line.partition(b";")[0].strip(b" \t\r\n")
        if not _HEX.fullmatch(size):
            raise _Refused("a malformed chunk size")
        send(line)
        remaining = int(size, 16)
        if not remaining:
            break
        _copy_length(reader, data or send, remaining)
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


def _discard(_data: bytes) -> None:
    pass


def _collect_body(reader: _Reader, chunked: bool, length: int | None, limit: int) -> bytes:
    """The whole body of a request, without its framing; refused with 413 over ``limit``."""
    body = bytearray()
    too_large = _Refused(f"the body of a container create is over {limit} bytes", 413)

    def take(data: bytes) -> None:
        if len(body) + len(data) > limit:
            raise too_large
        body.extend(data)

    if chunked:
        _copy_chunked(reader, _discard, take)
    elif length:
        if length > limit:
            raise too_large
        _copy_length(reader, take, length)
    return bytes(body)


def _shutdown(sock: socket.socket, how: int = socket.SHUT_RDWR) -> None:
    try:
        sock.shutdown(how)
    except OSError:
        pass  # already gone


# -- creates -----------------------------------------------------------------------------------

class _Object(dict):
    """A JSON object that remembers which keys it was given more than once. The daemon matches keys
    without regard to case, by Unicode folding."""

    def __init__(self, pairs):
        super().__init__(pairs)
        seen: set[str] = set()
        self.repeated: set[str] = set()
        for key, _ in pairs:
            folded = key.casefold()
            (self.repeated if folded in seen else seen).add(folded)


def _field(obj: dict, name: str):
    """The value the daemon reads for the field ``name`` (casefolded): the last one given."""
    return next((obj[key] for key in reversed(obj) if key.casefold() == name), None)


def _reject_constant(name: str):
    raise ValueError(f"{name} is not JSON")


def _create_body(raw: bytes) -> _Object:
    """The body of a container create; refused if the daemon and the proxy could read it apart."""
    try:
        body = json.loads(raw.decode("utf-8"), object_pairs_hook=_Object,
                          parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        body = None
    if not isinstance(body, dict):
        raise _Refused("the body of a container create is not a JSON object")
    host = _field(body, "hostconfig")
    repeated = body.repeated & {"labels", "hostconfig"}
    if isinstance(host, _Object):
        repeated |= host.repeated & {"binds", "mounts"}
    if repeated:
        raise _Refused(f"a key is given twice: {', '.join(sorted(repeated))}")
    return body


def _resolved(path: str) -> str | None:
    """An absolute ``path`` with its dot segments and repeated slashes resolved as text; None for
    anything else, such as the name of a volume."""
    return "/" + posixpath.normpath(path).lstrip("/") if path.startswith("/") else None


def _socket_mounts(body: dict, rules: Rules) -> bool:
    """Whether the create mounts the docker socket; under a strict value those mounts are rewritten
    to the proxy's socket, their targets and options kept."""
    host = _field(body, "hostconfig")
    if not isinstance(host, dict):
        return False
    sockets = {_resolved(path) for path in (*_SOCKET_PATHS, rules.host_socket) if path}
    found = False
    binds, mounts = _field(host, "binds"), _field(host, "mounts")
    for index, bind in enumerate(binds if isinstance(binds, list) else []):
        if not isinstance(bind, str):
            continue
        source, colon, rest = bind.partition(":")
        if colon and _resolved(source) in sockets:
            found = True
            if rules.strict:
                binds[index] = f"{rules.proxy_socket}:{rest}"
    for mount in mounts if isinstance(mounts, list) else []:
        if not isinstance(mount, dict) or _field(mount, "type") != "bind":
            continue
        source = _field(mount, "source")
        if isinstance(source, str) and _resolved(source) in sockets:
            found = True
            if rules.strict:
                for key in mount:
                    if key.casefold() == "source":
                        mount[key] = rules.proxy_socket
    return found


def _set_labels(body: dict, rules: Rules, image_labels: Callable[[object], dict | None]) -> None:
    """Give the create's body its one ``Labels`` (PRD A.1 and A.5's table). ``image_labels`` reads
    the labels of the image the body names, or None if it cannot."""
    given = _field(body, "labels")
    if given is not None and not isinstance(given, dict):
        raise _Refused("Labels is neither an object nor null")
    labels = dict(given or {})
    run, role, reap = (f"{rules.prefix}.{name}" for name in ("run", "role", "reap"))
    if rules.strict:
        kept = rules.reap == "all-but-kept" and labels.get(f"{rules.prefix}.keep") == "1"
        labels[role] = "sibling"
    else:
        # Docker adds an image's labels, and the body wins whenever it has the key.
        image: dict | None = {}
        if run not in labels or role not in labels:
            image = image_labels(_field(body, "image"))
        kept = (labels[run] if run in labels else (image or {}).get(run)) != rules.run_id
        # The role "job" is the launcher's alone. An empty value, not a dropped key: a dropped one
        # would let the image's apply.
        if role in labels:
            if labels[role] == "job":
                labels[role] = ""
        elif image is None or image.get(role) == "job":
            labels[role] = ""
    labels[run] = rules.run_id
    labels[reap] = "no" if kept else "yes"
    if rules.prefix != DEFAULT_PREFIX:  # or the default installation takes it for its own
        labels[f"{DEFAULT_PREFIX}.run"] = labels[f"{DEFAULT_PREFIX}.role"] = ""
    for key in [key for key in body if key.casefold() == "labels"]:
        del body[key]
    body["Labels"] = labels


def _with_length(head: _Head, length: int) -> _Head:
    """``head`` framed for a body of ``length`` bytes that is all here."""
    replaced = (b"content-length", b"transfer-encoding", b"trailer", b"expect")
    first, *headers = head.raw[:-4].split(b"\r\n")
    lines = [first, *(line for line in headers if line.partition(b":")[0].lower() not in replaced),
             b"Content-Length: %d" % length, b""]
    return _Head([line + b"\r\n" for line in lines])


def _unlabelled_route(kind: str, path: str) -> str:
    """The name of a create that is not labelled: no query, and no id of a service."""
    path = versionless(path)
    if kind == "service" and path != "/services/create":
        return "/services/<id>/update"
    return path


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

    def _image_labels(self, version: str, image: object) -> dict | None:
        """The labels of ``image``, asked of the daemon once; None if it cannot be read."""
        if not isinstance(image, str) or not image:
            return None
        sock = self.proxy.connect()
        if sock is None:
            return None
        try:
            sock.sendall(f"GET {version}/images/{quote(image, safe='/:@')}/json HTTP/1.1\r\n"
                         "Host: docker\r\nConnection: close\r\n\r\n".encode())
            reader = _Reader(sock)
            head = _read_head(reader)
            if head is None or head.first.split(b" ")[1] != b"200":
                return None
            chunked, length = _framing(head)
            body = bytearray()
            if chunked:
                _copy_chunked(reader, _discard, body.extend)
            elif length is not None:
                _copy_length(reader, body.extend, length)
            else:
                while data := reader.some():
                    body.extend(data)
            labels = (json.loads(body)["Config"] or {}).get("Labels") or {}
            return labels if isinstance(labels, dict) else None
        except (_Refused, OSError, EOFError, ValueError, LookupError, TypeError, AttributeError,
                RecursionError):
            return None
        finally:
            self.proxy.forget(sock)

    def _rewrite_create(self, head: _Head, path: str, chunked: bool, length: int | None,
                        ) -> tuple[_Head, bytes, bool]:
        """Collect a container create and rewrite it: the head and body to send on, and whether it
        mounts the docker socket."""
        if "100-continue" in head.tokens("expect"):
            self.client.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
        body = _create_body(_collect_body(self.reader, chunked, length, MAX_CREATE_BYTES))
        version = _VERSION_PREFIX.match(path)
        _set_labels(body, self.proxy.rules,
                    lambda image: self._image_labels(version[0] if version else "", image))
        mounts_socket = _socket_mounts(body, self.proxy.rules)
        try:
            data = json.dumps(body, separators=(",", ":"), allow_nan=False).encode()
        except (ValueError, RecursionError):
            raise _Refused("the body of a container create is not a JSON object") from None
        return _with_length(head, len(data)), data, mounts_socket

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
            body = b""
            unlabelled: dict | None = None  # what to report once the request is on its way
            if meant == "container":
                head, body, mounts_socket = self._rewrite_create(head, path, chunked, length)
                chunked, length = False, 0
                if mounts_socket and not self.proxy.rules.strict:
                    unlabelled = {"route": "/containers/create", "reason": "socket_mount"}
            elif meant is not None:
                route = _unlabelled_route(meant, decoded)
                if self.proxy.rules.strict:
                    raise _Refused(f"{route} creates something that cannot be labelled, and "
                                   f"docker_reap {self.proxy.rules.reap} refuses it", 403)
                unlabelled = {"route": route}
        except _Refused as refused:
            return self._refuse(refused.status, refused.message)
        except EOFError:
            return False  # the client went away inside the body

        upstream = self.proxy.connect()
        if upstream is None:
            return self._refuse(502, "the docker daemon cannot be reached")
        try:
            upstream.sendall(head.raw + body)
        except OSError:
            self.proxy.forget(upstream)
            return self._refuse(502, "the docker daemon closed the connection")
        if unlabelled is not None:
            self.proxy.report("docker_proxy.unlabelled", unlabelled)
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
    """Serve the listening unix socket ``listener`` with the daemon at the path ``upstream``, under
    ``rules``. ``report`` is called with an event's type and its data.

    The listener is the caller's: it may be shared with the process that opened it, so it is neither
    shut down nor closed here.
    """

    def __init__(self, listener: socket.socket, upstream: str, rules: Rules,
                 report: Callable[[str, dict], None] = lambda event, data: None):
        self.listener = listener
        self.upstream = upstream
        self.rules = rules
        self.report = report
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


# -- the process -------------------------------------------------------------------------------

def _pipe_reporter(fd: int) -> Callable[[str, dict], None]:
    """A ``report`` that writes each event on ``fd`` as one line."""
    lock = threading.Lock()

    def report(event: str, data: dict) -> None:
        line = json.dumps({"event": event, "data": data}).encode() + b"\n"
        with lock:
            try:
                while line:
                    line = line[os.write(fd, line):]
            except OSError:
                pass  # the engine is gone

    return report


def main(argv: list[str] | None = None) -> None:
    """Serve, as a process of its own, a listening socket inherited from the engine."""
    parser = argparse.ArgumentParser(prog="ralphd.docker_proxy")
    parser.add_argument("--listen-fd", type=int, required=True)
    parser.add_argument("--report-fd", type=int, required=True)
    parser.add_argument("--upstream", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--proxy-socket", required=True)
    parser.add_argument("--host-socket")
    parser.add_argument("--prefix", default=DEFAULT_PREFIX)
    parser.add_argument("--reap", choices=REAP_VALUES, default=REAP_VALUES[0])
    args = parser.parse_args(argv)
    rules = Rules(run_id=args.run_id, proxy_socket=args.proxy_socket,
                  host_socket=args.host_socket, prefix=args.prefix, reap=args.reap)
    Proxy(socket.socket(fileno=args.listen_fd), args.upstream, rules,
          _pipe_reporter(args.report_fd)).serve_forever()


if __name__ == "__main__":
    main()
