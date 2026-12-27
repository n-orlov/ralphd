"""What the controller sends on a node's link, and how a link ends (PRD P.11).

A numbered frame is kept until the worker's link ack names it, and until then queued again, byte for
byte the same, each retransmit interval. Before it is, its send-time check runs again under the ledger
lock: a frame that would now be chosen otherwise, or fail that check, is not sent and the link ends
[``end_link_on_dead_frame``]; the next hello shows whether it landed. Unnumbered frames (link acks,
event acks, nacks) are queued once and never acknowledged.

A link that ends is written to the node's disconnect history with its cause and the controller
clock's time. So is the refusal of an unregistered name, so that `nodes` shows it, but bounded, since
whoever dials chooses the name (B.7) [``refused_dials_are_bounded``].
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from functools import partial
from typing import Any

from ralphd.dist.controller.controller import Controller, NodeLink, Sent
from ralphd.dist.controller.ledger import Decision, Ledger, View, Write
from ralphd.dist.protocol import frames, seam, transport

CONTACT_DELAY = 1  # seconds until a link records the contact that a frame of the run service was
MAX_UNREGISTERED_NAMES = 100  # past which a refused dial brings no new name into the history

# the distinct names of the history that are not registered, stepping the index from name to name
_UNREGISTERED_NAMES = (
    "WITH RECURSIVE named(node) AS (SELECT MIN(node) FROM node_disconnects UNION ALL"
    " SELECT (SELECT MIN(node) FROM node_disconnects WHERE node > named.node) FROM named WHERE node IS NOT NULL)"
    " SELECT COUNT(node) FROM named WHERE node NOT IN (SELECT name FROM nodes)"
)


def record_disconnect(
    controller: Controller, ledger: Ledger, node: str, link: int, cause: str, *, refused_dial: bool = False,
    heard: float | None = None,
) -> None:
    """A row of `node`'s disconnect history. That of a `refused_dial` is written only if it is due. With
    `heard`, when the last frame came on the link, that is the node's last contact from here (E.5)."""
    at = stamp(controller.clock.time())

    def decide(view: View) -> Decision:
        if refused_dial and seam.enabled("refused_dials_are_bounded") and not _dial_is_due(view, node, at):
            return Decision()
        writes = [
            Write("INSERT INTO node_disconnects (node, link, cause, at) VALUES (?, ?, ?, ?)", (node, link, cause, at))
        ]
        if heard is not None:
            writes.append(contacted(node, heard))
        return Decision(writes)

    ledger.transition(decide)


def stamp(at: float) -> str:
    """A time of the controller's clock as the catalogue holds it."""
    return datetime.fromtimestamp(at, UTC).isoformat()


def contacted(node: str, at: float) -> Write:
    """The controller had contact with `node` at `at`, which the catalogue holds in whole seconds; an
    earlier time than it holds changes nothing."""
    return Write(
        "UPDATE nodes SET contact_at = MAX(COALESCE(contact_at, ''), ?) WHERE name = ?", (stamp(int(at)), node)
    )


def record_contact(ledger: Ledger, node: str, link: NodeLink) -> None:
    """Commit when `link` was last heard, if that is a later second than the catalogue holds, so that a
    controller killed before the link's end leaves the time (E.5)."""
    if link.heard_at is None or int(link.heard_at) <= link.contact:
        return
    link.contact = int(link.heard_at)
    commit_contact(ledger, node, link.heard_at)


def commit_contact(ledger: Ledger, node: str, at: float) -> None:
    """Commit that `node` was heard at `at`, and nothing else."""

    def record(view: View) -> Decision:
        return Decision([contacted(node, at)])

    ledger.transition(record)


def record_contact_soon(controller: Controller, ledger: Ledger, node: str, link: NodeLink) -> None:
    """The same for a frame of the run service, which takes no ledger lock and changes nothing durable
    (E.1): the link records the contact itself, `CONTACT_DELAY` later, once for all that came by then."""
    if link.contact_timer is None and int(link.heard_at) > link.contact:
        link.contact_timer = controller.clock.call_later(
            CONTACT_DELAY, partial(_contact_due, controller, ledger, node, link)
        )


def _contact_due(controller: Controller, ledger: Ledger, node: str, link: NodeLink) -> None:
    link.contact_timer = None
    if controller.links.get(node) is link:
        record_contact(ledger, node, link)


def _dial_is_due(view: View, node: str, at: str) -> bool:
    """Whether the refusal of the unregistered name `node` at `at` leaves a row: not when the name has
    one from the same UTC minute, and a name with none at all only while the history holds fewer than
    `MAX_UNREGISTERED_NAMES` unregistered names. Both are read from the catalogue."""
    # every time of the history is one UTC form, so its minute's are those between these two bounds
    minute = at[: len("YYYY-MM-DDTHH:MM")]
    if view.one(
        "SELECT 1 FROM node_disconnects WHERE node = ? AND at >= ? AND at < ?", (node, f"{minute}:", f"{minute};")
    ):
        return False
    if view.one("SELECT 1 FROM node_disconnects WHERE node = ?", (node,)):
        return True
    [[names]] = view.rows(_UNREGISTERED_NAMES)
    return names < MAX_UNREGISTERED_NAMES


def forget(link: NodeLink) -> None:
    """Time nothing more of a link that is no longer the node's, and count its run service's calls
    as lost with it."""
    if link.timer is not None:
        link.timer.cancel()
        link.timer = None
    if link.contact_timer is not None:
        link.contact_timer.cancel()
        link.contact_timer = None
    link.unacked.clear()
    if link.service is not None:
        link.service.lose()
    link.credit.lose()


def end_link(controller: Controller, ledger: Ledger, node: str, link: int, cause: str) -> None:
    """The node's link ended. A superseded one is already recorded and nothing changes."""
    current = controller.links.get(node)
    if current is None or current.link != link:
        return
    del controller.links[node]
    forget(current)
    record_disconnect(controller, ledger, node, link, cause, heard=current.heard_at)


def drop_link(controller: Controller, ledger: Ledger, node: str) -> None:
    """The node's link is its link no more: every frame of it not yet applied is stale, nothing more
    is sent on it and its connection is cut."""
    old = controller.links.pop(node, None)
    if old is None:
        return
    forget(old)
    if old.connection is not None:
        transport.abort(old.connection)
    record_disconnect(controller, ledger, node, old.link, "closed", heard=old.heard_at)


def key_changed(controller: Controller, ledger: Ledger, node: str) -> None:
    """`node`'s key has just changed, by whichever path (C.5): its link ends before anything else is
    read on it [``key_change_ends_link``]. Call it right after the commit, nothing awaited between."""
    if seam.enabled("key_change_ends_link"):
        drop_link(controller, ledger, node)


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
