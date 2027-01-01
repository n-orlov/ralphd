"""The oracles J5-J8 on record sets written by hand (PRD F): each passes a clean set and names what
is wrong in a violating one.

The catalogue is one run, assigned once on node-a. J5 is given a delivered frame and the causes
committed after it; J6 an ended engine and its verdict; J7 two looks at a held run; J8 the sends of
launch authority.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from ralphd.dist.protocol import codec
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.causes import Causes
from ralphd.testing.distfake.manifests import hello
from ralphd.testing.distfake.observer import Catalogue, Durable
from ralphd.testing.distfake.oracles import (
    Standing,
    Verdicts,
    j6_verdicts,
    j7_stop_and_holds,
    j8_abort_gate,
)

WORKER, LAUNCHER, CONTROLLER = "worker:node-a", "launcher:node-a", "controller"
TUPLE = {"assignment": "a-1", "epoch": 1, "outcome": "succeeded", "evidence": "child", "final": 0}
ASSIGNMENT = {
    "run": "run-1", "job": "job-1", "epoch": 1, "node": "node-a", "installation": "inst-a",
    "catalogue": "cat-1", "payload": b"{}", "sha256": "digest",
}
CATALOGUE = Catalogue(
    assignments={"a-1": ASSIGNMENT},
    catalogue_id="cat-1",
    generation=5,
    nodes={"node-a": "inst-a"},
    runs={"run-1": {"owner": "job-1", "node": "node-a", "installation": "inst-a"}},
    delivery={"a-1": "accepted"},
    issued={"a-1": 2},
)


def record(name: str, actor: str, **fields: Any) -> dict[str, Any]:
    admission = {"stop": (), "holds": {}, "aborts": (), "generation": 5, "commits": 7}
    return {"event": name, "actor": actor, "injected": False, "admission": admission, "n": 0, **fields}


def one_violation(found: list[str], *words: str) -> None:
    assert found, "the violating record set passed"
    assert any(all(word in problem for word in words) for problem in found), found


# ---- J5 ------------------------------------------------------------------------------------------------

LINK = record("link_acceptance", CONTROLLER, node="node-a", installation="inst-a", link=1, attempt=1)
# a second tuple, with another final, and a launcher that says the engine failed
SECOND = {
    "type": "finished", "link": 1, "attempt": 1, "number": 1, "run": "run-1",
    "tuple": {**TUPLE, "final": 1},
    "launcher": {"state": "exited", "outcome": "failed", "evidence": "child", "mark": None},
}
DELIVERED = record("delivery", CONTROLLER, type="finished", frame=SECOND)
PENDING = replace(CATALOGUE, pending={"a-1": TUPLE})
BOTH_CAUSES = ("completion_conflict", "completion_unproven")


def held(*causes: str, catalogue: Catalogue = PENDING) -> Durable:
    return Durable(replace(catalogue, holds={"run-1": causes} if causes else {}))


def judge(after: Durable, tap: tuple = (DELIVERED,), before: Catalogue = PENDING) -> list[str]:
    causes = Causes(before, (LINK,))
    return causes.observe(after, (LINK, *tap))


def test_j5_passes_the_causes_its_delivery_calls_for() -> None:
    assert judge(held(*BOTH_CAUSES)) == []
    assert judge(held(), tap=()) == []


@pytest.mark.parametrize("deleted", BOTH_CAUSES)
def test_oracle_requires_each_cause(deleted: str) -> None:
    """A changed tuple the launcher contradicts: the oracle fails with either of its causes gone."""
    kept = [cause for cause in BOTH_CAUSES if cause != deleted]
    one_violation(judge(held(*kept)), f"{deleted} of run run-1", "required")


@pytest.mark.parametrize("extra", ["unknown_run", "history_conflict", "launch_ambiguous"])
def test_oracle_refuses_extra_cause(extra: str) -> None:
    one_violation(judge(held(*BOTH_CAUSES, extra)), f"{extra} of run run-1", "no delivery permits it")


def a_hello(entries: list[dict[str, Any]], **header: Any) -> dict[str, Any]:
    """node-a's delivered hello, with no evidence but what `header` gives."""
    frame = codec.decode(hello(entries, **{"catalogue": "cat-1", "generation": 5, "attempt": 2, **header}))
    return record("delivery", CONTROLLER, type="hello", frame=frame)


HEALTHY = manifests.assignment_entry(
    1, installation="inst-a", catalogue="cat-1", generation=2, sha256="digest", job="job-1"
)
AMBIGUOUS = {**HEALTHY, "launcher": manifests.launcher("ambiguous")}


@pytest.mark.parametrize("dead", [LAUNCHER, "engine:a-1"])
@pytest.mark.parametrize("cause", ["launch_ambiguous", "execution_mismatch"])
def test_j5_permits_crash_ambiguity_only_of_a_manifest_after_a_launcher_or_engine_died(dead: str, cause: str) -> None:
    died = record("process_death", dead)

    def judged(*tap: dict[str, Any], also: str = cause) -> list[str]:
        return Causes(CATALOGUE).observe(held(also, catalogue=CATALOGUE), tap)

    assert judged(died, a_hello([HEALTHY])) == []
    one_violation(judged(a_hello([HEALTHY])), cause, "no delivery permits it")
    one_violation(judged(record("process_death", "launcher:node-b"), a_hello([HEALTHY])), cause)
    one_violation(judged(died, a_hello([HEALTHY]), also="history_conflict"), "history_conflict")
    # a frame carries no launcher or lock reading that could show it
    one_violation(judge(held(*BOTH_CAUSES, cause), tap=(died, DELIVERED)), cause, "no delivery permits it")


# deliveries D.3 lets nothing be read of, each after the launcher's death: what they would prove, read
UNREAD = {
    "a_hello_of_an_old_attempt": (a_hello([AMBIGUOUS]), {"attempts": {"inst-a": 2}}),
    "a_hello_with_an_unknown_field": (a_hello([AMBIGUOUS], unknown=1), {}),
    "a_hello_whose_entry_the_schema_refuses": (a_hello([{**AMBIGUOUS, "unknown": 1}]), {}),
    "a_hello_with_a_bad_digest": (a_hello([AMBIGUOUS], digest="0"), {}),
    "a_hello_of_a_failed_scan": (a_hello([AMBIGUOUS], scan="failed"), {}),
    "another_identitys_hello": (a_hello([AMBIGUOUS], identity="inst-z"), {}),
}


@pytest.mark.parametrize("case", sorted(UNREAD))
def test_j5_neither_requires_nor_permits_a_cause_of_a_hello_that_is_not_admitted(case: str) -> None:
    delivery, catalogue = UNREAD[case]
    before = replace(CATALOGUE, **catalogue)
    tap = (record("process_death", LAUNCHER), delivery)
    assert Causes(before).observe(Durable(before), tap) == []
    for cause in ("launch_ambiguous", "execution_mismatch"):
        one_violation(Causes(before).observe(held(cause, catalogue=before), tap), cause, "no delivery permits it")


def events_frame(**changes: Any) -> dict[str, Any]:
    """An `events` frame that proves a stop cause (an epoch never issued) when it is read at all."""
    return {
        "type": "events", "link": 1, "attempt": 1, "number": 1, "run": "run-1", "epoch": 2, "assignment": "a-1",
        "events": [{"seq": 1, "content": 1}], **changes,
    }


# P.3's classes before `stop_evidence`, and the numbered repeat P.11 takes no second time
UNREAD_FRAMES = {
    "no_frame_at_all": {},
    "an_unknown_field": events_frame(unknown=1),
    "a_missing_field": {name: value for name, value in events_frame().items() if name != "events"},
    "a_number_of_another_type": events_frame(epoch=True),
    "no_link_id": events_frame(link="1"),
    "a_link_id_that_only_compares_equal": events_frame(link=True),
    "a_superseded_link": events_frame(link=7),
    "a_superseded_attempt": events_frame(attempt=9),
    "a_type_a_worker_does_not_send": {"type": "event_ack", "link": 1, "attempt": 1, "run": "run-1", "epoch": 2,
                                      "position": 1, "generation": 1},
    "a_report_of_no_known_kind": {"type": "evidence", "link": 1, "attempt": 1, "number": 1, "id": 1, "kind": "other",
                                  "body": {"run": "run-1", "epoch": 2, "assignment": "a-1", "case": "x"}},
    "a_report_whose_body_the_schema_refuses": {
        "type": "evidence", "link": 1, "attempt": 1, "number": 1, "id": 1, "kind": "history_unavailable",
        "body": {"run": "run-1", "epoch": 2, "assignment": "a-1", "case": "x", "unknown": 1},
    },
}


@pytest.mark.parametrize("stopped", [(), ("gen_ahead",)], ids=["running", "stopped"])
@pytest.mark.parametrize("case", sorted(UNREAD_FRAMES))
def test_j5_reads_no_evidence_in_a_frame_of_an_earlier_class(case: str, stopped: tuple[str, ...]) -> None:
    before = replace(CATALOGUE, stop=stopped)
    delivered = record("delivery", CONTROLLER, frame=UNREAD_FRAMES[case])
    assert Causes(before, (LINK,)).observe(Durable(before), (LINK, delivered)) == []
    wrongly = replace(before, stop=(*stopped, "unknown_assignment"))
    one_violation(Causes(before, (LINK,)).observe(Durable(wrongly), (LINK, delivered)), "unknown_assignment")
    # the frame alone made the difference
    read = record("delivery", CONTROLLER, frame=events_frame())
    one_violation(Causes(before, (LINK,)).observe(Durable(before), (LINK, read)), "unknown_assignment", "required")
    # under the stop its contradiction of the known assignment is recorded beside the stop cause
    both = replace(wrongly, holds={"run-1": ("execution_mismatch",)} if stopped else {})
    assert Causes(before, (LINK,)).observe(Durable(both), (LINK, read)) == []


def test_j5_reads_nothing_of_a_repeat_or_of_a_link_that_ended() -> None:
    clean = record("delivery", CONTROLLER, frame=events_frame(epoch=1))
    after = replace(CATALOGUE, events={("run-1", 1): ((1, "1"),)}, cursors={("run-1", 1): 1})
    ended = record("link_end", CONTROLLER, node="node-a", installation="inst-a", link=1, attempt=1)
    unequal = record("delivery", CONTROLLER, frame=events_frame())
    for tap in ((LINK, clean, unequal), (LINK, ended, unequal)):
        assert Causes(CATALOGUE, (LINK,)).observe(Durable(after), tap) == []
    second = record("delivery", CONTROLLER, frame=events_frame(number=2))
    one_violation(Causes(CATALOGUE, (LINK,)).observe(Durable(after), (LINK, clean, second)), "unknown_assignment")


def controller_killed(commits: int, *, raised: int | None = None) -> dict[str, Any]:
    """The controller's death, `commits` transactions after any earlier record, `raised` of which (all
    unless given) wrote something."""
    died = record("process_death", CONTROLLER)
    died["admission"]["commits"] += commits
    died["admission"]["generation"] += commits if raised is None else raised
    return died


def uncounted(*tap: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    """The records of a catalogue whose transactions are not counted."""
    return tuple({**one, "admission": {**one["admission"], "commits": 0}} for one in tap)


@pytest.fixture(params=[tuple, lambda tap: uncounted(*tap)], ids=["counted", "by_generation"])
def told(request):
    """A tap whose records tell how many transactions committed, or the generation alone."""
    return request.param


def test_j5_judges_a_delivery_the_controller_died_in_by_what_it_committed(told) -> None:
    """All of a commit or none of it, whichever causes are there, and only in the delivery it died in."""
    before, after = told((DELIVERED, controller_killed(0))), told((DELIVERED, controller_killed(1)))
    assert judge(held(), tap=before) == []
    assert judge(held(*BOTH_CAUSES), tap=after) == []
    one_violation(judge(held(), tap=after), BOTH_CAUSES[0], "required")
    one_violation(judge(held(BOTH_CAUSES[0]), tap=after), BOTH_CAUSES[1], "required")
    one_violation(judge(held(BOTH_CAUSES[0]), tap=before), BOTH_CAUSES[0], "no delivery permits it")
    one_violation(judge(held(), tap=told((DELIVERED, record("process_death", WORKER)))), "required")
    # a second delivery reached the controller, so the first had committed
    acked = record("delivery", CONTROLLER, frame={"type": "link_ack", "link": 1, "attempt": 1, "dispositions": []})
    one_violation(judge(held(), tap=told((DELIVERED, acked, controller_killed(0)))), "required")


def test_j5_judges_how_far_a_delivery_that_released_kept_frames_came(told) -> None:
    """Number 2 is kept until number 1: each is a commit of its own."""
    kept = record("delivery", CONTROLLER, frame={**SECOND, "number": 2})
    first = record("delivery", CONTROLLER, frame=events_frame(epoch=1, events=[{"seq": 2, "content": 1}]))
    came = [held(), held("history_conflict"), held("history_conflict", *BOTH_CAUSES)]
    for commits, committed in enumerate(came):
        assert judge(committed, tap=told((kept, first, controller_killed(commits)))) == []
    one_violation(judge(held(), tap=told((kept, first, controller_killed(1)))), "history_conflict", "required")
    second_alone = held(*BOTH_CAUSES)
    one_violation(judge(second_alone, tap=told((kept, first, controller_killed(2)))), "history_conflict", "required")
    one_violation(judge(second_alone, tap=told((kept, first, controller_killed(1)))), "no delivery permits it")


def test_j5_counts_a_commit_that_wrote_nothing() -> None:
    """Number 1 writes nothing, and number 2 nothing where the controller lost the causes it owes: the
    count tells that it committed. The generation tells of a commit that wrote."""
    live = {"type": "live", "link": 1, "attempt": 1, "number": 1, "run": "run-1", "epoch": 1, "assignment": "a-1"}
    kept, first = record("delivery", CONTROLLER, frame={**SECOND, "number": 2}), record("delivery", CONTROLLER, frame=live)
    for commits in (0, 1):
        assert judge(held(), tap=(kept, first, controller_killed(commits, raised=0))) == []
    one_violation(judge(held(), tap=(kept, first, controller_killed(2, raised=0))), BOTH_CAUSES[0], "required")
    one_violation(judge(held(), tap=uncounted(kept, first, controller_killed(2, raised=1))), BOTH_CAUSES[0], "required")


@pytest.mark.parametrize("committed", [False, True])
def test_j5_owes_nothing_of_a_hello_the_controller_died_before_committing(told, committed: bool) -> None:
    """Once its one transaction is there, all the hello calls for is owed."""
    after = replace(CATALOGUE, attempts={"inst-a": 2} if committed else {})
    killed = controller_killed(int(committed))
    causes = Causes(CATALOGUE)
    assert causes.observe(Durable(after), told((hello_of_an_empty_scan(generation=5), killed))) == []
    assert bool(causes.drain_end(Durable(after))) is committed
    stopping = Causes(CATALOGUE).observe(Durable(after), told((hello_of_an_empty_scan(generation=9), killed)))
    if committed:
        one_violation(stopping, "gen_ahead", "required")
    else:
        assert stopping == []


def test_j5_refuses_a_lost_cause() -> None:
    before = replace(PENDING, holds={"run-1": ("launch_ambiguous",)})
    one_violation(judge(held(*BOTH_CAUSES), before=before), "launch_ambiguous", "is gone")


def hello_of_an_empty_scan(*, generation: int) -> dict[str, Any]:
    """node-a's delivered hello that lists nothing."""
    return a_hello([], generation=generation)


def test_j5_refuses_a_hold_beside_the_stop_a_hello_commits() -> None:
    delivery = hello_of_an_empty_scan(generation=9)
    stopped = replace(CATALOGUE, stop=("gen_ahead",))
    causes = Causes(CATALOGUE)
    assert causes.observe(Durable(stopped), (delivery,)) == []
    also_held = replace(stopped, holds={"run-1": ("holder_record_missing",)})
    one_violation(Causes(CATALOGUE).observe(Durable(also_held), (delivery,)), "holder_record_missing")


def acquired(actor: str, event: str = "lock_acquire") -> dict[str, Any]:
    return record(event, actor, run="run-1", run_dir="/root-a/run-1")


def cancelled() -> dict[str, Any]:
    return record(
        "launcher_disposition", LAUNCHER, verb="write", assignment="a-1", run="run-1", run_dir="/root-a/run-1",
        state="cancelled", effect=None, command=None,
    )


def test_j5_refuses_a_never_started_state_written_under_anothers_lock() -> None:
    free = (acquired("holder:x"), acquired("holder:x", "lock_release"), acquired(LAUNCHER), cancelled())
    assert judge(held(), tap=free) == []
    one_violation(judge(held(), tap=(acquired("holder:x"), cancelled())), "wrote cancelled", "holder:x")


@pytest.mark.parametrize("holder", ["engine:a-0", "holder:x"])
def test_j5_refuses_a_resumed_grant_while_the_run_lock_is_held(holder: str) -> None:
    resumed = replace(
        CATALOGUE, assignments={"a-0": ASSIGNMENT, "a-1": {**ASSIGNMENT, "epoch": 2}},
    )
    after = Durable(resumed, installations={"/root-a": "inst-a"})
    grant = record("grant", WORKER, assignment="a-1")
    released = (acquired(holder), acquired(holder, "lock_release"), grant)
    assert Causes(resumed).observe(after, released) == []
    own = (acquired("engine:a-1"), grant)
    assert Causes(resumed).observe(after, own) == []
    one_violation(Causes(resumed).observe(after, (acquired(holder), grant)), "granted the resumed a-1", holder)


def test_j5_refuses_an_accepted_attempt_no_higher_than_an_earlier_one() -> None:
    again = record("link_acceptance", CONTROLLER, node="node-a", installation="inst-a", link=2, attempt=2)
    assert judge(held(), tap=(again,)) == []
    stale = record("link_acceptance", CONTROLLER, node="node-a", installation="inst-a", link=2, attempt=1)
    one_violation(judge(held(), tap=(stale,)), "accepted at attempt 1")


def test_j5_owes_a_running_assignments_missing_record_at_the_drains_end() -> None:
    causes = Causes(CATALOGUE)
    assert causes.observe(Durable(CATALOGUE), (hello_of_an_empty_scan(generation=5),)) == []
    one_violation(causes.drain_end(Durable(CATALOGUE)), "holder_record_missing", "drain's end")
    assert causes.drain_end(held("holder_record_missing", catalogue=CATALOGUE)) == []


@pytest.mark.parametrize("sent_as", ["event_ack", "welcome"])
def test_j5_owes_the_hold_of_a_position_above_the_engines_events(sent_as: str) -> None:
    """Due at the drain's end, reported or not; a worker that died before logging it lost it."""
    event = {"record": "event", "assignment": "a-1", "epoch": 1, "at": 0.0, "seq": 1, "content": 1}

    WELCOME = {
        "type": "welcome", "link": 1, "attempt": 1, "version": 1, "catalogue": "cat-1", "generation": 5,
        "positions": [],
    }

    def handed(frame: dict[str, Any]) -> dict[str, Any]:
        return record("delivery", WORKER, type=frame["type"], frame=frame)

    def given(position: int, **changes: Any) -> tuple[dict[str, Any], ...]:
        one = {"run": "run-1", "epoch": 1, "position": position}
        if sent_as == "welcome":
            return (handed({**WELCOME, "positions": [one], **changes}),)
        ack = {"type": "event_ack", "link": 1, "attempt": 1, **one, "generation": 5, **changes}
        return (handed(WELCOME), handed(ack))

    def owed(*tap: dict[str, Any]) -> list[str]:
        ran = Durable(CATALOGUE, engines={("/root-a", "run-1"): (event,)}, installations={"/root-a": "inst-a"})
        causes = Causes(CATALOGUE)
        assert causes.observe(ran, tap) == []
        return causes.drain_end(ran)

    assert owed(*given(1)) == []
    one_violation(owed(*given(2)), "history_conflict", "drain's end")
    assert owed(*given(2), record("process_death", WORKER)) == []
    logged = record("evidence_write", WORKER, kind="ack_refusal")
    one_violation(owed(*given(2), logged, record("process_death", WORKER)), "history_conflict")
    # nothing is read of another link's frame, nor of one the codec refuses
    dialled = record("send", WORKER, type="hello", frame={"type": "hello", "attempt": 1})
    one_violation(owed(dialled, *given(2)), "history_conflict")
    assert owed(dialled, *given(2, attempt=2)) == [] and owed(*given(2, unknown=1)) == []
    assert owed(*given(1), *given(2, link=7)[-1:]) == []


# ---- J6 ------------------------------------------------------------------------------------------------


def engine(name: str, assignment: str = "a-1", **fields: Any) -> dict[str, Any]:
    return {"record": name, "assignment": assignment, "epoch": 1, "at": 0.0, **fields}


RAN = (engine("start", pid=7), engine("lock"), engine("exit", outcome="succeeded"))
VERDICT = {"assignment": "a-1", "outcome": "succeeded", "final": 0, "tuple": TUPLE, "generation": 4}
SETTLED = replace(CATALOGUE, verdicts={("run-1", 1): VERDICT})


def settled(catalogue: Catalogue = SETTLED, records: tuple = RAN, **launched: Any) -> Durable:
    state = {"assignment": "a-1", "state": "exited", "outcome": "succeeded", **launched}
    return Durable(
        catalogue, engines={("/root-a", "run-1"): records}, installations={"/root-a": "inst-a"},
        launched={"a-1": state},
    )


def verdict_of(outcome: str, evidence: str) -> Catalogue:
    tup = {**TUPLE, "outcome": outcome, "evidence": evidence}
    return replace(CATALOGUE, verdicts={("run-1", 1): {**VERDICT, "outcome": outcome, "tuple": tup}})


NEVER = verdict_of("aborted", "cancelled")

J6 = {
    "no_engine_ran": (settled(records=(engine("start"),)), ("no engine of a-1 ran",)),
    "another_outcome_than_the_engines": (settled(verdict_of("failed", "child")), ("exited succeeded",)),
    "a_killed_engine_said_to_succeed": (settled(records=RAN[:2] + (engine("kill"),)), ("killed",)),
    "an_end_before_the_engines_last_event": (
        settled(records=(*RAN[:2], engine("event", seq=1, content={}), RAN[2])), ("after 0 events", "ended after 1"),
    ),
    "the_engine_still_lives": (settled(records=RAN[:2]), ("lives",)),
    "the_launcher_has_no_exit": (settled(state="live"), ("the launcher has a-1 as live",)),
    "a_cancelled_launch_that_ran": (settled(NEVER, state="cancelled"), ("engine of a-1 ran",)),
    "a_never_started_form_without_its_disposition": (
        settled(NEVER, records=(), state="refused"), ("has a-1 as refused",),
    ),
    "a_never_started_outcome": (
        settled(verdict_of("failed", "cancelled"), records=(), state="cancelled"), ("which is aborted",),
    ),
    "another_epoch_than_issued": (
        settled(replace(SETTLED, verdicts={("run-1", 2): VERDICT})), ("not issued at that epoch",),
    ),
    "no_evidence": (settled(verdict_of("succeeded", "none")), ("shows nothing",)),
}


@pytest.mark.parametrize("case", sorted(J6))
def test_j6_names_a_verdict_the_engine_did_not_give(case: str) -> None:
    durable, words = J6[case]
    one_violation(j6_verdicts([durable]), *words)


def test_j6_passes_true_verdicts() -> None:
    assert j6_verdicts([settled(), settled()]) == []
    assert j6_verdicts([settled(NEVER, records=(), state="cancelled")]) == []
    killed = settled(verdict_of("failed", "child"), records=RAN[:2] + (engine("kill"),), outcome="failed")
    assert j6_verdicts([killed]) == []
    signal = record("launcher_disposition", LAUNCHER, assignment="a-1", effect="signalled")
    aborted = settled(verdict_of("aborted", "child"), records=RAN[:2] + (engine("kill"),), outcome="aborted")
    assert j6_verdicts([aborted], (signal,)) == []


@pytest.mark.parametrize("later", ["gone", "changed"])
def test_j6_keeps_a_committed_verdict_as_it_was_first_seen(later: str) -> None:
    verdicts = Verdicts()
    assert verdicts.observe(settled()) == []
    other = replace(CATALOGUE) if later == "gone" else replace(
        SETTLED, verdicts={("run-1", 1): {**VERDICT, "final": 3}}
    )
    one_violation(verdicts.observe(settled(other)), later)


# ---- J7 ------------------------------------------------------------------------------------------------

HELD = replace(CATALOGUE, holds={"run-1": ("launch_ambiguous",)}, held_since={"run-1": 6})
STOPPED = replace(CATALOGUE, stop=("gen_ahead",), stopped_since=6)
BINDING = {
    "run": "run-1", "epoch": 1, "assignment": "a-1", "kind": "note", "arguments": "{}", "answer": None,
    "generation": 5,
}
BOUND = replace(HELD, bindings={"c-1": BINDING})

GAINS = {
    "assignments": {"assignments": {"a-1": ASSIGNMENT, "a-2": {**ASSIGNMENT, "epoch": 2}}},
    "tuples": {"pending": {"a-1": TUPLE}},
    "verdicts": {"verdicts": {("run-1", 1): VERDICT}},
    "position": {"cursors": {("run-1", 1): 1}},
    "events": {"events": {("run-1", 1): ((1, "{}"),)}},
    "commands": {"bindings": {"c-1": BINDING}},
    "delivery states": {"delivery": {"a-1": "sent"}},
    "row": {"runs": {"run-1": {"owner": "job-2", "node": "node-a", "installation": "inst-a"}}},
}


def looks(*catalogues: Catalogue) -> list[Durable]:
    return [Durable(one) for one in catalogues]


@pytest.mark.parametrize("under", [HELD, STOPPED], ids=["a_hold", "the_stop"])
@pytest.mark.parametrize("part", sorted(GAINS))
def test_j7_names_what_a_held_or_stopped_run_gains(part: str, under: Catalogue) -> None:
    assert j7_stop_and_holds(looks(under, under)) == []
    one_violation(j7_stop_and_holds(looks(under, replace(under, **GAINS[part]))), f"changed its {part}")


def test_j7_names_a_new_answer_under_a_hold() -> None:
    answered = replace(BOUND, bindings={"c-1": {**BINDING, "answer": "{}"}})
    one_violation(j7_stop_and_holds(looks(BOUND, answered)), "changed its answers")


def test_j7_compares_the_look_before_the_hold_with_the_look_that_holds() -> None:
    assert j7_stop_and_holds(looks(CATALOGUE, HELD)) == []
    one_violation(j7_stop_and_holds(looks(CATALOGUE, replace(HELD, cursors={("run-1", 1): 1}))), "position")


def test_j7_passes_the_run_row_of_an_unknown_runs_hold() -> None:
    row = {"owner": None, "node": None, "installation": None}
    unknown = replace(CATALOGUE, runs={**CATALOGUE.runs, "run-9": row}, holds={"run-9": ("unknown_run",)})
    assert j7_stop_and_holds(looks(CATALOGUE, unknown)) == []


@pytest.mark.parametrize("under", [HELD, STOPPED], ids=["a_hold", "the_stop"])
def test_j7_names_a_lifted_hold_or_stop(under: Catalogue) -> None:
    one_violation(j7_stop_and_holds(looks(under, CATALOGUE)), "was lifted")


COMMITS = {
    "verdict": {"verdicts": {("run-1", 1): {**VERDICT, "generation": 6}}},
    "assignment": {"issued": {"a-1": 7}},
    "command": {"bindings": {"c-1": {**BINDING, "generation": 6}}},
}


@pytest.mark.parametrize("under", [HELD, STOPPED], ids=["a_hold", "the_stop"])
@pytest.mark.parametrize("what", sorted(COMMITS))
def test_j7_checks_each_ordinary_commits_own_generation(what: str, under: Catalogue) -> None:
    """Judged from one look, when the hold and the commit were never seen apart."""
    earlier = replace(under, verdicts={("run-1", 1): VERDICT}, bindings={"c-1": BINDING})
    assert Standing().observe(Durable(earlier)) == []
    one_violation(Standing().observe(Durable(replace(earlier, **COMMITS[what]))), what, "held or stopped since 6")


def test_j7_names_a_start_asked_for_under_a_hold_with_no_authority_since_the_restart() -> None:
    admission = {"stop": (), "holds": {"run-1": ("launch_ambiguous",)}, "aborts": ()}
    asked = record("start_request", WORKER, assignment="a-1", run="run-1", epoch=1)
    asked["admission"] = admission
    delivered = record("delivery", WORKER, type="assignment", frame={"assignment": "a-1"})
    restarted = record("process_start", WORKER)
    assert Standing().observe(Durable(HELD), (restarted, delivered, asked)) == []
    one_violation(Standing().observe(Durable(HELD), (delivered, restarted, asked)), "asked to start a-1", "a hold")


# ---- J8 ------------------------------------------------------------------------------------------------


def authority(event: str, frame_type: str, *aborts: str) -> dict[str, Any]:
    admission = {"stop": (), "holds": {}, "aborts": aborts}
    return {**record(event, CONTROLLER, type=frame_type, frame={"assignment": "a-1"}), "admission": admission}


def test_j8_passes_authority_sent_before_an_abort_binds() -> None:
    other = authority("send", "assignment", "a-2")
    command = authority("send", "command", "a-1")
    assert j8_abort_gate((authority("send", "assignment"), other, command)) == []


@pytest.mark.parametrize("event", ["send", "retransmission"])
@pytest.mark.parametrize("frame_type", ["assignment", "resend"])
def test_j8_names_authority_sent_after_an_abort_bound(event: str, frame_type: str) -> None:
    one_violation(j8_abort_gate((authority(event, frame_type, "a-1"),)), frame_type, "a-1", "abort bound")
