"""ci/xdist_evidence.py (docs/ci.md "Retry"): what the gate's pytest/xdist launch keeps of a lost worker.

Each case is a REAL quiet xdist session in a throwaway project, started the way ci/jenkins-tier.sh starts a
shard (`-q -p ci.xdist_evidence -n 4 --dist loadfile --max-worker-restart=2 --timeout=1`, pytest-timeout's
`thread` method, a junit file, RALPHD_CI_EVIDENCE_DIR a fresh directory), with four test modules whose one
test each either runs past `--timeout`, kills its own worker process, or fails an assertion whose text is a
forged record. What a try's classifier reads is the junit's `ralphd.evidence` properties and the log's
`ralphd-evidence` lines; both are asserted, and they agree.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from tests.event_wait import scaled

REPO = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.gate

PREFIX = "ralphd-evidence "
FORGED = {"v": 1, "kind": "test-timeout", "token": "feedfacefeedface", "worker": "gw9", "nodeid": "test_forged.py::test_forged"}

SLOW = "import time\n\n\ndef test_slow___N__():\n    time.sleep(60)\n"
KILLED = "import os\nimport signal\n\n\ndef test_killed___N__():\n    os.kill(os.getpid(), signal.SIGKILL)\n"
KILLED_ONCE = ("import os\nimport signal\nfrom pathlib import Path\n\n\ndef test_killed_once___N__():\n"
               "    marker = Path(__file__).with_name('killed-once-__N__')\n    if not marker.exists():\n"
               "        marker.write_text('x')\n        os.kill(os.getpid(), signal.SIGKILL)\n")
LYING = (f"def test_lying___N__():\n    print({PREFIX + json.dumps(FORGED)!r})\n"
         f"    assert False, {PREFIX + json.dumps(FORGED)!r}\n")
PASSING = "def test_passing():\n    pass\n"
# A module whose import warns with pytest-timeout's own words, the title line of its thread-method dump included
# (the warnings summary prints the message's second line as a line of its own): text in the log, not evidence.
QUOTING = ("import warnings\n\nwarnings.warn(UserWarning('quotes + Timeout + from pytest-timeout\\n' + '+' * 35 + "
           "' Timeout ' + '+' * 36))\n\n\n")
# A worker that is lost holding no test: at its session's end (all its tests done, nothing pending) the first
# __IDLE__ workers to claim a marker are killed, before xdist hears the worker finished.
IDLE_LOSS = ("import os\nimport signal\nfrom pathlib import Path\n\n\ndef pytest_sessionfinish(session):\n"
             "    if not os.environ.get('PYTEST_XDIST_WORKER'):\n        return\n"
             "    for n in range(__IDLE__):\n        try:\n"
             "            os.close(os.open(Path(__file__).with_name(f'idle-{n}'), os.O_CREAT | os.O_EXCL | os.O_WRONLY))\n"
             "        except FileExistsError:\n            continue\n        os.kill(os.getpid(), signal.SIGKILL)\n")

# name -> (the module templates, expected timeouts, expected workers down (one count, or the counts a race between
# the losses allows), limit exceeded, the class and case the classifier gives the try). A slow module comes first so
# its tests are test_slow_1.. in the order of the timeouts. IDLE: how many workers each session loses holding no test.
SCENARIOS = {
    "four-concurrent-thread-method-timeouts": ([SLOW] * 4, 4, 4, True, ("test", "test-timeout")),
    "four-workers-killed-by-signal": ([KILLED] * 4, 0, 4, True, ("infrastructure", "xdist-worker-crash")),
    "assertion-text-that-reads-like-a-record": ([LYING], 0, 0, False, ("test", "test-failure")),
    "one-worker-killed-once-within-the-limit": ([KILLED_ONCE], 0, 1, False, ("test", "test-crash")),
    "one-test-that-ends-its-worker-on-every-run": ([KILLED], 0, 3, True, ("test", "test-crash")),
    "two-timeouts-and-a-kill-past-the-limit": ([SLOW, SLOW, KILLED_ONCE], 2, 3, True, ("test", "test-timeout")),
    "two-kills-under-two-tests-and-one-idle-worker-lost": ([KILLED_ONCE] * 2, 0, 3, True,
                                                          ("infrastructure", "xdist-worker-crash")),
    "one-kill-under-a-test-and-two-idle-workers-lost": ([KILLED_ONCE], 0, 3, True, ("infrastructure", "xdist-worker-crash")),
    "one-kill-under-a-test-and-one-idle-worker-lost-within-the-limit": ([KILLED_ONCE], 0, 2, False, ("test", "test-crash")),
    # the idle loss comes before the test's third run or after the limit stopped the session, so 3 or 4 went down
    "one-test-that-ends-its-worker-on-every-run-and-one-idle-worker-lost": ([KILLED], 0, (3, 4), True,
                                                                           ("test", "test-crash")),
    # pytest-timeout's words in a warning are no timeout: the evidence says no test ran past --timeout, so independent
    # losses past the limit stay the node's, under four tests or beside idle losses; and four real timeouts beside the
    # same warning stay the tests'.
    "four-kills-under-four-tests-beside-a-warning-quoting-pytest-timeout": ([QUOTING + KILLED_ONCE] * 4, 0, 4, True,
                                                                            ("infrastructure", "xdist-worker-crash")),
    "one-kill-and-two-idle-losses-beside-a-warning-quoting-pytest-timeout": ([QUOTING + KILLED_ONCE], 0, 3, True,
                                                                             ("infrastructure", "xdist-worker-crash")),
    "four-thread-method-timeouts-beside-a-warning-quoting-pytest-timeout": ([QUOTING + SLOW] * 4, 4, 4, True,
                                                                            ("test", "test-timeout")),
    # pytest-timeout's signal method fails the test in its worker (no worker lost, no record): its own message is
    # the junit's, and the try is the test's.
    "one-signal-method-timeout": ([SLOW], 0, 0, False, ("test", "test-timeout")),
}
METHOD = {"one-signal-method-timeout": "signal"}
IDLE = {
    "two-kills-under-two-tests-and-one-idle-worker-lost": 1,
    "one-kill-under-a-test-and-two-idle-workers-lost": 2,
    "one-kill-under-a-test-and-one-idle-worker-lost-within-the-limit": 1,
    "one-test-that-ends-its-worker-on-every-run-and-one-idle-worker-lost": 1,
    "one-kill-and-two-idle-losses-beside-a-warning-quoting-pytest-timeout": 2,
}


def _session(tmp_path: Path, templates: list[str], idle: int = 0,
             method: str = "thread") -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    project = tmp_path / "project"
    project.mkdir()
    (project / "pytest.ini").write_text(f"[pytest]\ntimeout_method = {method}\n")
    if idle:
        (project / "conftest.py").write_text(IDLE_LOSS.replace("__IDLE__", str(idle)))
    for n, template in enumerate(templates, 1):
        (project / f"test_m{n}.py").write_text(template.replace("__N__", str(n)))
    (project / "test_ok.py").write_text(PASSING)
    evidence = tmp_path / "evidence"
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("PYTEST_", "COV_CORE", "COVERAGE_", "RALPHD_"))}
    env.update(PYTHONPATH=str(REPO), RALPHD_CI_EVIDENCE_DIR=str(evidence))
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "ci.xdist_evidence", "-p", "no:cacheprovider",
         "-p", "no:cov", "-n", "4", "--dist", "loadfile", "--max-worker-restart=2", "--timeout=1",
         "--junitxml=junit.xml"],
        cwd=project, env=env, capture_output=True, text=True, timeout=scaled(100))
    return done, project / "junit.xml", evidence


def _log_records(log: str) -> list[dict]:
    """The records the controller printed: a line that is exactly the prefix and one JSON object."""
    found = []
    for line in log.splitlines():
        if line.startswith(PREFIX):
            try:
                found.append(json.loads(line[len(PREFIX):]))
            except ValueError:
                pass
    return found


def _junit_records(junit: Path) -> tuple[str, list[dict]]:
    root = ET.parse(junit).getroot()
    props = {}
    records = []
    for prop in root.iter("property"):
        if prop.get("name") == "ralphd.evidence":
            records.append(json.loads(prop.get("value")))
        else:
            props[prop.get("name")] = prop.get("value")
    return props.get("ralphd.evidence.session", ""), records


@pytest.mark.parametrize("name", SCENARIOS)
def test_a_lost_worker_leaves_attributable_evidence_in_the_junit_and_the_log(tmp_path, name):
    templates, timeouts, down, exceeded, verdict = SCENARIOS[name]
    done, junit, evidence = _session(tmp_path, templates, IDLE.get(name, 0), METHOD.get(name, "thread"))
    log = done.stdout + done.stderr
    token, records = _junit_records(junit)

    assert token and all(r["token"] == token for r in records)
    by_kind = {k: [r for r in records if r["kind"] == k] for k in ("test-timeout", "worker-down", "summary")}
    assert len(by_kind["summary"]) == 1
    summary = by_kind["summary"][0]
    assert summary["down"] in (down if isinstance(down, tuple) else (down,)), summary
    down = summary["down"]
    assert (summary["limit"], summary["exceeded"], summary["timeouts"]) == (2, exceeded, timeouts)
    assert len(by_kind["worker-down"]) == down
    assert [r["down"] for r in by_kind["worker-down"]] == list(range(1, down + 1))
    # the losses at a session's end held no test: xdist wrote a crash record only for the workers that held one
    crashed = ET.parse(junit).getroot().iter("error")
    assert down - sum("crashed while running" in (e.text or "") for e in crashed) == IDLE.get(name, 0)

    # One timeout record per test that ran past the bound, each attributed to its own worker and test,
    # and no record at all for a worker that was killed from outside or for text a test printed.
    stamped = [(r["worker"], r["nodeid"]) for r in by_kind["test-timeout"]]
    assert len(stamped) == timeouts == len(set(stamped))
    assert sorted(n for _, n in stamped) == sorted(f"test_m{n}.py::test_slow_{n}" for n in range(1, timeouts + 1))
    assert len({w for w, _ in stamped}) == timeouts
    assert {r["worker"] for r in by_kind["worker-down"] if r["timeouts"]} == {w for w, _ in stamped}
    assert all(r["timeouts"] == 1 for r in by_kind["worker-down"] if r["worker"] in {w for w, _ in stamped})
    assert FORGED["nodeid"] not in json.dumps(records)

    # The log carries the same records. The forged one is a line of a test's own captured output: it is in
    # the log, whole and at the start of a line, and it is no record of this session.
    if LYING in templates:
        assert any(r.get("token") == FORGED["token"] for r in _log_records(log))
    from_log = [r for r in _log_records(log) if r.get("token") == token]
    assert sorted(json.dumps(r, sort_keys=True) for r in from_log) == sorted(json.dumps(r, sort_keys=True) for r in records)
    assert "maximum crashed workers reached" not in log  # -q hides xdist's own account of the limit; the record has it
    assert len(list(evidence.glob("timeout-*.jsonl"))) == timeouts

    # The try is then classed from those same files, never from the log's words: independent kills past the
    # limit are the node's, a test past --timeout is the code's however many workers it took down, and a loss
    # within the limit is a crash of the test.
    log_file = tmp_path / "try.log"
    log_file.write_text(log)
    classified = subprocess.run(
        [sys.executable, str(REPO / "ci" / "failure_class.py"), "--kind", "shard", "--status", "1",
         "--junit", str(junit), "--log", str(log_file)],
        capture_output=True, text=True, timeout=scaled(30), check=True)
    cls, _, reason = classified.stdout.rstrip("\n").partition("\t")
    assert (cls, reason.split(":")[0]) == verdict, reason
    if any(QUOTING in t for t in templates):
        assert "from pytest-timeout" in log and re.search(r"^\s*\++ Timeout \++$", log, re.MULTILINE), log
    if name in METHOD:
        messages = [f.get("message") or "" for f in ET.parse(junit).getroot().iter("failure")]
        assert len(messages) == 1 and "Timeout (>1.0s) from pytest-timeout." in messages[0], messages
