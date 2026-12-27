"""v0.41 K.2: a run directory written by 0.40 loads and continues on 0.41.

Two committed fixtures (`tests/fixtures/compat_040/<case>/`, each a run
directory exactly as a 0.40 engine left it: `status.json` without a
`deadEnd` key, `tasks.json` and the iteration records) are copied out of the
tree and driven through the real `LoopSupervisor._run_job_core` with fake
hats and a fake clock:

1. `mid_worker`: killed in the worker phase with a task deferred by
   `deferredUntil` only; the worker loop continues over the same plan, the
   deferral is waited out and released by time, and the first VERIFIED ends
   the run;
2. `awaiting_input`: parked on a review's findings question; the park is
   kept as persisted (same question, same `expiresAt`) and an answer
   releases it.

Neither run meets a dead end: no `deadEnd` status key, no `dead_end.*` event
and no `resolver` hat call appear on 0.41.
"""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

from ralphd.engine import loop as loop_mod
from ralphd.engine.config import JobConfig
from ralphd.engine.loop import LoopSupervisor
from ralphd.engine.runner import IterationResult
from ralphd.engine.state import RunDir
from tests.conftest import (ScriptedRunner, _patch_sleep_for_this_test,
                            attach_runner)
from tests.event_wait import scaled

FIXTURES = Path(__file__).parent.parent.parent / "fixtures" / "compat_040"
NOW = 1_795_000_000.0          # before the fixtures' expiry
CASES = ("mid_worker", "awaiting_input")


def _ok(payload: dict) -> IterationResult:
    r = IterationResult(exit_code=0)
    r.final_text = json.dumps(payload)
    r.duration_s = 5.0
    r.usage = {"input": 1, "output": 1, "totalTokens": 2}
    return r


def _load(case: str, tmp_path: Path, monkeypatch, *, iterations: int = 30):
    """Copy the 0.40 run dir out of the tree and build the supervisor a
    fresh engine process would build over it."""
    root = tmp_path / case
    shutil.copytree(FIXTURES / case, root)
    config_dir = root / "config"
    config_dir.mkdir(exist_ok=True)
    monkeypatch.setattr(loop_mod, "CONFIG_DIR", config_dir)
    ws = tmp_path / "ws"
    ws.mkdir()
    sup = LoopSupervisor(
        JobConfig(run_id="legacy-040", iterations=iterations,
                  max_approaches=2, vigilant=False, on_complete="exit",
                  peer_verdict_gate=False, infra_retry_backoff_s=[0.0],
                  infra_retry_backoff_max_s=0.0, infra_outage_budget_s=0.0),
        RunDir(root=root), ws)
    sup._now_epoch = lambda: NOW                     # the fake clock
    _patch_sleep_for_this_test()      # the deferral wait never really sleeps
    sup._wait_out_backoff = lambda *a, **k: asyncio.sleep(0)  # type: ignore
    return sup


def _tasks(sup) -> dict:
    return {t["id"]: t["status"] for t in sup.run.read_tasks()["tasks"]}


def _bounded(coro, timeout: float = 30.0):
    return asyncio.run(asyncio.wait_for(coro, scaled(timeout)))


def _events(sup, prefix: str) -> list[dict]:
    log = sup.run.root / "events.jsonl"
    if not log.is_file():
        return []
    return [e for e in (json.loads(x) for x in log.read_text().splitlines()
                        if x.strip()) if str(e.get("type", "")).startswith(prefix)]


def _worker_hat(done: list):
    def hat(sup, prompt):
        assigned = [t["id"] for t in sup.run.read_tasks()["tasks"]
                    if t["status"] == "in-progress"]
        assert len(assigned) == 1, assigned
        done.append(assigned[0])
        return _ok({"verdict": "complete", "task_id": assigned[0]})
    return hat


def _scripted(sup, worker, reviews: list):
    def review(sup_, prompt):
        reviews.append(1)
        return _ok({"verdict": "verified"})
    return attach_runner(sup, ScriptedRunner({
        "worker": [worker], "review": [review]}))


def _no_dead_end(sup) -> None:
    assert "deadEnd" not in sup.run.read_status()
    assert _events(sup, "dead_end.") == []
    assert "resolver" not in sup.runner.calls          # type: ignore[attr-defined]


def test_the_fixtures_are_0_40_run_dirs_with_no_dead_end_state():
    for case in CASES:
        status = json.loads((FIXTURES / case / "status.json").read_text())
        assert status["engineVersion"] == "0.40.3"
        assert "deadEnd" not in status
        assert not (FIXTURES / case / "config").exists()
    tasks = json.loads((FIXTURES / "mid_worker" / "tasks.json").read_text())
    deferred = [t for t in tasks["tasks"] if t.get("deferredUntil")]
    assert [t["id"] for t in deferred] == ["003"]
    assert not {"untilTasks", "until", "deferredCondition"} & set(deferred[0])


def test_a_run_killed_mid_worker_with_a_time_deferred_task_continues_on_0_41(
        tmp_path, monkeypatch):
    sup = _load("mid_worker", tmp_path, monkeypatch)
    assert sup.iterations_used == 2           # numbering continues from disk
    done: list[str] = []
    reviews: list[int] = []
    _scripted(sup, _worker_hat(done), reviews)

    final = _bounded(sup._run_job_core())

    assert final == "succeeded"
    assert done == ["002", "003"]             # 001 was already completed
    assert len(reviews) == 1
    assert _tasks(sup) == {"001": "completed", "002": "completed",
                           "003": "completed"}
    # the persisted time deferral was waited out and released as on 0.40:
    # the record cleared, no `task.deferral_released`
    # a wait of two days also says `long_wait`, once, before it ends
    waits = _events(sup, "deferred_wait")
    assert [(w["type"], w["taskId"], w.get("reason"), w.get("boundedBy"))
            for w in waits] == [
        ("deferred_wait.operator_needed", "003", "long_wait", None),
        ("deferred_wait", "003", None, "until")]
    assert _events(sup, "task.deferral_released") == []
    deferred = [t for t in sup.run.read_tasks()["tasks"] if t["id"] == "003"][0]
    assert "deferredUntil" not in deferred and "deferredReason" not in deferred
    status = sup.run.read_status()
    assert status["verdict"] == "verified"
    assert status["iterationsUsed"] == 2 + 2 + 1
    assert sup.runner.phases_seen == ["worker", "worker", "review"]  # type: ignore[attr-defined]
    _no_dead_end(sup)


def test_an_awaiting_input_run_from_a_review_keeps_its_park_and_an_answer_releases_it(
        tmp_path, monkeypatch):
    sup = _load("awaiting_input", tmp_path, monkeypatch)
    saved = json.loads(
        (FIXTURES / "awaiting_input" / "status.json").read_text())
    assert saved["inputQuestion"]["judge"] == "review"
    seen: dict = {}

    async def wait(timeout_s: float) -> bool:
        if not seen:
            status = sup.run.read_status()
            seen.update(state=status["state"],
                        question=dict(status["inputQuestion"]),
                        reason=status["pauseReason"])
            sup.answer(waive=["F1"])                 # the operator answers
        return sup._pause.is_set()
    sup._wait_pause_event = wait                     # type: ignore[method-assign]
    reviews: list[int] = []
    _scripted(sup, _worker_hat([]), reviews)

    final = _bounded(sup._run_job_core())

    assert seen["state"] == "awaiting_input"
    assert seen["question"] == saved["inputQuestion"]
    assert seen["reason"] == "operator_input_needed"
    assert final == "succeeded"
    assert sup.run.read_status()["verdict"] == "verified"
    assert _events(sup, "input.timed_out") == []
    _no_dead_end(sup)
