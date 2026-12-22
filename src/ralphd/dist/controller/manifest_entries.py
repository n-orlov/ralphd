"""Steps 6-11 of the manifest transition (PRD P.7): the entries against the catalogue.

`judge_entries` takes a manifest that passed steps 1-5 and finds every hold its entries call for:

6. **ownership** [``owned_by_reporter``]: an assignment, a command's binding, a watermark or a lock
   holder that is another installation's (or a holder of another run) holds the run
   `conflicting_copy`, and so does an entry stamped with another catalogue's id. Then each assignment
   entry, whoever's it is, goes through P.8's table (``ralphd.dist.controller.compat``), by run and
   assignment.
7. **lock-only entries and logged lock observations**, logged reports of unavailable history
   (`history_holds`) and of a refused resume (`predecessor_holds`), and what the command entries say of
   themselves: an orphan of a known binding, an unreadable entry.
8. **missing records**: an accepted, unsettled assignment of the reporting installation
   [``missing_check_own_only``] with no entry.
9. **every entry's own causes**, whatever an earlier step found [``every_entry_cause``]: the tuple
   (P.9), by itself, against the launcher read beside it and against the catalogue, and a result
   unequal to the committed one.

Steps 10 and 11 then write the holds and apply the ordinary entries, those of runs without a hold:
deliveries accepted, buffered seqs, completion tuples (and the verdicts they make due,
``ralphd.dist.controller.completion``) and command results. Every cause of every run is found before
any of them applies [``causes_before_apply``].

Everything here only reads the transition's view; the writes are the caller's to commit.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ralphd.dist.controller import compat, completion
from ralphd.dist.controller.events import committed_position
from ralphd.dist.controller.ledger import View, Write
from ralphd.dist.controller.stop_holds import HoldCause, held_causes, hold_writes
from ralphd.dist.protocol import codec, equality, frames, seam
from ralphd.dist.protocol.manifest import (
    ACK_REFUSAL_KIND,
    COMPLETE_STATES,
    HISTORY_KIND,
    OBSERVATION_KIND,
    PREDECESSOR_KIND,
    entry_commands,
)


@dataclass(frozen=True)
class _Known:
    """A committed assignment."""

    assignment: str
    run: str
    epoch: int
    installation: str
    delivery: str


_COLUMNS = "assignment_id, run_id, epoch, installation, delivery"


def _assignment(view: View, assignment: str) -> _Known | None:
    row = view.one(f"SELECT {_COLUMNS} FROM assignments WHERE assignment_id = ?", (assignment,))
    return None if row is None else _Known(*row)


def _current(view: View, run: str) -> _Known | None:
    """The run's assignment of the highest epoch."""
    row = view.one(f"SELECT {_COLUMNS} FROM assignments WHERE run_id = ? ORDER BY epoch DESC LIMIT 1", (run,))
    return None if row is None else _Known(*row)


def _has_verdict(view: View, assignment: str) -> bool:
    return view.one("SELECT 1 FROM verdicts WHERE assignment_id = ?", (assignment,)) is not None


def _has_pending(view: View, assignment: str) -> bool:
    return view.one("SELECT 1 FROM completion_pending WHERE assignment_id = ?", (assignment,)) is not None


def _report_holds(
    view: View, node: str, installation: str, body: Mapping[str, Any], cause: str
) -> list[HoldCause]:
    """What a report about one assignment holds: its run `cause`, unless the report does not fit the
    assignment. One naming an assignment the catalogue lacks is stop evidence, judged apart."""
    known = _assignment(view, body["assignment"])
    if known is None:
        return []
    if known.installation != installation and seam.enabled("owned_by_reporter"):
        cause = "conflicting_copy"
    elif (known.run, known.epoch) != (body["run"], body["epoch"]):
        cause = "execution_mismatch"
    evidence = {"node": node, "assignment": body["assignment"], "case": body["case"]}
    return [HoldCause(known.run, cause, evidence, installation)]


def history_holds(view: View, node: str, installation: str, body: Mapping[str, Any]) -> list[HoldCause]:
    """What a report of unavailable history (P.10), decoded, holds: its assignment's run
    `history_unavailable`."""
    return _report_holds(view, node, installation, body, "history_unavailable")


def predecessor_holds(view: View, node: str, installation: str, body: Mapping[str, Any]) -> list[HoldCause]:
    """What a worker's refusal of a resumed assignment (P.4), decoded, holds: its run
    `stale_epoch_live`."""
    return _report_holds(view, node, installation, body, "stale_epoch_live")


def ack_refusal_holds(view: View, node: str, installation: str, body: Mapping[str, Any]) -> list[HoldCause]:
    """What a worker's refusal of a position (P.10), decoded, holds: the run `history_conflict`,
    unless the run's assignment of that epoch is another installation's. An epoch the catalogue
    never issued is stop evidence, judged apart."""
    row = view.one(
        "SELECT installation FROM assignments WHERE run_id = ? AND epoch = ?", (body["run"], body["epoch"])
    )
    if row is None:
        return []
    cause = "history_conflict"
    if row[0] != installation and seam.enabled("owned_by_reporter"):
        cause = "conflicting_copy"
    evidence = {"node": node, "epoch": body["epoch"], "position": body["position"], "case": body["case"]}
    return [HoldCause(body["run"], cause, evidence, installation)]


def _settling_tuple(record: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The tuple an ordinary entry settles with: its record's."""
    state = record["launcher"]["state"]
    if (
        record["state"] == "live"
        and state in frames.NEVER_STARTED_OUTCOME
        and not seam.enabled("live_vs_never_started")
    ):
        # disabled, the launcher's never-started disposition ends a running record too
        outcome = frames.NEVER_STARTED_OUTCOME[state]
        return {"assignment": record["assignment"], "epoch": record["epoch"], "outcome": outcome,
                "evidence": state, "final": 0}
    return record["completion"]


class _Entries:
    def __init__(self, view: View, manifest: Mapping[str, Any], conflicts: list[HoldCause]) -> None:
        self.view = view
        self.manifest = manifest
        self.installation = manifest["identity"]
        self.found = list(conflicts)
        self.applied: list[Write] = []
        entries = manifest["entries"]
        # by run, then by assignment; the canonical bytes settle what is left, whatever the order sent
        self.records = sorted(
            (e for e in entries if e["entry"] == "assignment"),
            key=lambda e: (e["run"], e["assignment"], codec.canonical_dumps(e)),
        )
        self.locks = [e for e in entries if e["entry"] == "lock"]
        self.orphans = [e for e in entries if e["entry"] == "orphan_command"]

    def hold(self, run: str, cause: str, **evidence: Any) -> None:
        self.found.append(HoldCause(run, cause, {"node": self.manifest["name"], **evidence}, self.installation))

    def is_held(self, run: str) -> bool:
        return any(one.run == run for one in self.found) or bool(held_causes(self.view, run))

    def ours(self, record: Mapping[str, Any]) -> _Known | None:
        """The catalogue's assignment of a record stamped with this catalogue's id."""
        if record["catalogue"] != self.view.catalogue_id:
            return None
        return _assignment(self.view, record["assignment"])

    def named(self, record: Mapping[str, Any]) -> _Known | None:
        """The catalogue's assignment a record names by its id, run and epoch, whatever its stamp: what
        the catalogue knows of an entry held for its stamp is still compared with it."""
        known = _assignment(self.view, record["assignment"])
        if known is None or (known.run, known.epoch) != (record["run"], record["epoch"]):
            return None
        return known

    def not_the_reporters(self, run: str, holder: Mapping[str, Any] | None) -> bool:
        """Whether a lock holder of `run` is an assignment of another installation or another run. A
        holder the catalogue lacks proves nothing here."""
        known = None if holder is None else _assignment(self.view, holder["assignment"])
        return known is not None and (known.installation != self.installation or known.run != run)

    # step 6

    def judge_records(self) -> None:
        for record in self.records:
            run, known = record["run"], self.ours(record)
            foreign = (
                record["catalogue"] != self.view.catalogue_id
                or (known is not None and known.installation != self.installation)
                or self.not_the_reporters(run, record["lock"]["holder"])
            )
            if foreign and seam.enabled("owned_by_reporter"):
                self.hold(run, "conflicting_copy", assignment=record["assignment"], catalogue=record["catalogue"])
            judged = compat.judge(record, self.standing(record))
            if judged.cause is not None:
                self.hold(run, judged.cause, assignment=record["assignment"], row=judged.row)
            # disabled, each entry applies as soon as nothing found so far holds its run
            if known is not None and not seam.enabled("causes_before_apply") and not self.is_held(run):
                self.apply(record, known)

    def standing(self, record: Mapping[str, Any]) -> compat.Standing:
        view, known = self.view, self.named(record)
        current = _current(view, record["run"])
        later = (current is not None and current.epoch > record["epoch"]) or any(
            other["run"] == record["run"] and other["epoch"] > record["epoch"] for other in self.records
        )
        if known is None:  # the catalogue holds nothing of this assignment
            return compat.Standing(later, verdict=False, completion_pending=False, completion=None, history=False)
        return compat.Standing(
            later_epoch=later,
            verdict=_has_verdict(view, known.assignment),
            completion_pending=_has_pending(view, known.assignment),
            completion=completion.committed_tuple(view, known.assignment),
            history=committed_position(view, known.run, known.epoch) > 0,
        )

    def judge_owners(self) -> None:
        """Whose the watermarks and the command bindings are."""
        for mark in self.manifest["watermarks"]:
            row = self.view.one(
                "SELECT installation FROM assignments WHERE run_id = ? AND epoch = ?", (mark["run"], mark["epoch"])
            )
            if row is not None and row[0] != self.installation and seam.enabled("owned_by_reporter"):
                self.hold(mark["run"], "conflicting_copy", epoch=mark["epoch"], position=mark["position"])
        for entry in self.manifest["entries"]:
            for command in entry_commands(entry):
                if command["binding"] is None:
                    continue
                known = _assignment(self.view, command["binding"]["assignment"])
                if known is not None and known.installation != self.installation and seam.enabled("owned_by_reporter"):
                    self.hold(known.run, "conflicting_copy", command=command["command"])

    # step 7

    def judge_holder(self, run: str, lock: Mapping[str, Any]) -> None:
        """One held lock with no record beside it in the report: a lock-only entry or an observation."""
        current = _current(self.view, run)
        if current is None:
            self.hold(run, "unknown_run", lock=lock)
            return
        foreign = current.installation != self.installation or self.not_the_reporters(run, lock["holder"])
        if foreign and seam.enabled("owned_by_reporter"):
            self.hold(run, "conflicting_copy", lock=lock)
            return
        if lock["reading"] == "other_root" and seam.enabled("other_root_is_copy"):
            self.hold(run, "conflicting_copy", lock=lock)
            return
        states = [record["state"] for record in self.records if record["run"] == run]
        if states:
            # disabled, a completed record explains its run's lock
            unfinished = any(state not in COMPLETE_STATES for state in states)
            if unfinished or seam.enabled("observation_beside_any_record"):
                self.hold(run, "execution_mismatch", lock=lock)
            return
        cause = "unexplained_lock" if current.delivery == "sent" else "holder_record_missing"
        self.hold(run, cause, lock=lock)

    def judge_locks(self) -> None:
        for entry in self.locks:
            self.judge_holder(entry["run"], entry["lock"])
        for logged in self.manifest["evidence"]:
            if logged["kind"] == OBSERVATION_KIND:
                self.judge_holder(logged["body"]["run"], logged["body"]["lock"])

    def judge_reports(self) -> None:
        judges = {
            HISTORY_KIND: history_holds,
            PREDECESSOR_KIND: predecessor_holds,
            ACK_REFUSAL_KIND: ack_refusal_holds,
        }
        for logged in self.manifest["evidence"]:
            if logged["kind"] in judges:
                judge = judges[logged["kind"]]
                self.found += judge(self.view, self.manifest["name"], self.installation, logged["body"])

    def judge_commands(self) -> None:
        for entry in self.manifest["entries"]:
            for command in entry_commands(entry):
                if command["state"] == "unreadable":
                    self.hold(entry["run"], "command_unproven", command=command["command"])
        recorded = {record["assignment"] for record in self.records}
        for orphan in self.orphans:
            if orphan["command"]["binding"] is None or orphan["assignment"] in recorded:
                continue  # unreadable, or step 5's contradiction
            known = _assignment(self.view, orphan["assignment"])
            if known is None:
                continue
            if known.installation != self.installation:
                if seam.enabled("owned_by_reporter"):
                    self.hold(known.run, "conflicting_copy", command=orphan["command"]["command"])
                continue
            # disabled, only an unsettled assignment's record is missed
            if not _has_verdict(self.view, known.assignment) or seam.enabled("settled_orphan_record_missing"):
                self.hold(known.run, "holder_record_missing", command=orphan["command"]["command"])

    # step 8

    def judge_missing(self) -> None:
        recorded = {r["assignment"] for r in self.records if r["catalogue"] == self.view.catalogue_id}
        own = seam.enabled("missing_check_own_only")
        for row in self.view.rows(
            f"SELECT {_COLUMNS} FROM assignments WHERE delivery = 'accepted' AND assignment_id NOT IN"
            " (SELECT assignment_id FROM verdicts) ORDER BY run_id, epoch"
        ):
            known = _Known(*row)
            if known.assignment in recorded or (own and known.installation != self.installation):
                continue
            pending = _has_pending(self.view, known.assignment)
            if seam.enabled("missing_record_after_tuple" if pending else "missing_record_holds"):
                self.hold(known.run, "holder_record_missing", assignment=known.assignment)

    # step 9

    def judge_own_causes(self) -> None:
        earlier = {one.run for one in self.found}

        def judged(run: str) -> bool:
            return run not in earlier or seam.enabled("every_entry_cause")

        for record in self.records:
            if record["completion"] is not None and judged(record["run"]):
                self.judge_tuple(record)
        for entry in self.manifest["entries"]:
            for command in entry_commands(entry):
                self.judge_result(command, judged)

    def judge_tuple(self, record: Mapping[str, Any]) -> None:
        tup, run, epoch = record["completion"], record["run"], record["epoch"]
        # the events of an assignment the catalogue lacks are none of its own
        committed = 0 if self.named(record) is None else committed_position(self.view, run, epoch)
        buffered = max(
            (
                other["buffered"]["last"]
                for other in self.records
                if (other["run"], other["epoch"]) == (run, epoch) and other["buffered"] is not None
            ),
            default=0,
        )
        causes = completion.tuple_causes(
            self.view, tup, assignment=record["assignment"], run=run, epoch=epoch,
            committed=committed, buffered=buffered,
        )
        for cause, check in causes:
            self.hold(run, cause, assignment=record["assignment"], check=check)
        if not compat.tuple_agrees(tup, record["launcher"]) and seam.enabled("entry_agrees_with_launcher"):
            self.hold(run, frames.COMPLETION_UNPROVEN, assignment=record["assignment"], check="launcher")

    def judge_result(self, command: Mapping[str, Any], judged: Any) -> None:
        if command["reply"] is None:
            return
        row = self.view.one("SELECT run_id, answer FROM command_bindings WHERE command_id = ?", (command["command"],))
        if row is None or row[1] is None or not judged(row[0]):
            return
        if row[1] != equality.answer_record(command["reply"]):
            self.hold(row[0], "command_conflict", command=command["command"])

    # step 11

    def apply(self, record: Mapping[str, Any], known: _Known) -> None:
        if known.delivery == "sent":
            self.applied.append(
                Write("UPDATE assignments SET delivery = 'accepted' WHERE assignment_id = ?", (known.assignment,))
            )
        if record["buffered"] is not None:
            last = record["buffered"]["last"]
            self.applied += completion.advertise_writes(self.view, known.run, known.epoch, last)
        tup = _settling_tuple(record)
        if tup is not None:
            self.applied += completion.commit_writes(
                self.view,
                tup,
                assignment=known.assignment,
                run=known.run,
                epoch=known.epoch,
                position=committed_position(self.view, known.run, known.epoch),
            )
        for command in record["commands"]:
            if command["reply"] is None:
                continue
            row = self.view.one("SELECT run_id FROM command_bindings WHERE command_id = ?", (command["command"],))
            if row is not None and row[0] == known.run:
                self.applied.append(
                    Write(
                        "UPDATE command_bindings SET answer = ? WHERE command_id = ? AND answer IS NULL",
                        (equality.answer_record(command["reply"]), command["command"]),
                    )
                )


def judge_entries(view: View, manifest: Mapping[str, Any], conflicts: list[HoldCause]) -> list[Write]:
    """Steps 6-11: the writes of every hold, `conflicts` (step 5) among them, and then of the ordinary
    entries of the runs left without one."""
    entries = _Entries(view, manifest, conflicts)
    entries.judge_records()
    entries.judge_owners()
    entries.judge_locks()
    entries.judge_reports()
    entries.judge_commands()
    entries.judge_missing()
    entries.judge_own_causes()
    judged = [entry["run"] for entry in manifest["entries"]]
    writes, held = hold_writes(view, entries.found, judged)  # 10
    if seam.enabled("causes_before_apply"):  # 11
        for record in entries.records:
            known = entries.ours(record)
            if known is not None and known.run not in held:
                entries.apply(record, known)
    return writes + entries.applied


def welcome_positions(view: View, manifest: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The committed positions a welcome carries: those of the reporting installation's assignments
    its manifest listed [``welcome_names_own_only``]."""
    if seam.enabled("welcome_names_own_only"):
        named = {
            record["assignment"]
            for record in manifest["entries"]
            if record["entry"] == "assignment" and record["catalogue"] == view.catalogue_id
        }
        rows = view.rows(
            "SELECT assignment_id, run_id, epoch FROM assignments WHERE installation = ? ORDER BY run_id, epoch",
            (manifest["identity"],),
        )
        listed = [(run, epoch) for assignment, run, epoch in rows if assignment in named]
    else:
        listed = view.rows("SELECT run_id, epoch FROM assignments ORDER BY run_id, epoch")
    return [{"run": run, "epoch": epoch, "position": committed_position(view, run, epoch)} for run, epoch in listed]
