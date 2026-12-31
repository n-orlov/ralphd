"""The worker's ingestion of an engine's events into its buffer (PRD P.10).

A look reads the records that owe something (`WorkerRecords.owing`): the ``pending`` and ``live``
ones, and those whose completion tuple is not yet made durable. No finished assignment besides is read
or asked about.

For each ``pending`` or ``live`` record whose engine the launcher identifies (``live``, or ``exited``
even where the worker never read ``live``; a ``starting`` one is waited for), `read_history` takes the
source's new complete lines up to the engine's durable mark [``ingest_within_mark``] and recomputes
the chained hash from the last buffered event to that mark, which it must equal
[``prefix_verified_before_send``]. Only then is each line buffered, one record per event, so a
restart or a trim resumes from verified state. Bytes past the mark, a partial last line among them,
are never read, but left for a later look; after the engine's exit nothing more can cover them
[``final_mark_equals_source``].

A source is verified in **steps** of at most `VERIFY_STEP` bytes, so that the link and the other runs
have their turn between two of them. One mark and one open file serve all the steps, and what they find
is what one read finds. After more than one step, what may have changed meanwhile is asked again before
any line is accepted: which file is at the path, how long it is and the last buffered line.

A ``pending`` record whose engine the launcher reads ``live`` is first written ``live``, durably, and
`Ingestor` tells `live` of it before it buffers anything of that engine: the link's `live` frame goes
before its events. A write that failed, even one that left the record reading ``live``, is made again
first, and nothing of that engine is buffered until it succeeds. An engine first seen ``exited`` leaves
its record ``pending``.

A launcher state that only a manifest can tell the controller of has no frame of its own:
``ambiguous`` or ``unreadable``, or, beside a ``live`` record, one that says the engine never started.
`Ingestor` then asks for a new `hello` (`unproven`), which carries it, at each look until one is due,
and never again for that assignment.

A look gives the runs **turns**, first in first out: at its turn a run reads one step of its source or
buffers at most `INGEST_TURN` events, and what was buffered or completed is sent before the next turn,
without waiting for the end of the look. The verification begins at the run's first turn, and the
verified lines that are not buffered yet are held until they are (`_Pass`). Between two turns anything may happen, so a later turn asks again for the
record, for a lost history, and whether the last buffered event is still the one that the next line
follows: if not, what is held is dropped and the run verified anew. A tuple is built only once the last
verified event is the last durably buffered one. A run that is accepted, that the launcher takes a start
of or that a command is answered for while the look goes on, in a turn or while what a turn gave is sent,
waits for the runs that already wait and goes before the one whose turn is the latest: from then on no run
has two turns before it has one. While another run's history keeps the look going for longer than `INGEST_PAUSE`, the runs that a later
look would see again are asked again in this one, each as at a first turn. They do not keep the look
going: it ends with the last of the other runs, and the next one follows at once if one of them still
waited for a turn.

`Ingestor.run` looks again every `INGEST_PAUSE` seconds for as long as an engine is starting or live,
the launcher cannot tell what became of one, something could not be read or written, a ``pending`` record that never started lacks a condition of
its tuple, or a `hello` is still due, and otherwise sleeps until it is woken: by a launcher that took
a start, a command answered, a welcomed link, an assignment or command applied, or a record that owes
its completion again. No acknowledgement wakes it. An exited engine's source is read once.

Once a run's history is buffered `Ingestor` asks for the completion tuple (``ralphd.dist.worker.completion``), of an
exited engine and of an assignment the launcher never started, and writes it into the record before
`buffered` is told, so a link sends no tuple its record does not hold. A write that failed, even one
that left the record reading as complete, is made again first.

A history that is **unavailable** is never taken short: nothing more of it is buffered, and the
report, one of `CASES`, goes to the evidence log and from there to the controller, on the live link
at once and in every `hello` until it is acknowledged. The controller holds the run
``history_unavailable``. An assignment has one such report: a look, a link or a new process that finds the
loss again logs no other (`WorkerRecords.log_lost_history`).

A link that finds a history unavailable while it sends logs that within `history_lost`: from the moment it
finds it, no event more of that assignment is buffered and no tuple is built on it, by a look that is under
way either and whether or not the report is acknowledged before the next one.

`read_event` reads one buffered event back to send it (``ralphd.dist.worker.session``).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import sys
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Generator, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from ralphd.dist.protocol import codec, engine_records, frames, launcher_wire, seam
from ralphd.dist.protocol.clock import Clock, Timer
from ralphd.dist.protocol.durable import REAL, Filesystem, UnreadableRecord, read_record
from ralphd.dist.protocol.manifest import COMPLETE_STATES, HISTORY_KIND
from ralphd.dist.worker import completion
from ralphd.dist.worker.launcher_client import LauncherMismatch
from ralphd.dist.worker.records import RecordConflict, ScanFailed, WorkerRecords

# the seconds between two looks at the sources, while one may have more to give
INGEST_PAUSE = 1
# the most events of one run that a look buffers at one turn
INGEST_TURN = 32
# the most bytes of one source that a look reads before the link and the other runs get their turn
VERIFY_STEP = 64 * 1024
# why a history is unavailable
CASES: tuple[str, ...] = (
    "source_missing",
    "source_replaced",
    "shorter_than_offset",
    "shorter_than_mark",
    "hash_differs",
    "unreadable",
    "longer_after_exit",
    "mark_missing",
    "mark_other_source",
    "final_mark_differs",
)

# `query(run, assignment)`: the launcher's reply to that request (``launcher_wire``)
Query = Callable[[str, str], Awaitable[Mapping[str, Any]]]
# `report(entry)`: send one logged evidence entry on the live link, if there is one
Report = Callable[[Mapping[str, Any]], Awaitable[None]]
# the launcher states that prove nothing of an assignment (P.8 row 1)
UNPROVEN: tuple[str, ...] = ("ambiguous", "unreadable")
# what costs one run its turn and no other
_FAILURES = (OSError, UnreadableRecord, ScanFailed, RecordConflict)


class HistoryUnavailable(Exception):
    """The source cannot give the events that follow the verified ones; `case` is one of `CASES`."""

    def __init__(self, case: str) -> None:
        super().__init__(case)
        self.case = case


def read_history(
    run_dir: str,
    run: str,
    epoch: int,
    *,
    last: Mapping[str, Any] | None,
    identity: tuple[str, str] | None = None,
    exited: bool = False,
    final: Any = None,
    fs: Filesystem = REAL,
    step: int | None = None,
) -> tuple[Any, tuple[str, str] | None]:
    """The buffer records of the events verified after `last`, the last buffered one, and the
    source's identity (device and inode).

    `identity` is the source's as first read; `last` says it too. `exited` says the
    engine was seen to have exited before this read, and `final` is then its exit record's final
    mark, when it has one. `HistoryUnavailable` otherwise.

    With `step`, no more than that many bytes of the source are read before this returns. Where there
    is more to read, it returns ``(verification, None)``: a generator that reads as much at each
    ``next``, returns the pair above and is to be closed by a caller that gives it up.
    """
    verification = _verification(
        run_dir, run, epoch, last=last, identity=identity, exited=exited, final=final, fs=fs, step=step
    )
    try:
        next(verification)
    except StopIteration as verified:
        return verified.value
    return verification, None


def _verification(
    run_dir: str,
    run: str,
    epoch: int,
    *,
    last: Mapping[str, Any] | None,
    identity: tuple[str, str] | None,
    exited: bool,
    final: Any,
    fs: Filesystem,
    step: int | None,
) -> Generator[None, None, tuple[list[dict[str, Any]], tuple[str, str]]]:
    """`read_history`, yielding wherever others are to have their turn."""
    if last is not None:
        identity = (last["device"], last["inode"])
        start, offset, count, chain = last["start"], last["end"], last["seq"], last["chain"]
    else:
        start, offset, count, chain = 0, 0, 0, engine_records.EMPTY_CHAIN
    # the mark first: the source only grows, so it holds at least what the mark read before says
    mark, mark_case = None, "mark_missing"
    try:
        mark = read_record(engine_records.mark_path(run_dir, epoch), engine_records.MARK_FIELDS, fs)
    except UnreadableRecord:
        mark_case = "unreadable"
    path = engine_records.source_path(run_dir, epoch)
    fd, status = _open_source(path, fs)
    try:
        found = (str(status.st_dev), str(status.st_ino))
        if identity is not None and found != identity:
            raise HistoryUnavailable("source_replaced")
        if mark is None:
            # a missing mark says nothing of how far the source is durable: never that it is 0 bytes
            if mark_case != "mark_missing" or seam.enabled("mark_required"):
                raise HistoryUnavailable(mark_case)
            empty = {"length": 0, "count": 0, "chain": engine_records.EMPTY_CHAIN}
            mark = {"device": found[0], "inode": found[1], **empty}
        if (mark["device"], mark["inode"]) != found:
            raise HistoryUnavailable("mark_other_source")
        _check_length(status.st_size, offset, mark["length"], exited)
        stop = mark["length"] if seam.enabled("ingest_within_mark") else status.st_size

        buffered = hashlib.sha256()  # of the last buffered line, as this pass reads it
        reached = (count, chain) if offset == mark["length"] else None
        records: list[dict[str, Any]] = []
        end = offset
        partial = bytearray()  # of a line that no step has read to its end
        position, stepped = start, False
        while position < stop:
            piece = _read_source(fd, position, stop if step is None else min(stop, position + step), fs)
            if not piece:
                break
            if position < offset:
                buffered.update(piece[: offset - position])
            # the last piece has no newline: a partial line, left until it is complete
            *ends, rest = piece[max(0, offset - position) :].split(b"\n")
            for ended in ends:
                line = bytes(partial) + ended + b"\n"
                partial.clear()
                count += 1
                chain = engine_records.chain_hash(chain, line)
                records.append(
                    {
                        "run": run,
                        "epoch": epoch,
                        "seq": count,
                        "device": found[0],
                        "inode": found[1],
                        "start": end,
                        "end": end + len(line),
                        "sha256": hashlib.sha256(line).hexdigest(),
                        "chain": chain,
                    }
                )
                end += len(line)
                if end == mark["length"]:
                    reached = (count, chain)
            partial += rest
            position += len(piece)
            if step is not None and position < stop:
                stepped = True
                yield
        if stepped:
            yield  # the last step may have read its whole share, and one line is read again below
            # An open file hides that another took its place, and what was read of it may have changed
            # since. Nothing is awaited from here until the caller has the records.
            other, now = _open_source(path, fs)
            os.close(other)
            if (str(now.st_dev), str(now.st_ino)) != found:
                raise HistoryUnavailable("source_replaced")
            _check_length(now.st_size, offset, mark["length"], exited)
        if last is not None and buffered.hexdigest() != last["sha256"]:
            raise HistoryUnavailable("hash_differs")
        if reached != (mark["count"], mark["chain"]) and seam.enabled("prefix_verified_before_send"):
            raise HistoryUnavailable("hash_differs")
        # Only a line that the steps found whole is read again: it lies before `stop`, so this reads
        # nothing past the mark, and what the steps found wrong is reported without another read.
        if stepped and last is not None:
            if hashlib.sha256(_read_source(fd, start, offset, fs)).hexdigest() != last["sha256"]:
                raise HistoryUnavailable("hash_differs")
    finally:
        os.close(fd)
    if exited and final is not None:
        verified = {"device": found[0], "inode": found[1], "length": end, "count": count, "chain": chain}
        # `final` is what the launcher said, judged as its bytes: never compared as a value
        if codec.canonical_dumps(final) != codec.canonical_dumps(verified):
            raise HistoryUnavailable("final_mark_differs")
    return records, found


def _open_source(path: str, fs: Filesystem) -> tuple[int, os.stat_result]:
    """The source at `path`, open for reading, and its status."""
    try:
        return fs.open_read(path)
    except FileNotFoundError:
        raise HistoryUnavailable("source_missing") from None
    except (OSError, UnreadableRecord):
        raise HistoryUnavailable("unreadable") from None


def _read_source(fd: int, start: int, stop: int, fs: Filesystem) -> bytes:
    try:
        return fs.read_range(fd, start, stop)
    except OSError:
        raise HistoryUnavailable("unreadable") from None


def _check_length(size: int, offset: int, marked: int, exited: bool) -> None:
    """Whether a source of `size` bytes holds what is buffered, up to `offset`, and what its mark covers."""
    if size < offset:
        raise HistoryUnavailable("shorter_than_offset")
    if size < marked:
        raise HistoryUnavailable("shorter_than_mark")
    # a partial last line, or a whole one no mark says is durable
    if exited and size > marked and seam.enabled("final_mark_equals_source"):
        raise HistoryUnavailable("longer_after_exit")


def read_event(run_dir: str, event: Mapping[str, Any], fs: Filesystem = REAL) -> Any:
    """The content of one buffered event, read back from its source at the offsets its record keeps.

    `HistoryUnavailable` when the source no longer gives that line.
    """
    fd, status = _open_source(engine_records.source_path(run_dir, event["epoch"]), fs)
    try:
        if (str(status.st_dev), str(status.st_ino)) != (event["device"], event["inode"]):
            raise HistoryUnavailable("source_replaced")
        if status.st_size < event["end"]:
            raise HistoryUnavailable("shorter_than_offset")
        line = _read_source(fd, event["start"], event["end"], fs)
    finally:
        os.close(fd)
    if hashlib.sha256(line).hexdigest() != event["sha256"]:
        raise HistoryUnavailable("hash_differs")
    try:
        return codec.decode(line)
    except codec.CodecError:
        raise HistoryUnavailable("unreadable") from None


@dataclass
class _Pass:
    """A run between two of its turns in a look: what goes on reading its source, or the verified
    events that are not buffered yet."""

    record: Mapping[str, Any]  # as read at its latest turn
    reply: Mapping[str, Any]  # the launcher's, of its first
    events: deque[dict[str, Any]]
    last: Mapping[str, Any] | None  # the buffered event that the next of them follows
    verifying: Generator[None, None, tuple[list[dict[str, Any]], tuple[str, str]]] | None = None

    def close(self) -> None:
        """Give up a source that is not verified yet."""
        if self.verifying is not None:
            self.verifying.close()


# what a turn leaves of its run: whether a later look has to see it again, or, for its next turn, its
# pass, or its record where it is to be asked about and verified anew
_Rest = bool | _Pass | Mapping[str, Any]


class Ingestor:
    def __init__(
        self,
        *,
        store: WorkerRecords,
        query: Query,
        report: Report,
        run_root: str | os.PathLike[str],
        clock: Clock,
        buffered: Callable[[], Awaitable[None]] | None = None,
        live: Callable[[Mapping[str, Any]], Awaitable[None]] | None = None,
        unproven: Callable[[str], bool] | None = None,
        fs: Filesystem = REAL,
    ) -> None:
        """`fs` reads the engines' files. `buffered` is told after each look, and after each turn that
        gave something before another turn follows, for the link to send what there now is. `live` is told of each record once it is written ``live``. `unproven` is
        asked for a new `hello` on behalf of an assignment, and is false while it cannot give one."""
        self.store = store
        self.query = query
        self.report = report
        self.buffered = buffered
        self.live = live
        self.unproven = unproven
        self._told: set[str] = set()  # assignments a new `hello` was given for
        self._due: set[str] = set()  # and those it is still to be given for
        self.run_root = os.fspath(run_root)
        self.clock = clock
        self.fs = fs
        self._done: set[str] = set()  # assignments with nothing more to take: ended, or reported lost
        self._losing: set[str] = set()  # those a link has found lost and is still logging
        self._wake = asyncio.Event()
        self._joining: dict[str, None] = {}  # assignments a look under way is to ask about (again)
        self._accepted = 0  # how far the records' accepted assignments are taken in
        self._news = False  # whether the latest turns left something to send
        self._reports_due = False  # and the look has a lost history to send first

    def wake(self, assignment: str | None = None) -> None:
        """Look again now. `assignment` names one that a look under way takes into its turns."""
        if assignment is not None:
            self._joining[assignment] = None
        self._wake.set()

    @contextlib.contextmanager
    def history_lost(self, assignment: str) -> Iterator[None]:
        """Around a link's logging that the history of `assignment` is unavailable: nothing more of it is
        taken meanwhile, nor once that is logged. A look that this held up is followed by another, for
        one that could not be logged; the link then finds it again."""
        self._losing.add(assignment)
        try:
            yield
            self._done.add(assignment)
        finally:
            self._losing.discard(assignment)

    def _lost(self, assignment: str) -> bool:
        """Whether nothing more of `assignment` is taken now. A link may find its history lost at any await."""
        return assignment in self._done or assignment in self._losing

    async def run(self) -> None:
        """Ingest at once, at each `wake` and, while `ingest` asks for it, after every
        `INGEST_PAUSE` seconds, until cancelled."""
        while True:
            self._wake.clear()
            timer = self.clock.call_later(INGEST_PAUSE, self._wake.set) if await self.ingest() else None
            try:
                await self._wake.wait()
            finally:
                if timer is not None:
                    timer.cancel()

    async def ingest(self) -> bool:
        """One look at every record that owes something, the runs taking turns, then every
        unacknowledged report handed to `report`. Whether to look again without being woken: what cannot
        be read or written now is tried again, and a starting or live engine may have more."""
        try:
            self._accepted = self.store.accepted_since(self._accepted)[0]
            self._joining.clear()  # what was named until now, the records show
            records = self.store.owing()
            self._done.update(entry["body"]["assignment"] for entry in self._reports())
        except (OSError, ScanFailed, UnreadableRecord) as exc:
            print(f"worker: nothing is ingested: {exc}", file=sys.stderr, flush=True)
            return True
        self._news, self._reports_due = False, True
        again = await self._take_turns({record["assignment"]: record for record in records})
        if not await self._send_reports():
            return True
        if self.buffered is not None:
            await self.buffered()
        for assignment in sorted(self._due):
            if self.unproven(assignment):
                self._due.remove(assignment)
                self._told.add(assignment)
        return again or bool(self._due)

    async def _take_turns(self, records: dict[str, Mapping[str, Any]]) -> bool:
        """Give each run of `records` its turn, first in first out, until none of them is left, nor any
        that was named meanwhile; whether to look again. A run that is named, by the time the next turn
        is given, goes before the one whose turn was the latest: from then on no run has two turns
        before it has one.

        While they keep the look going for longer than `INGEST_PAUSE`, the runs that have to be seen
        again are asked again, behind those that wait. These keep no look going: what is left of them
        at the end goes to a next look, made at once, in which every run has its turn again."""
        turns: OrderedDict[str, _Pass | Mapping[str, Any]] = OrderedDict(records)
        first = set(records)  # those of `turns` that the look goes on for, not the ones asked again
        again = False
        later: dict[str, None] = {}  # those a later look has to see again; none of them is in `turns`
        elapsed = asyncio.Event()
        pause: Timer | None = None

        def join(ended: str) -> None:
            """Queue the runs that became ready until now, before `ended`, whose turn was the latest."""
            nonlocal again, later, pause
            named = self._named()
            repeated: dict[str, None] = {}
            if elapsed.is_set() and first:
                repeated, later = later, {}
                elapsed.clear()
                pause = None
            if pause is None and first:
                pause = self.clock.call_later(INGEST_PAUSE, elapsed.set)
            for name in {**named, **repeated}:
                queued = turns.get(name)
                if isinstance(queued, _Pass):
                    self._joining[name] = None  # asked about once its pass is over
                    continue
                if queued is None:
                    try:
                        record = self.store.assignment(name)
                    except _FAILURES as exc:
                        self._not_ingested(name, exc)
                        again = True
                        continue
                    if record is None or not (self._owed(record) or self._open(record)):
                        continue
                    turns[name] = record
                    later.pop(name, None)
                if name in named:
                    first.add(name)
            if ended in turns:
                turns.move_to_end(ended)

        try:
            while first:
                assignment, item = turns.popitem(last=False)
                rest: _Rest = False
                try:
                    rest = await self._turn(item)
                except _FAILURES as exc:
                    self._not_ingested(assignment, exc)
                    again = True
                finally:
                    if isinstance(item, _Pass) and rest is not item:
                        item.close()
                if rest is True or rest is False:
                    first.discard(assignment)
                    if rest:
                        again, later[assignment] = True, None
                else:
                    turns[assignment] = rest
                join(assignment)
                # what was buffered is not held back until the look ends, and the link gets its turn, also
                # between two steps of a verification
                if first and (self._news or (isinstance(rest, _Pass) and rest.verifying is not None)):
                    if self._news:
                        await self._publish_turn()
                    await asyncio.sleep(0)
                    join(assignment)  # and what came meanwhile goes before a second turn, too
        finally:
            if pause is not None:
                pause.cancel()
            for item in turns.values():
                if isinstance(item, _Pass):
                    item.close()
        if turns:  # no pause before the turn that these were already to have
            again = True
            self._wake.set()
        return again

    @staticmethod
    def _not_ingested(assignment: str, exc: Exception) -> None:
        print(f"worker: {assignment} is not ingested: {exc}", file=sys.stderr, flush=True)

    def _named(self) -> dict[str, None]:
        """The assignments accepted or woken by name since the look began or last asked this."""
        self._accepted, accepted = self.store.accepted_since(self._accepted)
        woken, self._joining = self._joining, {}
        return {**dict.fromkeys(accepted), **woken}

    def _owed(self, record: Mapping[str, Any]) -> bool:
        """Whether the completion tuple in `record` is still to be made durable."""
        return record["state"] in COMPLETE_STATES and self.store.completion_owed(record["assignment"])

    def _open(self, record: Mapping[str, Any]) -> bool:
        """Whether the engine of `record` may still give something."""
        return record["state"] in ("pending", "live") and record["assignment"] not in self._done

    async def _turn(self, item: _Pass | Mapping[str, Any]) -> _Rest:
        """One run's turn: of a pass, its next step or events; of a record, what is owed to it."""
        if isinstance(item, _Pass):
            return await self._go_on(item)
        if self._owed(item):
            await self._write_completion(item, item["state"], item["completion"], item["reason"])
            return False
        return await self._take(item) if self._open(item) else False

    async def _publish_turn(self) -> None:
        """Have what the turns gave sent, a lost history before anything more."""
        self._news = False
        if self._reports_due and not await self._send_reports():
            return
        if self.buffered is not None:
            await self.buffered()

    async def _send_reports(self) -> bool:
        """Every unacknowledged report handed to `report`, durably logged; false where one cannot be."""
        self._reports_due = False
        try:
            if self.store.evidence_owed():
                await self.store.settle_evidence()
            for entry in self.store.evidence(HISTORY_KIND, settled=True):
                # asked for each: the one before was awaited
                if not self.store.evidence_acknowledged(HISTORY_KIND, entry["body"]):
                    await self.report(entry)
        except (OSError, ScanFailed, UnreadableRecord) as exc:
            print(f"worker: no evidence is sent: {exc}", file=sys.stderr, flush=True)
            self._reports_due = True
            return False
        return True

    def _reports(self) -> list[dict[str, Any]]:
        return self.store.evidence(HISTORY_KIND)

    async def _take(self, record: Mapping[str, Any]) -> _Rest:
        """A run's first turn: read the launcher and verify what the source newly gives, or its first
        step, and buffer the first of it once all is verified."""
        run, assignment, epoch = record["run"], record["assignment"], record["epoch"]
        try:
            reply = launcher_wire.decode_query_reply(await self.query(run, assignment))
        except (EOFError, codec.CodecError, LauncherMismatch) as exc:
            print(f"worker: the launcher's state of {assignment} cannot be read: {exc}", file=sys.stderr, flush=True)
            return True
        if self._lost(assignment):
            return assignment not in self._done
        if reply["state"] not in ("live", "exited") and self.store.live_owed(assignment):
            # the move is not made again below, so what follows rests on the record's own state
            record = self.store.durable_assignment(assignment) or record
        self._tell(record, reply["state"])
        if reply["state"] in frames.NEVER_STARTED_OUTCOME:
            # a tuple that lacks a condition is still owed: the next look asks again
            return not await self._complete(record, reply) and record["state"] == "pending"
        if reply["state"] not in ("live", "exited"):
            # what the launcher cannot tell now may be told at a later look, at no other bidding
            return reply["state"] == "starting" or reply["state"] in UNPROVEN
        if self.store.live_owed(assignment) or (reply["state"] == "live" and record["state"] == "pending"):
            # no await between the write and `live`: a write that waited for a scan's turn then
            # finds the session of that scan's link
            written = record = await self.store.mark_live(assignment)
            if self.live is not None:
                await self.live(written)
        last = self.store.last_buffered(run, epoch)
        try:
            events, identity = read_history(
                os.path.join(self.run_root, run),
                run,
                epoch,
                last=last,
                identity=self.store.source(run, epoch),
                exited=reply["state"] == "exited",
                final=reply["mark"],
                fs=self.fs,
                step=VERIFY_STEP,
            )
        except HistoryUnavailable as lost:
            return await self._lose(record, lost.case)
        if identity is None:  # there is more to read, and `events` goes on with it
            return _Pass(record, reply, deque(), last, events)
        held = _Pass(record, reply, deque(events), last)
        del events  # held only until they are buffered
        return await self._accept(held, identity)

    async def _verify(self, held: _Pass) -> _Rest:
        """The next step of a verification, and after the last one the first of its events."""
        try:
            next(held.verifying)
        except StopIteration as verified:
            events, identity = verified.value
        except HistoryUnavailable as lost:
            return await self._lose(held.record, lost.case)
        else:
            return held
        held.verifying = None
        held.events.extend(events)
        del events
        return await self._accept(held, identity)

    async def _accept(self, held: _Pass, identity: tuple[str, str]) -> _Rest:
        """Take the source of `held`, verified now, and buffer the first of its events."""
        await self.store.record_source(held.record["run"], held.record["epoch"], *identity)
        return await self._buffer(held)

    async def _lose(self, record: Mapping[str, Any], case: str) -> _Rest:
        """Log that the history of `record` is unavailable."""
        assignment = record["assignment"]
        body = {"run": record["run"], "epoch": record["epoch"], "assignment": assignment, "case": case}
        await self.store.log_lost_history(body)
        self._done.add(assignment)
        self._news = self._reports_due = True
        return False

    async def _go_on(self, held: _Pass) -> _Rest:
        """A run's later turn. All may have happened since the one before."""
        assignment = held.record["assignment"]
        if self._lost(assignment):
            return assignment not in self._done
        record = self.store.assignment(assignment)
        if record is None or record["state"] not in ("pending", "live"):
            return True
        if self.store.last_buffered(record["run"], record["epoch"]) != held.last:
            return record  # what is held does not follow the buffer any more
        held.record = record
        return await (self._buffer(held) if held.verifying is None else self._verify(held))

    async def _buffer(self, held: _Pass) -> _Rest:
        """Buffer up to `INGEST_TURN` of the events of `held`; after the last of them, its tuple."""
        record, events = held.record, held.events
        run, assignment, epoch = record["run"], record["assignment"], record["epoch"]
        for _ in range(min(INGEST_TURN, len(events))):
            if not await self.store.buffer_event(events[0], unless=lambda: self._lost(assignment)):
                return assignment not in self._done
            held.last = dict(events.popleft())
            self._news = True
        if events:
            return held
        if self._lost(assignment):  # no tuple is built on a lost history
            return assignment not in self._done
        if self.store.last_buffered(run, epoch) != held.last:
            return record  # the verified history is not what is durably buffered: `final` is not known
        await self._complete(record, held.reply)
        if held.reply["state"] == "live":
            return True
        self._done.add(assignment)
        return False

    def _tell(self, record: Mapping[str, Any], state: str) -> None:
        """Note that a new `hello` is due when the controller can learn of `state` from a manifest
        alone."""
        assignment = record["assignment"]
        lost = record["state"] == "live" and (state == "none" or state in frames.NEVER_STARTED_OUTCOME)
        asked = assignment in self._told or assignment in self._due
        if self.unproven is None or asked or not (state in UNPROVEN or lost):
            return
        self._due.add(assignment)
        print(f"worker: a new hello is due: the launcher reads {assignment} {state}", file=sys.stderr, flush=True)

    async def _complete(self, record: Mapping[str, Any], reply: Mapping[str, Any]) -> bool:
        """Write the completion tuple of `record` into it, when `reply` and what was ingested give
        one; whether they did."""
        run, epoch = record["run"], record["epoch"]
        built = completion.construct(
            record,
            reply,
            run_dir=os.path.join(self.run_root, run),
            last=self.store.last_buffered(run, epoch),
            source=self.store.source(run, epoch),
        )
        if built is not None:
            await self._write_completion(record, *built, reply["reason"])
            self._news = True
        return built is not None

    async def _write_completion(
        self, record: Mapping[str, Any], state: str, held: Mapping[str, Any], reason: str | None
    ) -> None:
        if state == "finished":
            await self.store.finish(record["assignment"], held)
        else:
            await self.store.never_start(record["assignment"], held, reason)
