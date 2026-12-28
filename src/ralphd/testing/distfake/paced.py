"""The fake engine, emitting no more events than a file allows (PRD H.1, E.5).

A test says how far an engine may go by writing a count to the file (`allow`), at any time, also while
the engine's worker or the controller is away. An engine that has gone as far as it may takes its
commands meanwhile, and ends only once it is allowed all its events.

``python -m ralphd.testing.distfake.paced <free> <launch argument>`` runs one as a child process, its
file being ``allowed`` in its run directory. `free` is how many events it emits while there is none.
"""

from __future__ import annotations

import asyncio
import os
import sys
from typing import Any

from ralphd.dist.protocol import engine_records
from ralphd.dist.protocol.clock import SystemClock
from ralphd.testing.distfake import engine

ALLOWED_FILE = "allowed"


def allow(path: str | os.PathLike[str], count: int) -> None:
    """The engine that reads `path` may emit up to event `count`."""
    temporary = f"{os.fspath(path)}.new"
    with open(temporary, "w", encoding="ascii") as handle:
        handle.write(str(count))
    os.replace(temporary, path)


class Paced(engine.FakeEngine):
    """The fake engine, emitting no event past what the file at `allowed` says."""

    def __init__(self, allowed: str | os.PathLike[str], run_dir: str, *, free: int = 0, **launch: Any) -> None:
        super().__init__(run_dir, **launch)
        self.allowed = os.fspath(allowed)
        self.free = free

    def step(self) -> bool:
        try:
            with open(self.allowed, encoding="ascii") as handle:
                allowed = int(handle.read())
        except FileNotFoundError:
            allowed = self.free
        if allowed <= self.count < self.script.events and not self.at_barrier:
            return self._take_command()
        return super().step()


def main(argv: list[str]) -> int:
    free, argument = argv
    launch = engine_records.read_launch_argument(argument)
    run_dir = launch.pop("run_dir")
    paced = Paced(os.path.join(run_dir, ALLOWED_FILE), run_dir, free=int(free), clock=SystemClock(), **launch)
    return asyncio.run(paced.run())


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
