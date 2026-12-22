"""The controller's links (PRD P.7 step 1, P.11): which connection is each node's now.

A link gets its id from the controller. A `hello` that passes admission
(``ralphd.dist.controller.manifest_transition``) supersedes the node's live link, whose transport is
ended; a refused or dropped one supersedes nothing. A link that ends is written to the node's
disconnect history (``ralphd.dist.controller.delivery``), and so is the refusal of an unregistered
name. After the welcome, `receive` takes the worker's frames in link order (P.11).
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

from websockets.exceptions import ConnectionClosed, ConnectionClosedOK

from ralphd.dist.controller import assignments, delivery, manifest_transition
from ralphd.dist.controller.classification import Classified
from ralphd.dist.controller.controller import Controller, NodeLink
from ralphd.dist.controller.delivery import end_link, record_disconnect
from ralphd.dist.controller.ledger import Ledger, View
from ralphd.dist.controller.manifest_transition import Admission
from ralphd.dist.protocol import codec, frames, seam, transport
from ralphd.dist.protocol.ordering import LinkOrderBroken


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
        delivery.forget(old)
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


async def admit(
    controller: Controller, ledger: Ledger, admission: Admission, link: int, connection: Any
) -> asyncio.Queue[str] | None:
    """Welcome an admitted hello, then queue the launch resends it calls for and whatever queued work
    the node can take. The link's queue to send from, None when the link is no longer the node's."""
    manifest = admission.manifest
    # chosen with the welcome, and checked again as each is queued after it
    resends = ledger.read(lambda view: assignments.resends_for(view, manifest))
    await welcome(controller, admission, link, connection)
    current = controller.links.get(manifest["name"])
    if current is None or current.link != link:
        return None
    for assignment in resends:
        assignments.hand_out(controller, ledger, manifest["name"], assignment, assignments.RESEND)
    assignments.dispatch(controller, ledger)
    return current.outbox


def _decoded(message: str) -> frames.Frame | None:
    try:
        return frames.decode_frame(message, sender=frames.WORKER)
    except (codec.CodecError, frames.FrameRefusal):
        return None


def receive(controller: Controller, ledger: Ledger, node: str, installation: str, message: str) -> bool:
    """One frame of `node`'s link; false when the link has to end.

    A numbered frame of the node's current link waits for its turn (``ralphd.dist.protocol.ordering``),
    is then classified, and is acknowledged with its disposition; a refused one advances the order too
    [``dispose_refused_frames``]. Every other frame is classified as it arrives.
    """
    link = controller.links.get(node)
    frame = _decoded(message)
    if link is None or frame is None or not frame.numbered or (frame.link, frame.attempt) != (link.link, link.attempt):
        classified = assignments.receive_frame(controller, ledger, node, installation, message)
        if classified.ends_link:
            return False
        if classified.frame is None:
            return True  # a stale frame is dropped, its contents unread
        if not assignments.handles(classified.frame):
            return False
        if not classified.frame.numbered:
            _control(controller, ledger, node, installation, classified)
        return True
    try:
        again = link.inbound.offer(frame.number, message)
    except LinkOrderBroken:
        return False
    acks = [] if again is None else [{"number": frame.number, "disposition": again}]
    positions: dict[tuple[str, int], None] = {}
    while (ready := link.inbound.next()) is not None:
        number, text = ready
        classified = assignments.receive_frame(controller, ledger, node, installation, text)
        if classified.ends_link or classified.frame is None or not assignments.handles(classified.frame):
            return False
        disposition = classified.disposition
        if disposition == "refused" and not seam.enabled("dispose_refused_frames"):
            break  # disabled, what is refused is never passed
        link.inbound.done(number, disposition)
        acks.append({"number": number, "disposition": disposition})
        if disposition == "applied" and classified.frame.type == "events":
            positions[classified.frame["run"], classified.frame["epoch"]] = None
    if link.inbound.missing is not None:
        delivery.send(link, "nack", missing=link.inbound.missing)
    if acks:
        delivery.send(link, "link_ack", dispositions=acks)
    for run, epoch in positions:
        _event_ack(ledger, link, installation, run, epoch)
    return True


def _event_ack(ledger: Ledger, link: NodeLink, installation: str, run: str, epoch: int) -> None:
    """The committed position of an assignment of this installation, to it alone."""

    def look(view: View) -> None:
        if view.one(
            "SELECT 1 FROM assignments WHERE run_id = ? AND epoch = ? AND installation = ?",
            (run, epoch, installation),
        ) is None:
            return
        row = view.one("SELECT cursor FROM event_cursors WHERE run_id = ? AND epoch = ?", (run, epoch))
        position = 0 if row is None else row[0]
        delivery.send(link, "event_ack", run=run, epoch=epoch, position=position, generation=view.generation)

    ledger.read(look)


def _control(
    controller: Controller, ledger: Ledger, node: str, installation: str, classified: Classified
) -> None:
    """An unnumbered frame of the current link. A position query changes nothing, so it is answered
    with what is committed, under a hold and under the stop too."""
    link, frame = controller.links[node], classified.frame
    if frame.type == "link_ack":
        for one in frame["dispositions"]:
            link.unacked.pop(one["number"], None)
        delivery.arm(controller, ledger, node, link)
    elif frame.type == "nack":
        delivery.retransmit(controller, ledger, node, link, [frame["missing"]])
    elif frame.type == "position_query":
        _event_ack(ledger, link, installation, frame["run"], frame["epoch"])


async def _deliver(connection: Any, outbox: asyncio.Queue[str]) -> None:
    """Send what is queued on a link, in order, until the link ends."""
    with contextlib.suppress(ConnectionClosed):
        while True:
            await transport.send_text(connection, await outbox.get())


async def serve_link(controller: Controller, ledger: Ledger, deadline: float, connection: Any) -> None:
    """One worker connection, from its `hello` to its end.

    A refusal closes with its reason, a peer that does not answer the close being cut after
    `deadline` seconds. An admitted hello is answered with its welcome (`admit`). Of the worker's
    frames ``accepted``, ``events``, an ``evidence`` report of unavailable history and the link's own
    unnumbered ones are handled (``assignments.handles``): any other ends the link.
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
        outbox = await admit(controller, ledger, admission, link, connection)
        if outbox is not None:
            sender = asyncio.ensure_future(_deliver(connection, outbox))
        while receive(controller, ledger, node, installation, await transport.recv_text(connection)):
            pass
        transport.abort(connection)
    except ConnectionClosedOK:
        cause = "closed"
    except (ConnectionClosed, transport.TransportRefusal):
        pass
    finally:
        if sender is not None:
            sender.cancel()
    end_link(controller, ledger, node, link, cause)
