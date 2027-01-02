"""PRD v0.46 R2.1 to R2.3: a worker's petition parks its own task, gets an id and
a record in the task record, and wakes the supervisor once while the run goes on.

`tests/fixtures/compat_045/open_petitions` is a run as the 0.45 engine left it by
dying: a petition filed for task 002, whose attempts were spent, then one that
the worker of task 001 declared.
"""

from __future__ import annotations

import contextlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from ralphd.cli.callbacks_reader import Position, read_run
from ralphd.cli.callbacks_store import Run
from ralphd.engine import petitions, plan_ingestion
from tests.covers import covers
from tests.parklib import ParkedRun, completing_worker, ok, reply, task

pytestmark = covers("SPEC §4.3")

FIXTURE = Path(__file__).parents[2] / "fixtures" / "compat_045" / "open_petitions"

CLAUSE = {"obligation": "task 001: it works offline", "type": "environmental",
          "evidence": "no network is allowed"}
UNSATISFIABLE = {"verdict": "unsatisfiable", "task_id": "001",
                 "reason": "the two halves of the criterion contradict"}


class Died(SystemExit):
    """The engine's process is gone. The loop contains any other exception that
    a hat raises, as one failed iteration."""


@pytest.fixture
def run_of(tmp_path, monkeypatch, capsys):
    def make(*tasks, script=None, where=".", **cfg) -> ParkedRun:
        (tmp_path / where).mkdir(exist_ok=True)
        return ParkedRun(tmp_path / where, monkeypatch, capsys,
                         list(tasks) or [task("001"), task("002"), task("003")],
                         script, **cfg)
    return make


def petitioning(report, tid="001", then=completing_worker):
    """A worker that answers `report` about task `tid` and does the others."""
    def worker(sup, prompt=""):
        doing = [t["id"] for t in sup.run.read_tasks()["tasks"]
                 if t["status"] == "in-progress"]
        return ok(report) if doing == [tid] else then(sup, prompt)
    return worker


def records(run: ParkedRun) -> list[dict]:
    return run.sup.run.read_tasks().get("petitions") or []


def petition_wakes(run: ParkedRun) -> list[str | None]:
    """The tasks of the calls with the reason `petition`."""
    reading = read_run(Run.at(run.ctl.registry, run.id), Position(),
                       launches=[{"id": "launch-1", "offset": 0}])
    return [w.task for w in reading.events
            if (w.type, w.reason) == ("input_needed", "petition")]


def until_done(*wanted):
    """A worker step that leaves the run once the `wanted` tasks are done."""
    def worker(sup, prompt=""):
        done = {t["id"] for t in sup.run.read_tasks()["tasks"]
                if t["status"] in ("completed", "validated")}
        if set(wanted) <= done:
            raise Died
        return completing_worker(sup, prompt)
    return worker


def left(run: ParkedRun) -> None:
    """Drive the engine until it parks or the script has it die."""
    with contextlib.suppress(Died):
        assert run.drive() is None


# -- what one report does -----------------------------------------------------

SPLIT = [{"id": "001a", "title": "half", "successCriteria": "half of it works"}]
REPORTS = {
    "no verdict": {"verdict": "no_verdict", "petition": CLAUSE},
    "complete": {"verdict": "complete", "task_id": "001", "petition": CLAUSE},
    "a split": {"verdict": "no_verdict", "petition": CLAUSE,
                "proposed_tasks": SPLIT},
    "a deferral": {"verdict": "deferred", "until": "2999-01-01T00:00:00Z",
                   "reason": "wait", "petition": CLAUSE},
    "a deferral behind a split": {
        "verdict": "deferred", "untilTasks": ["001a"], "reason": "wait",
        "proposed_tasks": SPLIT, "petition": CLAUSE},
    "progress": {"verdict": "no_verdict", "petition": CLAUSE, "progress": {
        "summary": "half", "evidence": [{"kind": "file", "ref": "x"}]}},
    "unsatisfiable": UNSATISFIABLE,
    "unsatisfiable with a split": {**UNSATISFIABLE, "proposed_tasks": SPLIT},
}


@pytest.mark.parametrize("vigilant", [False, True])
@pytest.mark.parametrize("report", REPORTS.values(), ids=REPORTS)
def test_a_petition_parks_its_task_and_wins_over_the_rest(
        run_of, report, vigilant):
    run = run_of(task("001"), task("002", "pending", "001"), vigilant=vigilant,
                 script={"worker": [petitioning(report)], "review": [_dies]})
    left(run)

    plan = {t["id"]: t for t in run.sup.run.read_tasks()["tasks"]}
    assert set(plan) == {"001", "002"}
    assert plan["001"]["status"] == "petitioned"
    assert plan["002"]["status"] == "pending"
    assert not {"deferredUntil", "deferredReason"} & set(plan["001"])
    whole = report["verdict"] == "unsatisfiable"
    [record] = records(run)
    assert record.pop("filedAt")
    assert record == {
        "id": "P1", "approach": 1, "task": "001", "state": "open",
        "obligation": "Task 001: task 001" if whole else CLAUSE["obligation"],
        "type": "unsatisfiable" if whole else "environmental",
        "evidence": UNSATISFIABLE["reason"] if whole else CLAUSE["evidence"]}
    [filed] = run.events("petition.filed")
    assert {k: filed[k] for k in (
        "petitionId", "taskId", "obligation", "petitionType")} == {
        "petitionId": "P1", "taskId": "001",
        "obligation": record["obligation"], "petitionType": record["type"]}
    moves = [(e["oldStatus"], e["newStatus"]) for e in run.events("task")
             if e["taskId"] == "001"]
    assert moves == [("pending", "in-progress"), ("in-progress", "petitioned")]


def _dies(*_, **__):
    raise Died


def test_an_unsatisfiable_report_keeps_what_its_petition_field_says(run_of):
    run = run_of(script={"worker": [
        petitioning({**UNSATISFIABLE, "petition": CLAUSE}, then=_dies)]})
    left(run)
    [record] = records(run)
    assert (record["obligation"], record["type"]) == (
        "Task 001: task 001", "environmental")
    for said in (UNSATISFIABLE["reason"], *CLAUSE.values()):
        assert said in record["evidence"] + record["type"]


def test_the_commits_of_a_petitioned_task_stay(run_of):
    def git(sup, *args):
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
             *args], cwd=sup.workspace, check=True, capture_output=True,
            text=True).stdout.strip()

    def commits_then_petitions(sup, prompt=""):
        (sup.workspace / "half.txt").write_text("half\n")
        git(sup, "add", "half.txt")
        git(sup, "commit", "-qm", "half of task 001")
        return ok({"verdict": "complete", "task_id": "001", "petition": CLAUSE})

    run = run_of(task("001"), script={"worker": [commits_then_petitions],
                                      "review": [_dies]})
    git(run.sup, "init", "-q")
    git(run.sup, "commit", "-q", "--allow-empty", "-m", "start")
    left(run)
    assert run.statuses() == {"001": "petitioned"}
    assert run.hats.calls["worker"] == 1, "no pass without a task"
    assert git(run.sup, "log", "-1", "--format=%s") == "half of task 001"
    assert git(run.sup, "status", "--porcelain") == ""


SKIPS = {
    "its own task": {**UNSATISFIABLE, "task_status": "skipped"},
    "a failed task": {"verdict": "no_verdict", "petition": CLAUSE,
                      "task_id": "002", "task_status": "skipped"},
}


@pytest.mark.parametrize("report", SKIPS.values(), ids=SKIPS)
def test_a_petition_skips_no_task(run_of, report):
    """What the report says about the edges of other tasks is applied."""
    run = run_of(
        task("001"), task("002", "failed"), task("003"),
        task("004", "pending", "002"),
        script={"worker": [petitioning({
            **report, "justification": "task 003 does it",
            "proposed_task_updates": [{
                "task_id": "004", "dependsOn": ["003"],
                "reason": "task 003 does it"}]}, then=_dies)]})
    run.sup.run.update_answers(exhausted=[[1, "002"]])
    left(run)
    assert run.statuses() == {"001": "petitioned", "002": "failed",
                              "003": "in-progress", "004": "pending"}
    assert [r["task"] for r in records(run)] == ["001"]
    plan = {t["id"]: t for t in run.sup.run.read_tasks()["tasks"]}
    assert plan["004"]["dependsOn"] == ["003"]
    assert "ignored" in next(e["message"] for e in run.events("log")
                             if "task_status" in e["message"])


OTHERS = {
    "unsatisfiable, another task": {**UNSATISFIABLE, "task_id": "002"},
    "unsatisfiable, no such task": {**UNSATISFIABLE, "task_id": "009"},
    "complete, another task": {"verdict": "complete", "task_id": "002",
                               "petition": CLAUSE},
    "an obligation of another task": {
        "verdict": "no_verdict",
        "petition": {**CLAUSE, "obligation": "Task 002: it works"}},
}


@pytest.mark.parametrize("report", OTHERS.values(), ids=OTHERS)
def test_a_petition_about_another_task_is_put_back(run_of, report):
    """The same worker is asked again, and its next reply counts."""
    run = run_of(script={"worker": [petitioning(report), _dies],
                         "review": [_dies]})
    asked = []

    def worker(sup, prompt=""):
        asked.append(prompt)
        if len(asked) == 1:
            return ok(report)
        if len(asked) == 2:
            return ok({"verdict": "no_verdict", "petition": CLAUSE})
        raise Died

    run.hats.handlers["worker"] = [worker]
    left(run)
    assert "its own assigned task only" in asked[1]
    assert run.statuses() == {"001": "petitioned", "002": "in-progress",
                              "003": "pending"}
    assert [r["obligation"] for r in records(run)] == [CLAUSE["obligation"]]


def test_a_petition_that_stays_malformed_completes_nothing(run_of):
    """What the worker says cannot be met is not taken as done beside it."""
    bad = reply(verdict="complete", task_id="001",
                petition={**CLAUSE, "evidence": " "})
    run = run_of(script={"worker": [bad, bad, bad, _dies]})
    left(run)
    assert run.statuses()["001"] == "in-progress"
    assert records(run) == []


def test_a_petition_without_an_assigned_task_is_not_filed(run_of):
    def no_task(sup, prompt=""):
        return ok({"verdict": "plan_complete", "petition": CLAUSE})

    run = run_of(task("001", "completed"), script={
        "worker": [no_task], "review": [_dies]})
    left(run)
    assert records(run) == []
    assert run.statuses() == {"001": "completed"}


LADDERS = {
    "a malformed split": {"verdict": "complete", "task_id": "002"},
    "a malformed deferral": {"verdict": "deferred", "reason": "wait"},
    "malformed progress": {"verdict": "no_verdict",
                           "progress": {"summary": "", "evidence": []}},
    "an unknown verdict": {"verdict": "stuck"},
    "no verdict key": {"status": "stuck"},
}


@pytest.mark.parametrize("second", [
    UNSATISFIABLE, {"verdict": "no_verdict", "petition": CLAUSE}],
    ids=["unsatisfiable", "petition"])
@pytest.mark.parametrize("first", LADDERS.values(), ids=LADDERS)
def test_a_reply_to_any_repair_can_petition(run_of, first, second):
    run = run_of(script={"worker": [reply(**first), reply(**second), _dies]})
    left(run)
    assert run.statuses() == {"001": "petitioned", "002": "in-progress",
                              "003": "pending"}
    assert [r["id"] for r in records(run)] == ["P1"]
    assert petition_wakes(run) == ["001"]


@pytest.mark.parametrize("spent", ["first reply", "reply to the repair"])
def test_a_petition_settles_an_owed_split(run_of, spent):
    """A task whose progress budget is spent owes a split, or a petition."""
    script = [reply(**UNSATISFIABLE), _dies]
    if spent == "reply to the repair":
        script.insert(0, reply(verdict="no_verdict"))
    run = run_of(task("001", "in-progress", estimatedIterations=1),
                 task("002"), script={"worker": script})
    run.sup.run.update_status(**{run.sup.PROGRESS_BUDGET_STATUS_KEY: {
        "taskId": "001", "used": 3, "budget": 3, "grants": 0}})
    left(run)
    assert run.statuses() == {"001": "petitioned", "002": "in-progress"}


# -- one wake, and the run goes on ---------------------------------------------

def test_the_supervisor_is_called_at_once_and_the_other_tasks_finish(run_of):
    seen = []

    def others(sup, prompt=""):
        seen.append(petition_wakes(run))
        return completing_worker(sup, prompt)

    run = run_of(script={
        "worker": [petitioning({"verdict": "no_verdict", "petition": CLAUSE},
                               then=others)],
        "review": [_dies]})
    left(run)
    assert seen == [["001"], ["001"]]
    assert run.statuses() == {
        "001": "petitioned", "002": "completed", "003": "completed"}
    # the second call is the park: nothing but the petition is left
    assert run.wakes() == [("input_needed", "petition"),
                           ("input_needed", "petition_hold")]


@pytest.mark.parametrize("tid", [
    "alpha", "T1", "sweep-task", "api_v2.1", "021ab", "1234567", "x" * 64])
def test_the_call_names_the_task_whatever_id_its_plan_gave_it(run_of, tid):
    petitioner, other = task(tid), task("other")
    plan = {"tasks": [{key: t[key] for key in ("id", "title", "successCriteria")}
                      for t in (petitioner, other)]}
    assert plan_ingestion.validate_proposal_shape(plan) == []
    run = run_of(petitioner, other, script={
        "worker": [_petitions(tid)], "review": [_dies]})
    left(run)
    assert run.statuses() == {tid: "petitioned", "other": "completed"}
    assert petition_wakes(run) == [tid]


# -- ids ------------------------------------------------------------------------

def _petitions(tid):
    return petitioning({"verdict": "no_verdict", "petition": {
        **CLAUSE, "obligation": f"task {tid}: clause"}}, tid)


def test_ids_stand_across_a_restart_and_a_resume_and_are_not_used_again(
        run_of):
    run = run_of(script={"worker": [_petitions("001"), _petitions("002"), _dies],
                         "review": [_dies]})
    left(run)
    filed = records(run)
    assert [(r["id"], r["task"]) for r in filed] == [
        ("P1", "001"), ("P2", "002")]

    run.hats.handlers["worker"] = [_dies]
    run.restart()
    left(run)
    assert records(run) == filed

    # a resume after the run's end, with a later plan that uses an id again
    run.sup.run.update_status(state="exhausted", endedAt="2026-01-01T00:00:00Z")
    run.sup.run.write_tasks({"version": 1, "tasks": [task("001"), task("009")]})
    run.hats.handlers["worker"] = [_petitions("001"), _petitions("009"), _dies]
    run.hats.calls.clear()
    run.restart()
    run.sup.run.update_status(approach=2)
    left(run)
    assert records(run)[:2] == filed
    assert [(r["id"], r["task"]) for r in records(run)[2:]] == [
        ("P3", "001"), ("P4", "009")]
    # the last one left nothing else to do: the park told of it
    assert petition_wakes(run) == ["001", "002", "001"]
    assert run.wakes()[-1] == ("input_needed", "petition_hold")


def _die_before_write(sup, n: int | None) -> list[str]:
    """Have the engine die before its `n`-th write to the run directory.
    Returns the writes it made, an event by its type."""
    made: list[str] = []

    def armed(owner, name):
        real = getattr(owner, name)

        def write(*args, **kwargs):
            if len(made) == n:
                raise Died(name)
            made.append(args[0] if name == "emit" else name)
            return real(*args, **kwargs)
        return write

    for name in ("update_status", "emit", "write_tasks", "update_answers"):
        setattr(sup.run, name, armed(sup.run, name))
    return made


@pytest.mark.parametrize("left_by", ["this engine", "0.45"])
def test_a_petition_has_one_record_and_one_wake_wherever_the_engine_dies(
        run_of, monkeypatch, left_by):
    """The record and the task are one write; what follows it is made good at
    the next start."""
    tasks = {"this engine": ["001"], "0.45": ["002", "001"]}[left_by]
    plan = {**dict.fromkeys(tasks, "petitioned")}
    section = petitions.file_worker_petition

    def engine(where: str, dies_at: int | None) -> tuple[ParkedRun, list[str]]:
        run = run_of(where=where, script={"worker": [petitioning(
            {"verdict": "complete", "task_id": "001", "petition": CLAUSE},
            then=_dies)]})
        if left_by == "0.45":
            shutil.copytree(FIXTURE, run.root, dirs_exist_ok=True)
            run.restart()
        made = _die_before_write(run.sup, dies_at)
        # the petitions file is a write of its own
        monkeypatch.setattr(petitions, "file_worker_petition", lambda *a, **k: (
            _dies() if len(made) == dies_at else section(*a, **k)))
        left(run)
        monkeypatch.setattr(petitions, "file_worker_petition", section)
        return run, made

    def told_once(run: ParkedRun, made: list[str]) -> None:
        assert {t: s for t, s in run.statuses().items() if t in plan} == plan, made
        assert [(r["id"], r["task"]) for r in records(run)] == [
            (f"P{n}", t) for n, t in enumerate(tasks, 1)], made
        assert petition_wakes(run) == tasks, made
        text = (run.root / "petitions.md").read_text()
        assert text.count("## Petition") == len(tasks), made

    run, made = engine("lives", None)
    told_once(run, made)
    told = len(made) - 1 - made[::-1].index(petitions.PETITION_FILED_EVENT)
    filed = made.index("write_tasks")
    for deaths in range(max(0, min(filed, told - 8)), told + 2):
        run, made = engine(str(deaths), deaths)
        assert len(made) == deaths
        run.restart()
        left(run)
        told_once(run, made)


def test_two_tasks_can_petition_about_one_requirement(run_of):
    run = run_of(script={"worker": [
        reply(verdict="no_verdict", petition={**CLAUSE, "obligation": "R2.4"}),
        reply(verdict="no_verdict", petition={**CLAUSE, "obligation": "R2.4"}),
        _dies]})
    left(run)
    assert [(r["id"], r["task"]) for r in records(run)] == [
        ("P1", "001"), ("P2", "002")]
    assert petitions.duplicate_petition_findings(
        run.sup.workspace, run=run.sup.run) == []


# -- a run that 0.45 left ---------------------------------------------------------

def test_open_petitions_of_045_get_ids_in_the_order_of_filing(run_of):
    run = run_of(script={"worker": [until_done("003")], "review": [_dies]},
                 vigilant=False)
    shutil.copytree(FIXTURE, run.root, dirs_exist_ok=True)
    run.restart()
    left(run)
    assert [(r["id"], r["task"], r["state"], r["approach"], r["obligation"],
             r["evidence"]) for r in records(run)] == [
        ("P1", "002", "open", 1, "Task 002: task 002", "criterion 2 is not met"),
        ("P2", "001", "open", 1, CLAUSE["obligation"], CLAUSE["evidence"])]
    assert run.statuses() == {
        "001": "petitioned", "002": "petitioned", "003": "completed"}
    assert petition_wakes(run) == ["002", "001"]

    run.hats.handlers["worker"] = [_dies]
    run.restart()
    left(run)
    assert petition_wakes(run) == ["002", "001"]
    assert [r["id"] for r in records(run)] == ["P1", "P2"]


def test_a_later_approach_of_045_proves_no_filer(run_of):
    """The id in the file can be a task of an earlier plan."""
    run = run_of(script={"worker": [until_done("001", "003")],
                         "review": [_dies]})
    shutil.copytree(FIXTURE, run.root, dirs_exist_ok=True)
    status = json.loads((run.root / "status.json").read_text())
    (run.root / "status.json").write_text(json.dumps({**status, "approach": 2}))
    run.restart()
    left(run)
    assert [(r["id"], r["task"], r["state"]) for r in records(run)] == [
        ("P1", "002", "open"), ("P2", None, "open")]
    assert run.statuses() == {
        "001": "completed", "002": "petitioned", "003": "completed"}


def test_a_petitions_file_in_a_run_of_this_engine_files_nothing(run_of):
    """The job can write that file: a petition comes from a report only."""
    run = run_of(script={"worker": [_dies]})
    run.sup.run.write_tasks({"version": 1, "tasks": [task("001")],
                             "petitions": []})
    shutil.copy(FIXTURE / "petitions.md", run.root / "petitions.md")
    left(run)
    assert records(run) == []
    assert petition_wakes(run) == []
