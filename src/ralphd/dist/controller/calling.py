"""The run service's calls at the controller (PRD E.1, E.2): each one's lifetime, its deadlines and its
disposal.

A call takes a place in its link's account (``ralphd.dist.controller.credit``) and waits for the writer
(``ralphd.dist.protocol.writer``): the calls with a frame to send take turns (`LinkCalls.turn`), a
waiting cancel ahead of them (`LinkCalls.urgent`), and `Call.hand` gives the frame as it goes to the
socket. Its id is given then, and so its `open` waiting there is disposed of without one.

At most one deadline of a call runs at a time, on the controller's clock, each of them the call limit
long:

* **open**, from taking its place until the `open` is handed to the socket
  [``unsent_open_is_bounded``];
* **head**, from then until the head comes;
* **body**, of a finite body, while credit that was sent is outstanding: anew at each data frame, and
  when the credit sent goes from none to some, never at a top-up. A follower's body is under it too while
  more is to come: from its head, or from data that followed a `mark`, until the next `mark`, which says
  that all there is for now was sent. A follower that waits for growth is under none;
* **ending**, from the last byte the head announced, or the head of an empty body, until `end` or
  `error` [``cancel_is_bounded``];
* **cancel**, from when the `cancel` is handed to the socket until `end` or `error`
  [``cancel_is_bounded``].

A missed open, head or body deadline gives the call up, and its client is told ``worker_silent``. A
missed ending or cancel ends the link (`LinkCalls.overdue`). A follower's head announces no length, so it
has no ending deadline.

A call that is given up is disposed of in one step [``abandoned_call_is_disposed``], whatever its state:
an `open` not yet handed over is removed with its place and credit, a live call gets one `cancel` and
keeps its place until the first ending or the loss of the link, and of a call whose ending has come only
the buffer is left to drop.

What the client is told (`Call.outcome`) is decided once: the first of the worker's ending, a missed
deadline, the loss of the link and the client's leaving.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Mapping
from functools import partial
from typing import Any

from ralphd.dist.controller import config, credit
from ralphd.dist.protocol import frames, seam
from ralphd.dist.protocol.clock import Clock, Timer

END = "end"
WORKER_SILENT = "worker_silent"
LINK_LOST = "link_lost"
LEFT = "left"  # the client is gone, and is told nothing

# why a missed deadline ends the link
ENDING_OVERDUE = "ending_overdue"
CANCEL_UNANSWERED = "cancel_unanswered"


class Call:
    """One call or stream, and what its client is given of it."""

    def __init__(
        self, service: LinkCalls, charge: credit.Charge, operation: str, arguments: Mapping[str, Any]
    ) -> None:
        self.service = service
        self.charge = charge
        self.operation = operation
        self.arguments = arguments
        self.id: int | None = None  # once the `open` is handed to the socket
        self.head: frames.Frame | None = None
        self.mark: frames.Frame | None = None  # the latest one
        self.data: deque[bytes] = deque()  # received and not yet taken
        self.received = 0  # bytes of the body that have come
        self.caught_up = False  # a follower's `mark` came, and no data since
        self.ended = False  # its `end` or `error` is received
        self.given_up = False
        self.cancel_waits = False  # a `cancel` waits for the writer
        self.outcome: str | None = None
        self.changed = asyncio.Event()  # set whenever the client has something new to see
        self._timer: Timer | None = None

    # -- the client's side -------------------------------------------------------------------------

    def take(self) -> bytes | None:
        """The next data frame's body, which the client's socket takes now; its credit is free again."""
        if not self.data:
            return None
        body = self.data.popleft()
        self.service.credit.taken(self.charge)
        self.service.settle(self)
        return body

    def takes(self, taking: bool) -> None:
        """Whether the client's socket takes data."""
        self.service.credit.takes(self.charge, taking)

    def leave(self) -> None:
        """The client is gone, or wants no more of this call."""
        self._dispose(LEFT)

    # -- the worker's frames -----------------------------------------------------------------------

    def receive(self, what: frames.Frame | bytes) -> None:
        """One frame of the call: a decoded text frame, or the body of a data frame."""
        if isinstance(what, bytes):
            self._data(what)
        elif what.type in ("end", "error"):
            self._ending(what)
        elif what.type == "head":
            self._head(what)
        elif what.type == "mark" and not self.given_up:
            self.mark = what
            self.caught_up = True
            self._progress()
            self.changed.set()

    def _head(self, head: frames.Frame) -> None:
        if self.given_up or self.ended or self.head is not None:
            return
        self.head = head
        self._disarm()
        self._progress()
        self.changed.set()

    def _data(self, body: bytes) -> None:
        if self.given_up:
            return
        self.data.append(body)
        self.mark = None  # data came after it, so there was more: a later mark says when there is none
        self.caught_up = False
        self.received += len(body)
        self._progress()
        self.changed.set()

    def _progress(self) -> None:
        """The head, a data frame or a mark has come: which deadline the body is under from here."""
        if self.head is None or self.ended:  # no head yet: its deadline stands
            return
        length = self.head["length"]
        if length is not None and self.received >= length:
            self._arm(ENDING_OVERDUE)
        elif self.charge.sent and self._awaits_data():
            self._arm("body")
        else:
            self._disarm()

    def _awaits_data(self) -> bool:
        """Whether the head has come and more is to come: of a finite body not all the bytes it
        announced, of a follower's all but what a `mark` says is all for now."""
        if self.head is None:
            return False
        length = self.head["length"]
        return not self.caught_up if length is None else self.received < length

    def _ending(self, frame: frames.Frame) -> None:
        if self.ended:
            return
        self.ended = True
        self.cancel_waits = False  # this ending answers a cancel, sent or not
        self._disarm()
        assert self.id is not None
        self.service.link.calls.over(self.id)
        if self.outcome is None:
            self.outcome = END if frame.type == "end" else frame["reason"]
        self.service.settle(self)
        self.changed.set()

    # -- the writer's side -------------------------------------------------------------------------

    @property
    def ready(self) -> bool:
        """Whether a frame of this call waits for the writer."""
        if self.ended:
            return False
        if self.id is None:
            return not self.given_up
        return self.cancel_waits or self.charge.unsent > 0

    def hand(self) -> str | None:
        """The waiting frame, which the caller now hands to the socket: the `open`, then a `grant` or
        the `cancel`. None when nothing waits."""
        if not self.ready:
            return None
        link = self.service.link
        envelope = {"link": link.link, "attempt": link.attempt}
        if self.id is None:
            self.id = link.calls.issue(self.receive)
            self.service.credit.opened(self.charge, self.id)
            self._arm("head")
            return frames.encode_frame(
                "open", **envelope, call=self.id, operation=self.operation, arguments=dict(self.arguments),
                budget=config.disk_budget(self.service.limit),
            ).decode()
        if self.cancel_waits:
            self.cancel_waits = False
            self._arm(CANCEL_UNANSWERED)
            return frames.encode_frame("cancel", **envelope, call=self.id).decode()
        outstanding = self.charge.sent
        granted = self.service.credit.grant(self.charge)
        if not outstanding and self._awaits_data():
            self._arm("body")  # credit is out again
        return frames.encode_frame("grant", **envelope, call=self.id, credit=granted).decode()

    # -- deadlines and disposal --------------------------------------------------------------------

    def _arm(self, deadline: str) -> None:
        self._disarm()
        self._timer = self.service.clock.call_later(self.service.limit, partial(self._due, deadline))

    def _disarm(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _due(self, deadline: str) -> None:
        self._timer = None
        if deadline in (ENDING_OVERDUE, CANCEL_UNANSWERED):
            if seam.enabled("cancel_is_bounded"):
                self.service.overdue(deadline)
        elif deadline != "open" or seam.enabled("unsent_open_is_bounded"):
            self._dispose(WORKER_SILENT)

    def _dispose(self, outcome: str) -> None:
        """Give the call up: the one decision, whatever state it is in."""
        if self.given_up:
            return
        self.given_up = True
        if self.outcome is None:
            self.outcome = outcome
        self._disarm()
        self.data.clear()
        self.mark = None
        self.changed.set()
        if not seam.enabled("abandoned_call_is_disposed"):
            return
        self.cancel_waits = self.service.credit.give_up(self.charge)
        self.service.settle(self)
        if self.cancel_waits:
            self.service.cancelling(self)

    def lost(self) -> None:
        """The link is lost. A call with its ending keeps what it received for its client; any other
        has failed, and what it holds is dropped."""
        self._disarm()
        self.cancel_waits = False
        if not self.ended:
            if self.outcome is None:
                self.outcome = LINK_LOST
            self.data.clear()
            self.mark = None
            self.service.credit.give_up(self.charge)
            self.ended = True
        self.changed.set()


class LinkCalls:
    """The calls of one link that hold a place."""

    def __init__(
        self, link: Any, *, clock: Clock, limit: float, overdue: Callable[[str], None]
    ) -> None:
        """`link` is the node's (``controller.NodeLink``), with its table of call ids and its credit
        account. `limit` is the call limit in seconds, and `overdue(reason)` ends the link."""
        self.link = link
        self.clock = clock
        self.limit = limit
        self.overdue = overdue
        self._calls: dict[Call, None] = {}  # in the order of their turns
        self._cancels: deque[Call] = deque()  # those given up with a `cancel` to send, in that order
        self.wake: Callable[[], None] = lambda: None  # the writer's: a frame may have become ready
        link.credit.granted = lambda: self.wake()

    @property
    def credit(self) -> credit.Account:
        return self.link.credit

    def __len__(self) -> int:
        return len(self._calls)

    def open(self, operation: str, arguments: Mapping[str, Any]) -> Call:
        """A call that waits to be opened; refused ``busy`` when every place is taken."""
        call = Call(self, self.credit.open(), operation, arguments)
        self._calls[call] = None
        call._arm("open")
        self.wake()
        return call

    def ready(self) -> list[Call]:
        """The calls with a frame that waits for the writer, in the order of their turns."""
        return [call for call in self._calls if call.ready]

    def cancelling(self, call: Call) -> None:
        """A `cancel` of `call` waits for the writer."""
        self._cancels.append(call)
        self.wake()

    def urgent(self) -> list[str] | None:
        """The next waiting `cancel`, which goes ahead of every queue [``endings_do_not_queue``]."""
        if not seam.enabled("endings_do_not_queue"):
            return None
        while self._cancels:
            call = self._cancels.popleft()
            if call.cancel_waits:  # else its ending came, and nothing is left to cancel
                return [call.hand()]
        return None

    def turn(self) -> list[str] | None:
        """One frame of the call whose turn it is, which then waits behind the others."""
        for call in self._calls:
            if call.ready:
                break
        else:
            return None
        self._calls[call] = self._calls.pop(call)
        return [call.hand()]

    def settle(self, call: Call) -> None:
        """Forget `call` once it holds no place: its client keeps what it needs."""
        if not self.credit.holds(call.charge):
            self._calls.pop(call, None)

    def lose(self) -> None:
        """The link is lost: every deadline stops and every call without its ending has failed."""
        for call in list(self._calls):
            unended = not call.ended
            call.lost()
            if unended:  # nothing of it is left for a client to take
                del self._calls[call]
