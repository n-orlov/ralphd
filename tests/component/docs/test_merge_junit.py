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


def _cases(path: Path, *cases: tuple[str, str, str]) -> Path:
    """One testsuite with (classname, name, outcome) cases, outcome in passed/skipped/failure/error."""
    body = "".join(
        f'<testcase classname="{c}" name="{n}" time="0.1">'
        + ("" if o == "passed" else f'<{o} message="x"/>') + "</testcase>"
        for c, n, o in cases)
    counts = {k: sum(1 for *_, o in cases if o == k) for k in ("failure", "error", "skipped")}
    path.write_text(f'<testsuites><testsuite name="pytest" tests="{len(cases)}" '
                    f'failures="{counts["failure"]}" errors="{counts["error"]}" '
                    f'skipped="{counts["skipped"]}" time="1">{body}</testsuite></testsuites>')
    return path


RESPONSES = "tests.component.engine.test_mockmodel_shapes"
CLIENT = "test_the_responses_shape_is_served_to_the_codex_wrapper"


def test_the_engine_client_node_is_reported_once_as_passed_when_a_shard_skipped_it(tmp_path):
    shard = _cases(tmp_path / "junit-component-04.xml", (RESPONSES, CLIENT, "skipped"),
                   (RESPONSES, "test_the_anthropic_stream_and_the_whole_reply_agree", "passed"))
    lane = _cases(tmp_path / "junit-client-proof.xml", (RESPONSES, CLIENT, "passed"))
    root = merge_junit.merge([shard, lane])
    seen = [(c.get("classname"), c.get("name"), [k.tag for k in c]) for c in root.iter("testcase")]
    assert (RESPONSES, CLIENT, []) in seen
    assert [s for s in seen if s[1] == CLIENT] == [(RESPONSES, CLIENT, [])]
    assert (root.get("tests"), root.get("skipped")) == ("2", "0")


def test_the_same_rule_holds_for_any_node_and_either_file_order(tmp_path):
    a = _cases(tmp_path / "junit-a.xml", ("tests.x", "t1", "passed"), ("tests.x", "t2", "skipped"))
    b = _cases(tmp_path / "junit-b.xml", ("tests.x", "t1", "skipped"), ("tests.x", "t2", "passed"))
    for order in ([a, b], [b, a]):
        root = merge_junit.merge(order)
        assert sorted((c.get("name"), len(c)) for c in root.iter("testcase")) == [("t1", 0), ("t2", 0)]
        assert (root.get("tests"), root.get("skipped")) == ("2", "0")


def test_a_skip_with_no_passing_copy_and_a_skip_beside_a_failure_are_kept(tmp_path):
    only = _cases(tmp_path / "junit-only.xml", ("tests.x", "lonely", "skipped"))
    skipped = _cases(tmp_path / "junit-s.xml", ("tests.x", "bad", "skipped"), ("tests.x", "err", "skipped"))
    failed = _cases(tmp_path / "junit-f.xml", ("tests.x", "bad", "failure"), ("tests.x", "err", "error"))
    root = merge_junit.merge([only, skipped, failed])
    kinds = sorted((c.get("name"), c[0].tag) for c in root.iter("testcase"))
    assert kinds == [("bad", "failure"), ("bad", "skipped"), ("err", "error"), ("err", "skipped"),
                     ("lonely", "skipped")]
    assert (root.get("tests"), root.get("skipped")) == ("5", "3")


def test_two_passing_copies_and_a_skip_of_a_different_class_are_all_kept(tmp_path):
    a = _cases(tmp_path / "junit-a.xml", ("tests.x", "same", "passed"))
    b = _cases(tmp_path / "junit-b.xml", ("tests.x", "same", "passed"), ("tests.y", "same", "skipped"))
    root = merge_junit.merge([a, b])
    assert sorted((c.get("classname"), len(c)) for c in root.iter("testcase")) == [
        ("tests.x", 0), ("tests.x", 0), ("tests.y", 1)]
