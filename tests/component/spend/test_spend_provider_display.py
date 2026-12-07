"""v0.40 (#325, E.1/E.2/E.4): a provider's spend cap is shown on `ralphctl
status`, `status --json`, `GET /status` and `ralphctl cost`, every `spendCaps`
entry carries a `kind`, and the `spend.*` events fire for a provider cap with
`kind: provider`.

Counters are written by hand into status.json for the display surfaces; the
events are driven through the engine with scripted runners and injected costs,
and the notifier is a fake behind the `notify` tool's own POST seam. No real
dollar, no real clock, no network."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import httpx
import pytest
import yaml

from ralphd.engine import hat_tools, spend_caps
from ralphd.engine.api import create_app
from tests.component.spend import test_spend_provider_enforcement as enf
from tests.conftest import call_ralphctl_in_process, make_supervisor

pytestmark = [pytest.mark.smoke, pytest.mark.fast]

AIGW = "aigw-openai"
MODELS = {"worker": f"{AIGW}/gpt-5", "verify": f"{AIGW}/gpt-5",
          "review": f"{AIGW}/gpt-5", "plan_review": f"{AIGW}/gpt-5",
          "router": f"{AIGW}/gpt-5", "planning": "anthropic/claude-opus-5"}
CAPS = {"overall": {"review": {"usd": 150.0, "source": "flag"},
                    AIGW: {"usd": 100.0, "source": "flag"},
                    "total": {"usd": 400.0, "source": "flag"}},
        "per_approach": {AIGW: {"usd": 50.0, "source": "flag"},
                         "anthropic": {"usd": 20.0, "source": "flag"}}}
SPEND = {"overall": {"review": 38.1, "worker": 3.0, "total": 61.0},
         "byApproach": {"1": {"review": 25.7, "total": 25.7},
                        "2": {"review": 12.4, "worker": 3.0, "total": 35.3}},
         "providers": {
             "overall": {AIGW: 21.4, "anthropic": 39.6},
             "byApproach": {"1": {AIGW: 5.0, "anthropic": 20.7},
                            "2": {AIGW: 16.4, "anthropic": 18.9}}}}
# `brief` has no entry of its own, so it runs on the router's model (v0.40.2),
# and `resolver` on review's (v0.41)
PROVIDER_LINE = (f"{AIGW} (worker, verify, review, router, plan_review, brief,"
                 " resolver)"
                 "  $21.40 / $100 overall · $16.40 / $50 this approach")
NOTIONAL = "(notional, list-equivalent)"


def _dead_run(tmp_path: Path, *, caps=CAPS, harnesses=None, models=MODELS) -> Path:
    registry = tmp_path / "registry"
    run_dir = registry / "runs" / "capped"
    run_dir.mkdir(parents=True)
    (run_dir / "status.json").write_text(json.dumps({
        "runId": "capped", "state": "exhausted", "approach": 2,
        "iterationsUsed": 4, "spend": SPEND,
        "usage": {"costUSD": 1.0, "totalTokens": 10,
                  "byApproach": {"1": {"totalTokens": 5, "costUSD": 0.5},
                                 "2": {"totalTokens": 5, "costUSD": 0.5}}}}))
    cdir = registry / "configs" / "capped"
    cdir.mkdir(parents=True)
    job = {"run_id": "capped", "spend_caps": caps, "models": models}
    if harnesses:
        job["harnesses"] = harnesses
    (cdir / "job.yaml").write_text(yaml.safe_dump(job))
    return registry


def _ctl(registry: Path, capsys, *argv: str):
    env = {**os.environ, "RALPHD_REGISTRY": str(registry)}
    return call_ralphctl_in_process(list(argv), env=env, capsys=capsys)


# -- (1) the status line -----------------------------------------------------

def test_status_prints_one_line_per_capped_provider_after_the_hats_and_before_total(
        tmp_path, capsys):
    out = _ctl(_dead_run(tmp_path), capsys, "status", "capped")
    assert out.returncode == 0, out.stderr
    lines = out.stdout.splitlines()
    group = [ln.strip() for ln in lines[lines.index("spend caps:") + 1:][:4]]
    assert [ln.split()[0] for ln in group] == ["review", AIGW, "anthropic", "total"]
    assert PROVIDER_LINE in group[1]
    assert group[2].startswith("anthropic (planning)")
    assert "$18.90 / $20 this approach" in group[2]
    assert group[3].startswith("total") and "$61.00 / $400 overall" in group[3]
    assert len([ln for ln in lines if f"{AIGW} (" in ln]) == 1


def test_a_provider_line_marks_notional_spend_and_an_unused_cap_as_inert(
        tmp_path, capsys):
    caps = {"overall": {AIGW: {"usd": 100.0, "source": "flag"},
                        "amazon-bedrock": {"usd": 30.0, "source": "template"}}}
    registry = _dead_run(tmp_path, caps=caps, harnesses={"review": "claude-code"})
    lines = _ctl(registry, capsys, "status", "capped").stdout.splitlines()
    group = [ln.strip() for ln in lines[lines.index("spend caps:") + 1:][:2]]
    assert group[0].startswith(f"{AIGW} (") and NOTIONAL in group[0]
    assert "inert" not in group[0]
    assert group[1].startswith("amazon-bedrock (no hat)")
    assert "(unused, inert cap)" in group[1] and NOTIONAL not in group[1]


# -- (2) `kind` in the JSON and GET /status ----------------------------------

def test_status_json_gives_every_entry_a_kind_and_one_entry_per_capped_provider(
        tmp_path, capsys):
    doc = json.loads(_ctl(_dead_run(tmp_path), capsys, "--json", "status",
                          "capped").stdout)
    assert [(e["hat"], e["kind"]) for e in doc["spendCaps"]] == [
        ("review", "hat"), (AIGW, "provider"), ("anthropic", "provider"),
        ("total", "total")]
    aigw = doc["spendCaps"][1]
    assert aigw["hats"] == ["worker", "verify", "review", "router", "plan_review",
                            "brief", "resolver"]
    assert aigw["inert"] is False
    assert aigw["overall"] == {"cap": 100.0, "spend": 21.4, "source": "flag"}
    assert aigw["perApproach"] == {"cap": 50.0, "spend": 16.4, "source": "flag"}
    assert aigw["line"].startswith(PROVIDER_LINE)


@pytest.mark.asyncio
async def test_get_status_carries_the_same_kinded_entries_as_the_cli(tmp_path, capsys):
    sup = make_supervisor(tmp_path / "engine", run_id="capped", cfg_defaults=False,
                          iterations=25, spend_caps=CAPS, models=dict(MODELS),
                          status={"state": "running", "approach": 2, "spend": SPEND})
    app = create_app(sup.cfg, sup.run, sup)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://engine") as client:
        api_doc = (await client.get("/status")).json()
    cli_doc = json.loads(_ctl(_dead_run(tmp_path), capsys, "--json", "status",
                              "capped").stdout)
    assert api_doc["spendCaps"] == cli_doc["spendCaps"]
    assert [e["kind"] for e in api_doc["spendCaps"]] == [
        "hat", "provider", "provider", "total"]


# -- (3) ralphctl cost -------------------------------------------------------

def test_cost_shows_provider_rows_with_their_caps_per_approach_and_overall(
        tmp_path, capsys):
    registry = _dead_run(tmp_path)
    out = _ctl(registry, capsys, "cost", "capped")
    assert out.returncode == 0, out.stderr
    lines = out.stdout.splitlines()
    group = lines[lines.index("spend caps:") + 1:]
    rows = [ln for ln in group if ln.strip().startswith(f"{AIGW} (")]
    assert len(rows) == 3, group
    text = "\n".join(rows)
    assert "overall" in rows[0] and "$21.40 / $100" in rows[0]
    assert "approach 1" in rows[1] and "$5.00 / $50" in rows[1]
    assert "approach 2" in rows[2] and "$16.40 / $50" in rows[2]
    assert "worker, verify, review, router, plan_review" in text
    anth = [ln for ln in group if ln.strip().startswith("anthropic (planning)")]
    assert len(anth) == 2 and "$20.70 / $20" in anth[0]
    doc = json.loads(_ctl(registry, capsys, "--json", "cost", "capped").stdout)
    entry = next(e for e in doc["spendCaps"] if e["hat"] == AIGW)
    assert entry["kind"] == "provider"
    assert [a["approach"] for a in entry["approaches"]] == [1, 2]
    assert entry["overall"]["spend"] == 21.4


# -- (4) the events ----------------------------------------------------------

class _Posts:
    """The fake notifier: records the text of every POST."""

    def __init__(self, monkeypatch):
        self.texts: list[str] = []
        monkeypatch.setattr(hat_tools, "_http_post_text",
                            lambda url, text, timeout_s: self.texts.append(text)
                            or (200, None))


def test_a_provider_cap_warns_once_at_80_percent_with_kind_provider_and_the_notifier_hears_it(
        tmp_path, monkeypatch):
    posts = _Posts(monkeypatch)
    sup, final, status = enf._run(
        tmp_path, {"planning": [enf._plan(0.1)], "worker": [enf._work(0.45)]},
        spend_caps=enf._caps(overall={AIGW: 1.0}),
        notifier_url="http://notifier.invalid/notify")
    assert final == "exhausted", status
    [warn] = enf._events(sup, "spend.warning")
    assert (warn["hat"], warn["kind"], warn["level"], warn["cap"], warn["spend"],
            warn["threshold"]) == (AIGW, "provider", "overall", 1.0, 0.9, 0.8)
    [exhausted] = enf._events(sup, "spend.exhausted")
    assert (exhausted["hat"], exhausted["kind"]) == (AIGW, "provider")
    warning_text, exhausted_text = posts.texts
    assert warning_text.startswith("spend warning:") and AIGW in warning_text
    assert exhausted_text.startswith("spend cap spent:") and AIGW in exhausted_text


def test_spend_interrupted_for_a_provider_cap_carries_the_provider_as_its_key_and_kind():
    events: list[dict] = []
    watch = spend_caps.SpendWatch(
        caps=enf._caps(overall={AIGW: 1.0}), hat="worker", provider=AIGW,
        prior={"overall": {AIGW: 0.6}, "per_approach": {}},
        emit=lambda event, **fields: events.append({"type": event, **fields}))
    assert watch.observe(0.5) is not None
    [event] = events
    assert (event["type"], event["hat"], event["kind"], event["iterationHat"]) == (
        "spend.interrupted", AIGW, "provider", "worker")


def test_a_hat_cap_beside_a_provider_cap_keeps_its_own_event_fields_and_only_the_provider_gets_a_kind(
        tmp_path):
    sup, final, status = enf._run(
        tmp_path, {"planning": [enf._plan(0.0)], "worker": [enf._work(0.45)]},
        spend_caps=enf._caps(overall={"worker": 1.0, AIGW: 1.0}))
    assert final == "exhausted", status
    events = {e["hat"]: e for e in enf._events(sup, "spend.warning")}
    assert set(events) == {"worker", AIGW}
    assert "kind" not in events["worker"]
    assert events[AIGW]["kind"] == "provider"
    [exhausted] = enf._events(sup, "spend.exhausted")
    assert exhausted["hat"] == "worker" and "kind" not in exhausted


# -- (5) spend.unpriced under a provider cap alone ---------------------------

_UNPRICED = {"input": 1_000_000, "output": 1_000_000, "totalTokens": 2_000_000,
             "costPriced": False}


def test_an_unpriced_iteration_on_a_capped_provider_is_kind_provider_and_counted_in_both_counters(
        tmp_path):
    from tests.component.spend.test_spend_provider_counters import _Costed
    caps = {"overall": {"anthropic": {"usd": 1000.0, "source": "flag"}},
            "per_approach": {"anthropic": {"usd": 1000.0, "source": "flag"}}}
    sup = make_supervisor(
        tmp_path / "run", _Costed([dict(_UNPRICED)]), run_id="unpriced",
        status={"state": "running"}, iterations=20, vigilant=False,
        on_complete="exit", pricing={"models": {
            "anthropic/claude-opus-5": {"input": 15.0, "output": 75.0}}},
        spend_caps=caps, models={"worker": "anthropic/claude-new-9"})
    asyncio.run(sup.run_iteration("worker"))
    events = [json.loads(x) for x in
              (sup.run.root / "events.jsonl").read_text().splitlines() if x.strip()]
    [event] = [e for e in events if e.get("type") == "spend.unpriced"]
    assert event["kind"] == "provider" and event["provider"] == "anthropic"
    # an iteration's event: `hat` stays the hat that ran (SPEC §4.5)
    assert event["hat"] == "worker"
    providers = sup.run.read_status()["spend"]["providers"]
    assert event["counted"] > 0
    assert providers["overall"]["anthropic"] == event["counted"]
    assert providers["byApproach"]["1"]["anthropic"] == event["counted"]


# -- (6) the docs ------------------------------------------------------------

@pytest.mark.parametrize("doc,needles", [
    ("docs/cli.md", ["`kind`", "aigw-openai (", "(unused, inert cap)",
                     "spend.warning"]),
    ("docs/api.md", ["`kind`", "`kind: provider`", "`hats`", "`inert`",
                     "spend.unpriced"]),
    ("SPEC.md", ["`kind`", "`kind: provider`", "provider lines", "provider rows"]),
])
def test_the_docs_describe_kind_the_provider_lines_rows_and_events(doc, needles):
    text = (Path(__file__).resolve().parent.parent.parent.parent / doc).read_text()
    for needle in needles:
        assert needle in text, (doc, needle)
