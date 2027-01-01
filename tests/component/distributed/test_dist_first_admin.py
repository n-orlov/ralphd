"""The first admin's token (PRD B.6): minted and published once, adopted only after a crash."""

from __future__ import annotations

import contextlib
import hashlib
import os
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import audit, first_admin, start, tokens
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Ledger
from ralphd.dist.protocol import codec, durable
from ralphd.dist.protocol.clock import SystemClock
from ralphd.dist.store import catalogue as store
from ralphd.testing.distfake.fs import RecordingFilesystem
from tests.component.distributed.b1_stores import CATALOGUE_ID as B1_CATALOGUE
from tests.component.distributed.b1_stores import b1_catalogue
from tests.component.distributed.test_dist_admin import short  # noqa: F401 - fixtures
from tests.component.distributed import journalled

pytestmark = pytest.mark.component

UNSAFE = "first_admin_file_unsafe"
DAY = 24 * 60 * 60


def _config(directory: Path, catalogue: str, token_file: Path | None) -> Path:
    config = {
        "listen_host": "127.0.0.1", "listen_port": 0, "catalogue": catalogue, **journalled.directories(catalogue),
        "admin_socket": str(directory / "admin.sock"), "heartbeat_interval": 5, "heartbeat_deadline": 15,
        "auth": "token", "node_auth": "none",
    }
    if token_file is not None:
        config["first_admin_file"] = str(token_file)
    path = directory / "controller.json"
    path.write_bytes(codec.canonical_dumps(config))
    return path


def _start(directory: Path, catalogue: str, token_file: Path | None) -> tuple[int, bool]:
    """One ordinary start, only the serving left out: its exit code and whether it came to serve."""
    came: list[bool] = []

    async def serve(controller, configured, ledger) -> None:
        came.append(True)

    code = start.main([str(_config(directory, catalogue, token_file))], serve=serve)
    return code, bool(came)


class Catalogue:
    """An initialised catalogue that no start has run over, and where its first token goes."""

    def __init__(self, directory: Path, stores=None) -> None:
        self.directory = directory
        self.stores = stores
        self.path = str(directory / "catalogue.db")
        self.id = journalled.init_catalogue(self.path)
        self.files = directory / "secrets"
        self.files.mkdir(mode=0o700)
        self.file = self.files / "first-admin"

    def start(self) -> tuple[int, bool]:
        return _start(self.directory, self.path, self.file)

    def read(self, sql: str) -> list[tuple]:
        conn = start.open_catalogue(self.path)
        try:
            return conn.execute(sql).fetchall()
        finally:
            conn.close()

    def write(self, sql: str, params: tuple = ()) -> None:
        self.stores.damaged(self.path)  # a state the journal never had
        conn = start.open_catalogue(self.path)
        try:
            conn.execute(sql, params)
        finally:
            conn.close()

    def mark(self) -> int | None:
        [(mark,)] = self.read("SELECT first_admin_generation FROM catalogue_meta")
        return mark

    def assert_one_usable_token(self) -> str:
        """The file's token is the one token of the catalogue, live, audited once, and marked."""
        data = self.file.read_bytes()
        assert data.endswith(b"\n") and data.count(b"\n") == 1
        token = data[:-1].decode("ascii")
        assert stat.S_IMODE(self.file.lstat().st_mode) == 0o600 and self.file.lstat().st_nlink == 1
        assert sorted(p.name for p in self.files.iterdir()) == [self.file.name], "a temporary file stayed"
        controller_id, token_id = tokens.named(token)
        assert controller_id == self.id
        rows = self.read("SELECT token_id, token_sha256, role, actions, revoked_at, expires_at FROM api_tokens")
        [(held, digest, role, actions, revoked, expires)] = rows
        assert (held, digest, role, actions, revoked) == (
            token_id, hashlib.sha256(token.encode()).hexdigest(), "admin", None, None,
        )
        assert expires > SystemClock().time()
        assert self.read("SELECT principal, action, target, outcome FROM audit_log") == [
            ("bootstrap", "first_admin", token_id, "accepted")
        ]
        assert self.mark() is not None
        return token


@pytest.fixture
def catalogue(short, agreeing_stores):  # noqa: F811
    return Catalogue(short, agreeing_stores)


# -- (1) the first start -------------------------------------------------------------------------------


def test_the_first_start_writes_one_admin_token_of_seven_days(catalogue):
    before = int(SystemClock().time())

    assert catalogue.start() == (0, True)

    token = catalogue.assert_one_usable_token()
    rows = catalogue.read("SELECT name, creator, created_at, expires_at, created_generation FROM api_tokens")
    [(name, creator, created, expires, generation)] = rows
    assert (name, creator, expires - created) == ("first-admin", "bootstrap", 7 * DAY)
    assert before <= created <= int(SystemClock().time())
    assert catalogue.mark() == generation
    audited = catalogue.read("SELECT name, role, interface, request_id, state FROM audit_log")
    assert audited == [("bootstrap", "admin", "offline", None, "final")]
    assert token.encode() not in Path(catalogue.path).read_bytes()


def test_the_file_is_published_step_by_step_and_only_then_committed(catalogue):
    conn = start.open_catalogue(catalogue.path)
    files = RecordingFilesystem()
    seen: list[list[str]] = []
    ledger = Ledger(conn)
    commit = ledger.transition

    def watched(decide):
        seen.append([op.op for op in files.ops])
        return commit(decide)

    ledger.transition = watched
    try:
        first_admin.start_step(Controller(clock=SystemClock()), ledger, str(catalogue.file), files)
    finally:
        conn.close()

    steps = ["create_temp", "write", "fsync", "close", "rename_new", "fsync_dir"]
    assert [op.op for op in files.ops] == steps and seen == [steps]
    temporary = Path(files.ops[0].path)
    assert temporary.parent == catalogue.files and durable.is_temporary(temporary.name)
    assert files.ops[4] == ("rename_new", str(temporary), str(catalogue.file))
    assert files.ops[5].path == str(catalogue.files)


def test_the_mode_is_0600_whatever_the_umask(catalogue):
    previous = os.umask(0o277)  # takes the owner's write bit from whatever is created
    try:
        first_admin.publish(str(catalogue.file), catalogue.id, frozenset())
    finally:
        os.umask(previous)

    assert stat.S_IMODE(catalogue.file.lstat().st_mode) == 0o600


class Killed(BaseException):
    """The process is gone: nothing catches it and nothing is tidied up."""


class Dying(durable.Filesystem):
    """Dies before or after the named step."""

    def __init__(self, step: str, moment: str) -> None:
        self.step, self.moment, self.died = step, moment, False

    def around(self, step: str, do):
        if (step, "before") == (self.step, self.moment):
            self.die()
        result = do()
        if (step, "after") == (self.step, self.moment):
            self.die()
        return result

    def die(self):
        self.died = True
        raise Killed

    def create_temp(self, directory, name):
        return self.around("create_temp", lambda: super(Dying, self).create_temp(directory, name))

    def write(self, fd, data):
        return self.around("write", lambda: super(Dying, self).write(fd, data))

    def fsync(self, fd):
        return self.around("fsync", lambda: super(Dying, self).fsync(fd))

    def rename_new(self, source, target):
        return self.around("rename_new", lambda: super(Dying, self).rename_new(source, target))

    def unlink(self, path):
        return self.around("unlink", lambda: super(Dying, self).unlink(path))

    def fsync_dir(self, directory):
        return self.around("fsync_dir", lambda: super(Dying, self).fsync_dir(directory))


def _killed_start(catalogue: Catalogue, step: str, moment: str) -> None:
    """A start step that dies before or after `step`, `commit` being the ledger's."""
    conn = start.open_catalogue(catalogue.path)
    fs = Dying(step, moment)
    ledger = Ledger(conn)
    commit = ledger.transition
    ledger.transition = lambda decide: fs.around("commit", lambda: commit(decide))
    try:
        with pytest.raises(Killed):
            first_admin.start_step(Controller(clock=SystemClock()), ledger, str(catalogue.file), fs)
    finally:
        conn.close()
    assert fs.died


STEPS = ("create_temp", "write", "fsync", "rename_new", "fsync_dir", "commit")
MOMENTS = ("before", "after")


@pytest.mark.parametrize("moment", MOMENTS)
@pytest.mark.parametrize("step", STEPS)
def test_a_kill_at_any_step_leaves_a_next_start_with_exactly_one_usable_token(catalogue, step, moment):
    _killed_start(catalogue, step, moment)
    published = catalogue.file.read_bytes() if catalogue.file.exists() else None
    assert all(p.lstat().st_nlink == 1 for p in catalogue.files.iterdir()), "a crash left a second link"

    assert catalogue.start() == (0, True)

    token = catalogue.assert_one_usable_token()
    if published is not None:  # what reached the final name is the token, adopted or already committed
        assert f"{token}\n".encode() == published


# the steps of a start that adopts what a crash between the rename and the commit left
ADOPTING = ("fsync_dir", "commit")


@pytest.mark.parametrize("moment", MOMENTS)
@pytest.mark.parametrize("step", ADOPTING)
def test_a_kill_while_a_token_is_adopted_loses_nothing(catalogue, step, moment):
    _killed_start(catalogue, "rename_new", "after")
    published = catalogue.file.read_bytes()
    _killed_start(catalogue, step, moment)

    assert catalogue.start() == (0, True)

    assert f"{catalogue.assert_one_usable_token()}\n".encode() == published


@pytest.mark.parametrize("moment", MOMENTS)
def test_a_kill_while_a_leftover_is_removed_loses_nothing(catalogue, moment):
    _killed_start(catalogue, "fsync", "after")
    [leftover] = catalogue.files.iterdir()
    assert durable.is_temporary(leftover.name)
    _killed_start(catalogue, "unlink", moment)
    assert leftover.exists() is (moment == "before") and not catalogue.file.exists()

    assert catalogue.start() == (0, True)

    catalogue.assert_one_usable_token()


def test_a_file_that_appears_meanwhile_is_not_replaced(catalogue):
    class Late(durable.Filesystem):
        def rename_new(self, source, target):
            _put(catalogue.file, "somebody else's")
            super().rename_new(source, target)

    with pytest.raises(first_admin.FileUnsafe, match="appeared"):
        first_admin.publish(str(catalogue.file), catalogue.id, frozenset(), Late())

    assert catalogue.file.read_text() == "somebody else's"
    assert list(catalogue.files.iterdir()) == [catalogue.file]


def test_a_file_of_another_name_is_left(catalogue):
    other = catalogue.files / f".{catalogue.file.name}.old.abcdefgh.tmp"
    other.write_text("not ours")

    assert catalogue.start() == (0, True)

    assert other.read_text() == "not ours" and catalogue.file.exists()


# -- (2) once the mark is committed ----------------------------------------------------------------------


def _use(catalogue: Catalogue) -> None:
    """The first token creates another one."""
    conn = start.open_catalogue(catalogue.path)
    try:
        ledger = Ledger(conn)
        token = catalogue.file.read_text().strip()
        creator = ledger.read(lambda view: tokens.match(view, token)).principal
        given = tokens.shape({"name": "second", "role": "viewer"})
        request = audit.Request(
            creator, "api", "token_create", "second", codec.canonical_dumps(given), "t-1", given=given
        )
        tokens.create(Controller(clock=SystemClock()), ledger, request)
    finally:
        conn.close()


AFTER = {
    "present": lambda c: None,
    "overwritten": lambda c: c.file.write_text("something else"),
    "absent": lambda c: c.file.unlink(),
    "revoked": lambda c: c.write("UPDATE api_tokens SET revoked_at = 1"),
    "revoked_and_absent": lambda c: (c.write("UPDATE api_tokens SET revoked_at = 1"), c.file.unlink()),
    "expired": lambda c: c.write("UPDATE api_tokens SET expires_at = 1"),
    "expired_and_absent": lambda c: (c.write("UPDATE api_tokens SET expires_at = 1"), c.file.unlink()),
    "in_use": _use,
}


@pytest.mark.parametrize("state", AFTER)
def test_after_the_mark_ten_restarts_mint_nothing(catalogue, state):
    assert catalogue.start() == (0, True)
    AFTER[state](catalogue)
    held = catalogue.read("SELECT * FROM api_tokens ORDER BY token_id")
    audited = catalogue.read("SELECT * FROM audit_log")
    [(generation,)] = catalogue.read("SELECT generation FROM catalogue_meta")
    file = catalogue.file.read_bytes() if catalogue.file.exists() else None

    assert [catalogue.start() for _ in range(10)] == [(0, True)] * 10

    assert catalogue.read("SELECT * FROM api_tokens ORDER BY token_id") == held
    assert catalogue.read("SELECT * FROM audit_log") == audited
    assert catalogue.read("SELECT generation FROM catalogue_meta") == [(generation,)]
    assert (catalogue.file.read_bytes() if catalogue.file.exists() else None) == file


def test_after_the_mark_no_path_is_needed(catalogue):
    assert catalogue.start() == (0, True)

    assert _start(catalogue.directory, catalogue.path, None) == (0, True)


# -- (3) a file that is already there ------------------------------------------------------------------


def _well_formed(controller_id: str) -> str:
    return tokens.mint(controller_id).token + "\n"


def _put(path: Path, content: str | bytes, mode: int = 0o600) -> None:
    path.write_bytes(content.encode() if isinstance(content, str) else content)
    path.chmod(mode)


def test_a_token_of_this_controller_that_the_catalogue_does_not_know_is_adopted(catalogue):
    content = _well_formed(catalogue.id)
    _put(catalogue.file, content)

    assert catalogue.start() == (0, True)

    assert f"{catalogue.assert_one_usable_token()}\n" == content


def _symlink(path: Path, cid: str) -> None:
    _put(path.with_name("elsewhere"), _well_formed(cid))
    path.symlink_to(path.with_name("elsewhere"))


def _second_link(path: Path, cid: str) -> None:
    _put(path, _well_formed(cid))
    os.link(path, path.with_name("second"))


def _second_link_named_as_a_temporary(path: Path, cid: str) -> None:
    """The name alone does not make it a link that a crash of ours left: none leaves one."""
    _put(path, _well_formed(cid))
    os.link(path, path.with_name(f".{path.name}.abcdefgh.tmp"))


def _dangling(path: Path, cid: str) -> None:
    path.symlink_to(path.with_name("nowhere"))


def _fifo(path: Path, cid: str) -> None:
    os.mkfifo(path, 0o600)


# each makes what stands at the path; `cid` is the catalogue's id
UNSAFE_FILES = {
    "symlink": _symlink,
    "dangling_symlink": _dangling,
    "second_hard_link": _second_link,
    "second_hard_link_named_as_a_temporary": _second_link_named_as_a_temporary,
    "directory": lambda path, cid: path.mkdir(mode=0o600),
    "fifo": _fifo,
    "mode_0644": lambda path, cid: _put(path, _well_formed(cid), 0o644),
    "mode_0400": lambda path, cid: _put(path, _well_formed(cid), 0o400),
    "mode_0700": lambda path, cid: _put(path, _well_formed(cid), 0o700),
    "empty": lambda path, cid: _put(path, ""),
    "not_a_token": lambda path, cid: _put(path, "hello\n"),
    "not_text": lambda path, cid: _put(path, b"\xff\xfe\n"),
    "no_newline": lambda path, cid: _put(path, _well_formed(cid).rstrip("\n")),
    "more_after_it": lambda path, cid: _put(path, _well_formed(cid) + "more\n"),
    "cut_short": lambda path, cid: _put(path, _well_formed(cid)[:-3] + "\n"),
    "enrolment_token": lambda path, cid: _put(path, _well_formed(cid).replace("rdc_t_", "rdc_n_")),
    "very_long": lambda path, cid: _put(path, _well_formed(cid) * 100),
    "another_controllers_token": lambda path, cid: _put(path, _well_formed("f" * 32)),
}


def _tree(directory: Path) -> dict[str, tuple]:
    """Every entry under `directory` with what a change to it would move."""
    found = {}
    for path in sorted(directory.rglob("*")):
        status = path.lstat()
        regular = stat.S_ISREG(status.st_mode)
        found[str(path.relative_to(directory))] = (
            status.st_mode, status.st_ino, status.st_nlink, status.st_mtime_ns if regular else None,
            path.read_bytes() if regular and status.st_mode & 0o400 else None,
        )
    return found


def _assert_refused(directory: Path, database: str, file: Path, capsys) -> None:
    """A start refuses `file` and changes neither it, its directory nor the catalogue."""
    files = _tree(file.parent)
    held = {name: Path(name).read_bytes() for name in (database, f"{database}-wal") if os.path.exists(name)}

    assert _start(directory, database, file) == (1, False)

    assert f"controller: {UNSAFE}: {file} " in capsys.readouterr().err
    assert _tree(file.parent) == files
    assert {name: Path(name).read_bytes() for name in (database, f"{database}-wal") if os.path.exists(name)} == held


class Due:
    """b1's drained catalogue, which the next start has to upgrade."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.path = str(directory / "catalogue.db")
        b1_catalogue(self.path)
        with contextlib.closing(sqlite3.connect(self.path)) as conn, conn:  # no first admin was ever minted
            conn.execute("UPDATE catalogue_meta SET first_admin_generation = NULL")
        self.id = B1_CATALOGUE
        files = directory / "secrets"
        files.mkdir(mode=0o700)
        self.file = files / "first-admin"

    def version(self) -> int:
        conn = store.open_connection(self.path)
        try:
            return store.schema_version(conn)
        finally:
            conn.close()


@pytest.fixture(params=["initialised", "migration_due"])
def either(request, short):  # noqa: F811
    return Catalogue(short) if request.param == "initialised" else Due(short)


@pytest.mark.parametrize("kind", UNSAFE_FILES)
def test_an_unsafe_file_is_refused_with_nothing_changed(either, kind, capsys):
    UNSAFE_FILES[kind](either.file, either.id)

    _assert_refused(either.directory, either.path, either.file, capsys)


def test_a_file_of_another_owner_is_refused(either, monkeypatch, capsys):
    _put(either.file, _well_formed(either.id))
    real = os.lstat

    def another_owner(path):
        found = list(real(path))
        if path == str(either.file):
            found[stat.ST_UID] += 1
        return os.stat_result(found)

    monkeypatch.setattr(durable.REAL, "lstat", another_owner)

    _assert_refused(either.directory, either.path, either.file, capsys)


def test_a_known_token_is_refused(catalogue, capsys):
    minted = tokens.mint(catalogue.id)
    with closing(sqlite3.connect(catalogue.path, isolation_level=None)) as conn:
        conn.execute("BEGIN")
        conn.execute("UPDATE catalogue_meta SET generation = 1")
        conn.execute(
            "INSERT INTO api_tokens (token_id, name, role, actions, token_sha256, creator, created_at, expires_at, revoked_at, created_generation) VALUES (?, 'ci', 'viewer', NULL, ?, 'local', 1, 2, NULL, 1)",
            (minted.token_id, "0" * 64),
        )
        conn.execute("COMMIT")
    _put(catalogue.file, minted.token + "\n")
    journalled.catch_up(catalogue.path)  # the row, in the journal, before the start that must change nothing

    _assert_refused(catalogue.directory, catalogue.path, catalogue.file, capsys)


def test_a_refusal_leaves_our_leftover_temporary_files_too(catalogue, capsys):
    _put(catalogue.file, "hello\n")
    _put(catalogue.files / f".{catalogue.file.name}.abcdefgh.tmp", "half")

    _assert_refused(catalogue.directory, catalogue.path, catalogue.file, capsys)


def test_a_due_upgrade_happens_once_the_file_is_taken(short):  # noqa: F811
    due = Due(short)

    assert _start(due.directory, due.path, due.file) == (0, True)

    assert due.version() == 3 and tokens.named(due.file.read_text().strip())[0] == due.id


# -- (4) no path ---------------------------------------------------------------------------------------


def test_a_start_that_has_to_write_and_has_no_path_names_the_key(either, capsys):
    held = Path(either.path).read_bytes()

    assert _start(either.directory, either.path, None) == (2, False)

    assert "first_admin_file" in capsys.readouterr().err
    assert Path(either.path).read_bytes() == held
