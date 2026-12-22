"""The controller's links (PRD P.7 step 1, P.11): which connection is each node's now.

A link gets its id from the controller. A `hello` that passes admission
(``ralphd.dist.controller.manifest_transition``) supersedes the node's live link, whose transport is
ended; a refused or dropped one supersedes nothing. A link that ends is written to the node's
disconnect history with its cause and the controller clock's time, and so is the refusal of an
unregistered name.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime
from typing import Any

from websockets.exceptions import ConnectionClosed, ConnectionClosedOK

from ralphd.dist.controller import assignments, manifest_transition
from ralphd.dist.controller.controller import Controller, NodeLink
from ralphd.dist.controller.ledger import Decision, Ledger, View, Write
from ralphd.dist.controller.manifest_transition import Admission
from ralphd.dist.protocol import frames, transport


def record_disconnect(controller: Controller, ledger: Ledger, node: str, link: int, cause: str) -> None:
    at = datetime.fromtimestamp(controller.clock.time(), UTC).isoformat()

    def decide(view: View) -> Decision:
        return Decision([
            Write("INSERT INTO node_disconnects (node, link, cause, at) VALUES (?, ?, ?, ?)", (node, link, cause, at))
        ])

    ledger.transition(decide)


def accept_hello(
    controller: Controller, ledger: Ledger, message: str | bytes, connection: Any
) -> tuple[Admission, int | None]:
    """Admit the first message of a connection and move the node's link as it calls for.

    Returns the admission and the new link's id when this connection is the node's link now. It is
    not eligible: that is the welcome's to grant.
    """
    admission = manifest_transition.apply_hello(ledger, message)
    if admission.reason == manifest_transition.NODE_UNKNOWN:
        record_disconnect(
            controller, ledger, admission.manifest["name"], next(controller.link_ids), "closed"
        )
    if not admission.supersedes:
        return admission, None
    node = admission.manifest["name"]
    link = next(controller.link_ids)
    old = controller.links.pop(node, None)
    if old is not None:
        if old.connection is not None:
            transport.abort(old.connection)
        record_disconnect(controller, ledger, node, old.link, "closed")
    if admission.outcome != "admitted":
        record_disconnect(controller, ledger, node, link, "closed")
        return admission, None
    controller.links[node] = NodeLink(link, eligible=False, attempt=admission.manifest["attempt"], connection=connection)
    return admission, link


async def welcome(controller: Controller, admission: Admission, link: int, connection: Any) -> None:
    """Send the welcome of an admitted hello. The node is eligible for work once it is sent, if this
    link is still its own."""
    manifest = admission.manifest
    message = frames.encode_frame(
        "welcome", link=link, attempt=manifest["attempt"], version=frames.PROTOCOL_VERSION, **admission.welcome
    )
    await transport.send_text(connection, message.decode())
    current = controller.links.get(manifest["name"])
    if current is not None and current.link == link:
        current.eligible = True


def end_link(controller: Controller, ledger: Ledger, node: str, link: int, cause: str) -> None:
    """The node's link ended. A superseded one is already recorded and nothing changes."""
    current = controller.links.get(node)
    if current is None or current.link != link:
        return
    del controller.links[node]
    record_disconnect(controller, ledger, node, link, cause)


async def _deliver(connection: Any, outbox: asyncio.Queue[str]) -> None:
    """Send what is queued on a link, in order, until the link ends."""
    with contextlib.suppress(ConnectionClosed):
        while True:
            await transport.send_text(connection, await outbox.get())


async def serve_link(controller: Controller, ledger: Ledger, deadline: float, connection: Any) -> None:
    """One worker connection, from its `hello` to its end.

    A refusal closes with its reason, a peer that does not answer the close being cut after
    `deadline` seconds. An admitted hello is answered with its welcome, followed by the launch
    resends it calls for and by whatever queued work the node can take. Of the worker's frames
    ``accepted`` and an ``evidence`` report of unavailable history are handled
    (``assignments.handles``): any other ends the link.
    """
    try:
        message = await connection.recv()
    except ConnectionClosed:
        return
    admission, link = accept_hello(controller, ledger, message, connection)
    if admission.outcome in ("refused", "dropped"):
        reason = admission.reason or admission.outcome
        await transport.refuse(connection, reason, clock=controller.clock, deadline=deadline)
        return
    if link is None:
        transport.abort(connection)
        return
    node, installation = admission.manifest["name"], admission.manifest["identity"]
    cause = "error"
    sender = None
    try:
        # chosen with the welcome, and checked again as each is queued after it
        resends = ledger.read(lambda view: assignments.resends_for(view, admission.manifest))
        await welcome(controller, admission, link, connection)
        current = controller.links.get(node)
        if current is not None and current.link == link:
            sender = asyncio.ensure_future(_deliver(connection, current.outbox))
            for assignment in resends:
                assignments.hand_out(controller, ledger, node, assignment, assignments.RESEND)
            assignments.dispatch(controller, ledger)
        while True:
            message = await transport.recv_text(connection)
            classified = assignments.receive_frame(controller, ledger, node, installation, message)
            if classified.ends_link or (classified.frame is not None and not assignments.handles(classified.frame)):
                break  # a stale frame is dropped, its contents unread
        transport.abort(connection)
    except ConnectionClosedOK:
        cause = "closed"
    except (ConnectionClosed, transport.TransportRefusal):
        pass
    finally:
        if sender is not None:
            sender.cancel()
    end_link(controller, ledger, node, link, cause)
