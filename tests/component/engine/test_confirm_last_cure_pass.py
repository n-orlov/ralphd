"""PRD v0.43 requirement A.8: the operator can be asked before the last cure
round.

With the optional job key `confirm_last_cure_pass` (default false,
`ralphctl start --confirm-last-cure-pass`) a ladder cure from review or the
peer verdict gate, at phase or final scope, with exactly one round left of the
approach's shared allowance, parks the run in `awaiting_input` with the trigger
`last_cure_pass` instead of starting the round on its own. The ladder's own
waiver, escalation and park priorities run first and are unchanged.

Answers: an `answer` that gives no number of rounds, like the input timeout,
starts that round from the existing allowance and grants none; a numbered
answer keeps today's meaning; the allowance is read again at the answer and at
the timeout, and a budget change while parked that left no round replaces the
question by the ordinary spent-rounds park. Everything runs on fake judges and
a fake clock; no test waits out a real timeout. The hub's default action on
this trigger is asserted in `tests/component/hub/test_hub_parked_actions.py`.
"""

from __future__ import annotations

import asyncio
import json

import pytest
import yaml
from tests.component.cli.test_cli_docker import Ctl, ctl, unix_sock  # noqa: F401  (fixtures)
from tests.component.engine.test_input_timeout import FakeClock, _events, _run_paused
from tests.component.judges.test_phase_gate_cure import _cure_ids
from tests.component.judges.test_phase_gate_ladder import (
    PARK_REASON, _gate, _no_cure_was_taken)
from tests.component.judges.test_phase_gate_ladder import _sup as _phase_sup
from tests.component.judges.test_rejection_ladder import (
    APPROACH_LEFT_EDGE, CURE_EDGE, JUDGES, PARK_EDGE, _drive, _finding, _make,
    _status)
from tests.event_wait import scaled

from ralphd.cli.main import _format_gate_rejection_ending_lines
from ralphd.engine import answer as answering
from ralphd.engine import state
from ralphd.engine.config import JobConfig

__all__ = ["ctl", "unix_sock"]

TRIGGER = "last_cure_pass"
ITEMS = [
    _finding(True, "requirement A (#1)", "the A output is missing"),
    _finding(True, "requirement B (#2)", "B still fails its probe"),
]
PHASE_JUDGES = [pytest.param("review", id="review"),
                pytest.param("verdict_gate", id="peer-verdict-gate")]


def _final(tmp_path, judge, *, used=1, allowed=2, items=None, **cfg):
    """A supervisor whose `judge` rejected the final scope over `items` with
    `used` of `allowed` shared cure rounds spent, under a fake clock."""
    cfg.setdefault("confirm_last_cure_pass", True)
    sup = _make(tmp_path, judge, cure_pass_ceiling=allowed, **cfg)
    clock = FakeClock().install(sup)
    if used:
        sup.run.update_status(curePasses={"1": used})
    sup._test_clock = clock
    return sup, _drive(sup, judge, list(items or ITEMS))


def _parked(tmp_path, judge, **kw):
    sup, outcome = _final(tmp_path, judge, **kw)
    assert outcome == ("advance", "paused", PARK_EDGE[judge]), outcome
    assert _status(sup)["inputQuestion"]["trigger"] == TRIGGER
    return sup


def _used(sup) -> int:
    return sup._cure_rounds_used(1)


# -- the park: review and the peer gate, final scope -----------------------------

@pytest.mark.parametrize("judge", JUDGES)
def test_the_final_scope_parks_before_the_last_round_and_says_so(tmp_path, judge):
    sup = _parked(tmp_path, judge)

    status = _status(sup)
    question = status["inputQuestion"]
    assert status["state"] == "awaiting_input"
    assert question["kind"] == "findings" and question["judge"] == judge
    assert (question["cureRoundsUsed"], question["cureRoundsAllowed"]) == (1, 2)
    assert question["onTimeout"] == "cure_now"
    assert [f["clause"] for f in question["findings"]] == [
        "requirement A (#1)", "requirement B (#2)"]
    (escalation,) = _events(sup, "operator_escalation")
    text = escalation["escalation"]
    assert "last cure round" in text
    assert "requirement A (#1)" in text and "the A output is missing" in text
    assert "requirement B (#2)" in text and "B still fails its probe" in text
    assert escalation["nextStepIfUnanswered"] == state.NEXT_STEP_CURE_PASS
    (parked,) = _events(sup, "input.parked")
    assert parked["trigger"] == TRIGGER
    # nothing was cured and nothing archived: the round has not started
    assert _used(sup) == 1
    assert _cure_ids(sup) == []
    assert not sup.run.composite_prd_file.exists()


@pytest.mark.parametrize("judge", JUDGES)
def test_no_park_before_an_earlier_pass_the_round_starts_on_its_own(tmp_path, judge):
    sup, outcome = _final(tmp_path, judge, used=0, allowed=2)

    assert outcome == ("advance", "cure", CURE_EDGE[judge])
    assert _status(sup)["state"] != "awaiting_input"
    assert _events(sup, "input.parked") == []
    assert _used(sup) == 1


@pytest.mark.parametrize("judge", JUDGES)
def test_no_park_with_the_key_off(tmp_path, judge):
    sup, outcome = _final(tmp_path, judge, confirm_last_cure_pass=False)

    assert outcome == ("advance", "cure", CURE_EDGE[judge])
    assert _events(sup, "input.parked") == []
    assert _used(sup) == 2


@pytest.mark.parametrize("judge", JUDGES)
def test_no_park_with_the_pauses_disabled(tmp_path, judge):
    sup, outcome = _final(tmp_path, judge, operator_input_needed_pause=False)

    assert outcome == ("advance", "cure", CURE_EDGE[judge])
    assert _events(sup, "input.parked") == []
    assert _status(sup)["state"] != "awaiting_input"
    assert _used(sup) == 2


@pytest.mark.parametrize("judge", JUDGES)
def test_the_shared_usage_counts_both_judges_passes(tmp_path, judge):
    """The one round left is what the allowance says after review's and the
    gate's passes together: a gate pass already taken makes review's next cure
    the last one too."""
    sup = _make(tmp_path, judge, cure_pass_ceiling=2,
                confirm_last_cure_pass=True)
    sup.run.update_status(gateCurePasses={"1": 1})

    outcome = _drive(sup, judge, list(ITEMS))

    assert outcome == ("advance", "paused", PARK_EDGE[judge])
    assert _status(sup)["inputQuestion"]["trigger"] == TRIGGER
    assert _status(sup)["inputQuestion"]["cureRoundsUsed"] == 1


# -- the ladder's own priorities are unchanged -----------------------------------

@pytest.mark.parametrize("judge", JUDGES)
def test_a_waiver_still_passes_the_verdict_before_the_question(tmp_path, judge):
    sup = _make(tmp_path, judge, cure_pass_ceiling=2,
                confirm_last_cure_pass=True)
    sup.run.update_status(curePasses={"1": 1})
    for item in ITEMS:
        sup.run.add_waiver(clause=item["clause"], finding=item["evidence"],
                           judge=judge, note="accepted")

    outcome = _drive(sup, judge, list(ITEMS))

    assert outcome == ("done", "succeeded")
    assert _events(sup, "input.parked") == []
    assert len(_events(sup, "rejection.waived")) == 1


def test_a_reviewer_escalation_keeps_its_own_trigger(tmp_path):
    """At the final scope only the review carries `raise_operator_gate`; the
    peer gate's ladder has no escalation rung (the phase scope's test below
    covers both judges)."""
    sup = _make(tmp_path, "review", cure_pass_ceiling=2,
                confirm_last_cure_pass=True)
    sup.run.update_status(curePasses={"1": 1})

    outcome = _drive(sup, "review", list(ITEMS), escalate=True)

    assert outcome == ("advance", "paused", PARK_EDGE["review"])
    assert _status(sup)["inputQuestion"]["trigger"] == "reviewer_escalation"
    (escalation,) = _events(sup, "operator_escalation")
    assert "last cure round" not in escalation["escalation"]


@pytest.mark.parametrize("judge", JUDGES)
def test_an_incurable_finding_keeps_its_own_trigger(tmp_path, judge):
    sup = _make(tmp_path, judge, cure_pass_ceiling=2,
                confirm_last_cure_pass=True)
    sup.run.update_status(curePasses={"1": 1})

    outcome = _drive(sup, judge, [_finding(False, "requirement A (#1)")])

    assert outcome == ("advance", "paused", PARK_EDGE[judge])
    assert _status(sup)["inputQuestion"]["trigger"] == "incurable"


@pytest.mark.parametrize("judge", JUDGES)
def test_spent_rounds_keep_their_own_trigger(tmp_path, judge):
    sup, outcome = _final(tmp_path, judge, used=2, allowed=2)

    assert outcome == ("advance", "paused", PARK_EDGE[judge])
    assert _status(sup)["inputQuestion"]["trigger"] == "cure_rounds_spent"


# -- the answers -------------------------------------------------------------------

@pytest.mark.parametrize("judge", JUDGES)
def test_an_answer_with_no_number_starts_the_round_and_grants_none(tmp_path, judge):
    sup = _parked(tmp_path, judge)

    record = sup.answer()

    assert record["outcome"] == "cure" and record["cureRounds"] == 0
    assert _run_paused(sup) == ("advance", "cure", CURE_EDGE[judge])
    assert _used(sup) == 2
    assert sup._cure_rounds_allowed(1) == 2, "no round was granted"
    assert sup._cure_round_topups().get("1", 0) == 0
    assert len(_cure_ids(sup)) == 2
    assert _status(sup)["state"] == "running"
    assert _status(sup).get("inputQuestion") is None


@pytest.mark.parametrize("judge", JUDGES)
def test_an_answer_with_a_number_keeps_todays_meaning(tmp_path, judge):
    sup = _parked(tmp_path, judge)

    record = sup.answer(cure_rounds=2)

    assert record["outcome"] == "cure" and record["cureRounds"] == 2
    assert _run_paused(sup) == ("advance", "cure", CURE_EDGE[judge])
    assert sup._cure_rounds_allowed(1) == 4, "the grant is added"
    assert _used(sup) == 2


@pytest.mark.parametrize("judge", JUDGES)
def test_the_timeout_starts_the_round_and_grants_none(tmp_path, judge):
    sup = _parked(tmp_path, judge)
    clock = sup._test_clock

    assert _run_paused(sup) == ("advance", "cure", CURE_EDGE[judge])

    (timed_out,) = _events(sup, "input.timed_out")
    assert timed_out["outcome"] == "cure_now"
    assert timed_out["trigger"] == TRIGGER and timed_out["judge"] == judge
    assert clock.t >= 1_800_000_000.0 + 60 * 60
    assert _used(sup) == 2 and sup._cure_rounds_allowed(1) == 2


@pytest.mark.parametrize("judge", JUDGES)
def test_an_allowance_cut_to_zero_while_parked_is_replaced_by_the_spent_park(
        tmp_path, judge):
    sup = _parked(tmp_path, judge)
    sup.set_cure_pass_ceiling(1)          # the one round that was left is gone

    outcome = _run_paused(sup)

    # the first expiry did not cure: the spent-rounds park replaced the
    # question and ran its own timer, whose expiry replans (an approach is left)
    assert outcome == ("advance", "replan", APPROACH_LEFT_EDGE[judge])
    parked = _events(sup, "input.parked")
    assert [p["trigger"] for p in parked] == [TRIGGER, "cure_rounds_spent"]
    assert parked[1]["expiresAt"] > parked[0]["expiresAt"]
    assert parked[1]["cureRoundsUsed"] == 1 and parked[1]["cureRoundsAllowed"] == 1
    (timed_out,) = _events(sup, "input.timed_out")
    assert timed_out["trigger"] == "cure_rounds_spent"
    assert timed_out["outcome"] == "next_approach"
    assert _used(sup) == 1, "no round was started"
    assert _cure_ids(sup) == []


@pytest.mark.parametrize("judge", JUDGES)
def test_a_no_number_answer_after_the_cut_is_replaced_and_an_explicit_grant_cures(
        tmp_path, judge):
    sup = _parked(tmp_path, judge)
    sup.set_cure_pass_ceiling(1)

    with pytest.raises(answering.AnswerRefused) as refused:
        sup.answer()

    assert "spent-rounds" in refused.value.message
    status = _status(sup)
    assert status["state"] == "awaiting_input"
    assert status["inputQuestion"]["trigger"] == "cure_rounds_spent"
    assert status["inputQuestion"]["onTimeout"] == "next_approach"
    assert _events(sup, "input.answered") == []
    # the operator's explicit grant after the cut keeps today's meaning
    record = sup.answer(cure_rounds=1)
    assert record["outcome"] == "cure" and record["cureRounds"] == 1
    assert _run_paused(sup) == ("advance", "cure", CURE_EDGE[judge])
    assert _used(sup) == 2 and sup._cure_rounds_allowed(1) == 2


@pytest.mark.parametrize("judge", JUDGES)
def test_a_waiver_answer_on_this_trigger_is_a_pass(tmp_path, judge):
    sup = _parked(tmp_path, judge)

    record = sup.answer(waive=["F1", "F2"], note="accepted risks")

    assert record["outcome"] == "verified"
    assert _run_paused(sup) == ("done", "succeeded")
    assert _used(sup) == 1


@pytest.mark.parametrize("judge", JUDGES)
def test_a_replan_answer_on_this_trigger_archives_and_replans(tmp_path, judge):
    sup = _parked(tmp_path, judge)

    record = sup.answer(cure_rounds=0)

    assert record["outcome"] == "next_approach"
    assert _run_paused(sup) == ("advance", "replan", APPROACH_LEFT_EDGE[judge])
    assert _used(sup) == 1


@pytest.mark.parametrize("judge", JUDGES)
def test_approaches_with_no_rounds_keeps_its_outcome_on_this_trigger(tmp_path, judge):
    sup = _parked(tmp_path, judge, max_approaches=1)

    record = sup.answer(approaches=1)

    assert record["outcome"] == "next_approach"
    assert record["cureRounds"] == 0 and record["approachesGranted"] == 1
    assert sup.cfg.max_approaches == 2


@pytest.mark.parametrize("judge", JUDGES)
def test_abort_ends_a_parked_last_round_question(tmp_path, judge):
    sup = _parked(tmp_path, judge)

    sup.abort("operator abort")

    assert asyncio.run(asyncio.wait_for(sup._step_paused(), scaled(30))) == ("tail",)
    assert _used(sup) == 1 and _cure_ids(sup) == []


@pytest.mark.parametrize("judge", JUDGES)
def test_a_restarted_engine_over_the_park_keeps_the_question(tmp_path, judge):
    sup = _parked(tmp_path, judge)
    before = _status(sup)["inputQuestion"]

    outcome = _run_paused(sup)       # a fresh step over the persisted park

    assert before["trigger"] == TRIGGER
    assert outcome == ("advance", "cure", CURE_EDGE[judge])


# -- what the final peer gate's rejection is recorded as (`gateRejectionEnding`) --

def _gate_line(sup) -> str:
    return "\n".join(_format_gate_rejection_ending_lines(
        _status(sup).get("gateRejectionEnding")))


def test_a_final_gate_park_does_not_report_the_budget_exhausted(tmp_path):
    sup = _final(tmp_path, "verdict_gate", used=0)[0]   # an earlier rejection,
    assert _status(sup)["gateRejectionEnding"] == state.GATE_REJECTION_ENDING_CURE_TAKEN

    outcome = _drive(sup, "verdict_gate", list(ITEMS))  # then the last round's

    assert outcome == ("advance", "paused", PARK_EDGE["verdict_gate"])
    assert _status(sup)["inputQuestion"]["trigger"] == TRIGGER
    # one round is left and none is taken yet: neither "taken" nor "exhausted"
    assert _status(sup).get("gateRejectionEnding") is None
    assert "exhausted" not in _gate_line(sup)
    assert "taken" not in _gate_line(sup)


@pytest.mark.parametrize("answer", [
    pytest.param({}, id="no-number"), pytest.param({"cure_rounds": 1}, id="numbered")])
def test_an_answer_that_starts_the_last_round_records_the_cure_taken(tmp_path, answer):
    sup = _parked(tmp_path, "verdict_gate")

    sup.answer(**answer)

    assert _run_paused(sup) == ("advance", "cure", CURE_EDGE["verdict_gate"])
    assert len(_events(sup, "approach.gate_cure_pass")) == 1
    assert _status(sup)["gateRejectionEnding"] == state.GATE_REJECTION_ENDING_CURE_TAKEN
    assert _gate_line(sup) == "gate:      rejected, cure path taken"


def test_the_timeout_that_starts_the_last_round_records_the_cure_taken(tmp_path):
    sup = _parked(tmp_path, "verdict_gate")

    assert _run_paused(sup) == ("advance", "cure", CURE_EDGE["verdict_gate"])

    assert len(_events(sup, "approach.gate_cure_pass")) == 1
    assert _status(sup)["gateRejectionEnding"] == state.GATE_REJECTION_ENDING_CURE_TAKEN


@pytest.mark.parametrize("via", ["answer", "timeout"])
def test_a_cut_allowance_records_the_spent_budget_at_the_replacement(tmp_path, via):
    sup = _parked(tmp_path, "verdict_gate")
    sup.set_cure_pass_ceiling(1)

    if via == "answer":
        with pytest.raises(answering.AnswerRefused):
            sup.answer()
    else:
        _run_paused(sup)

    assert _status(sup)["gateRejectionEnding"] == (
        state.GATE_REJECTION_ENDING_CURE_UNAVAILABLE)
    assert _events(sup, "approach.gate_cure_pass") == []


def test_a_replan_answer_takes_no_cure_and_claims_no_spent_budget(tmp_path):
    sup = _parked(tmp_path, "verdict_gate")

    sup.answer(cure_rounds=0)

    assert _run_paused(sup) == ("advance", "replan",
                                APPROACH_LEFT_EDGE["verdict_gate"])
    assert _status(sup).get("gateRejectionEnding") is None
    assert _events(sup, "approach.gate_cure_pass") == []


# -- a ruling filed at the review park is scoped to this rejection -----------------

def test_the_review_park_records_the_rejection_signature_the_spent_park_does(
        tmp_path):
    last = _parked(tmp_path / "last", "review")
    spent, outcome = _final(tmp_path / "spent", "review", used=2, allowed=2)
    assert _status(spent)["inputQuestion"]["trigger"] == "cure_rounds_spent"

    signatures = [_status(s).get("rejectionSignatures", {}).get("1")
                  for s in (last, spent)]
    assert signatures[0] is not None
    assert signatures[0] == signatures[1]

    for sup in (last, spent):
        sup.run.update_status(approach=1)
        sup.run.add_ruling("keep the B probe as the regression test")
    stored = [s.run.ruling_entries()[-1].get("signature") for s in (last, spent)]
    assert stored == signatures


# -- the same question at phase scope ------------------------------------------------

def _phase_parked(tmp_path, judge, **cfg):
    cfg.setdefault("confirm_last_cure_pass", True)
    cfg.setdefault("cure_pass_ceiling", 2)
    cfg.setdefault("operator_input_needed_pause", True)
    sup = _phase_sup(tmp_path, judge, **cfg)
    FakeClock().install(sup)
    sup.run.update_status(curePasses={"1": 1})
    return sup


@pytest.mark.parametrize("judge", PHASE_JUDGES)
def test_a_phase_rejection_parks_before_the_last_round_and_says_so(tmp_path, judge):
    sup = _phase_parked(tmp_path, judge)

    outcome = asyncio.run(sup._run_phase_review("one"))

    assert outcome == ("advance", "paused", PARK_REASON)
    question = sup.run.read_status()["inputQuestion"]
    assert question["trigger"] == TRIGGER and question["judge"] == judge
    assert question["planPhase"] == "one"
    assert (question["cureRoundsUsed"], question["cureRoundsAllowed"]) == (1, 2)
    (escalation,) = _events(sup, "operator_escalation")
    text = escalation["escalation"]
    assert "last cure round" in text and "plan phase `one`" in text
    assert "requirement A" in text and "requirement B" in text
    assert _gate(sup) == "closed"
    assert _cure_ids(sup) == []
    assert _events(sup, "phase_gate.rejected") == []
    assert sup._cure_rounds_used(1) == 1


@pytest.mark.parametrize("judge", PHASE_JUDGES)
def test_a_phase_rejection_on_an_earlier_pass_cures_without_asking(tmp_path, judge):
    sup = _phase_parked(tmp_path, judge)
    sup.run.update_status(curePasses={})

    assert asyncio.run(sup._run_phase_review("one")) is None

    assert _events(sup, "input.parked") == []
    assert len(_cure_ids(sup, "one")) == 2
    assert sup._cure_rounds_used(1) == 1


@pytest.mark.parametrize("judge", PHASE_JUDGES)
@pytest.mark.parametrize("cfg", [
    pytest.param({"confirm_last_cure_pass": False}, id="key-off"),
    pytest.param({"operator_input_needed_pause": False}, id="pauses-disabled"),
])
def test_a_phase_rejection_cures_without_asking_when_the_key_or_pauses_are_off(
        tmp_path, judge, cfg):
    sup = _phase_parked(tmp_path, judge, **cfg)

    outcome = asyncio.run(sup._run_phase_review("one"))

    assert outcome is None
    assert _events(sup, "input.parked") == []
    assert len(_cure_ids(sup, "one")) == 2
    assert sup._cure_rounds_used(1) == 2


@pytest.mark.parametrize("judge", PHASE_JUDGES)
def test_a_phase_reviewer_escalation_keeps_its_own_trigger(tmp_path, judge):
    sup = _phase_parked(tmp_path, judge,
                        payload_extra={"raise_operator_gate": True})

    outcome = asyncio.run(sup._run_phase_review("one"))

    assert outcome == ("advance", "paused", PARK_REASON)
    assert sup.run.read_status()["inputQuestion"]["trigger"] == (
        "reviewer_escalation")


@pytest.mark.parametrize("judge", PHASE_JUDGES)
def test_a_phase_answer_with_no_number_cures_in_the_phase_and_grants_none(
        tmp_path, judge):
    sup = _phase_parked(tmp_path, judge)
    assert asyncio.run(sup._run_phase_review("one")) == (
        "advance", "paused", PARK_REASON)

    record = sup.answer()

    assert record["outcome"] == "cure" and record["planPhase"] == "one"
    outcome = asyncio.run(sup._step_paused())
    assert outcome == ("advance", "worker", "paused_resumed_phase_gate")
    assert len(_cure_ids(sup, "one")) == 2
    assert sup._cure_rounds_used(1) == 2 and sup._cure_rounds_allowed(1) == 2


@pytest.mark.parametrize("judge", PHASE_JUDGES)
def test_a_phase_timeout_starts_the_round_and_grants_none(tmp_path, judge):
    sup = _phase_parked(tmp_path, judge)
    assert asyncio.run(sup._run_phase_review("one")) == (
        "advance", "paused", PARK_REASON)

    outcome = asyncio.run(sup._step_paused())

    assert outcome == ("advance", "worker", "paused_resumed_phase_gate")
    (timed_out,) = _events(sup, "input.timed_out")
    assert timed_out["outcome"] == "cure_now" and timed_out["planPhase"] == "one"
    assert len(_cure_ids(sup, "one")) == 2
    assert sup._cure_rounds_used(1) == 2 and sup._cure_rounds_allowed(1) == 2


@pytest.mark.parametrize("judge", PHASE_JUDGES)
def test_a_phase_allowance_cut_while_parked_is_replaced_at_the_timeout(tmp_path, judge):
    sup = _phase_parked(tmp_path, judge, max_approaches=2)
    assert asyncio.run(sup._run_phase_review("one")) == (
        "advance", "paused", PARK_REASON)
    sup.set_cure_pass_ceiling(1)

    outcome = asyncio.run(sup._step_paused())

    assert outcome == ("advance", "replan", "rejected_approach_left")
    parked = _events(sup, "input.parked")
    assert [p["trigger"] for p in parked] == [TRIGGER, "cure_rounds_spent"]
    assert all(p["planPhase"] == "one" for p in parked)
    assert _cure_ids(sup) == []


@pytest.mark.parametrize("judge", PHASE_JUDGES)
def test_a_phase_waiver_answer_opens_the_gate(tmp_path, judge):
    sup = _phase_parked(tmp_path, judge)
    assert asyncio.run(sup._run_phase_review("one")) == (
        "advance", "paused", PARK_REASON)

    sup.answer(waive=["F1", "F2"])
    outcome = asyncio.run(sup._step_paused())

    assert outcome == ("advance", "worker", "paused_resumed_phase_gate")
    assert _gate(sup) == "passed"
    _no_cure_was_taken(sup)


# -- the key itself --------------------------------------------------------------------

def test_the_key_defaults_off_and_a_job_yaml_value_sets_it(tmp_path):
    assert JobConfig().confirm_last_cure_pass is False
    job = tmp_path / "job.yaml"
    job.write_text("confirm_last_cure_pass: true\n")
    assert JobConfig.load(job).confirm_last_cure_pass is True
    assert JobConfig(confirm_last_cure_pass=True).effective()[
        "flags"]["confirmLastCurePass"] is True
    assert JobConfig().effective()["flags"]["confirmLastCurePass"] is False


def _job_yaml(ctl: Ctl, run_id: str) -> dict:
    return yaml.safe_load(
        (ctl.registry / "configs" / run_id / "job.yaml").read_text())


def test_start_writes_the_key_only_when_the_flag_is_given(ctl: Ctl):
    res = ctl.run("start", "--prd", str(ctl.prd), "--llm", "none",
                  "--run-id", "tst-lcp-off")
    assert res.returncode == 0, res.stderr
    assert "confirm_last_cure_pass" not in _job_yaml(ctl, "tst-lcp-off")

    res = ctl.run("start", "--prd", str(ctl.prd), "--llm", "none",
                  "--run-id", "tst-lcp-on", "--confirm-last-cure-pass")
    assert res.returncode == 0, res.stderr
    job = _job_yaml(ctl, "tst-lcp-on")
    assert job["confirm_last_cure_pass"] is True
    assert JobConfig.load(
        ctl.registry / "configs" / "tst-lcp-on" / "job.yaml"
    ).confirm_last_cure_pass is True


def test_the_cure_passes_for_run_docstring_states_the_per_approach_bound():
    from ralphd.engine.loop import LoopSupervisor
    doc = " ".join((LoopSupervisor._cure_passes_for_run.__doc__ or "").split())
    assert "per approach" in doc
    assert "not run-wide" in doc
    assert "RUN-WIDE total" not in doc


def test_a_json_serialisable_question_round_trips(tmp_path):
    """The question the park writes is plain JSON, so a 0.42 reader that does
    not know the trigger still reads every key it knows."""
    sup = _parked(tmp_path, "review")
    question = _status(sup)["inputQuestion"]
    assert json.loads(json.dumps(question)) == question
    assert TRIGGER in state.INPUT_TRIGGERS
