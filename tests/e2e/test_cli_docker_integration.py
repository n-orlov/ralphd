"""Real-daemon integration tests for ralphctl's docker support.

Unlike test_cli_docker.py (recording stub -- precise argv/exit-code
contracts), these drive `ralphctl` in-process through `cli.main.main()` +
`capsys` (task 036, requirement F.1) against the REAL docker daemon and
assert on the actual effects: labels on created containers, socket binds,
group-add, env, and label-based reaping. `docker` itself stays a real
subprocess spawn throughout -- only the `ralphctl` process boundary is
removed.

The module creates and reaps job containers, so it never uses the host's daemon:
it runs on the isolated one (PRD A.7, `tests/e2e/isolated_docker.py`).

testcontainers-python was considered and deliberately not used: the subject
under test IS a container launcher (ralphctl runs `docker run` itself), so a
container-management library would only wrap the two fixture containers these
tests create -- plain docker CLI calls keep the tests dependency-free and
black-box.
"""

from __future__ import annotations

import json
import os
import subprocess
import uuid
from pathlib import Path

import pytest

from tests.conftest import call_ralphctl_in_process
from tests.e2e.isolated_docker import (  # noqa: F401
    assert_isolated,
    isolated_daemon,
    isolated_env,
)
from tests.event_wait import scaled

DOCKER_SOCK = "/var/run/docker.sock"  # `ctl` makes it the socket ralphctl is pointed at
IMAGE = "alpine:3"  # tiny stand-in for the job image; entrypoint exits at once


pytestmark = pytest.mark.docker


@pytest.fixture(scope="module")
def images(isolated_daemon):
    for ref in (IMAGE, "busybox:stable"):
        isolated_daemon.load(ref)


def docker(*argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *argv], capture_output=True, text=True,
                          timeout=scaled(120))


def inspect(name: str) -> dict:
    res = docker("inspect", name)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)[0]


class Ctl:
    """ralphctl runner bound to a tmp registry, using the isolated daemon."""

    def __init__(self, daemon, capsys):
        self.daemon = daemon
        tmp = daemon.new_dir("c")
        self.capsys = capsys
        self.registry = tmp / "registry"
        self.registry.mkdir()
        self.prd = tmp / "prd.md"
        self.prd.write_text("# Integration PRD\n\nDo the thing.\n")
        self.cleanup: list[str] = []  # container names/ids to force-remove

    def run(self, *argv: str, env: dict | None = None) -> subprocess.CompletedProcess:
        full_env = {**os.environ, "RALPHD_REGISTRY": str(self.registry),
                    **(env or {})}
        full_env.pop("RALPHD_DOCKER", None)  # real docker
        return call_ralphctl_in_process(list(argv), env=full_env, capsys=self.capsys)

    def start(self, run_id: str, *extra: str) -> subprocess.CompletedProcess:
        self.cleanup.append(f"ralphd-{run_id}")
        res = self.run("start", "--prd", str(self.prd), "--llm", "none",
                       "--run-id", run_id, "--image", IMAGE,
                       "--api-bind", self.daemon.address, *extra)
        if res.returncode == 0:
            assert_isolated(self.daemon, self.container_id(run_id))
        return res

    def container_id(self, run_id: str) -> str:
        """The id `ralphctl` recorded for the container it created."""
        return json.loads((self.registry / "runs" / run_id / "host.json").read_text())["container"]


@pytest.fixture
def ctl(isolated_env, images, capsys, monkeypatch):
    monkeypatch.setitem(globals(), "DOCKER_SOCK", str(isolated_env.socket))
    c = Ctl(isolated_env, capsys)
    yield c
    for name in c.cleanup:
        docker("rm", "-f", name)


@pytest.fixture
def work(isolated_env) -> Path:
    """A directory of the test's own that the isolated daemon sees at the same path."""
    return isolated_env.new_dir("w")


def rid(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


# --------------------------------------------------------------------------
def test_start_always_labels_job_container(ctl):
    run_id = rid("itg-plain")
    res = ctl.start(run_id)
    assert res.returncode == 0, res.stderr

    info = inspect(f"ralphd-{run_id}")
    assert info["Config"]["Labels"]["ralphd.run"] == run_id
    # no docker socket, no extra groups, no host-path env without --allow-docker
    assert not any(DOCKER_SOCK in b for b in info["HostConfig"]["Binds"])
    assert not any(":/var/run/docker.sock" in b for b in info["HostConfig"]["Binds"])
    assert not info["HostConfig"]["GroupAdd"]
    assert not any(e.startswith(("RALPHD_HOST_", "RALPHD_RUN_ID="))
                   for e in info["Config"]["Env"])


def test_start_allow_docker_real_injection(ctl, work):
    ws = work / "ws"
    ws.mkdir()
    run_id = rid("itg-dock")
    res = ctl.start(run_id, "--workspace", str(ws), "--allow-docker")
    assert res.returncode == 0, res.stderr
    assert "ROOT-EQUIVALENT" in res.stderr

    info = inspect(f"ralphd-{run_id}")
    assert info["Config"]["Labels"]["ralphd.run"] == run_id
    assert f"{DOCKER_SOCK}:/var/run/docker.sock" in info["HostConfig"]["Binds"]
    assert info["HostConfig"]["GroupAdd"] == [str(os.stat(DOCKER_SOCK).st_gid)]
    env = info["Config"]["Env"]
    assert f"RALPHD_HOST_WORKSPACE={ws}" in env
    assert f"RALPHD_HOST_RUN_DIR={ctl.registry / 'runs' / run_id}" in env
    assert f"RALPHD_RUN_ID={run_id}" in env


def test_resume_replays_allow_docker_real(ctl, work):
    """Issue #297: a BARE resume of a run started with --allow-docker gets
    the socket bind, group and RALPHD_HOST_* env back on the real container."""
    ws = work / "ws"
    ws.mkdir()
    run_id = rid("itg-redock")
    res = ctl.start(run_id, "--workspace", str(ws), "--allow-docker")
    assert res.returncode == 0, res.stderr
    res = ctl.run("stop", run_id, "--force")
    assert res.returncode == 0, res.stderr
    res = ctl.run("resume", run_id, "--image", IMAGE, "--api-bind", ctl.daemon.address)
    assert res.returncode == 0, res.stderr
    assert "ROOT-EQUIVALENT" in res.stderr
    assert_isolated(ctl.daemon, ctl.container_id(run_id))

    info = inspect(f"ralphd-{run_id}")
    assert f"{DOCKER_SOCK}:/var/run/docker.sock" in info["HostConfig"]["Binds"]
    assert info["HostConfig"]["GroupAdd"] == [str(os.stat(DOCKER_SOCK).st_gid)]
    env = info["Config"]["Env"]
    assert f"RALPHD_HOST_WORKSPACE={ws}" in env
    assert f"RALPHD_HOST_RUN_DIR={ctl.registry / 'runs' / run_id}" in env
    assert f"RALPHD_RUN_ID={run_id}" in env


def test_stop_reaps_real_labeled_sibling(ctl):
    run_id = rid("itg-reap")
    res = ctl.start(run_id)
    assert res.returncode == 0, res.stderr

    # simulate a sibling the job left behind (detached, no --rm)
    sib = f"sib-{run_id}"
    ctl.cleanup.append(sib)
    res = docker("run", "-d", "--name", sib, "--label", f"ralphd.run={run_id}",
                 "busybox:stable", "sleep", "300")
    assert res.returncode == 0, res.stderr
    assert_isolated(ctl.daemon, res.stdout.strip())

    res = ctl.run("stop", run_id, "--force")
    assert res.returncode == 0, res.stderr
    # both the job container and the sibling are gone
    assert docker("inspect", f"ralphd-{run_id}").returncode != 0
    assert docker("inspect", sib).returncode != 0
    # run dir is kept
    assert (ctl.registry / "runs" / run_id).exists()


def test_doctor_lists_real_stray_container(ctl):
    # a labeled container whose run id has no registry dir = stray
    ghost_id = rid("itg-ghost")
    stray = f"stray-{ghost_id}"
    ctl.cleanup.append(stray)
    res = docker("run", "-d", "--name", stray, "--label",
                 f"ralphd.run={ghost_id}", "busybox:stable", "sleep", "60")
    assert res.returncode == 0, res.stderr
    stray_cid = res.stdout.strip()
    assert_isolated(ctl.daemon, stray_cid)

    res = ctl.run("--json", "doctor", env={"RALPHD_IMAGE": IMAGE})
    doc = json.loads(res.stdout)
    # `docker ps -q` reports short (12-char) ids
    assert {"id": stray_cid[:12], "runId": ghost_id} in doc["strayContainers"]
    # strays never flip the verdict
    assert doc["ok"] == all(doc["checks"].values())
