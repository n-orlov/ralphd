"""`budget.warning` (PRD run-callbacks A.2): written at an iteration boundary
when the iteration budget is 80 % used, or at most 20 % of this launch's time to
the deadline is left, once per crossing.

A real `LoopSupervisor` with a scripted runner; the loop's clock is a fake one
that only the test advances.
"""

from __future__ import annotations

import asyncio
import json
import time as real_time

import pytest

from ralphd.engine import loop as loop_mod
from ralphd.engine.runner import IterationResult
from ralphd.engine.state import RunDir, atomic_write_json, read_events, utc_from_epoch
from tests.conftest import scripted_supervisor
from tests.event_wait import scaled


class _Clock:
    """`time` as the loop module sees it: `monotonic()` and `time()` read
    `now`, everything else is the real module."""

    def __init__(self) -> None:
        self.now = 1_000.0

    def __getattr__(self, name):
        return getattr(real_time, name)

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return 2_000_000_000.0 + (self.now - 1_000.0)


@pytest.fixture
def clock(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(loop_mod, "time", clock)
    return clock


def _ok(text: str = "done") -> IterationResult:
    result = IterationResult(exit_code=0)
    result.final_text = text
    result.duration_s = 5.0
    result.usage = {"input": 10, "output": 5, "totalTokens": 15}
    return result


def _plan(sup, prompt=""):
    atomic_write_json(sup.run.root / "plan-proposal.json", {
        "version": 1,
        "tasks": [{"id": "001", "title": "t", "successCriteria": "c"}]})
    return _ok(json.dumps(
        {"proposal_path": "plan-proposal.json", "summary": "planned"}))


def _completes(sup, prompt=""):
    return _ok(json.dumps({"verdict": "complete", "task_id": "001"}))


def _verifies(sup, prompt=""):
    return _ok(json.dumps({"verdict": "verified"}))


def _no_verdict(sup, prompt=""):
    return _ok(json.dumps({"verdict": "no_verdict"}))


_supervisor = scripted_supervisor(
    run_id="budget-warn", iterations=100, job_timeout_s=1000, vigilant=False,
    on_complete="exit", max_approaches=1, infra_outage_budget_s=10_000.0)


def _sup(tmp_path, handlers=None, **cfg):
    root = tmp_path / "run"
    sup = _supervisor(root, handlers or {"worker": [_no_verdict]}, **cfg)
    RunDir(root=root).update_status(state="running", phase="worker")
    return sup


def _iterate(sup, times: int = 1) -> None:
    for _ in range(times):
        asyncio.run(asyncio.wait_for(sup.run_iteration("worker"), scaled(30)))


def _warnings(sup) -> list[dict]:
    return [{k: v for k, v in e.items() if k not in ("id", "ts", "type")}
            for e in read_events(sup.run.root) if e["type"] == "budget.warning"]


def _marks(sup):
    return sup.run.read_status().get("budgetWarned")


def _sequence(sup) -> list[str]:
    """The warnings and iteration starts, in the order written."""
    return [f"start {e['number']}" if e["type"] == "iteration.start"
            else f"warn {e['budget']}"
            for e in read_events(sup.run.root)
            if e["type"] in ("iteration.start", "budget.warning")]


def _iterations(used: int, limit: int) -> dict:
    return {"budget": "iterations", "used": used, "limit": limit}


# -- iterations ---------------------------------------------------------------

def test_iterations_warn_at_80_percent_before_the_next_start_and_once(
        tmp_path, clock):
    sup = _sup(tmp_path, iterations=5)

    _iterate(sup, 4)
    assert _warnings(sup) == []
    assert "budgetWarned" not in sup.run.read_status()

    _iterate(sup)
    assert _warnings(sup) == [_iterations(4, 5)]
    assert _marks(sup) == ["iterations"]
    assert _sequence(sup) == ["start 1", "start 2", "start 3", "start 4",
                              "warn iterations", "start 5"]

    _iterate(sup)
    assert _warnings(sup) == [_iterations(4, 5)]


@pytest.mark.parametrize("kind", ["infra", "steer", "adjudication"])
def test_a_refunded_iteration_does_not_count(tmp_path, clock, kind):
    sup = _sup(tmp_path, iterations=5)

    _iterate(sup, 4)
    sup._refund_iteration(kind)
    _iterate(sup)
    assert _warnings(sup) == [], "3 charged of 5 is below 80 %"

    _iterate(sup)
    assert _warnings(sup) == [_iterations(4, 5)]


@pytest.mark.parametrize("kind", ["infra", "steer", "adjudication"])
def test_a_refund_after_a_warning_takes_the_mark_off_and_it_warns_again(
        tmp_path, clock, kind):
    sup = _sup(tmp_path, iterations=5)

    _iterate(sup, 5)
    assert _warnings(sup) == [_iterations(4, 5)]
    sup._refund_iteration(kind)
    sup._refund_iteration(kind)
    _iterate(sup)
    assert "budgetWarned" not in sup.run.read_status()

    _iterate(sup)
    assert _warnings(sup) == [_iterations(4, 5), _iterations(4, 5)]


def test_iterations_warn_again_after_a_top_up(tmp_path, clock):
    sup = _sup(tmp_path, iterations=5)
    _iterate(sup, 5)

    sup.set_iteration_budget(10)
    _iterate(sup)
    assert "budgetWarned" not in sup.run.read_status()
    _iterate(sup, 3)
    assert _warnings(sup) == [_iterations(4, 5), _iterations(8, 10)]
    assert _sequence(sup)[-2:] == ["warn iterations", "start 9"]


# -- deadline -----------------------------------------------------------------

def _deadline(sup, remaining: float) -> dict:
    return {"budget": "deadline", "deadlineAt": utc_from_epoch(sup.deadline_epoch),
            "remainingS": remaining}


def test_deadline_warns_when_a_fifth_of_the_window_is_left_and_once(
        tmp_path, clock):
    sup = _sup(tmp_path)

    clock.now += 799
    _iterate(sup)
    assert _warnings(sup) == []
    assert "budgetWarned" not in sup.run.read_status()

    clock.now += 1
    _iterate(sup)
    assert _warnings(sup) == [_deadline(sup, 200.0)]
    assert _marks(sup) == ["deadline"]
    assert _sequence(sup) == ["start 1", "warn deadline", "start 2"]

    clock.now += 50
    _iterate(sup)
    assert _warnings(sup) == [_deadline(sup, 200.0)]


def test_an_extended_deadline_counts_and_can_warn_again(tmp_path, clock):
    sup = _sup(tmp_path)
    clock.now += 800
    _iterate(sup)
    first = _deadline(sup, 200.0)

    sup.set_job_deadline(sup.deadline_epoch + 1000)  # window 2000, 1200 left
    _iterate(sup)
    assert "budgetWarned" not in sup.run.read_status()
    clock.now += 799  # 401 left of 2000
    _iterate(sup)
    assert _warnings(sup) == [first]

    clock.now += 1
    _iterate(sup)
    assert _warnings(sup) == [first, _deadline(sup, 400.0)]


def test_a_resume_keeps_a_near_budget_quiet_and_opens_a_new_window(
        tmp_path, clock):
    sup = _sup(tmp_path, iterations=10)
    _iterate(sup, 8)
    clock.now += 800
    _iterate(sup)
    assert _marks(sup) == ["deadline", "iterations"]
    assert [w["budget"] for w in _warnings(sup)] == ["iterations", "deadline"]

    clock.now += 10_000
    resumed = _sup(tmp_path, iterations=10)
    _iterate(resumed)
    assert _marks(resumed) == ["iterations"]
    assert len(_warnings(resumed)) == 2

    clock.now += 800
    _iterate(resumed)
    assert _warnings(resumed)[2:] == [_deadline(resumed, 200.0)]


# -- the whole loop -------------------------------------------------------------

def _run_job(tmp_path, worker, **cfg):
    root = tmp_path / "run"
    sup = _supervisor(root, {"planning": [_plan], "worker": worker,
                             "review": [_verifies]}, **cfg)
    RunDir(root=root).update_status(state="starting")
    final = asyncio.run(asyncio.wait_for(sup._run_job_core(), scaled(60)))
    return sup, final


def _types(sup) -> list[str]:
    return [e["type"] for e in read_events(sup.run.root)]


def _without_warnings(monkeypatch, tmp_path, worker, **cfg):
    """The same run by an engine that writes no `budget.warning`."""
    with monkeypatch.context() as patch:
        patch.setattr(loop_mod.LoopSupervisor, "_warn_near_budgets",
                      lambda self: None)
        return _run_job(tmp_path, worker, **cfg)


def test_the_loop_warns_at_the_boundary_and_decides_as_before(
        tmp_path, clock, monkeypatch):
    worker = [_no_verdict, _no_verdict, _completes]
    sup, final = _run_job(tmp_path / "with", worker, iterations=5)
    without, final_without = _without_warnings(
        monkeypatch, tmp_path / "without", worker, iterations=5)

    assert _warnings(sup) == [_iterations(4, 5)]
    assert _sequence(sup)[-2:] == ["warn iterations", "start 5"]
    assert final == final_without
    assert [t for t in _types(sup) if t != "budget.warning"] == _types(without)


def test_a_run_that_reaches_neither_writes_the_events_of_today(
        tmp_path, clock, monkeypatch):
    sup, final = _run_job(tmp_path / "with", [_completes])
    without, _ = _without_warnings(monkeypatch, tmp_path / "without",
                                   [_completes])

    assert final == "succeeded", sup.run.read_status()
    assert "budgetWarned" not in sup.run.read_status()
    assert _types(sup) == _types(without)
