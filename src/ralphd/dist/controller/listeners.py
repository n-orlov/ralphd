"""A listener that stops serving ends the controller (PRD Decision 4)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import NoReturn

from ralphd.dist.protocol.clock import Clock

# seconds between two looks at the listeners
WATCH_INTERVAL = 0.5


class ListenerDied(OSError):
    """A listener that was open serves no more."""


async def until_one_dies(serving: Mapping[str, Callable[[], bool]], clock: Clock) -> NoReturn:
    """Wait until one of the named listeners says it serves no more, and raise `ListenerDied`."""
    while True:
        for name, alive in serving.items():
            if not alive():
                raise ListenerDied(f"the {name} stopped serving")
        await clock.sleep(WATCH_INTERVAL)
