"""Steps 1-5 of the manifest transition (P.7): hello admission, stop evidence, a failed scan and the
manifest against itself.

Real `hello` frames go into a real ledger on a real catalogue holding assignments that were handed
out (``ralphd.testing.distfake.manifests``), through the controller's link table, so that what a
hello does to the node's live link shows beside what it commits. The last tests do the same over a
loopback websocket.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import sqlite3

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from websockets.exceptions import ConnectionClosed

from ralphd.dist.controller import links
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Decision, Ledger, Write
from ralphd.dist.controller.manifest_transition import OUTCOMES
from ralphd.dist.protocol import codec, frames, seam, transport
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import consistency
from ralphd.testing.distfake import manifests, opening
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.manifests import assignment_entry, command_entry, completion, finished_entry, hello
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

FREE = {"reading": "free", "holder": None}
OWN = {"reading": "own", "holder": {"assignment": "a-1", "epoch": 1}}
UNKNOWN_BINDING = {"run": "run-1", "epoch": 1, "assignment": "a-1", "kind": "note", "arguments": "{}", "principal": {"id": "local", "name": "local"}}


class Connection:
    """Stands for a worker's websocket: whether the controller ended its transport."""

    def __init__(self) -> None:
        self.aborted = False
        self.transport = self

    def abort(self) -> None:
        self.aborted = True


class World:
    def __init__(self, path) -> None:
        self.path = path
        self.conn = store.open_connection(path)
        self.ledger = Ledger(self.conn, die=pytest.fail)
        self.controller = Controller(clock=FakeClock(), node_auth="none")

    def send(self, message, connection=None):
        admission, link = links.accept_hello(self.controller, self.ledger, message, connection or Connection())
        assert admission.outcome in OUTCOMES
        assert (link is not None) == (admission.outcome == "admitted")
        return admission

    def rows(self, sql: str):
        return self.ledger.read(lambda view: view.rows(sql))

    def write(self, sql: str, params=()) -> None:
        self.ledger.transition(lambda view: Decision([Write(sql, params)]))

    @property
    def stop(self) -> set[str]:
        return {cause for (causes,) in self.rows("SELECT cause FROM stop") for cause in causes.split(",")}

    @property
    def holds(self) -> list[tuple[str, str]]:
        return self.rows("SELECT run_id, cause FROM holds ORDER BY run_id, cause")

    @property
    def attempt(self) -> int | None:
        found = self.rows("SELECT attempt FROM connection_attempts WHERE installation = 'inst-a'")
        return found[0][0] if found else None

    def snapshot(self):
        """Every table a hello could change, the disconnect history apart."""
        return {
            table: self.rows(f"SELECT * FROM {table}")
            for table in store.CATALOGUE_TABLES
            if table != "node_disconnects"
        }

    def disconnects(self) -> list[tuple[str, int, str]]:
        return self.rows("SELECT node, link, cause FROM node_disconnects ORDER BY id")


@pytest.fixture
def world(tmp_path):
    path = tmp_path / "catalogue.db"
    path.touch()
    store.create_catalogue(path, manifests.CATALOGUE).close()
    conn = sqlite3.connect(path, isolation_level=None)
    # not yet accepted: a manifest of one entry, or of none, misses no record (step 8)
    manifests.seed_catalogue(conn, bindings=("c-1",), delivery="sent")
    conn.close()
    seam.reset_hits()
    one = World(path)
    yield one
    one.conn.close()
    assert consistency.classify_with_consistency(path).ok


def live_link(world) -> tuple[Connection, object]:
    """node-a's welcomed link, opened by attempt 5."""
    connection = Connection()
    assert world.send(hello(attempt=5), connection).outcome == "admitted"
    return connection, world.controller.links["node-a"]


# --- step 1: each refusal keeps the live link -----------------------------------------------------------


def repeated_entry(world) -> str:
    return hello([assignment_entry(1), assignment_entry(1)], attempt=6)


# who carries one command entry twice, byte for byte: everything else in the manifest differs
REPEATED = command_entry(result=1)
COMMAND_REPEATS = {
    "within_one_entry": [assignment_entry(1, commands=[REPEATED, REPEATED])],
    "pending_and_finished_entries": [
        assignment_entry(1, state="pending", commands=[REPEATED]),
        finished_entry(1, commands=[REPEATED]),
    ],
    "two_assignments": [assignment_entry(1, commands=[REPEATED]), assignment_entry(2, commands=[REPEATED])],
    "record_and_orphan": [
        assignment_entry(1, commands=[REPEATED]),
        {"entry": "orphan_command", "run": "run-1", "assignment": "a-1", "command": REPEATED},
    ],
    "two_orphans": [
        {"entry": "orphan_command", "run": run, "assignment": "a-1", "command": REPEATED} for run in ("run-1", "run-2")
    ],
}


def repeated_command(entries):
    return lambda world: hello(entries, attempt=6)


def stopped(world) -> str:
    sql = "INSERT INTO stop (id, cause, evidence, generation) VALUES (1, 'gen_ahead', '{}', ?)"
    world.ledger.transition(lambda view: Decision([Write(sql, (view.next_generation,))]))
    return hello(attempt=6)


# name -> (the message, outcome, reason)
REFUSALS = {
    "binary": (lambda world: hello(attempt=6).encode(), "unreadable", ""),
    "not_json": (lambda world: "{", "unreadable", ""),
    "not_a_hello": (
        lambda world: frames.encode_frame("heartbeat", link=1, attempt=6).decode(),
        "unreadable",
        "",
    ),
    "untyped_entry": (lambda world: hello([{"entry": "nothing"}], attempt=6), "unreadable", ""),
    "repeated_entry": (repeated_entry, "unreadable", ""),
    **{
        f"repeated_command_{case}": (repeated_command(entries), "unreadable", "")
        for case, entries in COMMAND_REPEATS.items()
    },
    "version": (
        lambda world: hello(attempt=6).replace(f'"version":{frames.PROTOCOL_VERSION}', '"version":9'),
        "refused",
        "unsupported_version",
    ),
    "unknown_name": (lambda world: hello(attempt=6, name="node-z"), "refused", "node_unknown"),
    "other_identity": (lambda world: hello(attempt=6, identity="inst-z"), "refused", "identity_mismatch"),
    "other_identity_low_attempt": (lambda world: hello(attempt=1, identity="inst-z"), "refused", "identity_mismatch"),
    "unbound_with_entries": (
        lambda world: hello([assignment_entry(1)], attempt=6, catalogue=None, generation=None),
        "refused",
        "unbound_manifest",
    ),
    "same_attempt": (lambda world: hello(attempt=5, generation=99), "dropped", ""),
    "older_attempt": (lambda world: hello(attempt=4, catalogue="cat-other"), "dropped", ""),
    "stop_stands": (stopped, "refused", "stopped"),
}


@pytest.mark.parametrize("case", REFUSALS)
def test_a_refused_hello_changes_nothing_and_keeps_the_live_link(world, case):
    connection, link = live_link(world)
    build, outcome, reason = REFUSALS[case]
    message = build(world)
    before = world.snapshot()

    admission = world.send(message)

    assert (admission.outcome, admission.reason, admission.supersedes) == (outcome, reason, False)
    if case == "unknown_name":
        # the one trace of it is the disconnect history, which moves the generation
        assert world.disconnects() == [("node-z", 2, "closed")]
        before["catalogue_meta"] = world.snapshot()["catalogue_meta"]
    else:
        assert world.disconnects() == []
    assert world.snapshot() == before
    assert world.controller.links == {"node-a": link} and not connection.aborted


# the earlier check of P.7 step 1 wins: (hello arguments, outcome, reason)
ORDER = {
    "name_before_identity": ({"name": "node-z", "identity": "inst-z", "attempt": 1}, "refused", "node_unknown"),
    "identity_before_unbound": (
        {"identity": "inst-z", "catalogue": None, "generation": None, "entries": [assignment_entry(1)]},
        "refused",
        "identity_mismatch",
    ),
    "unbound_before_attempt": (
        {"catalogue": None, "generation": None, "entries": [assignment_entry(1)], "attempt": 1},
        "refused",
        "unbound_manifest",
    ),
}


@pytest.mark.parametrize("case", ORDER)
def test_admission_refuses_in_its_order(world, case):
    live_link(world)
    fields, outcome, reason = ORDER[case]
    admission = world.send(hello(**{"attempt": 6, **fields}))
    assert (admission.outcome, admission.reason) == (outcome, reason)


def test_an_old_attempt_is_dropped_before_the_stop_refuses_it(world):
    live_link(world)
    stopped(world)
    assert world.send(hello(attempt=5)).outcome == "dropped"


def test_an_accepted_hello_supersedes_the_live_link_and_its_attempt_counts(world):
    connection, old = live_link(world)
    second = Connection()

    assert world.send(hello([assignment_entry(1)], attempt=8), second).outcome == "admitted"

    new = world.controller.links["node-a"]
    assert connection.aborted and not second.aborted
    assert new.link > old.link and (new.attempt, new.eligible) == (8, False)
    assert world.attempt == 8
    assert world.disconnects() == [("node-a", old.link, "closed")]
    assert world.send(hello(attempt=7)).outcome == "dropped"
    assert world.stop == set() and world.holds == []


def test_an_unbound_hello_with_an_empty_manifest_is_admitted(world):
    admission = world.send(hello(catalogue=None, generation=None))
    assert admission.outcome == "admitted"
    assert world.stop == set() and world.attempt == 1


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"digest": "0" * 64}, "bad_digest"),
        ({"scan": "failed"}, "failed_scan"),
    ],
)
def test_a_withdrawn_hello_ends_both_links_and_counts(world, fields, reason):
    connection, old = live_link(world)
    second = Connection()

    admission = world.send(hello(attempt=6, **fields), second)

    assert (admission.outcome, admission.reason, admission.supersedes) == ("withdrawn", reason, True)
    assert world.controller.links == {} and connection.aborted
    assert [(node, cause) for node, _, cause in world.disconnects()] == [("node-a", "closed")] * 2
    assert world.attempt == 6
    assert world.stop == set() and world.holds == []


def test_no_cause_is_read_from_a_manifest_whose_digest_does_not_verify(world):
    unknown = assignment_entry(1, assignment="a-nowhere")
    message = hello([unknown], digest="0" * 64, catalogue="cat-other", generation=99, scan="failed")
    assert world.send(message).reason == "bad_digest"
    assert world.stop == set() and world.holds == []


# --- step 2: the header ----------------------------------------------------------------------------------


def mark(position: int, run: str = "run-1", epoch: int = 1) -> dict:
    return {"run": run, "epoch": epoch, "position": position}


HEADERS = {
    "catalogue_mismatch": ({"catalogue": "cat-other"}, "catalogue_mismatch"),
    "gen_ahead": ({"generation": 99}, "gen_ahead"),
    "watermark_above_cursor": ({"watermarks": [mark(3)]}, "watermark_ahead"),
    "watermark_of_an_unknown_run": ({"watermarks": [mark(1, run="run-9")]}, "watermark_ahead"),
    "watermark_of_an_unknown_epoch": ({"watermarks": [mark(1, epoch=2)]}, "watermark_ahead"),
    "logged_evidence": (
        {"evidence": [{"id": 1, "kind": "unknown_binding", "body": {"deep": [[[1]]]}}]},
        "unknown_binding",
    ),
}


def commit_two_events(world) -> None:
    for seq in (1, 2):
        world.write("INSERT INTO events (run_id, epoch, seq, content) VALUES ('run-1', 1, ?, '{}')", (seq,))
    world.write("INSERT INTO event_cursors (run_id, epoch, cursor) VALUES ('run-1', 1, 2)")


@pytest.mark.parametrize("case", HEADERS)
def test_header_evidence_stops(world, case):
    commit_two_events(world)
    fields, cause = HEADERS[case]
    assert world.send(hello(**fields)).outcome == "stopped"
    assert world.stop == {cause}
    assert world.attempt == 1 and world.controller.links == {}


def test_a_generation_one_past_the_catalogues_is_ahead(world):
    assert world.send(hello(generation=6)).outcome == "stopped"
    assert world.stop == {"gen_ahead"}


def test_a_header_level_with_the_catalogue_is_no_evidence(world):
    commit_two_events(world)
    generation = world.ledger.read(lambda view: view.generation)
    message = hello(
        generation=generation,
        watermarks=[mark(2), mark(0, run="run-9")],
        evidence=[{"id": 1, "kind": "lock", "body": {}}],
    )
    assert world.send(message).outcome == "admitted"
    assert world.stop == set()


# --- step 3: a failed scan -------------------------------------------------------------------------------


def test_a_failed_scan_reads_no_entry(world):
    unknown = assignment_entry(1, assignment="a-nowhere")
    message = hello([unknown, assignment_entry(2, state="pending"), finished_entry(2)], scan="failed")
    assert world.send(message).outcome == "withdrawn"
    assert world.stop == set() and world.holds == []


def test_a_failed_scans_header_causes_commit_first(world):
    message = hello(scan="failed", generation=99, evidence=[{"id": 1, "kind": "unknown_binding", "body": None}])
    assert world.send(message).outcome == "stopped"
    assert world.stop == {"gen_ahead", "unknown_binding"}


# --- step 4: the entries ---------------------------------------------------------------------------------


DIFFERENT = {
    "unknown": {"assignment": "a-nowhere"},
    "run": {"run": "run-2"},
    "job": {"job": "job-2"},
    "future_epoch": {"epoch": 2},
    "node": {"node": "node-b"},
    "installation": {"installation": "inst-b"},
    "generation": {"generation": 3},
    "digest": {"sha256": "0" * 64},
}


@pytest.mark.parametrize("case", DIFFERENT)
def test_an_assignment_the_catalogue_lacks_or_has_differently_stops(world, case):
    assert world.send(hello([assignment_entry(1, **DIFFERENT[case])])).outcome == "stopped"
    assert world.stop == {"unknown_assignment"}


@pytest.mark.parametrize("assignment", ["a-1", "a-nowhere"])
def test_an_entry_stamped_with_another_catalogue_is_no_stop_evidence(world, assignment):
    foreign = assignment_entry(1, assignment=assignment, catalogue="cat-other")
    unknown = assignment_entry(2, assignment="a-elsewhere")

    assert world.send(hello([foreign])).outcome == "admitted"
    assert world.stop == set()

    # beside it, an unknown one with this catalogue's stamp still stops, and is all the stop names
    assert world.send(hello([foreign, unknown], attempt=2)).outcome == "stopped"
    assert world.stop == {"unknown_assignment"}
    [(evidence,)] = world.rows("SELECT evidence FROM stop")
    assert "a-elsewhere" in evidence and f'"{assignment}"' not in evidence


def test_another_catalogues_entries_add_nothing_to_the_mismatch(world):
    foreign = assignment_entry(1, assignment="a-nowhere", catalogue="cat-other")
    assert world.send(hello([foreign], catalogue="cat-other")).outcome == "stopped"
    assert world.stop == {"catalogue_mismatch"}


def test_an_entry_stamped_with_this_catalogue_is_judged_under_another_header(world):
    unknown = assignment_entry(1, assignment="a-nowhere")
    assert world.send(hello([unknown], catalogue="cat-other")).outcome == "stopped"
    assert world.stop == {"catalogue_mismatch", "unknown_assignment"}


def orphan(command: dict, assignment: str = "a-1", run: str = "run-1") -> dict:
    return {"entry": "orphan_command", "run": run, "assignment": assignment, "command": command}


BINDINGS = {
    "unknown_id": [assignment_entry(1, commands=[command_entry("c-9")])],
    "other_arguments": [
        assignment_entry(1, commands=[command_entry(binding={**UNKNOWN_BINDING, "arguments": '{"n":1}'})])
    ],
    "other_kind": [assignment_entry(1, commands=[command_entry(binding={**UNKNOWN_BINDING, "kind": "abort"})])],
    "other_assignment": [
        assignment_entry(1, commands=[command_entry(binding={**UNKNOWN_BINDING, "assignment": "a-2"})])
    ],
    "orphan": [orphan(command_entry("c-9"))],
}


@pytest.mark.parametrize("case", BINDINGS)
def test_a_binding_the_catalogue_lacks_or_has_differently_stops(world, case):
    assert world.send(hello(BINDINGS[case])).outcome == "stopped"
    assert world.stop == {"unknown_binding"}


def test_an_orphan_of_an_unknown_assignment_proves_both(world):
    assert world.send(hello([orphan(command_entry("c-9"), assignment="a-nowhere")])).outcome == "stopped"
    assert world.stop == {"unknown_assignment", "unknown_binding"}


def test_known_and_unreadable_command_entries_are_no_stop_evidence(world):
    unreadable = {"command": "c-9", "state": "unreadable", "binding": None, "reply": None}
    message = hello([assignment_entry(1, commands=[command_entry(result=1), unreadable])])
    assert world.send(message).outcome == "admitted"
    assert world.stop == set()


def test_the_stop_commits_with_every_cause_and_nothing_else(world):
    entries = [
        assignment_entry(1, assignment="a-nowhere", commands=[command_entry("c-9")]),
        assignment_entry(2, state="pending"),
        finished_entry(2),
    ]
    message = hello(entries, catalogue="cat-other", generation=99, watermarks=[mark(1)])
    before = world.snapshot()

    assert world.send(message).outcome == "stopped"

    assert world.stop == {
        "catalogue_mismatch",
        "gen_ahead",
        "watermark_ahead",
        "unknown_assignment",
        "unknown_binding",
    }
    changed = {table for table, rows in world.snapshot().items() if rows != before[table]}
    assert changed == {"catalogue_meta", "connection_attempts", "stop"}


# --- step 5: the manifest against itself ------------------------------------------------------------------


def lock_entry(run: str, assignment: str) -> dict:
    return {"entry": "lock", "run": run, "lock": {"reading": "other", "holder": {"assignment": assignment, "epoch": 1}}}


def of_run_1(n: int, **changes) -> dict:
    """A second assignment's entry reported as one of run-1."""
    return assignment_entry(n, run="run-1", **changes)


def two_epochs(world) -> None:
    """run-1 has a failed first epoch and a second assignment, a-4."""
    tup = codec.canonical_dumps(completion(1, outcome="failed")).decode()
    world.write("INSERT INTO verdicts (run_id, epoch, assignment_id, outcome, tuple_json, final_position, committed_generation) VALUES ('run-1', 1, 'a-1', 'failed', ?, 0, 3)", (tup,))
    world.write(
        "INSERT INTO assignments SELECT 'a-4', run_id, job_id, 2, node, installation, catalogue_id, 4, payload,"
        " payload_sha256, delivery FROM assignments WHERE assignment_id = 'a-1'"
    )


def second_epoch(**changes) -> dict:
    holder = {"reading": "own", "holder": {"assignment": "a-4", "epoch": 2}}
    return assignment_entry(1, **{"assignment": "a-4", "epoch": 2, "generation": 4, "lock": holder, **changes})


def buffered(first: int, last: int) -> dict:
    return {"first": first, "last": last}


CONFLICTS = {
    "repeated_with_another_launcher": (
        [assignment_entry(1), assignment_entry(1, lock=FREE)],
        {},
        [("run-1", "execution_mismatch")],
    ),
    "pending_and_finished": (
        [assignment_entry(1, state="pending"), finished_entry(1)],
        {},
        [("run-1", "execution_mismatch")],
    ),
    "two_tuples": (
        [finished_entry(1, completion=completion(1, final=2)), finished_entry(1, completion=completion(1, final=3))],
        {},
        [("run-1", "completion_conflict")],
    ),
    "two_tuples_with_two_states": (
        [finished_entry(1), finished_entry(1, completion=completion(1, final=3), lock=OWN)],
        {},
        [("run-1", "completion_conflict"), ("run-1", "execution_mismatch")],
    ),
    "two_results_in_one_entry": (
        [assignment_entry(1, commands=[command_entry(result=1), command_entry(result=2)])],
        {},
        [("run-1", "command_conflict")],
    ),
    "two_results_across_entries": (
        [
            assignment_entry(1, commands=[command_entry(result=1)]),
            assignment_entry(1, commands=[command_entry(result=2)]),
        ],
        {},
        [("run-1", "command_conflict")],
    ),
    "one_command_in_two_entries_differing": (
        [assignment_entry(1, commands=[command_entry()]), assignment_entry(1, commands=[])],
        {},
        [("run-1", "execution_mismatch")],
    ),
    "orphan_beside_its_record": (
        [assignment_entry(1), orphan(command_entry())],
        {},
        [("run-1", "execution_mismatch")],
    ),
    "two_lock_entries": (
        [lock_entry("run-9", "x-1"), lock_entry("run-9", "x-2")],
        {},
        [("run-9", "execution_mismatch"), ("run-9", "unknown_run")],
    ),
    "buffered_above_a_gap": (
        [assignment_entry(1, buffered=buffered(2, 3))],
        {},
        [("run-1", "execution_mismatch")],
    ),
}


@pytest.mark.parametrize("order", [1, -1], ids=["forward", "backward"])
@pytest.mark.parametrize("case", CONFLICTS)
def test_a_manifest_that_contradicts_itself_holds_the_run_in_any_order(world, case, order):
    entries, header, held = CONFLICTS[case]

    admission = world.send(hello(entries[::order], **header))

    assert admission.outcome == "admitted"
    assert world.holds == held
    assert world.stop == set()
    assert world.rows("SELECT DISTINCT installation FROM holds") == [("inst-a",)]
    assert world.rows("SELECT answer FROM command_bindings") == [(None,)]
    assert world.rows("SELECT * FROM completion_pending") == []


@pytest.mark.parametrize("order", [1, -1], ids=["forward", "backward"])
def test_two_unfinished_records_of_a_run_hold_it(world, order):
    two_epochs(world)
    assert world.send(hello([assignment_entry(1), second_epoch()][::order])).outcome == "admitted"
    assert ("run-1", "execution_mismatch") in world.holds
    assert {run for run, _ in world.holds} == {"run-1"}


def test_an_unfinished_record_below_the_highest_epoch_holds_the_run(world):
    two_epochs(world)
    done = second_epoch(state="finished", completion=completion(4) | {"epoch": 2})
    message = hello([assignment_entry(1), done])
    assert world.send(message).outcome == "admitted"
    assert ("run-1", "execution_mismatch") in world.holds
    assert {run for run, _ in world.holds} == {"run-1"}


def test_an_unfinished_record_at_the_highest_epoch_is_no_conflict(world):
    two_epochs(world)
    failed = finished_entry(
        1, completion=completion(1, outcome="failed"), launcher=manifests.launcher("exited", outcome="failed", evidence="child")
    )
    message = hello([failed, second_epoch()])
    assert world.send(message).outcome == "admitted"
    assert world.holds == []


@pytest.mark.parametrize(
    ("spans", "watermark"),
    [(buffered(1, 3), 0), (buffered(3, 4), 2), (buffered(1, 1), 2), (buffered(2, 9), 2)],
)
def test_buffered_events_that_reach_down_to_the_watermark_are_no_conflict(world, spans, watermark):
    commit_two_events(world)
    watermarks = [mark(watermark)] if watermark else []
    assert world.send(hello([assignment_entry(1, buffered=spans)], watermarks=watermarks)).outcome == "admitted"
    assert world.holds == []


def test_a_gap_above_the_watermark_holds(world):
    commit_two_events(world)
    message = hello([assignment_entry(1, buffered=buffered(4, 5))], watermarks=[mark(2)])
    assert world.send(message).outcome == "admitted"
    assert world.holds == [("run-1", "execution_mismatch")]


# --- each guard decides ----------------------------------------------------------------------------------


def other_identity(world) -> bool:
    live_link(world)
    return world.send(hello(attempt=6, identity="inst-z")).reason == "identity_mismatch"


def same_attempt(world) -> bool:
    live_link(world)
    return world.send(hello(attempt=5)).outcome == "dropped"


def hello_under_the_stop(world) -> bool:
    stopped(world)
    return world.send(hello()).reason == "stopped"


def bad_digest(world) -> bool:
    return world.send(hello(digest="0" * 64)).outcome == "withdrawn"


def failed_scan(world) -> bool:
    return world.send(hello(scan="failed")).outcome == "withdrawn"


def records_of_a_changed_binding(world) -> bool:
    world.send(hello(BINDINGS["other_arguments"]))
    return world.stop == {"unknown_binding"}


GUARDED = {
    "impostor_refused": other_identity,
    "drop_superseded_hello": same_attempt,
    "stop_admission": hello_under_the_stop,
    "manifest_digest_check": bad_digest,
    "withdraw_on_failed_scan": failed_scan,
    "record_equality": records_of_a_changed_binding,
}


@pytest.mark.parametrize("guard", GUARDED)
def test_the_scenario_holds_with_the_guard(world, guard):
    assert GUARDED[guard](world)
    assert seam.hits()[guard] > 0


@pytest.mark.parametrize("guard", GUARDED)
def test_the_scenario_fails_without_the_guard(world, guard):
    with seam.disabled(guard):
        assert not GUARDED[guard](world)
    assert seam.bypassed()[guard] > 0


# --- over a websocket -------------------------------------------------------------------------------------


@contextlib.asynccontextmanager
async def listening(world):
    handler = functools.partial(links.serve_link, world.controller, world.ledger, wait_bound())
    async with transport.listen(handler, "127.0.0.1", 0) as server:
        yield f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"


async def closed_with(connection) -> str:
    """The reason the controller ended the connection with, "" when it gave none. A welcomed one may
    be sent its launch resends and unanswered commands first."""
    with pytest.raises(ConnectionClosed) as ended:
        while True:
            assert codec.decode(await asyncio.wait_for(connection.recv(), wait_bound()))["type"] in ("resend", "command")
    return "" if ended.value.rcvd is None else ended.value.rcvd.reason


@pytest.mark.parametrize(
    ("message", "reason"),
    [
        (hello(identity="inst-z"), "identity_mismatch"),
        (hello(name="node-z"), "node_unknown"),
        (hello().replace(f'"version":{frames.PROTOCOL_VERSION}', '"version":9'), "unsupported_version"),
        (hello(digest="0" * 64), ""),
        ("{", ""),
    ],
)
async def test_a_connection_that_is_not_admitted_is_closed(world, message, reason):
    async with listening(world) as url, transport.dial(url) as worker:
        await opening.say_hello(worker, message)
        assert await closed_with(worker) == reason
    assert world.controller.links == {}


async def test_the_next_admitted_connection_takes_the_link_and_its_end_is_recorded(world):
    def current(attempt):
        link = world.controller.links.get("node-a")
        return link if link is not None and link.attempt == attempt else None

    async with listening(world) as url, transport.dial(url) as first, transport.dial(url) as second:
        await opening.say_hello(first, hello(attempt=1))
        old = await wait_for_event_async(lambda: current(1), what="the first link")
        await opening.say_hello(second, hello(attempt=2))
        new = await wait_for_event_async(lambda: current(2), what="the second link")
        assert codec.decode(await asyncio.wait_for(first.recv(), wait_bound()))["type"] == "welcome"
        assert await closed_with(first) == ""
        await second.close()
        await wait_for_event_async(lambda: not world.controller.links or None, what="the link's end")
    assert world.disconnects() == [("node-a", old.link, "closed"), ("node-a", new.link, "closed")]


async def test_an_admitted_hello_is_welcomed_and_its_node_becomes_eligible(world):
    commit_two_events(world)
    message = hello([assignment_entry(1)], attempt=3, watermarks=[mark(2)])

    async with listening(world) as url, transport.dial(url) as worker:
        await opening.say_hello(worker, message)
        welcome = frames.decode_frame(await asyncio.wait_for(worker.recv(), wait_bound()), sender=frames.CONTROLLER)
        link = await wait_for_event_async(
            lambda: (found := world.controller.links.get("node-a")) is not None and found.eligible and found,
            what="an eligible link",
        )
        [(generation,)] = world.rows("SELECT generation FROM catalogue_meta")

    assert welcome.type == "welcome"
    assert dict(welcome.fields) == {
        "type": "welcome",
        "link": link.link,
        "attempt": 3,
        "version": frames.PROTOCOL_VERSION,
        "catalogue": manifests.CATALOGUE,
        "generation": generation,
        "positions": [{"run": "run-1", "epoch": 1, "position": 2}],
    }


class Sink(Connection):
    """A connection that keeps what is sent over it."""

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[str] = []

    async def send(self, message: str, text: bool | None = None) -> None:
        self.sent.append(message)


async def test_a_welcome_of_a_superseded_link_makes_no_node_eligible(world):
    connection = Sink()
    admission, link = links.accept_hello(world.controller, world.ledger, hello(attempt=1), connection)
    assert world.send(hello(attempt=2)).outcome == "admitted"

    await links.welcome(world.controller, admission, link, connection)

    assert len(connection.sent) == 1
    assert world.controller.links["node-a"].eligible is False
