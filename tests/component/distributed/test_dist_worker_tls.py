"""TLS on the worker listener (PRD Decision 8): the listener serves its own certificate, a worker that
has the CA enrols and runs a job over ``wss://``, one that has another sends nothing, and files that
cannot be loaded refuse the start before anything is opened. Off loopback (C.7), with TLS or behind a
declared proxy, only a worker that proves its node's current key is welcomed.

The processes are the shipped commands. The count and the deadline of the connections without a
welcome (PRD C.2), which start at the TCP accept, before the handshake, run the listener in this
process on a fake clock."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import os
import signal
import socket
import sqlite3
import ssl
import subprocess
import sys
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from websockets.asyncio.client import connect as websocket
from websockets.exceptions import ConnectionClosed

from ralphd.dist.controller import links, opening, start, tls
from ralphd.dist.protocol import codec, transport
from ralphd.dist.protocol import line as wire
from ralphd.dist.worker import keys
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake import opening as played
from tests.component.distributed.test_dist_admin import short  # noqa: F401 - fixtures
from tests.component.distributed.test_dist_api_listener import API, command, running  # noqa: F401 - fixtures
from tests.component.distributed.test_dist_api_writes import ENROLMENT, post
from tests.component.distributed.test_dist_opening import DEADLINE, counted, world  # noqa: F401 - fixtures
from tests.component.distributed.test_dist_tls import certificates, openssl  # noqa: F401 - fixtures
from tests.event_wait import wait_bound, wait_for_event, wait_for_event_async

pytestmark = pytest.mark.component

RUN, NODE = "run-1", "node-a"


def files(certificates: Path, name: str = "loopback", key: str | None = None) -> dict[str, str]:  # noqa: F811
    return {
        "tls_cert_file": str(certificates / f"{name}.pem"),
        "tls_key_file": str(certificates / f"{key or name}.key"),
    }


class Installed:
    """One node's installation beside the controller of `command`, its ``controller_url`` `url`."""

    def __init__(self, root: Path, url: str, ca_file: Path, controller: dict) -> None:
        self.directory = root / "node"
        self.directory.mkdir(mode=0o700)
        self.worker = self.directory / "worker.json"
        self.launcher = self.directory / "launcher.json"
        socket_path, run_root = str(self.directory / "launcher.sock"), str(self.directory / "runs")
        self.worker.write_bytes(codec.canonical_dumps({
            "node": NODE, "controller_url": url, "ca_file": str(ca_file),
            "state_dir": str(self.directory / "state"), "run_root": run_root, "launcher_socket": socket_path,
            **{name: controller[name] for name in ("heartbeat_interval", "heartbeat_deadline")},
            "backoff_base": 1, "backoff_ceiling": 2, "retransmit_interval": 2,
        }))
        self.launcher.write_bytes(codec.canonical_dumps({
            "socket": socket_path, "run_root": run_root, "launch_timeout": 600,
            "engine_command": [sys.executable, "-m", "ralphd.testing.distfake.engine"],
        }))
        assert self.run("ralphd.dist.worker", "--init", str(self.worker)).returncode == 0

    def run(self, module: str, *arguments: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", module, *arguments], capture_output=True, text=True, timeout=wait_bound(),
            check=False,
        )

    def join(self, token: str) -> subprocess.CompletedProcess:
        held = self.directory / "enrolment-token"
        held.write_text(token + "\n")
        return self.run("ralphd.dist.worker", "join", str(self.worker), "--token-file", str(held))

    @contextlib.contextmanager
    def started(self):
        """The launcher and the worker, until the block ends."""
        children = []
        try:
            for module, config in (("launcher", self.launcher), ("worker", self.worker)):
                with (self.directory / f"{module}.log").open("wb") as log:
                    children.append(subprocess.Popen(
                        [sys.executable, "-m", f"ralphd.dist.{module}", str(config)], stdout=log, stderr=log,
                        preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
                    ))
                if module == "launcher":
                    wait_for_event(lambda: os.path.exists(self.directory / "launcher.sock") or None,
                                   what="the launcher's socket")
            yield
        finally:
            for child in reversed(children):
                child.kill()
                child.wait()


def listening_with_tls(command, certificates: Path) -> dict:  # noqa: F811
    """`command` configured with TLS on the worker listener, tokens and node keys; its configuration."""
    command.configure(
        **API | files(certificates), auth="token", node_auth="key",
        first_admin_file=str(command.data / "first-admin"),
    )
    return codec.decode(command.config.read_bytes())


def enrolment_token(command, port: int) -> tuple[str, str]:  # noqa: F811
    """The first admin's token and an enrolment token it issued for the node."""
    bearer = (command.data / "first-admin").read_text().strip()
    status, said = asyncio.run(post(port, ENROLMENT, {"node": NODE}, bearer=bearer))
    assert status == 200, said
    return bearer, said["token"]


def test_a_worker_with_the_ca_enrols_and_runs_a_job_over_wss(command, certificates, short) -> None:  # noqa: F811
    config = listening_with_tls(command, certificates)

    with running(command) as one:
        bearer, token = enrolment_token(command, one.port(1))
        node = Installed(short, f"wss://{one.urls[0]}", certificates / "ca.pem", config)
        joined = node.join(token)
        assert (joined.returncode, joined.stderr) == (0, ""), joined.stderr
        admin_token = short / "admin-token"
        admin_token.write_text(bearer)

        def ask(verb: str, **arguments) -> dict:
            done = node.run(
                "ralphd.dist.admin", "--token-file", str(admin_token), str(command.admin_socket), verb,
                codec.canonical_dumps(arguments).decode(),
            )
            assert done.returncode == 0, done.stdout + done.stderr
            return codec.decode(done.stdout.encode())

        def completed() -> list | None:
            return [one for one in ask("catalogue")["completion_pending"] if one["run"] == RUN] or None

        with node.started():
            ask("submit", run=RUN, node=NODE, payload={"events": 3})
            [verdict] = wait_for_event(completed, what=f"{RUN} to complete")
        assert (verdict["tuple"]["outcome"], verdict["tuple"]["final"]) == ("succeeded", 3)
        assert len(ask("events", run=RUN)["items"]) == 3


def test_a_worker_with_another_ca_sends_nothing(command, certificates, short) -> None:  # noqa: F811
    config = listening_with_tls(command, certificates)

    with running(command) as one:
        _, token = enrolment_token(command, one.port(1))
        node = Installed(short, f"wss://{one.urls[0]}", certificates / "other-ca.pem", config)
        refused = node.join(token)
        assert refused.returncode == 1 and "CERTIFICATE_VERIFY_FAILED" in refused.stderr, refused.stderr
        # nothing of it reached the controller, so the token is still good
        node.worker.write_bytes(codec.canonical_dumps(
            codec.decode(node.worker.read_bytes()) | {"ca_file": str(certificates / "ca.pem")}
        ))
        joined = node.join(token)
        assert joined.returncode == 0, joined.stderr


@pytest.mark.parametrize("unusable", ["no_such_file", "another_key", "a_passphrase", "no_pem"])
def test_worker_tls_files_that_cannot_be_used_are_refused_before_anything_opens(
    command, certificates, unusable,  # noqa: F811
) -> None:
    if unusable == "a_passphrase":
        openssl(certificates, "pkey", "-in", "loopback.key", "-aes256", "-passout", "pass:kept", "-out", "locked.key")
    (certificates / "no-pem.pem").write_text("nothing\n")
    named = {
        "no_such_file": files(certificates, "absent"),
        "another_key": files(certificates, key="elsewhere"),
        "a_passphrase": files(certificates, key="locked"),
        "no_pem": files(certificates, "no-pem", key="loopback"),
    }
    command.configure(**named[unusable])

    command.refused("controller: bad config: tls_cert_file and tls_key_file cannot be used: ", start.EXIT_BAD_CONFIG)


# ---- off loopback, only a proof of the current key is welcomed (C.7) -----------------------------------


def own_address() -> str:
    """This machine's address towards other machines, or 127.0.0.1 where it has none. Nothing is sent."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))
        except OSError:
            return "127.0.0.1"
        return probe.getsockname()[0]


def tables(catalogue: Path) -> dict[str, list]:
    """Every table's rows, but the audit log's, and the catalogue's own row without its generation."""
    with contextlib.closing(sqlite3.connect(f"{catalogue.as_uri()}?mode=ro", uri=True)) as conn:
        names = [name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        found = {
            name: sorted(map(repr, conn.execute(f"SELECT * FROM {name}")))
            for name in names if name not in ("audit_log", "catalogue_meta")
        }
        found["catalogue_meta"] = list(conn.execute("SELECT catalogue_id, schema_version FROM catalogue_meta"))
    return found


def audit_rows(catalogue: Path) -> list[tuple]:
    with contextlib.closing(sqlite3.connect(f"{catalogue.as_uri()}?mode=ro", uri=True)) as conn:
        return list(conn.execute("SELECT interface, action, reason, principal FROM audit_log ORDER BY number"))


async def answered(dial, catalogue: str, name: str, identity: str, *, key=None, prover=None) -> str:
    """What a worker is told that opens as `name` with `key`, proves with `prover` when it is given
    and then sends its `hello`: the reason of the close, or the frame the `hello` got."""
    stage1 = played.connect(name, identity, key=key)
    async with dial() as connection:
        try:
            await connection.send(stage1, text=True)
            if prover is not None:
                asked = await asyncio.wait_for(connection.recv(), wait_bound())
                await connection.send(played.proof(asked, stage1, prover), text=True)
                proceeded = await asyncio.wait_for(connection.recv(), wait_bound())
                assert codec.decode(proceeded)["type"] == "proceed", proceeded
            with contextlib.suppress(ConnectionClosed):
                await connection.send(manifests.hello(name=name, identity=identity, catalogue=catalogue, generation=1))
            return await asyncio.wait_for(connection.recv(), wait_bound())
        except ConnectionClosed as closed:
            return "" if closed.rcvd is None else closed.rcvd.reason


@pytest.mark.parametrize("transported", ["tls", "proxy"])
def test_off_loopback_only_a_proof_of_the_current_key_is_welcomed(
    command, certificates, transported  # noqa: F811
) -> None:
    """A keyless node, a keyed node that names no key, a replaced key and a proof by another key each
    get no `welcome`, and nothing but their counted refusals is written."""
    owned = {"first_admin_file": str(command.data / "first-admin"), "auth": "token"}
    command.configure(**API | owned, node_auth="none")  # node-k can only be registered keyless under this
    with running(command):
        bearer = (command.data / "first-admin").read_text().strip()
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(wait_bound())
            client.connect(str(command.admin_socket))
            line = wire.encode_line(
                "register", {"node": "node-k", "identity": "inst-k"}, request_id="r-1", token=bearer
            )
            client.sendall(line + b"\n")
            with client.makefile("rb") as answers:
                registered = codec.decode(answers.readline())
        assert registered["ok"], registered

    proxied = {"plaintext_behind_tls_proxy": True}
    command.configure(
        **API | owned | (proxied if transported == "proxy" else files(certificates)),
        listen_host="0.0.0.0", node_auth="key",
    )
    dead, current, other = keys.generate(), keys.generate(), keys.generate()

    async def judged(api_port: int, url: str) -> None:
        secured = {} if transported == "proxy" else {"ssl": trusting(certificates), "server_hostname": "localhost"}

        def dial():
            return websocket(url, proxy=None, **secured)

        for key in (dead, current):  # the second enrolment replaces the first one's key
            status, said = await post(api_port, ENROLMENT, {"node": NODE}, bearer=bearer)
            assert status == 200, said
            async with dial() as connection:
                assert await played.enrol(connection, NODE, "inst-a", key=key, token=said["token"]) == "enrolled"

        before, audited = tables(command.catalogue), len(audit_rows(command.catalogue))
        [(catalogue, _)] = before["catalogue_meta"]
        said = functools.partial(answered, dial, catalogue)
        assert await said("node-k", "inst-k") == "node_key_missing"
        assert await said(NODE, "inst-a") == "node_key_not_current"
        assert await said(NODE, "inst-a", key=dead) == "node_key_not_current"
        assert await said(NODE, "inst-a", key=current, prover=other) == "bad_proof"

        assert tables(command.catalogue) == before
        written = audit_rows(command.catalogue)[audited:]
        assert {row for row in written} == {
            ("worker", "connect", reason, None)
            for reason in ("node_key_missing", "node_key_not_current", "bad_proof")
        }

        welcome = await said(NODE, "inst-a", key=current, prover=current)
        assert codec.decode(welcome)["type"] == "welcome", welcome

    with running(command) as one:
        warned = "plaintext_behind_tls_proxy is set for the worker listener at 0.0.0.0:" in command.errors.read_text()
        assert warned == (transported == "proxy")
        scheme = "ws" if transported == "proxy" else "wss"
        asyncio.run(judged(one.port(1), f"{scheme}://{own_address()}:{one.port(0)}"))


# ---- the connections without a welcome, from the TCP accept ------------------------------------------


@contextlib.asynccontextmanager
async def listening(world, certificates: Path):  # noqa: F811
    """The worker listener with its certificate, as `serve_forever` opens it: its port and the
    connections its handler was given."""
    context = tls.server_context(files(certificates), "tls_cert_file", "tls_key_file")
    serve = functools.partial(links.serve_link, world.controller, world.ledger, DEADLINE)
    handled: list = []

    async def handler(connection) -> None:
        handled.append(connection)
        await serve(connection)

    watcher = opening.Openings(world.controller, world.ledger, DEADLINE)
    async with transport.listen(
        handler, "127.0.0.1", 0, ssl=context, open_timeout=DEADLINE, watcher=watcher
    ) as server:
        yield server.sockets[0].getsockname()[1], handled


async def held(world, count: int) -> None:  # noqa: F811
    await wait_for_event_async(
        lambda: len(world.controller.unwelcomed) == count or None, what=f"{count} without a welcome"
    )


async def ended(reader: asyncio.StreamReader) -> None:
    """The listener has ended the connection."""
    with contextlib.suppress(ConnectionError):
        async with asyncio.timeout(wait_bound()):
            await reader.read()


def trusting(certificates: Path, name: str = "ca") -> ssl.SSLContext:  # noqa: F811
    return ssl.create_default_context(cafile=certificates / f"{name}.pem")


async def test_a_connection_counts_and_is_timed_from_its_tcp_accept(world, certificates) -> None:  # noqa: F811
    world.controller.max_unwelcomed = 1
    async with listening(world, certificates) as (port, handled):
        silent, first = await asyncio.open_connection("127.0.0.1", port)  # no handshake begins
        await held(world, 1)
        refused, second = await asyncio.open_connection("127.0.0.1", port)
        await ended(refused)
        assert counted(world) == [("connect", None, "too_many_unwelcomed")]
        assert len(world.controller.unwelcomed) == 1
        world.controller.clock.advance(DEADLINE)
        await ended(silent)
        await held(world, 0)
        assert handled == []
        first.close()
        second.close()


@pytest.mark.parametrize("failure", ["no_tls", "another_ca", "cut"])
async def test_a_handshake_that_fails_frees_its_place_and_reaches_no_handler(
    world, certificates, failure  # noqa: F811
) -> None:
    async with listening(world, certificates) as (port, handled):
        if failure == "another_ca":
            with pytest.raises(ssl.SSLCertVerificationError):
                await transport.dial(f"wss://127.0.0.1:{port}", ssl=trusting(certificates, "other-ca"))
        else:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            await held(world, 1)
            if failure == "no_tls":
                writer.write(b"GET / HTTP/1.1\r\n\r\n")
                await ended(reader)
            writer.close()
        await held(world, 0)
        assert handled == [] and counted(world) == []


@pytest.mark.parametrize("delays", [(0.6, 0.6), (0.6, 0.3)], ids=["past_it", "within_it"])
async def test_one_deadline_runs_from_the_accept_through_the_handshake(
    world, certificates, delays  # noqa: F811
) -> None:
    before, after = delays
    async with listening(world, certificates) as (port, handled):
        sock = socket.create_connection(("127.0.0.1", port))
        sock.setblocking(False)
        await held(world, 1)
        world.controller.clock.advance(before * DEADLINE)
        async with websocket(
            f"wss://127.0.0.1:{port}", sock=sock, ssl=trusting(certificates), proxy=None, compression=None
        ) as worker:
            await wait_for_event_async(lambda: handled or None, what="the upgrade")
            assert list(world.controller.unwelcomed) == handled  # held for the connection now, once
            world.controller.clock.advance(after * DEADLINE)
            if before + after > 1:
                with pytest.raises(transport.LINK_ERRORS):
                    async with asyncio.timeout(wait_bound()):
                        await worker.recv()
                await held(world, 0)
            else:
                assert len(world.controller.unwelcomed) == 1 and handled[0].state.name == "OPEN"
                transport.abort(worker)
        await held(world, 0)
