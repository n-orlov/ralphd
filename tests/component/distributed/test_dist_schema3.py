"""Migration 3 (B.3), `store/schema3.py`, on real catalogues: what it keeps of b1's rows, and the forms
that schema 3 takes and refuses. The controller's query plans on it: `test_dist_schema3_queries.py`."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from ralphd.dist.store import catalogue as store
from ralphd.dist.store import schema3
from ralphd.testing.distfake import manifests

pytestmark = pytest.mark.component

HASH = "f" * 64
# B.3's list, and the two more that refer to an installation
REBUILT = (
    "verdicts", "nodes", "holds", "api_tokens", "enrolment_tokens", "command_bindings", "assignments",
    "node_keys",
)
# the columns that name a machine on purpose: a pin, a job's requested node, the name a token was made for
BY_NAME_ON_PURPOSE = {"jobs", "queue", "enrolment_tokens"}
# P.10's verdicts that the controller reaches without the holder's outcome, spelt out apart from the code
WITHOUT_A_TUPLE = (
    "node_lost", "duplicate_copy", "unknown_run", "conflicting_copy", "unexplained_lock", "execution_mismatch",
    "holder_record_missing", "history_conflict", "completion_conflict", "completion_unproven",
    "live_after_verdict", "stale_epoch_live", "launch_ambiguous", "history_unavailable", "command_unproven",
    "command_conflict",
)
WITH_A_TUPLE = (None, "indeterminate")


def _new(path: Path, migrations=store.MIGRATIONS) -> sqlite3.Connection:
    path.touch()
    return store.create_catalogue(path, manifests.CATALOGUE, migrations)


def _b1_rows(conn: sqlite3.Connection) -> None:
    """Rows of every rebuilt table of b1's schema, with rowids that no fresh insert would choose."""
    manifests.seed_catalogue(conn, bindings=("c-1", "c-2"))
    for statement in (
        "UPDATE nodes SET rowid = rowid + 40",
        "UPDATE assignments SET rowid = 10 - rowid",
        "UPDATE command_bindings SET rowid = rowid * 7",
        "INSERT INTO verdicts (rowid, run_id, epoch, assignment_id, outcome, tuple_json, final_position,"
        " committed_generation) VALUES (9, 'run-2', 1, 'a-2', 'failed', '{}', 0, 4)",
        "INSERT INTO holds (rowid, run_id, cause, installation, evidence, generation)"
        " VALUES (5, 'run-3', 'history_conflict', 'inst-a', '{}', 4)",
        "INSERT INTO holds (rowid, run_id, cause, installation, evidence, generation)"
        " VALUES (2, 'run-3', 'unknown_run', NULL, '{}', 4)",
        "INSERT INTO api_tokens (rowid, token_id, name, role, token_sha256, creator, created_at, expires_at,"
        f" created_generation) VALUES (11, 't-1', 'one', 'viewer', '{HASH}', 'local', 1, 2, 1)",
        "INSERT INTO enrolment_tokens (rowid, token_id, node, token_sha256, creator, created_at, expires_at,"
        f" state, created_generation) VALUES (13, 'e-1', 'node-c', '{HASH}', 'local', 1, 2, 'open', 1)",
        "INSERT INTO node_keys (rowid, key_id, node, public_key, current, created_generation)"
        " VALUES (15, 'k-b', 'node-b', '00', 1, 1)",
        "INSERT INTO node_keys (rowid, key_id, node, public_key, current, created_generation)"
        " VALUES (3, 'k-a', 'node-a', '00', 1, 1)",
        "INSERT INTO node_disconnects (id, node, link, cause, at) VALUES (4, 'node-a', 1, 'closed', 'x')",
    ):
        conn.execute(statement)


def _tables(conn: sqlite3.Connection) -> list[str]:
    return [name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]


def _rows(conn: sqlite3.Connection, table: str, columns: list[str]) -> list[tuple]:
    return conn.execute(f"SELECT rowid, {', '.join(columns)} FROM {table} ORDER BY rowid").fetchall()


@pytest.fixture
def b1(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    conn = _new(tmp_path / "catalogue.db")
    _b1_rows(conn)
    yield conn
    conn.close()


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    """A schema 3 catalogue of three runs on node-a (`inst-a`), with node-b (`inst-b`)."""
    conn = _new(tmp_path / "catalogue.db", store.JOURNALLED)
    manifests.seed_catalogue(conn, bindings=("c-1",))
    yield conn
    conn.close()


def _refused(conn: sqlite3.Connection, statement: str, *params: object) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(statement, params)


def test_the_products_migrations_still_stop_at_schema_2(tmp_path: Path) -> None:
    made = _new(tmp_path / "catalogue.db")
    assert store.schema_version(made) == 2
    assert not set(schema3.TABLES) & set(_tables(made))
    assert "position" not in _columns(made, "catalogue_meta")
    made.close()


def test_the_migration_keeps_every_row_and_rowid_of_b1(b1) -> None:
    before = {table: (_columns(b1, table), _rows(b1, table, _columns(b1, table))) for table in _tables(b1)}
    assert all(before[table][1] for table in REBUILT), "a rebuilt table without a row shows nothing"

    assert store.migrate(b1, store.JOURNALLED) == 3

    for table, (columns, rows) in before.items():
        if table == "catalogue_meta":
            rows = [(row[0], row[1], row[2], 3, *row[4:]) for row in rows]
        assert _rows(b1, table, columns) == rows, table
    assert b1.execute("PRAGMA foreign_key_check").fetchall() == []
    assert b1.execute("PRAGMA foreign_keys").fetchone() == (1,)
    assert dict(b1.execute("SELECT key_id, installation FROM node_keys")) == {"k-a": "inst-a", "k-b": "inst-b"}
    # what b1 never recorded stays unknown
    assert b1.execute("SELECT position, digest, journal_id FROM catalogue_meta").fetchone() == (None, None, None)
    assert b1.execute("SELECT cause, clock FROM verdicts").fetchall() == [(None, None)]
    assert b1.execute("SELECT DISTINCT installation FROM node_disconnects").fetchall() == [(None,)]
    assert b1.execute("SELECT void, token_sha256 FROM api_tokens").fetchall() == [(0, HASH)]
    assert b1.execute("SELECT void, token_sha256 FROM enrolment_tokens").fetchall() == [(0, HASH)]


BROKEN = {
    # a key of a name that no registration has: no installation to give it
    "a-key-of-no-node": "UPDATE node_keys SET node = 'node-z' WHERE key_id = 'k-a'",
    # a reference that does not resolve, which only the check before the commit sees
    "a-dangling-reference": "UPDATE holds SET run_id = 'run-z' WHERE cause = 'unknown_run'",
}


@pytest.mark.parametrize("broken", BROKEN)
def test_a_migration_3_that_cannot_keep_the_rows_leaves_schema_2(b1, broken: str) -> None:
    b1.execute("PRAGMA foreign_keys=OFF")
    b1.execute(BROKEN[broken])
    b1.execute("PRAGMA foreign_keys=ON")
    before = list(b1.iterdump())

    with pytest.raises(store.MigrationFailed) as failed:
        store.migrate(b1, store.JOURNALLED)

    assert failed.value.version == 3
    assert list(b1.iterdump()) == before
    assert b1.execute("PRAGMA foreign_keys").fetchone() == (1,)


VERDICT = (
    "INSERT INTO verdicts (run_id, epoch, assignment_id, outcome, tuple_json, final_position,"
    " committed_generation, cause, clock) VALUES ('run-1', 1, 'a-1', ?, ?, ?, 5, ?, 9)"
)


@pytest.mark.parametrize("tuple_json", [None, "{}"], ids=["no-tuple", "tuple"])
@pytest.mark.parametrize("cause", [*WITHOUT_A_TUPLE, *WITH_A_TUPLE])
def test_a_verdict_has_a_tuple_exactly_for_a_holders_own_outcome(conn, cause, tuple_json) -> None:
    params = ("failed", tuple_json, 0, cause)
    if (tuple_json is None) == (cause in WITHOUT_A_TUPLE):
        conn.execute(VERDICT, params)
    else:
        _refused(conn, VERDICT, *params)


def test_a_holders_outcome_without_a_cause_may_be_any(conn) -> None:
    for epoch_of, outcome in enumerate(("succeeded", "failed", "aborted"), 1):
        conn.execute(VERDICT.replace("'run-1', 1, 'a-1'", f"'run-{epoch_of}', 1, 'a-{epoch_of}'"),
                     (outcome, "{}", 0, None))


@pytest.mark.parametrize("cause", ["node_lost", "indeterminate"])
def test_a_verdict_of_a_cause_is_failed(conn, cause: str) -> None:
    tuple_json = None if cause == "node_lost" else "{}"
    for outcome in ("succeeded", "aborted"):
        _refused(conn, VERDICT, outcome, tuple_json, 0, cause)


def test_only_a_verdict_without_a_tuple_may_not_know_its_final_position(conn) -> None:
    _refused(conn, VERDICT, "succeeded", "{}", None, None)
    _refused(conn, VERDICT, "failed", None, None, "no_such_cause")
    conn.execute(VERDICT, ("failed", None, None, "node_lost"))
    assert conn.execute("SELECT final_position, clock FROM verdicts").fetchone() == (None, 9)


NODE = "INSERT INTO nodes (name, installation, registered_generation, removed_generation) VALUES (?, ?, 2, ?)"


def test_a_name_has_installations_over_time_and_at_most_one_current(conn) -> None:
    _refused(conn, NODE, "node-a", "inst-c", None)
    conn.execute("UPDATE nodes SET removed_generation = 3 WHERE installation = 'inst-a'")
    conn.execute(NODE, ("node-a", "inst-c", None))
    _refused(conn, NODE, "node-a", "inst-d", None)
    conn.execute(NODE, ("node-a", "inst-d", 4))  # a second removed one
    _refused(conn, NODE, "node-e", "inst-a", None)  # an installation id is never registered again
    _refused(conn, "UPDATE nodes SET removed_generation = NULL WHERE installation = 'inst-a'")
    assert conn.execute(
        "SELECT installation FROM nodes WHERE name = 'node-a' AND removed_generation IS NULL"
    ).fetchall() == [("inst-c",)]


HOLD = "INSERT INTO holds (run_id, cause, installation, evidence, generation) VALUES ('run-1', ?, ?, ?, 5)"


def test_two_installations_holds_of_one_cause_stand_side_by_side(conn) -> None:
    conn.execute(HOLD, ("unexplained_lock", "inst-a", "{}"))
    conn.execute(HOLD, ("unexplained_lock", "inst-b", "{}"))
    conn.execute(HOLD, ("unexplained_lock", "inst-a", '{"at":2}'))  # new evidence
    conn.execute(HOLD, ("unexplained_lock", None, "{}"))
    _refused(conn, HOLD, "unexplained_lock", "inst-a", "{}")
    _refused(conn, HOLD, "unexplained_lock", None, "{}")
    _refused(conn, HOLD, "unexplained_lock", "inst-z", "{}")
    assert conn.execute("SELECT count(*) FROM holds").fetchone() == (4,)


API = (
    "INSERT INTO api_tokens (token_id, name, role, token_sha256, creator, created_at, expires_at,"
    " created_generation, void) VALUES (?, 'one', 'viewer', ?, 'local', 1, 2, 1, ?)"
)
ENROLMENT = (
    "INSERT INTO enrolment_tokens (token_id, node, token_sha256, creator, created_at, expires_at, state,"
    " created_generation, void) VALUES (?, 'node-c', ?, 'local', 1, 2, ?, 1, ?)"
)


def test_a_token_is_void_exactly_when_it_has_no_hash(conn) -> None:
    conn.execute(API, ("t-1", None, 1))
    conn.execute(API, ("t-2", HASH, 0))
    _refused(conn, API, "t-3", None, 0)
    _refused(conn, API, "t-4", HASH, 1)
    conn.execute(ENROLMENT, ("e-1", None, "closed", 1))
    conn.execute(ENROLMENT, ("e-2", HASH, "open", 0))
    _refused(conn, ENROLMENT, "e-3", None, "closed", 0)
    _refused(conn, ENROLMENT, "e-4", HASH, "closed", 1)
    _refused(conn, ENROLMENT, "e-5", None, "open", 1)  # a void token occupies no name


RUN = (
    "INSERT INTO runs (run_id, owner_job, node, installation, created_generation, ended, ended_generation)"
    " VALUES ('run-q', ?, ?, ?, 5, ?, ?)"
)
ENDED_RUN = {"owner": "job-q", "node": None, "installation": None, "ended": "aborted", "generation": 5}
NOT_ITS_FORM = {
    "without-an-owner": {"owner": None},
    "pinned-to-a-node": {"node": "node-a"},
    "pinned-to-an-installation": {"installation": "inst-a"},
    "another-outcome": {"ended": "failed"},
    "without-its-generation": {"generation": None},
    "a-generation-without-an-end": {"ended": None},
}


def _queued_job(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO jobs VALUES ('job-q', ?, ?, NULL, 'run-q', 1)", (manifests.PAYLOAD, manifests.SHA))


@pytest.mark.parametrize("other", [None, *NOT_ITS_FORM])
def test_a_run_ends_without_an_epoch_in_one_form(conn, other) -> None:
    _queued_job(conn)
    params = tuple({**ENDED_RUN, **NOT_ITS_FORM.get(other, {})}.values())
    if other is None:
        conn.execute(RUN, params)
    else:
        _refused(conn, RUN, *params)


BINDING = (
    "INSERT INTO command_bindings (command_id, run_id, epoch, assignment_id, kind, arguments,"
    " bound_generation, answer, principal, principal_name, legacy)"
    " VALUES ('c-q', 'run-1', ?, ?, ?, '{}', 5, ?, ?, ?, ?)"
)
ABORTED = '{"answer":"aborted","result":null}'
QUEUED_ABORT = {
    "epoch": None, "assignment": None, "kind": "abort", "answer": ABORTED, "principal": "local",
    "name": "local", "legacy": 0,
}
NOT_P88 = {
    "another-kind": {"kind": "note"},
    "unanswered": {"answer": None},
    "another-answer": {"answer": '{"answer":"ok","result":null}'},
    "legacy": {"principal": None, "name": None, "legacy": 1},
    "an-epoch-without-an-assignment": {"epoch": 1},
    "an-assignment-without-an-epoch": {"assignment": "a-1"},
}


@pytest.mark.parametrize("other", [None, *NOT_P88])
def test_a_command_is_bound_without_an_assignment_in_one_form(conn, other) -> None:
    params = tuple({**QUEUED_ABORT, **NOT_P88.get(other, {})}.values())
    if other is None:
        conn.execute(BINDING, params)
    else:
        _refused(conn, BINDING, *params)


INTENT = (
    "INSERT INTO intents (command_id, run_id, assignment_id, epoch, disposition, outcome)"
    " VALUES ('c-1', 'run-1', ?, ?, ?, ?)"
)


@pytest.mark.parametrize("assignment,epoch,disposition,outcome,taken", [
    ("a-1", 1, None, None, True),
    ("a-1", 1, "honoured", None, True),
    ("a-1", 1, "superseded", "succeeded", True),
    ("a-1", 1, "superseded", "failed", True),
    ("a-1", 1, "superseded", None, False),
    ("a-1", 1, "superseded", "aborted", False),
    ("a-1", 1, "honoured", "failed", False),
    ("a-1", None, None, None, False),
    (None, None, "honoured", None, True),
    (None, None, None, None, False),
    (None, None, "superseded", "failed", False),
])
def test_the_intent_of_an_abort_and_its_disposition(conn, assignment, epoch, disposition, outcome, taken) -> None:
    params = (assignment, epoch, disposition, outcome)
    if taken:
        conn.execute(INTENT, params)
    else:
        _refused(conn, INTENT, *params)


def test_an_installation_has_one_open_outage_which_covers_epochs_of_their_own_expiry(conn) -> None:
    outage = "INSERT INTO outages (outage_id, installation, started, expiry, ended) VALUES (?, ?, ?, ?, ?)"
    conn.execute(outage, (1, "inst-a", 10, 20, 15))
    conn.execute(outage, (2, "inst-a", 30, 40, None))
    conn.execute(outage, (3, "inst-b", 30, 40, None))
    _refused(conn, outage, 4, "inst-a", 50, 60, None)
    _refused(conn, outage, 5, "inst-a", 50, 49, 55)
    _refused(conn, outage, 6, "inst-a", 50, 60, 49)
    covered = "INSERT INTO outage_epochs (outage_id, run_id, epoch, expiry) VALUES (?, ?, 1, ?)"
    conn.execute(covered, (2, "run-1", 40))
    conn.execute(covered, (2, "run-2", 45))  # reserved while its holder was out
    _refused(conn, covered, 2, "run-1", 41)
    _refused(conn, covered, 9, "run-1", 40)


def test_a_restriction_has_a_row_per_copy_and_occurrence(conn) -> None:
    copy = (
        "INSERT INTO restrictions (run_id, epoch, installation, opened, seen, cleared, cleared_by)"
        " VALUES ('run-1', 1, ?, ?, ?, ?, ?)"
    )
    conn.execute(copy, ("inst-a", 3, 3, 5, "finished"))
    conn.execute(copy, ("inst-a", 6, 8, None, None))  # seen live again, once it was accounted for
    conn.execute(copy, ("inst-b", 3, 3, None, None))  # a second copy
    _refused(conn, copy, "inst-a", 9, 9, None, None)  # one open occurrence per copy
    _refused(conn, copy, "inst-b", 9, 8, 9, "inventory")
    _refused(conn, copy, "inst-b", 9, 9, 8, "inventory")
    _refused(conn, copy, "inst-b", 9, 9, 10, None)
    _refused(conn, copy, "inst-b", 9, 9, None, "confirmed")
    _refused(conn, copy, "inst-b", 9, 9, 10, "absence")


def test_an_orphan_may_be_of_a_run_that_the_catalogue_does_not_know(conn) -> None:
    orphan = (
        "INSERT INTO orphans (installation, assignment_id, run_id, epoch, found) VALUES (?, ?, 'run-none', 1, 7)"
    )
    conn.execute(orphan, ("inst-a", "a-unknown"))
    conn.execute(orphan, ("inst-b", "a-unknown"))
    _refused(conn, orphan, "inst-a", "a-unknown")
    _refused(conn, orphan, "inst-z", "a-unknown")


def test_resolved_evidence_is_kept_once_per_installation(conn) -> None:
    resolved = (
        "INSERT INTO hold_resolutions (run_id, cause, installation, evidence, generation)"
        " VALUES ('run-1', 'unexplained_lock', ?, '{}', 5)"
    )
    for installation in ("inst-a", "inst-b", None):
        conn.execute(resolved, (installation,))
        _refused(conn, resolved, installation)


def test_every_row_that_means_a_machine_refers_to_the_installation(conn) -> None:
    """The tables are taken from the schema: one that names a machine has the installation."""
    named = {t for t in _tables(conn) if {"node", "installation"} & set(_columns(conn, t))}
    references = {
        t: {(key[3], key[2], key[4]) for key in conn.execute(f"PRAGMA foreign_key_list({t})")} for t in _tables(conn)
    }
    assert not any(to == "nodes" and column == "name" for keys in references.values() for _, to, column in keys)
    assert {t for t in named if "installation" not in _columns(conn, t)} == BY_NAME_ON_PURPOSE
    # `runs` and `connection_attempts` are a1's and hold the installation without a key, as they did
    by_key = {t for t in named if ("installation", "nodes", "installation") in references[t]}
    assert named - by_key - BY_NAME_ON_PURPOSE == {"nodes", "runs", "connection_attempts"}
    assert {"assignments", "node_keys"} <= by_key


def test_an_assignment_and_a_key_name_a_registered_installation(conn) -> None:
    _refused(conn, "UPDATE assignments SET installation = 'inst-z' WHERE assignment_id = 'a-1'")
    key = (
        "INSERT INTO node_keys (key_id, node, public_key, current, created_generation, installation)"
        " VALUES ('k', 'node-a', '00', 1, 1, ?)"
    )
    _refused(conn, key, None)
    _refused(conn, key, "inst-z")
    conn.execute(key, ("inst-a",))


def test_the_docs_name_every_new_table_among_the_catalogues_tables() -> None:
    page = (Path(__file__).resolve().parents[3] / "docs" / "distributed.md").read_text(encoding="utf-8")
    section = page.split("\n### Tables\n", 1)[1].split("\n### ", 1)[0]
    named = set(re.findall(r"`([^`\n]+)`", section))
    assert set(schema3.TABLES) <= named, sorted(set(schema3.TABLES) - named)
