"""v0.40 K.2: a 0.39 run directory with hat caps loads on this code and
continues, one test per state it can be persisted in.

The directories are written by hand in the shape 0.39 wrote them: a `spend` map
with no `providers` key, iteration records with a `model`, hat caps in
`job.yaml`, and no provider key anywhere. Hats are scripted with injected costs
and the CLI half drives the real `ralphctl` over an in-process docker, so no test
spends a dollar or waits out a clock.

* mid-worker: the engine reads the 0.39 counters, dispatches the worker its hat
  caps allow, adds to the counters it read, rebuilds the provider counters from
  the records' `model`, and ends on the hat cap exactly as 0.39 did;
* `exhausted` by a hat cap: `resume` is refused naming the cap, accepted after
  `budget --spend` lifts it, and the lifted run dispatches the hat again.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
import yaml
from tests.component.spend.test_budget_spend_provider import _docker_runs, _entry, _job_path, ctl  # noqa: F401
from tests.docker_boundary import InProcessCtl as Ctl

from ralphd.engine import spend_caps
from ralphd.engine.config import JobConfig
from ralphd.engine.state import RunDir
from tests.component.spend import test_spend_enforcement as enf
from tests.conftest import scripted_supervisor
from tests.event_wait import scaled

AIGW = "aigw-openai"
MODELS = {"planning": f"{AIGW}/gpt-5", "worker": f"{AIGW}/gpt-5",
          "review": f"{AIGW}/gpt-5"}

# 0.39's `spend` map: hat counters only, no `providers`
SPEND_039 = {"overall": {"planning": 0.1, "worker": 0.6, "total": 0.7},
             "byApproach": {"1": {"planning": 0.1, "worker": 0.6, "total": 0.7}}}
TASKS_039 = [{"id": "001", "title": "task 001", "successCriteria": "works",
              "status": "in-progress", "priority": 1}]

sup_for = scripted_supervisor(
    run_id="compat-039", iterations=60, vigilant=False, on_complete="exit",
    infra_outage_budget_s=1000.0)


def _write_039_run_dir(root: Path, state: str, **status) -> None:
    """A run directory as 0.39 left it: records with a `model`, `spend` with no
    `providers`, and no provider counter anywhere."""
    for n, (phase, cost) in enumerate([("planning", 0.1), ("worker", 0.6)], 1):
        d = root / "iterations" / f"{n:04d}"
        d.mkdir(parents=True)
        (d / "meta.json").write_text(json.dumps({
            "number": n, "phase": phase, "approach": 1, "model": MODELS[phase],
            "endedAt": "2026-01-01T00:00:00Z", "usage": {"costUSD": cost}}))
    (root / "status.json").write_text(json.dumps({
        "state": state, "approach": 1, "phase": "worker", "spend": SPEND_039,
        **status}))


def _events(root: Path, type_: str) -> list[dict]:
    rows = [json.loads(x) for x in (root / "events.jsonl").read_text().splitlines()
            if x.strip()]
    return [e for e in rows if e["type"] == type_]


def _continue(root: Path, caps: dict, handlers: dict):
    sup = sup_for(root, handlers, models=dict(MODELS), spend_caps=caps,
                  max_approaches=1, tasks=[dict(t) for t in TASKS_039], approach=1)
    final = asyncio.run(asyncio.wait_for(sup._run_job_core(), scaled(120)))
    return sup, final, json.loads((root / "status.json").read_text())


def test_a_039_run_dir_mid_worker_continues_under_its_hat_caps(tmp_path):
    root = tmp_path / "run"
    _write_039_run_dir(root, "running", exhaustedBudget=None)
    assert "providers" not in RunDir(root).read_status()["spend"]
    caps = enf._caps(overall={"worker": 1.0, "total": 5.0})

    sup, final, status = _continue(root, caps, {"worker": [enf._work(0.6)]})

    # the worker is dispatched once under its cap, then refused: 0.39's behaviour
    assert sup.runner.calls["worker"] == 1
    assert final == "exhausted" and status["exhaustedBudget"] == "spend:worker"
    # the counters 0.39 wrote are carried on, never re-derived
    assert status["spend"]["overall"] == {
        "planning": pytest.approx(0.1), "worker": pytest.approx(1.2),
        "total": pytest.approx(1.3)}
    assert status["spend"]["byApproach"]["1"]["worker"] == pytest.approx(1.2)
    # the provider counters are rebuilt from the records' model, then carried on
    assert status["spend"]["providers"]["overall"][AIGW] == pytest.approx(1.3)
    assert status["spend"]["providers"]["byApproach"]["1"][AIGW] == pytest.approx(1.3)
    # the events are 0.39's: a hat cap names its hat and has no `kind`
    (warning,) = _events(root, "spend.warning")
    (exhausted,) = _events(root, "spend.exhausted")
    for event in (warning, exhausted):
        assert event["hat"] == "worker" and event["level"] == "overall"
        assert "kind" not in event and "provider" not in event
    assert exhausted["action"] == "exhausted" and exhausted["refusedHat"] == "worker"
    assert [e["line"] for e in spend_caps.run_entries(sup.cfg, status)] == [
        "worker  $1.20 / $1 overall", "total   $1.30 / $5 overall"]


def test_a_039_run_dir_exhausted_by_a_hat_cap_is_resumable_after_budget_spend(
        ctl: Ctl, tmp_path):  # noqa: F811
    res = ctl.run("start", "--prd", str(ctl.prd), "--llm", "none", "--run-id",
                  "compat", "--model", f"{AIGW}/gpt-5", "--spend-cap", "worker=1",
                  "--spend-cap", "total=30")
    assert res.returncode == 0, res.stderr
    rdir = next(ctl.tmp.glob("**/runs/compat"))
    _write_039_run_dir(rdir, "exhausted", exhaustedBudget="spend:worker",
                       spend={**SPEND_039, "overall": {
                           "planning": 0.1, "worker": 1.2, "total": 1.3}})
    started = len(_docker_runs(ctl))

    refused = ctl.run("resume", "compat")
    assert refused.returncode == 2, refused.stderr
    assert "overall cap on worker: $1.20 spent of $1" in refused.stderr
    assert "cap on total" not in refused.stderr
    assert len(_docker_runs(ctl)) == started, "a refused resume starts no container"

    lifted = ctl.run("budget", "compat", "--spend", "worker=+2")
    assert lifted.returncode == 0, lifted.stderr
    assert lifted.stdout.strip() == "spend cap worker: $1 -> $3"
    accepted = ctl.run("resume", "compat")
    assert accepted.returncode == 0, accepted.stderr
    assert len(_docker_runs(ctl)) == started + 1

    # the lifted caps, read back from job.yaml, dispatch the hat again
    caps = JobConfig.load(_job_path(ctl, "compat")).spend_caps
    assert caps["overall"]["worker"] == _entry(3.0, "budget")
    root = tmp_path / "engine"
    _write_039_run_dir(root, "exhausted", exhaustedBudget="spend:worker",
                       spend={**SPEND_039, "overall": {
                           "planning": 0.1, "worker": 1.2, "total": 1.3}})
    sup, final, status = _continue(root, caps, {"worker": [enf._work(0.9)]})
    assert sup.runner.calls["worker"] == 2, "the hat was not dispatched again"
    assert final == "exhausted" and status["exhaustedBudget"] == "spend:worker"
    assert status["spend"]["overall"]["worker"] == pytest.approx(3.0)
    assert yaml.safe_load(_job_path(ctl, "compat").read_text())["spend_caps"] == caps
