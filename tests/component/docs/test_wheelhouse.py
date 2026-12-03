"""ci/wheelhouse.py (PRD E.6): the dependency-lock hash is stable and moves with the lock, and a
venv made from a built wheelhouse installs with the index disabled. No network: the wheels are
written by hand and `pip wheel` runs against a local directory."""

from __future__ import annotations

import importlib.util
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
