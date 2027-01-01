"""Enrolment tokens, the `enrol` transition and a node's revocation at the controller (PRD C.4, C.5).

A token is ``rdc_n_<controller id>_<token id>_<secret>``, with the secret, the id, the stored digest
and the comparison of an API token (``ralphd.dist.controller.tokens``). It is for one node name, and a
name has at most one open one: `issue` closes the one before [``one_open_token``], and every change of
a node's key closes the open one in its own transition (`close_open`, [``key_change_closes_tokens``]).

`issue` is a client's write, one ledger transition of the request an interface makes
(``ralphd.dist.controller.writes``); its recorded outcome is the id, the node and the expiry, so its
retry has no secret.

`enrol` judges what a worker offered after a `join`, and takes effect in one transition
[``enrol_atomic``]. It judges, in order: that the key offered is a valid one, the one the `join` named,
and that the signature is its (``bad_proof``); the token's digest and node name
(``enrolment_token_invalid``); the stop (``stopped``); the name's and the identity's registration
(``node_registered``, ``identity_registered``); then the token's state, its expiry by the
clock as it stands within the transition, and the key. A key that stopped being current is never taken
again [``dead_key_stays_dead``]. An acceptance has its audit row, of the principal ``node:<name>``, whose
target is the token's id. A refusal writes nothing here: its caller counts it (B.7). A key that changes
ends the node's link (``delivery.key_changed``).

`revoke` is a client's write too. It makes a node ``revoked``, its current key dead, closes the name's
open token and ends its link. Of a revoked node, and of a name that has only a token, it closes the
token and registers nothing; a name with neither is refused ``node_not_found``. No run of the node is
touched: its runs wait for it, as for any absent node. The stop does not bar it (B.7).
"""

from __future__ import annotations

import hmac
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from ralphd.dist import admin
from ralphd.dist.controller import audit, delivery, facts, node_keys, tokens, writes
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Decision, Ledger, View, Write
from ralphd.dist.controller.stop_holds import stop_causes
from ralphd.dist.protocol import frames, names, seam
from ralphd.dist.store import schema2

PREFIX = schema2.TOKEN_PREFIXES[1]
ISSUE, ENROL, REVOKE = "enrolment_token", "enrol", "node_revoke"
NODE_NOT_FOUND = "node_not_found"
DEFAULT_HOURS = 24
MAX_HOURS = 30 * 24
_HOUR = 60 * 60

BAD_PROOF = "bad_proof"
TOKEN_INVALID = "enrolment_token_invalid"
TOKEN_USED = "enrolment_token_used"
TOKEN_REVOKED = "enrolment_token_revoked"
TOKEN_EXPIRED = "enrolment_token_expired"
KEY_NOT_ACCEPTABLE = "key_not_acceptable"
NODE_REGISTERED = "node_registered"
IDENTITY_REGISTERED = "identity_registered"
STOPPED = "stopped"
# what an `enrol` is refused with
REFUSAL_REASONS: tuple[str, ...] = (
    BAD_PROOF, TOKEN_INVALID, TOKEN_USED, TOKEN_REVOKED, TOKEN_EXPIRED, KEY_NOT_ACCEPTABLE,
    NODE_REGISTERED, IDENTITY_REGISTERED, STOPPED,
)


@dataclass(frozen=True)
class Offer:
    """An `enrol` as it was received, with what of its opening its signature covers."""

    name: str  # as the `join` said it, like the two that follow
    identity: str
    claimed: str | None  # the id of the key the `join` named
    public_key: str
    signature: str
    token: str = field(repr=False)
    catalogue: str  # as the challenge carried it, like `random`
    random: str
    stage1: str  # the text of the `join`
    peer: str | None = None


def close_open(node: str) -> Write:
    """`node`'s open enrolment token, if it has one, is worth nothing more."""
    return Write("UPDATE enrolment_tokens SET state = 'closed' WHERE node = ? AND state = 'open'", (node,))


def shape(arguments: Mapping[str, Any]) -> dict[str, Any]:
    """The arguments of an issue, typed (B.2 step 3), or ``bad_request``: `node` (a name of at most
    255 bytes, and nothing shaped like a token) and optionally `expires_hours` (at least 1)."""
    if not {"node"} <= set(arguments) <= {"node", "expires_hours"}:
        raise admin.Refused("bad_request", "node, and optionally expires_hours")
    node = arguments["node"]
    if not isinstance(node, str) or not node or names.too_long(node) or schema2.token_shaped(node):
        raise admin.Refused("bad_request", f"node is a name of {names.BOUND} and no token")
    hours = arguments.get("expires_hours", DEFAULT_HOURS)
    if isinstance(hours, bool) or not isinstance(hours, int) or hours < 1:
        raise admin.Refused("bad_request", "expires_hours is a whole number of at least 1")
    return dict(arguments)


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat()


def issue(controller: Controller, ledger: Ledger, request: audit.Request) -> dict[str, Any]:
    """Issue the token `request` asks, whose `given` `shape` typed and whose target is the node's name.

    The answer is its ``id``, ``node`` and ``expires_at``, and the first time its ``token``; a retry
    has no token. Refused: under the stop (``stopped``), and a life over the longest allowed
    (``bad_request``).
    """
    creator = request.principal
    assert creator is not None
    node = request.given["node"]
    hours = request.given.get("expires_hours", DEFAULT_HOURS)

    def judge(view: View, at: str) -> Decision:
        found = writes.earlier(view, request)
        if found is not None:
            replay = audit.replay_rows(view, request, at=at, state=found.state)
            return Decision(replay, [writes.Done(found.outcome, replayed=True)])
        if stop_causes(view) and seam.enabled("stop_admission"):
            raise admin.Refused(STOPPED)
        if hours > MAX_HOURS:
            raise admin.Refused("bad_request", f"an enrolment token lives at most {MAX_HOURS} hours")
        minted = tokens.mint(view.catalogue_id, PREFIX)
        now = int(controller.clock.time())
        outcome = {"id": minted.token_id, "node": node, "expires_at": _iso(now + hours * _HOUR)}
        made = [close_open(node)] if seam.enabled("one_open_token") else []
        after = (creator.id, now, now + hours * _HOUR, view.next_generation)
        # a void token is closed and has no digest (P.2.5)
        void = Write(
            "INSERT INTO enrolment_tokens (token_id, node, token_sha256, creator, created_at, expires_at,"
            " state, created_generation, void) VALUES (?, ?, NULL, ?, ?, ?, 'closed', ?, 1)",
            (minted.token_id, node, *after),
        )
        made.append(Write(
            "INSERT INTO enrolment_tokens (token_id, node, token_sha256, creator, created_at, expires_at,"
            " state, created_generation) VALUES (?, ?, ?, ?, ?, ?, 'open', ?)",
            (minted.token_id, node, tokens.sha256(minted.token), *after),
            void=void,
        ))
        made += audit.acceptance_rows(view, request, at=at, outcome=outcome)
        return Decision(made, [writes.Done({**outcome, "token": minted.token})])

    return writes.commit(controller, ledger, request, judge=judge).answer


def revoke(controller: Controller, ledger: Ledger, request: audit.Request) -> dict[str, Any]:
    """Revoke the node that `request`'s target names; the answer is its ``node``.

    A name that has no node and no open enrolment token is refused ``node_not_found``. A retry gets the
    recorded answer and changes nothing: a key the node has been given since keeps its link.
    """
    node = request.target
    assert node is not None
    held: list[str] = []  # the installation registered as `node`, whose link the new key ends

    def judge(view: View, at: str) -> Decision:
        found = writes.earlier(view, request)
        if found is not None:
            replay = audit.replay_rows(view, request, at=at, state=found.state)
            return Decision(replay, [writes.Done(found.outcome, replayed=True)])
        registered = view.one(
            "SELECT revoked_generation, installation FROM nodes WHERE name = ? AND removed_generation IS NULL", (node,)
        )
        if registered is None and not view.one(
            "SELECT 1 FROM enrolment_tokens WHERE node = ? AND state = 'open'", (node,)
        ):
            raise admin.Refused(NODE_NOT_FOUND)
        if registered is not None:
            held[:] = [registered[1]]
        made = [close_open(node)] if seam.enabled("key_change_closes_tokens") else []
        if registered is not None and registered[0] is None:
            key = view.one(
                "SELECT public_key FROM node_keys WHERE installation = ? AND current = 1", (registered[1],)
            )
            said = facts.node(registered[1], node, None if key is None else key[0], "revoked")
            made += [
                Write(
                    "UPDATE nodes SET revoked_generation = ? WHERE installation = ?",
                    (view.next_generation, registered[1]), fact=said,
                ),
                Write(
                    "UPDATE node_keys SET current = 0 WHERE installation = ? AND current = 1", (registered[1],),
                    fact=said,
                ),
            ]
        outcome = {"node": node}
        made += audit.acceptance_rows(view, request, at=at, outcome=outcome)
        return Decision(made, [writes.Done(outcome)])

    done = writes.commit(controller, ledger, request, judge=judge)
    if not done.replayed and held:
        delivery.key_changed(controller, ledger, held[0])  # nothing awaited since the commit
    return done.answer


def _presented(view: View, offer: Offer) -> tuple[str, str, int, str | None] | None:
    """The token of `offer`'s node name that `offer.token` is, else ``None``; a void one has no digest and
    is none (P.2.5)."""
    found = tokens.named(offer.token, PREFIX)
    if found is None:
        return None
    token_id = found[1]
    row = view.one(
        "SELECT token_sha256, node, state, expires_at, key_id FROM enrolment_tokens WHERE token_id = ?",
        (token_id,),
    )
    if row is None or row[0] is None or row[1] != offer.name:
        return None
    if not hmac.compare_digest(row[0], tokens.sha256(offer.token)):
        return None
    return token_id, row[2], row[3], row[4]


def _offered_key(offer: Offer) -> node_keys.PublicKey | None:
    """The key that `offer` offers, when it is a valid one, the one its `join` named, and the
    signature is its own."""
    try:
        key = node_keys.parse(offer.public_key)
    except node_keys.InvalidPublicKey:
        return None
    signed = node_keys.verify_enrol(
        key, offer.signature, version=frames.PROTOCOL_VERSION, catalogue=offer.catalogue, random=offer.random,
        stage1=offer.stage1,
    )
    return key if signed and key.key_id == offer.claimed else None


def enrol(controller: Controller, ledger: Ledger, offer: Offer) -> str | None:
    """``None`` when `offer` is accepted, and committed, else the reason it is refused with."""
    key = _offered_key(offer)
    if key is None:
        return BAD_PROOF
    name, identity = offer.name, offer.identity

    def decide(view: View) -> Decision:
        def refused(reason: str) -> Decision:
            return Decision(effects=[(reason, False)])

        token = _presented(view, offer)
        if token is None:
            return refused(TOKEN_INVALID)
        token_id, state, expires_at, used_by = token
        if stop_causes(view) and seam.enabled("stop_admission"):
            return refused(STOPPED)
        registered = view.installation_of(name)
        if registered is not None and registered != identity:
            return refused(NODE_REGISTERED)
        if registered is None and view.one("SELECT 1 FROM nodes WHERE installation = ?", (identity,)):
            return refused(IDENTITY_REGISTERED)
        # a key is its installation's: another bearer of the name has none of this one's (B.3)
        owned = view.one("SELECT installation, current FROM node_keys WHERE key_id = ?", (key.key_id,))
        current = owned is not None and tuple(owned) == (identity, 1)
        request = audit.Request(
            audit.Principal(schema2.NODE_PRINCIPAL + name, name, None), "worker", ENROL, token_id, peer=offer.peer
        )
        # read in here, after the last read of the ledger: a token may expire while a transition waits
        now = controller.clock.time()
        at = _iso(now)
        if state == "used":
            if used_by != key.key_id or not current:
                return refused(TOKEN_USED)
            return Decision(audit.replay_rows(view, request, at=at, state="final"), [(None, False)])
        if state == "closed":
            return refused(TOKEN_REVOKED)
        if now >= expires_at:
            return refused(TOKEN_EXPIRED)
        if owned is not None and owned[0] != identity:
            return refused(KEY_NOT_ACCEPTABLE)
        if owned is not None and not current and seam.enabled("dead_key_stays_dead"):
            return refused(KEY_NOT_ACCEPTABLE)
        made: list[Write] = []
        if not current:
            had = view.one("SELECT 1 FROM node_keys WHERE installation = ?", (identity,))
            old = view.one("SELECT public_key FROM node_keys WHERE installation = ? AND current = 1", (identity,))
            said = facts.node(identity, name, key.hex, "rotated" if had else "registered")
            dead = None if old is None else facts.node(identity, name, old[0], "dead")
            if registered is None:
                made.append(Write(
                    "INSERT INTO nodes (name, installation, registered_generation) VALUES (?, ?, ?)",
                    (name, identity, view.next_generation),
                    fact=said,
                ))
            row = (key.key_id, name, key.hex, view.next_generation)
            made += [
                Write("UPDATE nodes SET revoked_generation = NULL WHERE installation = ?", (identity,), fact=said),
                Write(
                    "UPDATE node_keys SET current = 0 WHERE installation = ? AND current = 1", (identity,), fact=dead
                ),
            ]
            made.append(Write(
                "INSERT INTO node_keys (key_id, node, public_key, current, created_generation, installation)"
                " VALUES (?, ?, ?, 1, ?, ?) ON CONFLICT (key_id) DO UPDATE SET current = 1",
                (*row, identity),
                fact=said,
            ))
            if seam.enabled("key_change_closes_tokens"):
                made.append(close_open(name))
        # after the closing, so the token that did this ends used
        made.append(Write(
            "UPDATE enrolment_tokens SET state = 'used', key_id = ? WHERE token_id = ?", (key.key_id, token_id)
        ))
        made += audit.acceptance_rows(view, request, at=at)
        return Decision(made, [(None, not current)])

    if seam.enabled("enrol_atomic"):
        [(reason, changed)] = ledger.transition(decide).effects
    else:  # judged in a step of its own, and written by a transition that asks nothing more
        judged: list[Decision] = []
        ledger.transition(lambda view: judged.append(decide(view)) or Decision())
        [(reason, changed)] = ledger.transition(lambda view: view.renumbered(judged[0])).effects
    if changed:
        delivery.key_changed(controller, ledger, identity)  # nothing awaited since the commit
    return reason
