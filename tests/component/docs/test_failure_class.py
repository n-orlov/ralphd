"""ci/failure_class.py (docs/ci.md "Retry"): classify one failed try of a node block as `infrastructure`
(the agent, its tools or its network failed: the block may run once more on another agent) or `test`
(the code under test failed: it never does).

One fixture directory per case under tests/data/failure_class/: `case.json` (the step's exit status, the
kind of block, whether the stage bound fired, and the class and case slug the case expects), `error.txt`
(Jenkins' own error text), `log.txt` (the try's log) and, when the try wrote one, `junit-*.xml`. The
reason the classifier prints starts with the case slug. The eight infrastructure cases the retry rule names
are required to exist; the rest are what must never be read as infrastructure.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
CASES = REPO / "tests" / "data" / "failure_class"

INFRASTRUCTURE_CASES = ("agent-lost", "health-check-failed", "prepare-failed", "image-pull-failed",
                        "wheelhouse-failed", "xdist-worker-crash", "no-junit", "bound-before-tests")
TEST_CASES = ("test-failure", "test-timeout")


def _load():
    spec = importlib.util.spec_from_file_location("failure_class", REPO / "ci" / "failure_class.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["failure_class"] = module
    spec.loader.exec_module(module)
    return module


fc = _load()


def _cases() -> list[str]:
    return sorted(p.name for p in CASES.iterdir() if (p / "case.json").is_file())


def _argv(name: str) -> tuple[list[str], dict]:
    case = json.loads((CASES / name / "case.json").read_text())
    args = case["args"]
    argv = ["--kind", args["kind"], "--error-file", str(CASES / name / "error.txt"),
            "--log", str(CASES / name / "log.txt"), "--junit", str(CASES / name / "junit-*.xml")]
    if args.get("status") is not None:
        argv += ["--status", str(args["status"])]
    if args.get("bound"):
        argv.append("--bound")
    return argv, case["expect"]


def test_the_cases_the_retry_rule_names_all_exist():
    assert set(INFRASTRUCTURE_CASES + TEST_CASES) <= set(_cases())


@pytest.mark.parametrize("name", _cases())
def test_a_failed_try_is_classed_from_its_status_junit_and_log(name, capsys):
    argv, expect = _argv(name)
    assert fc.main(argv) == 0
    cls, _, reason = capsys.readouterr().out.rstrip("\n").partition("\t")
    assert cls == expect["class"], reason
    assert reason.startswith(expect["case"] + ": "), f"the reason does not name the case {expect['case']!r}: {reason!r}"


@pytest.mark.parametrize("name", INFRASTRUCTURE_CASES)
def test_each_infrastructure_case_is_named_in_its_reason(name, capsys):
    argv, expect = _argv(name)
    assert expect == {"class": "infrastructure", "case": name}
    fc.main(argv)
    cls, _, reason = capsys.readouterr().out.rstrip("\n").partition("\t")
    assert (cls, reason.split(":")[0]) == ("infrastructure", name)


@pytest.mark.parametrize("name", TEST_CASES)
def test_a_plain_failure_and_a_test_timeout_are_test_failures(name, capsys):
    argv, expect = _argv(name)
    assert expect["class"] == "test"
    fc.main(argv)
    cls, _, reason = capsys.readouterr().out.rstrip("\n").partition("\t")
    assert (cls, reason.split(":")[0]) == ("test", name)


def test_a_failure_with_no_evidence_at_all_is_a_missing_junit(tmp_path):
    cls, reason = fc.classify(status=None, junit=fc.read_junit([]), log="", error="")
    assert (cls, reason.split(":")[0]) == ("infrastructure", "no-junit")


def test_a_test_that_failed_is_never_infrastructure_whatever_the_log_says():
    ran = fc.Junit(files=1, unreadable=0, cases=3, failed=1, messages=("assert 1 == 2",))
    for noise in ("pull access denied", "node-health: FAIL disk", "No matching distribution found",
                  "Remote call on agent-1 failed"):
        cls, _ = fc.classify(status=1, junit=ran, log=noise, error="script returned exit code 1")
        assert cls == "test", noise


def test_only_jenkins_error_text_can_say_the_agent_was_lost():
    ran = fc.Junit(files=1, unreadable=0, cases=3, failed=1, messages=("x",))
    assert fc.classify(status=1, junit=ran, log="Cannot contact agent-1", error="")[0] == "test"
    assert fc.classify(status=None, junit=ran, log="", error="agent-1 was marked offline")[0] == "infrastructure"


def test_the_lint_lane_writes_no_junit_and_its_failure_is_a_test_failure():
    cls, reason = fc.classify(status=1, junit=fc.read_junit([]), log="F821", error="", kind="lint")
    assert (cls, reason.split(":")[0]) == ("test", "test-failure")


def test_the_log_is_read_from_its_tail(tmp_path):
    log = tmp_path / "log.txt"
    log.write_text("pull access denied\n" + "ok\n" * (fc.TAIL_LINES + 5))
    assert fc.tail(log).count("\n") == fc.TAIL_LINES - 1
    assert "pull access denied" not in fc.tail(log)


def test_an_unknown_kind_is_a_usage_error(capsys):
    with pytest.raises(SystemExit) as stopped:
        fc.main(["--kind", "nope"])
    assert stopped.value.code == 2
