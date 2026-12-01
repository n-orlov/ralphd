"""The layout guard (PRD A.1): every test module lives under exactly one of
tests/unit/, tests/component/<area>/ or tests/e2e/, and a layer marker never
contradicts its directory.

The guard's own scan of tests/ defines the module set and nothing is exempt: there is no
flat-module allowlist and no tests/flows/ directory any more. The guard is proven on
planted trees (a stray module, an unknown area, a contradicting marker) and the layers'
directory-derived markers are proven through a child pytest that reuses the REAL
collection hook from tests/conftest.py.
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest

from tests import tier_layers
from tests.tier_layers import AREAS, LAYER_MARKERS, layout_problems

pytest_plugins = ["pytester"]

REPO = Path(__file__).resolve().parents[3]



def _plant(root: Path, files: dict[str, str]) -> Path:
    for rel, source in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    return root


# --- the real tree ---------------------------------------------------------

def test_the_repository_tree_obeys_the_layout_rule():
    assert layout_problems(REPO) == []


def test_no_flat_module_is_exempt_and_the_flows_directory_is_gone():
    assert not (REPO / "tests" / "flows").exists()
    assert not (REPO / tier_layers.DATA_DIR / "flat-modules-allowlist.txt").exists()
    assert not hasattr(tier_layers, "flat_allowlist")
    assert [m for m in tier_layers.list_test_modules(REPO) if tier_layers.layer_of(m) is None] == []


def test_the_layer_directories_exist():
    for rel in ("tests/unit", "tests/e2e", *(f"tests/component/{a}" for a in AREAS)):
        assert (REPO / rel).is_dir(), f"{rel}/ is missing"
    assert len(AREAS) == 9
    assert sorted(AREAS) == sorted(
        ["engine", "judges", "spend", "cli", "hub", "container", "distributed", "docs", "install"])


def test_the_three_layer_markers_are_registered():
    cfg = tomllib.loads((REPO / "pyproject.toml").read_text())
    registered = {m.split(":", 1)[0].strip() for m in cfg["tool"]["pytest"]["ini_options"]["markers"]}
    assert set(LAYER_MARKERS) <= registered


def test_this_module_is_a_component_test_by_directory_alone(request):
    assert request.node.get_closest_marker("component") is not None
    assert request.node.get_closest_marker("unit") is None
    assert request.node.get_closest_marker("e2e") is None


# --- planted trees ---------------------------------------------------------

def test_a_stray_module_in_a_temp_tree_is_named_by_the_guard(tmp_path):
    """The planted stray modules sit flat and under a tests/flows/ directory: the guard's
    scan finds both and no allowlist exempts either."""
    _plant(tmp_path, {
        "tests/test_stray.py": "def test_x(): pass\n",
        "tests/flows/test_stray_flow.py": "def test_y(): pass\n",
        "tests/component/engine/test_fine.py": "def test_z(): pass\n",
        "tests/unit/test_fine.py": "def test_z(): pass\n",
        "tests/e2e/test_fine.py": "def test_z(): pass\n",
    })
    problems = layout_problems(tmp_path)
    assert [p.split(":")[0] for p in problems] == [
        "tests/flows/test_stray_flow.py", "tests/test_stray.py"]
    assert all("outside tests/unit/, tests/component/<area>/ and tests/e2e/" in p for p in problems)


def test_a_component_module_outside_the_nine_areas_is_named(tmp_path):
    _plant(tmp_path, {
        "tests/component/bogus/test_a.py": "def test_x(): pass\n",
        "tests/component/test_b.py": "def test_x(): pass\n",
    })
    problems = layout_problems(tmp_path)
    names = sorted(p.split(":")[0] for p in problems)
    assert names == ["tests/component/bogus/test_a.py", "tests/component/test_b.py"]


@pytest.mark.parametrize("directory, wrong", [
    ("tests/unit", "e2e"), ("tests/unit", "component"),
    ("tests/component/spend", "unit"), ("tests/e2e", "component"),
])
def test_a_layer_marker_that_contradicts_its_directory_is_named(tmp_path, directory, wrong):
    sources = {
        "decorator": f"import pytest\n\n@pytest.mark.{wrong}\ndef test_x(): pass\n",
        "pytestmark": f"import pytest\n\npytestmark = pytest.mark.{wrong}\n\ndef test_x(): pass\n",
        "parametrize": (
            "import pytest\n\n@pytest.mark.parametrize('v', "
            f"[pytest.param(1, marks=pytest.mark.{wrong})])\ndef test_x(v): pass\n"),
    }
    for style, source in sources.items():
        root = tmp_path / style
        _plant(root, {f"{directory}/test_marked.py": source})
        problems = layout_problems(root)
        assert len(problems) == 1, (style, problems)
        assert problems[0].startswith(f"{directory}/test_marked.py:")
        assert f"applies the {wrong} marker" in problems[0]


def test_a_layer_marker_that_agrees_with_its_directory_passes(tmp_path):
    _plant(tmp_path, {"tests/e2e/test_ok.py": "import pytest\n\n@pytest.mark.e2e\ndef test_x(): pass\n"})
    assert layout_problems(tmp_path) == []


# --- markers from the directory alone -------------------------------------

def test_collection_applies_the_layer_marker_from_the_directory_alone(pytester):
    pytester.makeini(
        "[pytest]\nmarkers =\n    unit: layer\n    component: layer\n    e2e: layer\n"
        "    smoke: tier\n    fast: tier\n    docker: tier\n    browser: tier\n"
        "    flaky_infra: host-only flake\n")
    pytester.makeconftest(
        "import sys\n"
        f"sys.path.insert(0, {str(REPO)!r})\n"
        "from tests.conftest import pytest_collection_modifyitems  # noqa: F401\n")
    body = "def test_node():\n    assert True\n"
    for rel in ("tests/unit/test_u.py", "tests/component/engine/test_c.py",
                "tests/component/hub/test_h.py", "tests/e2e/test_e.py", "tests/test_flat.py"):
        _plant(pytester.path, {rel: body})
    base = ["-p", "no:cacheprovider", "-p", "no:xdist"]

    def run(expr: str) -> int:
        result = pytester.runpytest_inprocess(*base, "-m", expr, "tests")
        outcomes = result.parseoutcomes()
        return outcomes.get("passed", 0)

    assert run("unit") == 1
    assert run("component") == 2
    assert run("e2e") == 1
    assert run("not unit and not component and not e2e") == 1
    assert run("unit or component or e2e") == 4
