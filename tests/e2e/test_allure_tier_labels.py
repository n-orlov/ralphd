"""v0.35 (#303): every Allure result carries its tier and its test module.

`tests/conftest.py` labels each result: the tier (`docker`, `browser` or `nightly` for a node of
one of those lanes, else the layer its directory names) is the Allure parent suite and the test
module is the suite. The nodes below run a child pytest (pytester) whose conftest reuses the REAL
collection hook from `tests/conftest.py`, with the allure-pytest plugin writing results to a
directory; the labels are read back out of those result files, one node per tier. A child
process, not an in-process run, so the child's listener cannot write into the results of a
parent run that itself uses `--alluredir`.
"""
from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest

pytest_plugins = ["pytester"]
pytestmark = pytest.mark.gate  # the gate runs these nodes, as it ran them below e2e

REPO = Path(__file__).resolve().parent.parent.parent

_BODY = "def test_node():\n    assert True\n"

# module file (relative path) -> (source, tier expected)
_CHILD_MODULES = {
    "tests/unit/test_unit_node.py": (_BODY, "unit"),
    "tests/component/engine/test_component_node.py": (_BODY, "component"),
    "tests/e2e/test_e2e_node.py": (_BODY, "e2e"),
    "tests/e2e/test_docker_flow.py": ("import pytest\n\n@pytest.mark.docker\n" + _BODY, "docker"),
    "tests/e2e/test_browser_flow.py": ("import pytest\n\n@pytest.mark.browser\n" + _BODY, "browser"),
    "tests/component/engine/test_nightly_node.py": ("import pytest\n\n@pytest.mark.nightly\n" + _BODY, "nightly"),
}


def _run_child(pytester) -> list[dict]:
    pytester.makeini(
        "[pytest]\nmarkers =\n    unit: layer\n    component: layer\n    e2e: layer\n"
        "    docker: lane\n    browser: lane\n    nightly: lane\n")
    pytester.makeconftest(
        "import sys\n"
        f"sys.path.insert(0, {str(REPO)!r})\n"
        "from tests.conftest import pytest_collection_modifyitems  # noqa: F401\n")
    for rel, (source, _tier) in _CHILD_MODULES.items():
        path = pytester.path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
    out = pytester.path / "allure-results"
    result = pytester.runpytest_subprocess(
        "-p", "no:cacheprovider", "-p", "no:xdist", "-q", "--alluredir", str(out), "tests")
    result.assert_outcomes(passed=len(_CHILD_MODULES))
    return [json.loads(p.read_text()) for p in sorted(out.glob("*-result.json"))]


def _label(result: dict, name: str) -> list[str]:
    return [lab["value"] for lab in result["labels"] if lab["name"] == name]


def test_each_tier_node_has_its_tier_as_parent_suite_and_its_module_as_suite(pytester):
    results = _run_child(pytester)
    by_module = {_label(r, "suite")[0]: r for r in results}
    assert sorted(by_module) == sorted(Path(rel).stem for rel in _CHILD_MODULES)
    for rel, (_source, tier) in _CHILD_MODULES.items():
        result = by_module[Path(rel).stem]
        assert _label(result, "parentSuite") == [tier], rel
        assert _label(result, "suite") == [Path(rel).stem], rel


def test_the_six_tiers_are_all_exercised():
    assert sorted(t for _s, t in _CHILD_MODULES.values()) == [
        "browser", "component", "docker", "e2e", "nightly", "unit"]


def test_the_dev_extra_lists_allure_pytest():
    cfg = tomllib.loads((REPO / "pyproject.toml").read_text())
    dev = cfg["project"]["optional-dependencies"]["dev"]
    assert any(d.startswith("allure-pytest") for d in dev)
