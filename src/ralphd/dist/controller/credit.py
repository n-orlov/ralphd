"""The run service's credit and its clients (PRD E.2), at the controller.

Credit is counted in whole data frames. A link has a pool of them and as many places for calls and
streams as `places`; the worker sends nothing it has no credit for. One frame of the pool is set aside
for each place, open or not [``credit_reserved_per_call``], and only the rest is lent, in equal shares to
the calls whose client is taking data. Nothing granted is taken back, so a share that shrinks does so as
frames return.

The account balances at every step [``credit_conserved``]: free, plus granted and not yet received, plus
received and not yet taken by the client's socket, is the pool. A frame past its call's credit ends the
link [``credit_bounds_sender``]. A call ends in two steps [``credit_freed_when_consumed``]: its ending
takes back the credit it has not used, and the frames received stay charged, and its place taken, until
the client has taken them or the controller drops them.

The account decides each grant as credit returns. What it has granted waits, one number for each call,
until `Account.grant` hands it to the socket.

Past the places of a link, or past the clients of a controller, a request is refused ``busy`` (503).
"""

from __future__ import annotations

from ralphd.dist import admin
from ralphd.dist.protocol import calls, seam

BUSY = "busy"


class Excess(calls.CallError):
    """A data frame past its call's credit: the link ends."""


class Charge:
    """One call's place in its link's account, and the frames of the pool that are its own."""

    def __init__(self) -> None:
        self.call: int | None = None  # the id, once the `open` is handed to the socket
        self.taking = True  # whether its client's socket takes data
        self.unsent = 0  # granted, the grant not yet handed to the socket
        self.sent = 0  # granted and handed to the socket, the frames not yet received
        self.held = 0  # received and not yet taken by the client's socket
        self.ended = False  # its ending is received, or its link is lost
        self.cancelled = False  # given up with no ending yet

    @property
    def holding(self) -> int:
        return self.unsent + self.sent + self.held

    @property
    def live(self) -> bool:
        """Whether it may be granted more."""
        return not (self.ended or self.cancelled)


class Account:
    """The credit of one link: `pool` frames and `places` calls, the pool at least twice the places."""

    def __init__(self, places: int, pool: int) -> None:
        self.places = places
        self.pool = pool
        self.free = pool
        self._charges: dict[Charge, None] = {}  # those that hold a place, in the order they took it
        self._by_id: dict[int, Charge] = {}

    @property
    def taken_places(self) -> int:
        return len(self._charges)

    @property
    def unreceived(self) -> int:
        """Frames granted and not yet received."""
        return sum(charge.unsent + charge.sent for charge in self._charges)

    @property
    def untaken(self) -> int:
        """Frames received and not yet taken by a client's socket."""
        return sum(charge.held for charge in self._charges)

    def open(self) -> Charge:
        """A place for one more call, its first grant waiting; refused when every place is taken."""
        if len(self._charges) >= self.places:
            raise admin.Refused(BUSY, f"all {self.places} calls of the link are taken")
        charge = Charge()
        self._charges[charge] = None
        self._lend()
        return charge

    def opened(self, charge: Charge, call: int) -> None:
        """The call's `open` is handed to the socket, as call `call`."""
        charge.call = call
        self._by_id[call] = charge

    def grant(self, charge: Charge) -> int:
        """The credit waiting for `charge`'s call, which the caller now hands to the socket: none before
        its `open` is."""
        if charge.call is None:
            return 0
        granted, charge.unsent = charge.unsent, 0
        charge.sent += granted
        return granted

    def received(self, call: int) -> bool:
        """One data frame of call `call` has come. Whether it is the client's to have: one of a call given
        up is dropped, and so is one behind the call's ending."""
        charge = self._by_id.get(call)
        if charge is None:
            return True  # not the account's: the link's table of calls judges it
        if charge.ended:
            return False
        if charge.sent:
            charge.sent -= 1
        elif seam.enabled("credit_bounds_sender"):
            raise Excess(f"a data frame of call {call} past its credit")
        else:
            self.free -= 1
        if charge.cancelled:
            self.free += 1
            self._lend()
            return False
        if seam.enabled("credit_conserved"):
            charge.held += 1  # it is free again only when the client has taken it
        else:
            self.free += 1
        return True

    def taken(self, charge: Charge, frames: int = 1) -> None:
        """The client's socket has taken `frames` of what was received. What was dropped is free already."""
        frames = min(frames, charge.held)
        charge.held -= frames
        self.free += frames
        if charge.ended and not charge.held and charge in self._charges:
            self._release(charge)
        self._lend()

    def takes(self, charge: Charge, taking: bool) -> None:
        """Whether `charge`'s client takes data, which is what a share of the lent half is for."""
        charge.taking = taking
        self._lend()

    def ended(self, call: int) -> None:
        """The worker's `end` or `error` of call `call`: no more data comes."""
        charge = self._by_id.get(call)
        if charge is not None and not charge.ended:
            self._end(charge)
            self._lend()

    def give_up(self, charge: Charge) -> bool:
        """The call is given up: what is buffered is dropped, and so is the grant not yet handed over.
        Whether a `cancel` is to be sent: its place and the credit sent then stay charged until the
        call's ending or the link's loss. Otherwise the place is free at once."""
        if charge not in self._charges or charge.cancelled:
            return False
        cancel = charge.call is not None and not charge.ended
        if cancel:
            self.free += charge.unsent + charge.held
            charge.unsent = charge.held = 0
            charge.cancelled = True
        else:
            self._release(charge)
        self._lend()
        return cancel

    def lose(self) -> None:
        """The link is lost: no call gets more data. What was received stays charged until it is taken
        or dropped."""
        for charge in list(self._charges):
            if charge.call is None or charge.cancelled:  # nothing of it is a client's
                self._release(charge)
            elif not charge.ended:
                self._end(charge)

    def _end(self, charge: Charge) -> None:
        charge.ended = True
        self.free += charge.unsent + charge.sent
        charge.unsent = charge.sent = 0
        if not seam.enabled("credit_freed_when_consumed"):
            self.free += charge.held
            charge.held = 0
        if not charge.held:
            self._release(charge)

    def _release(self, charge: Charge) -> None:
        self.free += charge.holding
        charge.unsent = charge.sent = charge.held = 0
        charge.ended = True
        del self._charges[charge]
        if charge.call is not None:
            del self._by_id[charge.call]

    def _lend(self) -> None:
        """Top each call that may be granted more up to its share, those that hold least first."""
        live = [charge for charge in self._charges if charge.live]
        takers = sum(charge.taking for charge in live)
        share = (self.pool - self.places) // takers if takers else 0
        for charge in sorted(live, key=lambda charge: charge.holding):
            self._top_up(charge, share)

    def _top_up(self, charge: Charge, share: int) -> None:
        """Its own frame of the pool, and while its client takes data its share of what is lent."""
        wanted = 1 + (share if charge.taking else 0) - charge.holding
        room = self.free
        if seam.enabled("credit_reserved_per_call"):
            lent = sum(max(0, other.holding - 1) for other in self._charges)
            # what is left to lend, and the call's own frame if it holds none
            room = min(room, self.pool - self.places - lent + (charge.holding == 0))
        granted = max(0, min(wanted, room))
        charge.unsent += granted
        self.free -= granted


class Clients:
    """The run service's clients on one controller."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.count = 0

    def enter(self) -> None:
        """One more client; refused when the controller has its limit of them."""
        if self.count >= self.limit:
            raise admin.Refused(BUSY, f"the controller has its {self.limit} clients")
        self.count += 1

    def leave(self) -> None:
        self.count -= 1
