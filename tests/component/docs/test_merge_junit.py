"""ci/merge_junit.py: the controller's merge of the shards' JUnit XML into the one file the build
archives. Every testsuite of every shard survives, the totals are sums, and an input that does not
parse fails the merge instead of being dropped."""

from __future__ import annotations

import importlib.util
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location("merge_junit", REPO / "ci" / "merge_junit.py")
merge_junit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(merge_junit)


def _shard(path: Path, name: str, tests: int, failures: int = 0, time: float = 1.0) -> Path:
    cases = "".join(f'<testcase classname="tests.unit.{name}" name="t{i}" time="0.1"/>'
                    for i in range(tests))
    path.write_text(f'<?xml version="1.0"?><testsuites><testsuite name="pytest" tests="{tests}" '
                    f'failures="{failures}" errors="0" skipped="0" time="{time}">{cases}'
                    "</testsuite></testsuites>")
    return path


def test_the_merge_keeps_every_shards_testsuite_and_adds_up_the_totals(tmp_path):
    a = _shard(tmp_path / "junit-unit-01.xml", "test_a", 3, failures=1, time=2.0)
    b = _shard(tmp_path / "junit-component-01.xml", "test_b", 4, time=3.5)
    out = tmp_path / "merged.xml"
    assert merge_junit.main(["merge_junit.py", str(out), str(a), str(b)]) == 0
    root = ET.parse(out).getroot()
    assert root.tag == "testsuites"
    assert (root.get("tests"), root.get("failures"), root.get("time")) == ("7", "1", "5.500")
    assert len(list(root.iter("testsuite"))) == 2
    assert len(list(root.iter("testcase"))) == 7


def test_a_bare_testsuite_root_is_merged_too(tmp_path):
    bare = tmp_path / "junit-lint.xml"
    bare.write_text('<testsuite name="x" tests="2" failures="0" errors="1" skipped="0" time="1"/>')
    root = merge_junit.merge([bare])
    assert (root.get("tests"), root.get("errors")) == ("2", "1")


def test_an_input_that_does_not_parse_fails_the_merge_and_writes_nothing(tmp_path, capsys):
    good = _shard(tmp_path / "junit-unit-01.xml", "test_a", 1)
    bad = tmp_path / "junit-broken.xml"
    bad.write_text("<testsuites><testsuite")
    out = tmp_path / "merged.xml"
    assert merge_junit.main(["merge_junit.py", str(out), str(good), str(bad)]) == 1
    assert not out.exists()
    assert "merge_junit:" in capsys.readouterr().err


def test_no_input_is_a_usage_error():
    assert merge_junit.main(["merge_junit.py", "out.xml"]) == 2


def test_the_merged_file_is_read_back_by_the_shard_planner_as_the_same_durations(tmp_path):
    spec2 = importlib.util.spec_from_file_location("shard_plan", REPO / "ci" / "shard_plan.py")
    sp = importlib.util.module_from_spec(spec2)
    spec2.loader.exec_module(sp)
    a = _shard(tmp_path / "junit-unit-01.xml", "test_a", 2)
    b = _shard(tmp_path / "junit-unit-02.xml", "test_b", 2)
    out = tmp_path / "merged.xml"
    assert merge_junit.main(["merge_junit.py", str(out), str(a), str(b)]) == 0
    modules = {"tests/unit/test_a.py", "tests/unit/test_b.py"}
    merged, _ = sp.read_junit([out], modules)
    separate, _ = sp.read_junit([a, b], modules)
    assert merged == separate and len(merged) == 4
