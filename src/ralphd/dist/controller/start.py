"""How the controller starts (PRD Decision 8, P.14, D.3 rows 1-10).

``python -m ralphd.dist.controller [--init] <config>``, and
``python -m ralphd.dist.controller --new-admin-token <config> --token-file <new path>``.

The configuration is one JSON object (``ralphd.dist.controller.config``).

An ordinary start refuses, before it opens anything, a worker listener that another machine could
reach without proving which node it is: outside loopback (``127.0.0.0/8``, ``::1``) it needs node
keys, API tokens, and TLS or the declared proxy, and it is declared behind a TLS proxy only with node
keys. A declared proxy is warned about at every start. Either `auth` mode and either `node_auth` mode
start on loopback. A configuration that names the worker listener's certificate and key has it serve
TLS with them; they are loaded before anything is opened, as the API listener's are. Both it and
``--init`` refuse a directory of the catalogue or of the admin socket that is not the
service's user's alone (``ralphd.dist.protocol.private``).

A configuration that names an API address also opens the API listener, over TLS when it names the
listener's certificate and key. A listener that cannot open,
or that stops serving later, ends the controller with a status other than zero.

With ``auth: token`` an ordinary start also mints the first admin's token once
(``ralphd.dist.controller.first_admin``).

Every form first takes the controller lock, a ``flock`` on ``<catalogue>.lock`` that the process keeps
for its life. Where it is given the directories of the journal and of the mark (`Stores`), both are held
to the same rule as the catalogue's, ``--init`` makes a missing one closed, and every form takes a lock
on the journal's directory itself, which makes no file there, before the catalogue's [``journal_lock``].
Under both locks it then reads the mark, the journal and the catalogue and asks the start table
(``ralphd.dist.store.startup``) before it writes any of them [``classify_before_write``]: what the table
refuses, the start refuses with its reason.
A missing directory is made only past that verdict (`_judged`).

``--init`` then creates the catalogue, and is the only path that ever does. An ordinary start classifies
a private copy of the catalogue and only then, having passed every row, opens it, runs the migrations,
whose result passes the consistency check before it commits, gives that connection to the ledger and
opens its listener and admin socket.

Where the directories are given and the migrations give a catalogue its position (a test's, until the
journal is in use), an ordinary start also upgrades b1's drained catalogue, or finishes an unfinished
upgrade (``ralphd.dist.store.from_b1``), before it opens it.

A verb, command kind or API route that names no action of the policy stops an ordinary start before
anything else [``unlisted_route_refused``].

``--new-admin-token`` is the offline recovery of an admin token (``ralphd.dist.controller.first_admin``).
It opens only a catalogue of this build's schema version, and migrates, serves and listens to nothing.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import os
import sqlite3
import sys
import uuid
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from typing import Any

from ralphd.dist.controller import (
    admin_server,
    api,
    audit,
    first_admin,
    links,
    listeners,
    node_keys,  # noqa: F401  (loaded at the start: without the `dist` extra it exits first)
    opening,
    policy,
    tls,
    writes,
)
from ralphd.dist.controller.config import (
    PROXY_KEY,
    BadConfig,
    check_api_combinations,
    check_combinations,
    check_worker_combinations,
    load_config,
)
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Decision, Ledger, Records, View
from ralphd.dist.lock import RunLock, try_lock_directory, try_lock_file
from ralphd.dist.protocol import private, seam, transport
from ralphd.dist.protocol.clock import ControllerTime, SystemClock
from ralphd.dist.protocol.durable import REAL, Filesystem, UnreadableRecord, is_absent
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import classify as cls
from ralphd.dist.store import consistency, from_b1, initialise, reading, startup, upgrading
from ralphd.dist.store import journal as journal_mod
from ralphd.dist.store import mark as mark_mod
from ralphd.dist.store.consistency import INCONSISTENT

EXIT_REFUSED = 1
EXIT_BAD_CONFIG = 2

LOCK_SUFFIX = ".lock"

WORKER_TLS = ("tls_cert_file", "tls_key_file")
API_TLS = ("api_tls_cert_file", "api_tls_key_file")
API_PROXY_KEY = "api_plaintext_behind_tls_proxy"
_LOG = logging.getLogger("ralphd.dist.controller")

CONTROLLER_LOCKED = "controller_locked"
ALREADY_INITIALISED = "already_initialised"
WORKER_LISTENER_NEEDS_KEYS = "worker_listener_needs_keys"
UNLISTED_ROUTE = "unlisted_route"
# the actions of the start table that upgrade b1's catalogue
_UPGRADES = {startup.UPGRADE: from_b1.upgrade, startup.CONTINUE_UPGRADE: from_b1.continue_upgrade}
# the refusals of this module; the classifier's and the consistency check's are their own
REFUSAL_REASONS: tuple[str, ...] = (
    CONTROLLER_LOCKED, ALREADY_INITIALISED, WORKER_LISTENER_NEEDS_KEYS, UNLISTED_ROUTE, private.NOT_PRIVATE,
    first_admin.UNSAFE,
)

Serve = Callable[[Controller, dict[str, Any], Ledger], Awaitable[None]]
Judged = tuple[startup.Found, startup.Verdict]

# the ledger's lock, not the thread that opened the connection, is what serializes its use
_connect = functools.partial(sqlite3.connect, check_same_thread=False)


@dataclass(frozen=True)
class Stores:
    """The directories of the journal and of the mark, which no configuration names yet; `fs` is a
    test's."""

    journal_dir: str
    marks_dir: str
    fs: Filesystem = REAL


class StartRefused(Exception):
    """The controller does not start; `reason` is the stable word for why."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


def check_actions() -> None:
    """Refuse to serve a verb the admin socket dispatches, a command kind or a route of the API that names no
    action of the policy."""
    found = policy.unlisted(admin_server.dispatched(), policy.KINDS, api.dispatched())
    if found and seam.enabled("unlisted_route_refused"):
        raise StartRefused(UNLISTED_ROUTE, f"no action of the policy: {', '.join(found)}")


def check_worker_listener(config: dict[str, Any]) -> None:
    """Refuse a worker endpoint that another machine could reach without node authentication, naming
    the key that Decisions 6-8 forbid."""
    if seam.enabled("offloopback_needs_node_key"):
        try:
            check_worker_combinations(config)
        except BadConfig as exc:
            raise StartRefused(WORKER_LISTENER_NEEDS_KEYS, str(exc)) from None


def check_directories(config: dict[str, Any], stores: Stores | None = None) -> None:
    """Refuse a directory of the catalogue, of the admin socket, of the journal or of the mark that is
    not this user's alone."""
    catalogue = config["catalogue"].rstrip(os.sep) or config["catalogue"]
    directories = [os.path.dirname(catalogue), os.path.dirname(config["admin_socket"])]
    if stores is not None:
        directories += [stores.journal_dir, stores.marks_dir]
    why = private.problem(directories)
    if why is not None:
        raise StartRefused(private.NOT_PRIVATE, why)


def lock_file(catalogue: str) -> str:
    """``<catalogue>.lock``. A trailing separator, which the path rule refuses, does not move it."""
    return (catalogue.rstrip(os.sep) or catalogue) + LOCK_SUFFIX


def take_lock(catalogue: str) -> RunLock:
    """The controller lock, or ``controller_locked``; `OSError` when the lock file cannot be opened."""
    lock = try_lock_file(lock_file(catalogue))
    if lock is None:
        raise StartRefused(CONTROLLER_LOCKED, f"another process holds {lock_file(catalogue)}")
    return lock


def journal_lock(directory: str) -> contextlib.AbstractContextManager[object]:
    """The lock on `directory`, the journal's, held for the block, or ``controller_locked``. Where the
    directory is there it is taken before any store is read and before the catalogue's lock, so a second
    controller on the journal writes nothing, whatever catalogue it names. It is on the directory itself and
    not on a file in it: a refusal leaves the directory as it was found. `OSError` when it cannot be opened."""
    lock = try_lock_directory(directory)
    if lock is None and seam.enabled("journal_lock"):
        raise StartRefused(CONTROLLER_LOCKED, f"another process holds {directory}")
    return lock or contextlib.nullcontext()


def _lock_to_start(catalogue: str) -> RunLock:
    try:
        return take_lock(catalogue)
    except OSError as exc:
        # no lock, so no start either way: say what is wrong with the catalogue when it has a reason
        reason = cls.classify(catalogue).reason or cls.UNREADABLE
        raise StartRefused(reason, f"cannot take the controller lock: {exc}") from None


def _lock_to_write(catalogue: str) -> RunLock:
    """The controller lock for ``--init`` and the recovery."""
    try:
        return take_lock(catalogue)
    except OSError as exc:
        raise StartRefused(cls.UNREADABLE, f"cannot take the controller lock: {exc}") from None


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


def open_catalogue(catalogue: str, *, also: upgrading.Also | None = None, **seams: Any) -> sqlite3.Connection:
    """An ordinary start's step under the lock: classify a private copy, then open and migrate.

    `seams` are the classifier's (`connect`, `copier`), and `also` judges further the copy it read,
    refusing by raising. A refusal leaves the catalogue, its ``-wal``
    and its ``-shm`` byte for byte as they were: nothing opens them before every row has passed. A
    migrated catalogue that fails the consistency check is refused before the migration commits, and the
    file stays at its version.
    """
    verdict = upgrading.inspect_upgrade(catalogue, also=also, **seams)
    if verdict.reason is not None:
        raise StartRefused(verdict.reason, verdict.detail)
    try:
        conn = store.open_connection(catalogue, connect=seams.get("connect", _connect))
        given = {"migrations": seams["migrations"]} if "migrations" in seams else {}
        try:
            store.migrate(conn, check=upgrading.check_migrated, **given)
        except BaseException:
            conn.close()
            raise
    except (store.CatalogueUnsupported, store.MigrationFailed) as exc:
        raise StartRefused(store.UNSUPPORTED, str(exc)) from None
    except store.CatalogueInconsistent as exc:
        raise StartRefused(INCONSISTENT, f"the migrated catalogue: {exc}") from None
    return conn


def open_for_recovery(catalogue: str, token_file: str, **seams: Any) -> sqlite3.Connection:
    """The offline recovery's open, under the lock: a catalogue that passes the classification and the
    consistency check, holds this build's schema version, which nothing here changes, and whose token
    file `first_admin.check_new` takes. A refusal leaves every file as it was."""

    latest = store.latest_version(seams.get("migrations", store.MIGRATIONS))

    def then(copy: sqlite3.Connection, found: cls.Classification) -> cls.Classification:
        if found.schema_version != latest:
            return cls.Classification(
                store.UNSUPPORTED,
                f"schema version {found.schema_version} is not this build's {latest},"
                " and a recovery migrates nothing",
            )
        assert found.catalogue_id is not None
        first_admin.check_new(copy, found.catalogue_id, token_file)
        return found

    verdict = consistency.inspect(catalogue, then=then, **seams)[0]
    if verdict.reason is not None:
        raise StartRefused(verdict.reason, verdict.detail)
    try:
        return store.open_connection(catalogue, connect=seams.get("connect", _connect))
    except store.CatalogueUnsupported as exc:
        raise StartRefused(store.UNSUPPORTED, str(exc)) from None


async def serve_forever(controller: Controller, config: dict[str, Any], ledger: Ledger) -> None:
    """Open the worker listener, over TLS when the configuration names its certificate, the API listener if the configuration has one and the admin socket
    (mode ``0600``), and serve until cancelled, or until one of them stops serving (`ListenerDied`)."""
    deadline = config["heartbeat_deadline"]
    handler = functools.partial(
        links.serve_link, controller, ledger, deadline, interval=config["heartbeat_interval"], record_contacts=True
    )
    context = tls.server_context(config, *WORKER_TLS)
    # the listener's own bound ends a connection that never finishes its upgrade
    async with transport.listen(
        handler, config["listen_host"], config["listen_port"], ssl=context, open_timeout=deadline,
        watcher=opening.Openings(controller, ledger, deadline),
    ) as listener:
        host, port = next(iter(listener.sockets)).getsockname()[:2]
        if config.get(PROXY_KEY):  # a composition of its own may name none
            _LOG.warning(
                "controller: warning: %s is set for the worker listener at %s:%s: a proxy is declared to terminate"
                " TLS in front of it, and no untrusted process may read, change or inject into the path from it",
                PROXY_KEY, host, port,
            )
        opened = admin = None
        try:
            if config.get("api_host") is not None:  # a composition of its own may name none
                opened = await _open_api(controller, ledger, config)
            served = admin_server.Admin(controller, ledger, catalogue=config["catalogue"])
            admin = await admin_server.serve(served, config["admin_socket"])
            print(f"controller: listening on {host}:{port}", flush=True)
            serving = {"worker listener": listener.is_serving, "admin socket": admin.is_serving}
            if opened is not None:
                print(f"controller: API listening on {opened.url}", flush=True)
                serving["API listener"] = opened.serving
            # real sockets are looked at in real time, whatever times the protocol
            await listeners.until_one_dies(serving, SystemClock())
        except listeners.ListenerDied:
            for connection in list(listener.connections):
                transport.abort(connection)  # a worker that answers no close is not waited for
            raise
        finally:
            if admin is not None:
                admin.close()  # its clients are not waited for
            if opened is not None:
                await opened.close()


async def _open_api(controller: Controller, ledger: Ledger, config: dict[str, Any]) -> Any:
    # imported here: a controller without an API listener needs neither library
    from ralphd.dist.controller import api_listener

    context = tls.server_context(config, *API_TLS)
    gate = api.Gate(
        controller, ledger, host=config["api_host"], names=config["api_host_names"], max_body=config["max_body_bytes"]
    )
    opened = await api_listener.open_listener(api.create_app(gate), config["api_host"], config["api_port"], ssl=context)
    if config[API_PROXY_KEY]:
        _LOG.warning(
            "controller: warning: %s is set for the API listener at %s: a proxy is declared to terminate TLS"
            " in front of it, and no untrusted process may read, change or inject into the path from it",
            API_PROXY_KEY, opened.url,
        )
    return opened


def recover_backups(controller: Controller, ledger: Ledger) -> None:
    """Record ``indeterminate`` for every backup an earlier process started and did not finish (PRD
    B.7), before anything is served."""
    pending = ledger.read(
        lambda view: view.one("SELECT 1 FROM request_bindings WHERE action = 'backup' AND state = 'pending'")
    )
    if pending is None:  # most starts commit nothing here
        return
    at = writes.now(controller)

    def record(view: View) -> Decision:
        return Decision(audit.backups_unfinished(view, at=at))

    ledger.transition(record)


def _judge(
    catalogue: str, stores: Stores | None, seams: dict[str, Any], *, init: bool
) -> Judged | None:
    """Under the locks (`_judged`): what is in the stores and what the start table says of it, all read before
    anything is written; what it refuses is raised. ``None`` where no `stores` are given."""
    if stores is None:
        return None
    paths = startup.Paths(mark_mod.path_in(stores.marks_dir), journal_mod.path_in(stores.journal_dir), catalogue)
    found = reading.read(paths, init=init, migrations=seams.get("migrations", store.MIGRATIONS), fs=stores.fs)
    # a refusal leaves every file as it was found: nothing is written ahead of the verdict
    if not seam.enabled("classify_before_write") and isinstance(found.mark, mark_mod.Mark):
        if isinstance(found.journal, journal_mod.Reading) and found.journal.entries:
            startup.start(found, stores.fs)
    verdict = startup.decide(found)
    if verdict.action == startup.REFUSE:
        assert verdict.reason is not None
        raise StartRefused(verdict.reason, verdict.detail)
    return found, verdict


def _journalled(seams: dict[str, Any]) -> bool:
    """Whether this build keeps the journal: its migrations give a catalogue its position. Only a test's do
    until the journal is in use."""
    return store.latest_version(seams.get("migrations", store.MIGRATIONS)) >= startup.SCHEMA


def _upgrades(verdict: startup.Verdict, seams: dict[str, Any]) -> bool:
    """Whether the start upgrades b1's catalogue."""
    return verdict.action in _UPGRADES and _journalled(seams)


def _settle(judged: Judged, stores: Stores, seams: dict[str, Any]) -> None:
    """Before anything acts (P.3): the journal's torn tail is cut, it is synced again and the mark is moved,
    and where the catalogue is one entry behind (row 14) that entry is applied. An upgrade settles its own."""
    found, verdict = judged
    if verdict.action == startup.START:
        startup.start(found, stores.fs)
    elif verdict.action == startup.APPLY_LAST_ENTRY and _journalled(seams):
        try:
            conn = store.open_connection(found.paths.catalogue, connect=seams.get("connect", _connect))
            try:
                startup.apply_last_entry(found, conn, stores.fs)
            finally:
                conn.close()
        except (sqlite3.Error, store.CatalogueUnsupported) as exc:
            raise StartRefused(
                startup.CATALOGUE_UNUSABLE, f"the journal's last entry could not be applied: {exc}"
            ) from None


@contextlib.contextmanager
def _records(judged: Judged | None, stores: Stores | None, seams: dict[str, Any]) -> Iterator[Records | None]:
    """The journal and the mark as the start left them, for the ledger that keeps them; ``None`` for a
    build that keeps none. Controller time starts here, from the journal's last reading (P.1.6)."""
    if judged is None or stores is None or not _journalled(seams):
        yield None
        return
    paths = judged[0].paths
    try:
        found = journal_mod.read(paths.journal, stores.fs)
    except UnreadableRecord as exc:
        raise StartRefused(startup.JOURNAL_UNREADABLE, f"the journal can't be read: {exc}") from None
    assert found is not None and found.entries
    writer = journal_mod.Writer(paths.journal, found, stores.fs)
    try:
        yield Records(
            writer, found.entries[0].facts[0]["journal"], paths.mark,
            ControllerTime(SystemClock(), found.entries[-1].clock), stores.fs,
        )
    finally:
        writer.close()


def _makes_no_directory(judged: Judged) -> bool:
    return False


@contextlib.contextmanager
def _judged(
    catalogue: str, stores: Stores | None, seams: dict[str, Any], *, init: bool = False,
    lock: Callable[[str], RunLock] = _lock_to_write, makes: Callable[[Judged], bool] = _makes_no_directory,
) -> Iterator[Judged | None]:
    """The judgement of `_judge` under the journal's lock and the catalogue's, both held for the block.
    `makes` refuses further by raising, and says whether the form makes a missing directory of the journal.

    The journal's lock is on that directory, and a refusal makes nothing. So where the directory is
    missing, the stores are read once, under the catalogue's lock alone, and only past every refusal is it
    made, its lock taken before it has its name. What was read still holds then: a mark and a journal are
    written only under that lock, which nobody could hold. Where another controller made the directory
    first, both locks are taken as ever and everything is read again.
    """
    if stores is not None and _judges_first(catalogue, stores, seams, init=init):
        with lock(catalogue):
            judged = _judge(catalogue, stores, seams, init=init)
            assert judged is not None
            if makes(judged):
                with initialise.made_locked(stores.journal_dir, journal_lock, stores.fs) as made:
                    if made:
                        yield judged
                        return
    held = contextlib.nullcontext() if stores is None else journal_lock(stores.journal_dir)
    with held, lock(catalogue):
        judged = _judge(catalogue, stores, seams, init=init)
        if judged is not None:
            makes(judged)
        yield judged


def _judges_first(catalogue: str, stores: Stores, seams: dict[str, Any], *, init: bool) -> bool:
    """Whether the journal's directory is missing and the form says what the stores are all the same:
    ``--init``, and, where the migrations upgrade b1's catalogue, every form over a catalogue."""
    if not is_absent(stores.journal_dir, stores.fs):
        return False
    if init:
        return True
    latest = store.latest_version(seams.get("migrations", store.MIGRATIONS))
    return latest >= startup.SCHEMA and not is_absent(catalogue, stores.fs)


def _will_upgrade(catalogue: str, config: dict[str, Any], seams: dict[str, Any], judged: Judged) -> bool:
    """Whether the start upgrades b1's catalogue. What b1 refuses of the first admin's file is refused here,
    before anything is made or written: before an upgrade, and before the start that a journalled store
    settles."""
    found, verdict = judged
    upgrades = _upgrades(verdict, seams)
    settles = _journalled(seams) and verdict.action in (startup.START, startup.APPLY_LAST_ENTRY)
    if config["auth"] == "token" and (
        settles or (upgrades and found.catalogue.schema_version == startup.B1_SCHEMA)
    ):
        _open_checks(catalogue, _first_admin_file(config), seams)
    return upgrades


def _upgrade(judged: Judged, stores: Stores, seams: dict[str, Any]) -> None:
    """The upgrade of b1's catalogue, or the rest of it, under both locks."""
    found, verdict = judged
    try:
        _UPGRADES[verdict.action](
            found, migrations=seams["migrations"], now=ControllerTime(SystemClock()).now, fs=stores.fs,
            connect=seams.get("connect", _connect),
        )
    except startup.Refused as refused:
        raise StartRefused(refused.reason, refused.detail) from None
    except (sqlite3.Error, store.CatalogueUnsupported, store.CatalogueInconsistent, store.MigrationFailed) as exc:
        raise StartRefused(
            startup.UPGRADE_UNFINISHED, f"the upgrade failed, and the next start continues it: {exc}"
        ) from None


def _first_admin_file(config: dict[str, Any]) -> upgrading.Also:
    def check(copy: sqlite3.Connection, found: cls.Classification) -> None:
        assert found.catalogue_id is not None and found.schema_version is not None
        first_admin.check(copy, found.catalogue_id, found.schema_version, config[first_admin.KEY])

    return check


def _open_checks(catalogue: str, also: upgrading.Also, seams: dict[str, Any]) -> None:
    """The checks of an ordinary start on a private copy of the catalogue, which writes nothing."""
    try:
        verdict = upgrading.inspect_upgrade(catalogue, also=also, **seams)
    except first_admin.FileUnsafe as exc:
        raise StartRefused(first_admin.UNSAFE, str(exc)) from None
    if verdict.reason is not None:
        raise StartRefused(verdict.reason, verdict.detail)


def _start(
    catalogue: str, config: dict[str, Any], serve: Serve, seams: dict[str, Any], stores: Stores | None = None
) -> None:
    check_actions()
    check_worker_listener(config)  # before the lock file, the catalogue, a listener or a socket
    check_api_combinations(config)
    # files that cannot be loaded are refused before anything opens
    tls.server_context(config, *WORKER_TLS)
    if config["api_host"] is not None:
        tls.server_context(config, *API_TLS)
    check_directories(config, stores)
    makes = functools.partial(_will_upgrade, catalogue, config, seams)
    with _judged(catalogue, stores, seams, lock=_lock_to_start, makes=makes) as judged:
        if stores is not None and judged is not None:
            if _upgrades(judged[1], seams):
                _upgrade(judged, stores, seams)
            else:
                _settle(judged, stores, seams)
        tokens_on = config["auth"] == "token"
        try:
            conn = open_catalogue(catalogue, also=_first_admin_file(config) if tokens_on else None, **seams)
        except first_admin.FileUnsafe as exc:
            raise StartRefused(first_admin.UNSAFE, str(exc)) from None
        try:
            with _records(judged, stores, seams) as records:
                _serve(conn, config, serve, records, tokens_on)
        finally:
            conn.close()


def _serve(
    conn: sqlite3.Connection, config: dict[str, Any], serve: Serve, records: Records | None, tokens_on: bool
) -> None:
    """The controller over the open catalogue, until `serve` returns."""
    controller = Controller(
        clock=SystemClock(),
        retransmit_interval=config["heartbeat_interval"],
        request_timeout=config["request_timeout"],
        token_default_days=config["token_default_days"],
        token_max_days=config["token_max_days"],
        node_auth=config["node_auth"],
        auth=config["auth"],
        max_unwelcomed=config["max_unwelcomed_connections"],
        link_max_calls=config["link_max_calls"],
        link_credit_frames=config["link_credit_frames"],
        max_clients=config["max_clients"],
        download_stall=config["download_stall_timeout"],
        viewer_stall=config["viewer_stall_timeout"],
        call_limit=config["call_limit"],
    )
    ledger = Ledger(conn, records=records)
    recover_backups(controller, ledger)
    if tokens_on:
        try:
            first_admin.start_step(controller, ledger, config[first_admin.KEY])
        except first_admin.FileUnsafe as exc:
            raise StartRefused(first_admin.UNSAFE, str(exc)) from None
    try:
        asyncio.run(serve(controller, config, ledger))
    finally:
        controller.refusals.write_counts(ledger)  # a stop loses no count, only a crash


def _init(catalogue: str, seams: dict[str, Any], stores: Stores | None = None) -> None:
    with _judged(catalogue, stores, seams, init=True, makes=lambda judged: True) as judged:
        if stores is not None:  # also durable, where an earlier try made them
            initialise.make_directories(stores.journal_dir, stores.marks_dir, fs=stores.fs)
        if judged is not None and stores is not None and _journalled(seams):
            new_id = _make_stores(judged, stores, seams)
        else:
            new_id = init_catalogue(catalogue, connect=seams.get("connect", sqlite3.connect))
    print(new_id, flush=True)


def _make_stores(judged: Judged, stores: Stores, seams: dict[str, Any]) -> str:
    """The journal, the catalogue and the mark, or the rest of them (A.3)."""
    try:
        return initialise.perform(
            judged[0], migrations=seams["migrations"], now=ControllerTime(SystemClock()).now, fs=stores.fs,
            connect=seams.get("connect", sqlite3.connect),
        )
    except (sqlite3.Error, store.CatalogueUnsupported, store.MigrationFailed) as exc:
        raise StartRefused(
            startup.INIT_UNFINISHED, f"`--init` failed, and the next `--init` finishes it: {exc}"
        ) from None


def _recover(
    catalogue: str, config: dict[str, Any], token_file: str, seams: dict[str, Any], stores: Stores | None = None
) -> None:
    check_directories(config, stores)
    # disabled, the offline tool writes without reading the journal and the mark (P.3)
    if not seam.enabled("offline_same_table"):
        stores = None
    with _judged(catalogue, stores, seams) as judged:
        if judged is not None and judged[1].action == startup.CONTINUE_UPGRADE:
            raise StartRefused(
                startup.UPGRADE_UNFINISHED,
                f"an upgrade is unfinished: an ordinary start continues it{startup.UNCHANGED}",
            )
        try:
            conn = open_for_recovery(catalogue, token_file, **seams)
            try:
                if judged is not None and stores is not None:  # every refusal is behind
                    _settle(judged, stores, seams)
                with _records(judged, stores, seams) as records:
                    controller = Controller(clock=SystemClock())
                    token_id = first_admin.recover(controller, Ledger(conn, records=records), token_file)
            finally:
                conn.close()
        except first_admin.FileUnsafe as exc:
            raise StartRefused(first_admin.UNSAFE, str(exc)) from None
    print(token_id, flush=True)


def _arguments(argv: list[str]) -> tuple[str, str, str | None] | None:
    """The form of the command, its configuration and its token file; ``None`` when it is none."""
    match argv:
        case ["--new-admin-token", config, "--token-file", token_file] if token_file:
            # made absolute without normalising, so that the system resolves what the caller wrote
            return "recover", config, os.path.join(os.getcwd(), token_file)
        case ["--init", config]:
            return "init", config, None
        case [config] if config not in ("--init", "--new-admin-token"):
            return "start", config, None
    return None


def main(
    argv: list[str], *, serve: Serve = serve_forever, stores: Stores | None = None, **seams: Any
) -> int:
    """Run one form of the command; `serve`, `stores` and the classifier's `seams`, its `migrations`
    among them, are a test's to give."""
    arguments = _arguments(argv)
    if arguments is None:
        print(
            "usage: python -m ralphd.dist.controller [--init] <config>\n"
            "       python -m ralphd.dist.controller --new-admin-token <config> --token-file <new path>",
            file=sys.stderr,
        )
        return EXIT_BAD_CONFIG
    form, path, token_file = arguments
    try:
        config = load_config(path)
        if form == "init":
            check_combinations(config)
            check_directories(config, stores)
            _init(config["catalogue"], seams, stores)
        elif token_file is not None:
            check_combinations(config)
            _recover(config["catalogue"], config, token_file, seams, stores)
        else:
            _start(config["catalogue"], config, serve, seams, stores)
    except BadConfig as exc:
        print(f"controller: bad config: {exc}", file=sys.stderr)
        return EXIT_BAD_CONFIG
    except StartRefused as exc:
        print(f"controller: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    except OSError as exc:  # a listener or the admin socket, at its opening or later
        print(f"controller: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    return 0
