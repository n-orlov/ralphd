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


PARAPHRASE = "the report must recount every unsettled decision"


CATALOG = "a catalog of every open incident"
REVIEWER = "each entry must name its assigned reviewer"


def _quoted(obligation: str) -> str:
    return (f'Include the product obligation "{obligation}" in the report. '
            "Check that the archive holds one copy.")


QUOTING = [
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
    ("requirement A.1", "The report meets requirement A.1 in full."),
    (f"requirement `A.1`: {TITLE}",
     f"The work meets requirement `A.1`: {TITLE}."),
    (f"PRD \u00a7A.1: {TITLE}", f"The work meets PRD \u00a7A.1: {TITLE}."),
    (f"PRD, section A.1: {TITLE}",
     f"The work meets the PRD, section A.1: {TITLE}."),
    *((text, _quoted(text)) for text in (
        f"Under the PRD requirement A.1, {PARAPHRASE}",
        f"{PARAPHRASE}, as requirement A.1 demands",
        f"The PRD demands that {PARAPHRASE}")),
    *((text, text) for text in (
        f"The PRD requires {CATALOG}. {REVIEWER.capitalize()}.",
        f"The report holds {CATALOG}. {REVIEWER.capitalize()}, as "
        "requirement A.1 demands.")),
]
QUOTING_IDS = [
    "reference-and-title", "id-and-title", "title", "title-and-id",
    "title-is-the-whole-criteria",
    "whole-criteria-and-an-argument", "reference-and-paraphrase",
    "id-and-paraphrase", "letter-and-paraphrase", "body-text",
    "definition-of-done", "bare-reference", "id-in-code-marks",
    "section-sign", "section-after-a-comma", "reference-after-an-introduction",
    "reference-after-the-paraphrase", "the-prd-as-a-whole",
    "sentences-after-the-reference", "sentences-before-the-reference"]


@pytest.mark.parametrize("obligation, criteria", QUOTING, ids=QUOTING_IDS)
@pytest.mark.parametrize("kind", KINDS)
def test_no_question_when_the_criteria_only_quote_the_requirement(
        tmp_path, kind, obligation, criteria):
    judge = _Judge([_confirmed(obligation)])
    sup = _setup(tmp_path, judge, obligation=obligation, criteria=criteria,
                 ptype="contradictory-clauses", prd=TITLED_PRD)

    _assert_no_question(sup, judge, kind, obligation)
    assert _task(sup)["successCriteria"] == criteria
    assert _events(sup, "task.criteria_amended") == []


@pytest.mark.parametrize("ptype", AMENDABLE)
@pytest.mark.parametrize("obligation, criteria", QUOTING, ids=QUOTING_IDS)
@pytest.mark.parametrize("kind", KINDS)
def test_a_replacement_for_a_petition_about_the_prd_is_refused(
        tmp_path, kind, obligation, criteria, ptype):
    judge = _Judge([_confirmed(obligation, task_id="1",
                               replacement_criteria=NEW_CRITERIA)])
    sup = _setup(tmp_path, judge, obligation=obligation, criteria=criteria,
                 ptype=ptype, prd=TITLED_PRD)

    _assert_no_question(sup, judge, kind, obligation)
    assert _task(sup)["successCriteria"] == criteria
    assert _task(sup)["validationAttempts"] == 2
    assert _events(sup, "task.criteria_amended") == []
    refused = _events(sup, "task.criteria_amendment_refused")
    assert [(e["target"], e["reason"]) for e in refused] == [
        ("1", petitions.NO_TEXT_MATCH)]


OWN_CLAUSES = [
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
    (f"the tests cover requirement A.1 and {CLAUSE}",
     f"The report is on file, the tests cover requirement A.1 and {CLAUSE}."),
    (f"the PRD is not committed, and {CLAUSE}",
     f"The report is on file, the PRD is not committed, and {CLAUSE}."),
    (f"The report is on file, and {CLAUSE}. This contradicts requirement B.",
     f"The report is on file, and {CLAUSE}."),
]
OWN_CLAUSE_IDS = [
    "whole-text-that-opens-with-a-reference", "clause-beside-a-reference",
    "clause-that-ends-with-a-reference", "clause-that-opens-on-a-version",
    "clause-with-the-word-requirement", "clause-naming-the-task",
    "clause-that-deals-with-a-reference", "clause-on-the-prd-as-a-file",
    "whole-criteria-at-odds-with-a-requirement"]


@pytest.mark.parametrize("obligation, criteria", OWN_CLAUSES,
                         ids=OWN_CLAUSE_IDS)
@pytest.mark.parametrize("kind", KINDS)
def test_a_replacement_for_the_tasks_own_clause_is_applied(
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


@pytest.mark.parametrize("obligation, criteria", OWN_CLAUSES,
                         ids=OWN_CLAUSE_IDS)
def test_criteria_that_mention_a_requirement_are_still_the_tasks_own(
        tmp_path, obligation, criteria):
    judge = _Judge([_confirmed(obligation)])
    sup = _setup(tmp_path, judge, obligation=obligation, criteria=criteria,
                 prd=TITLED_PRD)

    _review(sup, "midrun")

    assert len(judge.questions) == 1
    assert _task(sup)["successCriteria"] == NEW_CRITERIA


REFERENCES_PRD = TITLED_PRD + "\n### 3.5 The exit\n\nIt ends.\n"


def _decided(obligation: str, criteria: str) -> tuple[bool, bool, bool]:
    """What the engine decides for one petition: whether a replacement in the
    ruling applies, whether it is refused, and whether one is asked for."""
    tasks = [{"id": "1", "status": "pending", "successCriteria": criteria}]
    filed = [{"obligation": obligation, "type": "contradictory-clauses"}]
    ruled = [_confirmed(obligation, task_id="1",
                        replacement_criteria=NEW_CRITERIA)]
    return tuple(bool(decide(entries, filed, tasks, REFERENCES_PRD))
                 for decide, entries in (
                     (petitions.criteria_amendment_candidates, ruled),
                     (petitions.criteria_amendment_refusals, ruled),
                     (petitions.replacement_criteria_questions,
                      [_confirmed(obligation)])))


@pytest.mark.parametrize("form", [
    "According to A.1, {}", "As requirement A.1 demands, {}",
    "For requirement A.1, {}", "To meet requirement A.1 in full, {}",
    "By implementing requirement A.1 in full, {}",
    "In section A.1 of the PRD, {}", "Section 3.5 of the PRD: {}",
    "As 3.5 asks, {}", "Under B, {}", "Under \u201cA.1\u201d, {}",
    "The PRD\u2019s requirement A.1 says that {}", "REQ-A.1: {}",
    "Req. A.1: {}", "Requirement (A.1): {}", "(A.1) {}", "PRD: {}",
    "PRD v0.45 A.1, {}", "The Definition of Done says {}",
    "Under the non-negotiables, {}", "The contract requires that {}",
    "Per the product requirements document, {}",
    "It is requirement A.1 that {}", "requirement A.1 is met only when {}",
    "The work meets requirement A.1: {}", "{}, per A.1", "{} under _A.1_",
    "{} (PRD requirement A.1)", "{} (as A.1 asks)", "{}, says the PRD",
    "{}. This is requirement A.1", "{} to satisfy requirement A.1",
    "{}, meeting requirement A.1", "{}; see A.1",
    "The decision log section (A.1) says {}",
])
def test_a_petition_that_speaks_for_the_prd_changes_no_criteria(form):
    obligation = form.format(PARAPHRASE)
    for criteria in (_quoted(obligation), f"It holds: {obligation}",
                     PARAPHRASE):
        assert _decided(obligation, criteria) == (False, True, False), criteria


def test_an_id_at_the_end_of_a_quotation_is_a_reference():
    for mark in ("A.1", "3.5"):
        obligation = f"{PARAPHRASE} ({mark})"
        assert _decided(obligation, _quoted(obligation)) == (
            False, True, False)


@pytest.mark.parametrize("clause", [
    CLAUSE, f"the report cites requirements A.1, A.2 and B.3, and {CLAUSE}",
    "the tests for requirement A.1 quote their own commit id",
    f"the report is on file, requirement A.1 is met, and {CLAUSE}",
    f"the work meets requirement A.1 and {CLAUSE}",
    f"the report links to the PRD and {CLAUSE}",
    f"the run's prd.md is unchanged and {CLAUSE}",
    f"the contract tests pass and {CLAUSE}",
    f"python 3.5 runs the report and {CLAUSE}",
    f"(a) the report is on file; (b) {CLAUSE}",
    f"requirement A.1 is implemented. {CLAUSE}",
    f"{CLAUSE}. The report meets requirement A.1",
    f"the PRD's list is shown, and {CLAUSE}",
])
def test_a_clause_that_only_mentions_the_prd_is_the_tasks_own(clause):
    for criteria in (f"The work is done. It holds: {clause}", clause,
                     f"{clause}."):
        assert _decided(clause, criteria) == (True, False, True), criteria


@pytest.mark.parametrize("text", [
    f"Requirement A.1: {CATALOG} is kept. {REVIEWER}.",
    f"A.1: the report is on file. Beside it, {REVIEWER}.",
    f"The report holds {CATALOG}. The PRD also requires that {REVIEWER}.",
    f"The report holds {CATALOG}. {REVIEWER}. This is what the PRD asks.",
    f"The report holds {CATALOG} (PRD requirement A.1). {REVIEWER}.",
    f"The report holds {CATALOG} (the PRD requires it), and {REVIEWER}.",
    f"The PRD requires: (1) {CATALOG}; (2) that {REVIEWER}.",
    f"Under requirement A.1: 1. {CATALOG} is kept. 2. {REVIEWER}.",
    f"(1) The PRD requires {CATALOG}. (2) By requirement A.1, {REVIEWER}.",
    f"(1) The PRD requires {CATALOG}. (2) {REVIEWER}.",
    f"Done when: 1. as requirement A.1 asks, {CATALOG} is kept; 2. {REVIEWER}.",
    f"Requirement A.1 is not met. {CATALOG} is asked for, and {REVIEWER}.",
    f"Requirement A.1 is met: {CATALOG} is kept, and {REVIEWER}.",
    f"The product specification asks for {CATALOG}. {REVIEWER}.",
    f"The requirements call for {CATALOG}. {REVIEWER}.",
    f"The contract calls for {CATALOG}. {REVIEWER}.",
    # The PRD's own sentences, from two of its sections and with no reference.
    "The report names every open point of the plan. A plan is kept.",
])
def test_several_sentences_that_speak_for_the_prd_change_no_criteria(text):
    for criteria in (text, text.rstrip("."), _quoted(text),
                     f"It holds: {text}",
                     f"(1) {text} (2) The tests pass and {CLAUSE}."):
        assert _decided(text, criteria) == (False, True, False), criteria
    # Its author can still say that the petition is about the criteria.
    assert _decided(f"task 1: {text}", text) == (True, False, True)


def test_whole_criteria_that_cite_a_requirement_are_the_tasks_own():
    for criteria in (
            f"The report is on file (requirement A.1), and {CLAUSE}.",
            f"The report is on file (A.1). Beside it, {CLAUSE}.",
            f"The report cites requirement A.1. {CLAUSE}.",
            f"Requirement A.1 is implemented. {CLAUSE}.",
            f"The report is on file. {CLAUSE}. It meets requirement A.1."):
        assert _decided(criteria, criteria) == (True, False, True), criteria


@pytest.mark.parametrize("text", [
    f"(1) The report lists its points as requirement A.1 asks. (2) {CLAUSE}.",
    f"(a) {CLAUSE}; (b) the report has the form that the PRD demands.",
    f"Done when: 1. the report has the PRD's list; 2. {CLAUSE}.",
])
def test_a_numbered_list_with_an_item_of_the_tasks_own_is_the_tasks(text):
    for criteria in (text, f"The work is done. {text}"):
        assert _decided(text, criteria) == (True, False, True), criteria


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
