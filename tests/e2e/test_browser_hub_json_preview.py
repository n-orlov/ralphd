"""D.1: the hub shows `.json` / `.jsonl` artifact previews as a coloured token tree.

Browser tier, one real Chromium page per module. The goldens call `renderJsonPreview` (the page's own builder)
on valid, deeply nested, invalid, truncated, oversized and JSONL input and compare the `outerHTML`; the real-route tests open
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
    # nested deeper than a recursive builder survives, well under the size limit
    (artifacts / "deep.json").write_text('{"a":' * 20000 + "1" + "}" * 20000)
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
        '<pre class="artifact-preview-json json-tree">'
        '<span class="json-row">{</span>'
        '<span class="json-row" style="--json-depth: 1;">'
        '<span class="json-key">"a"</span>: <span class="json-number">1</span>,</span>'
        '<span class="json-row" style="--json-depth: 1;"><span class="json-key">"b"</span>: [</span>'
        '<span class="json-row" style="--json-depth: 2;"><span class="json-bool">true</span>,</span>'
        '<span class="json-row" style="--json-depth: 2;"><span class="json-null">null</span>,</span>'
        '<span class="json-row" style="--json-depth: 2;"><span class="json-string">"s"</span></span>'
        '<span class="json-row" style="--json-depth: 1;">],</span>'
        '<span class="json-row" style="--json-depth: 1;"><span class="json-key">"c"</span>: {},</span>'
        '<span class="json-row" style="--json-depth: 1;"><span class="json-key">"d"</span>: []</span>'
        '<span class="json-row">}</span>'
        '</pre>')


def test_golden_scalar_json_documents(hub):
    session, _ = hub
    assert render(session, '"just a string"') == (
        '<pre class="artifact-preview-json json-tree"><span class="json-row">'
        '<span class="json-string">"just a string"</span></span></pre>')
    assert render(session, " 1.5e3 ") == (
        '<pre class="artifact-preview-json json-tree"><span class="json-row">'
        '<span class="json-number">1500</span></span></pre>')
    assert render(session, "[1e400, -1e400]") == (
        '<pre class="artifact-preview-json json-tree"><span class="json-row">[</span>'
        '<span class="json-row" style="--json-depth: 1;"><span class="json-number">Infinity</span>,</span>'
        '<span class="json-row" style="--json-depth: 1;"><span class="json-number">-Infinity</span></span>'
        '<span class="json-row">]</span></pre>')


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
        '<div class="json-record"><pre class="json-line"><span class="json-row">{</span>'
        '<span class="json-row" style="--json-depth: 1;">'
        '<span class="json-key">"a"</span>: <span class="json-number">1</span></span>'
        '<span class="json-row">}</span></pre></div>'
        '<div class="json-record json-record-invalid"><span class="json-invalid-marker">(not valid JSON)</span>'
        '<pre class="json-raw-line">not json {</pre></div>'
        # the interior blank CRLF line does not parse either: kept raw (empty) behind the marker, never dropped
        '<div class="json-record json-record-invalid"><span class="json-invalid-marker">(not valid JSON)</span>'
        '<pre class="json-raw-line"></pre></div>'
        '<div class="json-record"><pre class="json-line"><span class="json-row">[</span>'
        '<span class="json-row" style="--json-depth: 1;"><span class="json-bool">true</span></span>'
        '<span class="json-row">]</span></pre></div>'
        '</div>')


def test_golden_jsonl_keeps_every_blank_or_whitespace_line_raw_and_marked(hub):
    session, _ = hub
    marked = ('<div class="json-record json-record-invalid"><span class="json-invalid-marker">(not valid JSON)</span>'
              '<pre class="json-raw-line">%s</pre></div>')
    one = ('<div class="json-record"><pre class="json-line"><span class="json-row">'
           '<span class="json-number">1</span></span></pre></div>')
    wrap = '<div class="artifact-preview-json json-tree json-lines">%s</div>'
    # four lines in, four records out: blank, whitespace-only (kept as written) and a last line with no newline
    assert render(session, "1\n\n \t \n1", jsonl=True) == wrap % (one + marked % "" + marked % " \t " + one)
    # a file of blank lines is still rendered line by line, each one marked
    assert render(session, "\n\n", jsonl=True) == wrap % (marked % "" + marked % "")
    # only the empty segment after the final newline is not a line
    assert render(session, "1\n", jsonl=True) == wrap % one


def test_golden_empty_jsonl_and_truncated_jsonl_stay_raw(hub):
    session, _ = hub
    assert render(session, "", jsonl=True) is None
    assert render(session, '{"a": 1}\n', jsonl=True, truncated=True) is None


def rows(session: Pw, text_expr: str, opts: str = "{}", pick: str = "") -> list:
    """`[depth, textContent]` per `.json-row` of the tree `renderJsonPreview` builds for the text `text_expr`
    evaluates to in the page; `pick` filters the row indices kept (all of them when empty)."""
    return js(session, "(() => { const n = renderJsonPreview(%s, %s); if (!n) return null;"
                       " const r = [...n.querySelectorAll('.json-row')].map((e) =>"
                       " [Number(e.style.getPropertyValue('--json-depth') || 0), e.textContent]);"
                       " return %s; })()" % (text_expr, opts, "r.filter((_, i) => %s)" % pick if pick else "r"))


def pretty_rows(value) -> list:
    """What `rows` must read for `value`: `json.dumps(indent=2)`'s lines as `[depth, text]`."""
    return [[(len(ln) - len(ln.lstrip(" "))) // 2, ln.lstrip(" ")] for ln in json.dumps(value, indent=2).split("\n")]


def test_deep_nesting_at_the_size_limit_renders_as_a_tree(hub):
    """D.1 makes no exception for depth: a valid, untruncated document at the 256 KiB limit renders as a tree
    however deep it nests. 131072 nested arrays are exactly 262144 bytes -- the deepest document the limit
    admits -- and every one of their 262143 rows is there, indented by its depth."""
    session, _ = hub
    deep = "'['.repeat(131072) + ']'.repeat(131072)"
    assert js(session, "new TextEncoder().encode(%s).length" % deep) == 256 * 1024
    assert js(session, "renderJsonPreview(%s, {}).querySelectorAll('.json-row').length" % deep) == 262143
    first_last = rows(session, deep, pick="i < 2 || (i > 131069 && i < 131073) || i > 262140")
    assert first_last == [[0, "["], [1, "["], [131070, "["], [131071, "[]"], [131070, "]"], [1, "]"], [0, "]"]]


def test_deep_objects_and_arrays_render_pretty_printed(hub):
    session, _ = hub
    levels = 3000
    value = {"k": [{"v": [1, None]}]}
    for _ in range(levels):
        value = {"k": [value, "s"]}
    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(20 * levels)  # json.dumps(indent=2) recurses per level
    try:
        expected = pretty_rows(value)
    finally:
        sys.setrecursionlimit(limit)
    # built in the page: the text is too big for one command line
    session.eval_js("(() => { let v = {k: [{v: [1, null]}]}; for (let i = 0; i < %d; i++) v = {k: [v, 's']};"
                    " window.__deepText = JSON.stringify(v); return 0; })()" % levels)
    assert rows(session, "window.__deepText") == expected
    # the jsonl view builds each record the same way
    assert rows(session, "window.__deepText + '\\n' + window.__deepText", "{jsonl: true}") == expected * 2


def test_each_row_is_indented_by_its_depth_in_the_page(hub):
    session, _ = hub
    pads = js(session, "(() => { const n = renderJsonPreview('{\"a\": {\"b\": [1]}}', {});"
                       " document.body.appendChild(n);"
                       " const p = [...n.querySelectorAll('.json-row')].map((r) => parseFloat(getComputedStyle(r)"
                       ".paddingLeft)); n.remove(); return p; })()")
    assert pads[0] == 0 and pads[1] > 0, pads
    assert pads[2] == 2 * pads[1] and pads[3] == 3 * pads[1], pads
    assert pads[-1] == 0 and pads[-2] == pads[1], pads


# ------------------------------------------------------------------ the real routes


def test_a_valid_json_artifact_opens_as_a_tree(hub):
    session, server = hub
    open_preview(session, server, "valid.json")
    assert js(session, "document.querySelectorAll('.artifact-preview pre.json-tree').length") == 1
    classes = js(session, "[...document.querySelectorAll('.artifact-preview .json-tree span')]"
                          ".map((s) => s.className)")
    assert {"json-key", "json-string", "json-number", "json-bool", "json-null"} <= set(classes)
    assert js(session, "[...document.querySelectorAll('.artifact-preview .json-tree .json-row')].map((e) =>"
                       " [Number(e.style.getPropertyValue('--json-depth') || 0), e.textContent])") == (
        pretty_rows(VALID))


def test_a_deeply_nested_json_artifact_opens_as_a_tree_with_no_dialog(hub):
    session, server = hub
    open_preview(session, server, "deep.json")
    assert js(session, "document.querySelectorAll('.artifact-preview pre.json-tree').length") == 1
    assert js(session, "document.querySelectorAll('.artifact-preview pre.artifact-preview-text').length") == 0
    assert js(session, "document.querySelectorAll('.artifact-preview .json-tree .json-row').length") == 2 * 20000 + 1
    assert js(session, "document.querySelectorAll('dialog[open]').length") == 1  # only the browse modal itself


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
    assert js(session, "document.querySelectorAll('.artifact-preview .json-record').length") == 4
    assert js(session, "[...document.querySelectorAll('.artifact-preview .json-invalid-marker')]"
                       ".map((m) => m.nextSibling.textContent)") == ["not json at all", ""]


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
                          "const c = [...n.querySelectorAll('.json-row > span')].map((s) => getComputedStyle(s).color);"
                          "n.remove(); return c; })()")
    assert len(colours) == 5 and len(set(colours)) == 5, colours
