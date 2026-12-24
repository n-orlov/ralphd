"""ci/jenkins-reap.sh touches only its own build (docs/ci.md "Concurrent builds"): builds of one
branch may run at once, a second one in its own workspace (`<job>@2`) on the same agent. The reaper
selects containers by this build's labels alone (`ralphd.ci=$BUILD_TAG`, `ralphd.run=$RALPHD_RUN_ID`),
never by name, never node-wide and never by prune, and chowns only $WORKSPACE.

The real script runs under a `docker` stub that records every call and answers `ps` with the ids of
the containers whose labels match the filter, from a node holding this build's and a running
neighbour build's containers.

A container labelled `ralphd.reap=no` is left by the reaper and by the shard cleanup that runs it
(ci/jenkins-shard-clean.sh), which also looks for earlier builds' containers by name."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
REAP = REPO / "ci" / "jenkins-reap.sh"
SHARD_CLEAN = REPO / "ci" / "jenkins-shard-clean.sh"

NODE = {  # container id -> its labels, on one agent running two builds of one branch
    "mine-lane": {"ralphd.ci": "jenkins-ralphd-ci-b-41-fast-01"},
    "mine-tier": {"ralphd.run": "ci-jenkins-ralphd-ci-b-41-e2e-03"},
    "neighbour-lane": {"ralphd.ci": "jenkins-ralphd-ci-b-42-fast-01"},
    "neighbour-tier": {"ralphd.run": "ci-jenkins-ralphd-ci-b-42-e2e-03"},
    "unlabelled": {},
}

# `ps` with label and name filters, `-q` or a `--format` of ids, names and labels, and `rm`, over
# the node file; every call is recorded as its argv
STUB = f"""#!{sys.executable}
import json, os, re, sys
args = sys.argv[1:]
with open(os.environ["REAP_LOG"], "a") as fh:
    fh.write(json.dumps(args) + "\\n")
path = os.environ["REAP_NODE"]
node = json.load(open(path))
if args[:1] == ["rm"]:
    gone = [a for a in args[1:] if a != "-f"]
    node = {{cid: labels for cid, labels in node.items() if cid not in gone}}
    json.dump(node, open(path, "w"))
if args[:1] != ["ps"]:
    sys.exit(0)

def matches(cid, labels, flt):
    kind, _, want = flt.partition("=")
    if kind == "name":
        return re.search(want, cid) is not None
    if kind == "volume":
        return False
    key, eq, value = want.partition("=")
    return key in labels and (not eq or labels[key] == value)

wanted = [a for i, a in enumerate(args) if i and args[i - 1] == "--filter"]
for cid, labels in node.items():
    if all(matches(cid, labels, f) for f in wanted):
        if "--format" not in args:
            print(cid)
            continue
        line = args[args.index("--format") + 1]
        line = line.replace("{{{{.ID}}}}", cid).replace("{{{{.Names}}}}", cid)
        print(re.sub(r'\\{{\\{{\\.Label "([^"]*)"\\}}\\}}', lambda m: labels.get(m[1], ""), line))
"""


def _run(tmp_path: Path, argv: list[str], node: dict, **env: str):
    """`argv` under the stub client, on `node` (container id, which is also its name -> labels):
    the finished process, the docker calls and the ids the node still holds."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "docker"
    stub.write_text(STUB)
    stub.chmod(0o755)
    state = tmp_path / "node.json"
    state.write_text(json.dumps(node))
    log = tmp_path / "docker.log"
    log.touch()
    base = {k: v for k, v in os.environ.items()
            if k not in ("BUILD_TAG", "RALPHD_RUN_ID", "MUTATION_BUILD_TAG")}
    run_env = dict(base, PATH=f"{bin_dir}:{os.environ['PATH']}", REAP_LOG=str(log),
                   REAP_NODE=str(state), PY_IMAGE="python:pinned", **env)
    done = subprocess.run(argv, env=run_env, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    return done, calls, set(json.loads(state.read_text()))


def _reap(tmp_path: Path, **env: str) -> list[list[str]]:
    return _run(tmp_path, ["sh", str(REAP)], NODE, **env)[1]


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
    assert """docker ps -a --filter "label=$label" --format '{{.ID}} {{.Label "ralphd.reap"}}'""" in code


LANE = "jenkins-ralphd-mutation-40-mutation-hub-01"
EARLIER = "ralphd-ci-jenkins-ralphd-mutation-39-mutation-hub-01-mutation-hub-01"
EARLIER_KEPT = "ralphd-ci-jenkins-ralphd-mutation-38-mutation-hub-01-mutation-hub-01"
MARKED = {  # one build's containers, some marked to be kept
    "lane": {"ralphd.ci": LANE},
    "lane-kept": {"ralphd.ci": LANE, "ralphd.reap": "no"},
    "tier": {"ralphd.run": LANE},
    "tier-yes": {"ralphd.run": LANE, "ralphd.reap": "yes"},
    "tier-kept": {"ralphd.run": LANE, "ralphd.reap": "no"},
    EARLIER: {},
    EARLIER_KEPT: {"ralphd.reap": "no"},
}


def test_the_reaper_leaves_a_container_labelled_reap_no(tmp_path):
    _, _, left = _run(tmp_path, ["sh", str(REAP)], MARKED, WORKSPACE=str(tmp_path),
                      BUILD_TAG=LANE, RALPHD_RUN_ID=LANE)
    assert set(MARKED) - left == {"lane", "tier", "tier-yes"}


def test_the_shard_cleanup_leaves_the_kept_containers_and_does_not_count_them_as_stuck(tmp_path):
    ws = tmp_path / "job"
    ws.mkdir()
    done, _, left = _run(tmp_path, ["sh", str(SHARD_CLEAN), "hub-01"], MARKED, WORKSPACE=str(ws),
                         BUILD_TAG=LANE, RALPHD_RUN_ID=LANE,
                         MUTATION_BUILD_TAG="jenkins-ralphd-mutation-40")
    assert set(MARKED) - left == {"lane", "tier", "tier-yes", EARLIER}
    line = done.stdout.strip().splitlines()[-1]
    assert "could not remove" not in line, line
    assert line.endswith(f"; removed earlier builds' containers: {EARLIER}"), line
