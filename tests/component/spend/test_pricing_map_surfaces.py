"""The optional host-side pricing map on its surfaces (task 052, #10).

A derived cost renders with a `~ ... derived` mark on every surface, and the
map reaches the engine through `GET /config`, `RALPHD_PRICING` and
`ralphctl start`'s job.yaml. The map's own rules, the runner's accumulation,
the bucket merge and the shared formatter are pinned at the unit layer
(tests/unit/test_pricing_map.py, which owns SPEC §7.3); a real engine run is
in tests/e2e/test_pricing_map_engine_runs.py.
"""

from __future__ import annotations

import json

import yaml
from tests.component.cli.test_cli_docker import Ctl, ctl, unix_sock
from tests.component.cli.test_cli_resume import _seed_run
from tests.component.hub.test_cli_ui import _write_dead_run

from ralphd.cli.main import _summarize_usage
from ralphd.cli.ui_server import run_detail
from ralphd.engine.config import JobConfig
from ralphd.engine.pricing import PricingMap
from tests.covers import covers
from tests.unit.test_pricing_map import MAP

pytestmark = covers("SPEC §7.3", reference=True)

__all__ = ["ctl", "unix_sock"]




def test_status_cli_summary_marks_derived_cost(ctl: Ctl):
    usage = {"costDerivedUSD": 0.5, "costStatus": "derived", "totalTokens": 12_000,
             "byPhase": {"worker": {"costDerivedUSD": 0.5, "costStatus": "derived"}}}
    assert _summarize_usage(usage) == \
        "~$0.50 derived, 12k tokens (worker ~$0.50 derived)"

    rdir, _cdir = _seed_run(ctl, "tst-derived")
    (rdir / "status.json").write_text(json.dumps(
        {"runId": "tst-derived", "state": "succeeded", "verdict": "verified",
         "phase": "review", "approach": 1, "iterationsUsed": 4,
         "iterationsBudget": 25, "startedAt": "2024-01-01T00:00:00Z",
         "schemaVersion": 1, "usage": usage}))
    res = ctl.run("status", "tst-derived")
    assert res.returncode == 0, res.stderr
    line = [ln for ln in res.stdout.splitlines() if ln.startswith("usage:")]
    assert len(line) == 1 and "derived" in line[0], res.stdout
    # --json keeps the raw contract fields untouched
    doc = json.loads(ctl.run("--json", "status", "tst-derived").stdout)
    assert doc["usage"]["costDerivedUSD"] == 0.5
    assert doc["usage"]["costStatus"] == "derived"



def test_hub_run_detail_marks_derived_cost(tmp_path):
    registry = tmp_path / "registry"
    _write_dead_run(registry, "run-derived", state="succeeded", usage={
        "costDerivedUSD": 0.02, "costStatus": "derived", "totalTokens": 900,
        "byPhase": {"worker": {"costDerivedUSD": 0.02, "costStatus": "derived"}},
        "byApproach": {"1": {"costDerivedUSD": 0.02, "costStatus": "derived"}},
    })
    usage = run_detail(registry, "run-derived")["status"]["usage"]
    assert usage["costDisplay"] == "~$0.0200 derived"
    assert usage["byPhase"]["worker"]["costDisplay"] == "~$0.0200 derived"
    assert usage["byApproach"]["1"]["costDisplay"] == "~$0.0200 derived"
    assert usage["costDerivedUSD"] == 0.02  # raw fields untouched


# --------------------------------------------------------------------------
# config surfaces: GET /config and `ralphctl start`'s job.yaml
# --------------------------------------------------------------------------

def test_get_config_reports_the_configured_rates(tmp_path):
    path = tmp_path / "job.yaml"
    path.write_text("".join(f"{k}: {json.dumps(v)}\n"
                            for k, v in {"run_id": "r", "pricing": MAP}.items()))
    cfg = JobConfig.load(path)
    assert cfg.effective()["pricing"]["models"]["openai/gpt-5"]["input"] == 1.25
    # the shipped default is no map at all
    assert JobConfig().effective()["pricing"] is None


def test_env_override_supplies_a_map_without_a_job_yaml_edit(tmp_path, monkeypatch):
    monkeypatch.setenv("RALPHD_PRICING", json.dumps(MAP))
    cfg = JobConfig.load(tmp_path / "missing.yaml")
    assert PricingMap.from_config(cfg.pricing).rate_for("aigw-openai/gpt-5")
    monkeypatch.setenv("RALPHD_PRICING", "{not json")
    assert JobConfig.load(tmp_path / "missing.yaml").pricing == {}


def test_start_inlines_the_registry_pricing_map_into_job_yaml(ctl: Ctl):
    (ctl.registry / "config.yaml").write_text(yaml.safe_dump({"pricing": MAP}))
    res = ctl.run("start", "--prd", str(ctl.prd), "--llm", "none",
                  "--run-id", "tst-pricing")
    assert res.returncode == 0, res.stderr
    job_yaml = ctl.registry / "configs" / "tst-pricing" / "job.yaml"
    job = yaml.safe_load(job_yaml.read_text())
    assert job["pricing"] == MAP
    cfg = JobConfig.load(job_yaml)
    assert PricingMap.from_config(cfg.pricing).rate_for("aigw-openai/gpt-5")


def test_start_without_a_registry_pricing_map_writes_no_pricing_key(ctl: Ctl):
    res = ctl.run("start", "--prd", str(ctl.prd), "--llm", "none",
                  "--run-id", "tst-nopricing")
    assert res.returncode == 0, res.stderr
    job_yaml = ctl.registry / "configs" / "tst-nopricing" / "job.yaml"
    assert "pricing" not in yaml.safe_load(job_yaml.read_text())
    assert JobConfig.load(job_yaml).pricing == {}
