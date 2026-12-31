"""The worker's launch authority and its starts (PRD P.4 launch authority, P.14).

Authority comes from one source, an `assignment` or `resend` frame of the current welcomed link, and
is kept in memory only: a restarted worker has none, and starts no ``pending`` record by itself
[``no_start_without_frame``]. `Launches.grant` records it, and `Launches.run` asks the launcher to
start each granted ``pending`` record, again after a backoff for as long as the launcher has not
taken the request. A start is idempotent, so a lost reply is asked again. A record of an older epoch
than another of its run is never started [``epoch_check``]. A frame of a resumed assignment
takes the authority back until its predecessor is checked (``ralphd.dist.worker.session``).
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from ralphd.dist.protocol import codec, seam
from ralphd.dist.protocol.clock import Clock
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
    ) -> None:
        """`delay(n)` is the wait before asking again after `n` failed passes in a row. `taken` is
        told of each start the launcher takes."""
        self.store = store
        self.request = request
        self.clock = clock
        self.delay = delay
        self.taken = taken
        self._authority: set[str] = set()  # assignment ids, this process's alone
        self._taken: set[str] = set()  # those the launcher answered since they were granted
        self._wake = asyncio.Event()

    def grant(self, assignment: str) -> None:
        """Launch authority for `assignment`, from a frame of the current welcomed link."""
        self._authority.add(assignment)
        self._taken.discard(assignment)
        self._wake.set()

    def revoke(self, assignment: str) -> None:
        """Give up launch authority for `assignment`, until a frame grants it again."""
        self._authority.discard(assignment)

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
