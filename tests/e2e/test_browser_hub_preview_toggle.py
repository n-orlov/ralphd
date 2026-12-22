"""D.1: the rendered/raw toggle of the artifact preview and of the PRD, document and reflection dialogs.

Browser tier, one real Chromium page per module. The choice is remembered per viewer in `localStorage`
(one key), the raw view is the 0.42 text-in-a-`<pre>` view, `job.yaml` is never rendered, and a dialog
(which has no artifact base) shows a relative link or image as literal text.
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

RUN_ID = "run-toggle"
MODE_KEY = "ralphd.preview.mode"

PRD = "# The PRD heading\n\nSee [the guide](guide.md) and ![a picture](pic.png) or [web](https://example.invalid/).\n"
NOTE = "# Note heading\n\nSome **bold** words.\n"
REPORT = "# Report heading\n\nwiden the browser tier.\n"
DATA = '{"alpha": [1, 2, 3]}'
JOB_YAML = "# not markdown\nrun_id: run-toggle\n"


@pytest.fixture(scope="module")
def hub(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("preview-toggle")
    registry = tmp / "registry"
    run_dir = _write_dead_run(registry, RUN_ID, state="succeeded", verdict="verified")
    (run_dir / "prd.md").write_text(PRD)
    (run_dir / "notes.md").write_text("# Handoff heading\n\nnext: task 023\n")
    config = registry / "configs" / RUN_ID
    config.mkdir(parents=True)
    (config / "job.yaml").write_text(JOB_YAML)
    artifacts = run_dir / "artifacts"
    (artifacts / "docs").mkdir(parents=True)
    (artifacts / "reflection").mkdir()
    (artifacts / "docs" / "note.md").write_text(NOTE)
    (artifacts / "docs" / "data.json").write_text(DATA)
    (artifacts / "docs" / "job.yaml").write_text(JOB_YAML)
    (artifacts / "reflection" / "report.md").write_text(REPORT)
    server = UiServer(registry)
    server.wait_ready()
    session = Pw(f"hub-toggle-{time.time_ns()}")
    session.open(f"{server.base}/#/run/{RUN_ID}")
    _wait_for(session, "String(document.querySelectorAll('#browse-artifacts').length)", "1")
    try:
        yield session, server
    finally:
        session.close()
        server.stop()


def js(session: Pw, expr: str):
    return json.loads(json.loads(session.eval_js(f"JSON.stringify({expr})")))


def count(session: Pw, selector: str) -> int:
    return js(session, "document.querySelectorAll(%s).length" % json.dumps(selector))


def reload_run_page(session: Pw, server, mode: str | None):
    """Reload the run page; `mode` first sets the stored choice (None clears it)."""
    session.goto(f"{server.base}/#/run/{RUN_ID}")
    if mode is None:
        js(session, "(localStorage.removeItem(%s), true)" % json.dumps(MODE_KEY))
    else:
        js(session, "(localStorage.setItem(%s, %s), true)" % (json.dumps(MODE_KEY), json.dumps(mode)))
    session.reload()
    _wait_for(session, "String(document.querySelectorAll('#browse-artifacts').length)", "1")


def stored(session: Pw):
    return js(session, "localStorage.getItem(%s)" % json.dumps(MODE_KEY))


def open_preview(session: Pw, *path: str):
    session.click("#browse-artifacts")
    for i, part in enumerate(path):
        selector = f'[data-dir="{part}"]' if i < len(path) - 1 else f'[data-file="{"/".join(path)}"]'
        _wait_for(session, f"String(document.querySelectorAll('{selector}').length)", "1")
        session.click(selector)
    _wait_for(session, "String(document.querySelectorAll('.artifact-preview-content').length)", "1")


def open_prd(session: Pw):
    session.click("button.open-prd")
    _wait_for(session, "document.querySelector('.text-dialog .dialog-body').textContent", "PRD heading")


def test_the_artifact_preview_toggle_persists_across_a_reload(hub):
    session, server = hub
    reload_run_page(session, server, None)
    open_preview(session, "docs", "note.md")
    # rendered by default; the toggle says which view is shown
    assert count(session, ".artifact-preview .artifact-preview-content h1.md") == 1
    assert count(session, ".artifact-preview pre.artifact-preview-text") == 0
    assert js(session, "document.querySelector('.artifact-preview .preview-toggle').dataset.previewToggle") == "rendered"
    session.click(".artifact-preview .preview-toggle")
    # raw: the 0.42 view, the file's own text in a <pre>
    assert js(session, "document.querySelector('.artifact-preview pre.artifact-preview-text').textContent") == NOTE
    assert count(session, ".artifact-preview h1.md") == 0
    assert stored(session) == "raw"
    # a reload keeps the choice
    reload_run_page(session, server, "raw")
    open_preview(session, "docs", "note.md")
    assert js(session, "document.querySelector('.artifact-preview pre.artifact-preview-text').textContent") == NOTE
    assert js(session, "document.querySelector('.artifact-preview .preview-toggle').dataset.previewToggle") == "raw"
    # ...and so does the switch back
    session.click(".artifact-preview .preview-toggle")
    assert stored(session) == "rendered"
    session.reload()
    _wait_for(session, "String(document.querySelectorAll('#browse-artifacts').length)", "1")
    open_preview(session, "docs", "note.md")
    assert count(session, ".artifact-preview h1.md") == 1


def test_the_remembered_choice_is_written_by_the_click_and_read_after_a_real_reload(hub):
    session, server = hub
    reload_run_page(session, server, None)
    open_preview(session, "docs", "note.md")
    session.click(".artifact-preview .preview-toggle")           # the click, not the test, stores "raw"
    assert stored(session) == "raw"
    session.reload()                                              # no storage writes by the test
    _wait_for(session, "String(document.querySelectorAll('#browse-artifacts').length)", "1")
    open_preview(session, "docs", "note.md")
    assert count(session, ".artifact-preview pre.artifact-preview-text") == 1
    # a JSON preview follows the same choice and offers the same toggle
    session.click('[data-file="docs/data.json"]')
    _wait_for(session, "String(document.querySelectorAll('.artifact-preview .json-tree, "
                       ".artifact-preview pre.artifact-preview-text').length)", "1")
    assert count(session, ".artifact-preview .json-tree") == 0
    assert js(session, "document.querySelector('.artifact-preview pre.artifact-preview-text').textContent") == DATA
    session.click(".artifact-preview .preview-toggle")
    _wait_for(session, "String(document.querySelectorAll('.artifact-preview .json-tree').length)", "1")


def test_a_dialog_toggle_persists_across_a_reload(hub):
    session, server = hub
    reload_run_page(session, server, None)
    open_prd(session)
    # rendered by default: the PRD heading is a built <h1>, not '# ' text
    assert count(session, ".text-dialog .dialog-rendered h1.md") == 1
    assert count(session, ".text-dialog pre.dialog-body") == 0
    session.click(".text-dialog .preview-toggle")
    body = js(session, "document.querySelector('.text-dialog pre.dialog-body').textContent")
    assert body.startswith("# The PRD heading") and "[the guide](guide.md)" in body
    assert stored(session) == "raw"
    reload_run_page(session, server, "raw")
    open_prd(session)
    assert count(session, ".text-dialog pre.dialog-body") == 1
    assert count(session, ".text-dialog .dialog-rendered") == 0
    assert js(session, "document.querySelector('.text-dialog .preview-toggle').dataset.previewToggle") == "raw"
    session.click(".text-dialog .preview-toggle")
    assert count(session, ".text-dialog .dialog-rendered h1.md") == 1
    assert stored(session) == "rendered"


def test_a_relative_link_and_image_in_a_dialog_render_as_literal_text(hub):
    session, server = hub
    reload_run_page(session, server, "rendered")
    open_prd(session)
    text = js(session, "document.querySelector('.text-dialog .dialog-rendered').textContent")
    assert "[the guide](guide.md)" in text and "![a picture](pic.png)" in text
    assert count(session, ".text-dialog .dialog-rendered img") == 0
    assert count(session, ".text-dialog .dialog-rendered a[data-artifact]") == 0
    # the only link is the absolute one
    assert js(session, "[...document.querySelectorAll('.text-dialog .dialog-rendered a')].map((a) => a.href)") == [
        "https://example.invalid/"]


def test_the_document_and_reflection_dialogs_have_the_toggle_and_job_yaml_stays_raw(hub):
    session, server = hub
    reload_run_page(session, server, "rendered")
    session.click('button.document-item[data-document="notes"]')
    _wait_for(session, "document.querySelector('.text-dialog').textContent", "Handoff heading")
    assert count(session, ".text-dialog .dialog-rendered h1.md") == 1
    session.click(".text-dialog .preview-toggle")
    assert "# Handoff heading" in js(session, "document.querySelector('.text-dialog pre.dialog-body').textContent")
    # job.yaml: no toggle and the raw <pre>, whatever the stored choice is
    reload_run_page(session, server, "rendered")
    session.click('button.document-item[data-document="job"]')
    _wait_for(session, "document.querySelector('.text-dialog').textContent", "run_id: run-toggle")
    assert count(session, ".text-dialog .preview-toggle") == 0
    assert count(session, ".text-dialog .dialog-rendered") == 0
    assert "run_id: run-toggle" in js(session, "document.querySelector('.text-dialog pre.dialog-body').textContent")
    # the reflection report dialog
    reload_run_page(session, server, "rendered")
    session.click('button.artifact-item[data-artifact-key="report"]')
    _wait_for(session, "document.querySelector('.text-dialog').textContent", "Report heading")
    assert count(session, ".text-dialog .dialog-rendered h1.md") == 1
    session.click(".text-dialog .preview-toggle")
    assert "# Report heading" in js(session, "document.querySelector('.text-dialog pre.dialog-body').textContent")


def test_job_yaml_in_the_artifact_preview_stays_raw(hub):
    session, server = hub
    reload_run_page(session, server, "rendered")
    open_preview(session, "docs", "job.yaml")
    assert count(session, ".artifact-preview .preview-toggle") == 0
    assert js(session, "document.querySelector('.artifact-preview pre.artifact-preview-text').textContent") == JOB_YAML
    reload_run_page(session, server, None)
