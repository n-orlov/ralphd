"""`ralphctl logs` follows no link below the run directory (PRD B.1, B.3).

The run has no endpoint record, so the transcript is read from its directory. The
hub's log route is in `tests/component/hub/test_hub_log_links.py`.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.conftest import call_ralphctl_in_process
from tests.linked_log_run import ITERATION, LINKS, MARKER, link_outside, outside_opens, seed

COMMANDS = [(), ("--raw",), ("--iteration", "1"), ("--iteration", "1", "--raw")]


@pytest.fixture
def logs(tmp_path, capsys):
    registry = tmp_path / "registry"
    run_id, run_dir = seed(registry)

    def call(*argv: str) -> str:
        answer = call_ralphctl_in_process(
            ["logs", run_id, *argv], capsys=capsys,
            env={**os.environ, "RALPHD_REGISTRY": str(registry)})
        assert answer.returncode == 0, answer.stderr
        assert "Traceback" not in answer.stderr, answer.stderr
        return answer.stdout

    call.run_dir = run_dir
    return call


@pytest.mark.parametrize("argv", COMMANDS, ids=" ".join)
def test_logs_show_the_transcript_of_a_run_without_links(logs, argv):
    assert "inside words" in logs(*argv)


@pytest.mark.parametrize("name", LINKS)
def test_logs_show_nothing_of_what_a_link_leads_to(tmp_path, logs, monkeypatch, name):
    outside = link_outside(tmp_path, logs.run_dir, name)
    opened = outside_opens(monkeypatch, outside)

    answers = "".join(logs(*argv) for argv in COMMANDS)

    assert MARKER not in answers
    assert opened == []


def test_a_linked_transcript_reads_as_not_written(tmp_path, logs):
    link_outside(tmp_path, logs.run_dir, f"{ITERATION}/output.jsonl")

    assert logs("--iteration", "1").strip() == "(no transcript yet)"
    assert logs("--iteration", "1", "--raw") == ""


def test_the_watch_on_outside_files_sees_an_open(tmp_path, logs, monkeypatch):
    outside = link_outside(tmp_path, logs.run_dir, f"{ITERATION}/output.jsonl")
    opened = outside_opens(monkeypatch, outside)

    assert MARKER in Path(logs.run_dir / ITERATION / "output.jsonl").read_text()

    assert opened == [f"{ITERATION}/output.jsonl"]
