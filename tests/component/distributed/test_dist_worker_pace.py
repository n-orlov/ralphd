"""One `link_ack` and one `event_ack` cost the same at 10 buffered events and at 1000, over the whole
worker (PRD A.1).

The worker is the one `serve_forever` wires: its records, launches, commands, ingestor and session, on
a fake clock. Only its link and its launcher stand in. A step is counted from the arrival of its frame
until the worker is idle again (`ralphd.testing.distfake.pace`), delayed trims apart. The other
modules `test_dist_worker_pace*` take `World` and compare the same steps beside many finished runs and
evidence entries.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec, frames, manifest
from ralphd.dist.protocol.durable import write_record
from ralphd.dist.worker import start
from ralphd.dist.worker.commands import Commands
from ralphd.dist.worker.launch import Launches
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.counting import passes
from ralphd.testing.distfake.engine import FakeEngine
from ralphd.testing.distfake.launcher_answers import live, reply
from ralphd.testing.distfake.pace import (
    DECODED,
    LISTED,
    LOOKED,
    NAMES,
    OPENED,
    QUERIES,
    READ,
    RENAMED,
    SYNCED,
    VISITED,
    WRITTEN,
    Pace,
)
from tests.component.distributed.test_dist_worker_looks import Wired

pytestmark = pytest.mark.component

EVENT_BYTES = 300
# the most that one acknowledgement may cost, however many events are buffered
BOUND = {
    READ: 4 * 1024, WRITTEN: 4 * 1024, OPENED: 12, SYNCED: 8, RENAMED: 3, LOOKED: 16, LISTED: 0,
    NAMES: 0, DECODED: 16, QUERIES: 0, VISITED: 60,
}
FIRST_FINISHED = 10_000  # the number of the first finished run: every one is as wide
LAST_ENTRY = 10_000  # the id of the last evidence entry that was logged before: the next is as wide


class World(Wired):
    """The wired worker of one state directory, its work counted. The run root `runs` may be shared by
    the worlds that are compared, so that the source of the live run is one file, with one identity."""

    heartbeat: float | None = None  # the session's heartbeat interval, where a step is to send one

    def __init__(self, root: Path, runs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        root.mkdir()
        super().__init__(root, monkeypatch)
        self.runs = runs
        self.pace = Pace()
        self.pace.launcher(self.launcher)

        def launches(**parts):
            self.launches = Launches(**parts)
            return self.launches

        def commands(**parts):
            self.commands = Commands(**parts)
            return self.commands

        monkeypatch.setattr(start, "Launches", launches)
        monkeypatch.setattr(start, "Commands", commands)

    async def link(self) -> None:
        factory = self.factory

        def session(send):
            found = factory(send)
            if self.heartbeat is not None:
                found.heartbeat_interval = self.heartbeat
            return found

        self.factory = session
        await super().link()

    async def finished_runs(self, count: int) -> list[str]:
        """`count` runs that ended, as a process that took them to their end left them: each with its
        record, the last event of its buffer and its watermark."""
        if not count:
            return []
        first = FIRST_FINISHED
        run = f"run-{first}"
        await self.records.accept(manifests.assignment_frame(first))
        await self.records.buffer_event({
            "run": run, "epoch": 1, "seq": 1, "device": "1", "inode": "1", "start": 0, "end": 1,
            "sha256": "0" * 64, "chain": "0" * 64,
        })
        await self.records.move_watermark(run, 1, 1, 2)
        await self.records.finish(f"a-{first}", manifests.completion(first, final=1))
        kept = [
            lambda n: self.records._assignment_path(f"a-{n}"),
            lambda n: self.records._buffer_path(f"run-{n}", 1),
            lambda n: self.records._watermark_path(f"run-{n}", 1),
        ]
        for path in kept:
            template = Path(path(first)).read_bytes()
            for n in range(first + 1, first + count):
                data = template
                for name in (b"a-", b"run-", b"job-"):
                    data = data.replace(name + b"%d" % first, name + b"%d" % n)
                Path(path(n)).write_bytes(data)
        names = [f"a-{n}" for n in range(first, first + count)]
        for name in names:
            self.launcher.readings[name] = reply("exited", outcome="succeeded", evidence="child")
        return names

    def acknowledged_entries(self, count: int) -> None:
        for identity in range(LAST_ENTRY - count + 1, LAST_ENTRY + 1):
            path = self.records._evidence_path(identity)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            body = codec.canonical_dumps({"n": identity}).decode()
            write_record(path, {"id": identity, "kind": manifest.OBSERVATION_KIND, "body": body, "acked": True})

    def live_run(self, events: int) -> None:
        """Run 1's engine, which emitted `events` events and holds. One that another world of this run
        root started is taken as it is."""
        self.launcher.readings["a-1"] = live("a-1")
        if (self.runs / "run-1").exists():
            return
        script = {"events": events, "hold_at": events, "event_bytes": EVENT_BYTES}
        engine = FakeEngine(
            self.runs / "run-1", assignment="a-1", epoch=1, marker="inst-a",
            payload=codec.canonical_dumps(script).decode(), clock=FakeClock(),
        )
        assert engine.start()
        for _ in passes(events + 1, f"the engine holds after {events} events"):
            if engine.count == events:
                break
            engine.step()

    async def serving(
        self, *, events: int, finished: int = 0, entries: int = 0, pending: tuple[int, ...] = (),
        ended: tuple[int, ...] = (),
    ) -> None:
        """A serving worker on a welcomed link that has taken every report. `events` of its live run are
        buffered and as many of them as the window takes are sent. `pending` runs have a record and no
        launch authority, `ended` ones a tuple."""
        records = await self.open()
        for n in (1, *pending, *ended):
            await records.accept(manifests.assignment_frame(n))
        for n in ended:
            await records.finish(f"a-{n}", manifests.completion(n))
            self.launcher.readings[f"a-{n}"] = reply("exited", outcome="succeeded", evidence="child")
        done = await self.finished_runs(finished)
        self.acknowledged_entries(entries)
        self.live_run(events)
        await self.open()  # a restarted worker, which owes each tuple its confirmation once
        await self.serve()
        await self.link()
        await self.link_ack(*(one["number"] for one in self.sent if "number" in one and one["type"] != "events"))
        assert len(self.of("finished")) == finished + len(ended)
        assert len(self.records.buffer("run-1", 1)) == events
        # as a process holds them that took each of these runs to its end
        for name in done:
            self.ingestor._done.add(name)
            self.ingestor._told.add(name)
            self.launches._authority.add(name)
            self.launches._taken.add(name)
        self.pace.apart(self.records)
        self.pace.watch(self.records, self.ingestor, self.session, self.session._inbound, self.launches, self.commands)

    async def acked_up_to(self, seq: int) -> None:
        """Link-ack the event frames until the one of event `seq` is among those that are."""
        acked = getattr(self, "_acked", 0)
        for _ in passes(seq + 1, f"event {seq} is sent and acknowledged"):
            waiting = [one for one in self.of("events") if one["events"][0]["seq"] > acked]
            waiting = [one for one in waiting if one["events"][0]["seq"] <= seq]
            if not waiting:
                break
            await self.link_ack(*(one["number"] for one in waiting))
            acked = waiting[-1]["events"][0]["seq"]
        self._acked = acked
        assert acked == seq

    def frame(self, frame_type: str, **fields) -> str:
        """A frame of this link; a numbered type takes the controller's next number."""
        if frame_type not in ("link_ack", "event_ack", "heartbeat"):
            self.number += 1
            fields["number"] = self.number
        return frames.encode_frame(frame_type, link=1, attempt=self.records.attempt(), **fields).decode()

    async def settled(self) -> None:
        """Until the worker is idle: nothing it started still runs, and no work is done any more."""
        still, before = 0, None
        for _ in passes(100_000, "the worker is idle"):
            await asyncio.sleep(0)
            busy = (
                self.ingestor.looking or self.ingestor._wake.is_set() or self.session._again
                or getattr(self.session, "_asking", None) or getattr(self.records, "_trimming", None)
                or self.commands._running
            )
            done = (sum(self.pace.work.values()), sum(self.pace.trims.values()), len(self.sent))
            still = 0 if busy or done != before else still + 1
            before = done
            if still == 50:
                return

    async def measured(self, step: Callable[[], Awaitable[None]]) -> dict[str, int]:
        """The work of `step` and of everything it wakes, delayed trims apart (`pace.trims`)."""
        await self.settled()
        with self.pace.counting():
            await step()
            await self.settled()
        self.pace.check_watched()
        return dict(self.pace.work)

    async def committed(self, position: int) -> None:
        """An event ack of run 1, which is no part of what is counted."""
        await self.session.handle(self.frame("event_ack", run="run-1", epoch=1, position=position, generation=6))
        await self.settled()

    async def arrival(self, frame_type: str, **fields) -> dict[str, int]:
        """The work of one frame's arrival."""
        message = self.frame(frame_type, **fields)
        return await self.measured(lambda: self.session.handle(message))


def syncs_not_made(monkeypatch: pytest.MonkeyPatch) -> None:
    """Thousands of records are written: their syncs are counted and not made."""
    monkeypatch.setattr(os, "fsync", lambda fd: None)


def beyond(work: dict[str, int], bound: dict[str, int] = BOUND) -> dict[str, tuple[int, int]]:
    """What of `work` is past its bound: the count and the bound."""
    return {name: (count, bound[name]) for name, count in work.items() if count > bound[name]}


def applied(*numbers: int) -> list[dict]:
    return [{"number": number, "disposition": "applied"} for number in numbers]


@pytest.fixture(params=[10, 1000])
async def backlog(request, tmp_path, monkeypatch):
    syncs_not_made(monkeypatch)
    world = World(tmp_path / "worker", tmp_path, monkeypatch)
    try:
        await world.serving(events=request.param)
        yield world, request.param
    finally:
        await world.stop()


async def test_a_link_ack_costs_no_more_for_the_events_still_buffered(backlog) -> None:
    world, events = backlog
    sent = len(world.of("events"))
    assert sent == min(events, 32)

    work = await world.arrival("link_ack", dispositions=applied(world.of("events")[0]["number"]))

    assert len(world.of("events")) == min(events, 33), "the next event, where there is one, is sent"
    assert not beyond(work), work


async def test_an_event_ack_costs_no_more_for_the_events_still_buffered(backlog) -> None:
    world, _ = backlog
    await world.acked_up_to(10)
    await world.committed(1)  # not the first one, which makes the watermarks' directory

    work = await world.arrival("event_ack", run="run-1", epoch=1, position=5, generation=6)

    assert world.records.watermark("run-1", 1) == 5
    assert not beyond(work), work


async def test_a_delayed_trim_is_counted_apart(tmp_path, monkeypatch) -> None:
    """The ack that makes one due costs what any other costs; the rewrite is the trim's."""
    syncs_not_made(monkeypatch)
    world = World(tmp_path / "worker", tmp_path, monkeypatch)
    try:
        await world.serving(events=1000)
        await world.acked_up_to(700)
        await world.committed(1)

        work = await world.arrival("event_ack", run="run-1", epoch=1, position=700, generation=6)

        assert world.records.buffer("run-1", 1)[0]["seq"] == 700, "what was below is gone"
        assert not beyond(work), work
        assert world.pace.trims[READ] > 200 * 1024 and world.pace.trims[WRITTEN] > 64 * 1024
        assert world.pace.trims[RENAMED] >= 1
    finally:
        await world.stop()


def test_the_counting_containers_count_what_is_walked_and_asked() -> None:
    pace = Pace()
    holder = type("Holder", (), {})()
    holder.one, holder.other = {1, 2, 3}, {"a": {1, 2}, "b": set()}
    holder.line, holder.lines = [1, 2, 3, 4], {"path": {b"x": {}, b"y": {}}}
    pace.watch(holder)

    with pace.counting():
        assert sorted(holder.one) == [1, 2, 3] and pace.work[VISITED] == 3
        assert 4 in holder.one | {4} and pace.work[VISITED] == 7
        assert list(reversed(holder.other.items()))[1][0] == "a" and pace.work[VISITED] == 9
        assert sorted(holder.other["a"]) == [1, 2] and pace.work[VISITED] == 12, "one asked for, two walked"
        assert 4 in holder.line and pace.work[VISITED] == 16
        assert list(holder.lines["path"]) == [b"x", b"y"] and pace.work[VISITED] == 19
    assert 1 in holder.one and pace.work[VISITED] == 19, "nothing is counted outside"
    pace.check_watched()
    holder.one = set()
    pace.check_watched()
    holder.one = set(range(5))
    with pytest.raises(AssertionError, match="one was replaced"):
        pace.check_watched()
