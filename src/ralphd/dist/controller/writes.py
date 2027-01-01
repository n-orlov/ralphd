"""A client's write: the judgement of its request id and the one transition that commits it (PRD D.3,
B.7).

`commit` runs a write's decision as one ledger transition, which holds its judgement (B.2 steps 4 to
8), its effect, its request binding and its audit row (``ralphd.dist.controller.audit``)
[``judged_in_one_step``]. It begins with the credential again (step 4,
``ralphd.dist.controller.authority``), for a new write and for a replay. A refusal the decision raises is what the transition decides:
the refusal's own row and nothing else, raised again once that row is committed. A write refused before
its transition, for its shape, has its row from `refused`.

`earlier` judges the request id (B.2 step 5): new, or bound, and then the request is a retry that
collects the recorded outcome or a reuse, refused ``command_id_reused`` [``request_bound_once``]. A
request by another principal than the binding's is such a reuse, whatever else it holds, and no other
field of it is compared first [``retry_same_principal``]. A retry between two requests of the command
family is compared by the command's binding alone (``ralphd.dist.controller.commands``).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from ralphd.dist import admin
from ralphd.dist.controller import audit, authority
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Decision, Ledger, View
from ralphd.dist.protocol import codec, seam
from ralphd.dist.store import schema2

REUSED = "command_id_reused"


@dataclass(frozen=True)
class Done:
    """What a write's transition found: the answer, and whether it was recorded before."""

    answer: Any = None
    replayed: bool = False


@dataclass(frozen=True)
class Earlier:
    """The request binding of a retry: its state and, when final, its recorded outcome."""

    state: str
    outcome: Any


# `judge(view, at)`: the writes of an accepted write and its one effect, a `Done`
Decide = Callable[[View, str], Decision]


def _principal_needed(request: audit.Request) -> None:
    """No write of a client reaches the ledger without a principal (D.1): what a caller who is none was
    refused is only counted (``ralphd.dist.controller.refusals``)."""
    if request.principal is None:
        raise ValueError("a client's write needs a principal")


def now(controller: Controller) -> str:
    return datetime.fromtimestamp(controller.clock.time(), UTC).isoformat()


def commit(controller: Controller, ledger: Ledger, request: audit.Request, *, judge: Decide) -> Done:
    """The one transition of a write by `request`: its `Done`, or `admin.Refused` once the refusal's
    row is committed."""
    _principal_needed(request)
    at = now(controller)

    def decide(view: View) -> Decision:
        try:
            authority.still_holds(view, request.principal, now=controller.clock.time())
            return judge(view, at)
        except admin.Refused as refusal:
            return Decision(audit.refusal_rows(view, request, at=at, reason=refusal.reason), [refusal])

    if seam.enabled("judged_in_one_step"):
        [made] = ledger.transition(decide).effects
    else:  # judged in a step of its own, and written by a transition that asks nothing more
        judged: list[Decision] = []
        ledger.transition(lambda view: judged.append(decide(view)) or Decision())
        [made] = ledger.transition(lambda view: view.renumbered(judged[0])).effects
    if isinstance(made, admin.Refused):
        raise made
    return made


def refused(controller: Controller, ledger: Ledger, request: audit.Request, reason: str) -> None:
    """The row of a write refused before its own transition."""
    _principal_needed(request)
    at = now(controller)

    def row(view: View) -> Decision:
        return Decision(audit.refusal_rows(view, request, at=at, reason=reason))

    ledger.transition(row)


def earlier(view: View, request: audit.Request) -> Earlier | None:
    """``None`` when the request's id is new; the binding it retries; else `admin.Refused`."""
    ident = request.request_id
    if view.one("SELECT 1 FROM command_bindings WHERE command_id = ? AND legacy = 1", (ident,)):
        raise admin.Refused(REUSED, "the id is a legacy command's")
    row = view.one(
        "SELECT principal, action, target, digest, state, outcome FROM request_bindings WHERE request_id = ?",
        (ident,),
    )
    if row is None:
        return None
    principal, action, target, digest, state, outcome = row
    assert request.principal is not None
    if principal != request.principal.id and seam.enabled("retry_same_principal"):
        raise admin.Refused(REUSED, "the id is another principal's")
    family = action in schema2.COMMAND_ACTIONS and request.action in schema2.COMMAND_ACTIONS
    if not family and (action, target, digest) != (request.action, request.target, audit.digest(request.arguments)):
        if seam.enabled("request_bound_once"):
            raise admin.Refused(REUSED, "the id is bound to another request")
        return None
    return Earlier(state, None if outcome is None else codec.decode(outcome))
