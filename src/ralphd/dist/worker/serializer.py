"""The one serializer of a worker's writes (PRD P.2 line 9).

Every durable write of a worker process takes the serializer's turn. A scan (P.6) holds the turn
from its first query until its hello is sent: its own writes go through the `ScanTurn` it was given,
and a write requested meanwhile waits for the turn to end. Waiting writes then run in the order
they were requested.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable
from typing import TypeVar

T = TypeVar("T")


class ScanTurn:
    """The turn an open scan holds."""

    def __init__(self) -> None:
        self.open = True

    def write(self, step: Callable[[], T]) -> T:
        if not self.open:
            raise RuntimeError("the scan is closed")
        return step()


class Serializer:
    def __init__(self) -> None:
        self._turn = asyncio.Lock()  # first come, first served

    async def write(self, step: Callable[[], T]) -> T:
        """Run one write; `step` does not await, so nothing runs inside it."""
        async with self._turn:
            return step()

    @contextlib.asynccontextmanager
    async def scan(self) -> AsyncIterator[ScanTurn]:
        async with self._turn:
            turn = ScanTurn()
            try:
                yield turn
            finally:
                turn.open = False
