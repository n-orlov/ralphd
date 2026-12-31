"""What has work for the worker's ingestor still gets a look (PRD A.2), with no acknowledgement to
wake it: each kind of work here is followed by no other frame.

The worker is that of ``test_dist_worker_looks``: the one `serve_forever` wires, on a fake clock.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import engine_records, frames, manifest
from ralphd.dist.protocol.durable import UnreadableRecord
from ralphd.dist.worker.commands import REPLY_PAUSE
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.counting import passes
from ralphd.testing.distfake.launcher_answers import holder, reply
from tests.component.distributed.test_dist_worker_looks import BACKOFF, Wired

pytestmark = pytest.mark.component

BINDING = {
    "run": "run-1", "epoch": 1, "assignment": "a-1", "kind": frames.ABORT_KIND, "arguments": "{}",
    "principal": {"id": "local", "name": "local"},
}
CANCELLED = {"ok": True, "state": "cancelled", "reason": None, "effect": "cancelled", "acting": None}


@pytest.fixture
async def wired(tmp_path, monkeypatch):
    found = Wired(tmp_path, monkeypatch)
    yield found
    await found.stop()


async def serving(wired: Wired, *assignments: int, linked: bool = True) -> None:
    """A serving worker with a ``pending`` record of each of `assignments`, none of them started."""
    records = await wired.open()
    for n in assignments:
        await records.accept(manifests.assignment_frame(n))
    await wired.serve()
    if linked:
        await wired.link()


async def assigned(wired: Wired, n: int, **changes) -> None:
    await wired.numbered("assignment", **{**manifests.assignment_frame(n), **changes})


# ---- a start the launcher took --------------------------------------------------------------------


@pytest.mark.parametrize("again", [False, True], ids=["its_first", "a_repeated_one"])
async def test_a_start_the_launcher_took_gets_a_look(wired, again: bool) -> None:
    await serving(wired)
    if again:
        wired.launcher.takes = True
        await assigned(wired, 1)
        wired.launcher.takes = False
        await wired.numbered("resend", **manifests.assignment_frame(1))
    else:
        await assigned(wired, 1)
    looks, started = wired.ingestor.looks, len(wired.launcher.started)

    wired.launcher.takes = True
    wired.launcher.readings["a-1"] = reply("starting")
    await wired.interval(BACKOFF)

    assert len(wired.launcher.started) == started + 1
    assert wired.ingestor.looks == looks + 1


# ---- an assignment made durable -------------------------------------------------------------------


async def test_a_resumed_assignment_the_launcher_already_has_gets_a_look(wired) -> None:
    """It is granted no launch, so no start of it is taken either."""
    await serving(wired)
    wired.launcher.readings["a-2"] = reply("cancelled")

    await assigned(wired, 2, epoch=2)

    assert not wired.launcher.started
    assert wired.record(2)["state"] == "never_started"


async def test_an_assignment_whose_accepted_could_not_be_handed_over_gets_a_look(wired) -> None:
    await serving(wired)
    wired.launcher.readings["a-1"] = reply("cancelled")

    async def lost(frame: dict) -> None:
        if frame["type"] == "accepted":
            raise ConnectionError("the link is gone")

    wired.on_send = lost
    with pytest.raises(ConnectionError):
        await assigned(wired, 1)
    await wired.idle()

    assert wired.record(1)["state"] == "never_started"


async def test_an_assignment_released_from_behind_a_gap_gets_a_look(wired) -> None:
    """The frame that arrives last is an `evidence_ack`, which gives no look anything to do."""
    await serving(wired)
    wired.launcher.readings["a-1"] = reply("cancelled")
    identity = await wired.records.log_evidence(manifest.OBSERVATION_KIND, {})
    looks = wired.ingestor.looks
    await wired.handle("assignment", number=2, **manifests.assignment_frame(1))
    assert wired.ingestor.looks == looks and wired.records.assignment("a-1") is None

    await wired.handle("evidence_ack", number=1, id=identity, generation=5)

    assert wired.record(1)["state"] == "never_started"


# ---- a command ------------------------------------------------------------------------------------


async def test_the_answer_of_an_execution_gets_a_look(wired) -> None:
    await serving(wired, 1)
    wired.launcher.end = CANCELLED
    looks = wired.ingestor.looks

    await wired.numbered("command", command="c-1", generation=6, **BINDING)

    assert [one["answer"] for one in wired.of("result")] == ["cancelled"]
    assert wired.ingestor.looks == looks + 1
    assert wired.record(1)["state"] == "never_started"


async def test_a_command_answered_at_once_gets_a_look(wired) -> None:
    await serving(wired)
    looks = wired.ingestor.looks

    await wired.numbered("lookup", command="c-1", generation=6, **BINDING)

    assert [one["answer"] for one in wired.of("result")] == ["superseded"]
    assert wired.ingestor.looks == looks + 1


async def test_the_effect_of_an_abort_sent_again_at_the_start_gets_a_look(wired) -> None:
    records = await wired.open()
    await records.accept(manifests.assignment_frame(1))
    await records.begin_command("c-1", BINDING, 6)
    wired.launcher.end = OSError("the launcher cannot be reached")
    await wired.serve()
    assert wired.record(1)["state"] == "pending"

    wired.launcher.end = CANCELLED
    await wired.interval(REPLY_PAUSE)

    assert wired.record(1)["state"] == "never_started"


# ---- a welcome ------------------------------------------------------------------------------------


def lost_history(wired: Wired) -> None:
    """Run 1's engine runs, and there is no source to read."""
    wired.launcher.readings["a-1"] = reply("live", by=holder("a-1"))


async def test_a_report_dropped_before_the_welcome_is_sent_by_a_look(wired) -> None:
    lost_history(wired)
    await serving(wired, 1, linked=False)
    assert [entry["body"]["case"] for entry in wired.records.evidence()] == ["source_missing"]
    looks = wired.ingestor.looks

    await wired.link()

    assert wired.ingestor.looks == looks + 1
    assert [one["body"]["case"] for one in wired.of("evidence")] == ["source_missing"]


# ---- the pause ------------------------------------------------------------------------------------


async def test_a_live_engine_gets_a_look_at_the_next_pause(wired) -> None:
    records = await wired.open()
    await records.accept(manifests.assignment_frame(1))
    engine = wired.engine(1, 3, hold_at=3)
    assert engine.step()
    await wired.serve()
    assert [one["seq"] for one in wired.records.buffer("run-1", 1)] == [1]

    assert engine.step()
    await wired.interval()

    assert [one["seq"] for one in wired.records.buffer("run-1", 1)] == [1, 2]


@pytest.mark.parametrize("state", ["ambiguous", "unreadable"])
async def test_a_live_engine_the_launcher_cannot_tell_is_looked_at_until_it_can(wired, state: str) -> None:
    records = await wired.open()
    await records.accept(manifests.assignment_frame(1))
    engine = wired.engine(1, 3, hold_at=3)
    assert engine.step()
    await wired.serve()
    read, wired.launcher.readings["a-1"] = wired.launcher.readings["a-1"], reply(state)
    await wired.interval()
    assert engine.step()
    await wired.interval()

    wired.launcher.readings["a-1"] = read
    await wired.interval()

    assert [one["seq"] for one in wired.records.buffer("run-1", 1)] == [1, 2]


@pytest.mark.parametrize("state", ["cancelled", "refused"])
async def test_a_tuple_that_lacks_a_condition_is_looked_at_again(wired, state: str) -> None:
    wired.launcher.readings["a-1"] = reply(state, by=holder("a-1"))  # its own engine holds the run
    await serving(wired, 1, linked=False)
    assert wired.record(1)["state"] == "pending"

    wired.launcher.readings["a-1"] = reply(state)
    await wired.interval()

    assert wired.record(1)["state"] == "never_started"


async def test_a_wake_during_a_look_that_asks_for_no_other_is_kept(wired) -> None:
    await serving(wired, 1, linked=False)
    looks = wired.ingestor.looks

    def once() -> None:
        wired.launcher.on_query = lambda: None
        wired.ingestor.wake()

    wired.launcher.on_query = once
    wired.ingestor.wake()
    await wired.idle()

    assert wired.ingestor.looks == looks + 2


# ---- a completion owed again ----------------------------------------------------------------------


@pytest.mark.parametrize("read_well", ["after_a_look", "before_any_look"])
async def test_a_record_that_owes_its_completion_again_gets_a_look(wired, read_well: str) -> None:
    records = await wired.open()
    await records.accept(manifests.assignment_frame(1))
    wired.launcher.readings["a-1"] = reply("cancelled")
    await wired.serve()
    assert not wired.records.completion_owed("a-1")
    path = Path(wired.records._assignment_path("a-1"))
    held = path.read_bytes()

    path.write_bytes(held[:-5])
    with pytest.raises(UnreadableRecord):
        wired.records.durable_assignment("a-1")
    assert wired.records.completion_owed("a-1")
    if read_well == "after_a_look":
        await wired.idle()
        assert wired.records.completion_owed("a-1"), "the look met the damage"
        path.write_bytes(held)
        await wired.interval()
    else:
        path.write_bytes(held)
        assert wired.records.durable_assignment("a-1")["state"] == "never_started"
        await wired.idle()

    assert not wired.records.completion_owed("a-1")


# ---- a history found lost while its events are sent ----------------------------------------------------


async def test_a_history_lost_in_sending_ends_the_run_although_its_report_is_acked_at_once(wired) -> None:
    """The first event's line is changed once it is buffered, which only reading it back shows. The
    engine then ends, and its report is acknowledged before any look."""
    records = await wired.open()
    await records.accept(manifests.assignment_frame(1))
    wired.engine(1, 3, hold_at=3)
    for _ in range(2):
        assert wired.engines[1].step()
    await wired.serve()
    assert [one["seq"] for one in wired.records.buffer("run-1", 1)] == [1, 2]
    source = Path(engine_records.source_path(wired.runs / "run-1", 1))
    lines = source.read_bytes().splitlines(keepends=True)
    with source.open("r+b") as handle:
        handle.write(b" " * (len(lines[0]) - 1))
    wired.engines[1].release()
    wired.exits(1)

    async def acked(frame: dict) -> None:
        if frame["type"] == "evidence":
            wired.number += 1
            await wired.session.handle(frames.encode_frame(
                "evidence_ack", link=1, attempt=wired.records.attempt(), number=wired.number, id=frame["id"],
                generation=5,
            ).decode())

    wired.on_send = acked
    await wired.link()
    assert [one["body"]["case"] for one in wired.of("evidence")] == ["hash_differs"]
    assert wired.records.evidence() == []
    for _ in passes(3, "looks at the run"):
        looks = wired.ingestor.looks
        wired.ingestor.wake()
        await wired.idle()
        if wired.ingestor.looks > looks:
            break

    assert wired.record(1)["state"] == "live" and wired.record(1)["completion"] is None
    assert not wired.of("finished")
    assert [one["seq"] for one in wired.records.buffer("run-1", 1)] == [1, 2]
