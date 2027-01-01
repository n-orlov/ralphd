"""A.4: migration 2 and the relations of a version 2 catalogue, one whole-catalogue fixture per break.

The base catalogue is made by migration 1 alone, holding a command a1 bound, then migrated, and filled
with one consistent set of version 2 rows. Each fixture breaks one relation and is refused for it.
"""

from __future__ import annotations

import hashlib
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from ralphd.dist.store import catalogue as store
from ralphd.dist.store import consistency as cons
from ralphd.dist.store import relations2, schema2
from ralphd.testing.distfake import manifests
from tests.event_wait import scaled

pytestmark = pytest.mark.component

V1 = store.MIGRATIONS[:1]  # a fixture of version 1 is made by migration 1 alone

TOKEN = "a" * 32
EMPTY_DIGEST = hashlib.sha256(b"{}").hexdigest()
AT = "2027-01-01T00:00:00+00:00"
DONE = '{"outcome":"succeeded","reason":null}'


def _request(ident: str, action: str, target: str | None, state: str, outcome: str | None, principal: str = TOKEN) -> str:
    quoted = [("NULL" if v is None else f"'{v}'") for v in (target, outcome)]
    return (
        f"INSERT INTO request_bindings VALUES ('{ident}', '{principal}', '{action}', {quoted[0]},"
        f" '{EMPTY_DIGEST}', '{state}', {quoted[1]}, 7)"
    )


def _audit(number: int, principal: str | None, action: str, target: str | None, request: str | None,
           outcome: str = "accepted") -> str:
    q = ["NULL" if v is None else f"'{v}'" for v in (principal, action, target, request)]
    return (
        "INSERT INTO audit_log (number, at, principal, interface, action, target, request_id, outcome, count)"
        f" VALUES ({number}, '{AT}', {q[0]}, 'socket', {q[1]}, {q[2]}, {q[3]}, '{outcome}', 1)"
    )


def _key(ident: str, node: str, current: int) -> str:
    return f"INSERT INTO node_keys VALUES ('{ident}', '{node}', '{'p' * 64}', {current}, 6)"


def _enrolment(ident: str, node: str, state: str, key: str | None) -> str:
    named = "NULL" if key is None else f"'{key}'"
    return f"INSERT INTO enrolment_tokens VALUES ('{ident}', '{node}', 'h', 'local', 1, 2, '{state}', {named}, 6)"


def _bound(command: str, answer: str | None, principal: str | None = TOKEN) -> str:
    who = "NULL, NULL, 1" if principal is None else f"'{principal}', 'ops', 0"
    said = "NULL" if answer is None else f"'{answer}'"
    return f"INSERT INTO command_bindings VALUES ('{command}', 'run-1', 1, 'a-1', 'note', '{{}}', 6, {said}, {who})"


ROWS: tuple[str, ...] = (
    f"INSERT INTO api_tokens VALUES ('{TOKEN}', 'ops', 'operator', NULL, 'h', 'local', 1, 2, NULL, 6)",
    _bound("c-asked", None),
    _bound("c-answered", "{}"),
    _request("c-asked", "note", "run-1", "pending", None),
    _request("c-answered", "note", "run-1", "final", None),
    _request("r-submit", "submit", "run-1", "final", "{}"),
    _request("r-backup", "backup", None, "pending", None, "local"),
    _request("r-done", "backup", None, "final", DONE, "local"),
    _audit(1, TOKEN, "note", "run-1", "c-asked"),
    _audit(2, TOKEN, "note", "run-1", "c-answered"),
    _audit(3, TOKEN, "submit", "run-1", "r-submit"),
    _audit(4, "local", "backup", None, "r-backup", "started"),
    _audit(5, "local", "backup", None, "r-done", "started"),
    _audit(6, "local", "backup", None, "r-done", "succeeded"),
    _audit(7, "bootstrap", "first_admin", TOKEN, None),
    _audit(8, "node:node-a", "enrol", "node-a", None),
    _audit(9, None, "submit", None, None, "refused"),
    _key("k-dead", "node-a", 0),
    _key("k-current", "node-a", 1),
    _key("k-other", "node-b", 1),
    _enrolment("e-used", "node-a", "used", "k-dead"),
    _enrolment("e-closed", "node-a", "closed", None),
    _enrolment("e-open", "node-a", "open", None),
    "UPDATE catalogue_meta SET generation = 20, first_admin_generation = 6",
)


def _version_1(directory: Path) -> Path:
    path = directory / "catalogue.db"
    path.touch()
    store.create_catalogue(path, manifests.CATALOGUE, V1).close()
    conn = sqlite3.connect(path, isolation_level=None)
    manifests.seed_catalogue(conn, bindings=("c-legacy",))
    conn.close()
    return path


def _migrate(path: Path, migrations=store.MIGRATIONS[:2]) -> None:
    conn = store.open_connection(path)
    try:
        store.migrate(conn, migrations)
    finally:
        conn.close()


def _relaxed() -> tuple[store.Migration, ...]:
    """Migration 2 without the two checks that would keep a fixture from breaking `legacy_ids`."""
    statements = []
    for statement in schema2.STATEMENTS:
        for column in ("principal", "principal_name"):
            statement = statement.replace(f",\n        CHECK (({column} IS NULL) = (legacy = 1))", "")
        statements.append(statement)
    return (*V1, store.Migration(2, tuple(statements)))


def _version_2(directory: Path, *breaks: str, migrations=store.MIGRATIONS[:2]) -> Path:
    path = _version_1(directory)
    _migrate(path, migrations)
    conn = sqlite3.connect(path, isolation_level=None)
    for statement in ROWS:
        conn.execute(statement)
    if breaks:  # a fixture damages what no writer may: the triggers are not the check's subject
        for trigger in ("audit_log_no_update", "audit_log_no_delete"):
            conn.execute(f"DROP TRIGGER {trigger}")
    for statement in breaks:
        assert conn.execute(statement).rowcount != 0, statement
    conn.close()
    return path


def _inspect(path: Path, migrations=store.MIGRATIONS[:2]):
    return cons.inspect(path, migrations=migrations)


def test_the_consistent_version_2_catalogue_passes(tmp_path):
    result, findings = _inspect(_version_2(tmp_path))
    assert findings == []
    assert (result.reason, result.schema_version) == (None, 2)


def test_the_migration_keeps_every_row_and_marks_bindings_legacy(tmp_path):
    path = _version_1(tmp_path)
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO command_bindings VALUES ('b-second', 'run-1', 1, 'a-1', 'note', '{}', 4, '{}')")
    conn.commit()
    tables = {t: conn.execute(f"SELECT * FROM {t}").fetchall() for t in store.V1_TABLES}
    order = conn.execute("SELECT rowid, command_id FROM command_bindings ORDER BY rowid").fetchall()
    conn.close()
    assert cons.classify_with_consistency(path).ok
    _migrate(path)
    conn = sqlite3.connect(path)
    for table, rows in tables.items():
        if table == "catalogue_meta":
            continue
        width = len(rows[0]) if rows else 0
        assert [r[:width] for r in conn.execute(f"SELECT * FROM {table}")] == rows, table
    assert conn.execute("SELECT rowid, command_id FROM command_bindings ORDER BY rowid").fetchall() == order
    assert conn.execute("SELECT DISTINCT principal, principal_name, legacy FROM command_bindings").fetchall() == [
        (None, None, 1)
    ]
    conn.close()
    assert _inspect(path)[1] == []


@pytest.mark.parametrize("statement", [
    "INSERT INTO command_bindings VALUES ('c', 'run-1', 1, 'a-1', 'note', '{}', 4, NULL, NULL, NULL, 0)",
    "INSERT INTO command_bindings VALUES ('c', 'run-1', 1, 'a-1', 'note', '{}', 4, NULL, 'local', 'local', 1)",
])
def test_the_schema_holds_a_principal_exactly_on_what_is_not_legacy(tmp_path, statement):
    path = _version_1(tmp_path)
    _migrate(path)
    conn = sqlite3.connect(path)
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        conn.execute(statement)
    conn.close()


# (relation, fixture id, statements on the consistent catalogue)
FIXTURES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("node_keys", "key_of_no_node", (_key("k-lost", "node-z", 0),)),
    ("node_keys", "two_current_keys", ("UPDATE node_keys SET current = 1 WHERE key_id = 'k-dead'",)),
    ("node_keys", "revoked_with_a_key", ("UPDATE nodes SET revoked_generation = 7 WHERE name = 'node-a'",)),
    ("enrolment_tokens", "two_open", (_enrolment("e-again", "node-a", "open", None),)),
    ("enrolment_tokens", "used_without_key", ("UPDATE enrolment_tokens SET key_id = NULL WHERE token_id = 'e-used'",)),
    ("enrolment_tokens", "key_of_another_node", (
        "UPDATE enrolment_tokens SET key_id = 'k-other' WHERE token_id = 'e-used'",)),
    ("enrolment_tokens", "key_that_is_not_there", (
        "UPDATE enrolment_tokens SET key_id = 'k-none' WHERE token_id = 'e-used'",)),
    ("enrolment_tokens", "open_with_a_key", (
        "UPDATE enrolment_tokens SET key_id = 'k-dead' WHERE token_id = 'e-open'",)),
    ("command_requests", "command_without_request", (_bound("c-alone", "{}"),)),
    ("command_requests", "request_without_command", (
        _request("c-alone", "note", "run-1", "pending", None), _audit(10, TOKEN, "note", "run-1", "c-alone"))),
    ("command_requests", "another_principal", (
        "UPDATE command_bindings SET principal = 'local' WHERE command_id = 'c-asked'",)),
    ("command_requests", "another_run", (
        "UPDATE command_bindings SET run_id = 'run-2', assignment_id = 'a-2' WHERE command_id = 'c-asked'",)),
    ("command_requests", "another_kind", (
        "UPDATE command_bindings SET kind = 'release' WHERE command_id = 'c-asked'",)),
    ("command_requests", "another_digest", (
        "UPDATE request_bindings SET digest = 'other' WHERE request_id = 'c-asked'",)),
    ("request_states", "pending_with_a_final_answer", (
        "UPDATE request_bindings SET state = 'pending' WHERE request_id = 'c-answered'",)),
    ("request_states", "final_with_no_answer_there", (
        "UPDATE request_bindings SET state = 'final' WHERE request_id = 'c-asked'",)),
    ("request_states", "a_second_answer", (
        "UPDATE request_bindings SET outcome = '{}' WHERE request_id = 'c-answered'",)),
    ("request_states", "pending_with_an_outcome", (
        "UPDATE request_bindings SET outcome = '{}' WHERE request_id = 'r-backup'",)),
    ("request_states", "final_without_an_outcome", (
        "UPDATE request_bindings SET outcome = NULL WHERE request_id = 'r-done'",)),
    ("request_states", "a_pending_submit", (
        "UPDATE request_bindings SET state = 'pending', outcome = NULL WHERE request_id = 'r-submit'",)),
    ("request_states", "outcome_not_canonical", (
        "UPDATE request_bindings SET outcome = '{ }' WHERE request_id = 'r-submit'",)),
    ("request_states", "backup_pending_after_its_outcome", (
        "UPDATE request_bindings SET state = 'pending', outcome = NULL WHERE request_id = 'r-done'",)),
    ("request_states", "backup_final_without_its_outcome_row", (
        f"UPDATE request_bindings SET state = 'final', outcome = '{DONE}' WHERE request_id = 'r-backup'",)),
    ("request_states", "backup_with_two_outcomes", (_audit(10, "local", "backup", None, "r-done", "indeterminate"),)),
    ("request_states", "backup_outcome_another_than_its_row", (
        "UPDATE audit_log SET outcome = 'failed' WHERE number = 6",)),
    ("request_states", "backup_reason_another_than_its_row", (
        "UPDATE audit_log SET reason = 'backup_target' WHERE number = 6",)),
    ("request_states", "backup_outcome_without_its_words", (
        "UPDATE request_bindings SET outcome = '{}' WHERE request_id = 'r-done'",)),
    ("request_states", "backup_ended_by_another", ("UPDATE audit_log SET principal = 'bootstrap' WHERE number = 6",)),
    ("request_states", "backup_ended_with_a_target", ("UPDATE audit_log SET target = 'run-1' WHERE number = 6",)),
    ("request_states", "backup_ended_before_it_started", (
        "UPDATE audit_log SET number = 99 WHERE number = 5", "UPDATE audit_log SET number = 5 WHERE number = 6",
        "UPDATE audit_log SET number = 6 WHERE number = 99")),
    ("request_states", "backup_outcome_of_no_request", (_audit(10, "local", "backup", None, "r-none", "failed"),)),
    ("request_states", "backup_outcome_of_a_submit", (_audit(10, TOKEN, "submit", "run-1", "r-submit", "succeeded"),)),
    ("legacy_ids", "a_request_with_a_legacy_id", (
        _request("c-legacy", "submit", "run-1", "final", "{}"), _audit(10, TOKEN, "submit", "run-1", "c-legacy"))),
    ("acceptances", "binding_without_row", (_request("r-alone", "submit", "run-1", "final", "{}"),)),
    ("acceptances", "a_backup_accepted", ("UPDATE audit_log SET outcome = 'accepted' WHERE number = 4",)),
    ("acceptances", "a_submit_started", ("UPDATE audit_log SET outcome = 'started' WHERE number = 3",)),
    ("acceptances", "row_without_binding", (_audit(10, TOKEN, "submit", "run-1", "r-none"),)),
    ("acceptances", "two_rows_of_one", (_audit(10, TOKEN, "submit", "run-1", "r-submit"),)),
    ("acceptances", "row_without_an_id", (_audit(10, TOKEN, "submit", "run-1", None),)),
    ("acceptances", "another_principal", ("UPDATE audit_log SET principal = 'local' WHERE number = 3",)),
    ("acceptances", "another_action", ("UPDATE audit_log SET action = 'resume' WHERE number = 3",)),
    ("acceptances", "another_target", ("UPDATE audit_log SET target = 'run-2' WHERE number = 3",)),
    ("principals", "unknown_in_a_row", ("UPDATE audit_log SET principal = 'who' WHERE number = 8",)),
    ("principals", "node_that_is_not_there", ("UPDATE audit_log SET principal = 'node:node-z' WHERE number = 8",)),
    ("principals", "unknown_everywhere_of_a_write", (
        "UPDATE request_bindings SET principal = 'b' WHERE request_id = 'r-submit'",
        "UPDATE audit_log SET principal = 'b' WHERE number = 3")),
    ("principals", "node_of_a_write", (
        "UPDATE request_bindings SET principal = 'node:node-a' WHERE request_id = 'r-submit'",
        "UPDATE audit_log SET principal = 'node:node-a' WHERE number = 3")),
    ("principals", "unknown_creator_of_a_token", ("UPDATE api_tokens SET creator = 'who'",)),
    ("principals", "unknown_creator_of_an_enrolment", (
        "UPDATE enrolment_tokens SET creator = 'who' WHERE token_id = 'e-open'",)),
    ("principals", "unauthenticated_with_a_target", ("UPDATE audit_log SET target = 'run-1' WHERE number = 9",)),
    ("principals", "unauthenticated_with_a_name", ("UPDATE audit_log SET name = 'claimed' WHERE number = 9",)),
    ("principals", "unauthenticated_accepted", ("UPDATE audit_log SET outcome = 'accepted' WHERE number = 9",)),
    ("audit_numbers", "a_gap", ("UPDATE audit_log SET number = 11 WHERE number = 9",)),
    ("audit_numbers", "not_from_one", (
        "UPDATE audit_log SET number = 10 WHERE number = 1",)),
)


@pytest.mark.parametrize(
    "relation, statements",
    [pytest.param(relation, statements, id=f"{relation}-{name}") for relation, name, statements in FIXTURES],
)
def test_a_broken_relation_is_refused_alone(tmp_path, relation, statements):
    result, findings = _inspect(_version_2(tmp_path, *statements))
    assert result.reason == "catalogue_inconsistent", findings
    assert {f.relation for f in findings} == {relation}, [str(f) for f in findings]


@pytest.mark.parametrize("relation, statement", [
    ("generations", "UPDATE node_keys SET created_generation = 21 WHERE key_id = 'k-dead'"),
    ("generations", "UPDATE catalogue_meta SET generation = 6"),
    ("generations", "UPDATE catalogue_meta SET first_admin_generation = 21"),
    ("generations", "INSERT INTO nodes (name, installation, registered_generation, revoked_generation) VALUES ('node-c', 'inst-c', 1, 21)"),
    ("types", "UPDATE api_tokens SET name = CAST(x'ff' AS TEXT)"),
    ("types", "UPDATE enrolment_tokens SET expires_at = 'soon' WHERE token_id = 'e-open'"),
    ("schema_tables", "DROP TABLE request_bindings"),
])
def test_the_checks_of_a1_run_over_the_new_tables(tmp_path, relation, statement):
    path = _version_2(tmp_path)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute(statement)
        conn.commit()
    except sqlite3.IntegrityError:  # a STRICT column takes no text for a number
        conn.close()
        assert "expires_at" in statement
        return
    conn.close()
    assert {f.relation for f in _inspect(path)[1]} == {relation}


@pytest.mark.parametrize("statement", [
    "UPDATE command_bindings SET legacy = 1 WHERE command_id = 'c-asked'",
    "UPDATE command_bindings SET principal = 'local', principal_name = 'local' WHERE command_id = 'c-legacy'",
    "UPDATE command_bindings SET principal_name = NULL WHERE command_id = 'c-answered'",
])
def test_a_principal_that_does_not_fit_the_legacy_flag_is_refused(tmp_path, statement):
    relaxed = _relaxed()
    path = _version_2(tmp_path, statement, migrations=relaxed)
    result, findings = _inspect(path, relaxed)
    assert result.reason == "catalogue_inconsistent"
    assert "legacy_ids" in {f.relation for f in findings}, [str(f) for f in findings]


def test_every_new_relation_has_a_failing_fixture():
    assert {relation for relation, _, _ in FIXTURES} >= set(relations2.RELATIONS)
    assert not set(relations2.RELATIONS) & set(cons.RELATIONS)


def test_a_version_1_file_is_checked_against_version_1(tmp_path):
    path = _version_1(tmp_path)
    result, findings = _inspect(path)  # a build that knows version 2 reads a version 1 file
    assert findings == [] and result.schema_version == 1
    conn = sqlite3.connect(path)
    conn.execute("UPDATE catalogue_meta SET schema_version = 2")
    conn.commit()
    conn.close()
    assert {f.relation for f in _inspect(path)[1]} == {"schema_tables"}


def _state(path: Path) -> tuple[list, int]:
    conn = sqlite3.connect(path)
    try:
        schema = conn.execute("SELECT type, name, sql FROM sqlite_master ORDER BY type, name").fetchall()
        return schema, conn.execute("SELECT schema_version FROM catalogue_meta").fetchone()[0]
    finally:
        conn.close()


# the process dies as SQLite is about to run the statement numbered argv[2], counted from BEGIN IMMEDIATE
_DIE_IN_MIGRATION = """
import os, sys
from ralphd.dist.store import catalogue, schema2
conn = catalogue.open_connection(sys.argv[1])
left = [None]
def trace(sql):
    if sql.startswith("BEGIN"):
        left[0] = int(sys.argv[2]) + 1
    if left[0] is not None:
        if left[0] == 0:
            os._exit(9)
        left[0] -= 1
conn.set_trace_callback(trace)
catalogue.migrate(conn, catalogue.MIGRATIONS)
"""
# after BEGIN: the version read, each statement, the version bump and the commit
_POINTS = 1 + len(schema2.STATEMENTS) + 2


@pytest.mark.parametrize("point", range(_POINTS))
def test_a_crash_inside_the_migration_leaves_version_1(tmp_path, point):
    path = _version_1(tmp_path)
    before = _state(path)
    child = subprocess.run(
        [sys.executable, "-c", _DIE_IN_MIGRATION, str(path), str(point)], capture_output=True, timeout=scaled(20)
    )
    assert child.returncode == 9, child.stderr.decode()
    assert _state(path) == before
    assert cons.classify_with_consistency(path).ok


def test_a_migration_that_fails_at_its_last_statement_leaves_version_1(tmp_path):
    path = _version_1(tmp_path)
    before = _state(path)
    broken = store.Migration(2, (*schema2.STATEMENTS, "INSERT INTO no_such_table VALUES (1)"))
    with pytest.raises(store.MigrationFailed):
        _migrate(path, (*V1, broken))
    assert _state(path) == before


def test_every_start_applies_migration_2():
    assert [m.version for m in store.MIGRATIONS[:2]] == [1, 2]
