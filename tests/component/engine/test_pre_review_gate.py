"""PRD v0.43 A.3 (gate episode and hold): the project's strict gate runs before
the confirmation review.

With the optional job key `pre_review_gate_cmd` (default unset, `ralphctl start
--pre-review-gate CMD`) the engine opens one gate record per GRANTED cure pass
of the final review, a phase review or the peer verdict gate, and runs the
command once the pass's surviving cure tasks and their replacements have
settled (validated when vigilant, completed otherwise; a reopened sweep and a
retake are not waited for). The episode runs at the top of a `_step_worker`
pass, ahead of the phase dispatch and of task selection. While its record is
open, what the pass reopened (a sweep, a retake), every sweep task, a phase
review and the confirmation review are held -- also while the gate is still
not due. A cure left `failed` with nothing to replace it never settles: the
pass runs no gate and dispatches no confirmation or held work, and parks like
an unreachable plan until the plan is repaired. It is no iteration and no cure
pass.

Everything runs through the real `LoopSupervisor` with fake hats, an injected
command runner (`_gate_runner`) and no sleeps.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from ralphd.engine import deferral_poll, pre_review_gate, redact, state
from ralphd.engine.loop import LoopSupervisor
from ralphd.engine.runner import IterationResult
from ralphd.engine.state import RunDir

from tests.component.judges.test_phase_gate_cure import _finding as _cure_finding
from tests.component.judges.test_phase_review_dispatch import (
    _events, _git, _init_workspace)
from tests.conftest import scripted_supervisor
from tests.event_wait import scaled

CMD = "make strict-gate"
CURE = "cure-01-01"
REPAIR = "gate-repair-a1-final-1"
KEY = pre_review_gate.STATUS_KEY

_supervisor = scripted_supervisor(
    run_id="pre-review-gate", run_root="run", workspace="workspace",
    iterations=60, max_approaches=1, vigilant=False, on_complete="exit",
    infra_outage_budget_s=1000.0, operator_input_needed_pause=False)


def _ok(payload) -> IterationResult:
    r = IterationResult(exit_code=0)
    r.final_text = payload if isinstance(payload, str) else json.dumps(payload)
    r.duration_s = 1.0
    r.usage = {"input": 1, "output": 1, "totalTokens": 2}
    return r


class FakeGate:
    """The injected command runner: records each call and answers from
    `results` (the last repeats); `on_call` runs inside the call, with the
    trace, so a test can look at the plan while the gate is running."""

    def __init__(self, trace, results=None, on_call=None):
        self.trace = trace
        self.results = list(results or [(0, "all checks passed")])
        self.on_call = on_call
        self.calls: list[dict] = []

    async def __call__(self, cmd, *, cwd, bound_s, extra_env=None):
        self.calls.append({"cmd": cmd, "cwd": cwd, "bound_s": bound_s,
                           "extra_env": extra_env})
        self.trace.append("gate")
        if self.on_call is not None:
            await self.on_call(self, len(self.calls))
        code, output = self.results[min(len(self.calls) - 1,
                                        len(self.results) - 1)]
        if code == "timeout":
            return deferral_poll.PollResult(None, True, output)
        return deferral_poll.PollResult(code, False, output)


def _cure(tid=CURE, status="pending", **extra) -> dict:
    return {"id": tid, "title": f"cure {tid}", "status": status,
            "origin": "review-cure", "successCriteria": f"{tid} holds",
            "dependsOn": [], **extra}


def _sweep(tid="sw", status="pending", after=(CURE,), **extra) -> dict:
    return {"id": tid, "title": "the sweep", "status": status, "sweep": True,
            "successCriteria": "the sweep is green", "dependsOn": list(after),
            **extra}


def _record(**fields) -> dict:
    return {"a1-final-1": {"approach": 1, "judge": "review",
                           "cureTaskIds": [CURE],
                           "state": "pending", **fields}}


def _phase_record(**fields) -> dict:
    return {"a1-one-1": {"approach": 1, "judge": "review", "planPhase": "one",
                         "cureTaskIds": [CURE], "state": "pending", **fields}}


class World:
    """One supervisor over a seeded plan, with its trace of what ran."""

    def __init__(self, tmp_path, tasks, *, gates=None, phased=False,
                 vigilant=False, cmd=CMD, gate_results=None, on_call=None,
                 status=None, **cfg):
        self.trace: list[str] = []
        self.prompts: list[str] = []
        self.tmp = tmp_path
        ws = tmp_path / "workspace"
        _init_workspace(ws)
        RunDir(root=tmp_path / "run").update_status(state="starting")
        self.resolver_reply = None
        self.rejects: set[str] = set()
        # per-task worker reports, one per claim (the default `complete`
        # once a task's script is spent); the harness applies each one
        self.worker_script: dict[str, list] = {}
        hats = {"worker": [self._worker], "verify": [self._verify],
                "review": [self._review], "steer": [lambda s, p: _ok({})],
                "resolver": [self._resolver]}
        extra = {"pre_review_gate_cmd": cmd} if cmd else {}
        self.sup = _supervisor(tmp_path, hats, vigilant=vigilant, **extra,
                               **cfg)
        self.sup._approach = 1
        fields = dict(status or {})
        if gates is not None:
            fields[KEY] = gates
        if fields:
            self.sup.run.update_status(**fields)
        self._seed(tasks, phased)
        self.gate = FakeGate(self.trace, gate_results, on_call)
        self.sup._gate_runner = self.gate

    def _seed(self, tasks, phased):
        doc = {"version": 1, "tasks": [dict(t) for t in tasks]}
        if phased:
            head = _git(self.sup.workspace, "rev-parse", "HEAD")
            doc["phases"] = [
                {"id": pid, "title": f"Phase {pid}", "reviewFocus": "f",
                 "gate": "closed", "rounds": 0, "startHead": head,
                 "records": []} for pid in ("one", "two")]
        self.sup.run.write_tasks(doc)

    # -- the fake hats ---------------------------------------------------
    def _worker(self, sup, prompt=""):
        doc = sup.run.read_tasks()
        claimed = [t for t in doc["tasks"] if t["status"] == "in-progress"]
        if not claimed:
            return _ok({"verdict": "plan_complete"})
        tid = claimed[0]["id"]
        self.trace.append(f"work:{tid}")
        script = getattr(self, "worker_script", {}).get(tid)
        if script:
            report = script.pop(0)
            return _ok(report(sup) if callable(report) else report)
        claimed[0]["status"] = ("awaiting-validation" if sup.cfg.vigilant
                                else "completed")
        sup.run.write_tasks(doc)
        return _ok({"verdict": "complete", "task_id": tid})

    def _verify(self, sup, prompt=""):
        doc = sup.run.read_tasks()
        waiting = [t for t in doc["tasks"]
                   if t["status"] == "awaiting-validation"]
        tid = waiting[0]["id"]
        self.trace.append(f"verify:{tid}")
        if tid in self.rejects:
            return _ok({"task_id": tid, "verdict": "rejected",
                        "reason": "the cure does not hold yet"})
        return _ok({"task_id": tid, "verdict": "verified"})

    def _resolver(self, sup, prompt=""):
        self.trace.append("resolver")
        reply = self.resolver_reply
        if isinstance(reply, list):  # one reply per call, the last repeats
            reply = reply.pop(0) if len(reply) > 1 else reply[0]
        return _ok(reply)

    def _review(self, sup, prompt=""):
        self.prompts.append(prompt)
        self.trace.append("phase-review" if "## Phase review" in prompt
                          else "review")
        return _ok({"verdict": "verified", "reason": "fine"})

    # -- driving ---------------------------------------------------------
    def run(self):
        outcome = asyncio.run(asyncio.wait_for(self.sup._step_worker(), scaled(60)))
        return outcome

    def tasks(self) -> dict:
        return {t["id"]: t for t in self.sup.run.read_tasks()["tasks"]}

    def gates(self) -> dict:
        return self.sup.run.read_status().get(KEY) or {}

    def events(self, kind):
        return _events(self.sup, kind)


def _only(events):
    assert len(events) == 1, events
    return events[0]


# ---------------------------------------------------------------------------
# the pass: the gate runs once the cure has settled, before the next selection
# ---------------------------------------------------------------------------


def test_a_passing_gate_runs_once_the_cure_settles_and_before_the_reopened_sweep(
        tmp_path):
    w = World(tmp_path, [_cure(), _sweep()], gates=_record())
    seen = {}

    async def at_gate(gate, n):
        doc = w.tasks()
        seen.update(cure=doc[CURE]["status"], sweep=doc["sw"]["status"])
    w.gate.on_call = at_gate

    outcome = w.run()

    assert outcome == ("advance", "review", "verdict_ready")
    # the cure is worked, the gate runs, and only then the reopened sweep
    assert w.trace == [f"work:{CURE}", "gate", "work:sw"]
    assert seen == {"cure": "completed", "sweep": "pending"}
    (call,) = w.gate.calls
    assert call["cmd"] == CMD and call["cwd"] == w.sup.workspace
    passed = _only(w.events("pre_review_gate.passed"))
    assert (passed["exitStatus"], passed["approach"], passed["judge"],
            passed["timedOut"]) == (0, 1, "review", False)
    assert passed["passId"] == "a1-final-1"
    assert w.events("pre_review_gate.failed") == []
    assert w.gates()["a1-final-1"]["state"] == "passed"


def test_the_gate_does_not_run_while_a_cure_is_still_open(tmp_path):
    w = World(tmp_path, [_cure(), _sweep()], gates=_record())

    async def at_gate(gate, n):
        assert w.tasks()[CURE]["status"] in ("completed", "validated")
    w.gate.on_call = at_gate
    w.run()

    assert w.trace.index("gate") > w.trace.index(f"work:{CURE}")
    assert len(w.gate.calls) == 1, "one episode per pass"


def test_the_gate_waits_for_the_replacement_of_a_superseded_cure(tmp_path):
    """A cure a replacement took over (`superseded`) is not waited for; its
    replacement is -- and the gate runs only after the replacement settles."""
    replacement = {"id": "repl", "title": "the replacement", "status": "pending",
                   "supersedes": [CURE], "successCriteria": "repl holds",
                   "dependsOn": []}
    w = World(tmp_path, [_cure(status="superseded"), replacement,
                         _sweep(after=("repl",))], gates=_record())

    w.run()

    assert w.trace == ["work:repl", "gate", "work:sw"]
    assert _only(w.events("pre_review_gate.passed"))["exitStatus"] == 0


def test_a_superseded_cure_with_no_replacement_left_does_not_hold_the_gate(
        tmp_path):
    w = World(tmp_path, [_cure(status="superseded"), _cure("other",
                                                           status="completed")],
              gates=_record(cureTaskIds=[CURE, "other"]))

    w.run()

    assert w.trace == ["gate"]
    assert w.gates()["a1-final-1"]["state"] == "passed"


def test_a_retake_and_a_reopened_sweep_are_not_waited_for(tmp_path):
    """The gate runs when THIS pass's cure has settled, though a retake of an
    earlier finding and the reopened sweep are still open."""
    retake = _cure("retake", reopensCureTaskId="cure-00-01",
                   dependsOn=[CURE])
    w = World(tmp_path, [_cure(status="completed"), retake,
                         _sweep(after=(CURE, "retake"))], gates=_record())
    first_gate_at = {}

    async def at_gate(gate, n):
        first_gate_at.update({k: v["status"] for k, v in w.tasks().items()})
    w.gate.on_call = at_gate

    w.run()

    assert w.trace[0] == "gate"
    assert first_gate_at == {CURE: "completed", "retake": "pending",
                             "sw": "pending"}


def test_a_vigilant_gate_waits_for_validation_not_just_completion(tmp_path):
    w = World(tmp_path, [_cure(), _sweep()], gates=_record(), vigilant=True)

    w.run()

    assert w.trace[:3] == [f"work:{CURE}", f"verify:{CURE}", "gate"]
    assert w.trace.index("gate") < w.trace.index("work:sw")


@pytest.mark.parametrize("vigilant,status,settled", [
    (True, "validated", True), (True, "completed", False),
    (True, "awaiting-validation", False), (True, "pending", False),
    (False, "completed", True), (False, "validated", True),
    (False, "pending", False), (False, "failed", False)])
def test_settlement_is_validated_when_vigilant_and_completed_otherwise(
        vigilant, status, settled):
    entry = {"cureTaskIds": [CURE]}
    tasks = [_cure(status=status)]
    assert pre_review_gate.settled(tasks, entry, vigilant=vigilant) is settled


# ---------------------------------------------------------------------------
# the hold: a pending phase review waits for the gate, with or without a sweep
# ---------------------------------------------------------------------------


def test_a_pending_phase_review_waits_for_the_gate_on_a_phase_with_no_sweep(
        tmp_path):
    tasks = [_cure(status="completed", phase="one"),
             {"id": "002", "title": "later", "phase": "two",
              "status": "pending", "successCriteria": "later holds",
              "dependsOn": []}]
    w = World(tmp_path, tasks, gates=_phase_record(), phased=True)

    w.run()

    assert w.trace[:3] == ["gate", "phase-review", "work:002"]
    passed = _only(w.events("pre_review_gate.passed"))
    assert passed["planPhase"] == "one"
    assert _only(w.events("phase_gate.due"))["planPhase"] == "one"


def test_the_gate_runs_before_the_reopened_sweep_of_a_phase(tmp_path):
    tasks = [_cure(phase="one"), _sweep(phase="one"),
             {"id": "002", "title": "later", "phase": "two",
              "status": "pending", "successCriteria": "later holds",
              "dependsOn": []}]
    w = World(tmp_path, tasks, gates=_phase_record(), phased=True)

    w.run()

    assert w.trace[:4] == [f"work:{CURE}", "gate", "work:sw", "phase-review"]


# ---------------------------------------------------------------------------
# failure, timeout and the bound
# ---------------------------------------------------------------------------


def test_a_failing_gate_reports_its_exit_status_and_repairs_before_releasing_the_hold(
        tmp_path):
    """Replaces the 030 pin `test_a_failing_gate_reports_its_exit_status_and_
    releases_the_hold`: the first failure of a pass now inserts a repair task,
    and the hold is released by the rerun's failure, not by the first run."""
    w = World(tmp_path, [_cure(), _sweep()], gates=_record(),
              gate_results=[(3, "lint: 2 findings\n")])

    outcome = w.run()

    assert outcome == ("advance", "review", "verdict_ready")
    assert w.trace[:4] == [f"work:{CURE}", "gate", f"work:{REPAIR}", "gate"]
    assert "work:sw" in w.trace, "the pass carries on"
    first, rerun = w.events("pre_review_gate.failed")
    for ev in (first, rerun):
        assert (ev["exitStatus"], ev["timedOut"]) == (3, False)
        assert "lint: 2 findings" in ev["outputTail"]
    assert first["repairTaskId"] == REPAIR and "rerun" not in first
    assert rerun["rerun"] is True
    assert w.events("pre_review_gate.passed") == []
    record = w.gates()["a1-final-1"]
    assert record["state"] == "failed" and record["exitStatus"] == 3
    assert "lint: 2 findings" in record["outputTail"]


def test_a_timed_out_gate_is_a_failure_without_an_exit_status(tmp_path):
    w = World(tmp_path, [_cure(status="completed")], gates=_record(),
              gate_results=[("timeout", "still running")])

    w.run()

    failures = w.events("pre_review_gate.failed")
    assert len(failures) == 2, "the first run and the rerun"
    for failed in failures:
        assert failed["exitStatus"] is None and failed["timedOut"] is True
    assert w.gates()["a1-final-1"]["timedOut"] is True
    assert w.events("pre_review_gate.passed") == []


def test_the_timeout_is_the_iteration_cap_or_the_remaining_time_whichever_is_less(
        tmp_path):
    w = World(tmp_path, [_cure(status="completed")], gates=_record(),
              iteration_timeout_s=600, job_timeout_s=90)
    w.run()
    assert 80 < w.gate.calls[0]["bound_s"] <= 90, "the job's remaining time"

    w = World(tmp_path / "again", [_cure(status="completed")],
              gates=_record(), iteration_timeout_s=45, job_timeout_s=3600)
    w.run()
    assert w.gate.calls[0]["bound_s"] == 45, "the iteration cap"


def test_the_gate_carries_the_agent_environment_not_the_engines(tmp_path):
    w = World(tmp_path, [_cure(status="completed")], gates=_record())

    w.run()

    (call,) = w.gate.calls
    assert isinstance(call["extra_env"], dict)


# ---------------------------------------------------------------------------
# no cure pass is charged
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("results", [[(0, "ok")], [(1, "bad")], [("timeout", "")]],
                         ids=["pass", "fail", "timeout"])
def test_the_gate_charges_no_cure_pass_and_leaves_the_lineage_alone(
        tmp_path, results):
    counters = {"curePasses": {"1": 1}, "gateCurePasses": {"1": 1}}
    w = World(tmp_path, [_cure(status="completed")], gates=_record(),
              gate_results=results, status=dict(counters))
    lineage_before = state.read_cure_lineage(w.sup.run.root)
    plan_before = [t["id"] for t in w.sup.run.read_tasks()["tasks"]]
    failing = results[0][0] != 0
    # a failing first run adds exactly the one repair task, nothing else
    expected = plan_before + ([REPAIR] if failing else [])

    w.run()

    status = w.sup.run.read_status()
    assert status["curePasses"] == counters["curePasses"]
    assert status["gateCurePasses"] == counters["gateCurePasses"]
    assert state.read_cure_lineage(w.sup.run.root) == lineage_before
    assert [t["id"] for t in w.sup.run.read_tasks()["tasks"]] == expected
    assert w.sup.iterations_used == w.sup.runner.calls.get("worker", 0)


# ---------------------------------------------------------------------------
# the repair task and the engine's rerun (PRD v0.43 A.3 requirement 5 and 6)
# ---------------------------------------------------------------------------

BIG = "".join(f"line {i:04d} of the gate output\n" for i in range(400))


def _confirm(w):
    """Dispatch the final confirmation review and return its prompt."""
    w.prompts.clear()
    asyncio.run(asyncio.wait_for(w.sup._step_review(), scaled(60)))
    (prompt,) = w.prompts[-1:]
    return prompt


@pytest.mark.parametrize("vigilant", [False, True], ids=["plain", "vigilant"])
def test_a_failed_gate_inserts_one_repair_task_and_the_rerun_validates_it(
        tmp_path, vigilant):
    cure_done = "validated" if vigilant else "completed"
    w = World(tmp_path, [_cure(status=cure_done), _sweep()], gates=_record(),
              vigilant=vigilant, gate_results=[(2, BIG), (0, "all green")])
    counters = {"curePasses": {"1": 1}, "gateCurePasses": {"1": 1}}
    w.sup.run.update_status(**counters)
    lineage_before = state.read_cure_lineage(w.sup.run.root)

    outcome = w.run()

    assert outcome == ("advance", "review", "verdict_ready")
    # the gate, the repair worker, the gate again -- and only then the sweep
    assert w.trace[:4] == ["gate", f"work:{REPAIR}", "gate", "work:sw"]
    assert not any(t == f"verify:{REPAIR}" for t in w.trace), "no verify"
    repair = w.tasks()[REPAIR]
    assert repair["status"] == "validated"
    assert "origin" not in repair and repair["dependsOn"] == []
    description = repair["description"]
    assert CMD in description and "exit status 2" in description
    assert BIG[-pre_review_gate.OUTPUT_TAIL_CHARS:] in description
    assert BIG[:200] not in description, "only the last 4,000 characters"
    record = w.gates()["a1-final-1"]
    assert record["state"] == "passed" and record["exitStatus"] == 0
    assert "outputTail" not in record
    first = _only(w.events("pre_review_gate.failed"))
    assert first["exitStatus"] == 2 and first["repairTaskId"] == REPAIR
    passed = _only(w.events("pre_review_gate.passed"))
    assert passed["rerun"] is True and passed["exitStatus"] == 0
    # not a review cure: nothing charged, the lineage and counters stand
    status = w.sup.run.read_status()
    assert status["curePasses"] == counters["curePasses"]
    assert status["gateCurePasses"] == counters["gateCurePasses"]
    assert state.read_cure_lineage(w.sup.run.root) == lineage_before
    assert len(w.gate.calls) == 2


def test_a_persistent_failure_with_vigilant_hats_repairs_once_and_tells_the_confirmation(
        tmp_path):
    w = World(tmp_path, [_cure(status="validated"), _sweep()],
              gates=_record(), vigilant=True, gate_results=[(2, BIG)])

    outcome = w.run()

    assert outcome == ("advance", "review", "verdict_ready")
    # one repair, checked by the rerun: no verify of it, no retry, no second
    assert w.trace.count(f"work:{REPAIR}") == 1
    assert [t for t in w.trace if t.startswith("verify:")] == ["verify:sw"]
    assert len(w.gate.calls) == 2, "the first run and one rerun"
    repairs = [t for t in w.tasks() if t.startswith("gate-repair-")]
    assert repairs == [REPAIR]
    repair = w.tasks()[REPAIR]
    assert repair["status"] == "completed", "completed, not validated"
    assert repair.get("validationAttempts", 0) == 0
    assert "validationNotes" not in repair
    assert "exit status 2" in repair["notes"]
    assert BIG[-200:] in repair["notes"]
    record = w.gates()["a1-final-1"]
    assert record["state"] == "failed" and record["exitStatus"] == 2
    assert len(w.events("pre_review_gate.failed")) == 2

    prompt = _confirm(w)

    section = prompt[prompt.index("## Pre-review gate failed"):]
    assert "exit status 2" in section
    assert BIG[-pre_review_gate.OUTPUT_TAIL_CHARS:] in section
    assert BIG[:200] not in section
    assert w.trace.count("review") == 1
    assert len(w.gate.calls) == 2, "the confirmation runs no third gate"


def test_a_passed_gate_leaves_the_confirmation_prompt_without_the_section(
        tmp_path):
    w = World(tmp_path, [_cure(status="completed")], gates=_record(),
              gate_results=[(2, BIG), (0, "ok")])
    w.run()

    assert "## Pre-review gate failed" not in _confirm(w)


def test_the_hold_stays_while_the_repair_is_open_and_a_phase_review_follows_the_rerun(
        tmp_path):
    tasks = [_cure(status="completed", phase="one"),
             _sweep(phase="one"),
             {"id": "002", "title": "later", "phase": "two",
              "status": "pending", "successCriteria": "later holds",
              "dependsOn": []}]
    w = World(tmp_path, tasks, gates=_phase_record(), phased=True,
              gate_results=[(5, BIG)])

    w.run()

    repair_id = "gate-repair-a1-one-1"
    assert w.trace[:5] == ["gate", f"work:{repair_id}", "gate", "work:sw",
                           "phase-review"]
    assert w.tasks()[repair_id]["phase"] == "one", "the phase it repairs for"
    prompt = w.prompts[0]
    assert "## Phase review" in prompt
    assert "## Pre-review gate failed" in prompt
    assert "exit status 5" in prompt
    assert BIG[-pre_review_gate.OUTPUT_TAIL_CHARS:] in prompt


def test_a_repair_task_the_worker_cannot_do_ends_the_episode_on_the_first_failure(
        tmp_path):
    w = World(tmp_path, [_cure(status="completed"), _sweep()],
              gates=_record(), gate_results=[(4, "boom")])
    w.worker_script[REPAIR] = [lambda sup: _skip_claimed(sup, REPAIR)]

    outcome = w.run()

    assert outcome == ("advance", "review", "verdict_ready")
    assert len(w.gate.calls) == 1, "nothing to rerun against"
    assert len([t for t in w.tasks() if t.startswith("gate-repair-")]) == 1
    record = w.gates()["a1-final-1"]
    assert record["state"] == "failed" and record["exitStatus"] == 4
    assert "boom" in record["outputTail"]
    assert "work:sw" in w.trace, "the hold is released, nothing is parked"
    assert "## Pre-review gate failed" in _confirm(w)


def _skip_claimed(sup, tid):
    doc = sup.run.read_tasks()
    for t in doc["tasks"]:
        if t["id"] == tid:
            t["status"] = "skipped"
    sup.run.write_tasks(doc)
    return {"verdict": "no_verdict"}


def test_a_run_stopped_inside_the_rerun_runs_the_rerun_again_without_a_second_repair(
        tmp_path):
    repair = {"id": REPAIR, "title": "repair", "status": "completed",
              "successCriteria": "the gate exits 0", "dependsOn": [],
              "gateRepairFor": "a1-final-1"}
    w = World(tmp_path, [_cure(status="completed"), repair, _sweep()],
              gates=_record(state="running", repairTaskId=REPAIR,
                            exitStatus=2, outputTail="old"),
              gate_results=[(0, "fixed")])

    w.run()

    assert len(w.gate.calls) == 1
    assert [t for t in w.tasks() if t.startswith("gate-repair-")] == [REPAIR]
    assert w.tasks()[REPAIR]["status"] == "validated"
    assert w.gates()["a1-final-1"]["state"] == "passed"
    assert w.trace[:2] == ["gate", "work:sw"]


def test_a_stop_between_the_repair_insert_and_the_record_reuses_the_repair_task(
        tmp_path):
    repair = {"id": REPAIR, "title": "repair", "status": "pending",
              "successCriteria": "the gate exits 0", "dependsOn": [],
              "gateRepairFor": "a1-final-1"}
    w = World(tmp_path, [_cure(status="completed"), repair],
              gates=_record(state="running"), gate_results=[(2, "bad")])

    w.run()

    assert [t for t in w.tasks() if t.startswith("gate-repair-")] == [REPAIR]
    assert w.gates()["a1-final-1"]["repairTaskId"] == REPAIR


def test_a_repair_in_flight_holds_the_confirmation_and_the_sweep_across_a_restart(
        tmp_path):
    repair = {"id": REPAIR, "title": "repair", "status": "in-progress",
              "successCriteria": "the gate exits 0", "dependsOn": [],
              "gateRepairFor": "a1-final-1"}
    w = World(tmp_path, [_cure(status="completed"), repair, _sweep()],
              gates=_record(state="repair", repairTaskId=REPAIR,
                            exitStatus=2, outputTail="old"),
              gate_results=[(0, "fixed")])

    w.run()

    assert w.trace[:3] == [f"work:{REPAIR}", "gate", "work:sw"]


class _Stop(BaseException):
    """An engine stopped dead between two of the episode's writes."""


def _resumed(w, *, gate_results, vigilant):
    """A fresh supervisor over `w`'s run dir and workspace, the way a
    restarted engine finds them; its gate calls go to a new `FakeGate`."""
    r = World.__new__(World)
    r.trace, r.prompts, r.tmp = [], [], w.tmp
    r.resolver_reply, r.rejects, r.worker_script = None, set(), {}
    r.sup = _supervisor(
        w.tmp, {"worker": [r._worker], "verify": [r._verify],
                "review": [r._review], "steer": [lambda s, p: _ok({})],
                "resolver": [r._resolver]},
        vigilant=vigilant, pre_review_gate_cmd=CMD)
    r.sup._approach = 1
    r.gate = FakeGate(r.trace, gate_results)
    r.sup._gate_runner = r.gate
    return r


def _stop_at(sup, point):
    """Make `sup` stop dead at `point` of the gate episode, once."""
    if point == "after-repair-record":
        # the first failure's record is written, its repair task is not
        real = sup._insert_gate_repair_task
        def stop(*a, **k):
            sup._insert_gate_repair_task = real
            raise _Stop(point)
        sup._insert_gate_repair_task = stop
    elif point == "after-rerun-result":
        # the rerun's result is recorded, nothing is decided from it yet
        real = sup._finish_gate_rerun
        def stop(*a, **k):
            sup._finish_gate_rerun = real
            raise _Stop(point)
        sup._finish_gate_rerun = stop
    elif point == "before-end-state":
        # the repair task's verdict landed, the record's end state did not
        real = sup._set_pre_review_gate
        def stop(pass_id, *, drop=(), **fields):
            if (fields.get("state") in ("passed", "failed")
                    and sup._pre_review_gate_record(pass_id)
                    .get("repairTaskId")):
                sup._set_pre_review_gate = real
                raise _Stop(point)
            return real(pass_id, drop=drop, **fields)
        sup._set_pre_review_gate = stop
    else:  # pragma: no cover - a typo in a parametrization
        raise AssertionError(point)


@pytest.mark.parametrize("vigilant", [False, True], ids=["plain", "vigilant"])
@pytest.mark.parametrize("rerun", ["passes", "fails"])
@pytest.mark.parametrize("point", ["after-repair-record", "after-rerun-result",
                                   "before-end-state"])
def test_a_stop_between_any_two_writes_of_the_repair_resumes_to_the_same_end(
        tmp_path, point, rerun, vigilant):
    cure_done = "validated" if vigilant else "completed"
    second = (0, "fixed now") if rerun == "passes" else (3, "STILL RED tail")
    w = World(tmp_path, [_cure(status=cure_done), _sweep()], gates=_record(),
              vigilant=vigilant, gate_results=[(17, "FIRST RUN out"), second])
    _stop_at(w.sup, point)

    with pytest.raises(_Stop):
        w.run()
    assert "work:sw" not in w.trace, "nothing held ran before the stop"

    r = _resumed(w, gate_results=[second], vigilant=vigilant)
    outcome = r.run()

    assert outcome == ("advance", "review", "verdict_ready")
    # one first run and one rerun across both engines: never a third run,
    # and never the rerun skipped
    assert len(w.gate.calls) + len(r.gate.calls) == 2
    trace = w.trace + r.trace
    assert trace.count(f"work:{REPAIR}") == 1
    assert trace.index("work:sw") > trace.index(f"work:{REPAIR}")
    assert trace.index("work:sw") > len(trace) - 1 - trace[::-1].index("gate")
    assert f"verify:{REPAIR}" not in trace, "the rerun, not verify, decides"
    assert [t for t in r.tasks() if t.startswith("gate-repair-")] == [REPAIR]
    repair = r.tasks()[REPAIR]
    record = r.gates()["a1-final-1"]
    if rerun == "passes":
        assert repair["status"] == "validated"
        assert record["state"] == "passed" and record["exitStatus"] == 0
        assert "## Pre-review gate failed" not in _confirm(r)
    else:
        assert repair["status"] == "completed"
        assert repair["notes"].count("STILL RED tail") == 1
        assert repair.get("validationAttempts", 0) == 0
        assert record["state"] == "failed" and record["exitStatus"] == 3
        section = _confirm(r)
        section = section[section.index("## Pre-review gate failed"):]
        assert "exit status 3" in section and "STILL RED tail" in section
        assert "exit status 17" not in section
        assert "FIRST RUN out" not in section
    assert len(r.gate.calls) + len(w.gate.calls) == 2, "no gate at confirmation"
    assert "rerunResult" not in r.gates()["a1-final-1"], "the result applied"


def test_a_plan_holding_the_repair_task_before_the_record_names_it_repairs_first(
        tmp_path):
    # a record that never learned its repair task (written by a run that
    # stopped right after the plan's insert) does not run the gate as a
    # first run: a passing gate there would release the sweep ahead of the
    # repair and leave the repair with no rerun to decide it
    repair = pre_review_gate.repair_task(
        "a1-final-1", cmd=CMD, exit_status=17, timed_out=False,
        output_tail="FIRST RUN out")
    w = World(tmp_path, [_cure(status="validated"), repair, _sweep()],
              gates=_record(state="running"), vigilant=True,
              gate_results=[(0, "fixed now")])

    outcome = w.run()

    assert outcome == ("advance", "review", "verdict_ready")
    assert w.trace[:4] == [f"work:{REPAIR}", "gate", "work:sw", "verify:sw"]
    assert w.tasks()[REPAIR]["status"] == "validated"
    record = w.gates()["a1-final-1"]
    assert record["repairTaskId"] == REPAIR and record["state"] == "passed"
    assert len(w.gate.calls) == 1


def test_a_record_naming_a_repair_task_the_plan_lacks_inserts_it_once(
        tmp_path):
    w = World(tmp_path, [_cure(status="completed"), _sweep()],
              gates=_record(state="repair", repairTaskId=REPAIR,
                            exitStatus=17, timedOut=False,
                            outputTail="FIRST RUN out"),
              gate_results=[(0, "fixed now")])

    w.run()

    assert w.trace[:3] == [f"work:{REPAIR}", "gate", "work:sw"]
    repair = w.tasks()[REPAIR]
    assert "exit status 17" in repair["description"]
    assert "FIRST RUN out" in repair["description"]
    assert repair["status"] == "validated"
    assert [t for t in w.tasks() if t.startswith("gate-repair-")] == [REPAIR]


# ---------------------------------------------------------------------------
# abort and resume
# ---------------------------------------------------------------------------


def test_an_abort_ends_the_gate_like_an_iteration_and_a_resume_runs_it_again(
        tmp_path):
    cancelled = []
    first = {}

    async def block(gate, n):
        if n != 1:
            return
        loop = asyncio.get_running_loop()
        loop.call_soon(w.sup.abort, "operator stop")
        first["tasks"] = {k: v["status"] for k, v in w.tasks().items()}
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    w = World(tmp_path, [_cure(status="completed"), _sweep()],
              gates=_record(), on_call=block)

    outcome = w.run()

    assert outcome == ("tail",)
    assert cancelled == [True], "the running command is ended"
    assert w.events("pre_review_gate.passed") == []
    assert w.events("pre_review_gate.failed") == []
    assert w.gates()["a1-final-1"]["state"] == "running"
    assert "work:sw" not in w.trace, "nothing else was dispatched"

    # a fresh supervisor over the same run dir: the gate runs again
    resumed = World.__new__(World)
    resumed.trace = []
    resumed.tmp = tmp_path
    resumed.sup = _supervisor(
        tmp_path, {"worker": [resumed._worker], "verify": [resumed._verify],
                   "review": [resumed._review]},
        pre_review_gate_cmd=CMD)
    resumed.sup._approach = 1
    resumed.gate = FakeGate(resumed.trace)
    resumed.sup._gate_runner = resumed.gate

    resumed.run()

    assert resumed.trace[:2] == ["gate", "work:sw"]
    assert len(resumed.gate.calls) == 1
    assert resumed.gates()["a1-final-1"]["state"] == "passed"
    assert len(_events(resumed.sup, "pre_review_gate.passed")) == 1


def test_a_run_that_stopped_inside_the_gate_finds_it_running_and_runs_it(
        tmp_path):
    w = World(tmp_path, [_cure(status="completed")],
              gates=_record(state="running"))

    w.run()

    assert len(w.gate.calls) == 1
    assert w.gates()["a1-final-1"]["state"] == "passed"


def test_an_ended_gate_is_not_run_again_by_a_later_pass(tmp_path):
    w = World(tmp_path, [_cure(status="completed")],
              gates=_record(state="passed", exitStatus=0))

    w.run()

    assert w.gate.calls == []
    assert w.events("pre_review_gate.passed") == []


# ---------------------------------------------------------------------------
# redaction
# ---------------------------------------------------------------------------


def test_the_gate_output_is_redacted_before_it_is_cut_and_recorded(
        tmp_path, monkeypatch):
    secret = "tok-0123456789abcdef-SECRET"
    monkeypatch.setattr(redact, "_map", {secret: "test:secret"})
    # the secret straddles the 4000-character cut
    output = ("x" * 3000) + secret + ("y" * 3990) + "\n"
    w = World(tmp_path, [_cure(status="completed")], gates=_record(),
              gate_results=[(1, output)])

    w.run()

    failures = w.events("pre_review_gate.failed")
    assert len(failures) == 2, "the first run and the rerun"
    record = w.gates()["a1-final-1"]
    repair = w.tasks()[REPAIR]
    for text in ([f["outputTail"] for f in failures]
                 + [record["outputTail"]]):
        assert secret not in text and secret[:12] not in text
        assert len(text) <= pre_review_gate.OUTPUT_TAIL_CHARS
        assert text.endswith("y\n")
    for text in (repair["description"], repair["notes"]):
        assert secret not in text and secret[:12] not in text
        assert "y" * 3990 in text
    whole = json.dumps(w.sup.run.read_status()) + (
        w.sup.run.root / "events.jsonl").read_text()
    assert secret not in whole


def test_the_output_tail_keeps_the_last_four_thousand_characters():
    text = "".join(f"{i % 10}" for i in range(9000))
    tail = pre_review_gate.output_tail(text)
    assert tail == text[-4000:] and len(tail) == 4000


# ---------------------------------------------------------------------------
# key unset: nothing changes
# ---------------------------------------------------------------------------


def test_with_the_key_unset_the_gate_never_runs_whatever_the_status_holds(
        tmp_path):
    w = World(tmp_path, [_cure(), _sweep()], gates=_record(), cmd=None)

    outcome = w.run()

    assert outcome == ("advance", "review", "verdict_ready")
    assert w.gate.calls == []
    assert w.trace == [f"work:{CURE}", "work:sw"]
    assert w.events("pre_review_gate.passed") == []
    assert w.gates()["a1-final-1"]["state"] == "pending"


def test_the_default_job_config_has_no_gate_and_the_flag_reaches_the_effective_config():
    from ralphd.engine.config import JobConfig
    assert JobConfig().pre_review_gate_cmd is None
    assert JobConfig().effective()["flags"]["preReviewGateCmd"] is None
    assert JobConfig(pre_review_gate_cmd=CMD).effective()["flags"][
        "preReviewGateCmd"] == CMD


# ---------------------------------------------------------------------------
# which passes open a record
# ---------------------------------------------------------------------------


def _blocking(n=2):
    return [_cure_finding(f"requirement {c}") for c in "AB"[:n]]


def _final_pass_supervisor(tmp_path, **cfg):
    from ralphd.engine import findings
    sup = _supervisor(tmp_path, {}, **cfg)
    sup._approach = 1
    sup.run.write_tasks({"version": 1, "tasks": []})
    findings.write_findings_json(sup.run.findings_json_file, _blocking())
    return sup


def test_a_final_review_cure_pass_opens_a_record_naming_its_cure_tasks(tmp_path):
    sup = _final_pass_supervisor(tmp_path, pre_review_gate_cmd=CMD)

    inserted = sup._take_cure_pass(1)

    gates = sup.run.read_status()[KEY]
    assert gates == {"a1-final-1": {
        "approach": 1, "judge": "review", "cureTaskIds": inserted,
        "state": "pending"}}
    assert len(inserted) == 2


def test_a_peer_gate_cure_pass_opens_a_record(tmp_path):
    from ralphd.engine import findings
    sup = _final_pass_supervisor(tmp_path, pre_review_gate_cmd=CMD,
                                 peer_verdict_gate=True)
    findings.write_findings_json(sup.run.verdict_gate_findings_json_file,
                                 _blocking())

    sup._take_gate_cure_pass(1)

    (entry,) = sup.run.read_status()[KEY].values()
    assert entry["judge"] == "verdict_gate" and entry["state"] == "pending"
    assert "planPhase" not in entry and len(entry["cureTaskIds"]) == 2


@pytest.mark.parametrize("judge", ["review", "verdict_gate"])
def test_a_phase_cure_pass_opens_a_record_scoped_to_its_phase(tmp_path, judge):
    from tests.component.judges.test_phase_gate_ladder import _sup
    sup = _sup(tmp_path, judge, pre_review_gate_cmd=CMD)

    asyncio.run(sup._run_phase_review("one"))

    (entry,) = sup.run.read_status()[KEY].values()
    assert entry["planPhase"] == "one" and entry["judge"] == judge
    assert entry["state"] == "pending" and len(entry["cureTaskIds"]) == 2
    cures = [t["id"] for t in sup.run.read_tasks()["tasks"]
             if t.get("origin") == "review-cure"]
    assert entry["cureTaskIds"] == cures


def test_a_mid_plan_review_pass_and_a_petition_remedy_open_no_record(tmp_path):
    from ralphd.engine import petitions
    sup = _final_pass_supervisor(tmp_path, pre_review_gate_cmd=CMD)

    assert sup._take_cure_pass(1, mid_run=True)
    assert KEY not in sup.run.read_status()

    obligation = "requirement C.1 (#141)"
    assert petitions.file_worker_petition(
        sup.workspace, obligation, "environmental", "measured in the sandbox",
        run=sup.run) == []
    assert sup._insert_refuted_remedy_tasks([
        {"obligation": obligation, "adjudication": "REFUTED",
         "remedy": "wire the missing option. "
                   "Done when: the option is wired."}])
    assert KEY not in sup.run.read_status()


def test_with_the_key_unset_no_pass_opens_a_record(tmp_path):
    sup = _final_pass_supervisor(tmp_path)

    sup._take_cure_pass(1)

    assert KEY not in sup.run.read_status()


def test_a_later_pass_of_the_same_scope_replaces_the_open_record():
    gates, first = pre_review_gate.register(
        None, approach=1, judge="review", plan_phase=None,
        cure_task_ids=["c1"])
    gates, second = pre_review_gate.register(
        gates, approach=1, judge="verdict_gate", plan_phase=None,
        cure_task_ids=["c2"])
    other, third = pre_review_gate.register(
        gates, approach=1, judge="review", plan_phase="one",
        cure_task_ids=["c3"])

    assert (first, second) == ("a1-final-1", "a1-final-2")
    assert gates[first]["state"] == "replaced"
    assert gates[second]["state"] == "pending"
    assert other[second]["state"] == "pending", "another scope is untouched"
    assert third == "a1-one-1"


# ---------------------------------------------------------------------------
# through the real insertion: a pass's reopened sweep and its retake are no
# cure of it, so the gate runs between the cure and them
# ---------------------------------------------------------------------------


def _done(tid, **extra) -> dict:
    return {"id": tid, "title": f"task {tid}", "status": "completed",
            "successCriteria": f"{tid} holds", "dependsOn": [], **extra}


def _take_pass(w, scope, finding):
    """Take a real granted pass of `scope` over `finding` with the
    supervisor's own pass-taking method (so `insert_cure_tasks` reopens the
    sweep and appends the retake), and return what it inserted."""
    from ralphd.engine import findings
    sup = w.sup
    if scope == "final":
        findings.write_findings_json(sup.run.findings_json_file, [finding])
        return sup._take_cure_pass(1)
    if scope == "peer":
        findings.write_findings_json(sup.run.verdict_gate_findings_json_file,
                                     [finding])
        before = {t["id"] for t in sup.run.read_tasks()["tasks"]}
        sup._take_gate_cure_pass(1)
        return [t["id"] for t in sup.run.read_tasks()["tasks"]
                if t["id"] not in before or t.get("sweep")]
    return sup._take_phase_cure_pass("one", "review", 1, [finding])


@pytest.mark.parametrize("scope", ["final", "peer", "phase"])
@pytest.mark.parametrize("reopened", ["sweep", "retake"])
def test_a_real_pass_runs_the_gate_after_its_cure_and_before_what_it_reopened(
        tmp_path, scope, reopened):
    phase = {"phase": "one"} if scope == "phase" else {}
    tasks = [_done("001", **phase)]
    extra = {}
    if reopened == "sweep":
        tasks.append(_sweep(status="completed", after=("001",), **phase))
    else:
        extra["invalidates"] = ["docs/guide.md"]
    if scope == "phase":
        tasks.append({"id": "002", "title": "later", "phase": "two",
                      "status": "pending", "successCriteria": "later holds",
                      "dependsOn": []})
    w = World(tmp_path, tasks, phased=scope == "phase",
              peer_verdict_gate=scope == "peer")
    inserted = _take_pass(w, scope, _cure_finding("requirement A", **extra))

    (entry,) = w.gates().values()
    cures = [t["id"] for t in w.sup.run.read_tasks()["tasks"]
             if t["id"] in inserted and t.get("origin") == "review-cure"
             and not t.get("sweep") and not t["title"].startswith("Re-take")]
    assert len(cures) == 1 and entry["cureTaskIds"] == cures
    (other,) = [t for t in inserted if t not in cures]
    assert other not in entry["cureTaskIds"]
    assert w.tasks()[other]["status"] == "pending"
    seen = {}

    async def at_gate(gate, n):
        seen.update({k: v["status"] for k, v in w.tasks().items()})
    w.gate.on_call = at_gate

    w.run()

    (cure,) = cures
    assert w.trace[:3] == [f"work:{cure}", "gate", f"work:{other}"]
    assert seen[cure] == "completed" and seen[other] == "pending"
    passed = _only(w.events("pre_review_gate.passed"))
    assert passed["judge"] == ("verdict_gate" if scope == "peer" else "review")
    if scope == "phase":
        assert passed["planPhase"] == "one"
        assert w.trace[3] == "phase-review"


def test_the_record_names_only_the_cures_the_pass_lineage_names():
    lineage = [
        {"approach": 1, "kind": "granted", "findings": {"cure-01-01": {}}},
        {"approach": 1, "kind": "remedy", "findings": {"cure-01-09": {}}},
        {"approach": 2, "kind": "granted", "findings": {"cure-02-01": {}}},
    ]
    inserted = ["cure-01-01", "retake-01-01-01", "sw", "cure-01-09"]

    assert pre_review_gate.pass_cure_task_ids(
        inserted, lineage, approach=1) == ["cure-01-01"]
    assert pre_review_gate.pass_cure_task_ids(
        ["sw"], lineage, approach=1) == []
    assert pre_review_gate.pass_cure_task_ids(
        inserted, [], approach=1) == []



# ---------------------------------------------------------------------------
# the hold while the gate is pending but not due: no phase review and no
# reopened retake runs ahead of an episode that has not ended
# ---------------------------------------------------------------------------


def _phase_two_task() -> dict:
    return {"id": "002", "title": "later", "phase": "two", "status": "pending",
            "successCriteria": "later holds", "dependsOn": []}


def _set_status(w, tid, **fields):
    doc = w.sup.run.read_tasks()
    for t in doc["tasks"]:
        if t["id"] == tid:
            t.update(fields)
    w.sup.run.write_tasks(doc)


def test_a_phase_review_waits_while_an_exhausted_cure_is_replaced_and_settles(
        tmp_path):
    """A real phase pass's cure ran out of validation attempts and a resumed
    worker pass finds it `failed`: the phase is due, but its review is the
    pass's confirmation and waits -- through the resolver's replacement and
    that replacement's validation -- until the gate has run."""
    w = World(tmp_path, [_done("001", phase="one", status="validated"),
                         _phase_two_task()], phased=True, vigilant=True)
    _take_pass(w, "phase", _cure_finding("requirement A"))
    (cure,) = w.gates()["a1-one-1"]["cureTaskIds"]
    _set_status(w, cure, status="failed", validationAttempts=3,
                failureKind="validation-exhausted")
    w.resolver_reply = {"plan_edit": {"reason": "replace the cure", "operations": [
        {"op": "task-insert", "task": {
            "id": "003", "title": "replacement", "phase": "one",
            "successCriteria": "the replacement delivers the cure",
            "dependsOn": [], "supersedes": [cure]}},
        {"op": "skip", "taskId": cure,
         "justification": "replaced by 003"}]}}

    w.run()

    assert w.trace[:5] == ["resolver", "work:003", "verify:003", "gate",
                           "phase-review"], w.trace
    assert w.gates()["a1-one-1"]["state"] == "passed"


class _Parked(Exception):
    """Raised by the stubbed park wait: the run reached `awaiting_input`."""


def _park_recorder(w) -> dict:
    snapshot: dict = {}

    async def parked():
        snapshot.update(w.sup.run.read_status())
        raise _Parked()

    w.sup._park_until_resumed = parked
    return snapshot


def _stuck_world(tmp_path, scope, failure, **cfg):
    """A real granted pass of `scope` whose only cure ended `failed` with
    nothing to replace it."""
    phase = {"phase": "one"} if scope == "phase" else {}
    tasks = [_done("001", **phase)]
    if scope == "phase":
        tasks.append(_phase_two_task())
    w = World(tmp_path, tasks, phased=scope == "phase",
              peer_verdict_gate=scope == "peer", **cfg)
    _take_pass(w, scope, _cure_finding("requirement A"))
    (entry,) = w.gates().values()
    (cure,) = entry["cureTaskIds"]
    if failure == "requirement-unmet":
        _set_status(w, cure, status="failed", failureKind=failure)
    else:
        # resumed after its dead end was detected and handled (a resolver
        # that offered nothing): the persisted detection is not repeated
        _set_status(w, cure, status="failed", validationAttempts=3,
                    failureKind="validation-exhausted")
        w.sup.run.emit("dead_end.detected", kind="validation_exhausted",
                       taskIds=[cure], approach=1)
    return w, cure


@pytest.mark.parametrize("scope", ["final", "peer", "phase"])
@pytest.mark.parametrize("failure", ["requirement-unmet",
                                     "validation-exhausted-already-handled"])
def test_a_cure_left_failed_runs_no_gate_and_dispatches_no_confirmation(
        tmp_path, scope, failure):
    """A cure that ends `failed` with nothing left to replace it never
    settles. The pass exits without running the gate and without dispatching
    the confirmation (the phase review, or the final review the worker loop
    leaves for) or the later phase's work: it parks like an unreachable plan,
    naming the cure, and its record stays open."""
    w, cure = _stuck_world(tmp_path, scope, failure)
    snapshot = _park_recorder(w)

    with pytest.raises(_Parked):
        w.run()

    assert w.trace == [], w.trace
    assert w.gate.calls == []
    assert w.events("pre_review_gate.passed") == []
    assert w.events("pre_review_gate.failed") == []
    (entry,) = w.gates().values()
    assert entry["state"] == "pending"
    question = snapshot["inputQuestion"]
    assert snapshot["state"] == "awaiting_input"
    assert (question["kind"], question["tasks"]) == ("dead_end", [cure])
    assert question["deadEndKind"] == (
        "validation_exhausted" if failure != "requirement-unmet"
        else "unreachable")


@pytest.mark.parametrize("scope", ["final", "phase"])
@pytest.mark.parametrize("vigilant", [False, True])
def test_an_accepted_replacement_of_a_failed_cure_permits_the_gate_once_it_settles(
        tmp_path, scope, vigilant):
    """The pass that was parked on its failed cure is repaired with a
    replacement: the gate waits for the replacement to be validated (when
    vigilant) or completed, runs, and only then does the confirmation go."""
    w, cure = _stuck_world(tmp_path, scope, "requirement-unmet",
                           vigilant=vigilant)
    _park_recorder(w)
    with pytest.raises(_Parked):
        w.run()
    assert w.trace == []
    doc = w.sup.run.read_tasks()
    doc["tasks"].append({
        "id": "repl", "title": "the replacement", "status": "pending",
        "successCriteria": "repl holds", "dependsOn": [],
        "supersedes": [cure],
        **({"phase": "one"} if scope == "phase" else {})})
    w.sup.run.write_tasks(doc)

    async def unparked():
        return 0.0
    w.sup._park_until_resumed = unparked
    w.sup._pause.set()

    w.run()

    settle = w.trace.index("verify:repl" if vigilant else "work:repl")
    assert w.trace.index("gate") == settle + 1, w.trace
    assert w.trace.count("gate") == 1
    if scope == "phase":
        assert w.trace[settle + 2] == "phase-review"
    assert w.gates()["a1-" + ("one" if scope == "phase" else "final") + "-1"][
        "state"] == "passed"


def test_a_replacement_that_itself_failed_leaves_the_pass_parked_without_a_gate(
        tmp_path):
    w, cure = _stuck_world(tmp_path, "final", "requirement-unmet")
    doc = w.sup.run.read_tasks()
    doc["tasks"].append({
        "id": "repl", "title": "the replacement", "status": "failed",
        "failureKind": "requirement-unmet", "successCriteria": "repl holds",
        "dependsOn": [], "supersedes": [cure]})
    w.sup.run.write_tasks(doc)
    snapshot = _park_recorder(w)

    with pytest.raises(_Parked):
        w.run()

    assert w.trace == [] and w.gate.calls == []
    assert snapshot["inputQuestion"]["tasks"] == ["repl"]


def test_a_failed_cure_with_the_key_unset_parks_nothing_and_runs_no_gate(
        tmp_path):
    w, cure = _stuck_world(tmp_path, "final", "requirement-unmet")
    w.sup.cfg.pre_review_gate_cmd = None

    assert w.sup._pre_review_gate_stuck_ids() == []
    assert w.sup._park_pre_review_gate_stuck() is False


@pytest.mark.parametrize("scope", ["final", "peer", "phase"])
def test_a_retake_the_pass_reopened_waits_for_the_gate_after_every_cure(
        tmp_path, scope):
    """A real pass with two cures, the first of which reopens a retake: the
    retake becomes selectable once the FIRST cure is done, but the gate has
    not run yet, so it waits -- the second cure, the gate, then the retake."""
    phase = {"phase": "one"} if scope == "phase" else {}
    tasks = [_done("001", **phase)]
    if scope == "phase":
        tasks.append(_phase_two_task())
    w = World(tmp_path, tasks, phased=scope == "phase",
              peer_verdict_gate=scope == "peer")
    from ralphd.engine import findings
    two = [_cure_finding("requirement A", invalidates=["docs/guide.md"]),
           _cure_finding("requirement B")]
    if scope == "final":
        findings.write_findings_json(w.sup.run.findings_json_file, two)
        w.sup._take_cure_pass(1)
    elif scope == "peer":
        findings.write_findings_json(
            w.sup.run.verdict_gate_findings_json_file, two)
        w.sup._take_gate_cure_pass(1)
    else:
        w.sup._take_phase_cure_pass("one", "review", 1, two)
    (entry,) = w.gates().values()
    first, second = entry["cureTaskIds"]
    (retake,) = entry["heldTaskIds"]
    assert w.tasks()[retake]["dependsOn"] == [first]
    assert w.tasks()[retake]["status"] == "pending"

    w.run()

    assert w.trace[:4] == [f"work:{first}", f"work:{second}", "gate",
                           f"work:{retake}"], w.trace
    if scope == "phase":
        assert w.trace[4] == "phase-review"


def test_the_held_set_is_the_records_reopened_work_and_every_sweep():
    tasks = [_cure(), _cure("retake", dependsOn=[CURE]), _sweep(),
             _cure("done-retake", status="completed"),
             {"id": "plain", "title": "t", "status": "pending",
              "successCriteria": "x", "dependsOn": []}]
    gates = _record(heldTaskIds=["retake", "done-retake"])

    held = pre_review_gate.held_task_ids(tasks, gates, approach=1)

    assert held == {"retake", "sw"}
    gates["a1-final-1"]["state"] = "passed"
    assert pre_review_gate.held_task_ids(tasks, gates, approach=1) == set()
    assert pre_review_gate.held_task_ids(tasks, _record(), approach=2) == set()


def test_a_failed_cure_a_replacement_names_is_not_waited_for_but_a_bare_one_is():
    repl = {"id": "repl", "status": "validated", "supersedes": [CURE]}
    entry = {"cureTaskIds": [CURE]}

    assert pre_review_gate.settled([_cure(status="failed"), repl], entry,
                                   vigilant=True)
    assert not pre_review_gate.settled([_cure(status="failed")], entry,
                                       vigilant=True)
    assert pre_review_gate.settled([_cure(status="skipped")], entry,
                                   vigilant=True)
    assert not pre_review_gate.settled(
        [_cure(status="failed"), {**repl, "status": "pending"}], entry,
        vigilant=True)


def _two_cure_final_pass(w):
    from ralphd.engine import findings
    findings.write_findings_json(w.sup.run.findings_json_file, [
        _cure_finding("requirement A", invalidates=["docs/guide.md"]),
        _cure_finding("requirement B")])
    w.sup._take_cure_pass(1)
    (entry,) = w.gates().values()
    first, second = entry["cureTaskIds"]
    (retake,) = entry["heldTaskIds"]
    return first, second, retake


def test_when_only_held_work_is_left_and_a_cure_cannot_move_no_gate_runs(
        tmp_path):
    """The first cure is done, the second ended `failed` with nothing to
    replace it, and the retake the first one reopened is the only task left:
    the gate is not run past the failed cure and the retake stays held, so
    the pass parks instead of releasing it."""
    w = World(tmp_path, [_done("001")])
    first, second, retake = _two_cure_final_pass(w)
    _set_status(w, first, status="completed")
    _set_status(w, second, status="failed", failureKind="requirement-unmet")
    snapshot = _park_recorder(w)

    with pytest.raises(_Parked):
        w.run()

    assert w.trace == [], w.trace
    assert w.tasks()[retake]["status"] == "pending"
    assert w.gates()["a1-final-1"]["state"] == "pending"
    assert snapshot["inputQuestion"]["tasks"] == [second]


def test_a_deferred_cure_can_still_move_so_the_hold_does_not_force_the_gate(
        tmp_path):
    w = World(tmp_path, [_done("001")])
    first, second, retake = _two_cure_final_pass(w)
    _set_status(w, first, status="completed")
    _set_status(w, second, deferredUntil="2999-01-01T00:00:00Z")

    assert w.sup._pre_review_gate_cures_can_move()
    assert w.sup._pre_review_gate_held(
        w.sup.run.read_tasks()["tasks"]) == {retake}
    _set_status(w, second, status="failed", failureKind="requirement-unmet")
    assert not w.sup._pre_review_gate_cures_can_move()


# ---------------------------------------------------------------------------
# a replacement chain: the newest link alone carries the pass's cure, whatever
# the older links' statuses, and a split carries its parent's work
# ---------------------------------------------------------------------------


def _exhaust(w, tid):
    _set_status(w, tid, status="failed", validationAttempts=3,
                failureKind="validation-exhausted")


def _replace(w, new_id, old_id, *, skip_old, phase="one"):
    """The resolver's next answer: insert `new_id` superseding `old_id`, and
    (when `skip_old`) skip `old_id` in the same edit."""
    ops = [{"op": "task-insert", "task": {
        "id": new_id, "title": f"replacement {new_id}", "phase": phase,
        "successCriteria": f"{new_id} delivers the cure", "dependsOn": [],
        "supersedes": [old_id]}}]
    if skip_old:
        ops.append({"op": "skip", "taskId": old_id,
                    "justification": f"replaced by {new_id}"})
    w.resolver_reply = {"plan_edit": {"reason": "replace", "operations": ops}}


def _chained_phase_pass(tmp_path, *, skip_middle):
    """A real vigilant phase pass whose cure ran out of attempts and was
    replaced (left `failed`) by 003, which ran out of attempts in turn."""
    w = World(tmp_path, [_done("001", phase="one", status="validated"),
                         _phase_two_task()], phased=True, vigilant=True)
    _take_pass(w, "phase", _cure_finding("requirement A"))
    (cure,) = w.gates()["a1-one-1"]["cureTaskIds"]
    _exhaust(w, cure)
    w.sup.run.emit("dead_end.detected", kind="validation_exhausted",
                   taskIds=[cure], approach=1)
    doc = w.sup.run.read_tasks()
    doc["tasks"].append({"id": "003", "title": "replacement 003",
                         "phase": "one", "status": "pending",
                         "successCriteria": "003 delivers the cure",
                         "dependsOn": [], "supersedes": [cure]})
    w.sup.run.write_tasks(doc)
    _exhaust(w, "003")
    _replace(w, "004", "003", skip_old=skip_middle)
    return w, cure


@pytest.mark.parametrize("skip_middle", [True, False])
def test_the_replacement_of_a_replacement_releases_the_gate_once_it_settles(
        tmp_path, skip_middle):
    """The verifier's chain: failed cure <- 003 (exhausted, then skipped or
    left failed) <- 004. Once 004 is validated it is the only survivor, so
    the gate runs and the phase confirmation follows -- no park on the
    replaced root."""
    w, cure = _chained_phase_pass(tmp_path, skip_middle=skip_middle)
    entry = w.gates()["a1-one-1"]
    tasks = w.sup.run.read_tasks()["tasks"]
    doc_after = tasks + [{"id": "004", "status": "validated",
                          "supersedes": ["003"]}]
    assert [t["id"] for t in pre_review_gate.surviving_tasks(
        doc_after, entry)] == ["004"]

    w.run()

    assert w.trace[:5] == ["resolver", "work:004", "verify:004", "gate",
                           "phase-review"], w.trace
    assert w.gates()["a1-one-1"]["state"] == "passed"
    assert len(w.gate.calls) == 1


def test_a_chain_whose_newest_link_is_still_open_holds_the_gate():
    entry = {"cureTaskIds": [CURE]}
    chain = [_cure(status="failed"),
             {"id": "003", "status": "skipped", "supersedes": [CURE]},
             {"id": "004", "status": "in-progress", "supersedes": ["003"]}]

    assert [t["id"] for t in pre_review_gate.surviving_tasks(
        chain, entry)] == ["004"]
    assert not pre_review_gate.settled(chain, entry, vigilant=False)
    chain[2]["status"] = "completed"
    assert pre_review_gate.settled(chain, entry, vigilant=False)
    assert not pre_review_gate.settled(chain, entry, vigilant=True)


def test_a_chain_whose_newest_link_failed_parks_on_that_link_without_a_gate(
        tmp_path):
    w, cure = _stuck_world(tmp_path, "final", "requirement-unmet")
    doc = w.sup.run.read_tasks()
    doc["tasks"] += [
        {"id": "003", "title": "r3", "status": "skipped",
         "successCriteria": "r3 holds", "dependsOn": [],
         "supersedes": [cure]},
        {"id": "004", "title": "r4", "status": "failed",
         "failureKind": "requirement-unmet", "successCriteria": "r4 holds",
         "dependsOn": [], "supersedes": ["003"]}]
    w.sup.run.write_tasks(doc)
    snapshot = _park_recorder(w)

    with pytest.raises(_Parked):
        w.run()

    assert w.trace == [] and w.gate.calls == []
    assert snapshot["inputQuestion"]["tasks"] == ["004"]
    (entry,) = w.gates().values()
    assert entry["state"] == "pending"


def test_a_force_split_cure_holds_the_gate_until_every_child_settles(tmp_path):
    """A cure whose forced split was accepted is `superseded`; its children
    (`splitFrom`) carry its work, so the gate waits for both of them and
    runs between the last child and the reopened sweep."""
    w = World(tmp_path, [
        _cure(status="superseded"),
        {"id": "c1", "title": "child 1", "status": "pending",
         "origin": "worker", "splitFrom": CURE,
         "successCriteria": "c1 holds", "dependsOn": []},
        {"id": "c2", "title": "child 2", "status": "pending",
         "origin": "worker", "splitFrom": CURE,
         "successCriteria": "c2 holds", "dependsOn": ["c1"]},
        _sweep(after=("c2",))], gates=_record())

    assert [t["id"] for t in pre_review_gate.surviving_tasks(
        w.sup.run.read_tasks()["tasks"], w.gates()["a1-final-1"])] == [
            "c1", "c2"]

    w.run()

    assert w.trace[:4] == ["work:c1", "work:c2", "gate", "work:sw"], w.trace


def test_a_replacement_split_into_children_is_waited_for_through_both_links():
    entry = {"cureTaskIds": [CURE]}
    tasks = [_cure(status="failed"),
             {"id": "r", "status": "superseded", "supersedes": [CURE]},
             {"id": "r-a", "status": "validated", "splitFrom": "r"},
             {"id": "r-b", "status": "pending", "splitFrom": "r"}]

    assert [t["id"] for t in pre_review_gate.surviving_tasks(
        tasks, entry)] == ["r-a", "r-b"]
    assert not pre_review_gate.settled(tasks, entry, vigilant=True)
    tasks[3]["status"] = "validated"
    assert pre_review_gate.settled(tasks, entry, vigilant=True)


# ---------------------------------------------------------------------------
# a held sweep blocked behind the failed cure: the operator's answer that left
# the plan as it was parks the pass again, never stagnation or a replan
# ---------------------------------------------------------------------------


def _blocked_hold_pass(tmp_path, scope, reopened, *, mode, failure, vigilant):
    """A real granted pass of `scope` whose reopened sweep (or retake)
    depends on its only cure, which then ends `failed` and is not detected
    yet: the held work is blocked behind it as well as held."""
    phase = {"phase": "one"} if scope == "phase" else {}
    tasks = [_done("001", status="validated", **phase)]
    extra = {}
    if reopened == "sweep":
        tasks.append(_sweep(status="validated", after=("001",), **phase))
    else:
        extra["invalidates"] = ["docs/guide.md"]
    if scope == "phase":
        tasks.append(_phase_two_task())
    w = World(tmp_path, tasks, phased=scope == "phase", vigilant=vigilant,
              peer_verdict_gate=scope == "peer", dead_end=mode)
    w.resolver_reply = {"escalate": {"question": "stuck"}}
    _take_pass(w, scope, _cure_finding("requirement A", **extra))
    (entry,) = w.gates().values()
    (cure,) = entry["cureTaskIds"]
    (held,) = entry["heldTaskIds"]
    assert cure in w.tasks()[held]["dependsOn"]
    if failure == "validation-exhausted":
        _exhaust(w, cure)
    else:
        _set_status(w, cure, status="failed", failureKind=failure)
    return w, cure, held


def _answering_parks(w, limit=3):
    """Every park is answered by the real `answer()` handler with the plan
    left as it was, up to `limit` parks; the next one raises `_Parked`."""
    parks: list = []

    async def parked():
        question = w.sup.run.read_status().get("inputQuestion") or {}
        parks.append((question.get("deadEndKind"), question.get("tasks")))
        if len(parks) >= limit:
            raise _Parked()
        w.sup.answer()
        return 0.0
    w.sup._park_until_resumed = parked
    return parks


def _drive(w, steps=6):
    """`_step_worker` until a park past the limit, or an outcome that leaves
    the worker loop (which these passes must never reach)."""
    for _ in range(steps):
        try:
            outcome = w.run()
        except _Parked:
            return "parked"
        if outcome[:2] != ("advance", "worker"):
            return outcome
    return "no park"


@pytest.mark.parametrize("scope", ["final", "peer", "phase"])
@pytest.mark.parametrize("reopened", ["sweep", "retake"])
@pytest.mark.parametrize("mode,failure,vigilant", [
    ("pause", "validation-exhausted", True),
    ("resolve", "requirement-unmet", False)])
def test_an_answer_that_leaves_a_blocked_hold_stuck_parks_on_the_cure_again(
        tmp_path, scope, reopened, mode, failure, vigilant):
    """The verifier's case (a vigilant phase pass under `dead_end: pause`):
    the reopened work depends on the cure that failed, so it is blocked as
    well as held. Each answer that changes nothing re-enters the worker loop,
    which parks on the cure again -- no stagnation dead end, no replan, no
    gate, no held work and no confirmation, and the record stays open."""
    w, cure, held = _blocked_hold_pass(tmp_path, scope, reopened, mode=mode,
                                       failure=failure, vigilant=vigilant)
    parks = _answering_parks(w)

    assert _drive(w) == "parked"

    assert len(parks) == 3 and all(cure in tasks for _, tasks in parks), parks
    assert [e for e in w.events("dead_end.detected")
            if e.get("kind") == "stagnation"] == []
    assert w.gate.calls == []
    assert not any(step in ("gate", "review", "phase-review", f"work:{held}",
                            "work:002") for step in w.trace), w.trace
    (entry,) = w.gates().values()
    assert entry["state"] == "pending"
    assert w.tasks()[held]["status"] == "pending"


def test_a_repair_after_the_blocked_hold_parked_runs_the_gate_then_the_sweep(
        tmp_path):
    """The parked phase pass is repaired by hand while parked: a replacement
    supersedes the failed cure and the sweep is re-pointed onto it. The
    answer then lets the replacement be worked and validated, and only after
    that does the gate run, then the sweep, then the phase review."""
    w, cure, held = _blocked_hold_pass(
        tmp_path, "phase", "sweep", mode="pause",
        failure="validation-exhausted", vigilant=True)
    parks = []

    async def parked():
        parks.append(w.sup.run.read_status()["inputQuestion"]["tasks"])
        if len(parks) == 2:
            doc = w.sup.run.read_tasks()
            for t in doc["tasks"]:
                if t["id"] == held:
                    t["dependsOn"] = ["001", "repl"]
            doc["tasks"].append({
                "id": "repl", "title": "the replacement", "phase": "one",
                "status": "pending", "successCriteria": "repl holds",
                "dependsOn": [], "supersedes": [cure]})
            w.sup.run.write_tasks(doc)
        w.sup.answer()
        return 0.0
    w.sup._park_until_resumed = parked

    w.run()

    assert parks == [[cure], [cure]], parks
    assert w.trace[:5] == ["work:repl", "verify:repl", "gate",
                           f"work:{held}", f"verify:{held}"], w.trace
    assert "phase-review" in w.trace[5:]
    assert w.trace.count("gate") == 1
    assert w.gates()["a1-one-1"]["state"] == "passed"
    assert [e for e in w.events("dead_end.detected")
            if e.get("kind") == "stagnation"] == []


# ---------------------------------------------------------------------------
# a replacement blocked behind a DIFFERENT exhausted cure of the same pass: the
# replacement reads `pending`, but it can move no further, so an answer that
# leaves the plan as it was parks on that exhausted cure again
# ---------------------------------------------------------------------------


def _take_two_cure_pass(w, scope):
    from ralphd.engine import findings
    items = [_cure_finding("requirement A"), _cure_finding("requirement B")]
    if scope == "final":
        findings.write_findings_json(w.sup.run.findings_json_file, items)
        w.sup._take_cure_pass(1)
    elif scope == "peer":
        findings.write_findings_json(
            w.sup.run.verdict_gate_findings_json_file, items)
        w.sup._take_gate_cure_pass(1)
    else:
        w.sup._take_phase_cure_pass("one", "review", 1, items)
    (entry,) = w.gates().values()
    first, second = entry["cureTaskIds"]
    (held,) = entry["heldTaskIds"]
    return first, second, held


def _cross_blocked_pass(tmp_path, scope, *, via):
    """A real vigilant granted pass of `scope` with two cures and a reopened
    sweep. The first cure ran out of attempts; the resolver's accepted
    answer replaces it with 003, which depends on the SECOND cure -- directly
    (`via="direct"`) or through an ordinary task `mid` (`via="mid"`). The
    second cure then runs out of attempts under the real verify verdict
    handler, and the resolver's answer to that dead end offers nothing."""
    phase = {"phase": "one"} if scope == "phase" else {}
    tasks = [_done("001", status="validated", **phase),
             _sweep(status="validated", after=("001",), **phase)]
    if scope == "phase":
        tasks.append(_phase_two_task())
    w = World(tmp_path, tasks, phased=scope == "phase", vigilant=True,
              peer_verdict_gate=scope == "peer", dead_end="resolve")
    # the resolver's inserts continue the plan's numbering
    w.r1, w.r2 = ("003", "004") if scope == "phase" else ("002", "003")
    first, second, held = _take_two_cure_pass(w, scope)
    _exhaust(w, first)
    _set_status(w, second, status="validation-failed", validationAttempts=2)
    w.rejects = {second}
    after = second
    if via == "mid":
        doc = w.sup.run.read_tasks()
        doc["tasks"].append({"id": "mid", "title": "an ordinary task",
                             "status": "pending", **phase,
                             "successCriteria": "mid holds",
                             "dependsOn": [second]})
        w.sup.run.write_tasks(doc)
        after = "mid"
    w.resolver_reply = [
        {"plan_edit": {"reason": "replace the first cure", "operations": [
            {"op": "task-insert", "task": {
                "id": w.r1, "title": f"replacement {w.r1}", **phase,
                "successCriteria": f"{w.r1} delivers the first cure",
                "dependsOn": [after], "supersedes": [first]}},
            {"op": "skip", "taskId": first,
             "justification": f"replaced by {w.r1}"}]}},
        {"escalate": {"question": "nothing replaces the second cure"}}]
    return w, first, second, held


@pytest.mark.parametrize("scope", ["final", "peer", "phase"])
@pytest.mark.parametrize("via", ["direct", "mid"])
def test_an_answer_that_leaves_a_replacement_behind_another_exhausted_cure_parks_on_it(
        tmp_path, scope, via):
    """The verifier's case at cc4865de4: replacement 003 is `pending` but
    waits, directly or through `mid`, on the second cure, which ran out of
    attempts with nothing to replace it. Each answer that changes nothing
    parks again as `validation_exhausted` naming that cure -- no stagnation
    dead end, no replan, no gate call, no held sweep, no confirmation."""
    w, first, second, held = _cross_blocked_pass(tmp_path, scope, via=via)
    parks = _answering_parks(w, limit=4)

    assert _drive(w, steps=10) == "parked"

    assert w.trace[:4] == ["resolver", f"work:{second}", f"verify:{second}",
                           "resolver"], w.trace
    assert w.tasks()[w.r1]["status"] == "pending"
    assert w.tasks()[w.r1]["supersedes"] == [first]
    assert w.tasks()[second]["failureKind"] == "validation-exhausted"
    assert len(parks) == 4, parks
    for kind, named in parks[1:]:
        assert kind == "validation_exhausted" and second in named, parks
    assert [e for e in w.events("dead_end.detected")
            if e.get("kind") == "stagnation"] == []
    assert w.events("approach.failed") == []
    assert w.gate.calls == []
    assert w.trace[4:] == [], w.trace
    (entry,) = w.gates().values()
    assert entry["state"] == "pending"
    assert w.tasks()[held]["status"] == "pending"


@pytest.mark.parametrize("via", ["direct", "mid"])
def test_a_repair_of_the_other_exhausted_cure_runs_the_gate_once_before_the_sweep(
        tmp_path, via):
    """The same phase pass, parked on the second cure, is repaired while
    parked: 004 supersedes the second cure and what waited on it is
    re-pointed onto 004. After the answer the survivors (004, then 003) are
    worked and validated, and only then does the gate run -- once -- before
    the reopened sweep and the phase confirmation."""
    w, first, second, held = _cross_blocked_pass(tmp_path, "phase", via=via)
    parks: list = []

    async def parked():
        parks.append(w.sup.run.read_status()["inputQuestion"]["tasks"])
        if len(parks) == 2:
            doc = w.sup.run.read_tasks()
            for t in doc["tasks"]:
                t["dependsOn"] = ["004" if d == second else d
                                  for d in t.get("dependsOn") or []]
                if t["id"] == second:
                    t["status"] = "skipped"
            doc["tasks"].append({
                "id": "004", "title": "replacement 004", "phase": "one",
                "status": "pending", "successCriteria": "004 holds",
                "dependsOn": [], "supersedes": [second]})
            w.sup.run.write_tasks(doc)
        w.sup.answer()
        return 0.0
    w.sup._park_until_resumed = parked

    w.run()

    assert len(parks) == 2 and second in parks[1], parks
    mid = ["work:mid", "verify:mid"] if via == "mid" else []
    assert w.trace[4:12 + len(mid)] == [
        "work:004", "verify:004", *mid, "work:003", "verify:003", "gate",
        f"work:{held}", f"verify:{held}", "phase-review"], w.trace
    assert w.trace.count("gate") == 1 and len(w.gate.calls) == 1
    assert w.gates()["a1-one-1"]["state"] == "passed"
    assert [e for e in w.events("dead_end.detected")
            if e.get("kind") == "stagnation"] == []


@pytest.mark.parametrize("scope", ["final", "phase"])
def test_a_resolver_that_replaces_the_other_exhausted_cure_too_runs_the_gate_once(
        tmp_path, scope):
    """No park at all: the resolver's second accepted answer replaces the
    second cure with 004 as well, and the engine re-points 003 onto it. The
    gate waits for 004 and 003 to validate, runs once, and only then does the
    reopened sweep go."""
    w, first, second, held = _cross_blocked_pass(tmp_path, scope, via="direct")
    phase = {"phase": "one"} if scope == "phase" else {}
    w.resolver_reply[1] = {"plan_edit": {
        "reason": "replace the second cure", "operations": [
            {"op": "task-insert", "task": {
                "id": w.r2, "title": f"replacement {w.r2}", **phase,
                "successCriteria": f"{w.r2} delivers the second cure",
                "dependsOn": [], "supersedes": [second]}},
            {"op": "skip", "taskId": second,
             "justification": f"replaced by {w.r2}"}]}}

    w.run()

    assert w.tasks()[w.r1]["dependsOn"] == [w.r2]
    gate_at = w.trace.index("gate")
    assert w.trace[4:gate_at] == [f"work:{w.r2}", f"verify:{w.r2}",
                                  f"work:{w.r1}", f"verify:{w.r1}"], w.trace
    assert w.trace[gate_at + 1:gate_at + 3] == [f"work:{held}",
                                                f"verify:{held}"], w.trace
    assert w.trace.count("gate") == 1 and len(w.gate.calls) == 1



def test_a_survivor_behind_a_dead_root_moves_only_while_that_root_may_be_replaced(
        tmp_path):
    """The same rule at the decision itself: a `pending` replacement waiting
    on an exhausted cure whose dead end is not detected yet can still move
    (the detection may replace that cure); once detected, or behind a cure
    `skipped` with nothing in its place, it cannot, and the park names that
    root, not only the replacement."""
    w = World(tmp_path, [
        _cure(status="skipped"),
        _cure("cure-01-02", status="failed", validationAttempts=3,
              failureKind="validation-exhausted"),
        {"id": "002", "title": "replacement", "status": "pending",
         "successCriteria": "002 holds", "dependsOn": ["cure-01-02"],
         "supersedes": [CURE]},
        _sweep(after=("002",))],
        gates=_record(cureTaskIds=[CURE, "cure-01-02"]), vigilant=True)

    assert w.sup._pre_review_gate_progress() == (True, [])

    w.sup._dead_end_seen_exhausted().add((1, "cure-01-02"))
    assert w.sup._pre_review_gate_progress() == (False, ["cure-01-02"])

    _set_status(w, "cure-01-02", status="validated", failureKind=None)
    _set_status(w, "002", dependsOn=["x"])
    doc = w.sup.run.read_tasks()
    doc["tasks"].append({"id": "x", "title": "x", "status": "skipped",
                         "successCriteria": "x holds", "dependsOn": []})
    w.sup.run.write_tasks(doc)
    assert w.sup._pre_review_gate_progress() == (False, ["x"])
    assert w.sup._pre_review_gate_stuck_ids() == ["x"]


# ---------------------------------------------------------------------------
# a survivor deferred behind a task that then died, while the deferral still has
# a release of its own (a time bound, or an `until.cmd` poll): the edge the
# deferral added does not block, so the repaired pass waits for that release
# instead of parking, and the gate runs once after the survivors settle
# ---------------------------------------------------------------------------

NOW = 1_900_000_000.0


class _Clock:
    def __init__(self, now: float = NOW):
        self.now = now

    def __call__(self) -> float:
        return self.now


def _defer_behind_helper(release):
    """A worker's deferral behind a helper `005` it proposes, released by
    `release`: `time` (a 60 s bound), `poll` (an `until.cmd`), or `none`
    (the helper alone)."""
    report = {"verdict": "deferred", "untilTasks": ["005"],
              "reason": "the helper task has to land first",
              "proposed_tasks": [{"id": "005", "title": "the helper",
                                  "successCriteria": "005 holds"}]}
    if release == "time":
        report["deferredUntil"] = state.utc_from_epoch(NOW + 60)
    elif release == "poll":
        report["until"] = {"cmd": "test -f build/ready", "pollEvery": "30s",
                           "max": "5m"}
    return report


def _repaired_pass_deferring(tmp_path, *, via, release):
    """The cross-blocked phase pass (`_cross_blocked_pass`), repaired while
    parked on its second cure: 004 supersedes it. The task the survivor 003
    waits on -- 003 itself (`via="direct"`) or the ordinary `mid`
    (`via="mid"`) -- then defers behind a helper 005 whose worker reports it
    unsatisfiable, so 005 ends `skipped` on an edge the deferral added. The
    fake clock passes 61 s inside each deferred wait; the poll answers
    exit 0."""
    w, first, second, held = _cross_blocked_pass(tmp_path, "phase", via=via)
    clock = _Clock()
    w.sup._now_epoch = clock
    w.sup._deadline_epoch = NOW + 10**9
    polls: list[str] = []

    async def poll(cmd, *, cwd, bound_s, extra_env=None):
        polls.append(cmd)
        return deferral_poll.PollResult(0, False, "ready")
    w.sup._poll_runner = poll
    waits: list[float] = []
    real_wait = w.sup._sleep_until_earliest_deferred

    async def waiting(doc):
        waits.append(clock.now)
        clock.now += 61
        return await real_wait(doc)
    w.sup._sleep_until_earliest_deferred = waiting
    parks: list = []

    async def parked():
        parks.append(w.sup.run.read_status()["inputQuestion"]["tasks"])
        if len(parks) == 2:
            doc = w.sup.run.read_tasks()
            for t in doc["tasks"]:
                t["dependsOn"] = ["004" if d == second else d
                                  for d in t.get("dependsOn") or []]
                if t["id"] == second:
                    t["status"] = "skipped"
            doc["tasks"].append({
                "id": "004", "title": "replacement 004", "phase": "one",
                "status": "pending", "successCriteria": "004 holds",
                "dependsOn": [], "supersedes": [second]})
            w.sup.run.write_tasks(doc)
        if len(parks) > 3:
            raise _Parked()
        w.sup.answer()
        return 0.0
    w.sup._park_until_resumed = parked
    deferring = w.r1 if via == "direct" else "mid"
    w.worker_script = {
        deferring: [_defer_behind_helper(release)],
        "005": [{"verdict": "unsatisfiable", "task_id": "005",
                 "reason": "the helper's criteria cannot be met here"}]}
    return w, held, deferring, parks, waits, polls


@pytest.mark.parametrize("via", ["direct", "mid"])
@pytest.mark.parametrize("release", ["time", "poll"])
def test_a_repaired_pass_waits_out_a_live_deferral_behind_a_dead_helper_then_gates_once(
        tmp_path, via, release):
    """The verifier's case at 843999ce3 (`via="direct"`, `release="time"`)
    and the same rule through an ordinary task and through a condition poll:
    after the repair no second park comes -- the deferred task is released
    by its own trigger, worked and validated, and only then does the gate
    run, once, before the reopened sweep and the phase confirmation."""
    w, held, deferring, parks, waits, polls = _repaired_pass_deferring(
        tmp_path, via=via, release=release)

    result = _drive(w, steps=4)

    assert result != "parked", parks
    assert len(parks) == 2, parks
    rec = w.tasks()["005"]
    assert rec["status"] == "skipped"
    assert w.tasks()[deferring]["status"] == "validated"
    assert waits, "the deferred wait was reached"
    released = [(e["taskId"], e["releasedBy"])
                for e in w.events("task.deferral_released")]
    assert released == [(deferring, "timeout" if release == "time"
                         else "condition")], released
    assert bool(polls) == (release == "poll")
    after = w.trace[w.trace.index("verify:004"):]
    mid = (["work:mid", "verify:mid"] if via == "mid" else [])
    expected = [
        "verify:004", f"work:{deferring}", "work:005", *mid,
        f"work:{w.r1}", f"verify:{w.r1}", "gate", f"work:{held}",
        f"verify:{held}", "phase-review"]
    # then phase two's own task
    assert after == expected + ["work:002", "verify:002"], w.trace
    assert len(w.gate.calls) == 1
    assert w.gates()["a1-one-1"]["state"] == "passed"
    assert [e for e in w.events("dead_end.detected")
            if "005" in (e.get("taskIds") or [])] == []
    assert [e for e in w.events("dead_end.detected")
            if e.get("kind") == "stagnation"] == []


@pytest.mark.parametrize("via", ["direct", "mid"])
def test_a_deferral_behind_a_dead_helper_with_no_release_of_its_own_still_parks(
        tmp_path, via):
    """The other side of the same rule: a deferral that waits on the helper
    alone keeps its edge, so the skipped helper dooms the survivor -- the
    repaired pass parks again naming 005, with no gate, no held sweep and
    no confirmation."""
    w, held, deferring, parks, waits, polls = _repaired_pass_deferring(
        tmp_path, via=via, release="none")

    assert _drive(w, steps=6) == "parked"

    assert len(parks) == 4 and all("005" in named for named in parks[2:]), parks
    assert w.gate.calls == []
    assert not any(s in ("gate", "phase-review", f"work:{held}")
                   for s in w.trace), w.trace
    assert w.gates()["a1-one-1"]["state"] == "pending"


@pytest.mark.parametrize("trigger,can_move", [
    ({"deferredUntil": "2999-01-01T00:00:00Z"}, True),
    ({"deferredUntil": "2999-01-01T00:00:00Z",
      "until": {"cmd": "true", "pollEvery": "30s", "max": "5m"}}, True),
    ({}, False)])
@pytest.mark.parametrize("deferring", ["002", "mid"])
def test_a_dead_task_on_a_deferral_edge_blocks_the_gate_survivor_only_without_a_trigger(
        tmp_path, trigger, can_move, deferring):
    """The decision itself, over the graph dead-end detection reads: a
    survivor that defers (or depends on an ordinary task that defers) behind
    a skipped helper can still move while that deferral has a time bound or
    a condition poll; with neither, the park names the helper."""
    tasks = [_cure(status="superseded"),
             {"id": "002", "title": "replacement", "status": "pending",
              "successCriteria": "002 holds", "dependsOn": [],
              "supersedes": [CURE]},
             {"id": "mid", "title": "an ordinary task", "status": "pending",
              "successCriteria": "mid holds", "dependsOn": []},
             {"id": "005", "title": "helper", "status": "skipped",
              "successCriteria": "005 holds", "dependsOn": []},
             _sweep(after=("002",))]
    by_id = {t["id"]: t for t in tasks}
    if deferring == "mid":
        by_id["002"]["dependsOn"] = ["mid"]
    by_id[deferring].update(
        dependsOn=by_id[deferring]["dependsOn"] + ["005"],
        deferredReason="waits on the helper",
        **{LoopSupervisor.DEFERRED_BEHIND_FIELD: ["005"],
           LoopSupervisor.DEFERRED_BEHIND_ADDED_FIELD: ["005"]})
    if "until" in trigger:
        by_id[deferring][LoopSupervisor.DEFERRED_CONDITION_FIELD] = \
            trigger["until"]
    if "deferredUntil" in trigger:
        by_id[deferring]["deferredUntil"] = trigger["deferredUntil"]
    w = World(tmp_path, tasks, gates=_record(), vigilant=True)

    expected = (True, []) if can_move else (False, ["005"])
    assert w.sup._pre_review_gate_progress() == expected
    assert w.sup._unreachable_task_ids(w.sup.run.read_tasks())[0] == (
        [] if can_move else sorted({"002", deferring, "sw"}))
