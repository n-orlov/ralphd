"""v0.41 A.3: `ralphctl start --dead-end resolve|pause` (default `resolve`),
recorded in job.yaml with its source, shown by `ralphctl status`, changeable
on `resume`; an unknown value exits 2 naming the choices.

The same `Ctl` shape as `test_cli_prd_brief.py` (real `ralphctl`, stub
recording docker, temp registry).
"""

from __future__ import annotations

import json

import yaml
from tests.component.cli.test_cli_docker import Ctl, ctl, unix_sock  # noqa: F401
from tests.covers import covers

__all__ = ["ctl", "unix_sock"]

pytestmark = covers("SPEC §10.2", "SPEC §6.2", reference=True)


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


def test_dead_end_defaults_to_resolve_with_source_default(ctl):
    res = _start(ctl, "de-default")
    assert res.returncode == 0, res.stderr
    job = _job_yaml(ctl, "de-default")
    assert job["dead_end"] == "resolve"
    assert job["dead_end_source"] == "default"


def test_the_flag_is_accepted_and_recorded_with_its_source(ctl):
    res = _start(ctl, "de-flag", "--dead-end", "pause")
    assert res.returncode == 0, res.stderr
    job = _job_yaml(ctl, "de-flag")
    assert job["dead_end"] == "pause"
    assert job["dead_end_source"] == "flag"


def test_a_template_value_is_recorded_as_template_and_the_flag_wins(ctl):
    _template(ctl, "de-tpl", "dead_end: pause\n")
    res = _start(ctl, "de-tpl-run", "--template", "de-tpl")
    assert res.returncode == 0, res.stderr
    job = _job_yaml(ctl, "de-tpl-run")
    assert (job["dead_end"], job["dead_end_source"]) == ("pause", "template")

    res = _start(ctl, "de-tpl-flag", "--template", "de-tpl", "--dead-end", "resolve")
    assert res.returncode == 0, res.stderr
    job = _job_yaml(ctl, "de-tpl-flag")
    assert (job["dead_end"], job["dead_end_source"]) == ("resolve", "flag")


def test_an_unknown_value_exits_2_naming_the_choices(ctl):
    res = _start(ctl, "de-bogus", "--dead-end", "sometimes")
    assert res.returncode == 2
    assert "resolve" in res.stderr and "pause" in res.stderr
    assert "sometimes" in res.stderr


def test_an_unknown_template_value_exits_2_naming_the_choices(ctl):
    _template(ctl, "de-bad-tpl", "dead_end: never\n")
    res = _start(ctl, "de-bad-tpl-run", "--template", "de-bad-tpl")
    assert res.returncode == 2
    assert "resolve" in res.stderr and "pause" in res.stderr


def test_status_shows_the_setting_and_its_source(ctl):
    assert _start(ctl, "de-status", "--dead-end", "pause").returncode == 0
    run_dir = ctl.registry / "runs" / "de-status"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "status.json").write_text(json.dumps({
        "state": "awaiting_input",
        "deadEnd": {"kind": "unreachable", "tasks": ["001", "002"],
                    "approach": 1, "state": "escalated"}}))
    res = ctl.run("--json", "status", "de-status")
    assert res.returncode == 0, res.stderr
    shown = json.loads(res.stdout)
    assert shown["deadEndSetting"] == {"value": "pause", "source": "flag"}
    res = ctl.run("status", "de-status")
    assert "dead end:  pause (source flag)" in res.stdout
    assert "at a dead end: unreachable (escalated; tasks 001, 002)" in res.stdout


def test_resume_changes_it_and_records_resume_as_the_source(ctl):
    assert _start(ctl, "de-resume", "--dead-end", "pause").returncode == 0
    res = ctl.run("resume", "de-resume", "--dead-end", "resolve")
    assert res.returncode == 0, res.stderr
    job = _job_yaml(ctl, "de-resume")
    assert (job["dead_end"], job["dead_end_source"]) == ("resolve", "resume")
    # a plain resume leaves it alone
    assert ctl.run("resume", "de-resume").returncode == 0
    assert _job_yaml(ctl, "de-resume")["dead_end"] == "resolve"


def test_resume_refuses_an_unknown_value_and_changes_nothing(ctl):
    assert _start(ctl, "de-resume-bad", "--dead-end", "pause").returncode == 0
    res = ctl.run("resume", "de-resume-bad", "--dead-end", "bogus")
    assert res.returncode == 2
    assert "resolve" in res.stderr and "pause" in res.stderr
    job = _job_yaml(ctl, "de-resume-bad")
    assert (job["dead_end"], job["dead_end_source"]) == ("pause", "flag")


def test_a_run_on_the_default_prints_what_0_40_printed(ctl):
    assert _start(ctl, "de-quiet").returncode == 0
    run_dir = ctl.registry / "runs" / "de-quiet"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "status.json").write_text(json.dumps({"state": "running"}))
    shown = json.loads(ctl.run("--json", "status", "de-quiet").stdout)
    assert "deadEndSetting" not in shown and "deadEnd" not in shown
    assert "dead end" not in ctl.run("status", "de-quiet").stdout
