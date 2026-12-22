"""A launcher whose answers a test writes itself: what the worker's scan reads (PRD P.6).

`ScriptedLauncher.bind` and `query` are what a ``ralphd.dist.worker.scan.Scanner`` takes; `bind`
finds the launcher on the worker's run root. Each (run,
assignment) answers the replies given to `answers` in order and repeats the last one; anything not
scripted is ``none`` with a free lock. `asked` keeps every query in order. Any other request is kept in
`requests` and refused.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, TypeVar

from ralphd.testing.distfake.clock import FakeClock

T = TypeVar("T")


def holder(assignment: str, epoch: int = 1, marker: str = "inst-a") -> dict[str, Any]:
    """The engine a held lock's identity record names."""
    return {"assignment": assignment, "epoch": epoch, "marker": marker}


def reply(
    state: str = "none",
    *,
    held: bool = False,
    by: dict[str, Any] | None = None,
    reason: str | None = None,
    outcome: str | None = None,
    evidence: str | None = None,
    mark: Any = None,
) -> dict[str, Any]:
    """One reply to `query`; a lock with a holder `by` is held, one with `held` alone unidentified."""
    return {
        "ok": True,
        "state": state,
        "reason": reason,
        "outcome": outcome,
        "evidence": evidence,
        "mark": mark,
        "lock": "held" if held or by is not None else "free",
        "holder": by,
    }


def live(assignment: str, epoch: int = 1, marker: str = "inst-a") -> dict[str, Any]:
    """A running engine holding its run's lock."""
    return reply("live", by=holder(assignment, epoch, marker))


async def drive(clock: FakeClock, awaitable: Awaitable[T], *, waits: int = 1000) -> T:
    """Await what sleeps on the fake `clock`, moving it to each next deadline."""
    task = asyncio.ensure_future(awaitable)
    for _ in range(waits):
        await asyncio.sleep(0)
        if task.done():
            return task.result()
        clock.advance_to_next_deadline()
    task.cancel()
    raise AssertionError(f"not done after {waits} waits")


class ScriptedLauncher:
    def __init__(self) -> None:
        self.asked: list[tuple[str, str]] = []
        self.requests: list[dict[str, Any]] = []
        self._replies: dict[tuple[str, str], list[dict[str, Any]]] = {}
        # called with each query before it is answered
        self.before: Callable[[str, str], object] = lambda run, assignment: None

    def answers(self, run: str, assignment: str, *replies: dict[str, Any]) -> None:
        self._replies[run, assignment] = list(replies)

    def reads(self, run: str, assignment: str) -> int:
        return self.asked.count((run, assignment))

    async def bind(self) -> None:
        return None

    async def request(self, message: Mapping[str, Any]) -> dict[str, Any]:
        self.requests.append(dict(message))
        return {"ok": False, "reason": "bad_request"}

    async def query(self, run: str, assignment: str) -> dict[str, Any]:
        self.before(run, assignment)
        self.asked.append((run, assignment))
        replies = self._replies.get((run, assignment))
        if not replies:
            return reply()
        return dict(replies.pop(0) if len(replies) > 1 else replies[0])
