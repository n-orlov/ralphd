"""D.1: the hub shows `.json` / `.jsonl` artifact previews as a coloured token tree.

Browser tier, one real Chromium page per module. The goldens call `renderJsonPreview` (the page's own builder)
on valid, invalid, truncated, oversized and JSONL input and compare the `outerHTML`; the real-route tests open
files through the browse modal, so the server's own `truncated`/`truncationNotice`/`bytes` fields decide.
"""

from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
from tests.component.hub.test_cli_ui import UiServer, _write_dead_run
from tests.e2e.test_browser_hub import Pw, _skip_reason, _wait_for

pytestmark = [pytest.mark.browser,
              pytest.mark.skipif(_skip_reason() is not None, reason=_skip_reason() or "")]

RUN_ID = "run-json"
WEB = Path(__file__).resolve().parents[2] / "src" / "ralphd" / "cli" / "web"

VALID = {"name": "ralphd", "n": 3, "ok": True, "none": None, "list": [1, "two"], "empty": [], "obj": {}}
HOSTILE = '{"<img src=x onerror=window.__pwned=1>": "<script>window.__pwned = 2</script>"}'


@pytest.fixture(scope="module")
def hub(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("json-preview")
    registry = tmp / "registry"
    run_dir = _write_dead_run(registry, RUN_ID, state="succeeded", verdict="verified")
    artifacts = run_dir / "artifacts"
    artifacts.mkdir(parents=True)
    (artifacts / "valid.json").write_text(json.dumps(VALID))
    (artifacts / "hostile.json").write_text(HOSTILE)
    (artifacts / "invalid.json").write_text('{"a": 1,}')
    (artifacts / "records.jsonl").write_text('{"a": 1}\nnot json at all\n\n[true, null]\n')
    # 300 KiB of valid JSON: over the 256 KiB tree limit, under the server's preview cap
    (artifacts / "oversized.json").write_text(json.dumps({"pad": "x" * (300 * 1024)}))
    # over the server's preview cap: the server truncates it and sends a notice
    (artifacts / "truncated.json").write_text(json.dumps({"pad": "y" * (1100 * 1024)}))
    server = UiServer(registry)
    server.wait_ready()
    session = Pw(f"hub-json-{time.time_ns()}")
    session.open(f"{server.base}/#/run/{RUN_ID}")
    _wait_for(session, "String(document.querySelectorAll('#browse-artifacts').length)", "1")
    try:
        yield session, server
    finally:
        session.close()
        server.stop()


def js(session: Pw, expr: str):
    return json.loads(json.loads(session.eval_js(f"JSON.stringify({expr})")))


def render(session: Pw, text: str, **opts) -> str | None:
    """`outerHTML` of what `renderJsonPreview` builds, or None when it stays raw."""
    return js(session, "(() => { const n = renderJsonPreview(%s, %s); return n ? n.outerHTML : null; })()"
              % (json.dumps(text), json.dumps(opts)))


def renders(session: Pw, text_expr: str, opts: str = "{}") -> bool:
    """Whether `renderJsonPreview` builds a tree for the text `text_expr` evaluates to IN THE PAGE (a body too
    big to pass on a command line is built there)."""
    return js(session, "renderJsonPreview(%s, %s) !== null" % (text_expr, opts))


def open_preview(session: Pw, server, name: str):
    session.goto(f"{server.base}/#/run/{RUN_ID}")
    session.reload()
    _wait_for(session, "String(document.querySelectorAll('#browse-artifacts').length)", "1")
    session.click("#browse-artifacts")
    selector = f'[data-file="{name}"]'
    _wait_for(session, f"String(document.querySelectorAll('{selector}').length)", "1")
    session.click(selector)
    _wait_for(session, "String(document.querySelectorAll('.artifact-preview pre, .artifact-preview .json-tree')"
                       ".length > 0)", "true")


# ------------------------------------------------------------------ goldens


def test_golden_valid_json_is_a_pretty_printed_span_tree(hub):
    session, _ = hub
    assert render(session, '{"a":1,"b":[true,null,"s"],"c":{},"d":[]}') == (
        '<pre class="artifact-preview-json json-tree">{\n'
        '  <span class="json-key">"a"</span>: <span class="json-number">1</span>,\n'
        '  <span class="json-key">"b"</span>: [\n'
        '    <span class="json-bool">true</span>,\n'
        '    <span class="json-null">null</span>,\n'
        '    <span class="json-string">"s"</span>\n'
        '  ],\n'
        '  <span class="json-key">"c"</span>: {},\n'
        '  <span class="json-key">"d"</span>: []\n'
        '}</pre>')


def test_golden_scalar_json_documents(hub):
    session, _ = hub
    assert render(session, '"just a string"') == (
        '<pre class="artifact-preview-json json-tree"><span class="json-string">"just a string"</span></pre>')
    assert render(session, " 1.5e3 ") == (
        '<pre class="artifact-preview-json json-tree"><span class="json-number">1500</span></pre>')


def test_golden_invalid_json_stays_raw(hub):
    session, _ = hub
    for text in ('{"a": 1,}', "", "not json", '{"a": 1} trailing'):
        assert render(session, text) is None, text


def test_golden_truncated_json_stays_raw(hub):
    session, _ = hub
    assert render(session, '{"a": 1}') is not None
    assert render(session, '{"a": 1}', truncated=True) is None


def test_golden_oversized_json_stays_raw(hub):
    session, _ = hub
    limit = 256 * 1024
    pad = "(n, c) => JSON.stringify({p: c.repeat(n)})"
    assert renders(session, f"({pad})({limit - 100}, 'x')")
    assert not renders(session, f"({pad})({limit}, 'x')")
    # the file's own size decides too: a short body of a file the server reports as larger
    assert not renders(session, "'{\"a\": 1}'", "{bytes: %d}" % (limit + 1))
    # bytes, not characters: 3-byte characters push a short string over the limit
    assert not renders(session, f"({pad})({limit // 3}, '\u20ac')")


def test_golden_jsonl_renders_line_by_line_with_an_unparsable_line_raw_and_marked(hub):
    session, _ = hub
    assert render(session, '{"a":1}\nnot json {\n\r\n[true]\r\n', jsonl=True) == (
        '<div class="artifact-preview-json json-tree json-lines">'
        '<div class="json-record"><pre class="json-line">{\n'
        '  <span class="json-key">"a"</span>: <span class="json-number">1</span>\n}</pre></div>'
        '<div class="json-record json-record-invalid"><span class="json-invalid-marker">(not valid JSON)</span>'
        '<pre class="json-raw-line">not json {</pre></div>'
        '<div class="json-record"><pre class="json-line">[\n  <span class="json-bool">true</span>\n]</pre></div>'
        '</div>')


def test_golden_jsonl_with_nothing_in_it_and_truncated_jsonl_stay_raw(hub):
    session, _ = hub
    assert render(session, "\n\n", jsonl=True) is None
    assert render(session, '{"a": 1}\n', jsonl=True, truncated=True) is None


def test_a_tree_too_deep_to_build_stays_raw_without_an_error(hub):
    session, _ = hub
    assert not renders(session, "'['.repeat(20000) + ']'.repeat(20000)")


# ------------------------------------------------------------------ the real routes


def test_a_valid_json_artifact_opens_as_a_tree(hub):
    session, server = hub
    open_preview(session, server, "valid.json")
    assert js(session, "document.querySelectorAll('.artifact-preview pre.json-tree').length") == 1
    classes = js(session, "[...document.querySelectorAll('.artifact-preview .json-tree span')]"
                          ".map((s) => s.className)")
    assert {"json-key", "json-string", "json-number", "json-bool", "json-null"} <= set(classes)
    assert js(session, "document.querySelector('.artifact-preview .json-tree').textContent") == (
        json.dumps(VALID, indent=2))


def test_hostile_json_text_stays_text(hub):
    session, server = hub
    open_preview(session, server, "hostile.json")
    assert js(session, "document.querySelectorAll('.artifact-preview img, .artifact-preview script').length") == 0
    assert js(session, "typeof window.__pwned") == "undefined"
    assert "<script>window.__pwned = 2</script>" in js(
        session, "document.querySelector('.artifact-preview .json-tree').textContent")


def test_an_invalid_json_artifact_opens_raw_with_no_dialog(hub):
    session, server = hub
    open_preview(session, server, "invalid.json")
    assert js(session, "document.querySelectorAll('.artifact-preview .json-tree').length") == 0
    assert js(session, "document.querySelector('.artifact-preview pre.artifact-preview-text').textContent") == (
        '{"a": 1,}')
    assert js(session, "document.querySelectorAll('dialog[open]').length") == 1  # only the browse modal itself


def test_a_jsonl_artifact_opens_line_by_line(hub):
    session, server = hub
    open_preview(session, server, "records.jsonl")
    assert js(session, "document.querySelectorAll('.artifact-preview .json-record').length") == 3
    assert js(session, "[...document.querySelectorAll('.artifact-preview .json-invalid-marker')]"
                       ".map((m) => m.nextSibling.textContent)") == ["not json at all"]


def test_an_oversized_json_artifact_opens_raw(hub):
    session, server = hub
    open_preview(session, server, "oversized.json")
    assert js(session, "document.querySelectorAll('.artifact-preview .json-tree').length") == 0
    assert js(session, "document.querySelectorAll('.artifact-preview pre.artifact-preview-text').length") == 1


def test_a_truncated_json_artifact_opens_raw_and_keeps_its_notice(hub):
    session, server = hub
    open_preview(session, server, "truncated.json")
    assert js(session, "document.querySelectorAll('.artifact-preview .json-tree').length") == 0
    assert "preview truncated" in js(session, "document.querySelector('.artifact-preview .artifact-truncated').textContent")
    assert js(session, "document.querySelectorAll('.artifact-preview pre.artifact-preview-text').length") == 1


# ------------------------------------------------------------------ colours in both themes


def test_every_token_class_is_coloured_in_the_light_and_the_dark_theme(hub):
    session, _ = hub
    css = (WEB / "style.css").read_text()
    dark = re.search(r"@media \(prefers-color-scheme: dark\) \{\s*\.json-tree \{(.*?)\}\s*\}", css, re.S)
    assert dark, "no dark palette for the JSON tree"
    light = re.search(r"\.json-tree \{(.*?)\}", css, re.S).group(1)
    for token in ("key", "string", "number", "bool", "null"):
        assert re.search(r"\.json-%s \{ color: var\(--json-%s\); \}" % (token, token), css), token
        assert f"--json-{token}:" in light and f"--json-{token}:" in dark.group(1), token
    # light and dark differ for every token, and the dark text/background pair is not the light one
    for name in ("key", "string", "number", "bool", "null", "bg", "fg"):
        l = re.search(r"--json-%s: (#[0-9a-f]{6})" % name, light).group(1)
        d = re.search(r"--json-%s: (#[0-9a-f]{6})" % name, dark.group(1)).group(1)
        assert l != d, name
    # in the page the five token spans really paint five distinct colours
    colours = js(session, "(() => { const n = renderJsonPreview('{\"k\": [\"s\", 1, true, null]}', {});"
                          "document.body.appendChild(n);"
                          "const c = [...n.querySelectorAll('span')].map((s) => getComputedStyle(s).color);"
                          "n.remove(); return c; })()")
    assert len(colours) == 5 and len(set(colours)) == 5, colours
