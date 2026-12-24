"""PRD v0.43 requirement A.5: a phased plan has no mid-plan review.

`_mid_plan_review_due` is false and the episode never runs when the
approach's plan declares phases, whatever `mid_plan_review` says; the phase
review that follows is untouched; an unphased plan keeps the episode; the
engine says so once per approach (`mid_plan_review.suppressed_phased`),
once across a restart.

The loop is driven with fake hats and no sleeps, like the phase review
dispatch tests."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import socket

import pytest

from ralphd.engine.loop import LoopSupervisor
from ralphd.engine.state import RunDir, atomic_write_json

from tests.conftest import ScriptedRunner, attach_runner, scripted_supervisor
from tests.component.judges.test_phase_review_dispatch import (
    _events, _init_workspace, _ok, _worker)
from tests.event_wait import scaled

_supervisor = scripted_supervisor(
    run_id="mid-plan-review-phased", run_root="run", workspace="workspace",
    iterations=40, max_approaches=1, vigilant=True, on_complete="exit",
    infra_outage_budget_s=1000.0, mid_plan_review=True,
    operator_input_needed_pause=False)

_CREDENTIAL_MARKERS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL")


@pytest.fixture(autouse=True)
def _offline_without_provider_credentials(monkeypatch):
    """Every case here runs with provider credentials absent and the network
    denied: a hat that is not scripted would have to reach a provider, so it
    fails loudly instead of passing on whatever the host happens to hold."""
    for name in list(os.environ):
        if any(m in name.upper() for m in _CREDENTIAL_MARKERS):
            monkeypatch.delenv(name, raising=False)

    real_connect = socket.socket.connect

    def deny(self, address):
        host = address[0] if isinstance(address, tuple) else None
        if host is not None and not ipaddress.ip_address(
                socket.gethostbyname(host)).is_loopback:
            raise OSError(f"network denied in this module: {host}")
        return real_connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", deny)


_TASKS = [("001", "one"), ("002", "one"), ("003", "one"), ("004", "two")]


def _plan(phased: bool):
    def plan(sup, prompt=""):
        proposal = {"version": 1, "tasks": [
            {"id": tid, "title": f"t{tid}", "successCriteria": f"criterion {tid}",
             **({"phase": ph} if phased else {})} for tid, ph in _TASKS]}
        if phased:
            proposal["phases"] = [
                {"id": "one", "title": "Phase one", "reviewFocus": "f1"},
                {"id": "two", "title": "Phase two", "reviewFocus": "f2"}]
        atomic_write_json(sup.run.root / "plan-proposal.json", proposal)
        return _ok(json.dumps({"proposal_path": "plan-proposal.json",
                               "summary": "planned"}))
    return plan


def _verify(sup, prompt=""):
    claimed = [t for t in sup.run.read_tasks()["tasks"]
               if t["status"] == "awaiting-validation"]
    return _ok(json.dumps({"task_id": claimed[0]["id"], "verdict": "verified"}))


class _Review:
    def __init__(self):
        self.kinds: list[str] = []

    def __call__(self, sup, prompt=""):
        if "SCOPED review episode" in prompt:
            self.kinds.append("mid-plan")
            return _ok(json.dumps({"verdict": "adjudicated"}))
        self.kinds.append("phase" if "## Phase review" in prompt else "final")
        return _ok(json.dumps({"verdict": "verified", "reason": "fine"}))


def _run(tmp_path, *, phased: bool, **cfg):
    root = tmp_path / "run"
    _init_workspace(tmp_path / "workspace")
    RunDir(root=root).update_status(state="starting")
    review = _Review()
    sup = _supervisor(
        tmp_path, {"planning": [_plan(phased)], "worker": [_worker],
                   "verify": [_verify], "review": [review]}, **cfg)
    final = asyncio.run(asyncio.wait_for(sup._run_job_core(), scaled(60)))
    return sup, final, review


def test_a_phased_plan_past_the_fraction_runs_its_phase_review_and_no_mid_plan_review(tmp_path):
    sup, final, review = _run(tmp_path, phased=True)
    assert final == "succeeded", sup.run.read_status()
    assert "phase" in review.kinds
    assert "mid-plan" not in review.kinds
    assert sup.run.read_status().get("midPlanReviewEpisodes") is None
    assert not [e for e in _events(sup, "phase")
                if e.get("midPlanReview")]
    assert len(_events(sup, "mid_plan_review.suppressed_phased")) == 1


def test_an_unphased_plan_still_runs_the_mid_plan_review(tmp_path):
    sup, final, review = _run(tmp_path, phased=False)
    assert final == "succeeded", sup.run.read_status()
    assert review.kinds.count("mid-plan") == 1
    assert sup.run.read_status().get("midPlanReviewEpisodes") == {"1": True}
    assert _events(sup, "mid_plan_review.suppressed_phased") == []


def test_mid_plan_review_due_is_false_on_a_phased_plan_whatever_the_fraction(tmp_path):
    sup = _supervisor(tmp_path, {})
    tasks = [{"id": str(i), "title": "t", "status": "validated",
              "successCriteria": "c"} for i in range(4)]
    assert sup._mid_plan_review_due({"tasks": tasks}) is True
    phased = {"tasks": [dict(t, phase="one") for t in tasks],
              "phases": [{"id": "one", "title": "P", "reviewFocus": "f"}]}
    assert sup._mid_plan_review_due(phased) is False


def test_a_restart_emits_no_second_suppression_event(tmp_path):
    sup, _final, _review = _run(tmp_path, phased=True)
    assert len(_events(sup, "mid_plan_review.suppressed_phased")) == 1
    # a fresh supervisor over the same run dir, same phased plan
    again = LoopSupervisor(sup.cfg, sup.run, sup.workspace)
    again._approach = 1
    asyncio.run(again._maybe_run_mid_plan_review_episode())
    assert len(_events(sup, "mid_plan_review.suppressed_phased")) == 1
    # a different approach is its own once
    again._approach = 2
    asyncio.run(again._maybe_run_mid_plan_review_episode())
    events = _events(sup, "mid_plan_review.suppressed_phased")
    assert [e["approach"] for e in events] == [1, 2]


def test_a_phased_plan_with_mid_plan_review_off_still_emits_one_suppression_event(tmp_path):
    sup, final, review = _run(tmp_path, phased=True, mid_plan_review=False)
    assert final == "succeeded", sup.run.read_status()
    assert "phase" in review.kinds
    assert "mid-plan" not in review.kinds
    assert sup.run.read_status().get("midPlanReviewEpisodes") is None
    events = _events(sup, "mid_plan_review.suppressed_phased")
    assert [e["approach"] for e in events] == [1]
    assert sup.run.read_status().get("midPlanReviewSuppressedPhased") == {"1": True}


def test_an_unphased_plan_with_mid_plan_review_off_emits_no_suppression_event(tmp_path):
    sup, final, review = _run(tmp_path, phased=False, mid_plan_review=False)
    assert final == "succeeded", sup.run.read_status()
    assert "mid-plan" not in review.kinds
    assert _events(sup, "mid_plan_review.suppressed_phased") == []
    assert sup.run.read_status().get("midPlanReviewSuppressedPhased") is None


@pytest.mark.parametrize("flag", [True, False])
def test_a_non_vigilant_phased_plan_emits_one_suppression_event(tmp_path, flag):
    # `vigilant` defaults off (JobConfig): no verify seam ever runs, yet the
    # phased approach still says once that it has no mid-plan review.
    sup, final, review = _run(tmp_path, phased=True, vigilant=False,
                              mid_plan_review=flag)
    assert final == "succeeded", sup.run.read_status()
    assert "phase" in review.kinds and "final" in review.kinds
    assert "mid-plan" not in review.kinds
    assert sup.run.read_status().get("midPlanReviewEpisodes") is None
    events = _events(sup, "mid_plan_review.suppressed_phased")
    assert [e["approach"] for e in events] == [1]
    assert sup.run.read_status().get("midPlanReviewSuppressedPhased") == {"1": True}


def test_a_non_vigilant_restart_into_the_worker_state_emits_no_second_event(tmp_path):
    sup, _final, _review = _run(tmp_path, phased=True, vigilant=False)
    assert len(_events(sup, "mid_plan_review.suppressed_phased")) == 1
    again = LoopSupervisor(sup.cfg, sup.run, sup.workspace)
    again._approach = 1
    # Only the entry into the worker state is under test: the restarted
    # supervisor keeps scripted hats and has no iteration budget left, so it
    # dispatches nothing. Left with the real harness and budget it spawned a
    # real child per pass and spun the hat tool server beside it, which timed
    # this test out on a loaded CI agent.
    attach_runner(again, ScriptedRunner({"worker": [_worker]}))
    again.budget_left = lambda: False
    asyncio.run(asyncio.wait_for(again._step_worker(), scaled(60)))
    assert again.runner.calls == {}
    assert len(_events(sup, "mid_plan_review.suppressed_phased")) == 1


def test_a_non_vigilant_unphased_plan_emits_no_suppression_event(tmp_path):
    sup, final, review = _run(tmp_path, phased=False, vigilant=False)
    assert final == "succeeded", sup.run.read_status()
    assert "mid-plan" not in review.kinds
    assert _events(sup, "mid_plan_review.suppressed_phased") == []
    assert sup.run.read_status().get("midPlanReviewSuppressedPhased") is None


@pytest.mark.parametrize("vigilant,flag", [(False, True), (False, False),
                                           (True, True), (True, False)])
def test_a_restart_into_the_worker_state_over_scripted_hats_emits_no_second_event(
        tmp_path, vigilant, flag):
    # The restarted supervisor is a fresh object over the SAME persisted run,
    # entered at the worker state with scripted hats only: it is never handed
    # a real harness, and it must not say it again, for any mix of the
    # `vigilant` and `mid_plan_review` settings.
    sup, _final, _review = _run(tmp_path, phased=True, vigilant=vigilant,
                                mid_plan_review=flag)
    assert [e["approach"] for e in
            _events(sup, "mid_plan_review.suppressed_phased")] == [1]
    again = LoopSupervisor(sup.cfg, sup.run, sup.workspace)
    again._approach = 1
    scripted = attach_runner(again, ScriptedRunner({"worker": [_worker]}))
    assert isinstance(again.runner, ScriptedRunner) and again.runner is scripted
    again.budget_left = lambda: False
    asyncio.run(asyncio.wait_for(again._step_worker(), scaled(60)))
    assert again.runner.calls == {}
    assert [e["approach"] for e in
            _events(sup, "mid_plan_review.suppressed_phased")] == [1]


def test_a_restart_into_a_later_approach_emits_that_approachs_own_event_once(tmp_path):
    sup, _final, _review = _run(tmp_path, phased=True, vigilant=False)
    for _ in range(2):
        again = LoopSupervisor(sup.cfg, sup.run, sup.workspace)
        again._approach = 2
        attach_runner(again, ScriptedRunner({"worker": [_worker]}))
        again.budget_left = lambda: False
        asyncio.run(asyncio.wait_for(again._step_worker(), scaled(60)))
        assert again.runner.calls == {}
    assert [e["approach"] for e in
            _events(sup, "mid_plan_review.suppressed_phased")] == [1, 2]


def test_this_module_runs_with_the_network_denied_and_no_provider_credentials():
    assert not [n for n in os.environ
                if any(m in n.upper() for m in _CREDENTIAL_MARKERS)]
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        with pytest.raises(OSError, match="network denied"):
            s.connect(("192.0.2.1", 9))
