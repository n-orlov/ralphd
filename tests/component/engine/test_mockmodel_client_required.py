"""The engine-client Responses proof cannot turn into a silent skip in the lane that carries it.

``test_mockmodel_shapes.py::test_the_responses_shape_is_served_to_the_codex_wrapper`` drives the
real ``codex`` CLI. Where the executable is absent it skips (the shard images have none), but in
the lane whose image carries it by design (``RALPHD_REQUIRE_CODEX``) a missing executable is a
failure, and ``ci/junit_require.py`` refuses a skipped node. These nodes check that rule on the
real node function, on the lane script, and on the image recipe.
"""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from tests import mockmodel_clients as mc
from tests.component.engine import test_mockmodel_shapes as shapes

REPO = Path(__file__).resolve().parents[3]
NODE = shapes.test_the_responses_shape_is_served_to_the_codex_wrapper
MODULE = "tests/component/engine/test_mockmodel_shapes.py"
# What the process started with, read at collection (before the hermetic fixture runs).
START_VALUE = os.environ.get(mc.REQUIRE_CODEX_ENV)


def _no_codex(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))


@pytest.mark.parametrize("value", ["1", "true", "yes", "TRUE", " 1 "])
def test_a_lane_that_requires_codex_fails_the_node_when_the_executable_is_missing(
        monkeypatch, tmp_path, value):
    _no_codex(monkeypatch, tmp_path)
    monkeypatch.setenv(mc.REQUIRE_CODEX_ENV, value)
    assert mc.codex_cli() is None
    with pytest.raises(pytest.fail.Exception, match="RALPHD_REQUIRE_CODEX"):
        NODE(None, tmp_path)


@pytest.mark.parametrize("value", [None, "", "0", "false", "no"])
def test_a_lane_that_does_not_require_codex_still_skips_the_node(monkeypatch, tmp_path, value):
    _no_codex(monkeypatch, tmp_path)
    monkeypatch.setattr(mc, "LANE_REQUIRES_CODEX", None)   # the lane declared nothing at start-up
    if value is None:
        monkeypatch.delenv(mc.REQUIRE_CODEX_ENV, raising=False)
    else:
        monkeypatch.setenv(mc.REQUIRE_CODEX_ENV, value)
    with pytest.raises(pytest.skip.Exception):
        NODE(None, tmp_path)


def _helper_started_with(monkeypatch, value):
    """A fresh copy of tests/mockmodel_clients.py imported in a process that started with
    ``value``, then the name dropped from os.environ the way the hermetic fixture drops it."""
    if value is None:
        monkeypatch.delenv(mc.REQUIRE_CODEX_ENV, raising=False)
    else:
        monkeypatch.setenv(mc.REQUIRE_CODEX_ENV, value)
    spec = importlib.util.spec_from_file_location("mockmodel_clients_fresh", mc.__file__)
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    monkeypatch.delenv(mc.REQUIRE_CODEX_ENV, raising=False)
    return fresh


@pytest.mark.parametrize("value", ["1", "yes", " TRUE "])
def test_a_lane_that_started_with_codex_required_fails_the_node_after_the_hermetic_fixture_hid_it(
        monkeypatch, tmp_path, value):
    fresh = _helper_started_with(monkeypatch, value)
    _no_codex(monkeypatch, tmp_path)
    assert mc.REQUIRE_CODEX_ENV not in os.environ
    assert fresh.codex_required() and fresh.missing_codex_outcome() == "fail"
    monkeypatch.setattr(shapes, "mc", fresh)
    with pytest.raises(pytest.fail.Exception, match="RALPHD_REQUIRE_CODEX"):
        NODE(None, tmp_path)


@pytest.mark.parametrize("value", [None, "", "0", "false", "no"])
def test_a_lane_that_started_without_codex_required_still_skips_the_node(monkeypatch, tmp_path, value):
    fresh = _helper_started_with(monkeypatch, value)
    _no_codex(monkeypatch, tmp_path)
    assert not fresh.codex_required() and fresh.missing_codex_outcome() == "skip"
    monkeypatch.setattr(shapes, "mc", fresh)
    with pytest.raises(pytest.skip.Exception):
        NODE(None, tmp_path)


@pytest.mark.parametrize("start,live,outcome", [("1", "0", "skip"), ("1", "", "skip"),
                                                (None, "1", "fail"), ("no", "yes", "fail")])
def test_a_value_the_test_sets_itself_outranks_the_one_the_lane_started_with(
        monkeypatch, start, live, outcome):
    fresh = _helper_started_with(monkeypatch, start)
    monkeypatch.setenv(mc.REQUIRE_CODEX_ENV, live)
    assert fresh.missing_codex_outcome() == outcome


def test_a_reload_keeps_the_value_the_process_started_with(monkeypatch):
    fresh = _helper_started_with(monkeypatch, "1")
    spec = importlib.util.spec_from_file_location("mockmodel_clients_fresh", mc.__file__)
    spec.loader.exec_module(fresh)   # re-executes the module body in place, as importlib.reload does
    assert fresh.LANE_REQUIRES_CODEX == "1" and fresh.codex_required()


def test_this_process_s_start_up_value_reaches_the_helper_through_the_real_hermetic_fixture():
    # The root conftest imports the helper before any fixture runs, so the value this pytest
    # process started with is the helper's, even though the live fixture hides the name here.
    assert mc.REQUIRE_CODEX_ENV not in os.environ
    assert mc.LANE_REQUIRES_CODEX == START_VALUE
    conftest = (REPO / "tests" / "conftest.py").read_text()
    assert re.search(r"^from tests import mockmodel_clients\b", conftest, re.M)


def test_the_browser_gate_lane_runs_the_client_module_with_codex_required_and_checks_the_report():
    script = (REPO / "ci" / "jenkins-tier.sh").read_text()
    arm = script.split("  browser-gate)")[1].split("\n  e2e-full)")[0]
    assert f"proof={MODULE}" in arm
    run = re.search(r"^\s*(RALPHD_REQUIRE_CODEX=1 )?scripts/run_bounded\.sh \d+ \"responses client proof\""
                    r" -- .*pytest -q \"\$proof\".*--junitxml=junit-client-proof\.xml", arm, re.M)
    assert run and run.group(1), "the proof run must set RALPHD_REQUIRE_CODEX=1"
    assert 'ci/junit_require.py junit-client-proof.xml "$proof" || status=1' in arm
    assert "command -v codex" in arm


def test_the_lane_image_installs_codex_at_the_version_the_product_image_ships():
    lane = (REPO / "ci" / "browser" / "Dockerfile").read_text()
    product = (REPO / "container" / "Dockerfile").read_text()
    pin = re.search(r"^ARG CODEX_VERSION=(\S+)$", product, re.M).group(1)
    assert re.search(rf"^ARG CODEX_VERSION={re.escape(pin)}$", lane, re.M)
    assert '"@openai/codex@${CODEX_VERSION}"' in lane
    assert "codex --version" in lane.split("Fail the BUILD")[1]


def _junit(path: Path, outcome: str | None) -> Path:
    case = ET.Element("testcase", classname="tests.component.engine.test_mockmodel_shapes",
                      name="test_x")
    names = re.findall(r"^def (test_\w+)", (REPO / MODULE).read_text(), re.M)
    suite = ET.Element("testsuite")
    for name in names:
        c = ET.SubElement(suite, "testcase", classname=case.get("classname"), name=name)
        if name == shapes.test_the_responses_shape_is_served_to_the_codex_wrapper.__name__ and outcome:
            ET.SubElement(c, outcome)
    ET.ElementTree(suite).write(path)
    return path


@pytest.mark.parametrize("outcome,passes", [(None, True), ("skipped", False), ("failure", False)])
def test_junit_require_accepts_the_client_node_only_when_it_passed(tmp_path, outcome, passes):
    junit = _junit(tmp_path / "junit.xml", outcome)
    proc = subprocess.run([sys.executable, str(REPO / "ci" / "junit_require.py"), str(junit), MODULE],
                          capture_output=True, text=True, cwd=REPO)
    assert (proc.returncode == 0) is passes, proc.stdout + proc.stderr
    if not passes:
        assert "test_the_responses_shape_is_served_to_the_codex_wrapper" in proc.stdout + proc.stderr
