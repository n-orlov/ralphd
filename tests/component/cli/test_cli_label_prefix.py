"""The label prefix (F.1): where it is set, which values are refused, and the container name and
labels it gives at `start`, `resume` and `llm test` (F.4). Without a setting, all of them are
what they were before the setting existed."""

from __future__ import annotations

import json

import pytest
import yaml

from tests.docker_boundary import InProcessCtl, fake_docker_installed

RUN = "r1"
IMAGE = "ralphd:test"


@pytest.fixture
def ctl(tmp_path, monkeypatch, capsys):
    with fake_docker_installed(monkeypatch, tmp_path) as fake:
        runner = InProcessCtl(tmp_path, capsys, fake)
        runner.keep_containers = True
        yield runner


def _config(ctl, prefix) -> None:
    (ctl.registry / "config.yaml").write_text(yaml.safe_dump({"label_prefix": prefix}))


def _start(ctl, env: dict | None = None):
    res = ctl.start(RUN, "--port", "45000", "--image", IMAGE, env=env)
    assert res.returncode == 0, res.stderr
    return res


def _resume(ctl, env: dict | None = None):
    for c in ctl.fake.containers:
        c.state = "exited"
    res = ctl.run("resume", RUN, "--port", "45000", "--image", IMAGE, env=env)
    assert res.returncode == 0, res.stderr
    return res


def _launched(ctl) -> list[str]:
    """The argv of the one `docker run` since the last `forget`, its random token masked and
    the `--cidfile` of a job's, a fresh path each time, taken out."""
    [argv] = ctl.of("run")
    if "--cidfile" in argv:
        at = argv.index("--cidfile")
        argv = argv[:at] + argv[at + 2:]
    return ["RALPHD_CONTROL_TOKEN=*" if a.startswith("RALPHD_CONTROL_TOKEN=") else a for a in argv]


def _values(argv: list[str], option: str) -> list[str]:
    return [argv[i + 1] for i, a in enumerate(argv[:-1]) if a == option]


def _todays_argv(ctl, env: list[str]) -> list[str]:
    run, cfg = ctl.registry / "runs" / RUN, ctl.config_dir(RUN)
    return [
        "run", "-d", "--name", "ralphd-r1", "--init", "--ulimit", "core=0",
        "-p", "127.0.0.1:45000:7777",
        "--label", "ralphd.run=r1", "--label", "ralphd.role=job",
        "-v", f"{run}:/run/ralphd",
        "-v", f"{cfg}:/config:ro",
        "-v", f"{cfg}/run-secrets:/var/lib/ralphd/run-secrets",
        "-v", f"{cfg}/record:/var/lib/ralphd/record",
        *[a for value in env for a in ("-e", value)],
        IMAGE,
    ]


def test_with_nothing_set_start_and_resume_launch_what_they_did(ctl):
    _start(ctl)
    assert _launched(ctl) == _todays_argv(
        ctl, ["RALPHD_SELF_CONTAINER_ID=ralphd-r1", "RALPHD_CONTROL_TOKEN=*"])

    ctl.forget()
    _resume(ctl)
    assert _launched(ctl) == _todays_argv(
        ctl, ["RALPHD_CONTROL_TOKEN=*", "RALPHD_SELF_CONTAINER_ID=ralphd-r1"])


@pytest.mark.parametrize("env, filed, prefix", [
    ({"RALPHD_LABEL_PREFIX": "from_env"}, "from_file", "from_env"),
    ({}, "from_file", "from_file"),
    ({"RALPHD_LABEL_PREFIX": "a"}, None, "a"),
    ({"RALPHD_LABEL_PREFIX": "a" * 32}, None, "a" * 32),
    ({"RALPHD_LABEL_PREFIX": "a.b_1"}, None, "a.b_1"),
])
def test_the_environment_wins_over_the_registry_config(ctl, env, filed, prefix):
    if filed:
        _config(ctl, filed)
    _start(ctl, env=env)
    assert _values(_launched(ctl), "--name") == [f"{prefix}-r1"]


INVALID = {
    "a hyphen": "my-worker",
    "a leading digit": "1worker",
    "an upper-case letter": "Worker",
    "33 characters": "a" * 33,
    "a trailing dot": "worker.",
}


@pytest.mark.parametrize("value", INVALID.values(), ids=INVALID.keys())
@pytest.mark.parametrize("where", ["environment", "file"])
def test_an_invalid_prefix_ends_the_command_and_names_the_setting(ctl, where, value):
    env = None
    if where == "environment":
        _config(ctl, "valid")          # does not stand in for the invalid value that wins
        env = {"RALPHD_LABEL_PREFIX": value}
        setting = "RALPHD_LABEL_PREFIX"
    else:
        _config(ctl, value)
        setting = f"label_prefix in {ctl.registry / 'config.yaml'}"

    res = ctl.start(RUN, env=env)

    assert res.returncode == 2, res.stderr
    assert f"invalid {setting}: {value!r}" in res.stderr
    assert not (ctl.registry / "runs").exists() and not (ctl.registry / "configs").exists()
    assert ctl.recorded() == []


@pytest.mark.parametrize("command", [("stop", RUN), ("rm", RUN, "--force"), ("runs",)])
def test_an_invalid_prefix_ends_a_later_command_before_it_acts(ctl, command):
    _start(ctl)
    ctl.forget()

    res = ctl.run(*command, env={"RALPHD_LABEL_PREFIX": "Worker"})

    assert res.returncode == 2, res.stderr
    assert ctl.recorded() == []
    assert (ctl.registry / "runs" / RUN).is_dir()


def test_under_another_prefix_the_job_container_carries_it(ctl):
    _config(ctl, "worker")
    for launch in (_start, _resume):
        ctl.forget()
        launch(ctl)
        argv = _launched(ctl)
        assert _values(argv, "--name") == ["worker-r1"]
        assert _values(argv, "--label") == [
            "worker.run=r1", "worker.role=job", "ralphd.run=", "ralphd.role="]
        env = _values(argv, "-e")
        assert "RALPHD_RUN_LABEL_PREFIX=worker" in env
        assert "RALPHD_SELF_CONTAINER_ID=worker-r1" in env


def test_the_variable_of_a_job_is_not_the_installations_setting(ctl):
    _start(ctl, env={"RALPHD_RUN_LABEL_PREFIX": "worker"})

    argv = _launched(ctl)
    assert _values(argv, "--name") == ["ralphd-r1"]
    assert _values(argv, "--label") == ["ralphd.run=r1", "ralphd.role=job"]
    assert not [a for a in _values(argv, "-e") if a.startswith("RALPHD_RUN_LABEL_PREFIX")]


def test_stop_removes_by_the_prefix_and_leaves_the_default_installations_containers(ctl):
    _config(ctl, "worker")
    _start(ctl)
    ctl.fake.add_container("mine", labels={"worker.run": RUN, "worker.role": "sibling"})
    ctl.fake.add_container("ralphd-r1", labels={"ralphd.run": RUN, "ralphd.role": "job"})
    ctl.fake.add_container("theirs", labels={"ralphd.run": RUN, "ralphd.role": "sibling"})

    res = ctl.run("stop", RUN, "--force")

    assert res.returncode == 0, res.stderr
    assert [c.name for c in ctl.fake.containers] == ["ralphd-r1", "theirs"]


def test_status_counts_the_siblings_of_the_prefix(ctl):
    _config(ctl, "worker")
    _start(ctl)
    ctl.fake.containers.clear()
    (ctl.registry / "runs" / RUN / "status.json").write_text(
        json.dumps({"runId": RUN, "state": "succeeded"}))
    ctl.fake.add_container("mine", labels={"worker.run": RUN, "worker.role": "sibling"})
    ctl.fake.add_container("theirs", labels={"ralphd.run": RUN, "ralphd.role": "sibling"})
    ctl.fake.add_container("theirs-too", labels={"ralphd.run": RUN, "ralphd.role": "sibling"})

    res = ctl.run("status", RUN)

    assert res.returncode == 0, res.stderr
    assert f"1 container(s) labelled worker.run={RUN} still running" in res.stdout


@pytest.mark.parametrize("env, label", [
    (None, "ralphd.llm-test=acme"),
    ({"RALPHD_LABEL_PREFIX": "worker"}, "worker.llm-test=acme"),
])
def test_the_llm_test_container_is_labelled_under_the_prefix(ctl, env, label):
    ctl.write_profile("acme", {
        "description": "acme", "model": "acme/big-model", "env": {"ACME_KEY": "value"},
        "pi": {"providers": {"acme": {"baseUrl": "https://gw.example.invalid"}}}})

    ctl.run("llm", "test", "acme", "--image", IMAGE, env=env)

    assert _values(_launched(ctl), "--label") == [label]
