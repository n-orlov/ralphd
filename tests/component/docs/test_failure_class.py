"""ci/failure_class.py (docs/ci.md "Retry"): classify one failed try of a node block as `infrastructure`
(the agent, its tools or its network failed: the block may run once more on another agent) or `test`
(the code under test failed: it never does).

One fixture directory per case under tests/data/failure_class/: `case.json` (the step's exit status, the
kind of block, whether the stage bound fired, and the class and case slug the case expects), `error.txt`
(Jenkins' own error text), `log.txt` (the try's log) and, when the try wrote one, `junit-*.xml`. The
reason the classifier prints starts with the case slug. The eight infrastructure cases the retry rule names
are required to exist; the rest are what must never be read as infrastructure. Every pytest-made fixture
(the xdist crashes, the timeouts, the plain failures) is the log and junit of a real pytest run with the
lanes' flags (`-q -p ci.xdist_evidence -n 4 --dist loadfile --max-worker-restart=2 --timeout=N`,
`timeout_method = thread`), with only the host name and paths replaced, so each carries the junit properties
of ci/xdist_evidence.py that 037 added. In the two worker-lost runs (`xdist-worker-crash`, and its `-v` copy)
a conftest SIGKILLs each worker as it finishes collecting, standing in for the kernel killing workers that hold
no test; in `test-timeouts-in-four-workers-at-once` four tests block on an event nobody sets and run past
`--timeout=1` in four workers at once; in `four-workers-killed-under-tests` four tests SIGKILL their own
worker, which is what four independent kernel kills under four tests leave, and the junit labels all four
tests as crashes just as it does for the timeouts. The `no-junit-*` runs are real pytest runs with the gate
shard's flags that end before pytest writes a junit (a conftest that does not import, an unknown option, an
invalid option value, an internal error); `collection-error-writes-junit` is the run that started and did write one.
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
    # One test past --timeout on every run, and four tests past it at once in four workers: the thread method's
    # dump dies with the worker, but the plugin's record of the timeout does not. Either fails the stage.
    argv, _ = _argv(name)
    fc.main(argv)
    cls, _, reason = capsys.readouterr().out.rstrip("\n").partition("\t")
    assert (cls, reason.split(":")[0]) == ("test", "test-timeout"), reason


def test_four_workers_killed_under_four_tests_are_infrastructure_though_the_junit_says_crashed(capsys):
    argv, expect = _argv("four-workers-killed-under-tests")
    junit = fc.read_junit([CASES / "four-workers-killed-under-tests" / "junit-1.xml"])
    assert len(set(junit.crashed)) == 4 and junit.failed == 4 and not junit.timeouts  # four crash records, no timeout
    assert (junit.summary["down"], junit.summary["limit"], junit.summary["exceeded"]) == (4, 2, True)
    fc.main(argv)
    cls, _, reason = capsys.readouterr().out.rstrip("\n").partition("\t")
    assert (cls, reason.split(":")[0]) == ("infrastructure", "xdist-worker-crash"), reason
    assert expect == {"class": "infrastructure", "case": "xdist-worker-crash"}


def test_a_plain_assertion_that_names_a_worker_crash_is_a_test_failure(capsys):
    argv, _ = _argv("assertion-that-names-a-worker-crash")
    log = (CASES / "assertion-that-names-a-worker-crash" / "log.txt").read_text()
    assert "maximum crashed workers reached" in log and "node down" in log
    fc.main(argv)
    assert capsys.readouterr().out.startswith("test\ttest-failure: ")


def test_an_abrupt_failed_run_with_no_junit_is_infrastructure(capsys):
    argv, _ = _argv("no-junit")
    assert not list((CASES / "no-junit").glob("junit-*.xml"))
    fc.main(argv)
    assert capsys.readouterr().out.startswith("infrastructure\tno-junit: ")


NO_JUNIT_RUNS = ("no-junit-conftest-import-error", "no-junit-unrecognized-option", "no-junit-invalid-option-value",
                 "no-junit-internal-error")


@pytest.mark.parametrize("name", NO_JUNIT_RUNS)
def test_a_pytest_run_that_never_started_wrote_no_junit_and_is_infrastructure(name, capsys):
    # Real runs with the gate shard's flags: a conftest that does not import and two refused options exit 4, a
    # hook that raises exits 3, and none writes a junit, so the try is a missing junit whatever pytest printed.
    argv, expect = _argv(name)
    assert not list((CASES / name).glob("junit-*.xml"))
    assert expect == {"class": "infrastructure", "case": "no-junit"}
    fc.main(argv)
    cls, _, reason = capsys.readouterr().out.rstrip("\n").partition("\t")
    assert (cls, reason.split(":")[0]) == ("infrastructure", "no-junit"), reason


def test_every_shard_try_with_no_readable_junit_is_infrastructure_whatever_its_log_says():
    unreadable = fc.Junit(files=1, unreadable=1, cases=0, failed=0, messages=())
    for junit in (fc.read_junit([]), unreadable):
        for status, log in ((4, "ImportError while loading conftest '/src/conftest.py'."),
                            (4, "python -m pytest: error: unrecognized arguments: --x"),
                            (3, "INTERNALERROR> RuntimeError: broken hook"), (1, "SyntaxError: invalid syntax"),
                            (137, ""), (None, "")):
            cls, reason = fc.classify(status=status, junit=junit, log=log, error="")
            assert (cls, reason.split(":")[0]) == ("infrastructure", "no-junit"), (junit, log, reason)


def test_a_collection_error_writes_junit_and_is_a_test_failure(capsys):
    # The boundary of no-junit: pytest that started and failed to import a test module writes the error as a case.
    argv, _ = _argv("collection-error-writes-junit")
    junit = fc.read_junit(sorted((CASES / "collection-error-writes-junit").glob("junit-*.xml")))
    assert junit.files == 1 and junit.failed == 1
    fc.main(argv)
    assert capsys.readouterr().out.startswith("test\ttest-failure: ")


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
    # ci/mutation.Jenkinsfile runs the classifier with --node-judged: Jenkins' agent() condition says whether an agent
    # was lost and the shard's own ci/node-health step whether the node is unhealthy. Error text that only names a
    # contact or an offline agent, and exit status 75 alone (a memory stall's too), then read as no node fault; the
    # gate, which runs without it, reads them as before.
    none = fc.Junit(files=0, unreadable=0, cases=0, failed=0, messages=())
    stall = "node-health: healthy node, class heavy\nmutation.py: infrastructure failure: memory stall: pressure 40\n"
    tries = {
        "contact": dict(status=None, log="", error="java.io.IOException: Cannot contact artifact storage: upstream HTTP 502"),
        "remote call": dict(status=1, log="", error="java.io.IOException: Remote call on registry failed"),
        "offline": dict(status=None, log="", error="Agent node-z was marked offline"),
        "bare 75": dict(status=75, log="", error="script returned exit code 75"),
        "stall": dict(status=75, log=stall, error="script returned exit code 75"),
        "health": dict(status=75, log="node-health: FAIL disk: 1 GB free\n", error="ralphd health-check-failed: x"),
    }
    judged = {name: fc.classify(junit=none, node_judged=True, **args)[1].split(":")[0] for name, args in tries.items()}
    assert judged == {"contact": "no-junit", "remote call": "no-junit", "offline": "no-junit", "bare 75": "no-junit",
                      "stall": "shard-infrastructure", "health": "health-check-failed"}
    gate = {name: fc.classify(junit=none, **args)[1].split(":")[0] for name, args in tries.items()}
    assert gate == {"contact": "agent-lost", "remote call": "agent-lost", "offline": "agent-lost",
                    "bare 75": "health-check-failed", "stall": "shard-infrastructure", "health": "health-check-failed"}
    assert all(fc.classify(junit=none, node_judged=True, **args)[0] == "infrastructure" for args in tries.values())
    check_a_shards_own_stop_line_decides_its_case_whatever_else_the_log_quotes()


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


TOKEN = "0123456789abcdef"


def _evidence_junit(tmp_path, bodies, *records, token=TOKEN, session=True, name="junit-1.xml"):
    """A junit file like _junit's, with the plugin's properties: the session's token and one record each."""
    cases = "".join(
        f'<testcase classname="tests.test_a" name="test_{i}" time="0.0">'
        + (f'<error message="x">{body}</error>' if body else "") + "</testcase>" for i, body in enumerate(bodies))
    props = (f'<property name="ralphd.evidence.session" value="{token}" />' if session else "") + "".join(
        '<property name="ralphd.evidence" value="%s" />' % json.dumps({"v": 1, "token": token, **r}).replace('"', "&quot;")
        for r in records)
    path = tmp_path / name
    path.write_text(f'<?xml version="1.0"?><testsuites><testsuite name="pytest"><properties>{props}</properties>'
                    f"{cases}</testsuite></testsuites>")
    return fc.read_junit([path])


def _summary(down: int, limit: int | None = 2, timeouts: int = 0) -> dict:
    return {"kind": "summary", "down": down, "limit": limit, "exceeded": limit is not None and down > limit,
            "timeouts": timeouts}


def test_crash_records_are_a_test_timeout_only_where_a_worker_left_a_timeout_record(tmp_path):
    crashes = [_crash(i, f"t{i}") for i in range(4)]
    timeout = {"kind": "test-timeout", "worker": "gw1", "nodeid": "tests/test_t1.py::test_x", "timeout": 1.0}
    # four workers lost under four tests, one of them past its --timeout: that test failed, so the stage fails
    junit = _evidence_junit(tmp_path, crashes, timeout, _summary(4, timeouts=1))
    cls, reason = fc.classify(status=1, junit=junit, log="", error="")
    assert (cls, reason.split(":")[0]) == ("test", "test-timeout"), reason
    assert "tests/test_t1.py::test_x in gw1" in reason
    # the same crashes with no timeout record are the node's
    junit = _evidence_junit(tmp_path, crashes, _summary(4))
    assert fc.classify(status=1, junit=junit, log="", error="")[0] == "infrastructure"


def test_workers_lost_under_tests_are_infrastructure_only_past_the_limit_by_different_tests(tmp_path):
    for limit in (0, 1, 2, 5):
        for lost in {n for n in (limit, limit + 1) if n}:
            crashes = [_crash(i, f"t{i}") for i in range(lost)]
            junit = _evidence_junit(tmp_path, crashes, _summary(lost, limit))
            cls, reason = fc.classify(status=1, junit=junit, log="", error="")
            want = ("infrastructure", "xdist-worker-crash") if lost > limit else ("test", "test-crash")
            assert (cls, reason.split(":")[0]) == want, (limit, lost, reason)
    # one test that ends its worker on every run is that test's failure however often xdist ran it again
    junit = _evidence_junit(tmp_path, [_crash(i, "same") for i in range(4)], _summary(4))
    assert fc.classify(status=1, junit=junit, log="", error="")[0] == "test"
    # a test that really failed beside the lost workers is a test failure
    junit = _evidence_junit(tmp_path, [_crash(i, f"t{i}") for i in range(3)] + ["def test_x():\n>  assert 0"], _summary(3))
    assert fc.classify(status=1, junit=junit, log="", error="")[0] == "test"


def test_idle_workers_lost_beside_workers_lost_under_tests_count_toward_the_limit(tmp_path):
    """Each independent cause counts once: a different test a worker died under, or a worker lost holding no test
    (the summary's `down` less the crash records). The node is at fault when they outnumber the limit."""
    def classed(crashed: list[str], down: int, limit: int) -> tuple[str, str]:
        junit = _evidence_junit(tmp_path, [_crash(i, t) for i, t in enumerate(crashed)] + [""], _summary(down, limit))
        cls, reason = fc.classify(status=1, junit=junit, log="", error="")
        return cls, reason.split(":")[0]
    infrastructure, crash = ("infrastructure", "xdist-worker-crash"), ("test", "test-crash")
    # two workers lost under two different tests and one idle worker: three independent losses past a limit of 2
    assert classed(["a", "b"], 3, 2) == infrastructure
    # one worker lost under a test and two idle ones; and, at a limit of 1, one under a test and one idle
    assert classed(["a"], 3, 2) == infrastructure
    assert classed(["a"], 2, 1) == infrastructure
    # three different tests and two idle workers at a limit of 4
    assert classed(["a", "b", "c"], 5, 4) == infrastructure
    # one test that ended its worker on two runs is one cause: with one idle loss that is two, within a limit of 2
    assert classed(["same", "same"], 3, 2) == crash
    # one test lost on three runs and nothing idle; and losses that never exceeded the limit
    assert classed(["same", "same", "same"], 3, 2) == crash
    assert classed(["a"], 2, 2) == crash
    # a test that really failed beside them keeps the try a test failure
    junit = _evidence_junit(tmp_path, [_crash(0, "a"), _crash(1, "b"), "def test_x():\n>  assert 0"], _summary(4, 2))
    assert fc.classify(status=1, junit=junit, log="", error="")[0] == "test"


def test_evidence_that_is_not_the_sessions_is_no_evidence(tmp_path):
    forged = [{"kind": "test-timeout", "worker": "gw0", "nodeid": "tests/test_t0.py::test_x"}]
    crashes = [_crash(i, f"t{i}") for i in range(4)]
    wrong = _evidence_junit(tmp_path, crashes, *forged, _summary(4, 2), token=TOKEN)
    text = (tmp_path / "junit-1.xml").read_text().replace(f'"ralphd.evidence.session" value="{TOKEN}"',
                                                          '"ralphd.evidence.session" value="fedcba9876543210"')
    (tmp_path / "junit-1.xml").write_text(text)
    other = fc.read_junit([tmp_path / "junit-1.xml"])
    assert wrong.timeouts and not other.timeouts and other.summary is None
    assert fc.classify(status=1, junit=other, log="", error="")[0] == "test"  # no evidence: crash records are a test's
    no_session = _evidence_junit(tmp_path, crashes, *forged, session=False)
    assert not no_session.timeouts and no_session.summary is None


def test_the_evidence_counts_the_workers_lost_with_no_test_not_the_log(tmp_path):
    quiet = _evidence_junit(tmp_path, [""], _summary(2, 2))
    assert fc.classify(status=1, junit=quiet, log=_down(*range(9)), error="")[0] == "test"  # the log is not read
    lost = _evidence_junit(tmp_path, [""], _summary(3, 2))
    cls, reason = fc.classify(status=5, junit=lost, log="", error="")
    assert (cls, reason.split(":")[0]) == ("infrastructure", "xdist-worker-crash"), reason
    unlimited = _evidence_junit(tmp_path, [""], _summary(9, None))
    assert fc.classify(status=1, junit=unlimited, log="", error="")[0] == "test"


TITLE = "+" * 35 + " Timeout " + "+" * 36
QUOTES = ("  tests/test_w.py:3: UserWarning: quotes + Timeout + from pytest-timeout\n  " + TITLE + "\n"
          "E  AssertionError: Timeout (>1.0s) from pytest-timeout.\n" + TITLE + "\n.." + TITLE + "\n")


def test_pytest_timeouts_words_in_the_log_never_override_the_sessions_evidence(tmp_path):
    # The session's evidence says no test ran past --timeout: whatever the log quotes (a warning's text, a test's
    # output, even whole title lines), independent losses past the limit are the node's.
    infrastructure = ("infrastructure", "xdist-worker-crash")
    under_tests = _evidence_junit(tmp_path, [_crash(i, f"t{i}") for i in range(4)], _summary(4))
    cls, reason = fc.classify(status=1, junit=under_tests, log=QUOTES, error="")
    assert (cls, reason.split(":")[0]) == infrastructure, reason
    beside_idle = _evidence_junit(tmp_path, [_crash(0, "a"), ""], _summary(3))
    cls, reason = fc.classify(status=1, junit=beside_idle, log=QUOTES, error="")
    assert (cls, reason.split(":")[0]) == infrastructure, reason
    idle_only = _evidence_junit(tmp_path, ["", ""], _summary(3))
    cls, reason = fc.classify(status=1, junit=idle_only, log=QUOTES, error="")
    assert (cls, reason.split(":")[0]) == infrastructure, reason
    # A crash record whose node id quotes pytest-timeout is still only a crash record.
    quoted = "tests/test_q.py::test_x[Timeout (>1.0s) from pytest-timeout. + Timeout +]"
    named = _evidence_junit(tmp_path, [f"worker 'gw{i}' crashed while running '{quoted}{i}'" for i in range(3)],
                            _summary(3))
    assert not named.timed_out
    assert fc.classify(status=1, junit=named, log="", error="")[0] == "infrastructure"


def test_a_test_case_pytest_timeout_failed_is_a_test_timeout_beside_any_evidence(tmp_path):
    path = tmp_path / "junit-1.xml"
    path.write_text('<?xml version="1.0"?><testsuites><testsuite name="pytest"><properties>'
                    f'<property name="ralphd.evidence.session" value="{TOKEN}" />'
                    '<property name="ralphd.evidence" value="%s" /></properties>'
                    '<testcase classname="tests.test_s" name="test_slow"><failure message="Failed: Timeout (&gt;1.0s) '
                    'from pytest-timeout.">x</failure></testcase></testsuite></testsuites>'
                    % json.dumps({"v": 1, "token": TOKEN, **_summary(0)}).replace('"', "&quot;"))
    junit = fc.read_junit([path])
    assert junit.timed_out == ("tests.test_s::test_slow",) and junit.summary
    cls, reason = fc.classify(status=1, junit=junit, log="", error="")
    assert (cls, reason.split(":")[0]) == ("test", "test-timeout"), reason
    # an assertion that merely says "timeout" is a plain failure
    plain = _junit(tmp_path, "def test_x():\n>  assert 0, 'Timeout + from pytest-timeout'")
    assert fc.classify(status=1, junit=plain, log="", error="")[1].startswith("test-failure: ")


def test_without_evidence_only_pytest_timeouts_whole_title_line_is_read_from_the_log(tmp_path):
    none = fc.read_junit([])
    # a warning that quotes the words, its second line indented by the warnings summary: no timeout, no junit
    quoted = "  tests/test_w.py:3: UserWarning: quotes + Timeout + from pytest-timeout\n  " + TITLE + "\n"
    cls, reason = fc.classify(status=1, junit=none, log=quoted, error="")
    assert (cls, reason.split(":")[0]) == ("infrastructure", "no-junit"), reason
    # pytest-timeout's own title line, at the start of a line or after the progress characters it interrupted
    for log in (TITLE + "\n", "..F." + TITLE + "\n"):
        cls, reason = fc.classify(status=1, junit=none, log=log, error="")
        assert (cls, reason.split(":")[0]) == ("test", "test-timeout"), reason
    # node-down lines past the limit in a lane without the plugin stay a test's when its timeout title is there
    assert fc.classify(status=1, junit=_junit(tmp_path, ""), log=_down(0, 1, 2) + TITLE, error="")[0] == "test"
    assert fc.classify(status=1, junit=_junit(tmp_path, ""), log=_down(0, 1, 2) + quoted, error="")[0] == "infrastructure"
    check_a_title_line_beside_a_failed_case_that_did_not_crash_is_that_cases_own_text(tmp_path)


def check_a_title_line_beside_a_failed_case_that_did_not_crash_is_that_cases_own_text(tmp_path):
    # pytest-timeout's thread method takes its pytest down with it: no junit, or a worker's crash record. A failed case
    # that is neither left the line in its own text (a transcript it compared, what it printed, its message printed
    # whole by the short test summary on CI), so the try is that case's failure, named with its message.
    for body in ("def test_x():\n>  pytest.fail('transcript differs')", "E  AssertionError: golden log differs"):
        failed = _junit(tmp_path, body)
        for log in (TITLE + "\n", "..F" + TITLE + "\n", "transcript differs:\n" + TITLE + "\nstack\n"):
            cls, reason = fc.classify(status=3, junit=failed, log=log, error="", node_judged=True)
            assert (cls, reason.split(":")[0]) == ("test", "test-failure"), (body, log, reason)
            assert "tests.test_a::test_0 - failed on setup" in reason, reason
    # beside a crash record (a worker it ended) the title is still pytest-timeout's
    crashed = _junit(tmp_path, _crash(0, "slow"), "def test_x():\n>  assert 0")
    assert fc.classify(status=1, junit=crashed, log=TITLE + "\n", error="")[1].startswith("test-timeout: ")


STOP = "mutation.py: infrastructure failure: "
SHARD_STOPS = (
    ("input/output error: [Errno 5] the clean pass exited 1 by an environment error", "environment-error"),
    ("no space left on device: [Errno 28] the clean pass exited 1", "no-space"),
    ("no space left on device (disk quota exceeded): [Errno 122] Disk quota exceeded", "environment-error"),
    ("read-only file system: [Errno 30] the clean pass exited 1", "environment-error"),
    ("too many open files in the system: [Errno 23] the clean pass exited 1", "environment-error"),
    ("disk budget exceeded: free 4.1 GiB", "disk-budget-exceeded"),
    ("memory stall: MemAvailable under 5 % for 4 samples", "shard-infrastructure"),
)


def check_a_shards_own_stop_line_decides_its_case_whatever_else_the_log_quotes():
    # what the pass's failed cases quote (a full disk, an I/O error, the disk budget) comes before the shard's stop,
    # which it prints as it exits; only that last stop line names the cause
    quotes = ("E  AssertionError: expected OSError: [Errno 28] No space left on device\n"
              "E  AssertionError: tool said: Input/output error\nassert 'disk budget exceeded' in log\n"
              + STOP + "no space left on device: quoted by a test\n")
    # and before any line a test may have printed or quoted that the log is otherwise scanned for: pytest-timeout's
    # whole title line, xdist's node-down lines past --max-worker-restart
    printed = "transcript differs:\n" + TITLE + "\n" + _down(0, 1, 2, 3)
    for (cause, case), log in [((c, k), log) for c, k in SHARD_STOPS
                               for log in (quotes + STOP + c + "\n", STOP + c + "\n" + "2 failed in 0.4s\n",
                                           printed + STOP + c + "\n", quotes + printed + STOP + c + "\n")]:
        cls, reason = fc.classify(status=75, junit=fc.read_junit([]), log=log, error="", node_judged=True)
        assert (cls, reason.split(":")[0]) == ("infrastructure", case), reason
        assert cause in reason, reason
    # without its stop line an exit 75 is read as before: ci/node-health's failed check, pytest-timeout's title
    assert fc.classify(status=75, junit=fc.read_junit([]), log="2 failed in 0.4s\n", error="")[1].startswith(
        "health-check-failed: ")
    assert fc.classify(status=75, junit=fc.read_junit([]), log=TITLE + "\n", error="", node_judged=True)[1].startswith(
        "test-timeout: ")


NAME_RESOLUTION_FIXTURES = {
    "name-resolution-temporary-failure-in-name-resolution": "Temporary failure in name resolution",
    "name-resolution-name-or-service-not-known": "Name or service not known",
    "name-resolution-could-not-resolve-host": "Could not resolve host",
    "name-resolution-getaddrinfo-enotfound": "getaddrinfo ENOTFOUND",
    "name-resolution-getaddrinfo-eai-again": "getaddrinfo EAI_AGAIN",
    "name-resolution-nodename-nor-servname": "nodename nor servname provided",
    "name-resolution-failed-to-resolve": "Failed to resolve",
}


@pytest.mark.parametrize("name", sorted(NAME_RESOLUTION_FIXTURES))
def test_a_failed_name_lookup_with_no_failed_test_case_is_infrastructure(name, capsys):
    # One fixture per marker: tests ran, none failed, the log carries the lookup's own error.
    argv, expect = _argv(name)
    assert NAME_RESOLUTION_FIXTURES[name] in (CASES / name / "log.txt").read_text()
    assert fc.read_junit(sorted((CASES / name).glob("junit-*.xml"))).failed == 0
    assert expect == {"class": "infrastructure", "case": "name-resolution-failed"}
    fc.main(argv)
    cls, _, reason = capsys.readouterr().out.rstrip("\n").partition("\t")
    assert (cls, reason.split(":")[0]) == ("infrastructure", "name-resolution-failed"), reason
    assert NAME_RESOLUTION_FIXTURES[name] in reason


def test_the_seven_name_resolution_markers_are_exactly_the_documented_ones():
    assert set(fc.NAME_RESOLUTION) == set(NAME_RESOLUTION_FIXTURES.values()) and len(fc.NAME_RESOLUTION) == 7


@pytest.mark.parametrize("name, case", (
    ("name-resolution-quoted-by-a-failed-case", "test-failure"),
    ("name-resolution-quoted-beside-a-test-timeout", "test-timeout"),
    ("name-resolution-quoted-beside-a-test-crash", "test-crash"),
))
def test_a_marker_quoted_by_a_failed_case_a_timeout_or_a_crash_is_still_a_test_failure(name, case, capsys):
    argv, expect = _argv(name)
    assert any(m in (CASES / name / "log.txt").read_text() for m in fc.NAME_RESOLUTION)
    assert expect == {"class": "test", "case": case}
    fc.main(argv)
    cls, _, reason = capsys.readouterr().out.rstrip("\n").partition("\t")
    assert (cls, reason.split(":")[0]) == ("test", case), reason


def test_a_lint_lane_that_failed_a_name_lookup_is_infrastructure():
    none = fc.read_junit([])
    log = "pip._vendor.urllib3: Failed to resolve 'pypi.example.invalid'\n"
    assert fc.classify(status=1, junit=none, log=log, error="", kind="lint")[1].startswith("name-resolution-failed: ")
    assert fc.classify(status=1, junit=none, log="E501 line too long\n", error="", kind="lint")[0] == "test"


def test_a_name_lookup_failure_keeps_to_the_classes_it_was_before(tmp_path):
    # the marker only turns an otherwise-test failure into infrastructure: a stage that was already another
    # infrastructure case keeps that case
    log = "Could not resolve host: registry.example.invalid\npull access denied\n"
    assert fc.classify(status=1, junit=fc.read_junit([]), log=log, error="")[1].startswith("image-pull-failed: ")
