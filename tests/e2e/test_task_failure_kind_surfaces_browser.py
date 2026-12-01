"""The `browser` nodes of tests/test_task_failure_kind_surfaces.py that need a real browser (split off by the layer move, A.2)."""

from __future__ import annotations

import asyncio

import json

import os

import shutil

import time

from pathlib import Path

import httpx

import pytest

from tests.component.cli.test_cli_docker import Ctl, ctl, unix_sock

from tests.component.cli.test_cli_resume import _seed_run

from tests.component.cli.test_cli_status_dead_run import _seed_status

import ralphd.cli.main as cli_main

from ralphd.cli import ui_server

from ralphd.engine.api import create_app

from ralphd.engine.config import JobConfig

from ralphd.engine.loop import LoopSupervisor

from ralphd.engine.state import (
    TASK_COUNT_SUBKEYS,
    TASK_FAILURE_KINDS,
    TASK_FAILURE_KINDS_FIELD,
    TASK_FAILURE_REQUIREMENT_UNMET,
    TASK_FAILURE_VALIDATION_EXHAUSTED,
    TASK_STATUS_LABELS,
    VALIDATION_ATTEMPT_LIMIT,
    RunDir,
    format_task_counts,
    format_task_status,
    format_task_trouble,
    read_tasks_doc,
    task_counts,
    task_failure_kinds,
)

__all__ = ["ctl", "unix_sock"]

EXHAUSTED = TASK_FAILURE_VALIDATION_EXHAUSTED

UNMET = TASK_FAILURE_REQUIREMENT_UNMET

# A plan with BOTH meanings in it, one of each spelled the two ways a record can
# spell it: 004 carries the engine's label, 005 is a PRE-v0.7 record with no
# label at all whose kind must be derived from its spent validation rounds.
BOTH_KINDS_PLAN = {
    "version": 1,
    "goal": "ship it",
    "tasks": [
        {"id": "001", "title": "a", "status": "completed"},
        {"id": "002", "title": "b", "status": "completed"},
        {"id": "003", "title": "c", "status": "in-progress"},
        {"id": "004", "title": "d", "status": "failed",
         "failureKind": UNMET},
        {"id": "005", "title": "e", "status": "failed",
         "validationAttempts": VALIDATION_ATTEMPT_LIMIT},
        {"id": "006", "title": "f", "status": "pending"},
    ],
}

def _plan_json(doc: dict) -> str:
    return json.dumps(doc, indent=2) + "\n"


@pytest.mark.browser
@pytest.mark.skipif(shutil.which("playwright-cli") is None,
                    reason="playwright-cli not on PATH")
def test_a_failed_task_row_names_its_kind_in_the_browser(tmp_path):
    from tests.e2e.test_browser_hub import Pw, _wait_for
    from tests.component.hub.test_cli_ui import UiServer, _write_dead_run

    registry = tmp_path / "registry"
    run = _write_dead_run(registry, "run-kinds", state="failed",
                          verdict="unverified")
    (run / "tasks.json").write_text(_plan_json(BOTH_KINDS_PLAN))

    server = UiServer(registry)
    server.wait_ready()
    pw = Pw(f"kinds-{os.getpid()}-{time.time_ns()}")
    try:
        pw.open(f"{server.base}/#/run/run-kinds")
        _wait_for(pw, "document.body.innerText", UNMET)
        for tid, kind in (("004", UNMET), ("005", EXHAUSTED)):
            assert kind in pw.eval_js(
                f"document.querySelector('tr.task-row[data-task-id=\"{tid}\"]')"
                ".getAttribute('data-failure-kind')")
            assert kind in pw.eval_js(
                f"document.querySelector('tr.task-row[data-task-id=\"{tid}\"]')"
                ".textContent")
        # ... and the dialog says the same words `ralphctl tasks` prints
        pw.click('tr.task-row[data-task-id="005"]')
        body = _wait_for(pw, "document.querySelector('.text-dialog').textContent",
                         "Task 005")
        assert f"status: failed ({EXHAUSTED})" in body, body
    finally:
        pw.close()
        server.proc.terminate()


