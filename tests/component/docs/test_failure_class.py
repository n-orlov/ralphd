"""ci/failure_class.py (docs/ci.md "Retry"): classify one failed try of a node block as `infrastructure`
(the agent, its tools or its network failed: the block may run once more on another agent) or `test`
(the code under test failed: it never does).

One fixture directory per case under tests/data/failure_class/: `case.json` (the step's exit status, the
kind of block, whether the stage bound fired, and the class and case slug the case expects), `error.txt`
(Jenkins' own error text), `log.txt` (the try's log) and, when the try wrote one, `junit-*.xml`. The
reason the classifier prints starts with the case slug. The eight infrastructure cases the retry rule names
are required to exist; the rest are what must never be read as infrastructure. Every pytest-made fixture
(the xdist crashes, the timeouts, the plain failures) is the log and junit of a real pytest run with the
lanes' flags (`-q -n 4 --dist loadfile --max-worker-restart=2 --timeout=N`, `timeout_method = thread`),
with only the host name and paths replaced. In the two worker-lost runs (`xdist-worker-crash`, and its `-v`
copy) a conftest SIGKILLs each worker as it finishes collecting, standing in for the kernel killing workers
that hold no test; in `test-timeouts-in-four-workers-at-once` four tests block on an event nobody sets and run
past `--timeout=1` in four workers at once.
"""

from __future__ import annotations

import importlib.util
import json
import re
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


@pytest.mark.parametrize("name", ("test-timeout-that-took-its-worker-down", "test-timeouts-in-four-workers-at-once"))
def test_a_test_timeout_that_took_its_xdist_worker_down_is_a_test_failure(name, capsys):
    # One test past --timeout on every run, and four tests past it at once in four workers: under xdist the
    # thread method's dump dies with the worker, and either must fail the stage, never run it again.
    argv, _ = _argv(name)
    fc.main(argv)
    cls, _, reason = capsys.readouterr().out.rstrip("\n").partition("\t")
    assert (cls, reason.split(":")[0]) == ("test", "test-crash"), reason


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


def _junit(tmp_path, *bodies: str):
    """A junit file with one test case per body: '' passed, else an <error> with that text."""
    cases = "".join(
        f'<testcase classname="tests.test_a" name="test_{i}" time="0.0">'
        + (f'<error message="failed on setup with &quot;x&quot;">{body}</error>' if body else "") + "</testcase>"
        for i, body in enumerate(bodies))
    path = tmp_path / "junit-1.xml"
    path.write_text(f'<?xml version="1.0"?><testsuites><testsuite name="pytest">{cases}</testsuite></testsuites>')
    return fc.read_junit([path])


def _crash(worker: int, test: str) -> str:
    return f"worker 'gw{worker}' crashed while running 'tests/test_{test}.py::test_x'"


def test_a_crash_is_read_only_from_xdists_whole_crash_record(tmp_path):
    junit = _junit(tmp_path, _crash(0, "a"), "def test_x():\n>  assert 0, " + repr(_crash(1, "b")), "")
    assert junit.crashed == ("tests/test_a.py::test_x",)
    assert junit.failed == 2


def _down(*workers: int) -> str:
    return "".join(f"[gw{w}] node down: Not properly terminated\n" for w in workers)


def test_workers_that_died_under_different_tests_are_test_failures_however_many_there_are(tmp_path):
    # Tests past --timeout in several workers at once: each thread-method timeout os._exits its worker and its
    # dump dies with it, so the records are those of workers killed under those tests. Never a retry.
    for limit in (0, 1, 2, 5):
        crashes = [_crash(i, f"t{i}") for i in range(limit + 3)]
        junit = _junit(tmp_path, *crashes, "")
        cls, reason = fc.classify(status=1, junit=junit, log=_down(*range(limit + 3)), error="",
                                  max_worker_restart=limit)
        assert (cls, reason.split(":")[0]) == ("test", "test-crash"), (limit, reason)


def test_workers_that_went_down_running_no_test_past_the_restart_limit_are_infrastructure(tmp_path):
    for limit in (0, 1, 2, 5):
        for junit in (_junit(tmp_path, ""), _junit(tmp_path)):  # tests that passed, or none ran
            cls, reason = fc.classify(status=5, junit=junit, log=_down(*range(limit)), error="",
                                      max_worker_restart=limit)
            assert reason.split(":")[0] != "xdist-worker-crash", (limit, reason)
            cls, reason = fc.classify(status=5, junit=junit, log=_down(*range(limit + 1)), error="",
                                      max_worker_restart=limit)
            assert (cls, reason.split(":")[0]) == ("infrastructure", "xdist-worker-crash"), (limit, reason)


def test_one_test_that_ends_its_worker_on_every_run_is_a_test_failure_however_many_workers_it_took(tmp_path):
    junit = _junit(tmp_path, _crash(0, "slow"), _crash(4, "slow"), _crash(5, "slow"), _crash(6, "other"))
    cls, reason = fc.classify(status=1, junit=junit, log="", error="")
    assert (cls, reason.split(":")[0]) == ("test", "test-crash"), reason
    assert "tests/test_slow.py::test_x" in reason


def test_printed_crash_lines_never_turn_a_failed_test_into_a_retry(tmp_path):
    words = _down(0, 1, 2, 3, 4) + "maximum crashed workers reached: 2\nxdist: maximum crashed workers reached: 2"
    failed = _junit(tmp_path, "def test_x():\n>  assert False\nE  AssertionError: maximum crashed workers reached", "")
    assert fc.classify(status=1, junit=failed, log=words, error="")[0] == "test"
    no_crash_record = _junit(tmp_path, "", "")
    assert fc.classify(status=1, junit=no_crash_record, log="maximum crashed workers reached: 2", error="")[0] == "test"


def test_node_down_lines_count_only_when_no_test_case_failed(tmp_path):
    # One worker died under a test (its record) and five more went down: the record makes it the test's.
    junit = _junit(tmp_path, _crash(2, "a"), "")
    cls, reason = fc.classify(status=1, junit=junit, log=_down(0, 1, 2, 3, 4, 5), error="")
    assert (cls, reason.split(":")[0]) == ("test", "test-crash"), reason
    assert fc.classify(status=1, junit=_junit(tmp_path, ""), log=_down(0, 1, 3), error="")[0] == "infrastructure"


def test_the_restart_limit_is_the_one_every_lane_passes_to_pytest():
    found = {}
    for rel in ("ci/jenkins-tier.sh", "ci/verify_task.py", "ci/mutation.py"):
        for value in re.findall(r"--max-worker-restart=(\d+)", (REPO / rel).read_text()):
            found.setdefault(int(value), []).append(rel)
    assert set(found) == {fc.MAX_WORKER_RESTART}, found


def test_the_restart_limit_is_a_command_line_setting(tmp_path, capsys):
    _junit(tmp_path, "", "")
    log = tmp_path / "log.txt"
    log.write_text(_down(0, 1))
    argv = ["--status", "5", "--junit", str(tmp_path / "junit-1.xml"), "--log", str(log)]
    fc.main(argv + ["--max-worker-restart", "1"])
    assert capsys.readouterr().out.startswith("infrastructure\txdist-worker-crash: ")
    fc.main(argv)
    assert capsys.readouterr().out.startswith("test\ttest-failure: ")
