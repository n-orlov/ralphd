"""The `docker` nodes of tests/test_allure_report_script.py that need a real docker (split off by the layer move, A.2)."""

from __future__ import annotations

import json

import os

import re

import subprocess

import tarfile

from pathlib import Path

import pytest
from tests.event_wait import scaled

REPO = Path(__file__).resolve().parent.parent.parent

SCRIPT = REPO / "scripts" / "allure_report.sh"

_NAMES = ("fixture_alpha_passes", "fixture_beta_fails")

def _fixture_results(root: Path) -> Path:
    results = root / "allure-results"
    results.mkdir()
    for i, (name, status) in enumerate(zip(_NAMES, ("passed", "failed"))):
        (results / f"{i}-result.json").write_text(json.dumps({
            "uuid": f"0000000{i}-0000-0000-0000-000000000000",
            "historyId": f"h{i}",
            "name": name,
            "fullName": f"fixture.{name}",
            "status": status,
            "stage": "finished",
            "start": 1000, "stop": 2000,
            "labels": [{"name": "parentSuite", "value": "fast"},
                       {"name": "suite", "value": "fixture_module"}],
        }))
    return results


def _run(args: list[str], env_extra: dict[str, str], timeout: int):
    env = {**os.environ, **env_extra}
    return subprocess.run([str(SCRIPT), *args], env=env, capture_output=True,
                          text=True, timeout=scaled(timeout))


@pytest.mark.docker
@pytest.mark.timeout(600)
def test_report_contains_the_fixture_tests(tmp_path):
    results = _fixture_results(tmp_path)
    report = tmp_path / "report"
    cache = {"ALLURE_TOOL_CACHE": str(tmp_path / "tool-cache")}
    proc = _run([str(results), str(report)], cache, timeout=580)
    assert proc.returncode == 0, proc.stderr
    assert (report / "index.html").is_file()
    published = "\n".join(p.read_text(errors="replace")
                          for p in report.rglob("*.json"))
    for name in _NAMES:
        assert name in published, f"{name} missing from the generated report"

    # the verified copy is reused: with both download URLs unreachable a second
    # run still succeeds out of the tool cache
    again = tmp_path / "report-again"
    offline = {**cache, "ALLURE_CLI_URL": "file:///nonexistent/allure.tgz",
               "ALLURE_JRE_URL": "file:///nonexistent/jre.tgz"}
    second = _run([str(results), str(again)], offline, timeout=120)
    assert second.returncode == 0, second.stderr
    assert "reusing verified" in second.stderr
    assert (again / "index.html").is_file()


