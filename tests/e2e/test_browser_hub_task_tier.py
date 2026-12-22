"""D.2: the hub task table's tier column and the task dialog's tier lines.

Browser tier, one real Chromium page per module. The wording (`normal`, `normal -> hard`, the `ladder spent`
marker and its title, the dialog lines) is the server's; the page only places text nodes. The column sits between
status and title on a wide viewport and folds into the status cell on a narrow one, without a horizontal scroll.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
from tests.component.hub.test_cli_ui import UiServer, _write_dead_run
from tests.e2e.test_browser_hub import Pw, _skip_reason, _wait_for

pytestmark = [pytest.mark.browser,
              pytest.mark.skipif(_skip_reason() is not None, reason=_skip_reason() or "")]

RUN_ID = "run-tier"
ARROW = "→"
PLAN = {"tasks": [
    {"id": "001", "title": "stays at hard", "status": "in-progress", "tier": "hard", "effectiveTier": "hard"},
    {"id": "002", "title": "escalated once", "status": "validation-failed", "tier": "normal",
     "effectiveTier": "hard"},
    {"id": "003", "title": "ladder spent", "status": "failed", "tier": "hard", "effectiveTier": "hard",
     "tierLadderExhausted": True},
    {"id": "004", "title": "no tier recorded", "status": "pending"},
]}


@pytest.fixture(scope="module")
def hub(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("task-tier")
    registry = tmp / "registry"
    run_dir = _write_dead_run(registry, RUN_ID, state="failed", verdict="unverified")
    (run_dir / "tasks.json").write_text(json.dumps(PLAN))
    server = UiServer(registry)
    server.wait_ready()
    session = Pw(f"hub-tier-{time.time_ns()}")
    session.open(f"{server.base}/#/run/{RUN_ID}")
    _wait_for(session, "String(document.querySelectorAll('tr.task-row').length)", "4")
    try:
        yield session
    finally:
        session.close()
        server.stop()


def js(session: Pw, expr: str):
    return json.loads(json.loads(session.eval_js(f"JSON.stringify({expr})")))


def resize(session: Pw, width: int, height: int):
    r = session.run("resize", str(width), str(height))
    assert r.returncode == 0, r.stdout + r.stderr
    _wait_for(session, "String(window.innerWidth)", str(width))


# One probe per row: the status cell's own text, the tier cell's visible text and whether each tier node is shown.
ROWS_PROBE = """(() => Array.from(document.querySelectorAll('#task-box tr.task-row')).map(tr => {
  const shown = (el) => !!el && getComputedStyle(el).display !== 'none';
  const cells = Array.from(tr.children);
  const tier = tr.querySelector('td.task-tier');
  const inline = tr.querySelector('td .task-tier-inline');
  return {
    id: tr.dataset.taskId,
    order: cells.map(c => c.className || c.tagName.toLowerCase()),
    tierCellShown: shown(tier),
    tierCellText: tier.textContent,
    inlineShown: shown(inline),
    inlineText: inline.textContent.trim(),
    inlineInStatusCell: cells[1].contains(inline),
    markerTitle: ((tr.querySelector("td.task-tier .pill-tier-spent") || {}).title ?? null),
  };
}))()"""


def test_a_wide_table_shows_a_tier_column_between_status_and_title(hub):
    session = hub
    resize(session, 1280, 900)
    rows = {r["id"]: r for r in js(session, ROWS_PROBE)}
    assert [r["tierCellText"] for r in (rows[i] for i in ("001", "002", "003", "004"))] == [
        "hard", f"normal {ARROW} hard", "hard ladder spent", "normal"]
    for r in rows.values():
        assert r["tierCellShown"] is True and r["inlineShown"] is False
        # id | status | tier | title | time | cost
        assert r["order"][2] == "task-tier" and len(r["order"]) == 6
    assert "top tier" in rows["003"]["markerTitle"] and rows["001"]["markerTitle"] is None
    header = js(session, "Array.from(document.querySelectorAll('#task-box thead th')).map(t => t.textContent)")
    assert header == ["id", "status", "tier", "title", "time", "cost"]
    assert js(session, "document.scrollingElement.scrollWidth <= window.innerWidth") is True


def test_a_narrow_table_folds_the_tier_into_the_status_cell_without_a_horizontal_scroll(hub):
    session = hub
    resize(session, 420, 900)
    rows = {r["id"]: r for r in js(session, ROWS_PROBE)}
    for r in rows.values():
        assert r["tierCellShown"] is False and r["inlineShown"] is True
        assert r["inlineInStatusCell"] is True
    assert [rows[i]["inlineText"] for i in ("001", "002", "003", "004")] == [
        "hard", f"normal {ARROW} hard", "hard ladder spent", "normal"]
    assert js(session, "Array.from(document.querySelectorAll('#task-box thead th'))"
                       ".filter(t => getComputedStyle(t).display !== 'none').map(t => t.textContent)") == [
        "id", "status", "title", "time", "cost"]
    assert js(session, "document.scrollingElement.scrollWidth <= window.innerWidth") is True


def test_the_task_dialog_shows_baseline_effective_tier_and_the_exhausted_flag(hub):
    session = hub
    resize(session, 1280, 900)
    expected = {
        "002": ["baseline tier: normal", "effective tier: hard", "tier ladder exhausted: no"],
        "003": ["baseline tier: hard", "effective tier: hard", "tier ladder exhausted: yes"],
        "004": ["baseline tier: normal", "effective tier: normal", "tier ladder exhausted: no"],
    }
    for task_id, lines in expected.items():
        session.click(f'tr.task-row[data-task-id="{task_id}"]')
        _wait_for(session, "String(document.querySelectorAll('.text-dialog .dialog-body').length)", "1")
        body = js(session, "document.querySelector('.text-dialog .dialog-body').textContent")
        for line in lines:
            assert line in body, (task_id, line, body)
        js(session, "(document.querySelector('.text-dialog').close ? "
                    "document.querySelector('.text-dialog').close() : "
                    "document.querySelector('.text-dialog').remove(), true)")
        _wait_for(session, "String(document.querySelectorAll('.text-dialog[open]').length)", "0")
