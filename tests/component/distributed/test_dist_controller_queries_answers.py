"""The controller's lookups by existing keys answer as the statements they replace did (PRD D.1).

One catalogue holds runs of several epochs and assignments, with pending completions, verdicts and
command bindings, a queued run, a run that only `runs` names and an unknown one. Each lookup of
`completion_pending`, `verdicts` and `jobs` is compared with the statement the controller ran at commit
62b857f1, over every key of the catalogue and some of none. The schema those keys are of is that
commit's, unchanged.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from ralphd.dist import admin
from ralphd.dist.controller import assignments, completion
from ralphd.dist.controller.ledger import Ledger
from ralphd.dist.protocol import codec
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import consistency
from ralphd.testing.distfake import manifests

pytestmark = pytest.mark.component

# `sqlite_master` of a catalogue that commit 62b857f1 makes, and its schema version
SCHEMA_DIGEST = "104b09fed78b2f38eb14e88894af8e03ebaf49a37f2bb488a5d44294e83098e4"
SCHEMA_VERSION = 3

# assignment -> (run, epoch, outcome, final, whether pending, whether a verdict)
SETTLED = {
    "a-1": ("run-1", 1, "failed", 0, True, True),
    "a-1-2": ("run-1", 2, "aborted", 1, True, True),
    "a-1-3": ("run-1", 3, "succeeded", 4, True, False),  # pending alone
    "a-2": ("run-2", 1, "failed", 2, False, True),  # a verdict alone
    "a-2-2": ("run-2", 2, "succeeded", 3, True, True),
    # a-3, of run-3, has neither
}
ASSIGNMENTS = (*SETTLED, "a-3", "a-none")
RUNS = ("run-1", "run-2", "run-3", "run-queued", "run-held", "run-none")
EPOCHS = (1, 2, 3, 4)


@pytest.fixture
def made(tmp_path: Path) -> Path:
    path = tmp_path / "catalogue.db"
    path.touch()
    store.create_catalogue(path, manifests.CATALOGUE).close()
    return path


@pytest.fixture
def ledger(made: Path) -> Iterator[Ledger]:
    conn = sqlite3.connect(made, isolation_level=None)
    manifests.seed_catalogue(conn, bindings=("c-1", "c-2"))
    for assignment, (run, epoch, outcome, final, pending, verdict) in SETTLED.items():
        issued = 10 * epoch
        job = f"job-{run[-1]}"
        if epoch > 1:
            conn.execute(
                "INSERT INTO assignments VALUES (?, ?, ?, ?, 'node-a', 'inst-a', ?, ?, ?, ?, 'accepted')",
                (assignment, run, job, epoch, manifests.CATALOGUE, issued, manifests.PAYLOAD, manifests.SHA),
            )
            manifests.bind(conn, f"c-{assignment}", run=run, epoch=epoch, assignment=assignment, generation=issued + 1)
        tup = codec.canonical_dumps(
            {"assignment": assignment, "epoch": epoch, "outcome": outcome, "evidence": "child", "final": final}
        ).decode()
        if pending:
            conn.execute(
                "INSERT INTO completion_pending VALUES (?, ?, ?, ?, 'child', ?, ?)",
                (assignment, run, epoch, outcome, final, tup),
            )
        if verdict:
            for seq in range(1, final + 1):
                conn.execute("INSERT INTO events VALUES (?, ?, ?, '{}')", (run, epoch, seq))
            if final:
                conn.execute("INSERT INTO event_cursors VALUES (?, ?, ?)", (run, epoch, final))
            conn.execute(
                "INSERT INTO verdicts (run_id, epoch, assignment_id, outcome, tuple_json, final_position, committed_generation) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (run, epoch, assignment, outcome, tup, final, issued + 2),
            )
    # one run waits in the queue, which `jobs` alone names, and one has a hold, which `runs` alone does
    conn.execute(
        "INSERT INTO jobs VALUES ('job-queued', ?, ?, NULL, 'run-queued', 1)", (manifests.PAYLOAD, manifests.SHA)
    )
    conn.execute("INSERT INTO queue (job_id, node) VALUES ('job-queued', NULL)")
    conn.execute("INSERT INTO runs (run_id, created_generation) VALUES ('run-held', 1)")
    conn.execute("INSERT INTO holds VALUES ('run-held', 'history_conflict', NULL, '{}', 1)")
    conn.execute("UPDATE catalogue_meta SET generation = 50")
    # the keys a lookup goes by agree with one another in a consistent catalogue, which this one is
    assert consistency.check_consistency(conn) == []
    conn.close()
    conn = store.open_connection(made)
    yield Ledger(conn, die=pytest.fail)
    conn.close()


def test_the_committed_tuple_of_an_assignment_and_whether_it_has_a_verdict_are_as_before(ledger) -> None:
    def look(view) -> None:
        for assignment in ASSIGNMENTS:
            row = view.one(
                "SELECT tuple_json FROM completion_pending WHERE assignment_id = ?"
                " UNION ALL SELECT tuple_json FROM verdicts WHERE assignment_id = ?",
                (assignment, assignment),
            )
            old = None if row is None else codec.decode_canonical(row[0].encode("utf-8"))
            assert completion.committed_tuple(view, assignment) == old, assignment
            assert (old is None) == (assignment not in SETTLED), assignment
            had = view.one("SELECT 1 FROM verdicts WHERE assignment_id = ?", (assignment,)) is not None
            assert completion.has_verdict(view, assignment) is had, assignment
            assert had is (assignment in SETTLED and SETTLED[assignment][5]), assignment

    ledger.read(look)


def test_the_committed_final_of_a_run_and_epoch_is_as_before(ledger) -> None:
    def look(view) -> None:
        found = {}
        for run in RUNS:
            for epoch in EPOCHS:
                row = view.one(
                    "SELECT final_position FROM completion_pending WHERE run_id = ? AND epoch = ?"
                    " UNION ALL SELECT final_position FROM verdicts WHERE run_id = ? AND epoch = ?",
                    (run, epoch, run, epoch),
                )
                old = None if row is None else row[0]
                assert completion.committed_final(view, run, epoch) == old, (run, epoch)
                if old is not None:
                    found[run, epoch] = old
        assert found == {(run, epoch): final for run, epoch, _, final, _, _ in SETTLED.values()}

    ledger.read(look)


def test_the_verdict_that_falls_due_at_a_position_is_as_before(ledger) -> None:
    def look(view) -> None:
        due = 0
        for run in RUNS:
            for epoch in EPOCHS:
                for position in range(6):
                    row = view.one(
                        "SELECT assignment_id, tuple_json FROM completion_pending"
                        " WHERE run_id = ? AND epoch = ? AND final_position = ?",
                        (run, epoch, position),
                    )
                    writes = completion.reached_writes(view, run, epoch, position)
                    # the assignment and the tuple of the verdict that would be written
                    new = [(write.params[2], write.params[4]) for write in writes]
                    assert new == ([] if row is None else [row]), (run, epoch, position)
                    due += len(new)
        assert due == sum(pending for *_, pending, _ in SETTLED.values())

    ledger.read(look)


def test_the_runs_that_are_found_are_as_before(ledger) -> None:
    def look(view) -> None:
        refused = []
        for run in RUNS:
            old = view.one(
                "SELECT 1 FROM jobs WHERE run_id = ? UNION ALL SELECT 1 FROM runs WHERE run_id = ?", (run, run)
            )
            try:
                assignments.require_run(view, run)
            except admin.Refused as refusal:
                assert refusal.reason == "run_not_found"
                refused.append(run)
                assert old is None, run
            else:
                assert old is not None, run
        assert refused == ["run-none"]

    ledger.read(look)


def test_the_catalogue_is_made_with_the_tables_indexes_and_triggers_it_had(made: Path) -> None:
    conn = sqlite3.connect(made)
    try:
        found = conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name").fetchall()
        assert hashlib.sha256(json.dumps(found).encode()).hexdigest() == SCHEMA_DIGEST
        assert store.schema_version(conn) == SCHEMA_VERSION == store.latest_version()
    finally:
        conn.close()
