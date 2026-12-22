"""Task 008 (PRD requirement A.4, #155): a mid-run adjudication's REFUTED
path now classifies the remedy it carries as `"form"` (the remedy changes
no deliverable, only how it is produced) or `"substance"` (the default,
including every REFUTED entry that predates this task and never supplied
`remedy_type` at all) and routes accordingly:

- `"substance"` behaves EXACTLY as before this task: the matching
  `petitioned` task moves to `failed`, carrying the remedy on
  `validationNotes` (the retry driver `tests/test_petitioned_plan_
  complete.py` already pins byte-for-byte, untouched by this task).
- `"form"` (PRD v0.43 A.7) does NOT fail the task: it stays `petitioned` and
  carries a pending form re-verification (`petitions.FORM_REVERIFY_KEY`:
  the obligation and the remedy), persisted in `tasks.json`. No debt row is
  written by the refutation itself -- the remedy becomes one residual debt
  row only when the engine's re-verify passes (the through-the-loop tests in
  `tests/component/engine/test_form_reverify.py`). These pure and write-back
  tests replace the 0.42 ones that pinned `form` -> `failed` plus a debt row:
  `test_form_remedy_type_fails_the_task_and_never_validates_it`,
  `test_form_remedy_type_records_the_remedy_on_validation_notes`,
  `test_form_remedy_type_is_case_and_whitespace_tolerant`,
  `test_form_remedy_type_populates_form_debt_with_the_remedy`,
  `test_form_remedy_type_without_form_debt_sink_still_fails_the_task`,
  `test_supervisor_write_back_form_persists_failed_and_records_debt`,
  `test_form_failed_task_is_still_outstanding_for_completion`,
  `test_form_remedy_does_not_unblock_a_dependent_of_the_refuted_task` and
  `test_form_remedy_blank_text_still_records_a_remedy_and_fails`.

Two tiers: `engine.petitions.apply_refuted_petition_adjudications` at the
pure-function level, and `LoopSupervisor._apply_refuted_petition_adjudications`
at the production write-back level.
"""

from __future__ import annotations

from pathlib import Path

from ralphd.engine import petitions
from ralphd.engine import scheduler, state
from ralphd.engine.config import JobConfig
from ralphd.engine.loop import LoopSupervisor
from ralphd.engine.state import RunDir, atomic_write_json
from tests.conftest import make_supervisor

TASK_ID = "001"
OTHER_TASK_ID = "002"
OBLIGATION = "Task 001: make the impossible thing work"
REMEDY_TEXT = "split criterion 2 into a separate task that runs after task 003 lands"
ORIGINAL_NOTES = "criterion 2 cannot be verified as written"


def _task(id_=TASK_ID, **over) -> dict:
    task = {"id": id_, "title": "make the impossible thing work",
            "status": "petitioned", "successCriteria": "criterion 2 holds",
            "validationNotes": ORIGINAL_NOTES}
    task.update(over)
    return task


_supervisor = lambda root, workspace=None, **cfg: make_supervisor(
    root, run_id="task008-refuted-remedy-classify", cfg_defaults=False,
    workspace=workspace or root.parent / 'ws', iterations=5, max_approaches=1,
    vigilant=False, on_complete="exit", **cfg)


def _write_plan(sup: LoopSupervisor, tasks: list[dict]) -> None:
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": tasks})


# ---------------------------------------------------------------------------
# Substance branch (default, and explicit) -- behaves exactly as today
# ---------------------------------------------------------------------------


def test_missing_remedy_type_defaults_to_substance_and_fails_the_task():
    tasks_doc = {"version": 1, "tasks": [_task()]}
    form_pending: list = []
    changed = petitions.apply_refuted_petition_adjudications(tasks_doc, [
        {"obligation": OBLIGATION, "adjudication": "REFUTED",
         "remedy": REMEDY_TEXT},
    ], form_pending=form_pending)

    assert changed == [TASK_ID]
    assert form_pending == []
    task = tasks_doc["tasks"][0]
    assert task["status"] == "failed"
    assert task["validationNotes"] == REMEDY_TEXT
    assert task["failureKind"] == state.TASK_FAILURE_VALIDATION_EXHAUSTED


def test_explicit_substance_remedy_type_fails_the_task_same_as_default():
    tasks_doc = {"version": 1, "tasks": [_task()]}
    changed = petitions.apply_refuted_petition_adjudications(tasks_doc, [
        {"obligation": OBLIGATION, "adjudication": "REFUTED",
         "remedy": REMEDY_TEXT, "remedy_type": "substance"},
    ])

    assert changed == [TASK_ID]
    task = tasks_doc["tasks"][0]
    assert task["status"] == "failed"
    assert task["validationNotes"] == REMEDY_TEXT


def test_supervisor_write_back_substance_persists_failed_and_no_debt(tmp_path):
    sup = _supervisor(tmp_path / "run")
    _write_plan(sup, [_task()])

    changed = sup._apply_refuted_petition_adjudications([
        {"obligation": OBLIGATION, "adjudication": "REFUTED",
         "remedy": REMEDY_TEXT},
    ])

    assert changed == [TASK_ID]
    on_disk = sup.run.read_tasks()["tasks"][0]
    assert on_disk["status"] == "failed"
    assert on_disk["validationNotes"] == REMEDY_TEXT
    assert sup.run.read_debt() == []


# ---------------------------------------------------------------------------
# Form branch (PRD v0.43 A.7) -- the task stays petitioned, re-verified later
# ---------------------------------------------------------------------------


def _form(remedy=REMEDY_TEXT, remedy_type="form") -> dict:
    return {"obligation": OBLIGATION, "adjudication": "REFUTED",
            "remedy": remedy, "remedy_type": remedy_type}


def test_form_remedy_leaves_the_task_petitioned_with_a_pending_reverification():
    tasks_doc = {"version": 1, "tasks": [_task()]}
    form_pending: list = []
    changed = petitions.apply_refuted_petition_adjudications(
        tasks_doc, [_form()], form_pending=form_pending)

    task = tasks_doc["tasks"][0]
    assert changed == [] and form_pending == [TASK_ID]
    assert task["status"] == "petitioned"
    assert task[petitions.FORM_REVERIFY_KEY] == {
        "obligation": OBLIGATION, "remedy": REMEDY_TEXT}
    # the stale last-attempt handoff is untouched, and no failure is recorded
    assert task["validationNotes"] == ORIGINAL_NOTES
    assert "failureKind" not in task


def test_form_remedy_type_is_case_and_whitespace_tolerant():
    tasks_doc = {"version": 1, "tasks": [_task()]}
    petitions.apply_refuted_petition_adjudications(
        tasks_doc, [_form(remedy_type="  Form  ")])

    assert tasks_doc["tasks"][0]["status"] == "petitioned"
    assert petitions.pending_form_reverify(tasks_doc["tasks"][0])["remedy"] \
        == REMEDY_TEXT


def test_form_remedy_blank_text_records_the_no_remedy_notice():
    tasks_doc = {"version": 1, "tasks": [_task()]}
    petitions.apply_refuted_petition_adjudications(
        tasks_doc, [_form(remedy="  ")])

    task = tasks_doc["tasks"][0]
    assert task["status"] == "petitioned"
    assert task[petitions.FORM_REVERIFY_KEY]["remedy"] \
        == petitions.FORM_REMEDY_NO_TEXT


def test_form_remedy_leaves_non_matching_tasks_alone():
    tasks_doc = {"version": 1,
                 "tasks": [_task(), _task(id_=OTHER_TASK_ID, title="unrelated")]}
    petitions.apply_refuted_petition_adjudications(tasks_doc, [_form()])

    other = next(t for t in tasks_doc["tasks"] if t["id"] == OTHER_TASK_ID)
    assert other["status"] == "petitioned"
    assert petitions.FORM_REVERIFY_KEY not in other


def test_form_remedy_for_an_already_settled_task_records_nothing():
    tasks_doc = {"version": 1, "tasks": [_task()]}
    form_pending: list = []
    petitions.apply_refuted_petition_adjudications(
        tasks_doc, [_form()], form_pending=form_pending, settled={TASK_ID})

    assert form_pending == []
    assert petitions.FORM_REVERIFY_KEY not in tasks_doc["tasks"][0]
    assert tasks_doc["tasks"][0]["status"] == "petitioned"


def test_a_substance_refutation_drops_a_pending_record_and_fails_the_task():
    tasks_doc = {"version": 1, "tasks": [_task(**{
        petitions.FORM_REVERIFY_KEY: {"obligation": OBLIGATION,
                                      "remedy": "old"}})]}
    petitions.apply_refuted_petition_adjudications(
        tasks_doc, [_form(remedy_type="substance")])

    task = tasks_doc["tasks"][0]
    assert task["status"] == "failed"
    assert petitions.FORM_REVERIFY_KEY not in task


def test_supervisor_write_back_form_persists_the_record_and_no_debt(tmp_path):
    sup = _supervisor(tmp_path / "run")
    _write_plan(sup, [_task()])

    changed = sup._apply_refuted_petition_adjudications([_form()])

    assert changed == []
    on_disk = sup.run.read_tasks()["tasks"][0]
    assert on_disk["status"] == "petitioned"
    assert on_disk[petitions.FORM_REVERIFY_KEY]["remedy"] == REMEDY_TEXT
    assert sup.run.read_debt() == []


def test_form_pending_task_is_still_outstanding_and_still_holds_its_dependent(
        tmp_path):
    """Until the verdict the task satisfies no dependency and the plan is not
    complete: a pending form re-verification settles nothing."""
    sup = _supervisor(tmp_path / "run")
    _write_plan(sup, [_task(), _task(id_=OTHER_TASK_ID, status="pending",
                                     dependsOn=[TASK_ID], title="dependent")])
    sup._apply_refuted_petition_adjudications([_form()])

    doc = sup.run.read_tasks()
    assert doc["tasks"][0]["status"] == "petitioned"
    assert TASK_ID in [t["id"] for t in sup._outstanding_for_completion(doc)]
    assert scheduler.select_next_task(
        doc["tasks"], settled=sup._settled_petitioned_ids(doc)) is None
