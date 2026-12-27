"""A call of the run service at the worker (PRD E.1, E.2): the credit it may send on, what waits to be
sent, and its one ending.

The head, data, marks and ending of a call wait in one queue and keep their order; only data needs
credit. **A call ends once, by one answer** [``call_ends_once``]: the first of `end`, `error` and the
answer to a `cancel` that is decided wins. A `cancel` throws away the data and marks not yet sent, so
nothing that waits for credit holds back the answer: an ending already decided is the answer, and goes
at once.
"""

from __future__ import annotations

from collections import deque
from typing import Any

from ralphd.dist.protocol import frames, seam

CANCELLED = "cancelled"  # the reason of the `error` that answers a cancel
ENDINGS: tuple[str, ...] = ("end", "error")


class ServedCall:
    def __init__(self, call: int) -> None:
        self.call = call
        self.credit = 0  # data frames that may still be sent
        self.ending: str | None = None  # the type of the ending decided
        self.cancelled = False
        # what waits for the writer: each a frame's type and its fields, or ``data`` and its body
        self._queue: deque[tuple[str, Any]] = deque()

    def take(self, frame: frames.Frame) -> None:
        """The controller's `grant` or `cancel` of this call."""
        if frame.type == "grant":
            self.credit += frame["credit"]
        elif frame.type == "cancel":
            self.cancel()

    def head(self, length: int | None, about: dict[str, Any]) -> None:
        self._add("head", {"length": length, "about": about})

    def data(self, body: bytes) -> None:
        self._add("data", body)

    def mark(self, cursor: str, complete: int | None) -> None:
        self._add("mark", {"cursor": cursor, "complete": complete})

    def end(self) -> None:
        self._decide("end", {})

    def error(self, reason: str) -> None:
        self._decide("error", {"reason": reason})

    def cancel(self) -> None:
        """Drop what is not sent of the body, and answer: with the ending already decided, if one is."""
        self.cancelled = True
        self._queue = deque(one for one in self._queue if one[0] not in ("data", "mark"))
        self._decide("error", {"reason": CANCELLED})

    def pop(self) -> tuple[str, Any] | None:
        """The next frame to send, which the caller now hands to the socket; None while nothing waits,
        or the next is data without credit."""
        if not self._queue or (self._queue[0][0] == "data" and not self.credit):
            return None
        if self._queue[0][0] == "data":
            self.credit -= 1
        return self._queue.popleft()

    def _add(self, kind: str, what: Any) -> None:
        if self.ending is None and not self.cancelled:
            self._queue.append((kind, what))

    def _decide(self, ending: str, fields: dict[str, Any]) -> None:
        if self.ending is not None and seam.enabled("call_ends_once"):
            return
        self.ending = ending
        self._queue.append((ending, fields))
