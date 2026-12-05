"""The `browser` nodes of tests/test_hub_path_prefix.py that need a real browser (split off by the layer move, A.2)."""

from __future__ import annotations

import json

import re

import shutil

import sys

import threading

import time

import urllib.error

import urllib.request

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from pathlib import Path

import pytest

from tests.e2e.test_browser_hub import Pw  # noqa: E402  (its own pytestmark stays there)

from tests.component.hub.test_cli_ui import UiServer, _write_dead_run  # noqa: E402
from tests.event_wait import scaled

MOUNT = "/ralph"

class _StripPrefixProxy:
    """Mounts `http://127.0.0.1:<upstream>` under `MOUNT`, stripping it.

    Deliberately as dumb as `tailscale serve --set-path` is: the prefix is
    removed and nothing is added in its place, so anything that depends on
    knowing the prefix has to work it out on the client.
    """

    def __init__(self, upstream: str, mount: str = MOUNT):
        self.upstream = upstream.rstrip("/")
        self.mount = mount
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            def _forward(self, method: str) -> None:
                if not self.path.startswith(proxy.mount):
                    self.send_error(404, "not mounted here")
                    return
                rest = self.path[len(proxy.mount):] or "/"
                length = int(self.headers.get("Content-Length") or 0)
                data = self.rfile.read(length) if length else None
                req = urllib.request.Request(
                    proxy.upstream + rest, method=method, data=data)
                for h in ("Content-Type",):
                    if self.headers.get(h):
                        req.add_header(h, self.headers[h])
                # The three headers tailscale does forward, and no more.
                req.add_header("X-Forwarded-For", "127.0.0.1")
                req.add_header("X-Forwarded-Host", self.headers.get("Host", ""))
                req.add_header("X-Forwarded-Proto", "https")
                try:
                    with urllib.request.urlopen(req, timeout=scaled(10)) as resp:
                        status, headers, body = (
                            resp.status, resp.headers, resp.read())
                except urllib.error.HTTPError as e:
                    status, headers, body = e.code, e.headers, e.read()
                self.send_response(status)
                for k, v in headers.items():
                    if k.lower() in ("transfer-encoding", "connection",
                                     "content-length"):
                        continue
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self._forward("GET")

            def do_POST(self):
                self._forward("POST")

            def do_DELETE(self):
                self._forward("DELETE")

            def log_message(self, *a):
                pass

        # Port 0: the kernel picks, and the bound port is read back.
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def get(self, path: str) -> tuple[int, str, bytes]:
        try:
            with urllib.request.urlopen(self.base + path, timeout=scaled(10)) as r:
                return r.status, r.headers.get("Content-Type", ""), r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers.get("Content-Type", ""), e.read()


@pytest.fixture
def proxied(tmp_path):
    """A hub with one run in it, reached only through the prefix proxy."""
    registry = tmp_path / "registry"
    (registry / "runs").mkdir(parents=True)
    _write_dead_run(registry, "run-behind-proxy")
    server = UiServer(registry)
    try:
        server.wait_ready()
    except Exception:
        server.stop()
        raise
    proxy = _StripPrefixProxy(server.base)
    try:
        yield proxy
    finally:
        proxy.stop()
        server.stop()


@pytest.mark.browser
@pytest.mark.skipif(shutil.which("playwright-cli") is None,
                    reason="playwright-cli not on PATH")
def test_browser_renders_the_run_list_under_the_mount(proxied):
    """The end-to-end claim: open `http://.../ralph/` in Chromium and the
    run list is populated, which can only happen if the bundle loaded from
    the mount and its `/api/runs` request was addressed through it."""
    pw = Pw(f"hub-prefix-{time.time_ns()}")
    try:
        pw.open(proxied.base + MOUNT + "/")
        deadline = time.time() + scaled(20)
        rows = "0"
        while time.time() < deadline:
            rows = pw.eval_js("document.querySelectorAll('tbody tr').length")
            if rows not in ("0", ""):
                break
            time.sleep(0.3)
        assert int(rows) >= 1, f"run list never rendered behind {MOUNT}"
        # `--raw` still quotes a string result, hence the strip.
        assert pw.eval_js("window.__hubMount()").strip('"') == MOUNT
        assert "run-behind-proxy" in pw.eval_js("document.body.textContent")
    finally:
        pw.close()


