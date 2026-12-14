"""ci/jenkins-reap.sh touches only its own build (docs/ci.md "Concurrent builds"): builds of one
branch may run at once, a second one in its own workspace (`<job>@2`) on the same agent. The reaper
selects containers by this build's labels alone (`ralphd.ci=$BUILD_TAG`, `ralphd.run=$RALPHD_RUN_ID`),
never by name, never node-wide and never by prune, and chowns only $WORKSPACE.

The real script runs under a `docker` stub that records every call and answers `ps` with the ids of
the containers whose labels match the filter, from a node holding this build's and a running
neighbour build's containers."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
REAP = REPO / "ci" / "jenkins-reap.sh"

NODE = {  # container id -> its labels, on one agent running two builds of one branch
    "mine-lane": {"ralphd.ci": "jenkins-ralphd-ci-b-41-fast-01"},
    "mine-tier": {"ralphd.run": "ci-jenkins-ralphd-ci-b-41-e2e-03"},
    "neighbour-lane": {"ralphd.ci": "jenkins-ralphd-ci-b-42-fast-01"},
    "neighbour-tier": {"ralphd.run": "ci-jenkins-ralphd-ci-b-42-e2e-03"},
    "unlabelled": {},
}

STUB = """#!/bin/sh
printf '%s\\n' "$*" >> "$REAP_LOG"
if [ "$1" = ps ]; then
  exec python3 -c '
import json, sys
node = json.load(open(sys.argv[1]))
args = sys.argv[2:]
want = [a for i, a in enumerate(args) if i and args[i - 1] == "--filter"]
for cid, labels in node.items():
    if want and all(k in labels and labels[k] == v for k, v in (w[len("label="):].split("=", 1) for w in want)):
        print(cid)
    elif not want:
        print(cid)
' "$REAP_NODE" "$@"
fi
exit 0
"""


def _reap(tmp_path: Path, **env: str) -> list[list[str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "docker"
    stub.write_text(STUB)
    stub.chmod(0o755)
    node = tmp_path / "node.json"
    node.write_text(json.dumps(NODE))
    log = tmp_path / "docker.log"
    log.touch()
    base = {k: v for k, v in os.environ.items() if k not in ("BUILD_TAG", "RALPHD_RUN_ID")}
    run_env = dict(base, PATH=f"{bin_dir}:{os.environ['PATH']}", REAP_LOG=str(log),
                   REAP_NODE=str(node), PY_IMAGE="python:pinned", **env)
    done = subprocess.run(["sh", str(REAP)], env=run_env, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return [line.split() for line in log.read_text().splitlines()]


def test_the_reaper_removes_only_this_builds_labelled_containers_and_chowns_only_its_workspace(tmp_path):
    ws = tmp_path / "job@2"
    ws.mkdir()
    calls = _reap(tmp_path, WORKSPACE=str(ws), BUILD_TAG="jenkins-ralphd-ci-b-41-fast-01",
                  RALPHD_RUN_ID="ci-jenkins-ralphd-ci-b-41-e2e-03")
    removed = {cid for c in calls if c[:2] == ["rm", "-f"] for cid in c[2:]}
    assert removed == {"mine-lane", "mine-tier"}
    for c in calls:
        if c[0] == "ps":
            assert "--filter" in c and c[c.index("--filter") + 1] in (
                "label=ralphd.ci=jenkins-ralphd-ci-b-41-fast-01",
                "label=ralphd.run=ci-jenkins-ralphd-ci-b-41-e2e-03"), c
    runs = [c for c in calls if c[0] == "run"]
    assert len(runs) == 1
    mounts = [runs[0][i + 1] for i, a in enumerate(runs[0]) if a == "-v"]
    assert mounts == [f"{ws}:/reap"]


def test_the_reaper_also_makes_the_workspace_owner_accessible_so_an_unreadable_test_directory_can_be_deleted(tmp_path):
    """A test may leave a mode-000 directory (chown alone leaves Jenkins' own workspace clean unable to list
    it, so the next clone on that node fails): the same root container makes the tree u+rwX."""
    ws = tmp_path / "job"
    ws.mkdir()
    calls = _reap(tmp_path, WORKSPACE=str(ws))
    (run,) = [c for c in calls if c[0] == "run"]
    command = " ".join(run)
    assert "chown -R" in command and "chmod -R u+rwX /reap" in command
    assert command.index("chown -R") < command.index("chmod -R")


def test_without_this_builds_labels_the_reaper_removes_nothing(tmp_path):
    """No label of its own means no selection at all: never a sweep of every container."""
    calls = _reap(tmp_path, WORKSPACE=str(tmp_path))
    assert not any(c[0] in ("ps", "rm", "stop", "kill") for c in calls), calls


def test_the_reaper_never_prunes_stops_or_selects_by_name():
    code = "\n".join(line for line in REAP.read_text().splitlines() if not line.lstrip().startswith("#"))
    for banned in ("prune", "docker stop", "docker kill", "name=", "--all", "docker ps -a\n"):
        assert banned not in code, banned
    assert 'docker ps -aq --filter "label=$label"' in code
