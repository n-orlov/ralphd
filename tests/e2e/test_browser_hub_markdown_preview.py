"""D.1: the hub renders `.md` artifact previews as an allowlisted DOM built with `h()`.

Browser tier, one real Chromium page per module. The markdown is untrusted agent text, so the proof has
three parts: the hostile fixture (nothing outside the allowlist, no `on*` attribute, no script ran), the
named golden fixtures (one per construct the renderer accepts), and the two relative-reference cases that
need the real artifact routes (a link that opens its target in the artifact view, an image served through
the raw route and shown loaded).
"""

from __future__ import annotations

import base64
import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
from tests.component.hub.test_cli_ui import UiServer, _write_dead_run
from tests.e2e.test_browser_hub import Pw, _skip_reason, _wait_for
from tests.event_wait import scaled

pytestmark = [pytest.mark.browser,
              pytest.mark.skipif(_skip_reason() is not None, reason=_skip_reason() or "")]

RUN_ID = "run-md"

# PRD D.1 item 1: the only elements the markdown renderer may build.
ALLOWED_TAGS = ["h1", "h2", "h3", "h4", "h5", "h6", "p", "em", "strong", "code", "pre", "ul", "ol", "li",
                "blockquote", "table", "thead", "tbody", "tr", "th", "td", "hr", "a", "img", "br"]

# A 1x1 PNG: the raw route serves only sniffed images.
PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")

HOSTILE = """# Hostile
<script>window.__pwned = 1</script>

<img src=x onerror="window.__pwned = 2">

[js link](javascript:window.__pwned=3) [tab link](java\tscript:window.__pwned=3)

![data image](data:image/png;base64,iVBORw0KGgo=)

<iframe srcdoc="<script>parent.__pwned=4</script>"></iframe>

[outside](../../outside.md) ![outside image](../../outside.png) [rooted](/etc/passwd)

&lt;script&gt;window.__pwned = 5&lt;/script&gt; &amp; &#60;b&#62;
"""

INDEX = """# Index

[the guide](guide.md) and [the top file](../top.md) and [elsewhere](https://example.invalid/page).

![a tiny picture](pic.png)
"""


@pytest.fixture(scope="module")
def hub(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("md-preview")
    registry = tmp / "registry"
    run_dir = _write_dead_run(registry, RUN_ID, state="succeeded", verdict="verified")
    artifacts = run_dir / "artifacts"
    (artifacts / "docs").mkdir(parents=True)
    (artifacts / "docs" / "index.md").write_text(INDEX)
    (artifacts / "docs" / "guide.md").write_text("# Guide heading\n\nthe guide body\n")
    (artifacts / "docs" / "pic.png").write_bytes(PNG_1X1)
    (artifacts / "top.md").write_text("# Top heading\n")
    (artifacts / "hostile.md").write_text(HOSTILE)
    (run_dir / "outside.md").write_text("# outside the artifact root\n")
    server = UiServer(registry)
    server.wait_ready()
    session = Pw(f"hub-md-{time.time_ns()}")
    session.open(f"{server.base}/#/run/{RUN_ID}")
    _wait_for(session, "String(document.querySelectorAll('#browse-artifacts').length)", "1")
    try:
        yield session, server
    finally:
        session.close()
        server.stop()


def js(session: Pw, expr: str):
    """Evaluate `expr` in the page and return its JSON-serialisable value."""
    raw = session.eval_js(f"JSON.stringify({expr})")
    return json.loads(json.loads(raw))


def render(session: Pw, markdown: str, base: str | None = "") -> str:
    """The `outerHTML` of every node `renderMarkdown` builds for `markdown`, joined."""
    ctx = "{runId: %s, base: %s, open: () => {}}" % (json.dumps(RUN_ID), json.dumps(base))
    return js(session, "renderMarkdown(%s, %s).map((n) => n.outerHTML).join('')" % (json.dumps(markdown), ctx))


def dl(session: Pw, path: str) -> str:
    return js(session, "artifactDownloadPath(%s, %s)" % (json.dumps(RUN_ID), json.dumps(path)))


def raw(session: Pw, path: str) -> str:
    return js(session, "artifactRawPath(%s, %s)" % (json.dumps(RUN_ID), json.dumps(path)))


def open_preview(session: Pw, server, *path: str):
    """Reload the run page, open the browse modal and preview the file at `path` (dirs first)."""
    session.goto(f"{server.base}/#/run/{RUN_ID}")
    session.reload()
    _wait_for(session, "String(document.querySelectorAll('#browse-artifacts').length)", "1")
    session.click("#browse-artifacts")
    for i, part in enumerate(path):
        selector = f'[data-dir="{part}"]' if i < len(path) - 1 else f'[data-file="{"/".join(path)}"]'
        _wait_for(session, f"String(document.querySelectorAll('{selector}').length)", "1")
        session.click(selector)
    _wait_for(session, "String(document.querySelectorAll('.artifact-preview .md').length > 0)", "true")


# ------------------------------------------------------------------ the hostile fixture


def test_hostile_markdown_builds_only_allowlisted_elements_and_runs_nothing(hub):
    session, server = hub
    open_preview(session, server, "hostile.md")
    tags = js(session, "[...document.querySelectorAll('.artifact-preview .md, .artifact-preview .md *')]"
                       ".map((e) => e.tagName.toLowerCase())")
    assert tags and set(tags) <= set(ALLOWED_TAGS), sorted(set(tags) - set(ALLOWED_TAGS))
    assert js(session, "[...document.querySelectorAll('*')].filter((e) => [...e.attributes]"
                       ".some((a) => a.name.toLowerCase().startsWith('on'))).length") == 0
    assert js(session, "document.querySelectorAll("
                       "'.artifact-preview script, .artifact-preview iframe, .artifact-preview style, "
                       ".artifact-preview object, .artifact-preview embed').length") == 0
    assert js(session, "typeof window.__pwned") == "undefined"
    # nothing hostile became a link or an image: they are all shown as the text they were written as
    assert js(session, "document.querySelectorAll('.artifact-preview .md a, .artifact-preview .md img').length") == 0
    text = js(session, "document.querySelector('.artifact-preview').textContent")
    for literal in ("<script>window.__pwned = 1</script>", '<img src=x onerror="window.__pwned = 2">',
                    "[js link](javascript:window.__pwned=3)", "![data image](data:image/png;base64,iVBORw0KGgo=)",
                    '<iframe srcdoc="<script>parent.__pwned=4</script>"></iframe>',
                    "[outside](../../outside.md)", "![outside image](../../outside.png)",
                    "[rooted](/etc/passwd)", "&lt;script&gt;window.__pwned = 5&lt;/script&gt; &amp; &#60;b&#62;"):
        assert literal in text, literal
    # the page itself never reads agent text through an HTML-injection API from the renderer
    src = session.eval_js("fetch(hubURL('/app.js')).then((r) => r.text()).then("
                          "(t) => t.slice(t.indexOf('const MD_ALLOWED_SCHEMES'), t.indexOf('async function openArtifactBrowser')))")
    body = json.loads(src) if src.startswith('"') else src
    for api in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
        code_only = "\n".join(line for line in body.splitlines() if not line.lstrip().startswith("//"))
        assert api not in code_only, api


# ------------------------------------------------------------------ the golden fixtures


def test_golden_atx_headings(hub):
    session, _ = hub
    assert render(session, "# One\n## Two *em*\n###### Six ##\n#NotAHeading") == (
        '<h1 class="md">One</h1><h2 class="md">Two <em>em</em></h2><h6 class="md">Six</h6>'
        '<p class="md">#NotAHeading</p>')


def test_golden_paragraphs(hub):
    session, _ = hub
    assert render(session, "first line\nsecond line\n\nnext paragraph  \nwith a break") == (
        '<p class="md">first line\nsecond line</p><p class="md">next paragraph<br>with a break</p>')


def test_golden_emphasis(hub):
    session, _ = hub
    assert render(session, "*star* and _under_ but snake_case_name stays") == (
        '<p class="md"><em>star</em> and <em>under</em> but snake_case_name stays</p>')


def test_golden_strong_emphasis(hub):
    session, _ = hub
    assert render(session, "**star** and __under__ and **bold with *em* inside**") == (
        '<p class="md"><strong>star</strong> and <strong>under</strong> and '
        '<strong>bold with <em>em</em> inside</strong></p>')


def test_golden_inline_code(hub):
    session, _ = hub
    assert render(session, "use `x < y` and ``a ` b`` and *not `*em`*") == (
        '<p class="md">use <code>x &lt; y</code> and <code>a ` b</code> and <em>not <code>*em</code></em></p>')


def test_golden_fenced_code(hub):
    session, _ = hub
    assert render(session, "```py\nprint(1)\n\n<b>*not em*</b>\n```\n\n~~~\nplain\n~~~") == (
        '<pre class="md"><code class="md-lang-py">print(1)\n\n&lt;b&gt;*not em*&lt;/b&gt;</code></pre>'
        '<pre class="md"><code>plain</code></pre>')


def test_golden_lists(hub):
    session, _ = hub
    assert render(session, "- a\n- b **bold**\n  - nested\n\n3. three\n4. four\n   continued") == (
        '<ul class="md"><li>a</li><li>b <strong>bold</strong><ul><li>nested</li></ul></li></ul>'
        '<ol start="3" class="md"><li>three</li><li>four\ncontinued</li></ol>')


def test_golden_blockquotes(hub):
    session, _ = hub
    assert render(session, "> quoted *text*\n> more\n>\n> > inner") == (
        '<blockquote class="md"><p>quoted <em>text</em>\nmore</p>'
        '<blockquote><p>inner</p></blockquote></blockquote>')


def test_golden_pipe_tables(hub):
    session, _ = hub
    assert render(session, "| name | n |\n|:--|--:|\n| `a` | 1 |\n| b \\| c | 2 |") == (
        '<table class="md"><thead><tr><th class="md-align-left">name</th><th class="md-align-right">n</th></tr>'
        '</thead><tbody><tr><td class="md-align-left"><code>a</code></td><td class="md-align-right">1</td></tr>'
        '<tr><td class="md-align-left">b | c</td><td class="md-align-right">2</td></tr></tbody></table>')


def test_golden_rules(hub):
    session, _ = hub
    assert render(session, "above\n\n---\n\n***\n\n___\n\nbelow") == (
        '<p class="md">above</p><hr class="md"><hr class="md"><hr class="md"><p class="md">below</p>')


def test_golden_links(hub):
    session, _ = hub
    html = render(session, "[site](https://example.invalid/a) [mail](mailto:who@example.invalid) "
                           "[doc](guide.md#top) [up](../x.md)", base="docs")
    assert html == (
        '<p class="md"><a href="https://example.invalid/a" rel="noopener noreferrer" target="_blank">site</a> '
        '<a href="mailto:who@example.invalid" rel="noopener noreferrer" target="_blank">mail</a> '
        f'<a href="{dl(session, "docs/guide.md")}" class="md-artifact-link" data-artifact="docs/guide.md">doc</a> '
        f'<a href="{dl(session, "x.md")}" class="md-artifact-link" data-artifact="x.md">up</a></p>')


def test_golden_images(hub):
    session, _ = hub
    assert render(session, "![a tiny picture](pic.png) ![away](https://example.invalid/p.png)",
                  base="docs") == (
        f'<p class="md"><img class="md-image" alt="a tiny picture" src="{raw(session, "docs/pic.png")}"> '
        '![away](https://example.invalid/p.png)</p>')
    # shown LOADED: the relative image goes through the artifact raw route, which serves the sniffed PNG
    js(session, "(() => { const [p] = renderMarkdown('![pic](pic.png)', {runId: %s, base: 'docs', open: () => {}});"
                "p.id = 'golden-image'; document.body.appendChild(p); return true; })()" % json.dumps(RUN_ID))
    _wait_for(session, "String(document.querySelector('#golden-image img').naturalWidth)", "1")


def test_a_relative_link_and_image_in_a_dialog_with_no_artifact_base_render_as_text(hub):
    session, _ = hub
    assert render(session, "[doc](guide.md) ![pic](pic.png) [web](https://example.invalid/)", base=None) == (
        '<p class="md">[doc](guide.md) ![pic](pic.png) '
        '<a href="https://example.invalid/" rel="noopener noreferrer" target="_blank">web</a></p>')


# ------------------------------------------------------------------ the real routes


def test_a_relative_link_opens_its_target_in_the_artifact_view_and_the_image_loads(hub):
    session, server = hub
    open_preview(session, server, "docs", "index.md")
    # the relative image resolved through the raw route and is shown loaded
    _wait_for(session, "String(document.querySelector('.artifact-preview .md img').naturalWidth)", "1")
    assert js(session, "document.querySelector('.artifact-preview .md img').getAttribute('src')") == raw(
        session, "docs/pic.png")
    external = js(session, "[...document.querySelectorAll('.artifact-preview .md a')]"
                           ".filter((a) => !a.dataset.artifact).map((a) => [a.href, a.rel, a.target])")
    assert external == [["https://example.invalid/page", "noopener noreferrer", "_blank"]]
    # both relative links resolved against docs/ and name the artifacts they open
    assert js(session, "[...document.querySelectorAll('.artifact-preview .md a[data-artifact]')]"
                       ".map((a) => a.dataset.artifact)") == ["docs/guide.md", "top.md"]
    session.click('.artifact-preview .md a[data-artifact="docs/guide.md"]')
    _wait_for(session, "document.querySelector('.artifact-preview-title').textContent", "docs/guide.md")
    _wait_for(session, "document.querySelector('.artifact-preview .md').textContent", "Guide heading")
    assert js(session, "document.querySelector('.artifact-preview h1.md').textContent") == "Guide heading"
    assert js(session, "location.hash") == f"#/run/{RUN_ID}"
