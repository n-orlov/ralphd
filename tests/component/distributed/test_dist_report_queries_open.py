"""While the launcher query of a report is open, acknowledgements take effect and events go on past the
window (PRD C.2): a real worker, its engines and a real controller, with every frame delivered.

The short run has ended, and the query for its report is held over three retransmission intervals. No
frame the controller sends needs the launcher. Meanwhile the long run's events are sent, committed and
trimmed. The query is neither cancelled nor made again, and once it is answered the report goes, once.
"""

from __future__ import annotations

import asyncio

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import frames
from ralphd.testing.distfake.counting import passes
from tests.component.distributed.test_dist_events_faults import make, seed  # noqa: F401 - fixtures
from tests.component.distributed.test_dist_turns_sending import LONG, SHORT, emit, settled

pytestmark = pytest.mark.component

EVENTS = 150  # of the long run, over the intervals: several windows


async def test_events_and_acks_go_on_while_a_reports_query_is_open(make) -> None:  # noqa: F811
    rig = make()
    for run in ("run-1", "run-2"):
        await rig.controlling.submit(run)
    await rig.connect()
    await rig.settle()
    long, short = "run-1", "run-2"
    gate, asked, cancelled = asyncio.Event(), [], []
    read = rig.session.read_launcher or rig._query

    async def query(run: str, assignment: str) -> dict:
        asked.append(run)
        try:
            await gate.wait()
        except asyncio.CancelledError:
            cancelled.append(run)
            raise
        return await read(run, assignment)

    rig.session.read_launcher = query
    rig.start_engine(long, LONG)
    rig.start_engine(short, SHORT)
    emit(rig, short, SHORT)
    rig.engines[short].release()
    assert rig.engines[short].step() and rig.engines[short].done
    await rig.ingest()
    await rig.pump()
    assert asked == [short] and rig.committed(short) == list(range(1, SHORT + 1))

    for part in range(1, 4):
        emit(rig, long, EVENTS // 3)
        await rig.ingest()
        await rig.pump()
        await rig.interval()
        sent = part * (EVENTS // 3)
        assert rig.committed(long) == list(range(1, sent + 1)), "event acks and link acks take effect"
        assert rig.records.watermark(long, 1) == sent and rig.session._in_window == 0

    assert asked == [short] and not cancelled, "neither made again nor given up"
    assert not rig.frames_sent(frames.WORKER, "finished") and not settled(rig, short)

    gate.set()
    for _ in passes(20, "the verdict of the short run"):
        await asyncio.sleep(0)
        await rig.pump()
        if settled(rig, short):
            break
    for _ in range(3):
        await rig.interval()

    [sent] = rig.frames_sent(frames.WORKER, "finished")
    assert sent["run"] == short and asked == [short] and not cancelled and not rig.broken
