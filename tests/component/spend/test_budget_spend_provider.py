"""v0.40 (#325, D): `ralphctl budget <run> --spend / --spend-approach` with a
provider key, and `resume` of a run `exhausted` by `spend:<provider>`.

The CLI half drives the real `ralphctl` through tests/test_cli_docker.py's
`Ctl` (stub docker, temp registry); the live half drives the real
`PATCH /config/budget` route and the engine's dispatch boundary with fake hats
and injected costs, so no test spends a dollar or waits out a clock."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
import yaml
from tests.component.cli.test_cli_docker import Ctl

from ralphd.engine import spend_caps
from ralphd.engine.api import create_app
from ralphd.engine.config import JobConfig
from tests.component.spend import test_spend_provider_enforcement as enf
from tests.conftest import scripted_supervisor

pytestmark = [pytest.mark.smoke, pytest.mark.fast]

AIGW = "aigw-openai"
BEDROCK = "amazon-bedrock"
MODEL = f"{AIGW}/gpt-5"
PRICING = f"pricing:\n  models:\n    \"{AIGW}/*\": {{input: 1.0, output: 2.0}}\n"
LEVELS = [("overall", "--spend", "--spend-cap"),
          ("per_approach", "--spend-approach", "--spend-cap-approach")]
OTHER = {"overall": "per_approach", "per_approach": "overall"}
LABEL = {"overall": "spend cap", "per_approach": "spend cap per approach"}


def _line(level: str, was: str, now: str) -> str:
    """The report line `budget` prints for a change to `AIGW`'s cap."""
    return f"{LABEL[level]} {AIGW} (provider): {was} -> {now}"


@pytest.fixture
def ctl(tmp_path, capsys):
    c = Ctl(tmp_path, capsys)
    (c.registry / "config.yaml").write_text(PRICING)
    return c


def _job_path(ctl: Ctl, run_id: str) -> Path:
    matches = list(ctl.tmp.glob(f"**/configs/{run_id}/job.yaml"))
    assert len(matches) == 1, matches
    return matches[0]


def _job(ctl: Ctl, run_id: str) -> dict:
    return yaml.safe_load(_job_path(ctl, run_id).read_text())


def _start(ctl: Ctl, run_id: str, *extra: str, model: str = MODEL):
    res = ctl.run("start", "--prd", str(ctl.prd), "--llm", "none",
                  "--run-id", run_id, "--model", model, *extra)
    assert res.returncode == 0, res.stderr
    return res


def _entry(usd: float, source: str) -> dict:
    return {"usd": usd, "source": source}


def _docker_runs(ctl: Ctl) -> list[list[str]]:
    return [a for a in ctl.recorded() if a[:2] == ["run", "-d"]]


def _start_with_provider_cap(ctl: Ctl, run_id: str, origin: str, level: str,
                             flag: str, usd: float = 4.0) -> None:
    """Start a run whose `AIGW` cap at `level` comes from `origin`."""
    if origin == "registry":
        (ctl.registry / "config.yaml").write_text(
            PRICING + f"spend_caps:\n  {level}:\n    {AIGW}: {usd}\n")
        _start(ctl, run_id)
    elif origin == "template":
        tdir = ctl.registry / "templates" / "caps"
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / "job.yaml").write_text(
            f"spend_caps:\n  {level}:\n    {AIGW}: {usd}\n")
        _start(ctl, run_id, "--template", "caps")
    else:
        _start(ctl, run_id, flag, f"{AIGW}={usd}")


# -- (1) set and top up, overriding each origin, at both levels -----------------

@pytest.mark.parametrize("level,flag,cap_flag", LEVELS)
@pytest.mark.parametrize("origin", ["registry", "template", "flag"])
@pytest.mark.parametrize("spec,expected", [
    (f"{AIGW}=+3", 7.0),        # top-up of the inherited 4
    (f"{AIGW}=11.5", 11.5),     # set
])
def test_a_provider_entry_from_any_origin_is_set_or_topped_up_with_source_budget(
        ctl, level, flag, cap_flag, origin, spec, expected):
    _start_with_provider_cap(ctl, "bp-set", origin, level, cap_flag)
    assert _job(ctl, "bp-set")["spend_caps"][level][AIGW] == _entry(4.0, origin)
    res = ctl.run("budget", "bp-set", flag, spec)
    assert res.returncode == 0, res.stderr
    assert _job(ctl, "bp-set")["spend_caps"] == {
        level: {AIGW: _entry(expected, "budget")}}
    # the override names the layer it replaced
    assert res.stdout.strip() == _line(level, f"$4 ({origin})",
                                       f"${expected:g} (budget)")


@pytest.mark.parametrize("level,flag,cap_flag", LEVELS)
def test_a_provider_with_no_cap_is_set_but_not_topped_up(ctl, level, flag, cap_flag):
    _start(ctl, "bp-new", cap_flag, "review=2")
    res = ctl.run("budget", "bp-new", flag, f"{AIGW}=+3")
    assert res.returncode == 2 and AIGW in res.stderr
    res = ctl.run("budget", "bp-new", flag, f"{AIGW}=6")
    assert res.returncode == 0, res.stderr
    assert _job(ctl, "bp-new")["spend_caps"][level] == {
        "review": _entry(2.0, "flag"), AIGW: _entry(6.0, "budget")}
    assert res.stdout.strip() == _line(level, "none", "$6 (budget)")


# -- (2) =0 and =none remove the entry from the selected level only --------------

@pytest.mark.parametrize("level,flag,cap_flag", LEVELS)
@pytest.mark.parametrize("word", ["0", "none"])
def test_zero_and_none_remove_the_provider_entry_from_the_selected_level_only(
        ctl, level, flag, cap_flag, word):
    other_flag = next(c for lv, _f, c in LEVELS if lv == OTHER[level])
    _start(ctl, "bp-rm", cap_flag, f"{AIGW}=4", cap_flag, "review=2",
           other_flag, f"{AIGW}=9")
    res = ctl.run("budget", "bp-rm", flag, f"{AIGW}={word}")
    assert res.returncode == 0, res.stderr
    caps = _job(ctl, "bp-rm")["spend_caps"]
    assert AIGW not in caps[level]
    assert caps[level] == {"review": _entry(2.0, "flag")}
    assert caps[OTHER[level]] == {AIGW: _entry(9.0, "flag")}
    assert not any(e.get("source") == "budget" and k == AIGW
                   for entries in caps.values() for k, e in entries.items())
    assert res.stdout.strip() == _line(level, "$4 (flag)", "none")


def test_a_provider_removed_from_the_registry_origin_leaves_no_entry(ctl):
    _start_with_provider_cap(ctl, "bp-rm-reg", "registry", "overall", "--spend-cap")
    res = ctl.run("budget", "bp-rm-reg", "--spend", f"{AIGW}=none")
    assert res.returncode == 0, res.stderr
    assert "spend_caps" not in _job(ctl, "bp-rm-reg")
    assert res.stdout.strip() == _line("overall", "$4 (registry)", "none")


# -- (3) refusals: unused provider, unpriceable provider ------------------------

@pytest.mark.parametrize("level,flag,cap_flag", LEVELS)
@pytest.mark.parametrize("word", ["5", "+5"])
def test_a_provider_no_lineup_model_has_is_refused_listing_the_providers_in_use(
        ctl, level, flag, cap_flag, word):
    _start(ctl, "bp-unused", cap_flag, f"{AIGW}=4")
    path = _job_path(ctl, "bp-unused")
    before = path.read_text()
    res = ctl.run("budget", "bp-unused", flag, f"{BEDROCK}={word}")
    assert res.returncode == 2, res.stderr
    assert BEDROCK in res.stderr
    # each provider in use is listed with the hats whose models run on it
    assert f"providers in use: {AIGW} (planning, worker, " in res.stderr
    assert path.read_text() == before


@pytest.mark.parametrize("level,flag,cap_flag", LEVELS)
def test_an_unpriceable_provider_is_refused_naming_each_hat_and_model(
        ctl, level, flag, cap_flag):
    _start(ctl, "bp-unpriced", "--model-for", "review=anthropic/model-r",
           "--model-for", "verify=anthropic/model-v", cap_flag, f"{AIGW}=4")
    path = _job_path(ctl, "bp-unpriced")
    before = path.read_text()
    res = ctl.run("budget", "bp-unpriced", flag, "anthropic=5")
    assert res.returncode == 2, res.stderr
    assert "review" in res.stderr and "anthropic/model-r" in res.stderr
    assert "verify" in res.stderr and "anthropic/model-v" in res.stderr
    assert "worker" not in res.stderr          # aigw-openai is priced
    assert ("a spend cap on the 'anthropic' provider needs every model on it "
            "priceable") in res.stderr
    assert path.read_text() == before


@pytest.mark.parametrize("level,flag,cap_flag", LEVELS)
@pytest.mark.parametrize("specs", [("anthropic=5", "anthropic=none"),
                                   ("anthropic=+2", "anthropic=0")])
def test_an_unpriceable_provider_set_a_later_spec_removes_is_still_refused(
        ctl, level, flag, cap_flag, specs):
    """`budget` judges each provider set or top-up as written: a removal later
    in the same command does not mask an unpriceable one."""
    _start(ctl, "bp-masked", "--model-for", "review=anthropic/model-r",
           "--model-for", "verify=anthropic/model-v", cap_flag, f"{AIGW}=4")
    path = _job_path(ctl, "bp-masked")
    if specs[0].startswith("anthropic=+"):
        # job.yaml is one `key: <json>` line per key
        job = _job(ctl, "bp-masked")
        job["spend_caps"].setdefault(level, {})["anthropic"] = _entry(3.0, "budget")
        path.write_text("".join(f"{k}: {json.dumps(v)}\n" for k, v in job.items()))
    before = path.read_text()
    args = [a for spec in specs for a in (flag, spec)]
    res = ctl.run("budget", "bp-masked", *args)
    assert res.returncode == 2, res.stderr
    assert ("a spend cap on the 'anthropic' provider needs every model on it "
            "priceable") in res.stderr
    assert path.read_text() == before


# -- (4) live at the next boundary, and surviving resume ------------------------


def _patch(sup, body: dict) -> httpx.Response:
    async def go():
        app = create_app(sup.cfg, sup.run, sup)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://engine") as client:
            return await client.patch("/config/budget", json=body)
    return asyncio.run(go())


def _live(monkeypatch, sup) -> None:
    """Route the CLI's `api()` to `sup`'s real `PATCH /config/budget` and
    report its container running, so `ralphctl budget` takes the live path."""
    from ralphd.cli import main as cli_main

    def api(run_id, method, path, body=None, **_kw):
        assert (method, path) == ("PATCH", "/config/budget")
        resp = _patch(sup, body)
        if resp.status_code != 200:
            cli_main.die(1, resp.text)
        return resp.json()
    monkeypatch.setattr(cli_main, "api", api)
    monkeypatch.setattr(cli_main, "_container_running", lambda _name: True)


@pytest.mark.parametrize("level,flag,cap_flag", LEVELS)
@pytest.mark.parametrize("spec,now,still_spent", [
    (f"{AIGW}=+4", "$5 (budget)", False),
    (f"{AIGW}=9", "$9 (budget)", False),
    (f"{AIGW}=none", "none", False),
    (f"{AIGW}=0", "none", False),
    (f"{AIGW}=+0.1", "$1.1 (budget)", True),   # $1.10, not past the $1.20 spent
])
def test_a_live_provider_change_applies_at_the_next_dispatch_boundary(
        ctl, monkeypatch, level, flag, cap_flag, spec, now, still_spent):
    """`ralphctl budget` on a live run: the engine's answer is reported as a
    provider cap, written to job.yaml, and decides the next dispatch."""
    _start(ctl, "bp-live", cap_flag, f"{AIGW}=1")
    # the engine prices the lineup from the same `pricing:` job.yaml carries
    sup = enf._direct(ctl.tmp, [0.6, 0.6, 0.6, 0.6],
                      spend_caps=enf._caps(**{level: {AIGW: 1.0}}),
                      pricing=yaml.safe_load(PRICING)["pricing"])
    assert enf._refused(sup) is None
    assert enf._refused(sup) is None
    assert enf._refused(sup) is not None        # $1.20 of $1.00: spent
    _live(monkeypatch, sup)
    res = ctl.run("budget", "bp-live", flag, spec)
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == _line(level, "$1 (flag)", now)
    recorded = (_job(ctl, "bp-live").get("spend_caps") or {}).get(level) or {}
    assert recorded == sup.cfg.spend_caps.get(level, {})
    assert (AIGW in recorded) is (now != "none")
    dispatched = len(sup.runner.models)
    spent = enf._refused(sup)
    assert (spent is not None) is still_spent
    assert len(sup.runner.models) == dispatched + (0 if still_spent else 1)


@pytest.mark.parametrize("word", ["5", "+5"])
def test_the_engine_refuses_a_live_provider_no_lineup_model_has(tmp_path, word):
    caps = enf._caps(overall={AIGW: 1.0})
    sup = enf._direct(tmp_path, [], spend_caps=caps)
    resp = _patch(sup, {"spendCaps": {"overall": [f"{BEDROCK}={word}"]}})
    assert resp.status_code == 422, resp.text
    # the engine's own lineup, each provider with the hats on it
    assert f"{AIGW} (worker" in resp.text and "anthropic (planning" in resp.text
    assert sup.cfg.spend_caps == caps


@pytest.mark.parametrize("level", ["overall", "per_approach"])
@pytest.mark.parametrize("word", ["5", "+2"])
def test_the_engine_refuses_a_live_unpriceable_provider_naming_each_hat_and_model(
        tmp_path, level, word):
    """PATCH /config/budget refuses a provider cap set or topped up on a
    provider a lineup model of which has no price (422), as `start` and
    `ralphctl budget` refuse it, and the live caps are left as they were."""
    models = {**enf._MODELS, "review": "anthropic/model-r",
              "verify": "anthropic/model-v"}
    caps = enf._caps(**{level: {"anthropic": 3.0}})
    sup = enf._direct(tmp_path, [], spend_caps=caps, models=models)
    resp = _patch(sup, {"spendCaps": {level: [f"anthropic={word}"]}})
    assert resp.status_code == 422, resp.text
    assert "review" in resp.text and "anthropic/model-r" in resp.text
    assert "verify" in resp.text and "anthropic/model-v" in resp.text
    assert ("a spend cap on the 'anthropic' provider needs every model on it "
            "priceable") in resp.text
    assert sup.cfg.spend_caps == caps


UNPRICED = {**enf._MODELS, "review": "anthropic/model-r",
            "verify": "anthropic/model-v"}
PRICED = yaml.safe_load(PRICING)["pricing"]


def _budget_events(sup) -> list[dict]:
    path = Path(sup.run.root) / "events.jsonl"
    rows = ([json.loads(x) for x in path.read_text().splitlines() if x.strip()]
            if path.exists() else [])
    return [r for r in rows if r.get("type") == "budget_changed"]


@pytest.mark.parametrize("level", ["overall", "per_approach"])
@pytest.mark.parametrize("word", ["5", "+2"])
def test_a_refused_provider_cap_changes_no_budget_in_a_combined_request(
        tmp_path, level, word):
    """The refusal is decided before any knob is applied: an iteration top-up
    riding with an unpriceable provider cap leaves the iteration budget
    unchanged and emits no budget_changed event."""
    caps = enf._caps(**{level: {"anthropic": 3.0}})
    sup = enf._direct(tmp_path, [], spend_caps=caps, models=UNPRICED)
    resp = _patch(sup, {"iterations": "+10",
                        "spendCaps": {level: [f"anthropic={word}"]}})
    assert resp.status_code == 422, resp.text
    assert "anthropic/model-r" in resp.text and "anthropic/model-v" in resp.text
    assert sup.cfg.iterations == enf._CFG["iterations"]
    assert sup.cfg.spend_caps == caps
    assert _budget_events(sup) == []


def test_a_refused_provider_entry_blocks_a_valid_entry_beside_it(tmp_path):
    """One request naming a priceable hat cap at one level and an unpriceable
    provider cap at the other applies neither."""
    caps = enf._caps(overall={"anthropic": 3.0})
    sup = enf._direct(tmp_path, [], spend_caps=caps, models=UNPRICED)
    resp = _patch(sup, {"spendCaps": {"overall": ["anthropic=+1"],
                                       "per_approach": [f"{AIGW}=2", "worker=1"]},
                        "maxApproaches": 5})
    assert resp.status_code == 422, resp.text
    assert sup.cfg.spend_caps == caps
    assert sup.cfg.max_approaches == enf._CFG["max_approaches"]
    assert _budget_events(sup) == []


@pytest.mark.parametrize("level", ["overall", "per_approach"])
def test_a_removal_of_an_unpriceable_provider_cap_is_not_refused(tmp_path, level):
    caps = enf._caps(**{level: {"anthropic": 3.0}})
    sup = enf._direct(tmp_path, [], spend_caps=caps, models=UNPRICED)
    resp = _patch(sup, {"spendCaps": {level: ["anthropic=none"]}})
    assert resp.status_code == 200, resp.text
    assert "anthropic" not in sup.cfg.spend_caps.get(level, {})


@pytest.mark.parametrize("level", ["overall", "per_approach"])
def test_a_valid_combined_iteration_and_provider_cap_update_applies_both(
        tmp_path, level):
    caps = enf._caps(**{level: {AIGW: 1.0}})
    sup = enf._direct(tmp_path, [], spend_caps=caps, pricing=PRICED)
    resp = _patch(sup, {"iterations": "+10",
                        "spendCaps": {level: [f"{AIGW}=+4"]}})
    assert resp.status_code == 200, resp.text
    assert sup.cfg.iterations == enf._CFG["iterations"] + 10
    assert sup.cfg.spend_caps[level][AIGW]["usd"] == 5.0
    fields = [e["field"] for e in _budget_events(sup)]
    assert fields == ["iterations", "spendCaps"]


@pytest.mark.parametrize("level,flag,cap_flag", LEVELS)
def test_a_provider_change_is_still_in_force_after_resume(ctl, level, flag, cap_flag):
    _start(ctl, "bp-persist", cap_flag, f"{AIGW}=1")
    res = ctl.run("budget", "bp-persist", flag, f"{AIGW}=+4")
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == _line(level, "$1 (flag)", "$5 (budget)")
    res = ctl.run("resume", "bp-persist")
    assert res.returncode == 0, res.stderr
    cfg = JobConfig.load(_job_path(ctl, "bp-persist"))
    assert cfg.spend_caps == {level: {AIGW: _entry(5.0, "budget")}}


# -- (5) resume of a run exhausted by a provider cap ------------------------------

def _exhaust(ctl: Ctl, run_id: str, reason: str, spend: dict, approach: int = 1):
    rdir = next(ctl.tmp.glob(f"**/runs/{run_id}"))
    (rdir / "status.json").write_text(json.dumps({
        "state": "exhausted", "exhaustedBudget": reason, "approach": approach,
        "spend": spend}))


def test_resume_of_a_provider_exhausted_run_names_each_cap_still_spent(ctl):
    _start(ctl, "bp-resume", "--spend-cap", f"{AIGW}=1.5", "--spend-cap", "total=30",
           "--spend-cap-approach", f"{AIGW}=0.75", "--spend-cap", "review=50")
    _exhaust(ctl, "bp-resume", f"spend:{AIGW}", {
        "overall": {"worker": 1.8, "total": 3.4},
        "byApproach": {"1": {"worker": 0.8}},
        "providers": {"overall": {AIGW: 1.8},
                      "byApproach": {"1": {AIGW: 0.8}}}})
    started = len(_docker_runs(ctl))
    res = ctl.run("resume", "bp-resume")
    assert res.returncode == 2, res.stderr
    assert f"overall cap on the {AIGW} provider: $1.80 spent of $1.50" in res.stderr
    assert f"per approach cap on the {AIGW} provider: $0.80 spent of $0.75" in res.stderr
    assert f"--spend {AIGW}=+USD" in res.stderr
    assert "cap on total" not in res.stderr and "cap on review" not in res.stderr
    assert len(_docker_runs(ctl)) == started, "a refused resume starts no container"


def test_resume_is_accepted_once_a_top_up_or_removal_lifts_every_provider_cap(ctl):
    _start(ctl, "bp-resume2", "--spend-cap", f"{AIGW}=1.5",
           "--spend-cap-approach", f"{AIGW}=0.75")
    _exhaust(ctl, "bp-resume2", f"spend:{AIGW}", {
        "overall": {"worker": 1.8, "total": 1.8},
        "providers": {"overall": {AIGW: 1.8}, "byApproach": {"1": {AIGW: 0.8}}}})
    assert ctl.run("budget", "bp-resume2", "--spend", f"{AIGW}=+2").returncode == 0
    started = len(_docker_runs(ctl))
    res = ctl.run("resume", "bp-resume2")
    assert res.returncode == 2
    assert f"per approach cap on the {AIGW} provider" in res.stderr
    assert f"overall cap on the {AIGW} provider" not in res.stderr
    assert ctl.run("budget", "bp-resume2", "--spend-approach",
                   f"{AIGW}=none").returncode == 0
    res = ctl.run("resume", "bp-resume2")
    assert res.returncode == 0, res.stderr
    assert len(_docker_runs(ctl)) == started + 1


def test_the_provider_hats_are_dispatched_again_once_the_cap_is_lifted(tmp_path):
    """Engine side of the resume: the second process reads the lifted caps
    (as `JobConfig.load` does from job.yaml) and dispatches the provider's hat."""
    sup_for = scripted_supervisor(
        run_id="bp-resume-engine", iterations=60, vigilant=False, on_complete="exit",
        infra_outage_budget_s=1000.0)
    root = tmp_path / "run"
    models = dict(enf._MODELS)
    first = sup_for(root, {"planning": [enf._plan(0.1)], "worker": [enf._work(0.6)]},
                    models=models, spend_caps=enf._caps(overall={AIGW: 1.0}),
                    max_approaches=3)
    enf.RunDir(root=root).update_status(state="starting")
    assert asyncio.run(asyncio.wait_for(first._run_job_core(), 120)) == "exhausted"
    assert first.runner.calls["worker"] == 2
    status = json.loads((root / "status.json").read_text())
    assert status["exhaustedBudget"] == f"spend:{AIGW}"
    assert spend_caps.spent_caps(first.cfg.spend_caps, status["spend"],
                                 status["approach"]), "the cap is still spent"

    lifted = spend_caps.apply_budget_specs(
        first.cfg.spend_caps, {"overall": [(AIGW, "add", 1.0)]})
    assert lifted["overall"][AIGW] == _entry(2.0, "budget")
    assert not spend_caps.spent_caps(lifted, status["spend"], status["approach"])
    second = sup_for(root, {"worker": [enf._work(0.6)]}, models=models,
                     spend_caps=lifted, max_approaches=3)
    final = asyncio.run(asyncio.wait_for(second._run_job_core(), 120))
    assert second.runner.calls["worker"] >= 1, "the provider's hat was not dispatched"
    status = json.loads((root / "status.json").read_text())
    assert status["spend"]["providers"]["overall"][AIGW] > 1.2
    assert final == "exhausted" and status["exhaustedBudget"] == f"spend:{AIGW}"


# -- the documents ---------------------------------------------------------------

_ROOT = Path(__file__).resolve().parent.parent.parent.parent


@pytest.mark.parametrize("doc", ["docs/cli.md", "SPEC.md"])
def test_the_docs_describe_the_provider_forms_of_budget_and_the_resume_gate(doc):
    text = " ".join((_ROOT / doc).read_text().split())
    assert "--spend <PROVIDER>" in text or "--spend PROVIDER" in text
    assert "providers in use" in text
    assert "spend:<provider>" in text
