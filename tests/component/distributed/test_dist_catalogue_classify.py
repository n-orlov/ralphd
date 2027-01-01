"""D.3 rows 2-5 and 7-9: classify a supplied catalogue file from a private read-only copy.

Every case is a real SQLite file (or a real filesystem shape) in a temporary directory, built the way
the situation arises: a catalogue made by ``create_catalogue`` and then damaged, truncated, left in a
rolled-forward WAL or aliased. The I/O error rows are driven through the two seams the classifier has
(the copy and the driver) and through a real read error (a ``-wal`` that is a directory). Each case
asserts the reason and that the catalogue, its ``-wal`` and its ``-shm`` are byte for byte, and in
modification time, as they were, that nothing else appeared beside them, and that the private scratch
copy is gone.
"""

from __future__ import annotations

import contextlib
import errno
import os
import shutil
import sqlite3
from pathlib import Path

import pytest

from ralphd.dist.store import catalogue as store
from ralphd.dist.store import classify as cls

pytestmark = pytest.mark.component

CATALOGUE_ID = "cat-0001"


def _snapshot(path: Path) -> dict[str, object]:
    """Bytes and mtime of the catalogue, -wal and -shm (``None`` when absent) and the directory listing."""
    out: dict[str, object] = {}
    for suffix in ("", "-wal", "-shm"):
        member = Path(f"{path}{suffix}")
        if member.is_file():
            out[suffix or "main"] = (member.read_bytes(), member.stat().st_mtime_ns)
        else:
            out[suffix or "main"] = None
    out["listing"] = sorted(os.listdir(path.parent))
    return out


@pytest.fixture
def work(tmp_path):
    root = tmp_path / "cat"
    root.mkdir(mode=0o700)
    return root


@pytest.fixture
def scratch(tmp_path):
    root = tmp_path / "scratch"
    root.mkdir()
    return root


@pytest.fixture
def opened():
    """Connections a case leaves open (so a live ``-wal`` and ``-shm`` exist); closed at the end."""
    stack = contextlib.ExitStack()
    with stack:
        yield stack


def _catalogue(directory: Path, name: str = "catalogue.db", migrations=store.MIGRATIONS) -> Path:
    path = directory / name
    path.touch()
    store.create_catalogue(path, CATALOGUE_ID, migrations).close()
    return path


def _plain_db(directory: Path, statements: tuple[str, ...], name: str = "catalogue.db") -> Path:
    path = directory / name
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    for statement in statements:
        conn.execute(statement)
    conn.close()
    return path


def _with_live_wal(directory: Path, opened, statement: str, migrations=store.MIGRATIONS) -> Path:
    """A catalogue whose last commit sits only in the -wal, with the writer still open (so -shm exists)."""
    path = _catalogue(directory, migrations=migrations)
    conn = sqlite3.connect(path, isolation_level=None)
    opened.callback(conn.close)
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute(statement)
    assert Path(f"{path}-wal").stat().st_size > 0
    live = directory.parent / f"live-{directory.name}"
    live.mkdir(mode=0o700)
    for suffix in ("", "-wal", "-shm"):
        shutil.copy2(f"{path}{suffix}", live / f"catalogue.db{suffix}")
    assert (live / "catalogue.db-shm").is_file()
    return live / "catalogue.db"


# --- row 2: no file -----------------------------------------------------------------------------------


def _missing(work, opened):
    return work / "catalogue.db"


def _missing_with_orphan_wal(work, opened):
    Path(f"{work / 'catalogue.db'}-wal").write_bytes(b"\x00" * 64)
    return work / "catalogue.db"


# --- row 3: zero length, or SQLite without the schema or id -------------------------------------------


def _zero_length(work, opened):
    path = work / "catalogue.db"
    path.touch()
    return path


def _sqlite_without_schema(work, opened):
    return _plain_db(work, ("CREATE TABLE t (x)", "DROP TABLE t"))


def _sqlite_without_meta_table(work, opened):
    return _plain_db(work, ("CREATE TABLE other (x)", "INSERT INTO other VALUES (1)"))


def _meta_table_without_row(work, opened):
    return _plain_db(
        work,
        (
            "CREATE TABLE catalogue_meta (id INTEGER PRIMARY KEY, catalogue_id TEXT, schema_version INTEGER, generation INTEGER)",
        ),
    )


# --- row 4: not SQLite, truncated, failing integrity_check, invalid metadata --------------------------


def _not_sqlite(work, opened):
    path = work / "catalogue.db"
    path.write_bytes(b"this is not a database\n" * 40)
    return path


def _short_garbage(work, opened):
    path = work / "catalogue.db"
    path.write_bytes(b"abc")
    return path


def _header_only(work, opened):
    path = work / "catalogue.db"
    path.write_bytes(_catalogue(work, "src.db").read_bytes()[:50])
    return path


def _truncated_mid_file(work, opened):
    source = _catalogue(work, "src.db")
    data = source.read_bytes()
    assert len(data) > 8192
    path = work / "catalogue.db"
    path.write_bytes(data[: len(data) // 2 + 100])
    return path


def _truncated_by_a_page(work, opened):
    source = _catalogue(work, "src.db")
    data = source.read_bytes()
    path = work / "catalogue.db"
    path.write_bytes(data[: len(data) - 4096])
    return path


def _failing_integrity_check(work, opened):
    path = _catalogue(work)
    conn = sqlite3.connect(path)
    root = conn.execute("SELECT rootpage FROM sqlite_master WHERE name = 'runs'").fetchone()[0]
    page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    conn.close()
    data = bytearray(path.read_bytes())
    data[(root - 1) * page_size] = 0xFF  # a b-tree page of another table with an impossible type
    path.write_bytes(bytes(data))
    return path


def _invalid_metadata_type(work, opened):
    return _plain_db(
        work,
        (
            "CREATE TABLE catalogue_meta (id INTEGER PRIMARY KEY, catalogue_id TEXT, schema_version INTEGER, generation INTEGER)",
            "INSERT INTO catalogue_meta (id, catalogue_id, schema_version, generation) VALUES (1, 'cat-0001', 'one', 0)",
        ),
    )


def _invalid_metadata_negative(work, opened):
    return _plain_db(
        work,
        (
            "CREATE TABLE catalogue_meta (id INTEGER PRIMARY KEY, catalogue_id TEXT, schema_version INTEGER, generation INTEGER)",
            "INSERT INTO catalogue_meta (id, catalogue_id, schema_version, generation) VALUES (1, 'cat-0001', 1, -3)",
        ),
    )


def _invalid_metadata_empty_id(work, opened):
    return _plain_db(
        work,
        (
            "CREATE TABLE catalogue_meta (id INTEGER PRIMARY KEY, catalogue_id TEXT, schema_version INTEGER, generation INTEGER)",
            "INSERT INTO catalogue_meta (id, catalogue_id, schema_version, generation) VALUES (1, '', 1, 0)",
        ),
    )


def _two_meta_rows(work, opened):
    return _plain_db(
        work,
        (
            "CREATE TABLE catalogue_meta (id INTEGER, catalogue_id TEXT, schema_version INTEGER, generation INTEGER)",
            "INSERT INTO catalogue_meta (id, catalogue_id, schema_version, generation) VALUES (1, 'a', 1, 0)",
            "INSERT INTO catalogue_meta (id, catalogue_id, schema_version, generation) VALUES (2, 'b', 1, 0)",
        ),
    )


def _wal_that_is_not_a_wal(work, opened):
    path = _catalogue(work)
    Path(f"{path}-wal").write_bytes(b"not a write-ahead log " * 10)
    return path


# --- row 5: an I/O error on the file or -wal ----------------------------------------------------------


def _wal_is_a_directory(work, opened):
    path = _catalogue(work)
    Path(f"{path}-wal").mkdir()
    return path


def _main_is_unreadable_through_the_copy(work, opened):
    return _catalogue(work)


# --- row 7: newer schema -------------------------------------------------------------------------------


def _newer_only_in_wal(work, opened):
    return _with_live_wal(work, opened, "UPDATE catalogue_meta SET schema_version = 99")


def _newer_in_main(work, opened):
    path = _catalogue(work)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute(f"UPDATE catalogue_meta SET schema_version = {store.latest_version() + 1}")
    conn.close()
    return path


def _newer_delete_mode_clean_wal(work, opened):
    path = _catalogue(work)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute("UPDATE catalogue_meta SET schema_version = 7")
    conn.close()
    Path(f"{path}-wal").touch()  # a clean (empty) WAL beside a DELETE-mode file
    assert path.read_bytes()[18:20] == b"\x01\x01"
    return path


# --- row 8: journal mode not WAL; schema older than the oldest migration -----------------------------


def _delete_mode(work, opened):
    path = _catalogue(work)
    conn = sqlite3.connect(path, isolation_level=None)
    assert conn.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
    conn.close()
    assert path.read_bytes()[18:20] == b"\x01\x01"
    return path


def _older_than_the_oldest_migration(work, opened):
    return _catalogue(work, migrations=())  # --init stopped before migration 1: version 0


# --- row 9: the one path form ------------------------------------------------------------------------


def _relative(work, opened):
    _catalogue(work)
    return "catalogue.db"


def _symlinked_file(work, opened):
    real = _catalogue(work, "real.db")
    link = work / "catalogue.db"
    link.symlink_to(real)
    return link


def _dangling_symlink(work, opened):
    link = work / "catalogue.db"
    link.symlink_to(work / "nowhere.db")
    return link


def _hard_linked(work, opened):
    real = _catalogue(work, "real.db")
    other = work / "catalogue.db"
    os.link(real, other)
    return other


def _symlinked_directory(work, opened):
    real_dir = work / "real"
    real_dir.mkdir(mode=0o700)
    _catalogue(real_dir)
    alias = work / "alias"
    alias.symlink_to(real_dir, target_is_directory=True)
    return alias / "catalogue.db"


def _dotdot_component(work, opened):
    sub = work / "sub"
    sub.mkdir(mode=0o700)
    _catalogue(work)
    return Path(f"{sub}/../catalogue.db")


def _doubled_separator_before_the_name(work, opened):
    _catalogue(work)
    return f"{work}//catalogue.db"  # a str: Path() would quietly fold the doubled separator away


def _doubled_separator_inside_the_directory(work, opened):
    sub = work / "sub"
    sub.mkdir(mode=0o700)
    _catalogue(sub)
    return f"{work}//sub/catalogue.db"


def _leading_doubled_separator(work, opened):
    _catalogue(work)
    return f"/{work}/catalogue.db"


def _dot_component(work, opened):
    _catalogue(work)
    return f"{work}/./catalogue.db"


def _trailing_separator(work, opened):
    _catalogue(work)
    return f"{work}/catalogue.db/"


def _directory(work, opened):
    path = work / "catalogue.db"
    path.mkdir()
    return path


def _symlinked_wal(work, opened):
    path = _catalogue(work)
    elsewhere = work / "elsewhere"
    elsewhere.write_bytes(b"")
    Path(f"{path}-wal").symlink_to(elsewhere)
    return path


CASES = [
    # row 2
    ("row2-no-file", _missing, cls.MISSING),
    ("row2-only-a-wal", _missing_with_orphan_wal, cls.MISSING),
    # row 3
    ("row3-zero-length", _zero_length, cls.EMPTY),
    ("row3-sqlite-without-schema", _sqlite_without_schema, cls.EMPTY),
    ("row3-sqlite-without-catalogue-meta", _sqlite_without_meta_table, cls.EMPTY),
    ("row3-meta-table-without-id-row", _meta_table_without_row, cls.EMPTY),
    # row 4
    ("row4-not-sqlite", _not_sqlite, cls.CORRUPT),
    ("row4-three-bytes", _short_garbage, cls.CORRUPT),
    ("row4-header-only", _header_only, cls.CORRUPT),
    ("row4-truncated-in-the-middle", _truncated_mid_file, cls.CORRUPT),
    ("row4-truncated-by-a-page", _truncated_by_a_page, cls.CORRUPT),
    ("row4-integrity-check-fails", _failing_integrity_check, cls.CORRUPT),
    ("row4-metadata-version-not-a-number", _invalid_metadata_type, cls.CORRUPT),
    ("row4-metadata-negative-generation", _invalid_metadata_negative, cls.CORRUPT),
    ("row4-metadata-empty-id", _invalid_metadata_empty_id, cls.CORRUPT),
    ("row4-metadata-two-rows", _two_meta_rows, cls.CORRUPT),
    ("row4-wal-is-not-a-wal", _wal_that_is_not_a_wal, cls.CORRUPT),
    # row 5 (the seam cases are separate tests below)
    ("row5-wal-is-a-directory", _wal_is_a_directory, cls.UNREADABLE),
    # row 7
    ("row7-newer-only-in-the-wal", _newer_only_in_wal, cls.TOO_NEW),
    ("row7-newer-in-the-main-file", _newer_in_main, cls.TOO_NEW),
    ("row7-newer-delete-mode-clean-wal", _newer_delete_mode_clean_wal, cls.TOO_NEW),
    # row 8
    ("row8-journal-mode-delete", _delete_mode, cls.UNSUPPORTED),
    ("row8-older-than-the-oldest-migration", _older_than_the_oldest_migration, cls.UNSUPPORTED),
    # row 9
    ("row9-relative-path", _relative, cls.PATH_UNSUPPORTED),
    ("row9-symlinked-file", _symlinked_file, cls.PATH_UNSUPPORTED),
    ("row9-dangling-symlink", _dangling_symlink, cls.PATH_UNSUPPORTED),
    ("row9-hard-linked", _hard_linked, cls.PATH_UNSUPPORTED),
    ("row9-symlinked-directory", _symlinked_directory, cls.PATH_UNSUPPORTED),
    ("row9-dotdot-component", _dotdot_component, cls.PATH_UNSUPPORTED),
    ("row9-doubled-separator-before-the-name", _doubled_separator_before_the_name, cls.PATH_UNSUPPORTED),
    ("row9-doubled-separator-inside-the-directory", _doubled_separator_inside_the_directory, cls.PATH_UNSUPPORTED),
    ("row9-leading-doubled-separator", _leading_doubled_separator, cls.PATH_UNSUPPORTED),
    ("row9-dot-component", _dot_component, cls.PATH_UNSUPPORTED),
    ("row9-trailing-separator", _trailing_separator, cls.PATH_UNSUPPORTED),
    ("row9-a-directory", _directory, cls.PATH_UNSUPPORTED),
    ("row9-symlinked-wal", _symlinked_wal, cls.PATH_UNSUPPORTED),
]


def _classify_unchanged(target, scratch, **kwargs):
    """Classify ``target`` and prove the three files, the listing and the scratch directory unchanged."""
    absolute = Path(os.path.abspath(target)) if not os.path.isabs(target) else Path(target)
    before = _snapshot(absolute)
    result = cls.classify(target, scratch_dir=scratch, **kwargs)
    after = _snapshot(absolute)
    assert after == before, "the catalogue, -wal, -shm or the directory around them changed"
    assert os.listdir(scratch) == [], "the private copy was not removed"
    return result


@pytest.mark.parametrize(("name", "build", "reason"), CASES, ids=[case[0] for case in CASES])
def test_start_classifies_each_case_and_leaves_the_files_unchanged(name, build, reason, work, scratch, opened, monkeypatch):
    target = build(work, opened)
    monkeypatch.chdir(work)  # a relative path means "relative to here"
    result = _classify_unchanged(target, scratch)
    assert result.reason == reason, result.detail
    assert not result.ok
    assert result.detail


def test_every_listed_reason_is_covered_by_a_fixture():
    covered = {reason for _, _, reason in CASES}
    assert covered == set(cls.REFUSAL_REASONS)
    assert set(cls.REFUSAL_REASONS) == {
        "catalogue_missing",
        "catalogue_empty",
        "catalogue_corrupt",
        "catalogue_unreadable",
        "catalogue_too_new",
        "catalogue_unsupported",
        "catalogue_path_unsupported",
    }


# --- row 5, through the seams -----------------------------------------------------------------------


def test_io_error_copying_the_catalogue_is_unreadable(work, scratch):
    path = _catalogue(work)

    def copier(src, dst):
        raise OSError(errno.EIO, "Input/output error")

    result = _classify_unchanged(path, scratch, copier=copier)
    assert result.reason == cls.UNREADABLE


def test_io_error_copying_only_the_wal_is_unreadable(work, scratch, opened):
    path = _with_live_wal(work, opened, "UPDATE catalogue_meta SET generation = 5")
    real = cls._copy_file

    def copier(src, dst):
        if str(src).endswith("-wal"):
            raise OSError(errno.EIO, "Input/output error")
        real(src, dst)

    result = _classify_unchanged(path, scratch, copier=copier)
    assert result.reason == cls.UNREADABLE


def test_io_error_from_the_driver_is_unreadable(work, scratch):
    path = _catalogue(work)

    def connect(*args, **kwargs):
        conn = sqlite3.connect(*args, **kwargs)
        real_execute = conn.execute

        class Failing:
            def __getattr__(self, name):
                return getattr(conn, name)

            def execute(self, sql, *rest):
                if "catalogue_meta" in sql:
                    exc = sqlite3.OperationalError("disk I/O error")
                    exc.sqlite_errorcode = 10  # SQLITE_IOERR
                    exc.sqlite_errorname = "SQLITE_IOERR"
                    raise exc
                return real_execute(sql, *rest)

        return Failing()

    result = _classify_unchanged(path, scratch, connect=connect)
    assert result.reason == cls.UNREADABLE


def test_a_driver_that_cannot_open_the_copy_for_io_is_unreadable(work, scratch):
    path = _catalogue(work)

    def connect(*args, **kwargs):
        exc = sqlite3.OperationalError("unable to open database file")
        exc.sqlite_errorcode = 14  # SQLITE_CANTOPEN
        raise exc

    result = _classify_unchanged(path, scratch, connect=connect)
    assert result.reason == cls.UNREADABLE


@pytest.mark.parametrize("links", [1, 2, 5])
def test_a_wal_directory_is_unreadable_whatever_its_link_count(links, work, scratch, monkeypatch):
    """A directory's link count differs by filesystem (1 on btrfs, 2 and up on ext4 and tmpfs)."""
    path = _catalogue(work)
    wal = Path(f"{path}-wal")
    wal.mkdir()
    real = os.lstat

    def lstat(target, *args, **kwargs):
        info = real(target, *args, **kwargs)
        if os.fspath(target) != str(wal):
            return info
        fields = list(info)
        fields[3] = links  # st_nlink
        return os.stat_result(fields)

    monkeypatch.setattr(cls.os, "lstat", lstat)
    result = cls.classify(path, scratch_dir=scratch)
    assert result.reason == cls.UNREADABLE, result.detail


def test_a_wal_fifo_is_unreadable_and_is_never_opened(work, scratch):
    path = _catalogue(work)
    os.mkfifo(f"{path}-wal")

    def copier(src, dst):
        raise AssertionError(f"{src} was about to be opened")

    result = cls.classify(path, scratch_dir=scratch, copier=copier)
    assert result.reason == cls.UNREADABLE, result.detail


# --- the file the classifier accepts ----------------------------------------------------------------


def test_a_good_catalogue_is_accepted_and_unchanged(work, scratch):
    path = _catalogue(work)
    result = _classify_unchanged(path, scratch)
    assert result.ok
    assert result.reason is None
    assert (result.catalogue_id, result.schema_version, result.generation) == (CATALOGUE_ID, store.latest_version(), 0)


def test_a_good_catalogue_with_a_live_wal_is_read_through_the_wal(work, scratch, opened):
    path = _with_live_wal(work, opened, "UPDATE catalogue_meta SET generation = 41")
    result = _classify_unchanged(path, scratch)
    assert result.ok
    assert result.generation == 41  # the commit that exists only in the -wal is the one read


def test_a_torn_wal_header_is_not_taken_for_corruption(work, scratch):
    path = _catalogue(work)
    Path(f"{path}-wal").write_bytes(b"\x37\x7f\x06")  # a crash tore the first write: nothing was committed
    result = _classify_unchanged(path, scratch)
    assert result.ok


def test_classification_never_creates_or_opens_the_shm_of_the_original(work, scratch, opened):
    path = _with_live_wal(work, opened, "UPDATE catalogue_meta SET generation = 2")
    os.unlink(f"{path}-shm")
    result = _classify_unchanged(path, scratch)
    assert result.ok
    assert not Path(f"{path}-shm").exists()


def test_the_scratch_copy_is_private_and_removed_when_the_copy_fails(work, scratch):
    path = _catalogue(work)
    seen = []

    def copier(src, dst):
        seen.append(dst)
        mode = os.stat(dst.parent).st_mode & 0o777
        assert mode == 0o700
        raise OSError(errno.EIO, "Input/output error")

    cls.classify(path, copier=copier, scratch_dir=scratch)
    assert seen
    assert not seen[0].parent.exists()
    assert os.listdir(scratch) == []


def test_the_same_private_copy_can_be_classified_again(work, scratch):
    path = _catalogue(work)
    with cls.private_copy(path, scratch_dir=scratch) as copy:
        first = cls.classify_copy(copy)
        second = cls.classify_copy(copy)
    assert first == second
    assert first.ok
