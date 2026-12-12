"""With no rerun policy, no node is flaky in the Allure results or the step summary.

The node drives a child pytest (pytester) whose conftest reuses the REAL collection hook from
`tests/conftest.py`, with allure-pytest loaded and the rerun plugin off. A failing node, even
one that carried the retired `flaky_infra` marker, produces exactly one result, so nothing is
called flaky. What the child writes is read two ways:

* the step summary (`scripts/allure_summary.py`) over the results directory;
* the results themselves: one attempt per node and no `statusDetails.flaky`.

The `docker`-marked sibling (tests/e2e/test_no_rerun_allure_report_docker.py) adds the real
pinned report generator (`scripts/allure_report.sh`).
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

pytest_plugins = ["pytester"]
pytestmark = pytest.mark.gate  # the gate runs these nodes, as it ran them below e2e

REPO = Path(__file__).resolve().parent.parent.parent
SUMMARY = REPO / "scripts" / "allure_summary.py"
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


def _attempts(results: Path) -> dict[str, list[dict]]:
    by_name: dict[str, list[dict]] = {}
    for path in results.glob("*-result.json"):
        data = json.loads(path.read_text())
        by_name.setdefault(data["name"], []).append(data)
    for group in by_name.values():
        group.sort(key=lambda r: (r["stop"], r["start"]))
    return by_name


def _flag(result: dict) -> bool:
    return bool((result.get("statusDetails") or {}).get("flaky"))


def test_no_node_is_flaky_in_the_allure_results_or_the_step_summary(pytester):
    """One child session, read at named checkpoints (a failure names the checkpoint)."""
    results = _run_child(pytester)
    attempts = _attempts(results)

    # checkpoint: a failing node, even a retired-marker one, is one failed attempt, never flagged
    once = attempts["test_infra_fails_once"]
    assert [a["status"] for a in once] == ["failed"], "infra_fails_once: one failed attempt"
    assert [_flag(a) for a in once] == [False], "infra_fails_once: not flagged flaky"
    twice = attempts["test_infra_fails_twice"]
    assert [a["status"] for a in twice] == ["failed"], "infra_fails_twice: one failed attempt"
    assert not any(_flag(a) for a in twice), "infra_fails_twice: not flagged flaky"

    # checkpoint: ordinary passes and final failures are one unflagged attempt each
    for name in ("test_ordinary_pass", "test_ordinary_failure", "test_infra_passes_first_time"):
        assert len(attempts[name]) == 1, f"ordinary nodes: {name} ran once"
        assert not _flag(attempts[name][0]), f"ordinary nodes: {name} not flagged flaky"
    assert sorted(attempts) == [
        "test_infra_fails_once", "test_infra_fails_twice", "test_infra_passes_first_time",
        "test_ordinary_failure", "test_ordinary_pass"], "results: exactly the five planted nodes"

    # checkpoint: the step summary agrees with the results
    summary = subprocess.run([sys.executable, str(SUMMARY), str(results)],
                             capture_output=True, text=True, check=True).stdout
    # a module outside the layer directories reports as `other`: 5 tests; passed = ordinary,
    # first_time; failed = infra_once, infra_twice, ordinary_failure; flaky = 0, and no node is
    # listed with more than one attempt
    assert "| other | 2 | 3 | 0 | 0 |" in summary, f"summary row: {summary}"
    assert "flaky" not in summary.replace("| flaky |", ""), f"summary flaky: {summary}"
    assert "attempts" not in summary, f"summary attempts: {summary}"
    flaky_in_results = sorted(name for name, group in attempts.items()
                              if any(_flag(a) for a in group))
    assert flaky_in_results == [], "results: no node flagged flaky"
