"""D.3 rows 1-10: what ``--init`` and an ordinary controller start refuse.

Each refusal is observed through the start path twice, on the same files: in this process, through the
command's ``main``, and as a real ``python -m ralphd.dist.controller`` child, for its exit status and
diagnostics. Both times the catalogue, its ``-wal`` and its ``-shm`` are byte for byte (and in
modification time) as they were, the only new file is the controller's lock and no socket is bound or
listened on. The catalogues are those of the classifier's and the consistency check's own cases.
"""

from __future__ import annotations

import contextlib
import errno
import os
import select
import socket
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
from ralphd.dist.protocol import codec
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import classify as cls
from ralphd.dist.store import consistency as cons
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
    root.mkdir()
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
                    "catalogue": self.catalogue,
                    "admin_socket": str(self.admin_socket),
                    "heartbeat_interval": 5,
                    "heartbeat_deadline": 15,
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
        assert diagnostic.startswith(f"controller: {reason}: "), diagnostic
        assert self.state() == (members, expected)
        assert (self.served, sockets) == ([], [])
        if not seams:
            done = self.child(*flags)
            assert (done.returncode, done.stdout) == (start.EXIT_REFUSED, ""), done.stderr
            assert done.stderr.startswith(f"controller: {reason}: "), done.stderr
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
    inside.mkdir()
    path = supplied._with_live_wal(inside, opened, "UPDATE catalogue_meta SET generation = 5")
    assert Path(f"{path}-shm").is_file()
    monkeypatch.chdir(path.parent)
    Start(tmp_path, path.parent, path).refused("already_initialised", capsys, sockets, "--init")


def test_init_creates_the_file_exclusively_even_past_the_existence_check(case, work, capsys, sockets, monkeypatch):
    path = _catalogue(work)
    monkeypatch.setattr(start, "_exists", lambda path: False)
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


def test_init_that_fails_part_way_is_not_repaired_by_a_later_start(case, work, capsys, sockets):
    command = case(work / "catalogue.db")

    def connect(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    assert command.here("--init", connect=connect) == start.EXIT_REFUSED
    assert capsys.readouterr().err.startswith("controller: catalogue_unsupported: ")
    command.refused("catalogue_empty", capsys, sockets)
    command.refused("already_initialised", capsys, sockets, "--init")


# --- row 2 --------------------------------------------------------------------------------------------


@_rows("row2-")
def test_start_refuses_missing_catalogue(build, reason, case, work, opened, capsys, sockets):
    command = case(build(work, opened))
    command.refused(reason, capsys, sockets)
    assert reason == "catalogue_missing"
    assert not (work / "catalogue.db").exists()


def test_start_in_a_missing_directory_creates_nothing(case, work, capsys, sockets):
    case(work / "nowhere" / "catalogue.db").refused("catalogue_missing", capsys, sockets, lock=False)
    case(work / "nowhere" / "catalogue.db").refused("catalogue_unreadable", capsys, sockets, "--init", lock=False)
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


def _fail_driver(*args, **kwargs):
    error = sqlite3.OperationalError("disk I/O error")
    error.sqlite_errorcode = 10  # SQLITE_IOERR
    raise error


@pytest.mark.parametrize(
    ("build", "seams"),
    [
        (supplied._wal_is_a_directory, {}),
        (_existing_catalogue, {"copier": _fail_copy("catalogue.db")}),
        (lambda work, opened: supplied._with_live_wal(work, opened, "UPDATE catalogue_meta SET generation = 5"),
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
    command = case(_catalogue(work))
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
    command = case(_catalogue(work))
    with _running(command):
        (tmp_path / "second").mkdir()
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
    command = case(_catalogue(work))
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
        {"catalogue": ""},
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
