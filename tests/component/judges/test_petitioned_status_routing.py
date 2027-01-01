"""A task that uses up its validation attempts ends `failed`, whatever the run's
contract says about petitions, and nobody files a petition for it (PRD v0.46 R1
row 3, R2.1).

- the third rejection writes `failed` with `failureKind: validation-exhausted` and
  keeps the verifier's reason in `validationNotes`;
- the spent task is never verified again, and neither is one that an engine before
  0.46 left `petitioned` with the petition it had filed for it;
- `tierLadderExhausted` bookkeeping (task 014/#61) is the same as ever.

`tests/component/engine/test_dead_end_parks.py` tests the park that follows.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from ralphd.engine import petitions, tiers
from ralphd.engine.loop import LoopSupervisor
from ralphd.engine.runner import IterationResult
from ralphd.engine.state import (
    TASK_EFFECTIVE_TIER_FIELD,
    TASK_FAILURE_VALIDATION_EXHAUSTED,
    TASK_TERMINAL_STATUSES,
    VALIDATION_ATTEMPT_LIMIT,
    atomic_write_json,
    read_events,
)
from tests.conftest import supervisor_with_runner

TASK_ID = "001"
HANDOFF_TEXT = ("criterion 2 can only be verified against a state its own "
                "satisfaction would have to create -- it cannot be "
                "satisfied as written")


def _rejected(reason: str) -> IterationResult:
    r = IterationResult(exit_code=0)
    r.final_text = json.dumps(
        {"task_id": TASK_ID, "verdict": "rejected", "reason": reason})
    r.duration_s = 1.0
    r.usage = {"input": 1, "output": 1, "totalTokens": 2}
    return r


class _FixedRunner:
    def __init__(self, make_result):
        self.make_result = make_result
        self.calls = 0
        self.running = False

    def interrupt(self) -> bool:
        return self.running

    async def run(self, prompt, transcript, **kw) -> IterationResult:
        self.calls += 1
        return self.make_result()


def _task(**over) -> dict:
    task = {"id": TASK_ID, "title": "make the impossible thing work",
            "status": "awaiting-validation",
            "successCriteria": "criterion 2 holds"}
    task.update(over)
    return task


_supervisor = supervisor_with_runner(
    lambda sup: _FixedRunner(lambda: _rejected(HANDOFF_TEXT)),
    run_id="task009-petitioned", iterations=9, max_approaches=1, vigilant=True,
    on_complete="exit", infra_retry_backoff_s=[0.0], infra_retry_backoff_max_s=0.0,
    infra_outage_budget_s=0.0)


def _write_plan(sup: LoopSupervisor, tasks: list[dict]) -> None:
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": tasks})


# One contract that never mentions petitions, one that only names the word, and
# one that declares a petition protocol.
SILENT = "# PRD v0.9\n\n## A -- the work\n\n1. Ship the thing.\n"
CONTRACTS = {
    "no contract": None,
    "silent": SILENT,
    "names the word": SILENT + "\nThe last wave needed no petition.\n",
    "declares a protocol": SILENT + """
## Petition protocol

A task whose criteria cannot be satisfied as written files a petition per
`docs/petition-format.md`.
""",
}


def _seed_petitions_file(workspace: Path) -> Path:
    """An earlier wave's petitions file, as a workspace may carry one."""
    path = workspace / "artifacts" / "reports" / "v0.15-petitions.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# v0.15 petitions\n\nNo petition filed.\n")
    return path


def _exhaust(sup: LoopSupervisor) -> dict:
    """Drive `_verify_task` VALIDATION_ATTEMPT_LIMIT times and return the
    task record after the last one."""
    for _ in range(VALIDATION_ATTEMPT_LIMIT):
        task = sup.run.read_tasks()["tasks"][0]
        assert asyncio.run(sup._verify_task(task)) is False
    return sup.run.read_tasks()["tasks"][0]


@pytest.mark.parametrize("earlier_file", [True, False])
@pytest.mark.parametrize("contract", sorted(CONTRACTS))
def test_spent_attempts_fail_the_task_and_file_no_petition(
        tmp_path, contract, earlier_file):
    sup = _supervisor(tmp_path / "run")
    if CONTRACTS[contract] is not None:
        sup.run.prd_file.write_text(CONTRACTS[contract])
    before = (_seed_petitions_file(sup.workspace).read_text()
              if earlier_file else None)
    _write_plan(sup, [_task()])

    final = _exhaust(sup)

    assert final["status"] == "failed"
    assert final["failureKind"] == TASK_FAILURE_VALIDATION_EXHAUSTED
    assert final["validationAttempts"] == VALIDATION_ATTEMPT_LIMIT
    assert final["validationNotes"] == HANDOFF_TEXT
    # nothing was filed: no run file, and the workspace is as it was
    assert not sup.run.petitions_file.exists()
    assert [p.read_text() for p in petitions.discover_petition_files(
        sup.workspace)] == ([before] if earlier_file else [])


def test_an_exhausted_task_is_never_reverified(tmp_path):
    sup = _supervisor(tmp_path / "run")
    _write_plan(sup, [_task()])
    _exhaust(sup)

    spent = sup.runner.calls  # type: ignore[attr-defined]
    failed = sup.run.read_tasks()["tasks"][0]
    assert asyncio.run(sup._verify_task(failed)) is False
    assert sup.runner.calls == spent, \
        "an exhausted task must not consume another verify iteration"
    assert sup.run.read_tasks()["tasks"][0] == failed


def test_an_exhausted_task_already_petitioned_is_never_reverified(tmp_path):
    """The record an engine before 0.46 left for spent attempts: the task is
    `petitioned` at the limit, and its petition is open in the run's file."""
    sup = _supervisor(tmp_path / "run")
    sup.run.prd_file.write_text(CONTRACTS["declares a protocol"])
    _write_plan(sup, [_task(status="petitioned",
                            validationAttempts=VALIDATION_ATTEMPT_LIMIT,
                            validationNotes=HANDOFF_TEXT)])
    petitioned = sup.run.read_tasks()["tasks"][0]
    sup.run.petitions_file.write_text(petitions.format_petition_section(
        petitions.task_petition_obligation(petitioned), "self-referential",
        HANDOFF_TEXT, task_id=TASK_ID))
    filed = sup.run.petitions_file.read_text()

    assert asyncio.run(sup._verify_task(petitioned)) is False

    assert sup.runner.calls == 0, (  # type: ignore[attr-defined]
        "an exhausted task must not consume another verify iteration")
    assert sup.run.read_tasks()["tasks"][0] == petitioned
    assert "petitioned" in TASK_TERMINAL_STATUSES
    assert sup.run.petitions_file.read_text() == filed
    [still_open] = petitions.open_petitions(filed)
    assert still_open["evidence"] == HANDOFF_TEXT


def test_tier_ladder_exhausted_bookkeeping_is_unchanged_when_failed(tmp_path):
    """Same bookkeeping at the top tier, whatever ends the task."""
    root = tmp_path / "run"
    sup = _supervisor(root)
    _write_plan(sup, [_task(**{TASK_EFFECTIVE_TIER_FIELD: tiers.TOP_TIER})])

    final = _exhaust(sup)

    assert final["status"] == "failed"
    assert final.get("tierLadderExhausted") is True
    events = read_events(sup.run.root)
    signals = [e for e in events
              if e.get("type") == "signal" and e.get("signal") == "tierLadderExhausted"]
    assert signals and signals[0].get("taskId") == TASK_ID
