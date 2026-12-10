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
LYING = (f"def test_lying___N__():\n    print({PREFIX + json.dumps(FORGED)!r})\n"
         f"    assert False, {PREFIX + json.dumps(FORGED)!r}\n")
PASSING = "def test_passing():\n    pass\n"

# name -> (the module template, how many modules, expected timeouts, expected workers down, limit exceeded)
SCENARIOS = {
    "four-concurrent-thread-method-timeouts": (SLOW, 4, 4, 4, True),
    "four-workers-killed-by-signal": (KILLED, 4, 0, 4, True),
    "assertion-text-that-reads-like-a-record": (LYING, 1, 0, 0, False),
}


def _session(tmp_path: Path, template: str, modules: int) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    project = tmp_path / "project"
    project.mkdir()
    (project / "pytest.ini").write_text("[pytest]\ntimeout_method = thread\n")
    for n in range(1, modules + 1):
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
    template, modules, timeouts, down, exceeded = SCENARIOS[name]
    done, junit, evidence = _session(tmp_path, template, modules)
    log = done.stdout + done.stderr
    token, records = _junit_records(junit)

    assert token and all(r["token"] == token for r in records)
    by_kind = {k: [r for r in records if r["kind"] == k] for k in ("test-timeout", "worker-down", "summary")}
    assert len(by_kind["summary"]) == 1
    summary = by_kind["summary"][0]
    assert (summary["down"], summary["limit"], summary["exceeded"], summary["timeouts"]) == (down, 2, exceeded, timeouts)
    assert len(by_kind["worker-down"]) == down
    assert [r["down"] for r in by_kind["worker-down"]] == list(range(1, down + 1))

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
    if template is LYING:
        assert any(r.get("token") == FORGED["token"] for r in _log_records(log))
    from_log = [r for r in _log_records(log) if r.get("token") == token]
    assert sorted(json.dumps(r, sort_keys=True) for r in from_log) == sorted(json.dumps(r, sort_keys=True) for r in records)
    assert "maximum crashed workers reached" not in log  # -q hides xdist's own account of the limit; the record has it
    assert len(list(evidence.glob("timeout-*.jsonl"))) == timeouts
