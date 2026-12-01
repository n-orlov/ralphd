"""The wheel built from the tree carries both mocks and the scenario files they share.

The test builds a wheel (`python -m build --wheel --no-isolation`, offline: hatchling is in the
`dev` extra) and fails unless the wheel holds `ralphd.testing.mockagent`,
`ralphd.testing.mockmodel` and every shared scenario file, with each module the tree has. It
then unpacks the wheel, and runs both entry points from the unpacked copy alone (the tree is
not on `PYTHONPATH`) to show the shipped copy starts and finds the shipped scenarios.
"""

from __future__ import annotations

import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
TESTING = REPO / "src" / "ralphd" / "testing"
SHIPPED = (
    "ralphd/testing/mockagent/__main__.py",
    "ralphd/testing/mockmodel/__main__.py",
    "ralphd/testing/mockmodel/server.py",
    "ralphd/testing/mockagent/exechook/sitecustomize.py",
)


@pytest.fixture(scope="module")
def wheel(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("wheel")
    proc = subprocess.run(
        [sys.executable, "-m", "build", "--wheel", "--no-isolation", "--outdir", str(out), "."],
        cwd=REPO, capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0, proc.stdout[-1500:] + proc.stderr[-1500:]
    built = list(out.glob("*.whl"))
    assert len(built) == 1, built
    return built[0]


def _tree_files() -> set[str]:
    """Every .py and .yaml file under src/ralphd/testing, as wheel member names."""
    return {p.relative_to(REPO / "src").as_posix() for p in TESTING.rglob("*")
            if p.is_file() and p.suffix in (".py", ".yaml") and "__pycache__" not in p.parts}


def test_the_wheel_contains_both_mocks_and_the_shared_scenarios(wheel):
    with zipfile.ZipFile(wheel) as zf:
        names = set(zf.namelist())
    missing_packages = [pkg for pkg in ("mockagent", "mockmodel")
                        if f"ralphd/testing/{pkg}/__init__.py" not in names]
    assert not missing_packages, f"the wheel lacks ralphd.testing.{missing_packages}"
    scenarios = {p.name for p in (TESTING / "scenarios").glob("*.yaml")}
    assert len(scenarios) >= 9, scenarios                    # one per hat, at least
    shipped_scenarios = {n.rsplit("/", 1)[1] for n in names
                         if n.startswith("ralphd/testing/scenarios/") and n.endswith(".yaml")}
    assert shipped_scenarios == scenarios, (scenarios ^ shipped_scenarios)
    assert set(SHIPPED) <= names
    assert _tree_files() <= names, sorted(_tree_files() - names)


def test_the_unpacked_wheel_runs_both_mocks_without_the_tree(wheel, tmp_path):
    root = tmp_path / "site"
    with zipfile.ZipFile(wheel) as zf:
        zf.extractall(root)
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path),
           "PYTHONPATH": str(root)}
    # PyYAML is a dependency of the wheel; the interpreter's own site-packages supplies it
    probe = ("import ralphd, sys; print(ralphd.__file__)")
    where = subprocess.run([sys.executable, "-c", probe], env=env, cwd=tmp_path,
                           capture_output=True, text=True, timeout=30)
    assert where.stdout.strip().startswith(str(root)), where
    names = {}
    for mock in ("mockagent", "mockmodel"):
        listed = subprocess.run([sys.executable, "-m", f"ralphd.testing.{mock}", "list"],
                                env=env, cwd=tmp_path, capture_output=True, text=True,
                                timeout=30)
        assert listed.returncode == 0, listed.stderr
        names[mock] = listed.stdout.split()
        path = subprocess.run([sys.executable, "-m", f"ralphd.testing.{mock}", "path"],
                              env=env, cwd=tmp_path, capture_output=True, text=True,
                              timeout=30).stdout.strip()
        assert path == str(root / "ralphd" / "testing" / "scenarios")
    assert names["mockagent"] == names["mockmodel"] and "hat-router" in names["mockmodel"]
