"""The run service's frames at the controller's end (PRD E.1).

Of P.3 they pass the first two steps alone: the envelope is read, and a text frame of a stale link is
dropped before anything more of it is read. Neither kind is looked at when the connection it came on is not
the installation's current one (``ralphd.dist.controller.links``). A data frame has no link id: it belongs
to the connection it came on, and is dropped unless that connection is the installation's welcomed link. Neither kind is numbered,
acknowledged, evidence or subject to the stop or a hold, takes the ledger lock or changes durable state
[``service_changes_nothing``].

Each goes to the call it names (``ralphd.dist.protocol.calls``): one for a call that is over is dropped,
and one for a call never opened on the link, or that does not decode, ends the link. A data frame and an
ending are entered in the link's credit account first (``ralphd.dist.controller.credit``), where a data
frame past its call's credit ends the link too.
"""

from __future__ import annotations

from typing import Any

from ralphd.dist.controller import assignments
from ralphd.dist.controller.controller import Controller, of_current_connection
from ralphd.dist.controller.ledger import Ledger
from ralphd.dist.protocol import calls, codec, frames, seam


def is_welcomed(controller: Controller, installation: str, connection: Any) -> bool:
    """Whether a data frame of `connection` is, at this moment, one of the welcomed link of
    `installation`: the connection is what says whose it is."""
    link = controller.links.get(installation)
    return link is not None and link.eligible and of_current_connection(controller, installation, connection)


def take_text(controller: Controller, ledger: Ledger, node: str, installation: str, message: str) -> bool:
    """One text frame of the run service from `installation`, named `node`; false when the link has to end."""
    if not seam.enabled("service_changes_nothing"):
        assignments.receive_frame(controller, ledger, node, installation, message)  # as P.3 judges a frame
    link = controller.links.get(installation)
    if link is None or frames.is_superseded(message, link=link.link, attempt=link.attempt):
        return True
    try:
        frame = frames.decode_frame(message, sender=frames.WORKER)
        if frame.type in ("end", "error"):
            link.credit.ended(frame["call"])
        link.calls.take(frame["call"], frame)
    except (codec.CodecError, frames.FrameRefusal, calls.CallError):
        return False
    return True


def take_data(controller: Controller, installation: str, connection: Any, message: bytes) -> bool:
    """One data frame that came on `connection`; false when the link has to end."""
    if not is_welcomed(controller, installation, connection):
        return True
    link = controller.links[installation]
    try:
        call, body = frames.decode_data(message)
        if link.credit.received(call):
            link.calls.take(call, body)
    except (codec.CodecError, calls.CallError):
        return False
    return True
