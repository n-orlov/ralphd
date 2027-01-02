"""PRD v0.45 F: the task verifier and the phase reviewer see the PRD's
`## Non-negotiables` section and the one exception it makes; the final review
and both peer gates are unchanged.

Every prompt here is the one a real `LoopSupervisor` builds.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from ralphd.engine import state
from ralphd.engine.loop import LoopSupervisor
from tests.conftest import make_supervisor
from tests.event_wait import scaled

BODY = ("1. **No weakened test.** No assertion is loosened.\n"
        "2. This wave raises no time limit, directly or through a helper.")


def _prd(section: str) -> str:
    return ("# PRD\n\n## A.1 The report\n\nWrite the report.\n\n" + section
            + "\n\n## Out of scope\n\nfollowing-section-marker\n")


SECTION = "## Non-negotiables\n\n" + BODY
# Another heading level, with commentary after the title and a subsection
# that stays inside the section.
DEEPER = ("#### NON-NEGOTIABLES (binding)\n\n" + BODY
          + "\n\n##### The second one\n\nHelpers count.")
WITHOUT = _prd("## Standing rules\n\nWork on a branch.")

OURS = "The PRD's non-negotiables"

# The exception and what counts as the change, in each prompt's own words.
VERIFY_EXCEPTION = (
    'one exception to "Standing rules are not per-task criteria" and to '
    "judging the task by its `successCriteria`",
    "reject when the change under review itself breaks a non-negotiable",
    "The `reason` names the non-negotiable and the changed line.",
    "The task's own commits and uncommitted changes, as far as the history "
    "and the worker's report show which they are.",
    "An older breach that this change did not make is not a ground",
    "neither is a breach that cannot be laid to this change: mention either "
    "as a note",
)
PHASE_EXCEPTION = (
    "One exception to judging only what this phase claims, and to leaving "
    "standing rules aside",
    "reject when the change under review itself breaks a non-negotiable",
    "names the non-negotiable and the changed line.",
    "The change under review is the diff range above.",
    "An older breach that this change did not make is not a ground",
    "neither is a breach that cannot be laid to this change: mention either "
    "as a note",
)
ORDER_AND_HOW = (
    "What comes first**, in this order: an operator's binding amendment, "
    "then a CONFIRMED petition, then the criteria in force, then this "
    "exception.",
    "What an amendment or a CONFIRMED petition allows is not a breach.",
    "When a diff changes a number, a factor or a wrapper that decides how "
    "long something waits, how many run or where a limit lies, also by moving "
    "a value into a helper, compare the effect before and after with the "
    "non-negotiables.",
)


def _flat(text: str) -> str:
    return " ".join(text.split())


def _missing(prompt: str, phrases: tuple[str, ...]) -> list[str]:
    flat = _flat(prompt).replace("**", "")
    return [p for p in phrases if p.replace("**", "") not in flat]


def _task(**over) -> dict:
    return {"id": "1", "title": "write the report", "phase": "alpha",
            "status": "awaiting-validation",
            "successCriteria": "the report is written",
            "validationAttempts": 0, **over}


def _sup(tmp_path: Path, prd: str) -> LoopSupervisor:
    sup = make_supervisor(tmp_path / "run", run_id="non-negotiables", prd=prd,
                          prd_brief=False)
    sup._approach = 1
    # The minutes left may tick between two builds that are compared.
    sup._deadline_context = lambda: ""  # type: ignore[method-assign]
    state.atomic_write_json(sup.run.tasks_file, {
        "version": 1,
        "phases": [{"id": "alpha", "title": "Alpha", "reviewFocus": "focus",
                    "gate": "closed", "rounds": 0, "startHead": None,
                    "records": []}],
        "tasks": [_task()]})
    return sup


def _verify(sup: LoopSupervisor, task: dict | None = None,
            form_remedy: dict | None = None) -> str:
    extra = sup._verify_task_extra(task or _task(), form_remedy=form_remedy)
    return sup.build_prompt("verify", extra=extra, prompt_name="task-verify")


def _review(sup: LoopSupervisor, *, phase: bool) -> str:
    sup._phase_review_scope = (
        {"planPhase": "alpha", "round": 1, "startHead": None}
        if phase else None)
    return sup.build_prompt("review", extra=sup._review_extra_context())


def _verdict_gate(sup: LoopSupervisor, *, phase: bool) -> str:
    sup._phase_review_scope = (
        {"planPhase": "alpha", "round": 1, "startHead": None}
        if phase else None)
    built: list[str] = []

    async def capture(hat, extra="", prompt_name=None, **_kw):
        built.append(sup.build_prompt(hat, extra=extra,
                                      prompt_name=prompt_name))

    sup.run_iteration = capture  # type: ignore[method-assign]
    # this plan has no phase whose review is due: the order is not the subject
    sup._judge_sent_back = lambda: None  # type: ignore[method-assign]

    async def _dispatch():
        await asyncio.wait_for(sup._dispatch_verdict_gate(), scaled(10.0))

    asyncio.run(_dispatch())
    assert len(built) == 1
    return built[0]


@pytest.mark.parametrize("section", [SECTION, DEEPER])
def test_the_section_stands_word_for_word_in_both_prompts(tmp_path, section):
    sup = _sup(tmp_path, _prd(section))

    for prompt in (_verify(sup), _review(sup, phase=True)):
        assert section in prompt
        assert prompt.count(OURS + "\n\nQuoted word for word") == 1
        assert "following-section-marker" not in prompt


def test_a_prd_without_the_section_gets_no_addition(tmp_path):
    sup = _sup(tmp_path, WITHOUT)
    task_verify = sup.prompt_text("task-verify")

    verify, phase = _verify(sup), _review(sup, phase=True)

    for prompt in (verify, phase):
        assert "non-negotiable" not in prompt.lower()
    # the template as it reads with its block taken out, nothing else changed
    before, rest = task_verify.split("<!-- non-negotiables-only -->\n")
    after = rest.split("<!-- /non-negotiables-only -->\n\n")[1]
    assert verify.startswith(before + after)
    assert phase.split("### Rules\n\n")[1].startswith(sup.PHASE_REVIEW_RULES)
    assert phase.endswith(sup.PHASE_REVIEW_RULES)


def test_both_prompts_carry_the_exception_and_what_counts_as_the_change(
        tmp_path):
    sup = _sup(tmp_path, _prd(SECTION))

    assert _missing(_verify(sup), VERIFY_EXCEPTION) == []
    assert _missing(_review(sup, phase=True), PHASE_EXCEPTION) == []


def _after_a_cure(sup: LoopSupervisor) -> str:
    return _verify(sup, _task(origin=state.TASK_ORIGIN_REVIEW_CURE))


def _form_remedy(sup: LoopSupervisor) -> str:
    return _verify(sup, form_remedy={"obligation": "requirement A.1: a table",
                                     "remedy": "write a list"})


@pytest.mark.parametrize("build", [
    _verify, lambda sup: _review(sup, phase=True), _after_a_cure,
    _form_remedy], ids=["verify", "phase review", "after a cure", "form"])
def test_the_order_and_how_to_look(tmp_path, build):
    sup = _sup(tmp_path, _prd(SECTION))

    prompt = build(sup)

    assert _missing(prompt, ORDER_AND_HOW) == []
    assert SECTION in prompt


def test_the_cure_and_form_prompts_are_those_prompts(tmp_path):
    sup = _sup(tmp_path, _prd(SECTION))

    assert "## Checking the rule, not just the listed cases" in _after_a_cure(sup)
    assert "## Form remedy recorded by review" in _form_remedy(sup)


def test_the_form_re_check_counts_the_exception_only_with_the_section(
        tmp_path):
    sup = _sup(tmp_path, _prd(SECTION))
    sentence = "The exception for a broken non-negotiable counts here too"

    assert sentence in _form_remedy(sup)
    sup.run.prd_file.write_text(WITHOUT)
    prompt = _form_remedy(sup)
    assert "## Form remedy recorded by review" in prompt
    assert sentence not in prompt


@pytest.mark.parametrize("build", [
    lambda sup: _review(sup, phase=False),
    lambda sup: sup.build_prompt("plan_review"),
    lambda sup: _verdict_gate(sup, phase=False),
    lambda sup: _verdict_gate(sup, phase=True),
], ids=["final review", "peer plan gate", "peer verdict gate",
        "peer verdict gate of a phase"])
def test_the_other_judges_prompts_do_not_change(tmp_path, build):
    sup = _sup(tmp_path, _prd(SECTION))
    with_section = build(sup)
    sup.run.prd_file.write_text(WITHOUT)

    assert build(sup) == with_section


def test_the_peer_gate_of_a_phase_is_built_for_its_phase(tmp_path):
    sup = _sup(tmp_path, _prd(SECTION))

    assert "## Phase review" in _verdict_gate(sup, phase=True)
