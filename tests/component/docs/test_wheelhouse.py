"""ci/wheelhouse.py (PRD E.6): the dependency-lock hash is stable and moves with the lock, and a
venv made from a built wheelhouse installs with the index disabled. No network: the wheels are
written by hand and `pip wheel` runs against a local directory."""

from __future__ import annotations

import glob
import importlib.util
import os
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

    def __init__(self, root: Path, name: str, machine: str, *, cached: tuple[str, ...] = ()):
        self.machine = machine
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
        return subprocess.run([str(DELIVERY), *args], env=env, capture_output=True, text=True)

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


def test_an_agent_with_the_cache_needs_no_stash_and_a_missing_architecture_is_not_built(tmp_path):
    warm = Agent(tmp_path, "warm", "aarch64", cached=("arm64",))
    assert warm.out("locate") == str(warm.cache / f"{LOCK}-arm64")
    cold = Agent(tmp_path, "cold", "aarch64")
    done = cold.run("locate")
    assert done.returncode == 1 and done.stdout == ""
    assert not (cold.cache).exists(), "locate must not build or create the cache"
