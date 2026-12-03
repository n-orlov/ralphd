"""v0.40 B.1 / D / E: the read-only readers of a run dir an older engine left
see the provider spend the engine itself rebuilds.

A 0.39 `status.json` has hat counters and no `providers`; a 0.38 one has no
`spend` at all. `RunDir.read_spend` rebuilds the provider counters from the
iteration records' `model`, and `resume` preflight, `status`, `cost` and the
hub's cost view and run-detail bars must read that same document rather than
the raw `status.spend` (which has no provider counters): a spent provider cap
shows its true amount and refuses `resume`, exit 2, with no container started.
The persisted hat counters are never replaced by a rebuilt figure.
"""

from __future__ import annotations

import json

import pytest
from tests.component.spend.test_budget_spend_provider import AIGW, LEVELS, _docker_runs, _start, ctl  # noqa: F401
from tests.component.spend.test_spend_provider_compat_039 import SPEND_039, _write_039_run_dir

from ralphd.cli.ui_server import cost_view, run_detail
from ralphd.engine.state import RunDir

pytestmark = [pytest.mark.smoke, pytest.mark.fast]

LEVEL_KEY = {"overall": "overall", "per_approach": "approaches"}


def _legacy(ctl, run_id="legacy", *, exhausted=True, **status):
    """A started run (hat cap `worker=0.5`) whose dir is rewritten as 0.39
    left it: records for $0.70 on `AIGW`, hat counters, no provider counters."""
    _start(ctl, run_id, "--spend-cap", "worker=0.5")
    root = next(ctl.tmp.glob(f"**/runs/{run_id}"))
    extra = {"exhaustedBudget": "spend:worker"} if exhausted else {}
    _write_039_run_dir(root, "exhausted" if exhausted else "stopped",
                       **extra, **status)
    return root


def _provider_cell(entry, level):
    if level == "overall":
        return entry["overall"]
    # `status` carries the current approach's cell, `cost` one per approach
    cell = entry["perApproach"] if "perApproach" in entry else entry["approaches"][0]
    return {k: cell[k] for k in ("cap", "spend", "source")}


def _provider_entry(ctl, command, run_id="legacy"):
    result = ctl.run("--json", command, run_id)
    assert result.returncode == 0, result.stderr
    [entry] = [e for e in json.loads(result.stdout)["spendCaps"]
               if e["kind"] == "provider"]
    return entry


@pytest.mark.parametrize("level,flag,cap_flag", LEVELS)
def test_resume_of_an_upgraded_039_run_names_the_spent_provider_cap(
        ctl, level, flag, cap_flag):
    root = _legacy(ctl)
    assert ctl.run("budget", "legacy", "--spend", "worker=+2").returncode == 0
    assert ctl.run("budget", "legacy", flag, f"{AIGW}=0.5").returncode == 0
    assert RunDir(root).read_spend()["providers"]["overall"][AIGW] == pytest.approx(0.7)
    starts = len(_docker_runs(ctl))
    result = ctl.run("resume", "legacy")
    assert (result.returncode, len(_docker_runs(ctl)) - starts) == (2, 0), (
        result.stdout, result.stderr)
    where = "overall" if level == "overall" else "per approach"
    assert f"{where} cap on the {AIGW} provider: $0.70 spent of $0.50" in result.stderr
    assert "worker" not in result.stderr.split("still spent:")[1].split("raise or")[0]


@pytest.mark.parametrize("level,flag,cap_flag", LEVELS)
def test_resume_of_a_038_run_dir_with_no_spend_key_names_the_spent_provider_cap(
        ctl, level, flag, cap_flag):
    root = _legacy(ctl)
    status = json.loads((root / "status.json").read_text())
    del status["spend"]
    (root / "status.json").write_text(json.dumps(status))
    assert ctl.run("budget", "legacy", "--spend", "worker=+2").returncode == 0
    assert ctl.run("budget", "legacy", flag, f"{AIGW}=0.5").returncode == 0
    starts = len(_docker_runs(ctl))
    result = ctl.run("resume", "legacy")
    assert (result.returncode, len(_docker_runs(ctl)) - starts) == (2, 0), result.stderr
    assert f"the {AIGW} provider: $0.70 spent of $0.50" in result.stderr


def test_resume_of_an_upgraded_run_whose_provider_cap_is_above_its_spend_starts(ctl):
    _legacy(ctl)
    assert ctl.run("budget", "legacy", "--spend", "worker=+2").returncode == 0
    assert ctl.run("budget", "legacy", "--spend", f"{AIGW}=5").returncode == 0
    starts = len(_docker_runs(ctl))
    result = ctl.run("resume", "legacy")
    assert (result.returncode, len(_docker_runs(ctl)) - starts) == (0, 1), result.stderr


@pytest.mark.parametrize("command", ["status", "cost"])
@pytest.mark.parametrize("level,flag,cap_flag", LEVELS)
def test_status_and_cost_show_the_rebuilt_provider_spend_at_each_level(
        ctl, command, level, flag, cap_flag):
    _legacy(ctl)
    assert ctl.run("budget", "legacy", flag, f"{AIGW}=0.5").returncode == 0
    entry = _provider_entry(ctl, command)
    assert _provider_cell(entry, level) == {"cap": 0.5, "spend": pytest.approx(0.7),
                                            "source": "budget"}
    # the hat cap keeps its persisted counter
    result = ctl.run("--json", command, "legacy")
    [hat] = [e for e in json.loads(result.stdout)["spendCaps"] if e["kind"] == "hat"]
    assert hat["overall"]["spend"] == pytest.approx(SPEND_039["overall"]["worker"])


def test_the_text_status_line_of_an_upgraded_run_carries_the_provider_spend(ctl):
    _legacy(ctl)
    assert ctl.run("budget", "legacy", "--spend", f"{AIGW}=0.5").returncode == 0
    result = ctl.run("status", "legacy")
    assert result.returncode == 0, result.stderr
    [line] = [x for x in result.stdout.splitlines() if AIGW in x and "overall" in x]
    assert "$0.70 / $0.50 overall" in line


def test_a_038_run_dir_without_a_spend_key_shows_its_rebuilt_provider_spend(ctl):
    root = _legacy(ctl)
    status = json.loads((root / "status.json").read_text())
    del status["spend"]
    (root / "status.json").write_text(json.dumps(status))
    assert ctl.run("budget", "legacy", "--spend", f"{AIGW}=0.5").returncode == 0
    entries = json.loads(ctl.run("--json", "status", "legacy").stdout)["spendCaps"]
    by_kind = {e["kind"]: e["overall"]["spend"] for e in entries}
    assert by_kind == {"hat": pytest.approx(0.6), "provider": pytest.approx(0.7)}


def test_the_hub_bar_and_cost_view_use_the_rebuilt_provider_spend(ctl):
    _legacy(ctl)
    assert ctl.run("budget", "legacy", "--spend", f"{AIGW}=0.5").returncode == 0
    [bar] = [b for b in run_detail(ctl.registry, "legacy")["status"]["spendBars"]
             if b["kind"] == "provider"]
    assert (bar["cap"], bar["spend"], bar["percent"]) == (0.5, pytest.approx(0.7), 100.0)
    [row] = [e for e in cost_view(ctl.registry, "legacy")["spendCaps"]
             if e["kind"] == "provider"]
    assert row["overall"]["spend"] == pytest.approx(0.7)


def test_persisted_provider_counters_are_shown_as_they_are_not_rebuilt(ctl):
    # a 0.40 document: its own provider counter (0.9) wins over the records' 0.7
    _legacy(ctl, spend={**SPEND_039, "providers": {
        "overall": {AIGW: 0.9}, "byApproach": {"1": {AIGW: 0.9}}}})
    assert ctl.run("budget", "legacy", "--spend", f"{AIGW}=2").returncode == 0
    assert _provider_entry(ctl, "status")["overall"]["spend"] == pytest.approx(0.9)


def test_a_run_with_no_provider_caps_shows_only_its_hat_caps_unchanged(ctl):
    _legacy(ctl)
    entries = json.loads(ctl.run("--json", "status", "legacy").stdout)["spendCaps"]
    assert [(e["kind"], e["overall"]["spend"]) for e in entries] == [("hat", 0.6)]
    assert "providers" not in json.loads(
        (next(ctl.tmp.glob("**/runs/legacy")) / "status.json").read_text())["spend"]


# -- a 0.39 run that stopped inside a later approach -------------------------
# 0.39 persists its hat counters per approach only after the approach's first
# bucket is written; a run that stopped after an approach's first completed
# iteration record but before that bucket leaves provider spend only the
# records carry. The rebuilt provider counters enumerate their own approaches.

def _later_approach_records(root, costs, *, status_approach=None, first=3):
    """Iteration records after the 0.39 fixture's two, one per `(approach,
    cost)` on `AIGW`; the persisted hat counters are left untouched."""
    for n, (approach, cost) in enumerate(costs, first):
        d = root / "iterations" / f"{n:04d}"
        d.mkdir(parents=True)
        (d / "meta.json").write_text(json.dumps({
            "number": n, "phase": "worker", "approach": approach,
            "model": f"{AIGW}/gpt-5", "endedAt": "2026-01-01T00:00:00Z",
            "usage": {"costUSD": cost}}))
    if status_approach is not None:
        status = json.loads((root / "status.json").read_text())
        status["approach"] = status_approach
        (root / "status.json").write_text(json.dumps(status))


def _cost_rows(entries, kind):
    [entry] = [e for e in entries if e["kind"] == kind]
    return {a["approach"]: a["spend"] for a in entry["approaches"]}


def test_cost_lists_a_rebuilt_provider_approach_with_no_persisted_hat_bucket(ctl):
    root = _legacy(ctl, exhausted=False)
    _later_approach_records(root, [(2, 0.65)], status_approach=2)
    assert ctl.run("budget", "legacy", "--spend-approach",
                   f"{AIGW}=0.5").returncode == 0
    cli = json.loads(ctl.run("--json", "cost", "legacy").stdout)["spendCaps"]
    hub = cost_view(ctl.registry, "legacy")["spendCaps"]
    for entries in (cli, hub):
        assert _cost_rows(entries, "provider") == {
            1: pytest.approx(0.7), 2: pytest.approx(0.65)}
    # offline status and the hub bar read the same approach 2 cell
    [cell] = [e["perApproach"] for e in json.loads(
        ctl.run("--json", "status", "legacy").stdout)["spendCaps"]
        if e["kind"] == "provider"]
    assert (cell["cap"], cell["spend"]) == (0.5, pytest.approx(0.65))


def test_cost_lists_every_later_approach_the_records_cover(ctl):
    # a case the finding did not name: two later approaches, neither persisted
    root = _legacy(ctl, exhausted=False)
    _later_approach_records(root, [(2, 0.2), (3, 0.3), (3, 0.05)],
                            status_approach=3)
    assert ctl.run("budget", "legacy", "--spend-approach",
                   f"{AIGW}=1").returncode == 0
    assert _cost_rows(json.loads(ctl.run("--json", "cost", "legacy").stdout)
                      ["spendCaps"], "provider") == {
        1: pytest.approx(0.7), 2: pytest.approx(0.2), 3: pytest.approx(0.35)}
    text = ctl.run("cost", "legacy")
    assert text.returncode == 0, text.stderr
    assert "$0.35" in text.stdout


def test_a_038_run_with_two_approaches_lists_both_provider_approaches(ctl):
    # a case the finding did not name: no `spend` key at all, rebuilt whole
    root = _legacy(ctl, exhausted=False)
    _later_approach_records(root, [(2, 0.4)], status_approach=2)
    status = json.loads((root / "status.json").read_text())
    del status["spend"]
    (root / "status.json").write_text(json.dumps(status))
    assert ctl.run("budget", "legacy", "--spend-approach",
                   f"{AIGW}=2").returncode == 0
    assert _cost_rows(cost_view(ctl.registry, "legacy")["spendCaps"],
                      "provider") == {1: pytest.approx(0.7), 2: pytest.approx(0.4)}


def test_the_hat_rows_of_such_a_run_keep_their_persisted_approaches(ctl):
    # the legacy hat counters are never re-derived or padded with a $0 row
    root = _legacy(ctl, exhausted=False)
    _later_approach_records(root, [(2, 0.65)], status_approach=2)
    assert ctl.run("budget", "legacy", "--spend-approach", "worker=5").returncode == 0
    assert ctl.run("budget", "legacy", "--spend-approach",
                   f"{AIGW}=5").returncode == 0
    entries = json.loads(ctl.run("--json", "cost", "legacy").stdout)["spendCaps"]
    assert _cost_rows(entries, "hat") == {
        1: pytest.approx(SPEND_039["byApproach"]["1"]["worker"])}
    assert set(_cost_rows(entries, "provider")) == {1, 2}


def test_resume_refuses_a_spent_approach_cap_rebuilt_only_from_later_records(ctl):
    root = _legacy(ctl)
    _later_approach_records(root, [(2, 0.65)], status_approach=2)
    assert ctl.run("budget", "legacy", "--spend", "worker=+2").returncode == 0
    assert ctl.run("budget", "legacy", "--spend-approach",
                   f"{AIGW}=0.5").returncode == 0
    starts = len(_docker_runs(ctl))
    result = ctl.run("resume", "legacy")
    assert (result.returncode, len(_docker_runs(ctl)) - starts) == (2, 0), (
        result.stdout, result.stderr)
    assert f"per approach cap on the {AIGW} provider: $0.65 spent of $0.50" in (
        result.stderr)


# -- an approach only the hat counters represent keeps its provider row ------
# E.2 / G: the per-approach provider cap is shown beside its spend for every
# approach either the hat or the provider counters represent. An approach whose
# records name no model has hat spend and no provider cell: its provider row is
# `0.0` against the cap, on the CLI and the hub alike.

def _hat_only_second_approach(ctl, *, saved_providers):
    """Approach 1 spent $0.70 on `AIGW`; approach 2 has hat spend ($0.30) and
    a completed record that names no model, so no provider attribution."""
    root = _legacy(ctl, exhausted=False)
    status = json.loads((root / "status.json").read_text())
    status["approach"] = 2
    status["spend"]["byApproach"]["2"] = {"worker": 0.3, "total": 0.3}
    status["spend"]["overall"] = {"worker": 0.9, "total": 1.0}
    if saved_providers:
        status["spend"]["providers"] = {
            "overall": {AIGW: 0.7}, "byApproach": {"1": {AIGW: 0.7}}}
    (root / "status.json").write_text(json.dumps(status))
    record = root / "iterations" / "0003" / "meta.json"
    record.parent.mkdir()
    record.write_text(json.dumps({
        "number": 3, "phase": "worker", "approach": 2,
        "endedAt": "2026-01-01T00:00:00Z", "usage": {"costUSD": 0.3}}))
    for cap in (f"{AIGW}=1", "worker=5", "total=5"):
        assert ctl.run("budget", "legacy", "--spend-approach", cap).returncode == 0
    return root


def _cap_rows(entries, kind):
    [entry] = [e for e in entries if e["kind"] == kind]
    return [(a["approach"], a["spend"], a["cap"]) for a in entry["approaches"]]


def _cost_surfaces(ctl):
    cli = json.loads(ctl.run("--json", "cost", "legacy").stdout)["spendCaps"]
    hub = cost_view(ctl.registry, "legacy")["spendCaps"]
    return {"cli": cli, "hub": hub}


@pytest.mark.parametrize("saved_providers", [False, True],
                         ids=["rebuilt-providers", "persisted-providers"])
def test_cost_keeps_a_hat_recorded_approach_with_zero_attributable_provider_spend(
        ctl, saved_providers):
    _hat_only_second_approach(ctl, saved_providers=saved_providers)
    for surface, entries in _cost_surfaces(ctl).items():
        assert _cap_rows(entries, "provider") == [
            (1, pytest.approx(0.7), 1.0), (2, 0.0, 1.0)], surface
        # the hat and total rows keep the persisted hat approach set
        assert [a for a, *_ in _cap_rows(entries, "hat")] == [1, 2], surface


def test_cost_lists_a_provider_only_approach_beside_a_hat_recorded_one(ctl):
    # both sides of the approach set at once: approach 2 is hat-only, approach 3
    # exists only in the records' provider attribution
    root = _hat_only_second_approach(ctl, saved_providers=False)
    _later_approach_records(root, [(3, 0.65)], first=4)
    for surface, entries in _cost_surfaces(ctl).items():
        assert _cap_rows(entries, "provider") == [
            (1, pytest.approx(0.7), 1.0), (2, 0.0, 1.0),
            (3, pytest.approx(0.65), 1.0)], surface
        # the hat rows are the persisted hat approaches, never padded with 3
        assert [a for a, *_ in _cap_rows(entries, "hat")] == [1, 2], surface
        assert [a for a, *_ in _cap_rows(entries, "total")] == [1, 2], surface


# -- a hat-only run's offline readers keep 0.39 behaviour ----------------------
# K.1 / Non-negotiable 5: a run with no provider cap has nothing to rebuild. 0.39
# writes a completed iteration's `meta.json` before its separate spend counter
# update, so a stopped run can hold a paid record and no committed `spend` key;
# every offline reader shows the persisted counters (none) as 0.39 does. Only a
# run with a provider cap rebuilds missing provider counters from the records.

def _paid_record_no_spend_key(ctl, *caps, state="stopped", **status):
    """A stopped run configured with `caps` (`--spend-cap` specs) whose only
    completed record cost $0.60 on `AIGW` and whose status.json has no
    `spend` key."""
    args = [a for cap in caps for a in ("--spend-cap", cap)]
    _start(ctl, "legacy", *args)
    root = next(ctl.tmp.glob("**/runs/legacy"))
    (root / "status.json").write_text(json.dumps(
        {"state": state, "phase": "worker", "approach": 1, **status}))
    record = root / "iterations" / "0001" / "meta.json"
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps({
        "number": 1, "phase": "worker", "approach": 1, "model": f"{AIGW}/gpt-5",
        "endedAt": "2026-01-01T00:00:00Z", "usage": {"costUSD": 0.6}}))
    return root


def _surface_cells(ctl, surface):
    """`{(kind, key): overall spend}` for every cap the surface shows."""
    if surface == "hub":
        bars = run_detail(ctl.registry, "legacy")["status"]["spendBars"]
        return {(b["kind"], b["hat"]): b["spend"] for b in bars}
    result = ctl.run("--json", surface, "legacy")
    assert result.returncode == 0, result.stderr
    return {(e["kind"], e.get("hat") or e.get("provider")): e["overall"]["spend"]
            for e in json.loads(result.stdout)["spendCaps"]}


SURFACES = ["status", "cost", "hub"]


@pytest.mark.parametrize("surface", SURFACES)
def test_a_hat_only_run_with_no_spend_key_shows_039_spend_not_a_rebuilt_one(
        ctl, surface):
    _paid_record_no_spend_key(ctl, "worker=3")
    assert _surface_cells(ctl, surface) == {("hat", "worker"): 0.0}


@pytest.mark.parametrize("surface", SURFACES)
def test_a_total_only_run_with_no_spend_key_shows_039_spend_not_a_rebuilt_one(
        ctl, surface):
    _paid_record_no_spend_key(ctl, "total=3")
    assert list(_surface_cells(ctl, surface).values()) == [0.0]


@pytest.mark.parametrize("surface", SURFACES)
def test_a_hat_only_run_shows_its_persisted_counters_whatever_the_records_say(
        ctl, surface):
    # the persisted figure is the one shown, even when the records disagree
    _paid_record_no_spend_key(ctl, "worker=3", spend={
        "overall": {"worker": 0.25, "total": 0.25},
        "byApproach": {"1": {"worker": 0.25, "total": 0.25}}})
    assert _surface_cells(ctl, surface) == {("hat", "worker"): 0.25}


def test_resume_of_a_hat_only_run_with_no_spend_key_reads_no_spent_cap(ctl):
    # 0.39's preflight reads the raw `spend`: no key, no spent cap, so the
    # cap below the records' $0.60 does not refuse the resume
    _paid_record_no_spend_key(ctl, "worker=0.5", state="exhausted",
                              exhaustedBudget="spend:worker")
    starts = len(_docker_runs(ctl))
    result = ctl.run("resume", "legacy")
    assert (result.returncode, len(_docker_runs(ctl)) - starts) == (0, 1), result.stderr


@pytest.mark.parametrize("surface", SURFACES)
def test_a_provider_cap_with_no_spend_key_rebuilds_the_counters_from_the_records(
        ctl, surface):
    _paid_record_no_spend_key(ctl, "worker=3", f"{AIGW}=1")
    assert _surface_cells(ctl, surface) == {
        ("hat", "worker"): pytest.approx(0.6),
        ("provider", AIGW): pytest.approx(0.6)}


@pytest.mark.parametrize("surface", ["cost", "hub"])
def test_a_per_approach_provider_cap_with_no_spend_key_rebuilds_its_approach(
        ctl, surface):
    _start(ctl, "legacy", "--spend-cap", "worker=3")
    root = next(ctl.tmp.glob("**/runs/legacy"))
    (root / "status.json").write_text(json.dumps(
        {"state": "stopped", "phase": "worker", "approach": 1}))
    record = root / "iterations" / "0001" / "meta.json"
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps({
        "number": 1, "phase": "worker", "approach": 1, "model": f"{AIGW}/gpt-5",
        "endedAt": "2026-01-01T00:00:00Z", "usage": {"costUSD": 0.6}}))
    assert ctl.run("budget", "legacy", "--spend-approach",
                   f"{AIGW}=1").returncode == 0
    if surface == "cost":
        entries = json.loads(ctl.run("--json", "cost", "legacy").stdout)["spendCaps"]
    else:
        entries = cost_view(ctl.registry, "legacy")["spendCaps"]
    assert _cap_rows(entries, "provider") == [(1, pytest.approx(0.6), 1.0)]


# -- a stale but present snapshot is not an absent one -------------------------
# The persisted `spend` document is read as it stands. A document that is absent
# shows $0.00; one that is present but written before the latest record's
# counter update shows its persisted counters, never replayed from the records
# and never dropped. A counter the document lacks is zero.

def _two_records_stale_snapshot(ctl, caps, spend, *, state="stopped", **status):
    """`caps` configured; iteration 1 ($0.25) is in the persisted `spend`,
    iteration 2 ($0.60, approach 1) was recorded before its counter update."""
    args = [a for cap in caps for a in ("--spend-cap", cap)]
    _start(ctl, "legacy", *args)
    root = next(ctl.tmp.glob("**/runs/legacy"))
    (root / "status.json").write_text(json.dumps(
        {"state": state, "phase": "worker", "approach": 1, "spend": spend,
         **status}))
    for number, cost in ((1, 0.25), (2, 0.6)):
        record = root / "iterations" / f"{number:04d}" / "meta.json"
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text(json.dumps({
            "number": number, "phase": "worker", "approach": 1,
            "model": f"{AIGW}/gpt-5", "endedAt": "2026-01-01T00:00:00Z",
            "usage": {"costUSD": cost}}))
    return root


STALE = {"overall": {"worker": 0.25, "total": 0.25},
         "byApproach": {"1": {"worker": 0.25, "total": 0.25}}}


@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("cap", ["worker=3", "total=3"])
def test_a_stale_snapshot_shows_its_persisted_counters_not_the_later_record(
        ctl, cap, surface):
    _two_records_stale_snapshot(ctl, [cap], STALE)
    assert list(_surface_cells(ctl, surface).values()) == [0.25]


@pytest.mark.parametrize("surface", SURFACES)
def test_a_counter_the_stale_snapshot_lacks_reads_as_zero(ctl, surface):
    # `review` has a cap but no counter in the snapshot: zero, not replayed
    _two_records_stale_snapshot(ctl, ["worker=3", "review=3"], STALE)
    assert _surface_cells(ctl, surface) == {
        ("hat", "worker"): 0.25, ("hat", "review"): 0.0}


@pytest.mark.parametrize("surface", SURFACES)
def test_a_snapshot_with_no_total_counter_reads_total_as_zero(ctl, surface):
    _two_records_stale_snapshot(ctl, ["total=3"], {"overall": {"worker": 0.25}})
    assert list(_surface_cells(ctl, surface).values()) == [0.0]


@pytest.mark.parametrize("surface", ["cost", "hub"])
def test_a_stale_snapshot_shows_its_persisted_approach_counter(ctl, surface):
    root = _two_records_stale_snapshot(ctl, ["worker=3"], STALE)
    assert ctl.run("budget", "legacy", "--spend-approach",
                   "worker=1").returncode == 0
    if surface == "cost":
        entries = json.loads(ctl.run("--json", "cost", "legacy").stdout)["spendCaps"]
    else:
        entries = cost_view(ctl.registry, "legacy")["spendCaps"]
    assert _cap_rows(entries, "hat") == [(1, 0.25, 1.0)]
    assert json.loads((root / "status.json").read_text())["spend"] == STALE


def test_resume_reads_a_stale_snapshot_as_it_stands(ctl):
    # persisted $0.25 is under the $0.5 cap although the records say $0.85
    _two_records_stale_snapshot(ctl, ["worker=0.5"], STALE, state="exhausted",
                                exhaustedBudget="spend:worker")
    starts = len(_docker_runs(ctl))
    result = ctl.run("resume", "legacy")
    assert (result.returncode, len(_docker_runs(ctl)) - starts) == (0, 1), result.stderr


def test_resume_refuses_a_stale_snapshot_that_already_spent_the_cap(ctl):
    # the other side: the persisted counter itself is at the cap
    _two_records_stale_snapshot(ctl, ["worker=0.25"], STALE, state="exhausted",
                                exhaustedBudget="spend:worker")
    starts = len(_docker_runs(ctl))
    result = ctl.run("resume", "legacy")
    assert (result.returncode, len(_docker_runs(ctl)) - starts) == (2, 0), result.stderr
    assert "$0.25 spent of $0.25" in result.stderr
