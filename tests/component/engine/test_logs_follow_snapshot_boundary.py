"""`GET /logs?follow=true` continues from where its snapshot ended, not from
where the engine stood once the client had read the snapshot.

The replay of the snapshot suspends the stream at every line until the
client has read it. An iteration that starts or ends meanwhile -- a slow
client, a loaded host -- used to be taken as part of the snapshot, so its
output never reached the follower (`ralphctl logs --follow` printed the
planning iteration and nothing after it, and the liveness tests that drain it
failed under load). The position is now read in the same step as the snapshot.
"""

from __future__ import annotations

import json

import pytest

from ralphd.engine.api import create_app
from tests.conftest import make_supervisor


def _write_iteration(run, number: int, text: str, *, ended: bool) -> None:
    d = run.root / "iterations" / f"{number:04d}"
    d.mkdir(parents=True)
    meta = {"number": number, "phase": "worker", "approach": 1,
            "startedAt": "2026-01-01T00:00:00Z"}
    if ended:
        meta.update(endedAt="2026-01-01T00:00:01Z", exitCode=0)
    (d / "meta.json").write_text(json.dumps(meta))
    (d / "output.jsonl").write_text(
        json.dumps({"type": "text", "text": text}) + "\n")


def _logs_route(sup):
    app = create_app(sup.cfg, sup.run, sup)
    return next(r.endpoint for r in app.routes
                if getattr(r, "path", None) == "/logs")


async def _drain(body) -> str:
    return "".join([c if isinstance(c, str) else c.decode() async for c in body])


@pytest.mark.asyncio
@pytest.mark.parametrize("later", [1, 2])
async def test_iterations_that_run_while_the_snapshot_is_read_are_streamed(
        tmp_path, later):
    sup = make_supervisor(tmp_path, run_id="unit", cfg_defaults=False,
                          status={"state": "running"})
    _write_iteration(sup.run, 1, "planning-line", ended=True)
    resp = await _logs_route(sup)(tail=0, follow=True)
    body = resp.body_iterator

    first = await body.__anext__()
    assert "iteration" in first or "planning-line" in first
    # the client is still reading the replay while the next iterations run
    for n in range(2, 2 + later):
        _write_iteration(sup.run, n, f"later-line-{n}", ended=True)
    sup.run.update_status(state="succeeded")

    rest = await _drain(body)
    for n in range(2, 2 + later):
        assert f"later-line-{n}" in rest


@pytest.mark.asyncio
async def test_a_follow_over_a_finished_run_replays_the_snapshot_once(tmp_path):
    sup = make_supervisor(tmp_path, run_id="unit", cfg_defaults=False,
                          status={"state": "succeeded"})
    _write_iteration(sup.run, 1, "only-line", ended=True)
    resp = await _logs_route(sup)(tail=0, follow=True)

    text = await _drain(resp.body_iterator)

    assert text.count("only-line") == 1
