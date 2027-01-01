"""Task 120 gap (found in validation): the loop-level half of "a malformed
plan proposal is rejected rather than silently applied".

`tests/test_plan_ingestion.py` already proves `plan_ingestion.lint_proposal`/
`lint_own_terminal_state`/`enforce_plan_ingestion` reject a cycle, an
unresolvable `dependsOn` and an own-terminal-state-gated task in isolation
(hand-written `respond()` callback, no `LoopSupervisor` involved at all --
confirmed by that module's own imports). What was still missing is proof
that when one of those SAME bad proposals arrives through the real wired
path -- `LoopSupervisor._run_job_core` -> `_step_planning` ->
`plan_ingestion.enforce_plan_ingestion` (task 120) -- the run actually
rejects it end to end: `tasks.json` is never overwritten with the bad
proposal's tasks, the FSM takes the `empty_plan` guard to `replan` (and,
with no approach budget left, straight to the terminal `failed` tail), and
`EVENT_VIOLATION`/`EVENT_AGENT_FAULT` land in `events.jsonl` naming the
offending task id.

Scaffolding mirrors `tests/test_engine_finishing_state.py`'s `_ScriptedRunner`
(stands in for `PiRunner`, no real subprocess) -- deliberately not shared
via import, exactly as every other `_run_job_core`-driving test module in
this tree keeps its own copy.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from ralphd.engine import contract_enforcement as ce
from ralphd.engine import plan_ingestion
from ralphd.engine.config import JobConfig
from ralphd.engine.loop import LoopSupervisor
from ralphd.engine.runner import IterationResult
from ralphd.engine.state import RunDir, atomic_write_json
from tests.conftest import supervisor_with_runner
from tests.event_wait import scaled


# -- scaffolding -- mirrors tests/test_engine_finishing_state.py -----------


class _ScriptedRunner:
    """Stands in for PiRunner. Each script entry takes the supervisor and
    returns an IterationResult; the last entry repeats forever."""

    def __init__(self, sup: LoopSupervisor, script: list):
        self.sup = sup
        self.script = script
        self.calls = 0
        self.running = False

    def interrupt(self) -> bool:
        return self.running

    async def run(self, prompt, transcript, **kw) -> IterationResult:
        self.calls += 1
        self.running = True
        try:
            step = self.script[min(self.calls - 1, len(self.script) - 1)]
            return step(self.sup)
        finally:
            self.running = False


def _ok(text: str) -> IterationResult:
    r = IterationResult(exit_code=0)
    r.final_text = text
    r.duration_s = 30.0          # not an "instant" failure
    r.usage = {"input": 10, "output": 5, "totalTokens": 15}
    return r


def _pointer_line(path: str = "plan-proposal.json", summary: str = "planned") -> str:
    return json.dumps({"proposal_path": path, "summary": summary})


def _bad_cycle_plan(sup: LoopSupervisor) -> IterationResult:
    atomic_write_json(sup.run.root / "plan-proposal.json", {"version": 1, "tasks": [
        {"id": "001", "title": "t1", "successCriteria": "c1", "dependsOn": ["002"]},
        {"id": "002", "title": "t2", "successCriteria": "c2", "dependsOn": ["001"]},
    ]})
    return _ok("planned\n" + _pointer_line())


def _bad_unresolvable_dep_plan(sup: LoopSupervisor) -> IterationResult:
    atomic_write_json(sup.run.root / "plan-proposal.json", {"version": 1, "tasks": [
        {"id": "001", "title": "t1", "successCriteria": "c1", "dependsOn": ["999"]},
    ]})
    return _ok("planned\n" + _pointer_line())


def _bad_own_terminal_state_plan(sup: LoopSupervisor) -> IterationResult:
    atomic_write_json(sup.run.root / "plan-proposal.json", {"version": 1, "tasks": [
        {"id": "001", "title": "final report",
         "successCriteria": ("the closing report can only send once this "
                              "run's own terminal state is reached")},
    ]})
    return _ok("planned\n" + _pointer_line())


_supervisor = supervisor_with_runner(
    lambda sup, script: _ScriptedRunner(sup, script),
    run_id="v09-plan-rejection", iterations=12, max_approaches=1, vigilant=False,
    on_complete="exit", infra_retry_backoff_s=[0.0], infra_retry_backoff_max_s=0.0,
    infra_outage_budget_s=1000.0, contract_retry_max=0)


def _events(root: Path, type_: str) -> list[dict]:
    log = root / "events.jsonl"
    lines = log.read_text().splitlines() if log.exists() else []
    return [ev for ev in (json.loads(x) for x in lines) if ev.get("type") == type_]


PRIOR_TASKS_DOC = {
    "version": 1, "goal": "prior", "scope": {}, "repositories": [],
    "tasks": [{"id": "prior-1", "title": "already here",
               "successCriteria": "was here before the bad replan"}],
    "discovered": {},
}


@pytest.mark.parametrize("bad_plan,offending_id", [
    (_bad_cycle_plan, "001"),
    (_bad_unresolvable_dep_plan, "001"),
    (_bad_own_terminal_state_plan, "001"),
])
def test_a_malformed_proposal_is_rejected_through_the_real_planning_step(
    tmp_path, bad_plan, offending_id,
):
    root = tmp_path / "run"
    sup = _supervisor(root, [bad_plan])
    # A prior tasks.json exists (as it would on a real approach boundary) --
    # ingestion refusing the bad proposal must leave it exactly as it was.
    sup.run.write_tasks(dict(PRIOR_TASKS_DOC))

    final_state = asyncio.run(sup.run_job())

    # (a) tasks.json is never overwritten with the bad proposal's tasks --
    # the prior doc survives byte-for-byte.
    assert sup.run.read_tasks() == PRIOR_TASKS_DOC

    # (b) with no approach budget left, the empty_plan guard's `replan`
    # target falls straight through budget_or_approach_exhausted to the
    # terminal failed tail -- not a silent "succeeded".
    assert final_state == "failed"
    status = sup.run.read_status()
    assert status["state"] == "failed"

    # (c) EVENT_VIOLATION and EVENT_AGENT_FAULT are both recorded, naming
    # the offending task id in their errors.
    violations = _events(root, ce.EVENT_VIOLATION)
    faults = _events(root, ce.EVENT_AGENT_FAULT)
    assert violations, "no EVENT_VIOLATION recorded for the rejected proposal"
    assert faults, "no EVENT_AGENT_FAULT recorded once retries were exhausted"
    assert any(ev.get("hat") == "planning" for ev in violations)
    assert any(ev.get("hat") == "planning" for ev in faults)
    assert any(
        offending_id in err
        for ev in violations + faults
        for err in ev.get("errors", [])
    ), "no recorded error names the offending task id"


def test_the_planning_step_advances_via_the_empty_plan_guard(tmp_path):
    """Same rejection, asserted at the FSM-edge level rather than only the
    outcome level: `_advance("planning", "replan", "empty_plan")` is the
    edge the table declares for a plan ingestion failure, and this is what
    actually fires -- not some other coincidental route to `failed`."""
    root = tmp_path / "run"
    sup = _supervisor(root, [_bad_cycle_plan])
    sup.run.write_tasks(dict(PRIOR_TASKS_DOC))

    seen_edges: list[tuple] = []
    real_advance = sup._advance

    def spy_advance(state, target, guard):
        seen_edges.append((state, target, guard))
        return real_advance(state, target, guard)

    sup._advance = spy_advance  # type: ignore[method-assign]

    asyncio.run(sup.run_job())

    assert ("planning", "replan", "empty_plan") in seen_edges


def test_the_built_planning_prompt_states_the_two_rules_before_the_first_attempt(
        tmp_path):
    """PRD v0.46 R8.3: both rules, how things are counted and one good and one
    bad example, with the lint's own numbers."""
    sup = _supervisor(tmp_path / "run", [])
    prompt = sup.build_prompt("planning")
    assert plan_ingestion.render_criteria_rules(prompt) == prompt  # no marker left
    limit = plan_ingestion.MAX_CHECKABLE_CLAUSES
    flat = " ".join(prompt.split())
    for said in (
            f"At most {limit} things to check per criterion",
            "a list with markers (`(1) ... (2) ...`, `1.`, bullets) counts one "
            "per item, and other text counts one per sentence",
            "Sentences inside an item are not counted again",
            "A quantifier needs a bound",
            f'Good: "{plan_ingestion.GOOD_CRITERION_EXAMPLE}"',
            f'Bad: "{plan_ingestion.BAD_CRITERION_EXAMPLE}"'):
        assert said in flat, said

    def errors(criteria):
        return plan_ingestion.lint_proposal({"tasks": [
            {"id": "001", "title": "t", "successCriteria": criteria}]})

    assert errors(plan_ingestion.GOOD_CRITERION_EXAMPLE) == []
    assert errors(plan_ingestion.BAD_CRITERION_EXAMPLE)


def test_the_prompts_numbers_come_from_the_lints_constant(tmp_path, monkeypatch):
    monkeypatch.setattr(plan_ingestion, "MAX_CHECKABLE_CLAUSES", 7)
    sup = _supervisor(tmp_path / "run", [])
    assert "At most 7 things to check" in sup.build_prompt("planning")
    six = " ".join(f"Part {n} holds." for n in range(6))
    assert plan_ingestion._clause_count_overrun(six) is None


def _three_faulty_tasks(sup: LoopSupervisor) -> IterationResult:
    atomic_write_json(sup.run.root / "plan-proposal.json", {"version": 1, "tasks": [
        {"id": "001", "title": "t1", "successCriteria": "`a.txt` is empty.",
         "estimatedIterations": 0},
        {"id": "002", "title": "t2", "successCriteria": "Every leak is fixed."},
        {"id": "003", "title": "t3", "dependsOn": ["999"],
         "successCriteria": "The diff from HEAD~1 adds a file."},
    ]})
    return _ok("planned\n" + _pointer_line())


def test_the_planners_next_prompt_names_the_faults_of_all_three_tasks(tmp_path):
    """PRD v0.46 R8.4, through the real planning step: a shape fault, a lint
    fault and a graph fault come back in one prompt."""
    sup = _supervisor(tmp_path / "run", [_three_faulty_tasks], contract_retry_max=1)
    prompts: list[str] = []
    run = sup.runner.run

    async def spy(prompt, transcript, **kw):
        prompts.append(prompt)
        return await run(prompt, transcript, **kw)

    sup.runner.run = spy  # type: ignore[method-assign]
    asyncio.run(asyncio.wait_for(sup.run_job(), scaled(30)))

    lines = prompts[1].splitlines()
    for tid, criterion, rule, remedy in (
            ("001", "`a.txt` is empty.", "'estimatedIterations'", "an integer >= 1"),
            ("002", "Every leak is fixed.", "unenumerated-quantifier",
             "a quantifier needs a bound"),
            ("003", "The diff from HEAD~1 adds a file.", "relational sha",
             "name a known base"),
            ("003", "The diff from HEAD~1 adds a file.", "unknown task '999'",
             "name a task of this plan, or drop the edge")):
        assert any(repr(tid) in line and repr(criterion) in line
                   and rule in line and remedy in line for line in lines), (tid, rule)


# PRD v0.46 R8.1: odd white space and punctuation, within every rule.
_ODD_CRITERIA = [
    "  The page  says \u201chello\u201d\u00a0\u2014 twice ;\tthen stops !!\n\n"
    "\tThe log ,too , names `a;b`...  ",
    "Holds when:\r\n  -   `x --y` prints  3 ;\r\n"
    "  -\tthe exit code is 0 .. \r\n\r\n",
]


def _odd_plan(sup: LoopSupervisor) -> IterationResult:
    atomic_write_json(sup.run.root / "plan-proposal.json", {"version": 1, "tasks": [
        {"id": f"00{n}", "title": "t", "successCriteria": criteria}
        for n, criteria in enumerate(_ODD_CRITERIA, 1)]})
    return _ok("planned\n" + _pointer_line())


def _nothing(sup: LoopSupervisor) -> IterationResult:
    return _ok(json.dumps({"verdict": "no_verdict"}))


def test_an_accepted_plans_criteria_reach_tasks_json_byte_for_byte(tmp_path):
    root = tmp_path / "run"
    sup = _supervisor(root, [_odd_plan, _nothing], iterations=2)

    asyncio.run(asyncio.wait_for(sup.run_job(), scaled(30)))

    assert _events(root, ce.EVENT_VIOLATION) == []
    assert [t["successCriteria"].encode()
            for t in sup.run.read_tasks()["tasks"]] == [
        c.encode() for c in _ODD_CRITERIA]
