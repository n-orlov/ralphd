"""The `docker` node of the no-rerun Allure pair: the real pinned report generator calls no node flaky."""

from __future__ import annotations

import json

import os

import subprocess

import sys

from pathlib import Path

import pytest
from tests.event_wait import scaled

pytest_plugins = ["pytester"]

REPO = Path(__file__).resolve().parent.parent.parent

REPORT = REPO / "scripts" / "allure_report.sh"

_MODULE = '''
import pytest
from pathlib import Path


def _attempt(name):
    marker = Path(name + ".attempts")
    n = int(marker.read_text()) if marker.exists() else 0
    marker.write_text(str(n + 1))
    return n


@pytest.mark.flaky_infra
def test_infra_fails_once():
    assert _attempt("infra_once") >= 1


@pytest.mark.flaky_infra
def test_infra_fails_twice():
    assert _attempt("infra_twice") >= 2


def test_ordinary_pass():
    assert True


def test_ordinary_failure():
    assert False


@pytest.mark.flaky_infra
def test_infra_passes_first_time():
    assert True
'''

def _run_child(pytester, module: str = _MODULE) -> Path:
    pytester.makeini("[pytest]\nmarkers =\n    docker: lane\n    browser: lane\n    nightly: lane\n")
    pytester.makeconftest(
        "import sys\n"
        f"sys.path.insert(0, {str(REPO)!r})\n"
        "from tests.conftest import pytest_collection_modifyitems  # noqa: F401\n")
    pytester.makepyfile(test_child=module)
    results = pytester.path / "results"
    pytester.runpytest_subprocess(f"--alluredir={results}", "-p", "no:cacheprovider",
                                  "-p", "no:xdist", "-p", "no:rerunfailures",
                                  "-W", "ignore::pytest.PytestUnknownMarkWarning", "-q", "-rR")
    return results


@pytest.mark.docker
@pytest.mark.timeout(600)
def test_the_pinned_report_generator_calls_no_node_flaky(pytester, tmp_path):
    results = _run_child(pytester)
    report = tmp_path / "report"
    env = {**os.environ, "ALLURE_TOOL_CACHE": str(tmp_path / "tool-cache")}
    proc = subprocess.run([str(REPORT), str(results), str(report)], env=env,
                          capture_output=True, text=True, timeout=scaled(580))
    assert proc.returncode == 0, proc.stderr
    cases = {}
    for path in (report / "data" / "test-cases").glob("*.json"):
        case = json.loads(path.read_text())
        assert case["name"] not in cases, f"two cases for {case['name']}: a node ran twice"
        cases[case["name"]] = case
    assert sorted(cases) == [
        "test_infra_fails_once", "test_infra_fails_twice", "test_infra_passes_first_time",
        "test_ordinary_failure", "test_ordinary_pass"]
    for name, case in cases.items():
        assert case["flaky"] is False, name
        assert not case.get("retriesCount"), name
    for name in ("test_infra_fails_once", "test_infra_fails_twice", "test_ordinary_failure"):
        assert cases[name]["status"] == "failed", name
    for name in ("test_ordinary_pass", "test_infra_passes_first_time"):
        assert cases[name]["status"] == "passed", name
