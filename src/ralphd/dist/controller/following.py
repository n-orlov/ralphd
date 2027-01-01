"""The controller's follower of a run's logs (PRD E.4, E.1): the calls, one after another, that follow the
run's epochs, and what their client is given of them. The controller stores nothing of it.

The catalogue says which epoch is the run's latest and whether its assignment is accepted. **A call is
opened only for an accepted latest epoch**, and names the accepted epochs up to it: until then the client
is told that the follower waits, and no mark of an earlier epoch ends anything. A worker that lacks one of
those records answers ``history_incomplete``. Without a welcomed link to the run's node the client is told
that the follower is offline.

**A call names the epoch whose end it follows, and every mark of an end and every ``not_recorded`` is read
for that epoch** [``late_error_is_for_its_epoch``]: when a resume has committed a later one, the old call
is disposed of and the follower goes on into the new epoch from the cursor it was last given. So it does
after a mark that named the latest epoch, once a later one is committed. A lost link drops what was not
yet given, the mark included, and the next call asks for it again. A call is opened only once the one
before holds no place.

**A transient failure ends no follower.** A lost link, a worker that stays silent (``worker_silent``,
after the call's `open` waited, gave no head, or fell silent in the body) and a worker that is too busy
(``busy``) give up the call, and the next one goes on from the cursor the client was last given. A call
that got no head tells the client that the follower is offline. Any other failure is the follower's last
word.

Each catalogue read judges the client's token again.
"""

from __future__ import annotations

from typing import NamedTuple

from ralphd.dist import admin
from ralphd.dist.controller import assignments, audit, authority, calling, credit, history
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Ledger, View
from ralphd.dist.protocol import codec, cursors, frames, seam

OPERATION = "follow"
# how long a follower that has nothing to hear from a call waits before it reads the catalogue again
POLL_SECONDS = 0.5
# the outcomes of a call after which another one goes on, from the same cursor
TRANSIENT: frozenset[str] = frozenset({calling.LINK_LOST, calling.WORKER_SILENT, credit.BUSY})
# why there is nothing to hear: the latest epoch's assignment is not accepted, or its node has no link
# or gave a call no head
WAITING = "waiting"
OFFLINE = "offline"


class Source(NamedTuple):
    """Why nothing comes for now: `WAITING` or `OFFLINE`. Said once, until something else is."""

    state: str


class Mark(NamedTuple):
    """All there is for now has been given, up to `cursor`; with an `epoch`, that epoch's log is complete."""

    cursor: str
    epoch: int | None


class Failed(NamedTuple):
    """The follower cannot go on; `iteration` is the one that ``history_incomplete`` names, None when it
    is an assignment's record that the worker lacks."""

    reason: str
    iteration: int | None = None


Item = Source | Mark | Failed | frames.Record


class _Seen(NamedTuple):
    """The run's latest assignment, and the accepted ones of its installation."""

    node: str
    installation: str
    named: list[str]
    accepted: bool
    epoch: int


class Follower:
    """One follower of the logs of the run of `asked.target`, from the log cursor `cursor`, from the last
    `tail` bytes, or from the start. `next` gives what the client is to be told, in order; `close` it in
    the end. Making one admits it, and refuses with `admin.Refused`."""

    def __init__(
        self,
        controller: Controller,
        ledger: Ledger,
        asked: audit.Request,
        *,
        cursor: str | None = None,
        tail: int | None = None,
    ) -> None:
        self.controller = controller
        self.ledger = ledger
        self.asked = asked
        self.run = str(asked.target)
        self.cursor = cursor  # of the place up to which the client was given the log
        self.tail = tail
        self._look()
        if cursor is not None and cursors.log_place(cursor, self.run) is None:
            raise admin.Refused("bad_cursor")
        controller.clients.enter()
        self._closed = False
        self._call: calling.Call | None = None
        self._epoch = 0  # that the call follows
        self._ended = False  # the call's mark named its epoch
        self._taking = False  # the client has the call's first data frame, not yet freed
        self._said: str | None = None  # the `Source` last given, while it holds
        self._failed: Failed | None = None

    async def next(self) -> Item:
        """The next thing to tell the client. A data frame's credit is free once the next is asked for;
        after a `Failed` it is the same again."""
        if self._taking:
            assert self._call is not None
            self._call.take()
            self._taking = False
        while self._failed is None:
            try:
                if (item := await self._step()) is not None:
                    return item
            except admin.Refused as refused:
                self._fail(refused.reason)
        return self._failed

    def verdict(self, epoch: int) -> str | None:
        """The verdict of `epoch` once the catalogue has it and `epoch` is still the run's latest, both
        judged in one read, which judges the token again."""

        def look(view: View) -> str | None:
            authority.still_holds(view, self.asked.principal, now=self.controller.clock.time())
            latest = view.one("SELECT MAX(epoch) FROM assignments WHERE run_id = ?", (self.run,))
            found = view.one("SELECT outcome FROM verdicts WHERE run_id = ? AND epoch = ?", (self.run, epoch))
            return None if found is None or latest is None or latest[0] != epoch else found[0]

        return self.ledger.read(look)

    def takes(self, taking: bool) -> None:
        """Whether the client's socket takes what it is sent: while it does not, the call is lent no more
        credit."""
        if self._call is not None:
            self._call.takes(taking)

    def dispose(self) -> None:
        """Give up the call; `next` is not asked for again."""
        if self._call is not None:
            self._call.leave()

    def close(self) -> None:
        """Give up the call and the client's place."""
        if self._closed:
            return
        self._closed = True
        self.dispose()
        self.controller.clients.leave()

    # -- one step ----------------------------------------------------------------------------------

    async def _step(self) -> Item | None:
        """What there is to tell; None once something has changed and it is worth looking again."""
        call = self._call
        if call is None:
            return await self._open()
        call.changed.clear()
        if call.head is not None and self.cursor is None:
            start = call.head["about"].get("start")
            if type(start) is not str or cursors.log_place(start, self.run) is None:
                return self._fail(history.UNREADABLE)
            self.cursor, self.tail = start, None
        if call.data:
            try:
                record = frames.decode_record(call.data[0])
            except codec.CodecError:
                return self._fail(history.UNREADABLE)
            self.cursor, self._taking, self._said = record.next, True, None
            return record
        if (mark := call.mark) is not None:
            call.mark = None
            self._said = None
            if (epoch := mark["complete"]) is None:
                return Mark(mark["cursor"], None)
            if epoch != self._epoch:
                return self._fail(history.UNREADABLE)
            if self._moved_on():
                await self._give_up(call)
                return None
            self._ended = True
            return Mark(mark["cursor"], epoch)
        if call.outcome is not None:
            return await self._over(call)
        if self._ended and self._moved_on():
            await self._give_up(call)
            return None
        await self._wait(call)
        return None

    async def _over(self, call: calling.Call) -> Source | Failed | None:
        """The call ended with `call.outcome`, and all it gave has been taken."""
        reason, _, missing = str(call.outcome).partition(":")  # `history_incomplete:<iteration>`
        if reason == calling.WORKER_SILENT and call.head is None and self._said != OFFLINE:
            self._said = OFFLINE  # the open waited, or no head came: said before the place is free
            return Source(OFFLINE)
        if reason in TRANSIENT or (reason == "not_recorded" and self._moved_on()):
            await self._give_up(call)
            return None
        if reason not in history.ENDED:
            reason = history.UNREADABLE
        iteration = int(missing) if missing.isascii() and missing.isdigit() and len(missing) < 10 else None
        return self._fail(reason, iteration)

    async def _open(self) -> Source | None:
        """Open the call that follows the latest epoch, or say why none can be opened yet."""
        seen = self._look()
        if seen is None or not seen.accepted:
            return await self._say(WAITING)
        link = self.controller.link_to(seen.node, seen.installation)
        if link is None or not link.eligible or link.service is None:
            return await self._say(OFFLINE)
        arguments = {"run": self.run, "assignments": seen.named, "epoch": seen.epoch}
        if self.cursor is not None:
            arguments["place"] = list(cursors.log_place(self.cursor, self.run))
        elif self.tail is not None:
            arguments["tail"] = self.tail
        try:
            self._call = link.service.open(OPERATION, arguments)
        except admin.Refused:  # every place of the link is taken
            if not self._epoch:
                raise
            await self.controller.clock.sleep(POLL_SECONDS)  # others took the one this follower gave up
            return None
        self._epoch = seen.epoch
        return None

    async def _say(self, state: str) -> Source | None:
        if self._said != state:
            self._said = state
            return Source(state)
        await self.controller.clock.sleep(POLL_SECONDS)
        return None

    async def _wait(self, call: calling.Call) -> None:
        """Until the call has something new; a call whose end was given is also left after a while, so
        that the catalogue is read for a later epoch."""
        timer = self.controller.clock.call_later(POLL_SECONDS, call.changed.set) if self._ended else None
        try:
            await call.changed.wait()
        finally:
            if timer is not None:
                timer.cancel()

    async def _give_up(self, call: calling.Call) -> None:
        """Dispose of `call`, and wait until its place is free [``abandoned_call_is_disposed``]."""
        call.leave()
        while call.service.credit.holds(call.charge):
            call.changed.clear()
            await call.changed.wait()
        self._call, self._ended = None, False

    def _moved_on(self) -> bool:
        """Whether a later epoch than the call's is committed [``late_error_is_for_its_epoch``]."""
        seen = self._look()
        return seen is not None and seen.epoch > self._epoch and seam.enabled("late_error_is_for_its_epoch")

    def _look(self) -> _Seen | None:
        """The run's latest assignment, in one snapshot that judges the token again; None without one."""

        def look(view: View) -> _Seen | None:
            authority.still_holds(view, self.asked.principal, now=self.controller.clock.time())
            assignments.require_run(view, self.run)
            made = view.rows(
                "SELECT assignment_id, installation, delivery, epoch, node FROM assignments WHERE run_id = ?"
                " ORDER BY epoch",
                (self.run,),
            )
            if not made:
                return None
            _, installation, delivery, epoch, node = made[-1]
            named = [one for one, held_by, held, _, _ in made if held == "accepted" and held_by == installation]
            return _Seen(node, installation, named, delivery == "accepted", epoch)

        return self.ledger.read(look)

    def _fail(self, reason: str, iteration: int | None = None) -> Failed:
        self._failed = Failed(reason, iteration)
        return self._failed
