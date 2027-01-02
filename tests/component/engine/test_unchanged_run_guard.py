"""v0.41 K.1: a run that hits no dead end and defers only by time is unchanged.

An 0.40-shaped run (two tasks, the second deferred behind a `deferredUntil`
only, vigilant verification, one review) is driven through the real
`LoopSupervisor._run_job_core` with scripted hats and a trace is taken of what
the engine did: the hats in the order they were dispatched, every event with
its volatile fields (ids, timestamps, run-local paths, versions) normalised
away, and the sequence of `status.json` publications.

`tests/fixtures/unchanged_run_040/trace.json` holds that trace as an 0.40
engine produced it (the same scenario, run on the 0.40.3 tree). The run on
0.41 must reproduce it exactly:

* the same hats in the same order;
* identical events (a `task` event's additive v0.42 `approach` stamp aside,
  like `tsEpoch`), less the one that 0.40 wrote ahead of each verifier as it
  looked for petitions to put to a judge, which nothing does since v0.46
  (R2.4): the time-only deferral is
  released as on 0.40, with no `task.deferral_released`;
* identical `status.json` publications, and a final status that carries no
  `deadEnd` key (the one additive check), no `dead_end.*` event, and no
  `resolver` hat call.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

from ralphd.engine.runner import IterationResult
from ralphd.engine.state import RunDir, atomic_write_json, utc_from_epoch
from tests.conftest import scripted_supervisor
from tests.event_wait import scaled

GOLDEN = (Path(__file__).parent.parent.parent / "fixtures"
          / "unchanged_run_040" / "trace.json")

# keys whose values differ between two runs of the same scenario
VOLATILE = {"id", "ts", "tsEpoch", "engineVersion", "waitedS"}
STAMPS = {"until", "deadlineAt", "sleptUntil"}
STATUS_KEYS = ("state", "phase", "verdict", "reason", "pauseReason",
               "approach", "iteration", "iterationsUsed")


def _ok(payload: dict) -> IterationResult:
    r = IterationResult(exit_code=0)
    r.final_text = "done\n" + json.dumps(payload)
    r.duration_s = 5.0
    r.usage = {"input": 10, "output": 5, "totalTokens": 15}
    return r


def _ids(sup, status: str) -> list[str]:
    return [t["id"] for t in sup.run.read_tasks()["tasks"]
            if t["status"] == status]


def _worker(sup, prompt):
    return _ok({"verdict": "complete", "task_id": _ids(sup, "in-progress")[0]})


def _verify(sup, prompt):
    return _ok({"verdict": "verified",
                "task_id": _ids(sup, "awaiting-validation")[0]})


def _review(sup, prompt):
    return _ok({"verdict": "verified"})


def _normalise(event: dict, root: Path) -> dict:
    out = {}
    for key, value in event.items():
        if key in VOLATILE:
            continue
        if key == "approach" and event.get("type") == "task":
            continue            # v0.42, additive: which approach recorded the move
        if key in STAMPS and value is not None:
            value = "<timestamp>"
        if isinstance(value, str):
            value = value.replace(str(root), "<run>")
            value = re.sub(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", "<timestamp>",
                           value)
        out[key] = value
    return out


def trace_of_the_scenario(root: Path, monkeypatch) -> dict:
    """Run the scenario under `root` and return what the engine did."""
    RunDir(root=root).update_status(state="starting")
    sup = scripted_supervisor(
        run_id="unchanged-guard", iterations=15, max_approaches=1,
        vigilant=True, on_complete="exit", infra_outage_budget_s=1000.0)(
        root, {"worker": [_worker], "verify": [_verify],
               "review": [_review]}, job_timeout_s=3600)
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": [
        {"id": "001", "title": "first", "status": "pending",
         "successCriteria": "the first thing is done"},
        {"id": "002", "title": "second, deferred by time only",
         "status": "pending", "dependsOn": ["001"],
         "successCriteria": "the second thing is done",
         "deferredUntil": utc_from_epoch(sup._now_epoch() + 2),
         "deferredReason": "waiting on a gated window"}]})
    sup.iterations_used = 1

    publications: list[dict] = []
    real_update = RunDir.update_status

    def spy(self, **patch):
        status = real_update(self, **patch)
        row = {k: status.get(k) for k in STATUS_KEYS}
        if not publications or publications[-1] != row:
            publications.append(row)
        return status
    monkeypatch.setattr(RunDir, "update_status", spy)

    final = asyncio.run(asyncio.wait_for(sup._run_job_core(), scaled(30.0)))
    events = [json.loads(x) for x in
              (root / "events.jsonl").read_text().splitlines() if x.strip()]
    status = sup.run.read_status()
    return {
        "final": final,
        "hats": list(sup.runner.phases_seen),          # type: ignore[attr-defined]
        "events": [_normalise(e, root) for e in events],
        "statusPublications": publications,
        "finalStatus": {k: status.get(k) for k in STATUS_KEYS},
        "finalStatusKeys": sorted(set(status) - VOLATILE),
        "statusHasDeadEnd": "deadEnd" in status,
    }


def _less_the_looks_for_petitions(events: list[dict]) -> list[dict]:
    return [e for e, then in zip(events, [*events[1:], {}])
            if not (e["type"] == "petitions_paths_read"
                    and (then.get("type"), then.get("phase")) == (
                        "iteration.start", "verify"))]


def test_a_no_dead_end_time_deferral_run_matches_the_0_40_trace(
        tmp_path, monkeypatch):
    golden = json.loads(GOLDEN.read_text())
    got = trace_of_the_scenario(tmp_path / "run", monkeypatch)

    assert got["final"] == golden["final"] == "succeeded"
    assert got["hats"] == golden["hats"] == [
        "worker", "verify", "worker", "verify", "review"]
    assert "resolver" not in got["hats"]

    assert got["events"] == _less_the_looks_for_petitions(golden["events"])
    assert not [e for e in got["events"]
                if e["type"] == "task.deferral_released"]
    assert not [e for e in got["events"]
                if e["type"].startswith("dead_end.")]

    assert got["statusPublications"] == golden["statusPublications"]
    assert got["finalStatus"] == golden["finalStatus"]
    assert got["statusHasDeadEnd"] is False
    # the status of an 0.40 run carries exactly the keys 0.40 wrote
    assert got["finalStatusKeys"] == golden["finalStatusKeys"]
