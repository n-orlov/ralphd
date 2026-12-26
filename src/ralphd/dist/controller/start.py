"""How the controller starts (PRD Decision 8, P.14, D.3 rows 1-10).

``python -m ralphd.dist.controller [--init] <config>``.

The configuration is one JSON object: ``listen_host`` and ``listen_port`` (where workers connect),
``catalogue`` (the catalogue file), ``admin_socket`` (an absolute path) and ``heartbeat_interval`` and
``heartbeat_deadline`` (whole seconds, the deadline longer than the interval); optionally
``plaintext_behind_tls_proxy`` (true or false). ``listen_host`` is an IP literal, never a name.

An ordinary start refuses, before it opens anything, a worker listener outside loopback
(``127.0.0.0/8``, ``::1``) or one declared behind a TLS proxy: nothing authenticates a worker yet.

Both forms first take the controller lock, a ``flock`` on ``<catalogue>.lock`` that the process keeps
for its life. ``--init`` then creates the catalogue, and is the only path that ever does. An ordinary
start classifies a private copy of the catalogue and only then, having passed every row, opens it,
runs the migrations, gives that connection to the ledger and opens its listener and admin socket.
"""

from __future__ import annotations

import asyncio
import functools
import ipaddress
import os
import sqlite3
import sys
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from ralphd.dist.controller import admin_server, links
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Ledger
from ralphd.dist.lock import RunLock, try_lock_file
from ralphd.dist.protocol import codec, seam, transport
from ralphd.dist.protocol.clock import SystemClock
from ralphd.dist.protocol.durable import REAL
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import classify as cls
from ralphd.dist.store.consistency import classify_with_consistency

EXIT_REFUSED = 1
EXIT_BAD_CONFIG = 2

LOCK_SUFFIX = ".lock"

CONTROLLER_LOCKED = "controller_locked"
ALREADY_INITIALISED = "already_initialised"
WORKER_LISTENER_NEEDS_KEYS = "worker_listener_needs_keys"
# the refusals of this module; the classifier's and the consistency check's are their own
REFUSAL_REASONS: tuple[str, ...] = (CONTROLLER_LOCKED, ALREADY_INITIALISED, WORKER_LISTENER_NEEDS_KEYS)

CONFIG_FIELDS: dict[str, codec.Field] = {
    "listen_host": codec.STR,
    "listen_port": codec.UINT,
    "catalogue": codec.STR,
    "admin_socket": codec.STR,
    "heartbeat_interval": codec.POS,
    "heartbeat_deadline": codec.POS,
}
PROXY_KEY = "plaintext_behind_tls_proxy"  # may be left out, which is false

_LOOPBACK_V4 = ipaddress.ip_network("127.0.0.0/8")
_LOOPBACK_V6 = ipaddress.ip_address("::1")

Serve = Callable[[Controller, dict[str, Any], Ledger], Awaitable[None]]

# the ledger's lock, not the thread that opened the connection, is what serializes its use
_connect = functools.partial(sqlite3.connect, check_same_thread=False)


class BadConfig(Exception):
    """The configuration cannot be used."""


class StartRefused(Exception):
    """The controller does not start; `reason` is the stable word for why."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


def load_config(path: str) -> dict[str, Any]:
    try:
        with open(path, "rb") as handle:
            document = codec.decode(handle.read())
        if not isinstance(document, dict):
            raise BadConfig("the configuration is one JSON object")
        proxy = document.pop(PROXY_KEY, False)
        config = codec.decode_object(document, CONFIG_FIELDS)
    except (OSError, codec.CodecError) as exc:
        raise BadConfig(str(exc)) from None
    if not isinstance(proxy, bool):
        raise BadConfig(f"{PROXY_KEY} is true or false")
    config[PROXY_KEY] = proxy
    for name in ("listen_host", "catalogue", "admin_socket"):
        if not config[name] or "\0" in config[name]:
            raise BadConfig(f"{name} is a non-empty string")
    try:
        ipaddress.ip_address(config["listen_host"])
    except ValueError:
        raise BadConfig("listen_host is an IP literal, not a name") from None
    if not os.path.isabs(config["admin_socket"]):
        raise BadConfig("admin_socket is an absolute path")
    if config["heartbeat_deadline"] <= config["heartbeat_interval"]:
        raise BadConfig("heartbeat_deadline is longer than heartbeat_interval")
    if config["listen_port"] > 65535:
        raise BadConfig("listen_port is at most 65535")
    return config


def _is_loopback(literal: str) -> bool:
    """Inside ``127.0.0.0/8`` or ``::1``, decided from the literal alone."""
    address = ipaddress.ip_address(literal)
    return address in _LOOPBACK_V4 if address.version == 4 else address == _LOOPBACK_V6


def check_worker_listener(config: dict[str, Any]) -> None:
    """Refuse a worker endpoint that another machine could reach: no worker proves who it is."""
    if seam.enabled("offloopback_needs_node_key"):
        if config[PROXY_KEY]:
            raise StartRefused(
                WORKER_LISTENER_NEEDS_KEYS,
                f"{PROXY_KEY} puts the worker listener behind a proxy, and no worker is authenticated",
            )
        if not _is_loopback(config["listen_host"]):
            raise StartRefused(
                WORKER_LISTENER_NEEDS_KEYS,
                f"listen_host {config['listen_host']} is not on loopback, and no worker is authenticated",
            )


def lock_file(catalogue: str) -> str:
    """``<catalogue>.lock``. A trailing separator, which the path rule refuses, does not move it."""
    return (catalogue.rstrip(os.sep) or catalogue) + LOCK_SUFFIX


def take_lock(catalogue: str) -> RunLock:
    """The controller lock, or ``controller_locked``; `OSError` when the lock file cannot be opened."""
    lock = try_lock_file(lock_file(catalogue))
    if lock is None:
        raise StartRefused(CONTROLLER_LOCKED, f"another process holds {lock_file(catalogue)}")
    return lock


def _exists(path: str) -> bool:
    return os.path.lexists(path)


def init_catalogue(catalogue: str, *, connect: store.Connect = sqlite3.connect) -> str:
    """``--init``'s step under the lock: create the file with ``O_EXCL`` and return its fresh id.

    A file or a ``-wal`` already there is ``already_initialised`` and nothing is touched. A creation
    that fails part-way leaves what it wrote: no later start repairs it, and ``--init`` refuses it.
    """
    try:
        cls.check_path(catalogue)
    except cls._Refused as refused:
        raise StartRefused(refused.reason, refused.detail) from None
    if _exists(catalogue) or _exists(f"{catalogue}-wal"):
        raise StartRefused(ALREADY_INITIALISED, "the catalogue file or its -wal exists")
    try:
        try:
            os.close(os.open(catalogue, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600))
        except FileExistsError:
            raise StartRefused(ALREADY_INITIALISED, "the catalogue file exists") from None
        new_id = uuid.uuid4().hex
        store.create_catalogue(catalogue, new_id, connect=connect).close()
        REAL.fsync_dir(os.path.dirname(catalogue))
    except (store.CatalogueUnsupported, store.MigrationFailed) as exc:
        raise StartRefused(store.UNSUPPORTED, str(exc)) from None
    except (OSError, sqlite3.Error) as exc:
        raise StartRefused(cls.UNREADABLE, f"cannot create the catalogue: {exc}") from None
    return new_id


def open_catalogue(catalogue: str, **seams: Any) -> sqlite3.Connection:
    """An ordinary start's step under the lock: classify a private copy, then open and migrate.

    `seams` are the classifier's (`connect`, `copier`). A refusal leaves the catalogue, its ``-wal``
    and its ``-shm`` byte for byte as they were: nothing opens them before every row has passed.
    """
    verdict = classify_with_consistency(catalogue, **seams)
    if verdict.reason is not None:
        raise StartRefused(verdict.reason, verdict.detail)
    try:
        conn = store.open_connection(catalogue, connect=seams.get("connect", _connect))
        try:
            store.migrate(conn)
        except BaseException:
            conn.close()
            raise
    except (store.CatalogueUnsupported, store.MigrationFailed) as exc:
        raise StartRefused(store.UNSUPPORTED, str(exc)) from None
    return conn


async def serve_forever(controller: Controller, config: dict[str, Any], ledger: Ledger) -> None:
    """Open the worker listener, then the admin socket (mode ``0600``), and serve until cancelled."""
    deadline = config["heartbeat_deadline"]
    handler = functools.partial(
        links.serve_link, controller, ledger, deadline, interval=config["heartbeat_interval"]
    )
    # the listener's own bound ends a connection that never finishes its upgrade
    async with transport.listen(
        handler, config["listen_host"], config["listen_port"], open_timeout=deadline
    ) as listener:
        served = admin_server.Admin(controller, ledger, catalogue=config["catalogue"])
        async with await admin_server.serve(served, config["admin_socket"]) as admin:
            host, port = next(iter(listener.sockets)).getsockname()[:2]
            print(f"controller: listening on {host}:{port}", flush=True)
            await admin.serve_forever()


def _start(catalogue: str, config: dict[str, Any], serve: Serve, seams: dict[str, Any]) -> None:
    check_worker_listener(config)  # before the lock file, the catalogue, a listener or a socket
    try:
        lock = take_lock(catalogue)
    except OSError as exc:
        # no lock, so no start either way: say what is wrong with the catalogue when it has a reason
        reason = cls.classify(catalogue).reason or cls.UNREADABLE
        raise StartRefused(reason, f"cannot take the controller lock: {exc}") from None
    with lock:
        conn = open_catalogue(catalogue, **seams)
        try:
            controller = Controller(clock=SystemClock(), retransmit_interval=config["heartbeat_interval"])
            asyncio.run(serve(controller, config, Ledger(conn)))
        finally:
            conn.close()


def _init(catalogue: str, seams: dict[str, Any]) -> None:
    try:
        lock = take_lock(catalogue)
    except OSError as exc:
        raise StartRefused(cls.UNREADABLE, f"cannot take the controller lock: {exc}") from None
    with lock:
        new_id = init_catalogue(catalogue, connect=seams.get("connect", sqlite3.connect))
    print(new_id, flush=True)


def main(argv: list[str], *, serve: Serve = serve_forever, **seams: Any) -> int:
    """Run one form of the command; `serve` and the classifier's `seams` are a test's to replace."""
    init = argv[:1] == ["--init"]
    rest = argv[1:] if init else argv
    if len(rest) != 1:
        print("usage: python -m ralphd.dist.controller [--init] <config>", file=sys.stderr)
        return EXIT_BAD_CONFIG
    try:
        config = load_config(rest[0])
    except BadConfig as exc:
        print(f"controller: bad config: {exc}", file=sys.stderr)
        return EXIT_BAD_CONFIG
    try:
        if init:
            _init(config["catalogue"], seams)
        else:
            _start(config["catalogue"], config, serve, seams)
    except StartRefused as exc:
        print(f"controller: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    except OSError as exc:  # the listener or the admin socket
        print(f"controller: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    return 0
