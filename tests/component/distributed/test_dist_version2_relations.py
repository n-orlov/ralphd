"""A.4 on the start path: every relation, broken alone in a whole catalogue file, refuses the start.

The version 2 files are those of ``test_dist_schema2``. The version 1 files are those of
``test_dist_catalogue_consistency`` that break one relation and no other, and files made here for the
relations that none of those breaks alone. The check must find the named relation only; then the
controller's own start judges the file: it refuses ``catalogue_inconsistent`` for the relation, opens
no listener and no socket, and leaves the catalogue, its ``-wal`` and its ``-shm`` as they were.
"""

from __future__ import annotations

import contextlib
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import start
from ralphd.dist.protocol import codec
from ralphd.dist.store import consistency, relations2
from tests.component.distributed import test_dist_admin as admin_tests
from tests.component.distributed import test_dist_catalogue_consistency as version1
from tests.component.distributed import test_dist_schema2 as version2
from tests.component.distributed import journalled

pytestmark = pytest.mark.component

short = admin_tests.short  # the fixture: a directory whose socket paths fit in an address

# version 2 lets no writer give a binding a principal that does not fit its legacy flag, so these two
# files are made by the migration without that check
FLAGGED: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("legacy_ids", "a_legacy_binding_with_a_principal", (
        "UPDATE command_bindings SET principal = 'local', principal_name = 'local' WHERE command_id = 'c-legacy'",)),
    ("legacy_ids", "a_binding_without_its_principals_name", (
        "UPDATE command_bindings SET principal_name = NULL WHERE command_id = 'c-answered'",)),
)
VERSION_2 = (*((*fixture, False) for fixture in version2.FIXTURES), *((*fixture, True) for fixture in FLAGGED))


# the version 1 files of ``test_dist_catalogue_consistency`` that break their relation and no other
ALONE_IN_VERSION_1 = {
    "schema_tables": "missing_table",
    "types": "event_content_not_json",
    "references": "queue_names_missing_job",
    "generations": "assignment_issued_before_its_run",
    "catalogue_id": "assignment_of_another_catalogue",
    "event_cursors": "cursor_ahead",
    "epoch_after_verdict": "resumed_without_verdict",
    "payload_digests": "assignment_payload_changed",
    "completion_pending_tuple": "another_assignment",
    "verdict_tuple": "another_assignment",
    "verdict_history_final": "history_short_of_final",
    "bindings": "binding_of_another_run",
    "pins": "run_moved_to_another_node",
    "registrations": "attempt_of_unregistered_installation",
    "owners": "second_job_names_the_run",
    "stop_cause": "unknown_cause",
    "hold_cause": "unknown_cause",
    "held_run_frozen": "binding_at_the_hold_generation",
    "stopped_catalogue_frozen": "node_registered_after_the_stop",
}


def _without_keys(*tables: str) -> tuple[str, ...]:
    """Rebuild the tables with the same rows and columns and without the keys the schema gives them."""
    return tuple(
        statement for table in tables for statement in (
            f"CREATE TABLE loose AS SELECT * FROM {table}", f"DROP TABLE {table}", f"ALTER TABLE loose RENAME TO {table}",
        )
    )


# the relations that every file there breaks together with another one: here each is broken alone
MADE_FOR_VERSION_1: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("event_seqs", "a_seq_skipped", ("UPDATE events SET seq = 3 WHERE run_id = 'run-1' AND epoch = 1 AND seq = 2",)),
    ("event_seqs", "a_seq_twice", (
        *_without_keys("events"),
        "UPDATE events SET seq = 1 WHERE run_id = 'run-1' AND epoch = 1 AND seq = 2",
    )),
    ("assignment_ids", "one_id_for_two_runs", (
        *_without_keys("assignments", "command_bindings", "completion_pending", "verdicts"),
        "INSERT INTO runs (run_id, owner_job, node, installation, created_generation) VALUES ('run-3', 'job-3', 'node-b', 'inst-b', 4)",
        ("INSERT INTO assignments SELECT assignment_id, 'run-3', 'job-3', 1, node, installation, catalogue_id, 6,"
         " payload, payload_sha256, delivery FROM assignments WHERE assignment_id = 'a-2-1'"),
    )),
    ("epoch_sequence", "an_epoch_skipped", (
        "UPDATE assignments SET epoch = 3 WHERE assignment_id = 'a-1-2'",
        *(f"UPDATE {table} SET epoch = 3 WHERE run_id = 'run-1' AND epoch = 2"
          for table in ("command_bindings", "events", "event_cursors", "advertised_seqs")),
        f"UPDATE completion_pending SET epoch = 3, tuple_json = '{version1._tuple('a-1-2', 3, 'succeeded', 'record', 1)}'",
    )),
    ("epoch_sequence", "the_first_epoch_is_two", (
        "UPDATE assignments SET epoch = 2 WHERE assignment_id = 'a-2-1'",
        "UPDATE event_cursors SET epoch = 2 WHERE run_id = 'run-2'",
        (f"UPDATE verdicts SET epoch = 2, tuple_json = '{version1._tuple('a-2-1', 2, 'aborted', 'cancelled', 0)}'"
         " WHERE run_id = 'run-2'"),
    )),
)
VERSION_1 = (
    *((relation, name, statements) for relation, name, _, statements in version1.FIXTURES
      if ALONE_IN_VERSION_1.get(relation) == name),
    *MADE_FOR_VERSION_1,
)


def _files(catalogue: Path) -> dict[str, object]:
    found = version1._snapshot(catalogue)
    del found["listing"]  # the start's lock file is new
    return found


def _assert_refused(directory: Path, catalogue: Path, relation: str, capsys) -> None:
    config = directory / "controller.json"
    socket = directory / "admin.sock"
    config.write_bytes(codec.canonical_dumps({
        "listen_host": "127.0.0.1", "listen_port": 0, "catalogue": str(catalogue), **journalled.directories(str(catalogue)),
        "admin_socket": str(socket), "heartbeat_interval": 5, "heartbeat_deadline": 15,
        "auth": "none", "node_auth": "none",
    }))
    served: list[str] = []

    async def serve(controller, loaded, ledger) -> None:
        served.append("controller")

    before = _files(catalogue)
    assert start.main([str(config)], serve=serve) == start.EXIT_REFUSED
    said = capsys.readouterr().err
    # a catalogue with neither journal nor mark is refused by P.3's row 3, with the check's reason underneath
    assert said.startswith("controller: mark_missing: "), said
    assert "(catalogue_inconsistent: " in said and f"{relation}: " in said, said
    assert served == [] and not socket.exists()
    assert _files(catalogue) == before


@pytest.mark.parametrize(
    ("relation", "statements", "flagged"),
    [pytest.param(relation, statements, flagged, id=f"{relation}-{name}")
     for relation, name, statements, flagged in VERSION_2],
)
def test_the_start_refuses_a_version_2_catalogue_broken_in_one_relation(relation, statements, flagged, short, capsys):
    migrations = version2._relaxed() if flagged else version2.store.MIGRATIONS[:2]
    catalogue = version2._version_2(short, *statements, migrations=migrations)
    findings = consistency.inspect(catalogue)[1]
    assert {finding.relation for finding in findings} == {relation}, [str(finding) for finding in findings]
    _assert_refused(short, catalogue, relation, capsys)


def test_the_version_2_catalogue_no_relation_of_which_is_broken_is_only_undrained(short, capsys):
    version2._version_2(short)
    config = short / "controller.json"
    config.write_bytes(codec.canonical_dumps({
        "listen_host": "127.0.0.1", "listen_port": 0, "catalogue": str(short / "catalogue.db"), **journalled.directories(str(short / "catalogue.db")),
        "admin_socket": str(short / "admin.sock"), "heartbeat_interval": 5, "heartbeat_deadline": 15,
        "auth": "none", "node_auth": "none",
    }))
    served: list[str] = []

    async def serve(controller, loaded, ledger) -> None:
        served.append("controller")

    # it passes the checks, so row 3 of P.3 has one thing to say of it: its runs are to be drained on b1
    assert start.main([str(config)], serve=serve) == start.EXIT_REFUSED
    said = capsys.readouterr().err
    assert said.startswith("controller: upgrade_needs_drain: ") and "catalogue_inconsistent" not in said, said
    assert served == []


@pytest.mark.parametrize(
    ("relation", "statements"),
    [pytest.param(relation, statements, id=f"{relation}-{name}") for relation, name, statements in VERSION_1],
)
def test_the_start_refuses_a_version_1_catalogue_broken_in_one_relation(relation, statements, short, capsys):
    catalogue = version1._catalogue(short)
    with contextlib.ExitStack() as stack:
        version1._break(catalogue, statements, stack, keep_wal=False)
    found, findings = consistency.inspect(catalogue)
    assert {finding.relation for finding in findings} == {relation}, [str(finding) for finding in findings]
    assert found.schema_version == 1
    _assert_refused(short, catalogue, relation, capsys)
    assert consistency.classify_with_consistency(catalogue).schema_version == 1


def test_every_relation_of_both_versions_is_broken_on_the_start_path():
    assert {relation for relation, *_ in VERSION_2} == set(relations2.RELATIONS)
    assert {relation for relation, *_ in VERSION_1} == set(consistency.RELATIONS)
    named = {name for _, name, _, _ in VERSION_2}
    assert {"pending_with_a_final_answer", "final_with_no_answer_there"} <= named
