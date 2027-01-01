"""The catalogue file: connection factory, schema and numbered forward migrations (Decision 8, D.1).

One SQLite file in WAL mode. Every connection this module opens has ``synchronous=FULL`` set and
read back, else :class:`CatalogueUnsupported` (reason ``catalogue_unsupported``). The file holds the
catalogue id chosen at ``--init``, a schema version and a generation (+1 per ledger commit; the
ledger is the only code that moves it). Numbered forward migrations run one per transaction, on the
start path before the ledger exists: a migration that fails part-way is rolled back whole and the
catalogue stays at the previous version.

This module creates the schema and moves its version only. It never mutates a P.1 table's rows:
that is the ledger's alone (P.3).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from ralphd.dist.store import schema2, schema3

UNSUPPORTED = "catalogue_unsupported"
SYNCHRONOUS_FULL = 2  # what ``PRAGMA synchronous`` reads back for FULL

# The P.1 catalogue tables, which migration 1 makes, one SQLite table each
V1_TABLES: tuple[str, ...] = (
    "catalogue_meta",
    "runs",
    "jobs",
    "queue",
    "nodes",
    "assignments",
    "command_bindings",
    "events",
    "event_cursors",
    "advertised_seqs",
    "completion_pending",
    "verdicts",
    "holds",
    "stop",
    "connection_attempts",
    "run_summaries",
    "node_disconnects",
)
# every table of the catalogue this build keeps (the docs check names every one)
CATALOGUE_TABLES: tuple[str, ...] = (*V1_TABLES, *schema2.TABLES)


class CatalogueUnsupported(Exception):
    """The file cannot be used as a catalogue; ``reason`` is always ``catalogue_unsupported``."""

    reason = UNSUPPORTED

    def __init__(self, detail: str) -> None:
        super().__init__(f"{UNSUPPORTED}: {detail}")
        self.detail = detail


class MigrationFailed(Exception):
    """A migration did not commit; the catalogue is at the version it had before it."""

    def __init__(self, version: int, cause: BaseException) -> None:
        super().__init__(f"migration {version} failed and was rolled back: {cause}")
        self.version = version
        self.__cause__ = cause


class CatalogueInconsistent(Exception):
    """What the migrations made fails the consistency check."""


@dataclass(frozen=True)
class Migration:
    """One numbered forward step: its statements run in one transaction with the version bump."""

    version: int
    statements: tuple[str, ...]
    # it rebuilds tables that others refer to: foreign keys are off while it runs, and every one is
    # checked before it commits
    rebuilds: bool = False


Connect = Callable[..., sqlite3.Connection]
Check = Callable[[sqlite3.Connection], None]


def open_connection(path: str | Path, *, create: bool = False, connect: Connect = sqlite3.connect) -> sqlite3.Connection:
    """Open one connection to the catalogue at ``path``, WAL and ``synchronous=FULL`` verified.

    The file is opened ``mode=rw``: the factory never creates a path (``--init`` creates it with
    ``O_EXCL`` before calling :func:`create_catalogue`). ``create=True`` is for ``--init`` only: it
    sets WAL on the fresh file and expects no schema yet. Every other open reads the journal mode back
    and refuses a file that is not already in WAL mode (an ordinary start never repairs a catalogue),
    then refuses a file that holds no ``catalogue_meta`` row. A pragma that reads back no value, and a
    handle that cannot write the file (SQLite silently opens a write-protected file read-only even
    under ``mode=rw``; a rolled-back write probe shows it), are refused too. Any error while opening
    or checking (a missing file, a file that is not a database) is ``catalogue_unsupported`` as well,
    never a bare driver error. The connection is in autocommit mode: the caller runs explicit
    transactions. ``connect`` is the seam a test substitutes to simulate a build that ignores a
    pragma or defaults to another level.
    """
    uri = f"{Path(path).absolute().as_uri()}?mode=rw"
    try:
        conn = connect(uri, uri=True, isolation_level=None, timeout=30.0)
    except Exception as exc:  # noqa: BLE001 - every failure to open is a refusal, never a bare error
        raise CatalogueUnsupported(f"cannot open the file: {exc}") from exc
    try:
        try:
            _apply_pragmas(conn, create=create)
            _probe_writable(conn)
            if not create:
                schema_version(conn)
        except CatalogueUnsupported:
            raise
        except Exception as exc:  # noqa: BLE001 - fail closed on anything the driver or a build answers
            raise CatalogueUnsupported(f"cannot set up the connection: {exc!r}") from exc
    except BaseException:
        _close_quietly(conn)
        raise
    return conn


def _close_quietly(conn: sqlite3.Connection) -> None:
    try:
        conn.close()
    except Exception:  # noqa: BLE001 - the refusal already raised is the one that matters
        pass


def _pragma(conn: sqlite3.Connection, sql: str) -> object:
    """The single value a pragma query reads back; no row, or not exactly one column, is a refusal."""
    row = conn.execute(sql).fetchone()
    if row is None or len(row) != 1:
        raise CatalogueUnsupported(f"{sql} read back {row!r}, not one value")
    return row[0]


def _apply_pragmas(conn: sqlite3.Connection, *, create: bool) -> None:
    if create:
        conn.execute("PRAGMA journal_mode=WAL")
    mode = _pragma(conn, "PRAGMA journal_mode")
    if not isinstance(mode, str) or mode.lower() != "wal":
        raise CatalogueUnsupported(f"journal mode is {mode!r}, not wal")
    conn.execute("PRAGMA synchronous=FULL")
    level = _pragma(conn, "PRAGMA synchronous")
    if type(level) is not int or level != SYNCHRONOUS_FULL:
        raise CatalogueUnsupported(f"synchronous reads back {level!r}, not FULL")
    conn.execute("PRAGMA foreign_keys=ON")
    enforced = _pragma(conn, "PRAGMA foreign_keys")
    if type(enforced) is not int or enforced != 1:
        raise CatalogueUnsupported("foreign key enforcement cannot be enabled")


_WRITE_PROBE = "CREATE TABLE main.catalogue_write_probe (x INTEGER)"


def _probe_writable(conn: sqlite3.Connection) -> None:
    """Prove the handle can write the file, then roll the probe back: nothing reaches the file.

    SQLite opens a file this uid cannot write read-only even under ``mode=rw``, and the pragmas
    still read back WAL and FULL on such a handle; only a write shows it. The probe takes the write
    lock (waiting out the busy timeout behind another writer) and always ends rolled back.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(_WRITE_PROBE)
    except sqlite3.Error as exc:
        raise CatalogueUnsupported(f"the file cannot be written through this connection: {exc}") from exc
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")


_SCHEMA_V1: tuple[str, ...] = (
    # jobs and runs: a run is owned by its first assignment's job
    """CREATE TABLE jobs (
        job_id TEXT PRIMARY KEY,
        payload BLOB NOT NULL,
        payload_sha256 TEXT NOT NULL,
        node TEXT,
        run_id TEXT NOT NULL,
        submitted_generation INTEGER NOT NULL CHECK (submitted_generation >= 1)
    ) STRICT""",
    """CREATE TABLE runs (
        run_id TEXT PRIMARY KEY,
        owner_job TEXT REFERENCES jobs (job_id),
        node TEXT,
        installation TEXT,
        created_generation INTEGER NOT NULL CHECK (created_generation >= 1)
    ) STRICT""",
    """CREATE TABLE queue (
        position INTEGER PRIMARY KEY AUTOINCREMENT,
        job_id TEXT NOT NULL UNIQUE REFERENCES jobs (job_id),
        node TEXT
    ) STRICT""",
    # nodes: name -> registered installation identity (one name per identity)
    """CREATE TABLE nodes (
        name TEXT PRIMARY KEY,
        installation TEXT NOT NULL UNIQUE,
        registered_generation INTEGER NOT NULL CHECK (registered_generation >= 1)
    ) STRICT""",
    """CREATE TABLE assignments (
        assignment_id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES runs (run_id),
        job_id TEXT NOT NULL REFERENCES jobs (job_id),
        epoch INTEGER NOT NULL CHECK (epoch >= 1),
        node TEXT NOT NULL REFERENCES nodes (name),
        installation TEXT NOT NULL,
        catalogue_id TEXT NOT NULL,
        issue_generation INTEGER NOT NULL CHECK (issue_generation >= 1),
        payload BLOB NOT NULL,
        payload_sha256 TEXT NOT NULL,
        delivery TEXT NOT NULL CHECK (delivery IN ('sent', 'accepted')),
        UNIQUE (run_id, epoch)
    ) STRICT""",
    """CREATE TABLE command_bindings (
        command_id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES runs (run_id),
        epoch INTEGER NOT NULL CHECK (epoch >= 1),
        assignment_id TEXT NOT NULL REFERENCES assignments (assignment_id),
        kind TEXT NOT NULL,
        arguments TEXT NOT NULL,
        bound_generation INTEGER NOT NULL CHECK (bound_generation >= 1),
        answer TEXT
    ) STRICT""",
    """CREATE TABLE events (
        run_id TEXT NOT NULL REFERENCES runs (run_id),
        epoch INTEGER NOT NULL CHECK (epoch >= 1),
        seq INTEGER NOT NULL CHECK (seq >= 1),
        content TEXT NOT NULL,
        PRIMARY KEY (run_id, epoch, seq)
    ) STRICT""",
    """CREATE TABLE event_cursors (
        run_id TEXT NOT NULL REFERENCES runs (run_id),
        epoch INTEGER NOT NULL CHECK (epoch >= 1),
        cursor INTEGER NOT NULL CHECK (cursor >= 0),
        PRIMARY KEY (run_id, epoch)
    ) STRICT""",
    # the highest buffered seq a manifest listed per (run, epoch), which no final may be below
    """CREATE TABLE advertised_seqs (
        run_id TEXT NOT NULL REFERENCES runs (run_id),
        epoch INTEGER NOT NULL CHECK (epoch >= 1),
        seq INTEGER NOT NULL CHECK (seq >= 1),
        PRIMARY KEY (run_id, epoch)
    ) STRICT""",
    """CREATE TABLE completion_pending (
        assignment_id TEXT PRIMARY KEY REFERENCES assignments (assignment_id),
        run_id TEXT NOT NULL REFERENCES runs (run_id),
        epoch INTEGER NOT NULL CHECK (epoch >= 1),
        outcome TEXT NOT NULL,
        evidence TEXT,
        final_position INTEGER NOT NULL CHECK (final_position >= 0),
        tuple_json TEXT NOT NULL
    ) STRICT""",
    """CREATE TABLE verdicts (
        run_id TEXT NOT NULL REFERENCES runs (run_id),
        epoch INTEGER NOT NULL CHECK (epoch >= 1),
        assignment_id TEXT NOT NULL REFERENCES assignments (assignment_id),
        outcome TEXT NOT NULL CHECK (outcome IN ('succeeded', 'failed', 'aborted')),
        tuple_json TEXT NOT NULL,
        final_position INTEGER NOT NULL CHECK (final_position >= 0),
        committed_generation INTEGER NOT NULL CHECK (committed_generation >= 1),
        PRIMARY KEY (run_id, epoch)
    ) STRICT""",
    """CREATE TABLE holds (
        run_id TEXT NOT NULL REFERENCES runs (run_id),
        cause TEXT NOT NULL,
        installation TEXT,
        evidence TEXT NOT NULL,
        generation INTEGER NOT NULL CHECK (generation >= 1),
        PRIMARY KEY (run_id, cause)
    ) STRICT""",
    """CREATE TABLE stop (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        cause TEXT NOT NULL,
        evidence TEXT NOT NULL,
        generation INTEGER NOT NULL CHECK (generation >= 1)
    ) STRICT""",
    """CREATE TABLE connection_attempts (
        installation TEXT PRIMARY KEY,
        attempt INTEGER NOT NULL CHECK (attempt >= 1)
    ) STRICT""",
    """CREATE TABLE run_summaries (
        run_id TEXT PRIMARY KEY REFERENCES runs (run_id),
        summary TEXT NOT NULL
    ) STRICT""",
    """CREATE TABLE node_disconnects (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        node TEXT NOT NULL,
        link INTEGER NOT NULL CHECK (link >= 1),
        cause TEXT NOT NULL CHECK (cause IN ('heartbeat_timeout', 'closed', 'error', 'handshake_timeout')),
        at TEXT NOT NULL
    ) STRICT""",
)

MIGRATIONS: tuple[Migration, ...] = (Migration(1, _SCHEMA_V1), Migration(2, schema2.STATEMENTS))
# with schema 3, which holds its position in the journal: reached only by a `migrations` argument
JOURNALLED: tuple[Migration, ...] = (*MIGRATIONS, Migration(3, schema3.STATEMENTS, rebuilds=True))


def _check_numbering(migrations: Sequence[Migration]) -> None:
    for expected, migration in enumerate(migrations, start=1):
        if migration.version != expected:
            raise ValueError(f"migrations must be numbered 1..N in order, got {migration.version} at {expected}")


def latest_version(migrations: Sequence[Migration] = MIGRATIONS) -> int:
    return len(migrations)


def schema_version(conn: sqlite3.Connection) -> int:
    """The version the file holds, or ``catalogue_unsupported`` when it is not a catalogue at all."""
    has_meta = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='catalogue_meta'").fetchone()
    if has_meta is None:
        raise CatalogueUnsupported("no catalogue_meta table")
    row = conn.execute("SELECT schema_version FROM catalogue_meta WHERE id = 1").fetchone()
    if row is None:
        raise CatalogueUnsupported("no catalogue_meta row")
    return int(row[0])


def _meta(conn: sqlite3.Connection, column: str) -> object:
    row = conn.execute(f"SELECT {column} FROM catalogue_meta WHERE id = 1").fetchone()
    if row is None:
        raise CatalogueUnsupported("no catalogue_meta row")
    return row[0]


def catalogue_id(conn: sqlite3.Connection) -> str:
    return str(_meta(conn, "catalogue_id"))


def generation(conn: sqlite3.Connection) -> int:
    return int(_meta(conn, "generation"))


def create_catalogue(
    path: str | Path,
    new_catalogue_id: str,
    migrations: Sequence[Migration] = MIGRATIONS,
    *,
    connect: Connect = sqlite3.connect,
) -> sqlite3.Connection:
    """``--init``'s store step: set WAL on the freshly created file, write the id, run every migration.

    The caller (the init path) has already taken the controller lock and created the file with
    ``O_EXCL``; this function never creates the path itself and refuses a file that is not empty.
    """
    if not new_catalogue_id:
        raise ValueError("a catalogue id is required")
    _check_numbering(migrations)
    conn = open_connection(path, create=True, connect=connect)
    try:
        if conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0] != 0:
            raise CatalogueUnsupported("the file already holds a schema")
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "CREATE TABLE catalogue_meta (id INTEGER PRIMARY KEY CHECK (id = 1),"
                " catalogue_id TEXT NOT NULL, schema_version INTEGER NOT NULL CHECK (schema_version >= 0),"
                " generation INTEGER NOT NULL CHECK (generation >= 0)) STRICT"
            )
            conn.execute(
                "INSERT INTO catalogue_meta (id, catalogue_id, schema_version, generation) VALUES (1, ?, 0, 0)",
                (new_catalogue_id,),
            )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        migrate(conn, migrations)
    except BaseException:
        conn.close()
        raise
    return conn


def migrate(
    conn: sqlite3.Connection,
    migrations: Sequence[Migration] = MIGRATIONS,
    *,
    check: Check | None = None,
    record: Check | None = None,
) -> int:
    """Apply every migration above the file's version, one per transaction; return the new version.

    A file newer than the newest known migration is ``catalogue_unsupported`` and untouched. A
    migration whose statements fail is rolled back whole: the version stays where it was and
    :class:`MigrationFailed` is raised. `check` judges the result before the last migration commits; a
    :class:`CatalogueInconsistent` it raises rolls that one back too. `record` writes what is to be committed
    with the last migration, before `check` judges it.
    """
    _check_numbering(migrations)
    version = schema_version(conn)
    if version > len(migrations):
        raise CatalogueUnsupported(f"schema version {version} is newer than this build's {len(migrations)}")
    for migration in migrations[version:]:
        if migration.rebuilds:
            conn.execute("PRAGMA foreign_keys=OFF")  # no effect inside a transaction: before it
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                current = schema_version(conn)
                if current != migration.version - 1:
                    raise CatalogueUnsupported(f"expected version {migration.version - 1}, found {current}")
                for statement in migration.statements:
                    conn.execute(statement)
                if migration.rebuilds and (broken := conn.execute("PRAGMA foreign_key_check").fetchall()):
                    tables = sorted({row[0] for row in broken})
                    raise sqlite3.IntegrityError(f"foreign keys of {tables} do not resolve")
                conn.execute("UPDATE catalogue_meta SET schema_version = ? WHERE id = 1", (migration.version,))
                if record is not None and migration is migrations[-1]:
                    record(conn)
                if check is not None and migration is migrations[-1]:
                    check(conn)
                conn.execute("COMMIT")
            except (CatalogueUnsupported, CatalogueInconsistent):
                conn.execute("ROLLBACK")
                raise
            except BaseException as exc:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise MigrationFailed(migration.version, exc) from exc
        finally:
            if migration.rebuilds:
                conn.execute("PRAGMA foreign_keys=ON")
    return schema_version(conn)
