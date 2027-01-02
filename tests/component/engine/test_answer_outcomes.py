"""v0.36 requirement C: `ralphctl answer`, `POST /answer` and the hub panel
are ONE path with ONE writer (`LoopSupervisor.answer`), and every outcome of
C.3 works for both judges (review and the peer verdict gate):

1. every blocking finding waived -> verified on that judge's verdict, and on
   to the peer gate or finish;
2. K >= 1 -> K rounds are added to the current approach's allowance and the
   accepted findings are cured now, without re-parking on the same findings;
3. K = 0 with an approach left -> archive and replan on approach + 1, over the
   current workspace tree (no reset);
4. K = 0 with none left -> one approach is granted (`--approaches +N` grants
   N), then as 3;
5. K >= 1 with an accepted `curable: false` finding -> refused.

Also pinned: an unnamed finding is accepted, K defaults to 1, a waiver goes to
the clause-bound store, the note is recorded as a ruling, `input.answered` is
emitted, the CLI and the hub route reach the same writer, and a ruling no
longer releases a park (D.1) nor does a bare unpause (D.2).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ralphd.cli import main as cli_main
from ralphd.engine import answer as answering
from ralphd.engine.api import create_app
from ralphd.engine.state import read_events
from tests.component.judges.test_rejection_ladder import (
    APPROACH_LEFT_EDGE, CURE_EDGE, JUDGES, _drive, _finding, _make, _status,
    _supervisor)
from tests.event_wait import scaled

ROOT = Path(__file__).resolve().parents[3]


def _step_paused(sup) -> tuple:
    """Run the parked step and check the way the dispatch loop proceeds: it
    moves on from `paused` by the edge the step returns, so that edge must be
    declared (a live run failed with an illegal `paused -> cure` otherwise)."""
    outcome = asyncio.run(asyncio.wait_for(sup._step_paused(), scaled(30)))
    if outcome[0] == "advance":
        assert sup._advance("paused", outcome[1], outcome[2]) == outcome[1]
    return outcome


def _park_incurable(tmp_path, judge, **cfg):
    sup = _make(tmp_path, judge, **cfg)
    outcome = _drive(sup, judge, [
        _finding(False, "requirement A (#1)", "A is not there"),
        _finding(False, "requirement B (#2)", "B is not there")])
    assert outcome[:2] == ("advance", "paused")
    assert _status(sup)["state"] == "awaiting_input"
    return sup


def _park_rounds_spent(tmp_path, judge, **cfg):
    cfg.setdefault("cure_pass_ceiling", 1)
    sup = _make(tmp_path, judge, **cfg)
    sup.run.update_status(curePasses={"1": 1})
    outcome = _drive(sup, judge, [_finding(True, "requirement A (#1)")])
    assert outcome[:2] == ("advance", "paused")
    assert _status(sup)["inputQuestion"]["trigger"] == "cure_rounds_spent"
    return sup


def _answered(sup) -> list[dict]:
    return [e for e in read_events(sup.run.root) if e.get("type") == "input.answered"]


# -- C.3 outcome 1: every blocking finding waived -> verified -----------------

@pytest.mark.parametrize("judge", JUDGES)
def test_waiving_every_blocking_finding_is_verified_and_finishes(
        tmp_path, judge):
    sup = _park_incurable(tmp_path, judge)

    record = sup.answer(waive=["F1", "F2"], note="both are accepted risks")

    assert record["outcome"] == "verified"
    assert _step_paused(sup) == ("done", "succeeded")
    assert not sup.run.composite_prd_file.exists(), "nothing was archived"
    assert _status(sup)["state"] != "awaiting_input"


def test_waiving_every_blocking_finding_continues_to_the_peer_gate(tmp_path):
    sup = _supervisor(tmp_path / "run", peer_verdict_gate=True,
                      cure_pass_ceiling=2)
    sup._approach = 1
    from ralphd.engine.state import atomic_write_json
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": []})
    _drive(sup, "review", [_finding(False, "requirement A (#1)")])
    assert _status(sup)["state"] == "awaiting_input"

    sup.answer(waive=["F1"])

    assert _step_paused(sup) == (
        "advance", "verdict_gate", "verified_peer_verdict_gate_enabled")


@pytest.mark.parametrize("judge", JUDGES)
def test_each_waiver_is_stored_against_its_clause_with_the_note(
        tmp_path, judge):
    sup = _park_incurable(tmp_path, judge)

    sup.answer(waive=["F1"], accept=["F2"], cure_rounds=0,
               note="A is by design")

    waivers = sup.run.waiver_entries()
    assert len(waivers) == 1
    assert waivers[0]["clause"] == "requirement A (#1)"
    assert waivers[0]["finding"] == "A is not there"
    assert waivers[0]["judge"] == judge
    assert waivers[0]["note"] == "A is by design"


@pytest.mark.parametrize("judge", JUDGES)
def test_the_note_is_recorded_as_a_ruling_and_input_answered_is_emitted(
        tmp_path, judge):
    sup = _park_incurable(tmp_path, judge)

    record = sup.answer(waive=["F1"], cure_rounds=0, note="  see the spec \n",
                        note_name="why")

    rulings = sup.run.ruling_entries()
    assert [r["text"] for r in rulings] == ["see the spec"]
    assert rulings[0]["file"].endswith("-why.md")
    events = _answered(sup)
    assert len(events) == 1
    assert events[0]["outcome"] == "next_approach"
    assert events[0]["waived"] == ["F1"] and events[0]["accepted"] == ["F2"]
    assert events[0]["rulingFile"] == record["rulingFile"]


# -- C.3 outcome 2: K >= 1 cures now ------------------------------------------

@pytest.mark.parametrize("judge", JUDGES)
def test_an_unnamed_answer_accepts_everything_and_cures_one_round(
        tmp_path, judge):
    """No finding named -> all accepted; `--cure-rounds` defaults to 1."""
    sup = _park_rounds_spent(tmp_path, judge)
    assert sup._cure_rounds_allowed(1) == 1

    record = sup.answer()

    assert record["outcome"] == "cure" and record["cureRounds"] == 1
    assert record["waived"] == [] and record["accepted"] == ["F1"]
    assert sup._cure_rounds_allowed(1) == 2
    assert _step_paused(sup) == ("advance", "cure", CURE_EDGE[judge])
    assert sup._cure_rounds_used(1) == 2
    assert _status(sup)["state"] == "running"
    assert not sup.run.waiver_entries()


@pytest.mark.parametrize("judge", JUDGES)
def test_k_rounds_are_added_to_the_allowance_and_the_run_does_not_re_park(
        tmp_path, judge):
    sup = _park_rounds_spent(tmp_path, judge)
    assert sup._cure_pass_ceiling_spent(1)

    sup.answer(cure_rounds=2)

    assert sup._cure_rounds_allowed(1) == 3
    assert _step_paused(sup) == ("advance", "cure", CURE_EDGE[judge])
    # one of the K added rounds is spent by the cure the answer authorised;
    # the other is still there, so the run is not parked on the same findings.
    assert sup._cure_rounds_used(1) == 2
    assert not sup._cure_pass_ceiling_spent(1)
    assert _status(sup)["state"] == "running"
    assert "inputQuestion" not in _status(sup) or not _status(sup)["inputQuestion"]


@pytest.mark.parametrize("judge", JUDGES)
def test_the_added_rounds_belong_to_the_approach_that_was_answered(
        tmp_path, judge):
    sup = _park_rounds_spent(tmp_path, judge)
    sup.answer(cure_rounds=2)

    assert sup._cure_rounds_allowed(1) == 3
    assert sup._cure_rounds_allowed(2) == sup.cfg.cure_pass_ceiling


@pytest.mark.parametrize("judge", ["review"])
def test_the_answer_authorises_the_round_a_reviewer_escalation_asked_for(
        tmp_path, judge):
    sup = _make(tmp_path, judge, cure_pass_ceiling=3)
    _drive(sup, judge, [_finding(True, "requirement A (#1)")], escalate=True)
    assert _status(sup)["inputQuestion"]["trigger"] == "reviewer_escalation"

    sup.answer(cure_rounds=1)

    assert _step_paused(sup) == ("advance", "cure", CURE_EDGE[judge])
    assert _status(sup)["state"] == "running"


@pytest.mark.parametrize("judge", JUDGES)
def test_cure_tasks_target_the_accepted_findings_only(tmp_path, judge):
    sup = _make(tmp_path, judge, cure_pass_ceiling=1)
    sup.run.update_status(curePasses={"1": 1})
    _drive(sup, judge, [_finding(True, "requirement A (#1)", "A is broken"),
                        _finding(True, "requirement B (#2)", "B is broken")])

    sup.answer(waive=["F1"], cure_rounds=1)
    _step_paused(sup)

    tasks = sup.run.read_tasks()["tasks"]
    text = json.dumps(tasks)
    assert "B is broken" in text or "requirement B" in text
    assert "requirement A" not in text and "A is broken" not in text


# -- C.3 outcome 3: K = 0, approaches left -> archive and replan -------------

@pytest.mark.parametrize("judge", JUDGES)
def test_k_zero_with_approaches_left_archives_and_replans_on_the_next(
        tmp_path, judge):
    sup = _park_incurable(tmp_path, judge, max_approaches=3)
    marker = sup.workspace / "kept-by-the-new-approach.txt"
    marker.write_text("work of approach 1\n")

    sup.answer(cure_rounds=0)
    outcome = _step_paused(sup)

    assert outcome == ("advance", "replan", APPROACH_LEFT_EDGE[judge])
    assert (sup.run.root / "approaches" / "01").is_dir()
    assert sup.run.composite_prd_file.exists()
    assert marker.read_text() == "work of approach 1\n", "no workspace reset"
    assert sup._step_replan() == (
        "advance", "planning", "budget_and_approach_left")
    assert sup._approach == 2


# -- PRD v0.42 B.1: a waiver of a finding is no ruling on a petition ---------

def _petitioned_plan(sup, *statuses: str) -> None:
    """Rewrite the plan as one validated task plus a petitioned task per
    `statuses` entry (or, for any other status, a task of that status): the
    shape of a finished plan whose only blocker is a leftover petition. The
    ruling that fails 002 in some of these tests would park the run on it
    first (v0.46 R4.1); that question counts as answered here."""
    from ralphd.engine.state import atomic_write_json
    tasks = [{"id": "001", "title": "done", "status": "validated",
              "successCriteria": "it works"}]
    for i, status in enumerate(statuses, start=2):
        tasks.append({"id": f"{i:03d}", "title": f"gap {i}", "status": status,
                      "successCriteria": "it works", "validationAttempts": 3,
                      "validationNotes": "criterion cannot hold"})
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": tasks})
    sup.run.update_answers(exhausted=[[1, "002"]])


@pytest.mark.parametrize("statuses", [("petitioned",),
                                      ("petitioned", "petitioned")],
                         ids=["one-petition", "two-petitions"])
def test_waiving_every_finding_is_refused_while_a_petition_has_no_ruling(
        tmp_path, statuses):
    """B.1: every blocking finding waived concludes the final review
    VERIFIED, but the waiver covers findings, never a petition. The answer
    is refused before anything is written and the park stays held."""
    sup = _park_incurable(tmp_path, "review")
    _petitioned_plan(sup, *statuses)

    with pytest.raises(answering.AnswerRefused) as refused:
        sup.answer(waive=["F1", "F2"], note="accepted risks")

    assert "petition" in refused.value.message
    assert "Task 002: gap 2" in refused.value.message
    assert "amend" in refused.value.message
    assert _status(sup)["state"] == "awaiting_input", "a refusal changes nothing"
    assert not sup.run.waiver_entries() and not sup.run.ruling_entries()
    assert not _answered(sup)


def test_waiving_every_finding_is_taken_once_the_petition_is_settled(tmp_path):
    """The control: with the petitioned task settled (here the operator's
    `--status skipped` ruling) the same answer is VERIFIED as before."""
    sup = _park_incurable(tmp_path, "review")
    _petitioned_plan(sup, "skipped")

    record = sup.answer(waive=["F1", "F2"])

    assert record["outcome"] == "verified"
    assert _step_paused(sup) == ("done", "succeeded")


def test_a_partial_waiver_is_not_held_to_the_petition_rule(tmp_path):
    """Only the VERIFIED outcome is the all-findings-waived path: waiving one
    of two findings replans on the other, whatever petition is left."""
    sup = _park_incurable(tmp_path, "review")
    _petitioned_plan(sup, "petitioned")

    record = sup.answer(waive=["F1"], cure_rounds=0)

    assert record["outcome"] == "next_approach"


def _review_rules_on(sup, adjudications: list[dict]) -> tuple:
    """Run ONE real final-review step over the plan as it stands: the hat
    answers `rejected` over one unrelated, incurable blocking finding (F1),
    with `adjudications` as its `petition_adjudications`. The incurable
    finding parks the run on the operator."""
    from ralphd.engine import findings as _findings

    def reply():
        _findings.write_findings_json(sup.run.findings_json_file, [
            _finding(False, "requirement Z (#9)", "Z is not there")])
        from tests.component.judges.test_rejection_ladder import _result
        return _result(json.dumps({
            "verdict": "rejected", "reason": "Z is missing",
            "petition_adjudications": adjudications}))

    async def review_run(prompt, transcript, **kw):
        return reply()
    sup.runner.run = review_run  # type: ignore[method-assign]
    return asyncio.run(asyncio.wait_for(sup._step_review(), scaled(30)))


# The ruling is a `substance` one: it fails 002, which is the "ruled, and gone
# from the unruled set" shape these tests are about. A REFUTED `form` remedy
# instead leaves its task `petitioned` with a pending re-verification
# (PRD v0.43 A.7, tests/component/engine/test_form_reverify.py).
_REFUTE_002 = [{"obligation": "Task 002: gap 2", "adjudication": "REFUTED",
                "remedy": ("rerun the check with the fixture reset. "
                           "Cured when: the check passes with the fixture "
                           "reset"),
                "remedy_type": "substance"}]
_CONFIRM_002 = [{"obligation": "Task 002: gap 2", "adjudication": "CONFIRMED"}]


@pytest.mark.parametrize("ruling, ruled_status", [
    (_REFUTE_002, "failed"), (_CONFIRM_002, "petitioned")],
    ids=["refuted-one-of-two", "confirmed-one-of-two"])
def test_a_waiver_after_a_ruling_on_one_petition_is_refused_for_the_other(
        tmp_path, ruling, ruled_status):
    """B.1: the final review is put two petitions (002, 003), rules on 002
    only, and parks on an unrelated finding. Waiving that finding would
    conclude the review VERIFIED with 003 unruled, so the answer is refused.
    A REFUTED ruling fails 002, and a plan with a `failed` task no longer
    reads as "finished but for petitions", so the guard cannot rebuild the
    set from the plan: the park question records it (`unruledPetitions`)."""
    sup = _make(tmp_path, "review")
    _petitioned_plan(sup, "petitioned", "petitioned")

    outcome = _review_rules_on(sup, ruling)

    assert outcome[:2] == ("advance", "paused")
    status = _status(sup)
    assert status["state"] == "awaiting_input"
    assert status["inputQuestion"]["unruledPetitions"] == ["Task 003: gap 3"]
    by_id = {t["id"]: t["status"] for t in sup.run.read_tasks()["tasks"]}
    assert (by_id["002"], by_id["003"]) == (ruled_status, "petitioned")

    with pytest.raises(answering.AnswerRefused) as refused:
        sup.answer(waive=["F1"], note="accepted risk")

    assert "Task 003: gap 3" in refused.value.message
    assert "Task 002" not in refused.value.message, "002 has its ruling"
    assert _status(sup)["state"] == "awaiting_input", "the park stays held"
    assert not sup.run.waiver_entries() and not _answered(sup)
    assert _status(sup).get("verdict") != "verified"


def test_the_unruled_petitions_survive_an_engine_restart_while_parked(tmp_path):
    """The recorded set lives on the parked question in status.json, so a
    fresh engine over the same run dir (nothing in memory) refuses the same
    answer."""
    sup = _make(tmp_path, "review")
    _petitioned_plan(sup, "petitioned", "petitioned")
    assert _review_rules_on(sup, _REFUTE_002)[:2] == ("advance", "paused")

    from ralphd.engine.state import atomic_write_json
    parked = _status(sup)
    fresh = _supervisor(sup.run.root, peer_verdict_gate=False)
    fresh._approach = 1
    # the factory starts a run; put back the status the parked engine left
    atomic_write_json(fresh.run.status_file, parked)
    assert fresh._review_unruled_petitions == []
    with pytest.raises(answering.AnswerRefused) as refused:
        fresh.answer(waive=["F1"])

    assert "Task 003: gap 3" in refused.value.message
    assert _status(fresh)["state"] == "awaiting_input"


@pytest.mark.parametrize("settle", ["skipped", "clause-waiver"])
def test_once_the_unruled_petition_is_settled_the_waiver_is_verified(
        tmp_path, settle):
    """The control: the operator settles 003 after the park (`--status
    skipped`, or a waiver of its obligation), and the same answer concludes
    the review VERIFIED and finishes the run."""
    sup = _make(tmp_path, "review")
    _petitioned_plan(sup, "petitioned", "petitioned")
    assert _review_rules_on(sup, _REFUTE_002)[:2] == ("advance", "paused")
    if settle == "skipped":
        doc = sup.run.read_tasks()
        for t in doc["tasks"]:
            if t["id"] == "003":
                t["status"] = "skipped"
        sup.run.write_tasks(doc)
    else:
        sup.run.add_waiver(clause="Task 003: gap 3", finding="accepted gap",
                           judge="review", note="operator accepts it")

    record = sup.answer(waive=["F1"])

    assert record["outcome"] == "verified"
    assert _step_paused(sup) == ("done", "succeeded")


def test_a_review_that_rules_on_every_petition_parks_with_none_recorded(
        tmp_path):
    """The control: a review that rules on both petitions records none on the
    question, and waiving its unrelated finding is VERIFIED as before."""
    sup = _make(tmp_path, "review")
    _petitioned_plan(sup, "petitioned", "petitioned")
    both = _REFUTE_002 + [{"obligation": "Task 003: gap 3",
                           "adjudication": "CONFIRMED"}]
    assert _review_rules_on(sup, both)[:2] == ("advance", "paused")
    assert "unruledPetitions" not in _status(sup)["inputQuestion"]

    record = sup.answer(waive=["F1"])

    assert record["outcome"] == "verified"
    assert _step_paused(sup) == ("done", "succeeded")


def _faulted_pass_then(sup, retry_payload: dict, *, restart=None,
                       first=None, statuses=("failed", "petitioned")):
    """B.1 over a review fault: pass 1 is put petitions 002 and 003, gives a
    valid REFUTED ruling on 002 only and writes a malformed findings sidecar
    (a curable finding with no `cured_when`) on every attempt, so it takes
    `review_judge_fault_retry` with 002 already failed. Pass 2 answers
    `retry_payload` over one unrelated finding (F1, clause `requirement Z
    (#9)`), which sits under a stored waiver (no finding when it says
    `verified`). `restart`, when given, builds
    the engine that runs pass 2 from the run dir (nothing in memory).
    `first` replaces pass 1's `petition_adjudications` and `statuses` is the
    (002, 003) status pair expected after it.
    Returns `(engine, pass-2 outcome, pass-2 prompts)`."""
    from tests.component.judges.test_rejection_ladder import _result
    _petitioned_plan(sup, "petitioned", "petitioned")
    sup.run.add_waiver(clause="requirement Z (#9)", finding="Z is not there",
                       judge="review", note="an older, unrelated waiver")

    async def no_wait(hat, description):
        return "retry"

    async def faulted(prompt, transcript, **kw):
        sup.run.findings_json_file.write_text(json.dumps([
            {"severity": "blocking", "curable": True,
             "clause": "requirement Y (#8)", "evidence": "Y is not there"}]))
        return _result(json.dumps({
            "verdict": "rejected", "reason": "Y is missing",
            "petition_adjudications": first or _REFUTE_002}))
    sup._judge_fault_backoff = no_wait  # type: ignore[method-assign]
    sup.runner.run = faulted  # type: ignore[method-assign]
    outcome1 = asyncio.run(asyncio.wait_for(sup._step_review(), scaled(30)))
    assert outcome1 == ("advance", "review", "review_judge_fault_retry")
    by_id = {t["id"]: t["status"] for t in sup.run.read_tasks()["tasks"]}
    assert (by_id["002"], by_id["003"]) == statuses
    assert sup._advance("review", "review", outcome1[2]) == "review"
    sup.run.update_answers(exhausted=[[1, "002"]])

    engine = sup if restart is None else restart(sup)
    prompts: list[str] = []

    async def retried(prompt, transcript, **kw):
        from ralphd.engine import findings as _findings
        prompts.append(prompt)
        _findings.write_findings_json(engine.run.findings_json_file, [
            _finding(False, "requirement Z (#9)", "Z is not there")]
            if retry_payload.get("verdict") == "rejected" else [])
        return _result(json.dumps(retry_payload))
    engine.runner.run = retried  # type: ignore[method-assign]
    outcome = asyncio.run(asyncio.wait_for(engine._step_review(), scaled(30)))
    return engine, outcome, prompts


def _types(sup) -> list[str]:
    return [e.get("type") for e in read_events(sup.run.root)]


_REJECT_Z = {"verdict": "rejected", "reason": "Z is missing"}


def test_a_waiver_after_a_faulted_ruling_pass_is_refused_for_the_other(
        tmp_path):
    """The verifier's probe: the retried pass rebuilt the outstanding set
    from a plan in which 002 had failed, found no petition, and took the
    stored waiver of its only finding as VERIFIED with 003 unruled. The set
    put to this approach's final review is recorded, so the retry is held to
    003: the waiver is withheld and the run parks, never VERIFIED."""
    sup = _make(tmp_path, "review")

    sup, outcome, prompts = _faulted_pass_then(sup, _REJECT_Z)

    assert outcome[:2] == ("advance", "paused")
    status = _status(sup)
    assert status.get("verdict") != "verified"
    assert status["state"] == "awaiting_input"
    assert status["inputQuestion"]["unruledPetitions"] == ["Task 003: gap 3"]
    assert "rejection.waived" not in _types(sup)
    assert "rejection.waiver_withheld" in _types(sup)
    assert status["finalReviewPetitions"] == {
        "approach": 1, "obligations": ["Task 002: gap 2", "Task 003: gap 3"]}
    with pytest.raises(answering.AnswerRefused) as refused:
        sup.answer(waive=["F1"])
    assert "Task 003: gap 3" in refused.value.message


def test_the_retried_review_is_told_the_petition_it_left_unruled(tmp_path):
    """The same rule on the prompt built for the retry: the retried pass is
    put 003 (still unruled), and not 002, which has its ruling."""
    sup = _make(tmp_path, "review")

    _, _, prompts = _faulted_pass_then(sup, _REJECT_Z)

    assert prompts, "the retried pass was dispatched"
    head = "## Outstanding petitions awaiting your ruling"
    assert head in prompts[0]
    section = prompts[0].split(head, 1)[1].split("\n## ", 1)[0]
    assert "**Obligation**: Task 003: gap 3" in section
    assert "Task 002" not in section


def test_a_plain_verified_after_a_faulted_ruling_pass_is_not_taken(tmp_path):
    """The same rule off the waiver path: a retried pass that says
    `verified` with no ruling on 003 is refused on the contract ladder and
    never concludes the run VERIFIED."""
    sup = _make(tmp_path, "review")

    sup, outcome, _ = _faulted_pass_then(sup, {"verdict": "verified"})

    assert outcome != ("done", "succeeded")
    assert _status(sup).get("verdict") != "verified"
    assert _status(sup)["state"] == "awaiting_input"
    by_id = {t["id"]: t["status"] for t in sup.run.read_tasks()["tasks"]}
    assert by_id["003"] == "petitioned"


def test_the_put_petitions_survive_an_engine_restart_before_the_retry(
        tmp_path):
    """The record lives in status.json, so an engine started over the same
    run dir between the fault and the retry still holds the retry to 003."""
    from ralphd.engine.state import atomic_write_json

    def restart(old):
        status = old.run.read_status()
        fresh = _supervisor(old.run.root, peer_verdict_gate=False,
                            cure_pass_ceiling=2)
        fresh._approach = 1
        atomic_write_json(fresh.run.status_file, status)
        return fresh
    sup = _make(tmp_path, "review")

    fresh, outcome, _ = _faulted_pass_then(sup, _REJECT_Z, restart=restart)

    assert outcome[:2] == ("advance", "paused")
    assert _status(fresh).get("verdict") != "verified"
    assert "rejection.waived" not in _types(fresh)


def test_a_retried_pass_that_rules_on_the_other_petition_is_verified(
        tmp_path):
    """The control: the retried pass rules CONFIRMED on 003, so the stored
    waiver of its only finding concludes the review VERIFIED as before."""
    sup = _make(tmp_path, "review")
    payload = dict(_REJECT_Z, petition_adjudications=[
        {"obligation": "Task 003: gap 3", "adjudication": "CONFIRMED"}])

    sup, outcome, _ = _faulted_pass_then(sup, payload)

    assert "rejection.waived" in _types(sup)
    assert outcome == ("done", "succeeded")


_BAD_REFUTE_002 = [
    {"obligation": "Task 002: gap 2", "adjudication": "REFUTED",
     "remedy": "Rerun the fixture. Cured when:", "remedy_type": "substance"},
    {"obligation": "Task 003: gap 3", "adjudication": "CONFIRMED"}]


def test_a_malformed_refuted_ruling_settles_nothing_and_the_retry_is_held(
        tmp_path):
    """B.1: pass 1 CONFIRMS 003 and REFUTES 002 with a substance remedy whose
    `Cured when:` lists no criteria (a response-contract failure), then
    faults. The REFUTED ruling settled nothing: 002 is still `petitioned`
    (not `failed`) and still put to the retry, which omits it and carries a
    stored waiver: the run is not VERIFIED, 002 has not failed."""
    sup = _make(tmp_path, "review")

    sup, outcome, prompts = _faulted_pass_then(
        sup, _REJECT_Z, first=_BAD_REFUTE_002,
        statuses=("petitioned", "petitioned"))

    assert prompts, "the retried pass was dispatched"
    head = "## Outstanding petitions awaiting your ruling"
    section = prompts[0].split(head, 1)[1].split("\n## ", 1)[0]
    assert "**Obligation**: Task 002: gap 2" in section
    assert "Task 003" not in section
    assert outcome[:2] == ("advance", "paused")
    status = _status(sup)
    assert status.get("verdict") != "verified"
    assert status["state"] == "awaiting_input"
    assert status["inputQuestion"]["unruledPetitions"] == ["Task 002: gap 2"]
    assert "rejection.waived" not in _types(sup)
    assert "rejection.waiver_withheld" in _types(sup)
    by_id = {t["id"]: t["status"] for t in sup.run.read_tasks()["tasks"]}
    assert by_id["002"] == "petitioned"
    from ralphd.engine import petitions
    assert petitions._normalize_obligation("Task 002: gap 2") not in (
        petitions.settled_obligations(sup.run)[0])
    with pytest.raises(answering.AnswerRefused) as refused:
        sup.answer(waive=["F1"])
    assert "Task 002: gap 2" in refused.value.message


def test_a_malformed_refuted_ruling_inserts_no_remedy_cure(tmp_path):
    """The same pass builds no remedy cure task for the malformed ruling."""
    sup = _make(tmp_path, "review")

    sup, _, _ = _faulted_pass_then(
        sup, _REJECT_Z, first=_BAD_REFUTE_002,
        statuses=("petitioned", "petitioned"))

    ids = [t["id"] for t in sup.run.read_tasks()["tasks"]]
    assert not [i for i in ids if i.startswith("cure")], ids


def test_a_corrected_ruling_on_the_retry_permits_the_waiver_verified(
        tmp_path):
    """The control: the retry rules on 002 with a valid REFUTED (form)
    disposition, so the stored waiver of its only finding concludes the
    review VERIFIED, and only then does 002 move to `failed`."""
    sup = _make(tmp_path, "review")
    payload = dict(_REJECT_Z, petition_adjudications=_REFUTE_002)

    sup, outcome, _ = _faulted_pass_then(
        sup, payload, first=_BAD_REFUTE_002,
        statuses=("petitioned", "petitioned"))

    assert "rejection.waived" in _types(sup)
    assert outcome == ("done", "succeeded")
    by_id = {t["id"]: t["status"] for t in sup.run.read_tasks()["tasks"]}
    assert by_id["002"] == "failed"


def test_a_recorded_petition_of_an_earlier_approach_holds_nothing(tmp_path):
    """The control: the record is per approach. A replanned approach whose
    plan has no petition outstanding takes the stored waiver as VERIFIED."""
    sup = _make(tmp_path, "review")
    _petitioned_plan(sup, "skipped")
    sup.run.update_status(finalReviewPetitions={
        "approach": 0, "obligations": ["Task 002: gap 2"]})
    sup.run.add_waiver(clause="requirement Z (#9)", finding="Z is not there",
                       judge="review", note="an older, unrelated waiver")

    outcome = _review_rules_on(sup, [])

    assert "rejection.waived" in _types(sup)
    assert outcome == ("done", "succeeded")


# -- K = 0, none left: one approach is granted (v0.46 R5.1) -------------------

@pytest.mark.parametrize("judge", JUDGES)
def test_k_zero_with_no_approach_left_grants_one_and_replans(tmp_path, judge):
    sup = _park_incurable(tmp_path, judge, max_approaches=1)

    record = sup.answer(cure_rounds=0, waive=["F1"], note="is recorded")

    assert record["outcome"] == "next_approach"
    assert record["approachesGranted"] == 1 and sup.cfg.max_approaches == 2
    assert len(sup.run.waiver_entries()) == len(sup.run.ruling_entries()) == 1
    assert _step_paused(sup) == (
        "advance", "replan", APPROACH_LEFT_EDGE[judge])


@pytest.mark.parametrize("judge", JUDGES)
def test_approaches_grants_n_approaches_and_then_replans(tmp_path, judge):
    sup = _park_incurable(tmp_path, judge, max_approaches=1)

    record = sup.answer(approaches=2)

    assert record["outcome"] == "next_approach"
    assert record["approachesGranted"] == 2 and sup.cfg.max_approaches == 3
    assert _status(sup)["maxApproaches"] == 3
    assert _step_paused(sup) == (
        "advance", "replan", APPROACH_LEFT_EDGE[judge])
    assert sup._step_replan()[:2] == ("advance", "planning")
    assert sup._approach == 2


# -- C.3 outcome 5: an accepted incurable finding ------------------------------

@pytest.mark.parametrize("judge", JUDGES)
def test_cure_rounds_are_refused_for_an_accepted_incurable_finding(
        tmp_path, judge):
    sup = _park_incurable(tmp_path, judge)

    with pytest.raises(answering.AnswerRefused) as refused:
        sup.answer(cure_rounds=1, waive=["F1"])    # F2 stays accepted

    assert "F2" in refused.value.message
    assert "--waive" in refused.value.message
    assert "--replan" in refused.value.message
    assert _status(sup)["state"] == "awaiting_input"
    assert not sup.run.waiver_entries()


@pytest.mark.parametrize("judge", JUDGES)
def test_waiving_the_incurable_finding_lets_cure_rounds_through(
        tmp_path, judge):
    sup = _make(tmp_path, judge, cure_pass_ceiling=3)
    _drive(sup, judge, [_finding(False, "requirement A (#1)"),
                        _finding(True, "requirement B (#2)")])
    assert _status(sup)["inputQuestion"]["trigger"] == "incurable"

    assert sup.answer(waive=["F1"], cure_rounds=1)["outcome"] == "cure"


# -- malformed answers ---------------------------------------------------------

@pytest.mark.parametrize("kwargs", [
    {"waive": ["F9"]}, {"accept": ["F9"]},
    {"waive": ["F1"], "accept": ["F1"]}, {"cure_rounds": -1},
    {"cure_rounds": "many"}, {"cure_rounds": 1, "approaches": 1}])
def test_a_malformed_answer_is_refused_and_writes_nothing(tmp_path, kwargs):
    sup = _park_incurable(tmp_path, "review")

    with pytest.raises(answering.AnswerRefused) as refused:
        sup.answer(note="x", **kwargs)

    assert refused.value.status == 422
    assert _status(sup)["state"] == "awaiting_input"
    assert not sup.run.waiver_entries() and not sup.run.ruling_entries()


def test_an_answer_to_a_run_that_is_not_awaiting_input_is_refused(tmp_path):
    sup = _make(tmp_path, "review")

    with pytest.raises(answering.AnswerRefused) as refused:
        sup.answer()

    assert "not `awaiting_input`" in refused.value.message


# -- one writer: the API route and the CLI --------------------------------------

def _client(sup):
    return TestClient(create_app(sup.cfg, sup.run, sup))


def test_post_answer_reaches_the_one_writer(tmp_path):
    sup = _park_incurable(tmp_path, "review")
    with _client(sup) as client:
        resp = client.post("/answer", json={
            "waive": ["F1"], "cureRounds": 0, "note": "by design"})

    assert resp.status_code == 200, resp.text
    assert resp.json()["outcome"] == "next_approach"
    assert [w["clause"] for w in sup.run.waiver_entries()] == [
        "requirement A (#1)"]
    assert [r["text"] for r in sup.run.ruling_entries()] == ["by design"]
    assert len(_answered(sup)) == 1


def test_post_answer_refusals_carry_the_engines_message(tmp_path):
    sup = _park_incurable(tmp_path, "review", max_approaches=1)
    with _client(sup) as client:
        refused = client.post("/answer", json={"cureRounds": 1})
        unknown = client.post("/answer", json={"waive": ["F7"]})

    assert refused.status_code == 409
    assert "not curable" in refused.text and "--replan" in refused.text
    assert unknown.status_code == 422


def test_the_cli_answer_command_posts_to_the_same_route(tmp_path, monkeypatch):
    sup = _park_incurable(tmp_path, "review")
    note = tmp_path / "note.md"
    note.write_text("waived on purpose\n")
    monkeypatch.setattr(cli_main, "_require_run", lambda run_id: None)
    seen = []
    with _client(sup) as client:
        def api(run_id, method, path, body=None, **kw):
            seen.append((method, path, body))
            resp = client.request(method, path, json=body)
            assert resp.status_code < 400, resp.text
            return resp.json()
        monkeypatch.setattr(cli_main, "api", api)
        args = cli_main.build_parser().parse_args([
            "answer", "rejection-ladder", "--waive", "F1", "F2",
            "--note-file", str(note)])
        args.func(args)

    assert seen == [("POST", "/answer", {
        "waive": ["F1", "F2"], "note": "waived on purpose\n"})]
    assert len(sup.run.waiver_entries()) == 2


def test_the_cli_parses_every_option_of_the_answer_command():
    args = cli_main.build_parser().parse_args([
        "answer", "r", "--waive", "F1", "--accept", "F2", "--cure-rounds", "0",
        "--approaches", "+2", "--note-file", "n.md"])
    assert (args.waive, args.accept, args.cure_rounds, args.approaches) == (
        [["F1"]], [["F2"]], 0, "+2")


# -- D.1 / D.2: a ruling and a bare unpause no longer release a park ------------

def test_a_ruling_is_recorded_but_does_not_release_the_park(tmp_path):
    sup = _park_incurable(tmp_path, "review")
    with _client(sup) as client:
        resp = client.post("/rule", json={"text": "I think F1 is fine"})

    assert resp.status_code == 202
    assert len(sup.run.ruling_entries()) == 1
    assert _status(sup)["state"] == "awaiting_input"
    assert not sup._pause.is_set()


def test_a_bare_unpause_of_a_parked_run_is_refused_naming_answer(tmp_path):
    sup = _park_incurable(tmp_path, "review")
    with _client(sup) as client:
        resp = client.post("/resume")

    assert resp.status_code == 409
    assert "ralphctl answer" in resp.text
    assert _status(sup)["state"] == "awaiting_input"
    assert "noRulingProceed" not in _status(sup)


def test_the_retired_release_paths_are_gone_from_the_engine_source():
    for path in (ROOT / "src" / "ralphd").rglob("*.py"):
        text = path.read_text()
        assert "resume_if_ruling_answers_pause" not in text, path
        assert "noRulingProceed" not in text, path


# -- the docs describe the answer path in the present tense ----------------------

def _section(text: str, heading: str, until: str) -> str:
    start = text.index(heading)
    return text[start:text.index(until, start + len(heading))]


def test_the_cli_api_and_spec_describe_the_answer_path():
    cli = (ROOT / "docs" / "cli.md").read_text()
    api = (ROOT / "docs" / "api.md").read_text()
    spec = (ROOT / "SPEC.md").read_text()

    answer_cli = _section(cli, "### `ralphctl answer ", "### `ralphctl amend")
    for needle in ("--waive", "--accept", "--cure-rounds", "--approaches +N",
                   "`--replan`", "--note-file", "POST /answer", "input.answered",
                   "`curable: false`"):
        assert needle in answer_cli, needle

    answer_api = _section(api, "### `POST /answer`", "### `POST /tasks/")
    for needle in ("cureRounds", "waive", "\"verified\"", "\"cure\"",
                   "\"next_approach\"", "`replan: true`",
                   "`closedFindings`", "`409`", "`422`"):
        assert needle in answer_api, needle

    ten_four = _section(spec, "### 10.4 Steering and control", "### 10.5 ")
    for needle in ("| `answer <id>", "`POST /answer`", "`--replan`",
                   "`--approaches +N`", "write_ruling",
                   "releases nothing"):
        assert needle in ten_four, needle

    eleven_three = _section(spec, "### 11.3 Run detail", "### 11.4 ")
    for needle in ("Answer: cure now", "Answer: next approach",
                   "POST /api/runs/<id>/answer", "greyed out"):
        assert needle in eleven_three, needle
    assert "**`Resume without a ruling`**" not in eleven_three
    for text in (cli, api, spec):
        assert "resume_if_ruling_answers_pause" not in text
        assert "`noRulingProceed`" not in text
