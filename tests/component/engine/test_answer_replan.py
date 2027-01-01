"""PRD v0.46 R5.1: `ralphctl answer RUN --replan` archives the approach and plans
the next one on the same workspace tree, at the dead ends and at the findings
parks. The question and the reply name the findings that this closes. The engine
records the decision before it archives anything; after a restart it finishes a
recorded one, and without a record it archives nothing.

Every node runs the whole job in this process (`tests/parklib.py`): the real
loop with scripted hats, the real API, the real `ralphctl`. The death of the
engine at each single write is in `test_answers_survive_a_death.py`.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

import pytest

from ralphd.engine import findings
from ralphd.engine.state import atomic_write_json
from tests.component.engine.test_dead_end_parks import faulty_plan, spent
from tests.component.engine.test_stagnation_parks import Claims, split_plan
from tests.covers import covers
from tests.event_wait import scaled
from tests.parklib import (LeftParked, ParkedRun, commands_of,
                           completing_worker, ok, reply, task)

pytestmark = covers("SPEC §4.6", reference=True)

REPLAN = "ralphctl answer parked-run --replan"
FINDING = {"severity": "blocking", "curable": True, "clause": "requirement A",
           "evidence": "A does not work", "cured_when": "A works"}
SPELLINGS = {"--replan": ("--replan",), "--cure-rounds 0": ("--cure-rounds", "0")}


class Replanned:
    """A run that parks, and whose planner, asked again, delivers one task."""

    def __init__(self, tmp_path, monkeypatch, capsys, tasks, script=None, **cfg):
        self.plans: list[str] = []
        self.run = ParkedRun(
            tmp_path, monkeypatch, capsys, tasks,
            {"planning": [self.plan], **(script or {})},
            **{"max_approaches": 1, **cfg})
        self.sup.run.update_status(approach=1)
        self.tree = self.sup.workspace / "made-by-approach-1.txt"
        self.tree.write_text("kept\n")

    @property
    def sup(self):
        return self.run.sup

    def plan(self, sup, prompt=""):
        self.plans.append(prompt)
        atomic_write_json(sup.run.root / "plan-proposal.json", {
            "version": 1, "tasks": [
                {"id": "201", "title": "task 201", "dependsOn": [],
                 "successCriteria": "task 201 works"}]})
        return ok({"proposal_path": "plan-proposal.json", "summary": "planned"})

    def archived(self) -> list[str]:
        return sorted(p.name for p in (self.run.root / "approaches").glob("*"))

    def on_approach_two(self, old_tasks: list[str]) -> None:
        """The next approach was planned once, over the tree as it was."""
        assert self.archived() == ["01"]
        kept = json.loads(
            (self.run.root / "approaches/01/tasks.json").read_text())
        assert [t["id"] for t in kept["tasks"]] == old_tasks
        assert len(self.plans) == 1
        assert self.sup.run.read_status()["approach"] == 2
        assert set(self.run.statuses()) == {"201"}
        assert self.tree.read_text() == "kept\n"
        assert "answered" not in self.sup.run.read_answers()


@pytest.fixture
def replanned(tmp_path, monkeypatch, capsys):
    def make(tasks, script=None, **cfg):
        return Replanned(tmp_path, monkeypatch, capsys, tasks, script, **cfg)
    return make


def rejecting(judge: str, *found: dict, **reply):
    """`judge` rejects its first work with these findings, and passes the
    next approach's."""
    asked: list[str] = []

    def hat(sup, prompt=""):
        asked.append(prompt)
        if len(asked) > 1:
            return ok({"verdict": "verified"})
        out = (sup.run.findings_json_file if judge == "review"
               else sup.run.verdict_gate_findings_json_file)
        findings.write_findings_json(out, list(found))
        return ok({"verdict": "rejected", "reason": "A is missing",
                   "findings_path": out.name.replace(".json", ".md"), **reply})
    return hat


def at_row_3(replanned, **cfg):
    return replanned([spent("001"), task("002", "pending", "001")],
                     vigilant=False, **cfg), ["001", "002"], None


def at_row_4(replanned, **cfg):
    return replanned([task("001", "skipped"), task("002", "pending", "001")],
                     **cfg), ["001", "002"], None


def at_row_6(replanned, **cfg):
    job = replanned(faulty_plan("cycle"), **cfg)
    job.sup.run.update_status(graphFaultApproaches=[1])
    return job, ["001", "002"], None


def at_row_7(replanned, **cfg):
    return replanned([task("001"), task("002", "pending", "001")], {
        "worker": [*[reply(verdict="no_verdict")] * 3, completing_worker]},
        **cfg), ["001", "002"], None


def at_row_8(replanned, **cfg):
    return replanned(split_plan(), {"worker": [Claims(3)]}, **cfg), [
        "002", "002-a", "003"], None


def judged_by(judge: str = "review", finding: dict = FINDING, reply=None,
              **setting):
    def park(replanned, **cfg):
        job = replanned([task("001")],
                        {judge: [rejecting(judge, finding, **(reply or {}))]},
                        **{"cure_pass_ceiling": 0, **setting, **cfg})
        return job, ["001"], "F1 (requirement A)"
    return park


# row of the PRD's table, and the question's trigger there
PARKS = {
    "3": at_row_3, "4": at_row_4, "6": at_row_6, "7": at_row_7,
    "8": at_row_8,
    "11 cure_rounds_spent": judged_by(),
    "11 cure_rounds_spent of the peer gate": judged_by(
        "verdict_gate", peer_verdict_gate=True),
    "11 incurable": judged_by(finding={**FINDING, "curable": False},
                              cure_pass_ceiling=3),
    "11 reviewer_escalation": judged_by(reply={"raise_operator_gate": True},
                                        cure_pass_ceiling=3),
    "12 last_cure_pass": judged_by(cure_pass_ceiling=1,
                                   confirm_last_cure_pass=True)}


@pytest.mark.parametrize("spelling", sorted(SPELLINGS))
@pytest.mark.parametrize("row", sorted(PARKS))
def test_a_replan_archives_the_approach_and_plans_the_next(
        replanned, row, spelling):
    job, old_tasks, finding = PARKS[row](replanned)
    run, said = job.run, []

    def supervisor(status):
        question = status["inputQuestion"]
        if finding:
            assert row.split()[1] == question["trigger"]
        *_, replan = question["commands"]
        assert replan["command"] == REPLAN
        printed = run.cli("status", run.id)
        assert f"answer:  {REPLAN}\n" in printed and replan["effect"] in printed
        said.append(replan["effect"])
        said.append(run.cli("answer", run.id, *SPELLINGS[spelling]))

    assert run.drive(supervisor) == "succeeded"

    effect, reply = said
    closes = (f"closes the open findings {finding}" if finding
              else "closes no finding, for none is open")
    assert "archive approach 1 and plan approach 2" in effect
    assert closes in effect and closes in reply
    assert "approach 1 is archived and approach 2 is planned" in reply
    assert "it grants 1 more approach" in reply
    assert len(run.parks) == 1
    job.on_approach_two(old_tasks)
    assert job.sup.cfg.max_approaches == 2
    [answered] = run.events("input.answered")
    assert answered["outcome"] == "next_approach"
    assert [f["id"] for f in answered["closedFindings"]] == (
        ["F1"] if finding else [])
    if finding:
        assert "requirement A" in job.sup.run.composite_prd_file.read_text()


@pytest.mark.parametrize("row", ["4", "11 incurable"])
@pytest.mark.parametrize("had,argv,granted,has", [
    (3, ("--replan",), 0, 3), (1, ("--replan", "--approaches", "+2"), 2, 3),
    (3, ("--replan", "--approaches", "+1"), 1, 4),
    (1, ("--cure-rounds", "0", "--approaches", "+1"), 1, 2)])
def test_what_a_replan_grants(replanned, row, had, argv, granted, has):
    job, old_tasks, _ = PARKS[row](replanned, max_approaches=had)
    said = []

    assert job.run.drive(lambda status: said.append(
        job.run.cli("answer", job.run.id, *argv))) == "succeeded"

    job.on_approach_two(old_tasks)
    assert job.sup.cfg.max_approaches == has
    assert job.sup.run.read_status()["maxApproaches"] == has
    grants = f"it grants {granted} more approach{'es' * (granted > 1)}"
    assert (grants in said[0]) if granted else ("grants" not in said[0])


def post(run, body: dict) -> tuple[int, dict]:
    """`POST /answer` as the hub and any other client send it."""
    url = json.loads((run.root / "host.json").read_text())["apiUrl"]
    request = urllib.request.Request(
        f"{url}/answer", json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=scaled(10)) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as refused:
        return refused.code, json.load(refused)


@pytest.mark.parametrize("row", ["3", "6", "11 incurable"])
def test_the_same_field_of_the_answer_api_replans(replanned, row):
    job, old_tasks, finding = PARKS[row](replanned)
    said = []

    assert job.run.drive(lambda status: said.append(
        post(job.run, {"replan": True}))) == "succeeded"

    job.on_approach_two(old_tasks)
    [(status, record)] = said
    assert (status, record["outcome"], record["approachesGranted"]) == (
        200, "next_approach", 1)
    assert [f["clause"] for f in record["closedFindings"]] == (
        ["requirement A"] if finding else [])


def snapshot(run) -> dict:
    """Everything a refused answer could have written."""
    return {
        "files": {p.relative_to(run.root).as_posix(): p.read_text()
                  for d in ("waivers", "rulings", "approaches")
                  for p in sorted((run.root / d).rglob("*")) if p.is_file()},
        "status": (run.root / "status.json").read_text(),
        "events": (run.root / "events.jsonl").read_text(),
        "answers": run.sup.run.read_answers(),
        "approaches": run.sup.cfg.max_approaches}


CONFLICTS = {
    "--waive": (("--waive", "F1"), {"waive": ["F1"]}),
    "--accept": (("--accept", "F1"), {"accept": ["F1"]}),
    "--cure-rounds 1": (("--cure-rounds", "1"), {"cureRounds": 1})}


@pytest.mark.parametrize("option", sorted(CONFLICTS))
@pytest.mark.parametrize("row", ["4", "11 cure_rounds_spent",
                                 "12 last_cure_pass"])
def test_a_replan_beside_another_choice_is_refused_with_nothing_written(
        replanned, row, option):
    job, old_tasks, _ = PARKS[row](replanned)
    run, (argv, body) = job.run, CONFLICTS[option]
    note = run.root.parent / "note.md"
    note.write_text("do it\n")

    def supervisor(status):
        before = snapshot(run)
        refused = run.ctl.run("answer", run.id, "--replan", *argv,
                              "--note-file", str(note))
        assert refused.returncode == 1
        assert "--replan archives this approach" in refused.stderr
        assert post(run, {"replan": True, "note": "do it", **body})[0] == 422
        assert post(run, {"replan": "yes"})[0] == 422
        assert snapshot(run) == before
        run.run_printed(REPLAN)

    assert run.drive(supervisor) == "succeeded"
    job.on_approach_two(old_tasks)


def test_what_a_dead_end_still_refuses(replanned):
    job, *_ = at_row_4(replanned)
    run = job.run

    def supervisor(status):
        before = snapshot(run)
        for argv in (("--approaches", "+1"), ("--cure-rounds", "1"),
                     ("--cure-rounds", "0", "--accept", "F1"),
                     ("--replan", "--secret-handled")):
            refused = run.ctl.run("answer", run.id, *argv)
            assert refused.returncode == 5, argv
            assert f"`{REPLAN}`" in refused.stderr
        assert post(run, {"replan": False, "cureRounds": 1})[0] == 409
        assert snapshot(run) == before
        run.run_printed(REPLAN)

    assert run.drive(supervisor) == "succeeded"


@pytest.mark.parametrize("kind", ["petition_hold", "secret",
                                  "verified_unchanged"])
def test_a_park_of_another_kind_takes_no_replan(replanned, kind):
    job = replanned([task("001")])
    job.sup.run.update_status(
        state="awaiting_input", approach=1, inputQuestion={
            "kind": kind, "questionId": "asked", "approach": 1,
            "judge": "review", "heldTasks": []})
    job.run.restart()
    refused = []

    def supervisor(status):
        refused.append(job.run.ctl.run("answer", job.run.id, "--replan"))
        raise LeftParked

    assert job.run.drive(supervisor) is None
    assert refused[0].returncode == 5
    assert "answered" not in job.sup.run.read_answers()
    assert job.archived() == []


@pytest.mark.parametrize("argv", [("--replan",), ("--cure-rounds", "0"),
                                  ("--approaches", "+1")])
def test_a_rejection_that_names_no_finding_is_replanned_not_verified(
        replanned, argv):
    job = replanned([task("001")], {"review": [rejecting("review", FINDING)]},
                    cure_pass_ceiling=0)
    assert job.run.drive() is None
    status = job.sup.run.read_status()
    status["inputQuestion"]["findings"] = []
    atomic_write_json(job.run.root / "status.json", status)
    job.run.restart()
    said = []

    assert job.run.drive(lambda _: said.append(
        job.run.cli("answer", job.run.id, *argv))) == "succeeded"

    job.on_approach_two(["001"])
    assert "closes no finding, for none is open" in said[0]


@pytest.mark.parametrize("cured", [False, True])
def test_a_dead_end_names_the_finding_whose_cure_is_not_done(replanned, cured):
    """A cure used up its attempts; the finding of the other cure of that pass
    is open too until its cure is done."""
    other = {**FINDING, "clause": "requirement\nB"}
    job = replanned([task("001")],
                    {"review": [rejecting("review", FINDING, other)]},
                    cure_pass_ceiling=1, vigilant=True)
    run = job.run

    def verify(sup, prompt=""):
        tid = next(t["id"] for t in sup.run.read_tasks()["tasks"]
                   if t["status"] == "awaiting-validation")
        return ok({"task_id": tid, "reason": "still broken", "verdict":
                   "rejected" if tid == "cure-01-01" else "verified"})

    def worker(sup, prompt=""):
        doc = sup.run.read_tasks()
        for t in doc["tasks"] * cured:
            if t["id"] == "cure-01-02":
                t["status"] = "validated"
                sup.run.write_tasks(doc)
        return completing_worker(sup, prompt)

    run.hats.handlers.update(verify=[verify], worker=[worker])
    said = []

    def supervisor(status):
        question = status["inputQuestion"]
        assert question["deadEndKind"] == "validation_exhausted"
        said.append(question["commands"][-1]["effect"])
        said.append(question["text"])
        said.append(run.run_printed(commands_of(question)[-1]))

    assert run.drive(supervisor) == "succeeded"

    named = "cure-01-01 (requirement A)" + (
        "" if cured else ", cure-01-02 (requirement B)")
    for text in said:
        assert f"closes the open findings {named}" in text
        assert ("requirement B" in text) is not cured
    job.on_approach_two(["001", "cure-01-01", "cure-01-02"])


def test_a_waived_finding_is_not_open(replanned):
    other = {**FINDING, "clause": "requirement B", "curable": False}
    job = replanned([task("001")],
                    {"review": [rejecting("review", FINDING, other)]},
                    cure_pass_ceiling=0)
    said = []

    assert job.run.drive(lambda status: said.append(job.run.cli(
        "answer", job.run.id, "--waive", "F1", "--cure-rounds", "0"))) == (
        "succeeded")

    assert "closes the open findings F2 (requirement B)" in said[0]
    assert "waived F1" in said[0]
    [waiver] = job.sup.run.waiver_entries()
    assert waiver["clause"] == "requirement A"
    job.on_approach_two(["001"])


def dies_at(job, step: str) -> None:
    def dies(*args, **kwargs):
        raise LeftParked

    setattr(job.sup, step, dies)


@pytest.mark.parametrize("row", ["3", "4", "6", "11 incurable"])
def test_the_decision_is_on_record_before_the_archive_begins(replanned, row):
    """The engine dies as it starts to archive, then halfway through it, then
    before the next approach: each restart goes on, and nobody is asked again."""
    job, old_tasks, _ = PARKS[row](replanned)
    run = job.run
    dies_at(job, "_archive_approach")
    assert run.drive(lambda status: run.run_printed(REPLAN)) is None
    entry = job.sup.run.read_answers()["answered"]
    assert entry["answer"]["outcome"] == "next_approach"
    assert job.archived() == [] and job.plans == []

    for step in ("_archive_findings_json", "_write_composite_prd",
                 "_step_replan", "_step_planning"):
        run.restart()
        dies_at(job, step)
        assert run.drive() is None
        assert job.sup.run.read_answers()["answered"] == entry
        assert job.archived() == ["01"]

    run.restart()
    assert run.drive() == "succeeded"

    assert len(run.parks) == 1
    assert len(run.events("input.parked")) == 1
    assert len(run.events("input.answered")) == 1
    assert job.sup.run.read_status()["maxApproaches"] == 2
    job.on_approach_two(old_tasks)


@pytest.mark.parametrize("row", ["4", "11 incurable"])
def test_a_restart_without_a_recorded_decision_archives_nothing(
        replanned, row):
    """The engine accepted the replan and died in the archive, and the record
    of the answer is gone: the directory it left says nothing."""
    job, old_tasks, _ = PARKS[row](replanned)
    run = job.run
    dies_at(job, "_write_composite_prd")
    assert run.drive(lambda status: run.run_printed(REPLAN)) is None
    assert job.archived() == ["01"]
    job.sup.run.update_answers(answered=None)
    before = {p: p.stat().st_mtime_ns
              for p in (run.root / "approaches").rglob("*")}

    run.restart()
    dies_at(job, "_archive_approach")
    ended = run.drive()

    # the dead end is asked about again; the judge, asked again, passes
    assert ended == (None if row == "4" else "succeeded")
    assert job.sup.run.read_status()["approach"] == 1
    assert list(run.statuses()) == old_tasks and job.plans == []
    assert {p: p.stat().st_mtime_ns
            for p in (run.root / "approaches").rglob("*")} == before
    if row == "4":
        run.restart()
        assert run.drive(lambda status: run.run_printed(REPLAN)) == "succeeded"
        job.on_approach_two(old_tasks)


def test_a_replan_that_the_budget_cuts_off_is_made_by_the_resumed_run(
        replanned):
    job, old_tasks, _ = at_row_4(replanned)
    run = job.run

    def supervisor(status):
        job.sup.cfg.iterations = job.sup.iterations_used
        run.run_printed(REPLAN)

    assert run.drive(supervisor) == "exhausted"
    assert job.plans == []
    assert "answered" in job.sup.run.read_answers()

    run.restart()
    assert run.drive() == "succeeded"

    assert len(run.events("input.parked")) == 1
    job.on_approach_two(old_tasks)


def test_a_reopen_recorded_later_does_not_take_the_replan_back(
        replanned, tmp_path):
    """The engine died between the accepted replan and the release; a task the
    question named is reopened before the restart."""
    job, old_tasks, _ = at_row_3(replanned)
    run = job.run

    def supervisor(status):
        job.sup.resume = lambda: None
        run.run_printed(REPLAN)
        raise LeftParked

    assert run.drive(supervisor) is None
    criteria = tmp_path / "criteria.md"
    criteria.write_text("task 001 works on the restated input")
    run.ctl.run("amend", run.id, "001", "--reopen", "--file", str(criteria))

    run.restart()
    assert run.drive() == "succeeded"

    assert len(run.events("input.answered")) == 1
    job.on_approach_two(old_tasks)
