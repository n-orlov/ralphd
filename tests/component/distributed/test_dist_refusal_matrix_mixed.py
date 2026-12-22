"""D.3 row 37's pure part: one injected manifest saying several things at once, through P.7 steps 1-12.

A worker's `hello` goes into a real ledger on a real catalogue holding assignments that were sent to
node-a (``ralphd.testing.distfake.manifests``). Each case states the whole outcome: the stop or every
hold, and everything the catalogue gained from the ordinary entries, in both orders of the entries.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from dataclasses import field as dataclass_field

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller.ledger import Decision, Ledger, Write
from ralphd.dist.controller.manifest_transition import apply_hello
from ralphd.dist.protocol import codec
from ralphd.dist.protocol.manifest import OBSERVATION_KIND
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import consistency
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.manifests import (
    assignment_entry,
    command_entry,
    completion,
    finished_entry,
    hello,
    launcher,
)

pytestmark = pytest.mark.component

FREE = {"reading": "free", "holder": None}
UNIDENTIFIED = {"reading": "unidentified", "holder": None}


class World:
    """A catalogue with runs 1-3 on node-a, their assignments sent, and run-4 on node-b."""

    def __init__(self, path) -> None:
        self.conn = store.open_connection(path)
        self.ledger = Ledger(self.conn, die=pytest.fail)

    def send(self, message: str):
        return apply_hello(self.ledger, message)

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

    def state(self) -> tuple[set[str], set[str], set[str]]:
        """What ordinary entries add to: accepted assignments, pending tuples, answered commands."""
        return (
            {a for (a,) in self.rows("SELECT assignment_id FROM assignments WHERE delivery = 'accepted'")},
            {a for (a,) in self.rows("SELECT assignment_id FROM completion_pending")},
            {c for (c,) in self.rows("SELECT command_id FROM command_bindings WHERE answer IS NOT NULL")},
        )

    # what a case starts from

    def accepted(self, n: int) -> None:
        self.write("UPDATE assignments SET delivery = 'accepted' WHERE assignment_id = ?", (f"a-{n}",))

    def settled(self, n: int) -> None:
        tup = codec.canonical_dumps(completion(n)).decode()
        self.write(
            "INSERT INTO verdicts VALUES (?, 1, ?, 'succeeded', ?, 0, 3)", (f"run-{n}", f"a-{n}", tup)
        )

    def completion_pending(self, n: int) -> None:
        tup = codec.canonical_dumps(completion(n)).decode()
        self.write(
            "INSERT INTO completion_pending VALUES (?, ?, 1, 'succeeded', 'child', 0, ?)", (f"a-{n}", f"run-{n}", tup)
        )

    def answered(self, command: str, result: int) -> None:
        record = codec.canonical_dumps({"answer": "ok", "result": result}).decode()
        self.write("UPDATE command_bindings SET answer = ? WHERE command_id = ?", (record, command))

    def events(self, n: int, count: int) -> None:
        def decide(view):
            writes = [
                Write("INSERT INTO events (run_id, epoch, seq, content) VALUES (?, 1, ?, '{}')", (f"run-{n}", seq))
                for seq in range(1, count + 1)
            ]
            cursor = "INSERT INTO event_cursors (run_id, epoch, cursor) VALUES (?, 1, ?)"
            return Decision([*writes, Write(cursor, (f"run-{n}", count))])

        self.ledger.transition(decide)


@pytest.fixture
def world(tmp_path):
    path = tmp_path / "catalogue.db"
    path.touch()
    store.create_catalogue(path, manifests.CATALOGUE).close()
    conn = sqlite3.connect(path, isolation_level=None)
    manifests.seed_catalogue(conn, bindings=("c-1",), delivery="sent")
    for n in (2, 3):
        conn.execute("INSERT INTO command_bindings VALUES (?, ?, 1, ?, 'note', '{}', 3, NULL)", (f"c-{n}", f"run-{n}", f"a-{n}"))
    conn.execute("INSERT INTO jobs VALUES ('job-4', ?, ?, 'node-b', 'run-4', 1)", (manifests.PAYLOAD, manifests.SHA))
    conn.execute("INSERT INTO runs VALUES ('run-4', 'job-4', 'node-b', 'inst-b', 1)")
    conn.execute(
        "INSERT INTO assignments VALUES ('a-4', 'run-4', 'job-4', 1, 'node-b', 'inst-b', ?, 2, ?, ?, 'sent')",
        (manifests.CATALOGUE, manifests.PAYLOAD, manifests.SHA),
    )
    conn.execute("INSERT INTO command_bindings VALUES ('c-4', 'run-4', 1, 'a-4', 'note', '{}', 3, NULL)")
    conn.close()
    one = World(path)
    yield one
    one.conn.close()
    assert consistency.classify_with_consistency(path).ok


# --- what a manifest is made of --------------------------------------------------------------------------


def done(n: int, result: int = 1) -> dict:
    binding = {"run": f"run-{n}", "epoch": 1, "assignment": f"a-{n}", "kind": "note", "arguments": "{}"}
    return command_entry(f"c-{n}", result=result, binding=binding)


def ran(n: int, **changes) -> dict:
    """An ordinary entry with all there is to apply: an acceptance, a tuple and a command's result."""
    return finished_entry(n, **{"commands": [done(n)], **changes})


def applied(*runs: int) -> tuple[set[str], set[str], set[str]]:
    return ({f"a-{n}" for n in runs}, {f"a-{n}" for n in runs}, {f"c-{n}" for n in runs})


NOTHING = applied()


def lock_entry(run: str, reading: str = "unidentified", holder: str | None = None) -> dict:
    lock = {"reading": reading, "holder": None if holder is None else {"assignment": holder, "epoch": 1}}
    return {"entry": "lock", "run": run, "lock": lock}


def orphan(command: dict, assignment: str = "a-1", run: str = "run-1") -> dict:
    return {"entry": "orphan_command", "run": run, "assignment": assignment, "command": command}


def observed(run: str, reading: str = "unidentified", holder: str | None = None) -> dict:
    lock = lock_entry(run, reading, holder)["lock"]
    return {"id": 1, "kind": OBSERVATION_KIND, "body": {"run": run, "lock": lock}}


def never_started(n: int) -> dict:
    return assignment_entry(
        n,
        state="never_started",
        completion=completion(n, outcome="aborted", evidence="cancelled"),
        launcher=launcher("cancelled"),
        lock=FREE,
    )


# --- the cases -------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Case:
    entries: list
    holds: list = dataclass_field(default_factory=list)
    gained: tuple = NOTHING
    stop: set = dataclass_field(default_factory=set)
    header: dict = dataclass_field(default_factory=dict)
    before: tuple = ()  # (World method, *arguments)


UNKNOWN_ASSIGNMENT = assignment_entry(3, assignment="a-nowhere")
CANCELLED_WHILE_LIVE = assignment_entry(2, launcher=launcher("cancelled"), lock=FREE)
WRONG_OUTCOME = ran(3, completion=completion(3, outcome="failed"))
NODE_B = {"name": "node-b", "identity": "inst-b"}
NEVER = never_started(1)

CASES = {
    # --- row 37 ------------------------------------------------------------------------------------------
    "a_hold_and_a_stop_cause": Case(
        [ran(1), CANCELLED_WHILE_LIVE, UNKNOWN_ASSIGNMENT], stop={"unknown_assignment"}
    ),
    "a_hold_only": Case(
        [ran(1), ran(2), WRONG_OUTCOME, lock_entry("run-9")],
        header={"evidence": [observed("run-2")]},
        holds=[("run-2", "execution_mismatch"), ("run-3", "completion_unproven"), ("run-9", "unknown_run")],
        gained=applied(1),
    ),
    "two_tuples": Case(
        [
            finished_entry(1, completion=completion(1, final=2)),
            finished_entry(1, completion=completion(1, final=3)),
            ran(2),
            ran(3),
        ],
        holds=[("run-1", "completion_conflict")],
        gained=applied(2, 3),
    ),
    "two_results": Case(
        [assignment_entry(1, commands=[done(1, 1), done(1, 2)]), ran(2), ran(3)],
        holds=[("run-1", "command_conflict")],
        gained=applied(2, 3),
    ),
    "two_results_in_two_entries": Case(
        [assignment_entry(1, commands=[done(1, 1)]), assignment_entry(1, commands=[done(1, 2)]), ran(2), ran(3)],
        holds=[("run-1", "command_conflict")],
        gained=applied(2, 3),
    ),
    "pending_and_finished": Case(
        [assignment_entry(1, state="pending"), finished_entry(1), ran(2), ran(3)],
        holds=[("run-1", "execution_mismatch")],
        gained=applied(2, 3),
    ),
    "an_orphan_of_an_unknown_binding": Case(
        [orphan(command_entry("c-9")), ran(2), ran(3)], stop={"unknown_binding"}
    ),
    "an_orphan_of_a_known_binding": Case(
        [orphan(done(1)), ran(2), ran(3)],
        holds=[("run-1", "holder_record_missing")],
        gained=applied(2, 3),
    ),
    "a_failed_scan_naming_a_foreign_id": Case(
        [ran(1)], header={"scan": "failed", "catalogue": "cat-other"}, stop={"catalogue_mismatch"}
    ),
    # --- step 6: ownership -------------------------------------------------------------------------------
    "another_installations_entry": Case([ran(1)], header=NODE_B, holds=[("run-1", "conflicting_copy")]),
    "another_installations_command": Case(
        [ran(1, commands=[done(1), done(4)]), ran(2), ran(3)],
        holds=[("run-4", "conflicting_copy")],
        gained=applied(1, 2, 3),
    ),
    "another_installations_watermark": Case(
        [ran(1), ran(2), ran(3)],
        header={"watermarks": [{"run": "run-4", "epoch": 1, "position": 0}]},
        holds=[("run-4", "conflicting_copy")],
        gained=applied(1, 2, 3),
    ),
    "another_runs_holder": Case(
        [ran(1), ran(2), ran(3)],
        header={"evidence": [observed("run-1", "other", "a-2")]},
        holds=[("run-1", "conflicting_copy")],
        gained=applied(2, 3),
    ),
    "another_installations_run_locked": Case(
        [ran(1), ran(2), ran(3), lock_entry("run-4")],
        holds=[("run-4", "conflicting_copy")],
        gained=applied(1, 2, 3),
    ),
    "another_catalogues_stamp": Case(
        [ran(1, catalogue="cat-other"), ran(2), ran(3)],
        holds=[("run-1", "conflicting_copy")],
        gained=applied(2, 3),
    ),
    # --- step 7: locks without a record, observations, command entries ------------------------------------
    "a_lock_of_a_sent_assignment": Case(
        [lock_entry("run-1"), ran(2), ran(3)], holds=[("run-1", "unexplained_lock")], gained=applied(2, 3)
    ),
    "a_lock_of_an_accepted_assignment": Case(
        [lock_entry("run-1"), ran(2), ran(3)],
        before=(("accepted", 1), ("settled", 1)),
        holds=[("run-1", "holder_record_missing")],
        gained=applied(2, 3),
    ),
    "another_run_roots_holder": Case(
        [lock_entry("run-1", "other_root", "x-1"), ran(2), ran(3)],
        holds=[("run-1", "conflicting_copy")],
        gained=applied(2, 3),
    ),
    "an_observation_beside_a_finished_record": Case(
        [ran(1), ran(2), ran(3)],
        header={"evidence": [observed("run-1")]},
        holds=[("run-1", "execution_mismatch")],
        gained=applied(2, 3),
    ),
    "an_unreadable_command_entry": Case(
        [ran(1, commands=[{"command": "c-1", "state": "unreadable", "binding": None, "reply": None}]), ran(2), ran(3)],
        holds=[("run-1", "command_unproven")],
        gained=applied(2, 3),
    ),
    # --- step 8: missing records ------------------------------------------------------------------------
    "an_accepted_assignment_without_a_record": Case(
        [ran(2), ran(3)],
        before=(("accepted", 1),),
        holds=[("run-1", "holder_record_missing")],
        gained=applied(2, 3),
    ),
    "a_completion_pending_without_a_record": Case(
        [ran(2), ran(3)],
        before=(("accepted", 1), ("completion_pending", 1)),
        holds=[("run-1", "holder_record_missing")],
        gained=applied(2, 3),
    ),
    "a_settled_assignment_without_a_record": Case(
        [ran(2), ran(3)], before=(("accepted", 1), ("settled", 1)), gained=applied(2, 3)
    ),
    "another_installations_missing_record": Case(
        [ran(1), ran(2), ran(3)], before=(("accepted", 4),), gained=applied(1, 2, 3)
    ),
    "an_orphan_of_a_settled_assignment": Case(
        [orphan(done(1)), ran(2), ran(3)],
        before=(("settled", 1),),
        holds=[("run-1", "holder_record_missing")],
        gained=applied(2, 3),
    ),
    # --- step 9: every entry's own causes ----------------------------------------------------------------
    "own_causes_beside_an_earlier_one": Case(
        [ran(1, completion=completion(1, outcome="failed"), lock=UNIDENTIFIED), ran(2), ran(3)],
        before=(("answered", "c-1", 7),),
        holds=[("run-1", "command_conflict"), ("run-1", "completion_unproven"), ("run-1", "execution_mismatch")],
        gained=applied(2, 3),
    ),
    "own_causes_of_another_catalogues_entry": Case(
        [ran(1, catalogue="cat-other", completion=completion(1, outcome="failed", final=1)), ran(2), ran(3)],
        before=(("events", 1, 2), ("answered", "c-1", 7)),
        holds=[
            ("run-1", "command_conflict"),
            ("run-1", "completion_conflict"),
            ("run-1", "completion_unproven"),
            ("run-1", "conflicting_copy"),
        ],
        gained=applied(2, 3),
    ),
    "own_causes_of_an_unknown_assignment_of_another_catalogue": Case(
        [
            ran(
                1,
                catalogue="cat-other",
                assignment="a-nowhere",
                completion={**completion(1, outcome="failed"), "assignment": "a-nowhere"},
                commands=[],
            ),
            ran(2),
            ran(3),
        ],
        # the catalogue's events of run-1 are another assignment's: no final is below them
        before=(("events", 1, 2),),
        holds=[("run-1", "completion_unproven"), ("run-1", "conflicting_copy")],
        gained=applied(2, 3),
    ),
    "an_ambiguous_launcher_of_another_catalogues_entry": Case(
        [assignment_entry(1, catalogue="cat-other", launcher=launcher("ambiguous")), ran(2), ran(3)],
        holds=[("run-1", "conflicting_copy"), ("run-1", "launch_ambiguous")],
        gained=applied(2, 3),
    ),
    "a_result_unequal_to_the_committed_one": Case(
        [ran(1), ran(2), ran(3)],
        before=(("answered", "c-1", 7),),
        holds=[("run-1", "command_conflict")],
        gained=applied(2, 3),
    ),
    "a_result_equal_to_the_committed_one": Case(
        [ran(1), ran(2), ran(3)], before=(("answered", "c-1", 1),), gained=(*applied(1, 2, 3)[:2], {"c-2", "c-3"})
    ),
    "a_tuple_of_another_assignment": Case(
        [ran(1, completion=completion(2)), ran(2), ran(3)],
        holds=[("run-1", "completion_unproven")],
        gained=applied(2, 3),
    ),
    "a_final_below_the_committed_position": Case(
        [ran(1, completion=completion(1, final=1)), ran(2), ran(3)],
        before=(("events", 1, 2),),
        holds=[("run-1", "completion_conflict")],
        gained=applied(2, 3),
    ),
    "a_final_below_the_buffered_events": Case(
        [ran(1, buffered={"first": 1, "last": 2}), ran(2), ran(3)],
        holds=[("run-1", "completion_conflict")],
        gained=applied(2, 3),
    ),
    "a_never_started_tuple_after_events": Case(
        [NEVER, ran(2), ran(3)],
        before=(("events", 1, 2),),
        holds=[("run-1", "completion_conflict"), ("run-1", "completion_unproven")],
        gained=applied(2, 3),
    ),
    "a_never_started_tuple": Case(
        [NEVER, ran(2), ran(3)],
        gained=({"a-1", "a-2", "a-3"}, {"a-1", "a-2", "a-3"}, {"c-2", "c-3"}),
    ),
}


@pytest.mark.parametrize("order", [1, -1], ids=["forward", "backward"])
@pytest.mark.parametrize("case", CASES)
def test_mixed_manifest(world, case: str, order: int) -> None:
    one = CASES[case]
    for step, *arguments in one.before:
        getattr(world, step)(*arguments)
    before = world.state()

    admission = world.send(hello(one.entries[::order], **one.header))

    assert admission.outcome == ("stopped" if one.stop else "admitted")
    assert world.stop == one.stop
    assert world.holds == one.holds
    gained = tuple(after - was for after, was in zip(world.state(), before, strict=True))
    assert gained == one.gained


# what an earlier step (5-8) already holds run-1 for: changes to its entry, the header, other entries, the cause
EARLIER = {
    "contradicted_by_a_second_entry": ({}, {}, [assignment_entry(1)], "execution_mismatch"),
    "another_catalogues_stamp": ({"catalogue": "cat-other"}, {}, [], "conflicting_copy"),
    "another_installations": ({}, NODE_B, [], "conflicting_copy"),
    "another_runs_holder": (
        {"lock": {"reading": "other", "holder": {"assignment": "a-2", "epoch": 2}}}, {}, [], "conflicting_copy"
    ),
    "an_unlisted_lock": ({"lock": UNIDENTIFIED}, {}, [], "execution_mismatch"),
    "a_lock_entry": ({}, {}, [lock_entry("run-1")], "execution_mismatch"),
    "an_observation": ({}, {"evidence": [observed("run-1")]}, [], "execution_mismatch"),
    "an_unreadable_command": (
        {"commands": [{"command": "c-1", "state": "unreadable", "binding": None, "reply": None}]},
        {},
        [],
        "command_unproven",
    ),
}


@pytest.mark.parametrize("earlier", EARLIER)
def test_a_launcher_disagreement_is_recorded_beside_any_earlier_hold(world, earlier: str):
    changes, header, others, cause = EARLIER[earlier]
    entry = ran(1, completion=completion(1, outcome="failed"), **changes)

    assert world.send(hello([entry, *others], **header)).outcome == "admitted"

    assert world.holds == sorted([("run-1", cause), ("run-1", "completion_unproven")])
    assert world.state() == NOTHING


def test_a_standing_hold_keeps_its_run_from_every_later_ordinary_entry(world):
    world.send(hello([ran(1), ran(2), ran(3)], evidence=[observed("run-1")]))
    before = world.state()

    assert world.send(hello([ran(1), ran(2), ran(3)], attempt=2)).outcome == "admitted"

    assert world.holds == [("run-1", "execution_mismatch")]
    assert world.state() == before


def test_the_applied_tuple_and_result_are_the_reported_ones(world):
    world.send(hello([ran(1), ran(2), ran(3)]))

    assert world.rows("SELECT * FROM completion_pending WHERE assignment_id = 'a-1'") == [
        ("a-1", "run-1", 1, "succeeded", "child", 0, codec.canonical_dumps(completion(1)).decode())
    ]
    assert world.rows("SELECT answer FROM command_bindings WHERE command_id = 'c-1'") == [('{"answer":"ok","result":1}',)]
    # a final of 0 is a whole history: the tuple settles as it commits
    assert world.rows("SELECT run_id, epoch, assignment_id, outcome, final_position FROM verdicts") == [
        (f"run-{n}", 1, f"a-{n}", "succeeded", 0) for n in (1, 2, 3)
    ]


# --- step 12: the welcome ---------------------------------------------------------------------------------


def position(n: int, at: int = 0) -> dict:
    return {"run": f"run-{n}", "epoch": 1, "position": at}


def test_the_welcome_carries_the_committed_positions_of_the_listed_assignments(world):
    world.events(1, 2)
    listed = [ran(1, completion=completion(1, final=2)), ran(2), ran(3, catalogue="cat-other")]

    welcome = world.send(hello([*listed, assignment_entry(4, node="node-b", installation="inst-b")])).welcome

    [(generation,)] = world.rows("SELECT generation FROM catalogue_meta")
    # not the other installation's, nor another catalogue's; a held run's are still committed history
    assert welcome == {
        "catalogue": manifests.CATALOGUE,
        "generation": generation,
        "positions": [position(1, 2), position(2)],
    }


def test_no_welcome_without_admission(world):
    assert world.send(hello(generation=99)).welcome is None
    assert world.send(hello(attempt=2)).welcome is None


# --- the observation's schema ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        None,
        {"run": "run-1"},
        {"run": "run-1", "lock": FREE},
        {"run": "run-1", "lock": {"reading": "own", "holder": {"assignment": "a-1", "epoch": 1}}},
    ],
)
def test_an_observation_that_is_not_one_makes_the_hello_unreadable(world, body):
    logged = {"id": 1, "kind": OBSERVATION_KIND, "body": body}
    assert world.send(hello(evidence=[logged])).outcome == "unreadable"
    assert world.holds == []
