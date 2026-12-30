"""Every phase of a delayed trim has an end that neither appends nor committed positions move on without
bound: a trim is installed while both go on, in turns that are bounded by what the buffer held at the
start. A turn here is one step of the trim; what goes on comes after each step, so nothing is timed.
"""

from __future__ import annotations

import asyncio
import errno
import os
from collections.abc import Callable
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.worker.records import WorkerRecords
from tests.component.distributed.test_dist_worker_buffer_facts import RUN, event, line
from tests.component.distributed.test_dist_worker_trim_pace import (
    FIRST,
    STEP,
    Unsynced,
    buffer_of,
    encoded,
    padded,
    settled,
)

pytestmark = pytest.mark.component

COPIED = 128 * 1024  # what a trim reads or copies in one step
HELD = 2400  # events at the start, more than 2 MiB
LONG = 700  # what each line here is longer by, so that a step holds few of them


def events_from(seq: int, count: int) -> list[dict]:
    return [padded(one, LONG) for one in range(seq, seq + count)]


PER_STEP = COPIED // len(encoded(events_from(FIRST, 1))) + 1  # the events that fill a step


class Stream:
    """A worker with a long buffer, and what goes on between the steps of its delayed trim until a trim
    is in place: `appends` events of the same run, and a committed position `moves` events further."""

    def __init__(self, root: Path, *, turns: int, appends: int, moves: int = 0) -> None:
        self.root, self.bound, self.appends, self.moves = root, turns, appends, moves
        self.all = events_from(FIRST, HELD)
        self.fs = Unsynced()
        self.steps: list[tuple[int, int]] = []  # bytes read and written in each
        self.installed: int | None = None  # after how many steps
        self.position = 0
        self.others = 0  # events of another run that were buffered meanwhile
        self.seen: list[int] = []  # of those, after each step before the trim was in place
        self.before_step: Callable[[], None] = lambda: None

    async def start(self, position: int) -> None:
        self.records, self.path = await buffer_of(self.root, self.all, fs=self.fs)
        self.size = self.path.stat().st_size
        assert self.size > 2 * 1024 * 1024
        self.position = position
        advance = self.records._trim_step

        def step(path: str, job) -> bool:
            self.before_step()
            inode = os.stat(self.path).st_ino
            read, written = self.fs.work["bytes_read"], self.fs.work["bytes_written"]
            more = advance(path, job)
            self.steps.append((self.fs.work["bytes_read"] - read, self.fs.work["bytes_written"] - written))
            if self.installed is None:
                if os.stat(self.path).st_ino != inode:
                    self.installed = len(self.steps)
                    self.stayed = self.path.read_bytes()
                elif len(self.steps) < self.bound:  # the stream stops there, so that the test ends
                    self.seen.append(self.others)
                    self.go_on()
            return more

        self.records._trim_step = step
        await self.records.move_watermark(RUN, 1, position)

    def go_on(self) -> None:
        for one in events_from(FIRST + len(self.all), self.appends):
            self.records._buffer_event(one)
            self.all.append(one)
        if self.moves:
            self.position = min(self.position + self.moves, self.all[-1]["seq"])
            self.records._move_watermark(RUN, 1, self.position, None)

    def check(self) -> None:
        """A trim was installed in time, no step was too long, and every event from the position on is
        there once and in order."""
        assert self.installed is not None and self.installed <= self.bound, len(self.steps)
        assert max(max(step) for step in self.steps) <= STEP, self.steps
        found = self.path.read_bytes()
        cut = len(self.all) - found.count(b"\n")
        assert found == encoded(self.all[cut:])
        assert 0 < cut and self.all[cut]["seq"] <= self.position  # nothing at or above it went
        assert [one.name for one in self.path.parent.iterdir() if one.name.startswith(".")] == []  # no new file
        assert self.records.buffer(RUN, 1) == self.all[cut:]
        assert not self.records.found_unreadable()


@pytest.mark.parametrize("rate", [1, 2, 4], ids=["a_copy_step", "two", "four"])
async def test_a_trim_is_installed_while_its_run_is_appended_to_at_every_turn(tmp_path, rate: int) -> None:
    size = len(encoded(events_from(FIRST, HELD)))
    stream = Stream(tmp_path, turns=6 * size // COPIED, appends=rate * PER_STEP)

    async def another() -> None:
        while stream.installed is None and len(stream.steps) < stream.bound and stream.records._trimming:
            await stream.records.buffer_event(event(stream.others + 1, run="run-2"))
            stream.others += 1
            await asyncio.sleep(0)  # a write that need not wait does not yield by itself

    await stream.start(FIRST + 1300)  # more than half of what is held
    other = asyncio.create_task(another())
    await settled(stream.records)
    await other
    stream.check()
    assert len(stream.all) > HELD + 10 * rate * PER_STEP  # the stream went on all the while
    assert all(one < two for one, two in zip(stream.seen[1:], stream.seen[2:], strict=False)), stream.seen
    assert stream.records.buffer("run-2", 1)[-1] == event(stream.others, run="run-2")


@pytest.mark.parametrize("appends", [0, 1, 3], ids=["none", "a_step", "three_steps"])
async def test_a_trim_is_installed_while_the_watermark_moves_as_fast_as_it_is_measured(tmp_path, appends) -> None:
    size = len(encoded(events_from(FIRST, HELD)))
    # less than half of what is held at first, and always steps ahead of what was measured
    stream = Stream(tmp_path, turns=6 * size // COPIED, appends=appends * PER_STEP, moves=PER_STEP)
    await stream.start(FIRST + 4 * PER_STEP)
    await settled(stream.records)
    stream.check()


async def test_what_is_appended_during_a_copy_is_read_by_no_step_of_it(tmp_path) -> None:
    """The copy ends where the file ended when it started."""
    stream = Stream(tmp_path, turns=100, appends=4 * PER_STEP)
    await stream.start(FIRST + 1300)
    await settled(stream.records)
    stream.check()
    copying = [step for step, (_, written) in enumerate(stream.steps[: stream.installed]) if written]
    meanwhile = encoded(stream.all[-len(copying[1:]) * 4 * PER_STEP :])  # appended before each later copy step
    written = sum(step[1] for step in stream.steps[: stream.installed])
    assert copying and written + len(meanwhile) == len(stream.stayed)


async def test_after_the_last_position_only_the_last_event_stays(tmp_path) -> None:
    """The first trim fixes its end short of the watermark; the next ones follow without a further one."""
    stream = Stream(tmp_path, turns=200, appends=0)
    await stream.start(FIRST + HELD - 1)
    await settled(stream.records)
    assert stream.stayed.count(b"\n") > 1
    assert stream.path.read_bytes() == encoded(stream.all[-1:])


async def test_a_committed_position_that_was_passed_is_reached_after_an_early_end(tmp_path) -> None:
    stream = Stream(tmp_path, turns=200, appends=0)
    await stream.start(FIRST + 1300)
    await settled(stream.records)
    assert stream.stayed.count(b"\n") > HELD - 1300  # the first one ended short of it
    assert stream.path.read_bytes() == encoded(stream.all[1300:])


@pytest.mark.parametrize("step", ["write_at", "write"], ids=["by_an_append", "by_a_copy_step"])
async def test_an_error_on_the_new_file_ends_the_trim_and_is_none_of_the_buffer(tmp_path, step: str) -> None:
    stream = Stream(tmp_path, turns=100, appends=3)
    failed = []
    real = getattr(stream.fs, step)

    def failing(fd, *args):
        name = os.readlink(f"/proc/self/fd/{fd}")
        new = "/events/" in name and name.endswith(".tmp")
        if new and not failed:
            failed.append(len(stream.steps))
            raise OSError(errno.ENOSPC, "no space left")
        real(fd, *args)

    setattr(stream.fs, step, failing)
    await stream.start(FIRST + 1300)
    await settled(stream.records)
    assert failed and stream.installed is None
    assert stream.path.read_bytes() == encoded(stream.all)  # every append too, once
    assert [one.name for one in stream.path.parent.iterdir()] == [stream.path.name]
    assert not stream.records.found_unreadable()
    assert stream.records.last_buffered(RUN, 1) == stream.all[-1]

    stream.bound = len(stream.steps) + 100
    await stream.records.move_watermark(RUN, 1, FIRST + 1301)
    await settled(stream.records)
    stream.position = FIRST + 1301
    assert stream.path.read_bytes() == encoded(stream.all[1301:])
