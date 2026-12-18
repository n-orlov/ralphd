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
The mutation job does not run a failing test again either: a shard's failing clean pass (a real pytest, the shard
command of ci/mutation.py) goes through the shipped classifier and the Jenkinsfile's own twoTries and reportRetries,
run as Groovy (`check_a_failing_clean_pass_is_not_run_again_unless_the_machine_failed_it`, below), and a mutant's own
run is read from the exceptions its real pytest raised, never from its report's words
(`check_a_mutant_run_is_unscored_when_its_pytest_raised_the_machines_own_error_and_scored_when_a_report_only_quotes_it`,
run with it). A failing clean pass
is the plain unmarked row's: the pass itself is the shard's own real pytest; the Jenkinsfile's own code (everything
before its `pipeline {`) runs as Groovy in a throwaway container of a pinned Groovy image, its `shardBranch` (so
`twoTries`, `classifiedTry` and `classifyFailure`) with the failed lane step and `reportRetries` after it, with only
Jenkins' steps stubbed (`tests/data/mutation_jenkinsfile/stubs.groovy`: node placement, a shell step, a file written,
a summary added). The shell step of the classifier goes to this module, which runs `ci/failure_class.py` with the
arguments the Jenkinsfile built, in the workspace of the pass. What is asserted is what the Groovy put on record:
retried.tsv, the build's log and the summary the build page shows, the nodes it asked for, the nodes it excluded.
"""
from __future__ import annotations

import errno
import html
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
from tests.event_wait import scaled

pytest_plugins = ["pytester"]
# the gate runs these nodes, as it ran them below e2e
pytestmark = pytest.mark.gate

REPO = Path(__file__).resolve().parent.parent.parent
GROOVY_DIR = REPO / "tests" / "data" / "mutation_jenkinsfile"
# the Groovy runtime of the harness, by digest (an index of both architectures the agents run)
GROOVY_IMAGE = "groovy:4.0-jdk17@sha256:ce82753885385c54319fb6375a278e5740c3c15de13fc0102e304afaa0daca79"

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


CLEAN_PASS_ROW = "fail-once, unmarked"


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


def _mutation():
    """ci/mutation.py, as the shard's own `main`."""
    spec = importlib.util.spec_from_file_location("mutation_for_clean_pass", REPO / "ci" / "mutation.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _failure_class():
    spec = importlib.util.spec_from_file_location("failure_class_for_clean_pass", REPO / "ci" / "failure_class.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _real_clean_pass(mutation, where: Path, monkeypatch, capsys, body: str,
                     covering: str | None = None, module: str | None = None) -> tuple[int, Path]:
    """`ci/mutation.py shard` over a lane whose one covering test is `body`, in a planted module of its own root: the
    clean pass is the shard's own, a real pytest. Returns the shard's status and the node's workspace (its lane log
    in .tries, its tree in .lanes/<lane>/src, where the Jenkinsfile's classifier finds the pass's junit). With `module`
    the fixture's whole test module is that source (and `covering` names its tests), not the `test_case` of `body`;
    the shard then goes on to run its two mutants, each in a real pytest, and writes its result beside the lane's."""
    root, ws = where / "repo", where / "ws"
    (root / "tests" / "unit").mkdir(parents=True)
    (root / "tests" / "data" / "layers").mkdir(parents=True)  # the shard reads its areas from the root's table
    for name in ("area-table.json",):
        (root / "tests" / "data" / "layers" / name).write_text((REPO / "tests" / "data" / "layers" / name).read_text())
    (root / "tests" / "unit" / "test_fixture.py").write_text(
        module if module is not None else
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


# the junit id of a body's own failing case: tests/unit/test_fixture.py's `test_case`, as the shard's pytest names it
CLEAN_PASS_CASE = "tests.unit.test_fixture::test_case"


def _tests_of(body: str) -> list[str]:
    """The covering tests of a body: `test_case`, and each further test function the body defines after it."""
    return ["test_case", *re.findall(r"^def (test_\w+)\(", body, re.MULTILINE)]


def _classifier_argv(script: str) -> list[str]:
    """The arguments of `ci/failure_class.py` in the shell step the Jenkinsfile's classifyFailure ran."""
    words = shlex.split(script)
    at = words.index("ci/failure_class.py")
    return words[at + 1:]


def _run_groovy(scenarios: list[dict], workspaces: dict[str, Path], tmp_path: Path, monkeypatch, capsys) -> dict[str, dict]:
    """The Jenkinsfile's code over each scenario, in one container of the Groovy image: its results by scenario id.
    The container gets the files by `docker cp` (a path of this process is no path of the daemon's host), and asks
    this process, one line each way, to run the classifier of every shell step that names it."""
    work = tmp_path / "groovy"
    work.mkdir()
    jenkinsfile = (REPO / "ci" / "mutation.Jenkinsfile").read_text()
    (work / "Jenkinsfile").write_text(jenkinsfile)
    for name in ("stubs.groovy", "run.groovy"):
        (work / name).write_text((GROOVY_DIR / name).read_text())
    (work / "scenarios.json").write_text(json.dumps(scenarios))
    labels = ["--label", "ralphd.role=sibling"]
    if os.environ.get("RALPHD_RUN_ID"):
        labels += ["--label", f"ralphd.run={os.environ['RALPHD_RUN_ID']}"]
    made = subprocess.run(
        ["docker", "create", "-i", "--network", "none", "-e", "HOME=/tmp", *labels, GROOVY_IMAGE,
         "groovy", "/p/run.groovy", "/p/Jenkinsfile", "/p/stubs.groovy", "/p/scenarios.json"],
        capture_output=True, text=True, timeout=scaled(900))
    assert made.returncode == 0, made.stderr
    container = made.stdout.strip().splitlines()[-1]
    fc = _failure_class()
    results: dict[str, dict] = {}
    seen: list[str] = []
    try:
        copied = subprocess.run(["docker", "cp", str(work), f"{container}:/p"], capture_output=True, text=True,
                                timeout=scaled(120))
        assert copied.returncode == 0, copied.stderr
        proc = subprocess.Popen(["docker", "start", "-a", "-i", container], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8")
        for line in proc.stdout:
            kind, _, payload = line.rstrip("\n").partition("\t")
            if kind == "CLASSIFY":
                ask = json.loads(payload)
                ws = workspaces[ask["id"]]
                for path, text in ask["files"].items():
                    if path.startswith(".tries/"):
                        (ws / path).write_text(text)
                monkeypatch.chdir(ws)
                capsys.readouterr()
                assert fc.main(_classifier_argv(ask["script"])) == 0, ask
                proc.stdin.write(json.dumps(capsys.readouterr().out) + "\n")
                proc.stdin.flush()
            elif kind == "RESULT":
                found = json.loads(payload)
                results[found["id"]] = found
            else:
                seen.append(line.rstrip("\n"))
        assert proc.wait() == 0, "\n".join(seen[-40:])
    finally:
        subprocess.run(["docker", "rm", "-f", container], capture_output=True, text=True, timeout=scaled(60))
    assert seen[-1:] == ["DONE"], "\n".join(seen[-40:])
    assert sorted(results) == sorted(s["id"] for s in scenarios), seen
    return results


def _shard_nodes(result: dict) -> list[str]:
    """The nodes the shard's own requests were placed on, in order (the record's node requests ask for the agent label)."""
    return [p["node"] for p in result["placed"] if "mutation-class" in p["label"]]


def _record(result: dict) -> tuple[list[str], list[str]]:
    """The failed try on the record of one scenario: its retried.tsv row's fields, and the log's lines."""
    rows = [line.split("\t") for line in result["tsv"].splitlines()]
    assert len(rows) == 1, (result["id"], result["tsv"])
    log = [line for entry in result["log"] for line in entry.splitlines()]
    return rows[0], log


def check_a_failing_clean_pass_is_not_run_again_unless_the_machine_failed_it(tmp_path_factory, monkeypatch, capsys):
    """Run through the Jenkinsfile's own twoTries and reportRetries (see the module's docstring): a pass that failed
    on its cases is class `test` with its case and reason in retried.tsv, the build's log and the build page's
    summary, run once and no node kept out; a pass the machine failed is run again on the other node; the tool's
    refusal (a request pytest cannot serve, status 2) is `refused`, not run again."""
    mutation = _mutation()
    # pytest prints a failure's whole message in its short test summary on CI (`CI` or `BUILD_NUMBER` set), where the
    # job runs, and only its first line elsewhere: each body runs both ways
    rows = [(f"{name}, {'on' if on_ci else 'off'} CI", spec, on_ci)
            for name, spec in CLEAN_PASS_BODIES.items() for on_ci in (0, 1)]
    scenarios, workspaces, passes = [], {}, {}
    for name, (body, cls, reason, says), on_ci in rows:
        with monkeypatch.context() as patch:
            for variable in ("CI", "BUILD_NUMBER"):
                patch.delenv(variable, raising=False)
            if on_ci:
                patch.setenv("CI", "true")
            status, ws = _real_clean_pass(mutation, tmp_path_factory.mktemp("clean-pass"), patch, capsys, body)
        workspaces[name] = ws
        passes[name] = status
        scenarios.append({"id": name, "status": status, "secondPasses": cls != "test"})
    refused = "the tool's own refusal"
    with monkeypatch.context() as patch:
        status, ws = _real_clean_pass(mutation, tmp_path_factory.mktemp("refused"), patch, capsys,
                                      f"    pytest.fail('OSError: [Errno 5] {_EIO}')\n", covering="test_does_not_exist")
    workspaces[refused], passes[refused] = ws, status
    scenarios.append({"id": refused, "status": status, "secondPasses": False})

    results = _run_groovy(scenarios, workspaces, tmp_path_factory.mktemp("groovy-run"), monkeypatch, capsys)

    for name, (body, cls, reason, says), _on_ci in rows:
        result, status = results[name], passes[name]
        row, log = _record(result)
        stage, node, retry, error, got_cls, got_reason, attempt, excluded = row
        context = (name, row, result["summary"])
        assert (stage, node, got_cls, attempt, excluded) == ("spend-01", "node-a", cls, "1", ""), context
        assert error.endswith(f"script returned exit code {status}"), context
        # reportRetries puts the same row in the build's log, and the same class and reason on the build's page
        assert "\t".join(row) in log, (name, log)
        assert len(result["summary"]) == 1, context
        assert f" / {cls} / {html.escape(got_reason, quote=False)} / 1 / " in result["summary"][0], context
        assert result["excluded"] == [], context
        if cls == "test":
            assert status == mutation.CLEAN_PASS_FAILED_EXIT, (name, status)
            # run once, on the one node it asked for, and not run again
            assert (retry, result["lanes"], _shard_nodes(result)) == ("", 1, ["node-a"]), context
            assert result["threw"].endswith(f"exit code {status}"), context
            n = len(_tests_of(body))
            # the reason names the failed case by its own junit id, the fixture's module and function, first
            assert got_reason.startswith(f"test-failure: {n} of {n} test cases failed ({CLEAN_PASS_CASE} - "), context
            for piece in says:
                assert piece.startswith("test_case - "), piece
                named = f"({CLEAN_PASS_CASE}{piece[len('test_case'):]}"
                assert named in got_reason and html.escape(named, quote=False) in result["summary"][0], (named, context)
            assert ("[Errno" in "".join(says) or "[Errno" not in got_reason), context
        else:
            assert status == mutation.INFRASTRUCTURE_EXIT, (name, status)
            assert got_reason.split(":")[0] == reason, context
            for piece in says:
                assert piece in got_reason.lower() and piece in result["summary"][0].lower(), (piece, context)
            # run again on the other node, which passed
            assert (retry, result["lanes"], _shard_nodes(result)) == ("node-b", 2, ["node-a", "node-b"]), context
            assert result["threw"] is None, context

    result, status = results[refused], passes[refused]
    row, log = _record(result)
    assert status == 2, status
    assert (row[4], row[5].split(":")[0], row[2], row[7]) == ("refused", "request-refused", "", ""), row
    assert (result["lanes"], _shard_nodes(result), result["excluded"]) == (1, ["node-a"], []), result
    assert "\t".join(row) in log and " / refused / request-refused" in result["summary"][0], (log, result["summary"])


# A mutant's own run is read like the clean pass: from the exceptions its pytest was handed, never from the words of
# its reports. Each module below passes its clean pass (the fixture acts only when MUTANT_UNDER_TEST names a mutant)
# and fails each of the shard's two mutant runs, a real pytest, by what the row says.
_MUTANT_FIXTURE_HEAD = (
    "import errno, os\nimport pytest\n\nMUTANT = bool(os.environ.get('MUTANT_UNDER_TEST'))\n\n\n"
    "def full_device():\n    with open('/dev/full', 'wb', buffering=0) as full:\n        full.write(b'x')\n\n\n")
# an error of the test's own with an optional field named like an exception group's `exceptions`: not a group
_PUBLISH_ERROR = (
    "class SnapshotPublishError(Exception):\n    def __init__(self, message, exceptions=None):\n"
    "        super().__init__(message)\n        self.exceptions = exceptions\n\n\n")
_MUTANT_RUNS: dict[str, tuple[str, str]] = {
    # the machine's own failure, however pytest groups or chains it, in setup, call or teardown: suspicious, unscored
    "two teardown fixtures that write to a full device (pytest groups their errors)": (
        "@pytest.fixture\ndef first():\n    yield\n    if MUTANT:\n        full_device()\n\n\n"
        "@pytest.fixture\ndef second():\n    yield\n    if MUTANT:\n        full_device()\n\n\n"
        "def test_case(first, second):\n    assert True\n", "suspicious"),
    "one teardown fixture that writes to a full device": (
        "@pytest.fixture\ndef only():\n    yield\n    if MUTANT:\n        full_device()\n\n\n"
        "def test_case(only):\n    assert True\n", "suspicious"),
    "a setup fixture that writes to a full device": (
        "@pytest.fixture\ndef only():\n    if MUTANT:\n        full_device()\n\n\n"
        "def test_case(only):\n    assert True\n", "suspicious"),
    "an assertion that wraps the machine's own EIO (chained)": (
        "def test_case():\n    if MUTANT:\n        try:\n"
        "            raise OSError(errno.EIO, os.strerror(errno.EIO), 'state.json')\n"
        "        except OSError as exc:\n            raise AssertionError('state not saved') from exc\n", "suspicious"),
    "an exception group that holds the machine's own EROFS (grouped, in the call)": (
        "def test_case():\n    if MUTANT:\n"
        "        raise ExceptionGroup('saves', [ValueError('x'), OSError(errno.EROFS, os.strerror(errno.EROFS))])\n",
        "suspicious"),
    "a setup fixture that turns the machine's own ENOSPC into an error of its own (from None)": (
        "@pytest.fixture\ndef only():\n    if MUTANT:\n        try:\n            full_device()\n"
        "        except OSError:\n            raise RuntimeError('could not prepare the store') from None\n\n\n"
        "def test_case(only):\n    assert True\n", "suspicious"),
    "a teardown fixture that turns the machine's own ENOSPC into an error with an `exceptions=None` field (chained)": (
        _PUBLISH_ERROR + "@pytest.fixture\ndef only():\n    yield\n    if MUTANT:\n        try:\n            full_device()\n"
        "        except OSError as exc:\n            raise SnapshotPublishError('publish failed') from exc\n\n\n"
        "def test_case(only):\n    assert True\n", "suspicious"),
    "two teardown fixtures that each wrap the machine's own ENOSPC that way (grouped, then chained)": (
        _PUBLISH_ERROR + "def publish():\n    try:\n        full_device()\n    except OSError as exc:\n"
        "        raise SnapshotPublishError('publish failed', exceptions=['disk']) from exc\n\n\n"
        "@pytest.fixture\ndef first():\n    yield\n    if MUTANT:\n        publish()\n\n\n"
        "@pytest.fixture\ndef second():\n    yield\n    if MUTANT:\n        publish()\n\n\n"
        "def test_case(first, second):\n    assert True\n", "suspicious"),
    "a call that raises such an error while handling the machine's own ENOSPC (its context)": (
        _PUBLISH_ERROR + "def test_case():\n    if MUTANT:\n        try:\n            full_device()\n"
        "        except OSError:\n            raise SnapshotPublishError('publish failed', exceptions=3)\n", "suspicious"),
    # what a report says is never the machine's: a kill
    "an error with an `exceptions=None` field whose message only quotes a full disk": (
        _PUBLISH_ERROR + "def test_case():\n    if MUTANT:\n"
        f"        raise SnapshotPublishError('OSError: [Errno 28] {os.strerror(errno.ENOSPC)}')\n", "killed"),
    "an assertion that quotes an I/O error": (
        f"def test_case():\n    assert not MUTANT, 'OSError: [Errno 5] {os.strerror(errno.EIO)}'\n", "killed"),
    "a teardown assertion that quotes a full disk": (
        "@pytest.fixture\ndef only():\n    yield\n    assert not MUTANT, "
        f"'tar: x: Cannot write: {os.strerror(errno.ENOSPC)}'\n\n\n"
        "def test_case(only):\n    assert True\n", "killed"),
    "an AssertionError of the test's own whose message quotes an I/O error": (
        "class ArchiveError(AssertionError):\n    pass\n\n\n"
        f"def test_case():\n    if MUTANT:\n        raise ArchiveError('OSError: [Errno 5] {os.strerror(errno.EIO)}')\n",
        "killed"),
    "a test's own OSError with words of its own": (
        "def test_case():\n    if MUTANT:\n        raise OSError(errno.ENOSPC, 'no room, says the test')\n", "killed"),
}


def check_a_mutant_run_is_unscored_when_its_pytest_raised_the_machines_own_error_and_scored_when_a_report_only_quotes_it(
        tmp_path_factory, monkeypatch, capsys):
    """The shard's real clean pass and two real mutant runs over each planted module of `_MUTANT_RUNS`: a run whose
    exceptions include the machine's own `OSError` (errno ENOSPC, EIO, EROFS, ... with the C library's words), grouped
    by pytest or chained, in setup, call or teardown, is archived `suspicious`, listed under `infrastructure` and
    gives the merged result n=0; a run that only quotes the errno in an assertion's message is a kill. `ci/mutation.py
    run`, one mutant with no scratch, reads each the same way."""
    mutation = _mutation()
    for name, (source, outcome) in _MUTANT_RUNS.items():
        with monkeypatch.context() as patch:
            status, ws = _real_clean_pass(mutation, tmp_path_factory.mktemp("mutant-run"), patch, capsys, "",
                                          covering="test_case", module=_MUTANT_FIXTURE_HEAD + source)
        assert status == 0, (name, capsys.readouterr().out)
        shard = json.loads((ws / ".lanes" / "mutation-spend-01" / "src" / "mutation" / "shards" / "result.json")
                           .read_text())
        ids = [m["id"] for m in shard["mutants"]]
        assert [m["outcome"] for m in shard["mutants"]] == [outcome] * 2, (name, shard["mutants"])
        merged = mutation.merge_results([shard])
        got = (merged["n"], merged["killed"], merged["suspicious"], merged["score"])
        if outcome == "suspicious":
            assert shard["infrastructure"] == sorted(ids), name
            assert got == (0, 0, 2, None), (name, got)
        else:
            assert shard["infrastructure"] == [], name
            assert got == (2, 2, 0, 100.0), (name, got)
        # the same mutant through `ci/mutation.py run`, which has no scratch: its log and evidence are temporary
        # files, and the evidence is read before they go, so it decides the run exactly as it does in the shard
        out = ws / ".lanes" / "mutation-spend-01" / "src" / "mutation" / "spend"
        capsys.readouterr()
        assert mutation.main(["run", "--root", str(ws.parent / "repo"), "--out", str(out), "--mutant", ids[0]]) == 0
        printed = capsys.readouterr().out
        expected = "infrastructure" if outcome == "suspicious" else "killed"
        assert f"{ids[0]}: {expected}" in printed, (name, printed)


# the plain unmarked row also runs a failing clean pass through the Jenkinsfile as Groovy in a docker container: it is
# a `docker` node (the lane's bound covers pulling the pinned image), run by the gate's e2e shards with the others
ROWS = [pytest.param(case, child, markers, id=case,
                     marks=pytest.mark.docker if case == CLEAN_PASS_ROW else ())
        for case, child, markers in CASES]


@pytest.mark.parametrize("case,child,markers", ROWS)
def test_a_planted_failing_node_fails_once_and_its_flaky_markers_reach_the_plugin_as_written(
        pytester, case, child, markers, tmp_path_factory, monkeypatch, capsys):
    result = _child(pytester, **child)
    _assert_failed_once_without_rerun(pytester, result)
    assert _flaky_markers(pytester) == markers
    if case == CLEAN_PASS_ROW:
        check_a_failing_clean_pass_is_not_run_again_unless_the_machine_failed_it(tmp_path_factory, monkeypatch, capsys)
        check_a_mutant_run_is_unscored_when_its_pytest_raised_the_machines_own_error_and_scored_when_a_report_only_quotes_it(
            tmp_path_factory, monkeypatch, capsys)
