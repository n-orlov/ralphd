"""The controller: the one object `python -m ralphd.dist.controller` builds and a test composes.

Its constructor is half of the composition root (PRD Decision 2): everything the controller touches
outside its own process is handed in by name, so `__main__` wires the real parts and a test the fakes.
"""

from __future__ import annotations

import asyncio
import itertools
from dataclasses import dataclass, field
from typing import Any

from ralphd.dist.protocol.clock import Clock


@dataclass
class NodeLink:
    """A node's current link: its id and whether work may be given to the node over it."""

    link: int
    eligible: bool
    attempt: int | None = None  # of the hello that opened it
    connection: Any = None
    numbered: int = 0  # the link number of the last numbered frame queued
    # the frames handed to this link, sent in the order they were queued
    outbox: asyncio.Queue[str] = field(default_factory=asyncio.Queue)


class Controller:
    def __init__(self, *, clock: Clock) -> None:
        """`clock` times every deadline and interval of this controller and dates its link history.
        It has no default, so a composition that forgets it fails instead of running on real time."""
        self.clock = clock
        self.links: dict[str, NodeLink] = {}  # by node name: what is connected now, never durable
        self.link_ids = itertools.count(1)
