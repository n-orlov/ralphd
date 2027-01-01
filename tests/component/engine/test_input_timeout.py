"""The `input_timeout_min` setting, and the park's clock.

A run parked in `awaiting_input` waits for `ralphctl answer` however long that
takes (PRD v0.46 R5.4): the timeout is the delay of the first reminder
(`test_reminder_series.py`) and nothing else. Everything here is driven with a
fake clock (`_now_epoch` and the `_wait_pause_event` seam move together) and
fake judges, so no test sleeps.

1. the setting: `input_timeout_min` defaults to 60, `ralphctl start
   --input-timeout`, the registry key and a template layer onto it, and
   `ralphctl budget --input-timeout N|+N` changes it live and in job.yaml;
2. the clock: no park has an expiry, the run deadline is frozen for the whole
   park, and a fresh engine process over a parked run keeps the same question.
"""

from __future__ import annotations

import asyncio
import json

import pytest
import yaml
from fastapi.testclient import TestClient
from tests.component.cli.test_cli_docker import Ctl, ctl, unix_sock  # noqa: F401  (fixtures)
from tests.component.cli.test_cli_resume import _seed_run

from ralphd.cli import main as cli_main
from ralphd.engine import state
from ralphd.engine.api import create_app
from ralphd.engine.config import JobConfig
from ralphd.engine.state import atomic_write_json, read_events
from tests.component.judges.test_rejection_ladder import (
    PARK_EDGE, _drive, _finding, _make, _status, _supervisor)
from tests.event_wait import scaled

__all__ = ["ctl", "unix_sock"]

T0 = 1_800_000_000.0   # the fake clock's start, an exact minute boundary
MIN = 60.0


class FakeClock:
    """`now()` is the supervisor's `_now_epoch`; its `_wait_pause_event`
    advances the clock by the whole wait instead of sleeping it."""

    def __init__(self, start: float = T0):
        self.t = start
        self.waits: list[float] = []

    def install(self, sup) -> "FakeClock":
        sup._now_epoch = lambda: self.t   # type: ignore[method-assign]

        async def wait(timeout_s: float) -> bool:
            self.waits.append(timeout_s)
            self.t += timeout_s
            return sup._pause.is_set()
        sup._wait_pause_event = wait      # type: ignore[method-assign]
        return self


def _parked(tmp_path, judge="review", *, rounds_spent=None, incurable=False,
            escalate=False, **cfg):
    """A supervisor parked in `awaiting_input` under a fake clock: on spent
    cure rounds unless it is an incurable finding or a reviewer escalation."""
    clock = FakeClock()
    if rounds_spent is None:
        rounds_spent = not (incurable or escalate)
    if rounds_spent:
        cfg.setdefault("cure_pass_ceiling", 1)
    sup = _make(tmp_path, judge, **cfg)
    clock.install(sup)
    if rounds_spent:
        sup.run.update_status(curePasses={"1": 1})
    outcome = _drive(sup, judge, [_finding(not incurable, "requirement A (#1)")],
                     escalate=escalate)
    assert outcome == ("advance", "paused", PARK_EDGE[judge]), outcome
    assert _status(sup)["state"] == "awaiting_input"
    return sup, clock


def _events(sup, kind: str) -> list[dict]:
    return [e for e in read_events(sup.run.root) if e.get("type") == kind]


def _run_paused(sup) -> tuple:
    """The parked step as the dispatch loop runs it: the edge it returns must
    be one the transition table declares from `paused`."""
    outcome = asyncio.run(asyncio.wait_for(sup._step_paused(), scaled(30)))
    if outcome[0] == "advance":
        assert sup._advance("paused", outcome[1], outcome[2]) == outcome[1]
    return outcome


# -- 1. the setting -------------------------------------------------------------

def test_the_default_input_timeout_is_sixty_minutes(tmp_path):
    assert JobConfig().input_timeout_min == 60


def test_a_job_yaml_value_sets_the_timeout(tmp_path):
    job = tmp_path / "job.yaml"
    job.write_text("input_timeout_min: 15\n")
    assert JobConfig.load(job).input_timeout_min == 15


@pytest.mark.parametrize("minutes", [0, 15, 60])
def test_no_park_has_an_expiry_or_names_an_outcome(tmp_path, minutes):
    sup, _clock = _parked(tmp_path, input_timeout_min=minutes)
    question = _status(sup)["inputQuestion"]
    assert question["expiresAt"] is None
    assert "onTimeout" not in question


def _job_yaml(ctl: Ctl, run_id: str) -> dict:
    return yaml.safe_load(
        (ctl.registry / "configs" / run_id / "job.yaml").read_text())


def _start(ctl: Ctl, run_id: str, *extra: str):
    res = ctl.run("start", "--prd", str(ctl.prd), "--llm", "none",
                  "--run-id", run_id, *extra)
    assert res.returncode == 0, res.stderr
    return _job_yaml(ctl, run_id)


def test_start_writes_the_default_timeout_to_job_yaml(ctl: Ctl):
    assert _start(ctl, "tst-it-default")["input_timeout_min"] == 60


def test_start_flag_beats_template_beats_registry_beats_default(ctl: Ctl):
    assert ctl.run("config", "set", "input_timeout_min", "45").returncode == 0
    assert _start(ctl, "tst-it-registry")["input_timeout_min"] == 45

    tdir = ctl.registry / "templates" / "slow"
    tdir.mkdir(parents=True)
    (tdir / "job.yaml").write_text(yaml.safe_dump({"input_timeout": 90}))
    (tdir / "prd.md").write_text("# T\n\nDo it.\n")
    assert _start(ctl, "tst-it-template",
                  "--template", "slow")["input_timeout_min"] == 90

    job = _start(ctl, "tst-it-flag", "--template", "slow",
                 "--input-timeout", "5")
    assert job["input_timeout_min"] == 5
    assert JobConfig.load(
        ctl.registry / "configs" / "tst-it-flag" / "job.yaml"
    ).input_timeout_min == 5


def test_start_input_timeout_zero_is_kept_and_a_negative_one_is_refused(ctl: Ctl):
    assert _start(ctl, "tst-it-zero", "--input-timeout", "0"
                  )["input_timeout_min"] == 0
    res = ctl.run("start", "--prd", str(ctl.prd), "--llm", "none",
                  "--run-id", "tst-it-neg", "--input-timeout", "-3")
    assert res.returncode == 2


def _client(sup):
    return TestClient(create_app(sup.cfg, sup.run, sup))


@pytest.mark.parametrize("spec,minutes", [("+30", 90), ("20", 20), ("0", 0)])
def test_budget_changes_the_timeout_live_and_leaves_the_question_alone(
        tmp_path, spec, minutes):
    sup, _clock = _parked(tmp_path)
    question = _status(sup)["inputQuestion"]
    with _client(sup) as client:
        resp = client.patch("/config/budget", json={"inputTimeoutMin": spec})

    assert resp.status_code == 200, resp.text
    assert resp.json()["inputTimeoutMin"] == minutes
    assert resp.json()["previousInputTimeoutMin"] == 60
    assert sup.cfg.input_timeout_min == minutes
    assert _status(sup)["inputQuestion"] == question
    assert [e["field"] for e in _events(sup, "budget_changed")] == [
        "inputTimeoutMin"]


def test_budget_input_timeout_is_persisted_to_the_runs_job_yaml(ctl: Ctl):
    rdir, cdir = _seed_run(ctl, "tst-it-budget")
    (rdir / "status.json").write_text(json.dumps({"state": "running"}))
    seen = []

    def api(run_id, method, path, body=None, **kw):
        seen.append((method, path, body))
        return {"inputTimeoutMin": 90, "previousInputTimeoutMin": 60}

    cli_main_api, cli_main.api = cli_main.api, api
    try:
        res = ctl.run("budget", "tst-it-budget", "--input-timeout", "+30")
    finally:
        cli_main.api = cli_main_api
    assert res.returncode == 0, res.stderr
    assert seen == [("PATCH", "/config/budget", {"inputTimeoutMin": "+30"})]
    assert _job_yaml(ctl, "tst-it-budget")["input_timeout_min"] == 90
    assert "60 min -> 90 min" in res.stdout


# -- 2. the clock ---------------------------------------------------------------

def test_the_run_deadline_is_frozen_for_the_whole_park(tmp_path):
    sup, clock = _parked(tmp_path)
    deadline, epoch = sup.deadline, sup._deadline_epoch

    async def operator():
        # the operator answers 25 minutes into the park
        while clock.t < T0 + 25 * MIN:
            await asyncio.sleep(0)
        sup.answer(cure_rounds=1)

    async def run():
        task = asyncio.create_task(operator())
        outcome = await sup._step_paused()
        await task
        return outcome

    async def wait(timeout_s):
        clock.t += 5 * MIN
        await asyncio.sleep(0)
        return sup._pause.is_set()
    sup._wait_pause_event = wait   # type: ignore[method-assign]
    outcome = asyncio.run(asyncio.wait_for(run(), scaled(30)))

    assert outcome[:2] == ("advance", "cure")
    parked_s = clock.t - T0
    assert parked_s >= 25 * MIN
    assert sup._deadline_epoch == pytest.approx(epoch + parked_s)
    assert sup.deadline == pytest.approx(deadline + parked_s)
    assert _status(sup)["pausedTotalS"] == pytest.approx(parked_s)


def test_a_fresh_engine_process_keeps_the_question_and_goes_on_waiting(tmp_path):
    first, clock = _parked(tmp_path)
    saved_question = dict(_status(first)["inputQuestion"])
    # the first process dies; its run dir is all a fresh process has
    atomic_write_json(first.run.root / "iterations" / "0001" / "meta.json",
                      {"phase": "worker", "endedAt": "2026-01-01T00:00:00Z"})
    atomic_write_json(first.run.tasks_file, {"version": 1, "tasks": [
        {"id": "001", "title": "t", "status": "validated",
         "successCriteria": ["c"]}]})

    second = _supervisor(tmp_path / "run", status=None, peer_verdict_gate=False,
                         cure_pass_ceiling=2)
    clock.t = T0 + 7 * 24 * 60 * MIN   # the container was down for a week
    clock.install(second)
    seen: dict = {}

    async def wait(timeout_s: float) -> bool:
        if not seen:
            status = second.run.read_status()
            seen.update(state=status["state"],
                        question=dict(status["inputQuestion"]),
                        reason=status["pauseReason"])
            second.answer(waive=["F1"])          # the operator answers
        return second._pause.is_set()
    second._wait_pause_event = wait   # type: ignore[method-assign]

    final = asyncio.run(asyncio.wait_for(second._run_job_core(), scaled(60)))

    assert seen["state"] == "awaiting_input"
    assert seen["question"] == saved_question
    assert seen["reason"] == PARK_EDGE["review"]
    assert final == "succeeded"


# -- no expiry: a secret park waits like any other -------------------------------

def test_the_wait_on_a_secret_park_ends_only_with_an_answer(tmp_path):
    sup, clock = _parked(tmp_path)
    question = dict(_status(sup)["inputQuestion"], kind="secret")
    sup.run.update_status(inputQuestion=question)
    turns = []

    async def wait(timeout_s: float) -> bool:
        turns.append(timeout_s)
        clock.t += 30 * 24 * 3600           # a month goes by per turn
        if len(turns) == 3:
            sup._pause.set()
        return sup._pause.is_set()
    sup._wait_pause_event = wait   # type: ignore[method-assign]

    asyncio.run(asyncio.wait_for(sup._wait_for_answer(), scaled(30)))

    assert len(turns) == 3


def test_the_pause_flag_is_still_a_job_yaml_key(tmp_path):
    job = tmp_path / "job.yaml"
    job.write_text("operator_input_needed_pause: false\n")
    assert JobConfig.load(job).operator_input_needed_pause is False
