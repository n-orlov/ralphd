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
status line it shows is the one 0.39 produced. The goldens in
`tests/data/golden/spend-0.39/runs.json` were captured from 0.39's own engine
over the same scripted hats: every event payload, the hats dispatched with their
model refs, `status.json` and `ralphctl status` (text and `--json`) for a run
with no caps, runs whose hat caps never fire, warn, are spent, and runs whose
models sit on providers spelled `worker` and `total`. The only additions 0.40
makes there are the provider counters in `spend` and each `spendCaps` entry's
`kind` and `label`.

Driven through the real `run_job` with fake hats and a fake clock source;
nothing sleeps.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
import pytest
from tests.component.cli.test_cli_spend_caps import _job_path, _start
from tests.component.engine.test_engine_finishing_state import _review_ok, _supervisor
from tests.component.judges.test_no_petition_run_unchanged import (
    EVENT_TYPES_0_37,
    EXPECTED_ORDER,
    PLAN,
    _all_events,
    _bounded,
    _drive,
    _plan_hat,
    _worker_hat,
)
from tests.component.spend.test_spend_display import _ctl, _dead_run

from ralphd.engine.api import create_app
from ralphd.engine.config import JobConfig
from ralphd.engine.spend_caps import run_entries
from ralphd.engine.state import RunDir
from tests.conftest import make_supervisor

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


# `ts` and its v0.42 sub-second companion `tsEpoch` (SPEC.md, `task` event
# row: the same instant, additive) differ between two runs of one script
_TIMESTAMPS = frozenset({"ts", "tsEpoch"})


def _without_task_approach(events):
    """`events` as 0.39 wrote them: v0.42 B.6 stamps every `task` event with
    the approach that recorded the move (SPEC.md, `task` event row: additive,
    absent from older run dirs). Each of these one-approach runs stamps
    approach 1, which is held here before the key leaves the comparison."""
    out = []
    for event in events:
        if event.get("type") == "task":
            assert event.get("approach") == 1, event
            event = {k: v for k, v in event.items() if k != "approach"}
        out.append(event)
    return out


def _normal(events):
    """An event without what differs between two runs of the same script."""
    return [{k: v for k, v in e.items() if k not in _TIMESTAMPS and not k.endswith("Path")}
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
    rest = _without_task_approach(
        [e for e in events if not e["type"].startswith("spend.")])
    assert [e["type"] for e in rest] == EVENTS_0_39
    for event in rest:
        if event["type"] == "petitions_paths_read":
            continue
        assert tuple(sorted(set(event) - _TIMESTAMPS - {"resumed"})) == KEYS_0_39[event["type"]], event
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


# -- v0.40 K.1: complete payloads against the goldens 0.39's own engine wrote ---------
#
# Each scripted run below is driven on this code and normalised the same way
# its golden was when 0.39 (7ab4eb73) drove it: every event with every field
# (only `ts`, the `*Path` fields, the engine version and the run's temporary
# root are masked), the hats dispatched in order with their model refs and
# spend watches, `status.json`, and `ralphctl status` (text and `--json`) over
# the finished run. The provider counters (`spend.providers`) are the one
# addition 0.40 makes to a run without a provider cap, and the only key the
# comparison drops.
#
# `collide` puts every hat on providers spelled as cap keys (`worker`, `total`)
# with hat caps only: a provider that is not a provider key must never lend its
# counter to the hat or the total of the same name. 0.39 held the worker to its
# own prior spend, so its first interrupt comes only on the fourth iteration.

GOLDEN_039 = (Path(__file__).resolve().parent.parent.parent / "data" / "golden" / "spend-0.39"
              / "runs.json")

COLLIDE = _caps(overall={"worker": 1.0, "total": 20.0},
                per_approach={"review": 1.0})
COLLIDE_MODELS = {"planning": "worker/m1", "worker": "worker/m1",
                  "review": "total/m2"}


class _StreamingRunner:
    """Each script entry is `(step, per_message, messages)`: `step(sup)` builds
    the result, then its cost streams in `messages` messages through the spend
    watch the engine passed, cut off like a real runner's once the watch says
    a cap is reached. The last entry repeats; every dispatch is recorded."""

    def __init__(self, sup, script):
        self.sup, self.script = sup, script
        self.calls = 0
        self.dispatched: list[dict] = []

    def interrupt(self) -> bool:
        return False

    async def run(self, prompt, transcript, **kw):
        step, per_message, messages = self.script[
            min(self.calls, len(self.script) - 1)]
        self.calls += 1
        watch = kw.get("spend_watch")
        self.dispatched.append({
            "phase": self.sup.run.read_status().get("phase"),
            "model": kw.get("model"), "watched": watch is not None})
        result = step(self.sup)
        cost = 0.0
        for _ in range(messages):
            cost = round(cost + per_message, 6)
            result.usage = {**result.usage, "costUSD": cost}
            if watch is not None and watch.observe(cost):
                result.spend_interrupted = True
                result.timed_out, result.interrupted = True, True
                result.exit_code, result.final_text = -9, ""
                break
        return result


def _scripted_run(tmp_path, monkeypatch, caps, models, script):
    for k in ("RALPHD_HOST_WORKSPACE", "RALPHD_HOST_WORKSPACES",
              "RALPHD_HOST_RUN_DIR"):
        monkeypatch.delenv(k, raising=False)
    root = tmp_path / "run"
    RunDir(root=root).update_status(state="starting")
    cfg = {"iterations": 20}
    if caps:
        cfg["spend_caps"] = caps
    if models:
        cfg["models"] = dict(models)
    sup = make_supervisor(
        root, runner_factory=lambda s: _StreamingRunner(s, script),
        run_id="v08-finishing", max_approaches=1, vigilant=False,
        on_complete="exit", infra_retry_backoff_s=[0.0],
        infra_retry_backoff_max_s=0.0, infra_outage_budget_s=1000.0, **cfg)
    final = _bounded(sup.run_job())
    return sup, final


def _scenario_script(name):
    order: list[str] = []
    review = (_review_ok, COSTS["review"], 1)
    if name.startswith("collide"):
        # planning on provider `worker` spends $0.80 before any worker runs;
        # each worker iteration streams $0.25 in two messages
        return order, [(_plan_hat, 0.8, 1)] + [
            (_worker_hat(order), 0.125, 2)] * 6 + [review]
    return order, ([(_plan_hat, COSTS["planning"], 1)]
                   + [(_worker_hat(order), COSTS["worker"], 1)] * len(PLAN)
                   + [review])


# the worker on a provider spelled `total`: the run total, not that provider's
# counter, crosses the total cap on the third worker iteration
COLLIDE_TOTAL = _caps(overall={"worker": 1.0, "total": 1.5})
COLLIDE_TOTAL_MODELS = {"planning": "worker/m1", "worker": "total/m2",
                        "review": "total/m2"}

SCENARIOS = {"none": (None, None), "under": (UNDER, None),
             "warned": (WARNED, None), "spent": (SPENT, None),
             "collide": (COLLIDE, COLLIDE_MODELS),
             "collide-total": (COLLIDE_TOTAL, COLLIDE_TOTAL_MODELS)}


# wall-clock spans of a run that took about a second
_SECONDS = {"activeSeconds", "wallSeconds", "durationSeconds",
            "sinceLastUpdateSeconds"}


def _mask(value, root: str, version: str):
    if isinstance(value, dict):
        return {k: ("<version>" if k in ("engineVersion", "workspaceVersion")
                    else "<n>" if k in _SECONDS
                    else _mask(v, root, version))
                for k, v in value.items()
                if k not in _TIMESTAMPS and not k.endswith("Path")}
    if isinstance(value, list):
        return [_mask(v, root, version) for v in value]
    if isinstance(value, str):
        value = value.replace(root, "<root>").replace(version, "<version>")
        value = re.sub(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(\.\d+)?"
                       r"( ?Z| ?[+-]\d\d:?\d\d)?", "<time>", value)
        # the wall-clock spans `status` prints for a run that took a second
        return re.sub(r"^(duration|wall|active):(\s+)\d+s\b", r"\1:\2<n>s",
                      value, flags=re.MULTILINE)
    return value


def _without_providers(doc):
    """`doc` without what 0.40 adds to a run that has no provider cap: the
    provider counters in `spend`, and each `spendCaps` entry's `kind` and
    `label` (a hat's `label` is its name, `total`'s is `total`)."""
    doc = json.loads(json.dumps(doc))
    spend = doc.get("spend")
    if isinstance(spend, dict):
        spend.pop("providers", None)
    for entry in doc.get("spendCaps") or []:
        # (0.39's own entries, captured into the golden, carry neither)
        assert entry.pop("kind", None) in (
            None, "total" if entry["hat"] == "total" else "hat"), entry
        assert entry.pop("label", None) in (None, entry["hat"]), entry
    return doc


# The hats a later version added to every run's provisioning (0.40.2's
# `brief`): the golden predates them, so their rows are what this
# comparison leaves out. Everything else in the table stays held to it.
ADDED_HATS = ("brief",)


def _without_brief_hat(doc):
    """`doc` without what 0.40.2 adds to every run's provisioning: the
    `brief` hat's row (and its display line)."""
    doc = json.loads(json.dumps(doc))
    rows = doc.get("provisioning")
    if isinstance(rows, list):
        for hat in ADDED_HATS:
            assert [r["hat"] for r in rows].count(hat) == 1, rows
        doc["provisioning"] = [r for r in rows if r["hat"] not in ADDED_HATS]
    lines = doc.get("provisioningLines")
    if isinstance(lines, list):
        doc["provisioningLines"] = [
            ln for ln in lines
            if not any(re.match(rf"{hat}\s", ln) for hat in ADDED_HATS)]
    return doc


def _without_brief_line(text: str) -> str:
    for hat in ADDED_HATS:
        assert len(re.findall(rf"(?m)^  {hat}\s", text)) == 1, text
        text = re.sub(rf"(?m)^  {hat}\s.*\n", "", text)
    return text


def _without_planning_death(doc: dict) -> dict:
    """0.39's `doc` without the two fields 0.46 deleted with the end of a run
    after two equal planning failures; both were empty in these runs."""
    for key in ("planningDeathSignature", "planningDeathDetail"):
        assert doc[key] is None
    return {k: v for k, v in doc.items() if not k.startswith("planningDeath")}


def capture(name, tmp_path, monkeypatch, capsys) -> dict:
    """The normalised record of scripted run `name`, as its golden holds it."""
    from ralphd import __version__
    # The goldens were taken where a docker client answered "no such
    # container" for the dead run: the area's in-process docker (conftest.py)
    # answers exactly that, whether or not this host carries a docker binary.
    caps, models = SCENARIOS[name]
    order, script = _scenario_script(name)
    sup, final = _scripted_run(tmp_path / name, monkeypatch, caps, models,
                               script)
    root = str(tmp_path)
    status = sup.run.read_status()
    registry = _dead_run(tmp_path / name / "dead", caps=caps,
                         spend=status.get("spend"))
    (registry / "runs" / "capped" / "status.json").write_text(json.dumps(
        {**status, "runId": "capped"}))
    capsys.readouterr()
    text = _ctl(registry, capsys, "status", "capped")
    as_json = _ctl(registry, capsys, "--json", "status", "capped")
    record = {
        "final": final, "order": order, "dispatched": sup.runner.dispatched,
        "events": _without_task_approach(_all_events(sup.run.root)),
        "status": status,
        "statusText": [text.returncode, text.stdout],
        "statusJson": [as_json.returncode, json.loads(as_json.stdout)],
    }
    record = _mask(record, root, __version__)
    record["status"] = _without_providers(record["status"])
    record["statusJson"][1] = _without_brief_hat(
        _without_providers(record["statusJson"][1]))
    record["statusText"][1] = _without_brief_line(record["statusText"][1])
    return json.loads(json.dumps(record))


@pytest.mark.parametrize("name", list(SCENARIOS))
def test_every_event_dispatch_and_status_line_is_the_one_0_39_produced(
        name, tmp_path, monkeypatch, capsys):
    golden = json.loads(GOLDEN_039.read_text())[name]
    golden["status"] = _without_planning_death(golden["status"])
    golden["statusJson"][1] = _without_planning_death(golden["statusJson"][1])
    got = capture(name, tmp_path, monkeypatch, capsys)
    # v0.46 R4.6 adds the list of what waits: nothing does in these runs
    assert got["statusJson"][1].pop("waiting") == []
    for key in ("final", "order", "dispatched", "statusText", "statusJson",
                "status"):
        assert got[key] == golden[key], key
    assert len(got["events"]) == len(golden["events"])
    for n, (event, want) in enumerate(zip(got["events"], golden["events"])):
        assert event == want, n


def test_a_provider_spelled_as_a_hat_never_lends_its_counter_to_that_hat(
        tmp_path, monkeypatch, capsys):
    got = capture("collide", tmp_path, monkeypatch, capsys)
    # $0.80 of planning on provider `worker` before the worker ran: 0.39 held
    # the worker hat to its own $0.75 + $0.25, on its fourth iteration
    (interrupted,) = [e for e in got["events"] if e["type"] == "spend.interrupted"]
    assert (interrupted["hat"], interrupted["spend"], interrupted["overshoot"]) == (
        "worker", 1.0, 0.0)
    assert "kind" not in interrupted
    assert got["order"] == EXPECTED_ORDER
    assert got["status"]["exhaustedBudget"] == "spend:worker"


def test_a_provider_spelled_total_never_lends_its_counter_to_the_run_total(
        tmp_path, monkeypatch, capsys):
    got = capture("collide-total", tmp_path, monkeypatch, capsys)
    (interrupted,) = [e for e in got["events"] if e["type"] == "spend.interrupted"]
    # $0.80 + three worker iterations of $0.25: the run total reaches $1.55
    assert (interrupted["hat"], interrupted["spend"]) == ("total", 1.55)
    assert got["status"]["exhaustedBudget"] == "spend:total"


@pytest.mark.parametrize("key", ["worker", "total"])
def test_the_boundary_and_the_warning_read_a_hat_spelled_provider_as_no_provider(key):
    from ralphd.engine import spend_caps
    caps = _caps(overall={key: 1.0})
    # the hat's (or the total's) own counter is $0.50; the same-named
    # provider's is $1.20 -- 0.39 had no provider counter and held $0.50
    spend = {"overall": {"worker": 0.5, "total": 0.5}, "byApproach": {},
             "providers": {"overall": {key: 1.2}, "byApproach": {}}}
    assert spend_caps.spent_cap(caps, spend, 1, "worker", provider=key) is None
    assert spend_caps.warnings_reached(caps, spend, 1, "worker", provider=key) == []
