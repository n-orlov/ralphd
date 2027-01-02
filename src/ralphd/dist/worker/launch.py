"""The worker's launch authority and its starts (PRD P.4 launch authority, P.14).

Authority comes from one source, an `assignment` or `resend` frame of the current welcomed link, and
is kept in memory only: a restarted worker has none, and starts no ``pending`` record by itself
[``no_start_without_frame``]. `Launches.grant` records it, and `Launches.run` asks the launcher to
start each granted ``pending`` record, again after a backoff for as long as the launcher has not
taken the request. A start is idempotent, so a lost reply is asked again. A record of an older epoch
than another of its run is never started [``epoch_check``]. A frame of a resumed assignment
takes the authority back until its predecessor is checked (``ralphd.dist.worker.session``).

With a `start_request` (PRD P.5.6), which no process of the product passes yet, the worker asks for a
start instead: for each granted ``pending`` record it writes a new request number and the permit in the
authority directory and only then sends the request. A grant asks once. A read error there decides
nothing and is looked at again once per `look_again`, the stop timeout.
"""

from __future__ import annotations

import asyncio
import functools
import sys
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from ralphd.dist.protocol import codec, seam
from ralphd.dist.protocol.clock import Clock, Timer
from ralphd.dist.protocol.durable import UnreadableRecord
from ralphd.dist.worker.launcher_client import LauncherMismatch
from ralphd.dist.worker.records import ScanFailed, WorkerRecords, superseded

# `request(message)`: the launcher's reply to that request (``launcher_wire``)
Request = Callable[[Mapping[str, Any]], Awaitable[Any]]

# what says an assignment record cannot be read, or not be made durable
_UNREADABLE = (ScanFailed, UnreadableRecord, OSError)


class Launches:
    def __init__(
        self,
        *,
        store: WorkerRecords,
        request: Request,
        clock: Clock,
        delay: Callable[[int], float],
        taken: Callable[[str], None] = lambda assignment: None,
        start_request: Callable[[Mapping[str, Any]], Awaitable[None]] | None = None,
        look_again: float = 30.0,
    ) -> None:
        """`delay(n)` is the wait before asking again after `n` failed passes in a row. `taken` is
        told of each start the launcher takes. `start_request` sends a request for a start, its run,
        assignment, epoch and number; with it `store` keeps an authority directory."""
        self.store = store
        self.request = request
        self.clock = clock
        self.delay = delay
        self.taken = taken
        self.start_request = start_request
        self.look_again = look_again
        self._looks: dict[str, Timer] = {}  # assignment -> the next look after a read error
        self._authority: set[str] = set()  # assignment ids, this process's alone
        self._taken: set[str] = set()  # those the launcher answered since they were granted
        self._wake = asyncio.Event()

    def grant(self, assignment: str) -> None:
        """Launch authority for `assignment`, from a frame of the current welcomed link."""
        self._authority.add(assignment)
        self._taken.discard(assignment)
        self._forget_look(assignment)
        self._wake.set()

    def revoke(self, assignment: str) -> None:
        """Give up launch authority for `assignment`, until a frame grants it again."""
        self._authority.discard(assignment)
        self._forget_look(assignment)

    def _forget_look(self, assignment: str) -> None:
        if timer := self._looks.pop(assignment, None):
            timer.cancel()

    def _look(self, assignment: str) -> None:
        self._looks.pop(assignment, None)
        self._taken.discard(assignment)
        self._wake.set()

    async def _ask(self, record: Mapping[str, Any]) -> bool:
        """One request for a start of `record`'s assignment (PRD P.5.6); false where the request is
        still to be sent."""
        assignment = record["assignment"]
        try:
            request = await self.store.number_request(record["run"], assignment)
        except (OSError, UnreadableRecord) as exc:  # nothing is decided by it
            print(f"worker: no request for {assignment}: {exc}", file=sys.stderr, flush=True)
            self._taken.add(assignment)
            self._looks[assignment] = self.clock.call_later(
                self.look_again, functools.partial(self._look, assignment)
            )
            return True
        if request is not None:
            try:
                await self.start_request(request)
            except (OSError, EOFError) as exc:
                print(f"worker: the request for {assignment} was not sent: {exc}", file=sys.stderr, flush=True)
                return False
        self._taken.add(assignment)
        return True

    async def run(self) -> None:
        """Start what there is authority to start, at once and at each grant, until cancelled."""
        failures = 0
        while True:
            self._wake.clear()
            if await self.start_pending():
                failures = 0
                await self._wake.wait()
                continue
            failures += 1
            timer = self.clock.call_later(self.delay(failures), self._wake.set)
            try:
                await self._wake.wait()
            finally:
                timer.cancel()

    async def start_pending(self) -> bool:
        """Ask the launcher to start every ``pending`` record that may be started and was not yet
        asked for; false when one of them is still to be asked."""
        try:
            pending = self.store.pending()
        except _UNREADABLE as exc:
            print(f"worker: the assignment records cannot be read: {exc}", file=sys.stderr, flush=True)
            return False
        done = True
        for assignment in pending:
            if assignment in self._taken:
                continue
            if assignment not in self._authority and seam.enabled("no_start_without_frame"):
                continue
            try:
                record = self.store.durable_assignment(assignment)
                if record is None or record["state"] != "pending":
                    continue
                if superseded(record, self.store.later(record["run"], record["epoch"])):
                    continue
            except _UNREADABLE as exc:
                print(f"worker: the record of {assignment} cannot be read: {exc}", file=sys.stderr, flush=True)
                done = False
                continue
            if self.start_request is not None:
                done = await self._ask(record) and done
                continue
            message = {
                "verb": "start",
                **{name: record[name] for name in ("run", "assignment", "epoch", "payload")},
            }
            if record["history"]:
                message["history"] = True
            try:
                reply = await self.request(message)
            except (OSError, EOFError, codec.CodecError, LauncherMismatch) as exc:
                reply = f"the launcher cannot be reached: {exc}"
            if isinstance(reply, dict) and reply.get("ok") is True:
                self._taken.add(assignment)
                self.taken(assignment)
            else:
                done = False
                print(f"worker: start of {assignment} not taken: {reply}", file=sys.stderr, flush=True)
        return done
