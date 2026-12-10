"""The host-run CI scripts on an agent that offers only what docs/ci.md "The agent contract" lists
(steer 007): a docker stub, git, a POSIX sh and the listed utilities, with a trap in place of every
tool the scripts must not use on the agent (python, bash, java, jq, curl and the like). Each script
runs to the end, and what it needs python for goes to the docker stub as a container command run
as the lane uid 1000:1000 in the pinned image, which is where the stub (and so the real agent)
supplies python. The report, reap and coverage scripts have their own module
(test_report_step_containers.py); the guard that reads the scripts' command words is
test_host_dependencies.py.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
PY_IMAGE = "python:3.12.3@sha256:" + "cd" * 32
LANE_USER = "1000:1000"
UTILITIES = ("sh", "awk", "basename", "cat", "chmod", "cp", "dirname", "grep", "head", "id", "ls",
             "mkdir", "mv", "rm", "sed", "tr", "git")
TRAPPED = ("python", "python3", "bash", "java", "jq", "curl", "wget", "pip", "pip3", "uv", "node")

# The docker stub. `run` is logged and, unless FAKE_DOCKER_NOEXEC is set, the container command runs
# here with the container's own PATH (a python, git and bash that the agent does not have). The
# wheelhouse commands are acted out: `name` and `key` answer, `build` writes the tree the way the
# real one does under the umask 0 of ci/jenkins-step.sh (everything group and other writable).
DOCKER_STUB = f"""#!{sys.executable}
import json, os, subprocess, sys
args = sys.argv[1:]
with open(os.environ["FAKE_DOCKER_LOG"], "a") as fh:
    fh.write(json.dumps(args) + "\\n")
if args[:1] == ["build"]:
    recipe = sys.stdin.read()
    if os.environ.get("FAKE_DOCKER_STDIN"):
        with open(os.environ["FAKE_DOCKER_STDIN"], "w") as fh:
            fh.write(recipe)
    sys.exit(0)
if args[:1] != ["run"]:
    sys.exit(0)
i, env, cwd, mounts = 1, dict(os.environ), None, {{}}
valued = {{"--user", "-e", "-v", "-w", "--name", "--label", "--group-add", "--entrypoint"}}
while i < len(args) and args[i].startswith("-"):
    flag = args[i]
    if flag in valued:
        value = args[i + 1]
        i += 2
        if flag == "-e":
            key, _, val = value.partition("=")
            env[key] = val if "=" in value else os.environ.get(key, "")
        elif flag == "-w":
            cwd = value
        elif flag == "-v":
            src, _, rest = value.partition(":")
            mounts[rest.split(":")[0]] = src
    else:
        i += 1
image, command = args[i], args[i + 1:]
if os.environ.get("FAKE_DOCKER_NOEXEC"):
    if os.environ.get("FAKE_DOCKER_SAY"):
        print(os.environ["FAKE_DOCKER_SAY"])
    sys.exit(int(os.environ.get("FAKE_DOCKER_EXIT", "0")))
text = " ".join(command)
if "wheelhouse.py name" in text:
    print("fixed-lock-amd64")
    sys.exit(0)
if "wheelhouse.py key" in text:
    print("fixed-lock")
    sys.exit(0)
if "wheelhouse.py build" in text:
    out = mounts["/out"]
    tree = os.path.join(out, "fixed-lock-amd64")
    os.makedirs(tree)
    for name, body in ((".complete", "fixed-lock-amd64\\n"), ("wheel.whl", "w")):
        with open(os.path.join(tree, name), "w") as fh:
            fh.write(body)
        os.chmod(os.path.join(tree, name), 0o666)
    os.chmod(tree, 0o777)
    sys.exit(0)
if "ralphd.testing.l2 images" in text:
    print("lane-docker-tier=fake/docker-tier:1")
    sys.exit(0)
env["PATH"] = os.environ["FAKE_CONTAINER_PATH"]
if "/tmp/.docker" in mounts:
    command = [w.replace("/tmp/.docker", mounts["/tmp/.docker"]) for w in command]
sys.exit(subprocess.run(command, env=env, cwd=cwd).returncode)
"""


def _executable(path: Path, text: str) -> Path:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class Agent:
    def __init__(self, tmp_path: Path):
        self.root = tmp_path
        self.bin = tmp_path / "agent-bin"
        self.bin.mkdir()
        for name in UTILITIES:
            real = shutil.which(name, path="/usr/bin:/bin")
            assert real, f"this host lacks {name}"
            (self.bin / name).symlink_to(real)
        self.traps = tmp_path / "trap-calls.log"
        for name in TRAPPED:
            _executable(self.bin / name, f'#!/bin/sh\necho "{name} $*" >> "{self.traps}"\nexit 97\n')
        _executable(self.bin / "uname", '#!/bin/sh\ncase "$1" in -m) echo "${FAKE_MACHINE:-x86_64}" ;; *) echo Linux ;; esac\n')
        _executable(self.bin / "docker", DOCKER_STUB)
        container = tmp_path / "container-bin"
        container.mkdir()
        for name in ("python", "python3"):
            (container / name).symlink_to(sys.executable)
        self.container_path = f"{container}{os.pathsep}/usr/bin{os.pathsep}/bin"
        self.log = tmp_path / "docker.log"
        self.origin = tmp_path / "origin.git"
        self.workspace = tmp_path / "ws"
        self._repo()

    def _git(self, *argv: str, cwd: Path | None = None) -> None:
        env = {"PATH": "/usr/bin:/bin", "HOME": str(self.root), "GIT_AUTHOR_NAME": "t",
               "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
               "GIT_COMMITTER_EMAIL": "t@example.invalid"}
        subprocess.run(["git", *argv], cwd=cwd or self.workspace, env=env, check=True, capture_output=True)

    def _repo(self) -> None:
        seed = self.root / "seed"
        (seed / "ci").mkdir(parents=True)
        for name in (*[p.name for p in (REPO / "ci").glob("*.sh")], "shard_plan.py", "shard-plan.json",
                     "risky_paths.py", "risky-paths"):
            shutil.copy(REPO / "ci" / name, seed / "ci" / name)
        (seed / "container").mkdir()
        shutil.copy(REPO / "container" / "Dockerfile", seed / "container" / "Dockerfile")
        (seed / "docs").mkdir()
        (seed / "docs" / "note.md").write_text("one\n")
        self._git("init", "-q", "-b", "main", cwd=seed)
        self._git("add", "-A", cwd=seed)
        self._git("commit", "-q", "-m", "seed", cwd=seed)
        self._git("clone", "-q", "--bare", str(seed), str(self.origin), cwd=self.root)
        self._git("clone", "-q", str(self.origin), str(self.workspace), cwd=self.root)

    def env(self, **extra: str) -> dict[str, str]:
        return {"PATH": str(self.bin), "HOME": str(self.root / "home"), "FAKE_DOCKER_LOG": str(self.log),
                "FAKE_CONTAINER_PATH": self.container_path, "WORKSPACE": str(self.workspace),
                "PY_IMAGE": PY_IMAGE, **extra}

    def run(self, script: str, *args: str, **extra: str) -> subprocess.CompletedProcess:
        return subprocess.run([str(self.workspace / "ci" / script), *args], cwd=self.workspace,
                              env=self.env(**extra), capture_output=True, text=True, timeout=120)

    def calls(self) -> list[list[str]]:
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def runs(self) -> list[list[str]]:
        return [c for c in self.calls() if c[0] == "run"]

    def assert_no_trap_was_hit(self) -> None:
        assert not self.traps.exists(), self.traps.read_text()


@pytest.fixture
def agent(tmp_path):
    return Agent(tmp_path)


def _user_of(call: list[str]) -> str:
    return call[call.index("--user") + 1]


def test_the_plan_runs_in_the_pinned_image_as_the_lane_uid(agent):
    done = agent.run("jenkins-plan.sh", PY_IMAGE, SHARD_TARGET_SECONDS="240")
    assert done.returncode == 0, done.stderr
    lines = [line.split("\t") for line in done.stdout.splitlines()]
    assert lines and all(len(f) == 6 for f in lines), done.stdout[:300]
    [call] = agent.runs()
    assert PY_IMAGE in call and _user_of(call) == LANE_USER
    agent.assert_no_trap_was_hit()


def test_the_risky_check_fetches_with_git_and_runs_in_the_pinned_image(agent):
    agent._git("checkout", "-q", "-b", "topic")
    (agent.workspace / "docs" / "note.md").write_text("two\n")
    agent._git("commit", "-q", "-am", "docs only")
    done = agent.run("jenkins-risky.sh", PY_IMAGE)
    assert done.returncode == 0, done.stderr
    assert "full matrix not required" in done.stdout
    [call] = agent.runs()
    assert PY_IMAGE in call and _user_of(call) == LANE_USER
    assert f"GIT_CONFIG_VALUE_0={agent.workspace}" in call
    agent.assert_no_trap_was_hit()


def test_a_risky_path_needs_the_full_matrix_under_the_same_bare_agent(agent):
    agent._git("checkout", "-q", "-b", "topic")
    (agent.workspace / "ci" / "jenkins-plan.sh").write_text("#!/bin/sh\n# changed\n")
    agent._git("commit", "-q", "-am", "ci change")
    done = agent.run("jenkins-risky.sh", PY_IMAGE)
    assert done.returncode == 0, done.stderr
    assert "full matrix required" in done.stdout
    agent.assert_no_trap_was_hit()


def test_the_wheelhouse_key_runs_in_the_pinned_image_and_the_arch_needs_only_uname(agent):
    done = agent.run("jenkins-wheelhouse.sh", "lock")
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "fixed-lock"
    [call] = agent.runs()
    assert PY_IMAGE in call and _user_of(call) == LANE_USER
    for machine, arch in (("x86_64", "amd64"), ("aarch64", "arm64")):
        done = agent.run("jenkins-wheelhouse.sh", "arch", FAKE_MACHINE=machine)
        assert done.stdout.strip() == arch
    agent.assert_no_trap_was_hit()


def _modes(path: Path) -> int:
    return path.stat().st_mode & 0o7777


def test_the_wheelhouse_is_built_by_the_lane_uid_and_published_by_the_agent_without_touching_its_directory(agent):
    base = agent.root / "wheelhouses"
    base.mkdir()
    base.chmod(0o700)
    before = _modes(base)
    done = agent.run("jenkins-wheelhouse.sh", "build", WHEELHOUSE_DIR=str(base))
    assert done.returncode == 0, done.stderr
    tree = base / "fixed-lock-amd64"
    assert done.stdout.strip() == str(tree)
    assert (tree / ".complete").is_file() and (tree / "wheel.whl").is_file()
    # the build container's umask 0 left everything writable: the published tree is not
    for path in (tree, tree / ".complete", tree / "wheel.whl"):
        assert _modes(path) & 0o022 == 0, (path, oct(_modes(path)))
        assert _modes(path) & 0o444, (path, oct(_modes(path)))
    assert _modes(base) == before, "the directory the wheelhouses live under changed mode"
    builds = [c for c in agent.runs() if any("wheelhouse.py build" in w or w == "build" for w in c)]
    assert len(builds) == 1 and PY_IMAGE in builds[0] and _user_of(builds[0]) == LANE_USER
    # a complete wheelhouse is reused: no second build
    again = agent.run("jenkins-wheelhouse.sh", "build", WHEELHOUSE_DIR=str(base))
    assert again.returncode == 0 and again.stdout.strip() == str(tree)
    assert len([c for c in agent.runs() if "build" in c]) == 1
    agent.assert_no_trap_was_hit()


def test_a_lane_runs_its_command_in_the_image_behind_the_entry_script_with_its_options(agent, tmp_path):
    wheelhouse = tmp_path / "wh"
    wheelhouse.mkdir()
    done = agent.run("jenkins-lane.sh", "unit-01", "7", "img:1", "--shard-sizing", "--pids-limit=4096", "--",
                     "ci/jenkins-tier.sh", "shard", "unit-01", FAKE_DOCKER_NOEXEC="1",
                     WHEELHOUSE=str(wheelhouse), SHARD_CPUS="2", SHARD_MEMORY="2800m", BUILD_TAG="jenkins-x-1")
    assert done.returncode == 0, done.stderr
    [call] = agent.runs()
    root = str(agent.workspace / ".lanes" / "unit-01")
    at = call.index("img:1")
    assert call[at + 1:] == ["bash", f"{root}/src/ci/jenkins-lane-entry.sh", "ci/jenkins-tier.sh", "shard", "unit-01"]
    options = call[:at]
    for want in ("--cpus=2", "--memory=2800m", "--pids-limit=4096", f"{wheelhouse}:{wheelhouse}:ro",
                 "RALPHD_JOB_BOUND_MINUTES=7", "CI_UID=1000", "CI_GID=1000"):
        assert any(want in o for o in options), (want, options)
    assert not any(o.startswith("RALPHD_JOB_STARTED_AT") for o in options), "the start is stamped in the container"
    assert (agent.workspace / ".lanes" / "unit-01" / "src" / "ci" / "jenkins-lane-entry.sh").is_file()
    agent.assert_no_trap_was_hit()


def test_a_lane_keeps_its_output_and_its_exit_status_for_the_failure_class(agent):
    done = agent.run("jenkins-lane.sh", "unit-01", "7", "img:1", "--", "ci/jenkins-tier.sh", "shard", "unit-01",
                     FAKE_DOCKER_NOEXEC="1", FAKE_DOCKER_SAY="Error response from daemon: pull access denied",
                     FAKE_DOCKER_EXIT="3")
    assert done.returncode == 3, done.stderr
    assert "pull access denied" in done.stdout
    kept = agent.workspace / ".tries"
    assert "pull access denied" in (kept / "unit-01.log").read_text()
    assert (kept / "unit-01.status").read_text().strip() == "3"
    agent.assert_no_trap_was_hit()


@pytest.mark.parametrize("args,why", [
    ((), "usage"), (("unit-01", "7", "img:1", "ci/x.sh"), "missing --"), (("unit-01", "7", "img:1", "--"), "no command"),
])
def test_a_lane_without_its_dash_dash_or_command_refuses(agent, args, why):
    done = agent.run("jenkins-lane.sh", *args, FAKE_DOCKER_NOEXEC="1")
    assert done.returncode != 0
    assert agent.runs() == [], why


def test_the_image_step_runs_imageset_in_the_pinned_image_as_the_lane_uid(agent, tmp_path):
    wheelhouse = tmp_path / "wheelhouses" / "fixed-lock-amd64"
    wheelhouse.mkdir(parents=True)
    (wheelhouse / ".complete").touch()
    sock = tmp_path / "docker.sock"
    sock.touch()
    done = agent.run("jenkins-images.sh", WHEELHOUSE_LOCK="fixed-lock", WHEELHOUSE_DIR=str(wheelhouse.parent),
                     DOCKER_SOCK=str(sock), L2_IMAGE_ROLES="controller worker")
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "lane-docker-tier=fake/docker-tier:1"
    imageset = [c for c in agent.runs() if any("ralphd.testing.l2 images" in w for w in c)]
    assert len(imageset) == 1 and PY_IMAGE in imageset[0] and _user_of(imageset[0]) == LANE_USER
    call = imageset[0]
    assert f"{wheelhouse}:{wheelhouse}:ro" in call
    assert call[-4:] == ["--role", "controller", "--role", "worker"]
    # it builds from a scratch clone of the commit (the scratch directory is its first argument and
    # sits in the workspace, which the lane uid cannot write), not from the agent's own workspace
    scratch = call[call.index("images") + 1]
    assert scratch.startswith(f"{agent.workspace}/.images-work."), call
    assert not (agent.workspace / Path(scratch).name).exists(), "the scratch directory is removed"
    agent.assert_no_trap_was_hit()


@pytest.mark.parametrize("readable", [True, False])
def test_the_image_step_mounts_the_agents_docker_config_only_when_the_lane_uid_can_read_it(agent, tmp_path, readable):
    """A pool agent keeps its docker config owner-only. Mounted anyway, the CLI in the container
    cannot open config.json, warns, and then finds none of its plugins, so `docker build` is an
    unknown command (the full matrix's arm64 worker hit this). The config is passed on only when a
    probe in the pinned image, as the lane uid, reads it; otherwise the step says so and goes on."""
    wheelhouse = tmp_path / "wheelhouses" / "fixed-lock-amd64"
    wheelhouse.mkdir(parents=True)
    (wheelhouse / ".complete").touch()
    sock = tmp_path / "docker.sock"
    sock.touch()
    config = tmp_path / "agent-docker-config"
    config.mkdir()
    (config / "config.json").write_text("{}\n")
    if not readable:
        (config / "config.json").chmod(0)
        assert not os.access(config / "config.json", os.R_OK), "this test needs a user that cannot read mode 0"
    try:
        done = agent.run("jenkins-images.sh", WHEELHOUSE_LOCK="fixed-lock", WHEELHOUSE_DIR=str(wheelhouse.parent),
                         DOCKER_SOCK=str(sock), L2_IMAGE_ROLES="controller", DOCKER_CONFIG=str(config))
    finally:
        (config / "config.json").chmod(0o600)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "lane-docker-tier=fake/docker-tier:1"
    [call] = [c for c in agent.runs() if any("ralphd.testing.l2 images" in w for w in c)]
    passed_on = f"{config}:/tmp/.docker" in call
    assert passed_on is readable, call
    assert ("DOCKER_CONFIG=/tmp/.docker" in call) is readable
    assert ("not readable by the lane uid" in done.stderr) is (not readable), done.stderr
    agent.assert_no_trap_was_hit()


@pytest.mark.parametrize("hidden", ["buildx", "buildx/instances"])
def test_the_image_step_leaves_out_a_docker_config_whose_subdirectory_the_lane_uid_cannot_use(agent, tmp_path, hidden):
    """The CLI writes into its config directory (buildx/instances). A pool agent's config whose
    config.json is readable but whose buildx directory is owner-only is mounted anyway by a probe that
    reads only config.json, and then `docker build` stops on "stat /tmp/.docker/buildx/instances:
    permission denied" (the full matrix's arm64 worker hit this). The probe also walks the tree."""
    wheelhouse = tmp_path / "wheelhouses" / "fixed-lock-amd64"
    wheelhouse.mkdir(parents=True)
    (wheelhouse / ".complete").touch()
    sock = tmp_path / "docker.sock"
    sock.touch()
    config = tmp_path / "agent-docker-config"
    (config / "buildx" / "instances").mkdir(parents=True)
    (config / "config.json").write_text("{}\n")
    (config / hidden).chmod(0)
    assert not os.access(config / hidden, os.R_OK), "this test needs a user that cannot read mode 0"
    try:
        done = agent.run("jenkins-images.sh", WHEELHOUSE_LOCK="fixed-lock", WHEELHOUSE_DIR=str(wheelhouse.parent),
                         DOCKER_SOCK=str(sock), L2_IMAGE_ROLES="controller", DOCKER_CONFIG=str(config))
    finally:
        (config / hidden).chmod(0o700)
    assert done.returncode == 0, done.stderr
    [call] = [c for c in agent.runs() if any("ralphd.testing.l2 images" in w for w in c)]
    assert f"{config}:/tmp/.docker" not in call, call
    assert "DOCKER_CONFIG=/tmp/.docker" not in call
    assert "not readable by the lane uid" in done.stderr, done.stderr
    agent.assert_no_trap_was_hit()


@pytest.mark.parametrize("registry", ["", "registry.invalid:5000"])
def test_the_image_step_publishes_both_architectures_exactly_when_a_registry_is_set(agent, tmp_path, registry):
    """With IMAGE_REGISTRY the image step asks ImageSet to publish every image for linux/amd64 and
    linux/arm64 (RALPHD_L2_PLATFORMS), so a cold shard agent of either architecture pulls it.
    Without one nothing is pushed and the publish platforms are not passed (ImageSet refuses them)."""
    wheelhouse = tmp_path / "wheelhouses" / "fixed-lock-amd64"
    wheelhouse.mkdir(parents=True)
    (wheelhouse / ".complete").touch()
    sock = tmp_path / "docker.sock"
    sock.touch()
    done = agent.run("jenkins-images.sh", WHEELHOUSE_LOCK="fixed-lock", WHEELHOUSE_DIR=str(wheelhouse.parent),
                     DOCKER_SOCK=str(sock), L2_IMAGE_ROLES="controller worker", IMAGE_REGISTRY=registry)
    assert done.returncode == 0, done.stderr
    [call] = [c for c in agent.runs() if any("ralphd.testing.l2 images" in w for w in c)]
    published = [w for w in call if w.startswith("RALPHD_L2_PLATFORMS=")]
    assert f"RALPHD_L2_REGISTRY={registry}" in call
    assert published == (["RALPHD_L2_PLATFORMS=linux/amd64,linux/arm64"] if registry else [])
    agent.assert_no_trap_was_hit()


def test_the_image_step_publishes_nothing_when_the_images_are_local(agent, tmp_path):
    """IMAGES_LOCAL (the arm64 worker) builds into this agent's daemon: a registry the stage inherited
    from Prepare, and the publish platforms with it, are dropped, so ImageSet never asks an arm64 node
    to serve linux/amd64."""
    wheelhouse = tmp_path / "wheelhouses" / "fixed-lock-amd64"
    wheelhouse.mkdir(parents=True)
    (wheelhouse / ".complete").touch()
    sock = tmp_path / "docker.sock"
    sock.touch()
    done = agent.run("jenkins-images.sh", WHEELHOUSE_LOCK="fixed-lock", WHEELHOUSE_DIR=str(wheelhouse.parent),
                     DOCKER_SOCK=str(sock), L2_IMAGE_ROLES="controller worker", IMAGE_REGISTRY="registry.invalid:5000",
                     IMAGE_PLATFORMS="linux/amd64,linux/arm64", IMAGES_LOCAL="1")
    assert done.returncode == 0, done.stderr
    [call] = [c for c in agent.runs() if any("ralphd.testing.l2 images" in w for w in c)]
    assert "RALPHD_L2_REGISTRY=" in call
    assert not [w for w in call if w.startswith("RALPHD_L2_PLATFORMS=")], call
    assert "--network" not in call
    agent.assert_no_trap_was_hit()


def test_the_arm64_image_step_needs_only_docker_and_uname(agent):
    done = agent.run("jenkins-arm64-image.sh", FAKE_MACHINE="aarch64")
    assert done.returncode == 0, done.stderr
    [build] = [c for c in agent.calls() if c[0] == "build"]
    assert "--platform" in build and build[build.index("--platform") + 1] == "linux/arm64"
    agent.assert_no_trap_was_hit()
    refused = agent.run("jenkins-arm64-image.sh", FAKE_MACHINE="x86_64")
    assert refused.returncode == 2 and "not arm64" in refused.stderr


# --- Prepare's dependency-cache decision reaches each build these scripts launch (docs/ci.md "The dependency cache")
CACHE_PIP = "http://cache.example.invalid/pypi/simple"
CACHE_NPM = "http://cache.example.invalid/npm/"
CHOICES = {"cache": {"CI_DEPS_PIP_INDEX_URL": CACHE_PIP, "CI_DEPS_NPM_REGISTRY": CACHE_NPM},
           "fallback": {"CI_DEPS_PIP_INDEX_URL": "", "CI_DEPS_NPM_REGISTRY": ""},
           "unset": {}}


def _no_health_check(agent: Agent, script: str) -> None:
    """The script reuses Prepare's decision: it never names the health setting nor runs the decision again."""
    text = "\n".join(line for line in (agent.workspace / "ci" / script).read_text().splitlines()
                     if not line.lstrip().startswith("#"))
    assert "DEPS_HEALTH_URL" not in text and "deps_cache" not in text and "deps-cache" not in text, script
    assert not any("deps_cache.py" in " ".join(c) for c in agent.calls()), script


@pytest.mark.parametrize("choice", sorted(CHOICES))
def test_the_arm64_image_build_takes_both_chosen_indexes_and_keeps_the_public_defaults_on_fallback(
        agent, tmp_path, choice):
    recipe = tmp_path / "recipe"
    done = agent.run("jenkins-arm64-image.sh", FAKE_MACHINE="aarch64", FAKE_DOCKER_STDIN=str(recipe),
                     **CHOICES[choice])
    assert done.returncode == 0, done.stderr
    [build] = [c for c in agent.calls() if c[0] == "build"]
    args = {build[i + 1] for i, a in enumerate(build) if a == "--build-arg"}
    if choice == "cache":
        assert args == {f"PIP_INDEX_URL={CACHE_PIP}", f"NPM_REGISTRY={CACHE_NPM}"}, build
    else:  # no argument: container/Dockerfile's own ARG defaults, the public indexes, are in effect
        assert args == set(), build
    text = recipe.read_text()
    assert text.startswith((agent.workspace / "container" / "Dockerfile").read_text())
    assert "ARG PIP_INDEX_URL=https://pypi.org/simple\n" in text
    assert "ARG NPM_REGISTRY=https://registry.npmjs.org\n" in text
    assert "--output" in build and build[build.index("--output") + 1] == "type=cacheonly", "nothing is published"
    _no_health_check(agent, "jenkins-arm64-image.sh")
    agent.assert_no_trap_was_hit()


def _container_env(call: list[str], agent_env: dict[str, str]) -> dict[str, str]:
    """The environment `docker run` gives the container from its -e options (a bare NAME takes the caller's value)."""
    env = {}
    for i, a in enumerate(call):
        if a == "-e":
            key, eq, val = call[i + 1].partition("=")
            if eq:
                env[key] = val
            elif key in agent_env:
                env[key] = agent_env[key]
    return env


@pytest.mark.parametrize("choice", sorted(CHOICES))
def test_a_docker_tier_lane_gets_the_chosen_pip_index_for_the_job_tail_build(agent, choice):
    """The lane hands Prepare's pip index to the tests as RALPHD_TEST_PIP_INDEX_URL (the job tail's build reads it,
    tests/docker_image_share.py); on the fallback it is empty and the tail's recipe default stays in effect."""
    extra = {"FAKE_DOCKER_NOEXEC": "1", "RALPHD_TEST_JOB_BASE": "registry.example.invalid/l2/job-base:t",
             **CHOICES[choice]}
    done = agent.run("jenkins-lane.sh", "docker-01", "7", "img:1", "-v", "/var/run/docker.sock:/var/run/docker.sock",
                     "--", "ci/jenkins-tier.sh", "shard", "docker-01", **extra)
    assert done.returncode == 0, done.stderr
    [call] = agent.runs()
    env = _container_env(call[:call.index("img:1")], agent.env(**extra))
    assert env["RALPHD_TEST_PIP_INDEX_URL"] == (CACHE_PIP if choice == "cache" else "")
    assert env["RALPHD_TEST_JOB_BASE"] == "registry.example.invalid/l2/job-base:t"
    assert not any(k.startswith("CI_DEPS_") for k in env), "ImageSet inside a lane sees no choice: it builds nothing"
    _no_health_check(agent, "jenkins-lane.sh")
    agent.assert_no_trap_was_hit()


@pytest.mark.parametrize("choice", sorted(CHOICES))
def test_the_image_step_hands_imageset_the_chosen_indexes(agent, tmp_path, choice):
    """The images job's step (ci/jenkins-images.sh, IMAGES_MODE=half for the bases) runs ImageSet with Prepare's
    two choices in its environment, which ImageSet gives each base build as --build-arg (test_ci_deps_cache.py)."""
    wheelhouse = tmp_path / "wheelhouses" / "fixed-lock-amd64"
    wheelhouse.mkdir(parents=True)
    (wheelhouse / ".complete").touch()
    sock = tmp_path / "docker.sock"
    sock.touch()
    extra = {"WHEELHOUSE_LOCK": "fixed-lock", "WHEELHOUSE_DIR": str(wheelhouse.parent), "DOCKER_SOCK": str(sock),
             "IMAGES_HEAVY": "1", "IMAGES_MODE": "half", "IMAGES_PLATFORM": "linux/amd64", **CHOICES[choice]}
    done = agent.run("jenkins-images.sh", **extra)
    assert done.returncode == 0, done.stderr
    [call] = [c for c in agent.runs() if any("ralphd.testing.l2 images" in w for w in c)]
    assert call[-3:] == ["--half", "linux/amd64", "--heavy"], call
    env = _container_env(call, agent.env(**extra))
    want = CHOICES["cache"] if choice == "cache" else {"CI_DEPS_PIP_INDEX_URL": "", "CI_DEPS_NPM_REGISTRY": ""}
    assert {k: env[k] for k in want} == want
    _no_health_check(agent, "jenkins-images.sh")
    agent.assert_no_trap_was_hit()
