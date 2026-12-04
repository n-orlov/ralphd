"""v0.40.2 (SPEC §4.8, §10.2): `ralphctl start`'s PRD brief default and its
`--no-prd-brief` opt-out, `resume`'s replay of the value a run started with,
and the `brief` hat in the `harnesses:` table `start` writes (it follows the
router unless a layer names it).

The same `Ctl` shape as `test_cli_route_task_selection.py` (real `ralphctl`,
stub recording docker, temp registry).
"""

from __future__ import annotations

import yaml
from tests.component.cli.test_cli_docker import Ctl, ctl, unix_sock  # noqa: F401
from tests.covers import covers

__all__ = ["ctl", "unix_sock"]

pytestmark = covers("SPEC §4.8", reference=True)


def _job_yaml(c: Ctl, run_id: str) -> dict:
    matches = list(c.tmp.glob(f"**/configs/{run_id}/job.yaml"))
    assert len(matches) == 1, f"expected one job.yaml for {run_id}, found {matches}"
    return yaml.safe_load(matches[0].read_text())


def _start(c: Ctl, run_id: str, *extra: str):
    return c.run("start", "--prd", str(c.prd), "--llm", "none", "--run-id", run_id, *extra)


def _template(c: Ctl, name: str, text: str) -> None:
    tdir = c.registry / "templates" / name
    tdir.mkdir(parents=True)
    (tdir / "job.yaml").write_text(text)


def test_the_prd_brief_defaults_on(ctl):
    res = _start(ctl, "brief-default")
    assert res.returncode == 0, res.stderr
    assert _job_yaml(ctl, "brief-default")["prd_brief"] is True


def test_a_template_prd_brief_false_key_turns_it_off(ctl):
    _template(ctl, "brief-off", "prd_brief: false\n")
    res = _start(ctl, "brief-tpl-off", "--template", "brief-off")
    assert res.returncode == 0, res.stderr
    assert _job_yaml(ctl, "brief-tpl-off")["prd_brief"] is False


def test_the_flag_turns_it_off_and_wins_over_a_template(ctl):
    _template(ctl, "brief-on", "prd_brief: true\n")
    res = _start(ctl, "brief-flag", "--template", "brief-on", "--no-prd-brief")
    assert res.returncode == 0, res.stderr
    assert _job_yaml(ctl, "brief-flag")["prd_brief"] is False


def test_resume_keeps_the_value_the_run_started_with(ctl):
    assert _start(ctl, "brief-resume", "--no-prd-brief").returncode == 0
    res = ctl.run("resume", "brief-resume")
    assert res.returncode == 0, res.stderr
    assert _job_yaml(ctl, "brief-resume")["prd_brief"] is False


def test_the_brief_hat_runs_where_the_router_runs_unless_named(ctl):
    res = _start(ctl, "brief-h-router", "--harness-for", "router=codex")
    assert res.returncode == 0, res.stderr
    harnesses = _job_yaml(ctl, "brief-h-router")["harnesses"]
    assert harnesses["router"] == "codex" and harnesses["brief"] == "codex"
    assert harnesses["worker"] == "pi"

    res = _start(ctl, "brief-h-named", "--harness-for", "router=codex",
                 "--harness-for", "brief=claude-code")
    assert res.returncode == 0, res.stderr
    harnesses = _job_yaml(ctl, "brief-h-named")["harnesses"]
    assert harnesses["router"] == "codex" and harnesses["brief"] == "claude-code"


def test_the_brief_hat_takes_a_model_and_its_spend_cap_is_checked(ctl):
    res = _start(ctl, "brief-m", "--model-for", "brief=prov/brief-model")
    assert res.returncode == 0, res.stderr
    assert _job_yaml(ctl, "brief-m")["models"]["brief"] == "prov/brief-model"
    # `brief` is a cap key like any hat: its cap needs its model priced
    res = _start(ctl, "brief-cap", "--model-for", "brief=prov/brief-model",
                 "--spend-cap", "brief=3")
    assert res.returncode == 2
    assert "hat 'brief' (model prov/brief-model): no price" in res.stderr
