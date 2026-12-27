"""A call of the run service at the worker (PRD E.1, E.2): the credit it may send on, what waits to be
sent, and its one ending.

The head, data, marks and ending of a call wait in one queue and keep their order; only data needs
credit. **A call ends once, by one answer** [``call_ends_once``]: the first of `end`, `error` and the
answer to a `cancel` that is decided wins. A `cancel` throws away the data and marks not yet sent, so
nothing that waits for credit holds back the answer: an ending already decided is the answer, and goes
at once.

`ServedCalls` is what the link's writer (``ralphd.dist.protocol.writer``) takes the frames from: the
calls with a frame ready take turns. The data frame that completes the length its head announced, or
the head of an empty body, waits until the ending is decided and is one turn with it, and the answer to
a `cancel` goes ahead of every queue [``endings_do_not_queue``].
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping
from typing import Any

from ralphd.dist.protocol import calls, frames, seam

CANCELLED = "cancelled"  # the reason of the `error` that answers a cancel
ENDINGS: tuple[str, ...] = ("end", "error")


class ServedCall:
    def __init__(
        self,
        call: int,
        *,
        ready: Callable[[], None] = lambda: None,
        cancelling: Callable[[ServedCall], None] = lambda call: None,
    ) -> None:
        """`ready` is told when a frame may have become ready, `cancelling` when a `cancel` came."""
        self.call = call
        self._ready = ready
        self._cancelling = cancelling
        # what reads for the call (``ralphd.dist.worker.reading``): told of credit and of a frame taken,
        # and to stop
        self.moved: Callable[[], None] = lambda: None
        self.stopped: Callable[[], None] = lambda: None
        self.length: int | None = None  # the length of the body, as its head announces it
        self.body = 0  # bytes of it handed over
        self.credit = 0  # data frames that may still be sent
        self.ending: str | None = None  # the type of the ending decided
        self.cancelled = False
        # what waits for the writer: each a frame's type and its fields, or ``data`` and its body
        self._queue: deque[tuple[str, Any]] = deque()

    def take(self, frame: frames.Frame) -> None:
        """The controller's `grant` or `cancel` of this call."""
        if frame.type == "grant":
            self.credit += frame["credit"]
            self.moved()
            self._ready()
        elif frame.type == "cancel":
            self.cancel()

    def head(self, length: int | None, about: dict[str, Any]) -> None:
        self.length = length
        self._add("head", {"length": length, "about": about})

    def data(self, body: bytes) -> None:
        self._add("data", body)

    def mark(self, cursor: str, complete: int | None) -> None:
        """At most one mark of a call waits: this one takes the place of an earlier one."""
        self._queue = deque(one for one in self._queue if one[0] != "mark")
        self._add("mark", {"cursor": cursor, "complete": complete})

    def end(self) -> None:
        self._decide("end", {})

    def error(self, reason: str) -> None:
        self._decide("error", {"reason": reason})

    def cancel(self) -> None:
        """Drop what is not sent of the body, and answer: with the ending already decided, if one is."""
        self.cancelled = True
        self.stopped()
        self._queue = deque(one for one in self._queue if one[0] not in ("data", "mark"))
        self._decide("error", {"reason": CANCELLED})
        self._cancelling(self)
        self._ready()  # an ending decided earlier, which waited behind that data, is the answer now

    @property
    def waiting(self) -> bool:
        """Whether any frame of the call is left to send."""
        return bool(self._queue)

    def pop(self) -> tuple[str, Any] | None:
        """The call's next frame, which the caller now hands to the socket; None while nothing waits,
        or the next is data without credit."""
        if not self._queue or (self._queue[0][0] == "data" and not self.credit):
            return None
        kind, what = self._queue.popleft()
        if kind == "data":
            self.credit -= 1
            self.body += len(what)
            self.moved()
        return kind, what

    @property
    def holds_data(self) -> bool:
        """Whether a data frame waits to be sent."""
        return any(kind == "data" for kind, _ in self._queue)

    @property
    def wants(self) -> bool:
        """Whether the call has credit for a data frame and none waits to be sent."""
        return self.credit > 0 and not self.holds_data

    @property
    def ready(self) -> bool:
        """Whether the writer may give the call a turn now: it has a frame, not data without credit,
        and not the body's last one before the ending that goes with it is decided."""
        if not self._queue:
            return False
        kind, what = self._queue[0]
        if kind == "data" and not self.credit:
            return False
        if len(self._queue) == 1 and self.ending is None and self._completes(kind, what):
            return not seam.enabled("endings_do_not_queue")
        return True

    def turn(self) -> list[tuple[str, Any]]:
        """The frames of this call's turn: the next one, and the ending with it when it is the body's
        last [``endings_do_not_queue``]. Call it only when `ready`."""
        completes = self._completes(*self._queue[0])
        taken = [self.pop()]
        if completes and self._queue and self._queue[0][0] in ENDINGS and seam.enabled("endings_do_not_queue"):
            taken.append(self.pop())
        return taken

    def _completes(self, kind: str, what: Any) -> bool:
        """Whether this queued frame, sent next, completes a finite body: its last data frame, or the
        head of an empty one."""
        if self.length is None or kind not in ("head", "data"):
            return False
        return self.body + (len(what) if kind == "data" else 0) >= self.length

    def _add(self, kind: str, what: Any) -> None:
        if self.ending is None and not self.cancelled:
            self._queue.append((kind, what))
            self._ready()

    def _decide(self, ending: str, fields: dict[str, Any]) -> None:
        if self.ending is not None and seam.enabled("call_ends_once"):
            return
        self.ending = ending
        self._queue.append((ending, fields))
        self._ready()


class ServedCalls:
    """The calls of one link that have not sent their ending, as its writer takes their frames."""

    def __init__(self, table: calls.Calls, envelope: Callable[[], Mapping[str, int]]) -> None:
        """`table` is the link's call ids, `envelope()` the link id and attempt of its text frames."""
        self.table = table
        self.envelope = envelope
        self.wake: Callable[[], None] = lambda: None  # the writer's
        self._calls: dict[ServedCall, None] = {}  # in the order of their turns
        self._cancelled: deque[ServedCall] = deque()  # in the order their cancels came

    def __len__(self) -> int:
        return len(self._calls)

    def add(self, call: int) -> ServedCall:
        """The call the controller opened as `call`."""
        served = ServedCall(call, ready=lambda: self.wake(), cancelling=self._cancelled.append)
        self._calls[served] = None
        return served

    def close(self) -> None:
        """The link is over: nothing is read for its calls any more."""
        for served in list(self._calls):
            served.stopped()

    def urgent(self) -> list[str | bytes] | None:
        """What answers the next `cancel`, which goes ahead of every queue [``endings_do_not_queue``]."""
        if not seam.enabled("endings_do_not_queue"):
            return None
        while self._cancelled:
            served = self._cancelled.popleft()
            if served in self._calls and served.ready:
                taken = []
                while served.ready:
                    taken += served.turn()
                return self._hand(served, taken)
        return None

    def turn(self) -> list[str | bytes] | None:
        """The turn of the next call with a frame ready, which then waits behind the others."""
        for served in self._calls:
            if served.ready:
                break
        else:
            return None
        self._calls[served] = self._calls.pop(served)
        return self._hand(served, served.turn())

    def _hand(self, served: ServedCall, taken: list[tuple[str, Any]]) -> list[str | bytes]:
        """The frames as they go to the socket. A call whose ending goes is over."""
        if served.ending is not None and not served.waiting:
            self._calls.pop(served, None)
            self.table.over(served.call)
        envelope = self.envelope()
        return [
            frames.encode_data(served.call, what)
            if kind == "data"
            else frames.encode_frame(kind, **envelope, call=served.call, **what).decode()
            for kind, what in taken
        ]
