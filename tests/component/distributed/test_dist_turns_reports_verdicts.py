"""Short runs that end while a long one has a backlog get their verdicts (PRD C.1, C.2), also when each
report is a frame of its own, after the events: a real worker, its engines and a real controller.

The long run's 1000 events are buffered and fill the window; then the five short runs each have five
events to send, and only after that do they end. From the moment they have something to send, each has
its verdict with final 5 before the long run has sent 64 more events.
"""

from __future__ import annotations

import os

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import frames
from ralphd.testing.distfake.counting import passes
from tests.component.distributed.test_dist_events_faults import make, seed  # noqa: F401 - fixtures
from tests.component.distributed.test_dist_turns_sending import (
    LONG,
    MORE,
    RUNS,
    SHORT,
    emit,
    listed,
    sent_events,
    settled,
    state,
)

pytestmark = pytest.mark.component


@pytest.mark.parametrize("position", range(1, 7))
async def test_short_runs_that_end_beside_a_backlog_have_their_verdicts_before_64_more_events(
    make, monkeypatch, position: int  # noqa: F811
) -> None:
    monkeypatch.setattr(os, "fsync", lambda fd: None)  # a thousand events are set up: durability is not asked
    rig = make()
    for run in RUNS:
        await rig.controlling.submit(run)
    await rig.connect()
    await rig.settle()
    long = listed(rig)[position - 1]
    short = [run for run in listed(rig) if run != long]
    rig.start_engine(long, LONG)
    for run in short:
        rig.start_engine(run, SHORT)

    emit(rig, long, LONG)
    await rig.ingest()  # nothing is delivered: the window is full of the long run's events
    assert sent_events(rig, 0, long) == len(rig.frames_sent(frames.WORKER, "events")) == 32
    for run in short:
        emit(rig, run, SHORT)
    since = len(rig.frames_sent(frames.WORKER, "events"))
    await rig.ingest()  # the short runs have their events to send, and have not ended
    for run in short:
        rig.engines[run].release()
        assert rig.engines[run].step() and rig.engines[run].done
    await rig.ingest()
    assert [state(rig, run) for run in short] == ["finished"] * 5 and state(rig, long) != "finished"

    waiting = set(short)
    step = passes(2000, "every short run has its verdict")
    while waiting:
        next(step)
        await rig.pump(steps=1)
        more = sent_events(rig, since, long)
        done = {run for run in waiting if settled(rig, run)}
        assert more <= MORE or waiting <= done, f"the long run sent {more} more, and {waiting - done} wait"
        waiting -= done
    assert len(rig.committed(long)) < LONG and not rig.broken
