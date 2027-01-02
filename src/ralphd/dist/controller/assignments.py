"""Handing work to nodes (PRD P.3 sends, P.4 dispatch and launch authority).

`dispatch` gives every queued job that can have one its run's first assignment, in one ledger
transition, and then sends it: that commit is the point of no return, and no frame of an assignment
precedes it. A job goes to the node it named, or to the first eligible node by name, once that node
has a welcomed link. A run that is held, has an assignment already or belongs to another job
[``owner_check``] is not dispatched, and nothing is while the stop stands.

`resume` is every later assignment of a run: the next epoch, on the run's pinned node and
installation. It needs the current epoch's committed ``failed`` or ``aborted`` verdict
[``resume_needs_verdict``] and nothing else is taken for proof that the earlier epoch ended: neither
a lost link nor the time it has been lost.

An assignment frame is the only source of a worker's launch authority. After a welcome, `resends_for`
chooses the assignments of the answered installation whose authority may be lost (a ``pending``
record in the manifest, or one still ``sent`` that the manifest lacks) and that are assignable now:
unheld, no stop, no verdict [``resend_only_if_assignable``] and no abort bound
[``abort_bars_launch``]. Authority belongs to the run's current epoch: an assignment of an older one
is neither sent nor resent [``epoch_check``].

`hand_out` checks a frame against the live catalogue and queues it on the node's link under the
ledger lock, with no commit between [``send_revalidates``]; the same check runs again before each
retransmission (``ralphd.dist.controller.delivery``).

`receive_frame` classifies a worker's frame. A frame of any type that names an assignment the
catalogue lacks, or an epoch it never issued for the run, is stop evidence (``unknown_assignment``).
An ``accepted`` applies: delivery moves from ``sent`` to ``accepted``. A ``live`` frame is judged as an
``accepted`` one is and writes nothing: no catalogue field records that an engine runs. An ``events``
frame applies as ``ralphd.dist.controller.events`` says, or holds its run, and a ``finished`` one as
``ralphd.dist.controller.completion`` says. A ``result`` gives the binding it answers its answer
(``ralphd.dist.controller.commands``), if it has none yet. One naming an id the catalogue does not
bind, or bound to another run, epoch or assignment, is stop evidence (``unknown_binding``); one
unequal to the committed answer holds its run (``command_conflict``). An ``evidence`` frame
reporting an unavailable history, or a position the worker refused, holds its run.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Mapping
from functools import partial
from typing import Any

from ralphd.dist import admin
from ralphd.dist.controller import audit, classification, compat, completion, delivery, events, facts
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Decision, Ledger, View, Write
from ralphd.dist.controller.manifest_entries import ack_refusal_holds, history_holds, predecessor_holds
from ralphd.dist.controller.stop_holds import HoldCause, StopCause, held_causes, stop_causes
from ralphd.dist.protocol import codec, equality, frames, manifest, seam

ASSIGNMENT = "assignment"
RESEND = "resend"
# the verdicts after which a run may be resumed
RESUMABLE = ("failed", "aborted")

_COLUMNS = (
    "run_id, assignment_id, job_id, epoch, node, installation, catalogue_id, issue_generation,"
    " payload, payload_sha256, delivery"
)
# the frame fields an assignment row gives, in the row's column order
_FIELDS = (
    "run", "assignment", "job", "epoch", "node", "installation", "catalogue", "generation", "payload", "sha256",
)


def assignment_row(view: View, assignment: str) -> dict[str, Any] | None:
    row = view.one(f"SELECT {_COLUMNS} FROM assignments WHERE assignment_id = ?", (assignment,))  # noqa: S608
    if row is None:
        return None
    return dict(zip((*_FIELDS, "delivery"), row, strict=True))


# ---- dispatch -----------------------------------------------------------------------------------


def _registered(view: View, eligible: frozenset[str]) -> dict[str, str]:
    """The installation by the name it is registered under, of those of `eligible` that still are: a
    removed one's link makes no name eligible, though another bears it now."""
    found = {}
    for installation in eligible:
        row = view.one(
            "SELECT name FROM nodes WHERE installation = ? AND removed_generation IS NULL", (installation,)
        )
        if row is not None:
            found[row[0]] = installation
    return found


def _assign(view: View, eligible: frozenset[str]) -> Decision:
    """The first assignment of every queued job that can have one now; `eligible` holds the
    installations with a welcomed link."""
    if not eligible or (stop_causes(view) and seam.enabled("stop_admission")):
        return Decision()
    linked = _registered(view, eligible)
    if not linked:
        return Decision()
    writes: list[Write] = []
    made: list[tuple[str, str]] = []
    taken: set[str] = set()
    generation = view.next_generation
    queued = view.rows(
        "SELECT q.job_id, q.node, j.run_id, j.payload, j.payload_sha256 FROM queue q"
        " JOIN jobs j ON j.job_id = q.job_id ORDER BY q.position"
    )
    for job, wanted, run, payload, digest in queued:
        node = min(linked) if wanted is None else wanted
        installation = linked.get(node)
        if installation is None or run in taken:
            continue
        if held_causes(view, run) and seam.enabled("hold_admission"):
            continue
        owner = view.one("SELECT owner_job FROM runs WHERE run_id = ?", (run,))
        if owner is not None and owner[0] not in (None, job) and seam.enabled("owner_check"):
            continue
        if view.one("SELECT 1 FROM assignments WHERE run_id = ?", (run,)):
            continue  # a later assignment is a resume, which only the `resume` verb makes
        assignment = uuid.uuid4().hex
        taken.add(run)
        made.append((installation, assignment))
        # 1, since no assignment was found above
        epoch = view.number("assignments", "epoch", run_id=run)
        # the submit that queued the job, which the journal says of its reservation
        asked = view.one(
            "SELECT request_id, principal FROM request_bindings WHERE action = 'submit' AND target = ?", (run,)
        )
        request, principal = asked or (None, None)
        writes += [
            # the run's row, new or of before (a hold names a run first). No upsert: for one SQLite looks at
            # the rows that refer to the run, the history's among them, which no counted statement reads (P.2.4)
            Write(
                "INSERT INTO runs (run_id, owner_job, node, installation, created_generation)"
                " VALUES (?, ?, ?, ?, ?) ON CONFLICT (run_id) DO NOTHING",
                (run, job, node, installation, generation),
            ),
            Write(
                "UPDATE runs SET owner_job = ?, node = ?, installation = ? WHERE run_id = ?",
                (job, node, installation, run),
            ),
            Write(
                "INSERT INTO assignments (assignment_id, run_id, job_id, epoch, node, installation,"
                " catalogue_id, issue_generation, payload, payload_sha256, delivery)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'sent')",
                (assignment, run, job, epoch, node, installation, view.catalogue_id, generation, payload, digest),
                fact=facts.reserve(
                    assignment=assignment, job=job, run=run, epoch=epoch, owner=node, installation=installation,
                    payload=payload, payload_sha256=digest, catalogue=view.catalogue_id, generation=generation,
                    request=request, principal=principal,
                ),
            ),
            Write("DELETE FROM queue WHERE job_id = ?", (job,)),
        ]
    return Decision(writes, made)


def dispatch(controller: Controller, ledger: Ledger) -> None:
    """Assign every queued job that an eligible node can take, and send each assignment made."""
    eligible = frozenset(installation for installation, link in controller.links.items() if link.eligible)
    if not eligible:
        return
    for installation, assignment in ledger.transition(lambda view: _assign(view, eligible)).effects:
        hand_out(controller, ledger, installation, assignment, ASSIGNMENT)


# ---- resume -------------------------------------------------------------------------------------


def require_run(view: View, run: str) -> None:
    """Refuse ``run_not_found`` what names a run that no row of `jobs` or of `runs` names (B.2)."""
    # `runs` is asked by its key; only a run it does not name is looked for in `jobs`, which has none
    if view.one("SELECT 1 FROM runs WHERE run_id = ?", (run,)) is not None:
        return
    if view.one("SELECT 1 FROM jobs WHERE run_id = ?", (run,)) is None:
        raise admin.Refused("run_not_found")


def resume_decision(
    view: View, eligible: frozenset[str], run: str, payload: bytes | None, asked: audit.Request | None = None
) -> Decision:
    """The next epoch's assignment of `run`, or the refusal of it. Its effect is the node, the
    assignment id and the epoch. Without a `payload` the current epoch's is given again. `asked` is the
    request that resumes, which the journal says of the reservation."""
    require_run(view, run)
    if stop_causes(view) and seam.enabled("stop_admission"):
        raise admin.Refused("stopped")
    if held_causes(view, run) and seam.enabled("hold_admission"):
        raise admin.Refused("held")
    current = view.one(
        "SELECT a.assignment_id, a.job_id, a.epoch, a.payload, a.payload_sha256,"
        " r.owner_job, r.node, r.installation"
        " FROM assignments a JOIN runs r ON r.run_id = a.run_id WHERE a.run_id = ? ORDER BY a.epoch DESC LIMIT 1",
        (run,),
    )
    if current is None:  # never assigned: there is no epoch to have settled
        raise admin.Refused("not_settled")
    assignment, job, epoch, given, digest, owner, node, installation = current
    # the resume is the owner job's: another job's assignment or second job of the run is not resumed
    other = job != owner or view.one("SELECT 1 FROM jobs WHERE run_id = ? AND job_id != ?", (run, owner))
    if other and seam.enabled("owner_check"):
        raise admin.Refused("run_owned")
    verdict = view.one("SELECT outcome FROM verdicts WHERE run_id = ? AND epoch = ?", (run, epoch))
    if (verdict is None or verdict[0] not in RESUMABLE) and seam.enabled("resume_needs_verdict"):
        raise admin.Refused("not_settled" if verdict is None else "succeeded")
    if installation not in eligible or view.installation_of(node) != installation:
        raise admin.Refused("node_absent")
    if payload is not None:
        given, digest = payload, hashlib.sha256(payload).hexdigest()
    made = uuid.uuid4().hex
    following = view.number("assignments", "epoch", run_id=run)
    return Decision(
        [
            Write(
                "INSERT INTO assignments (assignment_id, run_id, job_id, epoch, node, installation,"
                " catalogue_id, issue_generation, payload, payload_sha256, delivery)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'sent')",
                (
                    made, run, owner, following, node, installation, view.catalogue_id, view.next_generation, given,
                    digest,
                ),
                fact=facts.reserve(
                    assignment=made, job=owner, run=run, epoch=following, owner=node, installation=installation,
                    payload=given, payload_sha256=digest, catalogue=view.catalogue_id,
                    generation=view.next_generation, request=None if asked is None else asked.request_id,
                    principal=None if asked is None else asked.principal.id,
                ),
            )
        ],
        [(installation, made, epoch + 1)],
    )


# ---- launch authority ---------------------------------------------------------------------------


def superseded(view: View, assigned: Mapping[str, Any]) -> bool:
    """Whether the run has an assignment of a later epoch, which ends this one's authority
    [``epoch_check``]."""
    later = view.one(
        "SELECT 1 FROM assignments WHERE run_id = ? AND epoch > ?", (assigned["run"], assigned["epoch"])
    )
    return later is not None and seam.enabled("epoch_check")


def _barred(view: View, assigned: Mapping[str, Any]) -> bool:
    """Whether the assignment is no longer one to start: the stop, a hold or a verdict."""
    return bool(
        stop_causes(view)
        or held_causes(view, assigned["run"])
        or completion.has_verdict(view, assigned["assignment"])
    )


def _abort_bars(view: View, assigned: Mapping[str, Any]) -> bool:
    """Whether an abort is bound, after which launch authority is never sent again
    [``abort_bars_launch``]."""
    abort = view.one(
        "SELECT 1 FROM command_bindings WHERE assignment_id = ? AND kind = 'abort'", (assigned["assignment"],)
    )
    return abort is not None and seam.enabled("abort_bars_launch")


def _may_resend(view: View, assigned: Mapping[str, Any]) -> bool:
    if _abort_bars(view, assigned) or superseded(view, assigned):
        return False
    return not (_barred(view, assigned) and seam.enabled("resend_only_if_assignable"))


def resends_for(view: View, manifest: Mapping[str, Any]) -> list[str]:
    """The assignments whose authority the welcome of this admitted manifest reissues, by run."""
    reported = {
        entry["assignment"]: entry["state"]
        for entry in manifest["entries"]
        if entry["entry"] == "assignment" and entry["catalogue"] == view.catalogue_id
    }
    chosen = []
    rows = view.rows(
        "SELECT assignment_id, delivery FROM assignments WHERE installation = ? ORDER BY run_id, epoch",
        (manifest["identity"],),
    )
    for assignment, delivered in rows:
        state = reported.get(assignment)
        if state == "pending" or (state is None and delivered == "sent"):
            assigned = assignment_row(view, assignment)
            if assigned is not None and _may_resend(view, assigned):
                chosen.append(assignment)
    return chosen


# ---- sends --------------------------------------------------------------------------------------


def of_installation(view: View, installation: str, assigned: Mapping[str, Any]) -> bool:
    """Whether the assignment is of `installation`, which is still registered under the assignment's name."""
    return assigned["installation"] == installation and view.installation_of(assigned["node"]) == installation


def sendable(view: View, installation: str, assigned: Mapping[str, Any], kind: str) -> bool:
    """A frame's final check: the assignment is this installation's, and still to be given."""
    if not of_installation(view, installation, assigned):
        return False
    if kind == RESEND:
        return _may_resend(view, assigned)
    return not (superseded(view, assigned) or _barred(view, assigned))


def _still(view: View, installation: str, assignment: str, kind: str) -> bool:
    """A retransmission's check: the frame's own, and it sends launch authority again."""
    assigned = assignment_row(view, assignment)
    return assigned is not None and sendable(view, installation, assigned, kind) and not _abort_bars(view, assigned)


def hand_out(controller: Controller, ledger: Ledger, installation: str, assignment: str, kind: str) -> None:
    """Queue the `kind` frame of an assignment on the installation's link, if it has a welcomed one."""

    def queue(view: View) -> None:
        link = controller.links.get(installation)
        assigned = assignment_row(view, assignment)
        if link is None or not link.eligible or assigned is None:
            return
        if seam.enabled("send_revalidates") and not sendable(view, installation, assigned, kind):
            return
        fields = {name: assigned[name] for name in _FIELDS}
        fields["payload"] = bytes(fields["payload"]).decode("utf-8")
        fields["stop_timeout_seconds"] = controller.stop_timeout
        delivery.send_numbered(
            controller,
            ledger,
            link,
            kind,
            partial(_still, installation=installation, assignment=assignment, kind=kind),
            fields,
        )

    ledger.read(queue)


# ---- a worker's frames ----------------------------------------------------------------------------


# the reports an `evidence` frame may carry: how each body is read and what it holds
_REPORTS = {
    manifest.HISTORY_KIND: (manifest.decode_history, history_holds),
    manifest.PREDECESSOR_KIND: (manifest.decode_predecessor, predecessor_holds),
    manifest.ACK_REFUSAL_KIND: (manifest.decode_ack_refusal, ack_refusal_holds),
}


def _report(frame: frames.Frame) -> dict[str, Any] | None:
    """The body of the report an `evidence` frame carries, ``None`` when it carries none that reads."""
    if frame.type != "evidence" or frame["kind"] not in _REPORTS:
        return None
    decode, _ = _REPORTS[frame["kind"]]
    try:
        return decode(frame["body"])
    except codec.CodecError:
        return None


# the unnumbered worker frames, which only the link's own bookkeeping answers
_CONTROL = frozenset({"link_ack", "nack", "position_query", "heartbeat"})


def handles(frame: frames.Frame) -> bool:
    """Whether a worker's frame is one this controller acts on; any other ends its link."""
    handled = ("accepted", "live", "events", "finished", "result")
    return frame.type in handled or frame.type in _CONTROL or _report(frame) is not None


def highest_epoch(view: View, run: str) -> int:
    """The latest epoch the catalogue issued for `run`, 0 when it issued none."""
    [highest] = view.one("SELECT MAX(epoch) FROM assignments WHERE run_id = ?", (run,))
    return highest or 0


def _never_issued(view: View, frame: frames.Frame) -> dict[str, Any] | None:
    """What a frame of any type names that this catalogue never issued: an assignment it lacks, or an
    epoch past the latest of the assignment's run or of the run the frame names. None when the
    catalogue knows it all, or the frame names no epoch."""
    named = _report(frame) or frame.fields.get("tuple", frame.fields)
    if "epoch" not in named:
        return None
    run = named["run"] if "run" in named else frame["run"]  # a tuple's run is the frame's
    epoch, assignment = named["epoch"], named.get("assignment")
    evidence = {"frame": frame.type, "run": run, "epoch": epoch, "assignment": assignment}
    highest = highest_epoch(view, run)
    if assignment is None:  # a position query: the run and the epoch are all it names
        return evidence if epoch > highest else None
    assigned = assignment_row(view, assignment)
    if assigned is None or epoch > highest_epoch(view, assigned["run"]):
        return evidence
    # a run with no assignment beside a known one is that assignment's contradiction, not an epoch's
    return evidence if 0 < highest < epoch else None


def _finished_holds(view: View, node: str, installation: str, frame: frames.Frame) -> list[HoldCause]:
    """What a `finished` frame holds: its tuple's assignment's run, whosever the frame is."""
    tup = frame["tuple"]
    assigned = assignment_row(view, tup["assignment"])
    if assigned is None:
        return []
    run, epoch = assigned["run"], assigned["epoch"]
    evidence = {"node": node, "assignment": tup["assignment"], "frame": frame.type}
    found = []
    if assigned["installation"] != installation and seam.enabled("owned_by_reporter"):
        found.append(HoldCause(run, "conflicting_copy", evidence, installation))
    causes = completion.tuple_causes(
        view,
        tup,
        assignment=tup["assignment"],
        run=run,
        epoch=epoch,
        committed=events.committed_position(view, run, epoch),
    )
    if frame["run"] != run and seam.enabled("tuple_validated"):
        causes.insert(0, (frames.COMPLETION_UNPROVEN, "run"))
    # beside any other cause, and of a duplicate too: contradictions are judged first
    if not compat.tuple_agrees(tup, frame["launcher"]) and seam.enabled("frame_agrees_with_launcher"):
        causes.append((frames.COMPLETION_UNPROVEN, "launcher"))
    return found + [HoldCause(run, cause, {**evidence, "check": check}, installation) for cause, check in causes]


def _finished_writes(view: View, frame: frames.Frame) -> list[Write]:
    """The completion, and the verdict if due, of a `finished` frame that found no cause."""
    tup = frame["tuple"]
    assigned = assignment_row(view, tup["assignment"])
    if assigned is None:
        return []
    run, epoch = assigned["run"], assigned["epoch"]
    return completion.commit_writes(
        view,
        tup,
        assignment=tup["assignment"],
        run=run,
        epoch=epoch,
        position=events.committed_position(view, run, epoch),
    )


def _result_binding(view: View, frame: frames.Frame) -> dict[str, Any] | None:
    """The binding of the id a `result` frame answers, with its answer record; ``None`` when the id is
    unbound."""
    row = view.one(
        "SELECT run_id, epoch, assignment_id, answer FROM command_bindings WHERE command_id = ?",
        (frame["command"],),
    )
    return None if row is None else dict(zip((*equality.TARGET_FIELDS, "answer"), row, strict=True))


def _answers_binding(view: View, frame: frames.Frame) -> bool:
    """Whether a `result` frame names a binding the catalogue has, as it has it."""
    bound = _result_binding(view, frame)
    return bound is not None and equality.same_target(bound, frame.fields)


def _result_conflicts(view: View, frame: frames.Frame) -> bool:
    """Whether a `result` frame's answer is unequal to the one committed for its binding."""
    bound = _result_binding(view, frame)
    return bound is not None and bound["answer"] not in (None, equality.answer_record(frame.fields))


def _result_writes(view: View, frame: frames.Frame) -> list[Write]:
    """The answer of a `result` frame whose binding has none."""
    bound = _result_binding(view, frame)
    if bound is None or bound["answer"] is not None:
        return []
    return audit.answer_writes(frame["command"], equality.answer_record(frame.fields), unanswered=bound)


def receive_frame(
    controller: Controller, ledger: Ledger, node: str, installation: str, message: str
) -> classification.Classified:
    """Classify one frame of the link of `installation`, named `node`. Every type is judged for stop evidence; ``accepted``,
    ``events``, ``finished`` and ``result`` write when ordinary, ``live`` writing nothing, and a report
    in an ``evidence`` frame holds."""

    def current(view: View, link: int, attempt: int) -> bool:
        found = controller.links.get(installation)
        return found is not None and (found.link, found.attempt) == (link, attempt)

    def stops(view: View, frame: frames.Frame) -> list[StopCause]:
        reporter = {"node": node, "installation": installation}
        found = []
        named = _never_issued(view, frame)
        if named is not None:
            found.append(StopCause("unknown_assignment", {**reporter, **named}))
        if frame.type == "result" and not _answers_binding(view, frame):
            binding = {name: frame[name] for name in ("command", *equality.TARGET_FIELDS)}
            found.append(StopCause("unknown_binding", {**reporter, "frame": frame.type, **binding}))
        return found

    def holds(view: View, frame: frames.Frame) -> list[HoldCause]:
        report = _report(frame)
        if report is not None:
            _, held_by = _REPORTS[frame["kind"]]
            return held_by(view, node, installation, report)
        if frame.type == "finished":
            return _finished_holds(view, node, installation, frame)
        if frame.type not in ("accepted", "live", "events", "result"):
            return []
        assigned = assignment_row(view, frame["assignment"])
        if assigned is None:
            return []
        evidence = {"node": node, "assignment": frame["assignment"], "frame": frame.type}
        found = []
        if frame.type == "result" and _result_conflicts(view, frame):
            conflicting = {**evidence, "command": frame["command"]}
            found.append(HoldCause(assigned["run"], "command_conflict", conflicting, installation))
        if assigned["installation"] != installation and seam.enabled("owned_by_reporter"):
            return [HoldCause(assigned["run"], "conflicting_copy", evidence, installation), *found]
        if (assigned["run"], assigned["epoch"]) != (frame["run"], frame["epoch"]):
            return [HoldCause(assigned["run"], "execution_mismatch", evidence, installation), *found]
        conflict = events.contradiction(view, frame) if frame.type == "events" else None
        if conflict is not None:
            found.append(HoldCause(assigned["run"], "history_conflict", {**evidence, **conflict}, installation))
        return found

    def duplicate(view: View, frame: frames.Frame) -> bool:
        if frame.type == "events":
            return events.repeats(view, frame)
        if frame.type == "finished":
            first = completion.committed_tuple(view, frame["tuple"]["assignment"])
            return first is not None and equality.same_tuple(first, frame["tuple"])
        if frame.type == "result":
            bound = _result_binding(view, frame)
            return bound is not None and bound["answer"] == equality.answer_record(frame.fields)
        assigned = None if frame.type != "accepted" else assignment_row(view, frame["assignment"])
        return assigned is not None and assigned["delivery"] == "accepted"

    def ordinary(view: View, frame: frames.Frame) -> Decision:
        if frame.type == "events":
            return Decision(events.commit_writes(view, frame))
        if frame.type == "finished":
            return Decision(_finished_writes(view, frame))
        if frame.type == "result":
            return Decision(_result_writes(view, frame))
        if frame.type != "accepted":
            return Decision()
        assigned = assignment_row(view, frame["assignment"])
        said = None
        if assigned is not None and assigned["delivery"] == "sent":
            said = facts.accept(assigned["assignment"], assigned["run"], assigned["epoch"])
        return Decision([
            Write(
                "UPDATE assignments SET delivery = 'accepted' WHERE assignment_id = ? AND delivery = 'sent'",
                (frame["assignment"],),
                fact=said,
            )
        ])

    classified, _ = classification.receive(
        ledger,
        message,
        is_current=current,
        judges=classification.Judges(stops, holds, duplicate),
        ordinary=ordinary,
        record=lambda decided: None,
    )
    return classified
