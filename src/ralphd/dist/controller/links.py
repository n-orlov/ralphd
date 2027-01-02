"""The controller's links (PRD P.7 step 1, P.11): which connection is each installation's now.

A link gets its id from the controller. A `hello` that passes admission
(``ralphd.dist.controller.manifest_transition``) supersedes the installation's live link, whose transport
is ended, and no other's, though another bears its name (P.4.1); a refused or dropped one supersedes
nothing. A link that ends is written to the node's
disconnect history (``ralphd.dist.controller.delivery``), and so, bounded, is the refusal of an
unregistered name. A connection refused before it is a link is counted
(``ralphd.dist.controller.refusals``). After the welcome, `receive` takes the worker's frames in link
order (P.11).

Every frame of a link is its installation's and its connection's. One of a connection that is not the
installation's current one is dropped before anything of it is read, whatever it says; a text frame that
names another link or dial than the current one is dropped at its envelope (``classification``).

A connection has the heartbeat deadline, from its accept, to pass its opening
(``ralphd.dist.controller.opening``), say its `hello` and take its welcome and, from then on, the same
for each next frame; a `heartbeat` is queued on the link each heartbeat interval. A connection that
misses the deadline is aborted, without a close handshake: ``handshake_timeout`` when nothing came
after the hello, else ``heartbeat_timeout``. A superseded link's frame does not count: the worker is
not heard by it and the deadline stands. It ends the link and nothing else.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
from functools import partial
from typing import Any

from websockets.exceptions import ConnectionClosed, ConnectionClosedOK

from ralphd.dist.controller import (
    assignments,
    audit,
    calling,
    commands,
    credit,
    delivery,
    manifest_transition,
    opening,
    service,
)
from ralphd.dist.controller.classification import Classified
from ralphd.dist.controller.controller import Controller, NodeLink, of_current_connection
from ralphd.dist.controller.delivery import end_link, record_disconnect
from ralphd.dist.controller.events import committed_position
from ralphd.dist.controller.ledger import Ledger, View
from ralphd.dist.controller.manifest_transition import Admission
from ralphd.dist.protocol import codec, frames, seam, transport, writer
from ralphd.dist.protocol.ordering import LinkOrderBroken


def accept_hello(
    controller: Controller, ledger: Ledger, message: str | bytes, connection: Any
) -> tuple[Admission, int | None]:
    """Admit the first message of a connection and move the installation's link as it calls for.

    Returns the admission and the new link's id when this connection is the installation's link now. It is
    not eligible: that is the welcome's to grant.
    """
    proven = manifest_transition.Proven(controller.proven.get(connection), controller.node_auth)
    at = controller.clock.time()
    admission = manifest_transition.apply_hello(ledger, message, proven, at)
    commands.wake(controller, ledger)  # a manifest may have brought answers
    # a name no row may hold leaves none
    if admission.reason == manifest_transition.NODE_UNKNOWN and audit.is_node_name(admission.manifest["name"]):
        name = admission.manifest["name"]
        record_disconnect(controller, ledger, name, next(controller.link_ids), "closed", refused_dial=True)
    if not admission.supersedes:
        return admission, None
    node, installation = admission.manifest["name"], admission.installation
    link = next(controller.link_ids)
    delivery.drop_link(controller, ledger, installation)
    if admission.outcome != "admitted":
        record_disconnect(controller, ledger, node, link, "closed", installation=installation)
        return admission, None
    current = controller.links[installation] = NodeLink(
        link, eligible=False, attempt=admission.manifest["attempt"], connection=connection,
        node=node, installation=installation, contact=int(at),
        credit=credit.Account(controller.link_max_calls, controller.link_credit_frames),
    )
    current.service = calling.LinkCalls(
        current, clock=controller.clock, limit=controller.call_limit,
        overdue=partial(_call_overdue, controller, ledger, current),
    )
    return admission, link


def _call_overdue(controller: Controller, ledger: Ledger, link: NodeLink, reason: str) -> None:
    """An ending or a cancel's answer did not come in the call limit: the link ends (E.2), the reason
    logged. The disconnect history records it as ``error``."""
    if controller.links.get(link.installation) is not link:
        return
    print(f"controller: link {link.link} of {link.node} ended: {reason}", file=sys.stderr, flush=True)
    connection = link.connection
    end_link(controller, ledger, link.installation, link.link, "error")
    if connection is not None:
        transport.abort(connection)


async def welcome(controller: Controller, admission: Admission, link: int, connection: Any) -> None:
    """Send the welcome of an admitted hello. The installation is eligible for work once it is sent, if this
    link is still its own."""
    manifest = admission.manifest
    message = frames.encode_frame(
        "welcome", link=link, attempt=manifest["attempt"], version=frames.PROTOCOL_VERSION, **admission.welcome
    )
    await transport.send_text(connection, message.decode())
    current = controller.links.get(admission.installation)
    if current is not None and current.link == link:
        current.eligible = True


async def admit(
    controller: Controller, ledger: Ledger, admission: Admission, link: int, connection: Any
) -> NodeLink | None:
    """Welcome an admitted hello, whose sending ends the refusal of an earlier manifest over the limit,
    then queue the ack of each evidence entry its manifest carried, the launch resends it calls for, the
    command or lookup of each unanswered binding of its installation and whatever queued work the node
    can take. The link whose writer is to start, None when it is no longer the installation's."""
    manifest = admission.manifest
    # chosen with the welcome, and checked again as each is queued after it
    resends = ledger.read(lambda view: assignments.resends_for(view, manifest))
    await welcome(controller, admission, link, connection)
    manifest_transition.welcomed(ledger, admission)
    current = controller.links.get(admission.installation)
    if current is None or current.link != link:
        return None
    for logged in manifest["evidence"]:  # the welcome's commit recorded what each proves
        delivery.ack_evidence(controller, ledger, current, logged["id"], admission.welcome["generation"])
    for assignment in resends:
        assignments.hand_out(controller, ledger, admission.installation, assignment, assignments.RESEND)
    # after the resends: in link order a command follows the assignment it is bound to
    for command in ledger.read(lambda view: commands.deliveries(view, manifest["identity"])):
        commands.hand_out(controller, ledger, command)
    assignments.dispatch(controller, ledger)
    return current


def _decoded(message: str) -> frames.Frame | None:
    try:
        return frames.decode_frame(message, sender=frames.WORKER)
    except (codec.CodecError, frames.FrameRefusal):
        return None


def receive(controller: Controller, ledger: Ledger, node: str, installation: str, message: str) -> bool:
    """One frame of the link of `installation`, named `node`; false when the link has to end.

    A numbered frame of the installation's current link waits for its turn (``ralphd.dist.protocol.ordering``),
    is then classified, and is acknowledged with its disposition; a refused one advances the order too
    [``dispose_refused_frames``]. Every other frame is classified as it arrives, but for the run
    service's, which leave P.3 (``ralphd.dist.controller.service``).
    """
    if frames.service_type(message) is not None:
        return service.take_text(controller, ledger, node, installation, message)
    kept = _take(controller, ledger, node, installation, message)
    commands.wake(controller, ledger)  # a `result` may have brought an answer
    return kept


def _take(controller: Controller, ledger: Ledger, node: str, installation: str, message: str) -> bool:
    link = controller.links.get(installation)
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
            _control(controller, ledger, installation, classified)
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
        if classified.frame.type == "evidence":
            # judged and recorded by that commit, whatever it was classed as
            delivery.ack_evidence(controller, ledger, link, classified.frame["id"], classified.generation)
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
        position = committed_position(view, run, epoch)
        delivery.send(link, "event_ack", run=run, epoch=epoch, position=position, generation=view.generation)

    ledger.read(look)


def _control(controller: Controller, ledger: Ledger, installation: str, classified: Classified) -> None:
    """An unnumbered frame of the current link. A position query changes nothing, so it is answered
    with what is committed, under a hold and under the stop too."""
    link, frame = controller.links[installation], classified.frame
    if frame.type == "link_ack":
        for one in frame["dispositions"]:
            link.unacked.pop(one["number"], None)
        delivery.arm(controller, ledger, link)
    elif frame.type == "nack":
        delivery.retransmit(controller, ledger, link, [frame["missing"]])
    elif frame.type == "position_query":
        _event_ack(ledger, link, installation, frame["run"], frame["epoch"])


async def _deliver(connection: Any, link: NodeLink) -> None:
    """The link's writer (``ralphd.dist.protocol.writer``): send what is queued on the link and what
    its run service's calls have waiting, until the link ends."""
    with contextlib.suppress(ConnectionClosed):
        writing = writer.Writer(transport.Wire(connection), link.outbox, link.service)
        await writing.run()


async def _beat(controller: Controller, installation: str, link: int, interval: float) -> None:
    """Queue a heartbeat on the link each interval, for as long as it is the installation's."""
    while True:
        await controller.clock.sleep(interval)
        current = controller.links.get(installation)
        if current is None or current.link != link:
            return
        delivery.send(current, "heartbeat")


def _heard(controller: Controller, link: NodeLink, message: str | bytes) -> bool:
    """The link was heard, by `message`. Whether that may be recorded: a frame of the run service never
    changes what is durable (E.1), so only the running controller knows of it."""
    link.heard = controller.clock.monotonic()
    at = controller.heard[link.installation] = controller.clock.time()
    if not isinstance(message, str) or frames.service_type(message) is not None:
        return False
    link.heard_at = at
    return True


async def serve_link(
    controller: Controller,
    ledger: Ledger,
    deadline: float,
    connection: Any,
    *,
    interval: float | None = None,
    record_contacts: bool = False,
) -> None:
    """One worker connection, from its opening (``ralphd.dist.controller.opening``) to its end.

    A refusal closes with its reason, a peer that does not answer the close being cut after
    `deadline` seconds. An admitted hello is answered with its welcome (`admit`), and a heartbeat
    is queued each `interval` seconds (none without one). The connection has `deadline` seconds from
    its accept to its welcome, and then as long for each next frame, or it is aborted. Of the worker's
    frames ``accepted``, ``live``, ``events``, ``finished``, ``result``, an ``evidence`` report
    (unavailable history, a refused position, a refused resumed assignment) and the link's own
    unnumbered ones are handled (``assignments.handles``), and the run service's text and data frames
    (``ralphd.dist.controller.service``): any other ends the link.

    With `record_contacts`, which the process start gives, each second in which the link is heard by a
    frame that is none of the run service's is committed as the node's last contact (E.5), before the frame
    is handled, and so is a `hello` of the node's own that gets no link; without it, only an admitted
    `hello` and the link's end are.
    """
    openings = opening.Openings(controller, ledger, deadline)
    watch = openings.accepted(connection)
    if watch is None:
        return
    try:
        await _serve(controller, ledger, openings, watch, connection, interval, record_contacts)
    finally:
        watch.cancel()
        openings.lost(connection)


async def _serve(
    controller: Controller,
    ledger: Ledger,
    openings: opening.Openings,
    watch: transport.Deadline,
    connection: Any,
    interval: float | None,
    record_contacts: bool,
) -> None:
    deadline = openings.deadline
    try:
        message = await opening.hear(controller, ledger, connection, watch, deadline)
    except ConnectionClosed as closed:
        if watch.passed:
            print(f"controller: a connection ended: {transport.HANDSHAKE_TIMEOUT}", file=sys.stderr, flush=True)
            opening.count(controller, ledger, connection, transport.HANDSHAKE_TIMEOUT)
        elif closed.sent is not None and closed.sent.code in transport.UNREADABLE_CODES:
            opening.count(controller, ledger, connection, opening.UNREADABLE)
        return
    if message is None:
        return
    admission, link = accept_hello(controller, ledger, message, connection)
    if record_contacts and link is None and admission.contact:  # heard, by a hello that got no link
        delivery.commit_contact(ledger, admission.manifest["identity"], controller.clock.time())
    too_large = (admission.outcome, admission.reason) == ("withdrawn", manifest_transition.MANIFEST_TOO_LARGE)
    # a dropped hello is counted nowhere (P.4.2), a notice of one neither
    if too_large or admission.outcome in ("unreadable", "refused"):
        name = None if admission.manifest is None else admission.manifest["name"]
        opening.count(controller, ledger, connection, admission.reason or admission.outcome, name)
    if too_large:  # the worker is told why, and dials no more
        print(
            f"controller: {admission.manifest['name']} is refused {admission.reason}: its manifest is"
            f" {admission.manifest['size']} bytes of at most {admission.manifest['limit']}",
            file=sys.stderr, flush=True,
        )
    if too_large or admission.outcome in ("refused", "dropped"):
        watch.cancel()
        reason = admission.reason or admission.outcome
        await transport.refuse(connection, reason, clock=controller.clock, deadline=deadline)
        return
    if link is None:
        transport.abort(connection)
        return
    node, installation = admission.manifest["name"], admission.installation
    cause = "error"
    heard = False
    tasks: list[asyncio.Task[None]] = []
    try:
        linked = await admit(controller, ledger, admission, link, connection)
        openings.welcomed(connection)
        transport.take_data_frames(connection)
        if linked is not None:
            tasks.append(asyncio.ensure_future(_deliver(connection, linked)))
            if interval is not None:
                tasks.append(asyncio.ensure_future(_beat(controller, installation, link, interval)))
        watch.arm()
        while True:
            message = await transport.recv_text(connection)
            # first of all whose it is: another connection may be the installation's by now (P.4.1)
            if not of_current_connection(controller, installation, connection):
                continue  # dropped unread: not heard, and the deadline stands
            if isinstance(message, str):
                stale = frames.is_superseded(message, link=link, attempt=admission.manifest["attempt"])
            else:  # a data frame is its connection's
                stale = not service.is_welcomed(controller, installation, connection)
            if stale:
                continue  # dropped at its envelope, its contents undecoded
            watch.cancel()
            heard = True
            current = controller.links.get(installation)
            if current is not None and current.link == link:
                may_record = _heard(controller, current, message)
                if may_record and record_contacts:
                    delivery.record_contact(ledger, current)
            if isinstance(message, str):
                kept = receive(controller, ledger, node, installation, message)
            else:
                kept = service.take_data(controller, installation, connection, message)
            if not kept:
                break
            watch.arm()
        transport.abort(connection)
    except ConnectionClosedOK:
        cause = "closed"
    except (ConnectionClosed, transport.TransportRefusal):
        pass
    finally:
        watch.cancel()
        for task in tasks:
            task.cancel()
    if watch.passed:
        cause = transport.HEARTBEAT_TIMEOUT if heard else transport.HANDSHAKE_TIMEOUT
        print(f"controller: link {link} of {node} ended: {cause}", file=sys.stderr, flush=True)
    end_link(controller, ledger, installation, link, cause)
