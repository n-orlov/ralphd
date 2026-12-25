"""Two installations side by side on one daemon (PRD A.7, F).

A standalone `ralphd` and a second installation, each with its own registry and label prefix, run the
same run id at the same time. Each job has one sibling under its installation's labels. Removing one
installation's run takes its job and its sibling and leaves the other's, the very same containers,
running.

Everything runs on the isolated daemon (`tests/e2e/isolated_docker.py`). A scripted hat (mockagent)
creates each job's sibling through the job's own docker access, labelled as the worker prompt says, and
then hangs in that first iteration, so both jobs are mid-run for the whole case.
"""

from __future__ import annotations

import json
import os
import secrets
from pathlib import Path

import pytest

from tests.conftest import call_ralphctl_in_process
from tests.e2e import isolated_docker
from tests.e2e.isolated_docker import (  # noqa: F401  (pytest fixtures)
    assert_isolated,
    isolated_daemon,
    isolated_env,
    isolated_job_image,
)
from tests.e2e.test_docker_proxy_labels_docker import _with_scripted_hat
from tests.event_wait import scaled, wait_for_event

pytestmark = pytest.mark.docker

SIBLING_IMAGE = "busybox:stable"
STANDALONE = "ralphd"
SECOND = "beside"

# The first iteration: create the sibling, then stay in it.
HAT = {"name": "two-installations", "phases": {"planning": [
    {"tool_call": {"name": "bash", "args": {"command": "python3 sibling.py"}, "run": True}},
    {"hang": {"after_text": True}},
]}}

# What the hat runs in the job: one sibling under the labels of the job's own run, and then the file
# the test waits for, which holds the sibling's id or why there is none.
SIBLING_SCRIPT = f"""\
import os, subprocess

prefix = os.environ.get("RALPHD_RUN_LABEL_PREFIX") or "ralphd"
rid = os.environ["RALPHD_RUN_ID"]
res = subprocess.run(
    ["docker", "run", "-d", "--label", f"{{prefix}}.run={{rid}}", "--label", f"{{prefix}}.role=sibling",
     "{SIBLING_IMAGE}", "sleep", "100000"], capture_output=True, text=True, timeout=50)
with open("sibling.tmp", "w") as out:
    out.write(res.stdout.strip() if res.returncode == 0 else "failed: " + res.stderr)
os.rename("sibling.tmp", "sibling")
"""


@pytest.fixture(scope="module")
def sibling_image(isolated_daemon) -> str:
    isolated_daemon.load(SIBLING_IMAGE)
    return SIBLING_IMAGE


@pytest.fixture(scope="module")
def scripted_image(isolated_daemon, isolated_job_image) -> str:
    return _with_scripted_hat(isolated_daemon, isolated_docker.BASE_TAG,
                              "ralphd:isolated-twin", "")


class Installation:
    """One registry and label prefix, and the one run it starts."""

    def __init__(self, daemon, prefix: str, run_id: str, capsys) -> None:
        self.daemon = daemon
        self.prefix = prefix
        self.run_id = run_id
        self.capsys = capsys
        self.registry = daemon.new_dir("i")
        self.workspace = daemon.new_dir("w")
        self.workspace.chmod(0o777)        # the agent's uid need not be the test's
        self.job = ""
        self.sibling = ""

    def cli(self, *argv: str):
        env = {k: v for k, v in os.environ.items() if k != "RALPHD_LABEL_PREFIX"}
        env["RALPHD_REGISTRY"] = str(self.registry)
        if self.prefix != STANDALONE:      # a standalone ralphd sets no prefix
            env["RALPHD_LABEL_PREFIX"] = self.prefix
        res = call_ralphctl_in_process(list(argv), env=env, capsys=self.capsys)
        assert res.returncode == 0, f"{self.prefix}: ralphctl {argv}: {res.stdout}\n{res.stderr}"
        return res

    @property
    def run_dir(self) -> Path:
        return self.registry / "runs" / self.run_id

    def start(self, image: str) -> None:
        """Start the run and wait until its job has made its sibling and holds."""
        (self.workspace / "hat.json").write_text(json.dumps(HAT))
        (self.workspace / "sibling.py").write_text(SIBLING_SCRIPT)
        prd = self.daemon.new_dir("p") / "prd.md"
        prd.write_text("# Hold\n\nMake a sibling and wait.\n")
        self.cli("start", "--prd", str(prd), "--llm", "none", "--run-id", self.run_id,
                 "--image", image, "--api-bind", self.daemon.address,
                 "--workspace", str(self.workspace), "--allow-docker",
                 "--env", "MOCKAGENT_SCENARIO=/workspace/hat.json")
        host = json.loads((self.run_dir / "host.json").read_text())
        self.job, name = self.daemon.inner(
            "inspect", "--format", "{{.Id}} {{.Name}}", host["container"]).stdout.split()
        assert name == f"/{self.prefix}-{self.run_id}"
        assert_isolated(self.daemon, self.job)

        made = self.workspace / "sibling"

        def sibling():
            return made.read_text() if made.exists() else None

        try:
            found = wait_for_event(sibling, what="the job's sibling", bound=scaled(120),
                                   interval=0.2)
        except TimeoutError as exc:
            logs = self.daemon.inner("logs", "--tail", "100", self.job, check=False)
            raise AssertionError(f"{exc}: {logs.stdout[-3000:]}{logs.stderr[-3000:]}") from exc
        assert not found.startswith("failed: "), found
        self.sibling = found
        assert_isolated(self.daemon, self.sibling)

    def identities(self) -> list[str]:
        """Id, start time and state of the job and the sibling."""
        return [self.daemon.inner(
            "inspect", "--format", "{{.Id}} {{.State.StartedAt}} {{.State.Running}}",
            cid).stdout.strip() for cid in (self.job, self.sibling)]

    def labels(self, cid: str) -> dict:
        return json.loads(self.daemon.inner(
            "inspect", "--format", "{{json .Config.Labels}}", cid).stdout)

    def containers(self) -> list[str]:
        return self.daemon.inner(
            "ps", "-aq", "--no-trunc",
            "--filter", f"label={self.prefix}.run={self.run_id}").stdout.split()


@pytest.mark.parametrize("removed_prefix,kept_prefix", [(STANDALONE, SECOND), (SECOND, STANDALONE)])
def test_removing_one_installations_run_leaves_the_others_job_and_sibling_running(
        isolated_env, scripted_image, sibling_image, capsys, removed_prefix, kept_prefix):
    run_id = f"twin-{secrets.token_hex(4)}"
    removed = Installation(isolated_env, removed_prefix, run_id, capsys)
    kept = Installation(isolated_env, kept_prefix, run_id, capsys)
    both = (removed, kept)
    try:
        for installation in both:
            installation.start(scripted_image)

        for installation in both:
            assert sorted(installation.containers()) == sorted(
                [installation.job, installation.sibling])
            assert installation.labels(installation.job)[f"{installation.prefix}.role"] == "job"
        before = kept.identities()
        assert all(identity.endswith(" true") for identity in before), before
        assert all(identity.endswith(" true") for identity in removed.identities())

        removed.cli("stop", run_id, "--force")   # `rm` refuses a job that still runs
        removed.cli("rm", run_id, "--yes", "--force")

        assert removed.containers() == []
        assert not removed.run_dir.exists()
        assert kept.identities() == before
        assert sorted(kept.containers()) == sorted([kept.job, kept.sibling])
        assert (kept.run_dir / "status.json").is_file()
    finally:
        for installation in both:
            for cid in (installation.job, installation.sibling):
                if cid:
                    isolated_env.inner("rm", "-f", "-v", cid, check=False)
