"""PRD v0.45 E.1: a judge that CONFIRMS a petition about a task's own criteria
and writes no replacement is asked for it once more, before the verdict
settles. The question is advice: a missing or unusable answer leaves the first
verdict as it was.

Every test drives a real `LoopSupervisor` with a scripted judge through both
kinds of review: the final review (`_step_review`) and the episode in the
middle of a run (`_maybe_run_midrun_adjudication_episode`).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from ralphd.engine import petitions
from ralphd.engine.loop import LoopSupervisor, _SpendCapSpent
from ralphd.engine.runner import IterationResult
from ralphd.engine.state import TASK_TERMINAL_STATUSES, atomic_write_json
from tests.conftest import make_supervisor
from tests.event_wait import scaled

KINDS = ("final", "midrun")
AMENDABLE = petitions.CRITERIA_AMENDMENT_TYPES
CLAUSE = "the report must quote its own not-yet-written commit id"
CRITERIA = f"The report is written, and {CLAUSE}."
NEW_CRITERIA = "The report is written and names the commit it was built from."
PRD = "# PRD\n\n## A.1 The report\n\nWrite the report.\n"
QUESTION = "One question before your ruling settles."


def _ok(text: str) -> IterationResult:
    r = IterationResult(exit_code=0)
    r.final_text = text
    r.duration_s = 1.0
    r.usage = {"input": 1, "output": 1, "totalTokens": 2}
    return r


def _answer(*items: dict) -> str:
    return json.dumps({"replacements": list(items)})


USABLE = _answer({"task_id": "1", "replacement_criteria": NEW_CRITERIA})


class _Judge:
    """The scripted judge: one ruling, then `answer` to the question."""

    def __init__(self, entries: list[dict], answer=USABLE):
        self.ruling = _ok("my ruling\n" + json.dumps(
            {"verdict": "rejected", "reason": "not met",
             "petition_adjudications": entries}))
        self.answer = answer
        self.prompts: list[str] = []
        self.kwargs: list[dict] = []
        self.running = False

    def interrupt(self) -> bool:
        return self.running

    @property
    def questions(self) -> list[str]:
        return [p for p in self.prompts if QUESTION in p]

    async def run(self, prompt, transcript, **kw) -> IterationResult:
        self.prompts.append(prompt)
        self.kwargs.append(kw)
        if QUESTION in prompt:
            if isinstance(self.answer, BaseException):
                raise self.answer
            if isinstance(self.answer, IterationResult):
                return self.answer
            return _ok(self.answer)
        return self.ruling


def _setup(tmp_path: Path, judge: _Judge, obligation: str = CRITERIA,
           ptype: str = "self-referential",
           status: str = "awaiting-validation",
           criteria: str = CRITERIA,
           prd: str = PRD) -> LoopSupervisor:
    root = tmp_path / "run"
    root.mkdir(parents=True)
    sup = make_supervisor(
        root, run_id="replacement-criteria", cfg_defaults=False,
        status={"state": "running"},
        prd=prd,
        iterations=10, max_approaches=3, vigilant=True, on_complete="exit",
        infra_retry_backoff_s=[0.0], infra_retry_backoff_max_s=0.0,
        infra_outage_budget_s=1000.0, dead_end_resolutions=0,
        operator_input_needed_pause=False,
        model_overrides={"worker": "prov/worker-model-x",
                         "review": "prov/review-model-y"})
    sup._approach = 1
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": [
        {"id": "1", "title": "write the report", "status": status,
         "successCriteria": criteria, "validationAttempts": 2,
         "dependsOn": [], "tier": "normal",
         "criteriaFingerprint":
             LoopSupervisor._criteria_fingerprint(criteria)}]})
    reports = root / "artifacts" / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    (reports / "v0.16-petitions.md").write_text(
        "# petitions\n\n## Petition: one\n\n"
        f"**Obligation**: {obligation}\n"
        f"**Type**: {ptype}\n"
        "**Evidence**: the clause cannot be met as written\n")
    sup.runner = judge  # type: ignore[assignment]
    return sup


def _confirmed(obligation: str = CRITERIA, **fields) -> dict:
    return {"obligation": obligation, "adjudication": "CONFIRMED", **fields}


def _review(sup: LoopSupervisor, kind: str):
    step = (sup._step_review if kind == "final"
            else sup._maybe_run_midrun_adjudication_episode)

    async def _bounded():
        return await asyncio.wait_for(step(), scaled(10.0))

    return asyncio.run(_bounded())


def _events(sup: LoopSupervisor, *types: str) -> list[dict]:
    lines = (sup.run.root / "events.jsonl").read_text().splitlines()
    events = [json.loads(x) for x in lines if x.strip()]
    return [e for e in events if not types or e.get("type") in types]


def _task(sup: LoopSupervisor) -> dict:
    return sup.run.read_tasks()["tasks"][0]


def _assert_settled(sup: LoopSupervisor, obligation: str) -> None:
    confirmed, tampered = petitions.confirmed_obligations(sup.run)
    assert not tampered
    assert petitions._normalize_obligation(obligation) in confirmed


@pytest.mark.parametrize("obligation", [
    CRITERIA, CLAUSE, f"task 1: {CLAUSE}",
], ids=["whole-text", "clause", "clause-naming-the-task"])
@pytest.mark.parametrize("ptype", AMENDABLE)
@pytest.mark.parametrize("kind", KINDS)
def test_one_question_and_its_answer_is_applied_once(
        tmp_path, kind, ptype, obligation):
    judge = _Judge([_confirmed(obligation)])
    sup = _setup(tmp_path, judge, obligation=obligation, ptype=ptype)
    asked_before_settling = []
    settle = petitions.record_confirmed_adjudications

    def _record(run, adjudications):
        asked_before_settling.append(len(judge.questions))
        settle(run, adjudications)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(petitions, "record_confirmed_adjudications", _record)
        _review(sup, kind)

    assert asked_before_settling == [1]
    assert len(judge.questions) == 1
    question = judge.questions[0]
    for part in (petitions.REPLACEMENT_CRITERIA_RULE, obligation, CRITERIA,
                 ptype, "Write the report."):
        assert part in question
    assert judge.kwargs[-1]["no_tools"] is True

    assert _task(sup)["successCriteria"] == NEW_CRITERIA
    assert _task(sup)["validationAttempts"] == 0
    amended = _events(sup, "task.criteria_amended")
    assert len(amended) == 1
    assert amended[0]["taskId"] == "1"
    assert amended[0]["newCriteria"] == NEW_CRITERIA
    _assert_settled(sup, obligation)


@pytest.mark.parametrize("status", ["pending", "in-progress"])
def test_a_task_that_can_still_be_worked_on_is_asked_about(tmp_path, status):
    judge = _Judge([_confirmed()])
    sup = _setup(tmp_path, judge, status=status)

    _review(sup, "midrun")

    assert len(judge.questions) == 1
    assert _task(sup)["successCriteria"] == NEW_CRITERIA


def _assert_no_question(sup, judge, kind, obligation):
    _review(sup, kind)
    assert judge.prompts, "the review itself did not run"
    assert judge.questions == []
    _assert_settled(sup, obligation)


@pytest.mark.parametrize("ptype", ["environmental", "temporal", "external"])
@pytest.mark.parametrize("kind", KINDS)
def test_no_question_for_a_claim_about_the_world(tmp_path, kind, ptype):
    judge = _Judge([_confirmed()])
    sup = _setup(tmp_path, judge, ptype=ptype)

    _assert_no_question(sup, judge, kind, CRITERIA)


@pytest.mark.parametrize("obligation", [
    "requirement A.1: the report cannot be both short and complete",
    "requirement A.1",
])
@pytest.mark.parametrize("kind", KINDS)
def test_no_question_for_a_petition_about_a_requirement(
        tmp_path, kind, obligation):
    judge = _Judge([_confirmed(obligation)])
    sup = _setup(tmp_path, judge, obligation=obligation,
                 criteria="The report meets requirement A.1 in full.")

    _assert_no_question(sup, judge, kind, obligation)


TITLE = "The report is both short and complete"
TITLED_PRD = (
    f"# v0.16.0: the report\n\n### A.1 {TITLE}\n\n"
    "The report names\n**every** open point of the plan.\n\n"
    "## B The plan\n\nA plan is kept.\n\n"
    "## Definition of Done\n\n1. The report is on file.\n")


@pytest.mark.parametrize("obligation, criteria", [
    (f"requirement A.1: {TITLE}",
     f"The work meets requirement A.1: {TITLE}."),
    (f"A.1 {TITLE}", f"The report is on file (PRD: A.1 {TITLE})."),
    (TITLE, f"The report is on file, see A.1, {TITLE}."),
    (f"{TITLE} (A.1)", f"The report is on file: {TITLE} (A.1)."),
    (f"requirement A.1: {TITLE}", TITLE),
    (f"{TITLE}, as requirement A.1 asks, which nobody can do", TITLE),
    ("PRD requirement A.1, a short report that is complete",
     "Meets PRD requirement A.1, a short report that is complete."),
    ("A.1, a short report that is complete",
     "Meets A.1, a short report that is complete."),
    ("B: the plan that is kept for the report",
     "Serves B: the plan that is kept for the report."),
    ("The report names every open point of the plan",
     "As A.1 asks: the report names every open point of the plan."),
    ("DoD item 1: the finished report is on file",
     "Serves DoD item 1: the finished report is on file."),
], ids=["reference-and-title", "id-and-title", "title", "title-and-id",
        "title-is-the-whole-criteria",
        "whole-criteria-and-an-argument", "reference-and-paraphrase",
        "id-and-paraphrase", "letter-and-paraphrase", "body-text", "definition-of-done"])
@pytest.mark.parametrize("kind", KINDS)
def test_no_question_when_the_criteria_only_quote_the_requirement(
        tmp_path, kind, obligation, criteria):
    judge = _Judge([_confirmed(obligation)])
    sup = _setup(tmp_path, judge, obligation=obligation, criteria=criteria,
                 ptype="contradictory-clauses", prd=TITLED_PRD)

    _assert_no_question(sup, judge, kind, obligation)
    assert _task(sup)["successCriteria"] == criteria
    assert _events(sup, "task.criteria_amended") == []


@pytest.mark.parametrize("obligation, criteria", [
    (f"Requirement A.1 is met, and {CLAUSE}.",
     f"Requirement A.1 is met, and {CLAUSE}."),
    (CLAUSE, f"Requirement A.1, {TITLE}, is met, and {CLAUSE}."),
    (f"{CLAUSE} (A.1)", f"The report is on file, and {CLAUSE} (A.1)."),
    ("v0.16.0 is named in the report beside its own commit id",
     "Done when v0.16.0 is named in the report beside its own commit id."),
    ("requirement a report must meet is that it names its own commit id",
     "Holds requirement a report must meet is that it names its own commit id"),
    (f"task 1: requirement A.1, {TITLE}",
     f"The work meets requirement A.1, {TITLE}."),
], ids=["whole-text-that-opens-with-a-reference", "clause-beside-a-reference",
        "clause-that-ends-with-a-reference", "clause-that-opens-on-a-version",
        "clause-with-the-word-requirement", "clause-naming-the-task"])
def test_criteria_that_mention_a_requirement_are_still_the_tasks_own(
        tmp_path, obligation, criteria):
    judge = _Judge([_confirmed(obligation)])
    sup = _setup(tmp_path, judge, obligation=obligation, criteria=criteria,
                 prd=TITLED_PRD)

    _review(sup, "midrun")

    assert len(judge.questions) == 1
    assert _task(sup)["successCriteria"] == NEW_CRITERIA


QUOTED_TITLE = f"The work meets requirement A.1: {TITLE}."
PRD_SENTENCE = "The report names every open point of the plan"


@pytest.mark.parametrize("obligation, criteria", [
    (CLAUSE, CRITERIA),
    (f"requirement A.1: {CRITERIA} It cannot be done.", CRITERIA),
    (f"requirement A.1: {TITLE}", QUOTED_TITLE),
    (f"Under requirement A.1, {CRITERIA}", CRITERIA),
    (PRD_SENTENCE, f"{PRD_SENTENCE}, as the PRD demands."),
    (f"{PRD_SENTENCE}. A plan is kept.", f"{PRD_SENTENCE}. A plan is kept."),
    ("The PRD is satisfied precisely when the report names each point",
     "Done: the PRD is satisfied precisely when the report names each point."),
    ("The report quotes requirement A.1 verbatim",
     "The report quotes requirement A.1 verbatim, and it is on file."),
    (f"task 1: {CLAUSE}", CRITERIA),
    ("task 1: requirement A.1", CRITERIA),
], ids=["unnamed-clause", "unnamed-more-than-the-criteria",
        "petition-cites-a-requirement", "reference-before-the-criteria",
        "criteria-cite-the-prd", "sentences-of-the-prd",
        "prd-satisfied-precisely-when", "requirement-quoted-verbatim",
        "names-the-task",
        "names-the-task-and-a-requirement"])
@pytest.mark.parametrize("kind", KINDS)
def test_a_replacement_for_a_petition_about_the_task_is_applied(
        tmp_path, kind, obligation, criteria):
    judge = _Judge([_confirmed(obligation, task_id="1",
                               replacement_criteria=NEW_CRITERIA)])
    sup = _setup(tmp_path, judge, obligation=obligation, criteria=criteria,
                 prd=TITLED_PRD)

    _review(sup, kind)

    assert judge.questions == []
    assert _task(sup)["successCriteria"] == NEW_CRITERIA
    assert len(_events(sup, "task.criteria_amended")) == 1
    assert _events(sup, "task.criteria_amendment_refused") == []


@pytest.mark.parametrize("obligation, reason", [
    ("requirement A.1: the report must be printed on paper",
     petitions.NO_TEXT_MATCH),
    (f"requirement A.1: {TITLE}", petitions.NO_TEXT_MATCH),
    (f"requirement A.1: {CLAUSE} and be signed", petitions.NO_TEXT_MATCH),
    (f"task 2: {CRITERIA}", petitions.OTHER_TASK),
    (f"Task 2: {CLAUSE}", petitions.OTHER_TASK),
], ids=["unnamed-no-match", "requirement-no-match", "overlap-only",
        "another-task-with-the-criteria", "another-task-with-a-clause"])
@pytest.mark.parametrize("kind", KINDS)
def test_a_replacement_for_a_petition_about_something_else_is_refused(
        tmp_path, kind, obligation, reason):
    judge = _Judge([_confirmed(obligation, task_id="1",
                               replacement_criteria=NEW_CRITERIA)])
    sup = _setup(tmp_path, judge, obligation=obligation, prd=TITLED_PRD)
    plan = sup.run.read_tasks()
    plan["tasks"].append(dict(plan["tasks"][0], id="2"))
    atomic_write_json(sup.run.tasks_file, plan)

    _review(sup, kind)

    assert judge.questions == []
    assert [t["successCriteria"] for t in sup.run.read_tasks()["tasks"]] == [
        CRITERIA, CRITERIA]
    assert _events(sup, "task.criteria_amended") == []
    refused = _events(sup, "task.criteria_amendment_refused")
    assert [(e["target"], e["reason"]) for e in refused] == [("1", reason)]


SHOWN = "requirement A.1: the report must be printed on paper"


def _file_a_shown_petition(sup: LoopSupervisor) -> None:
    """A second petition, one that a review is shown: it starts the review in
    the middle of a run."""
    reports = sup.run.root / "artifacts" / "reports" / "v0.16-petitions.md"
    reports.write_text(
        reports.read_text() + "\n## Petition: two\n\n"
        f"**Obligation**: {SHOWN}\n**Type**: external\n"
        "**Evidence**: there is no printer\n")


def _plan_ids(sup: LoopSupervisor, *ids: str) -> None:
    """One task per id, all with the criteria of the first."""
    plan = sup.run.read_tasks()
    plan["tasks"] = [dict(plan["tasks"][0], id=task_id) for task_id in ids]
    atomic_write_json(sup.run.tasks_file, plan)


@pytest.mark.parametrize("obligation, ids, asked", [
    (f"task retired: {CRITERIA}", ["1"], False),
    (f"Task Retired: {CLAUSE}", ["1"], False),
    (f"task `old-report`: {CRITERIA}", ["1"], False),
    (f"task retired : {CRITERIA}", ["1"], False),
    (f"**task retired:** {CRITERIA}", ["1"], False),
    (f"`task 2`: {CRITERIA}", ["1", "2"], True),
    (f"task retired: {CRITERIA}", ["1", "retired"], True),
    (f"task retired: {CRITERIA}", ["1", "retired2"], False),
    (f"task old report: {CRITERIA}", ["1", "old report"], False),
], ids=["not-in-the-plan", "not-in-the-plan-with-a-clause", "with-a-hyphen",
        "space-before-the-colon", "bold", "in-backticks", "in-the-plan",
        "a-longer-id-in-the-plan", "an-id-with-a-space"])
@pytest.mark.parametrize("ruled", ["with-a-replacement", "without"])
@pytest.mark.parametrize("kind", KINDS)
def test_a_petition_that_names_another_task_changes_no_criteria(
        tmp_path, kind, ruled, obligation, ids, asked):
    """`task <id>:` names that task whatever the id looks like, also when the
    plan does not hold it. Without a replacement in the ruling the judge is
    `asked` for one when a review was shown the petition (none of the others
    refers to anything in the run); the answer for task 1 is refused."""
    fields = ({"task_id": "1", "replacement_criteria": NEW_CRITERIA}
              if ruled == "with-a-replacement" else {})
    judge = _Judge([_confirmed(obligation, **fields)])
    sup = _setup(tmp_path, judge, obligation=obligation)
    _plan_ids(sup, *ids)
    _file_a_shown_petition(sup)

    _review(sup, kind)

    assert judge.prompts
    assert {t["successCriteria"]
            for t in sup.run.read_tasks()["tasks"]} == {CRITERIA}
    assert len(judge.questions) == (1 if asked and not fields else 0)
    assert _events(sup, "task.criteria_amended") == []
    refused = _events(sup, "task.criteria_amendment_refused")
    assert [(e["target"], e["reason"]) for e in refused] == (
        [("1", petitions.OTHER_TASK)] if fields or asked else [])


ANCHORED = f"Requirement A.1 is met, and {CLAUSE}."


@pytest.mark.parametrize("name", [
    "task retired:", "Task Retired:", "task `old-report`:",
    "task retired :", "**task retired:**",
], ids=["a-word", "a-capital", "in-backticks", "space-before-the-colon",
        "bold"])
@pytest.mark.parametrize("kind", KINDS)
def test_an_absent_task_name_is_asked_about_and_its_answer_refused(
        tmp_path, kind, name):
    """For the question a name the plan does not hold, with no digit in it,
    names no task: the text is matched. The answer is for another task than
    the petition names."""
    obligation = f"{name} {ANCHORED}"
    judge = _Judge([_confirmed(obligation)])
    sup = _setup(tmp_path, judge, obligation=obligation, criteria=ANCHORED)

    _review(sup, kind)

    assert len(judge.questions) == 1
    assert ANCHORED in judge.questions[0]
    assert _task(sup)["successCriteria"] == ANCHORED
    assert _events(sup, "task.criteria_amended") == []
    refused = _events(sup, "task.criteria_amendment_refused")
    assert [(e["target"], e["reason"], e["obligation"]) for e in refused] == [
        ("1", petitions.OTHER_TASK, obligation)]
    assert refused[0]["adjudication"]["replacement_criteria"] == NEW_CRITERIA
    _assert_settled(sup, obligation)


@pytest.mark.parametrize("name, ptype", [
    ("task retired:", "environmental"), ("task 99:", "self-referential"),
], ids=["another-type", "a-name-with-a-digit"])
@pytest.mark.parametrize("kind", KINDS)
def test_no_question_for_an_absent_task_that_is_still_a_name(
        tmp_path, kind, name, ptype):
    obligation = f"{name} {ANCHORED}"
    judge = _Judge([_confirmed(obligation)])
    sup = _setup(tmp_path, judge, obligation=obligation, criteria=ANCHORED,
                 ptype=ptype)

    _assert_no_question(sup, judge, kind, obligation)
    assert _events(sup, "task.criteria_amendment_refused") == []


def _replacement(task_id: "str | None") -> dict:
    return {"task_id": task_id, "replacement_criteria": NEW_CRITERIA}


@pytest.mark.parametrize("obligation, answered, applied, refused", [
    (f"task 1: {CLAUSE}", ["2"], [], [("2", petitions.OTHER_TASK)]),
    (f"task 1: {CLAUSE}", ["2", "1"], ["1"], [("2", petitions.OTHER_TASK)]),
    (f"task 1: {CLAUSE}", ["1", "2"], ["1"], [("2", petitions.OTHER_TASK)]),
    (f"task 1: {CLAUSE}", ["2", "2"], [], [("2", petitions.OTHER_TASK)]),
    (f"task 1: {CLAUSE}", ["9"], [], [("9", petitions.NO_SUCH_TASK)]),
    (f"`task 2`: {CRITERIA}", ["1", "2"], ["2"],
     [("1", petitions.OTHER_TASK)]),
    (CRITERIA, ["2", "1"], ["2"], [("1", petitions.OTHER_TASK)]),
    (f"task 1: {CLAUSE}", [None], [], [(None, petitions.NO_TASK_ID)]),
    (CRITERIA, ["1", " "], ["1"], [(" ", petitions.NO_TASK_ID)]),
], ids=["another-task", "another-task-before-its-own",
        "another-task-after-its-own", "another-task-twice",
        "a-task-the-plan-does-not-hold", "a-marked-name", "unnamed-two-tasks",
        "no-task", "a-blank-task-beside-its-own"])
@pytest.mark.parametrize("kind", KINDS)
def test_an_answer_is_held_to_the_task_the_petition_names(
        tmp_path, kind, obligation, answered, applied, refused):
    judge = _Judge([_confirmed(obligation)],
                   answer=_answer(*map(_replacement, answered)))
    sup = _setup(tmp_path, judge, obligation=obligation)
    _plan_ids(sup, "1", "2")
    _file_a_shown_petition(sup)

    _review(sup, kind)

    assert len(judge.questions) == 1
    assert {t["id"]: t["successCriteria"]
            for t in sup.run.read_tasks()["tasks"]} == {
        i: NEW_CRITERIA if i in applied else CRITERIA for i in ("1", "2")}
    assert [e["taskId"] for e in _events(sup, "task.criteria_amended")
            ] == applied
    assert [(e["target"], e["reason"]) for e in
            _events(sup, "task.criteria_amendment_refused")] == refused


PAIR = ("Publish", "publish")
OTHER = petitions.OTHER_TASK


@pytest.mark.parametrize("obligation, ids, target, applied", [
    (f"task Publish: {ANCHORED}", PAIR, "publish", False),
    (f"task Publish: {ANCHORED}", PAIR[::-1], "publish", False),
    (f"task Publish: {ANCHORED}", PAIR, "Publish", True),
    (f"Task publish: {ANCHORED}", PAIR, "Publish", False),
    (f"Task publish: {ANCHORED}", PAIR, "publish", True),
    (f"TASK PUBLISH: {ANCHORED}", PAIR, "publish", False),
    (f"**Task `Publish`:** {ANCHORED}", PAIR, "publish", False),
    (f"task Publish, {ANCHORED}", PAIR, "publish", False),
    (f"task Publish, {ANCHORED}", PAIR, "Publish", True),
    (f"task Publish: {ANCHORED}", ("publish", "2"), "publish", False),
    (f"task 1A: {ANCHORED}", ("1A", "1a"), "1a", False),
    (f"task Old Report: {ANCHORED}", ("Old Report", "old report"),
     "old report", False),
    (f"task Old Report: {ANCHORED}", ("old report", "2"), "old report",
     False),
    (f"task report:a: {ANCHORED}", ("report:A", "report"), "report", False),
], ids=["another", "another-in-the-other-order", "its-own", "the-other-way",
        "the-other-way-its-own", "neither", "marked", "without-a-colon",
        "without-a-colon-its-own", "not-in-the-plan", "a-digit",
        "a-space", "a-space-not-in-the-plan", "a-colon"])
@pytest.mark.parametrize("asked", [False, True],
                         ids=["in-the-ruling", "in-the-answer"])
@pytest.mark.parametrize("kind", KINDS)
def test_ids_that_differ_in_capitals_alone_are_two_tasks(
        tmp_path, kind, asked, obligation, ids, target, applied):
    judge = _Judge(
        [_confirmed(obligation, **({} if asked else _replacement(target)))],
        answer=_answer(_replacement(target)))
    sup = _setup(tmp_path, judge, obligation=obligation, criteria=ANCHORED)
    _plan_ids(sup, *ids)
    _file_a_shown_petition(sup)

    _review(sup, kind)

    assert len(judge.questions) == asked
    assert {t["id"]: t["successCriteria"]
            for t in sup.run.read_tasks()["tasks"]} == {
        i: NEW_CRITERIA if applied and i == target else ANCHORED for i in ids}
    assert [e["taskId"] for e in _events(sup, "task.criteria_amended")
            ] == [target] * applied
    assert [(e["target"], e["reason"]) for e in
            _events(sup, "task.criteria_amendment_refused")
            ] == [(target, OTHER)] * (not applied)


@pytest.mark.parametrize("asked", [False, True],
                         ids=["in-the-ruling", "in-the-answer"])
@pytest.mark.parametrize("kind", KINDS)
def test_the_filed_petition_says_which_task_is_named(tmp_path, kind, asked):
    """The judge's copy of the obligation has other capitals."""
    judge = _Judge(
        [_confirmed(f"task publish: {ANCHORED}",
                    **({} if asked else _replacement("publish")))],
        answer=_answer(_replacement("publish"), _replacement("Publish")))
    sup = _setup(tmp_path, judge, obligation=f"task Publish: {ANCHORED}",
                 criteria=ANCHORED)
    _plan_ids(sup, *PAIR)

    _review(sup, kind)

    assert {t["id"]: t["successCriteria"]
            for t in sup.run.read_tasks()["tasks"]} == {
        "Publish": NEW_CRITERIA if asked else ANCHORED, "publish": ANCHORED}
    assert [(e["target"], e["reason"]) for e in
            _events(sup, "task.criteria_amendment_refused")
            ] == [("publish", OTHER)]


@pytest.mark.parametrize("asked", [False, True],
                         ids=["in-the-ruling", "in-the-answer"])
@pytest.mark.parametrize("kind", KINDS)
def test_each_of_two_petitions_with_other_capitals_keeps_its_own_task(
        tmp_path, kind, asked):
    judge = _Judge(
        [_confirmed(f"task {i}: {ANCHORED}",
                    **({} if asked else _replacement(i))) for i in PAIR],
        answer=_answer(*map(_replacement, PAIR)))
    sup = _setup(tmp_path, judge, obligation=f"task Publish: {ANCHORED}",
                 criteria=ANCHORED)
    _plan_ids(sup, *PAIR)
    reports = sup.run.root / "artifacts" / "reports" / "v0.16-petitions.md"
    reports.write_text(
        reports.read_text() + "\n## Petition: two\n\n"
        f"**Obligation**: task publish: {ANCHORED}\n"
        "**Type**: self-referential\n**Evidence**: it cannot be met\n")

    _review(sup, kind)

    assert [t["successCriteria"] for t in sup.run.read_tasks()["tasks"]] == [
        NEW_CRITERIA, NEW_CRITERIA]
    assert _events(sup, "task.criteria_amendment_refused") == []


@pytest.mark.parametrize("kind", KINDS)
def test_two_petitions_each_report_the_refusal_of_their_own_answer(
        tmp_path, kind):
    """One question covers both. The answer for task 2 belongs to the petition
    that was asked about task 2, which names a task the plan does not hold."""
    other = "The log is kept beside the report and is signed."
    first, second = CRITERIA, f"task retired: {other}"
    judge = _Judge([_confirmed(first), _confirmed(second)],
                   answer=_answer(_replacement("2"), _replacement("1")))
    sup = _setup(tmp_path, judge, obligation=first)
    _plan_ids(sup, "1", "2")
    plan = sup.run.read_tasks()
    plan["tasks"][1]["successCriteria"] = other
    atomic_write_json(sup.run.tasks_file, plan)
    reports = sup.run.root / "artifacts" / "reports" / "v0.16-petitions.md"
    reports.write_text(
        reports.read_text() + "\n## Petition: two\n\n"
        f"**Obligation**: {second} requirement A.1\n"
        "**Type**: self-referential\n**Evidence**: it cannot be signed\n")
    judge.ruling = _ok(judge.ruling.final_text.replace(
        second, f"{second} requirement A.1"))

    _review(sup, kind)

    assert len(judge.questions) == 1
    assert [t["successCriteria"] for t in sup.run.read_tasks()["tasks"]] == [
        NEW_CRITERIA, other]
    refused = _events(sup, "task.criteria_amendment_refused")
    assert [(e["target"], e["reason"], e["obligation"]) for e in refused] == [
        ("2", petitions.OTHER_TASK, f"{second} requirement A.1")]


ABSENT = f"task sunset-archive: {ANCHORED}"
UNNAMED = f"{ANCHORED} The log is signed."


@pytest.mark.parametrize("entries, answered, applied, refused", [
    ([(ABSENT, "2"), (UNNAMED, "1")], ["2"], [], [("2", ABSENT)]),
    ([(UNNAMED, "1"), (ABSENT, "2")], ["2"], [], [("2", ABSENT)]),
    ([(ABSENT, "2"), (UNNAMED, "1")], ["2", "1"], ["1"], [("2", ABSENT)]),
    ([(ABSENT, None), (UNNAMED, None)], ["1", "2"], ["1"], [("2", ABSENT)]),
    ([(ABSENT, "2"), (UNNAMED, "1")], ["3"], [], [("3", ABSENT)]),
    ([(f"task 1: {ANCHORED}", None), (UNNAMED, "1")], ["2"], [],
     [("2", f"task 1: {ANCHORED}")]),
    ([(UNNAMED, "1")], ["2"], [], [("2", UNNAMED)]),
    ([(UNNAMED, "1")], ["2", "1"], ["1"], [("2", UNNAMED)]),
    ([(UNNAMED, "1"), (ANCHORED, "2")], ["1", "2", "3"], ["1", "2"],
     [("3", UNNAMED)]),
], ids=["an-absent-name-first", "an-absent-name-last",
        "each-answered-for-its-own", "both-asked-about-every-task",
        "a-task-no-petition-was-asked-about", "a-task-of-the-plan-named",
        "unnamed-alone", "unnamed-alone-and-its-own", "two-unnamed"])
@pytest.mark.parametrize("kind", KINDS)
def test_a_batched_answer_reports_every_task_it_does_not_change(
        tmp_path, kind, entries, answered, applied, refused):
    """Every task has the same criteria, so an unnamed petition matches them
    all by its text. Its entry still says which one it was asked about, and
    it never speaks for the answer about another task."""
    judge = _Judge([_confirmed(o, **({"task_id": t} if t else {}))
                    for o, t in entries],
                   answer=_answer(*map(_replacement, answered)))
    sup = _setup(tmp_path, judge, obligation=entries[0][0], criteria=ANCHORED)
    _plan_ids(sup, "1", "2", "3")
    reports = sup.run.root / "artifacts" / "reports" / "v0.16-petitions.md"
    for number, (obligation, _task_id) in enumerate(entries[1:], start=2):
        reports.write_text(
            reports.read_text() + f"\n## Petition: {number}\n\n"
            f"**Obligation**: {obligation}\n**Type**: self-referential\n"
            "**Evidence**: the clause cannot be met as written\n")

    _review(sup, kind)

    assert len(judge.questions) == 1
    for number in range(1, len(entries) + 1):
        assert f"## Petition {number}\n" in judge.questions[0]
    assert {t["id"]: t["successCriteria"]
            for t in sup.run.read_tasks()["tasks"]} == {
        i: NEW_CRITERIA if i in applied else ANCHORED for i in ("1", "2", "3")}
    assert sorted(e["taskId"] for e in _events(sup, "task.criteria_amended")
                  ) == applied
    assert [(e["target"], e["reason"], e["obligation"]) for e in
            _events(sup, "task.criteria_amendment_refused")] == [
        (target, petitions.OTHER_TASK, obligation)
        for target, obligation in refused]


@pytest.mark.parametrize("kind", KINDS)
def test_a_text_for_a_finished_task_is_reported(tmp_path, kind):
    """The question leaves out a task with a terminal status, though the
    petition matches its criteria too."""
    judge = _Judge([_confirmed()], answer=_answer(_replacement("2")))
    sup = _setup(tmp_path, judge)
    _plan_ids(sup, "1", "2")
    plan = sup.run.read_tasks()
    plan["tasks"][1]["status"] = "validated"
    atomic_write_json(sup.run.tasks_file, plan)

    _review(sup, kind)

    assert len(judge.questions) == 1
    assert "### Task `2`" not in judge.questions[0]
    assert [t["successCriteria"] for t in sup.run.read_tasks()["tasks"]] == [
        CRITERIA, CRITERIA]
    assert [(e["target"], e["reason"]) for e in
            _events(sup, "task.criteria_amendment_refused")] == [
        ("2", petitions.OTHER_TASK)]


@pytest.mark.parametrize("obligation, task_id, criteria", [
    (f"task report: {CLAUSE}", "report", CRITERIA),
    ("task Report: requirement A.1", "Report", CRITERIA),
    (f"**Task report:** {CLAUSE}", "report", CRITERIA),
    ("task old report: the second clause", "old report", CRITERIA),
    ("task report:a: the second clause", "report:a", CRITERIA),
    ("Task runner output is kept beside the report", "1",
     "Task runner output is kept beside the report, and it is signed."),
    ("task 1: Task runner: its output is kept", "1",
     "Task runner: its output is kept."),
], ids=["a-word", "a-capital", "bold", "a-space", "a-colon",
        "prose-that-opens-with-the-word", "a-clause-that-opens-like-an-id"])
@pytest.mark.parametrize("kind", KINDS)
def test_a_petition_that_names_its_own_task_by_any_id_is_applied(
        tmp_path, kind, obligation, task_id, criteria):
    judge = _Judge([_confirmed(obligation, task_id=task_id,
                               replacement_criteria=NEW_CRITERIA)])
    sup = _setup(tmp_path, judge, obligation=obligation, criteria=criteria)
    _plan_ids(sup, task_id, "2")
    _file_a_shown_petition(sup)

    _review(sup, kind)

    assert judge.questions == []
    assert [t["successCriteria"] for t in sup.run.read_tasks()["tasks"]] == [
        NEW_CRITERIA, criteria]
    assert len(_events(sup, "task.criteria_amended")) == 1
    assert _events(sup, "task.criteria_amendment_refused") == []


# A named task takes a text for itself alone: an id of the plan before a colon,
# also of several words; one word before a colon; and, without a colon, an id of
# the plan or a word with a digit in it.
@pytest.mark.parametrize("name, target, applied", [
    ("task old report:", "old report", True),
    ("task old report:", "1", False),
    ("**Task `old report`:**", "old report", True),
    ("**Task `old report`:**", "1", False),
    ("task retired:", "1", False),
    ("task 2", "2", True),
    ("task 2", "1", False),
    ("Task `2`,", "1", False),
], ids=["several-words-its-own", "several-words-another",
        "marked-its-own", "marked-another", "an-absent-word",
        "no-colon-its-own", "no-colon-another", "no-colon-marked"])
@pytest.mark.parametrize("asked", [False, True],
                         ids=["in-the-ruling", "in-the-answer"])
@pytest.mark.parametrize("kind", KINDS)
def test_a_named_task_takes_a_replacement_for_itself_alone(
        tmp_path, kind, asked, name, target, applied):
    obligation = f"{name} {ANCHORED}"
    ids = ("1", "2", "old report")
    judge = _Judge(
        [_confirmed(obligation, **({} if asked else _replacement(target)))],
        answer=_answer(_replacement(target)))
    sup = _setup(tmp_path, judge, obligation=obligation, criteria=ANCHORED)
    _plan_ids(sup, *ids)
    _file_a_shown_petition(sup)

    _review(sup, kind)

    assert len(judge.questions) == asked
    assert {t["id"]: t["successCriteria"]
            for t in sup.run.read_tasks()["tasks"]} == {
        i: NEW_CRITERIA if applied and i == target else ANCHORED for i in ids}
    assert [e["taskId"] for e in _events(sup, "task.criteria_amended")
            ] == [target] * applied
    assert [(e["target"], e["reason"]) for e in
            _events(sup, "task.criteria_amendment_refused")
            ] == [(target, OTHER)] * (not applied)


@pytest.mark.parametrize("asked", [False, True],
                         ids=["in-the-ruling", "in-the-answer"])
@pytest.mark.parametrize("kind", KINDS)
def test_an_absent_word_with_a_digit_and_no_colon_is_a_name(
        tmp_path, kind, asked):
    """No question is asked about it, and a ruling's own text is refused."""
    obligation = f"task wave2 {ANCHORED}"
    judge = _Judge(
        [_confirmed(obligation, **({} if asked else _replacement("1")))])
    sup = _setup(tmp_path, judge, obligation=obligation, criteria=ANCHORED)
    _file_a_shown_petition(sup)

    _review(sup, kind)

    assert judge.prompts and judge.questions == []
    assert _task(sup)["successCriteria"] == ANCHORED
    assert [(e["target"], e["reason"]) for e in
            _events(sup, "task.criteria_amendment_refused")
            ] == [("1", OTHER)] * (not asked)


@pytest.mark.parametrize("clause", [
    "Task list is printed in this order: name, then date",
    "TASK output of the last run is kept: it is not replaced",
    "Task list of 2 pages is printed: the second page is signed",
], ids=["a-clause", "capitals", "a-plan-id-among-the-words"])
@pytest.mark.parametrize("asked", [False, True],
                         ids=["in-the-ruling", "in-the-answer"])
@pytest.mark.parametrize("kind", KINDS)
def test_a_clause_that_opens_with_task_and_has_a_later_colon_is_applied(
        tmp_path, kind, asked, clause):
    """Several words before a colon that are no id of the plan name no task:
    the clause is matched by its text."""
    criteria = f"The report is written. {clause}."
    judge = _Judge(
        [_confirmed(clause, **({} if asked else _replacement("1")))])
    sup = _setup(tmp_path, judge, obligation=clause, criteria=criteria)
    _plan_ids(sup, "1", "2")
    plan = sup.run.read_tasks()
    plan["tasks"][1]["successCriteria"] = "The log is signed."
    atomic_write_json(sup.run.tasks_file, plan)
    _file_a_shown_petition(sup)

    _review(sup, kind)

    assert len(judge.questions) == asked
    assert [t["successCriteria"] for t in sup.run.read_tasks()["tasks"]] == [
        NEW_CRITERIA, "The log is signed."]
    assert [e["taskId"] for e in _events(sup, "task.criteria_amended")
            ] == ["1"]
    assert _events(sup, "task.criteria_amendment_refused") == []


@pytest.mark.parametrize("obligation, ptype, reason", [
    (f"{CRITERIA} The id is not known then.", "self-referential", None),
    (f"{CRITERIA} See requirement A.1.", "self-referential", None),
    (f"Nobody can do this: {CRITERIA}", "contradictory-clauses", None),
    ("commit id", "self-referential", None),
    ("The report must be bound", "self-referential", petitions.NO_TEXT_MATCH),
    (f"task 99: {CRITERIA}", "self-referential", petitions.OTHER_TASK),
    (f"{CRITERIA} The disk is full.", "environmental",
     petitions.OTHER_PETITION_TYPE),
], ids=["more-than-the-criteria", "the-same-with-a-reference",
        "words-before-the-criteria", "two-words-of-the-criteria",
        "no-match", "a-task-the-plan-does-not-hold", "another-type"])
@pytest.mark.parametrize("kind", KINDS)
def test_a_filed_petition_counts_without_a_reference_in_its_text(
        tmp_path, kind, obligation, ptype, reason):
    """The review is not shown a petition whose text refers to nothing in this
    run. A ruling on one is still held against the petition that is on file."""
    judge = _Judge([_confirmed(obligation, task_id="1",
                               replacement_criteria=NEW_CRITERIA)])
    sup = _setup(tmp_path, judge, obligation=obligation, ptype=ptype)
    _file_a_shown_petition(sup)

    _review(sup, kind)

    assert len(judge.prompts) == 1
    amended = _events(sup, "task.criteria_amended")
    refused = _events(sup, "task.criteria_amendment_refused")
    if reason is None:
        assert _task(sup)["successCriteria"] == NEW_CRITERIA
        assert [e["taskId"] for e in amended] == ["1"]
        assert refused == []
    else:
        assert _task(sup)["successCriteria"] == CRITERIA
        assert amended == []
        assert [(e["target"], e["reason"]) for e in refused] == [
            ("1", reason)]


@pytest.mark.parametrize("status", TASK_TERMINAL_STATUSES)
@pytest.mark.parametrize("kind", KINDS)
def test_no_question_for_a_task_with_a_terminal_status(tmp_path, kind, status):
    judge = _Judge([_confirmed()])
    sup = _setup(tmp_path, judge, status=status)

    _assert_no_question(sup, judge, kind, CRITERIA)


@pytest.mark.parametrize("kind", KINDS)
def test_no_question_when_the_ruling_came_with_its_replacement(tmp_path, kind):
    judge = _Judge([_confirmed(task_id="1",
                               replacement_criteria=NEW_CRITERIA)])
    sup = _setup(tmp_path, judge)

    _assert_no_question(sup, judge, kind, CRITERIA)
    assert _task(sup)["successCriteria"] == NEW_CRITERIA
    assert len(_events(sup, "task.criteria_amended")) == 1


def _failed_call() -> IterationResult:
    r = _ok("")
    r.exit_code = 1
    r.error_message = "the endpoint refused the call"
    return r


NOT_AN_ANSWER = {
    "missing": "",
    "failed-call": _failed_call(),
    "raised": RuntimeError("the runner broke"),
    "cap-refused": _SpendCapSpent(
        type("Cap", (), {"reason": "spend:review"})(), "exhausted", "review"),
    "prose": "I would rather keep it.",
    "not-an-object": "[1, 2]",
    "another-task": _answer(
        {"task_id": "2", "replacement_criteria": NEW_CRITERIA}),
    "empty-text": _answer({"task_id": "1", "replacement_criteria": "  "}),
    "none-needed": _answer(),
}


@pytest.mark.parametrize("answer", NOT_AN_ANSWER.values(),
                         ids=NOT_AN_ANSWER.keys())
@pytest.mark.parametrize("kind", KINDS)
def test_without_a_usable_answer_the_first_verdict_settles(
        tmp_path, kind, answer):
    judge = _Judge([_confirmed()], answer=answer)
    sup = _setup(tmp_path, judge)

    outcome = _review(sup, kind)

    assert len(judge.prompts) == 2  # the ruling and one question, no re-ask
    assert _task(sup)["successCriteria"] == CRITERIA
    assert _events(sup, "task.criteria_amended") == []
    assert _events(sup, "contract.violation", "contract.agent_fault",
                   "review.contract_fault") == []
    status = sup.run.read_status()
    assert status["state"] == "running"
    assert not status.get("pauseReason")
    _assert_settled(sup, CRITERIA)
    if kind == "final":
        assert outcome[0] == "advance"
