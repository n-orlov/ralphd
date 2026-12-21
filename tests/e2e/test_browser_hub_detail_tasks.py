"""Playwright-cli browser e2e tests for the hub's run detail: the PRD and task dialogs, the task
table's pills and blocked subtrees, the run list's approach and tasks columns, the steering
history, the iteration timeline and the state documents. Split from test_browser_hub.py (the
harness and its rules are there) so the extended browser shards run the hub's tests side by side.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
from tests.component.hub.test_cli_ui import (
    StubEngineApi,
    UiServer,
    _write_dead_run,
    _write_run_with_api,
)

# the harness (Pw, the pw fixture, the waits, the screenshot dir) lives in test_browser_hub.py
from tests.e2e.test_browser_hub import (
    SCREENSHOTS_DIR,
    Pw,
    _KeepRunDirMoving,
    _run_list_order,
    _skip_reason,
    _sort_header_text,
    _wait_for,
    _wait_for_count_ge,
    pw,
)
from tests.event_wait import scaled

pytestmark = [pytest.mark.browser, pytest.mark.ambient,
              pytest.mark.skipif(_skip_reason() is not None, reason=_skip_reason() or "")]


def test_run_detail_opens_the_prd_in_a_dialog(tmp_path, pw):
    """Task 056 (#1): the run's PRD is one click away from its detail page,
    for a LIVE run (proxied `GET /prd`) and for a DEAD one (the on-disk
    fallback, consistent with the log tail's snapshot behaviour in task 039).

    Also pins the rendering discipline in the browser rather than by grep:
    the PRD text contains markup and an inline `<script>`, so if the dialog
    ever went through `innerHTML` the literal characters would vanish from
    `textContent` and a `script` element would appear inside the dialog.
    """
    registry = tmp_path / "registry"
    dead_prd = ("# Dead run PRD\n\n"
                "Ship <b>the thing</b> & do not <script>alert(1)</script>.\n")
    live_prd = "# Live run PRD\n\nKeep the endpoint honest.\n"

    dead = _write_dead_run(registry, "run-dead-prd", state="failed",
                           verdict="unverified")
    (dead / "prd.md").write_text(dead_prd)

    engine = StubEngineApi(
        status={"runId": "run-live-prd", "state": "running", "phase": "worker",
                "approach": 1, "iterationsUsed": 2, "iterationsBudget": 25,
                "startedAt": "2026-01-01T00:00:00Z"},
        prd=live_prd)
    live = _write_run_with_api(registry, "run-live-prd", engine, state="running")
    # a stale on-disk copy must NOT be what the live run's dialog shows
    (live / "prd.md").write_text("stale on-disk copy of the live run's PRD\n")

    server = UiServer(registry)
    server.wait_ready()
    try:
        # -- dead run: on-disk fallback, labelled as a snapshot ------------
        pw.open(f"{server.base}/#/run/run-dead-prd")
        _wait_for(pw, "document.body.innerText", "view PRD")
        assert int(pw.eval_js("document.querySelectorAll('dialog.text-dialog').length")) == 0
        pw.click("button.open-prd")
        body = _wait_for(pw, "document.querySelector('.text-dialog').textContent",
                         "Dead run PRD")
        assert "Ship <b>the thing</b> & do not <script>alert(1)</script>." in body, body
        assert "on-disk snapshot" in body, body
        # textContent-only discipline: nothing was parsed as markup
        assert int(pw.eval_js(
            "document.querySelectorAll('.text-dialog script, .text-dialog b').length")) == 0
        assert pw.eval_js("document.querySelector('dialog.text-dialog').open") == "true"
        pw.screenshot(SCREENSHOTS_DIR / "12-prd-dialog-dead-run.png")

        # closing removes it (no stale copies piling up behind the 4s refresh)
        pw.click(".text-dialog .dialog-close button")
        deadline = time.time() + scaled(10)
        while time.time() < deadline:
            if pw.eval_js("document.querySelectorAll('dialog.text-dialog').length") == "0":
                break
            time.sleep(0.2)
        assert pw.eval_js("document.querySelectorAll('dialog.text-dialog').length") == "0"

        # -- live run: proxied from the container, no snapshot label -------
        pw.open(f"{server.base}/#/run/run-live-prd")
        _wait_for(pw, "document.body.innerText", "view PRD")
        pw.click("button.open-prd")
        body = _wait_for(pw, "document.querySelector('.text-dialog').textContent",
                         "Live run PRD")
        assert "Keep the endpoint honest." in body, body
        assert "stale on-disk copy" not in body, body
        assert "on-disk snapshot" not in body, body
        pw.screenshot(SCREENSHOTS_DIR / "13-prd-dialog-live-run.png")
    finally:
        server.stop()
        engine.close()


def test_run_detail_opens_a_task_in_a_dialog(tmp_path, pw):
    """Task 057 (#2): the plan rows in the run-detail view are clickable and
    open that task's detail -- status, successCriteria, dependsOn, priority --
    so an operator can read the criteria a task is being judged against
    without opening the run dir's tasks.json by hand.

    Also pins the rendering discipline the same way task 056's PRD dialog
    does: the criteria text contains markup and an inline `<script>`, so if
    the dialog ever went through `innerHTML` those literal characters would
    vanish from `textContent` and real elements would appear inside it.
    """
    registry = tmp_path / "registry"
    criteria_two = ("`pytest -q tests/test_two.py` green and <b>no</b> "
                    "<script>alert(1)</script> regressions.")
    tasks = {"tasks": [
        {"id": "001", "title": "First task", "status": "completed",
         "successCriteria": "The first thing is shipped and covered by a test."},
        {"id": "002", "title": "Second task", "status": "in-progress",
         "priority": 7, "dependsOn": ["001"], "successCriteria": criteria_two},
    ]}

    dead = _write_dead_run(registry, "run-tasks", state="running", verdict=None)
    (dead / "tasks.json").write_text(json.dumps(tasks))

    server = UiServer(registry)
    server.wait_ready()
    try:
        pw.open(f"{server.base}/#/run/run-tasks")
        _wait_for(pw, "document.body.innerText", "Second task")
        assert int(pw.eval_js("document.querySelectorAll('tr.task-row').length")) == 2
        assert int(pw.eval_js("document.querySelectorAll('dialog.text-dialog').length")) == 0

        # -- the second task: criteria plus its scheduling fields ----------
        pw.click('tr.task-row[data-task-id="002"]')
        body = _wait_for(pw, "document.querySelector('.text-dialog').textContent",
                         "Second task")
        assert criteria_two in body, body
        assert "status: in-progress" in body, body
        assert "priority: 7" in body, body
        assert "dependsOn: 001" in body, body
        # ...and only that task's criteria
        assert "The first thing is shipped" not in body, body
        assert int(pw.eval_js(
            "document.querySelectorAll('.text-dialog script, .text-dialog b').length")) == 0
        assert pw.eval_js("document.querySelector('dialog.text-dialog').open") == "true"
        pw.screenshot(SCREENSHOTS_DIR / "14-task-dialog.png")

        pw.click(".text-dialog .dialog-close button")
        deadline = time.time() + scaled(10)
        while time.time() < deadline:
            if pw.eval_js("document.querySelectorAll('dialog.text-dialog').length") == "0":
                break
            time.sleep(0.2)
        assert pw.eval_js("document.querySelectorAll('dialog.text-dialog').length") == "0"

        # -- a second task opens its OWN detail (one dialog at a time) -----
        pw.click('tr.task-row[data-task-id="001"]')
        body = _wait_for(pw, "document.querySelector('.text-dialog').textContent",
                         "First task")
        assert "The first thing is shipped and covered by a test." in body, body
        assert "status: completed" in body, body
        assert "priority:" not in body, body
        assert int(pw.eval_js("document.querySelectorAll('dialog.text-dialog').length")) == 1
    finally:
        server.stop()


# --------------------------------------------------------------------------
# task 014 (#156, requirement A.4): the in-progress task's own progress
# budget, on the task row
# --------------------------------------------------------------------------

def test_run_detail_shows_the_progress_budget_pill_on_the_in_progress_task_row(
        tmp_path, pw):
    """Task 013's `progressBudget` status.json key (`{taskId, used, budget}`)
    flows through `ui_server.run_detail` untouched (a plain dict merge, no
    field allowlist) into `body.status.progressBudget`; this pins that the
    hub actually RENDERS it -- a `budget 2/3` pill on the NAMED task's own
    row, and on no other row, matching `ralphctl tasks`'s
    ` (progress budget 2/3)` suffix in spirit (same numbers, same task).
    """
    registry = tmp_path / "registry"
    tasks = {"tasks": [
        {"id": "001", "title": "already done", "status": "completed"},
        {"id": "002", "title": "spending its budget", "status": "in-progress"},
        {"id": "003", "title": "not started", "status": "pending"},
    ]}
    dead = _write_dead_run(registry, "run-budget", state="running", verdict=None,
                           progressBudget={"taskId": "002", "used": 2, "budget": 3})
    (dead / "tasks.json").write_text(json.dumps(tasks))

    server = UiServer(registry)
    server.wait_ready()
    try:
        pw.open(f"{server.base}/#/run/run-budget")
        _wait_for(pw, "document.body.innerText", "spending its budget")
        rows = ("[...document.querySelectorAll('tr.task-row')]"
               ".map(tr => tr.dataset.taskId + '=' + tr.textContent).join('|')")
        text = pw.eval_js(rows).strip('"')
        by_id = dict(pair.split("=", 1) for pair in text.split("|") if "=" in pair)
        assert "budget 2/3" not in by_id["001"], by_id
        assert "budget 2/3" in by_id["002"], by_id
        assert "budget 2/3" not in by_id["003"], by_id
        pw.screenshot(SCREENSHOTS_DIR / "18-progress-budget.png")
    finally:
        server.stop()


# --------------------------------------------------------------------------
# task 021 (#60 pillar 3): dead dependencies are harness-derived, and the
# dead subtree is visible in the hub -- not just `ralphctl tasks`
# --------------------------------------------------------------------------

def test_run_detail_marks_a_dead_dependencys_subtree_blocked(tmp_path, pw):
    """A dependency that reaches `failed`/`skipped` dooms its dependents
    WITHOUT the harness ever changing their own `status` -- and the hub
    shows it, not just `ralphctl tasks`, per the PRD's own wording ("Dead
    subtrees are visible in `ralphctl tasks` and the hub").

    Task 004 is dead outright; 005 depends on it directly (blocked); 006
    depends on 005, which is itself only blocked, not dead -- proving the
    derivation is transitive, not one hop. Task 007 depends on 001
    (completed, a SATISFIED dependency) and is NOT blocked.
    """
    registry = tmp_path / "registry"
    tasks = {"tasks": [
        {"id": "001", "title": "unrelated done task", "status": "completed"},
        {"id": "004", "title": "the one that died", "status": "failed",
         "failureKind": "requirement-unmet"},
        {"id": "005", "title": "direct dependent", "status": "pending",
         "dependsOn": ["004"]},
        {"id": "006", "title": "transitive dependent", "status": "pending",
         "dependsOn": ["005"]},
        {"id": "007", "title": "unaffected dependent", "status": "pending",
         "dependsOn": ["001"]},
    ]}
    dead = _write_dead_run(registry, "run-blocked", state="running", verdict=None)
    (dead / "tasks.json").write_text(json.dumps(tasks))

    server = UiServer(registry)
    server.wait_ready()
    try:
        pw.open(f"{server.base}/#/run/run-blocked")
        _wait_for(pw, "document.body.innerText", "transitive dependent")
        assert int(pw.eval_js("document.querySelectorAll('tr.task-row').length")) == 5

        # -- rows, selected by POSITION (avoids CSS attribute-value quoting
        # noise): 001, 004, 005, 006, 007 in that order. 005/006 flagged
        # blocked by their own direct dead/doomed dependency; 007 (a
        # satisfied dependency) is not.
        rows = "Array.from(document.querySelectorAll('tr.task-row'))"
        blocked_005 = pw.eval_js(f"{rows}[2].dataset.blocked").strip('"')
        blocked_006 = pw.eval_js(f"{rows}[3].dataset.blocked").strip('"')
        blocked_007 = pw.eval_js(f"{rows}[4].dataset.blocked").strip('"')
        assert blocked_005 == "004", blocked_005
        assert blocked_006 == "005", blocked_006
        assert blocked_007 == "", blocked_007
        assert int(pw.eval_js(
            "document.querySelectorAll('tr.task-row-blocked').length")) == 2
        row_005_text = pw.eval_js(f"{rows}[2].textContent")
        assert "blocked by 004" in row_005_text, row_005_text

        # -- the dialog states the same fact in words, same wording as
        # `ralphctl tasks`/`engine.state.format_task_status` -------------
        pw.eval_js(f"{rows}[2].click()")
        body = _wait_for(pw, "document.querySelector('.text-dialog').textContent",
                         "direct dependent")
        assert "status: pending (blocked by 004)" in body, body
        pw.screenshot(SCREENSHOTS_DIR / "15-task-blocked.png")
    finally:
        server.stop()


# --------------------------------------------------------------------------
# task 005 (#15): a stale task read is labelled, and the table never blinks
# --------------------------------------------------------------------------

STALE_TASKS_PLAN = {
    "version": 1,
    "goal": "ship it",
    "tasks": [
        {"id": "001", "title": "first task", "status": "completed"},
        {"id": "002", "title": "second task", "status": "in-progress"},
        {"id": "003", "title": "third task", "status": "pending"},
    ],
}
# A real mid-write snapshot: pi has truncated tasks.json and not yet finished
# writing the new plan (same fixture text as tests/test_tasks_stale_cli.py).
TRUNCATED_TASKS = '{"version": 1, "goal": "ship it", "tasks": [{"id": "001", "sta'

_STALE_ROWS = "document.querySelectorAll('#task-box tbody tr').length"
_STALE_LABEL_COUNT = "document.querySelectorAll('#tasks-stale').length"
_STALE_LABEL_TEXT = (
    "(document.getElementById('tasks-stale') || {}).textContent || '(none)'")
_STALE_LABEL_SOURCE = (
    "(document.getElementById('tasks-stale') || {dataset: {}})"
    ".dataset.tasksSource || '(none)'")


def test_run_detail_labels_a_stale_task_read_and_never_blinks_empty(tmp_path, pw):
    """Task 005 (#15): the browser half of the hardened task read.

    `tasks.json` is written by *pi*, non-atomically, while the hub polls every
    4 s -- so the pre-#15 run-detail view rendered `(no tasks)` for a whole
    cycle whenever a poll landed inside a rewrite, and (worse) said nothing
    about it. Tasks 002-004 made the reader serve the last plan that parsed,
    flagged `tasksStale`/`tasksSource`; this asserts the browser both KEEPS
    showing that plan and LABELS it, so an operator is never shown stale rows
    as if they were current, and never shown an empty plan that isn't one.

    Drives the real failure mode: an agent-style truncate+rewrite loop across
    several poll cycles, then a file left truncated so a poll is guaranteed to
    land on it, then a healthy rewrite which must clear the label again.
    """
    from ralphd.engine.state import TASKS_STALE_LABEL, TASKS_STALE_NOTICE

    registry = tmp_path / "registry"
    run_dir = _write_dead_run(registry, "run-stale-tasks", state="running", verdict=None)
    tasks_path = run_dir / "tasks.json"
    tasks_path.write_text(json.dumps(STALE_TASKS_PLAN))

    server = UiServer(registry)
    server.wait_ready()
    keep_moving = None
    try:
        pw.open(f"{server.base}/#/run/run-stale-tasks")
        _wait_for(pw, "document.body.innerText", "third task")
        assert int(pw.eval_js(_STALE_ROWS)) == 3
        # a healthy read is not labelled: the badge must mean something.
        assert int(pw.eval_js(_STALE_LABEL_COUNT)) == 0

        # -- phase 1: the rewrite loop, sampled far faster than the poll ---
        row_counts = set()
        deadline = time.time() + scaled(10)
        flip = 0
        while time.time() < deadline:
            tasks_path.write_text(
                TRUNCATED_TASKS if flip % 2 else json.dumps(STALE_TASKS_PLAN))
            flip += 1
            row_counts.add(int(pw.eval_js(_STALE_ROWS)))
            time.sleep(0.25)
        assert row_counts == {3}, row_counts

        # -- phase 2: left truncated, so staleness is certain, not lucky ---
        # From here tasks.json sits still for several polls, so the run dir
        # is kept moving the way a running engine's status.json is: without
        # it the hub backs off to 20 s and phase 3's window races that poll
        # (see `_KeepRunDirMoving`).
        keep_moving = _KeepRunDirMoving(run_dir / "status.json")
        tasks_path.write_text(TRUNCATED_TASKS)
        text = _wait_for(pw, _STALE_LABEL_TEXT, TASKS_STALE_LABEL, timeout=20)
        assert TASKS_STALE_NOTICE in text, text
        assert "last-good" in pw.eval_js(_STALE_LABEL_SOURCE)
        assert int(pw.eval_js("document.querySelectorAll('#tasks-stale .pill-stale').length")) == 1
        # the point of the label: the rows are still there, still all three.
        assert int(pw.eval_js(_STALE_ROWS)) == 3
        # text nodes only, like every other payload the hub renders.
        assert int(pw.eval_js(
            "document.querySelectorAll('#tasks-stale script, #tasks-stale b').length")) == 0
        pw.screenshot(SCREENSHOTS_DIR / "15-stale-tasks-label.png")

        # -- phase 3: a finished write clears the label -------------------
        tasks_path.write_text(json.dumps(STALE_TASKS_PLAN))
        cleared = False
        deadline = time.time() + scaled(20)
        while time.time() < deadline:
            assert int(pw.eval_js(_STALE_ROWS)) == 3
            if int(pw.eval_js(_STALE_LABEL_COUNT)) == 0:
                cleared = True
                break
            time.sleep(0.3)
        assert cleared, "stale label never cleared after tasks.json parsed again"
    finally:
        if keep_moving is not None:
            keep_moving.stop()
        server.stop()


# The pills under test. `#task-box`'s status column is children[1] (id /
# status / title), so `in-progress` and `pending` share one column and one
# font: whatever height a `pending` pill has is the one-line height here.
# NB: height, not `getClientRects().length` -- an inline-block is one atomic
# box however many lines its *content* wraps onto, so counting rects reports 1
# for a visibly split pill and would pass vacuously.
_PILL = "document.querySelector('#task-box .pill-in-progress')"
_REF_PILL = "document.querySelector('#task-box .pill-pending')"
_PILL_CELL = f"{_PILL}.closest('td')"
_PILL_HEIGHT = f"{_PILL}.getBoundingClientRect().height"
_PILL_WIDTH = f"{_PILL}.getBoundingClientRect().width"
_REF_HEIGHT = f"{_REF_PILL}.getBoundingClientRect().height"
_PILL_CELL_WIDTH = f"{_PILL_CELL}.getBoundingClientRect().width"
# Squeeze the status column far below the pill's natural width, the way a real
# narrow window does. `table-layout: fixed` makes the header widths binding.
# Injected as a stylesheet, not as inline styles on the table: the hub repolls
# every 4 s and `renderTasks` rebuilds the whole table, so inline styles are
# silently dropped mid-test (they were, and the squeeze became a no-op).
#
# Task 024 (#54) added a `Content-Security-Policy: style-src 'self'` header
# to every hub response, which blocks a freshly-created `<style>` element's
# `textContent` (an inline stylesheet) exactly as it would block an inline
# `style=""` attribute -- so the squeeze rules are inserted at runtime into
# `style.css`'s OWN, already same-origin-permitted `CSSStyleSheet` object via
# `insertRule()` instead of appending a new inline `<style>` node. CSP
# governs how a stylesheet resource is *loaded*, not runtime CSSOM mutation
# of a sheet the page was already allowed to load -- confirmed against this
# hub's real CSP header, not merely asserted.
_SQUEEZE = """(() => {
  const sheet = Array.from(document.styleSheets).find(
    s => s.href && s.href.includes('style.css'));
  const rules = [
    '#task-box table{table-layout:fixed;width:90px}',
    '#task-box th:nth-child(1){width:20px}',
    '#task-box th:nth-child(2){width:24px}',
    '#task-box th:nth-child(3){width:46px}',
  ];
  for (const r of rules) sheet.insertRule(r, sheet.cssRules.length);
  return document.querySelectorAll('#task-box thead th').length;
})()"""


def test_a_hyphenated_status_pill_never_breaks_across_two_lines(tmp_path, pw):
    """Operator report (21 Aug 2026): the `in-progress` pill rendered split
    over two lines, border and all, in the running hub.

    Cause: `.pill` was `display: inline-block` with no `white-space` rule, so
    the hyphen in `in-progress` (and in `validation-failed`) is a soft-wrap
    opportunity. Squeeze the column and the badge comes apart -- measured on
    the live hub, the same pill was 17.6px tall with `nowrap` and 31.6px
    without.

    This drives the real geometry rather than asserting on the CSS text: the
    pill is measured in a column deliberately narrower than the pill's own
    text, and must stay exactly as tall as the un-hyphenated `pending` pill
    beside it. The overflow assertion guards against a vacuous pass -- if the
    squeeze did not constrain the pill, its width would not exceed the cell.
    """
    registry = tmp_path / "registry"
    run_dir = _write_dead_run(registry, "run-pill-wrap", state="running", verdict=None)
    (run_dir / "tasks.json").write_text(json.dumps(STALE_TASKS_PLAN))

    server = UiServer(registry)
    server.wait_ready()
    try:
        pw.open(f"{server.base}/#/run/run-pill-wrap")
        _wait_for(pw, "document.body.innerText", "second task")
        assert "in-progress" in pw.eval_js(f"{_PILL}.textContent")
        one_line = float(pw.eval_js(_REF_HEIGHT))
        assert one_line > 0
        # unsqueezed, it is one line -- the baseline the operator should see.
        assert abs(float(pw.eval_js(_PILL_HEIGHT)) - one_line) < 0.5

        # Task 036 (G.4) added the time/cost columns after title -- 5
        # headers now, not 3 -- but the squeeze rules above only target the
        # first three, which is all this test's pill-wrap property needs.
        # PRD v0.43 D.2 put the tier column between status and title: 6
        # headers, the third squeezed one being the tier column.
        assert int(pw.eval_js(_SQUEEZE)) == 6
        width = float(pw.eval_js(_PILL_WIDTH))
        height = float(pw.eval_js(_PILL_HEIGHT))
        cell = float(pw.eval_js(_PILL_CELL_WIDTH))
        assert width > cell, (
            f"squeeze did not constrain the pill (pill {width}px <= cell"
            f" {cell}px); the wrap assertion below would pass vacuously")
        # `pending` shares the squeezed column, so it re-measures the one-line
        # height under exactly the constraint the pill under test now faces.
        one_line = float(pw.eval_js(_REF_HEIGHT))
        assert abs(height - one_line) < 0.5, (
            f"the in-progress pill grew to {height}px in a {cell}px column"
            f" while the pending pill beside it stayed {one_line}px -- it broke at"
            " the hyphen; .pill needs white-space: nowrap")
        pw.screenshot(SCREENSHOTS_DIR / "pill-nowrap-squeezed.png")
    finally:
        server.stop()


_APPROACH_CELLS = (
    "[...document.querySelectorAll('table.run-list tbody tr')]"
    ".map(tr => tr.children[0].textContent + '=' + tr.children[4].textContent)"
    ".join(',')")

_DETAIL_APPROACH_LINE = (
    "[...document.querySelectorAll('div')].filter(d => d.firstChild"
    " && d.firstChild.tagName === 'B'"
    " && d.firstChild.textContent === 'approach: ')"
    ".map(d => d.textContent).join('|')")


def _approach_cells(session: Pw) -> dict:
    raw = session.eval_js(_APPROACH_CELLS).strip('"')
    return dict(pair.split("=", 1) for pair in raw.split(",") if "=" in pair)


def test_run_list_and_detail_render_the_approach_denominator(tmp_path, pw):
    """Task 008 (#16): the browser half of the approach counter.

    #16's complaint is that `approach 2` alone says nothing about how much of
    the review ladder is left, so both hub surfaces must show `n/m` -- the
    run-list APPROACH cell and the run-detail summary row -- rendered from the
    string the server formatted with the one shared formatter
    (`engine.state.format_approach`, via `ui_server._with_approach_display`),
    never a second JS spelling of it.

    All three honest renderings are asserted from an ON-DISK snapshot with no
    container at all (the state in which an operator most often reads these
    pages): `10/12`, a bare `2` where the run dir records no `maxApproaches`,
    and an empty cell for a run that never entered the ladder -- never `/3`.

    The column must also still sort on the raw numerator: the fixtures are
    picked so a string sort of the rendered cells ("10/12" < "2/3") puts
    approach 10 in the wrong place.
    """
    registry = tmp_path / "registry"
    _write_dead_run(registry, "aaa-ten", state="running", verdict=None,
                    phase="worker", approach=10, maxApproaches=12,
                    startedAt="2026-01-04T00:00:00Z")
    _write_dead_run(registry, "bbb-two", state="failed", verdict="unverified",
                    phase="worker", approach=2, maxApproaches=3,
                    startedAt="2026-01-03T00:00:00Z")
    # pre-v0.6 run dir: approach recorded, limit never was
    _write_dead_run(registry, "ccc-bare", state="succeeded", verdict="verified",
                    phase="review", approach=2,
                    startedAt="2026-01-02T00:00:00Z")
    _write_dead_run(registry, "ddd-none", state="failed", verdict="unverified",
                    phase="planning", approach=None, maxApproaches=3,
                    startedAt="2026-01-01T00:00:00Z")

    server = UiServer(registry)
    server.wait_ready()
    try:
        pw.open(server.base)
        _wait_for(pw, "document.body.innerText", "ddd-none")

        cells = _approach_cells(pw)
        assert cells == {"aaa-ten": "10/12", "bbb-two": "2/3",
                         "ccc-bare": "2", "ddd-none": ""}, cells
        assert "/" not in cells["ccc-bare"]
        assert "None" not in pw.eval_js("document.body.innerText")
        pw.screenshot(SCREENSHOTS_DIR / "16-approach-denominator.png")

        # the APPROACH column still sorts on the raw numerator: descending is
        # 10 before 2, which a sort of the cell TEXT would get wrong.
        pw.click('th[data-sort-key="approach"]')
        desc = ["ddd-none", "aaa-ten", "bbb-two", "ccc-bare"]
        deadline = time.time() + scaled(10)
        while time.time() < deadline and _run_list_order(pw) != desc:
            time.sleep(0.2)
        assert _run_list_order(pw) == desc, _run_list_order(pw)
        assert "\u25BC" in _sort_header_text(pw, "approach")
        # ...and reversibly, with the run that never entered the ladder last
        pw.click('th[data-sort-key="approach"]')
        asc = ["bbb-two", "ccc-bare", "aaa-ten", "ddd-none"]
        deadline = time.time() + scaled(10)
        while time.time() < deadline and _run_list_order(pw) != asc:
            time.sleep(0.2)
        assert _run_list_order(pw) == asc, _run_list_order(pw)
        # the cells survived the re-render unchanged
        assert _approach_cells(pw)["aaa-ten"] == "10/12"

        # -- run detail: the same three renderings -------------------------
        for run_id, expected in [("aaa-ten", "10/12"), ("ccc-bare", "2"),
                                 ("ddd-none", "")]:
            pw.open(f"{server.base}/#/run/{run_id}")
            _wait_for(pw, "document.body.innerText", "on-disk snapshot")
            line = _wait_for(pw, _DETAIL_APPROACH_LINE, "approach: ")
            assert line.strip('"') == "approach: " + expected, (run_id, line)
        pw.screenshot(SCREENSHOTS_DIR / "17-approach-detail.png")
    finally:
        server.stop()


# --------------------------------------------------------------------------
# task 014 (#21): the run list's TASKS column
# --------------------------------------------------------------------------

_TASKS_CELLS = (
    "[...document.querySelectorAll('table.run-list tbody tr')]"
    ".map(tr => tr.children[0].textContent + '=' +"
    " tr.querySelector('td.tasks-cell').textContent).join('|')")


def _tasks_cells(session: Pw) -> dict:
    raw = session.eval_js(_TASKS_CELLS).strip('"')
    return dict(pair.split("=", 1) for pair in raw.split("|") if "=" in pair)


def _plan(statuses) -> str:
    return json.dumps({
        "version": 1,
        "goal": "ship it",
        "tasks": [{"id": f"{i:03d}", "title": f"task {i}", "status": s}
                  for i, s in enumerate(statuses, start=1)],
    })


def test_run_list_tasks_column_renders_flags_and_sorts_on_progress(tmp_path, pw):
    """Task 014 (#21): the hub run list has a TASKS column.

    #21's complaint is that the list says a run is `running` without saying
    how far through its plan it is, so the operator has to open each run. The
    column shows the fraction the server rendered (`tasksDisplay`, task 013 ->
    `engine.state.format_task_fraction`) plus the trouble flags in
    `format_task_counts`' exact wording -- never a second JS spelling of
    either.

    Asserted from an ON-DISK snapshot with no container (the fraction must be
    just as available for a finished run as for a live one), for the four
    honest renderings: mid-plan with something in flight, a plan stuck on a
    failed validation, a finished plan, and a run with no plan at all -- which
    is BLANK, never `0/0`, and sorts last ascending because "no plan" is not
    "0% done".

    The fixtures are chosen so the sort can only pass on the completion
    RATIO: sorting the rendered cell text ("1/4" < "100/250" < "2/2" < "5/7")
    or the bare numerator (1, 5, 2, 100) each yields a different, plausible-
    looking order.
    """
    registry = tmp_path / "registry"
    # 5/7 completed, one worker iteration in flight -> flagged in-progress
    run = _write_dead_run(registry, "aaa-mid", state="running", verdict=None,
                          phase="worker", startedAt="2026-01-05T00:00:00Z")
    (run / "tasks.json").write_text(_plan(
        ["completed"] * 5 + ["in-progress", "pending"]))
    # 1/4, and the plan is stuck: a validation-failed task is trouble
    run = _write_dead_run(registry, "bbb-stuck", state="running", verdict=None,
                          phase="verify", startedAt="2026-01-04T00:00:00Z")
    (run / "tasks.json").write_text(_plan(
        ["completed", "validation-failed", "pending", "pending"]))
    # a finished plan: no flags at all
    run = _write_dead_run(registry, "ccc-done", state="succeeded", verdict="verified",
                          phase="review", startedAt="2026-01-03T00:00:00Z")
    (run / "tasks.json").write_text(_plan(["completed", "completed"]))
    # no plan on disk at all (the agent never got to write one)
    run = _write_dead_run(registry, "ddd-planless", state="failed",
                          verdict="unverified", phase="planning",
                          startedAt="2026-01-02T00:00:00Z")
    (run / "tasks.json").unlink()
    # a big plan, 40% done: sorts between 1/4 and 5/7 on ratio only
    run = _write_dead_run(registry, "eee-big", state="running", verdict=None,
                          phase="worker", startedAt="2026-01-01T00:00:00Z")
    (run / "tasks.json").write_text(_plan(["completed"] * 100 + ["pending"] * 150))

    server = UiServer(registry)
    server.wait_ready()
    try:
        pw.open(server.base)
        _wait_for(pw, "document.body.innerText", "eee-big")
        assert "TASKS" in _sort_header_text(pw, "tasks")

        cells = _tasks_cells(pw)
        assert cells == {
            "aaa-mid": "5/7 \u26a0 1 in-progress",
            "bbb-stuck": "1/4 \u26a0 1 validation-failed",
            "ccc-done": "2/2",
            "ddd-planless": "",
            "eee-big": "100/250",
        }, cells
        # never `0/0` for the run with no plan, and no invented denominator
        assert "0/0" not in pw.eval_js("document.body.innerText")
        # text nodes only, like every other payload the hub renders
        assert int(pw.eval_js(
            "document.querySelectorAll('td.tasks-cell script, td.tasks-cell b')"
            ".length")) == 0
        pw.screenshot(SCREENSHOTS_DIR / "18-tasks-column.png")

        # first click = ascending: least-complete first, plan-less LAST
        pw.click('th[data-sort-key="tasks"]')
        asc = ["bbb-stuck", "eee-big", "aaa-mid", "ccc-done", "ddd-planless"]
        deadline = time.time() + scaled(10)
        while time.time() < deadline and _run_list_order(pw) != asc:
            time.sleep(0.2)
        assert _run_list_order(pw) == asc, _run_list_order(pw)
        assert "\u25B2" in _sort_header_text(pw, "tasks")

        # ...and reversibly
        pw.click('th[data-sort-key="tasks"]')
        desc = ["ddd-planless", "ccc-done", "aaa-mid", "eee-big", "bbb-stuck"]
        deadline = time.time() + scaled(10)
        while time.time() < deadline and _run_list_order(pw) != desc:
            time.sleep(0.2)
        assert _run_list_order(pw) == desc, _run_list_order(pw)
        assert "\u25BC" in _sort_header_text(pw, "tasks")
        # the cells survived the re-render unchanged
        assert _tasks_cells(pw)["eee-big"] == "100/250"

        # the flags are the summary sentence's own wording: the full sentence
        # is on the cell (hover), and the flag text appears verbatim inside it
        summary = pw.eval_js(
            "[...document.querySelectorAll('table.run-list tbody tr')]"
            ".filter(tr => tr.children[0].textContent === 'aaa-mid')"
            ".map(tr => tr.querySelector('td.tasks-cell').getAttribute('title'))"
            ".join('')").strip('"')
        assert summary == "5/7 completed (1 in-progress, 1 pending)", summary
        assert "1 in-progress" in summary
    finally:
        server.stop()


# --------------------------------------------------------------------------
# task 017 (#17): the run-detail steering history panel
# --------------------------------------------------------------------------

_STEERING_ITEMS = "document.querySelectorAll('.steering-item').length"
_STEERING_ROW_TEXT = (
    "[...document.querySelectorAll('.steering-item')]"
    ".map(e => e.dataset.steeringState + ' ' + e.textContent).join(' | ')")
_STEERING_STATES = (
    "[...document.querySelectorAll('.steering-item')]"
    ".map(e => e.dataset.steeringState).join(',')")
_DIALOGS = "document.querySelectorAll('dialog.text-dialog').length"


def test_run_detail_lists_steering_history_from_the_on_disk_snapshot(tmp_path, pw):
    """Task 017 (#17): the hub's steering panel, for a run whose container is
    gone -- the case that made #17 painful, since a finished run's steering
    history was unreachable from every surface.

    Pins the three things the panel exists to state (name, arrival time,
    pending-vs-applied), the rendering discipline (a message body containing
    markup and an inline `<script>` must survive as TEXT: the same reason the
    PRD dialog never touches `innerHTML`), and that the shared single dialog
    does not stack across the 4s `load()` rebuild behind it.
    """
    from ralphd.engine.state import STEERING_CONSUMED_FILE, format_local_time, steering_entries

    registry = tmp_path / "registry"
    applied_body = ("Stop deriving cost from <b>zero</b> quotes & "
                    "do not <script>alert(1)</script>.\n")
    pending_body = "Also: prefix every commit with `task NNN:`.\n"

    run_dir = _write_dead_run(registry, "run-steer-hist", state="succeeded",
                              verdict="verified")
    sdir = run_dir / "steering"
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "001-cost-zero-quote.md").write_text(applied_body)
    (sdir / "002-commit-prefix.md").write_text(pending_body)
    (sdir / STEERING_CONSUMED_FILE).write_text(json.dumps(["001-cost-zero-quote.md"]))
    # a run nobody ever steered, for the notice
    _write_dead_run(registry, "run-unsteered", state="failed", verdict="unverified")

    arrived = format_local_time(steering_entries(run_dir)[0]["ts"])

    server = UiServer(registry)
    server.wait_ready()
    try:
        pw.open(f"{server.base}/#/run/run-steer-hist")
        _wait_for(pw, "document.body.innerText", "Steering history")
        _wait_for_count_ge(pw, _STEERING_ITEMS, 2)

        rows = pw.eval_js(_STEERING_ROW_TEXT)
        # oldest first, as the engine numbered them; each row carries the
        # state, the operator's own name, the server-formatted arrival time
        # and the file name
        assert rows.index("applied") < rows.index("pending"), rows
        assert "cost-zero-quote" in rows and "commit-prefix" in rows, rows
        assert "001-cost-zero-quote.md" in rows, rows
        assert arrived in rows, (arrived, rows)
        assert pw.eval_js(_STEERING_STATES).strip('"') == "applied,pending"
        assert int(pw.eval_js(_DIALOGS)) == 0
        pw.screenshot(SCREENSHOTS_DIR / "19-steering-history.png")

        # -- the body opens in THE shared dialog, as text ------------------
        pw.click('.steering-item[data-steering-file="001-cost-zero-quote.md"]')
        body = _wait_for(pw, "document.querySelector('.text-dialog').textContent",
                         "Stop deriving cost")
        assert "Stop deriving cost from <b>zero</b> quotes & " \
               "do not <script>alert(1)</script>." in body, body
        assert "state: applied" in body, body
        assert arrived in body, body
        assert "on-disk snapshot" in body, body
        # ...and only that message
        assert "commit-prefix" not in body and "task NNN" not in body, body
        # text nodes only: nothing was parsed as markup
        assert int(pw.eval_js(
            "document.querySelectorAll('.text-dialog script, .text-dialog b').length")) == 0
        assert pw.eval_js("document.querySelector('dialog.text-dialog').open") == "true"
        pw.screenshot(SCREENSHOTS_DIR / "20-steering-dialog.png")

        # -- it survives a full 4s poll without stacking -------------------
        time.sleep(5.0)
        assert int(pw.eval_js(_STEERING_ITEMS)) == 2       # the panel re-rendered
        assert int(pw.eval_js(_DIALOGS)) == 1              # ...behind ONE dialog
        assert pw.eval_js("document.querySelector('dialog.text-dialog').open") == "true"

        pw.click(".text-dialog .dialog-close button")
        deadline = time.time() + scaled(10)
        while time.time() < deadline and pw.eval_js(_DIALOGS) != "0":
            time.sleep(0.2)
        assert int(pw.eval_js(_DIALOGS)) == 0

        # the second message opens its OWN body (one dialog at a time)
        pw.click('.steering-item[data-steering-file="002-commit-prefix.md"]')
        body = _wait_for(pw, "document.querySelector('.text-dialog').textContent",
                         "task NNN")
        assert "state: pending" in body, body
        assert "Stop deriving cost" not in body, body
        assert int(pw.eval_js(_DIALOGS)) == 1

        # -- a run nobody steered says so, in the server's wording ---------
        from ralphd.cli.ui_server import NO_STEERING
        pw.open(f"{server.base}/#/run/run-unsteered")
        notice = _wait_for(pw,
                           "(document.getElementById('steering-notice') || {})"
                           ".textContent || ''", NO_STEERING)
        assert NO_STEERING in notice
        assert int(pw.eval_js(_STEERING_ITEMS)) == 0
    finally:
        server.stop()


def test_steering_entry_appears_pending_then_flips_to_applied(tmp_path, pw, live):
    """Task 017 (#17) against a REAL engine: the panel's whole point is that a
    queued message is visibly *pending* until the loop reads it at an
    iteration boundary, and *applied* afterwards -- so an operator can tell
    "the agent has not seen this yet" from "the agent has it".

    Steered through the hub's own form (the write surface #17 says was the
    only surface), then watched through the same page.

    Task 070 (steer 005 defect 2): the run's FIRST worker iteration is held
    open (`STUB_HOLD_FILE`/`STUB_HOLD_PHASE="worker"`, the same bounded
    barrier task 064 used for the liveness proof) from before the browser
    even opens the page, and released only once `#steer-status` has shown
    "sent" -- i.e. the POST /steering has already been accepted -- so the
    engine can never answer 409 "job finished / steering has no effect"
    because the loop raced ahead to a terminal state while Playwright was
    still filling the form. Before this fix the hold did not exist: a
    fast loop (STUB_SLEEP="1" across 8 iterations, no barrier) could finish
    the whole run inside the real wall-clock time Playwright needs to open
    the page and submit, which is exactly the failure this bounded hold
    rules out rather than papering over with a longer sleep or more
    iterations.
    """
    hold_file = tmp_path / "hold-browser-steering-entry"
    run = live(run_id="steer-hub-ui",
               job={"iterations": 8, "on_complete": "idle"},
               stub_env={"STUB_SLEEP": "1", "STUB_TASKS": "4",
                        "STUB_HOLD_FILE": str(hold_file),
                        "STUB_HOLD_PHASE": "worker", "STUB_HOLD_TIMEOUT_S": "30"})
    run.wait_api()

    server = UiServer(run.registry)
    server.wait_ready()
    try:
        pw.open(f"{server.base}/#/run/{run.run_id}")
        _wait_for(pw, "document.body.innerText", "Steering history")

        pw.fill("#steer-message", "Rendered pending, then applied.")
        pw.fill("#steer-name", "from-browser")
        pw.click("#steer-form button[type=submit]")
        _wait_for(pw, "document.getElementById('steer-status').textContent", "sent")

        hold_file.touch()  # release: let the held worker iteration finish

        # appears within one poll cycle, flagged pending
        _wait_for(pw, _STEERING_STATES, "pending", timeout=20)
        rows = pw.eval_js(_STEERING_ROW_TEXT)
        assert "from-browser" in rows, rows
        pw.screenshot(SCREENSHOTS_DIR / "21-steering-pending.png")

        # ...and flips to applied once the loop consumes it at a boundary
        _wait_for(pw, _STEERING_STATES, "applied", timeout=90)
        assert int(pw.eval_js(_STEERING_ITEMS)) == 1
        pw.screenshot(SCREENSHOTS_DIR / "22-steering-applied.png")

        # the body is the message the operator typed, from the live run
        pw.click(".steering-item")
        body = _wait_for(pw, "document.querySelector('.text-dialog').textContent",
                         "Rendered pending")
        assert "state: applied" in body, body
        assert "on-disk snapshot" not in body, body      # this run is live
    finally:
        hold_file.touch()  # safety: release even if an assertion above raised
        run.wait_terminal(timeout=120)
        server.stop()


_TIMELINE_ITEMS = "document.querySelectorAll('.timeline-item').length"
_TIMELINE_CLICKABLE = "document.querySelectorAll('.timeline-clickable[role=\"button\"]').length"


def test_timeline_row_opens_the_iteration_dialog(tmp_path, pw):
    """Task 020 (#18.1, restructured into labelled regions by #81): clicking a
    timeline row opens THAT iteration's own story as three distinctly
    LABELLED regions matching the on-disk layout -- outcome (`meta.json`)
    FIRST, then input (`prompt.md`), then logs (`output.jsonl`) -- so an
    iteration that ended with a non-zero exit is readable without scrolling
    past the transcript.

    Everything asserted here is a string Python formatted (`ui_server.
    iteration_view` -> `state.iteration_summary_lines`/`read_iteration_prompt`
    + the shared `log_render`), so the hub cannot word an exit reason or a
    cost differently from `ralphctl iteration`; the fixture has no container
    at all, since the endpoint is on-disk by design. Also pins the rendering
    discipline (a transcript containing markup stays TEXT) and that the
    dialog does not stack across the 4s `load()` rebuild behind it.
    """
    from ralphd.cli.ui_server import iteration_view
    from ralphd.engine.state import EXIT_REASON_CLEAN, format_local_time

    registry = tmp_path / "registry"
    run_dir = _write_dead_run(registry, "run-iter-dialog", state="failed",
                              verdict="unverified")
    metas = {
        1: {"number": 1, "phase": "planning", "model": "stub-model", "approach": 1,
            "startedAt": "2026-09-03T09:00:00Z", "endedAt": "2026-09-03T09:04:10Z",
            "exitCode": 0, "error": None,
            "usage": {"input": 10, "output": 20, "totalTokens": 30,
                      "costUSD": 0.0125, "costPriced": True}},
        2: {"number": 2, "phase": "worker", "model": "stub-model", "approach": 2,
            "startedAt": "2026-09-03T09:05:00Z", "endedAt": "2026-09-03T09:22:51Z",
            "exitCode": 7, "error": "pi exited with a broken pipe",
            "usage": {"input": 18, "output": 2118, "totalTokens": 180661,
                      "costUSD": 0.4231, "costPriced": True}},
    }
    texts = {1: "planning transcript line",
             # markup in the transcript must survive as text, like a PRD body
             2: "worker said <b>done</b> and <script>alert(1)</script>"}
    prompts = {1: "# planning prompt\ndo the planning",
              2: "# worker prompt\ndo the work"}
    for n, meta in metas.items():
        d = run_dir / "iterations" / f"{n:04d}"
        d.mkdir(parents=True)
        (d / "meta.json").write_text(json.dumps(meta))
        (d / "prompt.md").write_text(prompts[n])
        (d / "output.jsonl").write_text(json.dumps(
            {"type": "message_end",
             "message": {"content": [{"type": "text", "text": texts[n]}]}}) + "\n")

    server = UiServer(registry)
    server.wait_ready()
    try:
        pw.open(f"{server.base}/#/run/run-iter-dialog")
        _wait_for_count_ge(pw, _TIMELINE_ITEMS, 2)
        assert int(pw.eval_js(_TIMELINE_CLICKABLE)) == 2
        assert int(pw.eval_js(_DIALOGS)) == 0

        # -- the failed worker iteration -----------------------------------
        pw.click('.timeline-item[data-iteration="2"]')
        body = _wait_for(pw, "document.querySelector('.text-dialog').textContent",
                         "iteration: 2")
        title = pw.eval_js("document.querySelector('.text-dialog .dialog-title')"
                           ".textContent")
        assert "Iteration #2" in title and "run-iter-dialog" in title, title
        assert "phase worker" in body and "approach 2" in body, body
        assert format_local_time(metas[2]["startedAt"]) in body, body
        assert format_local_time(metas[2]["endedAt"]) in body, body
        assert "duration:  17m 51s  (total)" in body, body
        assert "error (exit 7): pi exited with a broken pipe" in body, body
        assert "180,661 total (in 18, out 2,118)" in body, body
        assert "$0.4231" in body, body
        assert "worker said <b>done</b> and <script>alert(1)</script>" in body, body
        assert "do the work" in body, body       # the input region's prompt.md
        # ...and only THIS iteration's log/prompt
        assert "planning transcript line" not in body, body
        assert "do the planning" not in body, body

        # -- three distinctly LABELLED regions, outcome FIRST --------------
        region_ids = pw.eval_js(
            "[...document.querySelectorAll('.text-dialog .iteration-region')]"
            ".map(e => e.id).join(',')")
        assert region_ids.strip('"') == (
            "iteration-region-outcome,iteration-region-input,"
            "iteration-region-logs")
        labels = pw.eval_js(
            "[...document.querySelectorAll('.text-dialog .iteration-region-label')]"
            ".map(e => e.textContent).join('|')")
        assert labels.strip('"') == (
            "Outcome (meta.json)|Input (prompt.md)|Logs (output.jsonl)")
        # the outcome fact is readable at the TOP, before the transcript --
        # its region comes first in document order, not just in the string
        outcome_before_logs = pw.eval_js(
            "document.querySelector('#iteration-region-outcome')"
            ".compareDocumentPosition(document.querySelector('#iteration-region-logs'))"
            " & Node.DOCUMENT_POSITION_FOLLOWING")
        assert int(outcome_before_logs) != 0

        # every region's own text came from the server's own field, verbatim
        view = iteration_view(registry, "run-iter-dialog", 2)
        outcome_text = pw.eval_js(
            "document.querySelector('#iteration-region-outcome .dialog-body')"
            ".textContent")
        input_text = pw.eval_js(
            "document.querySelector('#iteration-region-input .dialog-body')"
            ".textContent")
        logs_text = pw.eval_js(
            "document.querySelector('#iteration-region-logs .dialog-body')"
            ".textContent")
        assert (json.loads(outcome_text) if outcome_text.startswith('"')
               else outcome_text) == view["outcomeText"]
        assert (json.loads(input_text) if input_text.startswith('"')
               else input_text) == view["promptText"]
        assert (json.loads(logs_text) if logs_text.startswith('"')
               else logs_text) == view["logsText"]
        # text nodes only: nothing in the transcript was parsed as markup
        assert int(pw.eval_js(
            "document.querySelectorAll('.text-dialog script, .text-dialog b').length")) == 0
        pw.screenshot(SCREENSHOTS_DIR / "23-iteration-dialog.png")

        # -- it survives a full 4s poll without stacking -------------------
        time.sleep(5.0)
        assert int(pw.eval_js(_TIMELINE_ITEMS)) == 2       # timeline re-rendered
        assert int(pw.eval_js(_DIALOGS)) == 1              # ...behind ONE dialog
        assert pw.eval_js("document.querySelector('dialog.text-dialog').open") == "true"

        pw.click(".text-dialog .dialog-close button")
        deadline = time.time() + scaled(10)
        while time.time() < deadline and pw.eval_js(_DIALOGS) != "0":
            time.sleep(0.2)
        assert int(pw.eval_js(_DIALOGS)) == 0

        # -- the other row opens its OWN iteration (keyboard-reachable) ----
        # Task 008 (#57): the same race the job.yaml document dialog above
        # retries through -- the 4s `load()` poll's `renderTimeline` rebuild
        # can replace this row (clearing its focus) between the `.focus()`
        # eval below and the separate `press Enter` invocation, two
        # independent playwright-cli subprocess calls, not one atomic
        # action, through no fault of the row. Proven with a scratch,
        # much-faster poll copy of app.js in
        # artifacts/reports/task-008-timeline-dialog-diagnosis.md: today's
        # single-attempt version failed 10/10 there; this retry loop passed
        # 10/10. Retry the whole focus+press cycle until the dialog opens.
        focus_js = (
            "(() => { const el = document.querySelector('.timeline-item"
            "[data-iteration=\"1\"]'); if (!el) return 'missing';"
            " el.focus(); return document.activeElement === el ? 'focused' : 'lost'; })()")
        deadline = time.time() + scaled(40)
        body = ""
        while time.time() < deadline and "iteration: 1" not in body:
            if pw.eval_js(focus_js).strip('"') != "focused":
                continue
            assert pw.run("press", "Enter").returncode == 0
            for _ in range(10):
                body = pw.eval_js(
                    "document.querySelector('.text-dialog')"
                    " ? document.querySelector('.text-dialog').textContent : ''")
                if "iteration: 1" in body:
                    break
                time.sleep(0.2)
        assert "iteration: 1" in body, body
        assert "phase planning" in body, body
        assert EXIT_REASON_CLEAN in body, body
        assert "planning transcript line" in body, body
        assert "worker said" not in body, body
        assert int(pw.eval_js(_DIALOGS)) == 1
    finally:
        server.stop()


def test_timeline_row_and_dialog_show_the_same_cause_for_a_faulted_iteration(tmp_path, pw):
    """Task 015 (#89, requirement I, hub half): a faulted iteration's cause
    sentence -- `<faultClass> -- <reason>`, `engine.state.iteration_detail`'s
    `causeText` -- is visible on the TIMELINE ROW itself, not only after
    opening the dialog, and the two read the exact same string.

    The fixture is task 013/014's own two-fault fixture (#89) -- iteration 2's
    infra/DNS fault and iteration 5's later, unrelated work fault -- read
    through the SAME `_base_meta` helper `tests/test_cli_iteration_detail.py`'s
    `test_iteration_prints_its_own_cause_task014` asserts against via
    `ralphctl iteration`, so the CLI assertion and this browser assertion agree
    by construction rather than by two hand-written fixtures happening to
    match. Iteration 1 (no fault) proves the row shows NO cause span at all --
    the absence is itself part of the contract (`causeText: None`).
    """
    from ralphd.cli.ui_server import run_detail
    from ralphd.engine.faults import FAULT_REASON_SIGNATURE, FAULT_REASON_WORK

    sys.path.insert(0, str(Path(__file__).parent.parent))
    from tests.component.engine.test_cli_iteration_detail import DNS_ERROR, WORK_ERROR, _base_meta

    registry = tmp_path / "registry"
    run_dir = _write_dead_run(registry, "run-cause-parity", state="failed",
                              verdict="unverified")
    metas = {
        1: _base_meta(1, error=None, exitCode=0, faultClass=None,
                     usage={"totalTokens": 30, "input": 10, "output": 20,
                            "costUSD": 0.0125, "costPriced": True}),
        2: _base_meta(2, error=DNS_ERROR, exitCode=0, faultClass="infra",
                     usage=None),
        5: _base_meta(5, error=WORK_ERROR, exitCode=1, faultClass="work",
                     usage={"totalTokens": 4000, "input": 3000, "output": 1000}),
    }
    for n, meta in metas.items():
        d = run_dir / "iterations" / f"{n:04d}"
        d.mkdir(parents=True)
        (d / "meta.json").write_text(json.dumps(meta))

    server = UiServer(registry)
    server.wait_ready()
    try:
        pw.open(f"{server.base}/#/run/run-cause-parity")
        _wait_for_count_ge(pw, _TIMELINE_ITEMS, 3)

        # -- the server's own payload: the timeline row and the dialog it
        # opens are both built from THIS -- `run_detail`'s `iterations` list
        # is `engine.state.iteration_detail` per number (task 015).
        detail = run_detail(registry, "run-cause-parity")
        by_number = {it["number"]: it for it in detail["iterations"]}
        assert by_number[2]["causeText"] == f"infra -- {FAULT_REASON_SIGNATURE}"
        assert by_number[5]["causeText"] == f"work -- {FAULT_REASON_WORK}"
        assert by_number[1]["causeText"] is None

        # -- the TIMELINE ROW itself names the cause, unopened -------------
        row2 = pw.eval_js(
            "document.querySelector('.timeline-item[data-iteration=\"2\"]')"
            ".textContent")
        assert f"infra -- {FAULT_REASON_SIGNATURE}" in row2, row2
        row5 = pw.eval_js(
            "document.querySelector('.timeline-item[data-iteration=\"5\"]')"
            ".textContent")
        assert f"work -- {FAULT_REASON_WORK}" in row5, row5
        # the unfaulted iteration's row names no cause at all
        row1 = pw.eval_js(
            "document.querySelector('.timeline-item[data-iteration=\"1\"]')"
            ".querySelectorAll('.cause').length")
        assert int(row1) == 0
        pw.screenshot(SCREENSHOTS_DIR / "24-timeline-cause.png")

        # -- the DIALOG the row opens says the very same thing -------------
        pw.click('.timeline-item[data-iteration="2"]')
        body = _wait_for(pw, "document.querySelector('.text-dialog').textContent",
                         "iteration: 2")
        assert f"cause:     infra -- {FAULT_REASON_SIGNATURE}" in body, body
    finally:
        server.stop()


def test_timeline_row_shows_task_id_tier_and_cost(tmp_path, pw):
    """Task 034 (G.2): a hub iteration row names the task it was dispatched
    against, the effective tier it ran at, and its own cost -- beside what
    the row already showed (phase/model/duration/etc).

    `assignedTaskId`/`effectiveTier` are task 027 (F.1)'s dispatch-write
    fields, passed through `engine.state.iteration_detail` verbatim (never
    re-derived -- neither name is in `ITERATION_DERIVED_KEYS`); the cost is
    that SAME iteration's own `costDisplay` (`format_cost(usage,
    decimals=4)`), never recomputed here. Built off the same `_base_meta`
    fixture helper the cause-parity test above uses, so the usage dict this
    asserts against is the one `format_cost` already has coverage for.
    """
    from ralphd.cli.ui_server import run_detail

    sys.path.insert(0, str(Path(__file__).parent.parent))
    from tests.component.engine.test_cli_iteration_detail import _base_meta

    registry = tmp_path / "registry"
    run_dir = _write_dead_run(registry, "run-task-tier-cost", state="failed",
                              verdict="unverified")
    meta = _base_meta(1, assignedTaskId="041", effectiveTier="hard",
                      usage={"input": 10, "output": 20, "totalTokens": 30,
                             "costUSD": 0.0125, "costPriced": True})
    d = run_dir / "iterations" / "0001"
    d.mkdir(parents=True)
    (d / "meta.json").write_text(json.dumps(meta))

    server = UiServer(registry)
    server.wait_ready()
    try:
        pw.open(f"{server.base}/#/run/run-task-tier-cost")
        _wait_for_count_ge(pw, _TIMELINE_ITEMS, 1)

        # -- the server's own payload, the same one the row is built from --
        detail = run_detail(registry, "run-task-tier-cost")
        row_data = detail["iterations"][0]
        assert row_data["assignedTaskId"] == "041"
        assert row_data["effectiveTier"] == "hard"
        cost_display = row_data["costDisplay"]
        assert cost_display and cost_display != "unavailable"

        # -- the TIMELINE ROW itself names all three, unopened -------------
        row_text = pw.eval_js(
            "document.querySelector('.timeline-item[data-iteration=\"1\"]')"
            ".textContent")
        assert "task: 041" in row_text, row_text
        assert "tier: hard" in row_text, row_text
        assert cost_display in row_text, row_text
        pw.screenshot(SCREENSHOTS_DIR / "25-timeline-task-tier-cost.png")
    finally:
        server.stop()


def test_task_table_shows_summed_time_and_cost_across_two_iterations(tmp_path, pw):
    """Task 036 (G.4), inverted for task 001/PRD I.1 (#207/#29): the hub
    tasks table's time/cost columns are AGGREGATED per task, not the last
    iteration's own figures -- a task that took two attempts WITHIN THE
    RUN'S CURRENT APPROACH (a validation-failed re-entry dispatching a
    second iteration against the SAME task id) must show the SUM across
    both -- but that sum must never pick up an EARLIER approach's own dead
    attempt at the same-numbered task id, exactly the cross-approach
    summing bug #207 reported ("$52.50 reported where $8.31 belonged").

    Three iterations, all `assignedTaskId: "030"`, spanning an approach
    boundary: iteration 1 is a STALE approach 1 attempt (a big, easily
    distinguished spend); iterations 2 and 3 are the run's CURRENT approach
    2's own two attempts at the same-numbered task -- a validation-failed
    first attempt and the re-claim that finished it -- each with its own
    duration and its own fully-priced `usage`, built off the same
    `_base_meta` fixture helper task 034's test above uses. The run's own
    `status.json` records `approach: 2` (`_write_dead_run`'s override
    below), so the hub must show ONLY approach 2's own figures for task
    "030" -- the sum of iterations 2 and 3 -- never approach 1's iteration 1
    folded in too. `engine.state.task_totals` sums `durationS` and rolls the
    matching-approach `usage` dicts together (`_accumulate_task_usage`, the
    same algorithm `LoopSupervisor._merge_usage` uses for status.json's own
    buckets), so the expected total is computed here from the SAME two
    (approach-2-only) numbers the fixture writes, never a hand-typed literal
    that could drift from the fixture -- and is asserted to differ from what
    a flat, approach-blind sum of all three iterations would have produced.

    Against the pre-fix `task_totals` (bd94c695, before task 001/32044015
    approach-namespaced the keys), this node fails: a flat `taskId`-only key
    folds iteration 1's stale approach-1 spend into approach 2's task "030"
    row, so `expected_time`/`expected_cost` below do not match what the row
    actually renders (see the commit message for the captured failure).
    """
    from ralphd.cli.ui_server import run_detail

    sys.path.insert(0, str(Path(__file__).parent.parent))
    from tests.component.engine.test_cli_iteration_detail import _base_meta

    registry = tmp_path / "registry"
    run_dir = _write_dead_run(registry, "run-task-totals", state="succeeded",
                              verdict="verified", approach=2)
    (run_dir / "tasks.json").write_text(json.dumps({
        "version": 1, "goal": "ship it",
        "tasks": [{"id": "030", "title": "add the totals column",
                   "status": "completed", "validationAttempts": 1}],
    }))

    # -- a STALE approach 1 attempt at the same-numbered task "030" -- large
    # and easily distinguished spend that must NOT reach approach 2's row --
    meta_stale = _base_meta(1, assignedTaskId="030", approach=1,
                            startedAt="2026-09-01T09:00:00Z",
                            endedAt="2026-09-01T09:10:00Z",
                            usage={"input": 900, "output": 900,
                                   "totalTokens": 1800,
                                   "costUSD": 50.0, "costPriced": True})
    # -- the CURRENT approach 2's own two attempts at task "030" ------------
    meta1 = _base_meta(2, assignedTaskId="030", approach=2,
                       startedAt="2026-09-02T10:00:00Z",
                       endedAt="2026-09-02T10:01:00Z",
                       usage={"input": 10, "output": 20, "totalTokens": 30,
                              "costUSD": 0.01, "costPriced": True})
    meta2 = _base_meta(3, assignedTaskId="030", approach=2,
                       startedAt="2026-09-02T11:00:00Z",
                       endedAt="2026-09-02T11:02:00Z",
                       usage={"input": 15, "output": 25, "totalTokens": 40,
                              "costUSD": 0.02, "costPriced": True})
    for number, meta in ((1, meta_stale), (2, meta1), (3, meta2)):
        d = run_dir / "iterations" / f"{number:04d}"
        d.mkdir(parents=True)
        (d / "meta.json").write_text(json.dumps(meta))

    server = UiServer(registry)
    server.wait_ready()
    try:
        pw.open(f"{server.base}/#/run/run-task-totals")
        _wait_for_count_ge(pw, "document.querySelectorAll('#task-box tbody tr').length", 1)

        # -- the server's own payload -- the expected sum, derived from the
        # SAME two approach-2 iterations, never a hand-typed literal, and
        # never the stale approach-1 iteration's own numbers ---------------
        detail = run_detail(registry, "run-task-totals")
        task_row = detail["tasks"]["tasks"][0]
        assert task_row["id"] == "030"
        expected_time = task_row["timeDisplay"]
        expected_cost = task_row["costDisplay"]
        assert expected_time == "3m"  # 60s + 120s -- NOT + the stale 600s
        assert expected_cost == "$0.0300"  # 0.01 + 0.02 -- NOT + the stale $50
        # -- the cross-approach summing bug's own shape, explicitly refused -
        wrong_time_if_summed_across_approaches = "13m"  # 600 + 60 + 120
        wrong_cost_if_summed_across_approaches = "$50.0300"
        assert expected_time != wrong_time_if_summed_across_approaches
        assert expected_cost != wrong_cost_if_summed_across_approaches

        # -- the TASK TABLE ROW itself shows the summed figure, unopened -----
        row_text = pw.eval_js(
            "document.querySelector('tr.task-row[data-task-id=\"030\"]')"
            ".textContent")
        assert expected_time in row_text, row_text
        assert expected_cost in row_text, row_text
        pw.screenshot(SCREENSHOTS_DIR / "26-task-table-summed-time-cost.png")
    finally:
        server.stop()


def test_task_dialog_lists_the_iterations_behind_its_total(tmp_path, pw):
    """Task 037 (G.5), inverted for task 001/PRD I.1 (#207/#29): the task
    dialog opened from the tasks table lists the INDIVIDUAL iterations the
    row's own timeDisplay/costDisplay total (task 036, G.4) was summed from
    -- each with its tier and its own per-iteration cost -- bounded to
    exactly the run's CURRENT approach's own two iterations against this
    task, never a different task's, and never an EARLIER approach's own
    same-numbered task attempt either.

    Same three-iteration, approach-boundary fixture shape as
    `test_task_table_shows_summed_time_and_cost_across_two_iterations`
    above (task id `030`, a stale approach-1 attempt plus the current
    approach 2's validation-failed-then-re-claim pair) PLUS a FOURTH
    iteration, also in the current approach, dispatched against a
    DIFFERENT task (`999`) -- so the breakdown proves it is bounded to BOTH
    this approach AND this task: never the stale approach-1 iteration
    (iteration #1, same task id, wrong approach) and never the approach-2
    iteration against the unrelated task (#4, same approach, wrong task).

    Against the pre-fix `task_totals` (bd94c695, before task 001/32044015
    approach-namespaced the keys), this node fails: a flat `taskId`-only key
    folds iteration #1's stale approach-1 entry into task "030"'s
    breakdown, so `[b["number"] for b in breakdown] == [2, 3]` below does
    not hold (see the commit message for the captured failure).
    """
    from ralphd.cli.ui_server import run_detail

    sys.path.insert(0, str(Path(__file__).parent.parent))
    from tests.component.engine.test_cli_iteration_detail import _base_meta

    registry = tmp_path / "registry"
    run_dir = _write_dead_run(registry, "run-task-breakdown", state="succeeded",
                              verdict="verified", approach=2)
    (run_dir / "tasks.json").write_text(json.dumps({
        "version": 1, "goal": "ship it",
        "tasks": [{"id": "030", "title": "add the totals column",
                   "status": "completed", "validationAttempts": 1},
                  {"id": "999", "title": "an unrelated task",
                   "status": "completed"}],
    }))

    meta_stale = _base_meta(1, assignedTaskId="030", approach=1,
                            effectiveTier="urgent",
                            startedAt="2026-09-01T09:00:00Z",
                            endedAt="2026-09-01T09:10:00Z",
                            usage={"input": 900, "output": 900,
                                   "totalTokens": 1800,
                                   "costUSD": 50.0, "costPriced": True})
    meta1 = _base_meta(2, assignedTaskId="030", approach=2, effectiveTier="normal",
                       startedAt="2026-09-02T10:00:00Z",
                       endedAt="2026-09-02T10:01:00Z",
                       usage={"input": 10, "output": 20, "totalTokens": 30,
                              "costUSD": 0.01, "costPriced": True})
    meta2 = _base_meta(3, assignedTaskId="030", approach=2, effectiveTier="hard",
                       startedAt="2026-09-02T11:00:00Z",
                       endedAt="2026-09-02T11:02:00Z",
                       usage={"input": 15, "output": 25, "totalTokens": 40,
                              "costUSD": 0.02, "costPriced": True})
    meta3 = _base_meta(4, assignedTaskId="999", approach=2, effectiveTier="normal",
                       startedAt="2026-09-02T12:00:00Z",
                       endedAt="2026-09-02T12:01:00Z",
                       usage={"input": 1, "output": 1, "totalTokens": 2,
                              "costUSD": 0.05, "costPriced": True})
    for number, meta in ((1, meta_stale), (2, meta1), (3, meta2), (4, meta3)):
        d = run_dir / "iterations" / f"{number:04d}"
        d.mkdir(parents=True)
        (d / "meta.json").write_text(json.dumps(meta))

    # -- the server's own payload: what the breakdown must reproduce --------
    detail = run_detail(registry, "run-task-breakdown")
    task_row = next(t for t in detail["tasks"]["tasks"] if t["id"] == "030")
    breakdown = task_row["iterationsBreakdown"]
    assert [b["number"] for b in breakdown] == [2, 3]
    cost1, cost2 = breakdown[0]["costDisplay"], breakdown[1]["costDisplay"]

    server = UiServer(registry)
    server.wait_ready()
    try:
        pw.open(f"{server.base}/#/run/run-task-breakdown")
        _wait_for_count_ge(pw, "document.querySelectorAll('#task-box tbody tr').length", 1)

        pw.click('tr.task-row[data-task-id="030"]')
        body = _wait_for(pw, "document.querySelector('.text-dialog').textContent",
                         "iterations behind this total")
        # -- exactly the two CURRENT-APPROACH iterations task 030's own
        # total was computed from, each with its own tier and cost, and
        # NOT #1 (the stale approach-1 attempt at the same task) and NOT
        # #4 (this approach's OTHER task) ---------------------------------
        assert "#2" in body and "tier: normal" in body, body
        assert "#3" in body and "tier: hard" in body, body
        assert cost1 in body, body
        assert cost2 in body, body
        assert "#1" not in body, body
        assert "#4" not in body, body
        pw.screenshot(SCREENSHOTS_DIR / "27-task-dialog-iteration-breakdown.png")
    finally:
        server.stop()


def test_pre_dispatch_record_run_dir_still_renders(tmp_path, pw):
    """Task 038 (G.6): a run dir written BEFORE the dispatch-record change
    (task 027, F.1's `assignedTaskId`/`effectiveTier` on each iteration's own
    `meta.json`, and task 030, F.4's `engineVersion` on `status.json`) must
    still render -- as blank or an em dash where those fields would have
    gone -- rather than raising anywhere along the chain (`engine.state.
    iteration_detail`/`task_totals`, `ui_server.run_detail`, `app.js`'s
    `renderTimeline`/`renderTasks`/`renderSummary`).

    The fixture is exactly that pre-change shape: `_base_meta()` with none
    of its `over` kwargs used, so the written `meta.json` carries no
    `assignedTaskId`/`effectiveTier` key at all (not merely a null value --
    absent, the way a real pre-027 iteration dir would be), and
    `_write_dead_run`'s default `status.json` (no `engineVersion` kwarg),
    the same default `test_run_page_shows_the_engine_version_it_is_executing`
    (task 035) opts OUT of by passing `engineVersion="0.21.0"` explicitly --
    here it is left out on purpose.
    """
    from ralphd.cli.ui_server import run_detail

    sys.path.insert(0, str(Path(__file__).parent.parent))
    from tests.component.engine.test_cli_iteration_detail import _base_meta

    registry = tmp_path / "registry"
    run_dir = _write_dead_run(registry, "run-pre-dispatch-record",
                              state="succeeded", verdict="verified")
    (run_dir / "tasks.json").write_text(json.dumps({
        "version": 1, "goal": "ship it",
        "tasks": [{"id": "030", "title": "a task from before the change",
                   "status": "completed"}],
    }))
    meta = _base_meta(1)
    assert "assignedTaskId" not in meta and "effectiveTier" not in meta
    d = run_dir / "iterations" / "0001"
    d.mkdir(parents=True)
    (d / "meta.json").write_text(json.dumps(meta))

    # -- the server's own payload never raises building this ----------------
    detail = run_detail(registry, "run-pre-dispatch-record")
    assert detail["iterations"][0].get("assignedTaskId") is None
    assert detail["iterations"][0].get("effectiveTier") is None
    task_row = next(t for t in detail["tasks"]["tasks"] if t["id"] == "030")
    assert "timeDisplay" not in task_row and "costDisplay" not in task_row

    server = UiServer(registry)
    server.wait_ready()
    try:
        pw.open(f"{server.base}/#/run/run-pre-dispatch-record")
        _wait_for_count_ge(pw, _TIMELINE_ITEMS, 1)

        # -- the iteration row: em dash for task and tier ---------------------
        row_text = pw.eval_js(
            "document.querySelector('.timeline-item[data-iteration=\"1\"]')"
            ".textContent")
        assert "task: \u2014" in row_text, row_text
        assert "tier: \u2014" in row_text, row_text

        # -- the tasks table: em dash for time and cost -----------------------
        _wait_for_count_ge(pw, "document.querySelectorAll('#task-box tbody tr').length", 1)
        task_text = pw.eval_js(
            "document.querySelector('tr.task-row[data-task-id=\"030\"]')"
            ".textContent")
        assert "\u2014" in task_text, task_text

        # -- the run page itself: no exception, no "engine: " row at all -----
        body_text = pw.eval_js("document.body.innerText")
        assert "engine: " not in body_text, body_text
        pw.screenshot(SCREENSHOTS_DIR / "28-pre-dispatch-record-run-dir.png")
    finally:
        server.stop()


_DOCUMENT_ITEMS = "document.querySelectorAll('.document-item').length"
_DOCUMENT_BUTTONS = "document.querySelectorAll('button.document-item').length"
_DOCUMENT_ROW_TEXT = (
    "[...document.querySelectorAll('.document-item')]"
    ".map(e => e.dataset.document + ' ' + e.textContent).join(' | ')")


def test_run_detail_opens_the_state_document_dialogs(tmp_path, pw):
    """Task 022 (#18.2): the run's own prose -- the worker's handoff notes, the
    reviewer's findings, the composite PRD and the effective `job.yaml` -- is
    one click away on the run detail page, for a run whose container is gone
    (the case that made #18.2 painful: reading them meant knowing the registry
    layout and `cat`-ing files on the host).

    Pins what each dialog shows (the server's own `state.run_document_text`,
    i.e. exactly what `ralphctl docs` prints), that `job.yaml` arrives REDACTED
    (a staged secret value and a masked key name never reach the page), the
    rendering discipline (a notes body full of markup and an inline `<script>`
    survives as TEXT), that a document this run never wrote is stated rather
    than clickable, and that the single shared dialog does not stack across the
    4s `load()` rebuild behind it.
    """
    from ralphd.cli.llm_profiles import MASK
    from ralphd.cli.ui_server import document_view
    from ralphd.engine.state import (
        JOB_CONFIG_FILE,
        RUN_DOCUMENT_ABSENT,
        RUN_DOCUMENTS,
    )

    # this fixture writes exactly these three documents; every other key in
    # `state.RUN_DOCUMENTS` is absent for a run that never reached
    # `finishing` -- derived here so a new key (like task 006's `debt` row)
    # shifts this count automatically instead of going stale.
    written_keys = {"notes", "findings", "job"}
    expected_button_count = len(written_keys)
    expected_absent_count = len(RUN_DOCUMENTS) - len(written_keys)

    secret = "ghp_browserDocsSecret0123456789"
    registry = tmp_path / "registry"
    run_dir = _write_dead_run(registry, "run-docs-dialog", state="failed",
                              verdict="unverified")
    notes = ("# Handoff notes\n\nstate: <b>5/7</b> done & "
             "<script>alert(1)</script>\nnext: task 023\n")
    (run_dir / "notes.md").write_text(notes)
    (run_dir / "review-findings.md").write_text(
        "# Review findings\n\nApproach 1 missed requirement C.\n")
    # deliberately NOT written: composite-prd.md (this run never restarted)
    cdir = registry / "configs" / "run-docs-dialog"
    (cdir / "creds").mkdir(parents=True)
    (cdir / "creds" / "github.env").write_text(f"GITHUB_TOKEN={secret}\n")
    (cdir / JOB_CONFIG_FILE).write_text(
        'run_id: "run-docs-dialog"\niterations: 25\n'
        'api_token: "tok_abcdefgh12345678"\n'
        f'on_complete_cmd: "curl -H \'Authorization: Bearer {secret}\' https://ci"\n'
        'env: {"AWS_REGION": "eu-west-1"}\n')

    server = UiServer(registry)
    server.wait_ready()
    try:
        pw.open(f"{server.base}/#/run/run-docs-dialog")
        _wait_for_count_ge(pw, _DOCUMENT_ITEMS, 4)
        rows = pw.eval_js(_DOCUMENT_ROW_TEXT)
        assert "notes notes.md" in rows, rows
        assert "findings review-findings.md" in rows, rows
        assert "job job.yaml" in rows, rows
        # a never-written document is listed, in the server's own wording, and
        # is NOT a button (there is nothing to open)
        assert f"composite-prd composite-prd.md {RUN_DOCUMENT_ABSENT}" in rows, rows
        assert int(pw.eval_js(_DOCUMENT_BUTTONS)) == expected_button_count
        # not 1: task 007 added two unconditional `run-record` rows to
        # `state.RUN_DOCUMENTS`, and task 006 (B.1) added `debt`, so a run
        # that never reached `finishing` is missing composite-prd.md,
        # debt.md, run-record.md and run-record.json.
        assert int(pw.eval_js(
            "document.querySelectorAll('[data-document-absent]').length")
            ) == expected_absent_count
        assert int(pw.eval_js(_DIALOGS)) == 0

        # -- the worker's notes --------------------------------------------
        # D.1: this asserts the raw (0.42) view, which the viewer chooses
        pw.eval_js("(localStorage.setItem('ralphd.preview.mode', 'raw'), 'ok')")
        pw.click('button.document-item[data-document="notes"]')
        body = _wait_for(pw, "document.querySelector('.text-dialog').textContent",
                         "document:  notes")
        title = pw.eval_js("document.querySelector('.text-dialog .dialog-title')"
                           ".textContent")
        assert "notes.md" in title and "run-docs-dialog" in title, title
        assert "next: task 023" in body, body
        # markup in an agent-authored document stays TEXT, like a PRD body
        assert "<b>5/7</b>" in body and "<script>alert(1)</script>" in body, body
        assert int(pw.eval_js(
            "document.querySelectorAll('.text-dialog script, .text-dialog b').length")) == 0
        # every line came from the server's own `text`, verbatim
        raw = pw.eval_js("document.querySelector('.text-dialog .dialog-body')"
                         ".textContent")
        dialog_body = json.loads(raw) if raw.startswith('"') else raw
        assert dialog_body == document_view(registry, "run-docs-dialog", "notes")["text"]
        assert "missed requirement C" not in body, body
        pw.screenshot(SCREENSHOTS_DIR / "24-document-dialog.png")

        # -- it survives a full 4s poll without stacking -------------------
        time.sleep(5.0)
        # one row per `RUN_DOCUMENTS` key: notes, findings, job + every
        # absent row (composite-prd, debt, run-record, run-record-json).
        assert int(pw.eval_js(_DOCUMENT_ITEMS)) == len(RUN_DOCUMENTS)  # re-rendered
        assert int(pw.eval_js(_DIALOGS)) == 1             # ...behind ONE dialog
        assert pw.eval_js("document.querySelector('dialog.text-dialog').open") == "true"

        pw.click(".text-dialog .dialog-close button")
        deadline = time.time() + scaled(10)
        while time.time() < deadline and pw.eval_js(_DIALOGS) != "0":
            time.sleep(0.2)
        assert int(pw.eval_js(_DIALOGS)) == 0

        # -- job.yaml, redacted, keyboard-reachable ------------------------
        # A <button> gets Enter/Space from the platform -- but the 4s `load()`
        # poll legitimately replaces the panel's nodes, so a focus taken just
        # before one lands is lost through no fault of the button. Hence: take
        # the focus and press Enter, retrying the whole cycle until the dialog
        # opens (what is asserted is that the button IS focusable and that
        # Enter alone opens it -- never a mouse click here).
        focus_js = (
            "(() => { const el = document.querySelector('button.document-item"
            "[data-document=\"job\"]'); el.focus();"
            " return document.activeElement === el ? 'focused' : 'lost'; })()")
        deadline = time.time() + scaled(40)
        body = ""
        while time.time() < deadline and "document:  job" not in body:
            if pw.eval_js(focus_js).strip('"') != "focused":
                continue
            assert pw.run("press", "Enter").returncode == 0
            for _ in range(10):
                body = pw.eval_js(
                    "document.querySelector('.text-dialog')"
                    " ? document.querySelector('.text-dialog').textContent : ''")
                if "document:  job" in body:
                    break
                time.sleep(0.2)
        assert "document:  job" in body, body
        assert MASK in body, body
        assert secret not in body, "the staged secret value reached the page"
        assert "tok_abcdefgh12345678" not in body, body
        # ...and the harmless config still readable
        assert "iterations: 25" in body and "eu-west-1" in body, body
        assert int(pw.eval_js(_DIALOGS)) == 1

        # -- the findings open their OWN document ---------------------------
        pw.click(".text-dialog .dialog-close button")
        pw.click('button.document-item[data-document="findings"]')
        body = _wait_for(pw, "document.querySelector('.text-dialog').textContent",
                         "document:  findings")
        assert "missed requirement C" in body, body
        assert "next: task 023" not in body, body
        assert int(pw.eval_js(_DIALOGS)) == 1
    finally:
        server.stop()
