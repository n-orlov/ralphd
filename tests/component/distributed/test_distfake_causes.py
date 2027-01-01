"""J5's predictions against the real controller: for each delivery the oracle requires and permits
exactly what the controller commits.

Manifests are the cases of the mixed-manifest matrix and each stop cause. Frames go through
`links.receive` on a current link of the seeded catalogue, out of order too.
"""

from __future__ import annotations

import contextlib
from typing import Any

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import assignments, links, manifest_transition
from ralphd.dist.controller.controller import Controller, NodeLink
from ralphd.dist.protocol import codec, frames, seam
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.causes import Causes
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.manifests import assignment_entry, completion, hello, launcher
from ralphd.testing.distfake.observer import Durable, Observer
from tests.component.distributed.test_dist_refusal_matrix_mixed import (  # noqa: F401  (world: fixture)
    CASES,
    World,
    world,
)

pytestmark = pytest.mark.component

CONTROLLER = "controller"


class Judged:
    """The catalogue of `world`, a J5 oracle over it, and the tap records the test writes."""

    def __init__(self, world: World, path) -> None:
        self.world = world
        self.observer = Observer(path / "catalogue.db")
        self.causes = Causes(self.observer.catalogue())
        self.tap: list[dict[str, Any]] = []
        self.controller = Controller(clock=FakeClock(), node_auth="none")

    def write(self, event: str, **fields: Any) -> None:
        self.tap.append({"event": event, "actor": CONTROLLER, "injected": False, **fields})

    def delivered(self, message: str) -> None:
        self.write("delivery", frame=codec.decode(message), admission=self.observer.admission())

    def look(self) -> list[str]:
        durable = Durable(self.observer.catalogue())
        return self.causes.observe(durable, self.tap) + self.causes.drain_end(durable)

    def hello(self, message: str) -> list[str]:
        self.delivered(message)
        admission = manifest_transition.apply_hello(self.world.ledger, message)
        if admission.outcome == "admitted":
            self.write(
                "link_acceptance", node=admission.manifest["name"], installation=admission.manifest["identity"], link=1,
                attempt=admission.manifest["attempt"],
            )
        return self.look()

    def link(self, attempt: int = 1) -> None:
        self.controller.links["inst-a"] = NodeLink(attempt, eligible=True, attempt=attempt, installation="inst-a", node="node-a")
        self.write("link_acceptance", node="node-a", installation="inst-a", link=attempt, attempt=attempt)

    def frame(self, frame_type: str, number: int | None = None, *, link: int = 1, attempt: int = 1, **fields: Any) -> list[str]:
        if number is not None:
            fields["number"] = number
        message = frames.encode_frame(frame_type, link=link, attempt=attempt, **fields).decode()
        self.delivered(message)
        links.receive(self.controller, self.world.ledger, "node-a", "inst-a", message)
        return self.look()

    def committed(self) -> tuple[list[str], list[tuple[str, str]]]:
        return sorted(self.world.stop), [tuple(one) for one in self.world.holds]


@pytest.fixture
def judged(world, tmp_path):  # noqa: F811
    one = Judged(world, tmp_path)
    yield one
    one.observer.close()


@pytest.mark.parametrize("order", [1, -1], ids=["forward", "backward"])
@pytest.mark.parametrize("case", sorted(CASES))
def test_j5_predicts_each_manifest_of_the_mixed_matrix(world, tmp_path, case, order) -> None:  # noqa: F811
    scenario = CASES[case]
    for method, *arguments in scenario.before:
        getattr(world, method)(*arguments)
    judged = Judged(world, tmp_path)
    assert judged.hello(hello(scenario.entries[::order], **scenario.header)) == []
    stop, holds = judged.committed()
    assert set(stop) == scenario.stop and holds == sorted(scenario.holds)
    judged.observer.close()


HEADERS = {
    "gen_ahead": {"generation": 99},
    "watermark_ahead": {"watermarks": [{"run": "run-1", "epoch": 1, "position": 4}]},
    "catalogue_mismatch": {"catalogue": "cat-other"},
    "unknown_assignment": {"watermarks": [{"run": "run-1", "epoch": 2, "position": 0}]},
    "unknown_binding": {"evidence": [{"id": 1, "kind": "unknown_binding", "body": {}}]},
}


@pytest.mark.parametrize("cause", sorted(HEADERS))
def test_j5_predicts_each_stop_and_nothing_after_it(judged, cause) -> None:
    assert judged.hello(hello([], **HEADERS[cause])) == []
    assert judged.committed() == ([cause], [])
    assert judged.hello(hello([], attempt=2, generation=99)) == []  # refused: nothing more is read
    assert judged.committed() == ([cause], [])


REFUSED = {
    "an_unregistered_name": {"name": "node-z"},
    "another_identity": {"identity": "inst-z"},
    "a_bad_digest": {"digest": "0", "generation": 99},
    "an_old_attempt": {"attempt": 1, "generation": 99},
}


@pytest.mark.parametrize("case", sorted(REFUSED))
def test_j5_requires_nothing_of_a_hello_step_1_refuses(judged, case) -> None:
    if case == "an_old_attempt":
        assert judged.hello(hello([assignment_entry(1)])) == []
    assert judged.hello(hello([], **REFUSED[case])) == []
    assert judged.committed()[0] == []


# --- frames ------------------------------------------------------------------------------------------------

RUN_1 = {"run": "run-1", "epoch": 1, "assignment": "a-1"}


def events(*pairs: tuple[int, int]) -> dict[str, Any]:
    return {**RUN_1, "events": [{"seq": seq, "content": content} for seq, content in pairs]}


def finished(**changes: Any) -> dict[str, Any]:
    reading = launcher("exited", outcome="succeeded", evidence="child")
    return {"run": "run-1", "tuple": completion(1, **changes), "launcher": reading}


def result(command: str = "c-1", value: int = 1, **changes: Any) -> dict[str, Any]:
    return {**RUN_1, "command": command, "answer": "ok", "result": value, "source": "engine", **changes}


def report(kind: str, **body: Any) -> dict[str, Any]:
    return {"id": 1, "kind": kind, "body": {"run": "run-1", "epoch": 1, "case": "x", **body}}


# name -> (the frames in order, the stop, the holds)
FRAMES: dict[str, tuple[list[tuple[str, dict[str, Any]]], list[str], list[tuple[str, str]]]] = {
    "a_clean_run": (
        [("accepted", RUN_1), ("events", events((1, 1), (2, 2))), ("result", result()), ("finished", finished(final=2))],
        [], [],
    ),
    "a_gap": ([("events", events((2, 2)))], [], [("run-1", "history_conflict")]),
    "other_content": (
        [("events", events((1, 1))), ("events", events((1, 9)))], [], [("run-1", "history_conflict")],
    ),
    "above_a_pending_final": (
        [("finished", finished(final=1)), ("events", events((1, 1), (2, 2)))], [], [("run-1", "history_conflict")],
    ),
    "a_second_tuple_the_launcher_contradicts": (
        [("finished", finished(final=2)), ("finished", finished(final=3, outcome="failed"))],
        [], [("run-1", "completion_conflict"), ("run-1", "completion_unproven")],
    ),
    "a_final_below_the_committed_position": (
        [("events", events((1, 1), (2, 2))), ("finished", finished(final=1))],
        [], [("run-1", "completion_conflict")],
    ),
    "another_installations_assignment": (
        [("accepted", {"run": "run-4", "epoch": 1, "assignment": "a-4"})], [], [("run-4", "conflicting_copy")],
    ),
    "another_run_than_the_assignments": (
        [("accepted", {**RUN_1, "run": "run-2"})], [], [("run-1", "execution_mismatch")],
    ),
    "an_unequal_result": (
        [("result", result(value=1)), ("result", result(value=2))], [], [("run-1", "command_conflict")],
    ),
    "a_result_of_an_unbound_id": ([("result", result("c-9"))], ["unknown_binding"], []),
    "an_unknown_assignment": ([("accepted", {**RUN_1, "assignment": "a-9"})], ["unknown_assignment"], []),
    "a_position_query_of_an_epoch_never_issued": (
        [("position_query", {"run": "run-1", "epoch": 2})], ["unknown_assignment"], [],
    ),
    "unavailable_history": (
        [("evidence", report("history_unavailable", assignment="a-1"))], [], [("run-1", "history_unavailable")],
    ),
    "a_refused_resume": (
        [("evidence", report("stale_epoch_live", assignment="a-1"))], [], [("run-1", "stale_epoch_live")],
    ),
    "a_refused_position": (
        [("evidence", report("ack_refusal", position=4))], [], [("run-1", "history_conflict")],
    ),
    "under_the_stop_both_are_recorded": (
        [("result", result("c-9")), ("events", events((2, 2))), ("accepted", {**RUN_1, "assignment": "a-9"})],
        ["unknown_assignment", "unknown_binding"], [("run-1", "history_conflict")],
    ),
    "a_held_run_is_still_judged": (
        [("events", events((2, 2))), ("finished", finished(evidence=None))],
        [], [("run-1", "completion_unproven"), ("run-1", "history_conflict")],
    ),
}


@pytest.mark.parametrize("case", sorted(FRAMES))
def test_j5_predicts_each_frame(judged, case) -> None:
    sent, stop, holds = FRAMES[case]
    judged.link()
    numbers = 0
    for kind, fields in sent:
        number = None
        if frames.is_numbered(kind):
            number = numbers = numbers + 1
        assert judged.frame(kind, number, **fields) == [], kind
    assert judged.committed() == (stop, holds)


def test_j5_judges_a_held_back_frame_when_its_link_reaches_it(judged) -> None:
    judged.link()
    assert judged.frame("events", 3, **events((3, 3))) == []
    assert judged.frame("events", 2, **events((2, 2))) == []
    assert judged.committed() == ([], [])
    assert judged.frame("events", 1, **events((1, 1))) == []  # all three commit, with no gap
    assert judged.committed() == ([], [])
    assert judged.world.rows("SELECT cursor FROM event_cursors") == [(3,)]
    assert judged.frame("events", 5, **events((9, 9))) == []
    assert judged.frame("events", 4, **events((5, 5))) == []  # the gap is due only now, at 4
    assert judged.committed() == ([], [("run-1", "history_conflict")])


def test_j5_predicts_every_stop_cause_of_one_entry(judged) -> None:
    """An assignment never issued, and in its record a command never bound."""
    binding = {"run": "run-1", "epoch": 1, "assignment": "a-9", "kind": "note", "arguments": "{}", "principal": {"id": "local", "name": "local"}}
    unbound = manifests.command_entry("c-9", binding=binding)
    assert judged.hello(hello([assignment_entry(1, assignment="a-9", commands=[unbound])])) == []
    assert judged.committed() == (["unknown_assignment", "unknown_binding"], [])


def test_j5_puts_the_codecs_refusal_before_the_stop_evidence_of_a_frame(judged) -> None:
    """D.3 row 36: a frame of an epoch never issued, with a field its type does not have."""
    judged.link()
    fields = {**events((1, 1)), "epoch": 2}
    named = frames.encode_frame("events", link=1, attempt=1, number=1, **fields).decode()
    refused = codec.canonical_dumps({**codec.decode(named), "unknown": 1}).decode()
    judged.delivered(refused)
    assert not links.receive(judged.controller, judged.world.ledger, "node-a", "inst-a", refused)
    assert judged.look() == [] and judged.committed() == ([], [])
    judged.world.write("INSERT INTO stop VALUES (1, 'unknown_assignment', '{}', 9)")
    assert judged.look() == ["J5: the stop's unknown_assignment was committed and no delivery permits it"]
    judged.world.write("DELETE FROM stop")
    judged.look()
    judged.delivered(named)
    links.receive(judged.controller, judged.world.ledger, "node-a", "inst-a", named)
    assert judged.look() == [] and judged.committed() == (["unknown_assignment"], [])


@pytest.mark.parametrize("cause", ["launch_ambiguous", "execution_mismatch"])
def test_j5_permits_no_crash_ambiguity_on_a_dropped_hello(judged, cause) -> None:
    """D.3 row 32: the same `hello` again, after its launcher died, drops and changes nothing."""
    first = hello([assignment_entry(1), assignment_entry(2), assignment_entry(3)])
    assert judged.hello(first) == []
    judged.tap.append({"event": "process_death", "actor": "launcher:node-a"})
    judged.delivered(first)
    assert manifest_transition.apply_hello(judged.world.ledger, first).outcome == "dropped"
    assert judged.look() == [] and judged.committed() == ([], [])
    judged.delivered(first)
    judged.world.write(f"INSERT INTO holds VALUES ('run-1', '{cause}', NULL, '{{}}', 9)")
    assert judged.look() == [f"J5: {cause} of run run-1 was committed and no delivery permits it"]
    judged.world.write("DELETE FROM holds")


class Killed(Exception):
    """The controller's process ends here."""


@pytest.mark.parametrize("committed", [False, True], ids=["before_the_commit", "after_the_commit"])
@pytest.mark.parametrize("sent", ["events", "hello"])
def test_j5_follows_a_controller_killed_in_a_delivery(judged, monkeypatch, sent, committed) -> None:
    """A gap in history, or a `hello` with an unknown run's lock: a hold each, in one commit."""
    transition = judged.world.ledger.transition

    def killed(decide):
        if committed:
            transition(decide)
        raise Killed

    held = [("run-1", "history_conflict") if sent == "events" else ("run-9", "unknown_run")]
    lock = {"entry": "lock", "run": "run-9", "lock": {"reading": "unidentified", "holder": None}}
    listed = [assignment_entry(n) for n in (1, 2, 3)]

    def deliver(attempt: int) -> list[str]:
        if sent == "hello":
            return judged.hello(hello([*listed, lock], attempt=attempt))
        judged.link(attempt)
        return judged.frame("events", 1, link=attempt, attempt=attempt, **events((2, 2)))

    with monkeypatch.context() as patch:
        patch.setattr(judged.world.ledger, "transition", killed)
        with pytest.raises(Killed):
            deliver(1)
    judged.write("process_death", admission=judged.observer.admission())
    assert judged.look() == [] and judged.committed() == ([], held if committed else [])

    judged.controller = Controller(clock=FakeClock(), node_auth="none")  # the next process is sent it again
    assert deliver(2) == [] and judged.committed() == ([], held)


@contextlib.contextmanager
def dying(monkeypatch, judged: Judged, commit: int, *, committed: bool):
    """The controller dies here in its `commit`-th transaction, before or just after it commits."""
    transition, begun = judged.world.ledger.transition, []

    def killed(decide):
        begun.append(decide)
        if len(begun) < commit:
            return transition(decide)
        if committed:
            transition(decide)
        raise Killed

    with monkeypatch.context() as patch:
        patch.setattr(judged.world.ledger, "transition", killed)
        with pytest.raises(Killed):
            yield
    judged.write("process_death", admission=judged.observer.admission())


def mended(judged: Judged) -> None:
    """Take the committed gap away again: `world` checks at its end that the catalogue is consistent."""
    judged.world.write("DELETE FROM events")
    judged.world.write("DELETE FROM event_cursors")


GAP = "J5: history_conflict of run run-1 was required and is not committed"


@pytest.mark.parametrize(
    "committed,lost,holds,cursors,found",
    [
        pytest.param(False, False, [], [], [], id="before_the_commit"),
        pytest.param(False, True, [], [], [], id="before_a_commit_that_loses_the_hold"),
        pytest.param(True, False, [("run-1", "history_conflict")], [], [], id="after_the_commit"),
        pytest.param(True, True, [], [(2,)], [GAP], id="after_a_commit_that_lost_the_hold"),
    ],
)
def test_j5_names_a_lost_hold_of_an_event_gap_though_the_controller_dies(
    judged, monkeypatch, committed, lost, holds, cursors, found
) -> None:
    """Event 2 with event 1 missing. A controller without the gap's guard commits it and holds nothing."""
    judged.link()
    with seam.disabled(*["seq_gap_is_contradiction"] * lost), dying(monkeypatch, judged, 1, committed=committed):
        judged.frame("events", 1, **events((2, 2)))
    assert judged.committed() == ([], holds) and judged.world.rows("SELECT cursor FROM event_cursors") == cursors
    assert judged.look() == found
    mended(judged)


@pytest.mark.parametrize("committed", [False, True], ids=["before_the_commit", "after_the_commit"])
@pytest.mark.parametrize("commit", [1, 2, 3, 4])
def test_j5_names_a_lost_hold_of_a_kept_frame_once_its_own_commit_is_made(judged, monkeypatch, commit, committed) -> None:
    """Numbers 2 to 4 are kept until number 1, and each of the four is a transaction of its own: 1 and 2
    write nothing (`live`), 3 is a gap whose hold is lost, 4 a report whose hold is lost, so that its
    transaction writes nothing either."""
    judged.link()
    lost = report("history_unavailable", assignment="a-1")
    for number, (kind, fields) in {4: ("evidence", lost), 3: ("events", events((2, 2))), 2: ("live", RUN_1)}.items():
        assert judged.frame(kind, number, **fields) == []
    stops, _ = assignments._REPORTS["history_unavailable"]
    monkeypatch.setitem(assignments._REPORTS, "history_unavailable", (stops, lambda *asked: []))
    with seam.disabled("seq_gap_is_contradiction"), dying(monkeypatch, judged, commit, committed=committed):
        judged.frame("live", 1, **RUN_1)
    made = commit if committed else commit - 1
    unavailable = "J5: history_unavailable of run run-1 was required and is not committed"
    assert judged.look() == [GAP] * (made >= 3) + [unavailable] * (made >= 4)
    assert judged.committed() == ([], [])
    mended(judged)


@pytest.mark.parametrize("committed", [False, True], ids=["before_the_commit", "after_the_commit"])
def test_j5_names_a_lost_hold_of_a_hello_though_the_controller_dies(judged, judging, monkeypatch, committed) -> None:
    lock = {"entry": "lock", "run": "run-9", "lock": {"reading": "unidentified", "holder": None}}
    monkeypatch.setattr(manifest_transition, "judge_entries", lambda view, manifest, holds: [])
    with dying(monkeypatch, judged, 1, committed=committed):
        judged.hello(hello([*(assignment_entry(n) for n in (1, 2, 3)), lock]))
    lost = ["J5: unknown_run of run run-9 was required and is not committed"]
    assert judged.look() == (lost if committed else [])
    # so says the watch over every test, which judged the same delivery
    assert [one.partition(": '")[0] for one in judging.found] == (lost if committed else [])
    judging.found.clear()


def test_j5_requires_nothing_of_a_superseded_links_frame(judged) -> None:
    judged.link()
    assert judged.frame("events", 1, link=7, **events((2, 2))) == []
    assert judged.committed() == ([], [])


def test_j5_refuses_a_cause_no_delivery_brought(judged) -> None:
    judged.world.write("INSERT INTO holds VALUES ('run-1', 'launch_ambiguous', NULL, '{}', 9)")
    assert judged.look() == ["J5: launch_ambiguous of run run-1 was committed and no delivery permits it"]
    judged.world.write("DELETE FROM holds")
    assert judged.look() == ["J5: launch_ambiguous of run run-1 is gone"]


def test_the_seeded_catalogue_reads_as_the_oracle_expects(judged) -> None:
    found = judged.observer.catalogue()
    assert found.catalogue_id == manifests.CATALOGUE and found.nodes == manifests.NODES
    assert found.delivery == dict.fromkeys(("a-1", "a-2", "a-3", "a-4"), "sent")
