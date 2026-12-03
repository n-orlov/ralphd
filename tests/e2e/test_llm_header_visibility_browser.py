"""The `browser` nodes of tests/test_llm_header_visibility.py that need a real browser (split off by the layer move, A.2)."""

from __future__ import annotations

import json

import shutil

from pathlib import Path

import pytest

from tests.e2e.test_browser_hub import SCREENSHOTS_DIR, _wait_for, pw  # noqa: F401 (browser fixture)

from tests.component.cli.test_cli_llm_profiles import Ctl  # noqa: F401 (fixture factory reused)

from tests.component.cli.test_cli_start_nodetach import _live_env, _wait_for_supervisor

from tests.component.hub.test_cli_ui import UiServer, _write_dead_run

from ralphd.cli import llm_profiles

from ralphd.cli.llm_profiles import MASK

from ralphd.cli.ui_server import run_detail

# ------------------------------------------- surface 4, in the real browser
def _summary_rows(session) -> list[str]:
    """The run-detail summary card's own rows, top to bottom, as text."""
    raw = session.eval_js(
        "[...document.querySelectorAll('div.card p > div')]"
        ".map(d => d.textContent).join('\\n')")
    return [line for line in raw.strip('"').split("\\n") if line]


@pytest.mark.browser
@pytest.mark.skipif(shutil.which("playwright-cli") is None,
                    reason="playwright-cli not on PATH")
def test_browser_hub_run_header_shows_headers_under_the_model_line(tmp_path, pw):
    """The hub half of this task, asserted in the RENDERED page rather than
    in `run_detail`'s payload: a real Chromium loads the run view and the
    summary card shows one `header: <name>` row per header, positioned
    after the `model:` row, with the ref-derived value as `***` and the
    literal one intact -- and the resolved secret nowhere in the page."""
    registry = tmp_path / "registry"
    run_id = "run-llm-headers"
    _write_dead_run(registry, run_id, state="succeeded", model="acme/big-model")
    cdir = registry / "configs" / run_id
    cdir.mkdir(parents=True)
    cdir.joinpath("llm-wiring.json").write_text(json.dumps({
        "mode": "acme", "env": {}, "mounts": [],
        "headers": {"X-Jira-ID": "EST-6588", "X-Token": "resolved-secret-from-env"},
        "headerRefNames": ["X-Token"]}))

    server = UiServer(registry)
    server.wait_ready()
    try:
        pw.open(f"{server.base}/#/run/{run_id}")
        body_text = _wait_for(pw, "document.body.innerText", "header: X-Token")
        assert "resolved-secret-from-env" not in body_text, body_text
        page_html = pw.eval_js("document.documentElement.outerHTML")
        assert "resolved-secret-from-env" not in page_html

        rows = _summary_rows(pw)
        model_row = next(i for i, r in enumerate(rows) if r.startswith("model: "))
        token_row = next(i for i, r in enumerate(rows)
                         if r.startswith("header: X-Token: "))
        jira_row = next(i for i, r in enumerate(rows)
                        if r.startswith("header: X-Jira-ID: "))
        assert model_row < token_row and model_row < jira_row, rows
        assert rows[token_row] == "header: X-Token: " + MASK, rows[token_row]
        assert rows[jira_row] == "header: X-Jira-ID: EST-6588", rows[jira_row]
        assert rows[model_row].startswith("model: acme/big-model"), rows[model_row]
        pw.screenshot(SCREENSHOTS_DIR / "20-llm-headers-under-model-line.png")
    finally:
        server.stop()


