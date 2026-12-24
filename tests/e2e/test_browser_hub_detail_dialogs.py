"""Playwright-cli browser e2e tests for the hub's run detail: artifacts and the browse modal, the
approach history, the fault and cost dialogs, deleting a run and the collapsible iteration
history. Split from test_browser_hub.py (the harness and its rules are there) so the extended
browser shards run the hub's tests side by side.
"""

from __future__ import annotations

import base64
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
    _skip_reason,
    _wait_for,
    _wait_for_count_ge,
    pw,
)
from tests.event_wait import scaled

pytestmark = [pytest.mark.browser, pytest.mark.ambient,
              pytest.mark.skipif(_skip_reason() is not None, reason=_skip_reason() or "")]

_DIALOGS = "document.querySelectorAll('dialog.text-dialog').length"


_ARTIFACT_ITEMS = "document.querySelectorAll('.artifact-item').length"
_ARTIFACT_ROW_TEXT = (
    "[...document.querySelectorAll('.artifact-item')]"
    ".map(e => e.dataset.artifact + ' [' + e.dataset.artifactKey + '] '"
    " + e.textContent).join(' | ')")


def test_run_detail_browses_artifacts_and_opens_the_reflect_report(tmp_path, pw, monkeypatch):
    """Task 024 (#18.3): what the job left behind in `artifacts/` -- above all
    the reflect phase's post-mortem report and the prompt/skill diff it proposes
    -- is browsable from the run detail page and opens in a dialog, for a run
    whose container is gone (the case that made #18.3 painful: reading the
    reflect output meant knowing the registry layout and `cat`-ing files).

    Pins the listing (every file under `artifacts/`, well-known ones labelled
    with the name `ralphctl artifacts show` takes), the dialog payload (the
    server's own `state.artifact_text`, i.e. exactly what `ralphctl artifacts
    <run> show` prints), the rendering discipline (a report full of markup and a
    diff full of `<`/`>` survive as TEXT), that the single shared dialog does not
    stack across the 4s `load()` rebuild behind it, and that a run which left
    nothing behind says so in the server's wording instead of showing an empty
    panel.
    """
    from ralphd.cli.ui_server import artifact_view
    from ralphd.engine.state import NO_ARTIFACTS

    registry = tmp_path / "registry"
    run_dir = _write_dead_run(registry, "run-arts-dialog", state="failed",
                              verdict="unverified")
    _write_dead_run(registry, "run-arts-none", state="succeeded",
                    verdict="verified")
    reflection = run_dir / "artifacts" / "reflection"
    reflection.mkdir(parents=True)
    report = ("# Reflection report\n\nApproach 1 died on <b>requirement C</b> & "
              "<script>alert(1)</script>\nnext: widen the browser tier\n")
    (reflection / "report.md").write_text(report)
    (reflection / "suggestions.diff").write_text(
        "--- a/prompts/worker.md\n+++ b/prompts/worker.md\n"
        "@@ -1,2 +1,3 @@\n Worker prompt\n+Run <every> tier before claiming done.\n")
    (run_dir / "artifacts" / "reports").mkdir()
    (run_dir / "artifacts" / "reports" / "pricing-anomaly.md").write_text(
        "# Pricing anomaly\n\nThe gateway quoted 0 for 505,628 tokens.\n")

    server = UiServer(registry)
    server.wait_ready()
    try:
        # On a loaded agent the browser can leave a click unanswered past playwright-cli's 5 s action
        # deadline, even at the wait scale. This session gets four times that, still beneath the
        # 30 s command timeout above it; it has to be set before `open` starts the browser.
        monkeypatch.setenv("PLAYWRIGHT_MCP_TIMEOUT_ACTION", str(round(scaled(20_000))))
        pw.open(f"{server.base}/#/run/run-arts-dialog")
        _wait_for_count_ge(pw, _ARTIFACT_ITEMS, 2)
        rows = pw.eval_js(_ARTIFACT_ROW_TEXT)
        # #294: the section is a summary -- the count, quick links to the
        # ALIASED artifacts that exist (`report`, `suggestions`), and a Browse
        # button; the keyless third file is only in the modal
        assert "reflection/report.md [report]" in rows, rows
        assert "reflection/suggestions.diff [suggestions]" in rows, rows
        assert "pricing-anomaly" not in rows, rows
        assert int(pw.eval_js(_ARTIFACT_ITEMS)) == 2
        assert int(pw.eval_js(_DIALOGS)) == 0
        count_text = pw.eval_js(
            "document.querySelector('#artifact-count').textContent")
        assert "3" in count_text, count_text
        assert pw.eval_js("document.querySelector('#browse-artifacts').textContent"
                          ).strip('"') == "Browse artifacts"

        # -- the reflect report ---------------------------------------------
        # D.1: this asserts the raw (0.42) view, which the viewer chooses
        pw.eval_js("(localStorage.setItem('ralphd.preview.mode', 'raw'), 'ok')")
        pw.click('button.artifact-item[data-artifact-key="report"]')
        body = _wait_for(pw, "document.querySelector('.text-dialog').textContent",
                         "artifact:  reflection/report.md")
        title = pw.eval_js("document.querySelector('.text-dialog .dialog-title')"
                           ".textContent")
        assert "reflection/report.md" in title and "run-arts-dialog" in title, title
        assert "widen the browser tier" in body, body
        # markup in an agent-authored report stays TEXT, like a PRD body
        assert "<b>requirement C</b>" in body, body
        assert "<script>alert(1)</script>" in body, body
        assert int(pw.eval_js(
            "document.querySelectorAll('.text-dialog script, .text-dialog b').length")) == 0
        # every line came from the server's own `text`, verbatim
        raw = pw.eval_js("document.querySelector('.text-dialog .dialog-body')"
                         ".textContent")
        dialog_body = json.loads(raw) if raw.startswith('"') else raw
        assert dialog_body == artifact_view(registry, "run-arts-dialog",
                                            "report")["text"]
        assert "Pricing anomaly" not in body, body
        pw.screenshot(SCREENSHOTS_DIR / "25-artifact-dialog.png")

        # -- it survives a full 4s poll without stacking -------------------
        time.sleep(5.0)
        assert int(pw.eval_js(_ARTIFACT_ITEMS)) == 2      # panel re-rendered
        assert int(pw.eval_js(_DIALOGS)) == 1             # ...behind ONE dialog
        assert pw.eval_js("document.querySelector('dialog.text-dialog').open") == "true"

        pw.click(".text-dialog .dialog-close button")
        deadline = time.time() + scaled(10)
        while time.time() < deadline and pw.eval_js(_DIALOGS) != "0":
            time.sleep(0.2)
        assert int(pw.eval_js(_DIALOGS)) == 0

        # -- the suggested diff, keyboard-reachable -------------------------
        # A <button> gets Enter/Space from the platform -- retry the whole
        # focus+Enter cycle in case a poll re-renders the panel in between
        # (never a mouse click here).
        focus_js = (
            "(() => { const el = document.querySelector('button.artifact-item"
            "[data-artifact-key=\"suggestions\"]'); if (!el) return 'missing';"
            " el.focus();"
            " return document.activeElement === el ? 'focused' : 'lost'; })()")
        deadline = time.time() + scaled(40)
        body = ""
        while time.time() < deadline and "suggestions.diff" not in body:
            if pw.eval_js(focus_js).strip('"') != "focused":
                continue
            assert pw.run("press", "Enter").returncode == 0
            for _ in range(10):
                body = pw.eval_js(
                    "document.querySelector('.text-dialog')"
                    " ? document.querySelector('.text-dialog').textContent : ''")
                if "suggestions.diff" in body:
                    break
                time.sleep(0.2)
        assert "artifact:  reflection/suggestions.diff" in body, body
        # a diff is nothing but `<`/`>`/`+`/`-`: it must arrive verbatim
        assert "+Run <every> tier before claiming done." in body, body
        assert "--- a/prompts/worker.md" in body, body
        assert int(pw.eval_js(_DIALOGS)) == 1
        pw.click(".text-dialog .dialog-close button")

        # -- a run that left nothing behind says so ------------------------
        pw.open(f"{server.base}/#/run/run-arts-none")
        notice = _wait_for(pw, "document.querySelector('#artifacts-notice')"
                               " ? document.querySelector('#artifacts-notice')"
                               ".textContent : ''", NO_ARTIFACTS)
        assert NO_ARTIFACTS in notice, notice
        assert int(pw.eval_js(_ARTIFACT_ITEMS)) == 0
    finally:
        server.stop()


# A real 1x1 PNG (not just the eight magic-byte header): a browser can
# actually decode it, so the test below can assert on `naturalWidth`, not
# merely on the presence of a src attribute.
_PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY"
    "42YAAAAASUVORK5CYII=")


def test_run_detail_artifact_dialog_branches_on_server_kind(tmp_path, pw):
    """Task 025 (#54), now through the browse modal (#294): the preview pane's
    SHAPE is decided from the server's own `kind` field (task 022's magic-byte
    sniff), never from a client-side extension list. A previewable image gets
    an `<img>` pointed at the raw byte route (task 023) and actually renders it
    (`naturalWidth` > 0, not just a src attribute); a tarball -- opaque binary
    -- still gets today's `pull` wording as text, unchanged.

    Also proves the file's NAME does not decide the shape: `renamed.bin` is a
    real PNG under a non-image extension and still gets the image preview,
    because `kind` is sniffed from the bytes, never the name.
    """
    from ralphd.engine.state import ARTIFACT_BINARY

    registry = tmp_path / "registry"
    run_dir = _write_dead_run(registry, "run-arts-kinds", state="succeeded",
                              verdict="verified")
    artifacts = run_dir / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    (artifacts / "screenshot.png").write_bytes(_PNG_1X1)
    (artifacts / "renamed.bin").write_bytes(_PNG_1X1)
    (artifacts / "archive.tar.gz").write_bytes(
        b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\x03" + bytes(range(200)))

    server = UiServer(registry)
    server.wait_ready()
    try:
        pw.open(f"{server.base}/#/run/run-arts-kinds")
        _wait_for(pw, "document.querySelector('#browse-artifacts') ? 'y' : ''",
                  "y")
        assert int(pw.eval_js(_DIALOGS)) == 0
        pw.click("#browse-artifacts")
        _wait_for_count_ge(pw, "document.querySelectorAll('.artifact-row').length", 3)
        assert int(pw.eval_js(_DIALOGS)) == 1

        # -- a previewable image: <img>, not <pre> -------------------------
        pw.click('button[data-file="screenshot.png"]')
        _wait_for(pw, "document.querySelectorAll('.artifact-preview img').length",
                  "1")
        assert int(pw.eval_js(
            "document.querySelectorAll('.artifact-preview pre').length")) == 0
        src = pw.eval_js(
            "document.querySelector('.artifact-preview img').getAttribute('src')")
        assert ("/api/runs/run-arts-kinds/artifacts-raw/screenshot.png"
                in src), src
        width = _wait_for(
            pw, "document.querySelector('.artifact-preview img').naturalWidth",
            "1")
        assert int(width) > 0, width  # the browser actually decoded real bytes
        pw.screenshot(SCREENSHOTS_DIR / "25-artifact-image-dialog.png")

        # -- a real PNG under a non-image extension: still the image -------
        pw.click('button[data-file="renamed.bin"]')
        _wait_for(pw, "(document.querySelector('.artifact-preview img') || {getAttribute: () => ''})"
                      ".getAttribute('src')", "renamed.bin")

        # -- a tarball: today's `pull` wording, plain text, no <img> -------
        pw.click('button[data-file="archive.tar.gz"]')
        body = _wait_for(pw, "document.querySelector('.artifact-preview').textContent",
                         ARTIFACT_BINARY)
        assert ARTIFACT_BINARY in body, body
        assert int(pw.eval_js(
            "document.querySelectorAll('.artifact-preview img').length")) == 0
        assert int(pw.eval_js(
            "document.querySelectorAll('.artifact-preview pre').length")) == 1
    finally:
        server.stop()


def test_run_detail_browse_modal_navigates_searches_previews_and_downloads(
        tmp_path, pw):
    """#294 (E.5): the "Browse artifacts" button opens a modal on the artifacts
    root; the operator enters a directory, searches by name (`q`), previews a
    text file as text and sees a download link on it; an html file previews in
    an `<iframe sandbox>` that carries neither `allow-scripts` nor
    `allow-same-origin`."""
    registry = tmp_path / "registry"
    run_dir = _write_dead_run(registry, "run-arts-modal", state="succeeded",
                              verdict="verified")
    artifacts = run_dir / "artifacts"
    (artifacts / "reports").mkdir(parents=True)
    (artifacts / "reports" / "alpha.md").write_text("# Alpha <b>report</b>\n")
    (artifacts / "reports" / "beta.txt").write_text("beta body\n")
    (artifacts / "reports" / "page.html").write_text(
        "<p>hello</p><script>parent.document.title='pwned'</script>")
    (artifacts / "top.txt").write_text("top body\n")

    server = UiServer(registry)
    server.wait_ready()
    try:
        pw.open(f"{server.base}/#/run/run-arts-modal")
        _wait_for(pw, "document.querySelector('#browse-artifacts') ? 'y' : ''",
                  "y")
        pw.click("#browse-artifacts")
        _wait_for(pw, "document.querySelector('.artifact-browser') "
                      "? document.querySelector('.artifact-rows').textContent : ''",
                  "reports/")
        assert pw.eval_js(
            "document.querySelectorAll('button[data-file=\"top.txt\"]').length") == "1"

        # -- navigate into a directory --------------------------------------
        pw.click('button[data-dir="reports"]')
        _wait_for(pw, "document.querySelector('.artifact-rows').textContent",
                  "alpha.md")
        crumbs = pw.eval_js("document.querySelector('.artifact-crumbs').textContent")
        assert "reports" in crumbs, crumbs
        assert "top body" not in pw.eval_js(
            "document.querySelector('.artifact-rows').textContent")

        # -- search by name ---------------------------------------------------
        pw.fill(".artifact-search", "beta")
        pw.click(".artifact-search-form button")
        _wait_for(pw, "document.querySelectorAll('.artifact-row').length", "1")
        assert "beta.txt" in pw.eval_js(
            "document.querySelector('.artifact-rows').textContent")

        # -- preview a text file as text; a download link on it ---------------
        pw.click('button[data-file="reports/beta.txt"]')
        body = _wait_for(pw, "document.querySelector('.artifact-preview').textContent",
                         "beta body")
        assert "beta body" in body, body
        href = pw.eval_js(
            "document.querySelector('.artifact-preview a.artifact-download')"
            ".getAttribute('href')")
        assert "/api/runs/run-arts-modal/artifacts-download/" in href, href
        assert "beta.txt" in href, href

        # -- html: sandboxed iframe with nothing re-enabled -------------------
        pw.fill(".artifact-search", "page")
        pw.click(".artifact-search-form button")
        _wait_for(pw, "document.querySelectorAll('.artifact-row').length", "1")
        pw.click('button[data-file="reports/page.html"]')
        _wait_for(pw, "document.querySelectorAll('.artifact-preview iframe').length",
                  "1")
        sandbox = pw.eval_js(
            "document.querySelector('.artifact-preview iframe')"
            ".getAttribute('sandbox')")
        assert "allow-scripts" not in sandbox, sandbox
        assert "allow-same-origin" not in sandbox, sandbox
        time.sleep(0.5)
        assert "pwned" not in pw.eval_js("document.title")
    finally:
        server.stop()


# --------------------------------------------------------------------------
# task 026 (#18.4): the fault dialog behind the failure / infra-wait badge
# --------------------------------------------------------------------------

_FAULT_BADGES = "document.querySelectorAll('button.fault-badge').length"
_FAULT_BADGE_KINDS = (
    "Array.from(document.querySelectorAll('button.fault-badge'))"
    ".map(b => b.dataset.faultBadge).join('|')")


def _seed_faulted_run(registry, run_id, *, pending_wait=True, **status):
    """A run dir that faulted on a DNS outage the engine retried -- written the
    way the engine writes it (status.json's degraded contract,
    `iterations/NNNN/meta.json`, `events.jsonl`), with no container at all.

    `pending_wait=False` is the shape a run that RAN OUT of outage budget has on
    disk: `loop._end_infra_wait` puts `infraWait` back to null while `health`
    stays degraded (it only returns to "ok" on recovery).
    """
    error = ("request to https://aigw.internal/v1 failed, reason: getaddrinfo "
             "EAI_AGAIN aigw.internal")
    wait = {"since": "2026-09-04T10:00:31Z", "attempt": 3, "error": error,
            "phase": "worker", "nextAttemptAt": "2026-09-04T10:02:31Z",
            "waitedS": 210.0, "budgetS": 14400.0, "remainingS": 14190.0}
    run_dir = _write_dead_run(registry, run_id, health="degraded",
                              infraWait=wait if pending_wait else None,
                              infraWaitTotalS=210.0, **status)
    it = run_dir / "iterations" / "0003"
    it.mkdir(parents=True)
    (it / "meta.json").write_text(json.dumps({
        "number": 3, "phase": "worker", "approach": 1,
        "startedAt": "2026-09-04T10:00:00Z", "endedAt": "2026-09-04T10:00:31Z",
        "exitCode": 0, "interrupted": False, "timedOut": False,
        "noTrafficTimeout": False, "sawComplete": False, "sawVerified": False,
        "error": error, "faultClass": "infra", "usage": {}}))
    (run_dir / "events.jsonl").write_text("".join(
        json.dumps({"id": n, "type": "infra_retry", "phase": "worker",
                    "attempt": n, "maxAttempts": None, "error": error,
                    "noTrafficTimeout": False, "instantFailure": False,
                    "backoffS": 30.0 * n, "waitedS": 30.0 * n,
                    "budgetS": 14400}) + "\n"
        for n in (1, 2, 3)))
    return run_dir


def _seed_work_faulted_run(registry, run_id, **status):
    """A run that died of a WORK fault: the model was reached, the worker exited
    non-zero, nothing was retried. No degraded card at all -- so the state pill
    is the only badge, which is the case the failure badge exists for."""
    run_dir = _write_dead_run(registry, run_id, state="failed",
                              verdict="unverified", health="ok",
                              infraWait=None, **status)
    it = run_dir / "iterations" / "0002"
    it.mkdir(parents=True)
    (it / "meta.json").write_text(json.dumps({
        "number": 2, "phase": "worker", "approach": 1,
        "startedAt": "2026-09-04T09:00:00Z", "endedAt": "2026-09-04T09:04:00Z",
        "exitCode": 1, "interrupted": False, "timedOut": False,
        "noTrafficTimeout": False, "sawComplete": True, "sawVerified": False,
        "error": "worker exited 1: pytest collection error",
        "faultClass": "work", "usage": {"totalTokens": 12345}}))
    return run_dir


# ---------------------------------------- approach history panel (#24) ----

_APPROACH_ENTRIES = "document.querySelectorAll('.approach-entry').length"
_APPROACH_SEC_VISIBLE = (
    "getComputedStyle(document.getElementById('approach-history-sec'))"
    ".display !== 'none'")


def _seed_approach_history_run(registry, run_id):
    """A dead run with two archived approaches (task 020's fixture files),
    each with its OWN task list and its OWN notes.md/review-findings.md,
    deliberately different from both each other and the live plan -- so a
    row that shows the wrong approach's data is caught."""
    run_dir = _write_dead_run(registry, run_id, state="failed",
                              verdict="unverified", approach=3)
    (run_dir / "tasks.json").write_text(json.dumps(
        {"tasks": [{"id": "901", "title": "live plan, approach 3",
                    "status": "pending"}]}))
    a1 = run_dir / "approaches" / "01"
    a1.mkdir(parents=True)
    (a1 / "tasks.json").write_text(json.dumps(
        {"tasks": [{"id": "001", "title": "approach one, task one",
                    "status": "completed"},
                   {"id": "002", "title": "approach one, task two",
                    "status": "failed",
                    "notes": "gave up: requirement C unmet"}]}))
    (a1 / "notes.md").write_text("# Notes (approach 1)\nran out of budget\n")
    (a1 / "review-findings.md").write_text(
        "# Findings (approach 1)\nmissed requirement C entirely\n")
    a2 = run_dir / "approaches" / "02"
    a2.mkdir(parents=True)
    (a2 / "tasks.json").write_text(json.dumps(
        {"tasks": [{"id": "001", "title": "approach two, task one",
                    "status": "completed"}]}))
    # deliberately no notes.md/review-findings.md for approach 2 -- an
    # archived approach can have nothing to say and must still answer cleanly
    return run_dir


def test_run_detail_approach_history_expands_a_previous_approach(tmp_path, pw):
    """Task 021 (#24): every previous approach `_archive_approach` froze into
    `approaches/NN/` is one collapsed row away, most recent last, expanding to
    that approach's OWN task table and its OWN notes.md/review-findings.md --
    never the live plan's, and never another approach's. A run still on its
    first approach (nothing archived) shows no history panel at all.

    Drives the real accordion (`<details>`/`<summary>`) with a real click, and
    proves the panel consumes only the server's `GET /api/runs/<id>/approaches`
    and `GET /api/runs/<id>/approaches/<n>` -- no client-side counting.
    """
    from ralphd.cli.ui_server import approach_view
    from ralphd.engine.state import RUN_DOCUMENT_ABSENT

    registry = tmp_path / "registry"
    _seed_approach_history_run(registry, "run-approach-hist")
    _write_dead_run(registry, "run-approach-none", state="succeeded",
                    verdict="verified", approach=1)

    server = UiServer(registry)
    server.wait_ready()
    try:
        # -- a run still on its first approach: no panel at all -------------
        pw.open(f"{server.base}/#/run/run-approach-none")
        _wait_for(pw, "document.body.innerText", "succeeded")
        time.sleep(1.0)   # give the async approaches fetch a beat to land
        assert pw.eval_js(_APPROACH_SEC_VISIBLE) == "false"
        assert int(pw.eval_js(_APPROACH_ENTRIES)) == 0

        # -- a run with two archived approaches ------------------------------
        pw.open(f"{server.base}/#/run/run-approach-hist")
        _wait_for_count_ge(pw, _APPROACH_ENTRIES, 2)
        assert pw.eval_js(_APPROACH_SEC_VISIBLE) == "true"
        # most recent last -- approach 1's row precedes approach 2's
        order = pw.eval_js(
            "[...document.querySelectorAll('.approach-entry')]"
            ".map(e => e.dataset.approach).join(',')")
        assert order.strip('"') == "1,2", order
        # collapsed by default, no fetch made yet: the live task table above
        # is untouched by this panel's data
        assert pw.eval_js(
            "document.querySelector('.approach-entry[data-approach=\"1\"]').open"
        ) == "false"
        live_rows = pw.eval_js(
            "[...document.querySelectorAll('#task-box tr[data-task-id]')]"
            ".map(e => e.dataset.taskId).join(',')")
        assert live_rows.strip('"') == "901", live_rows

        # -- expand approach 1's row: its OWN task table shows up -----------
        pw.click('.approach-entry[data-approach="1"] summary')
        rows = _wait_for(
            pw,
            "[...document.querySelectorAll('.approach-entry[data-approach=\"1\"]"
            " tr[data-task-id]')].map(e => e.dataset.taskId).join(',')",
            "001")
        assert "002" in rows, rows
        # the live task table above is untouched -- still the live plan's row
        live_rows = pw.eval_js(
            "[...document.querySelectorAll('#task-box tr[data-task-id]')]"
            ".map(e => e.dataset.taskId).join(',')")
        assert live_rows.strip('"') == "901", live_rows
        pw.screenshot(SCREENSHOTS_DIR / "33-approach-history-expanded.png")

        # -- and its OWN notes.md/review-findings.md, not another approach's --
        assert int(pw.eval_js(
            "document.querySelectorAll('.approach-entry[data-approach=\"1\"]"
            " .document-item').length")) == 2
        assert int(pw.eval_js(_DIALOGS)) == 0
        pw.click('.approach-entry[data-approach="1"]'
                 ' button.document-item[data-document="findings"]')
        body = _wait_for(pw, "document.querySelector('.text-dialog').textContent",
                         "missed requirement C entirely")
        assert "approach 1" in body.lower() or "1" in body, body
        raw = pw.eval_js("document.querySelector('.text-dialog .dialog-body')"
                         ".textContent")
        dialog_body = json.loads(raw) if raw.startswith('"') else raw
        assert dialog_body == approach_view(
            registry, "run-approach-hist", 1)["findings"]["text"]
        pw.click(".text-dialog .dialog-close button")
        deadline = time.time() + scaled(10)
        while time.time() < deadline and pw.eval_js(_DIALOGS) != "0":
            time.sleep(0.2)

        # -- approach 2's row: no notes/findings ever written, still clean ---
        assert pw.eval_js(
            "document.querySelector('.approach-entry[data-approach=\"2\"]').open"
        ) == "false"
        pw.click('.approach-entry[data-approach="2"] summary')
        _wait_for(
            pw,
            "[...document.querySelectorAll('.approach-entry[data-approach=\"2\"]"
            " tr[data-task-id]')].map(e => e.dataset.taskId).join(',')",
            "001")
        text = pw.eval_js(
            "document.querySelector('.approach-entry[data-approach=\"2\"]')"
            ".textContent")
        assert RUN_DOCUMENT_ABSENT in text, text
        assert int(pw.eval_js(
            "document.querySelectorAll('.approach-entry[data-approach=\"2\"]"
            " [data-document-absent]').length")) == 2
    finally:
        server.stop()


def test_run_detail_opens_the_fault_dialog_from_the_badge(tmp_path, pw):
    """Task 026 (#18.4): `state: failed` / `⚠ degraded` told an operator that
    something went wrong and nothing more -- WHICH signature fired, how far up
    the retry ladder the run climbed and how much of the outage budget is gone
    were readable only by knowing `engine/faults.py`' table by heart and
    grepping `events.jsonl` by hand.

    Drives both ways in with a real browser, for runs whose container is gone
    (the on-disk case #18.4 exists for): the failed run's state badge and a
    degraded running run's infra-wait badge. Pins the dialog payload (the
    server's own `state.fault_text`, i.e. exactly what `ralphctl fault` prints,
    as TEXT NODES), that all four facts are in it, that the single shared dialog
    does not stack across the 4s `load()` rebuild behind it, that the badge is
    keyboard-reachable, and that a run which never faulted carries no badge at
    all (nothing to explain, so nothing to click).
    """
    from ralphd.cli.ui_server import fault_view

    registry = tmp_path / "registry"
    _seed_faulted_run(registry, "run-fault-dead", pending_wait=False,
                      state="failed", verdict="unverified",
                      reason="infra outage budget exhausted",
                      abortReason="infra outage budget exhausted")
    _seed_faulted_run(registry, "run-fault-degraded", state="running",
                      verdict=None)
    _seed_work_faulted_run(registry, "run-fault-work")
    _write_dead_run(registry, "run-fault-clean", state="succeeded",
                    verdict="verified")

    server = UiServer(registry)
    server.wait_ready()
    try:
        # -- the failure badge on a terminal failed run ---------------------
        pw.open(f"{server.base}/#/run/run-fault-dead")
        kinds = _wait_for(pw, _FAULT_BADGE_KINDS, "state").strip('"')
        # a run the outage KILLED keeps `health: degraded` on disk, so it
        # carries both ways in -- and both open the same explanation
        assert kinds == "state|infra-wait", kinds
        assert int(pw.eval_js(_DIALOGS)) == 0
        pw.click('button.fault-badge[data-fault-badge="state"]')
        body = _wait_for(pw, "document.querySelector('.text-dialog').textContent",
                         "fault:     infra")
        title = pw.eval_js("document.querySelector('.text-dialog .dialog-title')"
                           ".textContent")
        assert "run-fault-dead" in title, title
        # the four facts #18.4 asked for
        assert "fault:     infra (iteration 3, phase worker)" in body, body
        assert "signature: dns" in body, body
        assert "EAI_AGAIN" in body, body
        assert "ladder:    attempt 3" in body, body
        assert "budget:    " in body and "14400" not in body, body
        # ...and every line of it came from the server, verbatim
        raw = pw.eval_js("document.querySelector('.text-dialog .dialog-body')"
                         ".textContent")
        dialog_body = json.loads(raw) if raw.startswith('"') else raw
        assert dialog_body == fault_view(registry, "run-fault-dead")["text"]
        assert int(pw.eval_js(
            "document.querySelectorAll('.text-dialog script, .text-dialog b')"
            ".length")) == 0
        pw.screenshot(SCREENSHOTS_DIR / "26-fault-dialog.png")

        # -- it survives a full 4s poll without stacking --------------------
        time.sleep(5.0)
        assert int(pw.eval_js(_FAULT_BADGES)) == 2        # card re-rendered
        assert int(pw.eval_js(_DIALOGS)) == 1             # ...behind ONE dialog
        assert pw.eval_js("document.querySelector('dialog.text-dialog').open") == "true"
        pw.click(".text-dialog .dialog-close button")
        deadline = time.time() + scaled(10)
        while time.time() < deadline and pw.eval_js(_DIALOGS) != "0":
            time.sleep(0.2)
        assert int(pw.eval_js(_DIALOGS)) == 0

        # -- the infra-wait badge on a degraded RUNNING run, by keyboard ----
        # A <button> gets Enter/Space from the platform -- but the 4s `load()`
        # replaces the card's nodes, so a focus taken just before one lands is
        # lost through no fault of the button: retry the whole cycle.
        pw.open(f"{server.base}/#/run/run-fault-degraded")
        kinds = _wait_for(pw, _FAULT_BADGE_KINDS, "infra-wait").strip('"')
        assert kinds == "infra-wait", kinds  # running: the outage is the badge
        focus_js = (
            "(() => { const el = document.querySelector('button.fault-badge"
            "[data-fault-badge=\"infra-wait\"]'); el.focus();"
            " return document.activeElement === el ? 'focused' : 'lost'; })()")
        deadline = time.time() + scaled(40)
        body = ""
        while time.time() < deadline and "signature: dns" not in body:
            if pw.eval_js(focus_js).strip('"') != "focused":
                continue
            assert pw.run("press", "Enter").returncode == 0
            for _ in range(10):
                body = pw.eval_js(
                    "document.querySelector('.text-dialog')"
                    " ? document.querySelector('.text-dialog').textContent : ''")
                if "signature: dns" in body:
                    break
                time.sleep(0.2)
        assert "fault:     infra" in body, body
        assert "health:    degraded" in body, body
        assert "gave up" not in body, body     # still in the outage, not dead of it
        assert int(pw.eval_js(_DIALOGS)) == 1
        pw.click(".text-dialog .dialog-close button")

        # -- a WORK fault: the state pill is the only badge -----------------
        pw.open(f"{server.base}/#/run/run-fault-work")
        kinds = _wait_for(pw, _FAULT_BADGE_KINDS, "state").strip('"')
        assert kinds == "state", kinds
        assert int(pw.eval_js("document.querySelectorAll('.infra-wait').length")) == 0
        pw.click('button.fault-badge[data-fault-badge="state"]')
        body = _wait_for(pw, "document.querySelector('.text-dialog').textContent",
                         "fault:     work")
        assert "pytest collection error" in body, body
        # a work fault matches no infra signature -- said out loud, in the
        # server's own wording, not left blank
        assert "signature: " in body, body
        assert "dns" not in body, body
        raw = pw.eval_js("document.querySelector('.text-dialog .dialog-body')"
                         ".textContent")
        dialog_body = json.loads(raw) if raw.startswith('"') else raw
        assert dialog_body == fault_view(registry, "run-fault-work")["text"]
        pw.click(".text-dialog .dialog-close button")

        # -- a run that never faulted has nothing to click ------------------
        pw.open(f"{server.base}/#/run/run-fault-clean")
        _wait_for(pw, "document.body.innerText", "succeeded")
        assert int(pw.eval_js(_FAULT_BADGES)) == 0
        assert int(pw.eval_js("document.querySelectorAll('.infra-wait').length")) == 0
    finally:
        server.stop()


# ------------------------- cost-breakdown dialog (#18.5, task 028) --------
# --------------------------------------------------------------------------

_COST_CELLS = "document.querySelectorAll('button.cost-cell').length"
_COST_CELL_TEXT = (
    "document.querySelector('button.cost-cell')"
    " ? document.querySelector('button.cost-cell').textContent : ''")
_COST_CARD_TEXT = (
    "Array.from(document.querySelectorAll('.usage-grid .stat'))"
    ".filter(s => s.querySelector('.k').textContent === 'cost')"
    ".map(s => s.querySelector('.v').textContent).join('|')")

# The verbatim iteration-1 usage of this very self-development run: the
# AIGW/Bedrock route quoted $0 for half a million billed tokens (task 049), with
# the per-phase/per-approach buckets the engine accumulates around it.
_ZERO_QUOTE_USAGE = {
    "input": 32, "output": 18320, "cacheRead": 438945, "cacheWrite": 48331,
    "totalTokens": 505628, "costUSD": 0,
    "byPhase": {"worker": {"totalTokens": 505628, "costUSD": 0}},
    "byApproach": {"1": {"totalTokens": 505628, "costUSD": 0}},
}

# A run that mixes all three kinds of money: a provider-quoted phase, one whose
# cost was derived from the host-side rate table, one nothing priced at all.
_MIXED_USAGE = {
    "input": 1200, "output": 3400, "totalTokens": 40000,
    "costUSD": 0.5, "costDerivedUSD": 1.25, "costStatus": "partial",
    "byPhase": {
        "planning": {"input": 200, "output": 400, "totalTokens": 10000,
                     "costUSD": 0.5},
        "worker": {"input": 800, "output": 2600, "totalTokens": 20000,
                   "costDerivedUSD": 1.25, "costStatus": "derived"},
        "verify": {"input": 200, "output": 400, "totalTokens": 10000,
                   "costUSD": 0, "costPriced": False, "costStatus": "unknown"},
    },
    "byApproach": {
        "2": {"totalTokens": 10000, "costDerivedUSD": 1.25, "costStatus": "derived"},
        "10": {"totalTokens": 30000, "costUSD": 0.5, "costStatus": "partial"},
    },
}


def test_run_detail_opens_the_cost_dialog_from_the_cost_cell(tmp_path, pw):
    """Task 028 (#18.5): the usage card showed ONE money string over tables of
    raw token counts -- "which phase burned this, and is the figure quoted,
    derived or unavailable?" meant leaving the hub for `ralphctl cost` or reading
    status.json by hand.

    Drives the cell with a real browser, for runs whose container is gone (the
    on-disk case #18.5 exists for). Pins that the headline stays exactly the
    string the card already showed, that the dialog body is the server's own
    `state.cost_breakdown_text` (i.e. what `ralphctl cost` prints) as TEXT
    NODES, that the per-phase/per-approach buckets and the derived/unavailable
    labels are in it, that the single shared dialog does not stack across the 4s
    `load()` rebuild behind it, that the cell is keyboard-reachable, and that
    this run's own implausible zero quote (task 049) opens as `unavailable`
    rather than `$0.00`.
    """
    from ralphd.cli.ui_server import cost_view

    registry = tmp_path / "registry"
    _write_dead_run(registry, "run-cost-mixed", state="succeeded",
                    verdict="verified", usage=_MIXED_USAGE)
    _write_dead_run(registry, "run-cost-zero", state="failed", verdict=None,
                    usage=_ZERO_QUOTE_USAGE)
    _write_dead_run(registry, "run-cost-quiet", state="succeeded",
                    verdict="verified")

    server = UiServer(registry)
    server.wait_ready()
    try:
        # -- the mixed run: click the cost cell ------------------------------
        pw.open(f"{server.base}/#/run/run-cost-mixed")
        cell = _wait_for(pw, _COST_CELL_TEXT, "$").strip('"')
        # the headline is the card's own `costDisplay`, unchanged by becoming
        # clickable -- the value cell holds exactly the same text
        expected = cost_view(registry, "run-cost-mixed")["costDisplay"]
        assert cell == expected, (cell, expected)
        assert pw.eval_js(_COST_CARD_TEXT).strip('"') == expected
        assert int(pw.eval_js(_DIALOGS)) == 0

        pw.click("button.cost-cell")
        body = _wait_for(pw, "document.querySelector('.text-dialog').textContent",
                         "by phase:")
        title = pw.eval_js("document.querySelector('.text-dialog .dialog-title')"
                           ".textContent")
        assert "run-cost-mixed" in title, title
        # the buckets, and every kind of money labelled
        for phase in ("planning", "worker", "verify"):
            assert phase in body, body
        assert "by approach:" in body, body
        assert "derived" in body, body
        assert "unavailable" in body, body
        assert f"cost:      {expected}" in body, body
        # ...and every line of it came from the server, verbatim
        raw = pw.eval_js("document.querySelector('.text-dialog .dialog-body')"
                         ".textContent")
        dialog_body = json.loads(raw) if raw.startswith('"') else raw
        assert dialog_body == cost_view(registry, "run-cost-mixed")["text"]
        assert int(pw.eval_js(
            "document.querySelectorAll('.text-dialog script, .text-dialog b')"
            ".length")) == 0
        pw.screenshot(SCREENSHOTS_DIR / "28-cost-dialog.png")

        # -- it survives a full 4s poll without stacking ---------------------
        time.sleep(5.0)
        assert int(pw.eval_js(_COST_CELLS)) == 1          # card re-rendered
        assert int(pw.eval_js(_DIALOGS)) == 1             # ...behind ONE dialog
        assert pw.eval_js("document.querySelector('dialog.text-dialog').open") == "true"
        pw.click(".text-dialog .dialog-close button")
        deadline = time.time() + scaled(10)
        while time.time() < deadline and pw.eval_js(_DIALOGS) != "0":
            time.sleep(0.2)
        assert int(pw.eval_js(_DIALOGS)) == 0

        # -- this run's own zero quote, opened by keyboard -------------------
        # A <button> gets Enter/Space from the platform -- but the 4s `load()`
        # replaces the card's nodes, so a focus taken just before one lands is
        # lost through no fault of the button: retry the whole cycle.
        pw.open(f"{server.base}/#/run/run-cost-zero")
        cell = _wait_for(pw, _COST_CELL_TEXT, "unavailable").strip('"')
        assert cell == "unavailable", cell     # never $0.00 (#10/task 049)
        focus_js = (
            "(() => { const el = document.querySelector('button.cost-cell');"
            " el.focus();"
            " return document.activeElement === el ? 'focused' : 'lost'; })()")
        deadline = time.time() + scaled(40)
        body = ""
        while time.time() < deadline and "505,628" not in body:
            if pw.eval_js(focus_js).strip('"') != "focused":
                continue
            assert pw.run("press", "Enter").returncode == 0
            for _ in range(10):
                body = pw.eval_js(
                    "document.querySelector('.text-dialog')"
                    " ? document.querySelector('.text-dialog').textContent : ''")
                if "505,628" in body:
                    break
                time.sleep(0.2)
        assert "cost:      unavailable" in body, body
        assert "$0.00" not in body, body
        # the anomaly is NAMED rather than leaving a column of `unavailable`s
        assert "quoted" in body and "zero" in body, body
        assert int(pw.eval_js(_DIALOGS)) == 1
        pw.click(".text-dialog .dialog-close button")

        # -- a run that recorded nothing: the cell says so, and opens ---------
        pw.open(f"{server.base}/#/run/run-cost-quiet")
        _wait_for(pw, "document.body.innerText", "succeeded")
        # no usage at all -> the card has no cost cell to click (nothing was
        # ever reported), and the endpoint would still answer honestly
        assert int(pw.eval_js(_COST_CELLS)) == 0
        assert cost_view(registry, "run-cost-quiet")["hasUsage"] is False
    finally:
        server.stop()


# --------------------------------------------------------------------------
# task 031 (#19): the delete affordance
# --------------------------------------------------------------------------

# The recording stub `docker` (tests/stub-docker/docker): the hub's delete goes
# through the CLI's real removal sequence, and this test is about the browser
# half -- it must not talk to a real daemon to prove that a row disappears.
# `docker_strict` wraps it so that a name it does not hold is answered the way
# Docker answers it (its own missing-object line on stderr): E.2's strict
# container reading takes nothing less as proof a container is absent, and the
# hub refuses a delete (409 DELETE_REFUSED_CONTAINER_UNKNOWN) when it is undecided.
STUB_DOCKER = Path(__file__).parent.parent / "stub-docker" / "docker_strict"

_DIALOG_COUNT = "document.querySelectorAll('dialog').length"
_DELETE_BUTTONS = "document.querySelectorAll('button.delete-run').length"
_ROW_IDS = ("[...document.querySelectorAll('table.run-list tbody tr a')]"
            ".map(a => a.textContent).join(',')")


def _delete_button(run_id: str) -> str:
    return f"document.querySelector('button.delete-run[data-delete-run=\"{run_id}\"]')"


def _row_run_ids(session: Pw) -> list[str]:
    raw = session.eval_js(_ROW_IDS).strip('"')
    return [x for x in raw.split(",") if x]


def _wait_until_gone(session: Pw, run_id: str, timeout=20):
    deadline = time.time() + scaled(timeout)
    ids: list[str] = []
    while time.time() < deadline:
        ids = _row_run_ids(session)
        if run_id not in ids:
            return ids
        time.sleep(0.3)
    raise AssertionError(f"{run_id} still listed after {timeout}s: {ids}")


def test_run_list_and_detail_delete_a_run_behind_a_confirm_dialog(tmp_path, pw):
    """Task 031 (#19): deleting a finished run used to mean leaving the hub for
    `ralphctl stop` + `ralphctl rm`, and the hub had no delete affordance at
    all.

    Drives the real thing in a real Chromium: the run list and the run detail
    page both offer a delete button for a TERMINAL run only, behind a
    confirmation naming the run id; the active run's button is disabled with
    the server's own refusal sentence shown next to it; cancelling leaves the
    run on disk; confirming really removes it (row gone from the table, run
    dir gone from the registry) while the other runs are untouched; and the
    single-dialog invariant holds across the 4s `load()` rebuild behind it.
    """
    from ralphd.cli import ui_server
    registry = tmp_path / "registry"
    _write_dead_run(registry, "del-done", state="succeeded", verdict="verified")
    _write_dead_run(registry, "del-detail", state="failed", verdict=None)
    engine = StubEngineApi(status={
        "runId": "del-live", "state": "running", "verdict": None,
        "phase": "worker", "approach": 1, "iterationsUsed": 2,
        "iterationsBudget": 25, "startedAt": "2026-01-01T00:00:00Z",
    })
    _write_run_with_api(registry, "del-live", engine, state="running", verdict=None)

    server = UiServer(registry, env={
        "RALPHD_DOCKER": str(STUB_DOCKER),
        "STUB_DOCKER_LOG": str(tmp_path / "docker-argv.jsonl"),
    })
    server.wait_ready()
    try:
        # -- the run list: one control per row, enabled only where it works --
        pw.open(server.base)
        _wait_for(pw, "document.body.innerText", "del-done")
        _wait_for_count_ge(pw, _DELETE_BUTTONS, 3)
        assert pw.eval_js(_delete_button("del-done") + ".disabled") == "false"
        assert pw.eval_js(_delete_button("del-detail") + ".disabled") == "false"
        # ...and the live run's is disabled, with the reason SHOWN (the
        # server's `deleteRefusal`, ui_server.DELETE_REFUSED_ACTIVE)
        assert pw.eval_js(_delete_button("del-live") + ".disabled") == "true"
        refusals = pw.eval_js(
            "[...document.querySelectorAll('.delete-refusal')]"
            ".map(e => e.textContent).join('|')").strip('"')
        assert refusals == ui_server.DELETE_REFUSED_ACTIVE.format(state="running"), \
            refusals
        assert "still active" in refusals and "running" in refusals
        assert int(pw.eval_js(_DIALOG_COUNT)) == 0
        pw.screenshot(SCREENSHOTS_DIR / "29-delete-disabled.png")

        # -- cancelling destroys nothing -------------------------------------
        pw.click('button.delete-run[data-delete-run="del-done"]')
        body = _wait_for(pw, "document.querySelector('#delete-dialog').textContent",
                         "del-done")
        assert "cannot be undone" in body, body
        assert int(pw.eval_js(_DIALOG_COUNT)) == 1
        pw.screenshot(SCREENSHOTS_DIR / "30-delete-confirm.png")
        pw.click("#delete-cancel")
        deadline = time.time() + scaled(10)
        while time.time() < deadline and pw.eval_js(_DIALOG_COUNT) != "0":
            time.sleep(0.2)
        assert int(pw.eval_js(_DIALOG_COUNT)) == 0
        assert (registry / "runs" / "del-done").is_dir()
        assert "del-done" in _row_run_ids(pw)

        # -- confirming really deletes it, and does not stack a dialog -------
        pw.click('button.delete-run[data-delete-run="del-done"]')
        _wait_for(pw, "document.querySelector('#delete-dialog').textContent",
                  "del-done")
        time.sleep(5.0)                       # a full 4s poll rebuilds the table
        assert int(pw.eval_js(_DELETE_BUTTONS)) == 3      # ...behind
        assert int(pw.eval_js(_DIALOG_COUNT)) == 1        # ...exactly ONE dialog
        pw.click("#delete-confirm")
        ids = _wait_until_gone(pw, "del-done")
        assert sorted(ids) == ["del-detail", "del-live"], ids
        assert not (registry / "runs" / "del-done").exists()
        assert (registry / "runs" / "del-detail").is_dir()
        assert (registry / "runs" / "del-live").is_dir()
        assert int(pw.eval_js(_DIALOG_COUNT)) == 0        # closed on success

        # -- run detail: the same control, same gate -------------------------
        pw.open(f"{server.base}/#/run/del-live")
        _wait_for(pw, "document.body.innerText", "running")
        _wait_for_count_ge(pw, "document.querySelectorAll('#delete-box button').length", 1)
        assert pw.eval_js(_delete_button("del-live") + ".disabled") == "true"
        detail_text = pw.eval_js("document.body.innerText")
        assert ui_server.DELETE_REFUSED_ACTIVE.format(state="running") in detail_text

        pw.open(f"{server.base}/#/run/del-detail")
        _wait_for(pw, "document.body.innerText", "del-detail")
        _wait_for_count_ge(pw, _DELETE_BUTTONS, 1)
        assert pw.eval_js(_delete_button("del-detail") + ".disabled") == "false"
        pw.click('button.delete-run[data-delete-run="del-detail"]')
        _wait_for(pw, "document.querySelector('#delete-dialog').textContent",
                  "del-detail")
        pw.click("#delete-confirm")
        # nothing left to show: the hub goes back to the list
        _wait_for(pw, "location.hash", "#/")
        ids = _wait_until_gone(pw, "del-detail")
        assert ids == ["del-live"], ids
        assert not (registry / "runs" / "del-detail").exists()
    finally:
        server.stop()
        engine.close()


def test_task_dialog_shows_more_than_the_current_status_task039(tmp_path, pw):
    """Task 039 (PRD I.1): a task detail dialog shows the STATES a task
    passed through, with timestamps and (where recorded) a cause -- not
    only its current status.

    `engine.state.task_transition_history` reads this fact straight off
    the run's own `events.jsonl` "task" events (`LoopSupervisor.
    _emit_task_status`/`_emit_task_changes`, the only writers of that
    event type) -- named here and in the commit message, per this task's
    own success criteria.

    Task `030` bounces pending -> in-progress -> pending (a worker
    deferral, carrying `deferredReason`) -> in-progress -> completed, four
    transitions recorded on `events.jsonl`, while `tasks.json` itself only
    ever shows the LAST of those (`completed`) -- so the dialog listing
    more than one state proves it is reading the transition log, not
    re-deriving anything from the task's current status alone.
    """
    from ralphd.cli.ui_server import run_detail

    registry = tmp_path / "registry"
    run_dir = _write_dead_run(registry, "run-task-transitions",
                              state="succeeded", verdict="verified")
    (run_dir / "tasks.json").write_text(json.dumps({
        "version": 1, "goal": "ship it",
        "tasks": [{"id": "030", "title": "a task that bounced states",
                   "status": "completed", "validationAttempts": 1}],
    }))
    events = [
        {"id": 1, "ts": "2026-09-05T09:00:00Z", "type": "task",
         "taskId": "030", "oldStatus": None, "newStatus": "pending"},
        {"id": 2, "ts": "2026-09-05T09:05:00Z", "type": "task",
         "taskId": "030", "oldStatus": "pending", "newStatus": "in-progress"},
        {"id": 3, "ts": "2026-09-05T09:10:00Z", "type": "task",
         "taskId": "030", "oldStatus": "in-progress", "newStatus": "pending",
         "deferredUntil": "2026-09-06T00:00:00Z",
         "deferredReason": "waiting on an upstream migration"},
        {"id": 4, "ts": "2026-09-06T01:00:00Z", "type": "task",
         "taskId": "030", "oldStatus": "pending", "newStatus": "in-progress"},
        {"id": 5, "ts": "2026-09-06T01:20:00Z", "type": "task",
         "taskId": "030", "oldStatus": "in-progress", "newStatus": "completed"},
    ]
    (run_dir / "events.jsonl").write_text(
        "".join(json.dumps(ev) + "\n" for ev in events))

    # -- the server's own payload: more than the current status -------------
    detail = run_detail(registry, "run-task-transitions")
    task_row = next(t for t in detail["tasks"]["tasks"] if t["id"] == "030")
    history = task_row["transitionHistory"]
    assert [h["newStatus"] for h in history] == [
        "pending", "in-progress", "pending", "in-progress", "completed"]
    assert history[2]["cause"] and "deferred" in history[2]["cause"], history

    server = UiServer(registry)
    server.wait_ready()
    try:
        pw.open(f"{server.base}/#/run/run-task-transitions")
        _wait_for_count_ge(pw, "document.querySelectorAll('#task-box tbody tr').length", 1)

        pw.click('tr.task-row[data-task-id="030"]')
        body = _wait_for(pw, "document.querySelector('.text-dialog').textContent",
                         "state history")
        # -- more than just "status: completed": every intermediate state
        # the task actually passed through is visible, with the recorded
        # deferral cause ------------------------------------------------
        assert "status: completed" in body, body
        assert body.count("in-progress") >= 2, body
        assert "waiting on an upstream migration" in body, body
        assert "2026-09-05" in body or "09/05" in body or "2026" in body, body
        pw.screenshot(SCREENSHOTS_DIR / "29-task-dialog-state-history.png")
    finally:
        server.stop()


def test_iteration_history_and_provisioning_collapse_by_default_task040(tmp_path, pw):
    """Task 040 (PRD I.2), as reworked by #288: the iteration
    history renders collapsed by default at ANY iteration count, and
    "collapsed" means the 3 newest rows stay visible while the older ones
    sit behind a native `<details class="timeline-details">`; the run-detail
    "provisioning (resolved hat -> model)" block renders collapsed by
    default regardless of iteration count.

    Two fixtures -- 14 iterations and 15 -- the old I.2 threshold's own
    boundary, so a regression to the count-based default is caught.
    """
    from ralphd.engine.state import JOB_CONFIG_FILE

    registry = tmp_path / "registry"

    def _make_run(run_id: str, n_iterations: int):
        run_dir = _write_dead_run(registry, run_id, state="succeeded",
                                   verdict="verified")
        for n in range(1, n_iterations + 1):
            d = run_dir / "iterations" / f"{n:04d}"
            d.mkdir(parents=True)
            (d / "meta.json").write_text(json.dumps(
                {"number": n, "phase": "worker", "model": "stub-model",
                 "approach": 1, "startedAt": f"2026-01-01T00:{n:02d}:00Z",
                 "exitCode": 0, "error": None,
                 "endedAt": f"2026-01-01T00:{n:02d}:30Z",
                 "usage": {"totalTokens": 10}}))
        cdir = registry / "configs" / run_id
        cdir.mkdir(parents=True)
        # A minimal job.yaml is enough: `provisioning_table()` resolves
        # every `MODEL_HATS` entry to a default even with no `models:`
        # knob configured, so `provisioningLines` is never empty here.
        (cdir / JOB_CONFIG_FILE).write_text(f'run_id: "{run_id}"\niterations: 25\n')

    _make_run("run-few-iters-040", 14)
    _make_run("run-many-iters-040", 15)

    server = UiServer(registry)
    server.wait_ready()
    try:
        # -- below the old threshold: collapsed by default too ---------------
        pw.open(f"{server.base}/#/run/run-few-iters-040")
        _wait_for_count_ge(pw, "document.querySelectorAll('.timeline-item').length", 14)
        assert int(pw.eval_js("document.querySelectorAll('.timeline-item').length")) == 14
        assert pw.eval_js("document.querySelector('.timeline-details').open") == "false"
        assert int(pw.eval_js(
            "document.querySelectorAll('.timeline-recent .timeline-item').length")) == 3
        summary = pw.eval_js("document.querySelector('.timeline-details summary').textContent")
        assert "14" in summary, summary
        # the model config header (provisioning block) is collapsed
        # regardless of the iteration count on this same page
        assert pw.eval_js("document.querySelector('.provisioning').open") == "false"
        pw.screenshot(SCREENSHOTS_DIR / "30-iteration-history-collapsed-14-task040.png")

        # -- at the old threshold: collapsed by default ----------------------
        pw.open(f"{server.base}/#/run/run-many-iters-040")
        _wait_for_count_ge(pw, "document.querySelectorAll('.timeline-item').length", 15)
        assert int(pw.eval_js("document.querySelectorAll('.timeline-item').length")) == 15
        assert pw.eval_js("document.querySelector('.timeline-details').open") == "false"
        summary2 = pw.eval_js("document.querySelector('.timeline-details summary').textContent")
        assert "15" in summary2, summary2
        assert pw.eval_js("document.querySelector('.provisioning').open") == "false"
        pw.screenshot(SCREENSHOTS_DIR / "31-iteration-history-collapsed-task040.png")
    finally:
        server.stop()


def test_iteration_history_collapse_state_persists_in_localstorage_task041(tmp_path, pw):
    """Task 041 (PRD I.3): the iteration-history collapse state persists in
    `localStorage` under a key scoped per SECTION TYPE (`ralphd.collapse.
    timeline`), not per job -- toggling it on one run renders that same
    choice on a different run, and it survives a hard reload.

    Key shape: `readCollapsePref`/`writeCollapsePref` (`app.js`) read/write
    `localStorage['ralphd.collapse.timeline']`, value the literal string
    "open" or "closed", written on the native `<details>` element's own
    `toggle` event (`wireCollapsePersistence`).

    #288: the default is collapsed (last 3 visible) at any count,
    so the stored "open" preference is what this test proves wins -- an
    expanded section on a reload or on another run can only come from it.
    """
    from ralphd.engine.state import JOB_CONFIG_FILE

    registry = tmp_path / "registry"

    def _make_run(run_id: str, n_iterations: int):
        run_dir = _write_dead_run(registry, run_id, state="succeeded",
                                   verdict="verified")
        for n in range(1, n_iterations + 1):
            d = run_dir / "iterations" / f"{n:04d}"
            d.mkdir(parents=True)
            (d / "meta.json").write_text(json.dumps(
                {"number": n, "phase": "worker", "model": "stub-model",
                 "approach": 1, "startedAt": f"2026-01-01T00:{n:02d}:00Z",
                 "exitCode": 0, "error": None,
                 "endedAt": f"2026-01-01T00:{n:02d}:30Z",
                 "usage": {"totalTokens": 10}}))
        cdir = registry / "configs" / run_id
        cdir.mkdir(parents=True)
        (cdir / JOB_CONFIG_FILE).write_text(f'run_id: "{run_id}"\niterations: 25\n')

    _make_run("run-a-041", 14)
    _make_run("run-b-041", 14)

    server = UiServer(registry)
    server.wait_ready()
    try:
        # -- no preference stored yet: the default (collapsed) governs ------
        pw.open(f"{server.base}/#/run/run-a-041")
        _wait_for_count_ge(pw, "document.querySelectorAll('.timeline-item').length", 14)
        assert pw.eval_js("document.querySelector('.timeline-details').open") == "false"
        assert pw.eval_js("window.localStorage.getItem('ralphd.collapse.timeline')") == "null"

        # -- operator expands then collapses it: the native `<details>`
        # toggle fires, the key shape is exactly `ralphd.collapse.timeline`
        # -> "closed" --------------------------------------------------------
        pw.click(".timeline-details summary")
        _wait_for(pw, "document.querySelector('.timeline-details').open", "true")
        assert pw.eval_js("window.localStorage.getItem('ralphd.collapse.timeline')").strip('"') == "open"
        pw.click(".timeline-details summary")
        _wait_for(pw, "document.querySelector('.timeline-details').open", "false")
        assert pw.eval_js("window.localStorage.getItem('ralphd.collapse.timeline')").strip('"') == "closed"

        # -- restores on reload: same run, same key, still collapsed -------
        pw.reload()
        _wait_for_count_ge(pw, "document.querySelectorAll('.timeline-item').length", 14)
        assert pw.eval_js("document.querySelector('.timeline-details').open") == "false"
        pw.screenshot(SCREENSHOTS_DIR / "32-timeline-collapse-persists-reload-task041.png")

        # -- restores on navigation: a DIFFERENT run still renders collapsed -- the key is scoped by section type, not
        # by job. `goto`, not `open`: `open` launches a fresh non-persistent
        # browser context per call (empty storage every time), which is not
        # what "navigate to another run" means here -----------------------
        pw.goto(f"{server.base}/#/run/run-b-041")
        _wait_for_count_ge(pw, "document.querySelectorAll('.timeline-item').length", 14)
        assert pw.eval_js("document.querySelector('.timeline-details').open") == "false"
        pw.screenshot(SCREENSHOTS_DIR / "33-timeline-collapse-persists-navigation-task041.png")

        # -- operator re-expands it here: the preference flips back to
        # "open" and survives a reload on this same run too ----------------
        pw.click(".timeline-details summary")
        _wait_for(pw, "document.querySelector('.timeline-details').open", "true")
        assert pw.eval_js("window.localStorage.getItem('ralphd.collapse.timeline')").strip('"') == "open"
        pw.reload()
        _wait_for_count_ge(pw, "document.querySelectorAll('.timeline-item').length", 14)
        assert pw.eval_js("document.querySelector('.timeline-details').open") == "true"
    finally:
        server.stop()


def test_iteration_history_collapse_and_persistence_together_task042(tmp_path, pw):
    """Task 042 (PRD I.4): one browser-tier test covers I.2 and I.3
    TOGETHER, in the exact sequence the PRD names: "collapse, reload,
    still collapsed; expand, navigate to another run, still expanded".

    Both runs used here sit AT the I.2 threshold (15 iterations, task 040's
    own default is collapsed) -- so "still expanded" on the second run at
    the end can only be the persisted I.3 preference winning over I.2's own
    default, never a coincidence of that run's own iteration count. That is
    what makes this test cover I.2 and I.3 "together" rather than each in
    isolation the way test_iteration_history_collapse_state_persists_in_
    localstorage_task041 (I.3 alone, both its runs below the threshold) and
    test_iteration_history_collapsed_by_default_above_threshold_task040
    (I.2 alone, no localStorage involved) already do.
    """
    from ralphd.engine.state import JOB_CONFIG_FILE

    registry = tmp_path / "registry"

    def _make_run(run_id: str, n_iterations: int):
        run_dir = _write_dead_run(registry, run_id, state="succeeded",
                                   verdict="verified")
        for n in range(1, n_iterations + 1):
            d = run_dir / "iterations" / f"{n:04d}"
            d.mkdir(parents=True)
            (d / "meta.json").write_text(json.dumps(
                {"number": n, "phase": "worker", "model": "stub-model",
                 "approach": 1, "startedAt": f"2026-01-01T00:{n:02d}:00Z",
                 "exitCode": 0, "error": None,
                 "endedAt": f"2026-01-01T00:{n:02d}:30Z",
                 "usage": {"totalTokens": 10}}))
        cdir = registry / "configs" / run_id
        cdir.mkdir(parents=True)
        (cdir / JOB_CONFIG_FILE).write_text(f'run_id: "{run_id}"\niterations: 25\n')

    _make_run("run-a-042", 15)
    _make_run("run-b-042", 15)

    server = UiServer(registry)
    server.wait_ready()
    try:
        # -- I.2's own default governs first: at the threshold, with no
        # stored preference yet, the section renders collapsed -------------
        pw.open(f"{server.base}/#/run/run-a-042")
        _wait_for_count_ge(pw, "document.querySelectorAll('.timeline-item').length", 15)
        assert pw.eval_js("document.querySelector('.timeline-details').open") == "false"
        assert pw.eval_js("window.localStorage.getItem('ralphd.collapse.timeline')") == "null"

        # -- collapse (a no-op on the rendered state, but it is the click
        # that writes the first preference): reload, still collapsed ------
        pw.click(".timeline-details summary")
        _wait_for(pw, "document.querySelector('.timeline-details').open", "true")
        pw.click(".timeline-details summary")
        _wait_for(pw, "document.querySelector('.timeline-details').open", "false")
        assert pw.eval_js("window.localStorage.getItem('ralphd.collapse.timeline')").strip('"') == "closed"
        pw.reload()
        _wait_for_count_ge(pw, "document.querySelectorAll('.timeline-item').length", 15)
        assert pw.eval_js("document.querySelector('.timeline-details').open") == "false"
        pw.screenshot(SCREENSHOTS_DIR / "34-timeline-collapse-reload-still-collapsed-task042.png")

        # -- expand, navigate to another run AT the same threshold (whose
        # own I.2 default would be collapsed): still expanded there --------
        pw.click(".timeline-details summary")
        _wait_for(pw, "document.querySelector('.timeline-details').open", "true")
        assert pw.eval_js("window.localStorage.getItem('ralphd.collapse.timeline')").strip('"') == "open"
        pw.goto(f"{server.base}/#/run/run-b-042")
        _wait_for_count_ge(pw, "document.querySelectorAll('.timeline-item').length", 15)
        assert pw.eval_js("document.querySelector('.timeline-details').open") == "true"
        pw.screenshot(SCREENSHOTS_DIR / "35-timeline-expand-navigate-still-expanded-task042.png")
    finally:
        server.stop()


def test_run_detail_header_shows_resumed_only_for_a_multi_episode_run(tmp_path, pw):
    """#291 (PRD B.5): the header's `started`/`wall`/`active` rows are the
    server's `timingLines`; `resumed` appears only when the run has more than
    one episode. Asserts the rendered text, not the payload."""
    from ralphd.engine.state import format_local_time

    registry = tmp_path / "registry"
    t0, t0_end, t1, t1_end = ("2026-01-01T00:00:00Z", "2026-01-01T01:00:00Z",
                              "2026-01-01T02:00:00Z", "2026-01-01T03:00:00Z")
    _write_dead_run(registry, "run-one-episode", state="succeeded",
                    startedAt=t0, firstStartedAt=t0, endedAt=t0_end)
    _write_dead_run(registry, "run-two-episodes", state="succeeded",
                    startedAt=t1, firstStartedAt=t0, endedAt=t1_end,
                    pausedTotalS=600.0,
                    previousEndings=[{"startedAt": t0, "endedAt": t0_end,
                                      "reason": "stopped", "verdict": None}])
    server = UiServer(registry)
    server.wait_ready()
    try:
        pw.open(f"{server.base}/#/run/run-one-episode")
        one = _wait_for(pw, "document.body.innerText", "active")
        assert "started" in one and "wall" in one, one
        assert "resumed" not in one, one

        pw.open(f"{server.base}/#/run/run-two-episodes")
        two = _wait_for(pw, "document.body.innerText", "resumed")
        assert format_local_time(t0) in two and format_local_time(t1) in two, two
        assert "wall" in two and "active" in two, two
    finally:
        server.stop()
