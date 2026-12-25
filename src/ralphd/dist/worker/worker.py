"""The worker: the one object `python -m ralphd.dist.worker` builds and a test composes.

Its constructor is half of the composition root (PRD Decision 2): everything the worker touches
outside its own process is handed in by name, so `__main__` wires the real parts and a test the fakes.
"""

from __future__ import annotations

import random
from collections.abc import Callable

from ralphd.dist.protocol.clock import Clock
from ralphd.dist.worker.records import WorkerRecords


class Worker:
    def __init__(self, *, clock: Clock, store: WorkerRecords, jitter: Callable[[], float] = random.random) -> None:
        """`clock` times every deadline and interval of this worker, its reconnect backoff included.
        It has no default, so a composition that forgets it fails instead of running on real time.
        `store` holds its durable records and carries their one serializer. `jitter` draws from
        [0, 1) the part of each reconnect backoff that is left off."""
        self.clock = clock
        self.store = store
        self.jitter = jitter
