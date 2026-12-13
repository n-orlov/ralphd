"""The hub's undefer proxy explains a missing route, and the one dotted-version
helper it uses compares numerically."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.component.hub.test_cli_ui import StubEngineApi, _write_run_with_api, ui  # noqa: F401

from ralphd.cli.versions import compare_versions, parse_version

SENTENCE = "predates undefer (0.31+); resume it on a newer image to use it"
MISSING_ROUTE = {"detail": "Not Found"}


def _snapshot(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()}


def _undefer(tmp_path, ui, run_id, status, **engine_kw):
    engine = StubEngineApi(**engine_kw)
    try:
        registry = tmp_path / "registry"
        _write_run_with_api(registry, run_id, engine, state="running", **status)
        server = ui(registry)
        before = _snapshot(registry)
        code, body = server.post(f"/api/runs/{run_id}/tasks/002/undefer", {})
        assert _snapshot(registry) == before, "the hub wrote host-side"
        return code, body
    finally:
        engine.close()


def _displayed(body) -> str:
    """What app.js's `innermostReason` shows for this body."""
    cur = body
    while isinstance(cur, dict) and isinstance(cur.get("detail"), dict):
        cur = cur["detail"]
    if isinstance(cur, dict):
        if isinstance(cur.get("detail"), str):
            return cur["detail"]
        if isinstance(cur.get("title"), str):
            return cur["title"]
    return body.get("error", "") if isinstance(body, dict) else ""


_OWN_NO_SUCH_TASK = {"title": "no such task", "detail": "unknown task '002'"}


@pytest.mark.parametrize("checkpoint,status,engine_status,engine_body,expected", [
    ("missing route names the engine version", {"engineVersion": "0.30.0"}, 404, MISSING_ROUTE,
     (404, f"this run's engine (v0.30.0) {SENTENCE}")),
    ("missing route without a version says the sentence bare", {}, 404, MISSING_ROUTE,
     (404, f"this run's engine {SENTENCE}")),
    ("malformed version is treated as absent", {"engineVersion": "dev-build"}, 404, MISSING_ROUTE,
     (404, f"this run's engine {SENTENCE}")),
])
def test_a_missing_undefer_route_is_explained(tmp_path, ui, checkpoint, status, engine_status,
                                              engine_body, expected):
    code, body = _undefer(tmp_path, ui, "run-miss", status,
                          undefer_status=engine_status, undefer_body=engine_body)
    assert (code, _displayed(body)) == expected, (checkpoint, code, body)


@pytest.mark.parametrize("checkpoint,engine_status,payload", [
    ("the engine's own 404 no such task", 404, _OWN_NO_SUCH_TASK),
    ("a title-only 404 no such task", 404, {"title": "no such task"}),
    ("409 task not deferred", 409,
     {"title": "task not deferred", "detail": "task '002' is not deferred"}),
    ("503 loop not ready", 503, {"title": "unavailable", "detail": "loop not ready"}),
])
def test_the_engines_own_answers_pass_through_unchanged(tmp_path, ui, checkpoint, engine_status,
                                                        payload):
    code, body = _undefer(tmp_path, ui, "run-own", {"engineVersion": "0.30.0"},
                          undefer_status=engine_status, undefer_body=payload)
    assert (code, body) == (engine_status, payload), checkpoint


# ---------------------------------------------------------- the version helper

def test_version_compares_numerically_not_as_text():
    assert compare_versions("0.9.0", "0.31.0") == -1
    assert compare_versions("0.31.0", "0.9.0") == 1
    assert compare_versions("0.31.0", "0.31.0") == 0
    assert compare_versions("0.31", "0.31.0") == 0
    assert parse_version("0.31.0") == (0, 31, 0)


@pytest.mark.parametrize("bad", ["", "abc", "0.31.x", "0..1", "v0.31.0", "1.2.3-rc1",
                                 " ", ".", None, 31, ["0", "31"]])
def test_non_numeric_or_malformed_version_is_absent(bad):
    assert parse_version(bad) is None
    assert compare_versions(bad, "0.31.0") is None
    assert compare_versions("0.31.0", bad) is None
