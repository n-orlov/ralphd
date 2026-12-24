"""The hub and `X-Ralphd-Correlation-Id` (PRD v0.44 E): its proxy passes on its own caller's header and adds none
when there was none, its delete does the same for the requests of its teardown, and a bad id is refused before any
teardown. `ralphctl`'s own requests are in tests/component/cli/test_cli_correlation_id.py."""

from __future__ import annotations

import json
import urllib.error
import urllib.request

import pytest

from ralphd.cli import ui_server
from tests.event_wait import scaled
from tests.other_engine import ASKED, engine_on_recorded_port, seed_own_run

BASE = f"/api/runs/{ASKED}"
HEADER = "X-Ralphd-Correlation-Id"
ID = "req.7_a:b-c"
# each proxied request, and the engine paths it must reach: `/status` beside a read is F.5's `runId` comparison
CALLS = {
    "status": ("GET", BASE, {"/status", "/tasks"}),
    "logs": ("GET", f"{BASE}/logs?tail=50", {"/logs", "/status"}),
    "prd": ("GET", f"{BASE}/prd", {"/prd", "/status"}),
    "steering": ("GET", f"{BASE}/steering", {"/steering", "/status"}),
    "steer": ("POST", f"{BASE}/steer", {"/steering"}),
}


@pytest.fixture(autouse=True)
def fresh_caches():
    ui_server._drop_run_detail_caches(ASKED)
    yield
    ui_server._drop_run_detail_caches(ASKED)


@pytest.fixture
def hub(make_hub, monkeypatch):
    # the hub's own environment is not its caller's: it must add nothing from it
    monkeypatch.setenv("RALPHD_CORRELATION_ID", "of-the-hubs-environment")
    return make_hub(container=True)


def _ask(hub, method: str, path: str, correlation: str | None) -> tuple[int, dict]:
    req = urllib.request.Request(hub.server.base + path, method=method,
                                 data=b'{"message": "go"}' if method == "POST" else None)
    if correlation is not None:
        req.add_header(HEADER, correlation)
    try:
        with urllib.request.urlopen(req, timeout=scaled(30)) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def _seed(hub):
    rdir = hub.seed(ASKED)
    seed_own_run(rdir)
    return rdir


@pytest.mark.parametrize("correlation", [ID, None], ids=["with-the-header", "without"])
@pytest.mark.parametrize("call", list(CALLS))
def test_the_proxy_passes_on_the_callers_header(hub, call, correlation):
    method, path, reaches = CALLS[call]
    heard: list = []
    with engine_on_recorded_port(_seed(hub), ASKED, heard=heard):
        code, body = _ask(hub, method, path, correlation)

    assert code == 200, body
    assert reaches <= {path for _, path, _ in heard}, heard
    assert {value for _, _, value in heard} == {correlation}, heard


@pytest.mark.parametrize("correlation", [ID, None], ids=["with-the-header", "without"])
def test_delete_passes_it_on_for_the_requests_of_its_teardown(hub, correlation):
    heard: list = []
    rdir = _seed(hub)
    with engine_on_recorded_port(rdir, ASKED, heard=heard):
        code, body = _ask(hub, "DELETE", BASE, correlation)

    assert code == 200, body
    assert heard == [("POST", "/shutdown", correlation)]
    assert not rdir.exists()


@pytest.mark.parametrize("bad", ["", "a b", "a/b", "a" * 129], ids=["empty", "a space", "a slash", "129"])
def test_delete_refuses_a_bad_id_before_any_teardown(hub, bad):
    heard: list = []
    rdir = _seed(hub)
    with engine_on_recorded_port(rdir, ASKED, heard=heard):
        code, body = _ask(hub, "DELETE", BASE, bad)

    assert code == 400, body
    assert HEADER in body["error"], body
    assert heard == [] and hub.recorded() == []
    assert rdir.is_dir() and (hub.registry / "configs" / ASKED).is_dir()
