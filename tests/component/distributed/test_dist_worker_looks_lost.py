"""A history that a link finds lost while it sends ends the taking of that run's events at once: also
by a look that is under way, and whether or not the report is acknowledged before that look goes on.

The worker is that of ``test_dist_worker_looks``: the one `serve_forever` wires, on a fake clock.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import engine_records, frames
from ralphd.dist.protocol.durable import REAL, Filesystem
from ralphd.dist.worker.ingest import INGEST_PAUSE, HistoryUnavailable
from ralphd.dist.worker.session import EVENT_WINDOW
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.counting import passes
from tests.component.distributed.test_dist_worker_looks import RETRANSMIT, Wired

pytestmark = pytest.mark.component

LOST = EVENT_WINDOW + 1  # the first event that waits for room
BUFFERED = LOST + 1  # and one more, so that the line a look checks again is a sound one


@pytest.fixture
async def wired(tmp_path, monkeypatch):
    found = Wired(tmp_path, monkeypatch)
    yield found
    if found.launcher.hold is not None:
        found.launcher.hold.set()
    await found.stop()


async def full(wired: Wired, new: int = 3, fs: Filesystem = REAL) -> None:
    """A link whose window is full, before an event whose line is then changed, and `new` events that
    the engine wrote since the last look, before its last one."""
    records = await wired.open(fs)
    await records.accept(manifests.assignment_frame(1))
    engine = wired.engine(1, BUFFERED + new + 1, hold_at=BUFFERED + new + 1)
    for _ in range(BUFFERED):
        assert engine.step()
    await wired.serve()
    await wired.link()
    assert len(wired.of("events")) == EVENT_WINDOW and buffered(wired) == BUFFERED
    source = Path(engine_records.source_path(wired.runs / "run-1", 1))
    lines = source.read_bytes().splitlines(keepends=True)
    with source.open("r+b") as handle:
        handle.seek(sum(map(len, lines[: LOST - 1])))
        handle.write(b" " * (len(lines[LOST - 1]) - 1))
    for _ in range(new):
        assert engine.step()

    async def acked(frame: dict) -> None:
        if frame["type"] == "evidence":
            wired.number += 1
            await say(wired, "evidence_ack", number=wired.number, id=frame["id"], generation=5)

    wired.on_send = acked


def buffered(wired: Wired) -> int:
    return wired.records.buffer("run-1", 1)[-1]["seq"]


async def say(wired: Wired, frame_type: str, **fields) -> None:
    """A frame of the controller, with no wait for a look that is held."""
    await wired.session.handle(
        frames.encode_frame(frame_type, link=1, attempt=wired.records.attempt(), **fields).decode()
    )


def room(wired: Wired):
    """The link ack that makes room for the lost event."""
    number = wired.of("events")[0]["number"]
    return say(wired, "link_ack", dispositions=[{"number": number, "disposition": "applied"}])


async def until(reached, what: str) -> None:
    for _ in passes(1000, what):
        if reached():
            return
        await asyncio.sleep(0)


def reported_and_acked(wired: Wired) -> bool:
    """Once: a frame that is repeated for want of its link ack keeps its number."""
    cases = {one["number"]: one["body"]["case"] for one in wired.of("evidence")}
    return list(cases.values()) == ["hash_differs"] and not wired.records.evidence()


@pytest.mark.parametrize("ended", [False, True], ids=["live", "exited"])
async def test_a_look_that_waits_for_the_launcher_takes_nothing_of_it(wired, ended: bool) -> None:
    await full(wired)
    if ended:
        wired.engines[1].release()
        wired.exits(1)
    asked, wired.launcher.hold = len(wired.launcher.asked), asyncio.Event()
    wired.clock.advance(INGEST_PAUSE)
    await until(lambda: len(wired.launcher.asked) > asked, "the look asks the launcher")

    await room(wired)
    assert reported_and_acked(wired) and wired.ingestor.looking
    wired.launcher.hold.set()
    await wired.idle()

    assert buffered(wired) == BUFFERED
    assert wired.record(1)["state"] == "live" and wired.record(1)["completion"] is None
    assert reported_and_acked(wired)
    assert not wired.of("finished")


@pytest.mark.parametrize("taken", [0, 1], ids=["the_first", "a_later_one"])
async def test_an_event_that_waits_for_the_writer_is_not_appended(wired, taken: int, monkeypatch) -> None:
    """The look has verified three events and waits for the writer's turn to append one of them, with
    `taken` of them appended, when the link finds the loss."""
    await full(wired)
    turn = wired.records.serializer._turn
    before = "record_source" if taken == 0 else "buffer_event"
    step = getattr(wired.records, before)

    async def held(*args, **kwargs):
        found = await step(*args, **kwargs)
        monkeypatch.setattr(wired.records, before, step)
        await turn.acquire()
        return found

    monkeypatch.setattr(wired.records, before, held)
    wired.clock.advance(INGEST_PAUSE)
    await until(lambda: turn.locked() and turn._waiters, "the look waits for the writer")
    assert buffered(wired) == BUFFERED + taken

    acking = asyncio.ensure_future(room(wired))
    await until(lambda: len(turn._waiters) == 2, "the link waits for the writer to log the loss")
    turn.release()
    await acking
    await wired.idle()

    assert reported_and_acked(wired)
    assert buffered(wired) == BUFFERED + taken


async def test_a_loss_that_cannot_be_logged_is_tried_again_and_then_reported(wired, monkeypatch) -> None:
    """Each try belongs to a call that sends events: a failure asks for no other at once."""
    await full(wired)
    log, tries = wired.records._log_evidence, []

    def fails(kind, body):
        tries.append(body)
        raise OSError("no space left")

    monkeypatch.setattr(wired.records, "_log_evidence", fails)
    looks = wired.ingestor.looks
    await room(wired)
    await wired.idle()
    assert len(tries) == 1 and wired.ingestor.looks == looks
    monkeypatch.setattr(wired.records, "_log_evidence", log)
    assert not wired.of("evidence")

    await wired.interval(RETRANSMIT)

    assert reported_and_acked(wired)
    held = buffered(wired)
    assert wired.engines[1].step()
    await wired.interval()
    assert buffered(wired) == held


async def test_no_tuple_is_built_on_events_that_were_left_out_while_a_loss_was_logged(wired, monkeypatch) -> None:
    """The engine has ended. The look leaves its last event out, and goes on only once the loss could
    not be logged: `final` would be an event too early."""
    await full(wired, new=0)
    wired.engines[1].release()
    wired.exits(1)
    turn, append, failed = wired.records.serializer._turn, wired.records.buffer_event, []
    record_source = wired.records.record_source

    async def held(*args) -> None:
        await record_source(*args)
        monkeypatch.setattr(wired.records, "record_source", record_source)
        await turn.acquire()

    async def slow(event, **asked):
        found = await append(event, **asked)
        await until(lambda: failed, "the loss was not logged")
        await asyncio.sleep(0)
        return found

    def fails(kind, body):
        failed.append(body)
        raise OSError("no space left")

    monkeypatch.setattr(wired.records, "record_source", held)
    monkeypatch.setattr(wired.records, "buffer_event", slow)
    monkeypatch.setattr(wired.records, "_log_evidence", fails)
    wired.clock.advance(INGEST_PAUSE)
    await until(lambda: turn.locked() and turn._waiters, "the look waits for the writer")
    acking = asyncio.ensure_future(room(wired))
    await until(lambda: len(turn._waiters) == 2, "the link waits for the writer to log the loss")
    turn.release()
    await acking
    await wired.idle()
    assert buffered(wired) == BUFFERED and wired.record(1)["completion"] is None

    await wired.interval()

    assert wired.record(1)["completion"]["final"] == buffered(wired) == BUFFERED + 1


async def test_a_loss_whose_link_ended_before_it_was_logged_does_not_end_the_run(wired) -> None:
    """The source could not be read for one moment, and nothing says so to the controller. A look that
    met the run meanwhile took nothing of it, and the next one goes on."""
    await full(wired)

    def unreadable(event):
        raise HistoryUnavailable("unreadable")

    wired.session.read_event = unreadable
    turn = wired.records.serializer._turn
    await turn.acquire()
    acking = asyncio.ensure_future(room(wired))
    await until(lambda: turn._waiters, "the link waits for the writer to log the loss")
    asked = len(wired.launcher.asked)
    wired.clock.advance(INGEST_PAUSE)
    await until(lambda: len(wired.launcher.asked) > asked, "a look asks for the run")
    await asyncio.sleep(0)
    wired.session.close()
    acking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await acking
    turn.release()
    await wired.idle()
    assert wired.records.evidence() == [] and buffered(wired) == BUFFERED

    await wired.interval()

    assert buffered(wired) == BUFFERED + 3
