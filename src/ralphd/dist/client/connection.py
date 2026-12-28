"""One HTTP connection to a controller (PRD Decision 8, G.1), of the standard library's ``http.client``.

Over plain ``http://`` nothing at all is sent but to a loopback address literal or to ``localhost``, and to
that only where the address connected to is loopback [``no_plaintext_off_loopback``], on the first
connection and every one after it. Over ``https://`` the certificate and the hostname are always verified,
against the system store or the CA file alone. No redirect is followed and no proxy is used, whatever the
environment sets.

A command may have a deadline (``--timeout``): no connection, wait or read goes on past it.
"""

from __future__ import annotations

import contextlib
import socket
import ssl
import time
from collections.abc import Mapping
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException, HTTPResponse, HTTPSConnection, IncompleteRead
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


class Connection:
    """The connection to one address, made when it is first needed and again when it has been closed."""

    def __init__(self, to: Address, *, ca_file: str | None = None, timeout: float = SOCKET_TIMEOUT) -> None:
        self.to = to
        self.timeout = timeout
        self._context: ssl.SSLContext | None = None
        self._open: HTTPConnection | None = None
        self._socket: socket.socket | None = None  # of the last request, which its answer is read from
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

    def left(self) -> float:
        """The seconds one step may take now; once the deadline is over there are none."""
        if self.passed():
            raise Failed(TIMEOUT, "--timeout passed")
        return self.timeout if self._deadline is None else min(self.timeout, self._deadline - time.monotonic())

    def arm(self) -> None:
        """Let the next read of the last answer take no longer than `left`."""
        left = self.left()
        if self._socket is not None:
            with contextlib.suppress(OSError):
                self._socket.settimeout(left)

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
        timeout = self.left()
        if self._context is None:
            made = HTTPConnection(host, port, timeout=timeout)
        else:
            made = HTTPSConnection(host, port, timeout=timeout, context=self._context)
        made.auto_open = 0  # it never connects again by itself, past this method's checks
        try:
            made.connect()
            peer = made.sock.getpeername()[0]
        except (OSError, ValueError) as error:  # a name that cannot be looked up is a `ValueError`
            made.close()
            if self.passed():
                raise Failed(TIMEOUT, f"--timeout passed: {self.to} is not reached") from None
            # asking again will not make a certificate verify
            kind = Failed if isinstance(error, ssl.SSLCertVerificationError) else Lost
            raise kind(UNREACHABLE, f"{self.to} is unreachable: {error}") from None
        if loopback_only and not loopback.is_loopback_literal(peer):
            made.close()
            raise Failed(REFUSED, f"plaintext_off_loopback: {host} is not connected on loopback")
        return made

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
        self._socket = self._open.sock
        self.arm()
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
