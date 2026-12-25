"""`ralphctl rm --force` against a real docker daemon: a started run's job
container, sibling, run dir and config dir are all gone afterwards -- and none of
them is touched when the run's recorded state says the job is still working. The
argv and exit-code contracts are in `tests/component/cli/test_cli_rm_force.py`.

The module creates and reaps job containers, so it never uses the host's daemon:
it runs on the isolated one (PRD A.7, `tests/e2e/isolated_docker.py`).
"""

from __future__ import annotations

import json
import os
import subprocess
import uuid
from pathlib import Path

import pytest

from tests.component.cli.test_cli_rm_force import Ctl
from tests.conftest import call_ralphctl_in_process
from tests.e2e.isolated_docker import (  # noqa: F401
    assert_isolated,
    isolated_daemon,
    isolated_env,
)
from tests.event_wait import scaled

IMAGE = "alpine:3"  # tiny stand-in for the job image

pytestmark = pytest.mark.docker


@pytest.fixture(scope="module")
def images(isolated_daemon):
    for ref in (IMAGE, "busybox:stable"):
        isolated_daemon.load(ref)


def docker(*argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *argv], capture_output=True, text=True,
                          timeout=scaled(120))


class RealCtl(Ctl):
    """Same runner, the isolated docker daemon (RALPHD_DOCKER unset)."""

    def __init__(self, daemon, capsys):
        tmp = daemon.new_dir("c")
        super().__init__(tmp, capsys)
        self.daemon = daemon
        self.prd = tmp / "prd.md"
        self.prd.write_text("# rm --force PRD\n\nDo the thing.\n")
        self.cleanup: list[str] = []

    def run(self, *argv: str, env: dict | None = None) -> subprocess.CompletedProcess:
        full_env = {**os.environ, "RALPHD_REGISTRY": str(self.registry),
                    **(env or {})}
        full_env.pop("RALPHD_DOCKER", None)
        return call_ralphctl_in_process(list(argv), env=full_env, capsys=self.capsys)

    def start(self, run_id: str, *extra: str) -> subprocess.CompletedProcess:
        self.cleanup.append(f"ralphd-{run_id}")
        res = self.run("start", "--prd", str(self.prd), "--llm", "none",
                       "--run-id", run_id, "--image", IMAGE,
                       "--api-bind", self.daemon.address, *extra)
        if res.returncode == 0:
            host = json.loads((self.run_dir(run_id) / "host.json").read_text())
            assert_isolated(self.daemon, host["container"])
        return res

    def record_state(self, run_id: str, state: str) -> None:
        (self.run_dir(run_id) / "status.json").write_text(
            json.dumps({"state": state, "schemaVersion": 1}))


@pytest.fixture
def real_ctl(isolated_env, images, capsys):
    c = RealCtl(isolated_env, capsys)
    yield c
    for name in c.cleanup:
        docker("rm", "-f", name)


def rid(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def test_real_rm_force_leaves_no_container_run_dir_or_config_dir(real_ctl):
    run_id = rid("itg-rmf")
    assert real_ctl.start(run_id).returncode == 0
    sib = f"sib-{run_id}"
    real_ctl.cleanup.append(sib)
    res = docker("run", "-d", "--name", sib, "--label", f"ralphd.run={run_id}",
                 "busybox:stable", "sleep", "300")
    assert res.returncode == 0, res.stderr
    assert_isolated(real_ctl.daemon, res.stdout.strip())
    real_ctl.record_state(run_id, "succeeded")

    # plain rm refuses while the container record is there
    res = real_ctl.run("rm", run_id, "--yes")
    assert res.returncode == 5, res.stdout
    assert docker("inspect", f"ralphd-{run_id}").returncode == 0

    res = real_ctl.run("rm", run_id, "--yes", "--force")
    assert res.returncode == 0, res.stderr
    assert docker("inspect", f"ralphd-{run_id}").returncode != 0
    assert docker("inspect", sib).returncode != 0
    assert not real_ctl.run_dir(run_id).exists()
    assert not real_ctl.config_dir(run_id).exists()


def test_real_rm_force_on_a_working_job_touches_nothing(real_ctl):
    run_id = rid("itg-rmlive")
    assert real_ctl.start(run_id).returncode == 0
    real_ctl.record_state(run_id, "running")

    res = real_ctl.run("rm", run_id, "--yes", "--force")
    assert res.returncode == 5, res.stdout
    assert "job still running" in res.stderr
    assert docker("inspect", f"ralphd-{run_id}").returncode == 0
    assert real_ctl.run_dir(run_id).exists()
    assert real_ctl.config_dir(run_id).exists()
