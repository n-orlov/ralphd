"""Both job images, started with the socket mount of an older `ralphctl` (PRD A.4, A.7).

Both images carry `/var/run/docker.sock` as a symlink to the labelling proxy's socket. A launcher that
still mounts the daemon's socket at that path is followed through the link, no proxy starts, and docker
access works as it did; without docker access the engine starts as before.

Everything runs on the isolated daemon (`tests/e2e/isolated_docker.py`). The derived image is built from
`ralphctl`'s own recipe on a base that has everything the recipe needs except the link and the label, so
both of those are the recipe's.
"""

from __future__ import annotations

import json
import os
import secrets

import pytest

from ralphd.cli import image
from ralphd.engine import docker_access
from tests.e2e import isolated_docker
from tests.e2e.isolated_docker import (  # noqa: F401  (pytest fixtures)
    assert_isolated,
    isolated_daemon,
    isolated_job_image,
)
from tests.event_wait import scaled, wait_for_event

pytestmark = pytest.mark.docker

SOCKET_PATH = "/var/run/docker.sock"
# `pi` for a job that stays in its first iteration: it says it was called, and holds
HOLDING_PI = "#!/bin/sh\ntouch /workspace/pi-entered\nexec sleep 900\n"
PROXY_SOCKET = str(docker_access.PROXY_DIR / docker_access.PROXY_SOCKET_NAME)
BARE_BASE_TAG = "ralphd:isolated-bare-base"
DERIVED_TAG = "ralphd:isolated-derived"


def _build_derived(daemon) -> str:
    """The image `ralphctl` derives from a base of the user's, built as it renders it."""
    ctx = daemon.new_dir("b")
    (ctx / "Dockerfile").write_text(
        f"FROM {isolated_docker.BASE_TAG}\n"
        f"RUN rm -f {SOCKET_PATH}\n"
        'LABEL ralphd.docker-proxy=""\n')
    daemon.inner("build", "-t", BARE_BASE_TAG, str(ctx), timeout=300)
    derived = image.derive(daemon.repo, BARE_BASE_TAG)
    recipe = ctx / "Dockerfile.derived"
    recipe.write_text(derived.dockerfile)
    daemon.inner("build", "-f", str(recipe), "-t", DERIVED_TAG, str(derived.root), timeout=900)
    return DERIVED_TAG


# the image and the user its `USER` leaves it to start as
@pytest.fixture(scope="module", params=[("shipped", ""), ("derived", "1000")],
                ids=lambda p: p[0])
def job_image(request, isolated_daemon):
    name, user = request.param
    request.getfixturevalue("isolated_job_image")
    tag = isolated_docker.BASE_TAG if name == "shipped" else _build_derived(isolated_daemon)
    res = isolated_daemon.inner("image", "inspect", "--format", "{{json .Config}}", tag)
    config = json.loads(res.stdout)
    assert config["Labels"]["ralphd.docker-proxy"] == "1"
    assert (config.get("User") or "") == user
    return tag


@pytest.fixture
def start(isolated_daemon, job_image):
    """Start `job_image` as an older `ralphctl` does, with or without docker access, wait until its
    engine is in its first iteration, and give back the container's name and the run directory.

    `pi` is `HOLDING_PI`, mounted ahead of the image's own on `PATH`: a job whose engine
    ended could not be asked about its socket."""
    daemon = isolated_daemon
    names = []
    res = daemon.inner("image", "inspect", "--format", "{{json .Config.Env}}", job_image)
    path = next(e for e in json.loads(res.stdout) if e.startswith("PATH="))[len("PATH="):]

    def _start(*, docker: bool):
        work = daemon.new_dir("o")
        cdir, rdir, ws = work / "config", work / "run", work / "workspace"
        stub = work / "stub"
        for d, mode in ((work, 0o755), (cdir, 0o755), (rdir, 0o777), (ws, 0o777), (stub, 0o755)):
            d.mkdir(exist_ok=True)
            d.chmod(mode)
        (stub / "pi").write_text(HOLDING_PI)
        (stub / "pi").chmod(0o755)
        for name, text in (("prd.md", "# Nothing to do\n"), ("job.yaml", "iterations: 1\n")):
            (cdir / name).write_text(text)
            (cdir / name).chmod(0o644)
        access = ["-v", f"{daemon.socket}:{SOCKET_PATH}",
                  "--group-add", str(os.stat(daemon.socket).st_gid),
                  "-e", f"RALPHD_HOST_WORKSPACE={ws}",
                  "-e", f"RALPHD_HOST_RUN_DIR={rdir}"] if docker else []
        name = f"older-launch-{secrets.token_hex(4)}"
        names.append(name)
        cid = daemon.inner(
            "run", "-d", "--name", name, "--init", "-e", "RALPHD_RUN_ID=older-launch",
            "-v", f"{rdir}:/run/ralphd", "-v", f"{cdir}:/config:ro", "-v", f"{ws}:/workspace",
            "-v", f"{stub}:/opt/stub:ro", "-e", f"PATH=/opt/stub:{path}",
            *access, job_image).stdout.strip()
        assert_isolated(daemon, cid)

        def started():
            state = daemon.inner("inspect", "--format", "{{.State.Running}}", name).stdout.strip()
            if state != "true":
                logs = daemon.inner("logs", name, check=False)
                raise AssertionError(f"the engine ended: {logs.stdout[-3000:]}{logs.stderr[-3000:]}")
            return True if (ws / "pi-entered").exists() else None

        wait_for_event(started, what="the engine's first iteration", bound=scaled(120), interval=0.5)
        return name, rdir

    yield _start
    for name in names:
        daemon.inner("rm", "-f", "-v", name, check=False)


def _events(rdir) -> list[str]:
    return [json.loads(line)["type"] for line in (rdir / "events.jsonl").read_text().splitlines()]


def test_docker_answers_through_an_older_launchers_mount(isolated_daemon, start):
    daemon = isolated_daemon
    name, rdir = start(docker=True)
    # as the agent's uid, as an iteration calls docker
    res = daemon.inner("exec", "-u", "1000", name, "docker", "info", "--format", "{{.ID}}",
                       check=False)
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == daemon.inner_id
    # the mount landed where the image's link leads, and no proxy was started over it
    assert daemon.inner("exec", name, "readlink", SOCKET_PATH).stdout.strip() == PROXY_SOCKET
    daemon.inner("exec", name, "test", "-S", PROXY_SOCKET)
    assert "docker_access.labels" not in _events(rdir)


def test_the_engine_starts_without_docker_access(isolated_daemon, start):
    daemon = isolated_daemon
    name, rdir = start(docker=False)
    assert daemon.inner("exec", name, "readlink", SOCKET_PATH).stdout.strip() == PROXY_SOCKET
    assert daemon.inner("exec", name, "test", "-e", SOCKET_PATH, check=False).returncode == 1
    assert daemon.inner("exec", "-u", "1000", name, "docker", "info", check=False).returncode != 0
    assert "docker_access.labels" not in _events(rdir)
