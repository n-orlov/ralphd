"""The API listener's life, addresses and TLS (PRD Decisions 4-9).

Every case runs ``python -m ralphd.dist.controller <config>`` as a child process over an initialised
catalogue (``test_dist_worker_listener.Command``). A listener that dies later is closed inside the
child, by a thread that takes its port on standard input. The clients that are slow on purpose are
plain sockets of their own threads, so that only the controller's loop is what they could hold up; that
case runs the controller in this process, on a fake clock: a client that held the loop would hold it for
as long as it is slow, here until the case is over, and nothing would come meanwhile.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import select
import signal
import socket
import ssl
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake import manifests, needs, opening

needs.require_websockets()

from ralphd.dist import extra
from ralphd.dist.controller import api_listener, start
from ralphd.dist.protocol import codec, frames, transport
from ralphd.testing.distfake.clock import FakeClock
from tests.component.distributed.test_dist_admin import short  # noqa: F401 - fixtures
from tests.component.distributed.test_dist_tls import certificates, openssl  # noqa: F401 - fixtures
from tests.component.distributed.test_dist_worker_listener import Command
from tests.event_wait import scaled, wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

API = {"api_host": "127.0.0.1", "api_port": 0}
GENERATED = ("/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect", "/docs/", "/", "/api/v1")

# the command as ``python -m`` runs it, with a thread that obeys a line of standard input: a port,
# whose listener it closes, or ``signals``, which it answers with what the process does on two of them
_CHILD = """
import asyncio.base_events as base, os, runpy, signal, sys, threading
made = []
inner = base.BaseEventLoop.create_server

async def recorded(loop, *args, **kwargs):
    server = await inner(loop, *args, **kwargs)
    made.append((loop, server))
    return server

def obey():
    while True:
        said = os.read(0, 64).decode().strip()
        if not said:
            return
        if said == "signals":
            term = signal.getsignal(signal.SIGTERM) is signal.SIG_DFL
            own = signal.getsignal(signal.SIGINT)
            os.write(1, f"signals {term} {getattr(own, '__module__', None)}\\n".encode())
            continue
        for loop, server in made:
            if server.sockets and server.sockets[0].getsockname()[1] == int(said):
                loop.call_soon_threadsafe(server.close)

base.BaseEventLoop.create_server = recorded
threading.Thread(target=obey, daemon=True).start()
runpy.run_module("ralphd.dist.controller", run_name="__main__", alter_sys=True)
"""


@pytest.fixture
def command(short, capsys):  # noqa: F811
    made = Command(short)
    made.errors = short / "stderr"
    capsys.readouterr()
    return made


class Running:
    """A started controller: its process, what it printed and the ports it said."""

    def __init__(self, child: subprocess.Popen, errors: Path) -> None:
        self.child = child
        self.errors = errors
        self.printed = b""
        self.urls: list[str] = []

    def line(self) -> str:
        while b"\n" not in self.printed:
            ready, _, _ = select.select([self.child.stdout], [], [], wait_bound())
            assert ready, "the controller printed nothing"
            read = os.read(self.child.stdout.fileno(), 4096)
            assert read, f"the controller ended: {self.errors.read_text()}"
            self.printed += read
        line, _, self.printed = self.printed.partition(b"\n")
        return line.decode()

    def port(self, which: int) -> int:
        return int(self.urls[which].rsplit(":", 1)[1])

    def say(self, what: str) -> None:
        self.child.stdin.write(f"{what}\n".encode())
        self.child.stdin.flush()


@contextlib.contextmanager
def running(command: Command, argv: list[str] | None = None, *, api: bool = True):
    """The controller, its listeners open: ``urls`` is the worker listener's address, then the API's."""
    argv = argv or [sys.executable, "-c", _CHILD, str(command.config)]
    with command.errors.open("wb") as errors:
        child = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
            preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
        )
    with child:
        try:
            one = Running(child, command.errors)
            line = one.line()
            assert line.startswith("controller: listening on "), line
            one.urls.append(line.removeprefix("controller: listening on "))
            if api:
                line = one.line()
                assert line.startswith("controller: API listening on "), line
                one.urls.append(line.removeprefix("controller: API listening on "))
            yield one
        finally:
            child.kill()


def admin(command: Command, **request) -> dict:
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(wait_bound())
        client.connect(str(command.admin_socket))
        client.sendall(socket_line.line(request) + b"\n")
        with client.makefile("rb") as answers:
            return codec.decode(answers.readline())


def connected(port: int, *, context: ssl.SSLContext | None = None) -> socket.socket:
    client = socket.create_connection(("127.0.0.1", port), timeout=wait_bound())
    return client if context is None else context.wrap_socket(client, server_hostname="127.0.0.1")


def answer(client: socket.socket, request: bytes) -> tuple[int, dict[str, str]]:
    """The status and headers that `request` gets; the connection is closed after them."""
    with client:
        client.sendall(request)
        read = b""
        while chunk := client.recv(65536):
            read += chunk
    assert read, "no answer"
    head = read.partition(b"\r\n\r\n")[0].decode("latin-1").split("\r\n")
    headers = {name.lower(): value.strip() for name, _, value in (one.partition(":") for one in head[1:])}
    return int(head[0].split()[1]), headers


def request(path: str, *, method: str = "GET", headers: str = "") -> bytes:
    return f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n{headers}\r\n".encode()


def binds(command: Command) -> list[str]:
    """What the audit-hook child bound over TCP (``test_dist_worker_listener``)."""
    return [line for line in command.logged().splitlines() if line.startswith("bind (")]


# ---- the life of the listeners ---------------------------------------------------------------------


@pytest.mark.parametrize("with_api", [False, True], ids=["no_api_address", "api_address"])
def test_an_api_listener_exists_only_with_an_address_and_the_socket_answers(command, with_api) -> None:
    command.configure(**(API if with_api else {}))
    audited = command.argv()  # logs what the start binds

    with running(command, audited, api=with_api) as one:
        assert admin(command, verb="nodes")["ok"] is True
        if with_api:
            assert one.urls[1].startswith("http://127.0.0.1:")
            assert answer(connected(one.port(1)), request("/docs"))[0] == 404
        assert len(binds(command)) == (2 if with_api else 1)
        one.child.kill()
        assert one.printed + one.child.stdout.read() == b""


@pytest.mark.parametrize("key", ["listen_port", "api_port"], ids=["worker_listener", "api_listener"])
def test_a_listener_that_cannot_open_ends_the_controller(command, key) -> None:
    with socket.create_server(("127.0.0.1", 0)) as taken:
        command.configure(**API | {key: taken.getsockname()[1]})

        ended = subprocess.run(command.argv(), capture_output=True, text=True, timeout=wait_bound(), check=False)

    assert (ended.returncode, ended.stdout) == (start.EXIT_REFUSED, ""), ended.stderr
    assert ended.stderr.startswith("controller: ") and "already in use" in ended.stderr, ended.stderr


async def welcomed_worker(command: Command, url: str):
    """node-a's link, registered and welcomed: the connection and its welcome."""
    registered = await asyncio.to_thread(admin, command, verb="register", node="node-a", identity="inst-a")
    assert registered["ok"] is True
    connection = await transport.dial(f"ws://{url}", open_timeout=wait_bound())
    hello = manifests.hello(catalogue=None, generation=None)
    async with asyncio.timeout(wait_bound()):
        await opening.say_hello(connection, hello)  # the opening, then the hello
        welcome = frames.decode_frame(await connection.recv(), sender=frames.CONTROLLER)
    assert welcome["type"] == "welcome", welcome
    return connection, welcome


@pytest.mark.parametrize("which", [0, 1], ids=["worker_listener", "api_listener"])
async def test_a_listener_that_dies_later_ends_the_controller(command, which) -> None:
    command.configure(**API)

    with running(command) as one, socket.socket(socket.AF_UNIX) as idle_admin:
        # clients that will never close: an admin's, an API's and a worker's that answers nothing
        idle_admin.connect(str(command.admin_socket))
        with connected(one.port(1)) as half_said:
            half_said.sendall(b"GET /docs HTTP/1.1\r\n")
            connection, _ = await welcomed_worker(command, one.urls[0])
            connection.transport.pause_reading()

            one.say(str(one.port(which)))

            status = await asyncio.to_thread(one.child.wait, wait_bound())
            connection.transport.abort()

    named = ("worker listener", "API listener")[which]
    assert status == start.EXIT_REFUSED
    assert f"controller: the {named} stopped serving\n" in command.errors.read_text()


def test_the_api_takes_no_signal_from_the_controller(command) -> None:
    seen = {}
    for with_api in (False, True):
        command.configure(**(API if with_api else {}))
        with running(command, api=with_api) as one:
            one.say("signals")
            seen[with_api] = one.line()

    assert seen[True] == seen[False] and seen[True].startswith("signals True "), seen


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM], ids=["sigint", "sigterm"])
def test_a_signal_ends_a_controller_with_an_api_and_its_clients_as_one_without(command, number) -> None:
    ended = {}
    for with_api in (False, True):
        command.configure(**(API if with_api else {}))
        with running(command, api=with_api) as one, socket.socket(socket.AF_UNIX) as idle_admin:
            idle_admin.connect(str(command.admin_socket))
            with connected(one.port(1)) if with_api else contextlib.nullcontext() as half_said:
                if with_api:
                    half_said.sendall(b"GET /docs HTTP/1.1\r\n")
                one.child.send_signal(number)
                ended[with_api] = one.child.wait(wait_bound())

    assert ended[True] == ended[False] != 0, ended


@pytest.mark.parametrize("module", extra.MODULES)
def test_a_controller_with_an_api_and_no_extra_exits_naming_the_extra(command, module) -> None:
    command.configure(**API)
    blocked = "import runpy, sys\nsys.modules[sys.argv.pop(1)] = None\n" \
        "runpy.run_module('ralphd.dist.controller', run_name='__main__', alter_sys=True)\n"

    ended = subprocess.run(
        [sys.executable, "-c", blocked, module, str(command.config)],
        capture_output=True, text=True, timeout=wait_bound(), check=False,
    )

    assert (ended.returncode, ended.stdout) == (extra.EXIT_REFUSED, "")
    assert f"the module {module} is missing: install the dist extra" in ended.stderr


# ---- what it answers -------------------------------------------------------------------------------


def test_no_generated_route_no_cookie_no_cors_and_nothing_of_a_request_in_the_output(command) -> None:
    command.configure(**API)
    cross_origin = "Origin: http://node-b\r\nCookie: a=b\r\n"
    preflight = cross_origin + "Access-Control-Request-Method: POST\r\n"
    said = "rdc_t_said_by_the_caller"
    asked = [request(path) for path in GENERATED]
    asked += [request(path, headers=cross_origin) for path in GENERATED]
    asked += [request(path, method="OPTIONS", headers=preflight) for path in GENERATED]
    asked.append(request(f"/docs?token={said}", headers=f"Authorization: Bearer {said}\r\n"))

    with running(command) as one:
        answers = [answer(connected(one.port(1)), each) for each in asked]
        one.child.kill()
        printed = one.printed + one.child.stdout.read()

    for each, (status, headers) in zip(asked, answers, strict=True):
        assert status == (403 if b"\r\nOrigin: " in each else 404), each
        assert not [name for name in headers if name.startswith("access-control-")], each
        assert not {"set-cookie", "server", "location"} & headers.keys(), each
    assert said.encode() not in printed + command.errors.read_bytes()


# ---- TLS and the address ---------------------------------------------------------------------------


def tls(certificates: Path, name: str = "loopback", key: str | None = None) -> dict[str, str]:  # noqa: F811
    return {
        "api_tls_cert_file": str(certificates / f"{name}.pem"),
        "api_tls_key_file": str(certificates / f"{key or name}.key"),
    }


def token_auth(command: Command) -> dict[str, str]:
    return {"auth": "token", "first_admin_file": str(command.data / "first-admin")}


@pytest.mark.parametrize("host", ["127.0.0.1", "0.0.0.0"], ids=["loopback", "off_loopback"])
def test_the_api_serves_tls_from_its_own_certificate(command, certificates, host) -> None:  # noqa: F811
    named = {"api_host": host, "api_host_names": ["127.0.0.1"]}  # what this client calls the listener
    command.configure(**API | named | tls(certificates) | token_auth(command))
    trusting = ssl.create_default_context(cafile=certificates / "ca.pem")

    with running(command) as one:
        assert one.urls[1].startswith(f"https://{host}:")
        assert answer(connected(one.port(1), context=trusting), request("/docs"))[0] == 404
        with connected(one.port(1)) as plain:  # no answer in clear
            plain.sendall(request("/docs"))
            with contextlib.suppress(ConnectionResetError):
                assert not plain.recv(65536).startswith(b"HTTP/")
        # the worker listener has its own keys, and none are named: it answers in clear
        assert answer(connected(one.port(0)), request("/"))[0] == 426

    assert "warning" not in command.errors.read_text()


def test_an_api_off_loopback_without_a_certificate_is_refused(command) -> None:
    command.configure(**API | {"api_host": "0.0.0.0"} | token_auth(command))

    command.refused("controller: bad config: api_tls_cert_file is missing", start.EXIT_BAD_CONFIG)


def test_the_proxy_option_opens_an_api_off_loopback_and_warns_at_each_start(command) -> None:
    proxy = {"api_host": "0.0.0.0", "api_host_names": ["127.0.0.1"], "api_plaintext_behind_tls_proxy": True}
    command.configure(**API | proxy | token_auth(command))

    for _ in range(2):
        with running(command) as one:
            assert answer(connected(one.port(1)), request("/docs"))[0] == 404
            warned = command.errors.read_text()
            assert "api_plaintext_behind_tls_proxy is set for the API listener at " + one.urls[1] in warned


@pytest.mark.parametrize("files", ["no_such_file", "another_key", "a_passphrase", "no_pem"])
def test_tls_files_that_cannot_be_used_are_refused_before_anything_opens(command, certificates, files) -> None:  # noqa: F811
    if files == "a_passphrase":
        openssl(certificates, "pkey", "-in", "loopback.key", "-aes256", "-passout", "pass:kept", "-out", "locked.key")
    (certificates / "no-pem.pem").write_text("nothing\n")
    named = {
        "no_such_file": tls(certificates, "absent"),
        "another_key": tls(certificates, key="elsewhere"),
        "a_passphrase": tls(certificates, key="locked"),
        "no_pem": tls(certificates, "no-pem", key="loopback"),
    }
    command.configure(**API | named[files])

    command.refused(
        "controller: bad config: api_tls_cert_file and api_tls_key_file cannot be used: ", start.EXIT_BAD_CONFIG
    )


# ---- slow clients and the worker's link ------------------------------------------------------------

# on the fake clock, so these are not waited out
INTERVAL = 5
DEADLINE = 30 * INTERVAL
# as close to an interval as a test gets without passing it
SHORT = 1 / 1024  # exact in binary, so the advances add up to whole intervals


def trickle(port: int, stop: threading.Event, sent: list[int], answered: list[bool]) -> None:
    """A request one byte at a time, never finished."""
    with connected(port) as client:
        client.sendall(b"GET /docs HTTP/1.1\r\nX-Slow: ")
        while not stop.wait(0.01):
            client.sendall(b"a")
            sent.append(1)
        answered.append(bool(select.select([client], [], [], 0)[0]))


def never_read(port: int, stop: threading.Event, stuck: threading.Event) -> None:
    """Requests one after another and no answer read, until the listener takes no more."""
    with socket.socket() as client:
        client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        client.settimeout(scaled(2.0))
        client.connect(("127.0.0.1", port))
        asked = b"GET /docs HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n" * 200
        while not stop.is_set():
            try:
                client.sendall(asked)
            except TimeoutError:
                stuck.set()
                stop.wait()


class Link:
    """What node-a's link receives."""

    def __init__(self, connection) -> None:
        self.connection = connection
        self.came: list[frames.Frame] = []
        self.more = asyncio.Event()

    async def read(self) -> None:
        while True:
            message = await transport.recv_text(self.connection)
            self.came.append(frames.decode_frame(message, sender=frames.CONTROLLER))
            self.more.set()

    def of(self, frame_type: str) -> list[frames.Frame]:
        return [frame for frame in self.came if frame.type == frame_type]

    async def until(self, found) -> None:
        async with asyncio.timeout(wait_bound()):
            while not found():
                self.more.clear()
                await self.more.wait()

    async def send(self, frame_type: str, **fields) -> None:
        await transport.send_text(self.connection, frames.encode_frame(frame_type, **fields).decode())


async def beside_slow_clients(command: Command, clock: FakeClock, urls: list[str]) -> None:
    """node-a's link beside both clients: a heartbeat at each interval and not before, and each event
    committed and acknowledged while the clock stands."""
    connection, _ = await welcomed_worker(command, urls[0])
    link = Link(connection)
    reading = asyncio.create_task(link.read())
    stop, stuck, trickled, answered = threading.Event(), threading.Event(), [], []
    api = int(urls[1].rsplit(":", 1)[1])
    clients = [
        threading.Thread(target=trickle, args=(api, stop, trickled, answered), daemon=True),
        threading.Thread(target=never_read, args=(api, stop, stuck), daemon=True),
    ]
    try:
        submitted = await asyncio.to_thread(admin, command, verb="submit", run="run-1", payload={}, node="node-a")
        assert submitted["ok"] is True
        await link.until(lambda: link.of("assignment"))
        [assignment] = link.of("assignment")
        of_the_link = {"link": assignment["link"], "attempt": assignment["attempt"]}
        of_the_run = {"run": "run-1", "epoch": 1, "assignment": assignment["assignment"]}
        applied = [{"number": assignment["number"], "disposition": "applied"}]
        await link.send("link_ack", **of_the_link, dispositions=applied)
        await link.send("accepted", **of_the_link, number=1, **of_the_run)
        for client in clients:
            client.start()
        assert await asyncio.to_thread(stuck.wait, wait_bound()), "the listener reads on"

        for beat in range(1, 6):
            clock.advance(INTERVAL - SHORT)
            await link.send(
                "events", **of_the_link, number=beat + 1, **of_the_run,
                events=[{"seq": beat, "content": {"n": beat}}],
            )
            await link.until(lambda beat=beat: any(ack["position"] >= beat for ack in link.of("event_ack")))
            # one queued before the commit's ack would have come before it
            assert len(link.of("heartbeat")) == beat - 1
            clock.advance(SHORT)
            await link.until(lambda beat=beat: len(link.of("heartbeat")) == beat)
    finally:
        stop.set()
        for client in clients:
            if client.ident is not None:
                await asyncio.to_thread(client.join, wait_bound())
        reading.cancel()
        connection.transport.abort()

    assert trickled and answered == [False] and not any(client.is_alive() for client in clients)


def test_slow_api_clients_do_not_delay_a_workers_heartbeats_and_commits(command, capsys) -> None:
    command.configure(**API | {"heartbeat_interval": INTERVAL, "heartbeat_deadline": DEADLINE})
    clock = FakeClock()
    printed: list[str] = []

    def listening():
        printed.append(capsys.readouterr().out)
        lines = "".join(printed).splitlines()
        return [line.rsplit(" ", 1)[1] for line in lines] if len(lines) == 2 else None

    async def serve(controller, config, ledger) -> None:
        controller.clock = clock  # before anything is timed by it
        serving = asyncio.create_task(start.serve_forever(controller, config, ledger))
        try:
            urls = await wait_for_event_async(listening, what="the controller to listen")
            await beside_slow_clients(command, clock, urls)
        except OSError as exc:  # `start.main` would take it for a listener's own
            raise AssertionError("the scenario failed") from exc
        finally:
            serving.cancel()
            await asyncio.wait({serving})

    assert start.main([str(command.config)], serve=serve) == 0


async def test_an_answer_says_when_its_connection_is_over_and_drops_that_one_alone() -> None:
    scopes = []

    async def app(scope, receive, send) -> None:
        scopes.append(scope)
        headers = [(b"connection", b"close"), (b"content-length", b"%d" % (16 << 20))]
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        # at once with the web server, though it is more than the two sockets hold
        await send({"type": "http.response.body", "body": bytes(16 << 20)})

    listener = await api_listener.open_listener(app, "127.0.0.1", 0, ssl=None)
    clients = []
    try:
        for asked in (1, 2):  # clients that read nothing
            clients.append(await asyncio.open_connection("127.0.0.1", int(listener.url.rsplit(":", 1)[1])))
            clients[-1][1].write(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            await wait_for_event_async(lambda: len(scopes) == asked or None, what="the request")
        for _ in range(50):
            await asyncio.sleep(0)
        first, second = scopes
        assert not first["ralphd.gone"]() and not second["ralphd.gone"]()

        first["ralphd.abort"]()
        await wait_for_event_async(lambda: first["ralphd.gone"]() or None, what="the connection to be dropped")
        first["ralphd.abort"]()  # of a connection that is over: nothing

        assert not second["ralphd.gone"]()
        whole = await asyncio.wait_for(clients[1][0].read(), wait_bound())
        assert len(whole.partition(b"\r\n\r\n")[2]) == 16 << 20
        await wait_for_event_async(lambda: second["ralphd.gone"]() or None, what="the connection to be over")
    finally:
        for _, writer in clients:
            writer.close()
        await listener.close()
