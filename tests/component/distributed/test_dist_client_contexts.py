"""The client's contexts, credentials and transport (PRD G.1, Decision 8).

The client runs in the test's process over an environment of its own, so that its home, its context file
and its variables are the case's. The controllers it asks here are listeners of the test that keep every
byte each connection sends, so that "nothing was sent" is read off the other end. A last pair of cases
runs ``python -m ralphd.dist.client whoami`` against the real controller, under both kinds of ``auth``.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import socketserver
import ssl
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.client import cli, contexts, failure
from tests.component.distributed.test_dist_admin import short  # noqa: F401 - fixtures
from tests.component.distributed.test_dist_api_listener import API, command, running, tls, token_auth  # noqa: F401
from tests.component.distributed.test_dist_guards_dial import NAME, connected_away, resolve_to_loopback
from tests.component.distributed.test_dist_tls import certificates  # noqa: F401 - fixtures
from tests.event_wait import scaled, wait_bound

pytestmark = pytest.mark.component

ID = "0123456789abcdef0123456789abcdef"
TOKEN = "ralphd_" + "-".join(("held", "by", "a", "file"))  # no real token: the listeners take any


class _Exchange(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        controller: Listener = self.server.listener  # type: ignore[attr-defined]
        connection = self.request
        connection.settimeout(wait_bound())
        sent: list[bytes] = []
        controller.connections.append(sent)
        try:
            if controller.tls is not None:
                connection = controller.tls.wrap_socket(connection, server_side=True)
            head = b""
            while read := connection.recv(65536):
                sent.append(read)
                head += read
                while b"\r\n\r\n" in head:  # the client's requests have no body
                    request, _, head = head.partition(b"\r\n\r\n")
                    connection.sendall(controller.answer(request.decode("latin-1").split("\r\n")))
                    if controller.closes is not None:
                        return
        except (ConnectionError, ssl.SSLError, TimeoutError):
            pass


class Listener:
    """A controller of the test's own: it answers ``meta`` and ``whoami``, or `redirect`s, and keeps what
    each connection sent."""

    def __init__(self, *, controller_id: str = ID, tls_context: ssl.SSLContext | None = None) -> None:
        self.controller_id = controller_id
        self.tls = tls_context
        self.redirect: tuple[str, str] | None = None  # the path that is redirected, and to where
        self.closes: str | None = None  # each answer ends its connection, which it has "said" or not
        self.successor: str | None = None  # the id of the controller that answers after the first answer
        self.connections: list[list[bytes]] = []
        self.requests: list[tuple[str, dict[str, str]]] = []  # path and headers
        self.port = 0

    @property
    def url(self) -> str:
        return f"{'http' if self.tls is None else 'https'}://127.0.0.1:{self.port}"

    @property
    def received(self) -> bytes:
        return b"".join(piece for sent in self.connections for piece in sent)

    def credentials(self) -> list[str]:
        return [headers["authorization"] for _, headers in self.requests if "authorization" in headers]

    def answer(self, lines: list[str]) -> bytes:
        path = lines[0].split()[1]
        headers = {name.lower(): value.strip() for name, _, value in (one.partition(":") for one in lines[1:])}
        self.requests.append((path, headers))
        if self.redirect is not None and path == self.redirect[0]:
            status, document, extra = "307 Temporary Redirect", {}, f"Location: {self.redirect[1]}\r\n"
        else:
            status, extra = "200 OK", ""
            document = (
                {"controller_id": self.controller_id}
                if path == "/api/v1/meta"
                else {"id": "1", "name": "one", "role": "viewer"}
            )
        body = json.dumps(document).encode()
        self.controller_id = self.successor or self.controller_id
        if self.closes == "said":
            extra += "Connection: close\r\n"
        return f"HTTP/1.1 {status}\r\nContent-Length: {len(body)}\r\n{extra}\r\n".encode() + body


@contextlib.contextmanager
def listening(**made):
    controller = Listener(**made)
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Exchange)
    server.daemon_threads = True
    server.listener = controller  # type: ignore[attr-defined]
    controller.port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield controller
    finally:
        server.shutdown()
        server.server_close()  # joins no daemon thread; each ends with its client


def server_tls(certificates: Path, name: str = "loopback") -> ssl.SSLContext:  # noqa: F811
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificates / f"{name}.pem", certificates / f"{name}.key")
    return context


class Client:
    """``python -m ralphd.dist.client`` in this process, for a user whose home is `root`."""

    def __init__(self, root: Path) -> None:
        self.home = root / "home"
        self.env = {"HOME": str(self.home)}
        self.file = self.home / ".config" / "ralphd" / "contexts.json"
        self.root = root
        self.said = ""
        self.printed = ""

    def __call__(self, *argv: str, **env: str) -> int:
        out, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(errors):
            status = cli.main(argv, self.env | env)
        self.printed, self.said = out.getvalue(), errors.getvalue()
        return status

    def token_file(self, token: str = TOKEN, name: str = "token", mode: int = 0o600) -> str:
        path = self.root / name
        path.write_text(f"{token}\n")
        path.chmod(mode)
        return str(path)

    def context(self, name: str, url: str, *, use: bool = True, **more: str) -> None:
        options = [part for key, value in more.items() for part in (f"--{key.replace('_', '-')}", value)]
        assert self("context", "add", name, "--url", url, *options) == failure.DONE, self.said
        if use:
            assert self("context", "use", name) == failure.DONE, self.said

    def held(self) -> dict:
        return json.loads(self.file.read_text())


@pytest.fixture
def client(tmp_path) -> Client:
    return Client(tmp_path)


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


# ---- the context file --------------------------------------------------------------------------------


@pytest.mark.parametrize("umask", [0o022, 0o000, 0o277], ids=["usual", "open", "closing"])
def test_the_contexts_are_one_closed_file_in_a_directory_made_closed(client, umask) -> None:
    (client.home / ".config").mkdir(parents=True)
    previous = os.umask(umask)
    try:
        token = client.token_file()
        client.context("one", "http://127.0.0.1:1", token_file=token)
        client.context("two", "https://controller.example", ca_file="ca.pem", use=False)
    finally:
        os.umask(previous)

    assert (mode(client.file.parent), mode(client.file)) == (0o700, 0o600)
    assert [path.name for path in client.file.parent.iterdir()] == ["contexts.json"]
    assert TOKEN not in client.file.read_text()
    held = client.held()
    assert held["current"] == "one"
    assert held["contexts"]["one"] == {
        "url": "http://127.0.0.1:1", "ca_file": None, "token_file": token, "controller_id": None,
    }
    assert held["contexts"]["two"]["ca_file"] == os.path.abspath("ca.pem")

    assert client("context", "ls") == failure.DONE
    first, second = client.printed.splitlines()
    assert first.startswith("* one  http://127.0.0.1:1") and f"token_file={token}" in first
    assert second.startswith("  two  https://controller.example")
    assert client("context", "ls", "--json") == failure.DONE
    assert json.loads(client.printed)["current"] == "one"

    assert client("context", "rm", "one") == failure.DONE
    assert (client.held()["current"], sorted(client.held()["contexts"])) == (None, ["two"])
    assert client("context", "use", "one") == failure.USAGE
    assert client("context", "rm", "one") == failure.USAGE


@pytest.mark.parametrize("found", [0o755, 0o700, 0o770], ids=oct)
def test_a_directory_that_is_there_keeps_its_mode(client, found) -> None:
    client.file.parent.mkdir(parents=True)
    client.file.parent.chmod(found)

    client.context("one", "http://127.0.0.1:1")

    assert (mode(client.file.parent), mode(client.file)) == (found, 0o600)


def test_the_config_directory_is_xdg_config_home_where_it_is_absolute(client, tmp_path) -> None:
    client.env["XDG_CONFIG_HOME"] = str(tmp_path / "xdg" / "config")
    client.context("one", "http://127.0.0.1:1")

    assert (tmp_path / "xdg" / "config" / "ralphd" / "contexts.json").is_file() and not client.file.exists()
    assert contexts.directory({"HOME": "/a/home", "XDG_CONFIG_HOME": "relative"}) == "/a/home/.config/ralphd"


@pytest.mark.parametrize(
    "argv, status",
    [
        (["context", "add", "a/b", "--url", "http://127.0.0.1:1"], failure.USAGE),
        (["context", "add", "one", "--url", "ftp://127.0.0.1"], failure.USAGE),
        (["context", "add", "one", "--url", f"http://{TOKEN}@127.0.0.1"], failure.USAGE),
        (["context", "add", "one", "--url", f"http://127.0.0.1/?token={TOKEN}"], failure.USAGE),
        (["context", "add", "one", "--url", "http://127.0.0.1/under"], failure.USAGE),
        (["context", "add", "one", "--url", "http://127.0.0.1", "--ca-file", "ca.pem"], failure.USAGE),
        (["--token", TOKEN, "whoami"], failure.USAGE),
        (["whoami", "--token", TOKEN], failure.USAGE),
        ([TOKEN], failure.USAGE),
        (["whoami", f"--json={TOKEN}"], failure.USAGE),
        (["--controller", "http://127.0.0.1:1", "context", "ls"], failure.USAGE),
        (["whoami"], failure.USAGE),  # no controller at all
        (["--controller", "nobody", "whoami"], failure.USAGE),
    ],
)
def test_what_is_refused_of_the_command_line_says_no_token(client, argv, status) -> None:
    assert client(*argv) == status
    assert TOKEN not in client.said + client.printed and not client.file.exists()


def test_a_context_is_not_replaced_and_a_broken_file_is_said(client) -> None:
    client.context("one", "http://127.0.0.1:1")

    assert client("context", "add", "one", "--url", "http://127.0.0.1:2") == failure.REFUSED
    assert client.held()["contexts"]["one"]["url"] == "http://127.0.0.1:1"
    client.file.write_text('{"version": 1, "current": "two", "contexts": {}}')
    assert client("whoami") == failure.USAGE
    assert "is no context file" in client.said


def test_a_controller_whose_id_has_changed_gets_no_credential(client) -> None:
    with listening() as controller:
        client.context("one", controller.url, token_file=client.token_file())
        assert client("whoami") == failure.DONE, client.said
        assert client.held()["contexts"]["one"]["controller_id"] == ID
        assert client("whoami") == failure.DONE, client.said
        assert [path for path, _ in controller.requests] == ["/api/v1/meta", "/api/v1/whoami"] * 2
        assert controller.credentials() == [f"Bearer {TOKEN}"] * 2  # and none with a `meta`
        assert len(controller.connections) == 2  # each request where the id was said

        controller.controller_id = "f" * 32
        controller.requests.clear()
        assert client("whoami") == failure.REFUSED
        assert "controller_changed" in client.said
        assert client("--token-file", client.token_file(name="other"), "whoami") == failure.REFUSED
        assert [path for path, _ in controller.requests] == ["/api/v1/meta"] * 2 and not controller.credentials()
    assert client.held()["contexts"]["one"]["controller_id"] == ID


@pytest.mark.parametrize("closes", ["said", "not_said"])
def test_no_connection_but_the_one_that_said_the_id_gets_a_credential(client, closes) -> None:
    with listening() as controller:
        client.context("one", controller.url, token_file=client.token_file())
        controller.closes = closes
        for known in (None, ID):  # a context that meets its controller, and one that knows it
            assert client.held()["contexts"]["one"]["controller_id"] == known
            controller.controller_id, controller.successor = ID, "f" * 32
            controller.requests.clear()
            controller.connections.clear()

            assert client("whoami") == failure.UNREACHABLE

            # the other controller, which any further connection leads to, hears nothing at all
            assert [path for path, _ in controller.requests] == ["/api/v1/meta"]
            assert len(controller.connections) == 1 and not controller.credentials()
            if closes == "said":
                assert "closed the connection" in client.said


# ---- the order of choice -------------------------------------------------------------------------------


def test_the_controller_is_the_option_else_the_variable_else_the_current_context(client) -> None:
    with listening() as current, listening() as variable, listening() as option:
        client.context("one", current.url)
        client.context("two", option.url, use=False)

        assert client("whoami") == failure.DONE
        assert client("whoami", RALPHD_CONTROLLER=variable.url) == failure.DONE
        assert client("--controller", "two", "whoami", RALPHD_CONTROLLER=variable.url) == failure.DONE
        assert client("--controller", option.url, "whoami", RALPHD_CONTROLLER=variable.url) == failure.DONE

        assert [len(one.requests) for one in (current, variable, option)] == [2, 1, 3]


def test_the_credential_is_the_option_else_the_variable_else_the_context_s_file(client) -> None:
    with listening() as controller:
        client.context("one", controller.url, token_file=client.token_file("of_the_context"))
        option = client.token_file("of_the_option", "option")

        assert client("whoami") == failure.DONE
        assert client("whoami", RALPHD_TOKEN="of_the_variable") == failure.DONE
        assert client("--token-file", option, "whoami", RALPHD_TOKEN="of_the_variable") == failure.DONE

        assert controller.credentials() == [
            "Bearer of_the_context", "Bearer of_the_variable", "Bearer of_the_option",
        ]


def test_a_context_named_takes_its_own_token_and_its_url_takes_it_only_when_it_is_current(client) -> None:
    with listening() as one, listening() as two:
        client.context("one", one.url, token_file=client.token_file("of_one", "one"))
        client.context("two", two.url, token_file=client.token_file("of_two", "two"), use=False)

        assert client("--controller", "two", "whoami") == failure.DONE
        assert client("--controller", f"{one.url}/", "whoami") == failure.DONE  # the current one's URL
        assert client("--controller", two.url, "whoami") == failure.DONE  # not the current one's

        assert one.credentials() == ["Bearer of_one"]
        assert two.credentials() == ["Bearer of_two"]
        assert len(two.requests) == 3


@pytest.mark.parametrize("opened", [0o640, 0o604, 0o620, 0o610], ids=oct)
def test_a_token_file_open_to_others_is_refused_and_nothing_is_sent(client, opened) -> None:
    with listening() as controller:
        path = client.token_file(mode=opened)
        client.context("one", controller.url, token_file=path)
        for argv in (["whoami"], ["--token-file", path, "whoami"]):
            assert client(*argv) == failure.USAGE
            assert "open to group or others" in client.said and TOKEN not in client.said
        assert controller.connections == []


@pytest.mark.parametrize("text", ["", " \n", "two words", "one\ntwo", "a" * 5000, "töken"])
def test_what_holds_no_token_is_refused_and_not_said(client, text) -> None:
    with listening() as controller:
        client.context("one", controller.url)
        for argv, env in (
            (["whoami"], {"RALPHD_TOKEN": text}),
            (["--token-file", client.token_file(text), "whoami"], {}),
        ):
            assert client(*argv, **env) == failure.USAGE
            assert "holds no token" in client.said and "two" not in client.said
        assert controller.connections == []


def test_a_token_file_that_is_no_file_or_is_not_there_is_refused(client, tmp_path) -> None:
    os.mkfifo(tmp_path / "pipe", 0o600)
    for path, said in ((tmp_path / "pipe", "is no file"), (tmp_path / "gone", "cannot be read")):
        assert client("--controller", "http://127.0.0.1:1", "--token-file", str(path), "whoami") == failure.USAGE
        assert said in client.said


# ---- the transport --------------------------------------------------------------------------------------


@pytest.mark.parametrize("host", ["0.0.0.0", NAME, "localhost"], ids=["wildcard", "a_name", "localhost_elsewhere"])
def test_nothing_is_sent_in_clear_off_loopback(client, monkeypatch, host) -> None:
    with listening() as controller:
        resolve_to_loopback(monkeypatch, NAME, "localhost")
        connected_away(monkeypatch, controller.port)
        url = f"http://{host}:{controller.port}"
        client.context("one", url, token_file=client.token_file())

        for _ in ("the first time", "and again"):
            assert client("whoami") == failure.REFUSED
            assert "plaintext_off_loopback" in client.said
        # an address refused by its spelling gets no connection; `localhost` one that carries nothing
        assert (controller.received, controller.requests) == (b"", [])
        assert len(controller.connections) <= (2 if host == "localhost" else 0)


def test_localhost_that_is_loopback_is_asked(client, monkeypatch) -> None:
    with listening() as controller:
        resolve_to_loopback(monkeypatch, "localhost")
        assert client("--controller", f"http://localhost:{controller.port}", "whoami") == failure.DONE, client.said


@pytest.mark.parametrize("secure", [False, True], ids=["http", "https"])
def test_the_environment_s_proxies_are_not_used(client, monkeypatch, certificates, secure) -> None:  # noqa: F811
    context = server_tls(certificates) if secure else None
    with listening(tls_context=context) as controller, listening() as proxy:
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
            monkeypatch.setenv(name, proxy.url)
            monkeypatch.setenv(name.lower(), proxy.url)
        more = {"ca_file": str(certificates / "ca.pem")} if secure else {}
        client.context("one", controller.url, token_file=client.token_file(), **more)

        assert client("whoami", **dict(os.environ) | client.env) == failure.DONE, client.said

        assert proxy.connections == [] and len(controller.requests) == 2


@pytest.mark.parametrize("redirected", ["/api/v1/meta", "/api/v1/whoami"])
def test_no_redirect_is_followed(client, redirected) -> None:
    with listening() as controller, listening() as elsewhere:
        controller.redirect = (redirected, f"{elsewhere.url}{redirected}")
        client.context("one", controller.url, token_file=client.token_file())

        assert client("whoami") == failure.UNREACHABLE
        assert "redirect" in client.said
        assert elsewhere.connections == []
        assert controller.requests[-1][0] == redirected


@pytest.mark.parametrize(
    "name, ca",
    [("loopback", "other-ca"), ("loopback", None), ("elsewhere", "ca"), ("expired", "ca")],
    ids=["another_ca", "not_in_the_system_store", "another_name", "expired"],
)
def test_a_certificate_that_does_not_verify_is_sent_no_request(client, certificates, name, ca) -> None:  # noqa: F811
    with listening(tls_context=server_tls(certificates, name)) as controller:
        more = {} if ca is None else {"ca_file": str(certificates / f"{ca}.pem")}
        client.context("one", controller.url, token_file=client.token_file(), **more)

        assert client("whoami") == failure.UNREACHABLE
        assert "CERTIFICATE_VERIFY_FAILED" in client.said
        assert (controller.received, controller.requests) == (b"", [])
        assert len(controller.connections) == 1


def test_a_ca_file_that_cannot_be_loaded_and_a_controller_that_is_not_there(client, tmp_path) -> None:
    client.context("one", "https://127.0.0.1:1", ca_file=str(tmp_path / "gone.pem"))
    assert client("whoami") == failure.USAGE
    with socket.create_server(("127.0.0.1", 0)) as gone:
        port = gone.getsockname()[1]
    assert client("--controller", f"http://127.0.0.1:{port}", "whoami") == failure.UNREACHABLE
    assert client("--controller", "https://no..name", "whoami") == failure.UNREACHABLE


# ---- against the controller ---------------------------------------------------------------------------


# The command as ``python -m`` runs it, without the wait for its context file to reach the disk. It writes
# the id it learnt between its two requests on one connection, and the controller closes a connection that
# is idle for 5 s, which a slow disk can take for one fsync. Nothing here reads what a power loss leaves.
_UNSYNCED = """
import os, runpy
os.fsync = lambda descriptor: None
runpy.run_module("ralphd.dist.client", run_name="__main__", alter_sys=True)
"""


def asked(client, *argv: str) -> subprocess.CompletedProcess:
    env = {name: value for name, value in os.environ.items() if not name.startswith(("RALPHD_", "XDG_"))}
    return subprocess.run(
        [sys.executable, "-c", _UNSYNCED, *argv], env=env | client.env, capture_output=True,
        text=True, timeout=scaled(30.0), check=False,
    )


@pytest.mark.parametrize("auth", ["token", "none"])
def test_whoami_of_the_command_line_asks_the_real_controller(client, command, certificates, auth) -> None:  # noqa: F811
    secured = tls(certificates) | token_auth(command) if auth == "token" else {}
    command.configure(**API | secured)
    with running(command) as one:
        more = {}
        if auth == "token":
            more = {"ca_file": str(certificates / "ca.pem"), "token_file": str(command.data / "first-admin")}
        client.context("one", one.urls[1], **more)

        ran = asked(client, "whoami", "--json")
        assert ran.returncode == failure.DONE, ran.stderr
        who = json.loads(ran.stdout)
        assert who["role"] == "admin"
        assert (who["id"] == "local") == (auth == "none")
        assert len(client.held()["contexts"]["one"]["controller_id"]) == 32

        if auth == "token":  # with no credential, and with one that is none of this controller's
            other = one.urls[1].replace("127.0.0.1", "localhost")  # another URL: none of the context
            assert asked(client, "--controller", other, "whoami").returncode == failure.UNREACHABLE  # no CA
            os.chmod(more["token_file"], 0o600)
            refused = asked(client, "--token-file", client.token_file("ralphd_none"), "whoami")
            assert (refused.returncode, refused.stderr) == (failure.DENIED, "ralphd client: refused: 401 invalid\n")
