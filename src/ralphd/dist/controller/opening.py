"""The opening of a worker's link at the controller (PRD C.2): what comes before the `hello`.

Stage 1 is a `connect` or a `join`. A `connect` is judged by the node's state: an unregistered name is
refused ``node_unknown``, another identity ``identity_mismatch``; a node that never had a key proceeds
under ``node_auth: none`` and is else refused ``node_key_missing``; a node with a key is challenged when
the `connect` names its current key, in either mode, and is else refused ``node_key_not_current``; a
revoked one is refused ``node_revoked``. A `join` is always challenged.

Stage 2 is the `proof` of the challenge, verified with the key the catalogue holds (``bad_proof``), and
answered with `proceed`, which names the catalogue as the `challenge` does. Then comes the `hello`,
which names the node and identity of stage 1. After a `join` it is the `enrol`, judged and committed by
``ralphd.dist.controller.enrolment``: accepted it is answered `enrolled`, and the connection ends there.

Nothing else here writes but what a refusal leaves: its count (B.7) and, for ``node_unknown`` on a
`connect`, the row of the disconnect history. A refused opening is closed with its reason. Any other frame at a
stage, and one of stages 1 and 2 above `frames.OPENING_MAX_BYTES` bytes, ends the link.

A connection has one deadline, of the heartbeat's length, from its accept to its `welcome`, a TLS
handshake included, and no more than the controller's `max_unwelcomed` connections are without one at a
time (`Openings`).
"""

from __future__ import annotations

import secrets
import sys
from typing import Any, NamedTuple

from ralphd.dist.controller import audit, enrolment, node_keys
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.delivery import record_disconnect
from ralphd.dist.controller.ledger import Ledger, View
from ralphd.dist.protocol import codec, frames, seam, transport

NODE_UNKNOWN = "node_unknown"
IDENTITY_MISMATCH = "identity_mismatch"
NODE_KEY_MISSING = "node_key_missing"
NODE_KEY_NOT_CURRENT = "node_key_not_current"
NODE_REVOKED = "node_revoked"
BAD_PROOF = enrolment.BAD_PROOF
TOO_LONG = "opening_too_long"
BROWSER = "browser_request_refused"
TOO_MANY = "too_many_unwelcomed"
# what an opening is refused with, beside the frames' `unsupported_version`
REFUSAL_REASONS: tuple[str, ...] = (
    NODE_UNKNOWN, IDENTITY_MISMATCH, NODE_KEY_MISSING, NODE_KEY_NOT_CURRENT, NODE_REVOKED, BAD_PROOF,
    *(reason for reason in enrolment.REFUSAL_REASONS if reason != BAD_PROOF), TOO_LONG, BROWSER, TOO_MANY,
)
# what is only counted, of a frame the opening cannot take
UNREADABLE = "unreadable"


class Proceeded(NamedTuple):
    """A connection that has passed stages 1 and 2."""

    name: str
    identity: str
    key: str | None  # the id of the key it proved, ``None`` when it has none


class _Refused(Exception):
    """The opening ends. It is closed with `reason`, or cut when `cut`; `name` is what its count holds."""

    def __init__(self, reason: str, name: str | None = None, *, cut: bool = False, action: str = "connect") -> None:
        super().__init__(reason)
        self.reason, self.name, self.cut, self.action = reason, name, cut, action


def _peer(connection: Any) -> str | None:
    address = getattr(connection, "remote_address", None)  # a transport need not have one
    return address[0] if address else None


def count(
    controller: Controller, ledger: Ledger, connection: Any, reason: str, node: str | None = None,
    action: str = "connect",
) -> None:
    """One refused opening of the worker listener: who was refused is not authenticated, and its row
    holds the peer's address, the reason and at most a node name."""
    request = audit.Request(
        None, "worker", action, node if audit.is_node_name(node) else None, peer=_peer(connection)
    )
    controller.refusals.tally(ledger, request, reason)


class Openings:
    """The worker listener's connections that have no `welcome` yet (the listener's watcher)."""

    def __init__(self, controller: Controller, ledger: Ledger, deadline: float) -> None:
        self.controller, self.ledger, self.deadline = controller, ledger, deadline

    def accepted(self, connection: Any) -> transport.Deadline | None:
        """The connection's deadline, running since it was accepted; ``None`` when there are too many
        without a welcome and it is closed at once."""
        waiting = self.controller.unwelcomed
        if (held := waiting.get(connection)) is not None:
            return held
        if len(waiting) >= self.controller.max_unwelcomed:
            transport.abort(connection)
            count(self.controller, self.ledger, connection, TOO_MANY)
            return None
        watch = transport.Deadline(self.controller.clock, self.deadline, lambda: transport.abort(connection))
        watch.arm()
        waiting[connection] = watch
        return watch

    def secured(self, arriving: Any, connection: Any) -> None:
        """The TLS handshake of `arriving`, held since its TCP accept, is done: what it holds is the
        connection's."""
        if (watch := self.controller.unwelcomed.pop(arriving, None)) is not None:
            self.controller.unwelcomed[connection] = watch

    def lost(self, connection: Any) -> None:
        """The connection is gone."""
        self.controller.proven.pop(connection, None)
        if (watch := self.controller.unwelcomed.pop(connection, None)) is not None:
            watch.cancel()

    def welcomed(self, connection: Any) -> None:
        """It has its welcome: it counts no more, and its deadline goes on as the link's."""
        self.controller.unwelcomed.pop(connection, None)

    def browser(self, connection: Any) -> None:
        """An upgrade that carried `Origin` was refused."""
        count(self.controller, self.ledger, connection, BROWSER)


def _value(message: str) -> dict[str, Any]:
    try:
        value = codec.decode(message)
    except codec.CodecError:
        return {}
    return value if isinstance(value, dict) else {}


def _version_1_hello(message: str) -> bool:
    """Whether it is a `hello` of another version, which is refused as that whatever its size."""
    value = _value(message)
    version = value.get("type") == "hello" and value.get("version")
    return type(version) is int and version > 0 and version not in frames.SUPPORTED_VERSIONS


async def _staged(connection: Any, *expected: str) -> tuple[str, frames.Frame]:
    """The next frame of stage 1 or 2, one of the `expected` types, and its text."""
    message = await connection.recv()
    if not isinstance(message, str):
        raise _Refused(UNREADABLE, cut=True)
    if expected[0] == "connect" and _version_1_hello(message):
        raise _Refused("unsupported_version")
    if not frames.fits_the_opening(message):
        raise _Refused(TOO_LONG)
    try:
        frame = frames.decode_frame(message, sender=frames.WORKER)
    except frames.FrameRefusal as refusal:
        if refusal.reason == "unsupported_version":
            raise _Refused(refusal.reason) from None
        raise _Refused(UNREADABLE, cut=True) from None
    except codec.CodecError:
        raise _Refused(UNREADABLE, cut=True) from None
    if frame.type not in expected:
        raise _Refused(UNREADABLE, cut=True)
    return message, frame


class _Node(NamedTuple):
    reason: str | None  # why its `connect` is refused
    key_id: str | None  # of the key to prove, ``None`` when it proceeds without
    public_key: str | None  # of the key to prove, ``None`` when it proceeds without
    catalogue: str


def _judge(view: View, stage1: frames.Frame, node_auth: str) -> _Node:
    """A `connect` by the node's state (C.2's table)."""

    def refused(reason: str) -> _Node:
        return _Node(reason, None, None, view.catalogue_id)

    name = stage1["name"]
    row = view.one(
        "SELECT installation, revoked_generation FROM nodes WHERE name = ? AND removed_generation IS NULL", (name,)
    )
    if row is None:
        return refused(NODE_UNKNOWN)
    installation, revoked = row
    if stage1["identity"] != installation and seam.enabled("impostor_refused"):
        return refused(IDENTITY_MISMATCH)
    if revoked is not None:
        return refused(NODE_REVOKED)
    current = view.one(
        "SELECT key_id, public_key FROM node_keys WHERE installation = ? AND current = 1", (installation,)
    )
    if current is None:
        return _Node(None, None, None, view.catalogue_id) if node_auth == "none" else refused(NODE_KEY_MISSING)
    if stage1["key"] != current[0]:
        return refused(NODE_KEY_NOT_CURRENT)
    return _Node(None, current[0], current[1], view.catalogue_id)


def _proves(public_key: str, proof: frames.Frame, *, catalogue: str, random: str, stage1: str) -> bool:
    try:
        public = node_keys.parse(public_key)
    except node_keys.InvalidPublicKey:
        return False
    return node_keys.verify_proof(
        public, proof["signature"], version=frames.PROTOCOL_VERSION, catalogue=catalogue, random=random,
        stage1=stage1,
    )


async def _send(connection: Any, frame_type: str, **fields: Any) -> None:
    await transport.send_text(connection, frames.encode_frame(frame_type, **fields).decode())


async def _stages(controller: Controller, ledger: Ledger, connection: Any) -> Proceeded | None:
    """Stages 1 and 2: what the `hello` is then judged by, or ``None`` for a `join` that enrolled."""
    text, stage1 = await _staged(connection, "connect", "join")
    name, identity = stage1["name"], stage1["identity"]
    random = secrets.token_hex(32)
    if stage1.type == "join":
        catalogue = ledger.read(lambda view: view.catalogue_id)
        await _send(connection, "challenge", catalogue=catalogue, random=random)
        _, offered = await _staged(connection, "enrol")
        reason = enrolment.enrol(controller, ledger, enrolment.Offer(
            name, identity, stage1["key"], offered["public_key"], offered["signature"], offered["token"],
            catalogue=catalogue, random=random, stage1=text, peer=_peer(connection),
        ))
        if reason is not None:
            raise _Refused(reason, name, action="enrol")
        await _send(connection, "enrolled")
        return None
    node = ledger.read(lambda view: _judge(view, stage1, controller.node_auth))
    if node.reason == NODE_UNKNOWN and audit.is_node_name(name):  # a name no row may hold leaves none
        record_disconnect(controller, ledger, name, next(controller.link_ids), "closed", refused_dial=True)
    if node.reason is not None:
        raise _Refused(node.reason, name)
    if node.public_key is not None:
        await _send(connection, "challenge", catalogue=node.catalogue, random=random)
        _, proof = await _staged(connection, "proof")
        if not _proves(node.public_key, proof, catalogue=node.catalogue, random=random, stage1=text):
            raise _Refused(BAD_PROOF, name)
    await _send(connection, "proceed", catalogue=node.catalogue)
    return Proceeded(name, identity, node.key_id)


async def hear(
    controller: Controller, ledger: Ledger, connection: Any, watch: transport.Deadline, deadline: float
) -> str | bytes | None:
    """Take the connection through the opening and give its `hello` as received; ``None`` when there is
    none to come, the connection then closed: it enrolled, or it was refused, which is also counted. A
    connection that ends raises `ConnectionClosed`."""
    try:
        proceeded = await _stages(controller, ledger, connection)
        if proceeded is None:
            watch.cancel()  # its deadline ends at the `enrolled`
            await transport.finish(connection, clock=controller.clock, deadline=deadline)
            return None
        if proceeded.key is not None:
            controller.proven[connection] = proceeded.key  # for the check at admission
        message = await connection.recv()
        value = _value(message) if isinstance(message, str) else {}
        if value.get("type") == "hello" and value.get("version") == frames.PROTOCOL_VERSION:
            named = (value.get("name"), value.get("identity"))
            if named != (proceeded.name, proceeded.identity):
                raise _Refused(IDENTITY_MISMATCH, proceeded.name)
    except _Refused as refused:
        watch.cancel()
        count(controller, ledger, connection, refused.reason, refused.name, refused.action)
        print(f"controller: an opening is refused: {refused.reason}", file=sys.stderr, flush=True)
        if refused.cut:
            transport.abort(connection)
        else:
            await transport.refuse(connection, refused.reason, clock=controller.clock, deadline=deadline)
        return None
    return message
