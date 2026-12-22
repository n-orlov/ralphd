"""The oracles J1-J4 on record sets written by hand (PRD F): each passes a clean set and names what
is wrong in a violating one.

The clean set is one run, assigned once, whose engine ran two events and one `note` and ended with a
verdict. Every violating set is that one with a single thing changed.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from ralphd.testing.distfake.observer import Catalogue, Durable
from ralphd.testing.distfake.oracles import (
    Epochs,
    j1_one_launch,
    j2_one_stream,
    j3_commands_once,
    j4_epochs,
)

WORKER, LAUNCHER, CONTROLLER = "worker:node-a", "launcher:node-a", "controller"
ASSIGNMENT = {
    "run": "run-1", "job": "job-1", "epoch": 1, "node": "node-a", "installation": "inst-a",
    "catalogue": "cat-1", "payload": b"{}", "sha256": "digest",
}
BINDING = {
    "run": "run-1", "epoch": 1, "assignment": "a-1", "kind": "note", "arguments": "{}",
    "answer": '{"answer":"ok","result":1}',
}
CATALOGUE = Catalogue(
    assignments={"a-1": ASSIGNMENT},
    owners={"run-1": "job-1"},
    bindings={"c-1": BINDING},
    events={("run-1", 1): ((1, '{"n":1}'), (2, '{"n":2}'))},
    cursors={("run-1", 1): 2},
    verdicts={("run-1", 1): {"assignment": "a-1", "outcome": "succeeded", "final": 2}},
)


def engine(record: str, assignment: str = "a-1", epoch: int = 1, **fields: Any) -> dict[str, Any]:
    return {"record": record, "assignment": assignment, "epoch": epoch, "at": 0.0, **fields}


ENGINE = (
    engine("start", pid=7),
    engine("lock"),
    engine("event", seq=1, content={"n": 1}),
    engine("command", command="c-1", kind="note", count=1),
    engine("event", seq=2, content={"n": 2}),
    engine("exit", outcome="succeeded"),
)


def durable(catalogue: Catalogue = CATALOGUE, records: tuple = ENGINE, **changes: Any) -> Durable:
    found = Durable(
        catalogue, engines={("/root-a", "run-1"): records}, marks={("run-1", 1): 2},
        launched={"a-1": {"state": "exited"}},
    )
    return replace(found, **changes)


def event(name: str, actor: str, **fields: Any) -> dict[str, Any]:
    return {"event": name, "actor": actor, "injected": False, "admission": {"stop": (), "holds": {}}, **fields}


def frame(name: str, actor: str, sent_as: str, admission: dict | None = None, /, **fields: Any) -> dict[str, Any]:
    found = event(name, actor, type=sent_as, frame={"type": sent_as, **fields})
    return {**found, "admission": admission or found["admission"]}


ASSIGNED = {
    "run": "run-1", "assignment": "a-1", "job": "job-1", "epoch": 1, "node": "node-a", "installation": "inst-a",
    "catalogue": "cat-1", "payload": "{}", "sha256": "digest",
}
COMMANDED = {"command": "c-1", "run": "run-1", "epoch": 1, "assignment": "a-1", "kind": "note", "arguments": "{}"}


def admission(command: str = "c-1", **changes: Any) -> dict[str, Any]:
    fields = {
        "command": command, "assignment": "a-1", "run": "run-1", "epoch": 1, "kind": "note", "state": "live",
        "superseded": False, "admitted": True, "answer": None, "failed": False,
    }
    return event("admission", WORKER, **{**fields, **changes})


def result(command: str = "c-1", answer: str = "ok", value: Any = 1) -> dict[str, Any]:
    return frame("send", WORKER, "result", command=command, answer=answer, result=value)


TAP = (
    event("process_start", WORKER),
    frame("send", CONTROLLER, "assignment", **ASSIGNED),
    frame("delivery", WORKER, "assignment", **ASSIGNED),
    event("start_request", WORKER, assignment="a-1", run="run-1", epoch=1),
    event("spawn", LAUNCHER, assignment="a-1", run="run-1", epoch=1, pid=7),
    frame("send", CONTROLLER, "command", **COMMANDED),
    frame("delivery", WORKER, "command", **COMMANDED),
    admission(),
    result(),
    frame("delivery", CONTROLLER, "result", command="c-1", answer="ok", result=1),
)


def numbered(records: tuple) -> tuple:
    return tuple({**one, "n": n} for n, one in enumerate(records))


def one_violation(found: list[str], *words: str) -> None:
    assert found, "the violating record set passed"
    assert any(all(word in problem for word in words) for problem in found), found


def test_every_oracle_passes_the_clean_record_set() -> None:
    tap = numbered(TAP)
    assert j1_one_launch(durable(), tap) == []
    assert j2_one_stream(durable()) == []
    assert j3_commands_once(durable(), tap) == []
    assert j4_epochs([CATALOGUE, CATALOGUE], tap) == []


# ---- J1 ------------------------------------------------------------------------------------------------

J1 = {
    "spawned_twice": (ENGINE, TAP + (TAP[4],), ("spawned twice",)),
    "started_twice": (ENGINE + (engine("start", pid=8), engine("lock_refused")), TAP, ("spawned twice",)),
    "two_on_the_lock": (
        (engine("start"), engine("lock"), engine("start", "a-2", 2), engine("lock", "a-2", 2)),
        TAP,
        ("a-2 took the lock while a-1 held it",),
    ),
    "no_authority_since_the_restart": (
        ENGINE, TAP[:3] + (event("process_start", WORKER),) + TAP[3:], ("no authority",),
    ),
    "no_authority_at_all": (ENGINE, TAP[:2] + TAP[3:], ("no authority",)),
    "assignment_under_a_hold": (
        ENGINE,
        TAP + (frame("send", CONTROLLER, "resend", {"stop": (), "holds": {"run-1": ("x",)}}, **ASSIGNED),),
        ("resend of run run-1", "a hold"),
    ),
    "assignment_under_the_stop": (
        ENGINE,
        TAP + (frame("send", CONTROLLER, "assignment", {"stop": ("x",), "holds": {}}, **ASSIGNED),),
        ("assignment of run run-1", "the stop"),
    ),
}


@pytest.mark.parametrize("case", sorted(J1))
def test_j1_names_a_second_launch(case: str) -> None:
    records, tap, words = J1[case]
    one_violation(j1_one_launch(durable(records=records), numbered(tap)), *words)


def test_j1_counts_an_injected_copy_apart() -> None:
    spawn = {**TAP[4], "actor": "launcher:node-b", "injected": True}
    copy = (engine("start", pid=9), engine("lock"), engine("exit", outcome="succeeded"))
    both = durable(engines={("/root-a", "run-1"): ENGINE, ("/root-b", "run-1"): copy})
    assert j1_one_launch(both, numbered(TAP + (spawn,))) == []
    one_violation(j1_one_launch(both, numbered(TAP)), "spawned twice")
    one_violation(j1_one_launch(both, numbered(TAP)), "2 run roots")


def test_j1_allows_a_retransmission_and_another_runs_hold() -> None:
    held = {"stop": (), "holds": {"run-2": ("x",)}}
    again = frame("retransmission", CONTROLLER, "assignment", {"stop": (), "holds": {"run-1": ("x",)}}, **ASSIGNED)
    other = frame("send", CONTROLLER, "resend", held, **ASSIGNED)
    assert j1_one_launch(durable(), numbered(TAP + (again, other))) == []


# ---- J2 ------------------------------------------------------------------------------------------------


def history(*events: tuple[int, str], cursor: int | None = None, final: int | None = 2) -> Catalogue:
    verdicts = {} if final is None else {("run-1", 1): {"assignment": "a-1", "outcome": "failed", "final": final}}
    return replace(
        CATALOGUE, events={("run-1", 1): events}, cursors={("run-1", 1): len(events) if cursor is None else cursor},
        verdicts=verdicts,
    )


FIRST, SECOND = (1, '{"n":1}'), (2, '{"n":2}')
J2 = {
    "a_gap": (durable(history(SECOND, final=None)), "not positions"),
    "other_content": (durable(history(FIRST, (2, '{"n":3}'))), "position 2 is not what the engine wrote"),
    "nothing_wrote_it": (durable(records=()), "not what the engine wrote"),
    "past_the_mark": (durable(marks={("run-1", 1): 1}), "past the mark 1"),
    "no_mark": (durable(marks={}), "past the mark 0"),
    "cursor_over_a_missing_event": (durable(history(FIRST, cursor=2, final=None)), "the cursor is 2"),
    "verdict_over_a_part": (durable(history(FIRST, final=1)), "1 committed of 2"),
    "verdict_of_another_final": (durable(history(FIRST, SECOND, final=3)), "final 3"),
    "verdict_over_an_uncertain_tail": (
        durable(records=ENGINE + (engine("event", seq=3, content={"n": 3}),)), "2 committed of 3",
    ),
}


@pytest.mark.parametrize("case", sorted(J2))
def test_j2_names_a_broken_stream(case: str) -> None:
    records, words = J2[case]
    one_violation(j2_one_stream(records), words)


def test_j2_allows_a_prefix_without_a_verdict() -> None:
    assert j2_one_stream(durable(history(FIRST, final=None))) == []


# ---- J3 ------------------------------------------------------------------------------------------------


def commanded(answer: str | None, kind: str = "note", value: Any = None) -> Catalogue:
    record = None if answer is None else f'{{"answer":"{answer}","result":{"null" if value is None else value}}}'
    return replace(CATALOGUE, bindings={"c-1": {**BINDING, "kind": kind, "answer": record}})


WITHOUT = tuple(one for one in ENGINE if one["record"] != "command")
LIVE = (engine("start"), engine("lock"))
PLAIN = TAP[:8]  # as far as the admission, no answer yet
ABORTED = (*TAP[:5], admission(kind="abort", state="pending"))


def abort(answer: str, effect: str | None, **changes: Any) -> Durable:
    effects = {} if effect is None else {("a-1", "c-1"): {"effect": effect}}
    return durable(commanded(answer, "abort"), WITHOUT, effects=effects, **changes)


def refused(answer: str, frame_type: str, state: str = "finished", kind: str = "note") -> tuple:
    brought = frame("delivery", WORKER, frame_type, **{**COMMANDED, "kind": kind})
    return (*TAP[:5], brought, admission(admitted=False, state=state, answer=answer, kind=kind))


J3 = {
    "two_answers": (durable(), TAP + (result(answer="indeterminate", value=None),), "2 answers"),
    "the_committed_answer_differs": (durable(commanded("ok", value=2)), TAP, "2 answers"),
    "applied_twice": (durable(records=ENGINE + (ENGINE[3],)), TAP, "applied 2 times"),
    "applied_after_the_exit": (durable(records=WITHOUT + (ENGINE[3],)), TAP, "after the engine ended"),
    "applied_by_another_engine": (
        durable(records=(engine("command", "a-2", command="c-1", kind="note"),)), TAP, "another assignment",
    ),
    "applied_unbound": (durable(replace(CATALOGUE, bindings={})), TAP, "bound to nothing"),
    "admitted_while_pending": (durable(), PLAIN[:7] + (admission(state="pending"),), "admitted with"),
    "abort_admitted_when_finished": (
        durable(records=WITHOUT), (admission(kind="abort", state="finished"),), "admitted with",
    ),
    "admitted_superseded": (durable(), PLAIN[:7] + (admission(superseded=True),), "superseded"),
    "ok_never_applied": (durable(records=WITHOUT), TAP, "never applied"),
    "superseded_after_applying": (durable(commanded("superseded")), PLAIN, "was applied"),
    "engine_gone_without_a_spawn": (durable(commanded("engine_gone"), ()), (), "no engine"),
    "superseded_to_a_command_at_finished": (
        durable(commanded("superseded"), WITHOUT), refused("superseded", "command"), "command frame at a finished",
    ),
    "a_note_answered_as_an_abort": (durable(commanded("stopped"), WITHOUT), PLAIN, "no answer of a note"),
    "an_abort_answered_as_a_note": (abort("ok", None), ABORTED, "no answer of a abort"),
    "cancelled_without_its_effect": (abort("cancelled", "none"), ABORTED, "effect record says none"),
    "stopped_after_not_acted": (abort("stopped", "not_acted"), ABORTED, "effect record says not_acted"),
    "indeterminate_never_begun": (durable(commanded("indeterminate"), LIVE), TAP[:5], "nothing that leaves it"),
    "indeterminate_while_it_runs": (durable(commanded("indeterminate"), LIVE), PLAIN, "nothing that leaves it"),
    "abort_indeterminate_with_a_sure_effect": (abort("indeterminate", "signalled"), ABORTED, "nothing that leaves"),
}


@pytest.mark.parametrize("case", sorted(J3))
def test_j3_names_a_command_answered_or_applied_wrongly(case: str) -> None:
    records, tap, words = J3[case]
    one_violation(j3_commands_once(records, numbered(tap)), words)


def test_j3_counts_one_effect_over_every_abort_of_an_assignment() -> None:
    records = abort("cancelled", "cancelled")
    bindings = {**records.catalogue.bindings, "c-2": records.catalogue.bindings["c-1"]}
    effects = {**records.effects, ("a-1", "c-2"): {"effect": "cancelled"}}
    both = replace(records, catalogue=replace(records.catalogue, bindings=bindings), effects=effects)
    one_violation(j3_commands_once(both, numbered(ABORTED)), "ended by 2 aborts")


ALLOWED = {
    "the_same_answer_again": (durable(), TAP + (result(), result())),
    "engine_gone_at_a_finished_record": (
        durable(commanded("engine_gone"), WITHOUT), refused("engine_gone", "command"),
    ),
    "superseded_to_a_lookup_at_finished": (
        durable(commanded("superseded"), WITHOUT), refused("superseded", "lookup"),
    ),
    "cancelled_by_its_own_effect": (abort("cancelled", "cancelled"), ABORTED),
    "stopped_by_its_own_effect": (abort("stopped", "signalled"), ABORTED),
    "already_exited_after_a_signal": (abort("already_exited", "signalled"), ABORTED),
    "indeterminate_after_a_restart": (
        durable(commanded("indeterminate"), LIVE), PLAIN + (event("process_start", WORKER),),
    ),
    "indeterminate_after_a_failed_begin": (
        durable(commanded("indeterminate"), LIVE), PLAIN + (admission(failed=True),),
    ),
    "indeterminate_once_the_engine_is_gone": (durable(commanded("indeterminate"), WITHOUT), PLAIN),
    "indeterminate_with_an_ambiguous_launcher": (
        durable(commanded("indeterminate"), LIVE, launched={"a-1": {"state": "ambiguous"}}), PLAIN,
    ),
    "indeterminate_with_an_uncertain_effect": (abort("indeterminate", "uncertain"), ABORTED),
    "an_injected_answer": (durable(), TAP + ({**result(answer="superseded", value=None), "injected": True},)),
}


@pytest.mark.parametrize("case", sorted(ALLOWED))
def test_j3_allows_what_the_evidence_gives(case: str) -> None:
    records, tap = ALLOWED[case]
    assert j3_commands_once(records, numbered(tap)) == []


# ---- J4 ------------------------------------------------------------------------------------------------


def resumed(outcome: str | None, epoch: int = 2) -> Catalogue:
    verdicts = {} if outcome is None else {("run-1", 1): {"assignment": "a-1", "outcome": outcome, "final": 2}}
    return replace(
        CATALOGUE, assignments={"a-1": ASSIGNMENT, "a-2": {**ASSIGNMENT, "epoch": epoch}}, verdicts=verdicts
    )


def issued(**changes: Any) -> Catalogue:
    return replace(CATALOGUE, assignments={"a-1": {**ASSIGNMENT, **changes}})


J4 = {
    "an_epoch_skipped": ([resumed("failed", 3)], "has the epochs [1, 3]"),
    "an_epoch_twice": ([resumed("failed", 1)], "has the epochs [1, 1]"),
    "resumed_with_no_verdict": ([resumed(None)], "no verdict of epoch 1"),
    "resumed_after_success": ([resumed("succeeded")], "the verdict succeeded"),
    "a_payload_rewritten": ([CATALOGUE, issued(payload=b"[]")], "changed its payload"),
    "a_run_moved": ([CATALOGUE, issued(node="node-b", installation="inst-b")], "changed its installation, node"),
    "an_owner_replaced": ([CATALOGUE, replace(CATALOGUE, owners={"run-1": "job-2"})], "changed its owner"),
    "an_assignment_dropped": ([CATALOGUE, replace(CATALOGUE, assignments={})], "a-1 is gone"),
    "a_binding_rebound": (
        [CATALOGUE, replace(CATALOGUE, bindings={"c-1": {**BINDING, "arguments": '{"x":1}'}})], "changed its arguments",
    ),
    "a_binding_dropped": ([CATALOGUE, replace(CATALOGUE, bindings={})], "c-1 is gone"),
}


@pytest.mark.parametrize("case", sorted(J4))
def test_j4_names_an_epoch_out_of_order_and_a_record_changed(case: str) -> None:
    looks, words = J4[case]
    one_violation(j4_epochs(looks), words)


@pytest.mark.parametrize("outcome", ["failed", "aborted"])
def test_j4_allows_a_resume_and_an_answer_committed_later(outcome: str) -> None:
    unanswered = replace(CATALOGUE, bindings={"c-1": {**BINDING, "answer": None}})
    assert j4_epochs([unanswered, CATALOGUE, resumed(outcome)], numbered(TAP)) == []


J4_FRAMES = {
    "another_payload_sent": (frame("send", CONTROLLER, "resend", **{**ASSIGNED, "payload": "[]"}), "another payload"),
    "another_epoch_sent": (frame("send", CONTROLLER, "assignment", **{**ASSIGNED, "epoch": 2}), "another epoch"),
    "an_assignment_never_committed": (
        frame("send", CONTROLLER, "assignment", **{**ASSIGNED, "assignment": "a-9"}), "never committed",
    ),
    "a_binding_sent_otherwise": (
        frame("send", CONTROLLER, "lookup", **{**COMMANDED, "kind": "abort"}), "another kind",
    ),
}


@pytest.mark.parametrize("case", sorted(J4_FRAMES))
def test_j4_names_a_frame_that_differs_from_what_was_committed(case: str) -> None:
    sent, words = J4_FRAMES[case]
    looks = Epochs()
    assert looks.observe(CATALOGUE, numbered(TAP)) == []
    one_violation(looks.observe(CATALOGUE, (sent,)), words)
