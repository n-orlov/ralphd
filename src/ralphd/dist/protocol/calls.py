"""The calls of one link (PRD E.1): what each end knows of the run service's call ids.

The ids rise by one within a link. The controller gives one as it hands the call's `open` to the socket
(`Calls.issue`), and the worker takes the same from the `open` (`Calls.opened`). So the highest one
tells a call that is over from one that never was. A link's calls die with it: a new link starts from
an empty table.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

# what takes the further frames of one call: the decoded text frames, and at the controller each data
# frame's body as bytes
Take = Callable[[Any], None]


class CallError(Exception):
    """A frame of a call never opened on the link, or an `open` out of turn: the link ends."""


class Calls:
    def __init__(self) -> None:
        self.issued = 0  # the highest id of this link
        self._open: dict[int, Take] = {}

    def issue(self, take: Take) -> int:
        """The next call's id; `take` is given its frames until it is `over`."""
        self.issued += 1
        self._open[self.issued] = take
        return self.issued

    def opened(self, call: int, take: Take) -> None:
        """The call the peer opened as `call`, which has to be the next."""
        if call != self.issued + 1:
            raise CallError(f"call {call} is opened after call {self.issued}")
        self.issue(take)

    def over(self, call: int) -> None:
        """The call is over: what still comes for it is dropped."""
        self._open.pop(call, None)

    def take(self, call: int, what: Any) -> None:
        """One frame of call `call`: given to the call while it is open and dropped once it is over."""
        if not 0 < call <= self.issued:
            raise CallError(f"call {call} was never opened on this link")
        if (take := self._open.get(call)) is not None:
            take(what)
