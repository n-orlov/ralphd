"""Task 010 (v0.26 PRD requirement 4, #270): pins the shape of both the hub
steer input and the ruling textarea, browser-free, over the bundle the hub
actually SERVES.

Fails at 9b72b700: `#steer-message` was `h("input", { type: "text", ... })`
there (no `textarea` at all) and `#rule-text` carried `rows: "4"`.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.component.hub.test_cli_ui import StubEngineApi, _get_raw, _write_run_with_api, ui  # noqa: F401

__all__ = ["ui"]

APP_JS = (Path(__file__).resolve().parents[3] / "src" / "ralphd" / "cli"
          / "web" / "app.js")


def _served_app_js(tmp_path, ui):
    registry = tmp_path / "registry"
    engine = StubEngineApi()
    try:
        _write_run_with_api(registry, "run-textarea-rows", engine, state="running")
        server = ui(registry)
        code, _ctype, body = _get_raw(server, "/app.js")
    finally:
        engine.close()
    assert code == 200, code
    app_js = body.decode()
    assert app_js == APP_JS.read_text()
    return app_js


@pytest.mark.parametrize("field,sibling,min_rows,max_rows", [
    ("steer-message", "steer-name", 6, 10),    # about 8 rows
    ("rule-text", "rule-name", 12, None),     # at least 12 rows
])
def test_the_long_text_fields_are_textareas_of_the_right_height(tmp_path, ui, field, sibling,
                                                                min_rows, max_rows):
    app_js = _served_app_js(tmp_path, ui)
    # never the old one-line `<input type="text">`
    assert not re.search(rf'h\("input",\s*\{{[^}}]*id:\s*"{field}"', app_js), \
        f"#{field} is still a single-line <input>"
    m = re.search(rf'h\("textarea",\s*\{{([^}}]*id:\s*"{field}"[^}}]*)\}}', app_js)
    assert m, f"#{field} is not rendered as a textarea at all"
    attrs = m.group(1)
    rows_m = re.search(r'rows:\s*"(\d+)"', attrs)
    assert rows_m, f"#{field} textarea has no rows attribute: {attrs}"
    rows = int(rows_m.group(1))
    assert rows >= min_rows, f"#{field} rows={rows}, expected at least {min_rows}"
    assert max_rows is None or rows <= max_rows, f"#{field} rows={rows}, expected at most {max_rows}"
    # the `name` field survives the resize.
    assert f'id: "{sibling}"' in app_js


def test_steer_apply_now_is_labelled_with_its_cost(tmp_path, ui):
    """PRD requirement 4 (#161): the steer keeps `apply now`, labelled with
    its cost. At 9b72b700 the label was the bare text `apply now`."""
    app_js = _served_app_js(tmp_path, ui)
    start = app_js.index('id: "steer-now"')
    label_open = app_js.rindex('h("label"', 0, start)
    # the label's children end at the `send` submit button that follows it
    label_src = app_js[label_open:app_js.index('h("button"', start)]
    assert '"apply now"' in label_src, label_src
    # the cost itself: `--now` SIGINTs the running iteration, whose
    # uncommitted work is lost; an idle loop is only woken.
    assert "cost:" in label_src, label_src
    assert "interrupts the running iteration" in label_src, label_src
    assert "uncommitted work is lost" in label_src, label_src
    assert "idle loop is only woken" in label_src, label_src


def test_steer_apply_now_discloses_the_plan_review_revision_risk(tmp_path, ui):
    """cure-01-05 (adopted #270 C.12): the label also discloses #161's
    OTHER cost with its real conditions -- a FIRST interrupt of a running
    plan-review iteration is re-asked in place with no revision spent
    (`test_steer_now_against_a_running_plan_review_iteration_keeps_todays_
    161_cost`, `tests/test_transitions.py`), and only a SECOND interrupt in
    a row over a fresh, unworked plan spends a revision and re-ingests
    every task `pending` (`test_steer_now_twice_against_a_running_plan_
    review_still_spends_a_revision`, same module). Disclosure only:
    interrupt and rejection semantics are unchanged by this label."""
    app_js = _served_app_js(tmp_path, ui)
    start = app_js.index('id: "steer-now"')
    label_open = app_js.rindex('h("label"', 0, start)
    label_src = app_js[label_open:app_js.index('h("button"', start)]
    # the visible cost span, not just the hover title
    span_open = label_src.index('"muted steer-now-cost"')
    visible = label_src[span_open:]
    visible = re.sub(r'"\s*\+\s*"', "", visible)  # join the "..." + "..." pieces
    assert "plan review" in visible, visible
    # the free first interrupt is disclosed as free ...
    assert "re-asked in place for free the first time" in visible, visible
    # ... and the revision/re-ingestion cost is bound to its real trigger:
    # a SECOND interrupt in a row over a fresh, unworked plan.
    assert ("a second interrupt in a row over a fresh, unworked plan spends "
            "a revision and re-ingests every task pending") in visible, visible
    # never the old, wrong phrasing that any single plan-review interrupt
    # spends a revision.
    assert "interrupting it also spends a revision" not in label_src, label_src
    for text in (visible, label_src):
        assert not re.search(r"plan[- ]review[^;)]*,? interrupting it also spends", text)
