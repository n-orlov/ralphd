"""``join``'s exchange with the controller (PRD C.4): which key is offered, and what becomes of it.

The key offered is the candidate if there is one, else the current key. A candidate is written first
when there is neither, and for a rotation when there is none; one already there is kept, never made
anew, so a rotation left unfinished is the one that is finished. `enrolled` makes a candidate that was
offered current. ``key_not_acceptable`` says the key offered is dead: a new candidate is written, over
the dead one if that was one [``dead_candidate_replaced``], and offered with the same token. Any other
refusal, a controller of another catalogue and a link that is lost end it with every key kept, so that
``join`` run again goes on from there.

`ralphd.dist.worker.start` makes the checks of a start, holding the worker's lock, before this runs.
"""

from __future__ import annotations

import ssl

from ralphd.dist.protocol import seam, transport
from ralphd.dist.protocol.clock import Clock
from ralphd.dist.worker import keys
from ralphd.dist.worker.link import OtherCatalogue, SocketLink
from ralphd.dist.worker.session import Unacceptable

KEY_NOT_ACCEPTABLE = "key_not_acceptable"  # the controller's refusal of a dead key
CATALOGUE_MISMATCH = "catalogue_mismatch"
LINK_LOST = "link_lost"
KEPT = "every key is kept"


class Refused(Exception):
    """The node did not enrol; `reason` is the stable word for why, the controller's where it gave one."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


async def _offer(
    config: dict, context: ssl.SSLContext | None, clock: Clock, **enrolment
) -> str | None:
    """One connection's enrolment: ``None`` when the controller said `enrolled`, else its refusal."""
    link = SocketLink(clock=clock, deadline=config["heartbeat_deadline"], attempt=0, context=context)
    try:
        await link.open(config["controller_url"])
        await link.enrol(node=config["node"], **enrolment)
    except OtherCatalogue as exc:
        raise Refused(CATALOGUE_MISMATCH, f"{exc}: the token is not sent; {KEPT}") from None
    except transport.TransportRefusal as exc:
        raise Refused(exc.reason, f"{exc.detail}; {KEPT}") from None
    except (Unacceptable, *transport.LINK_ERRORS) as exc:
        if (reason := transport.refusal_reason(exc)) is not None:
            return reason
        raise Refused(
            LINK_LOST, f"the link ended before the controller answered ({exc}); {KEPT}: run join again"
        ) from None
    finally:
        link.abort()
    return None


async def enrol(
    config: dict,
    *,
    identity: str,
    bound: str | None,
    token: str,
    catalogue: str,
    rotate: bool,
    context: ssl.SSLContext | None,
    clock: Clock,
) -> str:
    """Enrol this installation with `token`, which names `catalogue`, and say what was done. `bound`
    is the catalogue the worker is bound to, if it is."""
    state_dir = config["state_dir"]
    current, candidate = keys.pair(state_dir)
    left = candidate if rotate and current is not None else None  # of a rotation that was interrupted
    if candidate is None and (current is None or rotate):
        candidate = keys.new_candidate(state_dir)
    replaced = False
    while True:
        key = candidate or current
        reason = await _offer(
            config, context, clock, identity=identity, key=key, token=token, catalogue=catalogue, bound=bound
        )
        if reason is None:
            break
        if reason != KEY_NOT_ACCEPTABLE or replaced:
            raise Refused(reason, f"the controller refused the enrolment; {KEPT}")
        replaced = True  # a key just made cannot be dead too
        if candidate is None or seam.enabled("dead_candidate_replaced"):
            candidate = keys.new_candidate(state_dir)
    keys.promote(state_dir, key)
    if left is not None and key is left:
        return "enrolled: the rotation that was left unfinished is finished, with the candidate key it left"
    if candidate is None:
        return "enrolled with the current key"
    return "enrolled: the candidate key is now the current one"
