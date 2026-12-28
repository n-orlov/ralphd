"""One HTTP connection to a controller (PRD Decision 8, G.1), of the standard library's ``http.client``.

Over plain ``http://`` nothing at all is sent but to a loopback address literal or to ``localhost``, and to
that only where the address connected to is loopback [``no_plaintext_off_loopback``], on the first
connection and every one after it. Over ``https://`` the certificate and the hostname are always verified,
against the system store or the CA file alone, and a connection that ends without TLS's closing message is an
error, never the end of an answer. No redirect is followed and no proxy is used, whatever the
environment sets.

A command may have a deadline (``--timeout``): no lookup, connection, wait, write or read goes on past it,
however little at a time the other end takes or gives, and nothing is sent after it.
"""

from __future__ import annotations

import io
import socket
import ssl
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException, HTTPResponse, HTTPSConnection, IncompleteRead
from typing import Any
from urllib.parse import urlsplit

from ralphd.dist.client.failure import REFUSED, TIMEOUT, UNREACHABLE, USAGE, Failed, Lost
from ralphd.dist.protocol import loopback, seam

# how long a connection, and each read of an answer, may take
SOCKET_TIMEOUT = 30.0
MAX_ANSWER = 16 << 20
PORTS = {"http": 80, "https": 443}


@dataclass(frozen=True)
class Address:
    """Where a controller's URL leads. Two URLs of one address are the same URL."""

    scheme: str
    host: str  # in lower case, an IPv6 literal without brackets
    port: int

    def __str__(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{self.scheme}://{host}:{self.port}"


def address(url: str) -> Address:
    """The address of ``http://host[:port]`` or ``https://host[:port]``. A URL that holds a name or a
    password, a path, a query or a fragment is refused, and the refusal does not repeat it."""
    refused = Failed(USAGE, "a controller's URL is http://host[:port] or https://host[:port]")
    if not all("!" <= one <= "~" for one in url):
        raise refused
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise refused from None
    if (
        parts.scheme not in PORTS
        or not parts.hostname
        or "@" in parts.netloc
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
        or port == 0
    ):
        raise refused
    return Address(parts.scheme, parts.hostname, PORTS[parts.scheme] if port is None else port)


def aside(work: Callable[[], Any], seconds: float | None, says: str) -> Any:
    """What `work` gives, which has no timeout of its own: one that takes longer than `seconds` is left
    behind on its thread, and `says` is what the `TimeoutError` then says."""
    found: list[Any] = []
    failed: list[Exception] = []

    def run() -> None:
        try:
            found.append(work())
        except Exception as error:
            failed.append(error)

    running = threading.Thread(target=run, name="aside", daemon=True)
    running.start()
    running.join(None if seconds is None else min(seconds, threading.TIMEOUT_MAX))
    if failed:
        raise failed[0]
    if not found:
        raise TimeoutError(says)
    return found[0]


class _Reads(io.RawIOBase):
    """The bytes a socket receives, `arm` setting its timeout before each time it is asked for more."""

    def __init__(self, held: socket.socket, arm: Callable[[socket.socket], None]) -> None:
        super().__init__()
        self._held = held
        self._arm = arm
        self._raw = held.makefile("rb", buffering=0)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int | None:
        self._arm(self._held)
        return self._raw.readinto(buffer)

    def close(self) -> None:
        self._raw.close()
        super().close()


class _Socket:
    """What ``http.client`` uses of a socket. A socket's own timeout is for each of its steps alone, so an
    answer that comes a byte at a time would never run into it: here `arm` sets it anew before each."""

    def __init__(self, held: socket.socket, arm: Callable[[socket.socket], None]) -> None:
        self._held = held
        self._arm = arm

    def sendall(self, data: bytes) -> None:
        rest = memoryview(data)
        while rest:
            self._arm(self._held)
            rest = rest[self._held.send(rest):]

    def makefile(self, mode: str) -> io.BufferedReader:
        return io.BufferedReader(_Reads(self._held, self._arm))

    def close(self) -> None:
        self._held.close()


class Connection:
    """The connection to one address, made when it is first needed and again when it has been closed."""

    def __init__(self, to: Address, *, ca_file: str | None = None, timeout: float = SOCKET_TIMEOUT) -> None:
        self.to = to
        self.timeout = timeout
        self._context: ssl.SSLContext | None = None
        self._open: HTTPConnection | None = None
        self._deadline: float | None = None
        if to.scheme != "https":
            if ca_file is not None:
                raise Failed(USAGE, f"a CA file for {to}, which uses no TLS")
            return
        try:
            self._context = ssl.create_default_context(cafile=ca_file)
        except OSError as error:  # `ssl.SSLError` is one
            raise Failed(USAGE, f"the CA file {ca_file} cannot be loaded: {error}") from None

    def within(self, seconds: float) -> None:
        """Everything from now on ends within `seconds`."""
        self._deadline = time.monotonic() + seconds

    def passed(self) -> bool:
        """Whether the deadline, if there is one, is over; a socket's timeout may end a hair before it."""
        return self._deadline is not None and time.monotonic() >= self._deadline - 0.05

    def remaining(self) -> float | None:
        """The seconds until the deadline, `None` without one."""
        return None if self._deadline is None else max(0.0, self._deadline - time.monotonic())

    def left(self) -> float:
        """The seconds one step may take now; once the deadline is over there are none."""
        if self.passed():
            raise Failed(TIMEOUT, "--timeout passed")
        return self._step()

    def _step(self) -> float:
        if self._deadline is None:
            return self.timeout
        return max(0.001, min(self.timeout, self._deadline - time.monotonic()))

    def _arm(self, held: socket.socket) -> None:
        """Let the next step of `held` take no longer than `left`; its failure is the socket's own kind."""
        if self.passed():
            raise TimeoutError("the deadline is over")
        held.settimeout(self._step())

    def sleep(self, seconds: float) -> None:
        time.sleep(min(seconds, self.left()))
        self.left()

    def reach(self) -> None:
        """Make the connection now, if there is none: no request is sent."""
        if self._open is None or self._open.sock is None:
            self._open = self.connect()

    def connect(self) -> HTTPConnection:
        """A new connection, on which nothing has been sent yet."""
        host, port = self.to.host, self.to.port
        loopback_only = self._context is None and seam.enabled("no_plaintext_off_loopback")
        if loopback_only and not (host == loopback.NAME or loopback.is_loopback_literal(host)):
            raise Failed(REFUSED, f"plaintext_off_loopback: nothing is sent over http:// to {host}")
        held = None
        try:
            held = self._dial()
            peer = held.getpeername()[0]
            if self._context is not None:
                self._arm(held)  # for the whole handshake
                # a ragged end raises: it is no end of an answer that its connection's end delimits
                held = self._context.wrap_socket(held, server_hostname=host, suppress_ragged_eofs=False)
        except (OSError, ValueError) as error:  # a name that cannot be looked up is a `ValueError`
            if held is not None:
                held.close()
            if self.passed():
                raise Failed(TIMEOUT, f"--timeout passed: {self.to} is not reached") from None
            # asking again will not make a certificate verify
            kind = Failed if isinstance(error, ssl.SSLCertVerificationError) else Lost
            raise kind(UNREACHABLE, f"{self.to} is unreachable: {error}") from None
        if loopback_only and not loopback.is_loopback_literal(peer):
            held.close()
            raise Failed(REFUSED, f"plaintext_off_loopback: {host} is not connected on loopback")
        if self._context is None:
            made = HTTPConnection(host, port)
        else:
            made = HTTPSConnection(host, port, context=self._context)
        made.auto_open = 0  # it never connects again by itself, past this method's checks
        made.sock = _Socket(held, self._arm)
        return made

    def _dial(self) -> socket.socket:
        """A socket connected to the first of the host's addresses that takes one."""
        failed: OSError | None = None
        for family, kind, protocol, _, where in self._addresses():
            made = None
            try:
                made = socket.socket(family, kind, protocol)
                self._arm(made)
                made.connect(where)
                made.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                return made
            except OSError as error:
                if made is not None:
                    made.close()
                failed = failed or error
        raise failed or OSError("the name has no address")

    def _addresses(self) -> list[Any]:
        """What the host's name leads to."""
        return aside(
            lambda: socket.getaddrinfo(self.to.host, self.to.port, type=socket.SOCK_STREAM),
            self.left(), "the name's lookup takes too long",
        )

    def open(
        self,
        method: str,
        path: str,
        *,
        headers: Mapping[str, str] | None = None,
        body: bytes | None = None,
        same: bool = False,
    ) -> HTTPResponse:
        """One request, and its answer's head; the body is the caller's to read, after which, unless it
        read all of it, the connection is closed. A redirect is no answer. With `same` the request goes on
        the connection that gave the last answer or not at all: another one may lead to another
        controller."""
        if self._open is None or self._open.sock is None:
            if same:
                raise Failed(
                    UNREACHABLE,
                    f"{self.to} closed the connection on which it said its controller id: nothing more was sent",
                )
            self._open = self.connect()
        try:
            self._open.request(method, path, body=body, headers=dict(headers or {}))
            answer = self._open.getresponse()
        except (OSError, HTTPException) as error:
            raise self.broken(error) from None
        if 300 <= answer.status < 400:
            self.close()
            raise Failed(UNREACHABLE, f"{self.to} answered a redirect ({answer.status}), which is never followed")
        return answer

    def read(self, answer: HTTPResponse) -> bytes:
        """The whole body of an answer that is no longer than a document."""
        try:
            read = answer.read(MAX_ANSWER + 1)
            if answer.length or len(read) > MAX_ANSWER:
                raise IncompleteRead(b"")
        except (OSError, HTTPException) as error:
            raise self.broken(error) from None
        return read

    def broken(self, error: Exception) -> Failed:
        """The connection is closed after `error`, and this is what is said of it."""
        self.close()
        if self.passed():
            return Failed(TIMEOUT, f"--timeout passed: {self.to} gave no whole answer")
        return Lost(UNREACHABLE, f"{self.to} gave no whole answer ({type(error).__name__})")

    def ask(
        self,
        method: str,
        path: str,
        *,
        headers: Mapping[str, str] | None = None,
        body: bytes | None = None,
        same: bool = False,
    ) -> tuple[int, bytes]:
        """One request and its whole answer, as `open` sends it."""
        answer = self.open(method, path, headers=headers, body=body, same=same)
        return answer.status, self.read(answer)

    def close(self) -> None:
        if self._open is not None:
            self._open.close()
            self._open = None
