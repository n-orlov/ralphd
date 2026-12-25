"""Task 030 (#19), real-daemon tier: a run started for real, then deleted through the hub's HTTP endpoint, leaves no
container, run dir or config dir (moved out of the hub's component delete module, which answers the same endpoint from
an in-process docker).

Marked ``docker``; it skips cleanly when no docker daemon answers. The sibling it creates is removed by its own exact
name, never by a label query.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

from tests.component.hub.test_cli_ui import ui  # noqa: F401 (fixture)
from tests.conftest import RALPHCTL
from tests.e2e.nested_prefix import (
    NESTED_ENV,
    NESTED_PREFIX,
    nested_labels,
    nested_name,
)
from tests.event_wait import scaled

__all__ = ["ui"]

# the gate runs this node, as it ran it below e2e
pytestmark = [pytest.mark.docker, pytest.mark.gate]

DOCKER_SOCK = "/var/run/docker.sock"
IMAGE = "alpine:3"  # tiny stand-in for the job image


def _docker_available() -> bool:
    if not shutil.which("docker") or not Path(DOCKER_SOCK).is_socket():
        return False
    return subprocess.run(["docker", "version"], capture_output=True).returncode == 0


def docker(*argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *argv], capture_output=True, text=True,
                          timeout=scaled(120))


real_docker = pytest.mark.skipif(not _docker_available(),
                                 reason="real docker daemon not available")


@real_docker
def test_real_hub_delete_leaves_no_container_run_dir_or_config_dir(ui, tmp_path):
    """End to end over the real daemon: a run started by `ralphctl start`,
    its recorded state moved to terminal, then deleted through the hub's HTTP
    endpoint -- container, sibling, run dir and config dir all gone."""
    registry = tmp_path / "registry"
    registry.mkdir()
    prd = tmp_path / "prd.md"
    prd.write_text("# hub delete PRD\n\nDo the thing.\n")
    run_id = f"itg-hubdel-{uuid.uuid4().hex[:8]}"
    sib = f"sib-{run_id}"
    env = {**os.environ, "RALPHD_REGISTRY": str(registry),
           "RALPHD_LABEL_PREFIX": NESTED_PREFIX}
    env.pop("RALPHD_DOCKER", None)
    try:
        res = subprocess.run(
            [str(RALPHCTL), "start", "--prd", str(prd), "--llm", "none",
             "--run-id", run_id, "--image", IMAGE],
            env=env, capture_output=True, text=True, timeout=scaled(180))
        assert res.returncode == 0, res.stderr
        assert docker("run", "-d", "--name", sib, *nested_labels(run_id, "sibling"),
                      "busybox:stable", "sleep", "300").returncode == 0
        (registry / "runs" / run_id / "status.json").write_text(
            json.dumps({"state": "succeeded", "schemaVersion": 1}))

        server = ui(registry, env=NESTED_ENV)
        code, body = server.delete(f"/api/runs/{run_id}")

        assert code == 200, body
        assert body == {"removed": run_id, "stoppedContainer": True}
        assert docker("inspect", nested_name(run_id)).returncode != 0
        assert docker("inspect", sib).returncode != 0
        assert not (registry / "runs" / run_id).exists()
        assert not (registry / "configs" / run_id).exists()
    finally:
        docker("rm", "-f", nested_name(run_id))
        docker("rm", "-f", sib)
