"""The receiver's end of link order (PRD P.11).

Numbered frames are applied in number order, *h*+1 next, *h* being the last one applied. A higher one
is kept until the gap fills; one at or below *h*, or one kept already, is a repeat that must be byte
for byte what arrived first, else the link has to end [``link_order``]. `Inbound` is one link's, at
either end: it is made with the link and lost with it.
"""

from __future__ import annotations

import hashlib

from ralphd.dist.protocol import seam


class LinkOrderBroken(Exception):
    """A number arrived again with other bytes: the link cannot be trusted and ends."""


class Inbound:
    def __init__(self) -> None:
        self.applied = 0  # h
        self._kept: dict[int, str] = {}  # arrived and not yet applied
        self._digests: dict[int, bytes] = {}  # of the first arrival of each number
        self._dispositions: dict[int, str] = {}  # what was said of each applied one

    def offer(self, number: int, message: str) -> str | None:
        """Take one arrived frame. The disposition to acknowledge again when it repeats an applied
        one, else None. `LinkOrderBroken` when the number came before with other bytes."""
        if not seam.enabled("link_order"):
            self._kept[number] = message  # disabled, frames apply as they arrive
            return None
        digest = hashlib.sha256(message.encode("utf-8")).digest()
        if self._digests.setdefault(number, digest) != digest:
            raise LinkOrderBroken(f"number {number} arrived again with other bytes")
        if number <= self.applied:
            return self._dispositions.get(number)
        self._kept[number] = message
        return None

    def next(self) -> tuple[int, str] | None:
        """The frame to apply now, None while the next one is missing."""
        if not self._kept:
            return None
        number = self.applied + 1 if seam.enabled("link_order") else min(self._kept)
        message = self._kept.get(number)
        return None if message is None else (number, message)

    def done(self, number: int, disposition: str) -> None:
        """The frame `number` was applied or refused: the order moves past it."""
        self._kept.pop(number, None)
        self._dispositions[number] = disposition
        self.applied = max(self.applied, number)

    @property
    def missing(self) -> int | None:
        """The first number not yet here while a later one is kept."""
        first = self.applied + 1
        return first if self._kept and first not in self._kept else None
