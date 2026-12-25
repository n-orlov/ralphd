"""The nominated transition of a guard's witness (PRD F.2): which guards were asked while it ran.

A witness makes the one action whose decision it nominates inside `transition()`. A disabled run of
it counts as a kill only if the guard was asked there, not merely somewhere in the scenario.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from ralphd.dist.protocol import seam

_asked: set[str] = set()


def reset() -> None:
    _asked.clear()


def asked() -> frozenset[str]:
    """The guards asked inside a `transition()` since the last reset."""
    return frozenset(_asked)


@contextmanager
def transition() -> Iterator[None]:
    before = seam.hits()
    try:
        yield
    finally:
        _asked.update(guard for guard, count in seam.hits().items() if count > before.get(guard, 0))
