"""Commands at the controller (PRD P.12, P.3 sends): the bindings, what is sent for one, its answer.

A client id is bound once, in one transition, to the run, the epoch and id of its current assignment,
the kind and the canonical arguments [``id_bound_once``], and the principal that asked, which the
frames carry to the worker; the request binding and the audit row are the same transition's
(``ralphd.dist.controller.writes``). A request reaches this judgement with its shape and kind accepted.
Its id is looked up before the run's state: one a legacy command, another principal or a request of another
sort has is refused ``command_id_reused``; with the same run, kind and arguments the request is a retry and
reads that binding, whatever has happened to the run since, and with anything else it is refused
``command_id_reused`` too. A new id is refused under the
stop (``stopped``), under its run's hold (``held``), for a run with no assignment (``not_assigned``)
and while its node has no welcomed link (``node_unreachable``) [``command_refused_offline``]: nothing is
bound and no worker is contacted. An abort is bound only to a run's current assignment that has no
verdict, is accepted and is on a node with a welcomed link, else ``already_finished``,
``abort_not_accepted`` (a run with no assignment too) or ``abort_unavailable_offline``
[``abort_needs_live_link``]. Once it is bound
that assignment's launch authority is never sent again (``ralphd.dist.controller.assignments``).

What a binding's installation is sent is chosen as it is sent, under the ledger lock
[``command_state_at_send``]: nothing when it is answered, or its run is held, or the stop stands;
``command`` while its assignment has authority (the run's latest epoch, no verdict); ``lookup`` once
that has ended. Either carries the generation of the binding's own commit, however late it is sent.
`hand_out` sends a binding when it is made and, for every unanswered one of an installation
(`deliveries`), at each welcome of it. A frame is retransmitted only while it would still be chosen.

A request waits for its binding's answer for the controller's request timeout (`answered`), outside
every transition, and `wake` releases those whose answer a transition has committed. The one read that
then takes the outcome judges the asking token again (``ralphd.dist.controller.authority``).

The log (stderr) says which way an answer came: one line for each frame queued for a binding, with its
type and link, and one for each request that found the answer already recorded.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Mapping
from functools import partial
from typing import Any

from ralphd.dist import admin
from ralphd.dist.controller import (
    assignments,
    audit,
    authority,
    completion,
    delivery,
    facts,
    writes,
)
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Decision, Ledger, View, Write
from ralphd.dist.controller.stop_holds import held_causes, stop_causes
from ralphd.dist.protocol import codec, equality, frames, seam

COMMAND = "command"
LOOKUP = "lookup"
ABORT = frames.ABORT_KIND
# what a binding's id, kind and canonical arguments may take together: a frame carries all three, the
# arguments escaped as a string, and one too long for the link could never be delivered
MAX_COMMAND_BYTES = 256 * 1024


def binding(view: View, command: str) -> dict[str, Any] | None:
    """The binding of a command id, with its principal (``None`` for a legacy one), the generation of
    its commit and its answer record; ``None`` when the id is unbound."""
    row = view.one(
        "SELECT run_id, epoch, assignment_id, kind, arguments, bound_generation, answer, principal, principal_name"
        " FROM command_bindings WHERE command_id = ?",
        (command,),
    )
    if row is None:
        return None
    *values, principal, name = row
    found = dict(zip(("run", "epoch", "assignment", "kind", "arguments", "generation", "answer"), values, strict=True))
    found["principal"] = None if principal is None else {"id": principal, "name": name}
    return found


# ---- binding ------------------------------------------------------------------------------------


def _abort_refusal(view: View, assignment: str, delivered: str, offline: bool) -> str | None:
    """Why no abort of the run's current assignment is bound, ``None`` when one may be."""
    if completion.has_verdict(view, assignment):
        return "already_finished"
    if delivered != "accepted":
        return "abort_not_accepted"
    return "abort_unavailable_offline" if offline else None


def _bind(view: View, controller: Controller, request: audit.Request, at: str) -> Decision:
    """The binding of a new id, with its request binding and audit row; a retry of a bound one has the
    row of a replay alone."""
    command, run, kind = request.request_id, request.target, request.action
    arguments = request.arguments.decode("utf-8")
    assert command is not None and run is not None and kind is not None
    writes.earlier(view, request)
    bound = binding(view, command)
    if bound is not None:
        if equality.same_binding(bound, {**bound, "run": run, "kind": kind, "arguments": arguments}):
            state = "pending" if bound["answer"] is None else "final"
            return Decision(audit.replay_rows(view, request, at=at, state=state), [writes.Done(replayed=True)])
        if seam.enabled("id_bound_once"):
            raise admin.Refused("command_id_reused")
    assignments.require_run(view, run)
    if stop_causes(view) and seam.enabled("stop_admission"):
        raise admin.Refused("stopped")
    if held_causes(view, run) and seam.enabled("hold_admission"):
        raise admin.Refused("held")
    current = view.one(
        "SELECT assignment_id, epoch, node, delivery, installation FROM assignments WHERE run_id = ?"
        " ORDER BY epoch DESC LIMIT 1",
        (run,),
    )
    if current is None:
        raise admin.Refused("abort_not_accepted" if kind == ABORT else "not_assigned")
    assignment, epoch, _, delivered, installation = current
    link = controller.link_to(installation)
    offline = link is None or not link.eligible
    if kind == ABORT:
        refusal = _abort_refusal(view, assignment, delivered, offline)
        if refusal and seam.enabled("abort_needs_live_link"):
            raise admin.Refused(refusal)
    elif offline and seam.enabled("command_refused_offline"):
        raise admin.Refused("node_unreachable")
    who = request.principal
    assert who is not None
    # a bound id reaches this write only with a guard of its reuse off, which then binds it anew
    return Decision(
        [
            Write(
                "INSERT OR REPLACE INTO command_bindings"
                " (command_id, run_id, epoch, assignment_id, kind, arguments, bound_generation, answer,"
                " principal, principal_name, legacy, rowid) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, 0, ?)",
                (
                    command, run, epoch, assignment, kind, arguments, view.next_generation, who.id, who.name,
                    view.number("command_bindings", "rowid"),
                ),
                fact=facts.command(command, run, epoch, kind, assignment, arguments, who.id),
            ),
            *audit.acceptance_rows(view, request, at=at),
        ],
        [writes.Done()],
    )


def request(
    controller: Controller, ledger: Ledger, command: str, run: str, kind: str, arguments: str,
    *, principal: audit.Principal, interface: str = "socket",
) -> None:
    """Bind `command` for `principal`, if it is new, and send it. `arguments` are canonical JSON."""
    bind(controller, ledger, audit.Request(principal, interface, kind, run, arguments.encode("utf-8"), command))


def bind(controller: Controller, ledger: Ledger, asked: audit.Request) -> None:
    """Bind the id of `asked`, if it is new, to its run, kind and canonical arguments, and send it."""
    command = asked.request_id
    assert command is not None

    def decide(view: View, at: str) -> Decision:
        return _bind(view, controller, asked, at)

    made = writes.commit(controller, ledger, asked, judge=decide)
    if not made.replayed:
        hand_out(controller, ledger, command)


# ---- sends --------------------------------------------------------------------------------------


def _chosen(view: View, command: str) -> tuple[str, dict[str, Any], dict[str, Any]] | None:
    """What P.12's table sends for a binding as the catalogue stands: the frame type, the binding and
    its assignment. ``None`` when nothing is to be sent."""
    bound = binding(view, command)
    if bound is None or bound["answer"] is not None:
        return None
    if stop_causes(view) and seam.enabled("stop_admission"):
        return None
    if held_causes(view, bound["run"]) and seam.enabled("hold_admission"):
        return None
    assigned = assignments.assignment_row(view, bound["assignment"])
    if assigned is None:
        return None
    ended = assignments.superseded(view, assigned) or completion.has_verdict(view, bound["assignment"])
    # disabled, the frame the binding was made for is sent whatever has become of its authority
    frame_type = LOOKUP if ended and seam.enabled("command_state_at_send") else COMMAND
    return frame_type, bound, assigned


def _passes(view: View, installation: str, assigned: Mapping[str, Any], frame_type: str) -> bool:
    """A frame's final check: the installation is still the assignment's, and a `command` still
    has its authority, which a `lookup` asks nothing of."""
    if frame_type == LOOKUP:
        return assignments.of_installation(view, installation, assigned)
    return assignments.sendable(view, installation, assigned, frame_type)


def _still(view: View, installation: str, command: str, frame_type: str) -> bool:
    """A retransmission's check: the frame is still the one to send, and passes its own."""
    found = _chosen(view, command)
    return found is not None and found[0] == frame_type and _passes(view, installation, found[2], frame_type)


def hand_out(controller: Controller, ledger: Ledger, command: str) -> None:
    """Queue what a binding calls for on its installation's link, if that has a welcomed one."""

    def queue(view: View) -> None:
        found = _chosen(view, command)
        if found is None:
            return
        frame_type, bound, assigned = found
        installation = assigned["installation"]
        link = controller.link_to(installation)
        if link is None or not link.eligible:
            return
        if seam.enabled("send_revalidates") and not _passes(view, installation, assigned, frame_type):
            return
        fields = {name: bound[name] for name in equality.BINDING_FIELDS}
        delivery.send_numbered(
            controller,
            ledger,
            link,
            frame_type,
            partial(_still, installation=installation, command=command, frame_type=frame_type),
            {"command": command, **fields, "generation": bound["generation"]},
        )
        print(f"controller: command {command!r} is sent as {frame_type} on link {link.link} of {link.node}",
              file=sys.stderr, flush=True)

    ledger.read(queue)


def deliveries(view: View, installation: str) -> list[str]:
    """The unanswered bindings of an installation's assignments, in the order they were made."""
    rows = view.rows(
        "SELECT c.command_id FROM command_bindings c JOIN assignments a ON a.assignment_id = c.assignment_id"
        " WHERE a.installation = ? AND c.answer IS NULL ORDER BY c.rowid",
        (installation,),
    )
    return [command for (command,) in rows]


# ---- answers ------------------------------------------------------------------------------------


def _answer(view: View, command: str) -> str | None:
    bound = binding(view, command)
    return None if bound is None else bound["answer"]


def _release(waiter: asyncio.Future[None]) -> None:
    if not waiter.done():
        waiter.set_result(None)


async def answered(controller: Controller, ledger: Ledger, command: str, principal: audit.Principal) -> str | None:
    """The answer record of a bound id, waiting for it within the request timeout; ``None`` when none
    has come. However the wait ends, one read judges `principal` again and takes the outcome (B.4,
    D.4): a token revoked or expired by then is `admin.Refused`, and the binding stands as it is."""

    def taken(view: View) -> str | None:
        authority.still_holds(view, principal, now=controller.clock.time())
        return _answer(view, command)

    if ledger.read(partial(_answer, command=command)) is not None:
        print(f"controller: command {command!r} is answered from the catalogue", file=sys.stderr, flush=True)
        return ledger.read(taken)
    waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    waiters = controller.awaited.setdefault(command, [])
    waiters.append(waiter)
    timer = controller.clock.call_later(controller.request_timeout, partial(_release, waiter))
    try:
        await waiter
    finally:
        timer.cancel()
        if waiter in waiters:
            waiters.remove(waiter)
        if not waiters and controller.awaited.get(command) is waiters:
            del controller.awaited[command]
    return ledger.read(taken)


def wake(controller: Controller, ledger: Ledger) -> None:
    """Release every request whose binding has its answer committed."""
    if not controller.awaited:
        return

    def settled(view: View) -> list[str]:
        return [command for command in controller.awaited if _answer(view, command) is not None]

    for command in ledger.read(settled):
        for waiter in controller.awaited.pop(command):
            _release(waiter)


def reply(command: str, record: str | None) -> dict[str, Any]:
    """The admin answer of a command: its answer and result, or ``pending``."""
    if record is None:
        return {"id": command, "state": "pending"}
    found = codec.decode(record)
    return {"id": command, "state": "answered", "answer": found["answer"], "result": found["result"]}
