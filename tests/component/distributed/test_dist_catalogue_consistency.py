"""D.3 row 6: the start consistency check, one failing fixture per relation of Decision 8.

Every catalogue is a real SQLite file made by ``create_catalogue`` and filled with one consistent set of
rows (two runs, a resumed run with a failed first epoch, a never-started epoch, bindings, a hold raised
after the last assignment and verdict, a stop after it). Each fixture then breaks exactly one relation with SQL, either with the writer closed or with the
damage still only in the ``-wal``. A start reads a private copy, so each refusal must name its relation
and leave the catalogue, its ``-wal`` and its ``-shm`` byte for byte, and in modification time, as they were.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import sqlite3
from pathlib import Path

import pytest

from ralphd.dist.protocol import codec
from ralphd.dist.protocol.causes import HOLD_CAUSES, STOP_CAUSES
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import consistency as cons

pytestmark = pytest.mark.component

CATALOGUE_ID = "cat-0001"
PAYLOAD = b'{"script":1}'
SHA = hashlib.sha256(PAYLOAD).hexdigest()


def _tuple(assignment: str, epoch: int, outcome: str, evidence: str | None, final: int) -> str:
    value = {"assignment": assignment, "epoch": epoch, "outcome": outcome, "evidence": evidence, "final": final}
    return codec.canonical_dumps(value).decode()


# canonical, but no completion tuple; the pending row and the verdict that carry it are compared with each other
DEEP_TUPLE = _tuple("a-1-2", 2, "succeeded", "DEEP", 1).replace('"DEEP"', "[" * 20_000 + "]" * 20_000)


V1 = store.MIGRATIONS[:1]  # a fixture of version 1 is made by migration 1 alone


def _relaxed_migrations() -> tuple[store.Migration, ...]:
    """Version 1 without the keys a fixture needs to break (duplicates the schema itself would refuse)."""
    statements = []
    for statement in store.MIGRATIONS[0].statements:
        statement = statement.replace("assignment_id TEXT PRIMARY KEY", "assignment_id TEXT NOT NULL")
        statement = statement.replace(",\n        UNIQUE (run_id, epoch)", "")
        statement = statement.replace("installation TEXT NOT NULL UNIQUE", "installation TEXT NOT NULL")
        statement = statement.replace(",\n        PRIMARY KEY (run_id, epoch, seq)", "")
        statements.append(statement)
    return (store.Migration(1, tuple(statements)),)


BASE_ROWS: tuple[tuple[str, tuple], ...] = (
    ("INSERT INTO nodes (name, installation, registered_generation) VALUES (?, ?, ?)", ("node-a", "inst-a", 1)),
    ("INSERT INTO nodes (name, installation, registered_generation) VALUES (?, ?, ?)", ("node-b", "inst-b", 2)),
    ("INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?)", ("job-1", PAYLOAD, SHA, "node-a", "run-1", 3)),
    ("INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?)", ("job-2", PAYLOAD, SHA, "node-b", "run-2", 3)),
    ("INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?)", ("job-3", PAYLOAD, SHA, None, "run-3", 3)),
    ("INSERT INTO runs (run_id, owner_job, node, installation, created_generation) VALUES (?, ?, ?, ?, ?)", ("run-1", "job-1", "node-a", "inst-a", 4)),
    ("INSERT INTO runs (run_id, owner_job, node, installation, created_generation) VALUES (?, ?, ?, ?, ?)", ("run-2", "job-2", "node-b", "inst-b", 4)),
    ("INSERT INTO queue (job_id, node) VALUES (?, ?)", ("job-3", None)),
    *(
        ("INSERT INTO assignments VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (aid, run, job, epoch, node, inst, CATALOGUE_ID, gen, PAYLOAD, SHA, "accepted"))
        for aid, run, job, epoch, node, inst, gen in (
            ("a-1-1", "run-1", "job-1", 1, "node-a", "inst-a", 5),
            ("a-1-2", "run-1", "job-1", 2, "node-a", "inst-a", 9),
            ("a-2-1", "run-2", "job-2", 1, "node-b", "inst-b", 5),
        )
    ),
    ("INSERT INTO events VALUES (?, ?, ?, ?)", ("run-1", 1, 1, '{"n":1}')),
    ("INSERT INTO events VALUES (?, ?, ?, ?)", ("run-1", 1, 2, '{"n":2}')),
    ("INSERT INTO events VALUES (?, ?, ?, ?)", ("run-1", 2, 1, '{"n":1}')),
    ("INSERT INTO event_cursors VALUES (?, ?, ?)", ("run-1", 1, 2)),
    ("INSERT INTO event_cursors VALUES (?, ?, ?)", ("run-1", 2, 1)),
    ("INSERT INTO event_cursors VALUES (?, ?, ?)", ("run-2", 1, 0)),
    ("INSERT INTO advertised_seqs VALUES (?, ?, ?)", ("run-1", 2, 1)),
    ("INSERT INTO verdicts (run_id, epoch, assignment_id, outcome, tuple_json, final_position, committed_generation) VALUES (?, ?, ?, ?, ?, ?, ?)", ("run-1", 1, "a-1-1", "failed", _tuple("a-1-1", 1, "failed", "child", 2), 2, 8)),
    ("INSERT INTO verdicts (run_id, epoch, assignment_id, outcome, tuple_json, final_position, committed_generation) VALUES (?, ?, ?, ?, ?, ?, ?)", ("run-2", 1, "a-2-1", "aborted", _tuple("a-2-1", 1, "aborted", "cancelled", 0), 0, 7)),
    ("INSERT INTO completion_pending VALUES (?, ?, ?, ?, ?, ?, ?)", ("a-1-2", "run-1", 2, "succeeded", "record", 1, _tuple("a-1-2", 2, "succeeded", "record", 1))),
    ("INSERT INTO command_bindings VALUES (?, ?, ?, ?, ?, ?, ?, ?)", ("c-1", "run-1", 2, "a-1-2", "note", '{"n":1}', 10, '{"ok":true}')),
    ("INSERT INTO command_bindings VALUES (?, ?, ?, ?, ?, ?, ?, ?)", ("c-2", "run-1", 2, "a-1-2", "release", "{}", 11, None)),
    ("INSERT INTO holds VALUES (?, ?, ?, ?, ?)", ("run-1", "history_conflict", "inst-a", '{"seq":3}', 12)),
    ("INSERT INTO stop VALUES (?, ?, ?, ?)", (1, "gen_ahead,watermark_ahead", '{"gen":99}', 13)),
    ("INSERT INTO connection_attempts VALUES (?, ?)", ("inst-a", 3)),
    ("INSERT INTO connection_attempts VALUES (?, ?)", ("inst-b", 1)),
    ("INSERT INTO run_summaries VALUES (?, ?)", ("run-1", "ok")),
    ("INSERT INTO node_disconnects (node, link, cause, at) VALUES (?, ?, ?, ?)", ("node-a", 1, "closed", "2026-01-01T00:00:00Z")),
    ("INSERT INTO node_disconnects (node, link, cause, at) VALUES (?, ?, ?, ?)", ("node-z", 1, "heartbeat_timeout", "2026-01-01T00:00:01Z")),
    ("UPDATE catalogue_meta SET generation = 20 WHERE id = 1", ()),
)


def _catalogue(directory: Path, *, relaxed: bool = False) -> Path:
    path = directory / "catalogue.db"
    path.touch()
    store.create_catalogue(path, CATALOGUE_ID, _relaxed_migrations() if relaxed else V1).close()
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("BEGIN")
    for sql, params in BASE_ROWS:
        conn.execute(sql, params)
    conn.execute("COMMIT")
    conn.close()
    return path


def _snapshot(path: Path) -> dict[str, object]:
    out: dict[str, object] = {}
    for suffix in ("", "-wal", "-shm"):
        member = Path(f"{path}{suffix}")
        out[suffix or "main"] = (member.read_bytes(), member.stat().st_mtime_ns) if member.is_file() else None
    out["listing"] = sorted(os.listdir(path.parent))
    return out


def test_the_consistent_catalogue_passes(tmp_path):
    path = _catalogue(tmp_path)
    before = _snapshot(path)
    result, findings = cons.inspect(path)
    assert findings == []
    assert result.ok and result.reason is None
    assert (result.catalogue_id, result.schema_version, result.generation) == (CATALOGUE_ID, 1, 20)
    assert cons.classify_with_consistency(path).ok
    assert _snapshot(path) == before


def test_an_empty_catalogue_passes(tmp_path):
    path = tmp_path / "catalogue.db"
    path.touch()
    store.create_catalogue(path, CATALOGUE_ID, V1).close()
    assert cons.inspect(path) == (cons.classify_with_consistency(path), [])
    assert cons.classify_with_consistency(path).ok


def test_the_hold_and_stop_causes_are_the_registries():
    assert set(STOP_CAUSES) == {"gen_ahead", "unknown_assignment", "watermark_ahead", "unknown_binding", "catalogue_mismatch"}
    assert len(set(HOLD_CAUSES)) == len(HOLD_CAUSES) == 14
    assert cons.REFUSAL_REASONS == ("catalogue_inconsistent",)


# (relation, fixture id, relaxed schema, statements). Each breaks exactly the relation named.
def _sql(*statements: str) -> tuple[str, ...]:
    return statements


FIXTURES: tuple[tuple[str, str, bool, tuple[str, ...]], ...] = (
    ("schema_tables", "missing_table", False, _sql("DROP TABLE run_summaries")),
    ("types", "event_content_not_json", False, _sql("UPDATE events SET content = '{not json' WHERE seq = 2")),
    ("types", "event_content_not_canonical", False, _sql("UPDATE events SET content = '{\"n\": 1}' WHERE seq = 2")),
    ("types", "tuple_not_json", False, _sql("UPDATE completion_pending SET tuple_json = 'nope'")),
    ("types", "tuple_missing_field", False, _sql("UPDATE verdicts SET tuple_json = '{\"assignment\":\"a-2-1\"}' WHERE run_id = 'run-2'")),
    ("types", "arguments_not_canonical", False, _sql("UPDATE command_bindings SET arguments = '{\"n\": 1}' WHERE command_id = 'c-1'")),
    ("types", "event_content_not_utf8", False, _sql("UPDATE events SET content = CAST(x'7b226e223aff7d' AS TEXT) WHERE seq = 2")),
    ("types", "hold_evidence_not_utf8", False, _sql("UPDATE holds SET evidence = CAST(x'c328' AS TEXT)")),
    ("types", "tuple_not_utf8", False, _sql("UPDATE completion_pending SET tuple_json = CAST(x'7bfe7d' AS TEXT)")),
    ("types", "run_node_not_utf8", False, _sql("UPDATE runs SET node = CAST(x'ed9fbf80' AS TEXT) WHERE run_id = 'run-2'")),
    ("types", "empty_table_missing_a_column", False, _sql("DROP TABLE run_summaries", "CREATE TABLE run_summaries (run_id TEXT)")),
    ("references", "queue_names_missing_job", False, _sql("DELETE FROM jobs WHERE job_id = 'job-3'")),
    ("references", "events_without_assignment", False, _sql("INSERT INTO events VALUES ('run-1', 3, 1, '{}')", "INSERT INTO event_cursors VALUES ('run-1', 3, 1)")),
    ("references", "advertised_seq_without_assignment", False, _sql("INSERT INTO advertised_seqs VALUES ('run-1', 3, 1)")),
    ("references", "binding_on_missing_assignment", False, _sql("UPDATE command_bindings SET assignment_id = 'a-9' WHERE command_id = 'c-1'")),
    ("references", "assignment_of_missing_run", False, _sql("DELETE FROM runs WHERE run_id = 'run-2'", "DELETE FROM run_summaries WHERE run_id = 'run-2'")),
    ("generations", "assignment_above_catalogue", False, _sql("UPDATE assignments SET issue_generation = 99 WHERE assignment_id = 'a-2-1'")),
    ("generations", "hold_above_catalogue", False, _sql("UPDATE holds SET generation = 21")),
    ("generations", "stop_above_catalogue", False, _sql("UPDATE stop SET generation = 21")),
    ("generations", "verdict_above_catalogue", False, _sql("UPDATE verdicts SET committed_generation = 21 WHERE run_id = 'run-2'")),
    ("generations", "run_created_before_its_job", False, _sql("UPDATE runs SET created_generation = 2 WHERE run_id = 'run-1'")),
    ("generations", "assignment_issued_before_its_run", False, _sql("UPDATE runs SET created_generation = 6 WHERE run_id = 'run-2'")),
    ("generations", "hold_older_than_its_run", False, _sql("UPDATE holds SET generation = 3")),
    ("generations", "binding_above_catalogue", False, _sql("UPDATE command_bindings SET bound_generation = 21 WHERE command_id = 'c-2'")),
    ("catalogue_id", "assignment_of_another_catalogue", False, _sql("UPDATE assignments SET catalogue_id = 'cat-9' WHERE assignment_id = 'a-2-1'")),
    ("event_seqs", "gap", False, _sql("DELETE FROM events WHERE run_id = 'run-1' AND epoch = 1 AND seq = 1", "UPDATE event_cursors SET cursor = 1 WHERE run_id = 'run-1' AND epoch = 1")),
    ("event_seqs", "duplicate_seq", True, _sql("INSERT INTO events VALUES ('run-1', 2, 1, '{\"n\":1}')", "UPDATE event_cursors SET cursor = 2 WHERE run_id = 'run-1' AND epoch = 2")),
    ("event_cursors", "cursor_ahead", False, _sql("UPDATE event_cursors SET cursor = 5 WHERE run_id = 'run-1' AND epoch = 2")),
    ("event_cursors", "cursor_behind", False, _sql("UPDATE event_cursors SET cursor = 1 WHERE run_id = 'run-1' AND epoch = 1")),
    ("event_cursors", "cursor_row_missing", False, _sql("DELETE FROM event_cursors WHERE run_id = 'run-1' AND epoch = 2")),
    ("event_cursors", "cursor_without_events", False, _sql("UPDATE event_cursors SET cursor = 1 WHERE run_id = 'run-2'")),
    ("assignment_ids", "duplicate_id", True, _sql("INSERT INTO assignments SELECT assignment_id, run_id, job_id, 2, node, installation, catalogue_id, 6, payload, payload_sha256, delivery FROM assignments WHERE assignment_id = 'a-2-1'")),
    ("assignment_ids", "duplicate_run_epoch", True, _sql("INSERT INTO assignments SELECT 'a-2-x', run_id, job_id, epoch, node, installation, catalogue_id, 6, payload, payload_sha256, delivery FROM assignments WHERE assignment_id = 'a-2-1'")),
    ("epoch_sequence", "epoch_skips", False, _sql("UPDATE assignments SET epoch = 3 WHERE assignment_id = 'a-1-2'", "UPDATE command_bindings SET epoch = 3", "UPDATE completion_pending SET epoch = 3", "UPDATE events SET epoch = 3 WHERE epoch = 2", "UPDATE event_cursors SET epoch = 3 WHERE epoch = 2")),
    ("epoch_sequence", "epochs_start_at_two", False, _sql("UPDATE assignments SET epoch = 2 WHERE assignment_id = 'a-2-1'", "UPDATE verdicts SET epoch = 2 WHERE run_id = 'run-2'", "UPDATE event_cursors SET epoch = 2 WHERE run_id = 'run-2'")),
    ("epoch_after_verdict", "resumed_without_verdict", False, _sql("DELETE FROM verdicts WHERE run_id = 'run-1' AND epoch = 1")),
    ("epoch_after_verdict", "resumed_after_succeeded", False, _sql("UPDATE verdicts SET outcome = 'succeeded', tuple_json = '" + _tuple("a-1-1", 1, "succeeded", "child", 2) + "' WHERE run_id = 'run-1' AND epoch = 1")),
    ("epoch_after_verdict", "issued_before_the_verdict", False, _sql("UPDATE verdicts SET committed_generation = 9 WHERE run_id = 'run-1' AND epoch = 1")),
    ("payload_digests", "assignment_payload_changed", False, _sql("UPDATE assignments SET payload = x'00' WHERE assignment_id = 'a-1-1'")),
    ("payload_digests", "job_payload_changed", False, _sql("UPDATE jobs SET payload = x'00' WHERE job_id = 'job-3'")),
    ("payload_digests", "digest_changed", False, _sql("UPDATE assignments SET payload_sha256 = 'abc' WHERE assignment_id = 'a-2-1'")),
    ("completion_pending_tuple", "another_assignment", False, _sql("UPDATE completion_pending SET tuple_json = '" + _tuple("a-9", 2, "succeeded", "record", 1) + "'")),
    ("completion_pending_tuple", "invalid_form", False, _sql("UPDATE completion_pending SET evidence = 'bogus', tuple_json = '" + _tuple("a-1-2", 2, "succeeded", "bogus", 1) + "'")),
    ("completion_pending_tuple", "null_evidence", False, _sql("UPDATE completion_pending SET evidence = NULL, tuple_json = '" + _tuple("a-1-2", 2, "succeeded", None, 1) + "'")),
    ("completion_pending_tuple", "columns_differ_from_tuple", False, _sql("UPDATE completion_pending SET outcome = 'failed'")),
    ("completion_pending_tuple", "final_below_committed", False, _sql("UPDATE completion_pending SET final_position = 0, tuple_json = '" + _tuple("a-1-2", 2, "succeeded", "record", 0) + "'")),
    ("completion_pending_tuple", "never_started_with_events", False, _sql("UPDATE completion_pending SET outcome = 'aborted', evidence = 'cancelled', final_position = 0, tuple_json = '" + _tuple("a-1-2", 2, "aborted", "cancelled", 0) + "'")),
    ("completion_pending_tuple", "of_another_run_and_epoch", False, _sql("UPDATE completion_pending SET epoch = 1")),
    ("verdict_tuple", "another_assignment", False, _sql("UPDATE verdicts SET tuple_json = '" + _tuple("a-9", 1, "failed", "child", 2) + "' WHERE run_id = 'run-1'")),
    ("verdict_tuple", "invalid_form", False, _sql("UPDATE verdicts SET tuple_json = '" + _tuple("a-2-1", 1, "aborted", "cancelled", 1) + "', final_position = 1 WHERE run_id = 'run-2'")),
    ("verdict_tuple", "outcome_differs_from_tuple", False, _sql("UPDATE verdicts SET outcome = 'aborted' WHERE run_id = 'run-1'")),
    ("verdict_tuple", "assignment_of_another_epoch", False, _sql("UPDATE verdicts SET assignment_id = 'a-1-2' WHERE run_id = 'run-1'")),
    ("verdict_tuple", "differs_from_pending_tuple", False, _sql("INSERT INTO verdicts (run_id, epoch, assignment_id, outcome, tuple_json, final_position, committed_generation) VALUES ('run-1', 2, 'a-1-2', 'failed', '" + _tuple("a-1-2", 2, "failed", "child", 1) + "', 1, 15)")),
    ("verdict_tuple", "deeply_nested_evidence", False, _sql("UPDATE completion_pending SET tuple_json = '" + DEEP_TUPLE + "'", "INSERT INTO verdicts (run_id, epoch, assignment_id, outcome, tuple_json, final_position, committed_generation) VALUES ('run-1', 2, 'a-1-2', 'succeeded', '" + DEEP_TUPLE + "', 1, 15)")),
    ("verdict_tuple", "committed_before_issue", False, _sql("UPDATE verdicts SET committed_generation = 5 WHERE run_id = 'run-2'")),
    ("verdict_history_final", "history_short_of_final", False, _sql("DELETE FROM events WHERE run_id = 'run-1' AND epoch = 1 AND seq = 2", "UPDATE event_cursors SET cursor = 1 WHERE run_id = 'run-1' AND epoch = 1")),
    ("verdict_history_final", "event_above_final", False, _sql("INSERT INTO events VALUES ('run-1', 1, 3, '{}')", "UPDATE event_cursors SET cursor = 3 WHERE run_id = 'run-1' AND epoch = 1")),
    ("verdict_history_final", "never_started_with_events", False, _sql("INSERT INTO events VALUES ('run-2', 1, 1, '{}')", "UPDATE event_cursors SET cursor = 1 WHERE run_id = 'run-2'")),
    ("bindings", "binding_of_another_run", False, _sql("UPDATE command_bindings SET run_id = 'run-2' WHERE command_id = 'c-1'")),
    ("bindings", "binding_of_another_epoch", False, _sql("UPDATE command_bindings SET epoch = 1 WHERE command_id = 'c-2'")),
    ("bindings", "bound_with_its_assignment", False, _sql("UPDATE command_bindings SET bound_generation = 9 WHERE command_id = 'c-2'")),
    ("bindings", "empty_kind", False, _sql("UPDATE command_bindings SET kind = '' WHERE command_id = 'c-2'")),
    ("bindings", "empty_answer", False, _sql("UPDATE command_bindings SET answer = '' WHERE command_id = 'c-2'")),
    ("pins", "run_moved_to_another_node", False, _sql("UPDATE runs SET node = 'node-b', installation = 'inst-b' WHERE run_id = 'run-1'")),
    ("pins", "pin_half_set", False, _sql("UPDATE runs SET installation = NULL WHERE run_id = 'run-2'")),
    ("pins", "assignment_off_the_pin", False, _sql("UPDATE assignments SET node = 'node-b', installation = 'inst-b' WHERE assignment_id = 'a-1-2'")),
    ("pins", "job_requested_another_node", False, _sql("UPDATE jobs SET node = 'node-b' WHERE job_id = 'job-1'")),
    ("registrations", "one_identity_two_names", True, _sql("INSERT INTO nodes (name, installation, registered_generation) VALUES ('node-c', 'inst-a', 3)")),
    ("registrations", "assignment_on_unregistered_node", False, _sql("UPDATE assignments SET node = 'node-z' WHERE assignment_id = 'a-2-1'")),
    ("registrations", "assignment_installation_not_registered_one", False, _sql("UPDATE assignments SET installation = 'inst-x' WHERE assignment_id = 'a-2-1'")),
    ("registrations", "issued_before_registration", False, _sql("UPDATE nodes SET registered_generation = 6 WHERE name = 'node-b'")),
    ("registrations", "attempt_of_unregistered_installation", False, _sql("INSERT INTO connection_attempts VALUES ('inst-z', 1)")),
    ("registrations", "hold_names_unregistered_installation", False, _sql("UPDATE holds SET installation = 'inst-z'")),
    ("owners", "second_job_names_the_run", False, _sql("INSERT INTO jobs VALUES ('job-9', x'7b7d', '" + hashlib.sha256(b"{}").hexdigest() + "', NULL, 'run-1', 3)")),
    ("owners", "assignment_of_a_non_owner_job", False, _sql("UPDATE assignments SET job_id = 'job-2' WHERE assignment_id = 'a-1-2'")),
    ("owners", "assignments_without_an_owner", False, _sql("UPDATE runs SET owner_job = NULL WHERE run_id = 'run-1'")),
    ("owners", "owner_names_another_run", False, _sql("UPDATE runs SET owner_job = 'job-3' WHERE run_id = 'run-2'")),
    ("stop_cause", "unknown_cause", False, _sql("UPDATE stop SET cause = 'bogus'")),
    ("stop_cause", "repeated_cause", False, _sql("UPDATE stop SET cause = 'gen_ahead,gen_ahead'")),
    ("stop_cause", "no_evidence", False, _sql("UPDATE stop SET evidence = ''")),
    ("stop_cause", "a_hold_cause_as_stop", False, _sql("UPDATE stop SET cause = 'history_conflict'")),
    ("hold_cause", "unknown_cause", False, _sql("UPDATE holds SET cause = 'bogus'")),
    ("hold_cause", "no_evidence", False, _sql("UPDATE holds SET evidence = ''")),
    ("held_run_frozen", "verdict_after_the_hold", False, _sql("INSERT INTO verdicts (run_id, epoch, assignment_id, outcome, tuple_json, final_position, committed_generation) VALUES ('run-1', 2, 'a-1-2', 'succeeded', '" + _tuple("a-1-2", 2, "succeeded", "record", 1) + "', 1, 13)")),
    ("held_run_frozen", "verdict_at_the_hold_generation", False, _sql("INSERT INTO verdicts (run_id, epoch, assignment_id, outcome, tuple_json, final_position, committed_generation) VALUES ('run-1', 2, 'a-1-2', 'succeeded', '" + _tuple("a-1-2", 2, "succeeded", "record", 1) + "', 1, 12)")),
    ("held_run_frozen", "assignment_at_the_hold_generation", False, _sql("UPDATE holds SET generation = 9")),
    ("held_run_frozen", "earlier_verdict_under_a_second_older_hold", False, _sql("INSERT INTO holds VALUES ('run-1', 'launch_ambiguous', NULL, '{}', 6)")),
    ("held_run_frozen", "binding_at_the_hold_generation", False, _sql("UPDATE command_bindings SET bound_generation = 12 WHERE command_id = 'c-2'")),
    ("stopped_catalogue_frozen", "binding_at_the_stop_generation", False, _sql("UPDATE command_bindings SET bound_generation = 13 WHERE command_id = 'c-2'")),
    ("stopped_catalogue_frozen", "assignment_at_the_stop_generation", False, _sql("UPDATE stop SET generation = 9")),
    ("stopped_catalogue_frozen", "verdict_after_the_stop", False, _sql("UPDATE stop SET generation = 7", "UPDATE holds SET generation = 10")),
    ("stopped_catalogue_frozen", "node_registered_after_the_stop", False, _sql("INSERT INTO nodes (name, installation, registered_generation) VALUES ('node-c', 'inst-c', 14)")),
    ("stopped_catalogue_frozen", "ownerless_run_without_a_hold", False, _sql("INSERT INTO runs (run_id, owner_job, node, installation, created_generation) VALUES ('run-9', NULL, NULL, NULL, 14)")),
    ("stopped_catalogue_frozen", "ownerless_run_held_only_later", False, _sql("INSERT INTO runs (run_id, owner_job, node, installation, created_generation) VALUES ('run-9', NULL, NULL, NULL, 14)", "INSERT INTO holds VALUES ('run-9', 'unknown_run', NULL, '{}', 15)")),
    ("stopped_catalogue_frozen", "pinned_run_beside_its_hold", False, _sql("INSERT INTO runs (run_id, owner_job, node, installation, created_generation) VALUES ('run-9', NULL, 'node-a', 'inst-a', 14)", "INSERT INTO holds VALUES ('run-9', 'unknown_run', NULL, '{}', 14)")),
    ("stopped_catalogue_frozen", "job_submitted_after_the_stop", False, _sql("INSERT INTO jobs VALUES ('job-9', x'7b7d', '" + hashlib.sha256(b"{}").hexdigest() + "', NULL, 'run-9', 15)")),
    ("hold_cause", "a_stop_cause_as_hold", False, _sql("UPDATE holds SET cause = 'gen_ahead'")),
)


def test_every_relation_has_a_failing_fixture():
    assert len(set(cons.RELATIONS)) == len(cons.RELATIONS) >= 10
    assert {relation for relation, *_ in FIXTURES} == set(cons.RELATIONS)
    names = [(relation, name) for relation, name, *_ in FIXTURES]
    assert len(set(names)) == len(names)


def _break(path: Path, statements: tuple[str, ...], stack: contextlib.ExitStack, *, keep_wal: bool) -> None:
    conn = sqlite3.connect(path, isolation_level=None)
    if keep_wal:
        conn.execute("PRAGMA wal_autocheckpoint = 0")
        stack.callback(conn.close)
    conn.execute("BEGIN")
    for statement in statements:
        conn.execute(statement)
    conn.execute("COMMIT")
    if not keep_wal:
        conn.close()


@pytest.mark.parametrize("keep_wal", [False, True], ids=["closed", "damage_in_wal"])
@pytest.mark.parametrize(("relation", "name", "relaxed", "statements"), FIXTURES, ids=[f"{r}-{n}" for r, n, *_ in FIXTURES])
def test_start_refuses_inconsistent_catalogue(tmp_path, relation, name, relaxed, statements, keep_wal):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    directory = tmp_path / "cat"
    directory.mkdir()
    with contextlib.ExitStack() as stack:
        path = _catalogue(directory, relaxed=relaxed)
        _break(path, statements, stack, keep_wal=keep_wal)
        if keep_wal:
            assert Path(f"{path}-wal").stat().st_size > 0
        before = _snapshot(path)
        result, findings = cons.inspect(path, scratch_dir=scratch)
        assert result.reason == "catalogue_inconsistent", result
        assert relation in {finding.relation for finding in findings}, [str(f) for f in findings]
        assert re.search(r"[a-z_]+: ", result.detail), result.detail
        assert (result.catalogue_id, result.schema_version) == (CATALOGUE_ID, 1)
        assert cons.classify_with_consistency(path, scratch_dir=scratch).reason == "catalogue_inconsistent"
        assert _snapshot(path) == before
        assert os.listdir(scratch) == []


def test_an_earlier_row_wins_over_the_consistency_check(tmp_path):
    """A corrupt file is ``catalogue_corrupt`` and a missing one ``catalogue_missing``, never inconsistent."""
    assert cons.classify_with_consistency(tmp_path / "absent.db").reason == "catalogue_missing"
    garbage = tmp_path / "catalogue.db"
    garbage.write_bytes(b"not a database" * 100)
    assert cons.classify_with_consistency(garbage).reason == "catalogue_corrupt"


def test_the_check_reads_text_itself_and_restores_the_connection(tmp_path):
    path = _catalogue(tmp_path)
    _break(path, ("UPDATE events SET content = CAST(x'ff' AS TEXT) WHERE seq = 2",), contextlib.ExitStack(), keep_wal=False)
    conn = sqlite3.connect(path)
    try:
        findings = cons.check_consistency(conn)
        assert conn.text_factory is str
    finally:
        conn.close()
    assert [f.relation for f in findings] == ["types"]
    assert "not valid UTF-8" in findings[0].detail


def test_the_summary_names_the_first_findings_and_counts_the_rest():
    findings = [cons.Finding("types", f"x{i}") for i in range(5)]
    assert cons.summarise(findings) == "types: x0; types: x1; types: x2 (and 2 more)"
    assert cons.summarise(findings[:2]) == "types: x0; types: x1"
