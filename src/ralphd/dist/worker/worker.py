"""The worker: the one object `python -m ralphd.dist.worker` builds and a test composes.

Its constructor is half of the composition root (PRD Decision 2): everything the worker touches
outside its own process is handed in by name, so `__main__` wires the real parts and a test the fakes.
"""

from __future__ import annotations

from ralphd.dist.protocol.clock import Clock
from ralphd.dist.worker.records import WorkerRecords


class Worker:
    def __init__(self, *, clock: Clock, store: WorkerRecords) -> None:
        """`clock` times every deadline and interval of this worker, its reconnect backoff included.
        It has no default, so a composition that forgets it fails instead of running on real time.
        `store` holds its durable records and carries their one serializer."""
        self.clock = clock
        self.store = store
