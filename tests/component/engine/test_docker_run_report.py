"""A docker e2e run that did not end verified explains itself (`tests/docker_run_report.py`): the
failure carries the status's reason, the run dir's status.json, the events tail and the container's
log tail, and every docker e2e module asserts its run's verdict through that one helper."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from tests import docker_run_report as drr

REPO = Path(__file__).resolve().parents[3]


def _run_dir(tmp_path: Path, events: int = 60) -> Path:
    rdir = tmp_path / "runs" / "r1"
    rdir.mkdir(parents=True)
    (rdir / "status.json").write_text(json.dumps(
        {"state": "failed", "verdict": "unverified", "reason": "engine error: planted"}))
    (rdir / "events.jsonl").write_text(
        "".join(json.dumps({"seq": i, "kind": "planted"}) + "\n" for i in range(events)))
    return rdir


def _fake_docker(tmp_path: Path, out: str, code: int = 0) -> str:
    script = tmp_path / "docker"
    script.write_text(f"#!/bin/sh\necho '{out}'\nexit {code}\n")
    script.chmod(0o755)
    return str(script)


def test_a_verified_succeeded_run_passes_silently(tmp_path, capsys):
    drr.assert_run_verified({"state": "succeeded", "verdict": "verified"}, None)
    assert capsys.readouterr().out == ""


def test_a_failed_run_fails_with_its_reason_status_file_events_tail_and_logs(tmp_path, capsys):
    rdir = _run_dir(tmp_path)
    docker = _fake_docker(tmp_path, "engine: planted log line")
    status = {"state": "failed", "verdict": "unverified", "reason": "engine error: planted"}
    with pytest.raises(pytest.fail.Exception) as info:
        drr.assert_run_verified(status, rdir, container="ralphd-r1", docker=docker)
    message = str(info.value)
    assert "reason: 'engine error: planted'" in message
    assert '"reason": "engine error: planted"' in message  # status.json, whole
    assert '"seq": 59' in message and '"seq": 19' not in message  # only the tail
    assert "engine: planted log line" in message
    # printed too, so the junit's captured output keeps it after teardown removes the run dir
    assert "engine: planted log line" in capsys.readouterr().out


def test_a_verdict_only_check_accepts_a_verified_run_in_any_state(tmp_path):
    drr.assert_run_verified({"state": "aborted", "verdict": "verified"}, None,
                            require_succeeded=False)
    with pytest.raises(pytest.fail.Exception):
        drr.assert_run_verified({"state": "aborted", "verdict": "verified"}, None)


def test_missing_evidence_is_named_never_a_second_error(tmp_path):
    docker = _fake_docker(tmp_path, "No such container", code=1)
    report = drr.run_report({"state": "failed"}, tmp_path / "gone", container="ralphd-x",
                            docker=docker)
    assert report.count("<absent>") == 2
    assert "<docker logs: " in report
    assert "run dir: not given" in drr.run_report(None, None)


def test_every_docker_e2e_run_verdict_goes_through_the_helper():
    """A bare `assert status["verdict"] == "verified", status` loses the run's reason: pytest
    shortens the dict and teardown deletes the run dir before anyone reads it."""
    bare = re.compile(r"""assert\s+[\w.\[\]"']+\[["'](?:verdict|state)["']\]\s*==\s*["'](?:verified|succeeded)["']""")
    offenders = [f"{p.relative_to(REPO)}:{n}"
                 for p in sorted((REPO / "tests" / "e2e").glob("*.py"))
                 for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
                 if bare.search(line)]
    assert offenders == [], offenders
