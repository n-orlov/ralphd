"""A mutation node's leftover workspace is taken back and is removable (docs/ci.md "The mutation job",
"Workspace cleanup"): a lane container that wrote a directory the agent's account cannot list (build 15's
`.lanes/<lane>/src/mutation/<area>/scratch/clean/tmp/pytest-of-ci`, mode 0700, owned by another uid, with a
mode-000 directory inside) must not keep a node out of later builds.

Both ways the pipeline takes a workspace back run here against a real scratch tree: the command
`ci/mutation.Jenkinsfile`'s `reclaimWorkspace()` issues before the checkout, and the command
`ci/jenkins-reap.sh` issues after it. Each is read from the file at test time. A `docker` on PATH stands in
for the daemon (no real Docker): it maps the container's `/reap` to the tree and runs the container's command
there. Afterwards a plain recursive delete by the test's own user, as Jenkins' `deleteDir` does (no
chmod-on-error), has to empty the tree, and the command that only chowns (the code before the chmod was
added) leaves it standing.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
JENKINSFILE = REPO / "ci" / "mutation.Jenkinsfile"
REAP = REPO / "ci" / "jenkins-reap.sh"
CHMOD_STEP = " && chmod -R u+rwX /reap"
PY_IMAGE = "python:pinned-for-the-test"
AGENT = (1000, 1000)  # the account the agent runs as when this test runs as root
LANE_UID = 999  # the uid a lane container wrote the remnant as (build 15's)
REMNANT = Path(".lanes/mutation-spend-01/src/mutation/spend/scratch/clean/tmp/pytest-of-ci")

# `docker run [flags] IMAGE CMD...`: logged, then CMD runs on the host with the container's /reap mapped to the
# mounted tree. `docker ps` answers nothing. The chown shim (on the container's PATH only when this test is not
# root) stands in for root's chown, which this user cannot do inside a directory it cannot list.
DOCKER = f"""#!{sys.executable}
import json, os, subprocess, sys
args = sys.argv[1:]
with open(os.environ["FAKE_DOCKER_LOG"], "a") as fh:
    fh.write(json.dumps(args) + "\\n")
if args[:1] != ["run"]:
    sys.exit(0)
i, user, mounts = 1, None, {{}}
valued = {{"--user", "-e", "-v", "-w", "--name", "--label", "--group-add", "--entrypoint"}}
while i < len(args) and args[i].startswith("-"):
    flag = args[i]
    if flag in valued:
        value = args[i + 1]
        i += 2
        if flag == "--user":
            user = value
        elif flag == "-v":
            src, _, rest = value.partition(":")
            mounts[rest.split(":")[0]] = src
    else:
        i += 1
image, command = args[i], args[i + 1:]
if user != "0:0":
    sys.stderr.write("only root can take back another uid's tree; this container runs as %s\\n" % user)
    sys.exit(125)
command = [w.replace("/reap", mounts["/reap"]) for w in command]
env = dict(os.environ, PATH=os.environ["FAKE_CONTAINER_PATH"])
sys.exit(subprocess.run(command, env=env).returncode)
"""

CHOWN_SHIM = """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_CHOWN_LOG"
exit 0
"""

ID_SHIM = f"""#!/bin/sh
case "$1" in -u) echo {AGENT[0]} ;; -g) echo {AGENT[1]} ;; *) exec /usr/bin/id "$@" ;; esac
"""


def _executable(path: Path, text: str) -> Path:
    path.write_text(text)
    path.chmod(0o755)
    return path


def _groovy_command(block: str) -> str:
    """The `sh '...'` step of a Jenkinsfile function, as the shell reads it."""
    code = JENKINSFILE.read_text()
    body = code[code.index(f"def {block}("):]
    body = body[:body.index("\n}\n")]
    (line,) = [ln.strip() for ln in body.splitlines() if ln.strip().startswith("sh '")]
    assert line.endswith("'")
    return line[len("sh '"):-1].replace("\\'", "'").replace("\\\\", "\\")


def _walk_unlock(root: Path) -> None:
    """The test's own tidy-up: nothing here may be left that pytest's tmp cleanup cannot remove."""
    for dirpath, dirnames, _ in os.walk(root, onerror=lambda e: None):
        os.chmod(dirpath, 0o700)
        for name in dirnames:
            try:
                os.chmod(os.path.join(dirpath, name), 0o700)
            except OSError:
                pass


def _remnant(ws: Path) -> Path:
    """A workspace shaped like build 15's: the lane's pytest dir at 0700 holding files, and a mode-000 directory
    inside it. When this test runs as root the tree is owned by the lane's uid, not the agent's."""
    pytest_of = ws / REMNANT
    locked = pytest_of / "pytest-0" / "locked"
    locked.mkdir(parents=True)
    (pytest_of / "note.txt").write_text("a file of the lane\n")
    (pytest_of / "pytest-0" / "basetemp.txt").write_text("a file\n")
    (locked / "inner.txt").write_text("inside the directory nobody can list\n")
    (ws / "checkout-file.txt").write_text("what an earlier checkout left\n")
    locked.chmod(0o000)
    for d in (pytest_of / "pytest-0", pytest_of):
        d.chmod(0o700)
    if os.geteuid() == 0:
        for dirpath, dirnames, filenames in os.walk(ws / ".lanes"):
            for name in (*dirnames, *filenames):
                os.lchown(os.path.join(dirpath, name), LANE_UID, LANE_UID)
        os.lchown(ws / ".lanes", LANE_UID, LANE_UID)
        pytest_of.chmod(0o700)
    return ws


def _removable(ws: Path) -> bool:
    """A plain recursive delete by the agent's own account (Jenkins' deleteDir): no chmod when it meets a wall."""
    if os.geteuid() == 0:
        done = subprocess.run([sys.executable, "-c", "import shutil, sys; shutil.rmtree(sys.argv[1])", str(ws)],
                              user=AGENT[0], group=AGENT[1], capture_output=True)
        return done.returncode == 0 and not ws.exists()
    try:
        shutil.rmtree(ws)
    except PermissionError:
        return False
    return not ws.exists()


class Node:
    """An agent with a docker stub, the pinned image name and a place to put workspaces."""

    def __init__(self, tmp_path: Path):
        # As root the agent's account must be able to walk down to the workspace: pytest's own tmp dir is 0700.
        self.base = Path(tempfile.mkdtemp(dir=None if os.geteuid() == 0 else tmp_path))
        if os.geteuid() == 0:
            self.base.chmod(0o755)
            os.chown(self.base, *AGENT)
        self.bin = self.base / "bin"
        self.bin.mkdir()
        _executable(self.bin / "docker", DOCKER)
        container = self.base / "container-bin"
        container.mkdir()
        self.chown_log = self.base / "chown.log"
        if os.geteuid() == 0:
            _executable(self.bin / "id", ID_SHIM)
        else:
            _executable(container / "chown", CHOWN_SHIM)
        self.log = self.base / "docker.log"
        self.log.touch()
        self.chown_log.touch()
        self.env = dict(os.environ, PATH=f"{self.bin}{os.pathsep}/usr/bin{os.pathsep}/bin",
                        FAKE_DOCKER_LOG=str(self.log), FAKE_CHOWN_LOG=str(self.chown_log),
                        FAKE_CONTAINER_PATH=f"{container}{os.pathsep}/usr/bin{os.pathsep}/bin", PY_IMAGE=PY_IMAGE)
        for name in ("BUILD_TAG", "RALPHD_RUN_ID"):
            self.env.pop(name, None)
        self.made: list[Path] = []

    def workspace(self, *, remnant: bool = True) -> Path:
        ws = Path(tempfile.mkdtemp(dir=self.base))
        if os.geteuid() == 0:
            os.chown(ws, *AGENT)
        self.made.append(ws)
        return _remnant(ws) if remnant else ws

    def runs(self) -> list[list[str]]:
        return [a for a in (json.loads(ln) for ln in self.log.read_text().splitlines()) if a[:1] == ["run"]]

    def run_command(self, command: str, ws: Path, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(["sh", "-c", command], cwd=ws, env=dict(self.env, **env), capture_output=True, text=True)

    def tidy(self) -> None:
        for ws in self.made:
            if ws.exists():
                _walk_unlock(ws)
        if os.geteuid() == 0:
            shutil.rmtree(self.base, ignore_errors=True)


@pytest.fixture
def node(tmp_path):
    n = Node(tmp_path)
    yield n
    n.tidy()


def _reclaim_command() -> str:
    return _groovy_command("reclaimWorkspace")


def _reap_script(node: Node, text: str) -> Path:
    path = node.base / "jenkins-reap.sh"
    path.write_text(text)
    return path


def _take_back(node: Node, how: str, ws: Path, *, only_chown: bool = False) -> subprocess.CompletedProcess:
    """Run one of the two commands, as the pipeline issues it, on workspace `ws`."""
    if how == "reclaim":
        command = _reclaim_command()
        if only_chown:
            assert CHMOD_STEP in command
            command = command.replace(CHMOD_STEP, "")
        return node.run_command(command, ws)
    text = REAP.read_text()
    if only_chown:
        assert CHMOD_STEP in text
        text = text.replace(CHMOD_STEP, "")
    return node.run_command(f"sh {_reap_script(node, text)}", ws, WORKSPACE=str(ws))


HOWS = ["reclaim", "reap"]


@pytest.mark.parametrize("how", HOWS)
def test_the_remnant_is_unremovable_until_the_container_command_takes_the_tree_back(node, how):
    before = node.workspace()
    assert not _removable(before), "the scratch tree must be one a plain delete cannot empty, or the test proves nothing"
    ws = node.workspace()
    done = _take_back(node, how, ws)
    assert done.returncode == 0, done.stderr
    assert _removable(ws), "a plain recursive delete must remove the whole tree once it is taken back"


@pytest.mark.parametrize("how", HOWS)
def test_the_command_runs_as_root_in_the_pinned_image_on_the_workspace_and_hands_it_to_the_agent(node, how):
    """Only root can take another uid's tree: the container runs as `--user 0:0`, mounts the workspace as /reap
    and chowns it to the agent's own uid and gid."""
    ws = node.workspace()
    done = _take_back(node, how, ws)
    assert done.returncode == 0, done.stderr
    (run,) = node.runs()
    assert run[run.index("--user") + 1] == "0:0"
    assert PY_IMAGE in run
    assert run[run.index("-v") + 1] == f"{ws}:/reap"
    command = " ".join(run)
    assert "chown -R" in command and "chmod -R u+rwX /reap" in command
    assert command.index("chown -R") < command.index("chmod -R")
    uid, gid = (AGENT if os.geteuid() == 0 else (os.getuid(), os.getgid()))
    assert run[-2:] == [str(uid), str(gid)], "the tree goes to the agent's own account"
    if os.geteuid() != 0:
        assert node.chown_log.read_text().split() == ["-R", f"{uid}:{gid}", f"{ws}"]


@pytest.mark.parametrize("how", HOWS)
def test_a_command_that_only_chowns_leaves_the_unlistable_directory_and_the_tree_stands(node, how):
    """The code before `chmod -R u+rwX`: the tree is handed back but a mode-000 directory in it still cannot be
    listed, so Jenkins' own delete (and the next clone) fails."""
    ws = node.workspace()
    done = _take_back(node, how, ws, only_chown=True)
    assert done.returncode == 0, done.stderr
    assert not _removable(ws)


def test_an_empty_workspace_runs_no_container_and_a_workspace_with_one_file_runs_exactly_one(node):
    empty = node.workspace(remnant=False)
    done = node.run_command(_reclaim_command(), empty)
    assert done.returncode == 0, done.stderr
    assert node.runs() == [], "a node new to the job has nothing to reclaim and pulls nothing"
    (empty / "left-behind").write_text("x")
    done = node.run_command(_reclaim_command(), empty)
    assert done.returncode == 0, done.stderr
    assert len(node.runs()) == 1


def test_a_reclaim_that_cannot_run_does_not_fail_the_build(node):
    """The step ends `|| true`: when docker is not there the checkout that follows fails on its own, and that
    failure is the one the retry classifies and runs again on another node."""
    ws = node.workspace()
    no_docker = node.base / "no-docker-bin"
    no_docker.mkdir()
    for name in ("sh", "ls", "id"):
        (no_docker / name).symlink_to(shutil.which(name, path="/usr/bin:/bin"))
    done = node.run_command(_reclaim_command(), ws, PATH=str(no_docker))
    assert done.returncode == 0
    assert not _removable(ws)


def test_the_commands_are_read_from_the_sources_not_copied_into_the_test():
    """The two commands this module runs are the ones the files hold, so a change to either is what the test
    exercises."""
    command = _reclaim_command()
    assert re.search(r"docker run --rm --user 0:0 -v \"\$PWD:/reap\" \"\$PY_IMAGE\"", command)
    assert "--user 0:0" in REAP.read_text() and ":/reap" in REAP.read_text()
    assert stat.S_IMODE(REAP.stat().st_mode) & stat.S_IXUSR
