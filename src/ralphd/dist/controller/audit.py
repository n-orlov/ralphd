"""The audit log, the request bindings written beside it and `backup`'s journal (PRD B.7, D.3).

Each returns the
`Write`s of rows for the transition that commits them, so a write's effect, its binding and its audit
row are one commit.

An audit row never holds a credential, an argument's text or free text a caller supplied. An id or a
target longer than `schema2.MAX_FIELD_BYTES`, or shaped like a digest or like one of our tokens, is held
as its digest. A row for
a caller who was not authenticated has no principal, and nothing that caller claimed but a node name on
the worker listener.

`backup` commits its binding, pending, and a row ``started`` before the file is made
(`backup_started`); its outcome and a second row after it (`backup_finished`). A start that finds one
unfinished records ``indeterminate`` (`backups_unfinished`).
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from ralphd.dist.controller import facts
from ralphd.dist.controller.ledger import View, Write
from ralphd.dist.protocol import codec, seam
from ralphd.dist.protocol.names import MAX_NAME_BYTES
from ralphd.dist.store import schema2

INDETERMINATE = "indeterminate"


@dataclass(frozen=True)
class Principal:
    """Who a request is by: a token's id, or one of B.7's fixed names. `actions`, when a token is
    narrowed, is all it may do of its role's. `by_token` says that a token made it, whose expiry and
    revocation are judged again where the request takes effect (B.4)."""

    id: str
    name: str
    role: str | None
    actions: frozenset[str] | None = None
    by_token: bool = field(default=False, compare=False)


LOCAL = Principal("local", "local", "admin")
# the start step that mints the first admin's token (B.6)
BOOTSTRAP = Principal("bootstrap", "bootstrap", "admin")
# the offline recovery of an admin token (B.6), whoever runs it
OFFLINE = Principal("offline", "offline", "admin")


@dataclass(frozen=True)
class Request:
    """What a write asks: by whom, over what, which action on which target.

    `arguments` are the canonical bytes, of which only the digest and length are recorded, and `given`
    the values they are the bytes of, which the write's effect takes. A refused command that gave none has
    empty `arguments`, and its row no digest and no length.
    `principal` is ``None`` for a caller who was not authenticated.
    """

    principal: Principal | None
    interface: str
    action: str | None = None
    target: str | None = None
    arguments: bytes = b"{}"
    request_id: str | None = None
    peer: str | None = None
    given: Mapping[str, Any] = field(default_factory=dict, compare=False)


def digest(arguments: bytes) -> str:
    return hashlib.sha256(arguments).hexdigest()


def is_node_name(name: str | None) -> bool:
    """Whether what a caller who was not authenticated says is a node name may be recorded."""
    return bool(name) and len(name.encode("utf-8")) <= MAX_NAME_BYTES and not schema2.token_shaped(name)


def audit_row(
    view: View, request: Request, *, at: str, outcome: str, reason: str | None = None, state: str | None = None,
    count: int = 1,
) -> Write:
    """One audit row of `request`, with the next number of the log. The decision chooses it, so the rows of
    one transition follow one another [``journal_repeats_catalogue``]: disabled, SQLite chooses it as the row
    is written, and the journal, which lacks the rows of counted refusals, gives the row another one."""
    who = request.principal
    command = who is not None and request.action in schema2.COMMAND_ACTIONS
    arguments = request.arguments if command else b""
    target = request.target
    # of such a caller's claims only a node name is kept, which the worker listener alone takes
    if who is None and not (request.interface == "worker" and is_node_name(target)):
        target = None
    number = view.number("audit_log", "number") if seam.enabled("journal_repeats_catalogue") else None
    return Write(
        "INSERT INTO audit_log (number, at, principal, name, role, interface, peer, action, target, request_id,"
        " outcome, reason, state, kind, arguments_sha256, arguments_length, count)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            number,
            at,
            None if who is None else who.id,
            None if who is None else schema2.capped(who.name),
            None if who is None else who.role,
            request.interface,
            request.peer,
            request.action,
            schema2.capped(target),
            None if who is None else schema2.capped(request.request_id),
            outcome,
            reason,
            None if who is None else state,
            request.action if command else None,
            digest(arguments) if arguments else None,
            len(arguments) if arguments else None,
            count,
        ),
    )


def _row(view: View, request: Request, **fields: Any) -> list[Write]:
    """`audit_row`, as what a transition writes with everything else of its write
    [``audit_with_write``]: disabled, the write takes effect without it."""
    return [audit_row(view, request, **fields)] if seam.enabled("audit_with_write") else []


def binding_row(view: View, request: Request, *, state: str, outcome: object) -> Write:
    """The request binding of an accepted write; `outcome` is what its retry is answered with, ``None``
    while pending and for a command, whose answer its command binding holds."""
    if request.principal is None or request.request_id is None or request.action is None:
        raise ValueError("a request binding needs a principal, an id and an action")
    # a bound id is written again only with a guard of its reuse off, which then binds it anew
    return Write(
        "INSERT OR REPLACE INTO request_bindings"
        " (request_id, principal, action, target, digest, state, outcome, bound_generation, rowid)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            request.request_id,
            request.principal.id,
            request.action,
            request.target,
            digest(request.arguments),
            state,
            None if outcome is None else codec.canonical_dumps(outcome).decode("utf-8"),
            view.next_generation,
            view.number("request_bindings", "rowid"),
        ),
    )


def acceptance_rows(view: View, request: Request, *, at: str, outcome: object = None) -> list[Write]:
    """The binding and the acceptance row of a write, to commit with its effect.

    A command is pending until its command binding has its answer; any other write ends in this
    commit, with `outcome`, and has one. A write without a request id (D.3) has the row alone.
    """
    if request.action == schema2.BACKUP_ACTION:
        raise ValueError("backup is journalled")
    command = request.action in schema2.COMMAND_ACTIONS
    state = "pending" if command else "final"
    writes = _row(view, request, at=at, outcome="accepted", state=state)
    if request.action not in schema2.NO_REQUEST_ID_ACTIONS:
        if command != (outcome is None):
            raise ValueError("a command's binding holds no outcome, and every other write's does")
        writes.append(binding_row(view, request, state=state, outcome=outcome))
    return writes


def replay_rows(view: View, request: Request, *, at: str, state: str) -> list[Write]:
    """The row of a retry that collects the recorded outcome, with the state it found (D.3, D.4)."""
    return _row(view, request, at=at, outcome="replayed", state=state)


def refusal_rows(view: View, request: Request, *, at: str, reason: str, count: int = 1) -> list[Write]:
    """The row of a refused write, which binds nothing; `count` of them for counted refusals."""
    return _row(view, request, at=at, outcome="refused", reason=reason, count=count)


def answer_writes(command: str, record: str, *, unanswered: Mapping[str, Any] | None = None) -> list[Write]:
    """The answer of a binding that has none, stored once, and its request binding's state, final from
    that commit (PRD D.3). A legacy binding has no request binding. `unanswered` is the binding's `run`
    and `epoch` where it has no answer yet, so that this stores one; the journal then says the fact."""
    said = None if unanswered is None else facts.command_answer(command, unanswered["run"], unanswered["epoch"], record)
    return [
        Write(
            "UPDATE command_bindings SET answer = ? WHERE command_id = ? AND answer IS NULL", (record, command),
            fact=said,
        ),
        Write("UPDATE request_bindings SET state = 'final' WHERE request_id = ? AND state = 'pending'", (command,)),
    ]


# ---- backup's journal ---------------------------------------------------------------------------


def backup_started(view: View, request: Request, *, at: str) -> list[Write]:
    """The pending binding and the row ``started``, to commit before the file is made."""
    if request.action != schema2.BACKUP_ACTION or request.target is not None:
        raise ValueError("a backup's path is the caller's text: it is in its arguments, and has no target")
    return [
        *_row(view, request, at=at, outcome="started", state="pending"),
        binding_row(view, request, state="pending", outcome=None),
    ]


def backup_record(view: View, request_id: str) -> dict[str, object] | None:
    """What a retry of a backup's id is answered with: ``pending``, or its recorded outcome; ``None``
    when no backup is bound to it."""
    row = view.one(
        "SELECT state, outcome FROM request_bindings WHERE request_id = ? AND action = ?",
        (request_id, schema2.BACKUP_ACTION),
    )
    if row is None:
        return None
    return {"outcome": "pending", "reason": None} if row[0] == "pending" else codec.decode(row[1])


def backup_finished(view: View, request_id: str, *, at: str, outcome: str, reason: str | None = None) -> list[Write]:
    """The outcome of a pending backup and its second row; nothing when none is pending under the id.

    It asks nothing of the stop or of the token (B.7): what was started is recorded.
    """
    if outcome not in schema2.BACKUP_OUTCOMES:
        raise ValueError(f"not a backup's outcome: {outcome!r}")
    row = view.one(
        "SELECT a.principal, a.name, a.role, a.interface, a.peer FROM request_bindings r"
        " JOIN audit_log a ON a.request_id = ? AND a.outcome = 'started'"
        " WHERE r.request_id = ? AND r.action = ? AND r.state = 'pending'",
        (schema2.capped(request_id), request_id, schema2.BACKUP_ACTION),
    )
    if row is None:
        return []
    principal, name, role, interface, peer = row
    request = Request(
        Principal(principal, name, role), interface, schema2.BACKUP_ACTION, request_id=request_id, peer=peer
    )
    record = codec.canonical_dumps({"outcome": outcome, "reason": reason}).decode("utf-8")
    return [
        *_row(view, request, at=at, outcome=outcome, reason=reason, state="final"),
        Write(
            "UPDATE request_bindings SET state = 'final', outcome = ? WHERE request_id = ? AND state = 'pending'",
            (record, request_id),
        ),
    ]


def backups_unfinished(view: View, *, at: str) -> list[Write]:
    """A start's recovery: every backup still pending is ``indeterminate``, and no file is made."""
    writes: list[Write] = []
    for (request_id,) in view.rows(
        "SELECT request_id FROM request_bindings WHERE action = ? AND state = 'pending' ORDER BY rowid",
        (schema2.BACKUP_ACTION,),
    ):
        writes += backup_finished(view, request_id, at=at, outcome=INDETERMINATE)
    return writes
