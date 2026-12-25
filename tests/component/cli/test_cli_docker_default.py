"""Below e2e a test that names no docker client gets the fake one (`tests/docker_default.py`), not
the host's: in `LiveRun.ralphctl`, in an in-process CLI call and in a direct call of `cmd_status`.
A client the test sets itself, or a missing one, is kept.

"The host's client" here is a recording canary of this module's own, put alone on PATH and named as
the host's, so each node holds on a host with docker and on one without, and a default that is
taken away shows as a run of the canary.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
from pathlib import Path

import pytest

from ralphd.cli import main as cli_main
from tests import conftest, docker_default
from tests.conftest import LiveRun, call_ralphctl_in_process

RUN_ID = "docker-default"
INSPECT = f"inspect --format {{{{.State.Running}}}} ralphd-{RUN_ID}"
NO_CLIENT = "has unknown liveness (no docker client here to ask)"
MISSING = "ralphd-no-such-docker-client"


class Client:
    """A `docker` of the test's own in a directory of its own, recording each start of it. It
    answers that it has no such container."""

    def __init__(self, directory: Path):
        directory.mkdir()
        self.dir = directory
        self.path = directory / "docker"
        self.log = directory / "calls"
        self.path.write_text(
            f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{self.log}'\n"
            "for last; do :; done\n"
            'echo "Error response from daemon: No such object: $last" >&2\nexit 1\n')
        self.path.chmod(0o755)

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []


@pytest.fixture
def host(tmp_path, monkeypatch) -> Client:
    """The host's client: a canary, alone on PATH."""
    canary = Client(tmp_path / "host-bin")
    monkeypatch.setattr(docker_default, "HOST_CLIENTS", [os.path.realpath(canary.path)])
    monkeypatch.setenv("PATH", str(canary.dir))
    return canary


@pytest.fixture
def fake_log(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_DOCKER_LOG", str(tmp_path / "docker-client.log"))
    return lambda: docker_default.stub_client_calls(tmp_path)


@pytest.fixture
def registry(tmp_path, monkeypatch) -> Path:
    """One run whose record still says `running` and which no engine answers for: `status` asks
    docker about its container."""
    run = tmp_path / "registry" / "runs" / RUN_ID
    run.mkdir(parents=True)
    (run / "status.json").write_text(json.dumps({"state": "running", "schemaVersion": 1}))
    monkeypatch.setenv("RALPHD_REGISTRY", str(tmp_path / "registry"))
    return tmp_path / "registry"


# -- LiveRun.ralphctl --------------------------------------------------------
@pytest.fixture
def live_run_env(tmp_path, monkeypatch):
    """The environment `LiveRun.ralphctl` hands its child. No process is started."""
    seen: dict = {}

    def run(argv, **kwargs):
        seen.update(kwargs["env"])
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(conftest, "subprocess", argparse.Namespace(run=run))
    method = LiveRun.ralphctl

    def call() -> dict:
        seen.clear()
        method(argparse.Namespace(registry=tmp_path / "registry"), "status", RUN_ID)
        return dict(seen)

    return call


def test_live_run_ralphctl_defaults_to_the_fake_client(host, live_run_env):
    assert live_run_env()["RALPHD_DOCKER"] == str(docker_default.FAKE_CLIENT)


def test_live_run_ralphctl_keeps_what_the_test_set(host, live_run_env, tmp_path, monkeypatch):
    monkeypatch.setenv("RALPHD_DOCKER", MISSING)
    assert live_run_env()["RALPHD_DOCKER"] == MISSING
    monkeypatch.delenv("RALPHD_DOCKER")

    own = Client(tmp_path / "own-bin")
    monkeypatch.setenv("PATH", f"{own.dir}{os.pathsep}{host.dir}")
    assert "RALPHD_DOCKER" not in live_run_env()

    monkeypatch.setenv("PATH", str(tmp_path / "no-docker-here"))
    assert "RALPHD_DOCKER" not in live_run_env()


# -- in-process CLI calls ----------------------------------------------------
def _status(capsys, **env) -> subprocess.CompletedProcess:
    res = call_ralphctl_in_process(["status", RUN_ID], env={**os.environ, **env}, capsys=capsys)
    assert res.returncode == 0, res.stderr
    return res


def test_in_process_call_defaults_to_the_fake_client(host, fake_log, registry, capsys):
    res = _status(capsys)
    assert INSPECT in fake_log(), res.stderr
    assert host.calls() == []


@pytest.mark.parametrize("given", ["RALPHD_DOCKER", "PATH"])
def test_in_process_call_keeps_the_tests_own_client(
        host, fake_log, registry, capsys, tmp_path, given):
    own = Client(tmp_path / "own-bin")
    env = {"RALPHD_DOCKER": str(own.path)} if given == "RALPHD_DOCKER" else \
          {"PATH": f"{own.dir}{os.pathsep}{host.dir}"}
    res = _status(capsys, **env)
    assert INSPECT in own.calls(), res.stderr
    assert fake_log() == [] and host.calls() == []


@pytest.mark.parametrize("given", ["RALPHD_DOCKER", "PATH"])
def test_in_process_call_keeps_a_missing_client(
        host, fake_log, registry, capsys, tmp_path, given):
    env = {"RALPHD_DOCKER": MISSING} if given == "RALPHD_DOCKER" else \
          {"PATH": str(tmp_path / "no-docker-here")}
    res = _status(capsys, **env)
    assert NO_CLIENT in res.stdout
    assert fake_log() == [] and host.calls() == []


# -- direct calls of cmd_status ----------------------------------------------
def _cmd_status() -> None:
    cli_main.cmd_status(argparse.Namespace(run_id=RUN_ID, json=False))


def test_direct_cmd_status_defaults_to_the_fake_client(host, fake_log, registry, capsys):
    _cmd_status()
    assert INSPECT in fake_log(), capsys.readouterr().err
    assert host.calls() == []


def test_direct_cmd_status_keeps_the_tests_own_client(
        host, fake_log, registry, capsys, tmp_path, monkeypatch):
    own = Client(tmp_path / "own-bin")
    monkeypatch.setattr(cli_main, "DOCKER", str(own.path))
    _cmd_status()
    assert INSPECT in own.calls(), capsys.readouterr().err
    assert fake_log() == [] and host.calls() == []


def test_direct_cmd_status_keeps_a_missing_client(
        host, fake_log, registry, capsys, monkeypatch):
    monkeypatch.setattr(cli_main, "DOCKER", MISSING)
    _cmd_status()
    assert NO_CLIENT in capsys.readouterr().out
    assert fake_log() == [] and host.calls() == []


# -- the fake client itself --------------------------------------------------
@pytest.mark.parametrize("argv,code", [
    (["ps", "-aq", "--filter", "label=ralphd.run"], 0),
    (["rm", "-f", "ralphd-x"], 0),
    (["inspect", "ralphd-x"], 1),
    (["image", "inspect", "example:1"], 1),
    (["run", "-d", "example:1"], 1),
])
def test_the_fake_client_holds_nothing_and_starts_nothing(argv, code, fake_log):
    res = subprocess.run([str(docker_default.FAKE_CLIENT), *argv], capture_output=True, text=True)
    assert res.returncode == code, res.stderr
    assert res.stdout == ""
    assert fake_log() == [" ".join(argv)]
