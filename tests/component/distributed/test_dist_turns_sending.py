"""A long run does not hold back finished short ones beside it, wherever it stands in the worker's
records (PRD C.1): a real worker, its engines and a real controller, with every frame delivered.

The long run's 1000 events are buffered and fill the window before the five short runs have anything to
send; those have ended by then. From that moment on, each short run's five events are committed, with
their content, and its verdict stands with final 5, before the long run has sent 64 more.
"""

from __future__ import annotations

import os

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec, frames
from ralphd.testing.distfake.counting import passes
from tests.component.distributed.test_dist_events_faults import Rig, make, seed  # noqa: F401 - fixtures

pytestmark = pytest.mark.component

LONG = 1000
SHORT = 5
MORE = 64  # what the long run may send while a short one waits
RUNS = tuple(f"run-{n}" for n in range(1, 7))


def emit(rig: Rig, run: str, events: int) -> None:
    for _ in range(events):
        assert rig.engines[run].step()


def listed(rig: Rig) -> list[str]:
    """The runs in the order of the worker's assignment records."""
    return [record["run"] for record in rig.records.assignments()]


def sent_events(rig: Rig, since: int, run: str) -> int:
    """How many `events` frames of `run` the worker sent after its first `since` frames."""
    return sum(one["run"] == run for one in rig.frames_sent(frames.WORKER, "events")[since:])


def state(rig: Rig, run: str) -> str:
    (record,) = [record for record in rig.records.assignments() if record["run"] == run]
    return record["state"]


def settled(rig: Rig, run: str) -> bool:
    """Whether the run's five events are committed and its verdict stands at the last of them."""
    verdict = rig.rows(f"SELECT outcome, final_position FROM verdicts WHERE run_id = '{run}'")
    return rig.committed(run) == list(range(1, SHORT + 1)) and verdict == [("succeeded", SHORT)]


@pytest.mark.parametrize("position", range(1, 7))
async def test_finished_short_runs_are_committed_before_the_long_run_sends_64_more(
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
        rig.engines[run].release()
        assert rig.engines[run].step() and rig.engines[run].done
    since = len(rig.frames_sent(frames.WORKER, "events"))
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
    for run in short:
        contents = rig.rows(f"SELECT content FROM events WHERE run_id = '{run}' ORDER BY seq")
        assert [codec.decode(content)["n"] for (content,) in contents] == list(range(1, SHORT + 1))
    assert len(rig.committed(long)) < LONG and not rig.broken
