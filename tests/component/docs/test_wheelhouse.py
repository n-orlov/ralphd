"""ci/wheelhouse.py (PRD E.6): the dependency-lock hash is stable and moves with the lock, and a
venv made from a built wheelhouse installs with the index disabled. No network: the wheels are
written by hand and `pip wheel` runs against a local directory."""

from __future__ import annotations

import glob
import importlib.util
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location("wheelhouse", REPO / "ci" / "wheelhouse.py")
wheelhouse = importlib.util.module_from_spec(spec)
sys.modules["wheelhouse"] = wheelhouse
spec.loader.exec_module(wheelhouse)

PYPROJECT = """\
[project]
name = "demo"
version = "{version}"
dependencies = [{deps}]

[project.optional-dependencies]
dev = [{dev}]

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"
"""


def project(tmp_path: Path, name: str, *, version="1.0.0", deps='"requests>=2"',
            dev='"pytest>=8"') -> Path:
    root = tmp_path / name
    root.mkdir()
    (root / "pyproject.toml").write_text(PYPROJECT.format(version=version, deps=deps, dev=dev))
    return root


def make_wheel(into: Path, name: str, requires: tuple[str, ...] = ()) -> Path:
    """A minimal pure-python wheel written by hand: no build backend, no network."""
    into.mkdir(parents=True, exist_ok=True)
    dist = f"{name}-1.0.dist-info"
    meta = f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n"
    meta += "".join(f"Requires-Dist: {r}\n" for r in requires)
    files = {
        f"{name}/__init__.py": f"NAME = {name!r}\n",
        f"{dist}/METADATA": meta,
        f"{dist}/WHEEL": "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        f"{dist}/RECORD": "",
    }
    path = into / f"{name}-1.0-py3-none-any.whl"
    with zipfile.ZipFile(path, "w") as z:
        for member, text in files.items():
            z.writestr(member, text)
    return path


# --- the dependency-lock hash ------------------------------------------------------------------

def test_the_same_lock_gives_the_same_hash_in_any_directory(tmp_path):
    a, b = project(tmp_path, "a"), project(tmp_path, "b")
    assert wheelhouse.lock_hash(a) == wheelhouse.lock_hash(b)
    assert wheelhouse.lock_hash(a) == wheelhouse.lock_hash(a)


def test_the_order_and_spelling_of_the_lock_do_not_move_the_hash(tmp_path):
    a = project(tmp_path, "a", deps='"requests>=2", "pyyaml>=6"')
    b = project(tmp_path, "b", deps='"pyyaml>=6", "requests>=2", "requests>=2"')
    assert wheelhouse.lock_hash(a) == wheelhouse.lock_hash(b)


def test_a_version_bump_leaves_the_hash_alone(tmp_path):
    assert (wheelhouse.lock_hash(project(tmp_path, "a", version="1.0.0"))
            == wheelhouse.lock_hash(project(tmp_path, "b", version="2.5.1")))


@pytest.mark.parametrize("name,changes", [
    ("a dependency's bound", {"deps": '"requests>=3"'}),
    ("a new dependency", {"deps": '"requests>=2", "pyyaml>=6"'}),
    ("a dev requirement", {"dev": '"pytest>=9"'}),
])
def test_a_changed_lock_gives_a_new_hash(tmp_path, name, changes):
    base = wheelhouse.lock_hash(project(tmp_path, "base"))
    assert wheelhouse.lock_hash(project(tmp_path, "changed", **changes)) != base, name


def test_the_interpreter_and_the_architecture_are_part_of_the_directory_name(tmp_path):
    root = project(tmp_path, "a")
    assert wheelhouse.lock_hash(root, python="3.12") != wheelhouse.lock_hash(root, python="3.13")
    amd = wheelhouse.name(root, python="3.12", machine="x86_64")
    arm = wheelhouse.name(root, python="3.12", machine="aarch64")
    assert amd.endswith("-amd64") and arm.endswith("-arm64")
    assert amd.split("-")[0] == arm.split("-")[0]


def test_the_real_lock_holds_what_the_gate_installs():
    reqs = wheelhouse.requirements(REPO)
    for want in ("coverage>=7.4", "pytest-cov>=5", "ruff>=0.4", "pytest-xdist>=3.8",
                 "pytest-timeout>=2.3", "hatchling", "editables"):
        assert want in reqs, want


# --- a wheelhouse built once and installed with the index disabled ------------------------------

@pytest.fixture
def source(tmp_path):
    """A local directory of wheels standing in for the index at build time."""
    src = tmp_path / "source"
    make_wheel(src, "pkg_b")
    make_wheel(src, "pkg_a", requires=("pkg_b",))
    return src


def built(tmp_path: Path, source: Path) -> Path:
    return wheelhouse.build(tmp_path / "root", tmp_path / "wheelhouses", reqs=["pkg_a"],
                            pip_args=["--no-index", "--find-links", str(source)], target="t-amd64")


def test_a_built_wheelhouse_is_complete_and_holds_the_dependency_closure(tmp_path, source):
    wh = built(tmp_path, source)
    assert wheelhouse.is_complete(wh)
    assert sorted(p.name for p in wh.glob("*.whl")) == ["pkg_a-1.0-py3-none-any.whl",
                                                         "pkg_b-1.0-py3-none-any.whl"]


def _others_can_read(directory: Path) -> list[str]:
    """What under ``directory`` a user who is neither its owner nor in its group cannot read (or,
    for a directory, enter): the lane installs from a wheelhouse as uid 1000, which on an agent of
    another user is exactly that."""
    bad = []
    for path in [directory, *directory.rglob("*")]:
        want = 0o005 if path.is_dir() else 0o004
        if path.stat().st_mode & want != want:
            bad.append(f"{path.relative_to(directory)}: {oct(path.stat().st_mode & 0o777)}")
    return bad


def test_a_built_wheelhouse_is_readable_by_every_user(tmp_path, source):
    """Same delivery rule, a case the review finding did not list: on an agent whose user is not
    uid 1000 the lane container could not read the wheelhouse that agent built (mkdtemp's 0700)."""
    old = os.umask(0o077)
    try:
        wh = built(tmp_path, source)
    finally:
        os.umask(old)
    assert _others_can_read(wh) == []


def test_a_complete_wheelhouse_is_not_built_again(tmp_path, source, monkeypatch):
    wh = built(tmp_path, source)
    monkeypatch.setattr(wheelhouse, "_run", lambda *a, **k: pytest.fail("rebuilt"))
    assert built(tmp_path, source) == wh


def test_a_venv_installs_from_the_wheelhouse_with_the_index_disabled(tmp_path, source, monkeypatch):
    wh = built(tmp_path, source)
    # an index that cannot be reached: an install that asked it would fail, and so would one
    # that fell back to it for a package the wheelhouse lacks
    monkeypatch.setenv("PIP_INDEX_URL", "http://127.0.0.1:9/simple")
    monkeypatch.setenv("PIP_RETRIES", "0")
    monkeypatch.setenv("PIP_DEFAULT_TIMEOUT", "1")
    venv = tmp_path / "venv"
    wheelhouse.install(wh, venv, reqs=["pkg_a"], project=False)
    out = subprocess.run([str(venv / "bin" / "python"), "-c",
                          "import pkg_a, pkg_b; print(pkg_a.NAME, pkg_b.NAME)"],
                         capture_output=True, text=True, check=True)
    assert out.stdout.split() == ["pkg_a", "pkg_b"]


def test_a_requirement_the_wheelhouse_lacks_fails_instead_of_reaching_for_an_index(
        tmp_path, source, monkeypatch):
    wh = built(tmp_path, source)
    monkeypatch.setenv("PIP_INDEX_URL", "http://127.0.0.1:9/simple")
    monkeypatch.setenv("PIP_RETRIES", "0")
    monkeypatch.setenv("PIP_DEFAULT_TIMEOUT", "1")
    with pytest.raises(subprocess.CalledProcessError):
        wheelhouse.install(wh, tmp_path / "venv", reqs=["pkg_a", "pkg_missing"], project=False)


def test_an_incomplete_wheelhouse_is_refused(tmp_path):
    (tmp_path / "half").mkdir()
    with pytest.raises(SystemExit, match="not a complete wheelhouse"):
        wheelhouse.install(tmp_path / "half", tmp_path / "venv", reqs=[], project=False)


def test_only_keeps_the_named_requirements(tmp_path, source):
    wh = built(tmp_path, source)
    venv = tmp_path / "venv"
    wheelhouse.install(wh, venv, reqs=["pkg_a>=1", "pkg_b"], only=["pkg-b"], project=False)
    out = subprocess.run([str(venv / "bin" / "python"), "-c", "import pkg_b"],
                         capture_output=True, text=True)
    assert out.returncode == 0
    gone = subprocess.run([str(venv / "bin" / "python"), "-c", "import pkg_a"],
                          capture_output=True, text=True)
    assert gone.returncode != 0


# --- one wheelhouse per architecture, delivered to a cold agent of any prepared architecture ------

DELIVERY = REPO / "ci" / "jenkins-wheelhouse.sh"
LOCK = "example-lock"


class Agent:
    """One agent: its own wheelhouse cache directory and job workspace, and the machine
    architecture `uname -m` reports. It runs the real ci/jenkins-wheelhouse.sh, and stands in
    for Jenkins' stash and unstash by copying (dotfiles included, as Ant patterns do) the files the script's own `stash-includes`
    pattern names between workspaces."""

    def __init__(self, root: Path, name: str, machine: str, *, cached: tuple[str, ...] = (),
                 script: Path = DELIVERY):
        self.machine = machine
        self.script = script
        self.cache = root / f"{name}-cache"
        self.workspace = root / f"{name}-workspace"
        self.workspace.mkdir()
        self.bin = root / f"{name}-bin"
        self.bin.mkdir()
        uname = self.bin / "uname"
        uname.write_text(f'#!/bin/sh\necho "{machine}"\n')
        uname.chmod(0o755)
        for arch in cached:
            self.make(self.cache / f"{LOCK}-{arch}")

    @staticmethod
    def make(directory: Path) -> None:
        directory.mkdir(parents=True)
        (directory / ".complete").touch()
        (directory / "wheel.whl").write_text(directory.name)

    def run(self, *args: str) -> subprocess.CompletedProcess:
        env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}", WHEELHOUSE_LOCK=LOCK,
                   WHEELHOUSE_DIR=str(self.cache), WORKSPACE=str(self.workspace))
        return subprocess.run([str(self.script), *args], env=env, capture_output=True, text=True)

    def out(self, *args: str) -> str:
        done = self.run(*args)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    def stash(self) -> tuple[str, dict[str, bytes]]:
        pattern = self.out("stash-includes")
        files = {}
        for hit in glob.glob(str(self.workspace / pattern), recursive=True, include_hidden=True):
            path = Path(hit)
            if path.is_file():
                files[str(path.relative_to(self.workspace))] = path.read_bytes()
        return self.out("stash-name"), files

    def unstash(self, stashes: dict[str, dict[str, bytes]], name: str | None = None) -> None:
        for rel, data in stashes[name or self.out("stash-name")].items():
            target = self.workspace / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)


def prepare(agent: Agent, stashes: dict[str, dict[str, bytes]]) -> None:
    """What Prepare runs on a node: stage the cached wheelhouse and stash it by architecture."""
    agent.out("stage")
    name, files = agent.stash()
    stashes[name] = files


def test_each_architecture_gets_its_own_stash_name_and_pattern(tmp_path):
    amd, arm = Agent(tmp_path, "a", "x86_64"), Agent(tmp_path, "b", "aarch64")
    assert (amd.out("arch"), arm.out("arch")) == ("amd64", "arm64")
    assert (amd.out("stash-name"), arm.out("stash-name")) == ("wheelhouse-amd64", "wheelhouse-arm64")
    assert amd.out("stash-includes") != arm.out("stash-includes")
    assert amd.out("stash-includes").endswith("-amd64/**") and arm.out("stash-includes").endswith("-arm64/**")


def test_a_cold_agent_of_another_architecture_gets_its_own_wheelhouse_from_prepare(tmp_path):
    """The mixed-architecture cold-cache probe: Prepare runs on an amd64 node and, for the
    arm64 label, on an arm64 node. A shard on a cold arm64 agent, and one on a cold amd64
    agent, each locate nothing at their cache, unstash their architecture's stash and then
    locate a complete wheelhouse of their own architecture. Nothing is built there."""
    stashes: dict[str, dict[str, bytes]] = {}
    prepare(Agent(tmp_path, "prep-amd", "x86_64", cached=("amd64",)), stashes)
    prepare(Agent(tmp_path, "prep-arm", "aarch64", cached=("arm64",)), stashes)
    assert sorted(stashes) == ["wheelhouse-amd64", "wheelhouse-arm64"]
    for machine, arch in (("aarch64", "arm64"), ("x86_64", "amd64"), ("arm64", "arm64")):
        shard = Agent(tmp_path, f"cold-{machine}", machine)
        assert shard.run("locate").returncode == 1
        shard.unstash(stashes)
        located = shard.out("locate")
        assert located.endswith(f"{LOCK}-{arch}"), located
        assert (Path(located) / "wheel.whl").read_text() == f"{LOCK}-{arch}"
        assert shard.run("locate").returncode == 0


def test_the_other_architectures_stash_never_satisfies_a_cold_agent(tmp_path):
    """The finding's probe: staging on amd64 alone leaves an arm64 agent with nothing to locate,
    and the amd64 stash unstashed on it does not change that."""
    stashes: dict[str, dict[str, bytes]] = {}
    prepare(Agent(tmp_path, "prep", "x86_64", cached=("amd64", "arm64")), stashes)
    assert list(stashes) == ["wheelhouse-amd64"]
    assert all(f"{LOCK}-arm64" not in rel for rel in stashes["wheelhouse-amd64"])
    arm = Agent(tmp_path, "cold-arm", "aarch64")
    arm.unstash(stashes, "wheelhouse-amd64")
    assert arm.run("locate").returncode == 1


def test_staging_two_architectures_in_one_workspace_keeps_both(tmp_path):
    """One node that serves two labels of different architectures cannot exist, but a workspace
    that already holds another architecture's stash must keep it when this one is staged."""
    amd = Agent(tmp_path, "mixed", "x86_64", cached=("amd64",))
    amd.out("stage")
    other = amd.workspace / ".wheelhouse-stash" / f"{LOCK}-arm64"
    Agent.make(other)
    amd.out("stage")
    assert (other / ".complete").is_file()
    assert (amd.workspace / ".wheelhouse-stash" / f"{LOCK}-amd64" / ".complete").is_file()


def test_staging_from_an_unstashed_wheelhouse_keeps_it(tmp_path):
    """A node that unstashed its wheelhouse and stages again (Prepare on an agent that had only the
    stash) must not delete the one directory it would copy from."""
    stashes: dict[str, dict[str, bytes]] = {}
    prepare(Agent(tmp_path, "prep", "aarch64", cached=("arm64",)), stashes)
    cold = Agent(tmp_path, "cold", "aarch64")
    cold.unstash(stashes)
    cold.out("stage")
    assert cold.run("locate").returncode == 0


@pytest.mark.parametrize("where", ["cached", "unstashed"])
def test_locate_hands_out_a_wheelhouse_every_user_can_read(tmp_path, where):
    """Same delivery rule, a case the review finding did not list: a complete wheelhouse that an
    earlier build cached (or a stash unstashed) with modes only its owner can read is made readable
    by every user before locate prints it, so the lane's uid 1000 can install from it on an agent
    whose own user is someone else."""
    agent = Agent(tmp_path, "pool-arm64", "aarch64")
    directory = (agent.cache if where == "cached" else agent.workspace / ".wheelhouse-stash") / f"{LOCK}-arm64"
    Agent.make(directory)
    (directory / "sub").mkdir()
    (directory / "sub" / "x.whl").write_text("x")
    for path in [*directory.rglob("*"), directory]:
        path.chmod(0o700 if path.is_dir() else 0o600)
    assert _others_can_read(directory)
    assert agent.out("locate") == str(directory)
    assert _others_can_read(directory) == []


# --- the mode rule: 0o555 directories and 0o444 files in the wheelhouse tree, nothing above it ----

def _mode_gaps(directory: Path) -> list[str]:
    """What under ``directory`` lacks the delivered modes: 0o555 bits on it and its directories,
    0o444 bits on its files."""
    bad = []
    for path in [directory, *directory.rglob("*")]:
        want = 0o555 if path.is_dir() else 0o444
        if path.stat().st_mode & want != want:
            bad.append(f"{path.relative_to(directory)}: {oct(path.stat().st_mode & 0o777)}")
    return bad


def _modes(*paths: Path) -> dict[str, int]:
    return {str(p): p.stat().st_mode & 0o7777 for p in paths}


def _scratch_wheelhouse_module(tmp_path: Path, drop: str):
    """A copy of ci/wheelhouse.py with the one chmod step ``drop`` removed, loaded as a module."""
    text = (REPO / "ci" / "wheelhouse.py").read_text()
    assert drop in text, f"{drop!r} is not in ci/wheelhouse.py"
    path = tmp_path / "scratch" / "ci" / "wheelhouse.py"
    path.parent.mkdir(parents=True)
    path.write_text(text.replace(drop, "pass"))
    scratch = importlib.util.spec_from_file_location("wheelhouse_scratch", path)
    module = importlib.util.module_from_spec(scratch)
    scratch.loader.exec_module(module)
    return module


def _build_owner_only(module, tmp_path: Path, source: Path) -> tuple[Path, list[Path], dict[str, int]]:
    """Build with a 0o077 umask under a root with an owner-only sibling. Returns the wheelhouse,
    the paths that must keep their modes and those modes from before the build."""
    out_root = tmp_path / "wheelhouses"
    sibling = out_root / "other-lock-arm64"
    sibling.mkdir(parents=True)
    (sibling / "wheel.whl").write_text("x")
    (sibling / "wheel.whl").chmod(0o600)
    sibling.chmod(0o700)
    out_root.chmod(0o700)
    guarded = [sibling, sibling / "wheel.whl", out_root, out_root.parent]
    before = _modes(*guarded)
    old = os.umask(0o077)
    try:
        wh = module.build(tmp_path / "root", out_root, reqs=["pkg_a"],
                          pip_args=["--no-index", "--find-links", str(source)], target="t-amd64")
    finally:
        os.umask(old)
    return wh, guarded, before


def test_a_built_wheelhouse_has_555_directories_and_444_files_and_nothing_above_it_changes(
        tmp_path, source):
    wh, guarded, before = _build_owner_only(wheelhouse, tmp_path, source)
    assert _mode_gaps(wh) == []
    assert _modes(*guarded) == before


def test_the_build_mode_assertion_is_red_without_the_build_chmod_step(tmp_path, source):
    module = _scratch_wheelhouse_module(tmp_path, "readable(tmp)")
    wh, _, _ = _build_owner_only(module, tmp_path, source)
    assert _mode_gaps(wh), "dropping the chmod step left the build's modes unchanged: the test is blind"


@pytest.fixture(scope="module")
def locate_script_without_chmod(tmp_path_factory) -> Path:
    text = DELIVERY.read_text()
    marker = 'chmod -R a+rX "$dir"'
    assert marker in text, "ci/jenkins-wheelhouse.sh no longer has the locate chmod step"
    scratch = tmp_path_factory.mktemp("scratch") / "jenkins-wheelhouse.sh"
    scratch.write_text("".join(
        ("        :\n" if marker in line else line) for line in text.splitlines(keepends=True)))
    scratch.chmod(0o755)
    return scratch


def _locate_owner_only(agent: Agent, where: str) -> tuple[Path, list[Path], dict[str, int]]:
    """An owner-only wheelhouse (cached, or unstashed under the workspace) beside an owner-only
    sibling, then `locate`. Returns what locate printed, the paths that must keep their modes and
    their modes from before."""
    base = agent.cache if where == "cached" else agent.workspace / ".wheelhouse-stash"
    directory = base / f"{LOCK}-arm64"
    Agent.make(directory)
    (directory / "sub").mkdir()
    (directory / "sub" / "x.whl").write_text("x")
    sibling = base / "other-lock-arm64"
    Agent.make(sibling)
    for tree in (directory, sibling):
        for path in [*tree.rglob("*"), tree]:
            path.chmod(0o700 if path.is_dir() else 0o600)
    base.chmod(0o700)
    guarded = [sibling, sibling / ".complete", sibling / "wheel.whl", base, base.parent]
    before = _modes(*guarded)
    return Path(agent.out("locate")), guarded, before


@pytest.mark.parametrize("where", ["cached", "unstashed"])
def test_locate_gives_555_directories_and_444_files_and_changes_nothing_above_the_wheelhouse(
        tmp_path, where):
    agent = Agent(tmp_path, "pool-arm64", "aarch64")
    found, guarded, before = _locate_owner_only(agent, where)
    assert found.name == f"{LOCK}-arm64"
    assert _mode_gaps(found) == []
    assert _modes(*guarded) == before


@pytest.mark.parametrize("where", ["cached", "unstashed"])
def test_the_locate_mode_assertion_is_red_without_the_locate_chmod_step(
        tmp_path, where, locate_script_without_chmod):
    agent = Agent(tmp_path, "pool-arm64", "aarch64", script=locate_script_without_chmod)
    found, _, _ = _locate_owner_only(agent, where)
    assert _mode_gaps(found), "dropping the chmod step left locate's modes unchanged: the test is blind"


# --- a marker this user cannot read ------------------------------------------------------------

_DENY_MARKER = """\
import os, runpy, sys
real = os.stat
def stat(path, *args, **kwargs):
    if str(path).endswith("/.complete"):
        raise PermissionError(13, "Permission denied", str(path))
    return real(path, *args, **kwargs)
os.stat = stat
wheelhouse, venv, script = sys.argv[1:4]
sys.argv = ["ci/wheelhouse.py", "install", "--wheelhouse", wheelhouse, "--venv", venv, "--no-project"]
runpy.run_path(script, run_name="__main__")
"""


def test_an_unreadable_marker_exits_with_one_message_naming_the_marker_and_the_uid(tmp_path):
    """The lane that cannot read `.complete` (a wheelhouse written owner-only by an agent of another
    user) used to die in a traceback from is_complete(). The PermissionError is injected so the
    test means the same as root and as an ordinary user."""
    wh = tmp_path / "wh"
    wh.mkdir()
    (wh / ".complete").write_text("x\n")
    code = tmp_path / "deny.py"
    code.write_text(_DENY_MARKER)
    done = subprocess.run([sys.executable, str(code), str(wh), str(tmp_path / "venv"),
                           str(REPO / "ci" / "wheelhouse.py")], capture_output=True, text=True)
    assert done.returncode != 0
    output = done.stdout + done.stderr
    assert "Traceback" not in output
    assert "not a complete wheelhouse" not in output
    lines = [line for line in done.stderr.splitlines() if line.strip()]
    assert len(lines) == 1, done.stderr
    assert str(wh / ".complete") in lines[0]
    assert f"uid {os.getuid()}" in lines[0]
    assert not (tmp_path / "venv").exists()


def test_an_agent_with_the_cache_needs_no_stash_and_a_missing_architecture_is_not_built(tmp_path):
    warm = Agent(tmp_path, "warm", "aarch64", cached=("arm64",))
    assert warm.out("locate") == str(warm.cache / f"{LOCK}-arm64")
    cold = Agent(tmp_path, "cold", "aarch64")
    done = cold.run("locate")
    assert done.returncode == 1 and done.stdout == ""
    assert not (cold.cache).exists(), "locate must not build or create the cache"


# --- the Arm64 stage's worker on a cold arm64 agent: the wheelhouse Prepare delivered, never a build ---

WORKER = REPO / "ci" / "jenkins-arm64-worker.sh"
IMAGES = REPO / "ci" / "jenkins-images.sh"
STEP = REPO / "ci" / "jenkins-step.sh"
# The fake docker CLI: `wheelhouse.py build` (the one step of `jenkins-wheelhouse.sh build`, the
# index-backed build) exits 42, the image step prints the lane image, everything else succeeds.
# Every call is logged on one line. The lane is a recorder standing in for ci/jenkins-lane.sh.
FAKE_DOCKER = """#!/bin/sh
{ printf '%s' "$*" | tr '\\n' ' '; echo; } >> "$DOCKER_LOG"
case "$*" in
  *"wheelhouse.py build"*) exit 42 ;;
  *"ralphd.testing.l2 images"*) echo "lane-docker-tier=fake/docker-tier:1" ;;
esac
exit 0
"""
FAKE_LANE = """#!/bin/sh
printf 'WHEELHOUSE=%s\\n%s\\n' "$WHEELHOUSE" "$*" > "$LANE_LOG"
"""


def commit_workspace(agent: Agent) -> None:
    """Make the agent's workspace a git checkout of what it holds: the image step clones the commit
    under test for the container to build from (the lane uid cannot write the agent's workspace)."""
    git = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
           "HOME": str(agent.workspace.parent)}
    for argv in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "workspace"]):
        subprocess.run(["git", *argv], cwd=agent.workspace, env=git, check=True, capture_output=True)


def wheelhouse_path(agent: Agent, stashes: dict[str, dict[str, bytes]]) -> str | None:
    """The Jenkinsfile's wheelhousePath() on this agent: the located wheelhouse, else unstash this
    architecture's stash and locate again. None where that stash does not exist (the Jenkinsfile
    raises `error(...)` there), so nothing is ever built."""
    done = agent.run("locate")
    if done.returncode == 0:
        return done.stdout.strip()
    if agent.out("stash-name") not in stashes:
        return None
    agent.unstash(stashes)
    return agent.out("locate")


def run_worker(agent: Agent, wheelhouse: str | None) -> tuple[subprocess.CompletedProcess, list[str], str]:
    """The real ci/jenkins-arm64-worker.sh and ci/jenkins-images.sh, run from the agent's workspace
    with the stage's WHEELHOUSE: (the run, the docker calls, what the lane recorder saw)."""
    ci = agent.workspace / "ci"
    ci.mkdir(exist_ok=True)
    for real in (WORKER, IMAGES, DELIVERY, STEP):
        (ci / real.name).write_text(real.read_text())
        (ci / real.name).chmod(0o755)
    (ci / "jenkins-lane.sh").write_text(FAKE_LANE)
    (ci / "jenkins-lane.sh").chmod(0o755)
    docker = agent.bin / "docker"
    docker.write_text(FAKE_DOCKER)
    docker.chmod(0o755)
    commit_workspace(agent)
    sock = agent.workspace.parent / f"{agent.workspace.name}.sock"
    sock.touch()
    logs = agent.workspace.parent / f"{agent.workspace.name}-docker.log"
    lane = agent.workspace.parent / f"{agent.workspace.name}-lane.log"
    env = dict(os.environ, PATH=f"{agent.bin}:{os.environ['PATH']}", WHEELHOUSE_LOCK=LOCK,
               WHEELHOUSE_DIR=str(agent.cache), WORKSPACE=str(agent.workspace), PY_IMAGE="fake/py:1",
               DOCKER_SOCK=str(sock), DOCKER_LOG=str(logs), LANE_LOG=str(lane), HOME=str(agent.workspace.parent))
    env.pop("WHEELHOUSE", None)
    env.pop("GIT_COMMIT", None)  # a lane's own commit is not this scratch workspace's
    if wheelhouse is not None:
        env["WHEELHOUSE"] = wheelhouse
    done = subprocess.run([str(ci / WORKER.name)], cwd=agent.workspace, env=env, capture_output=True, text=True)
    calls = logs.read_text().splitlines() if logs.exists() else []
    return done, calls, lane.read_text() if lane.exists() else ""


def test_the_arm64_worker_on_a_cold_agent_runs_from_the_wheelhouse_prepare_stashed_for_it(tmp_path):
    """The review finding's own probe: Prepare stashed an arm64 wheelhouse (its arm64 label's node),
    the Arm64 stage's agent is cold, the shared lookup unstashes and locates it, and the worker runs
    the images and the lane from exactly that wheelhouse, never invoking the index-backed build."""
    stashes: dict[str, dict[str, bytes]] = {}
    prepare(Agent(tmp_path, "prep-amd", "x86_64", cached=("amd64",)), stashes)
    prepare(Agent(tmp_path, "prep-arm", "aarch64", cached=("arm64",)), stashes)
    cold = Agent(tmp_path, "cold-arm64-stage", "aarch64")
    located = wheelhouse_path(cold, stashes)
    assert located == str(cold.workspace / ".wheelhouse-stash" / f"{LOCK}-arm64")
    done, calls, lane = run_worker(cold, located)
    assert done.returncode == 0, done.stderr
    assert not any("wheelhouse.py build" in c for c in calls), calls
    images = [c for c in calls if "ralphd.testing.l2 images" in c]
    assert len(images) == 1 and f"-v {located}:{located}:ro" in images[0], calls
    assert lane.splitlines()[0] == f"WHEELHOUSE={located}"
    assert "arm64-worker 40 fake/docker-tier:1" in lane


def test_the_arm64_worker_on_a_warm_agent_uses_the_cached_wheelhouse_without_a_stash(tmp_path):
    """Same rule, a case the finding did not list: an agent that already holds the arm64 cache
    needs no stash at all, and still builds nothing."""
    warm = Agent(tmp_path, "warm-arm64-stage", "aarch64", cached=("arm64",))
    located = wheelhouse_path(warm, {})
    assert located == str(warm.cache / f"{LOCK}-arm64")
    done, calls, lane = run_worker(warm, located)
    assert done.returncode == 0, done.stderr
    assert not any("wheelhouse.py build" in c for c in calls), calls
    assert lane.splitlines()[0] == f"WHEELHOUSE={located}"


def test_the_arm64_worker_builds_only_the_images_its_test_runs(tmp_path):
    """The worker's image step asks ImageSet for the L2 stack's own roles (what the worker module's
    stack runs) and the docker-tier lane it runs in, nothing else: an export to a slow arm64 agent's
    daemon is the costly step, and the install variants and the browser lane are unused there."""
    from ralphd.testing.l2.images import STACK_ROLES

    warm = Agent(tmp_path, "warm-arm64-stage", "aarch64", cached=("arm64",))
    done, calls, _ = run_worker(warm, wheelhouse_path(warm, {}))
    assert done.returncode == 0, done.stderr
    images = [c for c in calls if "ralphd.testing.l2 images" in c]
    assert len(images) == 1, calls
    assert sorted(re.findall(r"--role (\S+)", images[0])) == sorted([*STACK_ROLES, "lane-docker-tier"])


def run_image_step(agent: Agent, roles: str | None) -> tuple[subprocess.CompletedProcess, list[str]]:
    """The real ci/jenkins-images.sh alone (Prepare's image step), with L2_IMAGE_ROLES unset or set."""
    ci = agent.workspace / "ci"
    ci.mkdir(exist_ok=True)
    for real in (IMAGES, DELIVERY, STEP):
        (ci / real.name).write_text(real.read_text())
        (ci / real.name).chmod(0o755)
    docker = agent.bin / "docker"
    docker.write_text(FAKE_DOCKER)
    docker.chmod(0o755)
    commit_workspace(agent)
    sock = agent.workspace.parent / f"{agent.workspace.name}.sock"
    sock.touch()
    logs = agent.workspace.parent / f"{agent.workspace.name}-docker.log"
    env = dict(os.environ, PATH=f"{agent.bin}:{os.environ['PATH']}", WHEELHOUSE_LOCK=LOCK,
               WHEELHOUSE_DIR=str(agent.cache), WORKSPACE=str(agent.workspace), PY_IMAGE="fake/py:1",
               DOCKER_SOCK=str(sock), DOCKER_LOG=str(logs), HOME=str(agent.workspace.parent))
    env.pop("L2_IMAGE_ROLES", None)
    env.pop("GIT_COMMIT", None)
    if roles is not None:
        env["L2_IMAGE_ROLES"] = roles
    done = subprocess.run([str(ci / IMAGES.name)], cwd=agent.workspace, env=env, capture_output=True, text=True)
    return done, logs.read_text().splitlines() if logs.exists() else []


@pytest.mark.parametrize("roles", [None, ""])
def test_prepares_image_step_builds_every_role_when_no_roles_are_named(tmp_path, roles):
    agent = Agent(tmp_path, "prep", "x86_64", cached=("amd64",))
    done, calls = run_image_step(agent, roles)
    assert done.returncode == 0, done.stderr
    images = [c for c in calls if "ralphd.testing.l2 images" in c]
    assert len(images) == 1 and "--role" not in images[0], calls


@pytest.mark.parametrize("roles", ["controller;touch${IFS}/tmp/x", "Worker", "git lane_docker"])
def test_the_image_step_refuses_a_role_list_that_is_not_role_names(tmp_path, roles):
    agent = Agent(tmp_path, "prep", "x86_64", cached=("amd64",))
    done, calls = run_image_step(agent, roles)
    assert done.returncode == 2
    assert "not a role name" in done.stderr
    assert not [c for c in calls if "ralphd.testing.l2 images" in c]


def test_an_arm64_stage_whose_architecture_prepare_skipped_fails_without_building(tmp_path):
    """Same rule, a case the finding did not list: Prepare made only the amd64 wheelhouse. The
    lookup finds nothing to unstash (the Jenkinsfile errors there), and the worker run without a
    wheelhouse fails before any docker call, so no index is reached either way."""
    stashes: dict[str, dict[str, bytes]] = {}
    prepare(Agent(tmp_path, "prep-amd", "x86_64", cached=("amd64",)), stashes)
    cold = Agent(tmp_path, "cold-arm64-stage", "aarch64")
    assert wheelhouse_path(cold, stashes) is None
    done, calls, lane = run_worker(cold, None)
    assert done.returncode != 0 and "WHEELHOUSE" in done.stderr
    assert calls == [] and lane == ""


@pytest.mark.parametrize("case", ["amd64-wheelhouse", "incomplete-arm64-wheelhouse", "another-lock"])
def test_the_arm64_worker_refuses_a_wheelhouse_that_is_not_this_locks_complete_arm64_one(tmp_path, case):
    """Same rule, more cases the finding did not list: handed the other architecture's
    wheelhouse, an arm64 one with no .complete marker, or another lock's, the worker fails before
    any docker call instead of installing from it or building a fresh one."""
    agent = Agent(tmp_path, "arm64-stage", "aarch64")
    directory = {"amd64-wheelhouse": agent.cache / f"{LOCK}-amd64",
                 "incomplete-arm64-wheelhouse": agent.cache / f"{LOCK}-arm64",
                 "another-lock": agent.cache / "other-lock-arm64"}[case]
    Agent.make(directory)
    if case == "incomplete-arm64-wheelhouse":
        (directory / ".complete").unlink()
    done, calls, lane = run_worker(agent, str(directory))
    assert done.returncode == 4, (done.returncode, done.stderr)
    assert calls == [] and lane == ""


# --- the image step's docker CLI on an agent whose own CLI cannot run in the python image ---------

# The fake docker CLI of an agent whose CLI is linked against another C library (a musl-based arm64
# host): the probe that runs the agent's CLI inside $PY_IMAGE fails, `create` prints a container id
# and `cp` writes what it copies out. Everything else behaves as FAKE_DOCKER does.
FOREIGN_CLI_DOCKER = """#!/bin/sh
{ printf '%s' "$*" | tr '\\n' ' '; echo; } >> "$DOCKER_LOG"
case "$*" in
  *"jenkins-step /usr/local/bin/docker --version"*) [ "$CLI_RUNS" = 1 ] && exit 0; exit 127 ;;
  create*) echo cid-static-cli ;;
  cp*) dst=$(eval "echo \\${$#}"); case "$dst" in *cli-plugins) mkdir -p "$dst" ;; *) : > "$dst" ;; esac ;;
  *"wheelhouse.py build"*) exit 42 ;;
  *"ralphd.testing.l2 images"*) echo "lane-docker-tier=fake/docker-tier:1" ;;
esac
exit 0
"""


def run_images(agent: Agent, cli_runs: bool) -> tuple[subprocess.CompletedProcess, list[str]]:
    """The real ci/jenkins-images.sh on an agent holding its arm64 wheelhouse in the cache, with the
    fake docker above: (the run, the docker calls)."""
    ci = agent.workspace / "ci"
    ci.mkdir(exist_ok=True)
    for real in (IMAGES, DELIVERY, STEP):
        (ci / real.name).write_text(real.read_text())
        (ci / real.name).chmod(0o755)
    docker = agent.bin / "docker"
    docker.write_text(FOREIGN_CLI_DOCKER)
    docker.chmod(0o755)
    commit_workspace(agent)
    sock = agent.workspace.parent / f"{agent.workspace.name}.sock"
    sock.touch()
    logs = agent.workspace.parent / f"{agent.workspace.name}-docker.log"
    env = dict(os.environ, PATH=f"{agent.bin}:{os.environ['PATH']}", WHEELHOUSE_LOCK=LOCK,
               WHEELHOUSE_DIR=str(agent.cache), WORKSPACE=str(agent.workspace), PY_IMAGE="fake/py:1",
               DOCKER_SOCK=str(sock), DOCKER_LOG=str(logs), CLI_RUNS="1" if cli_runs else "0",
               HOME=str(agent.workspace.parent))
    env.pop("DOCKER_CLI_IMAGE", None)
    env.pop("GIT_COMMIT", None)
    done = subprocess.run([str(ci / IMAGES.name)], cwd=agent.workspace, env=env, capture_output=True, text=True)
    return done, logs.read_text().splitlines() if logs.exists() else []


def test_the_image_step_gives_an_agent_whose_cli_cannot_run_in_the_python_image_the_static_cli(tmp_path):
    """Same delivery rule, a case the finding did not list: on a cold arm64 agent of another C
    library the image step (Prepare's, and the Arm64 worker's) must still run offline from the arm64
    wheelhouse. It copies the static CLI and plugins out of the pinned CLI image, mounts those over
    the container's docker, removes the copy container by its id, and never mounts the agent's CLI."""
    agent = Agent(tmp_path, "musl-arm64", "aarch64", cached=("arm64",))
    done, calls = run_images(agent, cli_runs=False)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "lane-docker-tier=fake/docker-tier:1"
    creates = [c for c in calls if c.startswith("create ")]
    assert len(creates) == 1 and "docker:29.5.3-cli@sha256:" in creates[0], calls
    assert "rm -f cid-static-cli" in calls, calls
    images = [c for c in calls if "ralphd.testing.l2 images" in c]
    assert len(images) == 1, calls
    assert "/cli/docker:/usr/local/bin/docker:ro" in images[0], images[0]
    assert "/cli/cli-plugins:/usr/local/libexec/docker/cli-plugins:ro" in images[0], images[0]
    host_cli = subprocess.run(["sh", "-c", "command -v docker"], capture_output=True, text=True,
                              env=dict(os.environ, PATH=f"{agent.bin}:{os.environ['PATH']}")).stdout.strip()
    assert f"{host_cli}:/usr/local/bin/docker" not in images[0]
    wheelhouse = str(agent.cache / f"{LOCK}-arm64")
    assert f"-v {wheelhouse}:{wheelhouse}:ro" in images[0]
    assert not any("wheelhouse.py build" in c for c in calls), calls


def test_the_image_step_keeps_the_agents_own_cli_when_it_runs_in_the_python_image(tmp_path):
    """The other side of the same rule: an agent whose CLI runs in $PY_IMAGE (today's amd64
    agents) mounts its own CLI, pulls no CLI image and creates no container."""
    agent = Agent(tmp_path, "glibc-amd64", "x86_64", cached=("amd64",))
    done, calls = run_images(agent, cli_runs=True)
    assert done.returncode == 0, done.stderr
    assert not any(c.startswith(("create ", "cp ")) for c in calls), calls
    images = [c for c in calls if "ralphd.testing.l2 images" in c]
    assert len(images) == 1 and f"{agent.bin / 'docker'}:/usr/local/bin/docker:ro" in images[0], calls
    assert "/cli/docker:" not in images[0]


# --- concurrent builds publish one wheelhouse name at once (docs/ci.md "Concurrent builds") ---------

def _finished(root: Path, tag: str, files: int = 40) -> Path:
    """A finished wheelhouse as one build's scratch directory holds it: named <lock>-<arch>."""
    directory = root / tag / f"{LOCK}-amd64"
    directory.mkdir(parents=True)
    for i in range(files):
        (directory / f"pkg_{i}-1.0-py3-none-any.whl").write_text(f"{i}\n" * 2000)
    (directory / ".complete").touch()
    return directory


def test_builds_publishing_the_same_wheelhouse_at_once_leave_one_complete_copy_and_no_debris(tmp_path):
    agent = Agent(tmp_path, "a", "x86_64")
    sources = [_finished(tmp_path, f"build-{i}") for i in range(6)]
    env = dict(os.environ, PATH=f"{agent.bin}:{os.environ['PATH']}", WHEELHOUSE_LOCK=LOCK,
               WHEELHOUSE_DIR=str(agent.cache), WORKSPACE=str(agent.workspace))
    procs = [subprocess.Popen([str(DELIVERY), "publish", str(s)], env=env, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) for s in sources]
    results = [p.communicate(timeout=120) + (p.returncode,) for p in procs]
    assert all(rc == 0 for _, _, rc in results), results
    final = agent.cache / f"{LOCK}-amd64"
    assert {out.strip() for out, _, _ in results} == {str(final)}
    assert sorted(p.name for p in agent.cache.iterdir()) == [final.name], "temp copy left behind"
    assert sorted(p.name for p in final.iterdir()) == sorted(p.name for p in sources[0].iterdir())
    assert all((final / p.name).read_text() == p.read_text() for p in sources[0].iterdir())


def test_publishing_never_removes_or_replaces_a_complete_wheelhouse(tmp_path):
    """A neighbour build may be installing from it: the late publisher discards its own copy."""
    agent = Agent(tmp_path, "a", "x86_64", cached=("amd64",))
    final = agent.cache / f"{LOCK}-amd64"
    marker = final / "wheel.whl"
    inode = marker.stat().st_ino
    assert agent.out("publish", str(_finished(tmp_path, "late"))) == str(final)
    assert marker.stat().st_ino == inode and marker.read_text() == final.name
    assert not (final / "pkg_0-1.0-py3-none-any.whl").exists()
    assert sorted(p.name for p in agent.cache.iterdir()) == [final.name]


def test_an_incomplete_leftover_is_replaced_by_the_published_copy(tmp_path):
    agent = Agent(tmp_path, "a", "x86_64")
    leftover = agent.cache / f"{LOCK}-amd64"
    leftover.mkdir(parents=True)
    (leftover / "half.whl").write_text("x")
    agent.out("publish", str(_finished(tmp_path, "b")))
    assert (leftover / ".complete").exists() and not (leftover / "half.whl").exists()
    assert sorted(p.name for p in agent.cache.iterdir()) == [leftover.name]


def test_build_publishes_through_the_atomic_rename_and_never_removes_the_final_directory():
    text = DELIVERY.read_text()
    build = text[text.index("\n  build)"):text.index("\n  publish)")]
    assert 'publish "$work/$name"' in build
    assert 'rm -rf "$base/$name"' not in text, "a complete wheelhouse must never be removed"
    assert '.$name.new"' not in text, "a temp path shared by every build races"
