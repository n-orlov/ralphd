"""v0.40 (#325, B.2/B.3): provider spend caps are enforced before every
dispatch, with a fixed ordering, replan and exhaustion.

The engine is driven with scripted runners (fake hats) whose iterations return
injected costs, so no test spends a real dollar or waits out a clock.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from ralphd.engine import spend_caps
from ralphd.engine.loop import _SpendCapSpent
from ralphd.engine.runner import IterationResult
from ralphd.engine.state import RunDir, atomic_write_json
from tests.conftest import make_supervisor, scripted_supervisor

_AIGW = "aigw-openai"
_MODELS = {"planning": "anthropic/claude-opus-5", "worker": "aigw-openai/gpt-5",
           "review": "anthropic/claude-opus-5"}


def _usage_result(text: str, cost: float = 0.0) -> IterationResult:
    r = IterationResult(exit_code=0)
    r.final_text = text
    r.duration_s = 5.0
    r.usage = {"input": 10, "output": 5, "totalTokens": 15, "costUSD": cost}
    return r


def _plan(cost: float = 0.0):
    def step(sup, prompt=""):
        atomic_write_json(sup.run.root / "plan-proposal.json", {
            "version": 1, "tasks": [{"id": "001", "title": "task 001",
                                     "successCriteria": "task 001 works"}]})
        return _usage_result("planned\n" + json.dumps(
            {"proposal_path": "plan-proposal.json", "summary": "planned"}), cost)
    return step


def _work(cost: float):
    return lambda sup, prompt="": _usage_result("still working on it", cost)


def _caps(**levels) -> dict:
    return {level: {key: {"usd": usd, "source": "flag"}
                    for key, usd in entries.items()}
            for level, entries in levels.items()}


_supervisor = scripted_supervisor(
    run_id="spend-prov-enforce", iterations=60, vigilant=False,
    on_complete="exit", infra_outage_budget_s=1000.0,
    # v0.41 C: `pause` keeps the 0.40 stagnation handling these pins describe,
    # with no resolver step to script (covering node for `resolve`:
    # tests/component/engine/test_dead_end_triggers.py)
    dead_end="pause")


def _run(tmp_path, handlers, **cfg):
    root = tmp_path / "run"
    sup = _supervisor(root, handlers, models=dict(_MODELS), **cfg)
    RunDir(root=root).update_status(state="starting")
    final = asyncio.run(asyncio.wait_for(sup._run_job_core(), 120))
    return sup, final, json.loads((root / "status.json").read_text())


def _events(sup, type_: str) -> list[dict]:
    path = Path(sup.run.root) / "events.jsonl"
    rows = [json.loads(x) for x in path.read_text().splitlines() if x.strip()]
    return [e for e in rows if e.get("type") == type_]


class _Costed:
    """A fake runner: each dispatch returns the next injected cost, and the
    model ref it was dispatched with is recorded."""

    def __init__(self, costs):
        self.costs = list(costs)
        self.models: list[str] = []
        self.running = False

    def interrupt(self) -> bool:
        return self.running

    async def run(self, prompt, transcript, **kw) -> IterationResult:
        self.models.append(kw.get("model"))
        r = IterationResult(exit_code=0)
        r.final_text = "not json"
        r.duration_s = 0.01
        r.usage = {"costUSD": self.costs.pop(0) if self.costs else 0.0}
        return r


_CFG = dict(run_id="spend-prov-direct", status={"state": "running"},
            iterations=40, max_approaches=3, vigilant=False, on_complete="exit",
            infra_retry_backoff_s=[0.0], infra_retry_backoff_max_s=0.0,
            infra_outage_budget_s=1000.0)


def _direct(tmp_path, costs, **cfg):
    return make_supervisor(tmp_path / "run", _Costed(costs),
                           **{**_CFG, "models": dict(_MODELS), **cfg})


def _refused(sup, phase="worker", **kw):
    """The `_SpendCapSpent` a dispatch of `phase` is refused with, else None."""
    try:
        asyncio.run(sup.run_iteration(phase, **kw))
    except _SpendCapSpent as exc:
        return exc
    return None


# -- (1) an overall provider cap ends the run ----------------------------------

def test_a_spent_overall_provider_cap_ends_the_run_exhausted_and_no_hat_on_that_provider_runs_again(
        tmp_path):
    sup, final, status = _run(
        tmp_path, {"planning": [_plan(0.1)], "worker": [_work(0.6)]},
        spend_caps=_caps(overall={_AIGW: 1.0}), max_approaches=3)
    assert final == "exhausted", status
    assert status["exhaustedBudget"] == f"spend:{_AIGW}"
    assert f"spend:{_AIGW}" in status["reason"]
    # planning is on anthropic: it ran. Two aigw-openai iterations took the
    # provider to $1.20; the third was refused.
    assert sup.runner.calls == {"planning": 1, "worker": 2}
    assert status["spend"]["providers"]["overall"][_AIGW] == 1.2
    [event] = _events(sup, "spend.exhausted")
    assert (event["hat"], event["level"], event["cap"], event["spend"],
            event["action"], event["refusedHat"]) == (
        _AIGW, "overall", 1.0, 1.2, "exhausted", "worker")


def test_a_hat_on_another_provider_keeps_running_until_the_overall_provider_cap_is_spent(
        tmp_path):
    sup = _direct(tmp_path, [0.6, 0.5, 0.6, 0.5, 0.6],
                  spend_caps=_caps(overall={_AIGW: 1.0}))
    ran = []
    for phase in ("worker", "review", "worker", "review", "worker", "review"):
        refused = _refused(sup, phase)
        ran.append((phase, refused is None))
        if refused is not None:
            assert refused.cap.reason == f"spend:{_AIGW}"
    assert ran == [("worker", True), ("review", True), ("worker", True),
                   ("review", True), ("worker", False), ("review", True)]
    assert sup.runner.models == [_MODELS["worker"], _MODELS["review"],
                                 _MODELS["worker"], _MODELS["review"],
                                 _MODELS["review"]]


# -- (2) a per-approach provider cap replans, or ends the run on the last ------

def test_a_spent_per_approach_provider_cap_archives_the_approach_and_replans_with_a_fresh_provider_counter(
        tmp_path):
    seen: dict = {}

    def second_plan(sup, prompt=""):
        seen["spend"] = json.loads(json.dumps(sup.run.read_spend()))
        seen["approach"] = sup.run.read_status()["approach"]
        return _plan(0.0)(sup, prompt)

    sup, final, status = _run(
        tmp_path, {"planning": [_plan(0.0), second_plan],
                   "worker": [_work(0.6)]},
        spend_caps=_caps(per_approach={_AIGW: 1.0}), max_approaches=2)
    assert seen["approach"] == 2
    assert seen["spend"]["providers"]["overall"][_AIGW] == 1.2
    assert seen["spend"]["providers"]["byApproach"].get("2", {}) == {}
    assert (Path(sup.run.root) / "approaches" / "01").is_dir()
    assert [(e["hat"], e["level"], e["action"])
            for e in _events(sup, "spend.exhausted")] == [
        (_AIGW, "per_approach", "replan"), (_AIGW, "per_approach", "exhausted")]
    assert final == "exhausted"
    assert status["exhaustedBudget"] == f"spend:{_AIGW}:approach"
    # approach 2 ran two worker iterations of its own before it was refused
    assert sup.runner.calls == {"planning": 2, "worker": 4}
    assert status["spend"]["providers"]["overall"][_AIGW] == 2.4
    assert status["spend"]["providers"]["byApproach"]["2"][_AIGW] == 1.2


def test_a_spent_per_approach_provider_cap_on_the_last_approach_ends_the_run_exhausted(
        tmp_path):
    sup, final, status = _run(
        tmp_path, {"planning": [_plan(0.0)], "worker": [_work(0.6)]},
        spend_caps=_caps(per_approach={_AIGW: 1.0}), max_approaches=1)
    assert final == "exhausted", status
    assert status["exhaustedBudget"] == f"spend:{_AIGW}:approach"
    assert not (Path(sup.run.root) / "approaches" / "01").exists()
    assert sup.runner.calls["worker"] == 2
    [event] = _events(sup, "spend.exhausted")
    assert (event["hat"], event["level"], event["action"]) == (
        _AIGW, "per_approach", "exhausted")


# -- (3) which spent cap is reported -------------------------------------------

_SPENT = {"overall": {"worker": 5.0, "total": 5.0},
          "byApproach": {"1": {"worker": 5.0, "total": 5.0}},
          "providers": {"overall": {_AIGW: 5.0},
                        "byApproach": {"1": {_AIGW: 5.0}}}}


_EVERY = {"overall": ["worker", _AIGW, "total"],
          "per_approach": ["worker", _AIGW, "total"]}


@pytest.mark.parametrize("caps, order", [
    # all six spent: overall before per-approach, then hat, provider, total
    (_EVERY, [("worker", "overall"), (_AIGW, "overall"), ("total", "overall"),
              ("worker", "per_approach"), (_AIGW, "per_approach"),
              ("total", "per_approach")]),
    # overall before per-approach, whatever the key
    ({"overall": [_AIGW], "per_approach": ["worker", "total"]},
     [(_AIGW, "overall"), ("worker", "per_approach"), ("total", "per_approach")]),
    ({"overall": ["total"], "per_approach": ["worker", _AIGW]},
     [("total", "overall"), ("worker", "per_approach"),
      (_AIGW, "per_approach")]),
    # within a level: hat, then provider, then total
    ({"overall": ["worker", _AIGW, "total"]},
     [("worker", "overall"), (_AIGW, "overall"), ("total", "overall")]),
    ({"per_approach": [_AIGW, "total"]},
     [(_AIGW, "per_approach"), ("total", "per_approach")]),
])
def test_when_a_hat_cap_and_a_provider_cap_are_both_spent_the_reported_cap_follows_the_fixed_order(
        tmp_path, caps, order):
    sup = _direct(tmp_path, [0.0], status={"state": "running", "approach": 1},
                  spend_caps=_caps(**{lvl: {k: 1.0 for k in keys}
                                      for lvl, keys in caps.items()}),
                  max_approaches=1)
    sup.run.update_status(spend=json.loads(json.dumps(_SPENT)))
    reported = []
    while (refused := _refused(sup)) is not None:
        key, level = refused.cap.hat, refused.cap.level
        assert refused.cap.reason == spend_caps.exhausted_reason(key, level)
        reported.append((key, level))
        del sup.cfg.spend_caps[level][key]      # lift it; the next one shows
    assert reported == order
    assert sup.runner.models == [_MODELS["worker"]]


# -- (4) the provider checked is that of the ref about to be dispatched --------

_TIERS = {"worker": {"hard": {"model": "anthropic/claude-opus-5"},
                     "normal": {"model": "aigw-openai/gpt-5"}}}


def test_the_provider_checked_for_a_tiered_hat_is_that_of_the_tier_leaf(tmp_path):
    sup = _direct(tmp_path, [0.5, 0.5, 0.5], model_tiers=_TIERS,
                  models={"worker": "aigw-openai/gpt-5"},
                  spend_caps=_caps(overall={"anthropic": 1.0}))
    assert _refused(sup, tier="hard") is None       # anthropic: $0.5 of $1
    assert _refused(sup, tier="normal") is None     # the cap is not on aigw
    assert _refused(sup, tier="hard") is None       # anthropic: $1.0 of $1
    spent = _refused(sup, tier="hard")
    assert spent is not None and spent.cap.reason == "spend:anthropic"


def test_a_leaf_on_the_capped_provider_is_refused_while_the_base_model_of_the_hat_is_not(
        tmp_path):
    sup = _direct(tmp_path, [0.5, 0.5], model_tiers=_TIERS,
                  models={"worker": "aigw-openai/gpt-5"},
                  spend_caps=_caps(overall={"anthropic": 0.5}))
    assert _refused(sup, tier="hard") is None
    assert _refused(sup, tier="hard") is not None
    assert _refused(sup, tier="normal") is None
    assert sup.runner.models == ["anthropic/claude-opus-5", "aigw-openai/gpt-5"]


def test_a_hat_moved_to_another_provider_and_resumed_counts_under_the_new_one_and_keeps_its_old_spend_with_the_old_one(
        tmp_path):
    caps = _caps(overall={_AIGW: 1.0, "anthropic": 1.0})
    first = _direct(tmp_path, [0.6], spend_caps=caps)
    assert _refused(first) is None
    assert first.run.read_spend()["providers"]["overall"] == {_AIGW: 0.6}
    # job.yaml now puts the worker on anthropic; the run resumes
    resumed = _direct(tmp_path, [0.6, 0.6, 0.6], spend_caps=caps,
                      models={**_MODELS, "worker": "anthropic/claude-opus-5"})
    assert _refused(resumed) is None
    assert _refused(resumed) is None
    providers = resumed.run.read_spend()["providers"]["overall"]
    assert providers == {_AIGW: 0.6, "anthropic": 1.2}
    # the new provider's cap is spent; the old one's is not, and keeps its $0.6
    spent = _refused(resumed)
    assert spent is not None and spent.cap.reason == "spend:anthropic"
    assert resumed.runner.models == ["anthropic/claude-opus-5"] * 2


# -- a side call checks the provider of the model it actually runs on ------------

_SIDE_MODELS = {**_MODELS, "router": "anthropic/claude-opus-5"}


def _side_refused(sup, call):
    try:
        asyncio.run(call)
    except _SpendCapSpent as exc:
        return exc
    return None


def test_a_router_call_is_held_to_the_routers_provider_not_the_workers(tmp_path):
    # the router sits on anthropic, the worker on aigw-openai
    sup = _direct(tmp_path, [0.0, 0.0], models=dict(_SIDE_MODELS),
                  spend_caps=_caps(overall={_AIGW: 0.5, "anthropic": 0.5}))
    sup.run.record_spend(1, "worker", {"costUSD": 0.5}, amount=None,
                         model="aigw-openai/gpt-5")
    # the aigw-openai cap is spent; the router's call goes to anthropic
    assert _side_refused(sup, sup._ask_router("pick an edge")) is None
    assert sup.runner.models == ["anthropic/claude-opus-5"]
    sup.run.record_spend(1, "router", {"costUSD": 0.5}, amount=None,
                         model="anthropic/claude-opus-5")
    spent = _side_refused(sup, sup._ask_router("pick an edge"))
    assert spent is not None and spent.cap.reason == "spend:anthropic"
    assert sup.runner.models == ["anthropic/claude-opus-5"]


def test_a_contract_re_ask_is_held_to_the_provider_of_the_hat_that_owns_the_contract(
        tmp_path):
    sup = _direct(tmp_path, [0.0, 0.0, 0.0], models=dict(_SIDE_MODELS),
                  spend_caps=_caps(overall={_AIGW: 0.5}))
    sup.run.record_spend(1, "worker", {"costUSD": 0.5}, amount=None,
                         model="aigw-openai/gpt-5")
    # review is on anthropic: its re-ask is not held to the aigw-openai cap
    assert _side_refused(sup, sup._ask_contract_fix("review", ["x"], None)) is None
    # the router is on anthropic too
    assert _side_refused(sup, sup._ask_router("pick an edge")) is None
    # a worker re-ask runs on aigw-openai and is refused before a runner starts
    spent = _side_refused(sup, sup._ask_contract_fix("worker", ["x"], None))
    assert spent is not None and spent.cap.reason == "spend:aigw-openai"
    assert sup.runner.models == ["anthropic/claude-opus-5"] * 2


@pytest.mark.parametrize("doc", ["SPEC.md", "docs/solution-tech-spec.md"])
def test_the_spec_names_the_provider_a_side_call_is_checked_against(doc):
    text = " ".join((_ROOT / doc).read_text().split())
    assert "router's model for a router call" in text
    assert "contract" in text and "re-ask" in text
    assert "hat that owns the contract" in text or "contract-owning hat's model" in text


# -- the documents -----------------------------------------------------------------

_ROOT = Path(__file__).resolve().parent.parent.parent.parent


@pytest.mark.parametrize("doc", ["SPEC.md", "docs/solution-tech-spec.md"])
def test_the_spec_describes_the_provider_check_and_the_provider_exhausted_reasons(doc):
    text = " ".join((_ROOT / doc).read_text().split())
    assert "model ref about to be dispatched" in text
    assert "`spend:<provider>`" in text
    assert "`spend:<provider>:approach`" in text
    assert "overall before per-approach" in text
