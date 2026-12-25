"""F.2 rows of the manifest transition: each scenario passes on the real code and reaches its guard.

A worker's `hello` goes into a real ledger on a real catalogue holding assignments that were handed
out (``ralphd.testing.distfake.manifests``). Every scenario ends with the catalogue passing the
start-up consistency check.
"""

from __future__ import annotations

import sqlite3

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller.ledger import Ledger
from ralphd.dist.controller.manifest_transition import apply_hello
from ralphd.dist.protocol import seam
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import consistency
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.manifests import assignment_entry, command_entry, completion, finished_entry, hello

pytestmark = pytest.mark.component

# what a run that is held or stopped must not gain (J7)
GAINS = (
    "SELECT * FROM assignments ORDER BY assignment_id",
    "SELECT * FROM completion_pending",
    "SELECT * FROM verdicts",
    "SELECT * FROM events",
    "SELECT * FROM event_cursors",
    "SELECT * FROM command_bindings",
)


class Catalogue:
    def __init__(self, path) -> None:
        self.path = path
        self.conn = store.open_connection(path)
        self.ledger = Ledger(self.conn, die=pytest.fail)

    def send(self, message: str):
        return apply_hello(self.ledger, message)

    def rows(self, sql: str):
        return self.ledger.read(lambda view: view.rows(sql))

    @property
    def stop(self) -> set[str]:
        return {cause for (causes,) in self.rows("SELECT cause FROM stop") for cause in causes.split(",")}

    @property
    def holds(self) -> list[tuple[str, str]]:
        return self.rows("SELECT run_id, cause FROM holds ORDER BY run_id, cause")

    def gains(self):
        return [self.rows(sql) for sql in GAINS]


@pytest.fixture
def catalogue(tmp_path):
    path = tmp_path / "catalogue.db"
    path.touch()
    store.create_catalogue(path, manifests.CATALOGUE).close()
    conn = sqlite3.connect(path, isolation_level=None)
    manifests.seed_catalogue(conn, bindings=("c-1",))
    conn.close()
    seam.reset_hits()
    one = Catalogue(path)
    yield one
    one.conn.close()
    assert consistency.classify_with_consistency(path).ok


@pytest.mark.parametrize("variant", ["two_stop_causes"])
def test_guard_stop_records_every_cause(catalogue, variant: str) -> None:
    """J5: one manifest proves a stop cause in its header and another in an entry."""
    unknown = assignment_entry(1, assignment="a-nowhere", lock={"reading": "free", "holder": None})

    assert catalogue.send(hello([unknown], generation=99)).outcome == "stopped"

    assert catalogue.stop == {"gen_ahead", "unknown_assignment"}, "J5: a stop cause was left out"
    assert catalogue.holds == []
    assert seam.hits()["stop_records_every_cause"] > 0


# the seeded runs a scenario is not about, each reported healthy
OTHERS = (assignment_entry(2), assignment_entry(3))


def pending_beside_finished_tuple(catalogue) -> None:
    """J5: one assignment reported both unfinished and finished."""
    catalogue.send(hello([assignment_entry(1, state="pending"), finished_entry(1), *OTHERS]))

    assert catalogue.holds == [("run-1", "execution_mismatch")], "J5: the contradiction holds the run"


def two_final_tuples(catalogue) -> None:
    """J7: two tuples that both agree with the launcher, which read no final mark."""
    before = catalogue.gains()
    tuples = [finished_entry(1, completion=completion(1, final=final)) for final in (2, 3)]

    catalogue.send(hello([*tuples, *OTHERS]))

    assert catalogue.holds == [("run-1", "completion_conflict")], "J7: the contradiction holds the run"
    assert catalogue.gains() == before, "J7: a held run gained something"


def two_results(catalogue) -> None:
    """J7: one command id with two results."""
    before = catalogue.gains()

    both = [command_entry(result=1), command_entry(result=2)]
    catalogue.send(hello([assignment_entry(1, commands=both), *OTHERS]))

    assert catalogue.holds == [("run-1", "command_conflict")], "J7: the contradiction holds the run"
    assert catalogue.gains() == before, "J7: a held run gained something"


SELF_CONFLICTS = {
    "pending_beside_finished_tuple": pending_beside_finished_tuple,
    "two_final_tuples": two_final_tuples,
    "two_results": two_results,
}


@pytest.mark.parametrize("variant", SELF_CONFLICTS)
def test_guard_manifest_self_consistent(catalogue, variant: str) -> None:
    SELF_CONFLICTS[variant](catalogue)
    assert seam.hits()["manifest_self_consistent"] > 0


@pytest.mark.parametrize("variant", ["changed_payload"])
def test_guard_payload_digest_check(catalogue, variant: str) -> None:
    """J5: a record's payload changed under a known id while its stored digest was kept."""
    changed = assignment_entry(1, payload=b'{"events":1}')

    outcome = catalogue.send(hello([changed])).outcome

    assert outcome == "stopped", "J5: the changed payload passed for the assigned one"
    assert catalogue.stop == {"unknown_assignment"}
    assert seam.hits()["payload_digest_check"] > 0


@pytest.mark.parametrize("variant", ["watermark"])
def test_guard_failed_scan_counts_attempt(catalogue, variant: str) -> None:
    """J5: an older attempt's hello, with a watermark ahead, arrives after a later failed scan."""
    assert catalogue.send(hello(attempt=1)).outcome == "admitted"
    assert catalogue.send(hello(attempt=3, scan="failed")).outcome == "withdrawn"

    late = catalogue.send(hello(attempt=2, watermarks=[{"run": "run-1", "epoch": 1, "position": 9}]))

    assert late.outcome == "dropped", "J5: a hello older than a failed one was accepted"
    assert catalogue.stop == set()
    assert seam.hits()["failed_scan_counts_attempt"] > 0


@pytest.mark.parametrize("variant", ["header_precedes"])
def test_guard_header_before_withdrawal(catalogue, variant: str) -> None:
    """J5: a failed scan whose header names another catalogue."""
    outcome = catalogue.send(hello(scan="failed", catalogue="cat-other")).outcome

    assert outcome == "stopped", "J5: the header's cause was withdrawn with the scan"
    assert catalogue.stop == {"catalogue_mismatch"}
    assert seam.hits()["header_before_withdrawal"] > 0


@pytest.mark.parametrize("variant", ["unbound_with_entries"])
def test_guard_first_binding_needs_empty_manifest(catalogue, variant: str) -> None:
    """J5: an unbound worker's hello carries a record, of an assignment the catalogue lacks."""
    record = assignment_entry(1, assignment="a-nowhere")

    refused = catalogue.send(hello([record], catalogue=None, generation=None))

    said = (refused.outcome, refused.reason)
    assert said == ("refused", "unbound_manifest"), "J5: an unbound worker's records were judged"
    assert catalogue.stop == set(), "J5: a refused hello raised a cause"
    assert catalogue.holds == []
    assert catalogue.rows("SELECT * FROM connection_attempts") == []
    assert seam.hits()["first_binding_needs_empty_manifest"] > 0
