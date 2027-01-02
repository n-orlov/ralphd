"""PRD v0.46 R3.2: a ruling on a task that is open. Its criteria are replaced
between two iterations, and what a worker or a verifier says about the older ones
counts for nothing.

Every ruling here is recorded by the real `ralphctl amend`, most of them while a
hat is at work.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import subprocess

import pytest

from ralphd.engine import state, transitions
from ralphd.engine.loop import REJECTED_EVENT
from ralphd.engine.plan_guard import PlanGuard
from tests.component.engine.test_cure_invalidates import (
    RECORD_PATH, _blocking_curable_finding)
from tests.component.engine.test_petition_filing import Died, _dies, left
from tests.component.engine.test_rulings_applied import (CRITERIA, DEFERRED,
                                                         FORMS, NEW, ONE_LEFT,
                                                         Ruled, petition)
from tests.component.engine.test_rulings_in_prompts import HATS, built, judged
from tests.component.engine.test_stagnation_parks import (STALLED, Claims,
                                                          split_plan)
from tests.covers import covers
from tests.parklib import ParkedRun, completing_worker, ok, reply, task

pytestmark = covers("SPEC §5.3")

COMPLETE = {"verdict": "complete", "task_id": "001"}
VERIFIED = {"verdict": "verified", "task_id": "001"}
REJECTED = {"verdict": "rejected", "task_id": "001", "reason": "two rows miss"}
OPEN = {
    "pending": {}, "in-progress": {}, "awaiting-validation": {},
    "validation-failed": {"validationNotes": "two rows miss"},
    "deferred": {**DEFERRED, "deferredNeedsOperator": True},
    "deferred behind": {"deferredBehind": ["003"], "deferredReason": "later",
                        "deferredBehindAdded": ["003"]},
}
MOVING = ("text", "clause", "clause-waive", "waive")


@pytest.fixture
def run_of(tmp_path, monkeypatch, capsys):
    def make(status="pending", **kw) -> Ruled:
        run = Ruled(tmp_path, monkeypatch, capsys, status, **kw)
        doc = run.doc
        doc["tasks"][0]["validationAttempts"] = 2
        run.sup.run.write_tasks(doc)
        return run
    return make


def ruling(run: list, argv=(NEW,), then=None):
    """A hat's step during which the supervisor rules on task 001 of the run that
    `run` will hold."""
    def step(sup, prompt=""):
        run[0].amend(*argv)
        return then(sup, prompt) if callable(then) else ok(then)
    return step


def rows(run) -> dict[str, dict]:
    return {t["id"]: t for t in run.doc["tasks"]}


# -- at the boundary ----------------------------------------------------------

@pytest.mark.parametrize("state_of", OPEN)
@pytest.mark.parametrize("form", MOVING)
def test_a_ruling_moves_an_open_task_in_one_write(
        run_of, monkeypatch, form, state_of):
    argv, criteria, _ = FORMS[form]
    fields = OPEN[state_of]
    status = state_of if state_of in transitions.TASK_STATUS_TABLE or (
        state_of == "awaiting-validation") else "pending"
    run = run_of(status, others=[task("003", "failed")], **fields)
    if "deferredBehind" in fields:
        doc = run.doc
        doc["tasks"][0]["dependsOn"] = ["003"]
        run.sup.run.write_tasks(doc)
    file = run.amend(*argv)
    writes = []
    write = run.sup.run.write_tasks
    monkeypatch.setattr(run.sup.run, "write_tasks",
                        lambda doc: (writes.append(copy.deepcopy(doc)), write(doc)))
    run.boundary()
    run.boundary()

    [written] = writes
    row = written["tasks"][0]
    assert row == run.row
    assert (row["validationAttempts"], row["priorValidationAttempts"]) == (0, 2)
    kept = {k: v for k, v in fields.items() if k.startswith("defer")}
    if criteria is None:
        assert (row["status"], row["waivedBy"]) == ("skipped", file)
        assert not set(kept) & set(row) and not row.get("dependsOn")
        assert run.runnable() == ["002"]
    else:
        assert row["status"] == "pending"
        assert row["successCriteria"] == row["criteriaOfRecord"] == criteria
        assert row["criteriaFingerprint"] == hashlib.sha256(
            criteria.encode()).hexdigest()
        assert {k: row.get(k) for k in kept} == kept
        # a deferral holds it until it ends
        assert run.runnable() == ([] if kept else ["001"])
    [ruled] = written["rulings"]
    assert (ruled["file"], ruled["previous"], ruled["status"]) == (
        file, status, row["status"])
    assert [e["file"] for e in run.told()] == [file]


@pytest.mark.parametrize("status", ["pending", "in-progress",
                                    "awaiting-validation"])
def test_waiving_the_clause_that_is_left_settles_an_open_task(run_of, status):
    run = run_of(status, criteria=ONE_LEFT, **DEFERRED)
    file = run.amend("--clause", ONE_LEFT, "--waive", "no rows")
    run.boundary()
    assert (run.row["status"], run.row["waivedBy"]) == ("skipped", file)
    assert not set(DEFERRED) & set(run.row)
    assert run.runnable() == ["002"]


def test_the_bell_leaves_an_open_task_to_the_next_boundary(run_of):
    """It can ring while the task's hat is at work."""
    run = run_of("in-progress")
    run.amend(NEW)
    before = run.doc
    assert run.sup.apply_operator_reopen_rulings() == []
    assert run.doc == before
    run.boundary()
    assert run.row["successCriteria"] == NEW


# -- a result that read the older criteria ------------------------------------

def _split(sup, prompt=""):
    return ok({"verdict": "no_verdict", "proposed_tasks": [
        {"id": "001-a", "title": "a part", "successCriteria": "a is there",
         "dependsOn": []}]})


def _progress(sup, prompt=""):
    (sup.workspace / "part.txt").write_text("x")
    return ok({"verdict": "no_verdict", "progress": {
        "summary": "a part", "evidence": [{"kind": "file", "ref": "part.txt"}]}})


def _prose(sup, prompt=""):
    result = ok({})
    result.final_text = "I am done."
    return result


LATE = {
    "complete": COMPLETE,
    "a petition": {**COMPLETE, "petition": {
        "obligation": "The export opens offline", "type": "environmental",
        "evidence": "no viewer"}},
    "unsatisfiable": {"verdict": "unsatisfiable", "task_id": "001",
                      "reason": "it cannot be done"},
    "deferred": {"verdict": "deferred", "until": "2999-01-01T00:00:00Z",
                 "reason": "later"},
    "a split": _split, "progress": _progress, "prose": _prose,
    "no contract": {"task": "001"}, "an unknown verdict": {"verdict": "done"},
}


@pytest.mark.parametrize("vigilant", [False, True])
@pytest.mark.parametrize("late", LATE.values(), ids=LATE)
def test_a_workers_result_about_older_criteria_is_not_taken(
        run_of, late, vigilant):
    runs, seen = [], []

    def second(sup, prompt=""):
        seen.append(copy.deepcopy(sup.run.read_tasks()))
        raise Died
    run = run_of(cfg={"vigilant": vigilant}, script={"worker": [
        ruling(runs, then=late), second]})
    runs.append(run)
    left(run)

    [doc] = seen
    row = doc["tasks"][0]
    assert (row["status"], row["validationAttempts"]) == ("in-progress", 0)
    assert row["successCriteria"] == NEW
    assert "deferredUntil" not in row
    assert [t["id"] for t in doc["tasks"]] == ["001", "002"]
    assert not doc.get("petitions") and not run.events("petition.filed")
    assert "progressBudget" not in run.sup.run.read_status()
    # nobody was asked to repair what does not count, and no verifier judged it
    assert run.hats.phases_seen == ["worker", "worker"]
    assert not run.events("contract.violation")
    assert f"**successCriteria**: {NEW}" in run.hats.prompts[1]
    assert any("result is not taken" in e.get("message", "")
               for e in run.events("log"))


def test_what_the_worker_committed_stays(run_of):
    runs = []

    def git(run, *argv):
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
             *argv], cwd=run.sup.workspace, check=True, capture_output=True,
            text=True).stdout.strip()

    def commits(sup, prompt=""):
        (sup.workspace / "export.txt").write_text("rows")
        git(runs[0], "add", "export.txt")
        git(runs[0], "commit", "-m", "Write the export")
        return ok(COMPLETE)
    run = run_of(script={"worker": [ruling(runs, then=commits), _dies]})
    runs.append(run)
    git(run, "init", "-q")
    left(run)
    assert git(run, "log", "--format=%s") == "Write the export"
    assert git(run, "status", "--porcelain", "export.txt") == ""
    assert run.row["successCriteria"] == NEW


@pytest.mark.parametrize("verdict", [VERIFIED, REJECTED, {"verdict": "?"}],
                         ids=["verified", "rejected", "no contract"])
def test_a_verifiers_result_about_older_criteria_is_not_taken(run_of, verdict):
    """The task has one attempt left: a rejection would fail it."""
    runs = []
    run = run_of(cfg={"vigilant": True}, script={
        "worker": [completing_worker, _dies],
        "verify": [ruling(runs, then=verdict)]})
    runs.append(run)
    left(run)

    row = run.row
    assert (row["status"], row["validationAttempts"]) == ("in-progress", 0)
    assert row["successCriteria"] == NEW and "failureKind" not in row
    assert not run.events(REJECTED_EVENT)
    assert not [e for e in run.events("signal")
                if e.get("signal") == "taskVerified"]
    assert not run.events("contract.violation")
    assert run.hats.phases_seen == ["worker", "verify", "worker"]
    metas = [json.loads(p.read_text())
             for p in (run.root / "iterations").glob("*/meta.json")]
    assert [m["verifyOutcome"] for m in metas if m.get("verifiedTask")] == [
        "error"]


@pytest.mark.parametrize("hat", ["worker", "verify"])
def test_a_ruling_while_the_hat_repairs_its_reply_counts_too(
        run_of, monkeypatch, hat):
    bad = {"verdict": "rejected"} if hat == "verify" else {
        "verdict": "complete", "task_id": "002"}
    good = VERIFIED if hat == "verify" else COMPLETE
    run = run_of("awaiting-validation" if hat == "verify" else "pending",
                 cfg={"vigilant": True}, script={
                     "worker": [STALLED if hat == "verify" else
                                reply(**bad), _dies],
                     "verify": [reply(**bad)]})

    async def repaired(asked, errors, **kw):
        assert asked == hat
        run.amend(NEW)
        return json.dumps(good), {}
    monkeypatch.setattr(run.sup, "_ask_contract_fix", repaired)
    left(run)
    assert (run.row["status"], run.row["validationAttempts"]) == (
        "in-progress", 0)
    assert run.row["successCriteria"] == NEW
    assert run.hats.phases_seen.count("verify") == (hat == "verify")


def test_the_next_task_of_a_verify_batch_is_not_judged_by_older_criteria(run_of):
    """It was ruled on while the one before it was verified."""
    runs = []
    first = task("000", "awaiting-validation")
    run = run_of("awaiting-validation", others=[first], cfg={"vigilant": True},
                 script={"worker": [_dies], "verify": [
                     ruling(runs, then=lambda sup, prompt: ok(
                         {**VERIFIED, "task_id": "000"})), _dies]})
    doc = run.doc
    doc["tasks"].insert(0, doc["tasks"].pop())
    run.sup.run.write_tasks(doc)
    runs.append(run)
    left(run)
    assert run.hats.phases_seen == ["verify", "worker"]
    assert rows(run)["000"]["status"] == "validated"
    assert rows(run)["001"]["successCriteria"] == NEW


# -- before a hat is dispatched -----------------------------------------------

@pytest.mark.parametrize("hat,status", [("worker", "pending"),
                                        ("worker", "validation-failed"),
                                        ("verify", "awaiting-validation")])
def test_a_ruling_that_comes_while_the_prompt_is_made_is_applied_first(
        run_of, monkeypatch, hat, status):
    run = run_of(status, cfg={"vigilant": True}, script={
        "worker": [_dies if hat == "worker" else STALLED, _dies],
        "verify": [_dies]})
    asked = []

    async def brief(phase):
        if phase == hat and not asked:
            asked.append(phase)
            run.amend(NEW)
        return False
    monkeypatch.setattr(run.sup, "_ensure_prd_brief", brief)
    left(run)
    assert asked
    assert "verify" not in run.hats.phases_seen
    last = run.hats.prompts[-1]
    assert f"**successCriteria**: {NEW}" in last
    assert CRITERIA not in last
    row = run.row
    assert (row["status"], row["successCriteria"]) == ("in-progress", NEW)


OUTAGE = {"infra_outage_budget_s": 60.0, "infra_retry_backoff_s": [1.0],
          "infra_retry_backoff_max_s": 1.0}


def _unreachable(sup, prompt=""):
    result = ok({})
    result.exit_code, result.final_text = 1, ""
    result.error_message = "Connection error."
    result.usage = {}
    return result


@pytest.mark.parametrize("wait", ["outage", "before the first attempt"])
@pytest.mark.parametrize("hat", ["worker", "verify"])
def test_no_attempt_is_made_with_criteria_replaced_during_a_wait(
        run_of, monkeypatch, hat, wait):
    steps = [_unreachable, _dies] if wait == "outage" else [_dies]
    run = run_of("awaiting-validation" if hat == "verify" else "pending",
                 cfg={"vigilant": True, **OUTAGE},
                 script={"worker": steps if hat == "worker" else [
                     STALLED, _dies], "verify": steps})
    waited = []

    def rules():
        if not waited:
            waited.append(1)
            run.amend(NEW)

    async def backoff(seconds):
        rules()
        return seconds, False

    async def reset(phase, info, reason=None):
        rules()
        return "resume"
    if wait == "outage":
        monkeypatch.setattr(run.sup, "_wait_out_backoff", backoff)
    else:
        monkeypatch.setattr(
            run.sup, "_rate_limit_preempt_report",
            lambda phase, tier=None: None if waited or phase != hat
            else ("claude-code", {}))
        monkeypatch.setattr(run.sup, "_wait_out_rate_limit", reset)
    left(run)
    assert waited
    with_old = [phase for phase, prompt in zip(
        run.hats.phases_seen, run.hats.prompts)
        if phase == hat and f"**successCriteria**: {CRITERIA}" in prompt]
    assert with_old == ([hat] if wait == "outage" else [])
    assert f"**successCriteria**: {NEW}" in run.hats.prompts[-1]
    assert (run.row["status"], run.row["validationAttempts"]) == (
        "in-progress", 0)


def test_a_plan_made_again_keeps_the_ruling_that_came_while_it_was_made(run_of):
    """The replan of a graph fault stays in the approach of the ruling."""
    runs = []

    def plan(criteria):
        def step(sup, prompt=""):
            state.atomic_write_json(sup.run.root / "plan-proposal.json", {
                "version": 1, "tasks": [
                    {"id": "001", "title": "export", "dependsOn": [],
                     "successCriteria": criteria}]})
            return ok({"proposal_path": "plan-proposal.json",
                       "summary": "planned"})
        return step
    run = run_of(dependsOn=["002"], script={"worker": [_dies], "planning": [
        ruling(runs, then=plan(CRITERIA)), plan(NEW)]})
    runs.append(run)
    left(run)
    assert run.hats.phases_seen == ["planning", "planning", "worker"]
    assert NEW in run.hats.prompts[1]
    assert [(t["id"], t["successCriteria"]) for t in run.doc["tasks"]] == [
        ("001", NEW)]
    assert len(run.told()) == 1 and not run.events("amendment.refused")


# -- judges -------------------------------------------------------------------

def _finishes(sup, prompt=""):
    """Completes its task, and says so when there is none."""
    done = completing_worker(sup, prompt)
    return (ok({"verdict": "plan_complete"})
            if done.final_text == STALLED(sup).final_text else done)


def _free(run) -> None:
    """Task 001 is skipped, and nothing waits behind it."""
    doc = run.doc
    doc["tasks"][1].update(dependsOn=[], status="completed")
    run.sup.run.write_tasks(doc)


@pytest.mark.parametrize("vigilant", [False, True])
def test_a_waiver_while_the_last_task_is_worked_on_leads_to_review(
        run_of, vigilant):
    runs = []
    run = run_of(cfg={"vigilant": vigilant}, script={"worker": [
        ruling(runs, ["--waive", "not needed"], then=COMPLETE), _dies]})
    _free(run)
    runs.append(run)
    if vigilant:
        _becomes(run, "002", "validated")
    assert run.drive() == "succeeded"
    assert run.hats.phases_seen == ["worker", "review"]
    assert run.row["status"] == "skipped" and run.row["waivedBy"]


@pytest.mark.parametrize("ahead,back", [
    ("petitioned", []), ("failed", []), ("completed", ["001"])])
def test_a_ruled_task_that_cannot_be_done_yet_keeps_no_judge_waiting(
        run_of, ahead, back):
    """What holds it is asked about in its own way; sending the run back to the
    worker for it would go round and round."""
    run = run_of(others=[task("000", ahead)], dependsOn=["000"])
    run.amend(NEW)
    assert run.sup._tasks_given_back() == back
    assert run.row["successCriteria"] == NEW


@pytest.mark.parametrize("judge", ["review", "verdict_gate"])
def test_no_run_ends_verified_past_a_task_that_was_given_back(run_of, judge):
    """The approval came after the ruling; the task is done first and the judge
    is asked again."""
    runs = []
    approve = reply(verdict="verified")
    script = {"worker": [_finishes], "review": [approve],
              "verdict_gate": [approve]}
    script[judge] = [ruling(runs, then={"verdict": "verified"}), approve]
    run = run_of("skipped", cfg={"peer_verdict_gate": True}, script=script)
    _free(run)
    runs.append(run)
    assert run.drive() == "succeeded"
    assert run.statuses() == {"001": "completed", "002": "completed"}
    gate = ["verdict_gate"] if judge == "verdict_gate" else []
    assert run.hats.phases_seen[-4 - len(gate):] == [
        "review", *gate, "worker", "review", "verdict_gate"]
    again = run.hats.prompts[run.hats.phases_seen.index("worker", 1)]
    assert f"**successCriteria**: {NEW}" in again


def _approves(seen: list):
    """A judge that notes its prompt and the criteria on record as it starts."""
    def step(sup, prompt=""):
        seen.append((prompt, sup.run.read_tasks()["tasks"][0]["successCriteria"]))
        return ok({"verdict": "verified"})
    return step


def _ruled_after(monkeypatch, run, owner, name: str, only=None, rung=False):
    """A ruling comes as soon as the engine's `name` has returned for the first
    time: too late for what it returned, and before the hat starts. With `rung`
    the bell applies it at once."""
    told, came = getattr(owner, name), []

    def then(*args, **kw):
        result = told(*args, **kw)
        if not came and only in (None, kw):
            came.append(1)
            run.amend(NEW)
            if rung:
                run.sup.apply_operator_reopen_rulings()
        return result
    monkeypatch.setattr(owner, name, then)
    return came


@pytest.mark.parametrize("rung", [False, True], ids=["", "rung"])
@pytest.mark.parametrize("when", ["its prompt is made", "an outage"])
@pytest.mark.parametrize("status", ["validated", "skipped"])
@pytest.mark.parametrize("judge", ["review", "verdict_gate"])
def test_a_judge_reads_the_criteria_that_stand_when_it_starts(
        run_of, monkeypatch, judge, status, when, rung):
    """Whoever applied the ruling, and whether the task is done or is given back
    to the worker by it."""
    seen = []
    approve = reply(verdict="verified")
    script = {"review": [approve], "verdict_gate": [approve]}
    script[judge] = [*([_unreachable] if when == "an outage" else []),
                     _approves(seen)]
    run = run_of(status, origin="review-cure",
                 cfg={"peer_verdict_gate": True, **OUTAGE},
                 script={"worker": [_finishes], **script})
    _free(run)
    state.record_cure_pass_lineage(
        run.sup.run.root, approach=1, pre_cure_head="abc",
        findings_by_cure_task_id={"001": {"clause": "the export",
                                          "curedWhen": CRITERIA}})
    if when == "an outage":
        async def backoff(seconds):
            run.amend(NEW)
            if rung:
                run.sup.apply_operator_reopen_rulings()
            return seconds, False
        monkeypatch.setattr(run.sup, "_wait_out_backoff", backoff)
    else:
        name, only = {
            "review": ("_review_extra_context", {}),
            "verdict_gate": ("_operator_amendment_review_context",
                             {"audience": "verdict_gate"})}[judge]
        _ruled_after(monkeypatch, run, run.sup, name, only, rung)
    assert run.drive() == "succeeded"
    if when == "an outage":
        first = run.hats.prompts[run.hats.phases_seen.index(judge)]
        assert NEW not in first
    prompt, criteria = seen[0]
    assert criteria == NEW
    assert NEW in prompt and CRITERIA not in prompt
    assert set(run.statuses().values()) <= {"completed", "validated"}


def test_planning_is_told_of_a_ruling_that_comes_while_its_prompt_is_made(
        run_of, monkeypatch):
    def plan(sup, prompt=""):
        state.atomic_write_json(sup.run.root / "plan-proposal.json", {
            "version": 1, "tasks": [{"id": "001", "title": "export",
                                     "dependsOn": [], "successCriteria": NEW}]})
        return ok({"proposal_path": "plan-proposal.json", "summary": "planned"})
    run = run_of(dependsOn=["002"], script={"worker": [_dies],
                                            "planning": [plan]})
    came = _ruled_after(monkeypatch, run, PlanGuard, "prompt")
    left(run)
    assert came and run.hats.phases_seen == ["planning", "worker"]
    assert NEW in run.hats.prompts[0]


@pytest.mark.parametrize("left_open", [False, True])
def test_no_judge_is_asked_about_a_petition_that_was_just_answered(
        tmp_path, monkeypatch, capsys, left_open):
    other = petition("P2", "003", obligation="task 003 works")
    run = Ruled(tmp_path, monkeypatch, capsys, "petitioned", petition(),
                *([other] if left_open else []),
                others=[task("004", "awaiting-validation"),
                        *([task("003", "petitioned")] if left_open else [])],
                cfg={"vigilant": True},     # the episode runs ahead of a verifier
                script={"verify": [_dies], "review": [_dies]})
    came = _ruled_after(monkeypatch, run, run.sup, "_midrun_adjudication_extra")
    used = run.sup.iterations_used_charged
    left(run)
    assert came and run.row["successCriteria"] == NEW
    if left_open:
        assert run.hats.phases_seen == ["review"]
        [asked] = run.hats.prompts
        assert other["obligation"] in asked
        assert "**Obligation**: The export opens offline" not in asked
    else:
        assert run.hats.phases_seen == ["verify"]
        assert run.sup.iterations_used_charged == used + 1


def test_a_phase_gate_stays_closed_over_a_task_that_was_given_back(run_of):
    runs = []
    run = run_of("skipped", phase="p1", script={"worker": [_finishes], "review": [
        ruling(runs, then={"verdict": "verified"}),
        reply(verdict="verified")]})
    doc = run.doc
    doc["phases"] = [{"id": "p1", "title": "one", "gate": "closed"},
                     {"id": "p2", "title": "two", "gate": "closed"}]
    doc["tasks"][1].update(dependsOn=[], phase="p2")
    doc["tasks"][0]["status"] = "validated"
    doc["tasks"].append(task("003", "skipped", phase="p1",
                             waivedBy="001-003.md"))
    run.sup.run.write_tasks(doc)
    runs[:] = [run]
    run.amend = lambda *argv: run.cli("amend", run.id, "003", *argv)
    assert run.drive() == "succeeded"
    order = [(e.get("taskId") or e.get("planPhase"), e["type"]) for e in
             run.events("phase_gate.passed", "task.reopened")]
    assert order == [("003", "task.reopened"), ("p1", "phase_gate.passed")]
    assert run.statuses()["003"] == "completed"
    assert run.hats.phases_seen[:4] == ["review", "worker", "review", "worker"]


STATUSES = ("pending", "in-progress", "awaiting-validation", "validated",
            "petitioned")


ONLINE = ["--clause", "The export opens offline", "It opens online"]
LISTED = "Done when:\n1. The export opens offline.\n2. It holds ten rows."
# the criteria, the rulings on them in their order, and what these leave
MADE = {
    "text": (CRITERIA, [[NEW]], NEW),
    "a clause": (CRITERIA, [ONLINE], "It opens online. " + ONE_LEFT),
    "a clause waived": (CRITERIA, [["--clause", "The export opens offline",
                                    "--waive", "no viewer"]], ONE_LEFT),
    "each clause": (CRITERIA, [ONLINE, ["--clause", ONE_LEFT, "It is short."]],
                    "It opens online. It is short."),
    "a clause of a list": (LISTED, [ONLINE], LISTED.replace(
        "The export opens offline", "It opens online")),
}


def criteria_in(prompt: str, tid="001") -> list[str]:
    """What `prompt` holds up as the whole criteria of `tid`."""
    found = re.findall(
        r"^(?:- \*\*id\*\*: |- \*\*task )([\w-]+)(?:\*\*)?\n"
        r"(?:- \*\*(?:title|status)\*\*: .*\n)*"
        r" *- \*\*successCriteria\*\*: (.*?)\n(?=\n|- \*\*|#|\Z)",
        prompt, re.M | re.S)
    return [text for owner, text in found if owner == tid]


@pytest.mark.parametrize("before,rulings,after", MADE.values(), ids=MADE)
@pytest.mark.parametrize("status", STATUSES)
def test_the_record_and_all_four_prompts_hold_one_text(
        tmp_path, monkeypatch, capsys, status, before, rulings, after):
    """The whole of it: a clause that no ruling names is in each of them."""
    run = Ruled(tmp_path, monkeypatch, capsys, status,
                *([petition()] if status == "petitioned" else []),
                criteria=before, **judged())
    for number, argv in enumerate(rulings):
        if number:
            run.boundary()
        run.amend(*argv, petition=None if number else "P1")
    assert run.drive() == "succeeded"
    assert run.row["successCriteria"] == run.row["criteriaOfRecord"] == after
    prompts = built(run)
    for hat in HATS if status != "validated" else ("review", "verdict_gate"):
        assert criteria_in(prompts[hat]) == [after], hat
        assert before not in prompts[hat], hat


@pytest.mark.parametrize("argv,held", [
    (["--waive", "not needed"], []),
    (["--clause", ONE_LEFT, "--waive", "no rows"], []),
    (["--reopen", "there are rows"], [ONE_LEFT])],
    ids=["waived", "its last clause waived", "as written"])
def test_the_judges_get_the_criteria_of_a_ruled_task_unless_it_is_waived(
        tmp_path, monkeypatch, capsys, argv, held):
    run = Ruled(tmp_path, monkeypatch, capsys, "petitioned", petition(),
                criteria=ONE_LEFT, **judged())
    run.amend(*argv)
    assert run.drive() == "succeeded"
    prompts = built(run)
    for hat in ("review", "verdict_gate"):
        assert criteria_in(prompts[hat]) == held
        # no ruling names task 002
        assert criteria_in(prompts[hat], "002") == []


# -- a cure pass's restoration ------------------------------------------------

def _reopen(run, head: str) -> str:
    """A cure pass that opens the record 001 again; the cure's id."""
    return next(t for t in state.insert_cure_tasks(
        run.sup.run, 1, [_blocking_curable_finding(
            f"the lanes moved {head}", "a later commit",
            invalidates=[RECORD_PATH])], pre_cure_head=head)
        if t.startswith("cure-"))


def _becomes(run, tid: str, status: str) -> None:
    doc = run.doc
    next(t for t in doc["tasks"] if t["id"] == tid)["status"] = status
    run.sup.run.write_tasks(doc)


@pytest.mark.parametrize("ruled", [False, True])
def test_a_ruling_cancels_the_return_to_the_status_before_a_cure_pass(
        run_of, ruled):
    run = run_of("validated", criteria=f"`{RECORD_PATH}` records the lanes.",
                 dependsOn=["057"], others=[task("057", "validated")])
    cure = _reopen(run, "aaa")
    assert run.row["status"] == "pending"
    if ruled:
        run.amend(f"`{RECORD_PATH}` records two lanes.")
        run.boundary()
    _becomes(run, cure, "completed")

    def restored(cure_id):
        return [c["recordId"] for c in
                state.records_pending_reconciliation(run.sup.run, cure_id)]
    assert restored(cure) == ([] if ruled else ["001"])
    if not ruled:
        return
    # a second pass over the open task leaves it so
    second = _reopen(run, "bbb")
    _becomes(run, second, "completed")
    assert restored(second) == []
    # once it is done by the new criteria, a later pass can give that back
    _becomes(run, "001", "validated")
    third = _reopen(run, "ccc")
    _becomes(run, third, "completed")
    assert restored(third) == ["001"]


@pytest.mark.parametrize("field", [{}, {"sweep": True}], ids=["a record", "a sweep"])
def test_a_cure_pass_does_not_open_a_done_task_that_was_waived(run_of, field):
    run = run_of("validated", criteria=f"`{RECORD_PATH}` records the lanes.",
                 dependsOn=["057"], others=[task("057", "validated")], **field)
    file = run.amend("--waive", "no lanes any more")
    run.boundary()
    _reopen(run, "aaa")
    assert run.row["status"] == "validated"
    [refused] = run.events("plan.change_refused")
    assert file in refused["message"]
    assert "amend" in refused["message"] and "--reopen" not in refused["message"]


# -- budgets and counts -------------------------------------------------------

def _plan_run(tmp_path, monkeypatch, capsys, tasks, worker) -> ParkedRun:
    return ParkedRun(tmp_path, monkeypatch, capsys, tasks, {"worker": [worker]})


@pytest.mark.parametrize("by", ["amend", "answer"])
def test_a_ruling_gives_a_spent_split_child_the_budget_of_an_answer(
        tmp_path, monkeypatch, capsys, by):
    run = _plan_run(tmp_path, monkeypatch, capsys, split_plan(), Claims(99))
    assert run.drive() is None
    worked = len(run.hats.phases_seen)
    assert run.parks[0]["inputQuestion"]["splitChild"]["used"] == worked
    if by == "amend":
        run.cli("amend", run.id, "002-a", NEW)
        run.restart()
        assert run.drive() is None
    else:
        assert run.drive(lambda status: run.cli("answer", run.id)) is None
    again = run.parks[-1]["inputQuestion"]
    assert again["splitChild"] == run.parks[0]["inputQuestion"]["splitChild"]
    assert again["questionId"] != run.parks[0]["inputQuestion"]["questionId"]
    assert len(run.hats.phases_seen) == 2 * worked


def test_a_ruling_leaves_the_progress_budget_of_another_task(
        tmp_path, monkeypatch, capsys):
    run = _plan_run(tmp_path, monkeypatch, capsys, [task("001")], STALLED)
    record = {"taskId": "001", "used": 2, "budget": 3}
    run.sup.run.update_status(progressBudget=record)
    run.cli("amend", run.id, "001", NEW)
    run.sup._apply_operator_status_rulings()
    assert run.sup._progress_budget_record("001") == record


@pytest.mark.parametrize("target,iterations", [("001", 5), ("003", 3)])
def test_a_ruling_is_no_progress_of_the_worker(
        tmp_path, monkeypatch, capsys, target, iterations):
    """One on another task leaves the count of iterations without progress as it
    is; one on the worker's own task begins it anew."""
    calls = []

    def worker(sup, prompt=""):
        calls.append(1)
        if len(calls) == 2:
            run.cli("amend", run.id, target, NEW)
        return ok({"verdict": "no_verdict"})
    run = _plan_run(tmp_path, monkeypatch, capsys,
                    [task("001"), task("003", "pending", "001")], worker)
    assert run.drive() is None
    assert run.parks[0]["inputQuestion"]["deadEndKind"] == "stagnation"
    assert len(calls) == iterations


def test_a_ruling_on_a_waiting_task_releases_no_park(
        tmp_path, monkeypatch, capsys):
    """Nothing can run after it: the dead task still holds the plan."""
    run = _plan_run(tmp_path, monkeypatch, capsys,
                    [task("001", "skipped"), task("002", "pending", "001")],
                    STALLED)
    assert run.drive() is None
    run.cli("amend", run.id, "002", NEW)
    run.restart()
    assert run.drive() is None
    first, again = (p["inputQuestion"] for p in run.parks)
    assert again == first
    assert len(run.events("input.parked")) == 1
    assert rows_of(run)["002"]["successCriteria"] == NEW


def rows_of(run) -> dict[str, dict]:
    return {t["id"]: t for t in run.sup.run.read_tasks()["tasks"]}


@pytest.mark.parametrize("where", ["before", "after"])
@pytest.mark.parametrize("status", ["in-progress", "awaiting-validation"])
def test_a_death_at_the_write_applies_it_once(run_of, monkeypatch, status, where):
    run = run_of(status)
    file = run.amend(NEW)
    write = run.sup.run.write_tasks

    def dies(doc):
        if where == "after":
            write(doc)
        raise Died
    with monkeypatch.context() as m:
        m.setattr(run.sup.run, "write_tasks", dies)
        with pytest.raises(Died):
            run.boundary()
    run.restart()
    run.boundary()
    run.boundary()
    assert (run.row["status"], run.row["successCriteria"]) == ("pending", NEW)
    assert [r["file"] for r in run.doc["rulings"]] == [file]
    assert [e["file"] for e in run.told()] == [file]
