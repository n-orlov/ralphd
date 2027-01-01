"""A.1 and C.7: the worker listener leaves loopback, or has a proxy declared in front of it, only with
node keys.

The table's cases run ``python -m ralphd.dist.controller <config>`` as a child process over an
initialised catalogue, with an audit hook that logs each socket it binds, each database it connects and
each file it opens beside the catalogue. A refused start does none of these and leaves the catalogue's
files byte for byte as they were; an accepted one opens its listener and its admin socket. A declared
proxy is warned about. Who is welcomed off loopback is ``test_dist_worker_tls``'s.
"""

from __future__ import annotations

import math
import os
import select
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import start
from ralphd.dist.protocol import codec
from ralphd.testing.distfake.relay import own_host
from tests.component.distributed import journalled
from tests.component.distributed.test_dist_admin import short  # noqa: F401 - fixtures
from tests.component.distributed.test_dist_tls import certificates  # noqa: F401 - fixtures
from tests.event_wait import wait_bound, wait_scale

pytestmark = pytest.mark.component

REFUSED = "controller: worker_listener_needs_keys: "

# the command as ``python -m`` runs it: what it binds, connects and opens goes to the file named first
_CHILD = """
import os, runpy, sys
log = sys.argv.pop(1)
beside = sys.argv.pop(1)
entries = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
def seen(event, args):
    if event == "socket.bind":
        os.write(entries, f"bind {args[1]!r}\\n".encode())
    elif event == "sqlite3.connect":
        os.write(entries, f"database {args[0]!r}\\n".encode())
    elif event == "open" and str(args[0]).startswith(beside):
        os.write(entries, f"open {args[0]!r}\\n".encode())
sys.addaudithook(seen)
runpy.run_module("ralphd.dist.controller", run_name="__main__", alter_sys=True)
"""


def binds(host: str) -> bool:
    """Whether this machine can listen on `host`."""
    try:
        with socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind((host, 0))
    except OSError:
        return False
    return True


class Command:
    """One initialised catalogue and the command that starts on it."""

    def __init__(self, root: Path) -> None:
        self.data = root / "data"
        self.data.mkdir(mode=0o700)
        self.catalogue = self.data / "catalogue.db"
        self.admin_socket = root / "admin.sock"
        self.config = root / "controller.json"
        self.log = root / "audit.log"
        self.configure()
        assert start.main(["--init", str(self.config)]) == 0

    def configure(self, **change) -> None:
        scale = max(1, math.ceil(wait_scale()))
        config = {
            "listen_host": "127.0.0.1",
            "listen_port": 0,
            "catalogue": str(self.catalogue), **journalled.directories(str(self.catalogue)),
            "admin_socket": str(self.admin_socket),
            "heartbeat_interval": 5 * scale,
            "heartbeat_deadline": 15 * scale,
            "auth": "none",
            "node_auth": "none",
        }
        self.config.write_bytes(codec.canonical_dumps(config | change))

    def argv(self) -> list[str]:
        return [sys.executable, "-c", _CHILD, str(self.log), str(self.catalogue), str(self.config)]

    def files(self) -> dict[str, tuple[bytes, int]]:
        return {path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in self.data.iterdir()}

    def logged(self) -> str:
        return self.log.read_text() if self.log.exists() else ""

    def refused(self, says: str, status: int) -> None:
        """The start ends with `status`, having opened nothing and changed nothing."""
        self.log.unlink(missing_ok=True)
        before = self.files()

        ended = subprocess.run(self.argv(), capture_output=True, text=True, timeout=wait_bound(), check=False)

        assert (ended.returncode, ended.stdout) == (status, ""), ended.stderr
        assert ended.stderr.startswith(says), ended.stderr
        assert self.logged() == ""
        assert self.files() == before
        assert not os.path.lexists(self.admin_socket)

    def accepted(self, host: str) -> str:
        """The start is not refused for `host`: it opens its listener there, which takes a connection,
        and its admin socket, or, on a machine without that address, fails at its own bind. Gives what
        it wrote to standard error until it listened."""
        self.log.unlink(missing_ok=True)
        if not binds(host):
            ended = subprocess.run(self.argv(), capture_output=True, text=True, timeout=wait_bound(), check=False)
            assert ended.returncode == start.EXIT_REFUSED and REFUSED not in ended.stderr, ended.stderr
            assert "bind " in self.logged()
            return ended.stderr
        with subprocess.Popen(self.argv(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as child:
            try:
                ready, _, _ = select.select([child.stdout], [], [], wait_bound())
                assert ready, "the controller printed nothing"
                line = child.stdout.readline()
                if not line:
                    raise AssertionError(f"the controller ended: {child.stderr.read()}")
                assert line.startswith(f"controller: listening on {host}:"), line
                port = int(line.rsplit(":", 1)[1])
                socket.create_connection((host, port), timeout=wait_bound()).close()
                assert self.admin_socket.is_socket()
                assert "bind " in self.logged() and "database " in self.logged()
            finally:
                child.kill()
            return child.stderr.read()


@pytest.fixture
def command(short, capsys):  # noqa: F811
    made = Command(short)
    capsys.readouterr()
    return made


ADDRESSES = {
    "loopback_v4": "127.0.0.1",
    "another_of_127": own_host(),
    "loopback_v6": "::1",
    "wildcard_v4": "0.0.0.0",
    "wildcard_v6": "::",
    "private": "10.0.0.1",
}
LOOPBACK = {"loopback_v4", "another_of_127", "loopback_v6"}


# the modes, as what each adds to the keys of a listener with tokens: (configuration, certificate)
MODES = {
    "keys_tls": ({"node_auth": "key"}, True),
    "keys_no_certificate": ({"node_auth": "key"}, False),
    "keys_proxy": ({"node_auth": "key", "plaintext_behind_tls_proxy": True}, False),
    "none_tls": ({"node_auth": "none"}, True),
    "none_proxy": ({"node_auth": "none", "plaintext_behind_tls_proxy": True}, False),
}
ON_LOOPBACK = {"keys_tls", "keys_no_certificate", "keys_proxy", "none_tls"}
OFF_LOOPBACK = {"keys_tls", "keys_proxy"}


def configured(command, certificates: Path, host: str, mode: str) -> None:  # noqa: F811
    change, certificate = MODES[mode]
    files = {
        "tls_cert_file": str(certificates / "loopback.pem"), "tls_key_file": str(certificates / "loopback.key")
    } if certificate else {}
    command.configure(
        listen_host=host, auth="token", first_admin_file=str(command.data / "first-admin"), **files, **change
    )


def warned(stderr: str, host: str) -> bool:
    """Whether the start warned of the proxy option, naming the worker listener and its address."""
    return f"plaintext_behind_tls_proxy is set for the worker listener at {host}:" in stderr


@pytest.mark.parametrize("mode", list(MODES))
@pytest.mark.parametrize("address", list(ADDRESSES))
def test_the_worker_listener_leaves_loopback_only_with_node_keys(command, certificates, address, mode):  # noqa: F811
    host = ADDRESSES[address]
    configured(command, certificates, host, mode)

    if mode not in (ON_LOOPBACK if address in LOOPBACK else OFF_LOOPBACK):
        command.refused(REFUSED, start.EXIT_REFUSED)
        return
    stderr = command.accepted(host)

    assert warned(stderr, host) == (mode == "keys_proxy" and binds(host)), stderr
    assert "warning" not in stderr or mode == "keys_proxy", stderr


@pytest.mark.parametrize("host", ["0.0.0.0", "10.0.0.1"], ids=["wildcard_v4", "private"])
@pytest.mark.parametrize("change", [{}, {"plaintext_behind_tls_proxy": True}], ids=["tls", "proxy"])
def test_auth_none_keeps_the_worker_listener_on_loopback(command, certificates, host, change):  # noqa: F811
    configured(command, certificates, host, "keys_tls")
    document = codec.decode(command.config.read_bytes())
    command.config.write_bytes(codec.canonical_dumps(document | {"auth": "none"} | change))

    command.refused(f"{REFUSED}auth none ", start.EXIT_REFUSED)


def test_each_start_behind_a_proxy_warns_again(command, certificates):  # noqa: F811
    configured(command, certificates, "127.0.0.1", "keys_proxy")

    assert [warned(command.accepted("127.0.0.1"), "127.0.0.1") for _ in range(2)] == [True, True]


def test_a_proxy_option_that_is_false_is_the_option_left_out(command):
    command.configure(plaintext_behind_tls_proxy=False)

    assert "warning" not in command.accepted("127.0.0.1")


@pytest.mark.parametrize(
    "change, names",
    [
        ({"listen_host": "localhost"}, "listen_host"),
        ({"listen_host": "controller.example"}, "listen_host"),
        ({"listen_host": "127.1"}, "listen_host"),
        ({"plaintext_behind_tls_proxy": "yes"}, "plaintext_behind_tls_proxy"),
        ({"plaintext_behind_tls_proxy": 1}, "plaintext_behind_tls_proxy"),
    ],
    ids=["localhost", "a_name", "a_short_form", "proxy_as_text", "proxy_as_number"],
)
def test_a_listener_name_or_a_proxy_option_of_another_type_is_a_bad_config(command, change, names):
    command.configure(**change)

    command.refused(f"controller: bad config: {names} ", start.EXIT_BAD_CONFIG)
