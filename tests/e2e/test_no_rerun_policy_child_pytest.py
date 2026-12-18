"""There is no rerun policy: a failing test fails once, whatever markers it carries.

The `flaky_infra` marker and the one-rerun hook that backed it are gone, and so is the
`pytest-rerunfailures` dev dependency. Each node below runs in a child pytest (pytester) whose
own conftest reuses the REAL collection hook from `tests/conftest.py` and records, at collection
finish, every marker each node carries. What is pinned is that the shipped hook adds no marker
and that nothing reruns a planted failing test: the child runs with the rerun plugin switched
off (`-p no:rerunfailures`), so the result does not depend on whether a stale environment still
has it installed.

CI's one retry of a whole node block on another agent (the Jenkinsfile's twoTries) is not a test rerun:
it runs a stage's whole session again on another agent, and a stage that passes only there is reported as
retried in the CI summary and on the build page (tests/component/docs/test_jenkinsfile_gate_guard.py).
The mutation job does not run a failing test again either: the plain unmarked row also plants failing tests as a
mutation shard's covering tests, and its real clean pass (pytest, the shard command of ci/mutation.py) goes through
the shipped classifier and the Jenkinsfile's retry and audit path (`CLEAN_PASS_BODIES`).
"""
from __future__ import annotations

import errno
import html
import importlib.util
import json
import os
import re
import sys
from pathlib import Path

import pytest

pytest_plugins = ["pytester"]
# the gate runs these nodes, as it ran them below e2e
pytestmark = pytest.mark.gate

REPO = Path(__file__).resolve().parent.parent.parent

_TRACKED_BODY = (
    "    marker = Path('attempts.txt')\n"
    "    n = int(marker.read_text()) if marker.exists() else 0\n"
    "    marker.write_text(str(n + 1))\n"
    "    assert n >= {needed}, f'attempt {{n + 1}} fails'\n"
)

_RECORD_MARKERS = (
    "import json\n"
    "def pytest_collection_finish(session):\n"
    "    out = {item.name: [[m.name, dict(m.kwargs)] for m in item.iter_markers()]\n"
    "           for item in session.items}\n"
    "    open('markers.json', 'w').write(json.dumps(out))\n"
)


def _child(pytester, *, module_marks: str = "", class_marks: str = "",
           func_marks: str = "", in_class: bool = False, needed: int):
    """A child whose single node carries the given markers at each level."""
    body = _TRACKED_BODY.format(needed=needed)
    if in_class:
        node = f"{class_marks}class TestNode:\n{func_marks}    def test_node(self):\n"
        node += "".join("    " + line + "\n" for line in body.splitlines())
    else:
        node = f"{func_marks}def test_node():\n{body}"
    src = f"import pytest\nfrom pathlib import Path\n{module_marks}\n{node}"
    pytester.makeini("[pytest]\nmarkers =\n    docker: lane\n    browser: lane\n    nightly: lane\n")
    pytester.makeconftest(
        "import sys\n"
        f"sys.path.insert(0, {str(REPO)!r})\n"
        "from tests.conftest import pytest_collection_modifyitems  # noqa: F401\n"
        + _RECORD_MARKERS)
    pytester.makepyfile(test_child=src)
    return pytester.runpytest_subprocess(
        "-p", "no:cacheprovider", "-p", "no:xdist", "-p", "no:rerunfailures",
        "-W", "ignore::pytest.PytestUnknownMarkWarning", "-rR", "-q")


def _attempts(pytester) -> str:
    return (pytester.path / "attempts.txt").read_text()


def _flaky_markers(pytester) -> list[dict]:
    """The `flaky` marker arguments the node carries, in the order pytest sees them."""
    recorded = json.loads((pytester.path / "markers.json").read_text())
    return [kwargs for name, kwargs in recorded["test_node"] if name == "flaky"]


def _assert_failed_once_without_rerun(pytester, result) -> None:
    result.assert_outcomes(failed=1)
    assert "RERUN" not in result.stdout.str()
    assert "rerun" not in result.stdout.str().splitlines()[-1]
    assert _attempts(pytester) == "1"


# One child session per row: (case, child kwargs, the `flaky` marker arguments the node carries).
# A node's own `flaky` markers (direct, class, module) reach the plugin exactly as written: the hook
# neither puts a marker in front of them, nor widens, narrows or removes them. The child has the
# rerun plugin off, so each node also fails once, and is never rerun, whatever it carries.
CASES = [
    ("fail-once, retired marker",
     dict(needed=1, func_marks="@pytest.mark.flaky_infra\n"), []),
    ("fail-once, unmarked",
     dict(needed=1), []),
    ("fail-twice, retired marker runs once",
     dict(needed=2, func_marks="@pytest.mark.flaky_infra\n"), []),
    ("retired marker with a direct flaky marker: no marker in front",
     dict(needed=9, func_marks="@pytest.mark.flaky_infra\n@pytest.mark.flaky(reruns=5)\n"),
     [{"reruns": 5}]),
    ("decorator order does not matter",
     dict(needed=9, func_marks="@pytest.mark.flaky(reruns=5)\n@pytest.mark.flaky_infra\n"),
     [{"reruns": 5}]),
    ("inherited module flaky marker is left as written",
     dict(needed=9, module_marks="pytestmark = pytest.mark.flaky(reruns=4)\n",
          func_marks="@pytest.mark.flaky_infra\n"),
     [{"reruns": 4}]),
    ("inherited class flaky marker is left as written",
     dict(needed=9, in_class=True, class_marks="@pytest.mark.flaky(reruns=3)\n",
          func_marks="    @pytest.mark.flaky_infra\n"),
     [{"reruns": 3}]),
    ("retired marker inherited from the module grants no rerun and adds no marker",
     dict(needed=9, module_marks=(
         "pytestmark = [pytest.mark.flaky_infra, pytest.mark.flaky(reruns=6)]\n")),
     [{"reruns": 6}]),
    ("a zero-rerun flaky marker stays zero",
     dict(needed=1, func_marks="@pytest.mark.flaky_infra\n@pytest.mark.flaky(reruns=0)\n"),
     [{"reruns": 0}]),
    ("a flaky condition or error filter is left as written",
     dict(needed=1, func_marks=(
         "@pytest.mark.flaky_infra\n"
         "@pytest.mark.flaky(reruns=3, condition=False, only_rerun=['NeverRaised'])\n")),
     [{"reruns": 3, "condition": False, "only_rerun": ["NeverRaised"]}]),
    ("a delay in a flaky marker keeps that marker only",
     dict(needed=9, func_marks=(
         "@pytest.mark.flaky_infra\n@pytest.mark.flaky(reruns=4, reruns_delay=0)\n")),
     [{"reruns": 4, "reruns_delay": 0}]),
    ("an ordinary flaky marker without the retired marker is left as written",
     dict(needed=9, func_marks="@pytest.mark.flaky(reruns=2)\n"),
     [{"reruns": 2}]),
    ("an inherited flaky marker on an unmarked node is not widened or removed",
     dict(needed=9, module_marks="pytestmark = pytest.mark.flaky(reruns=3)\n"),
     [{"reruns": 3}]),
    ("a plain unmarked node in a class is never rerun",
     dict(needed=1, in_class=True), []),
]


# The mutation job's clean pass over a shard's covering tests, each body below a planted failing test of its own: what
# the shard exits with, the class and reason ci/failure_class.py gives it on the node, and whether the try runs again.
# A test's own report never speaks for the machine, whatever its traceback quotes (its source, a multi-line assertion
# or pytest.fail message, an exception's later message lines, a diff); an error the test raised, or a program's
# diagnostic in what it printed, does: the node's, run again on another node.
_EIO, _NOSPACE, _ROFS = (os.strerror(n) for n in (errno.EIO, errno.ENOSPC, errno.EROFS))
_TITLE = "+" * 35 + " Timeout " + "+" * 35  # pytest-timeout's thread-method title line
CLEAN_PASS_BODIES = {
    "a plain assertion": ("    assert 1 == 2\n", "test", "test-failure", ["test_case - assert 1 == 2"]),
    "a multi-line assertion message quoting an I/O error": (
        f"    rendered = 'step 1 ok\\nOSError: [Errno 5] {_EIO}\\nstep 3'\n"
        "    assert False, 'transcript:\\n' + rendered\n",
        "test", "test-failure", ["test_case - AssertionError: transcript:"]),
    "a diff whose context quotes a full disk": (
        f"    got = 'header\\nOSError: [Errno 28] {_NOSPACE}\\nfooter A'\n"
        f"    assert got == 'header\\nOSError: [Errno 28] {_NOSPACE}\\nfooter B'\n",
        "test", "test-failure", ["test_case - AssertionError: assert "]),
    "pytest.fail quoting a read-only file system": (
        f"    pytest.fail('log was:\\nOSError: [Errno 30] {_ROFS}')\n",
        "test", "test-failure", ["test_case - Failed: log was:"]),
    "an exception's later message line quoting an I/O error": (
        f"    raise RuntimeError('tool said:\\nOSError: [Errno 5] {_EIO}')\n",
        "test", "test-failure", ["test_case - RuntimeError: tool said:"]),
    # on CI the short test summary prints a message whole, as the test wrote it: its later lines read as anything
    "an assertion message quoting an indented summary entry with an I/O error": (
        f"    report = 'summary:\\n    FAILED test_archive.py::test_backup - OSError: [Errno 5] {_EIO}'\n"
        "    assert report == '', f'aggregated report differs:\\n{report}'\n",
        "test", "test-failure", ["test_case - AssertionError: aggregated report differs:"]),
    "an exception message whose later line reads as an unindented summary entry": (
        f"    raise RuntimeError('tool said:\\nERROR test_disk.py::t - OSError: [Errno 28] {_NOSPACE}')\n",
        "test", "test-failure", ["test_case - RuntimeError: tool said:"]),
    "an assertion message quoting a final count, then a program's full disk": (
        f"    assert False, 'log:\\n1 failed in 0.1s\\ntar: state.tar: Cannot write: {_NOSPACE}'\n",
        "test", "test-failure", ["test_case - AssertionError: log:"]),
    "pytest.fail quoting a report header, then a raised read-only file system": (
        f"    pytest.fail('log:\\n____ test_y ____\\nE   OSError: [Errno 30] {_ROFS}')\n",
        "test", "test-failure", ["test_case - Failed: log:"]),
    # the rule the multi-line rows share holds for the whole message: a one-line message that quotes the errno is the
    # test's own words too (pytest renders `Failed: OSError: ...`, an exception's own class in front of its message)
    "a one-line pytest.fail quoting an I/O error": (
        f"    pytest.fail('OSError: [Errno 5] {_EIO}')\n",
        "test", "test-failure", ["test_case - Failed: OSError: [Errno 5] " + _EIO]),
    "a one-line assertion subclass quoting an I/O error": (
        f"    raise ManifestMismatch('OSError: [Errno 5] {_EIO}')\n",
        "test", "test-failure", ["test_case - test_fixture.ManifestMismatch: OSError: [Errno 5] " + _EIO]),
    "a one-line exception named for an error quoting a full disk": (
        f"    raise ArchiveError('OSError: [Errno 28] {_NOSPACE}: state.json')\n",
        "test", "test-failure", ["test_case - test_fixture.ArchiveError: OSError: [Errno 28] " + _NOSPACE]),
    "a one-line pytest.fail quoting a program's full disk": (
        f"    pytest.fail(\"tar: state.tar: Cannot write: {_NOSPACE}\")\n",
        "test", "test-failure", ["test_case - Failed: tar: state.tar: Cannot write: " + _NOSPACE]),
    "a test's own OSError with words of its own": (
        f"    raise OSError(errno.ENOSPC, 'no room, says the test')\n",
        "test", "test-failure", ["test_case - OSError: [Errno 28] no room, says the test"]),
    "an assertion that wraps the machine's own EIO": (
        "    try:\n        raise OSError(errno.EIO, os.strerror(errno.EIO), 'state.json')\n"
        "    except OSError as exc:\n        raise AssertionError('state not saved') from exc\n",
        "infrastructure", "environment-error", []),
    "a real write to a full device": (
        "    with open('/dev/full', 'w') as full:\n        full.write('x' * 100)\n        full.flush()\n",
        "infrastructure", "no-space", []),
    "the machine's ENOSPC, raised by the test": (
        "    raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), 'state.json')\n",
        "infrastructure", "no-space", []),
    "a program's I/O error in the test's captured stderr": (
        f"    sys.stderr.write(\"dd: error writing '/dev/full': {_EIO}\\n\")\n    assert 1 == 0, 'dd failed'\n",
        "infrastructure", "environment-error", []),
    # a whole `+++ Timeout +++` line in a failed case's own text (its message, printed whole by pytest's short test
    # summary on CI, or what it printed) is the case's, not pytest-timeout's: the reason names the case and its message
    "pytest.fail comparing a transcript that holds pytest-timeout's title": (
        f"    transcript = 'collected 1 item\\n{_TITLE}\\nstack of test_slow'\n"
        "    pytest.fail('transcript differs:\\n' + transcript)\n",
        "test", "test-failure", ["test_case - Failed: transcript differs:"]),
    "an assertion subclass whose message holds pytest-timeout's title": (
        f"    raise ManifestMismatch('golden log differs:\\n{_TITLE}')\n",
        "test", "test-failure", ["test_case - test_fixture.ManifestMismatch: golden log differs:"]),
    "an assertion after the test printed pytest-timeout's title": (
        f"    print('{_TITLE}')\n    assert 1 == 2\n",
        "test", "test-failure", ["test_case - assert 1 == 2"]),
    # the shard's own stop line names the cause it found in what the pass raised: another failed case quoting a
    # different error in its assertion never changes the audit reason
    "the machine's EIO beside another case's assertion quoting a full disk": (
        "    raise OSError(errno.EIO, os.strerror(errno.EIO), 'state.json')\n\n\n"
        f"def test_other():\n    assert False, 'expected OSError: [Errno 28] {_NOSPACE}'\n",
        "infrastructure", "environment-error", ["input/output error"]),
    "the machine's ENOSPC beside another case's assertion quoting an I/O error": (
        "    raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), 'state.json')\n\n\n"
        f"def test_other():\n    assert False, 'tool said: {_EIO}'\n",
        "infrastructure", "no-space", ["no space left on device"]),
    "the machine's read-only file system beside another case's pytest.fail quoting a full disk": (
        "    raise OSError(errno.EROFS, os.strerror(errno.EROFS), 'state.json')\n\n\n"
        f"def test_other():\n    pytest.fail('tar: x: Cannot write: {_NOSPACE}')\n",
        "infrastructure", "environment-error", ["read-only file system"]),
    # the shard's stop line is read before the log is scanned for a line a test quoted: a genuine disk failure beside
    # another case's quoted pytest-timeout title or xdist node-down lines is the node's, retried, with its own cause
    "a real unbuffered write to a full device beside another case's pytest.fail comparing a transcript that holds "
    "pytest-timeout's title": (
        "    with open('/dev/full', 'wb', buffering=0) as full:\n        full.write(b'x')\n\n\n"
        f"def test_other():\n    saved = 'collected 1 item\\n{_TITLE}\\nstack of test_slow'\n"
        "    pytest.fail('transcript differs:\\n' + saved)\n",
        "infrastructure", "no-space", ["no space left on device"]),
    "the machine's read-only file system beside another case that printed pytest-timeout's title": (
        "    raise OSError(errno.EROFS, os.strerror(errno.EROFS), 'state.json')\n\n\n"
        f"def test_other():\n    print('{_TITLE}')\n    assert 1 == 2\n",
        "infrastructure", "environment-error", ["read-only file system"]),
    # only the shard's own exit says its stop line is its own: a pass that failed on its cases and quoted one is theirs
    "an assertion quoting the shard's stop line for a full disk": (
        "    assert False, 'log:\\nmutation.py: infrastructure failure: no space left on device: [Errno 28] x'\n",
        "test", "test-failure", ["test_case - AssertionError: log:"]),
    "the machine's EIO beside another case that printed xdist's node-down lines": (
        "    raise OSError(errno.EIO, os.strerror(errno.EIO), 'state.json')\n\n\n"
        "def test_other():\n    for n in range(4):\n        print(f'[gw{n}] node down: Not properly terminated')\n"
        "    assert 1 == 2\n",
        "infrastructure", "environment-error", ["input/output error"]),
}
CLEAN_PASS_ROW = "fail-once, unmarked"


def _pipeline():
    """tests/component/docs/test_mutation_pipeline.py's model of the mutation Jenkinsfile's audit (failed_try_audit)
    and of its classifyFailure call (_classifier_line), with ci/mutation.py as that module loads it."""
    path = REPO / "tests" / "component" / "docs" / "test_mutation_pipeline.py"
    spec = importlib.util.spec_from_file_location("mutation_pipeline_model", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _real_clean_pass(pipeline, where: Path, monkeypatch, capsys, body: str,
                     covering: str | None = None) -> tuple[int, Path]:
    """`ci/mutation.py shard` over a lane whose one covering test is `body`, in a planted module of its own root: the
    clean pass is the shard's own, a real pytest. Returns the shard's status and the node's workspace (its lane log
    in .tries, its tree in .lanes/<lane>/src, where the Jenkinsfile's classifier finds the pass's junit)."""
    mutation = pipeline.mutation
    root, ws = where / "repo", where / "ws"
    (root / "tests" / "unit").mkdir(parents=True)
    (root / "tests" / "data" / "layers").mkdir(parents=True)  # the shard reads its areas from the root's table
    for name in ("area-table.json",):
        (root / "tests" / "data" / "layers" / name).write_text((REPO / "tests" / "data" / "layers" / name).read_text())
    (root / "tests" / "unit" / "test_fixture.py").write_text(
        "import errno, os, sys\nimport pytest\n\n\nclass ManifestMismatch(AssertionError):\n    pass\n\n\n"
        f"class ArchiveError(Exception):\n    pass\n\n\ndef test_case():\n{body}")
    out = ws / ".lanes" / "mutation-spend-01" / "src" / "mutation" / "spend"
    (out / "mutants" / "src").mkdir(parents=True)
    mutants = [{"id": f"ralphd.engine.pricing.x_cost__mutmut_{i}", "file": "src/ralphd/engine/pricing.py",
                "function": "x_cost", "line": i, "string_literal": False} for i in range(1, 3)]
    (out / "manifest.json").write_text(json.dumps({"area": "spend", "mutants": mutants}))
    (out / "mutants" / "mutmut-stats.json").write_text(json.dumps({
        "tests_by_mangled_function_name": {"ralphd.engine.pricing.x_cost": [
            f"tests/unit/test_fixture.py::{name}" for name in ([covering] if covering else _tests_of(body))]},
        "duration_by_test": {}, "stats_time": 0}))
    monkeypatch.setattr(mutation, "shard_memory", lambda: (8 * 2**30, "MemAvailable"))
    monkeypatch.setattr(mutation.shutil, "disk_usage", lambda path: type("Usage", (), {"free": 500 * 2**30})())
    capsys.readouterr()
    status = mutation.main(["shard", "--root", str(root), "--out", str(out), "--start", "0", "--count", "2",
                            "--result", str(out.parent / "shards" / "result.json")])
    seen = capsys.readouterr()
    (ws / ".tries").mkdir()
    (ws / ".tries" / "mutation-spend-01.log").write_text(seen.out + seen.err)
    return status, ws


def _tests_of(body: str) -> list[str]:
    """The covering tests of a body: `test_case`, and each further test function the body defines after it."""
    return ["test_case", *re.findall(r"^def (test_\w+)\(", body, re.MULTILINE)]


def check_a_failing_clean_pass_is_not_run_again_unless_the_machine_failed_it(tmp_path_factory, monkeypatch, capsys):
    pipeline = _pipeline()
    text = pipeline.JENKINSFILE.read_text()
    # pytest prints a failure's whole message in its short test summary on CI (`CI` or `BUILD_NUMBER` set), where the
    # job runs, and only its first line elsewhere: each body runs both ways
    for (name, (body, cls, reason, says)), on_ci in [(row, ci) for row in CLEAN_PASS_BODIES.items() for ci in (0, 1)]:
        name = f"{name}, {'on' if on_ci else 'off'} CI"
        with monkeypatch.context() as patch:
            for variable in ("CI", "BUILD_NUMBER"):
                patch.delenv(variable, raising=False)
            if on_ci:
                patch.setenv("CI", "true")
            status, ws = _real_clean_pass(pipeline, tmp_path_factory.mktemp("clean-pass"), patch, capsys, body)
            line = pipeline._classifier_line(text, ws, status, patch, capsys)
        got = pipeline.failed_try_audit(text, node="node-a", classifier=("printed", line),
                                        error=f"hudson.AbortException: script returned exit code {status}")
        assert got["row"][4:6] == [got["cls"], got["reason"]], (name, got["row"])
        # reportRetries puts the same class and reason in the build's log and on its page (the build summary)
        assert "\t".join(got["row"]) in got["log"].splitlines(), (name, got["log"])
        assert f" / {got['cls']} / {html.escape(got['reason'], quote=False)} / 1 / " in got["summary"], (name, got)
        if cls == "test":
            assert status == pipeline.mutation.CLEAN_PASS_FAILED_EXIT, (name, status, line)
            assert (got["cls"], got["excluded"], got["runs_again"]) == ("test", False, False), (name, got)
            n = len(_tests_of(body))
            assert got["reason"].startswith(f"test-failure: {n} of {n} test cases failed ("), (name, got["reason"])
            assert all(piece in got["reason"] for piece in says), (name, got["reason"])
            assert ("[Errno" in "".join(says) or "[Errno" not in got["reason"]) and got["next_request_takes_node"], (name, got)
        else:
            assert status == pipeline.mutation.INFRASTRUCTURE_EXIT, (name, status, line)
            assert (got["cls"], got["reason"].split(":")[0], got["runs_again"]) == (cls, reason, True), (name, got)
            assert all(piece in got["reason"].lower() for piece in says), (name, got["reason"])


def check_a_clean_pass_pytest_refused_is_a_refused_request_whatever_the_body_quotes(tmp_path_factory, monkeypatch, capsys):
    """The tool's own refusal (a covering test that does not exist: pytest's usage error, exit 4, no failed case) is
    status 2, `refused/request-refused`, not run again: it is neither the machine's nor a failed test case."""
    pipeline = _pipeline()
    text = pipeline.JENKINSFILE.read_text()
    status, ws = _real_clean_pass(pipeline, tmp_path_factory.mktemp("refused"), monkeypatch, capsys,
                                  f"    pytest.fail('OSError: [Errno 5] {_EIO}')\n", covering="test_does_not_exist")
    line = pipeline._classifier_line(text, ws, status, monkeypatch, capsys)
    got = pipeline.failed_try_audit(text, node="node-a", classifier=("printed", line),
                                    error=f"hudson.AbortException: script returned exit code {status}")
    assert status == 2 and (got["cls"], got["reason"].split(":")[0], got["runs_again"], got["excluded"]) == (
        "refused", "request-refused", False, False), (status, got)


@pytest.mark.parametrize("case,child,markers", CASES, ids=[case for case, _c, _m in CASES])
def test_a_planted_failing_node_fails_once_and_its_flaky_markers_reach_the_plugin_as_written(
        pytester, case, child, markers, tmp_path_factory, monkeypatch, capsys):
    result = _child(pytester, **child)
    _assert_failed_once_without_rerun(pytester, result)
    assert _flaky_markers(pytester) == markers
    if case == CLEAN_PASS_ROW:
        check_a_failing_clean_pass_is_not_run_again_unless_the_machine_failed_it(tmp_path_factory, monkeypatch, capsys)
        check_a_clean_pass_pytest_refused_is_a_refused_request_whatever_the_body_quotes(tmp_path_factory, monkeypatch, capsys)
