"""PRD v0.46 R10.2: a config file, a template, an environment variable and a
command line may still name settings of things that ralphd no longer has. They
have no effect, and one `start` or `resume` prints one warning that lists them.

The same `Ctl` shape as `test_cli_spend_caps.py` (real `ralphctl`, stub
docker, temp registry).
"""

from __future__ import annotations

import pytest
import yaml

from ralphd.cli.main import RETIRED_SETTINGS
from tests.component.cli.test_cli_docker import Ctl

ENV = "RALPHD_TASK_ABSORPTION_MAX_ITERATIONS"
PRICED = "prov/priced-model"
PRICING = "pricing:\n  models:\n    \"prov/*\": {input: 1.0, output: 2.0}\n"
WARNING = "ralphctl: warning: ignored, as ralphd no longer has what they name: "
GONE_KEYS = ("dead_end", "dead_end_source", "dead_end_resolutions",
             "dead_end_resolutions_per_task", "task_absorption_max_iterations",
             "operator_input_needed_pause")
RESOLVER_TABLES = (
    "models: {resolver: prov/own}\n"
    "model_overrides: {resolver: prov/own}\n"
    "model_tiers: {resolver: {hard: prov/own}}\n"
    "harnesses: {resolver: codex}\n"
    "spend_caps: {overall: {resolver: 2}, per_approach: {resolver: 1}}\n")


@pytest.fixture
def ctl(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv(ENV, raising=False)
    c = Ctl(tmp_path, capsys)
    (c.registry / "config.yaml").write_text(PRICING)
    return c


def _start(ctl: Ctl, run_id: str, *extra: str):
    return ctl.run("start", "--prd", str(ctl.prd), "--llm", "none",
                   "--run-id", run_id, "--model", PRICED, *extra)


def _template(ctl: Ctl, text: str):
    tdir = ctl.registry / "templates" / "old"
    tdir.mkdir(parents=True, exist_ok=True)
    (tdir / "job.yaml").write_text(text)
    return tdir


def _job_path(ctl: Ctl, run_id: str):
    [path] = ctl.tmp.glob(f"**/configs/{run_id}/job.yaml")
    return path


def _ignored(res) -> list[str]:
    """The names of the one warning, none when nothing was warned about."""
    assert res.returncode == 0, res.stderr
    lines = [line for line in res.stderr.splitlines() if "ignored, as ralphd" in line]
    assert len(lines) <= 1, res.stderr
    if not lines:
        return []
    assert lines[0].startswith(WARNING)
    return lines[0].removeprefix(WARNING).split(", ")


def _assert_no_trace(ctl: Ctl, run_id: str) -> None:
    text = _job_path(ctl, run_id).read_text()
    assert "resolver" not in text
    assert not set(GONE_KEYS) & set(yaml.safe_load(text))


@pytest.mark.parametrize("source", ["registry", "template"])
def test_a_file_that_names_them_starts_a_run_with_one_warning(ctl, source):
    text = ("dead_end: sometimes\ndead_end_resolutions: -1\n"
            "dead_end_resolutions_per_task: 3\ntask_absorption_max_iterations: 7\n"
            "operator_input_needed_pause: false\n" + RESOLVER_TABLES)
    extra = ()
    if source == "registry":
        (ctl.registry / "config.yaml").write_text(PRICING + text)
    else:
        _template(ctl, text)
        extra = ("--template", "old")

    res = _start(ctl, "from-file", *extra)

    assert _ignored(res) == [
        "dead_end", "dead_end_resolutions", "dead_end_resolutions_per_task",
        "task_absorption_max_iterations", "operator_input_needed_pause", "resolver"]
    _assert_no_trace(ctl, "from-file")


def test_a_command_line_that_names_them_starts_a_run_with_one_warning(ctl, monkeypatch):
    monkeypatch.setenv(ENV, "7")

    res = _start(ctl, "from-flags", "--dead-end", "sometimes",
                 "--no-operator-input-needed-pause",
                 "--model-for", "resolver=prov/own",
                 "--model-for-tier", "resolver:hard=prov/own",
                 "--harness-for", "resolver=codex",
                 "--spend-cap", "resolver=3", "--spend-cap-approach", "resolver=1")

    assert _ignored(res) == [
        "--dead-end", "--no-operator-input-needed-pause", "resolver", ENV]
    _assert_no_trace(ctl, "from-flags")


def test_the_variable_passed_on_to_the_job_is_warned_about(ctl):
    assert _ignored(_start(ctl, "env-pair", "--env", f"{ENV}=7")) == [ENV]


@pytest.mark.parametrize("where", ["template", "config dir"])
def test_a_prompt_override_for_the_resolver_is_warned_about(ctl, where):
    if where == "template":
        prompts = _template(ctl, "iterations: 5\n") / "prompts"
        prompts.mkdir()
        (prompts / "resolver.md").write_text("resolve it\n")
        res = _start(ctl, "prompt", "--template", "old")
    else:
        assert _start(ctl, "prompt").returncode == 0
        prompts = _job_path(ctl, "prompt").parent / "prompts"
        prompts.mkdir()
        (prompts / "resolver.md").write_text("resolve it\n")
        res = ctl.run("resume", "prompt")
    assert _ignored(res) == ["resolver"]


def test_a_launch_that_names_none_of_them_prints_no_warning(ctl):
    _template(ctl, "operator_input_needed_pause: true\nmodels: {worker: prov/own}\n")
    assert _ignored(_start(ctl, "clean", "--template", "old")) == []
    assert _ignored(ctl.run("resume", "clean")) == []


def test_each_resume_of_an_older_run_warns_once(ctl):
    assert _start(ctl, "older").returncode == 0
    path = _job_path(ctl, "older")
    # what a 0.45 `start` wrote, plus what an operator added by hand
    path.write_text(path.read_text() + (
        'dead_end: "resolve"\ndead_end_source: "default"\n'
        "dead_end_resolutions: 6\ntask_absorption_max_iterations: 3\n"
        'operator_input_needed_pause: false\nmodels: {"resolver": "prov/own"}\n'))
    before = path.read_text()
    names = ["dead_end", "dead_end_resolutions", "task_absorption_max_iterations",
             "operator_input_needed_pause"]

    assert _ignored(ctl.run("resume", "older")) == [*names, "resolver"]
    assert path.read_text() == before  # read past, not rewritten
    assert _ignored(ctl.run("resume", "older", "--dead-end", "pause")) == [
        *names, "resolver", "--dead-end"]


def test_a_job_yaml_edited_as_ordinary_yaml_resumes_with_one_warning(ctl):
    assert _start(ctl, "by-hand").returncode == 0
    path = _job_path(ctl, "by-hand")
    path.write_text("# what the operator added\n" + path.read_text() + (
        "dead_end: pause  # a plain word\n"
        "'dead_end_resolutions' : 6\n"
        "dead_end_resolutions_per_task:\n"
        "task_absorption_max_iterations: 3\n"
        "operator_input_needed_pause: no\n"
        "harnesses:\n  resolver: codex\n  verify: pi\n"))
    before = yaml.safe_load(path.read_text())
    names = [*RETIRED_SETTINGS, "operator_input_needed_pause", "resolver"]

    assert _ignored(ctl.run("resume", "by-hand", "--dead-end", "resolve")) == [
        *names, "--dead-end"]
    assert yaml.safe_load(path.read_text()) == before

    # a top-up writes the file again and keeps what the operator set
    assert _ignored(ctl.run("resume", "by-hand", "--iterations", "+5")) == names
    after = yaml.safe_load(path.read_text())
    assert after["iterations"] == before["iterations"] + 5
    assert after["harnesses"] == {"resolver": "codex", "verify": "pi"}


@pytest.mark.parametrize("line, said", [
    ("api_token: [dummy-token\n", "is not valid YAML (line "),
    (None, "must be a mapping")])
def test_a_job_yaml_that_cannot_be_read_refuses_the_resume(ctl, line, said):
    assert _start(ctl, "broken").returncode == 0
    path = _job_path(ctl, "broken")
    path.write_text("- dead_end\n" if line is None else path.read_text() + line)

    res = ctl.run("resume", "broken")

    assert res.returncode == 2
    assert f"{path} {said}" in res.stderr
    assert "dummy-token" not in res.stderr


@pytest.mark.parametrize("command", ["start", "resume"])
def test_the_help_does_not_name_the_flags(ctl, command):
    res = ctl.run(command, "--help")
    assert res.returncode == 0, res.stderr
    assert "--iteration-timeout" in res.stdout
    assert "--dead-end" not in res.stdout
    assert "--no-operator-input-needed-pause" not in res.stdout
