"""Task 024 (#54): `Content-Security-Policy` on every hub response.

The hub serves files an agent inside the job container wrote (artifacts,
notes, PRD text, reflection reports) back to a browser at the operator's
own origin. `ui_server.HUB_CSP` is sent on EVERY response -- the static
bundle (`index.html`/`app.js`/`style.css`), every JSON API route and the
raw artifact byte route (task 023) -- via the two response helpers
(`_send_json`/`_send_bytes`), so a new route can never forget it.

No `'unsafe-inline'` anywhere in the policy: the static bundle has no
inline `<script>`, no `onclick="..."` attributes and no inline `style=`
attributes, so `script-src 'self'` and `style-src 'self'` cost nothing.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from ralphd.cli import ui_server
from ralphd.cli.ui_server import HUB_CSP
from tests.event_wait import scaled

sys.path.insert(0, str(Path(__file__).parent.parent.parent))
from tests.component.hub.test_cli_ui import UiServer, ui  # noqa: E402

__all__ = ["UiServer", "ui"]

PNG_HEADER = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00"


def _headers(server, path):
    """Fetch a path, returning (status, headers, body bytes) -- unlike
    `test_cli_ui._get_raw`, this keeps the full header set so a test can
    assert on `Content-Security-Policy` specifically."""
    try:
        with urllib.request.urlopen(f"{server.base}{path}", timeout=scaled(5)) as resp:
            return resp.status, resp.headers, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


def _seed_run_with_artifact(tmp_path: Path, run_id="csp-run") -> Path:
    registry = tmp_path / "registry"
    rdir = registry / "runs" / run_id
    adir = rdir / "artifacts"
    adir.mkdir(parents=True)
    (rdir / "status.json").write_text(
        json.dumps({"runId": run_id, "state": "succeeded"}))
    (adir / "shot.png").write_bytes(PNG_HEADER + b"rest of the file")
    return registry


# ------------------------------------------------------------------ policy shape


# The 0.42 policy, spelled out. D.1 renders markdown and JSON in the page, and the
# rule is that it does so under the SAME policy: the safety is the DOM builder, not
# a loosened CSP. A change to `HUB_CSP` fails here and has to be argued for.
HUB_CSP_0_42 = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self'; "
    "connect-src 'self'; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'none'"
)


def test_hub_csp_equals_its_0_42_value():
    assert HUB_CSP == HUB_CSP_0_42


def test_the_runtime_dependencies_equal_their_0_42_list():
    """D.1: the markdown renderer is in-repo, so the package gains no runtime dependency."""
    import tomllib
    pyproject = Path(__file__).resolve().parents[3] / "pyproject.toml"
    deps = tomllib.loads(pyproject.read_text())["project"]["dependencies"]
    assert deps == ["fastapi>=0.110", "uvicorn>=0.29", "pyyaml>=6.0"]


def test_the_policy_carries_no_unsafe_inline():
    assert "unsafe-inline" not in HUB_CSP
    assert "unsafe-eval" not in HUB_CSP


def test_the_policy_defaults_and_scripts_and_images_to_self():
    directives = dict(
        part.strip().split(" ", 1)
        for part in HUB_CSP.split(";") if part.strip())
    assert directives["default-src"] == "'self'"
    assert directives["script-src"] == "'self'"
    assert directives["img-src"] == "'self'"


# ------------------------------------------------------- every response carries it

_TRAVERSAL = "/api/runs/csp-run/artifacts-raw/..%2F..%2Fetc%2Fpasswd"


@pytest.mark.parametrize("checkpoint,path,status,body_check", [
    ("static html page", "/", 200, lambda b: b"<html" in b.lower()),
    ("app.js asset", "/app.js", 200, None),
    ("style.css asset", "/style.css", 200, None),
    ("json api response", "/api/runs", 200, lambda b: [r["runId"] for r in json.loads(b)["runs"]] == ["csp-run"]),
    ("json 404", "/api/runs/nope/logs", 404, None),
    ("raw artifact route", "/api/runs/csp-run/artifacts-raw/shot.png", 200,
     lambda b: b.startswith(PNG_HEADER)),
    ("refused raw artifact request", _TRAVERSAL, 404, None),
])
def test_csp_header_is_present_on_every_kind_of_response(tmp_path, ui, checkpoint, path, status,
                                                         body_check):
    server = ui(_seed_run_with_artifact(tmp_path))
    code, headers, body = _headers(server, path)
    assert code == status, checkpoint
    assert headers.get("Content-Security-Policy") == HUB_CSP, checkpoint
    if body_check is not None:
        assert body_check(body), checkpoint


# ------------------------------------------------------------ mutation-derived

def test_the_header_is_sent_from_the_two_shared_send_helpers_not_per_route(monkeypatch):
    """Guards against a future route bypassing `_send_json`/`_send_bytes` and
    writing its own headers directly -- if that ever happens this whole
    module's black-box assertions would still catch it (the header would go
    missing on that one route), but this unit-level check pins the actual
    mechanism: both helpers pass `HUB_CSP` to `send_header`, not a per-route
    constant that could drift out of sync."""
    import inspect
    src_json = inspect.getsource(ui_server.Handler._send_json)
    src_bytes = inspect.getsource(ui_server.Handler._send_bytes)
    assert "HUB_CSP" in src_json
    assert "HUB_CSP" in src_bytes
