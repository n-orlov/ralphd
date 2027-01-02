"""How a worker is provisioned and how it starts (PRD Decision 2, P.4, P.14, D.3 row 39).

``python -m ralphd.dist.worker [--init] <config>``, ``python -m ralphd.dist.worker identity <config>``
and ``python -m ralphd.dist.worker join [--rotate] <config> [--token-file <file>]``.

The configuration is one JSON object: ``node`` (the node name), ``controller_url`` (``ws://`` or
``wss://``), ``state_dir``, ``run_root`` and ``launcher_socket`` (absolute paths), ``heartbeat_interval``,
``heartbeat_deadline``, ``backoff_base``, ``backoff_ceiling`` and ``retransmit_interval`` (whole
seconds) and, optionally, ``ca_file`` and ``read_threads`` (the threads that read files for the run
service, ``ralphd.dist.worker.reading``; 4 when left out). A ``wss://`` controller is verified, certificate and hostname,
against ``ca_file`` alone when it is set and else against the system store; no key turns that off.

The state directory, the run root, its authority directory (``ralphd.dist.protocol.authority_dir``) and
the directory of the launcher's socket are this user's alone:
both forms refuse one that is open to group or others, or another user's, before they open anything
(``ralphd.dist.protocol.private``). ``--init`` creates what it creates closed. ``node`` is bounded
(``ralphd.dist.protocol.names``), and so is the identity.

An installation is one random identity held twice: in the state directory and in the run-root marker.
``--init`` creates both, and is the only path that ever does. An ordinary start only reads them, and
refuses before it has created or sent anything.

The state directory and the run root each hold a format mark (``ralphd.dist.protocol.upgrade``). A
start, ``identity`` and ``join`` judge the state directory's before anything is reconciled or dialled:
b1's is refused ``upgrade_needs_drain`` while a record is neither ``finished`` nor ``never_started``,
and else gets this format's. One without a mark, which is a1's, a newer and an unreadable one are refused.

``identity`` passes an ordinary start's checks, holding the same lock, and prints what ``register``
takes: the node name, the identity and a public key (``ralphd.dist.worker.keys.registrable``).
``join`` passes the same checks, holding the same lock, and enrols the installation's key with an
enrolment token (``ralphd.dist.worker.join``), which it reads from the named file or from standard
input and never takes as an argument.

The state directory holds the identity (``installation.json``), the binding to a catalogue
(``binding.json``: ``catalogue``, ``null`` until the first welcome, and the highest ``generation``
seen) and, in `ENTRY_DIRS`, everything the worker records about work: assignment records, the command
log, the evidence log, the event buffer, the welcome watermarks and the event sources first read
(``ralphd.dist.worker.records``). A start takes the state directory's lock before it reads anything.

A start that passed its checks (`serve_forever`) removes the temporary files that trims of event buffers
left behind (no other form of the command does), makes every ``begin`` without a ``done``
``unfinished``, sends the launcher each unfinished abort on an open record again, then dials, scans
and says hello (``ralphd.dist.worker.link``), ingests its engines' events
(``ralphd.dist.worker.ingest``), sends them on the link (``ralphd.dist.worker.session``) and handles
the commands the link brings (``ralphd.dist.worker.commands``). A ``pending`` record found at start is
only reported: the launcher is asked to start one when the controller's frame gives the authority
again (``ralphd.dist.worker.launch``).
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import os
import ssl
import sys
import uuid
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from ralphd.dist.lock import try_lock_directory
from ralphd.dist.protocol import (
    codec,
    engine_records,
    names,
    private,
    seam,
    token_shape,
    transport,
    upgrade,
)
from ralphd.dist.protocol.authority_dir import AUTHORITY_DIR
from ralphd.dist.protocol.clock import SystemClock
from ralphd.dist.protocol.durable import (
    REAL,
    Filesystem,
    UnreadableRecord,
    is_absent,
    is_temporary,
    read_record,
)
from ralphd.dist.store import schema2
from ralphd.dist.worker import (
    following,
    history,
    keys,  # loaded at the start: without the `dist` extra it exits first
    reading,
)
from ralphd.dist.worker import join as joining
from ralphd.dist.worker.commands import Commands
from ralphd.dist.worker.ingest import Ingestor, read_event
from ralphd.dist.worker.launch import Launches
from ralphd.dist.worker.launcher_client import LauncherClient
from ralphd.dist.worker.link import Renewal, backoff, stay_linked
from ralphd.dist.worker.records import (  # noqa: F401  (the directory names are this layout's too)
    ASSIGNMENTS_DIR,
    BINDING_FIELDS,
    BINDING_FILE,
    COMMANDS_DIR,
    ENTRY_DIRS,
    ScanFailed,
    WorkerRecords,
)
from ralphd.dist.worker.scan import Scanner
from ralphd.dist.worker.session import Session
from ralphd.dist.worker.worker import Worker

EXIT_REFUSED = 1
EXIT_BAD_CONFIG = 2
USAGE = (
    "usage: python -m ralphd.dist.worker [--init | identity] <config>\n"
    "       python -m ralphd.dist.worker join [--rotate] <config> [--token-file <file>]"
)
ENROLMENT_PREFIX = schema2.TOKEN_PREFIXES[1]
_TOKEN_READ = 4096  # far past a token and its line end

ALREADY_INITIALISED = "already_initialised"
MISSING = "installation_missing"
MISMATCH = "installation_mismatch"
INCONSISTENT = "installation_inconsistent"
LOCKED = "worker_locked"
REFUSAL_REASONS: tuple[str, ...] = (
    ALREADY_INITIALISED, MISSING, MISMATCH, INCONSISTENT, LOCKED, upgrade.UNDRAINED, *upgrade.MARK_REFUSALS,
    private.NOT_PRIVATE,
)

IDENTITY_FILE = "installation.json"
IDENTITY_FIELDS = engine_records.RUN_ROOT_MARKER_FIELDS  # the marker is the identity, written twice

_PATHS = ("state_dir", "run_root", "launcher_socket")
CONFIG_FIELDS: dict[str, codec.Field] = {
    "node": codec.STR,
    "controller_url": codec.STR,
    "state_dir": codec.STR,
    "run_root": codec.STR,
    "launcher_socket": codec.STR,
    "ca_file": codec.nullable(codec.STR),
    "heartbeat_interval": codec.POS,
    "heartbeat_deadline": codec.POS,
    "backoff_base": codec.POS,
    "backoff_ceiling": codec.POS,
    "retransmit_interval": codec.POS,
    "read_threads": codec.POS,
}


class BadConfig(Exception):
    """The configuration cannot be used."""


class BadToken(Exception):
    """What `join` was given is no enrolment token. It never holds any of it."""


class StartRefused(Exception):
    """The worker does not start; `reason` is the stable word for why."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class Installation:
    """What a start that passed its checks found. An unbound one has no `catalogue`."""

    identity: str
    catalogue: str | None
    generation: int | None


Serve = Callable[[Worker, dict[str, Any], Installation], Awaitable[None]]


def load_config(path: str) -> dict[str, Any]:
    try:
        with open(path, "rb") as handle:
            found = codec.decode(handle.read())
        if isinstance(found, dict):
            found.setdefault("ca_file", None)
            found.setdefault("read_threads", reading.THREADS)
        config = codec.decode_object(found, CONFIG_FIELDS)
        transport.check_url(config["controller_url"])
    except (OSError, ValueError, codec.CodecError, transport.TransportRefusal) as exc:
        raise BadConfig(str(exc)) from None
    if not config["node"]:
        raise BadConfig("node is a non-empty string")
    if names.too_long(config["node"]):
        raise BadConfig(f"node is {names.BOUND}")
    for name in _PATHS:
        if not os.path.isabs(config[name]) or "\0" in config[name]:
            raise BadConfig(f"{name} is an absolute path")
    if config["ca_file"] is not None and (not config["ca_file"] or "\0" in config["ca_file"]):
        raise BadConfig("ca_file is a path")
    if config["ca_file"] is not None and urlsplit(config["controller_url"]).scheme != "wss":
        raise BadConfig("ca_file is for a wss:// controller_url")
    if config["heartbeat_deadline"] <= config["heartbeat_interval"]:
        raise BadConfig("heartbeat_deadline is longer than heartbeat_interval")
    if config["backoff_ceiling"] < config["backoff_base"]:
        raise BadConfig("backoff_ceiling is at least backoff_base")
    return config


def _exists(path: str) -> bool:
    return os.path.lexists(path)


def _create(path: str, data: bytes, fs: Filesystem) -> None:
    """A new file at `path` holding `data`, durable with its name; `FileExistsError` otherwise."""
    fd = fs.create(path)  # O_EXCL
    try:
        fs.write(fd, data)
        fs.fsync(fd)
    finally:
        fs.close(fd)
    fs.fsync_dir(os.path.dirname(path))


def init_installation(
    state_dir: str, run_root: str, *, fs: Filesystem = REAL, format_mark: int = upgrade.FORMAT
) -> str:
    """``--init``: create the state directory and the run-root marker and return their fresh identity.

    Either one already there is ``already_initialised`` and nothing is created. Each is created
    exclusively. Both directories get their format marks, of `format_mark`, each before its identity,
    so that a directory that has one has its mark; a run root a launcher has already kept records in
    is left for that launcher to check and mark, and so is one that has a mark. A creation cut short
    leaves what it wrote: a start refuses it (``installation_missing``) and so does ``--init``.
    """
    state_dir = os.path.normpath(state_dir)
    marker = engine_records.run_root_marker_path(os.path.normpath(run_root))
    if _exists(state_dir) or _exists(marker):
        raise StartRefused(ALREADY_INITIALISED, "the state directory or the run-root marker exists")
    identity = uuid.uuid4().hex
    with private.creating_closed():
        _create_installation(state_dir, marker, identity, fs, format_mark)
    return identity


def _create_installation(state_dir: str, marker: str, identity: str, fs: Filesystem, format_mark: int) -> None:
    record = codec.canonical_dumps({"identity": identity})
    parent, root = os.path.dirname(state_dir), os.path.dirname(marker)
    fs.make_dir(parent)
    fs.fsync_dir(os.path.dirname(parent))
    try:
        os.mkdir(state_dir, 0o700)
    except FileExistsError:
        raise StartRefused(ALREADY_INITIALISED, "the state directory exists") from None
    # after the state directory: a run root inside it must not be what made it
    try:
        fs.make_dir(root)
    except OSError:
        with contextlib.suppress(OSError):
            os.rmdir(state_dir)
        raise
    fs.fsync_dir(parent)
    fs.fsync_dir(os.path.dirname(root))
    state_mark = os.path.join(state_dir, upgrade.STATE_MARK)
    upgrade.write_mark(state_mark, fs, value=format_mark)
    held = os.path.join(state_dir, IDENTITY_FILE)
    _create(held, record, fs)
    run_root_mark = os.path.join(root, upgrade.RUN_ROOT_MARK)
    unused = is_absent(os.path.join(root, ".launcher"), fs)
    marks = unused and is_absent(run_root_mark, fs)
    if marks:
        upgrade.write_mark(run_root_mark, fs, value=format_mark)
    # closed (P.6), and before the identity, as everything that a start counts on
    private.make_directories(os.path.join(root, AUTHORITY_DIR), fs=fs)
    try:
        _create(marker, record, fs)
    except FileExistsError:
        # another's marker: take back the state directory and the mark this call made
        with contextlib.suppress(OSError):
            if unused:  # this call made `.launcher`: nothing of it is left behind
                os.rmdir(os.path.join(root, AUTHORITY_DIR))
                os.rmdir(os.path.join(root, ".launcher"))
        with contextlib.suppress(OSError):
            if marks:
                fs.unlink(run_root_mark)
            fs.unlink(held)
            fs.unlink(state_mark)
            os.rmdir(state_dir)
        raise StartRefused(ALREADY_INITIALISED, "the run-root marker exists") from None


def _identity(path: str, fs: Filesystem) -> str:
    try:
        record = read_record(path, IDENTITY_FIELDS, fs)
    except UnreadableRecord as exc:
        raise StartRefused(MISSING, f"no identity can be read: {exc}") from None
    if record is None or not record["identity"]:
        raise StartRefused(MISSING, f"no identity at {path}")
    if names.too_long(record["identity"]):
        raise StartRefused(MISSING, f"the identity at {path} is not {names.BOUND}")
    return record["identity"]


def _holds_an_entry(directory: str) -> bool:
    """Whether anything is recorded there. What cannot be looked at is taken to hold something."""
    try:
        with os.scandir(directory) as entries:
            return any(not is_temporary(entry.name) for entry in entries)
    except FileNotFoundError:
        return os.path.islink(directory)
    except OSError:
        return True


def check_installation(state_dir: str, run_root: str, *, fs: Filesystem = REAL) -> Installation:
    """An ordinary start's checks, which only read.

    ``installation_missing`` when either identity is absent or unreadable, ``installation_mismatch``
    when they differ, ``installation_inconsistent`` when no catalogue is bound and yet a record, log
    or evidence entry exists, or when the binding cannot be read.
    """
    identity = _identity(os.path.join(state_dir, IDENTITY_FILE), fs)
    marked = _identity(engine_records.run_root_marker_path(run_root), fs)
    if identity != marked:
        raise StartRefused(MISMATCH, "the state directory and the run-root marker name different installations")
    try:
        binding = read_record(os.path.join(state_dir, BINDING_FILE), BINDING_FIELDS, fs)
    except UnreadableRecord as exc:
        raise StartRefused(INCONSISTENT, f"the binding cannot be read: {exc}") from None
    if binding is not None and binding["catalogue"] is not None:
        return Installation(identity, binding["catalogue"], binding["generation"])
    found = [name for name in ENTRY_DIRS if _holds_an_entry(os.path.join(state_dir, name))]
    if found:
        raise StartRefused(INCONSISTENT, f"no catalogue is bound, yet there are entries in {', '.join(found)}")
    return Installation(identity, None, None if binding is None else binding["generation"])


def check_directories(config: dict[str, Any]) -> None:
    """Refuse a state directory, run root, authority directory or directory of the launcher's socket not
    this user's alone."""
    socket_dir = os.path.dirname(config["launcher_socket"])
    authority = os.path.join(config["run_root"], AUTHORITY_DIR)
    why = private.problem((config["state_dir"], config["run_root"], authority, socket_dir))
    if why is not None:
        raise StartRefused(private.NOT_PRIVATE, why)


@contextlib.contextmanager
def sole_worker(state_dir: str) -> Iterator[None]:
    """Hold the state directory for this process: one worker per state directory (``worker_locked``).

    A state directory that is not there is left to `check_installation` to refuse.
    """
    try:
        lock = try_lock_directory(state_dir)
    except (FileNotFoundError, NotADirectoryError):
        yield
        return
    if lock is None and seam.enabled("worker_locked"):
        raise StartRefused(LOCKED, "another worker runs on this state directory")
    try:
        yield
    finally:
        if lock is not None:
            lock.release()


async def require_format(store: WorkerRecords) -> None:
    """The refusal of the state directory's format mark (``ralphd.dist.protocol.upgrade``), with
    nothing changed."""
    try:
        await store.require_format()
    except upgrade.Refused as exc:
        raise StartRefused(exc.reason, exc.detail) from None


async def make_ready(store: WorkerRecords, config: dict[str, Any]) -> ssl.SSLContext | None:
    """The last checks of an ordinary start, and after them the authority directory (P.6), made closed
    where it is missing and durable in any case; the TLS context to dial with. Doing it again changes
    nothing. `BadConfig`, before anything is written, when the CA file cannot be loaded, and the refusal
    of the format mark [`require_format`] over a state directory this process may not keep."""
    try:
        context = transport.tls_context(config["controller_url"], config["ca_file"])
    except OSError as exc:  # an ssl.SSLError is one
        raise BadConfig(f"ca_file cannot be loaded: {exc}") from None
    await require_format(store)
    private.make_directories(os.path.join(config["run_root"], AUTHORITY_DIR), fs=store.fs)
    return context


async def serve_forever(worker: Worker, config: dict[str, Any], installation: Installation) -> None:
    """Run the checked installation until cancelled (P.14).

    ``installation_inconsistent`` when the command log cannot be listed, and the refusals of `make_ready`.
    """
    context = await make_ready(worker.store, config)
    await worker.store.drop_trim_leftovers()  # the lock is held, and nothing else has begun
    print(f"worker: installation {installation.identity} checked", flush=True)
    try:
        await worker.store.complete_from_authority()  # before a1's handling of unfinished commands
    except ScanFailed as exc:  # the scan of each dial does it again, and fails while it cannot
        print(f"worker: {exc}", file=sys.stderr, flush=True)
    try:
        marked = await worker.store.unfinish_begun()
    except ScanFailed as exc:
        raise StartRefused(INCONSISTENT, f"the command log cannot be read: {exc}") from None
    launcher = LauncherClient(
        socket_path=config["launcher_socket"], run_root=config["run_root"], identity=installation.identity
    )
    scanner = Scanner(
        store=worker.store,
        bind=launcher.bind,
        query=launcher.query,
        run_root=config["run_root"],
        node=config["node"],
        identity=installation.identity,
        clock=worker.clock,
    )
    newest: Session | None = None  # the latest link's

    async def report(entry):
        if newest is not None:
            # a link that ended carries nothing: the next hello does
            with contextlib.suppress(*transport.LINK_ERRORS, transport.TransportRefusal):
                await newest.report(entry)

    async def publish():
        if newest is not None:
            with contextlib.suppress(*transport.LINK_ERRORS, transport.TransportRefusal):
                await newest.publish()

    async def running_engine(record):
        if newest is not None:
            with contextlib.suppress(*transport.LINK_ERRORS, transport.TransportRefusal):
                await newest.live(record)

    async def answered(command, binding, reply):
        ingestor.wake(binding["assignment"])  # an abort may have ended it, which its record is to say
        if newest is not None:
            with contextlib.suppress(*transport.LINK_ERRORS, transport.TransportRefusal):
                await newest.result(command, binding, reply)

    commands = Commands(
        store=worker.store,
        run_root=config["run_root"],
        query=launcher.query,
        request=launcher.request,
        clock=worker.clock,
        answered=answered,
        acted=lambda assignment: ingestor.wake(assignment),
    )
    renewal = Renewal()

    def unproven(assignment):
        # the `hello` to come holds the run, and an answer of a held run is not applied: the link
        # stands until the assignment's commands are answered on it
        if commands.answering(assignment) or (newest is not None and newest.owes_answer()):
            return False
        renewal()
        return True

    ingestor = Ingestor(
        store=worker.store,
        query=launcher.query,
        report=report,
        run_root=config["run_root"],
        clock=worker.clock,
        buffered=publish,
        live=running_engine,
        unproven=unproven,
    )
    launches = Launches(
        store=worker.store,
        request=launcher.request,
        clock=worker.clock,
        delay=backoff(config["backoff_base"], config["backoff_ceiling"]),
        taken=ingestor.wake,
    )

    def read(event):
        return read_event(os.path.join(config["run_root"], event["run"]), event)

    def session(send):
        nonlocal newest
        newest = Session(
            store=worker.store,
            launches=launches,
            send=send,
            node=config["node"],
            identity=installation.identity,
            clock=worker.clock,
            retransmit_interval=config["retransmit_interval"],
            read_event=read,
            read_launcher=launcher.query,
            attempt=worker.store.attempt(),  # the dial that has just said its `hello`
            handled=ingestor.wake,  # what was applied, never an acknowledgement
            history_lost=ingestor.history_lost,
            heartbeat_interval=config["heartbeat_interval"],
            commands=commands,
        )
        return newest

    # a hand-built configuration may leave the key out
    readers = reading.Readers(
        reading.Pool(config.get("read_threads", reading.THREADS)), worker.clock,
        {
            **history.operations(config["run_root"], worker.store),
            **following.operations(config["run_root"], worker.store, worker.clock),
        },
    )

    try:
        await commands.reissue(marked)
        async with asyncio.TaskGroup() as running:
            worker.store.task_group = running  # a delayed trim ends with this worker
            worker.store.owed_again = ingestor.wake
            running.create_task(launches.run())
            running.create_task(ingestor.run())
            running.create_task(
                stay_linked(
                    scanner, config, session, jitter=worker.jitter, context=context, renewal=renewal,
                    readers=readers,
                    keys=functools.partial(keys.held, config["state_dir"]),
                    bound=lambda: worker.store.binding()["catalogue"],
                    promote=functools.partial(keys.promote, config["state_dir"]),
                )
            )
    finally:
        worker.store.task_group = None
        worker.store.owed_again = None
        readers.pool.close()
        commands.close()
        await launcher.close()


def identify(config: dict[str, Any], *, format_mark: int = upgrade.FORMAT) -> dict[str, str]:
    """``identity``: what ``register`` takes of this installation, a candidate key stored if it has
    none. The worker's lock is held, and every check of its start is made before anything is written."""
    state_dir = config["state_dir"]
    with sole_worker(state_dir):
        installation = check_installation(state_dir, config["run_root"])
        asyncio.run(require_format(WorkerRecords(state_dir, format_mark=format_mark)))
        try:
            key = keys.registrable(state_dir)
        except UnreadableRecord as exc:
            raise StartRefused(INCONSISTENT, f"the node key cannot be read: {exc}") from None
    return {"node": config["node"], "identity": installation.identity, "public_key": key.public_key}


def read_token(path: str | None) -> str:
    """The enrolment token in the file at `path`, or on standard input when there is none."""
    try:
        if path is None:
            data = sys.stdin.buffer.read(_TOKEN_READ)
        else:
            with open(path, "rb") as handle:
                data = handle.read(_TOKEN_READ)
    except OSError as exc:
        raise BadToken(f"the token cannot be read: {exc}") from None
    token = data.strip().decode("ascii", "replace")
    if token_shape.named(token, ENROLMENT_PREFIX) is None:
        raise BadToken(f"{'standard input' if path is None else path} holds no enrolment token")
    return token


def join(config: dict[str, Any], token: str, *, rotate: bool, format_mark: int = upgrade.FORMAT) -> str:
    """``join``: enrol this installation with `token` and say what was done. The worker's lock is held,
    and every check of its start is made before anything is written or dialled."""
    catalogue, _ = token_shape.named(token, ENROLMENT_PREFIX)
    state_dir = config["state_dir"]
    with sole_worker(state_dir):
        installation = check_installation(state_dir, config["run_root"])
        try:
            context = transport.tls_context(config["controller_url"], config["ca_file"])
        except OSError as exc:  # an ssl.SSLError is one
            raise BadConfig(f"ca_file cannot be loaded: {exc}") from None
        asyncio.run(require_format(WorkerRecords(state_dir, format_mark=format_mark)))
        try:
            return asyncio.run(
                joining.enrol(
                    config, identity=installation.identity, bound=installation.catalogue, token=token,
                    catalogue=catalogue, rotate=rotate, context=context, clock=SystemClock(),
                )
            )
        except UnreadableRecord as exc:
            raise StartRefused(INCONSISTENT, f"the node key cannot be read: {exc}") from None
        except joining.Refused as exc:
            raise StartRefused(exc.reason, exc.detail) from None


def _join_arguments(rest: list[str]) -> tuple[bool, str, str | None] | None:
    """``[--rotate] <config> [--token-file <file>]`` as (rotate, config, file), else ``None``. A token
    among them is refused too: an argument is read by any process of the machine."""
    if any(schema2.token_shaped(word) for word in rest):
        return None
    rotate = rest[:1] == ["--rotate"]
    rest = rest[1:] if rotate else rest
    if len(rest) == 1:
        return rotate, rest[0], None
    if len(rest) == 3 and rest[1] == "--token-file":
        return rotate, rest[0], rest[2]
    return None


def main(argv: list[str], *, serve: Serve = serve_forever, format_mark: int = upgrade.FORMAT) -> int:
    """Run one form of the command; `serve` is a test's to replace. `format_mark` is the format of the
    state directory's and the run root's marks that the worker is of."""
    init = argv[:1] == ["--init"]
    identifies = argv[:1] == ["identity"] and len(argv) > 1
    joins = argv[:1] == ["join"] and len(argv) > 1
    rest = argv[1:] if init or identifies else argv
    rotate, token_file = False, None
    if joins:
        asked = _join_arguments(argv[1:])
        rest = [] if asked is None else [asked[1]]
        if asked is not None:
            rotate, _, token_file = asked
    if len(rest) != 1:
        print(USAGE, file=sys.stderr)
        return EXIT_BAD_CONFIG
    try:
        config = load_config(rest[0])
    except BadConfig as exc:
        print(f"worker: bad config: {exc}", file=sys.stderr)
        return EXIT_BAD_CONFIG
    try:
        check_directories(config)  # before anything is opened or created
        if init:
            identity = init_installation(config["state_dir"], config["run_root"], format_mark=format_mark)
            print(identity, flush=True)
        elif identifies:
            print(codec.canonical_dumps(identify(config, format_mark=format_mark)).decode(), flush=True)
        elif joins:
            done = join(config, read_token(token_file), rotate=rotate, format_mark=format_mark)
            print(f"worker: node {config['node']} {done}", flush=True)
        else:
            with sole_worker(config["state_dir"]):
                installation = check_installation(config["state_dir"], config["run_root"])
                store = WorkerRecords(config["state_dir"], format_mark=format_mark)
                with contextlib.suppress(BadConfig, StartRefused):  # `serve` refuses it, by the same checks
                    asyncio.run(make_ready(store, config))
                worker = Worker(clock=SystemClock(), store=store)
                asyncio.run(serve(worker, config, installation))
    except BadConfig as exc:
        print(f"worker: bad config: {exc}", file=sys.stderr)
        return EXIT_BAD_CONFIG
    except BadToken as exc:
        print(f"worker: {exc}", file=sys.stderr)
        return EXIT_BAD_CONFIG
    except StartRefused as exc:
        print(f"worker: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    except OSError as exc:  # --init, identity or join could not write what it had to
        print(f"worker: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    return 0
