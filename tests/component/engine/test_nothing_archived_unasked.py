"""PRD v0.46 R5.2, R5.3 and R1 row 18: nothing archives an approach unasked, and
a job has one approach unless it says otherwise.

One run with three approaches is driven through rows 7, 8, 11 and 18 of R1 with
`operator_input_needed_pause: false` and a one minute input timeout, and left
for 7 days of a fake clock at each of them. The real loop with scripted hats,
the real API and the real `ralphctl` (`tests/parklib.py`).
"""

from __future__ import annotations

import yaml

from ralphd.cli.main import _write_job_yaml
from ralphd.engine import findings
from ralphd.engine.config import JobConfig
from tests.component.cli.test_cli_docker import ctl  # noqa: F401  (fixture)
from tests.component.engine.test_parks_do_not_lapse import (WEEK,
                                                            leave_for_a_week,
                                                            reminders_due)
from tests.component.engine.test_input_timeout import T0
from tests.component.engine.test_stagnation_parks import Claims, split_plan
from tests.covers import covers
from tests.parklib import (FAKE_NOW, ParkedRun, completing_worker, ok, reply,
                           task)

pytestmark = covers("SPEC §4.6", reference=True)


class Worker:
    """Three iterations without progress, then task 001; a part of the split
    task spends its progress budget; the cure task costs more than the cap. With
    nothing left it says that the plan is complete."""

    def __init__(self):
        self.stalls, self.claims = 3, Claims(3)

    def __call__(self, sup, prompt=""):
        if self.stalls:
            self.stalls -= 1
            return ok({"verdict": "no_verdict"})
        claimed = [t["id"] for t in sup.run.read_tasks()["tasks"]
                   if t["status"] == "in-progress"]
        if not claimed:
            return ok({"verdict": "plan_complete"})
        if claimed == ["001"]:
            return completing_worker(sup, prompt)
        done = self.claims(sup, prompt)
        if any(tid.startswith("cure-") for tid in claimed):
            done.usage = {**done.usage, "costUSD": 5.0}
        return done


def rejects_once():
    asked: list[str] = []

    def review(sup, prompt=""):
        asked.append(prompt)
        if len(asked) > 1:
            return ok({"verdict": "verified"})
        findings.write_findings_json(sup.run.findings_json_file, [{
            "severity": "blocking", "curable": True,
            "clause": "requirement A", "evidence": "A is not done",
            "cured_when": "A works"}])
        return ok({"verdict": "rejected", "reason": "A is missing",
                   "findings_path": "review-findings.md"})
    return review


def test_a_run_with_three_approaches_archives_none_in_weeks_without_an_answer(
        tmp_path, monkeypatch, capsys):
    run = ParkedRun(
        tmp_path, monkeypatch, capsys, [task("001"), *split_plan()],
        {"worker": [Worker()], "review": [rejects_once()],
         "planning": [reply(verdict="no_verdict")]},
        max_approaches=3, cure_pass_ceiling=0, input_timeout_min=1,
        operator_input_needed_pause=False,
        spend_caps={"per_approach": {"total": {"usd": 1.0, "source": "flag"}}})
    job_yaml = run.ctl.registry / "configs" / run.id / "job.yaml"
    # the job as `ralphctl` recorded it; `budget` refuses a cap on a model
    # without a price
    _write_job_yaml(job_yaml, {
        "run_id": run.id, "iterations": 30, "max_approaches": 3,
        "spend_caps": run.cfg["spend_caps"], "model": "prov/model",
        "pricing": {"models": {"prov/*": {"input": 1.0, "output": 2.0}}}})

    def nothing_was_archived() -> None:
        assert not any((run.root / "approaches").glob("*"))
        assert "planning" not in run.hats.phases_seen
        assert run.sup.run.read_status()["approach"] == 1

    def wait_a_week() -> dict:
        """At the park the run is on: a week of reminders and nothing else."""
        run.restart()
        seen = leave_for_a_week(run.sup)
        status = run.sup.run.read_status()
        assert status["state"] == "awaiting_input"
        assert status["inputQuestion"] == seen["status"]["inputQuestion"]
        assert seen["reminders"] == reminders_due(1, T0 + WEEK)
        nothing_was_archived()
        return status["inputQuestion"]

    def answer_and_go_on() -> str | None:
        run.restart()
        return run.drive(lambda status: run.cli("answer", run.id))

    # row 7: three iterations without progress
    assert run.drive() is None
    stalled = wait_a_week()
    assert (stalled["deadEndKind"], "splitChild" in stalled) == ("stagnation",
                                                                 False)
    # row 8: a part of a split task spent its own progress budget
    assert answer_and_go_on() is None
    assert wait_a_week()["splitChild"]["id"] == "002-a"
    # row 11: review rejected and no cure round is left
    assert answer_and_go_on() is None
    assert wait_a_week()["trigger"] == "cure_rounds_spent"

    # row 18: the cure round spends the approach's cap, with two approaches left
    assert answer_and_go_on() == "exhausted"
    status = run.sup.run.read_status()
    assert status["exhaustedBudget"] == "spend:total:approach"
    assert run.wakes()[-1] == ("run_ended", "exhausted")
    nothing_was_archived()

    run.restart()
    run.sup._now_epoch = lambda: FAKE_NOW + WEEK
    assert run.drive() == "exhausted"
    nothing_was_archived()

    run.cli("budget", run.id, "--spend-approach", "total=+10")
    run.cli("resume", run.id)
    resumed = JobConfig.load(job_yaml)
    assert resumed.max_approaches == 3
    run.cfg["spend_caps"] = resumed.spend_caps
    run.restart()
    assert run.drive() == "succeeded"
    nothing_was_archived()
    assert set(run.statuses().values()) == {"completed", "superseded"}


def test_a_job_has_one_approach_unless_it_says_otherwise(
        tmp_path, ctl):  # noqa: F811
    assert JobConfig().max_approaches == 1
    job = tmp_path / "job.yaml"
    job.write_text("run_id: r\n")
    assert JobConfig.load(job).max_approaches == 1
    job.write_text("run_id: r\nmax_approaches: 3\n")
    assert JobConfig.load(job).max_approaches == 3

    for run_id, flags, approaches in (("unsaid", (), 1),
                                      ("said", ("--max-approaches", "3"), 3)):
        done = ctl.run("start", "--prd", str(ctl.prd), "--llm", "none",
                       "--run-id", run_id, *flags)
        assert done.returncode == 0, done.stderr
        written = ctl.registry / "configs" / run_id / "job.yaml"
        assert yaml.safe_load(written.read_text())["max_approaches"] == approaches
