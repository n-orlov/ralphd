"""The oracles J1-J4 on record sets written by hand (PRD F): each passes a clean set and names what
is wrong in a violating one.

The clean set is one run, assigned once, whose engine ran two events and one `note` and ended with a
verdict. Every violating set is that one with a single thing changed.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from ralphd.dist.protocol.engine_records import EMPTY_CHAIN, chain_hash
from ralphd.testing.distfake.observer import Catalogue, Durable
from ralphd.testing.distfake.oracles import (
    Epochs,
    Streams,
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


LINES = 16  # the bytes of the engine's two events
SOURCE = {"device": "1", "inode": "7", "length": LINES}
ONE = chain_hash(EMPTY_CHAIN, b'{"n":1}\n')
MARK = {**SOURCE, "count": 2, "chain": chain_hash(ONE, b'{"n":2}\n')}
MARK_OF_ONE = {**MARK, "length": LINES // 2, "count": 1, "chain": ONE}
ZERO_MARK = {**MARK, "length": 0, "count": 0, "chain": EMPTY_CHAIN}


def launched(state: str = "exited", outcome: str | None = None, mark: Any = None) -> dict[str, Any]:
    return {"a-1": {"assignment": "a-1", "state": state, "outcome": outcome, "mark": mark}}


def durable(catalogue: Catalogue = CATALOGUE, records: tuple = ENGINE, **changes: Any) -> Durable:
    found = Durable(
        catalogue, engines={("/root-a", "run-1"): records}, installations={"/root-a": "inst-a"},
        marks={("run-1", 1): MARK}, sources={("run-1", 1): SOURCE},
        launched=launched("exited", "succeeded", MARK),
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
        "superseded": False, "bound": "cat-1", "admitted": True, "answer": None, "failed": False,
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
    both = durable(
        engines={("/root-a", "run-1"): ENGINE, ("/root-b", "run-1"): copy},
        installations={"/root-a": "inst-a", "/root-b": "inst-b"},
    )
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


def marked(**changes: Any) -> Durable:
    """Both events committed with no verdict yet, under a mark with these fields changed."""
    return durable(history(FIRST, SECOND, final=None), marks={("run-1", 1): {**MARK, **changes}})


FIRST, SECOND = (1, '{"n":1}'), (2, '{"n":2}')
J2 = {
    "a_gap": (durable(history(SECOND, final=None)), "not positions"),
    "other_content": (durable(history(FIRST, (2, '{"n":3}'))), "position 2 is not what the engine wrote"),
    "nothing_wrote_it": (durable(records=()), "not what the engine wrote"),
    "past_the_mark": (durable(marks={("run-1", 1): MARK_OF_ONE}), "past the mark 1"),
    "no_mark": (durable(marks={}), "past the mark 0"),
    "past_a_mark_of_another_chain": (marked(chain=EMPTY_CHAIN), "by its chain it is not one"),
    "past_a_mark_of_the_chain_before": (marked(chain=ONE), "by its chain it is not one"),
    "past_a_mark_of_another_length": (marked(length=LINES + 1), "by its length it is not one"),
    "past_a_mark_that_counts_too_few": (marked(count=1), "past the mark 0, by its length and chain"),
    "past_a_mark_that_counts_too_many": (marked(count=3), "past the mark 0, it counts 3 events"),
    "past_the_mark_of_another_source": (marked(inode="8"), "past the mark 0, it is the mark of another source"),
    "verdict_of_an_empty_history_with_an_unverified_mark": (
        durable(
            history(final=0), (*ENGINE[:2], ENGINE[-1]), marks={("run-1", 1): {**ZERO_MARK, "chain": ONE}},
            sources={("run-1", 1): {**SOURCE, "length": 0}},
        ),
        "a mark that verifies nothing",
    ),
    "cursor_over_a_missing_event": (durable(history(FIRST, cursor=2, final=None)), "the cursor is 2"),
    "verdict_over_a_part": (durable(history(FIRST, final=1)), "1 committed of 2"),
    "verdict_of_another_final": (durable(history(FIRST, SECOND, final=3)), "final 3"),
    "verdict_over_an_event_more": (
        durable(records=ENGINE + (engine("event", seq=3, content={"n": 3}),)), "2 committed of 3",
    ),
    "verdict_over_a_partial_last_line": (
        durable(sources={("run-1", 1): {**SOURCE, "length": LINES + 6}}), "uncertain tail: 22 bytes of source, 16",
    ),
    "verdict_over_an_unmarked_tail_of_an_empty_history": (
        durable(
            history(final=0), (*ENGINE[:2], ENGINE[-1]), marks={("run-1", 1): ZERO_MARK},
            sources={("run-1", 1): {**SOURCE, "length": 6}},
        ),
        "uncertain tail: 6 bytes of source, 0",
    ),
    "verdict_with_no_mark": (
        durable(history(final=0), (*ENGINE[:2], ENGINE[-1]), marks={}, sources={("run-1", 1): {**SOURCE, "length": 0}}),
        "a source with no mark",
    ),
    "verdict_with_no_source": (durable(sources={}), "has no source"),
    "verdict_under_the_mark_of_another_source": (
        durable(marks={("run-1", 1): {**MARK, "inode": "8"}}), "the mark of another source",
    ),
}


@pytest.mark.parametrize("case", sorted(J2))
def test_j2_names_a_broken_stream(case: str) -> None:
    records, words = J2[case]
    one_violation(j2_one_stream(records), words)


J2_ALLOWED = {
    "a_prefix_without_a_verdict": durable(history(FIRST, final=None)),
    "a_prefix_that_is_all_the_mark_covers": durable(
        history(FIRST, final=None), marks={("run-1", 1): MARK_OF_ONE}
    ),
    "a_source_cut_short_under_its_mark": durable(
        history(FIRST, final=None), sources={("run-1", 1): {**SOURCE, "length": 3}}
    ),
    "nothing_committed_under_a_mark_of_another_chain": durable(
        history(final=None), marks={("run-1", 1): {**MARK, "chain": EMPTY_CHAIN}}
    ),
    "an_uncertain_tail_without_a_verdict": durable(
        history(FIRST, SECOND, final=None), sources={("run-1", 1): {**SOURCE, "length": LINES + 6}}
    ),
    "a_source_cut_short_after_its_verdict": durable(sources={("run-1", 1): {**SOURCE, "length": 3}}),
    "an_empty_source_with_its_zero_mark": durable(
        history(final=0), (*ENGINE[:2], ENGINE[-1]), marks={("run-1", 1): ZERO_MARK},
        sources={("run-1", 1): {**SOURCE, "length": 0}},
    ),
    "an_assignment_that_never_started": durable(history(final=0), (), marks={}, sources={}),
    "the_events_of_an_injected_copy": durable(
        engines={("/root-b", "run-1"): (*ENGINE[:2], engine("event", seq=1, content={"n": 9})),
                 ("/root-a", "run-1"): ENGINE,
                 ("/root-c", "run-1"): (*ENGINE[:2], engine("event", seq=3, content={"n": 9}))},
        installations={"/root-a": "inst-a", "/root-b": "inst-b", "/root-c": "inst-c"},
    ),
}


@pytest.mark.parametrize("case", sorted(J2_ALLOWED))
def test_j2_allows_a_certain_stream(case: str) -> None:
    assert j2_one_stream(J2_ALLOWED[case]) == []


BROKEN = {("run-1", 1): {**MARK, "chain": EMPTY_CHAIN}}


def test_j2_judges_a_position_by_the_mark_it_was_committed_under() -> None:
    looks = Streams()
    assert looks.observe(durable(history(FIRST, final=None), marks={("run-1", 1): MARK_OF_ONE})) == []
    assert looks.observe(durable(history(FIRST, final=None), marks=BROKEN)) == []  # broken after it
    for _ in range(2):  # and it stays wrong
        one_violation(
            looks.observe(durable(history(FIRST, SECOND, final=None), marks=BROKEN)), "2 events", "past the mark 1"
        )


def test_j2_judges_a_tail_by_the_look_its_verdict_is_first_seen_in() -> None:
    longer = {("run-1", 1): {**SOURCE, "length": LINES + 6}}
    looks = Streams()
    assert looks.observe(durable()) == []
    assert looks.observe(durable(marks=BROKEN, sources=longer)) == []  # both changed after it
    looks = Streams()
    assert looks.observe(durable(history(FIRST, SECOND, final=None), sources=longer)) == []
    one_violation(looks.observe(durable(sources=longer)), "uncertain tail")
    one_violation(looks.observe(durable()), "uncertain tail")


# ---- J3 ------------------------------------------------------------------------------------------------


def commanded(answer: str | None, kind: str = "note", value: Any = None) -> Catalogue:
    record = None if answer is None else f'{{"answer":"{answer}","result":{"null" if value is None else value}}}'
    return replace(CATALOGUE, bindings={"c-1": {**BINDING, "kind": kind, "answer": record}})


WITHOUT = tuple(one for one in ENGINE if one["record"] != "command")
LIVE = (engine("start"), engine("lock"))
PLAIN = TAP[:8]  # as far as the admission, no answer yet
ABORTED = (*TAP[:5], admission(kind="abort", state="pending"))


KILLED = (engine("start", pid=7), engine("lock"), engine("kill"))  # died, with no exit record
BY_SIGNAL = launched("exited", "aborted")
FAILED = launched("exited", "failed")


def acted(effect: str, acting: str | None = None) -> dict[str, Any]:
    return {"effect": effect, "acting": acting}


def abort(answer: str | None, effect: str | None, acting: str | None = None, /, **changes: Any) -> Durable:
    """The abort c-1, its own effect record, and the engine that exited `succeeded` by itself."""
    effects = {} if effect is None else {("a-1", "c-1"): acted(effect, acting)}
    other = changes.pop("others", {})
    records = changes.pop("records", WITHOUT)
    return durable(commanded(answer, "abort"), records, effects={**effects, **other}, **changes)


def disposed(effect: str | None, command: str = "c-1") -> dict[str, Any]:
    return event(
        "launcher_disposition", LAUNCHER, verb="stop", assignment="a-1", run="run-1", command=command, ok=True,
        state="live", effect=effect,
    )


UNSURE = {("a-1", "c-2"): acted("uncertain")}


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
    "admitted_before_the_binding": (durable(), PLAIN[:7] + (admission(bound=None),), "bound to no catalogue"),
    "admitted_superseded": (durable(), PLAIN[:7] + (admission(superseded=True),), "superseded"),
    "ok_never_applied": (durable(records=WITHOUT), TAP, "never applied"),
    "superseded_after_applying": (durable(commanded("superseded")), PLAIN, "was applied"),
    "engine_gone_without_a_spawn": (durable(commanded("engine_gone"), ()), (), "no engine"),
    "superseded_to_a_command_at_finished": (
        durable(commanded("superseded"), WITHOUT), refused("superseded", "command"), "command frame at a finished",
    ),
    "a_note_answered_as_an_abort": (durable(commanded("stopped"), WITHOUT), PLAIN, "no answer of a note"),
    "a_note_answered_already_exited": (durable(commanded("already_exited"), WITHOUT), PLAIN, "no answer of a note"),
    "refused_after_applying": (durable(commanded("refused")), PLAIN, "was applied"),
    "engine_gone_while_it_runs": (
        durable(commanded("engine_gone"), LIVE, launched=launched("live")), PLAIN, "its engine as live",
    ),
    "applied_after_the_verdict": (durable(records=ENGINE[:-1]), TAP, "settled with its engine not ended"),
    "two_meanings": (
        durable(), TAP + (frame("send", CONTROLLER, "command", **{**COMMANDED, "arguments": "[]"}),), "2 meanings",
    ),
    "begun_twice": (
        durable(), TAP[:8] + (event("process_start", WORKER), TAP[6], admission(), *TAP[8:]), "began 2 times",
    ),
    "admitted_for_a_lookup": (
        durable(), TAP[:6] + (frame("delivery", WORKER, "lookup", **COMMANDED), *TAP[7:]), "for a lookup frame",
    ),
    "refused_while_it_runs": (
        durable(commanded("superseded"), WITHOUT), refused("superseded", "command", "live"), "refused superseded with",
    ),
    "an_abort_refused_while_pending": (
        abort("superseded", None), refused("superseded", "command", "pending", "abort"), "refused superseded with",
    ),
    "engine_gone_to_a_lookup": (
        durable(commanded("engine_gone"), WITHOUT), refused("engine_gone", "lookup"), "for a lookup frame at a finished",
    ),
    "an_abort_superseded_at_finished": (
        abort("superseded", None), refused("superseded", "command", "finished", "abort"), "command frame at a finished",
    ),
    "an_abort_answered_as_a_note": (abort("ok", None), ABORTED, "no answer of an abort"),
    "cancelled_without_its_effect": (abort("cancelled", "none"), ABORTED, "effect record says none"),
    "cancelled_after_it_ran": (abort("cancelled", "cancelled"), ABORTED, "has the assignment as exited"),
    "stopped_after_not_acted": (abort("stopped", "not_acted"), ABORTED, "effect record says not_acted"),
    "stopped_while_it_runs": (
        abort("stopped", "signalled", records=LIVE, launched=launched("live")), ABORTED, "has the assignment as live",
    ),
    "stopped_after_success": (abort("stopped", "signalled"), ABORTED, "has the assignment as exited succeeded"),
    "stopped_after_failure": (
        abort("stopped", "signalled", records=KILLED, launched=FAILED), ABORTED, "has the assignment as exited failed",
    ),
    "stopped_against_the_exit_record": (
        abort("stopped", "signalled", launched=BY_SIGNAL), ABORTED, "its engine exited succeeded",
    ),
    "already_exited_while_it_runs": (
        abort("already_exited", "signalled", records=LIVE, launched=launched("live")), ABORTED, "the assignment as live",
    ),
    "already_exited_of_its_own_signal": (
        abort("already_exited", "signalled", records=KILLED, launched=BY_SIGNAL), ABORTED, "its signal ended the engine",
    ),
    "already_exited_of_a_signal_taken_for_a_failure": (
        abort("already_exited", "signalled", records=KILLED, launched=FAILED), ABORTED, "its signal ended the engine",
    ),
    "already_exited_after_cancelling": (
        abort("already_exited", "cancelled", launched=launched("cancelled")), ABORTED, "effect record says cancelled",
    ),
    "already_exited_with_an_uncertain_effect": (
        abort("already_exited", "uncertain"), ABORTED, "effect record says uncertain",
    ),
    "already_exited_beside_an_uncertain_acting_id": (
        abort("already_exited", "none", "c-2", others=UNSURE), ABORTED, "the acting id c-2 is uncertain",
    ),
    "already_exited_begun_and_never_asked": (abort("already_exited", None), ABORTED, "has no effect record"),
    "superseded_after_acting": (abort("superseded", "signalled"), ABORTED, "effect record says signalled"),
    "an_id_acted_again": (
        abort("already_exited", "none", launched=BY_SIGNAL, records=KILLED), ABORTED + (disposed("signalled"),),
        "gave c-1 the effects none, signalled",
    ),
    "two_ids_acted": (
        abort(None, "signalled", others={("a-1", "c-2"): acted("signalled")}), ABORTED, "2 aborts of assignment a-1 acted",
    ),
    "abort_indeterminate_beside_a_sure_acting_id": (
        abort("indeterminate", "none", "c-2", others={("a-1", "c-2"): acted("signalled")}), ABORTED, "nothing that leaves",
    ),
    "abort_indeterminate_for_the_uncertainty_of_another_id": (
        abort("indeterminate", "signalled", others=UNSURE), ABORTED, "nothing that leaves",
    ),
    "indeterminate_never_begun": (durable(commanded("indeterminate"), LIVE), TAP[:5], "nothing that leaves it"),
    "indeterminate_while_it_runs": (durable(commanded("indeterminate"), LIVE), PLAIN, "nothing that leaves it"),
    "abort_indeterminate_with_a_sure_effect": (abort("indeterminate", "signalled"), ABORTED, "nothing that leaves"),
}


@pytest.mark.parametrize("case", sorted(J3))
def test_j3_names_a_command_answered_or_applied_wrongly(case: str) -> None:
    records, tap, words = J3[case]
    one_violation(j3_commands_once(records, numbered(tap)), words)


def applied_at(
    run: str = "run-1", epoch: int = 1, assignment: str = "a-1", installation: str = "inst-a"
) -> Durable:
    """The clean set with c-1's one application at these coordinates, in the record its engine keeps
    there. The binding stays (run-1, epoch 1, a-1), issued to inst-a."""
    moved = engine("command", assignment, epoch, command="c-1", kind="note", count=1)
    if (run, installation) == ("run-1", "inst-a"):
        return durable(records=(*ENGINE[:3], moved, *ENGINE[4:]))
    return durable(
        records=WITHOUT, engines={("/root-a", "run-1"): WITHOUT, ("/root-x", run): (moved,)},
        installations={"/root-a": "inst-a", "/root-x": installation},
    )


NEVER_OURS = "J3: c-1 is answered ok and was never applied by its assignment's engine"
BY_ANOTHER_INSTALLATION = (
    "J3: c-1 was applied in run run-1 by installation inst-b, not the one its assignment was issued to"
)
OTHER_RUN = "J3: c-1 was applied in run run-2, not run run-1 of its binding"
OTHER_EPOCH = "J3: c-1 was applied in run run-1 at epoch 2, not epoch 1 of its binding"
OTHER_ASSIGNMENT = "J3: c-1 was applied by another assignment's engine, a-2's and not a-1's"

# case -> the one application's coordinates, and each diagnosis of them
OFF_BINDING = {
    "run": ({"run": "run-2"}, [OTHER_RUN]),
    "epoch": ({"epoch": 2}, [OTHER_EPOCH]),
    "assignment": ({"assignment": "a-2"}, [OTHER_ASSIGNMENT]),
    "installation": ({"installation": "inst-b"}, [BY_ANOTHER_INSTALLATION]),
    "run_and_epoch": (
        {"run": "run-2", "epoch": 2},
        [OTHER_RUN, "J3: c-1 was applied in run run-2 at epoch 2, not epoch 1 of its binding"],
    ),
}


def test_j3_credits_an_application_at_its_binding() -> None:
    assert j3_commands_once(applied_at(), numbered(TAP)) == []


@pytest.mark.parametrize("case", list(OFF_BINDING))
def test_j3_never_credits_an_application_outside_its_binding(case: str) -> None:
    coordinates, diagnoses = OFF_BINDING[case]
    found = j3_commands_once(applied_at(**coordinates), numbered(TAP))
    assert [one for one in found if "settled with" not in one] == [*diagnoses, NEVER_OURS]


@pytest.mark.parametrize("case", list(OFF_BINDING))
def test_j3_names_an_application_outside_its_binding_beside_one_at_it(case: str) -> None:
    coordinates, diagnoses = OFF_BINDING[case]
    elsewhere = applied_at(**coordinates).engines
    key = ("/root-x", coordinates.get("run", "run-1"))
    moved = elsewhere.get(key) or (elsewhere["/root-a", "run-1"][3],)
    engines = {("/root-a", "run-1"): ENGINE, ("/root-x", key[1]): moved}
    installations = {"/root-a": "inst-a", "/root-x": coordinates.get("installation", "inst-a")}
    found = j3_commands_once(durable(engines=engines, installations=installations), numbered(TAP))
    assert [one for one in found if "settled with" not in one] == [*diagnoses, "J3: c-1 was applied 2 times"]


@pytest.mark.parametrize("case", list(OFF_BINDING))
def test_j3_holds_an_application_outside_its_binding_against_a_negative_answer(case: str) -> None:
    records = applied_at(**OFF_BINDING[case][0])
    bindings = commanded("superseded").bindings
    records = replace(records, catalogue=replace(records.catalogue, bindings=bindings))
    one_violation(j3_commands_once(records, numbered(PLAIN)), "answered superseded and was applied")


def test_j3_takes_no_application_of_a_binding_whose_assignment_the_catalogue_does_not_hold() -> None:
    records = durable(replace(CATALOGUE, assignments={}, verdicts={}))
    found = j3_commands_once(records, numbered(TAP))
    assert "J3: c-1 was applied in run run-1 by installation inst-a, not the one its assignment was issued to" in found
    assert NEVER_OURS in found


# an engine of a-1 that is not the one issued: in another run's dir, or at another epoch
NOT_ITS_ENGINE = {"run": ("run-2", 1), "epoch": ("run-1", 2)}


def not_its_engine(catalogue: Catalogue, case: str, *kinds: str, **changes: Any) -> Durable:
    run, epoch = NOT_ITS_ENGINE[case]
    records = tuple(engine(kind, epoch=epoch, outcome="succeeded") for kind in kinds)
    return durable(catalogue, engines={("/root-a", run): records}, **changes)


@pytest.mark.parametrize("case", list(NOT_ITS_ENGINE))
def test_j3_takes_no_start_of_an_engine_outside_the_assignments_binding(case: str) -> None:
    records = not_its_engine(commanded("engine_gone"), case, "start", "exit")
    run, epoch = NOT_ITS_ENGINE[case]
    spawned = event("spawn", LAUNCHER, assignment="a-1", run=run, epoch=epoch, pid=7)
    one_violation(j3_commands_once(records, numbered((spawned,))), "engine_gone and no engine of a-1 was spawned")


@pytest.mark.parametrize("case", list(NOT_ITS_ENGINE))
def test_j3_takes_no_end_of_an_engine_outside_the_assignments_binding(case: str) -> None:
    records = not_its_engine(commanded("indeterminate"), case, "exit")
    one_violation(j3_commands_once(records, numbered(PLAIN)), "indeterminate with nothing that leaves it uncertain")
    ends = not_its_engine(commanded("stopped", "abort"), case, "exit", launched=BY_SIGNAL,
                          effects={("a-1", "c-1"): acted("signalled")})
    assert j3_commands_once(ends, numbered(ABORTED)) == []  # its `succeeded` says nothing against the stop


def test_j3_counts_no_exit_at_another_epoch_as_the_applying_engines_end() -> None:
    records = (*ENGINE[:4], engine("exit", epoch=2, outcome="succeeded"))
    one_violation(j3_commands_once(durable(records=records), numbered(TAP)), "settled with its engine not ended")
    records = (*ENGINE[:3], engine("exit", epoch=2, outcome="succeeded"), *ENGINE[3:])
    assert j3_commands_once(durable(records=records), numbered(TAP)) == []


def test_j3_counts_one_effect_over_every_abort_of_an_assignment() -> None:
    records = abort("cancelled", "cancelled", launched=launched("cancelled"))
    bindings = {**records.catalogue.bindings, "c-2": records.catalogue.bindings["c-1"]}
    effects = {**records.effects, ("a-1", "c-2"): acted("cancelled")}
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
    "superseded_at_a_pending_record": (
        durable(commanded("superseded"), WITHOUT), refused("superseded", "command", "pending"),
    ),
    "refused_by_the_engine": (durable(commanded("refused"), WITHOUT), PLAIN),
    "begun_again_after_a_failed_write": (
        durable(), PLAIN + (admission(failed=True), event("process_start", WORKER), TAP[6], *TAP[7:]),
    ),
    "cancelled_by_its_own_effect": (
        abort("cancelled", "cancelled", launched=launched("cancelled"), records=()), ABORTED,
    ),
    "stopped_by_its_own_effect": (
        abort("stopped", "signalled", records=KILLED, launched=BY_SIGNAL), ABORTED + (disposed("signalled"),) * 2,
    ),
    "stopped_with_an_aborted_exit_record": (
        abort(
            "stopped", "signalled", records=(*ENGINE[:2], engine("exit", outcome="aborted")),
            launched=launched("exited", "aborted", MARK),
        ),
        ABORTED,
    ),
    "already_exited_after_a_signal_too_late": (abort("already_exited", "signalled"), ABORTED),
    "already_exited_after_not_acted": (abort("already_exited", "not_acted"), ABORTED),
    "already_exited_beside_the_acting_id": (
        abort(
            "already_exited", "none", "c-2", records=KILLED, launched=BY_SIGNAL,
            others={("a-1", "c-2"): acted("signalled")},
        ),
        ABORTED,
    ),
    "already_exited_at_a_finished_record": (
        abort("already_exited", None), refused("already_exited", "command", "finished", "abort"),
    ),
    "already_exited_at_a_never_started_record": (
        abort("already_exited", None, records=(), launched=launched("refused")),
        refused("already_exited", "command", "never_started", "abort"),
    ),
    "an_abort_not_answered_yet": (abort(None, "signalled", records=LIVE, launched=launched("live")), ABORTED),
    "indeterminate_after_a_restart": (
        durable(commanded("indeterminate"), LIVE), PLAIN + (event("process_start", WORKER),),
    ),
    "indeterminate_after_a_failed_begin": (
        durable(commanded("indeterminate"), LIVE), PLAIN + (admission(failed=True),),
    ),
    "indeterminate_once_the_engine_is_gone": (durable(commanded("indeterminate"), WITHOUT), PLAIN),
    "indeterminate_with_an_ambiguous_launcher": (
        durable(commanded("indeterminate"), LIVE, launched=launched("ambiguous")), PLAIN,
    ),
    "indeterminate_with_an_uncertain_effect": (abort("indeterminate", "uncertain"), ABORTED),
    "indeterminate_beside_an_uncertain_acting_id": (
        abort("indeterminate", "none", "c-2", others=UNSURE), ABORTED,
    ),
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
