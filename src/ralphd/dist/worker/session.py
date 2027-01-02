"""One link from the controller, at the worker's end (PRD P.2 line 2, P.4, P.11).

A frame of another dial than the link's own, or of another link than the one welcomed, is a
superseded link's: it is dropped unread, a `welcome` among them, and so is every frame handed to a session
that is closed. That is asked before anything else of the frame is looked at (P.4.1).

The first frame is the `welcome`: the worker writes its catalogue id and generation durably before it
applies or answers anything [``welcome_binding``], and one bound to another catalogue ends the link
[``welcome_catalogue_check``]. The welcome's committed positions move the watermarks, and the events
buffered past them are sent.

The controller's numbered frames are applied in number order (``ralphd.dist.protocol.ordering``) and
each is acknowledged by a link ack. An `assignment` or `resend` is handled in this order: the
``pending`` record, durable; ``accepted``; launch authority, and with it the launcher's start
(``ralphd.dist.worker.launch``).

One of a resumed assignment (an epoch past the first) that is ``pending`` or not yet recorded, and of
which the launcher holds nothing, is checked before any of that, on its first delivery and on every
resend [``worker_refuses_live_predecessor``]: the record of the epoch before is ``finished`` or
``never_started``, the launcher reads that one ended and the run's lock is free. If not, nothing is
written, accepted or granted, and authority this process held for it is gone; the refusal is logged as
evidence of kind ``stale_epoch_live``, which holds the run. The launcher is asked for the assignment
itself first: one it already has is not checked, nothing is asked about its predecessor, and it is
granted nothing. A launcher that cannot be read ends the link.

A `command` or `lookup` goes to the process's
``ralphd.dist.worker.commands``: what it can answer at once is sent as a `result` before the frame's
link ack, and an execution's answer is sent by `Session.result` when it comes. Each `result` frame is
logged (stderr) as it is sent and again at its link ack. An `evidence_ack`
marks the logged entry it names acknowledged, durably, before its link ack: no later `hello` or frame
carries that entry, and a refusal it recorded is not logged again.

Runs take turns at sending: each run and epoch with a buffered event still to send gets one `events`
frame, then the one of those whose last frame on this link is the oldest, one that had none first. Which
that is is kept in memory and no record is read to choose it: all assignment records are read once on a
link, by the first `publish` after its welcome, and what is buffered or completed later is noted by the
records (`WorkerRecords.changed_since`). The record of the run and epoch that is chosen is read at each of
its turns, for what its frame says of the assignment. A turn that fails at a file of the worker's own leaves its run
for the next `publish`: the other runs go on, and that `publish` sends no `finished` frame.

`publish` also sends a `finished` frame, once per link, for each record that holds a completion tuple.
It waits neither for an event ack nor for room in the window. Reports take turns with the runs: between
two of them, each run with an event to send and room in the window gets one frame. That is asked before
the launcher is and again once it has answered, for an ack may have made room meanwhile: the answer then
waits for those turns. A query without a usable answer is a report's turn too. A run's own report goes
after its events while they can get a frame, and before the rest of them once the window is full. The
frame carries the tuple as recorded, and beside it the launcher's state, outcome, evidence and mark as
read for that frame. A record written while there was no link has its frame sent after the next `welcome`.
While an event buffer, assignment record or evidence entry that was found unreadable has not been read
well again, or an event buffer in which a step failed has not been recovered, no `finished` frame is sent,
of any run: none is numbered, and one already numbered is not sent again, at an interval or for a `nack`,
until then. A record whose write has not succeeded is not reported.

A report's query is made apart from whoever publishes, in a task of its own, one at a time: no publisher,
so neither the link's handler nor the ingestor, waits for its answer, and events and acks go on while it
is open. An open one is not made again. What answers it publishes, and the report goes then. One without a
usable answer is due again at the next retransmit interval and at nothing else. `let_go`, which the link
calls as soon as its connection has ended, and `close` cancel the open one, which lets go of the launcher's
client.

`Session.live` sends the `live` frame of a record written ``live``, ahead of its assignment's events:
at once on a welcomed link, and otherwise after the welcome, for the record was written after the
link's `hello` was sent. A later link sends none again: its `hello` carries the state.

From the welcome on it sends a `heartbeat` each heartbeat interval, which the controller's own need no
answer to: the link's deadline (``ralphd.dist.worker.link``) is what listens.

The worker numbers what it sends from 1 and keeps each numbered frame until the controller's link ack,
sending it again, byte for byte the same, each retransmit interval, but for a `finished` frame that is held
back as above. `publish` sends the buffered
events, read forward from each buffer, one to a frame, at most `EVENT_WINDOW` of them unacknowledged at a time. An event stays
buffered until an event ack covers it, which alone moves the watermark. One whose frame was applied
and is not yet covered is asked after with a position query each interval [``event_ack_recovery``];
one whose frame was refused is not asked after and is sent again only on a later link.

A position, of an event ack or a welcome, for a run and epoch the worker has no record of, or past the
last event it buffered for them, is refused [``ack_range_check``]: nothing moves and nothing is
trimmed. The refusal is logged as evidence and sent behind the frames already queued
[``ack_refusal_reported``], and the link goes on.

A frame that does not decode, comes before the welcome, is not for this installation or cannot be
recorded is `Unacceptable`: it changes no record and ends the link. So does a number that arrives
again with other bytes.
"""

from __future__ import annotations

import asyncio
import contextlib
import heapq
import sys
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any

from ralphd.dist.protocol import codec, equality, frames, launcher_wire, manifest, seam, transport
from ralphd.dist.protocol.clock import Clock, Timer
from ralphd.dist.protocol.durable import UnreadableRecord
from ralphd.dist.protocol.ordering import Inbound, LinkOrderBroken
from ralphd.dist.worker.commands import Commands
from ralphd.dist.worker.ingest import HistoryUnavailable
from ralphd.dist.worker.launch import Launches
from ralphd.dist.worker.launcher_client import LauncherMismatch
from ralphd.dist.worker.records import Place, RecordConflict, ScanFailed, WorkerRecords, superseded

# W: the most event frames a link carries unacknowledged
EVENT_WINDOW = 32
# the launcher states under which an assignment's engine is over for good
_ENDED: tuple[str, ...] = ("exited", "cancelled", "refused")

# `read_event(record)`: the content of one buffered event, or `HistoryUnavailable`
ReadEvent = Callable[[Mapping[str, Any]], Any]
# `read_launcher(run, assignment)`: the launcher's reply to that `query` (``launcher_wire``)
ReadLauncher = Callable[[str, str], Awaitable[Any]]


class Unacceptable(Exception):
    """A frame the worker does not act on; the link it came over ends."""


@dataclass(frozen=True)
class _Unacked:
    text: str
    event: tuple[str, int, int] | None  # run, epoch and seq of an `events` frame
    command: str | None = None  # the command id of a `result` frame
    outcome: bool = False  # a `finished` frame


class Session:
    def __init__(
        self,
        *,
        store: WorkerRecords,
        launches: Launches,
        send: Callable[[str], Awaitable[None]],
        node: str,
        identity: str,
        clock: Clock,
        retransmit_interval: float,
        read_event: ReadEvent | None = None,
        handled: Callable[[], None] = lambda: None,
        history_lost: Callable[[str], AbstractContextManager[None]] = contextlib.nullcontext,
        window: int = EVENT_WINDOW,
        heartbeat_interval: float | None = None,
        read_launcher: ReadLauncher | None = None,
        attempt: int | None = None,
        commands: Commands | None = None,
    ) -> None:
        """One link's, `send` writing to it; `node` and `identity` are this installation's. Without
        `read_event` no event is sent, and without `read_launcher` no `finished` frame. `handled` is
        told of what may give a look of the ingestor work: a welcome, an assignment made durable, a
        command answered at once, and once what held a report back reads well again; never of an
        acknowledgement. An assignment whose history is found unavailable while its events are sent is
        logged so within `history_lost`, which is told of it before that waits for anything. Without
        `heartbeat_interval` no heartbeat is sent.
        `attempt` is the number of the dial whose `hello` went over this link, which every frame of it
        names; without it the first `welcome` is taken for the link's. Without `commands` a `command` or
        `lookup` is acknowledged and not handled."""
        self.store = store
        self.launches = launches
        self.send = send
        self.node = node
        self.identity = identity
        self.clock = clock
        self.retransmit_interval = retransmit_interval
        self.read_event = read_event
        self.read_launcher = read_launcher
        self.attempt = attempt
        self.commands = commands
        self.handled = handled
        self.history_lost = history_lost
        self.window = window
        self.heartbeat_interval = heartbeat_interval
        self._beat: Timer | None = None  # of the next heartbeat
        self._link: tuple[int, int] | None = None  # link id and attempt, of the welcome
        self._catalogue: str | None = None  # the welcome's
        self._number = 0  # of the last numbered frame sent
        self._unacked: dict[int, _Unacked] = {}  # by number
        self._in_window = 0  # how many of them carry an event
        self._inbound = Inbound()
        self._reported: set[int] = set()  # the evidence entries sent on this link
        self._sent: dict[tuple[str, int], int] = {}  # the last seq sent on this link
        self._places: dict[tuple[str, int], Place] = {}  # how far each buffer was read on this link
        # the runs and epochs that may have an event to send, the one whose turn is next first: a heap of
        # (the number of its last `events` frame, the order it was queued in, run and epoch)
        self._turns: list[tuple[int, int, tuple[str, int]]] = []
        self._queued: set[tuple[str, int]] = set()  # those in it
        self._served: dict[tuple[str, int], int] = {}  # the number of the last `events` frame of each
        self._entries = 0  # how many times one was queued
        self._due: dict[str, None] = {}  # finished assignments whose report is still to send
        # where each of those waits: to ask the launcher, with its answer to be sent, for the next interval
        # after a query without one, or for the query that is open. A call of `publish` holds what it has
        # set aside
        self._ready: OrderedDict[str, None] = OrderedDict()
        self._answered: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._failed: dict[str, None] = {}
        self._asking: tuple[str, asyncio.Task[None]] | None = None
        self._reported_at = 0  # the next frame number when the last report's turn ended, 0 before any
        self._mark: int | None = None  # how far the records' changes are taken in; None: nothing read
        self._uncovered: dict[tuple[str, int], int] = {}  # the highest applied seq no event ack covers
        self._lost: set[tuple[str, int]] = set()  # histories that can no longer be read back
        self._refused: list[Mapping[str, Any]] = []  # logged refusals of positions, not yet sent
        self._running: dict[str, Mapping[str, Any]] = {}  # records whose `live` frame is not yet sent
        self._finished: set[str] = set()  # assignments whose `finished` frame was sent on this link
        self._unread = False  # a `finished` frame waits, to be asked about at the next interval
        self._withheld = False  # something found unreadable held a report back
        self._publishing = asyncio.Lock()
        self._timer: Timer | None = None
        self._again: set[asyncio.Task[None]] = set()
        # whether the connection beneath is gone, which its link knows before it closes the session
        self.over: Callable[[], bool] = lambda: False
        self._closed = False

    async def handle(self, message: str) -> None:
        if self._superseded(message):
            return  # of a connection that is not the current one: dropped unread
        try:
            frame = frames.decode_frame(message, sender=frames.CONTROLLER)
            if frame.type in frames.OPENING_TYPES:
                raise Unacceptable(f"a {frame.type} frame after the opening")
            if frame.type == "welcome":
                await self._welcome(frame)
            elif self._link is None:
                raise Unacceptable(f"a {frame.type} frame before the welcome")
            elif frame.type == "heartbeat":
                return  # that it came is all it says
            elif frame.numbered:
                await self._numbered(frame, message)
            elif frame.type == "link_ack":
                await self._link_acked(frame)
            elif frame.type == "event_ack":
                await self._event_acked(frame)
            elif frame.type == "nack":
                await self._send_again([frame["missing"]])
        except (
            codec.CodecError, frames.FrameRefusal, LinkOrderBroken, RecordConflict, ScanFailed, UnreadableRecord
        ) as exc:
            # an unreadable record is left as it is: the next scan meets it and fails
            raise Unacceptable(str(exc)) from None

    def owes_answer(self) -> bool:
        """Whether a command's answer sent on this link, still up, awaits its link ack."""
        return not self._over() and any(one.command is not None for one in self._unacked.values())

    def close(self) -> None:
        """The link is over: nothing more is sent on it."""
        self._closed = True
        self._arm()
        if self._beat is not None:
            self._beat.cancel()
        for task in self._again:
            task.cancel()
        self.let_go()

    def let_go(self) -> None:
        """Cancel the report query that is open, which lets go of the launcher's client: the link's
        connection has ended, and a handler may be waiting for that client."""
        if self._asking is not None:
            self._asking[1].cancel()

    def _over(self) -> bool:
        """Whether the link is over. Its connection is asked each time: `close` waits for the frame in
        hand, which may itself wait on the launcher."""
        return self._closed or self.over()

    async def report(self, entry: Mapping[str, Any]) -> None:
        """Send one logged evidence entry on this link, once; nothing before the welcome."""
        if self._link is None or entry["id"] in self._reported:
            return
        self._reported.add(entry["id"])
        await self._send_numbered("evidence", **{name: entry[name] for name in ("id", "kind", "body")})

    async def live(self, record: Mapping[str, Any]) -> None:
        """Say on this link that the engine of `record`'s assignment runs; before the welcome, after
        it."""
        self._running[record["assignment"]] = record
        await self._announce()

    async def _announce(self) -> None:
        while self._link is not None and self._running:
            record = self._running.pop(next(iter(self._running)))
            await self._send_numbered("live", **{name: record[name] for name in ("run", "epoch", "assignment")})

    async def result(self, command: str, binding: Mapping[str, Any], reply: Mapping[str, Any]) -> None:
        """Send one command's answer on this link; nothing before the welcome."""
        if self._link is None:
            return
        await self._send_numbered(
            "result",
            answers=command,
            command=command,
            **{name: binding[name] for name in ("run", "epoch", "assignment")},
            **reply,
        )

    async def publish(self) -> None:
        """Send the `live` frames still to send, then the buffered events that were not sent on this
        link and that no event ack covers, the runs taking turns as far as the window allows, and each
        `finished` frame that was not sent on this link. Reports take turns with the runs: before the
        next one, each run that can take a turn has had one, and a run's own report goes after its
        events as far as the window takes them. The launcher is asked for a report and not waited for:
        what answers it publishes again. Nothing before the welcome, and nothing once the link is over."""
        if self._link is None or self._over():
            return
        async with self._publishing:
            await self._announce()
            self._unread = False
            failed: list[tuple[str, int]] = []  # whose turn failed: not asked again by this call
            later: list[str] = []  # reports that cannot go in this call
            # of the reports, the ones whose run has events to send first, each with its answer if it has one
            behind: dict[str, dict[str, Any] | None] = {}
            held = False  # no report goes in this call
            ahead: str | None = None  # the one that need not wait for runs that had no turn before any report
            try:
                while not self._over():  # the link may have ended while a send was awaited
                    self._take_in()
                    # an outcome waits for the run that a turn failed at
                    first = None if failed or held else self._next_report()
                    since = self._reported_at if first == ahead else max(self._reported_at, 1)
                    if first is not None and not self._turn_owed(since):
                        self._ready.pop(first, None)
                        answer = self._answered.get(first)  # which the step takes
                        waits = await self._report_finished(first)
                        if waits == "behind":
                            behind[first] = answer
                        elif waits is not None:
                            later.append(first)
                            held = waits == "held"
                        elif first in self._answered:  # who is owed a turn is asked again: it was awaited
                            ahead = first
                    elif (key := await self._turn(failed)) is None:
                        if failed or not behind:
                            break
                        self._resume(behind)  # no turn can be taken: they wait no longer
                    elif not (failed or key in self._queued or self._over()):
                        assignment = self.store.assigned(*key)  # all its events went
                        if assignment in behind:
                            self._put_first(assignment, behind.pop(assignment))
                        # behind its last event, unless other runs are owed a turn since the last report
                        waiting = assignment in self._ready or assignment in self._answered
                        if waiting and not self._turn_owed(self._reported_at):
                            self._put_first(assignment, self._answered.get(assignment))
                            ahead = assignment
            except (ScanFailed, UnreadableRecord, OSError) as exc:
                self._not_sent(exc)
            finally:
                self._resume(behind)
                self._ready.update(dict.fromkeys(later))
                for key in failed:
                    self._queue(key)
            self._arm()

    def _next_report(self) -> str | None:
        """The report whose step is next: one with its answer, else one to ask for, while no query is
        open. Also while one is, once a report was withheld: what reads well again is then told."""
        if self._answered:
            return next(iter(self._answered))
        if self._asking is None or self._withheld:
            return next(iter(self._ready), None)
        return None

    def _put_first(self, assignment: str, answer: dict[str, Any] | None) -> None:
        """Make this report the first of those that wait as it does."""
        if answer is None:
            self._ready[assignment] = None
            self._ready.move_to_end(assignment, last=False)
        else:
            self._answered[assignment] = answer
            self._answered.move_to_end(assignment, last=False)

    def _resume(self, behind: dict[str, dict[str, Any] | None]) -> None:
        """Let the reports that waited behind events of their runs go."""
        for assignment, answer in behind.items():
            self._put_first(assignment, answer)
        behind.clear()

    def _not_sent(self, exc: Exception) -> None:
        print(f"worker: events are not sent: {exc}", file=sys.stderr, flush=True)
        self._unread = True  # what reads well again is then sent
        if self.store.found_unreadable(again=False):
            self._withheld = True

    def _take_in(self) -> None:
        """Queue the runs that have an event to send and the reports that are due: the first time from
        every assignment record, and after that from what the records noted since."""
        if self._mark is None:
            mark = self.store.changed_since(0)[0]  # what was noted until now, the records show
            for record in self.store.assignments():
                key = (record["run"], record["epoch"])
                if self._may_have_unsent(key):
                    self._queue(key)
                if record["state"] in manifest.COMPLETE_STATES:
                    self._report_due(record["assignment"])
            self._mark = mark
            return
        self._mark, buffered, completed = self.store.changed_since(self._mark)
        for key in buffered:
            self._queue(key)
        for assignment in completed:
            self._report_due(assignment)

    def _may_have_unsent(self, key: tuple[str, int]) -> bool:
        try:
            after = max(self._sent.get(key, 0), self.store.watermark(*key))
        except (UnreadableRecord, OSError):
            return True  # its turn meets it
        return self.store.more_buffered(*key, after)

    def _queue(self, key: tuple[str, int]) -> None:
        if key in self._queued or key in self._lost:
            return
        self._queued.add(key)
        self._entries += 1
        heapq.heappush(self._turns, (self._served.get(key, 0), self._entries, key))

    def _report_due(self, assignment: str) -> None:
        if self.read_launcher is None or assignment in self._finished or assignment in self._due:
            return
        self._due[assignment] = self._ready[assignment] = None

    def _can_turn(self) -> bool:
        """Whether a run is queued and the window has room for its frame."""
        return self.read_event is not None and bool(self._turns) and self._in_window < self.window

    def _turn_owed(self, since: int) -> bool:
        """Whether a run that can take a turn has had no `events` frame numbered `since` or later."""
        return self._can_turn() and self._turns[0][0] < since  # the first had its frame longest ago

    async def _turn(self, failed: list[tuple[str, int]]) -> tuple[str, int] | None:
        """The turn of the next run: one `events` frame, or none where it has nothing to send. The run
        and epoch whose turn it was, None when no run is queued or the window has no room."""
        if not self._can_turn():
            return None
        key = heapq.heappop(self._turns)[2]
        self._queued.remove(key)
        try:
            found = await self._next_event(key)
        except (ScanFailed, UnreadableRecord, OSError) as exc:
            self._not_sent(exc)
            failed.append(key)
            return key
        if found is None or self._over():
            return key
        assignment, event, content = found
        run, epoch = key
        seq = event["seq"]
        self._sent[key] = seq
        self._served[key] = self._number + 1  # the number this frame takes
        if self.store.more_buffered(run, epoch, seq):
            self._queue(key)
        await self._send_numbered(
            "events",
            carries=(run, epoch, seq),
            run=run,
            epoch=epoch,
            assignment=assignment,
            events=[{"seq": seq, "content": content}],
        )
        return key

    async def _next_event(self, key: tuple[str, int]) -> tuple[str, Mapping[str, Any], Any] | None:
        """The assignment, record and content of the next event of one run and epoch to send, None
        when there is none or its history is lost, which is logged."""
        run, epoch = key
        if key in self._lost:
            return None
        # read at each turn: the frame is bound to what the record says now, and damage to it is found here
        if (record := self.store.at_epoch(run, epoch)) is None:
            return None
        assignment = record["assignment"]
        # asked at each turn: a send was awaited, and nothing below the watermark gets a frame
        after = max(self._sent.get(key, 0), self.store.watermark(run, epoch))
        if (event := self.store.next_buffered(run, epoch, after, self._places.setdefault(key, Place()))) is None:
            return None
        try:
            content = self.read_event(event)
        except HistoryUnavailable as lost:
            body = {"run": run, "epoch": epoch, "assignment": assignment, "case": lost.case}
            with self.history_lost(assignment):  # with no await since it was found
                entry = await self.store.log_lost_history(body)
            self._lost.add(key)  # one that was not logged is found again at the run's next turn
            if entry is not None:
                await self.report(entry)
            return None
        return assignment, event, content

    async def _report_finished(self, assignment: str) -> str | None:
        """One step of the report of an assignment that is due: the launcher is asked, or, with its
        answer, the `finished` frame is sent. None when the step is done: sent, not due any more, or
        asked. Else what it waits for, the answer it had unused: "behind" the events of its own run,
        which can take a turn; "held", nothing may be reported now; "later", another call."""
        if (answer := self._answered.pop(assignment, None)) is not None:
            self._reported_at = self._number + 1  # its turn ends here, whatever comes of it
        if self._held_back():
            return "held"
        if self.store.completion_owed(assignment):
            return "later"
        try:
            record = self.store.durable_assignment(assignment)
        except (ScanFailed, UnreadableRecord, OSError) as exc:
            self._not_sent(exc)
            return "later"
        if record is None or record["state"] not in manifest.COMPLETE_STATES:
            del self._due[assignment]
            return None
        run = record["run"]
        if (run, record["epoch"]) in self._queued and self._can_turn():
            return "behind"
        if answer is None:
            if self._asking is not None:
                return "later"
            query = asyncio.ensure_future(self._ask(run, assignment))
            self._asking = assignment, query
            await asyncio.sleep(0)  # one turn of the loop: an answer that is there goes in this call
            if not query.done():
                query.add_done_callback(self._came_back)
            elif not query.cancelled():  # by `close`, which leaves nothing to say
                query.result()
            return None
        # no await between those questions and the frame's number
        del self._due[assignment]
        self._finished.add(assignment)
        await self._send_numbered("finished", run=run, tuple=record["completion"], launcher=answer)
        return None

    async def _ask(self, run: str, assignment: str) -> None:
        """The launcher's query for one report, which nothing that sends or handles waits for."""
        answer = None
        try:
            reply = launcher_wire.decode_query_reply(await self.read_launcher(run, assignment))
            answer = {name: reply[name] for name in frames.LAUNCHER_FIELDS}
        except (OSError, EOFError, codec.CodecError, LauncherMismatch) as exc:
            print(f"worker: {assignment} is not reported finished: {exc}", file=sys.stderr, flush=True)
        finally:
            self._asking = None
            if answer is None:  # a report's turn too, and due again at the next interval
                self._failed[assignment] = None
                self._reported_at = self._number + 1
                self._arm()
            else:
                self._put_first(assignment, answer)

    def _came_back(self, query: asyncio.Task[None]) -> None:
        """A query that was still open when its asker went on has ended: the report it brought, or the
        next query, has nothing else to send it."""
        if not (query.cancelled() or self._over()):
            self._spawn(self._publish_again())

    def _held_back(self) -> bool:
        """Whether no outcome may be sent now: something found unreadable has not been read well
        since, or a buffer is still owed its recovery. It is asked again each interval. Once all reads well, `handled` is told, for the
        ingestor to write again a completion that the unreadable record owes."""
        if self.store.found_unreadable():
            self._unread = self._withheld = True
            return True
        if self._withheld:
            self._withheld = False
            self.handled()
        return False

    async def _send_numbered(
        self, frame_type: str, *, carries: tuple[str, int, int] | None = None, answers: str | None = None,
        **fields: Any,
    ) -> bool:
        """The next numbered frame of this welcomed link; its number is taken as it is handed over,
        and the frame is kept until its link ack. A link that is over takes no number. Whether the frame
        was handed over."""
        assert self._link is not None
        if self._over():  # asked here: whoever numbers may have awaited since the link was current
            return False
        link, attempt = self._link
        self._number += 1
        message = frames.encode_frame(frame_type, link=link, attempt=attempt, number=self._number, **fields)
        text = message.decode("utf-8")
        number = self._number
        self._unacked[number] = _Unacked(text, carries, answers, outcome=frame_type == "finished")
        self._in_window += carries is not None
        self._arm()
        await self.send(text)
        if answers is not None:
            print(f"worker: result of command {answers!r} sent on link {link} as frame {number}",
                  file=sys.stderr, flush=True)
        return True

    async def _send(self, frame_type: str, **fields: Any) -> None:
        """One unnumbered frame; none once the link is over."""
        assert self._link is not None
        if self._over():
            return
        link, attempt = self._link
        await self.send(frames.encode_frame(frame_type, link=link, attempt=attempt, **fields).decode("utf-8"))

    # ---- retransmission ----------------------------------------------------------------------------

    def _waiting(self) -> bool:
        """Whether there is anything to say again at the next interval."""
        return (
            bool(self._unacked)
            or self._unread
            or bool(self._failed)
            or (bool(self._uncovered) and seam.enabled("event_ack_recovery"))
        )

    def _arm(self) -> None:
        if self._over() or not self._waiting():
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
        elif self._timer is None:
            self._timer = self.clock.call_later(self.retransmit_interval, self._interval)

    def _interval(self) -> None:
        self._timer = None
        if self._failed:  # these queries are due again now, and never before
            self._ready.update(self._failed)
            self._failed.clear()
            self._unread = True
        self._arm()
        self._spawn(self._repeat())

    def _next_beat(self) -> None:
        if self.heartbeat_interval is not None and not self._over():
            self._beat = self.clock.call_later(self.heartbeat_interval, self._heartbeat)

    def _heartbeat(self) -> None:
        self._next_beat()
        self._spawn(self._say_heartbeat())

    async def _say_heartbeat(self) -> None:
        with contextlib.suppress(*transport.LINK_ERRORS, transport.TransportRefusal):
            await self._send("heartbeat")

    def _spawn(self, saying: Coroutine[Any, Any, None]) -> None:
        task = asyncio.ensure_future(saying)
        self._again.add(task)
        task.add_done_callback(self._again.discard)

    async def _repeat(self) -> None:
        # a link that ended carries nothing: the next one starts from its welcome
        with contextlib.suppress(*transport.LINK_ERRORS, transport.TransportRefusal):
            await self._send_again(sorted(self._unacked))
            if seam.enabled("event_ack_recovery"):
                for run, epoch in sorted(self._uncovered):
                    await self._send("position_query", run=run, epoch=epoch)
            if self._unread:
                await self.publish()

    async def _publish_again(self) -> None:
        with contextlib.suppress(*transport.LINK_ERRORS, transport.TransportRefusal):
            await self.publish()

    async def _send_again(self, numbers: Iterable[int]) -> None:
        """Send those of `numbers` that are still unacknowledged, byte for byte as before. An outcome
        that is held back stays numbered and unacknowledged, and waits for a later interval."""
        held = False
        for number in numbers:
            if self._over() or (one := self._unacked.get(number)) is None:
                continue
            # asked before each until one is held, for each send was awaited: no await from here to the send
            if one.outcome and (held := held or self._held_back()):
                continue
            await self.send(one.text)

    # ---- the controller's frames ------------------------------------------------------------------

    def _superseded(self, message: str) -> bool:
        """Whether `message` is of another connection than this session's current one: the session is
        closed, or the frame names another dial, or another link than the welcomed one
        [``current_connection_only``]."""
        if self._closed and seam.enabled("current_connection_only"):
            return True
        link, attempt = (None, self.attempt) if self._link is None else self._link
        return attempt is not None and frames.is_superseded(message, link=link, attempt=attempt)

    async def _welcome(self, frame: frames.Frame) -> None:
        if self._link is not None:
            raise Unacceptable("a second welcome")
        catalogue = frame["catalogue"]
        bound = self.store.binding()["catalogue"]
        if bound not in (None, catalogue):
            if seam.enabled("welcome_catalogue_check"):
                raise Unacceptable(f"catalogue_mismatch: bound to {bound}, welcomed by {catalogue}")
        elif seam.enabled("welcome_binding"):
            await self.store.bind(catalogue, frame["generation"])
        for one in frame["positions"]:
            await self._committed(one["run"], one["epoch"], one["position"], frame["generation"])
        self._catalogue = catalogue
        self._link = (frame.link, frame.attempt)
        self._next_beat()  # before anything that may wait on the peer
        try:
            await self._report_refused()
            await self.publish()
        finally:
            self.handled()  # a look sends the evidence that was due before this welcome

    async def _numbered(self, frame: frames.Frame, message: str) -> None:
        again = self._inbound.offer(frame.number, message)
        acks = [] if again is None else [{"number": frame.number, "disposition": again}]
        while (ready := self._inbound.next()) is not None:
            number, text = ready
            await self._apply(frames.decode_frame(text, sender=frames.CONTROLLER))
            self._inbound.done(number, "applied")
            acks.append({"number": number, "disposition": "applied"})
        if self._inbound.missing is not None:
            await self._send("nack", missing=self._inbound.missing)
        if acks:
            await self._send("link_ack", dispositions=acks)

    async def _apply(self, frame: frames.Frame) -> None:
        if frame.type in ("assignment", "resend"):
            await self._assigned(frame)
        elif frame.type in ("command", "lookup") and self.commands is not None:
            await self._commanded(frame)
        elif frame.type == "evidence_ack":
            try:
                await self.store.ack_evidence(frame["id"], frame["generation"])
            except OSError as exc:  # what cannot be recorded is not acknowledged
                raise Unacceptable(f"the ack of evidence {frame['id']} cannot be recorded: {exc}") from None

    async def _commanded(self, frame: frames.Frame) -> None:
        binding = {name: frame[name] for name in equality.BINDING_FIELDS}
        try:
            reply = await self.commands.receive(frame.type, frame["command"], binding, frame["generation"])
        except OSError as exc:  # what cannot be recorded is not acknowledged: the welcome brings it again
            raise Unacceptable(f"command {frame['command']!r} cannot be recorded: {exc}") from None
        if reply is not None:
            try:
                await self.result(frame["command"], binding, reply)
            finally:
                self.handled()

    async def _link_acked(self, frame: frames.Frame) -> None:
        for one in frame["dispositions"]:
            sent = self._unacked.pop(one["number"], None)
            self._in_window -= sent is not None and sent.event is not None
            if sent is not None and sent.command is not None:
                print(f"worker: result of command {sent.command!r} acknowledged on link {self._link[0]}: "
                      f"{one['disposition']}", file=sys.stderr, flush=True)
            if sent is None or sent.event is None or one["disposition"] != "applied":
                continue  # a refused event leaves the window and is not asked after
            run, epoch, seq = sent.event
            if seq > self.store.watermark(run, epoch):
                self._uncovered[run, epoch] = max(seq, self._uncovered.get((run, epoch), 0))
        self._arm()
        await self.publish()

    async def _event_acked(self, frame: frames.Frame) -> None:
        await self._committed(frame["run"], frame["epoch"], frame["position"], frame["generation"])
        await self._report_refused()
        self._arm()

    async def _committed(self, run: str, epoch: int, position: int, generation: int) -> None:
        """A position the controller says it committed: the watermark moves to it, never down. One
        that cannot be of this worker's history is refused."""
        if seam.enabled("ack_range_check") and (case := self._out_of_range(run, epoch, position)) is not None:
            await self._refuse_position(run, epoch, position, generation, case)
            return
        if position > 0:
            await self.store.move_watermark(run, epoch, position, generation)
        if self._uncovered.get((run, epoch), 0) <= position:  # it covers all that was applied
            self._uncovered.pop((run, epoch), None)

    def _out_of_range(self, run: str, epoch: int, position: int) -> str | None:
        """Why `position` cannot be a committed one of this worker's (run, epoch), ``None`` when it
        can: it has a record of them, and it produced an event that far."""
        if self.store.at_epoch(run, epoch) is None:
            return "not_held"
        last = self.store.last_buffered(run, epoch)  # never trimmed away
        if position > (last["seq"] if last is not None else 0):
            return "above_produced"
        return None

    async def _refuse_position(self, run: str, epoch: int, position: int, generation: int, case: str) -> None:
        await self.store.see_generation(generation)
        if not seam.enabled("ack_refusal_reported"):
            return
        body = {"run": run, "epoch": epoch, "position": position, "case": case}
        if (entry := await self._log_once(manifest.ACK_REFUSAL_KIND, body)) is not None:
            self._refused.append(entry)

    async def _log_once(self, kind: str, body: Mapping[str, Any]) -> dict[str, Any] | None:
        """The durable evidence entry of a refusal, ``None`` when the controller has acknowledged it.
        The same one may come again, by every position query, welcome or resend: one entry for it."""
        if self.store.evidence_acknowledged(kind, body):
            return None
        found = self.store.logged_evidence(kind, body)
        if found is None:
            found = await self.store.log_evidence(kind, body)
        elif self.store.evidence_owed():
            await self.store.settle_evidence()
        return {"id": found, "kind": kind, "body": body}

    async def _report_refused(self) -> None:
        while self._refused:
            await self.report(self._refused.pop(0))

    async def _assigned(self, frame: frames.Frame) -> None:
        if (frame["node"], frame["installation"]) != (self.node, self.identity):
            raise Unacceptable(f"assignment {frame['assignment']} is another installation's")
        if frame["catalogue"] != self._catalogue:  # the bound one, since the welcome
            raise Unacceptable(f"assignment {frame['assignment']} is of another catalogue")
        if manifest.record_digest(frame["payload"].encode("utf-8"), frame["sha256"]) != frame["sha256"]:
            raise Unacceptable(f"the payload of assignment {frame['assignment']} does not match its digest")
        launchable = True
        # with an authority directory no record of the epoch before is needed (P.5.4): `accept` refuses a
        # settled epoch by the fence, and the stop of a lower one that runs is owed (`stops_owed`)
        predecessor = frame["epoch"] > 1 and self.store.authority is None
        if predecessor and seam.enabled("worker_refuses_live_predecessor"):
            self.launches.revoke(frame["assignment"])  # none is kept that this frame does not give
            launchable, unproven = await self._predecessor(frame)
            if unproven is not None:
                await self.store.see_generation(frame["generation"])
                body = {name: frame[name] for name in ("run", "epoch", "assignment")}
                entry = await self._log_once(manifest.PREDECESSOR_KIND, {**body, "case": unproven})
                if entry is not None:
                    await self.report(entry)
                return
        await self.store.accept(frame.fields)
        binding = {name: frame[name] for name in ("run", "epoch", "assignment")}
        try:
            # one that did not go grants no launch
            if await self._send_numbered("accepted", **binding) and launchable:
                self.launches.grant(frame["assignment"])
        finally:
            self.handled()  # the record is durable, whatever became of `accepted` and of the launch

    async def _predecessor(self, frame: frames.Frame) -> tuple[bool, str | None]:
        """Whether a resumed assignment is still to be launched and, when it is, what does not show
        its predecessor over: its `record`, its `launcher` state or the run's `lock` (P.4)."""
        run, epoch, assignment = frame["run"], frame["epoch"], frame["assignment"]
        held = self.store.durable_assignment(assignment)
        if held is not None and held["state"] != "pending":
            return False, None
        if superseded(frame.fields, self.store.later(run, epoch)):
            return False, None  # which `accept` refuses
        mine = await self._reading(run, assignment)
        if mine["state"] != "none":
            return False, None
        before = self.store.at_epoch(run, epoch - 1)
        if before is not None:  # its state decides
            before = self.store.durable_assignment(before["assignment"])
        unproven = await self._unproven(run, before, mine["lock"])
        # a start asked for before this frame may have been taken since: then the holder is its engine
        if unproven is not None and (await self._reading(run, assignment))["state"] != "none":
            return False, None
        return True, unproven

    async def _unproven(self, run: str, before: Mapping[str, Any] | None, lock: str) -> str | None:
        if before is None or before["state"] not in manifest.COMPLETE_STATES:
            return "record"
        theirs = await self._reading(run, before["assignment"])
        if theirs["state"] not in _ENDED:
            return "launcher"
        return "lock" if "held" in (lock, theirs["lock"]) else None

    async def _reading(self, run: str, assignment: str) -> Mapping[str, Any]:
        """The launcher's reading of one assignment; what cannot be read gives no authority."""
        if self.read_launcher is None:
            raise Unacceptable(f"no launcher to check the predecessor of run {run!r} with")
        try:
            return launcher_wire.decode_query_reply(await self.read_launcher(run, assignment))
        except (OSError, EOFError, codec.CodecError, LauncherMismatch) as exc:
            raise Unacceptable(f"the predecessor of run {run!r} cannot be checked: {exc}") from None
