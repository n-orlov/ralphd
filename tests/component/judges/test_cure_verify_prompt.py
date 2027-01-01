"""Task 003 (PRD requirement A.3): a `review-cure`-origin task
(`state.is_review_cure_origin`) has a `successCriteria` that IS a review
finding's own `cured_when` verbatim -- the broken RULE review named, not a
checklist of the finding's own probe cases. A verifier that only re-checks
the finding's own listed examples and the worker's own new tests would
validate a fix that only covers cases already thought of, never checking
whether the rule itself is closed.

`LoopSupervisor._verify_task_extra` (the factored-out piece of `_verify_task`
that builds the `extra` text folded into `build_prompt("verify", extra=...,
prompt_name="task-verify")`) gains a "Checking the rule, not just the listed
cases" section, conditioned on `state.is_review_cure_origin(task)`, telling
the verifier to try at least one case of the rule that is NOT taken from the
finding or the worker's tests before validating.

Unit-level, the same style `tests/test_cure_worker_prompt.py` already uses
for the worker-side sibling section: a `LoopSupervisor` built directly via
`supervisor_factory`, a task dict built by hand, and
`build_prompt("verify", extra=sup._verify_task_extra(task), prompt_name=
"task-verify")` read for the rendered section -- both directions (a
`review-cure`-origin task carries it; a planner-origin task and a
steering-origin task do not), plus a reverted-text control that pins the
real method's output against a hand-reverted copy the way the worker-side
test's own control does.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ralphd.engine import state
from ralphd.engine.loop import LoopSupervisor
from tests.conftest import supervisor_factory

_supervisor = supervisor_factory(run_id="cure-verify-prompt", run_root="run",
                                 workspace="workspace")

SECTION_HEADING = "## Checking the rule, not just the listed cases"


def _cure_task(**over) -> dict:
    task = {
        "id": "cure-01-01",
        "title": "the parser rejects a leading zero on any numeric literal",
        "status": "completed",
        "successCriteria": "any numeric literal token rejects a leading "
                            "zero, not only the two probed in evidence",
        "origin": state.TASK_ORIGIN_REVIEW_CURE,
    }
    task.update(over)
    return task


def _planner_task(**over) -> dict:
    task = {"id": "014", "title": "add the export command",
            "status": "completed",
            "successCriteria": "cli export writes a valid tarball"}
    task.update(over)
    return task


def _steer_task(**over) -> dict:
    task = {"id": "steer-01", "title": "rename the flag per operator note",
            "status": "completed",
            "successCriteria": "the flag is named --dry-run everywhere",
            "origin": state.TASK_ORIGIN_STEER}
    task.update(over)
    return task


def test_review_cure_task_verify_prompt_carries_the_rule_check_step(tmp_path):
    sup = _supervisor(Path(tmp_path))
    task = _cure_task()
    assert state.is_review_cure_origin(task)
    extra = sup._verify_task_extra(task)
    prompt = sup.build_prompt("verify", extra=extra, prompt_name="task-verify")

    assert SECTION_HEADING in prompt
    # Tells the verifier the successCriteria above IS the finding's own
    # `cured_when` -- the broken rule, not a checklist of examples.
    assert "`cured_when`" in prompt
    assert "REFUTED review" in prompt
    # Tells the verifier to try at least one case NOT taken from the
    # finding's own evidence and NOT taken from the worker's own tests.
    assert "at least one case" in prompt
    assert "NOT taken from the finding" in prompt
    assert "NOT taken from any test the worker added" in prompt
    assert "reject" in prompt


@pytest.mark.parametrize("ruling", [
    pytest.param(None, id="cured-when"),
    pytest.param({"waived": False}, id="operator-ruling"),
])
def test_what_is_settled_comes_before_the_demand_for_a_fresh_case(ruling):
    text = " ".join(LoopSupervisor._cure_verify_directive(ruling).split())

    settled = text.index("A binding amendment or a CONFIRMED petition on the "
                         "clause comes before the demand below")
    demand = text.index("try at least one case")
    assert settled < demand
    assert ("construct no such case and never reject on it"
            in text[settled:demand])


@pytest.mark.parametrize("make_task", [
    pytest.param(_planner_task, id="planner-origin"),
    pytest.param(_steer_task, id="steer-origin"),
])
def test_a_non_cure_origin_task_verify_prompt_omits_the_rule_check_step(tmp_path, make_task):
    sup = _supervisor(Path(tmp_path))
    task = make_task()
    assert not state.is_review_cure_origin(task)
    extra = sup._verify_task_extra(task)
    prompt = sup.build_prompt("verify", extra=extra, prompt_name="task-verify")

    assert SECTION_HEADING not in prompt
    assert "cured_when" not in prompt


def test_section_removed_would_fail_the_pinning_assertions(tmp_path):
    """A control that pins the same section against a hand-reverted copy
    of the extra text -- if `_verify_task_extra`'s review-cure branch is
    ever deleted, this assertion (run against the REAL method) fails
    exactly the way the pinning assertions above would."""
    sup = _supervisor(Path(tmp_path))
    task = _cure_task()
    extra = sup._verify_task_extra(task)
    reverted = extra.replace(SECTION_HEADING, "## Task info (reverted)")
    prompt = sup.build_prompt("verify", extra=reverted, prompt_name="task-verify")

    assert SECTION_HEADING not in prompt
    # ...but the real, un-reverted method output still carries it -- this
    # is the assertion that actually catches a real removal of the branch.
    real_prompt = sup.build_prompt(
        "verify", extra=sup._verify_task_extra(task), prompt_name="task-verify")
    assert SECTION_HEADING in real_prompt


# ---------------------------------------------------------------------------
# PRD v0.42 A.4: a worker must not report `complete` over a case its criteria
# reject, and the verifier reads the worker's own disclosure. Every assertion
# below reads a PROMPT BUILT FOR THE CASE, never the template file.
# ---------------------------------------------------------------------------

import asyncio
import json

from ralphd.engine.runner import IterationResult
from tests.conftest import make_supervisor

KNOWN_GAP = ("Known gap: a numeric literal such as 0x007 would still be "
             "taken as valid by the lexer.")
COMPLETE_LINE = '{"verdict": "complete", "task_id": "001"}'


def _flat(text: str) -> str:
    return " ".join(text.split())


def test_the_worker_prompt_for_a_plain_task_forbids_complete_over_a_known_failing_case(tmp_path):
    sup = _supervisor(Path(tmp_path))
    prompt = _flat(sup.build_prompt(
        "worker", extra=sup._worker_assignment_extra(_planner_task())))

    assert "Never report `complete` while you know of a case your task's criteria reject" in prompt
    # fix it, split the task, or petition -- the three ways out
    assert "fix the case" in prompt
    assert "split the task" in prompt
    assert "or petition" in prompt
    assert "Disclosing the gap and reporting `complete` anyway does not pass" in prompt


def test_the_cure_section_of_the_worker_prompt_states_it_again(tmp_path):
    sup = _supervisor(Path(tmp_path))
    extra = _flat(sup._worker_assignment_extra(_cure_task()))
    assert "A cure is not complete while you know of a case `cured_when` rejects" in extra
    assert "do NOT report complete" in extra
    assert "fix that case, split the task, or petition" in extra

    # ...and it is part of the cure section, not the plain-task prompt's extra
    plain_extra = _flat(sup._worker_assignment_extra(_planner_task()))
    assert "A cure is not complete" not in plain_extra


def test_the_verify_prompt_tells_the_verifier_to_reject_a_disclosed_case_at_once(tmp_path):
    sup = _supervisor(Path(tmp_path))
    prompt = _flat(sup.build_prompt(
        "verify", extra=sup._verify_task_extra(_planner_task()),
        prompt_name="task-verify"))

    assert "A completion that discloses a failing case is rejected at once" in prompt
    assert "report `rejected` immediately" in prompt
    assert "cite that disclosure verbatim in `reason`" in prompt
    assert "spend no further exploration on the task" in prompt


class _DisclosingWorkerRunner:
    """A fake worker that closes with a `Known gap: ...` paragraph followed by
    the `complete` verdict line, and a fake verifier that records its prompt."""

    def __init__(self):
        self.verify_prompts: list[str] = []
        self.running = False

    def interrupt(self) -> bool:
        return self.running

    async def run(self, prompt, transcript, **kw) -> IterationResult:
        r = IterationResult(exit_code=0, duration_s=1.0)
        r.usage = {"input": 1, "output": 1, "totalTokens": 2}
        if "## Task under verification" in prompt:
            self.verify_prompts.append(prompt)
            r.final_text = json.dumps({
                "task_id": "001", "verdict": "rejected",
                "reason": "worker disclosed: " + KNOWN_GAP})
        else:
            r.final_text = KNOWN_GAP + "\n\n" + COMPLETE_LINE
        return r


def _disclosure_run(tmp_path):
    task = {"id": "001", "title": "the lexer rejects a bad literal",
            "successCriteria": "every malformed numeric literal is rejected",
            "status": "pending", "origin": "planner", "dependsOn": [],
            "tier": "normal"}
    sup = make_supervisor(
        Path(tmp_path) / "run", run_id="a4-disclosure", iterations=6,
        max_approaches=1, vigilant=True, on_complete="exit",
        infra_retry_backoff_s=[0.0], infra_retry_backoff_max_s=0.0,
        infra_outage_budget_s=0.0, tasks=[task],
        runner_factory=lambda s: _DisclosingWorkerRunner())

    async def parked():
        # every verify rejects, so the run parks on the spent attempts
        sup.answer()
        return 0.0

    sup._park_until_resumed = parked
    asyncio.run(sup._step_worker())
    return sup


def test_the_verify_prompt_carries_the_workers_known_gap_paragraph(tmp_path):
    sup = _disclosure_run(tmp_path)

    prompts = sup.runner.verify_prompts
    assert prompts, "the completed task was never verified"
    prompt = prompts[0]
    assert "## The worker's final message" in prompt
    # the disclosure itself, in a bounded excerpt of the worker's final message
    assert KNOWN_GAP in prompt
    # ...together with the readable transcript reference
    assert "output.jsonl" in prompt
    section = prompt.split("## The worker's final message", 1)[1]
    assert len(section.split("## ", 1)[0]) < 4000
    # the rejection the fake verifier cited is applied as an ordinary verify rejection
    record = sup.run.read_tasks()["tasks"][0]
    assert record["validationAttempts"] >= 1
    assert record["validationNotes"] == "worker disclosed: " + KNOWN_GAP


def test_a_long_worker_message_is_carried_as_a_bounded_tail(tmp_path):
    from ralphd.engine.loop import WORKER_FINAL_EXCERPT_MAX_CHARS

    sup = make_supervisor(Path(tmp_path) / "run", run_id="a4-bound", tasks=[],
                          runner_factory=lambda s: None)
    sup.run.iteration_dir(1)
    long_text = "x" * 20000 + "\n" + KNOWN_GAP + "\n" + COMPLETE_LINE
    meta = sup.run.iteration_dir(1) / "meta.json"
    meta.write_text(json.dumps({}))
    sup._record_worker_iteration_verdict(1, "complete", "001", final_text=long_text)

    section = sup._worker_final_message_context("001")
    assert KNOWN_GAP in section
    assert COMPLETE_LINE in section
    assert section.count("x") <= WORKER_FINAL_EXCERPT_MAX_CHARS
    # a task whose completion was never recorded carries no section
    assert sup._worker_final_message_context("002") == ""


# --- PRD v0.43 A.1: verify is told why the previous verify rejected ---------

PRIOR_HEADING = "## Why the previous verify rejected this task"


def _verify_prompt(sup, task) -> str:
    return sup.build_prompt("verify", extra=sup._verify_task_extra(task),
                            prompt_name="task-verify")


def test_second_verify_prompt_carries_the_previous_rejection_notes(tmp_path):
    sup = _supervisor(Path(tmp_path))
    task = _planner_task(validationAttempts=1, status="awaiting-validation",
                         validationNotes="the export drops the trailing newline")
    prompt = _verify_prompt(sup, task)

    assert PRIOR_HEADING in prompt
    section = prompt.split(PRIOR_HEADING, 1)[1]
    assert "**validationAttempts**: 1" in section
    assert "the export drops the trailing newline" in section


def test_first_verify_prompt_has_no_previous_rejection_section(tmp_path):
    sup = _supervisor(Path(tmp_path))
    prompt = _verify_prompt(sup, _planner_task(validationAttempts=0))
    assert PRIOR_HEADING not in prompt


def test_reopened_task_with_reset_attempts_and_stale_notes_gets_no_section(tmp_path):
    sup = _supervisor(Path(tmp_path))
    task = _planner_task(validationAttempts=0,
                         validationNotes="STALE-NOTE from before the reopen")
    prompt = _verify_prompt(sup, task)
    assert PRIOR_HEADING not in prompt
    assert "STALE-NOTE" not in prompt


def test_long_previous_rejection_notes_are_cut_to_the_last_4000_characters(tmp_path):
    sup = _supervisor(Path(tmp_path))
    notes = "H" * 6000 + "T" * 4000      # 10,000 characters
    prompt = _verify_prompt(
        sup, _planner_task(validationAttempts=2, validationNotes=notes))

    section = prompt.split(PRIOR_HEADING, 1)[1]
    assert "T" * 4000 in section
    assert "T" * 4001 not in section
    assert "H" not in section.split("**validationNotes**:", 1)[1].split(
        "T" * 4000, 1)[0].replace("[earlier text cut: showing the last 4000 characters] ", "")
    assert "[earlier text cut: showing the last 4000 characters]" in section


def test_notes_of_exactly_4000_characters_carry_no_cut_marker(tmp_path):
    sup = _supervisor(Path(tmp_path))
    prompt = _verify_prompt(
        sup, _planner_task(validationAttempts=1, validationNotes="x" * 4000))
    section = prompt.split(PRIOR_HEADING, 1)[1]
    assert "x" * 4000 in section
    assert "earlier text cut" not in section


# ---------------------------------------------------------------------------
# PRD v0.43 A.2 (prompts): a cure carrying `### Reviewer probes` tells the
# worker to commit them as regression tests and the verifier to run them.
# Every assertion reads a prompt BUILT FOR THE CASE.
# ---------------------------------------------------------------------------

PROBE_PATHS = ["/run/ralphd/artifacts/review-probes/0003/1/test_probe_a.py",
               "/run/ralphd/artifacts/review-probes/0003/1/probe_b.sh"]


def _probed_cure(**over) -> dict:
    task = _cure_task(**over)
    state.attach_review_probes(task, list(PROBE_PATHS))
    return task


def _worker_probe_prompt(sup, task) -> str:
    return _flat(sup.build_prompt(
        "worker", extra=sup._worker_assignment_extra(task)))


def _verify_probe_prompt(sup, task) -> str:
    return _flat(sup.build_prompt(
        "verify", extra=sup._verify_task_extra(task), prompt_name="task-verify"))


def test_the_worker_prompt_of_a_cure_with_probes_says_to_commit_them_as_tests(tmp_path):
    sup = _supervisor(Path(tmp_path))
    prompt = _worker_probe_prompt(sup, _probed_cure())

    assert state.REVIEW_PROBES_HEADING in prompt
    assert "Commit them as regression tests" in prompt
    assert "in the project's own test layout" in prompt
    assert "with its own test runner" in prompt
    assert "asserts behaviour the PRD does not require" in prompt
    assert "rewrite it to assert what the PRD does require" in prompt
    assert "say so in the commit message" in prompt


def test_the_worker_prompt_of_a_cure_without_probes_omits_the_probe_rules(tmp_path):
    sup = _supervisor(Path(tmp_path))
    for task in (_cure_task(), _planner_task()):
        prompt = _worker_probe_prompt(sup, task)
        assert "Commit them as regression tests" not in prompt
        assert "asserts behaviour the PRD does not require" not in prompt
        assert state.REVIEW_PROBES_HEADING not in prompt


def test_the_verify_prompt_of_a_cure_with_probes_says_to_run_the_committed_tests(tmp_path):
    sup = _supervisor(Path(tmp_path))
    prompt = _verify_probe_prompt(sup, _probed_cure())

    assert SECTION_HEADING in prompt
    assert state.REVIEW_PROBES_HEADING in prompt
    assert "Run the regression tests the worker committed from them" in prompt
    assert "with the project's own test runner" in prompt
    assert "a committed test that fails, is a reason to reject" in prompt


def test_the_verify_prompt_of_a_cure_without_probes_omits_the_probe_rule(tmp_path):
    sup = _supervisor(Path(tmp_path))
    for task in (_cure_task(), _planner_task()):
        prompt = _verify_probe_prompt(sup, task)
        assert "Run the regression tests the worker committed" not in prompt
        assert state.REVIEW_PROBES_HEADING not in prompt


def test_probe_prompts_never_name_this_repositorys_test_tooling(tmp_path):
    sup = _supervisor(Path(tmp_path))
    plain_w = _worker_probe_prompt(sup, _cure_task())
    plain_v = _verify_probe_prompt(sup, _cure_task())
    for prompt in (_worker_probe_prompt(sup, _probed_cure()),
                   _verify_probe_prompt(sup, _probed_cure())):
        assert "docs/testing.md" not in prompt
        assert "verify-task" not in prompt
    # the probe rules themselves add nothing that names it either
    assert "docs/testing.md" not in plain_w + plain_v
