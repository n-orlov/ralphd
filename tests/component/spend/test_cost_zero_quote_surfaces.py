"""An implausible ZERO cost quote is never rendered `$0.00` (task 049, v0.6).

The surfaces: `ralphctl status`, `ralphctl runs` and the hub's `costDisplay`
render the verbatim run-level rollup of the v0.6 run's zero quote as
unavailable, and a DECLARED-free run keeps its real zero. The classifier, the
runner's accumulation, the rollup merge and the declared-free rules are
pinned at the unit layer (tests/unit/test_cost_zero_quote.py, which owns SPEC
§8.6); a real engine run is in tests/e2e/test_cost_zero_quote_engine_runs.py.
"""

from __future__ import annotations

import json

from tests.component.cli.test_cli_docker import Ctl, ctl, unix_sock
from tests.component.cli.test_cli_resume import _seed_run
from tests.component.hub.test_cli_ui import _write_dead_run

from ralphd.cli.ui_server import run_detail
from ralphd.engine.state import COST_UNAVAILABLE
from tests.covers import covers
from tests.unit.test_cost_zero_quote import _LIVE_ROLLUP_USAGE

pytestmark = covers("SPEC §8.6", reference=True)

__all__ = ["ctl", "unix_sock"]


# --------------------------------------------------------------------------
# the surfaces: `ralphctl status`, `ralphctl runs`, the hub
# --------------------------------------------------------------------------

_BASE_STATUS = {
    "state": "failed", "verdict": "unverified", "phase": "worker",
    "approach": 1, "iterationsUsed": 4, "iterationsBudget": 25,
    "startedAt": "2024-01-01T00:00:00Z", "schemaVersion": 1,
}


def test_ralphctl_status_and_runs_never_render_the_zero(ctl: Ctl):
    rdir, _cdir = _seed_run(ctl, "tst-zeroquote")
    (rdir / "status.json").write_text(json.dumps(
        {**_BASE_STATUS, "runId": "tst-zeroquote", "usage": _LIVE_ROLLUP_USAGE}))
    res = ctl.run("status", "tst-zeroquote")
    assert res.returncode == 0, res.stderr
    line = [ln for ln in res.stdout.splitlines() if ln.startswith("usage:")]
    assert len(line) == 1 and COST_UNAVAILABLE in line[0], res.stdout
    assert "$" not in line[0], line[0]
    # `ralphctl runs` has no cost column, so it must not grow one by accident
    res = ctl.run("runs")
    assert res.returncode == 0, res.stderr
    assert "$0.00" not in res.stdout and "$0.0000" not in res.stdout
    # the raw contract is untouched: the honest zero stays on disk
    res = ctl.run("--json", "status", "tst-zeroquote")
    assert json.loads(res.stdout)["usage"]["costUSD"] == 0


def test_hub_run_detail_ships_unavailable_for_the_live_rollup(tmp_path):
    registry = tmp_path / "registry"
    _write_dead_run(registry, "run-zeroquote", state="failed",
                    usage=json.loads(json.dumps(_LIVE_ROLLUP_USAGE)))
    usage = run_detail(registry, "run-zeroquote")["status"]["usage"]
    assert usage["costDisplay"] == COST_UNAVAILABLE
    assert usage["byPhase"]["worker"]["costDisplay"] == COST_UNAVAILABLE
    assert usage["byApproach"]["1"]["costDisplay"] == COST_UNAVAILABLE
    assert usage["costUSD"] == 0, "the raw quote is preserved as recorded"


def test_hub_run_detail_still_ships_a_real_zero_for_a_declared_free_run(tmp_path):
    registry = tmp_path / "registry"
    _write_dead_run(registry, "run-free", state="succeeded",
                    usage={"totalTokens": 900, "costUSD": 0.0,
                           "costFree": True})
    usage = run_detail(registry, "run-free")["status"]["usage"]
    assert usage["costDisplay"] == "$0.0000"
