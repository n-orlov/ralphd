"""The controller: the one object `python -m ralphd.dist.controller` builds and a test composes.

Its constructor is half of the composition root (PRD Decision 2): everything the controller touches
outside its own process is handed in by name, so `__main__` wires the real parts and a test the fakes.
"""

from __future__ import annotations

import asyncio
import itertools
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ralphd.dist.controller.calling import LinkCalls
from ralphd.dist.controller.config import CALL_LIMIT_FLOOR, LIMITS, STOP_TIMEOUT_DEFAULT
from ralphd.dist.controller.credit import Account, Clients
from ralphd.dist.controller.refusals import Refusals
from ralphd.dist.protocol import seam
from ralphd.dist.protocol.calls import Calls
from ralphd.dist.protocol.clock import Clock, Timer
from ralphd.dist.protocol.ordering import Inbound
from ralphd.dist.protocol.writer import Outbox

# seconds between retransmissions when the composition names no interval
RETRANSMIT_INTERVAL = 5
# seconds a command request waits for its answer before it is told ``pending``
REQUEST_TIMEOUT = 30
# the days an API token created without a life has, and the longest one it may be given
TOKEN_DEFAULT_DAYS = 90
TOKEN_MAX_DAYS = 365
# worker connections that may be without a `welcome` at once
MAX_UNWELCOMED = 64


@dataclass(frozen=True)
class Sent:
    """A numbered frame not yet acknowledged: its bytes and its send-time check (of a ledger view)."""

    text: str
    still: Callable[[Any], bool]


@dataclass
class NodeLink:
    """An installation's current link: its id and whether work may be given to it over it."""

    link: int
    eligible: bool
    attempt: int | None = None  # of the hello that opened it
    connection: Any = None
    installation: str | None = None  # of the hello that opened it: the machine at the other end (B.3)
    heard: float | None = None  # when the last frame came after the hello, on the clock
    # the clock's time of day when the last frame came that may change what is durable: none of the run service's
    heard_at: float | None = None
    contact: int = 0  # the second of the last contact with the node that the catalogue holds from this link
    numbered: int = 0  # the link number of the last numbered frame queued
    # the frames handed to this link, sent in the order they were queued
    outbox: Outbox = field(default_factory=Outbox)
    unacked: dict[int, Sent] = field(default_factory=dict)  # by link number
    timer: Timer | None = None  # of the next retransmission
    inbound: Inbound = field(default_factory=Inbound)  # the worker's numbered frames
    calls: Calls = field(default_factory=Calls)  # the run service's on this link
    # the run service's credit on this link: its frames and places
    credit: Account = field(default_factory=lambda: Account(LIMITS["link_max_calls"], LIMITS["link_credit_frames"]))
    service: LinkCalls | None = None  # the run service's calls, their deadlines and disposal
    node: str | None = None  # the name of the hello that opened it, for the disconnect history and the log


class Controller:
    def __init__(
        self,
        *,
        clock: Clock,
        retransmit_interval: float = RETRANSMIT_INTERVAL,
        request_timeout: float = REQUEST_TIMEOUT,
        token_default_days: int = TOKEN_DEFAULT_DAYS,
        token_max_days: int = TOKEN_MAX_DAYS,
        node_auth: str = "key",
        auth: str = "none",
        max_unwelcomed: int = MAX_UNWELCOMED,
        link_max_calls: int = LIMITS["link_max_calls"],
        link_credit_frames: int = LIMITS["link_credit_frames"],
        max_clients: int = LIMITS["max_clients"],
        download_stall: float = LIMITS["download_stall_timeout"],
        viewer_stall: float = LIMITS["viewer_stall_timeout"],
        call_limit: float = CALL_LIMIT_FLOOR,
        stop_timeout: int = STOP_TIMEOUT_DEFAULT,
    ) -> None:
        """`clock` times every deadline and interval of this controller and dates its link history.
        It has no default, so a composition that forgets it fails instead of running on real time.
        `retransmit_interval` is how often an unacknowledged numbered frame is sent again, and
        `request_timeout` how long a command request waits for its answer. `token_default_days` is the
        life of an API token created without one, `token_max_days` the longest it may be given. `node_auth`
        is the worker listener's mode: only under ``none`` does a node without a key open a link.
        `auth` is the mode of a client's credential (B.3): the start gives it from the configuration.
        `max_unwelcomed` bounds the worker connections that have no welcome yet. `link_max_calls`,
        `link_credit_frames` and `max_clients` are the run service's limits, and `call_limit` the seconds of each
        deadline of its calls. `stop_timeout` is the seconds an engine is given to end before it is killed,
        which every assignment a worker is sent says. A download whose client takes nothing for
        `download_stall` seconds is cut, and a stream's viewer
        whose socket takes none of what waits for it for `viewer_stall` seconds is dropped."""
        self.clock = clock
        self.stop_timeout = stop_timeout
        self.retransmit_interval = retransmit_interval
        self.request_timeout = request_timeout
        self.token_default_days = token_default_days
        self.token_max_days = token_max_days
        self.node_auth = node_auth
        self.auth = auth
        self.max_unwelcomed = max_unwelcomed
        # the run service's limits (E.2): each link's account, and the controller's clients
        self.link_max_calls = link_max_calls
        self.link_credit_frames = link_credit_frames
        self.clients = Clients(max_clients)
        self.call_limit = call_limit
        self.download_stall = download_stall
        self.viewer_stall = viewer_stall
        # each worker connection that has no welcome yet, with its deadline
        self.unwelcomed: dict[Any, Any] = {}
        # connection without a welcome -> the id of the key its opening proved, when it proved one
        self.proven: dict[Any, str] = {}
        # the requests waiting for a command's answer, by command id
        self.awaited: dict[str, list[asyncio.Future[None]]] = {}
        # by installation, never by name: what is connected now, never durable. A link not yet welcomed
        # is kept by its connection (`unwelcomed`, `proven`)
        self.links: dict[str, NodeLink] = {}
        # installation -> the time of day of the last frame of a link of its, of any kind; never durable
        self.heard: dict[str, float] = {}
        self.link_ids = itertools.count(1)
        self.refusals = Refusals(clock)  # what is counted of this minute's refusals, never durable

    def link_to(self, installation: str | None) -> NodeLink | None:
        """The link of `installation`, None for the installation of nothing. A name may have had others,
        and what is one machine's is never asked of another that bears its name (B.3, P.4.1)."""
        return None if installation is None else self.links.get(installation)


def of_current_connection(controller: Controller, installation: str, connection: Any) -> bool:
    """Whether a frame that came on `connection` is one of the current connection of `installation`. Of
    one that is not, nothing is looked at (P.4.1) [``current_connection_only``]. Data frames carry no
    link number, so the connection itself is what is compared."""
    link = controller.links.get(installation)
    if link is not None and link.connection is connection:
        return True
    return not seam.enabled("current_connection_only")
