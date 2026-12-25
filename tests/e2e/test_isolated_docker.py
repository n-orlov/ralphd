"""The isolated docker daemon itself (PRD A.7, `tests/e2e/isolated_docker.py`): what the e2e tests
that start and reap job containers rely on.

Nothing here lists or inspects the host's containers: the host's daemon is only asked what the
fixture's recording client records.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import urllib.error
import urllib.parse
import urllib.request
import uuid

import pytest

from tests.conftest import call_ralphctl_in_process
from tests.e2e import isolated_docker
from tests.e2e.isolated_docker import Call, isolated_env, isolated_job_image  # noqa: F401
from tests.event_wait import scaled, wait_for_event

pytestmark = pytest.mark.docker


@pytest.fixture(scope="module")
def isolated_daemon():
    """This module's daemon, and what must hold once the module has ended: the recorded removal
    of the container and its volume succeeded, and the temporary directory is gone."""
    try:
        with isolated_docker.running() as daemon:
            yield daemon
    except isolated_docker.NoDaemon as exc:
        pytest.skip(str(exc))
    assert daemon.volumes, "the daemon's container had no anonymous volume to remove"
    assert Call(("rm", "-f", daemon.name), 0) in daemon.host.calls
    for volume in daemon.volumes:
        assert Call(("volume", "rm", volume), 0) in daemon.host.calls
    assert not daemon.tmp.exists()


def test_the_job_image_is_built_from_the_checkout_inside_the_inner_daemon(
        isolated_env, isolated_job_image):
    daemon = isolated_env
    assert daemon.host_id and daemon.inner_id and daemon.host_id != daemon.inner_id
    # the image is one the inner daemon holds, and its ralphd is this checkout's
    daemon.inner("image", "inspect", isolated_job_image)
    for source in ("pyproject.toml", "src/ralphd/cli/main.py"):
        res = daemon.inner("run", "--rm", "--entrypoint", "cat", isolated_job_image,
                           f"/opt/ralphd/{source}")
        assert res.stdout == (daemon.repo / source).read_text(), source


def test_a_path_in_the_temporary_directory_has_the_same_contents_on_both_sides(
        isolated_env, isolated_job_image):
    daemon = isolated_env
    work = daemon.new_dir("p")
    assert daemon.repo in work.parents
    (work / "from-test").write_text("written by the test\n")
    res = daemon.inner(
        "run", "--rm", "--user", f"{os.getuid()}:{os.getgid()}", "-v", f"{work}:{work}",
        "--entrypoint", "sh", isolated_job_image, "-c",
        'cat "$1/from-test" && echo "written by a container" >"$1/from-container"',
        "sh", str(work))
    assert res.stdout == "written by the test\n"
    assert (work / "from-container").read_text() == "written by a container\n"


def test_the_inner_socket_is_usable_by_the_tests_user(isolated_env):
    daemon = isolated_env
    st = os.stat(daemon.socket)
    assert stat.S_ISSOCK(st.st_mode)
    assert st.st_gid == os.getgid()
    assert os.access(daemon.socket, os.R_OK | os.W_OK)
    # a client that is only given the environment reaches the inner daemon
    res = subprocess.run(["docker", "info", "--format", "{{.ID}}"], capture_output=True,
                         text=True, timeout=scaled(60))
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == daemon.inner_id


def test_a_runs_api_answers_on_the_daemon_containers_address(
        isolated_env, isolated_job_image, capsys):
    daemon = isolated_env

    def ralphctl(*argv: str) -> subprocess.CompletedProcess:
        return call_ralphctl_in_process(["--json", *argv], env=None, capsys=capsys)

    work = daemon.new_dir("w")
    prd = work / "prd.md"
    prd.write_text("# Isolated daemon PRD\n\nDo the thing.\n")
    (work / "ws").mkdir()
    run_id = f"iso-{uuid.uuid4().hex[:8]}"
    res = ralphctl("start", "--prd", str(prd), "--run-id", run_id, "--llm", "none",
                    "--image", isolated_job_image, "--api-bind", daemon.address,
                    "--workspace", str(work / "ws"), "--on-complete", "idle")
    try:
        assert res.returncode == 0, res.stdout + res.stderr
        url = json.loads(res.stdout)["apiUrl"]
        assert urllib.parse.urlsplit(url).hostname == daemon.address

        def status() -> dict | None:
            try:
                with urllib.request.urlopen(url + "/status", timeout=scaled(5)) as resp:
                    return json.loads(resp.read())
            except (urllib.error.URLError, OSError):
                return None

        try:
            answered = wait_for_event(status, what=f"{url}/status to answer")
        except TimeoutError:
            logs = daemon.inner("logs", "--tail", "60", f"ralphd-{run_id}", check=False)
            print(logs.stdout[-3000:], logs.stderr[-3000:])
            raise
        assert answered["runId"] == run_id
    finally:
        removed = ralphctl("rm", run_id, "--force")
        print(removed.stdout[-2000:], removed.stderr[-2000:])
