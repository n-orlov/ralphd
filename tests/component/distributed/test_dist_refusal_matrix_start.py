"""D.3 rows 1-10 and 39: what ``--init`` and an ordinary start refuse, controller and worker.

Rows 1-10, the controller's:

Each refusal is observed through the start path twice, on the same files: in this process, through the
command's ``main``, and as a real ``python -m ralphd.dist.controller`` child, for its exit status and
diagnostics. Both times the catalogue, its ``-wal`` and its ``-shm`` are byte for byte (and in
modification time) as they were, the only new file is the controller's lock and no socket is bound or
listened on. The catalogues are those of the classifier's and the consistency check's own cases.

Row 39, provisioning: a refused ``python -m ralphd.dist.worker``, in process and as a child, leaves
every file as it was, runs nothing and neither binds nor connects a socket; a refused ``register``
changes nothing in the catalogue.
"""

from __future__ import annotations

import contextlib
import errno
import os
import select
import shutil
import socket
import signal
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import start
from ralphd.dist.controller.ledger import Ledger
from ralphd.dist.lock import try_lock_file
from ralphd.dist.protocol import codec, engine_records, upgrade
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import classify as cls
from ralphd.dist.store import consistency as cons
from ralphd.dist.worker import start as worker_start
from tests.component.distributed import journalled
from tests.component.distributed import test_dist_admin as admin_cases
from tests.component.distributed import test_dist_catalogue_classify as supplied
from tests.component.distributed import test_dist_catalogue_consistency as related
from tests.event_wait import wait_bound

pytestmark = pytest.mark.component

# the command as ``python -m`` runs it, with every socket it binds written to the file named first
_CHILD = """
import runpy, sys
log = sys.argv.pop(1)
def seen(event, args):
    if event in ("socket.bind", "socket.connect"):
        with open(log, "a") as handle:
            handle.write(f"{event} {args[1]!r}\\n")
sys.addaudithook(seen)
runpy.run_module("ralphd.dist.controller", run_name="__main__", alter_sys=True)
"""


@pytest.fixture
def work(tmp_path):
    root = tmp_path / "cat"
    root.mkdir(mode=0o700)
    return root


@pytest.fixture
def opened():
    with contextlib.ExitStack() as stack:
        yield stack


@pytest.fixture
def sockets(monkeypatch):
    """Every bind and listen of a socket in this process."""
    calls: list[tuple[str, tuple]] = []
    for name in ("bind", "listen"):
        real = getattr(socket.socket, name)

        def spy(self, *args, _real=real, _name=name):
            calls.append((_name, args))
            return _real(self, *args)

        monkeypatch.setattr(socket.socket, name, spy)
    return calls


def outer_reason(reason: str) -> tuple[str, str]:
    """The reason the start says for what a1 refused as `reason`, and what stands underneath: these stores
    have neither journal nor mark, so row 3 of P.3 decides, ahead of a1's own reason (B.6). One that is said
    before the stores are judged is written with a leading ``=``."""
    if reason.startswith("="):
        return reason[1:], ""
    if reason == cls.MISSING:
        return "not_initialised", ""
    if reason in (cls.EMPTY, cls.CORRUPT, cls.UNREADABLE, cls.TOO_NEW, cls.PATH_UNSUPPORTED, store.UNSUPPORTED,
                  "catalogue_inconsistent"):
        return "mark_missing", f"({reason}"
    return reason, ""


class Start:
    """One controller configuration and the two ways of running the command on it."""

    def __init__(self, tmp_path: Path, work: Path, catalogue: str | os.PathLike[str], root: Path | None = None) -> None:
        self.root = root or tmp_path  # everything a case builds is under it
        self.work = work
        self.catalogue = os.fspath(catalogue)
        self.admin_socket = tmp_path / "admin.sock"
        self.log = tmp_path / "sockets.log"
        self.config = tmp_path / "controller.json"
        self.config.write_bytes(
            codec.canonical_dumps(
                {
                    "listen_host": "127.0.0.1",
                    "listen_port": 0,
                    "catalogue": self.catalogue, **journalled.directories(self.catalogue),
                    "admin_socket": str(self.admin_socket),
                    "heartbeat_interval": 5,
                    "heartbeat_deadline": 15,
                    "auth": "none",
                    "node_auth": "none",
                }
            )
        )
        self.served: list[Ledger] = []

    async def _serve(self, controller, config, ledger) -> None:
        self.served.append(ledger)  # in place of the listener and the admin socket

    def here(self, *flags: str, **seams) -> int:
        return start.main([*flags, str(self.config)], serve=self._serve, **seams)

    def child_argv(self, *flags: str) -> list[str]:
        return [sys.executable, "-c", _CHILD, str(self.log), *flags, str(self.config)]

    def child(self, *flags: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            self.child_argv(*flags), cwd=self.work, capture_output=True, text=True, timeout=wait_bound(), check=False
        )

    def state(self) -> tuple[dict, set[str]]:
        """The catalogue, ``-wal`` and ``-shm`` (bytes and mtime), and every file under the case's root."""
        absolute = Path(os.path.abspath(self.catalogue))
        members = supplied._snapshot(absolute) if absolute.parent.is_dir() else {}
        members.pop("listing", None)
        return members, {os.path.relpath(path, self.root) for path in self.root.rglob("*")}

    def lock_name(self) -> str:
        return os.path.relpath(os.path.realpath(start.lock_file(self.catalogue)), os.path.realpath(self.root))

    def refused(self, reason: str, capsys, sockets, *flags: str, lock: bool = True, **seams) -> str:
        """Run here and, unless a seam injects the cause, as a child; return the diagnostic."""
        members, files = self.state()
        expected = files | ({self.lock_name()} if lock else set())
        assert self.here(*flags, **seams) == start.EXIT_REFUSED
        diagnostic = capsys.readouterr().err
        outer, underneath = outer_reason(reason)
        assert diagnostic.startswith(f"controller: {outer}: ") and underneath in diagnostic, diagnostic
        assert self.state() == (members, expected)
        assert (self.served, sockets) == ([], [])
        if not seams:
            done = self.child(*flags)
            assert (done.returncode, done.stdout) == (start.EXIT_REFUSED, ""), done.stderr
            assert done.stderr.startswith(f"controller: {outer}: ") and underneath in done.stderr, done.stderr
            assert self.state() == (members, expected)
            assert not self.log.exists(), self.log.read_text()
        assert not self.admin_socket.exists()
        return diagnostic


@pytest.fixture
def case(tmp_path, work, monkeypatch):
    def make(catalogue: str | os.PathLike[str]) -> Start:
        monkeypatch.chdir(work)  # a relative catalogue path means "relative to here"
        return Start(tmp_path, work, catalogue)

    return make


def _rows(*prefixes: str) -> pytest.MarkDecorator:
    chosen = [(build, reason, name) for name, build, reason in supplied.CASES if name.startswith(prefixes)]
    assert chosen
    return pytest.mark.parametrize(("build", "reason"), [c[:2] for c in chosen], ids=[c[2] for c in chosen])


def _catalogue(work: Path) -> Path:
    return supplied._catalogue(work)


# --- row 1 --------------------------------------------------------------------------------------------


def _existing_catalogue(work, opened):
    return _catalogue(work)


def _only_a_wal(work, opened):
    Path(f"{work / 'catalogue.db'}-wal").write_bytes(b"left behind")
    return work / "catalogue.db"


def _existing_empty_file(work, opened):
    (work / "catalogue.db").touch()
    return work / "catalogue.db"


def _existing_other_file(work, opened):
    (work / "catalogue.db").write_bytes(b"not a database" * 100)
    return work / "catalogue.db"


@pytest.mark.parametrize(
    "build",
    [_existing_catalogue, _only_a_wal, _existing_empty_file, _existing_other_file],
    ids=["catalogue", "only-the-wal", "empty-file", "other-file"],
)
def test_init_refuses_existing_catalogue(build, case, work, opened, capsys, sockets):
    case(build(work, opened)).refused("already_initialised", capsys, sockets, "--init")


def test_init_refuses_a_catalogue_that_is_in_use_beside_its_wal_and_shm(tmp_path, opened, capsys, sockets, monkeypatch):
    inside = tmp_path / "cat"
    inside.mkdir(mode=0o700)
    path = supplied._with_live_wal(inside, opened, "UPDATE catalogue_meta SET generation = 5")
    assert Path(f"{path}-shm").is_file()
    monkeypatch.chdir(path.parent)
    Start(tmp_path, path.parent, path).refused("already_initialised", capsys, sockets, "--init")


def test_init_over_a_catalogue_without_journal_and_mark_makes_nothing(case, work, capsys, sockets):
    path = _catalogue(work)
    case(path).refused("already_initialised", capsys, sockets, "--init", connect=sqlite3.connect)


def test_init_creates_an_owner_only_catalogue_with_a_fresh_id_that_a_start_accepts(case, work, capsys, sockets):
    ids = []
    for name in ("one.db", "two.db"):
        command = case(work / name)
        assert command.here("--init") == 0
        printed = capsys.readouterr().out.strip()
        assert stat.S_IMODE(os.stat(work / name).st_mode) == 0o600
        assert stat.S_ISREG(os.stat(work / f"{name}.lock").st_mode)
        verdict = cons.classify_with_consistency(work / name)
        assert (verdict.reason, verdict.catalogue_id) == (None, printed)
        ids.append(printed)
    assert len(set(ids)) == 2 and all(ids)
    assert sockets == []
    done = case(work / "three.db").child("--init")
    assert done.returncode == 0, done.stderr
    assert cons.classify_with_consistency(work / "three.db").catalogue_id == done.stdout.strip()


def test_init_that_fails_part_way_is_finished_by_the_next_init(case, work, capsys, sockets):
    command = case(work / "catalogue.db")

    def connect(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    assert command.here("--init", connect=connect) == start.EXIT_REFUSED
    assert capsys.readouterr().err.startswith("controller: init_unfinished: ")
    command.refused("init_unfinished", capsys, sockets)
    assert command.here("--init") == 0


# --- row 2 --------------------------------------------------------------------------------------------


@_rows("row2-")
def test_start_refuses_missing_catalogue(build, reason, case, work, opened, capsys, sockets):
    command = case(build(work, opened))
    command.refused(reason, capsys, sockets)
    assert reason == "catalogue_missing"
    assert not (work / "catalogue.db").exists()


def test_start_in_a_missing_directory_creates_nothing(case, work, capsys, sockets):
    case(work / "nowhere" / "catalogue.db").refused("=catalogue_missing", capsys, sockets, lock=False)
    case(work / "nowhere" / "catalogue.db").refused("=catalogue_unreadable", capsys, sockets, "--init", lock=False)
    assert os.listdir(work) == []


# --- rows 3, 4, 7, 8 and 9 ----------------------------------------------------------------------------


@_rows("row3-")
def test_start_refuses_empty_catalogue(build, reason, case, work, opened, capsys, sockets):
    case(build(work, opened)).refused("catalogue_empty", capsys, sockets)


@_rows("row4-")
def test_start_refuses_corrupt_catalogue(build, reason, case, work, opened, capsys, sockets):
    case(build(work, opened)).refused("catalogue_corrupt", capsys, sockets)


@_rows("row7-")
def test_start_refuses_newer_catalogue(build, reason, case, work, opened, capsys, sockets):
    case(build(work, opened)).refused("catalogue_too_new", capsys, sockets)


@_rows("row8-")
def test_start_refuses_unsupported_catalogue(build, reason, case, work, opened, capsys, sockets):
    case(build(work, opened)).refused("catalogue_unsupported", capsys, sockets)


@_rows("row9-")
def test_start_refuses_aliased_catalogue_path(build, reason, case, work, opened, capsys, sockets):
    case(build(work, opened)).refused("catalogue_path_unsupported", capsys, sockets)


# --- row 5 --------------------------------------------------------------------------------------------


def _fail_copy(suffix: str):
    def copier(source, target):
        if str(source).endswith(suffix):
            raise OSError(errno.EIO, "Input/output error")
        cls._copy_file(source, target)

    return copier


def _passing(work):
    """A catalogue with its journal and mark, which a start takes."""
    path = _catalogue(work)
    journalled.ensure(path)
    return path


def _fail_driver(*args, **kwargs):
    error = sqlite3.OperationalError("disk I/O error")
    error.sqlite_errorcode = 10  # SQLITE_IOERR
    raise error


@pytest.mark.parametrize(
    ("build", "seams"),
    [
        (supplied._wal_is_a_directory, {}),
        (_existing_catalogue, {"copier": _fail_copy("catalogue.db")}),
        (lambda work, opened: supplied._with_live_wal(
            work, opened, "UPDATE catalogue_meta SET generation = 5", store.MIGRATIONS),
         {"copier": _fail_copy("-wal")}),
        (_existing_catalogue, {"connect": _fail_driver}),
    ],
    ids=["wal-is-a-directory", "io-error-on-the-file", "io-error-on-the-wal", "io-error-from-the-factory"],
)
def test_start_refuses_unreadable_catalogue(build, seams, tmp_path, work, opened, capsys, sockets, monkeypatch):
    path = build(work, opened)
    monkeypatch.chdir(path.parent)
    Start(tmp_path, path.parent, path).refused("catalogue_unreadable", capsys, sockets, **seams)


# --- row 6 --------------------------------------------------------------------------------------------


def _one_fixture_per_relation() -> list[tuple]:
    first: dict[str, tuple] = {}
    for fixture in related.FIXTURES:
        first.setdefault(fixture[0], fixture)
    assert set(first) == set(cons.RELATIONS)
    return list(first.values())


@pytest.mark.parametrize(
    ("relation", "name", "relaxed", "statements"), _one_fixture_per_relation(), ids=lambda value: str(value)[:40]
)
def test_start_refuses_inconsistent_catalogue(relation, name, relaxed, statements, case, work, opened, capsys, sockets):
    path = related._catalogue(work, relaxed=relaxed)
    related._break(path, statements, opened, keep_wal=True)  # the damage is only in the -wal
    assert Path(f"{path}-wal").stat().st_size > 0 and Path(f"{path}-shm").is_file()
    diagnostic = case(path).refused("catalogue_inconsistent", capsys, sockets)
    assert f"{relation}: " in diagnostic or "more)" in diagnostic, diagnostic


# --- row 10 and the order of a start ------------------------------------------------------------------


def _listening(process: subprocess.Popen) -> tuple[str, int]:
    assert process.stdout is not None
    ready, _, _ = select.select([process.stdout], [], [], wait_bound())
    assert ready, "the controller never said it listens"
    line = process.stdout.readline()
    assert line.startswith("controller: listening on "), line or process.stderr.read()
    host, _, port = line.split()[-1].rpartition(":")
    return host, int(port)


@contextlib.contextmanager
def _running(command: Start):
    """A real controller that has started, killed at the end."""
    process = subprocess.Popen(
        command.child_argv(), cwd=command.work, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    try:
        yield process, _listening(process)
    finally:
        process.kill()
        process.communicate(timeout=wait_bound())


def test_a_start_that_passes_opens_the_listener_and_an_owner_only_admin_socket(case, work):
    command = case(_passing(work))
    with _running(command) as (_, address):
        assert stat.S_IMODE(os.stat(command.admin_socket).st_mode) == 0o600
        with socket.create_connection(address, timeout=wait_bound()):
            pass
        with socket.socket(socket.AF_UNIX) as admin:
            admin.settimeout(wait_bound())
            admin.connect(str(command.admin_socket))
        # the observation the refusals rest on: both bindings are in the child's log
        bound = command.log.read_text().splitlines()
        assert [line.split()[0] for line in bound] == ["socket.bind", "socket.bind"]
        assert str(command.admin_socket) in bound[1]


def test_second_controller_fails_closed(tmp_path, case, work, capsys, sockets):
    command = case(_passing(work))
    with _running(command):
        (tmp_path / "second").mkdir(mode=0o700)
        second = Start(tmp_path / "second", work, command.catalogue, root=tmp_path)
        second.refused("controller_locked", capsys, sockets)
        second.refused("controller_locked", capsys, sockets, "--init")
    # the lock dies with its holder, kill -9 included
    assert command.here() == 0
    assert len(command.served) == 1


def test_the_lock_is_taken_before_the_catalogue_is_looked_at(case, work, capsys, sockets):
    (work / "catalogue.db").write_bytes(b"not a database" * 100)
    command = case(work / "catalogue.db")
    with try_lock_file(start.lock_file(command.catalogue)):
        command.refused("controller_locked", capsys, sockets)
    command.refused("catalogue_corrupt", capsys, sockets)


def test_a_start_that_passes_holds_the_lock_and_serves_on_the_migrated_catalogue(case, work):
    command = case(_passing(work))
    observed: list = []

    async def serve(controller, config, ledger):
        version = ledger.read(lambda view: view.one("SELECT schema_version FROM catalogue_meta")[0])
        observed.append((try_lock_file(start.lock_file(command.catalogue)), version))

    assert start.main([str(command.config)], serve=serve) == 0
    assert observed == [(None, store.latest_version())]
    with try_lock_file(start.lock_file(command.catalogue)) as free:
        assert free is not None


# --- the command line and its configuration ------------------------------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        {"listen_port": 65536},
        {"admin_socket": "relative.sock"},
        {"catalogue": "", **journalled.directories("")},
        {"heartbeat_interval": 0},
        {"unknown": 1},
    ],
    ids=["port", "relative-admin-socket", "empty-catalogue", "zero-interval", "unknown-field"],
)
def test_a_bad_configuration_is_refused_before_anything_is_touched(change, case, work, capsys, sockets):
    command = case(work / "catalogue.db")
    command.config.write_bytes(codec.canonical_dumps(codec.decode(command.config.read_bytes()) | change))
    for flags in ((), ("--init",)):
        assert command.here(*flags) == start.EXIT_BAD_CONFIG
        assert capsys.readouterr().err.startswith("controller: bad config: ")
    assert (os.listdir(work), sockets) == ([], [])


def test_the_usage_is_refused_with_its_own_status(capsys):
    assert start.main([]) == start.EXIT_BAD_CONFIG
    assert start.main(["--init"]) == start.EXIT_BAD_CONFIG
    assert "usage: " in capsys.readouterr().err


# --- row 39: provisioning -----------------------------------------------------------------------------

# the worker command as ``python -m`` runs it, its sockets logged as the controller's are
_WORKER_CHILD = _CHILD.replace("ralphd.dist.controller", "ralphd.dist.worker")


def _tree(root: Path) -> dict[str, tuple]:
    """Every path under `root` with its mode, modification time and, for a file, its bytes."""
    found = {}
    for path in sorted(root.rglob("*")):
        status = os.lstat(path)
        data = path.read_bytes() if stat.S_ISREG(status.st_mode) else None
        found[str(path.relative_to(root))] = (status.st_mode, status.st_mtime_ns, data)
    return found


class Node:
    """One worker configuration and the two ways of running the command on it."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path / "node"  # the state directory and the run root, and nothing else
        self.root.mkdir(mode=0o700)
        self.state = self.root / "state"
        self.run_root = self.root / "runs"
        self.log = tmp_path / "sockets.log"
        self.config = tmp_path / "worker.json"
        self.values = {
            "node": "node-a",
            "controller_url": "ws://127.0.0.1:9",
            "state_dir": str(self.state),
            "run_root": str(self.run_root),
            "launcher_socket": str(tmp_path / "launcher.sock"),
            "heartbeat_interval": 5,
            "heartbeat_deadline": 15,
            "backoff_base": 1,
            "backoff_ceiling": 30,
            "retransmit_interval": 2,
        }
        self.configure()
        self.served: list[worker_start.Installation] = []

    def configure(self, **change) -> None:
        self.config.write_bytes(codec.canonical_dumps(self.values | change))

    @property
    def held(self) -> Path:
        return self.state / worker_start.IDENTITY_FILE

    @property
    def marker(self) -> Path:
        return Path(engine_records.run_root_marker_path(self.run_root))

    async def _serve(self, worker, config, installation) -> None:
        self.served.append(installation)  # in place of the running worker

    def here(self, *flags: str) -> int:
        return worker_start.main([*flags, str(self.config)], serve=self._serve)

    def child_argv(self, *flags: str) -> list[str]:
        return [sys.executable, "-c", _WORKER_CHILD, str(self.log), *flags, str(self.config)]

    def child(self, *flags: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            self.child_argv(*flags), capture_output=True, text=True, timeout=wait_bound(), check=False
        )

    def init(self, capsys) -> str:
        assert self.here("--init") == 0
        return capsys.readouterr().out.strip()

    def refused(self, reason: str, capsys, *flags: str) -> None:
        before = _tree(self.root)
        assert self.here(*flags) == worker_start.EXIT_REFUSED
        said = capsys.readouterr()
        assert said.err.startswith(f"worker: {reason}: "), said.err
        assert (said.out, self.served, _tree(self.root)) == ("", [], before)
        done = self.child(*flags)
        assert (done.returncode, done.stdout) == (worker_start.EXIT_REFUSED, ""), done.stderr
        assert done.stderr.startswith(f"worker: {reason}: "), done.stderr
        assert _tree(self.root) == before
        assert not self.log.exists(), self.log.read_text()

    def passes(self, capsys) -> worker_start.Installation:
        before = _tree(self.root)
        assert self.here() == 0, capsys.readouterr().err
        assert _tree(self.root) == before
        return self.served.pop()


def _identity_record(identity: str) -> bytes:
    return codec.canonical_dumps({"identity": identity})


def _refuses_init_over_what_is_there(tmp_path, capsys) -> None:
    for name in ("both", "state-only", "empty-state", "marker-only", "dangling-marker"):
        (tmp_path / name).mkdir(mode=0o700)
        node = Node(tmp_path / name)
        if name in ("both", "state-only", "marker-only"):
            node.init(capsys)
        if name == "state-only":
            node.marker.unlink()
        if name == "marker-only":
            node.held.unlink()
            (node.state / upgrade.STATE_MARK).unlink()
            node.state.rmdir()
        if name == "empty-state":
            node.state.mkdir(mode=0o700)
        if name == "dangling-marker":
            node.run_root.mkdir(mode=0o700)
            node.marker.symlink_to(node.root / "nothing")
        node.refused("already_initialised", capsys, "--init")


def _refuses_a_missing_identity(tmp_path, capsys) -> None:
    def nothing(node):
        pass

    def no_identity_file(node):
        node.held.unlink()

    def no_marker(node):
        node.marker.unlink()

    def no_run_root(node):
        node.marker.unlink()
        (node.run_root / upgrade.RUN_ROOT_MARK).unlink()
        shutil.rmtree(node.run_root / ".launcher")  # `--init` makes the authority directory in it
        node.run_root.rmdir()

    def torn_identity(node):
        node.held.write_bytes(node.held.read_bytes()[:-3])

    def torn_marker(node):
        node.marker.write_bytes(b"")

    def empty_identity(node):
        node.held.write_bytes(_identity_record(""))
        node.marker.write_bytes(_identity_record(""))

    for build in (nothing, no_identity_file, no_marker, no_run_root, torn_identity, torn_marker, empty_identity):
        (tmp_path / build.__name__).mkdir(mode=0o700)
        node = Node(tmp_path / build.__name__)
        if build is not nothing:
            node.init(capsys)
        build(node)
        node.refused("installation_missing", capsys)


def _refuses_two_identities(tmp_path, capsys) -> None:
    node = Node(tmp_path)
    node.init(capsys)
    node.marker.write_bytes(_identity_record("another-installation"))
    node.refused("installation_mismatch", capsys)


def _refuses_unbound_records(tmp_path, capsys) -> None:
    def entry(name):
        def build(node):
            (node.state / name).mkdir()
            (node.state / name / "one.json").write_bytes(b"{}")

        build.__name__ = name
        return build

    def bound_to_null(node):
        entry(worker_start.ASSIGNMENTS_DIR)(node)
        (node.state / worker_start.BINDING_FILE).write_bytes(b'{"catalogue":null,"generation":null}')

    def torn_binding(node):
        (node.state / worker_start.BINDING_FILE).write_bytes(b'{"catalogue":')

    def not_a_directory(node):
        (node.state / worker_start.COMMANDS_DIR).write_bytes(b"")

    cases = [entry(name) for name in worker_start.ENTRY_DIRS] + [bound_to_null, torn_binding, not_a_directory]
    for build in cases:
        (tmp_path / build.__name__).mkdir(mode=0o700)
        node = Node(tmp_path / build.__name__)
        node.init(capsys)
        build(node)
        node.refused("installation_inconsistent", capsys)


def _refused_registration(tmp_path, capsys, reason: str, node_name: str, same_identity: bool) -> None:
    identities = []
    for name in ("first", "second"):
        (tmp_path / name).mkdir(mode=0o700)
        identities.append(Node(tmp_path / name).init(capsys))
    served = admin_cases.Served(tmp_path)
    try:
        served.register("node-a", identities[0])
        before = (served.generation(), served.rows("SELECT * FROM nodes"))
        identity = identities[0 if same_identity else 1]
        assert served.ask("register", node=node_name, identity=identity) == admin_cases.refused(reason, 409)
        # the refusal's own audit row is all it commits
        assert (served.generation(), served.rows("SELECT * FROM nodes")) == (before[0] + 1, before[1])
        assert served.audited()[1:] == [("register", "refused", reason)]
    finally:
        served.conn.close()


@pytest.mark.parametrize(
    "refusal",
    [
        _refuses_init_over_what_is_there,
        _refuses_a_missing_identity,
        _refuses_two_identities,
        _refuses_unbound_records,
        # the same name again, with another identity
        lambda tmp_path, capsys: _refused_registration(tmp_path, capsys, "node_registered", "node-a", False),
        # the registered identity under another name
        lambda tmp_path, capsys: _refused_registration(tmp_path, capsys, "identity_registered", "node-b", True),
    ],
    ids=[
        "already_initialised",
        "installation_missing",
        "installation_mismatch",
        "installation_inconsistent",
        "node_registered",
        "identity_registered",
    ],
)
def test_installation_provisioning_refusals(refusal, tmp_path, capsys):
    refusal(tmp_path, capsys)


def test_worker_init_creates_one_fresh_identity_twice_and_prints_it(tmp_path, capsys):
    identities = []
    for name in ("one", "two"):
        (tmp_path / name).mkdir(mode=0o700)
        node = Node(tmp_path / name)
        identity = node.init(capsys)
        assert stat.S_IMODE(os.stat(node.state).st_mode) == 0o700
        assert [stat.S_IMODE(os.stat(path).st_mode) for path in (node.held, node.marker)] == [0o600, 0o600]
        assert node.held.read_bytes() == node.marker.read_bytes() == _identity_record(identity)
        assert node.passes(capsys) == worker_start.Installation(identity, None, None)
        identities.append(identity)
    assert len(set(identities)) == 2 and all(identities)
    (tmp_path / "child").mkdir(mode=0o700)
    node = Node(tmp_path / "child")
    done = node.child("--init")
    assert done.returncode == 0, done.stderr
    assert node.marker.read_bytes() == node.held.read_bytes() == _identity_record(done.stdout.strip())
    assert not node.log.exists()


@pytest.mark.parametrize(
    ("state", "run_root"),
    [("node/state", "node/state"), ("node/state", "node/state/runs"), ("node/runs/.state", "node/runs")],
    ids=["one-directory", "run-root-inside", "state-inside"],
)
def test_worker_init_takes_overlapping_directories(state, run_root, tmp_path, capsys):
    node = Node(tmp_path)
    node.state, node.run_root = tmp_path / state, tmp_path / run_root
    node.configure(state_dir=str(node.state), run_root=str(node.run_root))
    identity = node.init(capsys)
    assert node.passes(capsys).identity == identity


@pytest.mark.parametrize("existing", ["state", "marker"])
def test_worker_init_creates_each_exclusively_even_past_the_existence_check(existing, tmp_path, capsys, monkeypatch):
    node = Node(tmp_path)
    if existing == "state":
        node.state.mkdir(mode=0o700)
    else:
        node.run_root.mkdir(mode=0o700)
        node.marker.write_bytes(_identity_record("another"))
    before = _tree(node.root)
    monkeypatch.setattr(worker_start, "_exists", lambda path: False)
    assert node.here("--init") == worker_start.EXIT_REFUSED
    assert capsys.readouterr().err.startswith("worker: already_initialised: ")
    after = _tree(node.root)
    assert set(after) - set(before) <= {"runs"}  # the run root itself is no record
    assert {name: found[2] for name, found in after.items() if name in before} == {
        name: found[2] for name, found in before.items()
    }


def test_worker_init_syncs_each_file_and_the_directory_naming_it(tmp_path, capsys, monkeypatch):
    synced: list[str] = []
    real = os.fsync

    def fsync(fd):
        synced.append(os.readlink(f"/proc/self/fd/{fd}"))
        real(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    node = Node(tmp_path)
    node.init(capsys)
    root = Path(os.path.realpath(node.root))
    held, marker = root / "state" / worker_start.IDENTITY_FILE, root / "runs" / node.marker.name
    for path in (held, marker):  # the file, then the directory that names it
        assert str(path.parent) in synced[synced.index(str(path)) + 1 :]
    assert synced.count(str(root)) >= 2  # names both new directories


def test_an_init_whose_run_root_cannot_be_made_leaves_nothing(tmp_path, capsys):
    node = Node(tmp_path)
    node.run_root.write_bytes(b"a file")
    before = set(_tree(node.root))
    assert node.here("--init") == worker_start.EXIT_REFUSED
    assert capsys.readouterr().err.startswith("worker: ")
    assert set(_tree(node.root)) == before


def test_a_bound_worker_starts_with_its_records_and_an_unbound_one_with_none(tmp_path, capsys):
    node = Node(tmp_path)
    identity = node.init(capsys)
    # empty record directories, a crashed write's leftover and an attempt number are no entries
    for name in worker_start.ENTRY_DIRS:
        (node.state / name).mkdir()
    (node.state / worker_start.ASSIGNMENTS_DIR / ".one.json.x1.tmp").write_bytes(b"{")
    (node.state / "attempt.json").write_bytes(b'{"attempt":3}')
    assert node.passes(capsys) == worker_start.Installation(identity, None, None)
    (node.state / worker_start.ASSIGNMENTS_DIR / "one.json").write_bytes(b"{}")
    (node.state / worker_start.BINDING_FILE).write_bytes(b'{"catalogue":"c-1","generation":7}')
    assert node.passes(capsys) == worker_start.Installation(identity, "c-1", 7)


def test_a_worker_start_that_passes_keeps_running_and_only_dials_its_controller(tmp_path, capsys):
    node = Node(tmp_path)
    identity = node.init(capsys)
    before = _tree(node.root)
    with socket.create_server(("127.0.0.1", 0)) as controller:  # accepts, and never answers
        port = controller.getsockname()[1]
        node.configure(controller_url=f"ws://127.0.0.1:{port}")
        controller.settimeout(wait_bound())
        process = subprocess.Popen(
            node.child_argv(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),  # noqa: PLW1509
        )
        try:
            assert select.select([process.stdout], [], [], wait_bound())[0], "the worker said nothing"
            assert process.stdout.readline() == f"worker: installation {identity} checked\n"
            link, _ = controller.accept()  # the dial, after which nothing is written until a welcome
            with link:  # left open: the worker waits for its handshake to be answered
                assert process.poll() is None
                process.kill()
        finally:
            process.kill()
            process.communicate(timeout=wait_bound())
    after = _tree(node.root)
    assert after.pop("state/attempt.json")[2] == b'{"attempt":1}'  # durable before the dial (P.2)
    assert after.pop("state")[0] == before.pop("state")[0]  # its time moved with that one file
    assert after == before
    assert node.log.read_text().splitlines() == [f"socket.connect ('127.0.0.1', {port})"]


@pytest.mark.parametrize(
    "change",
    [
        {"node": ""},
        {"controller_url": "http://controller.example"},
        {"state_dir": "relative"},
        {"run_root": ""},
        {"launcher_socket": "relative.sock"},
        {"ca_file": ""},
        {"retransmit_interval": 0},
        {"backoff_ceiling": 1, "backoff_base": 2},
        {"unknown": 1},
    ],
    ids=["node", "url", "state-dir", "run-root", "launcher-socket", "ca-file", "interval", "backoff", "unknown-field"],
)
def test_a_bad_worker_configuration_is_refused_before_anything_is_touched(change, tmp_path, capsys):
    node = Node(tmp_path)
    node.configure(**change)
    for flags in ((), ("--init",)):
        assert node.here(*flags) == worker_start.EXIT_BAD_CONFIG
        assert capsys.readouterr().err.startswith("worker: bad config: ")
    assert (_tree(node.root), node.served) == ({}, [])


def test_the_worker_usage_is_refused_with_its_own_status(capsys):
    assert worker_start.main([]) == worker_start.EXIT_BAD_CONFIG
    assert worker_start.main(["--init"]) == worker_start.EXIT_BAD_CONFIG
    assert "usage: " in capsys.readouterr().err
