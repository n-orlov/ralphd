"""The hub's live reads when another run's engine holds the run's recorded port (F.5): each serves the run
directory's data and none of the other run's. `ralphctl status` is in
tests/component/cli/test_cli_status_other_run.py."""

from __future__ import annotations

import json

import pytest

from ralphd import render_index
from ralphd.cli import ui_server
from tests.other_engine import ASKED, engine_on_recorded_port, seed_own_run

BASE = f"/api/runs/{ASKED}"
# each live read, and what it serves from the run directory and from the engine; with no render index on disk
# both tails are fetched
READS = {
    "status": (BASE, "OWN-phase", "ENGINE-phase"),
    "tasks": (BASE, "OWN task", "ENGINE task"),
    "logs": (f"{BASE}/logs?tail=50", "OWN line", "ENGINE line"),
    "whole-logs": (f"{BASE}/logs?tail=0", "OWN line", "ENGINE line"),
    "prd": (f"{BASE}/prd", "OWN prd", "ENGINE prd"),
    "steering": (f"{BASE}/steering", "OWN steering", "ENGINE steering"),
}


@pytest.fixture(autouse=True)
def fresh_caches():
    ui_server._drop_run_detail_caches(ASKED)
    yield
    ui_server._drop_run_detail_caches(ASKED)


@pytest.fixture
def hub(make_hub):
    return make_hub()


ENGINES = {"equal-run-id": {"status_run_id": ASKED}, "no-run-id": {"status_run_id": None},
           "failed-status": {"status_fails": True}}


def _seed(hub, *, transcript: bool = True):
    rdir = hub.seed(ASKED)
    seed_own_run(rdir, transcript=transcript)
    return rdir


def _get(hub, path: str) -> tuple[dict, str]:
    code, body = hub.server.get(path)
    assert code == 200, body
    return body, json.dumps(body)


@pytest.mark.parametrize("read", list(READS))
def test_another_runs_answer_is_discarded_for_the_run_directorys(hub, read):
    path, own, _ = READS[read]
    with engine_on_recorded_port(_seed(hub)) as asked:
        body, text = _get(hub, path)

    assert "/status" in asked, asked
    assert own in text, text
    assert "ENGINE" not in text and "r-other" not in text, text
    assert body["live"] is False


def test_an_indexed_tail_is_not_called_live_on_another_runs_port(hub):
    """An indexed tail comes off the run directory; only its `live` flag is asked of the engine."""
    rdir = _seed(hub)
    render_index.write_index(rdir / "iterations" / "0001")
    with engine_on_recorded_port(rdir) as asked:
        body, text = _get(hub, f"{BASE}/logs?tail=2")

    assert "/logs" in asked, asked
    assert "OWN line" in text and "ENGINE" not in text, text
    assert body["live"] is False


@pytest.mark.parametrize("engine", list(ENGINES))
@pytest.mark.parametrize("read", list(READS))
def test_an_answer_naming_no_other_run_is_used(hub, read, engine):
    path, _, live = READS[read]
    with engine_on_recorded_port(_seed(hub), **ENGINES[engine]):
        body, text = _get(hub, path)

    if (read, engine) == ("status", "failed-status"):
        # the read that fails here is `/status` itself: the run directory's, as today
        assert "OWN-phase" in text and body["live"] is False, text
    else:
        assert live in text, text
        # `live` is the flag of the whole run page, which follows `/status`
        assert body["live"] is not (engine == "failed-status" and path == BASE), text
