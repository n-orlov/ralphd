"""What the worker answers a follower of a run's logs (PRD E.4): the bytes of the iterations' logs from a
place, those appended later too, each data frame behind its header (``protocol.frames.encode_record``), and
a `mark` when all there is for now was given.

A follower's call names the epoch whose end it follows. **A mark that names it says that its log is
complete** [``log_end_is_proven``], and is given only when the worker's record of that epoch's assignment
says, by a1's evidence, that its engine is over or never started: a verdict, or a file that is not there,
never stands in for it. The record is read before the logs are looked at, so that what they hold then
is all the engine wrote. The mark's cursor is the place after the last byte logged, so an empty iteration
or epoch moves it nowhere. An epoch of an engine that recorded no history answers ``not_recorded``, but
for one that never started, which logged nothing.

**A resumed legacy run is followed from its first epoch whose engine records history** (C.8), whatever its
run directory holds of the epochs before: a place in one of those is the stream's start, and none of their
bytes are given. An iteration's record says its epoch; one that names none is an earlier engine's, since
each engine that records history names its own.

A frame ends a line, or is a piece of one that no frame holds whole, or is the last of its iteration. An
unfinished line is kept back until its newline is there or its iteration has ended, so that the last
bytes of an iteration always come in a frame that says so. An iteration has ended when a later one
exists, its record gives its end, or its epoch is over.

Each step with the disk reads at most one data frame's worth in each turn of a thread. A log that was
replaced or shrank ends the call.
"""

from __future__ import annotations

import os
from collections.abc import Generator, Mapping
from typing import Any

from ralphd.dist.protocol import cursors, frames, manifest, seam
from ralphd.dist.protocol.clock import Clock
from ralphd.dist.protocol.durable import REAL, Filesystem, UnreadableRecord
from ralphd.dist.worker import confine, history, reading
from ralphd.dist.worker.records import WorkerRecords

# how long a follower that was given all there is waits before it looks again
POLL_SECONDS = 0.25


def _log(number: int) -> history.Log:
    return history.Log(number, 0, 0, None)


class Following:
    """The body of one follower's call."""

    def __init__(self, run: history.Run, arguments: Mapping[str, Any], clock: Clock) -> None:
        self.run = run
        self.arguments = arguments
        self.clock = clock
        self.epoch: int = arguments["epoch"]
        self.assignment = ""  # of the followed epoch, once its record is read
        self.first = 1  # the iteration the stream begins with
        self.number = 0  # the one that is read, 0 before the first, and the offset in its log
        self.offset = 0
        self.told = (0, 0)  # the place after the last byte before that
        self.over = False  # the followed epoch's engine is over, or never started
        self.stamp: tuple[int, int, int] | None = None  # of its record, as it was last read
        self.seen: tuple[int, tuple[int, int], int] | None = None  # the log read: number, file and size
        self.opening = self._open()
        self.looking: Generator[bytes, None, bytes] | None = None

    # -- the head ----------------------------------------------------------------------------------

    def head(self) -> tuple[None, dict[str, Any]] | None:
        try:
            next(self.opening)
            return None
        except StopIteration as done:
            return None, {"start": done.value}

    def _open(self) -> Generator[bytes, None, str]:
        """Judge the followed epoch and find where the follower starts; the cursor there."""
        yield from self.run.recording()
        own = [one for one in self.run.records if one["epoch"] == self.epoch]
        if not own:
            raise reading.Refused(history.HISTORY_INCOMPLETE)
        self.assignment = own[-1]["assignment"]
        if not own[-1]["history"] and own[-1]["state"] != "never_started":
            raise reading.Refused(history.NOT_RECORDED)
        yield b""
        self.first = yield from self._first()
        yield b""
        if (tail := self.arguments.get("tail")) is not None:
            if history._numbered(self.run):
                logs = yield from history._sized(self.run, None, self.first)
                size = logs[-1].base + logs[-1].size if logs else 0
                start = yield from history._line_start(self.run, logs, max(0, size - tail))
                self.number, self.offset = history._after(logs, start, None)
        elif (place := self.arguments.get("place")) is not None and tuple(place) != (0, 0):
            yield from self._placed(place[0], place[1])
        if self.offset:
            self.told = (self.number, self.offset)
        else:
            self.told = yield from self._before(self.number or self.first)
        return cursors.in_log(self.run.run, self.number, self.offset)

    def _first(self) -> Generator[bytes, None, int]:
        """The iteration the stream begins with: the run's first, but for a legacy run the first of an epoch
        whose engine records history, and while there is none the one after those there are now."""
        recorded = [one["epoch"] for one in self.run.records if one["history"]]
        if len(recorded) == len(self.run.records):
            return 1
        latest = history._numbered(self.run)
        untold = 0  # the first of the iterations just before this one that have no record
        for number in range(1, latest + 1):
            yield b""
            try:
                record = yield from history._content(
                    self.run, history.ITERATIONS_DIR, f"{number:04d}", history.META_FILE
                )
            except FileNotFoundError:
                untold = untold or number
                continue
            except (confine.Outside, UnreadableRecord):
                raise reading.Refused(history.NOT_FOUND) from None
            epoch = record.get("epoch")
            if recorded and type(epoch) is int and epoch >= min(recorded):
                return untold or number  # one without a record may be this epoch's: reading it says so
            untold = 0
        return untold or latest + 1

    def _placed(self, number: int, offset: int) -> Generator[bytes, None, None]:
        """Start at `offset` of iteration `number`, which the logs have to hold; at the stream's start for
        one before it."""
        latest = history._numbered(self.run)
        if not 0 < number <= latest:
            raise reading.Refused(history.BAD_CURSOR)
        if number >= self.first and (yield from history._record(self.run, number, latest)) is None:
            raise reading.Refused(history.BAD_CURSOR)
        yield b""
        log = _log(number)
        found = history._found(self.run, log.name, log.own)
        if found is None and self.first <= number < latest:
            raise reading.Refused(f"{history.HISTORY_INCOMPLETE}:{number}")
        if offset > (0 if found is None else found.st_size):
            raise reading.Refused(history.BAD_CURSOR)
        if number >= self.first:
            self.number, self.offset = number, offset

    def _before(self, number: int) -> Generator[bytes, None, tuple[int, int]]:
        """The place after the last byte of the iterations before `number`, the run's start without one.
        Those before the stream's first may lack their logs."""
        for count, earlier in enumerate(range(number - 1, 0, -1), 1):
            if not count % history._SIZED_IN_A_TURN:
                yield b""
            log = _log(earlier)
            if (found := history._found(self.run, log.name, log.own)) is None:
                if earlier < self.first:
                    continue
                raise reading.Refused(f"{history.HISTORY_INCOMPLETE}:{earlier}")
            if found.st_size:
                return earlier, found.st_size
        return 0, 0

    # -- the body ----------------------------------------------------------------------------------

    def read(self, limit: int) -> bytes | None:
        if self.looking is None:
            self.looking = self._look(limit)
        try:
            next(self.looking)
            return None
        except StopIteration as done:
            self.looking = None
            return done.value

    def mark(self) -> tuple[str, int | None]:
        return cursors.in_log(self.run.run, *self.told), self.epoch if self.over else None

    async def grown(self) -> None:
        await self.clock.sleep(POLL_SECONDS)

    def check(self) -> None:
        raise AssertionError("a follower's body has no last check")

    def close(self) -> None:
        self.opening.close()  # and the file it was in the middle of
        if self.looking is not None:
            self.looking.close()

    def _look(self, limit: int) -> Generator[bytes, None, bytes]:
        """The next data frame's body, at most `limit` bytes of it; none when there is nothing to send
        for now."""
        while True:
            latest = history._numbered(self.run)
            if not self.number and latest >= self.first:
                self.number = self.first
            if 0 < self.number <= latest:
                record = yield from history._record(self.run, self.number, latest)
                if record is not None:
                    ended = self.number < latest or self.over or record.get("endedAt") is not None
                    yield b""
                    frame, size = self._frame(latest, ended, limit)
                    if frame:
                        return frame
                    if self.number < latest and self.offset == size:
                        self.number, self.offset = self.number + 1, 0
                        yield b""
                        continue
            if self.over:
                return b""
            yield b""
            if not (yield from self._over()):
                return b""
            self.over = True  # look again: the logs are complete now
            yield b""

    def _frame(self, latest: int, ended: bool, limit: int) -> tuple[bytes, int]:
        """The frame from the current place of its log, none when nothing of it can be sent yet, and the
        log's size."""
        log = _log(self.number)
        try:
            fd, found = self.run.open(log.name, log.own)
        except FileNotFoundError:
            if self.number < latest:
                raise reading.Refused(f"{history.HISTORY_INCOMPLETE}:{self.number}") from None
            if self.offset:
                raise reading.Refused(reading.CHANGED) from None
            return b"", 0
        except (confine.Outside, UnreadableRecord):
            raise reading.Refused(history.NOT_FOUND) from None
        try:
            return self._cut(fd, found, ended, limit), found.st_size
        finally:
            self.run.fs.close(fd)

    def _cut(self, fd: int, found: os.stat_result, ended: bool, limit: int) -> bytes:
        identity, size, offset = history._identity(found), found.st_size, self.offset
        if self.seen is not None and self.seen[0] == self.number:
            if identity != self.seen[1] or size < self.seen[2]:
                raise reading.Refused(reading.CHANGED)
        if size < offset:
            raise reading.Refused(reading.CHANGED)
        self.seen = self.number, identity, size
        if offset == size:
            return b""
        # the header is counted in the frame: no header of this frame is longer than this one
        longest = cursors.in_log(self.run.run, self.number, offset + limit)
        room = limit - len(frames.encode_record(self.number, offset, longest, frames.PIECE, b""))
        data = self.run.fs.read_range(fd, offset, min(offset + room, size))
        if not data:
            raise reading.Refused(reading.CHANGED)
        if ended and offset + len(data) == size:
            part = frames.LAST
        elif (newline := data.rfind(b"\n")) >= 0:
            data, part = data[: newline + 1], frames.LINE
        elif len(data) == room and offset + room < size:  # more follows, so its end is still to be said
            part = frames.PIECE
        else:
            return b""
        self.offset = offset + len(data)
        self.told = self.number, self.offset
        after = cursors.in_log(self.run.run, *self.told)
        return frames.encode_record(self.number, offset, after, part, data)

    def _over(self) -> Generator[bytes, None, bool]:
        """Whether the followed epoch's engine is over, or never started, by the record of its
        assignment [``log_end_is_proven``]."""
        store = self.run.store
        stamp = store.assignment_stamp(self.assignment)
        if stamp is not None and stamp == self.stamp:
            return False
        record = yield from store.assignment_in_turns(self.assignment, frames.MAX_DATA_BYTES)
        if record is None:
            raise reading.Refused(history.HISTORY_INCOMPLETE)
        self.stamp = stamp
        return record["state"] in manifest.COMPLETE_STATES or not seam.enabled("log_end_is_proven")


def operations(
    run_root: str, store: WorkerRecords, clock: Clock, fs: Filesystem = REAL
) -> dict[str, reading.Operation]:
    """The operations that follow, of a worker whose run root is `run_root`."""

    def follow(arguments: Mapping[str, Any]) -> reading.Body:
        return Following(history.Run(run_root, store, arguments, fs), arguments, clock)

    return {"follow": follow}
