"""The worker: the one object `python -m ralphd.dist.worker` builds and a test composes.

Its constructor is half of the composition root (PRD Decision 2): everything the worker touches
outside its own process is handed in by name, so `__main__` wires the real parts and a test the fakes.
"""

from __future__ import annotations

from ralphd.dist.protocol.clock import Clock


class Worker:
    def __init__(self, *, clock: Clock) -> None:
        """`clock` times every deadline and interval of this worker, its reconnect backoff included.
        It has no default, so a composition that forgets it fails instead of running on real time."""
        self.clock = clock
