"""Counted refusals (PRD B.7): refusals of reads and failures to authenticate, on either listener.

The first refusal of a (principal or peer address, action, reason) in a minute of the controller's
clock (UTC) is written at once, and the rest of that minute as one row with their count, when the
minute ends. Beyond `MAX_KEYS` distinct keys in a minute one row counts the remainder. So a caller
without a credential grows the catalogue at a bounded rate. The counts are in memory: a crash may lose
one, never a first row, and a restart within a minute writes a key's first row again.

Their transition is the one that takes a caller who was not authenticated, and it writes nothing but
the audit rows of refusals.
"""

from __future__ import annotations

import functools
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from ralphd.dist.controller import audit
from ralphd.dist.controller.ledger import Decision, Ledger, View
from ralphd.dist.protocol.clock import Clock, Timer

MAX_KEYS = 1000
MINUTE = 60
REMAINDER = "refusal_keys_exceeded"  # the reason of the row that counts the keys past the bound


@dataclass
class _Counted:
    """`count` refusals of `reason` that one row says, by `request`."""

    request: audit.Request
    reason: str
    count: int = 0


class Refusals:
    """One controller's counted refusals."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self._minute: int | None = None
        # by principal, the peer of a caller who is none, action and reason: what is not written yet
        self._keys: dict[tuple[str | None, str | None, str | None, str], _Counted] = {}
        self._remainder: _Counted | None = None
        self._timer: Timer | None = None

    def tally(self, ledger: Ledger, request: audit.Request, reason: str) -> None:
        """Count one refusal of `request`; the first of its key in this minute is written now."""
        minute = self._now()
        if minute != self._minute:  # the timer has not run yet, or nothing waited for it
            self.write_counts(ledger)
            self._minute = minute
        who = request.principal
        key = (None if who is None else who.id, request.peer if who is None else None, request.action, reason)
        counted = self._keys.get(key)
        if counted is None and len(self._keys) < MAX_KEYS:
            # the row of the rest has no target and no id, which differ within a key
            self._keys[key] = _Counted(replace(request, target=None, request_id=None), reason)
            self._commit(ledger, [_Counted(request, reason, 1)])
            return
        if counted is None:
            if self._remainder is None:
                self._remainder = _Counted(audit.Request(None, request.interface), REMAINDER)
            counted = self._remainder
        counted.count += 1
        if self._timer is None:
            self._arm(ledger)

    def write_counts(self, ledger: Ledger) -> None:
        """Write what is counted and not yet written, and forget the minute's keys."""
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        held = [*self._keys.values(), *([] if self._remainder is None else [self._remainder])]
        self._keys, self._remainder, self._minute = {}, None, None
        if counted := [one for one in held if one.count]:
            self._commit(ledger, counted)

    def _now(self) -> int:
        return int(self.clock.time() // MINUTE)

    def _arm(self, ledger: Ledger) -> None:
        assert self._minute is not None
        left = (self._minute + 1) * MINUTE - self.clock.time()
        self._timer = self.clock.call_later(max(left, 0.001), functools.partial(self._due, ledger))

    def _due(self, ledger: Ledger) -> None:
        self._timer = None
        if self._now() == self._minute:  # run before the wall clock left the minute
            self._arm(ledger)
        else:
            self.write_counts(ledger)

    def _commit(self, ledger: Ledger, counted: Sequence[_Counted]) -> None:
        at = datetime.fromtimestamp(self.clock.time(), UTC).isoformat()

        def decide(view: View) -> Decision:
            return Decision([
                row
                for one in counted
                for row in audit.refusal_rows(view, one.request, at=at, reason=one.reason, count=one.count)
            ])

        ledger.transition(decide)
