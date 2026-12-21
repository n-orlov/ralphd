"""D.1 (Decision 8): the online backup, one backup-API step on its own connection to a new path.

Real SQLite files in a temporary directory. The snapshot test wraps the backup's own source connection
through the module's ``connect`` seam: it opens a read transaction on that connection, reads the
snapshot, lets another connection commit more writes, and only then runs the backup. The backup must
equal the snapshot read before those writes, not the later live state.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
import threading

import pytest

from ralphd.dist.store import backup as backup_mod
from ralphd.dist.store import catalogue as store
from ralphd.dist.store.backup import BackupRefused, backup

pytestmark = pytest.mark.component

CATALOGUE_ID = "cat-0001"


def _write_job(conn: sqlite3.Connection, n: int) -> None:
    """One ledger-shaped commit: a job row and the generation bump, in one transaction."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "INSERT INTO jobs (job_id, payload, payload_sha256, node, run_id, submitted_generation)"
            " VALUES (?, ?, ?, NULL, ?, 1)",
            (f"job-{n}", b"{}", hashlib.sha256(b"{}").hexdigest(), f"run-{n}"),
        )
        conn.execute("UPDATE catalogue_meta SET generation = generation + 1 WHERE id = 1")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _state(conn: sqlite3.Connection) -> tuple:
    """Everything the writes touch, as one comparable value."""
    meta = conn.execute("SELECT catalogue_id, schema_version, generation FROM catalogue_meta").fetchall()
    jobs = conn.execute("SELECT job_id, run_id FROM jobs ORDER BY job_id").fetchall()
    return (tuple(meta), tuple(jobs))


@pytest.fixture
def live(tmp_path):
    """The controller's own connection to a catalogue holding three committed transitions."""
    path = tmp_path / "cat" / "catalogue.db"
    path.parent.mkdir()
    path.touch()
    conn = store.create_catalogue(path, CATALOGUE_ID)
    for n in range(3):
        _write_job(conn, n)
    yield path, conn
    conn.close()


def _open_copy(path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


# --- (1) one backup-API step, on its own connection, to a new path ------------------------------------


class _Spy(sqlite3.Connection):
    calls: list = []
    sources: list = []

    def backup(self, target, **kwargs):
        type(self).calls.append(kwargs)
        type(self).sources.append(self)
        return super().backup(target, **kwargs)


def _spy():
    cls = type("Spy", (_Spy,), {"calls": [], "sources": []})

    def connect(path, **kwargs):
        return sqlite3.connect(path, factory=cls, **kwargs)

    return cls, connect


def test_backup_is_one_step_on_its_own_connection(live, tmp_path):
    path, conn = live
    cls, connect = _spy()
    target = tmp_path / "copies" / "backup.db"
    target.parent.mkdir()
    assert backup(path, target, connect=connect) == target
    assert cls.calls == [{"pages": -1}]  # one call, the whole database in one step
    assert len(cls.sources) == 1 and cls.sources[0] is not conn
    with _open_copy(target) as copy:
        assert _state(copy) == _state(conn)
        assert copy.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    with pytest.raises(sqlite3.ProgrammingError):  # the backup's connection was closed, not left open
        cls.sources[0].execute("SELECT 1")


def test_backup_leaves_the_live_catalogue_writable_and_unchanged(live, tmp_path):
    path, conn = live
    before = _state(conn)
    backup(path, tmp_path / "b.db")
    assert _state(conn) == before
    _write_job(conn, 99)  # the controller's connection still commits
    assert _state(conn) != before


def test_a_failed_copy_leaves_no_file_at_the_target(live, tmp_path):
    path, _ = live

    class Failing(sqlite3.Connection):
        def backup(self, target, **kwargs):
            raise sqlite3.OperationalError("disk I/O error")

    target = tmp_path / "b.db"
    with pytest.raises(sqlite3.OperationalError):
        backup(path, target, connect=lambda p, **kw: sqlite3.connect(p, factory=Failing, **kw))
    assert not os.path.lexists(target)
    backup(path, target)  # the same path is usable again
    assert target.exists()


# --- (3) a backup during concurrent writes equals that connection's own read snapshot -----------------


def test_backup_equals_the_snapshot_its_connection_read_before_concurrent_writes(live, tmp_path):
    path, conn = live
    snapshot: list = []
    commits_done = threading.Event()

    class Snapshotting(sqlite3.Connection):
        def backup(self, target, **kwargs):
            self.execute("BEGIN")  # this connection's read snapshot starts at its first read
            snapshot.append(_state(self))
            writer = threading.Thread(target=_commit_more, daemon=True)
            writer.start()
            assert commits_done.wait(30), "the concurrent writer never finished"
            writer.join(30)
            try:
                return super().backup(target, **kwargs)
            finally:
                self.execute("ROLLBACK")

    def _commit_more():
        writer_conn = store.open_connection(path)  # another connection: sqlite3 objects are per-thread
        try:
            for n in range(100, 105):
                _write_job(writer_conn, n)
        finally:
            writer_conn.close()
            commits_done.set()

    target = tmp_path / "b.db"
    backup(path, target, connect=lambda p, **kw: sqlite3.connect(p, factory=Snapshotting, **kw))
    live_after = _state(conn)
    with _open_copy(target) as copy:
        copied = _state(copy)
    assert copied == snapshot[0]
    assert copied != live_after  # the writes really happened, and the backup did not see them
    assert live_after[0][0][2] == snapshot[0][0][0][2] + 5


def test_backups_taken_while_a_writer_commits_are_each_consistent(live, tmp_path):
    path, conn = live
    stop = threading.Event()
    started = threading.Event()
    errors: list = []

    def writer():
        writer_conn = store.open_connection(path)
        try:
            n = 1000
            while not stop.wait(0.002):  # a commit every few ms, so the backups' own opens get the lock
                _write_job(writer_conn, n)
                n += 1
                if n == 1005:
                    started.set()
        except BaseException as exc:  # noqa: BLE001 - reported to the test thread
            errors.append(exc)
            started.set()
        finally:
            writer_conn.close()

    thread = threading.Thread(target=writer, daemon=True)
    thread.start()
    try:
        assert started.wait(30)
        copies = [backup(path, tmp_path / f"b{i}.db") for i in range(5)]
    finally:
        stop.set()
        thread.join(30)
    assert errors == []
    for copy_path in copies:
        with _open_copy(copy_path) as copy:
            (generation,) = copy.execute("SELECT generation FROM catalogue_meta").fetchone()
            (jobs,) = copy.execute("SELECT count(*) FROM jobs").fetchone()
            # each commit adds one job and one generation: a copy of one snapshot keeps them equal
            assert generation == jobs
            assert copy.execute("PRAGMA integrity_check").fetchone() == ("ok",)


# --- (2) a target that is the catalogue, its -wal, -shm or lock, or an existing path -----------------


def _listing(directory) -> dict:
    return {p.name: p.read_bytes() for p in sorted(directory.iterdir()) if p.is_file()}


def _refusal_targets(path, tmp_path):
    cat = str(path)
    directory = path.parent
    (directory / "existing.db").write_bytes(b"precious")
    (directory / "dir").mkdir()
    (directory / "dangling").symlink_to(directory / "nowhere")
    (directory / "alias").symlink_to(path)  # a link to the catalogue
    (directory / "indir").symlink_to(directory, target_is_directory=True)
    return {
        "catalogue": cat,
        "wal": f"{cat}-wal",
        "shm": f"{cat}-shm",
        "lock": f"{cat}.lock",
        "alias_of_catalogue": str(directory / "alias"),
        "catalogue_through_symlinked_dir": str(directory / "indir" / "catalogue.db"),
        "wal_through_symlinked_dir": str(directory / "indir" / "catalogue.db-wal"),
        "lock_through_symlinked_dir": str(directory / "indir" / "catalogue.db.lock"),
        "dotted_catalogue": str(directory / "." / "catalogue.db"),
        "existing_file": str(directory / "existing.db"),
        "existing_directory": str(directory / "dir"),
        "dangling_symlink": str(directory / "dangling"),
        "relative": "backup.db",
        "missing_parent": str(directory / "absent" / "backup.db"),
        "empty": "",
        "directory_name": str(directory) + "/",
    }


REFUSAL_CASES = (
    "catalogue",
    "wal",
    "shm",
    "lock",
    "alias_of_catalogue",
    "catalogue_through_symlinked_dir",
    "wal_through_symlinked_dir",
    "lock_through_symlinked_dir",
    "dotted_catalogue",
    "existing_file",
    "existing_directory",
    "dangling_symlink",
    "relative",
    "missing_parent",
    "empty",
    "directory_name",
)


@pytest.mark.parametrize("case", REFUSAL_CASES)
@pytest.mark.parametrize("sidecars_exist", [True, False], ids=["sidecars_present", "sidecars_absent"])
def test_backup_refuses_a_target_that_is_not_a_new_path(live, tmp_path, case, sidecars_exist):
    path, conn = live
    if sidecars_exist:
        # the live connection keeps -wal and -shm; the lock is a plain file the controller holds
        open(f"{path}.lock", "ab").close()
        assert os.path.exists(f"{path}-wal") and os.path.exists(f"{path}-shm")
    else:
        conn.close()  # the last connection closing removes -wal and -shm
        for sidecar in (f"{path}-wal", f"{path}-shm"):
            assert not os.path.exists(sidecar)
    target = _refusal_targets(path, tmp_path)[case]
    before = _listing(path.parent)
    links = sorted(p.name for p in path.parent.iterdir())
    with pytest.raises(BackupRefused) as refused:
        backup(path, target)
    assert refused.value.reason == "backup_target" == backup_mod.BACKUP_TARGET
    assert _listing(path.parent) == before  # no byte of the catalogue, wal or any file changed
    assert sorted(p.name for p in path.parent.iterdir()) == links  # nothing was created
    if not sidecars_exist:
        conn_again = store.open_connection(path)  # still a catalogue
        conn_again.close()


def test_the_refusal_is_the_only_reason_this_module_raises():
    assert backup_mod.REFUSAL_REASONS == ("backup_target",)


def test_two_backups_to_one_path_cannot_both_win(live, tmp_path):
    path, _ = live
    target = tmp_path / "b.db"
    backup(path, target)
    taken = target.read_bytes()
    with pytest.raises(BackupRefused):
        backup(path, target)
    assert target.read_bytes() == taken
