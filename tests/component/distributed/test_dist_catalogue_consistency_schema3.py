"""The start consistency check of schema 3 (B.4): a catalogue for each relation it changes or adds.

The consistent catalogue is b1's of `test_dist_schema2`, migrated by migration 3 and filled with the new
forms: a name with a removed and a current installation, verdicts without a tuple and of the uncertain
form, holds with what may be written under them, a run that was aborted while queued, a run whose hold
was resolved, outages, intents, restrictions and an orphan. Each fixture damages it with SQL.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from ralphd.dist.protocol import codec
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import consistency as cons
from ralphd.dist.store import relations3
from ralphd.testing.distfake import manifests
from tests.component.distributed import test_dist_catalogue_consistency as version1
from tests.component.distributed import test_dist_schema2 as version2

pytestmark = pytest.mark.component

ABORTED = '{"answer":"aborted","result":null}'
ALREADY_EXITED = '{"answer":"already_exited","result":null}'
PREPARED = ("outage_cover", "settled_intent", "restricted_run")


def _tuple(assignment: str, outcome: str, evidence: str, final: int) -> str:
    value = {"assignment": assignment, "epoch": 1, "outcome": outcome, "evidence": evidence, "final": final}
    return codec.canonical_dumps(value).decode()


def _q(value: object) -> str:
    return "NULL" if value is None else f"'{value}'" if isinstance(value, str) else str(value)


def _insert(table: str, columns: str, *values: object) -> str:
    return f"INSERT INTO {table} ({columns}) VALUES ({', '.join(map(_q, values))})"


def _job(job: str, run: str, node: str | None, generation: int) -> str:
    return (
        "INSERT INTO jobs (job_id, payload, payload_sha256, node, run_id, submitted_generation)"
        f" VALUES ('{job}', x'7b7d', '{version2.EMPTY_DIGEST}', {_q(node)}, '{run}', {generation})"
    )


def _run(run: str, job: str | None, node: str | None, installation: str | None, created: int,
         ended: int | None = None) -> str:
    return _insert(
        "runs", "run_id, owner_job, node, installation, created_generation, ended, ended_generation",
        run, job, node, installation, created, None if ended is None else "aborted", ended,
    )


def _assignment(assignment: str, run: str, job: str, node: str, installation: str) -> str:
    return (
        "INSERT INTO assignments (assignment_id, run_id, job_id, epoch, node, installation, catalogue_id,"
        " issue_generation, payload, payload_sha256, delivery) VALUES"
        f" ('{assignment}', '{run}', '{job}', 1, '{node}', '{installation}', '{manifests.CATALOGUE}', 2,"
        f" x'7b7d', '{version2.EMPTY_DIGEST}', 'accepted')"
    )


def _verdict(run: str, assignment: str, outcome: str, tuple_json: str | None, final: int | None,
             generation: int, cause: str | None) -> str:
    return _insert(
        "verdicts",
        "run_id, epoch, assignment_id, outcome, tuple_json, final_position, committed_generation, cause",
        run, 1, assignment, outcome, tuple_json, final, generation, cause,
    )


def _command(command: str, run: str, assignment: str | None, kind: str, answer: str | None, generation: int,
             audit: int) -> tuple[str, ...]:
    """A command of `local`: its binding, its request binding and its audit row."""
    epoch = None if assignment is None else 1
    return (
        _insert(
            "command_bindings",
            "command_id, run_id, epoch, assignment_id, kind, arguments, bound_generation, answer, principal,"
            " principal_name, legacy",
            command, run, epoch, assignment, kind, "{}", generation, answer, "local", "local", 0,
        ),
        _insert(
            "request_bindings", "request_id, principal, action, target, digest, state, bound_generation",
            command, "local", kind, run, version2.EMPTY_DIGEST, "pending" if answer is None else "final",
            generation,
        ),
        version2._audit(audit, "local", kind, run, command),
    )


def _answered(command: str, answer: str | None) -> tuple[str, ...]:
    """`command` with another answer, its request binding in the state that goes with it."""
    state = "pending" if answer is None else "final"
    return (
        f"UPDATE command_bindings SET answer = {_q(answer)} WHERE command_id = '{command}'",
        f"UPDATE request_bindings SET state = '{state}' WHERE request_id = '{command}'",
    )


def _own_aborted(evidence: str) -> str:
    """run-2's verdict as the holder's own `aborted`, of an engine that ran."""
    return f"UPDATE verdicts SET tuple_json = '{_tuple('a-2', 'aborted', evidence, 0)}' WHERE run_id = 'run-2'"


def _intent(command: str, run: str, assignment: str | None, disposition: str | None,
            outcome: str | None = None) -> str:
    return _insert(
        "intents", "command_id, run_id, assignment_id, epoch, disposition, outcome",
        command, run, assignment, None if assignment is None else 1, disposition, outcome,
    )


def _hold(run: str, cause: str, installation: str | None, generation: int) -> str:
    return _insert("holds", "run_id, cause, installation, evidence, generation", run, cause, installation, "{}", generation)


def _resolution(run: str, cause: str, generation: int) -> str:
    return _insert("hold_resolutions", "run_id, cause, evidence, generation", run, cause, "{}", generation)


def _restriction(run: str, epoch: int, cleared: int | None) -> str:
    return _insert(
        "restrictions", "run_id, epoch, installation, opened, seen, cleared, cleared_by",
        run, epoch, "inst-b", 3, 3, cleared, None if cleared is None else "finished",
    )


def _covers(outage: int, run: str, epoch: int = 1) -> str:
    return _insert("outage_epochs", "outage_id, run_id, epoch, expiry", outage, run, epoch, 200)


def _key(key: str, node: str, installation: str) -> str:
    return _insert(
        "node_keys", "key_id, node, public_key, current, created_generation, installation",
        key, node, "p" * 64, 1, 6, installation,
    )


NODE = "name, installation, registered_generation, removed_generation"
ROWS: tuple[str, ...] = (
    # one name, a removed installation and the current one; the old one's run is found by installation
    _insert("nodes", NODE, "node-c", "inst-old", 1, 9),
    _insert("nodes", NODE, "node-c", "inst-new", 10, None),
    _key("k-old", "node-c", "inst-old"),
    _key("k-new", "node-c", "inst-new"),
    _job("job-o", "run-o", "node-c", 1),
    _run("run-o", "job-o", "node-c", "inst-old", 1),
    _assignment("a-o", "run-o", "job-o", "node-c", "inst-old"),
    # a verdict without a tuple, its final position not yet known
    _verdict("run-o", "a-o", "failed", None, None, 8, "node_lost"),
    "INSERT INTO events (run_id, epoch, seq, content) VALUES ('run-o', 1, 1, '{}')",
    "INSERT INTO event_cursors (run_id, epoch, cursor) VALUES ('run-o', 1, 1)",
    # the uncertain form, pending and as the verdict, beside a history that goes further than its final
    _job("job-u", "run-u", None, 1),
    _run("run-u", "job-u", "node-a", "inst-a", 1),
    _assignment("a-u", "run-u", "job-u", "node-a", "inst-a"),
    "INSERT INTO events (run_id, epoch, seq, content) VALUES ('run-u', 1, 1, '{}'), ('run-u', 1, 2, '{}')",
    "INSERT INTO event_cursors (run_id, epoch, cursor) VALUES ('run-u', 1, 2)",
    _insert(
        "completion_pending", "assignment_id, run_id, epoch, outcome, evidence, final_position, tuple_json",
        "a-u", "run-u", 1, "failed", "uncertain", 1, _tuple("a-u", "failed", "uncertain", 1),
    ),
    _verdict("run-u", "a-u", "failed", _tuple("a-u", "failed", "uncertain", 1), 1, 8, "indeterminate"),
    # run-1: live, held, and aborted under the hold
    _hold("run-1", "unexplained_lock", "inst-b", 10),
    *_command("ab-1", "run-1", "a-1", "abort", None, 11, 10),
    _intent("ab-1", "run-1", "a-1", None),
    # run-2: the abort was honoured, its verdict committed under a hold
    _hold("run-2", "history_conflict", "inst-a", 10),
    *_command("ab-2", "run-2", "a-2", "abort", ABORTED, 6, 11),
    _intent("ab-2", "run-2", "a-2", "honoured"),
    _verdict("run-2", "a-2", "aborted", _tuple("a-2", "aborted", "cancelled", 0), 0, 12, None),
    # run-3: its machine was lost under a hold
    _hold("run-3", "history_conflict", "inst-a", 10),
    _verdict("run-3", "a-3", "failed", None, None, 11, "node_lost"),
    # aborted while queued
    _job("job-q", "run-q", None, 4),
    _run("run-q", "job-q", None, None, 4, ended=13),
    *_command("ab-q", "run-q", None, "abort", ABORTED, 13, 12),
    _intent("ab-q", "run-q", None, "honoured"),
    # an id that a hold made, resolved, and submitted afterwards
    _run("run-h", "job-h", None, None, 7),
    _job("job-h", "run-h", None, 14),
    "INSERT INTO queue (job_id, node) VALUES ('job-h', NULL)",
    _resolution("run-h", "unknown_run", 13),
    _insert("outages", "outage_id, installation, started, expiry, ended", 1, "inst-a", 100, 200, None),
    _covers(1, "run-1"),
    _insert("outages", "outage_id, installation, started, expiry, ended", 2, "inst-old", 50, 200, 70),
    # ended, and it still covers an epoch that is live
    _insert("outages", "outage_id, installation, started, expiry, ended", 3, "inst-a", 20, 120, 40),
    _covers(3, "run-1"),
    _restriction("run-2", 1, None),
    _restriction("run-3", 1, 5),
    _insert(
        "orphans", "installation, assignment_id, run_id, epoch, found", "inst-b", "a-gone", "run-none", 1, 7,
    ),
)


def _catalogue(directory: Path, *statements: str) -> Path:
    path = version2._version_2(directory)
    version2._migrate(path, store.MIGRATIONS)
    conn = sqlite3.connect(path, isolation_level=None)
    for statement in ROWS:
        conn.execute(statement)
    if statements:  # a fixture damages what no writer may: the triggers are not the check's subject
        for trigger in ("audit_log_no_update", "audit_log_no_delete"):
            conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
    for statement in statements:
        assert conn.execute(statement).rowcount != 0, statement
    conn.close()
    return path


def _inspect(path: Path):
    return cons.inspect(path, migrations=store.MIGRATIONS)


@pytest.fixture
def all_on(monkeypatch) -> None:
    """Every relation checked, as once each writer's package has switched its own on."""
    for name in PREPARED:
        monkeypatch.setitem(relations3.TABLE, name, relations3.TABLE[name]._replace(on=True))


# (the relations it breaks, fixture id, statements on the consistent catalogue)
FIXTURES: tuple[tuple[tuple[str, ...], str, tuple[str, ...]], ...] = (
    (("schema_tables",), "a_new_table_is_missing", ("DROP TABLE hold_resolutions",)),
    (("types",), "bad_text_in_a_new_table", ("UPDATE orphans SET stop_reason = CAST(x'ff' AS TEXT)",)),
    (("types",), "a_time_out_of_range", ("UPDATE outages SET expiry = 9007199254740992 WHERE outage_id = 1",)),
    (("types",), "a_new_table_lacks_a_column", ("DROP TABLE orphans", "CREATE TABLE orphans (installation TEXT)")),
    (("references",), "a_covered_epoch_without_assignment", (_covers(2, "run-2", epoch=2),)),
    (("references",), "a_restricted_epoch_without_assignment", (_restriction("run-2", 2, 4),)),
    (("references",), "a_binding_on_a_missing_assignment", (
        "UPDATE command_bindings SET assignment_id = 'a-9' WHERE command_id = 'c-asked'",)),
    (("generations",), "a_run_ended_above_the_catalogue", (
        "UPDATE runs SET ended_generation = 21 WHERE run_id = 'run-q'",
        "UPDATE command_bindings SET bound_generation = 21 WHERE command_id = 'ab-q'")),
    (("generations",), "a_run_ended_before_it_was_made", (
        "UPDATE runs SET created_generation = 14 WHERE run_id = 'run-q'",)),
    (("generations",), "removed_above_the_catalogue", (
        "UPDATE nodes SET removed_generation = 21 WHERE installation = 'inst-old'",)),
    (("generations",), "removed_before_it_was_registered", (
        "UPDATE nodes SET removed_generation = 5 WHERE installation = 'inst-new'",)),
    (("generations",), "resolved_above_the_catalogue", ("UPDATE hold_resolutions SET generation = 21",)),
    (("generations",), "older_than_its_job_without_a_resolved_hold", ("DELETE FROM hold_resolutions",)),
    (("bindings",), "an_intent_of_another_assignment", (
        "UPDATE intents SET assignment_id = 'a-u' WHERE command_id = 'ab-1'",)),
    (("bindings",), "an_intent_of_a_note", (_intent("c-asked", "run-1", "a-1", None),)),
    (("queued_abort",), "an_ended_run_without_an_abort", (
        _job("job-z", "run-z", None, 4), _run("run-z", "job-z", None, None, 4, ended=13))),
    (("queued_abort",), "no_assignment_and_the_run_did_not_end", (
        "UPDATE runs SET ended = NULL, ended_generation = NULL WHERE run_id = 'run-q'",)),
    (("queued_abort",), "ended_in_another_generation", (
        "UPDATE runs SET ended_generation = 14 WHERE run_id = 'run-q'",)),
    (("queued_abort",), "no_intent", ("DELETE FROM intents WHERE command_id = 'ab-q'",)),
    (("queued_abort",), "the_job_is_still_queued", ("INSERT INTO queue (job_id, node) VALUES ('job-q', NULL)",)),
    (("queued_abort",), "two_aborts", _command("ab-q2", "run-q", None, "abort", ABORTED, 13, 13)),
    (("completion_pending_tuple",), "uncertain_and_succeeded", (
        _insert(
            "completion_pending", "assignment_id, run_id, epoch, outcome, evidence, final_position, tuple_json",
            "a-1", "run-1", 1, "succeeded", "uncertain", 0, _tuple("a-1", "succeeded", "uncertain", 0),
        ),)),
    (("verdict_tuple",), "no_tuple_and_another_assignment", (
        "UPDATE verdicts SET assignment_id = 'a-u' WHERE run_id = 'run-3'",)),
    (("verdict_tuple",), "no_tuple_and_committed_before_the_issue", (
        "UPDATE verdicts SET committed_generation = 2 WHERE run_id = 'run-o'",)),
    (("verdict_tuple",), "uncertain_without_its_cause", ("UPDATE verdicts SET cause = NULL WHERE run_id = 'run-u'",)),
    (("verdict_tuple",), "indeterminate_with_an_exit", (
        f"UPDATE verdicts SET tuple_json = '{_tuple('a-u', 'failed', 'child', 2)}', final_position = 2"
        " WHERE run_id = 'run-u'",)),
    (("verdict_tuple",), "uncertain_with_another_final", (
        "UPDATE verdicts SET final_position = 2 WHERE run_id = 'run-u'",)),
    (("verdict_history_final",), "no_tuple_and_a_final_its_history_lacks", (
        "UPDATE verdicts SET final_position = 0 WHERE run_id = 'run-o'",)),
    (("pins",), "a_pin_of_another_name", (
        "UPDATE runs SET node = 'node-b', installation = 'inst-old' WHERE run_id = 'run-h'",)),
    (("pins",), "a_pin_on_the_replacement", ("UPDATE runs SET installation = 'inst-new' WHERE run_id = 'run-o'",)),
    (("registrations",), "issued_before_its_installation", (
        "UPDATE nodes SET registered_generation = 3 WHERE installation = 'inst-old'",)),
    # the run's pin goes with its assignments, so a name that is not its installation's breaks both
    (("registrations", "pins"), "a_name_that_is_not_its_installations", (
        "UPDATE assignments SET node = 'node-b' WHERE assignment_id = 'a-o'",)),
    (("node_keys",), "two_current_keys_of_an_installation", (
        "UPDATE node_keys SET current = 1 WHERE key_id = 'k-dead'",)),
    (("node_keys",), "a_key_of_another_name", ("UPDATE node_keys SET node = 'node-b' WHERE key_id = 'k-new'",)),
    (("node_keys",), "a_revoked_installation_with_a_key", (
        "UPDATE nodes SET revoked_generation = 7 WHERE installation = 'inst-old'",)),
    (("held_run_frozen",), "a_holders_own_outcome", (
        f"UPDATE verdicts SET outcome = 'succeeded', cause = NULL, final_position = 0,"
        f" tuple_json = '{_tuple('a-3', 'succeeded', 'child', 0)}' WHERE run_id = 'run-3'",)),
    (("held_run_frozen",), "aborted_without_an_intent", (
        f"UPDATE verdicts SET outcome = 'aborted', cause = NULL, final_position = 0,"
        f" tuple_json = '{_tuple('a-3', 'aborted', 'cancelled', 0)}' WHERE run_id = 'run-3'",)),
    # P.10 rule 3 asks for P.8.4's answer and for an epoch that no process was made of
    (("held_run_frozen",), "aborted_and_the_answer_is_pending", _answered("ab-2", None)),
    (("held_run_frozen",), "aborted_and_another_answer", _answered("ab-2", ALREADY_EXITED)),
    (("held_run_frozen",), "a_childs_aborted_and_the_answer_is_pending", (
        *_answered("ab-2", None), _own_aborted("child"))),
    (("held_run_frozen",), "a_childs_aborted_beside_the_answer", (_own_aborted("child"),)),
    (("held_run_frozen",), "a_records_aborted_beside_the_answer", (_own_aborted("record"),)),
    (("held_run_frozen",), "uncertain", (_hold("run-u", "launch_ambiguous", None, 5),)),
    (("held_run_frozen",), "a_cause_no_hold_of_the_run_has", (
        "UPDATE verdicts SET cause = 'command_conflict' WHERE run_id = 'run-3'",)),
    (("held_run_frozen",), "a_note", _command("c-late", "run-1", "a-1", "note", None, 11, 13)),
    (("held_run_frozen",), "an_assignment", ("UPDATE holds SET generation = 2 WHERE run_id = 'run-3'",)),
    (("outage_cover",), "an_epoch_of_another_installation", (_covers(2, "run-1"),)),
    (("outage_cover",), "a_settled_epoch_of_an_open_outage", (_covers(1, "run-3"),)),
    (("outage_cover",), "a_settled_epoch_of_an_ended_outage", (_covers(3, "run-3"),)),
    (("outage_cover",), "an_epoch_settled_before_its_ended_outage", (
        "UPDATE verdicts SET clock = 90 WHERE run_id = 'run-3'",
        _insert("outages", "outage_id, installation, started, expiry, ended", 4, "inst-a", 100, 200, 110),
        _covers(4, "run-3"))),
    (("settled_intent",), "settled_without_a_disposition", (
        "UPDATE intents SET disposition = NULL WHERE command_id = 'ab-2'",)),
    (("settled_intent",), "a_disposition_before_the_verdict", (
        "UPDATE intents SET disposition = 'honoured' WHERE command_id = 'ab-1'",)),
    (("settled_intent",), "superseded_and_aborted", (
        "UPDATE intents SET disposition = 'superseded', outcome = 'failed' WHERE command_id = 'ab-2'",)),
    (("settled_intent",), "superseded_by_another_outcome", (
        *_command("ab-o", "run-o", "a-o", "abort", None, 6, 13),
        _intent("ab-o", "run-o", "a-o", "superseded", "succeeded"))),
    (("restricted_run",), "a_live_epoch", (_restriction("run-1", 1, None),)),
)

# what schema 3 changes of a1's and b1's relations, and what it adds
CHANGED = (
    "schema_tables", "types", "references", "generations", "bindings", "completion_pending_tuple", "verdict_tuple",
    "verdict_history_final", "pins", "registrations", "node_keys", "held_run_frozen",
)


def test_the_consistent_version_3_catalogue_passes(tmp_path, all_on):
    result, findings = _inspect(_catalogue(tmp_path))
    assert findings == []
    assert (result.reason, result.schema_version) == (None, 3)


def test_every_changed_or_added_relation_has_a_catalogue_that_breaks_only_it():
    alone = {relations[0] for relations, _, _ in FIXTURES if len(relations) == 1}
    assert alone == {*CHANGED, *relations3.RELATIONS}
    names = [(relations, name) for relations, name, _ in FIXTURES]
    assert len(set(names)) == len(names)


@pytest.mark.parametrize(
    ("relations", "statements"),
    [pytest.param(relations, statements, id=f"{relations[0]}-{name}") for relations, name, statements in FIXTURES],
)
def test_a_start_refuses_the_version_3_catalogue_broken_in_one_relation(tmp_path, all_on, relations, statements):
    path = _catalogue(tmp_path, *statements)
    before = version1._snapshot(path)
    result, findings = _inspect(path)
    assert result.reason == "catalogue_inconsistent", result
    assert {finding.relation for finding in findings} == set(relations), [str(finding) for finding in findings]
    assert version1._snapshot(path) == before


@pytest.mark.parametrize("cause", ["duplicate_copy", "history_conflict", "unknown_run"])
def test_a_verdict_of_the_rules_1_to_4_stands_under_a_hold(tmp_path, all_on, cause):
    """`unknown_run`: the cause of a hold of the run that was resolved."""
    path = _catalogue(
        tmp_path, _resolution("run-3", "unknown_run", 12), f"UPDATE verdicts SET cause = '{cause}' WHERE run_id = 'run-3'",
    )
    assert _inspect(path)[1] == []


@pytest.mark.parametrize("statements", [
    pytest.param(("DELETE FROM outage_epochs", "DELETE FROM outages"), id="a_live_epoch_without_an_outage"),
    pytest.param(("UPDATE verdicts SET final_position = 1 WHERE run_id = 'run-o'",), id="the_final_is_known"),
    pytest.param((_own_aborted("child"), "UPDATE verdicts SET committed_generation = 9 WHERE run_id = 'run-2'"),
                 id="a_holders_aborted_before_the_hold"),
    pytest.param((_restriction("run-1", 1, 4),), id="a_live_epoch_whose_restriction_is_over"),
])
def test_what_is_no_relation_of_the_store_passes(tmp_path, all_on, statements):
    assert _inspect(_catalogue(tmp_path, *statements))[1] == []


def test_the_table_names_the_package_that_switches_each_relation_on():
    assert {name: (rule.package, rule.on) for name, rule in relations3.TABLE.items()} == {
        "queued_abort": (13, True),
        "outage_cover": (15, False),
        "settled_intent": (13, False),
        "restricted_run": (17, False),
    }


@pytest.mark.parametrize(
    "statements",
    [pytest.param(statements, id=f"{relations[0]}-{name}") for relations, name, statements in FIXTURES
     if relations[0] in PREPARED],
)
def test_a_prepared_relation_is_not_checked_before_its_writer(tmp_path, statements):
    assert _inspect(_catalogue(tmp_path, *statements))[1] == []
