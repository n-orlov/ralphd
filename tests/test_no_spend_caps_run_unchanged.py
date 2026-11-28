"""v0.39 K.1 and v0.40 K.1: a run with no caps is exactly the run 0.38 drove,
and a run with only hat caps is exactly the run 0.39 drove.

Every 0.39 spend path is keyed on a configured cap: the dispatch check, the
mid-iteration watch, the warning, the notifier POSTs, the display entries and
the hub bars. A fixture plan with no caps therefore

* schedules the same tasks in the same order (highest `priority` among tasks
  whose `dependsOn` are all completed, ties by list order);
* dispatches the same hats (one planning, one worker per task, one review);
* emits no `spend.*` event and no event type 0.38 did not emit;
* shows no spend line in `ralphctl status`, no `spendCaps` key in
  `status --json` or `GET /status`;
* writes no `spend_caps:` key into `job.yaml`.

A run with only hat caps (no provider key anywhere) dispatches the same hats in
the same order as the run with no caps, and every event it emits and every
status line it shows is the one 0.39 produced: the goldens below were captured
from 0.39's own engine over the same scripted hats, and the only addition is
the provider counters in `status.json`'s `spend` (empty without a provider cap).

Driven through the real `run_job` with fake hats and a fake clock source;
nothing sleeps.
"""

from __future__ import annotations

import json

import httpx
import pytest
from test_cli_docker import ctl, unix_sock          # noqa: F401
from test_cli_spend_caps import _job_path, _start
from test_engine_finishing_state import _review_ok, _supervisor
from test_no_petition_run_unchanged import (EVENT_TYPES_0_37, EXPECTED_ORDER,
                                            PLAN, _all_events, _bounded, _drive,
                                            _plan_hat, _worker_hat)
from test_spend_display import _ctl, _dead_run

from ralphd.engine.api import create_app
from ralphd.engine.config import JobConfig
from ralphd.engine.spend_caps import run_entries
from ralphd.engine.state import RunDir

pytestmark = [pytest.mark.smoke, pytest.mark.fast]

__all__ = ["ctl", "unix_sock"]

# the events 0.38 added on top of 0.37's, none of them spend related
EVENT_TYPES_0_38 = EVENT_TYPES_0_37 | {"siblings.reaped"}


@pytest.fixture
def driven(tmp_path, monkeypatch):
    return _drive(tmp_path, monkeypatch, docker=False)


def test_the_same_tasks_run_in_the_same_order(driven):
    _sup, final, order, _reviews, _fake = driven
    assert final == "succeeded"
    assert order == EXPECTED_ORDER


def test_the_same_hats_are_dispatched_one_review_ends_the_run(driven):
    sup, _final, order, reviews, _fake = driven
    assert len(order) == len(PLAN) and len(reviews) == 1
    # one planning, one worker per task, one review: nothing else was dispatched
    assert sup.runner.calls == 1 + len(PLAN) + 1
    assert sup.run.read_status()["verdict"] == "verified"


def test_no_spend_event_and_no_event_type_beyond_0_38s(driven):
    sup, _final, _order, _reviews, _fake = driven
    types = {e["type"] for e in _all_events(sup.run.root)}
    assert [t for t in types if t.startswith("spend.")] == []
    assert types - EVENT_TYPES_0_38 == set()
    assert sup.cfg.spend_caps == {}


@pytest.mark.asyncio
async def test_no_surface_shows_a_spend_line_or_key(driven, tmp_path, capsys):
    sup, *_rest = driven
    status = sup.run.read_status()
    assert run_entries(sup.cfg, status) == []
    assert run_entries(sup.cfg, status, cost=True) == []

    registry = _dead_run(tmp_path / "dead", spend=status.get("spend"))
    (registry / "runs" / "capped" / "status.json").write_text(json.dumps(
        {**status, "runId": "capped", "state": "succeeded"}))
    text = _ctl(registry, capsys, "status", "capped")
    assert text.returncode == 0, text.stderr
    assert "spend caps" not in text.stdout.lower()
    doc = json.loads(_ctl(registry, capsys, "--json", "status", "capped").stdout)
    assert "spendCaps" not in doc and "spendBars" not in doc

    app = create_app(sup.cfg, sup.run, sup)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://engine") as client:
        assert "spendCaps" not in (await client.get("/status")).json()


def test_a_start_with_no_caps_writes_no_spend_caps_key(ctl):
    res = _start(ctl, "guard-none")
    assert res.returncode == 0, res.stderr
    assert "spend_caps" not in _job_path(ctl, "guard-none").read_text()
    assert JobConfig.load(_job_path(ctl, "guard-none")).spend_caps == {}


# -- v0.40 K.1: a run with only hat caps is the run 0.39 drove ---------------------

def _caps(**levels) -> dict:
    return {level: {hat: {"usd": usd, "source": "flag"}
                    for hat, usd in entries.items()}
            for level, entries in levels.items()}


# hat caps that stay below their thresholds: nothing fires
UNDER = _caps(overall={"worker": 9.0, "total": 50.0},
              per_approach={"review": 5.0})
# the worker's overall cap is crossed at 80 % after its fourth iteration
WARNED = _caps(overall={"worker": 1.4, "total": 5.0},
               per_approach={"review": 1.0})
# the worker's overall cap is spent after its third iteration, before the fourth
SPENT = _caps(overall={"worker": 0.7})

COSTS = {"planning": 0.05, "worker": 0.30, "review": 0.10}


def _costed(hat, cost):
    def run(sup):
        result = hat(sup)
        result.usage = {**result.usage, "costUSD": cost}
        return result
    return run


def _drive_costed(tmp_path, monkeypatch, caps):
    """The no-caps run's plan and hats, each hat now billing its fixed cost."""
    for k in ("RALPHD_HOST_WORKSPACE", "RALPHD_HOST_WORKSPACES",
              "RALPHD_HOST_RUN_DIR"):
        monkeypatch.delenv(k, raising=False)
    root = tmp_path / "run"
    RunDir(root=root).update_status(state="starting")
    order: list[str] = []
    hats = ([_costed(_plan_hat, COSTS["planning"])]
            + [_costed(_worker_hat(order), COSTS["worker"])] * len(PLAN)
            + [_costed(_review_ok, COSTS["review"])])
    sup = _supervisor(root, hats, **({"spend_caps": caps} if caps else {}))
    final = _bounded(sup.run_job())
    return sup, final, order


def _normal(events):
    """An event without what differs between two runs of the same script."""
    return [{k: v for k, v in e.items() if k != "ts" and not k.endswith("Path")}
            for e in events]


@pytest.fixture
def plain(tmp_path, monkeypatch):
    return _drive_costed(tmp_path / "plain", monkeypatch, None)


@pytest.mark.parametrize("name, caps", [("under", UNDER), ("warned", WARNED)])
def test_a_run_with_only_hat_caps_dispatches_the_same_hats_in_the_same_order(
        tmp_path, monkeypatch, plain, name, caps):
    capped, final, order = _drive_costed(tmp_path / name, monkeypatch, caps)
    _sup, plain_final, plain_order = plain
    assert (final, order) == (plain_final, plain_order) == ("succeeded",
                                                            EXPECTED_ORDER)
    assert capped.runner.calls == plain[0].runner.calls == 1 + len(PLAN) + 1
    assert capped.run.read_status()["verdict"] == "verified"


def test_hat_caps_that_never_fire_leave_every_event_identical_to_the_uncapped_run(
        tmp_path, monkeypatch, plain):
    capped, _final, _order = _drive_costed(tmp_path / "c", monkeypatch, UNDER)
    events = _normal(_all_events(capped.run.root))
    assert events == _normal(_all_events(plain[0].run.root))
    assert [e for e in events if e["type"].startswith("spend.")] == []


# every event 0.39 emitted for this scripted run outside a container, in order,
# each with the keys it had (every event also carries `ts`)
EVENTS_0_39 = [
    "notifier.unconfigured", "engine.started", "state", "phase",
    "iteration.start", "iteration.end",
    *["log", "planning.warning"] * 8,
    "task", "iteration.start", "iteration.end", "task", "task", "task", "task",
    "task", "iteration.start", "iteration.end", "task", "task",
    "iteration.start", "iteration.end", "task", "task",
    "iteration.start", "iteration.end", "task", "signal", "phase",
    "petitions_paths_read", "iteration.start", "iteration.end",
    "approach.verdict_recorded", "signal", "state",
]
KEYS_0_39 = {
    "notifier.unconfigured": ("id", "type"),
    "engine.started": ("engineVersion", "id", "type"),
    "state": ("id", "state", "type"),   # the first also carries `resumed`
    "phase": ("approach", "id", "phase", "type"),
    "iteration.start": ("id", "model", "number", "phase", "type"),
    "iteration.end": ("error", "exitCode", "faultClass", "id", "interrupted",
                      "number", "phase", "sawComplete", "sawVerified", "type"),
    "log": ("id", "level", "message", "type"),
    "planning.warning": ("approach", "id", "type", "warning"),
    "task": ("id", "newStatus", "oldStatus", "taskId", "type"),
    "signal": ("id", "signal", "type"),
    "approach.verdict_recorded": ("approach", "blocking", "channel",
                                  "findingsChannel", "id", "residual", "type",
                                  "verdict"),
}


def test_a_run_with_only_hat_caps_emits_the_events_0_39_emitted(
        tmp_path, monkeypatch):
    capped, _final, _order = _drive_costed(tmp_path / "w", monkeypatch, WARNED)
    events = _all_events(capped.run.root)
    # the one spend event the 80 % warning adds, none of the other spend events
    assert [e["type"] for e in events if e["type"].startswith("spend.")] == [
        "spend.warning"]
    rest = [e for e in events if not e["type"].startswith("spend.")]
    assert [e["type"] for e in rest] == EVENTS_0_39
    for event in rest:
        if event["type"] == "petitions_paths_read":
            continue
        assert tuple(sorted(set(event) - {"ts", "resumed"})) == KEYS_0_39[event["type"]], event
    warning = next(e for e in events if e["type"] == "spend.warning")
    assert "kind" not in warning and "provider" not in warning
    assert (warning["hat"], warning["level"], warning["cap"]) == (
        "worker", "overall", 1.4)


def test_a_spent_hat_cap_emits_the_0_39_exhausted_event_without_kind(
        tmp_path, monkeypatch):
    capped, final, order = _drive_costed(tmp_path / "s", monkeypatch, SPENT)
    assert final == "exhausted"
    assert order == EXPECTED_ORDER[:3], "the worker is not dispatched past its cap"
    status = capped.run.read_status()
    assert status["exhaustedBudget"] == "spend:worker"
    (event,) = [e for e in _all_events(capped.run.root)
                if e["type"] == "spend.exhausted"]
    assert "kind" not in event and "provider" not in event
    assert (event["hat"], event["level"], event["cap"], event["action"],
            event["refusedHat"]) == ("worker", "overall", 0.7, "exhausted",
                                     "worker")


def test_hat_cap_status_lines_and_the_spend_counters_are_0_39s(
        tmp_path, monkeypatch):
    capped, _final, _order = _drive_costed(tmp_path / "l", monkeypatch, WARNED)
    status = capped.run.read_status()
    assert [e["line"] for e in run_entries(capped.cfg, status)] == [
        "worker  $1.20 / $1.40 overall",
        "review  $0.10 / $1 this approach",
        "total   $1.35 / $5 overall",
    ]
    spend = dict(status["spend"])
    # the provider counters are the only addition, and empty with no provider cap
    assert spend.pop("providers") == {"overall": {}, "byApproach": {}}
    assert spend == {
        "overall": {"planning": 0.05, "worker": 1.2, "review": 0.1, "total": 1.35},
        "byApproach": {"1": {"planning": 0.05, "worker": 1.2, "review": 0.1,
                             "total": 1.35}},
    }
