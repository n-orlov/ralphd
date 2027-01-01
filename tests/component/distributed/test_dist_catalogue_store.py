"""D.1 (Decision 8): the catalogue file's connection factory, schema and numbered migrations.

Real SQLite files in a temporary directory. The factory's pragma checks are driven through its
``connect`` seam with a connection class that ignores one pragma, the way a build or a filesystem
that cannot honour it would; a migration that fails part-way is a real statement error.
"""

from __future__ import annotations

import os
import sqlite3

import pytest

from ralphd.dist.store import catalogue as store

pytestmark = pytest.mark.component

CATALOGUE_ID = "cat-0001"


class _Ignoring(sqlite3.Connection):
    """A connection that answers a pragma with a fixed value instead of applying it."""

    ignored: str = ""
    answer: str = ""

    def execute(self, sql, *args):  # noqa: D401
        if sql.strip().upper().startswith(self.ignored):
            return super().execute(f"SELECT '{self.answer}'")
        return super().execute(sql, *args)


def _connect_ignoring(prefix: str, answer: str):
    cls = type("Ignoring", (_Ignoring,), {"ignored": prefix, "answer": answer})

    def connect(path, **kwargs):
        return sqlite3.connect(path, factory=cls, **kwargs)

    return connect


@pytest.fixture
def path(tmp_path):
    target = tmp_path / "catalogue.db"
    target.touch()  # --init creates the file with O_EXCL before the store step runs
    return target


def _tables(conn) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {name for (name,) in rows if not name.startswith("sqlite_")}


# --- (1) the factory: WAL, synchronous=FULL set and read back on every connection --------------------


def test_every_factory_connection_is_wal_with_synchronous_full(path):
    store.create_catalogue(path, CATALOGUE_ID).close()
    for _ in range(3):
        conn = store.open_connection(path)
        try:
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            assert conn.execute("PRAGMA synchronous").fetchone()[0] == store.SYNCHRONOUS_FULL == 2
            assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        finally:
            conn.close()


def test_synchronous_that_does_not_read_back_as_full_is_catalogue_unsupported(path):
    store.create_catalogue(path, CATALOGUE_ID).close()
    # the build ignores `synchronous=FULL` and reads back NORMAL (1)
    connect = _connect_ignoring("PRAGMA SYNCHRONOUS", "1")
    with pytest.raises(store.CatalogueUnsupported) as info:
        store.open_connection(path, connect=connect)
    assert info.value.reason == "catalogue_unsupported"
    assert "synchronous" in str(info.value)


def test_a_creation_whose_synchronous_does_not_stick_leaves_no_schema(path):
    connect = _connect_ignoring("PRAGMA SYNCHRONOUS", "0")
    with pytest.raises(store.CatalogueUnsupported):
        store.create_catalogue(path, CATALOGUE_ID, connect=connect)
    check = sqlite3.connect(path)
    try:
        assert check.execute("SELECT count(*) FROM sqlite_master").fetchone()[0] == 0
    finally:
        check.close()


def test_creation_refuses_a_filesystem_that_will_not_give_wal(path):
    connect = _connect_ignoring("PRAGMA JOURNAL_MODE", "delete")
    with pytest.raises(store.CatalogueUnsupported) as info:
        store.create_catalogue(path, CATALOGUE_ID, connect=connect)
    assert info.value.reason == "catalogue_unsupported"
    assert "journal" in str(info.value)


def test_an_ordinary_open_refuses_a_file_not_in_wal_and_does_not_repair_it(path):
    plain = sqlite3.connect(path)
    plain.execute("CREATE TABLE t (x)")
    plain.commit()
    assert plain.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    plain.close()
    before = path.read_bytes()
    with pytest.raises(store.CatalogueUnsupported):
        store.open_connection(path)
    assert path.read_bytes() == before
    check = sqlite3.connect(path)
    try:
        assert check.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    finally:
        check.close()


def _connect_defaulting_to(level: str, executed: list[str]):
    """A build whose connections start at another ``synchronous`` level; records every statement."""

    def connect(path, **kwargs):
        conn = sqlite3.connect(path, **kwargs)
        conn.execute(f"PRAGMA synchronous={level}")
        assert conn.execute("PRAGMA synchronous").fetchone()[0] != store.SYNCHRONOUS_FULL
        conn.set_trace_callback(executed.append)
        return conn

    return connect


@pytest.mark.parametrize("level", ["NORMAL", "OFF"])
def test_the_factory_sets_synchronous_full_itself_on_a_build_that_defaults_lower(path, level):
    # SQLite's own default is often FULL already, so only a build that starts lower shows the setter works
    executed: list[str] = []
    connect = _connect_defaulting_to(level, executed)
    conn = store.create_catalogue(path, CATALOGUE_ID, connect=connect)
    try:
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == store.SYNCHRONOUS_FULL
    finally:
        conn.close()
    for _ in range(2):
        conn = store.open_connection(path, connect=connect)
        try:
            assert conn.execute("PRAGMA synchronous").fetchone()[0] == store.SYNCHRONOUS_FULL
        finally:
            conn.close()
    setters = [sql for sql in executed if sql.replace(" ", "").upper() == "PRAGMASYNCHRONOUS=FULL"]
    assert len(setters) == 3  # one per factory connection: the creation and both ordinary opens


def _read_only(connect=sqlite3.connect):
    """Open the URI read-only, the way SQLite sees a file this uid cannot write."""

    def opener(target, **kwargs):
        return connect(target.replace("mode=rw", "mode=ro"), **kwargs)

    return opener


@pytest.mark.parametrize("how", ["file_mode", "read_only_handle"])
def test_creation_on_a_read_only_file_is_catalogue_unsupported(path, how):
    connect = sqlite3.connect
    if how == "file_mode":
        path.chmod(0o444)
        if os.geteuid() == 0:  # root writes through the mode bits; SQLite must still see it read-only
            connect = _read_only()
    else:
        connect = _read_only()
    try:
        with pytest.raises(store.CatalogueUnsupported) as info:
            store.create_catalogue(path, CATALOGUE_ID, connect=connect)
    finally:
        path.chmod(0o644)
    assert info.value.reason == "catalogue_unsupported"
    assert path.read_bytes() == b""
    assert not path.with_name(path.name + "-wal").exists()


class _NoRow(sqlite3.Connection):
    """A connection whose answer to one pragma query is an empty result, not a value."""

    silent: str = ""

    def execute(self, sql, *args):  # noqa: D401
        if sql.strip().upper() == self.silent:
            return super().execute("SELECT 1 WHERE 0")
        return super().execute(sql, *args)


def _connect_answering_no_row(query: str):
    cls = type("NoRow", (_NoRow,), {"silent": query})

    def connect(target, **kwargs):
        return sqlite3.connect(target, factory=cls, **kwargs)

    return connect


@pytest.mark.parametrize("query", ["PRAGMA JOURNAL_MODE", "PRAGMA SYNCHRONOUS", "PRAGMA FOREIGN_KEYS"])
@pytest.mark.parametrize("create", [False, True])
def test_a_pragma_that_reads_back_no_row_is_catalogue_unsupported(path, query, create):
    if not create:
        store.create_catalogue(path, CATALOGUE_ID).close()
    connect = _connect_answering_no_row(query)
    with pytest.raises(store.CatalogueUnsupported) as info:
        if create:
            store.create_catalogue(path, CATALOGUE_ID, connect=connect)
        else:
            store.open_connection(path, connect=connect)
    assert info.value.reason == "catalogue_unsupported"
    assert type(info.value) is store.CatalogueUnsupported


@pytest.mark.parametrize("how", ["file_mode", "read_only_handle"])
def test_an_ordinary_open_of_a_read_only_catalogue_is_catalogue_unsupported(path, how):
    store.create_catalogue(path, CATALOGUE_ID).close()
    before = path.read_bytes()
    connect = sqlite3.connect
    if how == "file_mode":
        path.chmod(0o444)
        if os.geteuid() == 0:  # root writes through the mode bits; SQLite must still see it read-only
            connect = _read_only()
    else:
        connect = _read_only()
    try:
        with pytest.raises(store.CatalogueUnsupported) as info:
            store.open_connection(path, connect=connect)
    finally:
        path.chmod(0o644)
    assert info.value.reason == "catalogue_unsupported"
    assert "written" in str(info.value)
    assert path.read_bytes() == before


def test_every_factory_connection_can_write_and_the_probe_leaves_nothing(path):
    store.create_catalogue(path, CATALOGUE_ID).close()
    conn = store.open_connection(path)
    try:
        assert not conn.in_transaction
        assert _tables(conn) == set(store.CATALOGUE_TABLES)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE catalogue_meta SET generation = generation + 1 WHERE id = 1")
        conn.execute("COMMIT")
    finally:
        conn.close()
    reopened = store.open_connection(path)
    try:
        assert store.generation(reopened) == 1
        assert _tables(reopened) == set(store.CATALOGUE_TABLES)
    finally:
        reopened.close()


def test_the_factory_never_creates_a_missing_file(tmp_path):
    missing = tmp_path / "absent.db"
    for create in (False, True):
        with pytest.raises(store.CatalogueUnsupported) as info:
            store.open_connection(missing, create=create)
        assert info.value.reason == "catalogue_unsupported"
    assert sorted(tmp_path.iterdir()) == []


def test_a_file_that_is_not_sqlite_is_catalogue_unsupported_and_unchanged(path):
    path.write_bytes(b"not a database, just bytes" * 64)
    before = path.read_bytes()
    for create in (False, True):
        with pytest.raises(store.CatalogueUnsupported) as info:
            store.open_connection(path, create=create)
        assert info.value.reason == "catalogue_unsupported"
    assert path.read_bytes() == before


def test_an_ordinary_open_refuses_a_wal_database_that_is_not_a_catalogue(path):
    other = sqlite3.connect(path, isolation_level=None)
    other.execute("PRAGMA journal_mode=WAL")
    other.execute("CREATE TABLE unrelated (x INTEGER)")
    other.close()
    with pytest.raises(store.CatalogueUnsupported) as info:
        store.open_connection(path)
    assert info.value.reason == "catalogue_unsupported"
    assert "catalogue_meta" in str(info.value)


def test_an_ordinary_open_refuses_a_meta_table_without_its_row(path):
    conn = store.create_catalogue(path, CATALOGUE_ID)
    conn.execute("DELETE FROM catalogue_meta")
    conn.close()
    with pytest.raises(store.CatalogueUnsupported):
        store.open_connection(path)


# --- (2) the schema ----------------------------------------------------------------------------------


def test_the_schema_holds_every_p1_table_and_the_meta_record(path):
    conn = store.create_catalogue(path, CATALOGUE_ID)
    try:
        assert _tables(conn) == set(store.CATALOGUE_TABLES)
        assert store.catalogue_id(conn) == CATALOGUE_ID
        assert store.schema_version(conn) == store.latest_version() >= 1
        assert store.generation(conn) == 0
    finally:
        conn.close()


def test_the_meta_record_is_one_row_and_reopens_with_the_same_id(path):
    store.create_catalogue(path, CATALOGUE_ID).close()
    conn = store.open_connection(path)
    try:
        assert conn.execute("SELECT count(*) FROM catalogue_meta").fetchone()[0] == 1
        assert store.catalogue_id(conn) == CATALOGUE_ID
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO catalogue_meta (id, catalogue_id, schema_version, generation, first_admin_generation, upgraded_generation) VALUES (2, 'other', 1, 0, NULL, NULL)")
    finally:
        conn.close()


def test_creation_refuses_a_file_that_already_holds_a_schema(path):
    store.create_catalogue(path, CATALOGUE_ID).close()
    with pytest.raises(store.CatalogueUnsupported):
        store.create_catalogue(path, "cat-0002")
    conn = store.open_connection(path)
    try:
        assert store.catalogue_id(conn) == CATALOGUE_ID
    finally:
        conn.close()


def test_a_file_without_the_meta_table_is_not_a_catalogue(path):
    conn = store.open_connection(path, create=True)
    try:
        with pytest.raises(store.CatalogueUnsupported):
            store.schema_version(conn)
    finally:
        conn.close()


# --- (3) numbered forward migrations, one per transaction ---------------------------------------------

M2 = store.Migration(3, ("CREATE TABLE extra_two (x INTEGER) STRICT",))
M3_GOOD = store.Migration(4, ("CREATE TABLE extra_three (x INTEGER) STRICT",))
M3_HALF_FAILED = store.Migration(
    4,
    (
        "CREATE TABLE half_built (x INTEGER) STRICT",
        "INSERT INTO half_built VALUES (1)",
        "INSERT INTO table_that_does_not_exist VALUES (1)",
    ),
)


def test_one_migration_applies_and_the_catalogue_reopens_at_the_new_version(path):
    store.create_catalogue(path, CATALOGUE_ID, store.MIGRATIONS[:2]).close()  # b1's version
    conn = store.open_connection(path)
    try:
        assert store.schema_version(conn) == 2
        assert store.migrate(conn, (*store.MIGRATIONS[:2], M2)) == 3
    finally:
        conn.close()
    reopened = store.open_connection(path)
    try:
        assert store.schema_version(reopened) == 3
        assert "extra_two" in _tables(reopened)
        assert store.catalogue_id(reopened) == CATALOGUE_ID
        assert store.migrate(reopened, (*store.MIGRATIONS[:2], M2)) == 3  # nothing left to apply
    finally:
        reopened.close()


def test_a_half_failed_migration_leaves_the_previous_version_and_none_of_its_changes(path):
    store.create_catalogue(path, CATALOGUE_ID, store.MIGRATIONS[:2]).close()  # b1's version
    conn = store.open_connection(path)
    try:
        with pytest.raises(store.MigrationFailed) as info:
            store.migrate(conn, (*store.MIGRATIONS[:2], M2, M3_HALF_FAILED))
        assert info.value.version == 4
        assert not conn.in_transaction
    finally:
        conn.close()
    reopened = store.open_connection(path)
    try:
        # migration 2 committed on its own; the half-built third left nothing, not even its table
        assert store.schema_version(reopened) == 3
        assert "extra_two" in _tables(reopened)
        assert "half_built" not in _tables(reopened)
    finally:
        reopened.close()


def test_a_failed_first_migration_leaves_the_catalogue_at_its_own_version(path):
    store.create_catalogue(path, CATALOGUE_ID, store.MIGRATIONS[:2]).close()  # b1's version
    broken = store.Migration(3, ("CREATE TABLE half_two (x INTEGER) STRICT", "NOT A STATEMENT"))
    conn = store.open_connection(path)
    try:
        with pytest.raises(store.MigrationFailed):
            store.migrate(conn, (*store.MIGRATIONS[:2], broken))
        assert store.schema_version(conn) == 2
        assert "half_two" not in _tables(conn)
    finally:
        conn.close()


def test_a_later_start_applies_the_fixed_migration_after_a_failed_one(path):
    store.create_catalogue(path, CATALOGUE_ID, store.MIGRATIONS[:2]).close()  # b1's version
    conn = store.open_connection(path)
    try:
        with pytest.raises(store.MigrationFailed):
            store.migrate(conn, (*store.MIGRATIONS[:2], M2, M3_HALF_FAILED))
        assert store.migrate(conn, (*store.MIGRATIONS[:2], M2, M3_GOOD)) == 4
        assert {"extra_two", "extra_three"} <= _tables(conn)
        assert "half_built" not in _tables(conn)
    finally:
        conn.close()


def test_each_migration_commits_in_its_own_transaction(path):
    store.create_catalogue(path, CATALOGUE_ID, store.MIGRATIONS[:2]).close()  # b1's version
    seen: list[int] = []
    conn = store.open_connection(path)
    conn.set_trace_callback(lambda sql: seen.append(sql.split()[0].upper()) if sql else None)
    try:
        store.migrate(conn, (*store.MIGRATIONS[:2], M2, M3_GOOD))
    finally:
        conn.close()
    assert seen.count("BEGIN") == 2
    assert seen.count("COMMIT") == 2


def test_a_catalogue_newer_than_the_build_is_unsupported_and_untouched(path):
    store.create_catalogue(path, CATALOGUE_ID, (*store.MIGRATIONS, M3_GOOD)).close()
    conn = store.open_connection(path)
    try:
        with pytest.raises(store.CatalogueUnsupported) as info:
            store.migrate(conn)  # this build knows only MIGRATIONS
        assert info.value.reason == "catalogue_unsupported"
        assert store.schema_version(conn) == 4
    finally:
        conn.close()


def test_migrations_must_be_numbered_from_one_without_gaps(path):
    gap = store.Migration(4, ("CREATE TABLE gap (x INTEGER) STRICT",))
    with pytest.raises(ValueError):
        store.create_catalogue(path, CATALOGUE_ID, (*store.MIGRATIONS[:2], gap))
