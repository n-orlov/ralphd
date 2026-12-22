"""What the controller sends on a node's link, and how a link ends (PRD P.11).

A numbered frame is kept until the worker's link ack names it, and until then queued again, byte for
byte the same, each retransmit interval. Before it is, its send-time check runs again under the ledger
lock: a frame that would now be chosen otherwise, or fail that check, is not sent and the link ends
[``end_link_on_dead_frame``]; the next hello shows whether it landed. Unnumbered frames (link acks,
event acks, nacks) are queued once and never acknowledged.

A link that ends is written to the node's disconnect history with its cause and the controller
clock's time.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from functools import partial
from typing import Any

from ralphd.dist.controller.controller import Controller, NodeLink, Sent
from ralphd.dist.controller.ledger import Decision, Ledger, View, Write
from ralphd.dist.protocol import frames, seam, transport


def record_disconnect(controller: Controller, ledger: Ledger, node: str, link: int, cause: str) -> None:
    at = datetime.fromtimestamp(controller.clock.time(), UTC).isoformat()

    def decide(view: View) -> Decision:
        return Decision([
            Write("INSERT INTO node_disconnects (node, link, cause, at) VALUES (?, ?, ?, ?)", (node, link, cause, at))
        ])

    ledger.transition(decide)


def forget(link: NodeLink) -> None:
    """Retransmit nothing more on a link that is no longer the node's."""
    if link.timer is not None:
        link.timer.cancel()
        link.timer = None
    link.unacked.clear()


def end_link(controller: Controller, ledger: Ledger, node: str, link: int, cause: str) -> None:
    """The node's link ended. A superseded one is already recorded and nothing changes."""
    current = controller.links.get(node)
    if current is None or current.link != link:
        return
    del controller.links[node]
    forget(current)
    record_disconnect(controller, ledger, node, link, cause)


def send(link: NodeLink, frame_type: str, **fields: Any) -> None:
    """Queue one unnumbered frame."""
    message = frames.encode_frame(frame_type, link=link.link, attempt=link.attempt, **fields)
    link.outbox.put_nowait(message.decode("utf-8"))


def send_numbered(
    controller: Controller,
    ledger: Ledger,
    node: str,
    link: NodeLink,
    frame_type: str,
    still: Callable[[View], bool],
    fields: Mapping[str, Any],
) -> None:
    """Queue the link's next numbered frame and keep it until its link ack. `still` is its send-time
    check, asked again before each retransmission. Call it under the ledger lock."""
    number = link.numbered + 1
    message = frames.encode_frame(frame_type, link=link.link, attempt=link.attempt, number=number, **fields)
    link.numbered = number
    text = message.decode("utf-8")
    link.unacked[number] = Sent(text, still)
    link.outbox.put_nowait(text)
    arm(controller, ledger, node, link)


def ack_evidence(
    controller: Controller, ledger: Ledger, node: str, link: NodeLink, identity: int, generation: int
) -> None:
    """Acknowledge one logged evidence entry, after the commit of `generation` that recorded it. It
    stays true whatever follows, so it is retransmitted until its link ack."""
    ledger.read(
        lambda view: send_numbered(
            controller, ledger, node, link, "evidence_ack", lambda _: True, {"id": identity, "generation": generation}
        )
    )


def arm(controller: Controller, ledger: Ledger, node: str, link: NodeLink) -> None:
    """Have the link's retransmit timer running exactly while a frame of its is unacknowledged."""
    if not link.unacked:
        if link.timer is not None:
            link.timer.cancel()
            link.timer = None
    elif link.timer is None:
        link.timer = controller.clock.call_later(
            controller.retransmit_interval, partial(_interval, controller, ledger, node, link.link)
        )


def _interval(controller: Controller, ledger: Ledger, node: str, number: int) -> None:
    link = controller.links.get(node)
    if link is None or link.link != number:
        return
    link.timer = None
    if retransmit(controller, ledger, node, link, sorted(link.unacked)):
        arm(controller, ledger, node, link)


def retransmit(
    controller: Controller, ledger: Ledger, node: str, link: NodeLink, numbers: Iterable[int]
) -> bool:
    """Queue again the unacknowledged frames among `numbers`; false when one of them is dead and the
    link was ended for it."""
    wanted = [number for number in numbers if number in link.unacked]

    def look(view: View) -> bool:
        live = [number for number in wanted if link.unacked[number].still(view)]
        if len(live) < len(wanted) and seam.enabled("end_link_on_dead_frame"):
            return False
        for number in live:  # disabled, a dead one is just left out
            link.outbox.put_nowait(link.unacked[number].text)
        return True

    if ledger.read(look):
        return True
    connection = link.connection
    end_link(controller, ledger, node, link.link, "closed")
    if connection is not None:
        transport.abort(connection)
    return False
