"""PRD v0.43 A.7: a REFUTED petition with a `form` remedy is re-verified, not
failed.

Review REFUTING a matched, unsettled petition with a `form` remedy leaves the
task `petitioned` and records a pending form re-verification on it
(`petitions.FORM_REVERIFY_KEY`, persisted in `tasks.json`). The engine runs it
at the top of a `_step_worker` pass -- before the petition hold check, before a
phase is dispatched and before a task is selected -- as ONE independent verify
of the task's own `successCriteria`; its verdict is the engine-only transition
`petitioned -> validated` (plus exactly one residual debt row) or
`petitioned -> failed` (the verify's notes, no retry). A verifier that cannot
run leaves the record pending. A settlement, supersession or operator status
ruling cancels it.

Everything runs through the real `LoopSupervisor` with fake hats (a
`ScriptedRunner`) and a fake clock; nothing sleeps.
"""

from __future__ import annotations

import asyncio
import json
import re

import pytest

from ralphd.engine import loop as loop_mod
from ralphd.engine import petitions, state, transitions
from ralphd.engine.runner import IterationResult
from tests.conftest import ScriptedRunner, attach_runner, make_supervisor
from tests.event_wait import scaled

HELD = "001"
DEP = "002"
TITLE = "the impossible one"
OBLIGATION = f"Task {HELD}: {TITLE}"
REMEDY = "restate criterion 2 in the commit message"
CRITERIA = "criterion 2 holds at the current head"
FAKE_NOW = 1_800_000_000.0


class _Parked(Exception):
    """The stubbed park wait: the run reached `awaiting_input`."""


def _ok(payload) -> IterationResult:
    r = IterationResult(exit_code=0)
    r.final_text = payload if isinstance(payload, str) else json.dumps(payload)
    r.duration_s = 1.0
    r.usage = {"input": 1, "output": 1, "totalTokens": 2}
    return r


def _fault() -> IterationResult:
    """A verify attempt the engine itself ended with no verdict (the full
    iteration timeout, after the agent had been talking to the model)."""
    r = IterationResult(exit_code=None, timed_out=True, duration_s=2700.0)
    r.final_text = "still checking the second criterion"
    r.usage = {"input": 10, "output": 5, "totalTokens": 15}
    return r


def _record(remedy: str = REMEDY) -> dict:
    return {"obligation": OBLIGATION, "remedy": remedy}


def _plan(*, pending: bool = True, attempts: int = 3, **held) -> list[dict]:
    task = {"id": HELD, "title": TITLE, "status": "petitioned",
            "successCriteria": CRITERIA, "validationAttempts": attempts,
            "validationNotes": "the last attempt's handoff"}
    if pending:
        task[petitions.FORM_REVERIFY_KEY] = _record()
    task.update(held)
    return [task,
            {"id": DEP, "title": "build on it", "status": "pending",
             "dependsOn": [HELD], "successCriteria": "it builds"}]


def _supervisor(tmp_path, tasks=None, *, vigilant: bool = False, **cfg):
    sup = make_supervisor(
        tmp_path / "run", run_id="form-reverify", cfg_defaults=False,
        max_approaches=1, vigilant=vigilant, on_complete="exit",
        iterations=40, route_task_selection=False,
        infra_retry_backoff_s=[0.0], infra_retry_backoff_max_s=0.0,
        infra_outage_budget_s=0.0, approach=1,
        tasks=tasks if tasks is not None else _plan(), **cfg)
    sup._now_epoch = lambda: FAKE_NOW
    reports = sup.workspace / "artifacts" / "reports"
    reports.mkdir(parents=True)
    (reports / "v0.43-petitions.md").write_text(
        "# petitions\n\n"
        f"## Petition: {OBLIGATION}\n\n**Obligation**: {OBLIGATION}\n"
        "**Type**: self-referential\n**Evidence**: names its own sha\n")
    return sup


def _verifier(verdicts: list):
    """A verify hat answering from `verdicts` in turn (the last repeats): a
    dict is a verdict payload, `None` is an infrastructure fault."""
    seen: list[dict] = []

    def step(sup, prompt):
        tid = re.search(r"\*\*id\*\*: (\S+)", prompt).group(1)
        if tid != HELD:      # a vigilant run verifies the dependent too
            return _ok({"task_id": tid, "verdict": "verified"})
        n = len(seen)
        doc = {t["id"]: t for t in sup.run.read_tasks()["tasks"]}
        seen.append({"prompt": prompt, "held": dict(doc[HELD])})
        v = verdicts[min(n, len(verdicts) - 1)]
        return _fault() if v is None else _ok(v)
    step.seen = seen
    return step


def _pass():
    return {"task_id": HELD, "verdict": "verified"}


def _reject(reason="criterion 2 does not hold"):
    return {"task_id": HELD, "verdict": "rejected", "reason": reason}


def _completing_worker(seen: list):
    def step(sup, prompt):
        doc = sup.run.read_tasks()
        claimed = [t["id"] for t in doc["tasks"]
                   if t.get("status") == "in-progress"]
        if not claimed:          # nothing left to do: the plan is complete
            return _ok({"verdict": "plan_complete"})
        seen.append({"claimed": claimed, "held": next(
            t["status"] for t in doc["tasks"] if t["id"] == HELD)})
        for t in doc["tasks"]:
            if t["id"] in claimed:
                t["status"] = "completed"
        sup.run.write_tasks(doc)
        return _ok({"verdict": "complete", "task_id": claimed[0]})
    return step


def _no_park(sup):
    async def parked():
        raise _Parked()
    sup._park_until_resumed = parked


def _events(sup, kind):
    return [e for e in (json.loads(x) for x in
                        (sup.run.root / "events.jsonl").read_text().splitlines()
                        if x.strip()) if e.get("type") == kind]


def _tasks(sup) -> dict:
    return {t["id"]: t for t in sup.run.read_tasks()["tasks"]}


def _run_worker(sup, handlers, *, adjudicate=False):
    runner = attach_runner(sup, ScriptedRunner(handlers))
    _no_park(sup)
    try:
        asyncio.run(asyncio.wait_for(_adjudicated_step(sup) if adjudicate
                                     else sup._step_worker(), scaled(30.0)))
    except _Parked:
        pass
    return runner


async def _adjudicated_step(sup):
    """The mid-run episode on the open petition, as ahead of a verification,
    and then the worker step over what it left."""
    await sup._maybe_run_midrun_adjudication_episode()
    return await sup._step_worker()


# ---------------------------------------------------------------------------
# the verdict
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("vigilant", [False, True],
                         ids=["non-vigilant", "vigilant"])
def test_a_passing_reverify_validates_the_task_with_exactly_one_debt_row(
        tmp_path, vigilant):
    """A pass moves `petitioned -> validated`, in either mode, and the task
    here has spent all its earlier validation attempts: the re-verification
    is not the ordinary attempt-exhaustion path. The remedy is ONE debt row;
    the dependent is claimed only after the verdict."""
    sup = _supervisor(tmp_path, vigilant=vigilant)
    verify = _verifier([_pass()])
    seen: list = []
    runner = _run_worker(sup, {
        "verify": [verify], "worker": [_completing_worker(seen)],
        "review": [lambda s, p: _ok({"verdict": "verified"})]})

    assert runner.phases_seen[0] == "verify", runner.phases_seen
    assert runner.phases_seen.count("verify") >= 1
    held = _tasks(sup)[HELD]
    assert held["status"] == "validated"
    assert petitions.FORM_REVERIFY_KEY not in held
    assert held["validationAttempts"] == 3          # no attempt was counted
    debt = sup.run.read_debt()
    assert [(d["taskId"], d["clause"], d["suggested"], d["status"])
            for d in debt] == [(HELD, OBLIGATION, REMEDY, "open")]
    assert seen and seen[0]["claimed"] == [DEP] and seen[0]["held"] == "validated"
    assert [e["outcome"] for e in
            _events(sup, petitions.FORM_REVERIFY_DECIDED_EVENT)] == ["validated"]


def test_the_dependent_is_not_selectable_while_the_reverification_is_pending(
        tmp_path):
    sup = _supervisor(tmp_path)
    doc = sup.run.read_tasks()
    from ralphd.engine import scheduler
    assert scheduler.select_next_task(
        doc["tasks"], settled=sup._settled_petitioned_ids(doc)) is None
    assert [t["id"] for t in sup._outstanding_for_completion(doc)] == [HELD, DEP]


def test_a_rejecting_reverify_fails_the_task_with_the_verify_notes_and_no_retry(
        tmp_path):
    sup = _supervisor(tmp_path)
    verify = _verifier([_reject("criterion 2 is still unmet at HEAD")])
    runner = _run_worker(sup, {
        "verify": [verify], "worker": [_completing_worker([])],
        "review": [lambda s, p: _ok({"verdict": "verified"})]})

    held = _tasks(sup)[HELD]
    assert held["status"] == "failed"
    assert held["validationNotes"] == "criterion 2 is still unmet at HEAD"
    assert petitions.FORM_REVERIFY_KEY not in held
    assert runner.calls["verify"] == 1, "a rejection is never retried"
    assert sup.run.read_debt() == []
    assert [e["outcome"] for e in
            _events(sup, petitions.FORM_REVERIFY_DECIDED_EVENT)] == ["failed"]
    assert _tasks(sup)[DEP]["status"] == "pending"      # dead dependency


def test_a_verifier_fault_leaves_the_record_pending_and_it_is_retried(tmp_path):
    """No verdict is not a verdict: the task stays `petitioned` with its
    record while the verifier faults (the verify's own error retries, then the
    next pass), and the retry that reaches a verdict decides it."""
    sup = _supervisor(tmp_path)
    faults = [None] * (1 + loop_mod.LoopSupervisor.MAX_VERIFY_ERROR_RETRIES)
    verify = _verifier(faults + [_pass()])
    _run_worker(sup, {
        "verify": [verify], "worker": [_completing_worker([])],
        "review": [lambda s, p: _ok({"verdict": "verified"})]})

    assert len(verify.seen) == len(faults) + 1
    for call in verify.seen:        # pending at every call, up to the verdict
        assert call["held"]["status"] == "petitioned"
        assert petitions.FORM_REVERIFY_KEY in call["held"]
    assert _tasks(sup)[HELD]["status"] == "validated"
    assert len(sup.run.read_debt()) == 1


def test_a_resume_while_pending_runs_the_persisted_record(tmp_path):
    """A fresh supervisor over a `tasks.json` that already carries the record
    (a restart between the refutation and its verdict) runs it: the record is
    the only state."""
    sup = _supervisor(tmp_path)
    assert sup.run.read_tasks()["tasks"][0][petitions.FORM_REVERIFY_KEY] \
        == _record()
    verify = _verifier([_pass()])
    _run_worker(sup, {"verify": [verify], "worker": [_completing_worker([])],
                      "review": [lambda s, p: _ok({"verdict": "verified"})]})

    assert len(verify.seen) == 1
    assert _tasks(sup)[HELD]["status"] == "validated"
    assert len(sup.run.read_debt()) == 1


def test_a_task_with_no_record_is_never_reverified(tmp_path):
    sup = _supervisor(tmp_path, _plan(pending=False))
    verify = _verifier([_pass()])
    runner = attach_runner(sup, ScriptedRunner({
        "verify": [verify], "review": [lambda s, p: _ok({"verdict": "verified"})],
        "worker": [lambda s, p: _ok({"verdict": "no_verdict"})]}))
    asyncio.run(sup._reverify_pending_form_remedies())

    assert not verify.seen and not runner.phases_seen
    assert _tasks(sup)[HELD]["status"] == "petitioned"


# ---------------------------------------------------------------------------
# cancellation: the newer decision stands
# ---------------------------------------------------------------------------


def test_a_waiver_recorded_while_pending_cancels_the_record(tmp_path):
    sup = _supervisor(tmp_path)
    state.write_amendment(loop_mod.CONFIG_DIR, HELD, "accepted as is",
                          waive=True, approach=1)
    verify = _verifier([_pass()])
    seen: list = []
    _run_worker(sup, {"verify": [verify], "worker": [_completing_worker(seen)],
                      "review": [lambda s, p: _ok({"verdict": "verified"})]})

    assert not verify.seen, "a settled petition is not re-verified"
    held = _tasks(sup)[HELD]
    assert held["status"] == "skipped"              # the waiver settles it
    assert held["waivedBy"]
    assert petitions.FORM_REVERIFY_KEY not in held
    assert sup.run.read_debt() == []
    assert [e["reason"] for e in _events(
        sup, petitions.FORM_REVERIFY_CANCELLED_EVENT)] == ["status_skipped"]
    assert seen and seen[0]["claimed"] == [DEP]


def test_an_operator_status_ruling_while_pending_cancels_the_record(tmp_path):
    sup = _supervisor(tmp_path)
    state.write_amendment(loop_mod.CONFIG_DIR, HELD, "ruled", status="skipped",
                          approach=1)
    verify = _verifier([_pass()])
    _run_worker(sup, {"verify": [verify], "worker": [_completing_worker([])],
                      "review": [lambda s, p: _ok({"verdict": "verified"})]})

    assert not verify.seen
    held = _tasks(sup)[HELD]
    assert held["status"] == "skipped"              # the ruling stands
    assert petitions.FORM_REVERIFY_KEY not in held
    assert [e["reason"] for e in
            _events(sup, petitions.FORM_REVERIFY_CANCELLED_EVENT)] \
        == ["status_skipped"]


def test_a_validated_successor_supersedes_a_pending_record(tmp_path):
    plan = _plan() + [{"id": "003", "title": "the replacement",
                       "status": "validated", "supersedes": [HELD],
                       "successCriteria": "it holds"}]
    sup = _supervisor(tmp_path, plan)
    verify = _verifier([_pass()])
    _run_worker(sup, {"verify": [verify], "worker": [_completing_worker([])],
                      "review": [lambda s, p: _ok({"verdict": "verified"})]})

    assert not verify.seen
    held = _tasks(sup)[HELD]
    assert held["status"] == "petitioned"       # until the supervisor rules
    assert petitions.FORM_REVERIFY_KEY not in held
    assert [e["reason"] for e in
            _events(sup, petitions.FORM_REVERIFY_CANCELLED_EVENT)] \
        == ["superseded"]


def test_a_ruling_that_lands_while_the_verify_runs_beats_its_verdict(tmp_path):
    """Eligibility is checked again before the verdict is applied: the verify
    passes, but an operator waiver landed while it ran, so the task is not
    validated, no debt row is written and the record is cancelled."""
    sup = _supervisor(tmp_path)

    def verify(sup_, prompt):
        state.write_amendment(loop_mod.CONFIG_DIR, HELD, "accepted",
                              waive=True, approach=1)
        return _ok(_pass())
    _run_worker(sup, {"verify": [verify], "worker": [_completing_worker([])],
                      "review": [lambda s, p: _ok({"verdict": "verified"})]})

    held = _tasks(sup)[HELD]
    assert held["status"] == "skipped" and held["waivedBy"]
    assert petitions.FORM_REVERIFY_KEY not in held
    assert sup.run.read_debt() == []
    assert not _events(sup, petitions.FORM_REVERIFY_DECIDED_EVENT)
    assert [e["reason"] for e in _events(
        sup, petitions.FORM_REVERIFY_CANCELLED_EVENT)] == ["status_skipped"]


@pytest.mark.parametrize("ruling,expected", [
    ({"status": "skipped"}, "skipped"),
    ({"status": "validated"}, "validated"),
    ({"reopen": True}, "pending"),
])
def test_an_operator_status_ruling_recorded_while_the_verify_runs_beats_its_verdict(
        tmp_path, ruling, expected):
    """A status (or reopen) ruling recorded while the form re-verification
    ran is applied before its verdict: the newer ruling decides the task,
    the record is cancelled, and the verify's pass writes no debt row and no
    decided event."""
    sup = _supervisor(tmp_path)

    def verify(sup_, prompt):
        state.write_amendment(loop_mod.CONFIG_DIR, HELD, "ruled", approach=1,
                              **ruling)
        return _ok(_pass())
    _run_worker(sup, {"verify": [verify], "worker": [_completing_worker([])],
                      "review": [lambda s, p: _ok({"verdict": "verified"})]})

    held = _tasks(sup)[HELD]
    assert petitions.FORM_REVERIFY_KEY not in held
    assert not _events(sup, petitions.FORM_REVERIFY_DECIDED_EVENT)
    assert sup.run.read_debt() == []
    cancelled = [e["reason"] for e in
                 _events(sup, petitions.FORM_REVERIFY_CANCELLED_EVENT)]
    assert cancelled == [f"status_{expected}"]
    if ruling.get("status"):
        applied = [(e.get("previous"), e.get("status")) for e in
                   _events(sup, "amendment_status_applied")
                   if e.get("taskId") == HELD]
        assert applied[:1] == [("petitioned", expected)]
        assert held["status"] == expected
    else:   # reopened to `pending`: the worker may then take it up
        assert [e["taskId"] for e in
                _events(sup, state.TASK_REOPENED_EVENT)] == [HELD]
        assert held["status"] not in ("validated", "failed", "petitioned")


# ---------------------------------------------------------------------------
# the other adjudication contexts
# ---------------------------------------------------------------------------


def _refute(remedy_type: str = "form", remedy: str = REMEDY) -> list[dict]:
    return [{"obligation": OBLIGATION, "adjudication": "REFUTED",
             "remedy": remedy, "remedy_type": remedy_type}]


def test_a_final_verified_verdict_that_carries_the_refutation_is_deferred_until_the_reverify(
        tmp_path):
    """A final review that is otherwise `verified` and refutes the petition
    with a `form` remedy does not end the run: the pending record is a
    terminal-success blocker with its own declared edge, the worker loop runs
    the verify, and the next review concludes."""
    sup = _supervisor(tmp_path, _plan(pending=False))
    plan = sup.run.read_tasks()
    plan["tasks"] = [plan["tasks"][0]]       # the held task alone
    sup.run.write_tasks(plan)
    verdicts = iter([
        {"verdict": "verified", "reason": "all good",
         "petition_adjudications": _refute()},
        {"verdict": "verified", "reason": "all good"}])
    verify = _verifier([_pass()])
    runner = attach_runner(sup, ScriptedRunner({
        "review": [lambda s, p: _ok(next(verdicts))], "verify": [verify],
        "worker": [lambda s, p: _ok({"verdict": "plan_complete"})]}))
    _no_park(sup)

    first = asyncio.run(asyncio.wait_for(sup._step_review(), scaled(30.0)))

    assert first == ("advance", "worker", "form_reverify_pending_at_verified")
    assert sup.run.read_status().get("state") != "succeeded"
    assert _tasks(sup)[HELD]["status"] == "petitioned"
    assert petitions.FORM_REVERIFY_KEY in _tasks(sup)[HELD]

    asyncio.run(asyncio.wait_for(sup._step_worker(), scaled(30.0)))
    assert _tasks(sup)[HELD]["status"] == "validated"
    assert len(verify.seen) == 1

    second = asyncio.run(asyncio.wait_for(sup._step_review(), scaled(30.0)))
    assert second == ("done", "succeeded")
    assert runner.phases_seen.count("review") == 2
    assert len(sup.run.read_debt()) == 1


def test_the_terminal_success_blockers_name_a_pending_reverification(tmp_path):
    sup = _supervisor(tmp_path)
    blockers = sup._terminal_success_blockers()
    assert any("form re-verification" in b and HELD in b for b in blockers)
    assert sup._pending_at_verified_guard() == "form_reverify_pending_at_verified"
    # once the record is gone the blocker is gone
    sup._cancel_form_reverify(HELD, "test")
    assert sup._terminal_success_blockers() == []


def _only_held(sup):
    plan = sup.run.read_tasks()
    plan["tasks"] = [plan["tasks"][0]]       # the held task alone
    sup.run.write_tasks(plan)


def _newer_waiver(sup):
    state.write_amendment(loop_mod.CONFIG_DIR, HELD, "accepted as is",
                          waive=True, approach=1)


def _newer_status_ruling(sup):
    doc = sup.run.read_tasks()
    doc["tasks"][0]["status"] = "skipped"
    sup.run.write_tasks(doc)


@pytest.mark.parametrize("newer,reason,status", [
    (_newer_waiver, "status_skipped", "skipped"),
    (_newer_status_ruling, "status_skipped", "skipped"),
], ids=["waiver", "status-ruling"])
def test_a_decision_recorded_after_the_refutation_is_cancelled_before_final_success(
        tmp_path, newer, reason, status):
    """A record persisted by REFUTED(form) and made ineligible by a newer
    decision before the VERIFIED edge is removed by the engine at that edge:
    the final review succeeds, the newer decision is preserved, exactly one
    cancellation event names why, and no verify is dispatched and no remedy
    debt is written for it."""
    sup = _supervisor(tmp_path)
    _only_held(sup)
    newer(sup)
    verify = _verifier([_pass()])
    runner = attach_runner(sup, ScriptedRunner({
        "review": [lambda s, p: _ok({"verdict": "verified",
                                      "reason": "all good"})],
        "verify": [verify]}))
    _no_park(sup)

    edge = asyncio.run(asyncio.wait_for(sup._step_review(), scaled(30.0)))

    assert edge == ("done", "succeeded"), edge
    assert sup.run.read_status().get("state") == "succeeded"
    held = _tasks(sup)[HELD]
    assert petitions.FORM_REVERIFY_KEY not in held
    assert held["status"] == status          # the newer decision stands
    assert [e["reason"] for e in
            _events(sup, petitions.FORM_REVERIFY_CANCELLED_EVENT)] == [reason]
    assert not _events(sup, petitions.FORM_REVERIFY_DECIDED_EVENT)
    assert not verify.seen and "verify" not in runner.phases_seen
    assert sup.run.read_debt() == []


def test_a_cancelled_record_is_cancelled_once_however_often_success_is_asked(
        tmp_path):
    sup = _supervisor(tmp_path)
    _only_held(sup)
    _newer_waiver(sup)

    assert sup._terminal_success_blockers() == []
    assert sup._terminal_success_blockers() == []
    assert sup._pending_at_verified_guard() == "steering_pending_at_verified"

    assert petitions.FORM_REVERIFY_KEY not in _tasks(sup)[HELD]
    assert len(_events(sup, petitions.FORM_REVERIFY_CANCELLED_EVENT)) == 1


def test_only_the_ineligible_record_is_cancelled_and_the_eligible_one_still_defers_success(
        tmp_path):
    """Two held tasks carry a record; a waiver settles one. Final success is
    still deferred for the other (its record is kept), and only the settled
    one's record is cancelled."""
    other = {"id": "004", "title": "another impossible one",
             "status": "petitioned", "successCriteria": "it holds",
             "validationAttempts": 3,
             petitions.FORM_REVERIFY_KEY: {
                 "obligation": "Task 004: another impossible one",
                 "remedy": REMEDY}}
    sup = _supervisor(tmp_path)
    doc = sup.run.read_tasks()
    doc["tasks"] = [doc["tasks"][0], other]
    sup.run.write_tasks(doc)
    _newer_waiver(sup)

    blockers = sup._terminal_success_blockers()

    assert any("form re-verification" in b and "004" in b for b in blockers)
    assert not any(HELD in b for b in blockers)
    tasks = _tasks(sup)
    assert petitions.FORM_REVERIFY_KEY not in tasks[HELD]
    assert petitions.FORM_REVERIFY_KEY in tasks["004"]
    cancelled = _events(sup, petitions.FORM_REVERIFY_CANCELLED_EVENT)
    assert [(e["taskId"], e["reason"]) for e in cancelled] == [(HELD, "settled")]
    assert sup._pending_at_verified_guard() == "form_reverify_pending_at_verified"


def test_a_decision_recorded_after_the_refutation_is_cancelled_at_the_phase_gate(
        tmp_path):
    tasks = [{"id": HELD, "title": TITLE, "status": "petitioned",
              "phase": "one", "successCriteria": CRITERIA,
              "validationAttempts": 3,
              petitions.FORM_REVERIFY_KEY: _record()}]
    sup = _supervisor(tmp_path, tasks)
    doc = sup.run.read_tasks()
    doc["phases"] = [{"id": "one", "title": "One", "gate": "closed"}]
    sup.run.write_tasks(doc)
    # eligible: the phase gate is held for it, the record stays
    assert any("form re-verification" in b for b in sup._phase_pass_blockers("one"))
    assert petitions.FORM_REVERIFY_KEY in _tasks(sup)[HELD]

    _newer_waiver(sup)

    assert not any("form re-verification" in b
                   for b in sup._phase_pass_blockers("one"))
    assert petitions.FORM_REVERIFY_KEY not in _tasks(sup)[HELD]
    assert len(_events(sup, petitions.FORM_REVERIFY_CANCELLED_EVENT)) == 1


def test_a_passing_phase_review_that_carries_the_refutation_waits_for_the_reverify(
        tmp_path):
    """A phase review that passes while refuting a phase task's petition with
    a `form` remedy does not open the gate: it is held (`_phase_pass_blockers`)
    and the loop runs the re-verification first; once validated the phase is
    reviewed again and its gate passes. The first review is called here, with
    the order switched off: the loop starts none over an open petition
    (v0.46 R4.1)."""
    tasks = [
        {"id": HELD, "title": TITLE, "status": "petitioned", "phase": "one",
         "successCriteria": CRITERIA, "validationAttempts": 3},
        {"id": DEP, "title": "second phase", "status": "pending",
         "phase": "two", "successCriteria": "it builds"}]
    sup = _supervisor(tmp_path, tasks)
    doc = sup.run.read_tasks()
    doc["phases"] = [{"id": "one", "title": "One", "gate": "closed"},
                     {"id": "two", "title": "Two", "gate": "closed"}]
    sup.run.write_tasks(doc)
    reviews = iter([
        {"verdict": "verified", "reason": "phase fine",
         "petition_adjudications": _refute()},
        {"verdict": "verified", "reason": "phase fine"}])
    verify = _verifier([_pass()])
    seen: list = []
    review = [lambda s, p: _ok(next(reviews, {"verdict": "verified"}))]
    attach_runner(sup, ScriptedRunner({"review": review}))
    sup._judge_sent_back = lambda: None
    asyncio.run(sup._run_phase_review("one"))
    del sup._judge_sent_back
    assert sup.run.read_tasks()["phases"][0]["gate"] == "closed"
    runner = _run_worker(sup, {
        "review": review, "verify": [verify],
        "worker": [_completing_worker(seen)]})

    assert runner.phases_seen[:2] == ["verify", "review"], runner.phases_seen
    phases = {p["id"]: p["gate"] for p in sup.run.read_tasks()["phases"]}
    assert phases["one"] == "passed"
    assert _tasks(sup)[HELD]["status"] == "validated"
    assert len(sup.run.read_debt()) == 1
    assert seen and seen[0]["claimed"] == [DEP]


# ---------------------------------------------------------------------------
# the early-verdict success edge, and the peer gate's approval edge
# ---------------------------------------------------------------------------


def _checkpoint_then_timeout(sup, prompt):
    """A review that records an early `verified` checkpoint (`record-
    verdict`) and is then cut off by the full iteration timeout: the run
    concludes on the checkpoint (`_conclude_on_provisional_verdict`)."""
    state.write_review_early_verdict(
        sup.run.root, approach=1, verdict="verified", reason="now addressed",
        findings_path=None)
    return _timed_out_review()


def _timed_out_review(sup=None, prompt=None):
    r = IterationResult(exit_code=None, timed_out=True, duration_s=5.0)
    r.interrupted = True
    r.final_text = "interrupted"
    r.usage = {"input": 3, "output": 1, "totalTokens": 4}
    return r


def _reject_elsewhere_and_refute(sup, prompt):
    """A run-ending review that rejects on an incurable, unrelated finding
    and REFUTES the petition with a `form` remedy (the record is persisted
    by the real review handler)."""
    from ralphd.engine import findings
    findings.write_findings_json(sup.run.findings_json_file, [
        {"severity": "blocking", "curable": False,
         "clause": "Independent review issue", "evidence": "separate issue"}])
    return _ok({"verdict": "rejected", "reason": "separate issue",
                "petition_adjudications": _refute()})


def _resume_from_pause(sup):
    async def go():
        paused = asyncio.create_task(sup._step_paused())
        await asyncio.sleep(0)
        sup.resume()
        return await paused
    return asyncio.run(asyncio.wait_for(go(), scaled(3.0)))


@pytest.mark.parametrize("settle", [False, True],
                         ids=["eligible", "clause-waived"])
def test_an_early_verified_checkpoint_asks_the_form_reverification_question(
        tmp_path, settle):
    """REFUTED(form) is persisted by a real review pass that parks for the
    operator; after the resume, the next review records a `verified`
    checkpoint and is cut off. A clause waiver recorded in between makes the
    record stale: success cancels it once (the waiver stands, no verify, no
    debt). Without the waiver the record is still eligible and success is
    deferred to the worker, exactly as on the ordinary VERIFIED edge."""
    sup = _supervisor(tmp_path, _plan(pending=False)[:1],
                      replan_at_parks=False)
    _no_park(sup)
    runner = attach_runner(sup, ScriptedRunner({
        "review": [_reject_elsewhere_and_refute, _checkpoint_then_timeout]}))

    first = asyncio.run(asyncio.wait_for(sup._step_review(), scaled(30.0)))
    assert first == ("advance", "paused", "operator_input_needed"), first
    assert petitions.FORM_REVERIFY_KEY in _tasks(sup)[HELD]
    if settle:
        state.write_waiver(sup.run.root, clause=OBLIGATION,
                           finding="operator accepts petition", judge="review")
    assert _resume_from_pause(sup)[:2] == ("advance", "review")

    second = asyncio.run(asyncio.wait_for(sup._step_review(), scaled(30.0)))

    held = _tasks(sup)[HELD]
    cancelled = _events(sup, petitions.FORM_REVERIFY_CANCELLED_EVENT)
    assert runner.phases_seen == ["review", "review"]
    assert not _events(sup, petitions.FORM_REVERIFY_DECIDED_EVENT)
    assert sup.run.read_debt() == []
    assert held["status"] == "petitioned"
    if settle:
        assert second == ("done", "succeeded"), second
        assert sup.run.read_status().get("state") == "succeeded"
        assert sup.run.waiver_entries()[0]["clause"] == OBLIGATION
        assert petitions.FORM_REVERIFY_KEY not in held
        assert [(e["taskId"], e["reason"]) for e in cancelled] == [
            (HELD, "settled")]
    else:
        assert second == ("advance", "worker",
                          "form_reverify_pending_at_verified"), second
        assert sup.run.read_status().get("state") != "succeeded"
        assert held[petitions.FORM_REVERIFY_KEY] == _record()
        assert cancelled == []
        assert not _events(sup, "review_provisional_verdict_concluded")


@pytest.mark.parametrize("newer,reason,status", [
    (_newer_waiver, "status_skipped", "skipped"),
    (_newer_status_ruling, "status_skipped", "skipped"),
], ids=["waiver", "status-ruling"])
def test_a_stale_record_is_cancelled_once_on_the_early_verdict_success_edge(
        tmp_path, newer, reason, status):
    sup = _supervisor(tmp_path)
    _only_held(sup)
    newer(sup)
    verify = _verifier([_pass()])
    runner = attach_runner(sup, ScriptedRunner({
        "review": [_checkpoint_then_timeout], "verify": [verify]}))
    _no_park(sup)

    edge = asyncio.run(asyncio.wait_for(sup._step_review(), scaled(30.0)))

    assert edge == ("done", "succeeded"), edge
    status_doc = sup.run.read_status()
    assert status_doc.get("state") == "succeeded"
    assert status_doc["provisionalVerdict"]["verdict"] == "verified"
    held = _tasks(sup)[HELD]
    assert petitions.FORM_REVERIFY_KEY not in held
    assert held["status"] == status
    assert [e["reason"] for e in
            _events(sup, petitions.FORM_REVERIFY_CANCELLED_EVENT)] == [reason]
    assert not verify.seen and "verify" not in runner.phases_seen
    assert sup.run.read_debt() == []


def test_a_checkpoint_deferred_for_a_reverify_cannot_conclude_after_it_fails(
        tmp_path):
    """The deferred checkpoint judged the plan before the re-verification's
    verdict: it is dropped with the deferral, so once the verify has failed
    the task, a later review cut off with no checkpoint of its own ends
    unjudged, never `succeeded` on the stale VERIFIED."""
    sup = _supervisor(tmp_path)
    _only_held(sup)
    verify = _verifier([_reject()])
    runner = attach_runner(sup, ScriptedRunner({
        "review": [_checkpoint_then_timeout, _timed_out_review],
        "verify": [verify]}))
    _no_park(sup)

    first = asyncio.run(asyncio.wait_for(sup._step_review(), scaled(30.0)))
    assert first == ("advance", "worker", "form_reverify_pending_at_verified")
    assert not sup.run.review_early_verdict_file.exists()
    assert sup._decisive_review_checkpoint(1) is None

    assert asyncio.run(sup._reverify_pending_form_remedies()) is True
    assert _tasks(sup)[HELD]["status"] == "failed"

    second = asyncio.run(asyncio.wait_for(sup._step_review(), scaled(30.0)))

    assert second != ("done", "succeeded"), second
    assert sup.run.read_status().get("state") != "succeeded"
    assert not any(e.get("signal") == "VERIFIED"
                   for e in _events(sup, "signal"))
    assert runner.phases_seen.count("verify") == 1


def test_an_ordinary_verified_deferral_for_a_reverify_drops_the_checkpoint(
        tmp_path):
    sup = _supervisor(tmp_path, _plan(pending=False)[:1])

    def verified_with_checkpoint(s, prompt):
        state.write_review_early_verdict(
            s.run.root, approach=1, verdict="verified", reason="all good",
            findings_path=None)
        return _ok({"verdict": "verified", "reason": "all good",
                    "petition_adjudications": _refute()})
    attach_runner(sup, ScriptedRunner({"review": [verified_with_checkpoint]}))
    _no_park(sup)

    edge = asyncio.run(asyncio.wait_for(sup._step_review(), scaled(30.0)))

    assert edge == ("advance", "worker", "form_reverify_pending_at_verified")
    assert petitions.FORM_REVERIFY_KEY in _tasks(sup)[HELD]
    assert not sup.run.review_early_verdict_file.exists()


def test_a_waiver_recorded_while_the_peer_gate_runs_is_cancelled_at_its_approval(
        tmp_path):
    sup = _supervisor(tmp_path, peer_verdict_gate=True)
    _only_held(sup)

    def gate(s, prompt):
        _newer_waiver(s)        # lands while the gate runs
        return _ok({"verdict": "verified", "reason": "fine"})
    runner = attach_runner(sup, ScriptedRunner({"verdict_gate": [gate]}))
    _no_park(sup)
    sup._advance("review", "verdict_gate", "verified_peer_verdict_gate_enabled")

    edge = asyncio.run(asyncio.wait_for(sup._step_verdict_gate(), scaled(30.0)))

    assert edge == ("done", "succeeded"), edge
    held = _tasks(sup)[HELD]
    assert petitions.FORM_REVERIFY_KEY not in held
    # v0.46 R3.2: applied before the gate's verdict is taken
    assert held["status"] == "skipped" and held["waivedBy"]
    assert [e["reason"] for e in
            _events(sup, petitions.FORM_REVERIFY_CANCELLED_EVENT)] == [
                "status_skipped"]
    assert "verify" not in runner.phases_seen
    assert sup.run.read_debt() == []


def test_a_substance_remedy_is_unchanged_the_task_fails_and_no_reverify_runs(
        tmp_path):
    sup = _supervisor(tmp_path, _plan(pending=False))
    remedy = "write the missing migration. Done when: the migration runs"
    changed = sup._apply_refuted_petition_adjudications(
        _refute("substance", remedy))

    assert changed == [HELD]
    held = _tasks(sup)[HELD]
    assert held["status"] == "failed" and held["validationNotes"] == remedy
    assert petitions.FORM_REVERIFY_KEY not in held
    verify = _verifier([_pass()])
    attach_runner(sup, ScriptedRunner({"verify": [verify]}))
    assert asyncio.run(sup._reverify_pending_form_remedies()) is False
    assert not verify.seen


# ---------------------------------------------------------------------------
# the prompt, and the transition's own rules
# ---------------------------------------------------------------------------


def test_the_built_verify_prompt_carries_the_remedy_and_says_it_is_no_criterion(
        tmp_path):
    sup = _supervisor(tmp_path)
    task = _tasks(sup)[HELD]
    extra = sup._verify_task_extra(
        task, form_remedy=petitions.pending_form_reverify(task))

    assert "## Form remedy recorded by review" in extra
    head, _, body = extra.partition("## Form remedy recorded by review")
    assert REMEDY in body and OBLIGATION in body
    assert "NOT a criterion" in body
    assert f"**successCriteria**: {CRITERIA}" in head
    # the criteria are not rewritten to include the remedy
    assert REMEDY not in head
    # an ordinary verify prompt has no such section
    ordinary = sup._verify_task_extra(task)
    assert ordinary.count("Form remedy recorded by review") == 0


def test_the_form_reverify_prompt_does_not_narrow_the_verifier_to_the_criteria(
        tmp_path):
    sup = _supervisor(tmp_path)
    task = _tasks(sup)[HELD]
    prompt = " ".join(sup.build_prompt(
        "verify", extra=sup._verify_task_extra(
            task, form_remedy=petitions.pending_form_reverify(task)),
        prompt_name="task-verify").split())

    assert "Judge only" not in prompt
    section = prompt.split("## Form remedy recorded by review", 1)[1]
    assert "against its own **successCriteria**" not in section
    assert "The remedy is advice and NOT a criterion" in section
    assert "with what is settled about this task" in section
    assert "settle the clause they name, and only that" in prompt


def test_the_form_reverify_prompt_is_what_the_dispatched_verify_sees(tmp_path):
    sup = _supervisor(tmp_path)
    verify = _verifier([_pass()])
    _run_worker(sup, {"verify": [verify], "worker": [_completing_worker([])],
                      "review": [lambda s, p: _ok({"verdict": "verified"})]})
    prompt = verify.seen[0]["prompt"]
    assert "## Form remedy recorded by review" in prompt and REMEDY in prompt


def test_only_the_engine_transition_may_leave_petitioned_for_validated_or_failed():
    for vigilant in (False, True):
        for target in ("validated", "failed"):
            assert not transitions.is_legal_task_status_transition(
                "petitioned", target, vigilant)
            assert transitions.is_legal_task_status_transition(
                "petitioned", target, vigilant, form_reverify=True)
        # a hat report is refused, and the engine flag opens nothing else
        assert not transitions.is_legal_task_status_transition(
            "petitioned", "pending", vigilant, form_reverify=True)
        assert not transitions.is_legal_task_status_transition(
            "failed", "validated", vigilant, form_reverify=True)
        assert transitions.task_status_report_errors(
            {"task_status": "validated"}, "petitioned", vigilant)


# ---------------------------------------------------------------------------
# a real hold: the record is made by the review episode `_step_worker` runs
# ---------------------------------------------------------------------------


def _hold_judge(remedy_type: str = "form", remedy: str = REMEDY):
    """The mid-run adjudication episode's review hat: it REFUTES the held
    task's petition (the real handler persists the record, or fails the task
    for a `substance` remedy)."""
    def step(sup, prompt):
        return _ok({"verdict": "rejected", "reason": "adjudicating the hold",
                    "petition_adjudications": _refute(remedy_type, remedy)})
    return step


def _held_plan(**held) -> list[dict]:
    """The held task carries NO record: only `_step_worker`'s own hold
    episode can create one. Its earlier validation attempts are spent."""
    return _plan(pending=False, **held)


@pytest.mark.parametrize("vigilant", [False, True],
                         ids=["non-vigilant", "vigilant"])
def test_a_real_hold_whose_refutation_passes_reverification_validates_without_a_park(
        tmp_path, vigilant):
    """PRD v0.43 A.7 through the loop: the dependent waits on a `petitioned`
    task, `_step_worker` runs the adjudication episode, review REFUTES with a
    `form` remedy, and the loop runs one verify before the hold check can
    park it. The pass validates the task (exhausted attempts notwithstanding),
    writes exactly one debt row, and only then is the dependent claimed."""
    sup = _supervisor(tmp_path, _held_plan(), vigilant=vigilant)
    assert petitions.FORM_REVERIFY_KEY not in _tasks(sup)[HELD]
    verify = _verifier([_pass()])
    seen: list = []
    runner = _run_worker(sup, {
        "review": [_hold_judge()], "verify": [verify],
        "worker": [_completing_worker(seen)]}, adjudicate=True)

    assert runner.phases_seen[:3] == ["review", "verify", "worker"], \
        runner.phases_seen
    assert runner.phases_seen.count("review") == 1
    assert len(verify.seen) == 1
    # the verify saw the record the episode persisted, and the remedy
    assert verify.seen[0]["held"]["status"] == "petitioned"
    assert petitions.pending_form_reverify(verify.seen[0]["held"]) == _record()
    assert "## Form remedy recorded by review" in verify.seen[0]["prompt"]
    held = _tasks(sup)[HELD]
    assert held["status"] == "validated"
    assert petitions.FORM_REVERIFY_KEY not in held
    assert held["validationAttempts"] == 3
    assert [(d["taskId"], d["clause"], d["suggested"], d["status"])
            for d in sup.run.read_debt()] == [
        (HELD, OBLIGATION, REMEDY, "open")]
    assert seen and seen[0]["claimed"] == [DEP] and seen[0]["held"] == "validated"
    assert not _events(sup, "input.parked")
    assert [e["outcome"] for e in
            _events(sup, petitions.FORM_REVERIFY_DECIDED_EVENT)] == ["validated"]


def test_a_real_hold_whose_reverification_rejects_fails_the_task_and_is_not_retried(
        tmp_path):
    sup = _supervisor(tmp_path, _held_plan())
    verify = _verifier([_reject("criterion 2 is still unmet at HEAD")])
    runner = _run_worker(sup, {
        "review": [_hold_judge()], "verify": [verify],
        "worker": [_completing_worker([])]}, adjudicate=True)

    held = _tasks(sup)[HELD]
    assert held["status"] == "failed"
    assert held["validationNotes"] == "criterion 2 is still unmet at HEAD"
    assert petitions.FORM_REVERIFY_KEY not in held
    assert runner.calls["verify"] == 1, "a rejection is never retried"
    assert runner.calls["review"] == 1
    assert sup.run.read_debt() == []
    assert _tasks(sup)[DEP]["status"] == "pending"


def test_a_real_hold_survives_a_verifier_fault_and_a_fresh_supervisor_retries_it(
        tmp_path):
    """The episode persists the record; the verifier then faults on every
    attempt of this pass, so the task stays `petitioned` with its record
    (no verdict, no debt). A NEW supervisor over the same run directory (the
    resume) reads the record from `tasks.json` and the retry decides it."""
    sup = _supervisor(tmp_path, _held_plan())
    faults = [None] * (1 + loop_mod.LoopSupervisor.MAX_VERIFY_ERROR_RETRIES)
    first = _verifier(faults)
    sup.cfg.iterations = 1 + len(faults)   # review + the faulting verifies
    runner = attach_runner(sup, ScriptedRunner({
        "review": [_hold_judge()], "verify": [first],
        "worker": [_completing_worker([])]}))
    _no_park(sup)
    try:
        asyncio.run(asyncio.wait_for(_adjudicated_step(sup), scaled(30.0)))
    except _Parked:
        pass

    assert runner.calls["review"] == 1 and len(first.seen) >= 1
    held = _tasks(sup)[HELD]
    assert held["status"] == "petitioned"
    assert petitions.pending_form_reverify(held) == _record()
    assert sup.run.read_debt() == []
    assert not _events(sup, petitions.FORM_REVERIFY_DECIDED_EVENT)

    # the resume: a fresh supervisor, the same run directory, no new plan
    again = make_supervisor(
        tmp_path / "run", run_id="form-reverify", cfg_defaults=False,
        max_approaches=1, vigilant=False, on_complete="exit", iterations=40,
        route_task_selection=False, infra_retry_backoff_s=[0.0],
        infra_retry_backoff_max_s=0.0, infra_outage_budget_s=0.0, approach=1)
    again._now_epoch = lambda: FAKE_NOW
    second = _verifier([_pass()])
    seen: list = []
    runner2 = _run_worker(again, {
        "review": [lambda s, p: _ok({"verdict": "verified"})],
        "verify": [second], "worker": [_completing_worker(seen)]})

    assert runner2.phases_seen[0] == "verify", runner2.phases_seen
    assert runner2.calls.get("review", 0) == 0, "the hold is not re-adjudicated"
    assert len(second.seen) == 1
    assert _tasks(again)[HELD]["status"] == "validated"
    assert len(again.run.read_debt()) == 1
    assert seen and seen[0]["claimed"] == [DEP]


def test_a_real_hold_with_a_substance_remedy_still_fails_the_task_and_runs_no_verify(
        tmp_path):
    sup = _supervisor(tmp_path, _held_plan())
    remedy = "write the missing migration. Done when: the migration runs"
    verify = _verifier([_pass()])
    runner = _run_worker(sup, {
        "review": [_hold_judge("substance", remedy)], "verify": [verify],
        "worker": [_completing_worker([])]}, adjudicate=True)

    held = _tasks(sup)[HELD]
    assert held["status"] == "failed" and held["validationNotes"] == remedy
    assert petitions.FORM_REVERIFY_KEY not in held
    assert not verify.seen and "verify" not in runner.phases_seen
    assert not _events(sup, petitions.FORM_REVERIFY_RECORDED_EVENT)
