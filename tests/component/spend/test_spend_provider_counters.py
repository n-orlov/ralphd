"""v0.40 (#325, B.1): the engine counts spend per provider, for the run so far
and for each approach, in status.json's `spend` key, beside the hat counters.

The engine is driven with a scripted runner (fake hats) whose iterations return
injected costs; no test spends a real dollar or waits out a clock.
"""

from __future__ import annotations

import asyncio
import json

from ralphd.engine import state
from ralphd.engine.runner import IterationResult
from ralphd.engine.state import RunDir
from tests.conftest import make_supervisor

_CFG = dict(run_id="spend-prov", status={"state": "running"}, iterations=20,
            max_approaches=2, vigilant=False, on_complete="exit",
            infra_retry_backoff_s=[0.0], infra_retry_backoff_max_s=0.0,
            infra_outage_budget_s=1000.0)

_MODELS = {"worker": "aigw-openai/gpt-5", "review": "amazon-bedrock/claude-5"}
_TIERS = {"worker": {"hard": {"model": "anthropic/claude-opus-5"},
                     "normal": {"model": "aigw-openai/gpt-5"}}}
_PRICING = {"models": {"anthropic/claude-opus-5": {"input": 15.0, "output": 75.0},
                       "anthropic/claude-haiku-5": {"input": 1.0, "output": 5.0}}}
_UNPRICED = {"input": 1_000_000, "output": 1_000_000, "totalTokens": 2_000_000,
             "costPriced": False}


class _Costed:
    def __init__(self, usages):
        self.usages = list(usages)
        self.running = False

    def interrupt(self) -> bool:
        return self.running

    async def run(self, prompt, transcript, **kw) -> IterationResult:
        r = IterationResult(exit_code=0)
        r.final_text = "not json"
        r.duration_s = 0.01
        r.usage = dict(self.usages.pop(0))
        return r


def _sup(tmp_path, usages, **cfg):
    return make_supervisor(tmp_path / "run", _Costed(usages),
                           **{**_CFG, "models": dict(_MODELS), **cfg})


def _spend(sup):
    return sup.run.read_status()["spend"]


def _providers(sup):
    return _spend(sup)["providers"]


def _meta_model(sup, n):
    meta = json.loads((sup.run.root / "iterations" / f"{n:04d}" / "meta.json")
                      .read_text())
    return meta["model"]


def test_counters_carry_a_per_provider_total_overall_and_per_approach_keyed_by_the_iterations_model(
        tmp_path):
    sup = _sup(tmp_path, [{"costUSD": 0.5}, {"costUSD": 0.25}, {"costUSD": 1.0}])
    asyncio.run(sup.run_iteration("worker"))
    asyncio.run(sup.run_iteration("review"))
    assert _meta_model(sup, 1) == "aigw-openai/gpt-5"
    assert _meta_model(sup, 2) == "amazon-bedrock/claude-5"
    assert _providers(sup) == {
        "overall": {"aigw-openai": 0.5, "amazon-bedrock": 0.25},
        "byApproach": {"1": {"aigw-openai": 0.5, "amazon-bedrock": 0.25}}}
    # the next approach's provider bucket starts at zero; the overall one carries on
    sup._approach = 2
    sup.run.update_status(approach=2)
    asyncio.run(sup.run_iteration("worker"))
    providers = _providers(sup)
    assert providers["byApproach"]["2"] == {"aigw-openai": 1.0}
    assert providers["byApproach"]["1"] == {"aigw-openai": 0.5, "amazon-bedrock": 0.25}
    assert providers["overall"] == {"aigw-openai": 1.5, "amazon-bedrock": 0.25}
    # the hat counters sit beside them, as on 0.39
    assert _spend(sup)["overall"] == {"worker": 1.5, "review": 0.25, "total": 1.75}


def test_tier_leaves_on_two_providers_each_count_under_their_own_provider(tmp_path):
    sup = _sup(tmp_path, [{"costUSD": 2.0}, {"costUSD": 0.5}, {"costUSD": 0.5}],
               model_tiers=_TIERS)
    asyncio.run(sup.run_iteration("worker", tier="hard"))
    asyncio.run(sup.run_iteration("worker", tier="normal"))
    asyncio.run(sup.run_iteration("worker", tier="hard"))
    assert [_meta_model(sup, n) for n in (1, 2, 3)] == [
        "anthropic/claude-opus-5", "aigw-openai/gpt-5", "anthropic/claude-opus-5"]
    assert _providers(sup)["overall"] == {"anthropic": 2.5, "aigw-openai": 0.5}
    assert _providers(sup)["byApproach"]["1"] == {"anthropic": 2.5, "aigw-openai": 0.5}
    # one hat, one hat counter: the tier leaf only picks the provider
    assert _spend(sup)["overall"]["worker"] == 3.0


def test_a_subscription_iteration_counts_at_its_list_equivalent_price_under_its_provider(
        tmp_path):
    usage = {"costUSD": 0.0, "costBasis": "subscription",
             "listEquivalentUSD": 3.25, "totalTokens": 1000}
    sup = _sup(tmp_path, [usage])
    asyncio.run(sup.run_iteration("review"))
    assert _providers(sup) == {"overall": {"amazon-bedrock": 3.25},
                               "byApproach": {"1": {"amazon-bedrock": 3.25}}}


def test_with_only_a_provider_cap_an_unpriced_iteration_is_charged_at_the_family_rate(
        tmp_path):
    caps = {"overall": {"anthropic": {"usd": 1000.0, "source": "flag"}},
            "per_approach": {"anthropic": {"usd": 1000.0, "source": "flag"}}}
    sup = _sup(tmp_path, [dict(_UNPRICED)], pricing=_PRICING, spend_caps=caps,
               models={"worker": "anthropic/claude-new-9"})
    asyncio.run(sup.run_iteration("worker"))
    events = [json.loads(x) for x in
              (sup.run.root / "events.jsonl").read_text().splitlines() if x.strip()]
    counted = [e for e in events if e.get("type") == "spend.unpriced"][0]["counted"]
    # 1M input at $15 + 1M output at $75: the dearest anthropic rate, never $0
    assert counted == 90.0
    assert _providers(sup) == {"overall": {"anthropic": counted},
                               "byApproach": {"1": {"anthropic": counted}}}


def test_an_unpriced_iteration_with_no_cap_at_all_still_counts_as_on_0_39(tmp_path):
    sup = _sup(tmp_path, [dict(_UNPRICED)], pricing=_PRICING,
               models={"worker": "anthropic/claude-new-9"})
    asyncio.run(sup.run_iteration("worker"))
    assert _providers(sup)["overall"] == {"anthropic": 0.0}
    assert _spend(sup)["overall"]["total"] == 0.0


def test_provider_counters_survive_resume_unchanged(tmp_path):
    sup = _sup(tmp_path, [{"costUSD": 0.5}, {"costUSD": 0.25}])
    asyncio.run(sup.run_iteration("worker"))
    asyncio.run(sup.run_iteration("review"))
    before = _spend(sup)
    assert before["providers"]["overall"] == {"aigw-openai": 0.5,
                                              "amazon-bedrock": 0.25}
    sup.resume()
    assert _spend(sup) == before
    reopened = RunDir(sup.run.root)
    assert reopened.seed_spend() is False
    assert reopened.read_spend() == before
    assert reopened.read_status()["spend"] == before


def _write_records(root, records, status):
    for n, (approach, phase, model, usage) in enumerate(records, start=1):
        d = root / "iterations" / f"{n:04d}"
        d.mkdir(parents=True)
        meta = {"number": n, "phase": phase, "approach": approach,
                "endedAt": "2026-01-01T00:00:00Z", "usage": usage}
        if model is not None:
            meta["model"] = model
        (d / "meta.json").write_text(json.dumps(meta))
    (root / "status.json").write_text(json.dumps(status))


_RECORDS = [(1, "worker", "aigw-openai/gpt-5", {"costUSD": 1.5}),
            (1, "review", "amazon-bedrock/claude-5", {"costUSD": 0.5}),
            (1, "worker.hard", "anthropic/claude-opus-5",
             {"costUSD": 0.0, "costBasis": "subscription", "listEquivalentUSD": 2.0}),
            (2, "worker", "aigw-openai/gpt-5", {"costUSD": 0.75}),
            (2, "planning", None, {"costUSD": 0.25})]
_REBUILT = {"overall": {"aigw-openai": 2.25, "amazon-bedrock": 0.5, "anthropic": 2.0},
            "byApproach": {"1": {"aigw-openai": 1.5, "amazon-bedrock": 0.5,
                                 "anthropic": 2.0},
                           "2": {"aigw-openai": 0.75}}}


def test_a_run_dir_with_no_spend_key_loads_with_provider_counters_rebuilt_from_model(
        tmp_path):
    root = tmp_path / "old"
    _write_records(root, _RECORDS, {"state": "paused", "approach": 2})
    run = RunDir(root)
    assert "spend" not in run.read_status()
    assert run.read_spend()["providers"] == _REBUILT
    # a record with no model counts under no provider, its hat counters unchanged
    assert run.read_spend()["overall"]["planning"] == 0.25
    assert run.seed_spend() is True
    assert run.read_status()["spend"]["providers"] == _REBUILT


def test_a_039_spend_map_without_provider_counters_has_them_rebuilt_and_persisted(
        tmp_path):
    legacy = {"overall": {"worker": 9.0, "total": 9.0},
              "byApproach": {"1": {"worker": 9.0, "total": 9.0}}}
    root = tmp_path / "old"
    _write_records(root, _RECORDS, {"state": "paused", "approach": 2,
                                    "spend": legacy})
    run = RunDir(root)
    spend = run.read_spend()
    assert spend["providers"] == _REBUILT
    assert spend["overall"] == legacy["overall"]
    assert run.seed_spend() is True
    assert run.read_status()["spend"]["providers"] == _REBUILT
    assert run.read_status()["spend"]["overall"] == legacy["overall"]
    assert run.seed_spend() is False


_FIXTURE_039 = {
    "overall": {"verify": 2.0, "review": 1.5, "total": 3.5},
    "byApproach": {"1": {"verify": 2.0, "review": 1.5, "total": 3.5}}}


def test_a_fixed_039_spend_fixture_keeps_every_legacy_key_and_value_beside_the_provider_totals(
        tmp_path):
    root = tmp_path / "run"
    # records whose costs differ from the fixture: the legacy values are what
    # status.json says, never re-derived
    _write_records(root, [(1, "verify", "aigw-openai/gpt-5", {"costUSD": 0.1}),
                          (1, "review", "amazon-bedrock/claude-5", {"costUSD": 0.2})],
                   {"state": "running", "approach": 1,
                    "spend": json.loads(json.dumps(_FIXTURE_039))})
    sup = make_supervisor(root, _Costed([{"costUSD": 0.5}]), **{
        **_CFG, "status": None, "models": {"verify": "aigw-openai/gpt-5",
                                           "review": "amazon-bedrock/claude-5"}})
    assert sup.run.seed_spend() is True
    spend = _spend(sup)
    for level in ("overall",):
        assert spend[level] == _FIXTURE_039[level]
    assert spend["byApproach"] == _FIXTURE_039["byApproach"]
    assert spend["providers"]["overall"] == {"aigw-openai": 0.1, "amazon-bedrock": 0.2}

    asyncio.run(sup.run_iteration("verify", prompt_name="task-verify"))
    after = _spend(sup)
    assert after["overall"] == {"verify": 2.5, "review": 1.5, "total": 4.0}
    assert after["byApproach"]["1"] == {"verify": 2.5, "review": 1.5, "total": 4.0}
    assert after["providers"]["overall"]["aigw-openai"] == 0.6
    assert after["providers"]["overall"]["amazon-bedrock"] == 0.2
    assert after["providers"]["byApproach"]["1"]["aigw-openai"] == 0.6
    assert state.iteration_spend({"costUSD": 0.5}) == 0.5
