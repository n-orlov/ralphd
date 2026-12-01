"""The `browser` nodes of tests/test_hub_rule.py that need a real browser (split off by the layer move, A.2)."""

from __future__ import annotations

import re

import shutil

from pathlib import Path

import pytest

from tests.e2e.test_browser_hub import SCREENSHOTS_DIR, _wait_for, pw  # noqa: F401

from tests.component.hub.test_cli_ui import (  # noqa: F401
    StubEngineApi,
    UiServer,
    _get_raw,
    _write_run_with_api,
    ui,
)

__all__ = ["ui", "pw"]

@pytest.mark.browser
@pytest.mark.skipif(shutil.which("playwright-cli") is None,
                    reason="playwright-cli not on PATH")
def test_the_run_pages_rule_textarea_submit_creates_a_ruling_file(
        tmp_path, pw, live):
    """The hub half of A.2's "the hub run page's textarea submit reaches the
    same record": nothing is POSTed by this test at all -- a real browser
    opens the run page, types into the Rule textarea, presses the form's own
    submit button, and the ruling file appears under the live run's
    `rulings/`.

    Held open the same way the steering browser node is (STUB_HOLD_FILE /
    STUB_HOLD_PHASE="worker"), so the page is live while the form is
    submitted instead of racing a terminal state.
    """
    hold_file = tmp_path / "hold-browser-rule"
    run = live(run_id="browser-rule",
               job={"iterations": 12, "max_approaches": 3,
                    "on_complete": "idle"},
               stub_env={"STUB_TASKS": "1", "STUB_HOLD_FILE": str(hold_file),
                        "STUB_HOLD_PHASE": "worker",
                        "STUB_HOLD_TIMEOUT_S": "30"})
    run.wait_api()

    server = UiServer(run.registry)
    server.wait_ready()
    try:
        pw.open(f"{server.base}/#/run/{run.run_id}")
        _wait_for(pw, "document.body.innerText", "Rule")
        # The textarea is a textarea, not the one-line steering input: a
        # ruling is prose, and A.2 calls this surface a textarea by name.
        tag = _wait_for(pw, "document.getElementById('rule-text').tagName",
                        "TEXTAREA")
        assert "TEXTAREA" in tag, tag

        pw.fill("#rule-text", "browser e2e operator ruling")
        pw.fill("#rule-name", "browser-e2e")
        pw.click("#rule-form button[type=submit]")

        status_text = _wait_for(
            pw, "document.getElementById('rule-status').textContent",
            "recorded")
        assert "recorded" in status_text, status_text

        hold_file.touch()  # release: let the held worker iteration finish
        pw.screenshot(SCREENSHOTS_DIR / "28-operator-ruling-submitted.png")
    finally:
        run.wait_terminal(timeout=60)
        server.stop()

    ruling_files = list((run.run_dir / "rulings").glob("*.md"))
    assert ruling_files, \
        "the run page's Rule form submit never wrote a ruling file"
    assert any("browser e2e operator ruling" in f.read_text()
               for f in ruling_files)
    # ... and into the ruling record, never the steering one.
    steering = run.run_dir / "steering"
    assert not any("browser e2e operator ruling" in f.read_text()
                   for f in (steering.glob("*.md") if steering.exists() else []))


