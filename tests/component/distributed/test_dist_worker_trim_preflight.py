"""An append that a delayed trim copies for looks at all it needs before the new file can take the buffer's
place: where such a look fails, the append is refused and the buffer is the file that it was, with the bytes
that it held, but for a torn last line.
"""

from __future__ import annotations

import errno
import os

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol.durable import UnreadableRecord
from ralphd.dist.worker.records import _Trim
from ralphd.testing.distfake.counting import passes, settled
from tests.component.distributed.test_dist_worker_buffer_facts import RUN, event, line
from tests.component.distributed.test_dist_worker_trim_pace_ends import (
    FIRST,
    HELD,
    PASSES,
    Stream,
    copying,
    encoded,
    events_from,
    padded,
)

pytestmark = pytest.mark.component

PIECE = 128 * 1024  # what a step of a trim copies
LEFT = 400 * 1024  # more than one turn of an append copies, less than two


def one_line_left(stream: Stream, job: _Trim) -> None:
    """Copy until the last line of the buffer alone is left, which the next append copies."""
    end = stream.size - len(encoded(stream.all[-1:]))
    turns = passes(PASSES, "one line is left to copy")
    while job.at < end:
        next(turns)
        job.piece = min(PIECE, end - job.at)
        assert stream.records._trim_step(str(stream.path), job)
    assert job.at == end and not job.out


class Looks:
    """From the `after`-th one on, every look at `path` fails with `code`."""

    def __init__(self, stream: Stream, path: str, code: int, *, after: int = 1) -> None:
        self.fs, self.real, self.path, self.code = stream.fs, stream.fs.lstat, path, code
        self.after, self.count = after, 0
        self.fs.lstat = self

    def __call__(self, path):
        if os.fspath(path) == self.path:
            self.count += 1
            if self.count >= self.after:
                raise OSError(self.code, "the look failed")
        return self.real(path)

    def end(self) -> None:
        self.fs.lstat = self.real


def the_file(stream: Stream) -> tuple[bytes, int]:
    return stream.path.read_bytes(), stream.path.stat().st_ino


def refused(stream: Stream, before: tuple[bytes, int]) -> None:
    assert the_file(stream) == before
    assert stream.installed is None
    assert stream.records.found_unreadable(again=False)


async def goes_on(stream: Stream, before: tuple[bytes, int], one: dict) -> None:
    """With the looks well again: the trim that was held back ends without a word to the buffer, the append
    goes through, and the next committed position trims."""
    stream.resumed()
    stream.gate.set()
    await settled(stream.records)
    refused(stream, before)
    assert [entry.name for entry in stream.path.parent.iterdir()] == [stream.path.name]
    stream.bound = len(stream.steps) + 100
    await stream.records.buffer_event(one)
    stream.all.append(one)
    assert the_file(stream) == (encoded(stream.all), before[1])
    assert not stream.records.found_unreadable()
    stream.position = FIRST + 2000  # past half of the file, however long the appended line
    await stream.records.move_watermark(RUN, 1, stream.position)
    await settled(stream.records)
    stream.check()


@pytest.mark.parametrize("code", [errno.EIO, errno.EACCES], ids=errno.errorcode.get)
@pytest.mark.parametrize("looked", ["file", "directory"])
async def test_a_failed_look_at_an_append_installs_no_trim(
    tmp_path, looked: str, code: int
) -> None:
    stream = Stream(tmp_path, turns=100, appends=0)
    job = await copying(stream)
    one_line_left(stream, job)
    before = the_file(stream)
    one = events_from(FIRST + HELD, 1)[0]
    looks = Looks(stream, str(stream.path if looked == "file" else stream.path.parent), code)
    with pytest.raises(UnreadableRecord, match="the look failed"):
        await stream.records.buffer_event(one)
    assert looks.count
    looks.end()
    refused(stream, before)
    await goes_on(stream, before, one)


async def test_a_look_that_fails_at_a_later_turn_of_an_append_installs_no_trim(tmp_path) -> None:
    """The line is longer than what one turn copies for: the turn that would reach the end of the buffer,
    and put the new file in its place, is refused by its own look."""
    stream = Stream(tmp_path, turns=100, appends=0)
    job = await copying(stream)
    stream.step_until(job, stream.size - LEFT, "one append is left to copy")
    before = the_file(stream)
    one = padded(FIRST + HELD, 600 * 1024)
    looks = Looks(stream, str(stream.path), errno.EIO, after=2)
    owed = stream.records._buffer_event(one)
    assert owed and stream.installed is None  # the first turn copied and did not get to the end
    with pytest.raises(UnreadableRecord, match="the look failed"):
        stream.records._buffer_event(one, owed)
    looks.end()
    refused(stream, before)
    await goes_on(stream, before, one)


async def test_an_append_that_is_refused_by_a_look_drops_no_more_than_a_torn_line(tmp_path) -> None:
    """A torn last line goes before the look, which then fails: nothing else of the buffer changes."""
    stream = Stream(tmp_path, turns=100, appends=0)
    job = await copying(stream)
    one_line_left(stream, job)
    one = event(FIRST + HELD)
    write = stream.fs.write

    def half(fd, data):
        write(fd, data[: len(data) // 2])
        raise OSError(errno.EIO, "the write failed")

    # an append whose write fails, and whose look before that did not
    stream.records._trims[str(stream.path)].fd, held_back = None, job.fd
    stream.fs.write = half
    with pytest.raises(OSError, match="the write failed"):
        stream.records._buffer_event(one)
    stream.fs.write, job.fd = write, held_back
    whole = encoded(stream.all)
    assert stream.path.read_bytes() == whole + line(one["seq"])[: len(line(one["seq"])) // 2]

    looks = Looks(stream, str(stream.path), errno.EIO)
    with pytest.raises(UnreadableRecord, match="the look failed"):
        await stream.records.buffer_event(one)
    looks.end()
    assert stream.path.read_bytes() == whole
    refused(stream, the_file(stream))
    await goes_on(stream, the_file(stream), one)
