"""The `browser` nodes of tests/test_review_provisional_verdict.py that need a real browser (split off by the layer move, A.2)."""

from __future__ import annotations

import asyncio

import json

import sys

from pathlib import Path

import pytest

from ralphd.engine import state

from ralphd.engine.run_record import RUN_RECORD_JSON_FILE, RUN_RECORD_MD_FILE

from ralphd.cli.main import _format_provisional_verdict_lines

from tests.e2e.test_browser_hub import _wait_for, pw  # noqa: F401 (browser fixture)

from tests.component.judges.test_review_interrupted_not_rejection import (
    _complete_task as _rir_complete_task,
    _interrupted as _rir_interrupted,
    _ok as _rir_ok,
    _plan as _rir_plan,
    _supervisor as _rir_supervisor,
)

@pytest.mark.browser
def test_hub_run_detail_renders_the_provisional_verdict_warning(tmp_path, pw):
    from tests.component.hub.test_cli_ui import UiServer, _write_dead_run

    registry = tmp_path / "registry"
    _write_dead_run(
        registry, "run-provisional", state="succeeded", verdict="verified",
        provisionalVerdict={
            "verdict": "verified", "provisional": True,
            "reason": "all requirements checked",
            "recordedAt": "2026-09-23T15:00:00Z",
            "refinementScope": "review's own refinement pass",
        })
    _write_dead_run(registry, "run-clean", state="succeeded", verdict="verified")

    server = UiServer(registry)
    server.wait_ready()
    try:
        pw.open(f"{server.base}/#/run/run-provisional")
        body_text = _wait_for(pw, "document.body.innerText", "PROVISIONAL")
        assert "PROVISIONAL" in body_text
        n = int(pw.eval_js(
            "document.querySelectorAll('.provisional-verdict').length"))
        assert n == 1

        pw.open(f"{server.base}/#/run/run-clean")
        body_text = _wait_for(pw, "document.body.innerText", "succeeded")
        assert "PROVISIONAL" not in body_text
        n = int(pw.eval_js(
            "document.querySelectorAll('.provisional-verdict').length"))
        assert n == 0
    finally:
        server.stop()


