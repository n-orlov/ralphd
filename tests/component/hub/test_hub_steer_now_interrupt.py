"""Task 001 (#277): the hub's `POST /api/runs/<id>/steer` splits `now: true`
off to the run's `POST /interrupt` -- the SAME mechanism `ralphctl steer
--now`/`ralphctl interrupt` already drive (`cli/main.py`'s `cmd_steer`) --
rather than always proxying to `POST /steering` regardless of the flag.

The negative case, against a stub engine: `now` absent and `now: false`
both still reach `/steering` and never touch `/interrupt` at all --
proven by inspecting the stub's own recorded request paths, not just by
the response shape (which could coincidentally match even if the wrong
route had been hit).
Alongside it, `now: true` against a stub engine that REJECTS `POST
/interrupt` (409 job finished, 400): the hub answers with the engine's
own status code and the engine's own body, not a hub wrapper.

The positive case, against a REAL running engine (a held worker
iteration interrupted through the hub route; the hub's response is the
engine's `POST /interrupt` body passed through unchanged, and the
steering message is consumed by a later iteration), lives in
`tests/e2e/test_hub_live_engine.py`.

Mutation cases (recorded in the commit message): making the hub branch call
`/interrupt` unconditionally would fail the `never touches /interrupt`
assertion. Re-wrapping an engine rejection in the hub's `{"error",
"detail"}` shape fails the rejection passthrough node's body-equality
assertion.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent))
from tests.component.hub.test_cli_ui import StubEngineApi, UiServer, _write_run_with_api


@pytest.fixture
def ui():
    servers = []

    def make(registry: Path) -> UiServer:
        s = UiServer(registry)
        s.wait_ready()
        servers.append(s)
        return s

    yield make
    for s in servers:
        s.stop()


# ---------------------------------------------------------------------------
# Group 1: now absent / now: false -- /steering only, /interrupt untouched.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("body", [
    {"message": "queued, no now key at all"},
    {"message": "queued, now explicitly false", "now": False},
])
def test_now_absent_or_false_reaches_steering_never_interrupt(tmp_path, ui, body):
    engine = StubEngineApi(
        steer_status=202, steer_body={"file": "001-queued.md"},
        interrupt_status=200,
        interrupt_body={"interrupted": True, "target": "iteration",
                        "signalled": True, "woken": False})
    registry = tmp_path / "registry"
    try:
        _write_run_with_api(registry, "hubnow-neg", engine, state="running")
        server = ui(registry)
        code, resp = server.post("/api/runs/hubnow-neg/steer", body)
        assert code == 202, resp
        assert resp == {"file": "001-queued.md"}, resp
        hit_paths = [path.split("?", 1)[0] for _method, path, _auth in engine.requests]
        assert "/steering" in hit_paths, hit_paths
        assert "/interrupt" not in hit_paths, hit_paths
    finally:
        engine.close()


@pytest.mark.parametrize("status,engine_body", [
    (409, {"detail": "job finished", "example": "preserved"}),
    (400, {"error": "message must be a string", "field": "message"}),
])
def test_now_true_passes_an_engine_rejection_through_unchanged(
        tmp_path, ui, status, engine_body):
    """`now: true` + an engine that REJECTS `POST /interrupt`: the hub's
    answer is the engine's own status code and its own body, byte-for-byte
    the same JSON object -- never re-wrapped in the hub's
    `{"error": ..., "detail": ...}` shape."""
    engine = StubEngineApi(interrupt_status=status, interrupt_body=engine_body)
    registry = tmp_path / "registry"
    try:
        _write_run_with_api(registry, "hubnow-rej", engine, state="running")
        server = ui(registry)
        code, resp = server.post("/api/runs/hubnow-rej/steer",
                                 {"message": "too late", "now": True})
        assert code == status, resp
        assert resp == engine_body, resp
        hit_paths = [path.split("?", 1)[0] for _method, path, _auth in engine.requests]
        assert "/interrupt" in hit_paths and "/steering" not in hit_paths, hit_paths
    finally:
        engine.close()


# ---------------------------------------------------------------------------
# Group 2: now: true against a real, running engine.
# ---------------------------------------------------------------------------

