"""The oracle J5, exact causes (PRD F): what each delivery requires and permits of the committed set.

The prediction is the PRD's rules (P.7 to P.10) written again, apart from the controller's code: it
reads the delivered frame, as the tap recorded it, and the catalogue as it stood before. `Causes`
looks after every transition: what each `delivery` record to the controller requires must be in the
committed set, what was committed before must be kept, and nothing else may be added. A numbered
frame is judged when its link reaches its number. What a stop delivers with holds is the stop alone
(a manifest), and a frame under a standing stop records both.

A delivery nothing is read of requires and permits nothing: a message that is not text or that the
codec or its schema refuses (whatever stop or hold its fields would prove), a frame of a link that is
not its node's now, a number its link has applied, and a `hello` P.7 step 1 refuses or drops. The
schemas are the protocol's own (`frames.decode_frame`, `manifest.decode_manifest`).

A delivery the controller died in, its death noted before any other look, may have committed nothing: it
is written as it is handed over. How far it came, commit by commit, each whole or not at all, is read
from the number of transactions committed when it was handed over and when the death was written, never
from the causes that are judged (`_reached`).

Permitted and not required: `launch_ambiguous` and `execution_mismatch` of a run an admitted manifest
lists, its node's launcher or the listed engine having died (P.15; no other frame carries a reading
that could show either), and `holder_record_missing` of a running assignment a manifest lacks, which is
due at the drain's end (`Causes.drain_end`). So is the hold of a position a worker was given above what
its engine produced, whether or not the worker ever reports its refusal; a worker that died before
logging the refusal lost it, and owes nothing.

Also judged, from the tap: no `cancelled` or `refused` written while the run lock has another holder;
no resumed grant while another than its own engine holds the run lock; no link accepted whose
attempt is not above every earlier accepted or failed one.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, NamedTuple

from ralphd.dist.protocol import codec, frames, manifest
from ralphd.testing.distfake.observer import Catalogue, Durable, Named

Records = Sequence[Mapping[str, Any]]
# a cause of a run, or of the stop when the run is None
Cause = tuple[str | None, str]

CONTROLLER = "controller"
AMBIGUITY = ("launch_ambiguous", "execution_mismatch")
STOP_KINDS = ("gen_ahead", "unknown_assignment", "watermark_ahead", "unknown_binding", "catalogue_mismatch")
NEVER_STARTED = {"cancelled": "aborted", "refused": "failed"}  # launcher state -> the outcome it gives
EXITED = ("child", "record")
OUTCOMES = ("succeeded", "failed", "aborted")
REPORTS: Mapping[str, Callable[[Any], Any]] = {  # what an `evidence` frame can report -> its body's schema
    "history_unavailable": manifest.decode_history,
    "stale_epoch_live": manifest.decode_predecessor,
    "ack_refusal": manifest.decode_ack_refusal,
}


@dataclass(frozen=True)
class Prediction:
    must: frozenset[Cause] = frozenset()
    also: frozenset[Cause] = frozenset()
    due: frozenset[Cause] = frozenset()  # required by the drain's end


def _canonical(value: Any) -> bytes:
    return codec.canonical_dumps(value)


def _same(one: Any, other: Any) -> bool:
    return _canonical(one) == _canonical(other)


def _reads(frame: Mapping[str, Any], sender: str = frames.WORKER) -> bool:
    """Whether the codec and the schema take a frame of `sender`, a `hello` with its manifest."""
    try:
        read = frames.decode_frame(_canonical(frame), sender=sender)
        if read.type == "hello":
            manifest.decode_manifest(read.fields)
    except (codec.CodecError, frames.FrameRefusal):
        return False
    return True


def _typed(value: Any, kind: type) -> Any:
    if type(value) is not kind or (kind is int and not 0 <= value < codec.INT_LIMIT):
        raise TypeError(value)
    return value


def _reports(frame: Mapping[str, Any]) -> bool:
    """Whether an `evidence` frame carries a report that reads: any other ends its link, unjudged."""
    try:
        REPORTS[frame["kind"]](frame["body"])
    except (KeyError, codec.CodecError):
        return False
    return True


# ---- what the catalogue says ------------------------------------------------------------------------


def _highest(catalogue: Catalogue, run: str) -> int:
    return max((row["epoch"] for row in catalogue.assignments.values() if row["run"] == run), default=0)


def _current(catalogue: Catalogue, run: str) -> tuple[str, Mapping[str, Any]] | None:
    rows = [(row["epoch"], one) for one, row in catalogue.assignments.items() if row["run"] == run]
    if not rows:
        return None
    one = max(rows)[1]
    return one, catalogue.assignments[one]


def _verdict_of(catalogue: Catalogue, assignment: str) -> Mapping[str, Any] | None:
    return next((one for one in catalogue.verdicts.values() if one["assignment"] == assignment), None)


def _committed_tuple(catalogue: Catalogue, assignment: str) -> Mapping[str, Any] | None:
    if assignment in catalogue.pending:
        return catalogue.pending[assignment]
    verdict = _verdict_of(catalogue, assignment)
    return None if verdict is None else verdict.get("tuple")


def _committed_final(catalogue: Catalogue, run: str, epoch: int) -> int | None:
    verdict = catalogue.verdicts.get((run, epoch))
    if verdict is not None:
        return verdict["final"]
    for assignment, tup in catalogue.pending.items():
        row = catalogue.assignments.get(assignment)
        if row is not None and (row["run"], row["epoch"]) == (run, epoch):
            return tup["final"]
    return None


def _position(catalogue: Catalogue, run: str, epoch: int) -> int:
    return catalogue.cursors.get((run, epoch), 0)


def _bound_as(catalogue: Catalogue, command: str, binding: Mapping[str, Any]) -> bool:
    bound = catalogue.bindings.get(command)
    return bound is not None and all(
        _same(bound[name], binding[name])
        for name in ("run", "epoch", "assignment", "kind", "arguments", "principal")
    )


def _answer(reply: Mapping[str, Any]) -> str:
    return _canonical({"answer": reply["answer"], "result": reply["result"]}).decode()


# ---- a tuple ----------------------------------------------------------------------------------------


def _form_holds(tup: Mapping[str, Any]) -> bool:
    evidence, outcome = tup.get("evidence"), tup.get("outcome")
    if not isinstance(evidence, str) or not isinstance(outcome, str):
        return False
    if evidence in EXITED:
        return outcome in OUTCOMES
    return outcome == NEVER_STARTED.get(evidence) and tup.get("final") == 0


def _agrees(tup: Mapping[str, Any], launcher: Mapping[str, Any]) -> bool:
    """Whether a tuple says what the launcher read beside it says (P.9)."""
    state = launcher.get("state")
    if state in NEVER_STARTED:
        return (tup["evidence"], tup["outcome"], tup["final"]) == (state, NEVER_STARTED[state], 0)
    if state != "exited" or tup["evidence"] not in EXITED:
        return False
    if (tup["evidence"], tup["outcome"]) != (launcher.get("evidence"), launcher.get("outcome")):
        return False
    mark = launcher.get("mark")
    return mark is None or (
        isinstance(mark, Mapping) and type(mark.get("count")) is int and mark["count"] == tup["final"]
    )


def _tuple_causes(
    catalogue: Catalogue, tup: Mapping[str, Any], assignment: str, run: str, epoch: int, committed: int,
    buffered: int = 0,
) -> set[str]:
    found = set()
    wrong_ids = (tup.get("assignment"), tup.get("epoch")) != (assignment, epoch)
    if wrong_ids or not _form_holds(tup) or (tup.get("evidence") in NEVER_STARTED and committed > 0):
        found.add("completion_unproven")
    final = tup["final"]
    if final < committed or final < max(buffered, catalogue.advertised.get((run, epoch), 0)):
        found.add("completion_conflict")
    first = _committed_tuple(catalogue, assignment)
    if first is not None and not _same(tup, first):
        found.add("completion_conflict")
    return found


# ---- reports ----------------------------------------------------------------------------------------


def _report(catalogue: Catalogue, installation: str, kind: str, body: Any) -> set[Cause]:
    """What one logged or delivered report holds (P.4, P.10)."""
    if not isinstance(body, Mapping):
        return set()
    if kind == "ack_refusal":
        rows = [
            row for row in catalogue.assignments.values() if (row["run"], row["epoch"]) == (body.get("run"), body.get("epoch"))
        ]
        if not rows:
            return set()
        return {(body["run"], "history_conflict" if rows[0]["installation"] == installation else "conflicting_copy")}
    causes = {"history_unavailable": "history_unavailable", "stale_epoch_live": "stale_epoch_live"}
    known = catalogue.assignments.get(body.get("assignment"))
    if kind not in causes or known is None:
        return set()
    if known["installation"] != installation:
        return {(known["run"], "conflicting_copy")}
    if (known["run"], known["epoch"]) != (body.get("run"), body.get("epoch")):
        return {(known["run"], "execution_mismatch")}
    return {(known["run"], causes[kind])}


def _report_stops(catalogue: Catalogue, kind: str, body: Any) -> set[Cause]:
    """The stop evidence a report names: an assignment or an epoch never issued."""
    if not isinstance(body, Mapping):
        return set()
    if kind == "ack_refusal":
        return {(None, "unknown_assignment")} if body["epoch"] > _highest(catalogue, body["run"]) else set()
    if kind not in ("history_unavailable", "stale_epoch_live"):
        return set()
    known = catalogue.assignments.get(body["assignment"])
    if (
        known is None
        or body["epoch"] > _highest(catalogue, known["run"])
        or 0 < _highest(catalogue, body["run"]) < body["epoch"]
    ):
        return {(None, "unknown_assignment")}
    return set()


# ---- a hello (P.7) ----------------------------------------------------------------------------------


def _notice(hello: Mapping[str, Any]) -> bool:
    """Whether it is the notice sent in place of a `hello` over the limit, which has its header alone."""
    return hello["scan"] == frames.MANIFEST_TOO_LARGE


def hello_verified(hello: Mapping[str, Any]) -> bool:
    if _notice(hello):
        return True  # no manifest, so no digest of one
    covered = {name: value for name, value in hello.items() if name not in ("type", "digest")}
    return hello["digest"] == hashlib.sha256(_canonical(covered)).hexdigest()


def hello_passes(catalogue: Catalogue, hello: Mapping[str, Any]) -> bool:
    """Whether the hello gets past P.7 step 1, superseding the node's live link."""
    installation = catalogue.nodes.get(hello["name"])
    if installation is None or hello["identity"] != installation:
        return False
    if hello["catalogue"] is None and hello.get("entries"):
        return False
    if hello["attempt"] <= catalogue.attempts.get(installation, 0):
        return False
    return not catalogue.stop


def _entry_commands(entry: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    if entry["entry"] == "assignment":
        return entry["commands"]
    return [entry["command"]] if entry["entry"] == "orphan_command" else []


def _header_stops(catalogue: Catalogue, hello: Mapping[str, Any]) -> set[Cause]:
    found: set[Cause] = set()
    ours = hello["catalogue"] == catalogue.catalogue_id
    if hello["catalogue"] is not None and not ours:
        found.add((None, "catalogue_mismatch"))
    if hello["generation"] is not None and hello["generation"] > catalogue.generation:
        found.add((None, "gen_ahead"))
    for mark in hello.get("watermarks", ()):
        if mark["position"] > _position(catalogue, mark["run"], mark["epoch"]):
            found.add((None, "watermark_ahead"))
        elif ours and 0 < _highest(catalogue, mark["run"]) < mark["epoch"]:
            found.add((None, "unknown_assignment"))
    for logged in hello.get("evidence", ()):
        if logged["kind"] in STOP_KINDS:
            found.add((None, logged["kind"]))
        elif logged["kind"] == "binding_refusal":
            body = logged["body"]
            if not all(_bound_as(catalogue, body["command"], body[one]) for one in ("logged", "received")):
                found.add((None, "unknown_binding"))
    return found


def _issued_as(catalogue: Catalogue, entry: Mapping[str, Any], row: Mapping[str, Any]) -> bool:
    """Whether an entry names its assignment as the catalogue issued it."""
    mine = {**row, "assignment": entry["assignment"], "generation": catalogue.issued[entry["assignment"]]}
    names = ("assignment", "run", "job", "epoch", "node", "installation", "catalogue", "generation", "sha256")
    return all(_same(entry[name], mine[name]) for name in names)


def _entry_stops(catalogue: Catalogue, hello: Mapping[str, Any]) -> set[Cause]:
    found: set[Cause] = set()
    ours = hello["catalogue"] == catalogue.catalogue_id
    for entry in hello["entries"]:
        if entry["entry"] == "assignment" and entry["catalogue"] == catalogue.catalogue_id:
            row = catalogue.assignments.get(entry["assignment"])
            if row is None or not _issued_as(catalogue, entry, row) or (
                entry["completion"] is not None and entry["completion"]["epoch"] > _highest(catalogue, entry["run"])
            ):
                found.add((None, "unknown_assignment"))
        elif entry["entry"] == "orphan_command" and ours and entry["assignment"] not in catalogue.assignments:
            found.add((None, "unknown_assignment"))
        for command in _entry_commands(entry):
            if command["binding"] is not None and not _bound_as(catalogue, command["command"], command["binding"]):
                found.add((None, "unknown_binding"))
    if ours:
        for logged in hello["evidence"]:
            found |= _report_stops(catalogue, logged["kind"], logged["body"])
    return found


def _self_conflicts(hello: Mapping[str, Any]) -> set[Cause]:
    """P.7 step 5: what the manifest contradicts itself on."""
    records: dict[str, list[Mapping[str, Any]]] = {}
    orphans, locks, commands = [], [], {}
    for entry in hello["entries"]:
        if entry["entry"] == "assignment":
            records.setdefault(entry["assignment"], []).append(entry)
        elif entry["entry"] == "lock":
            locks.append(entry["run"])
        else:
            orphans.append(entry)
        for command in _entry_commands(entry):
            commands.setdefault(command["command"], []).append((_canonical(command), entry["run"]))
    found: set[Cause] = set()
    contradicted = {one for one, seen in commands.items() if len({content for content, _ in seen}) > 1}
    for one in contradicted:
        found |= {(run, "command_conflict") for _, run in commands[one]}
    for entries in records.values():
        if len(entries) == 1:
            continue
        tuples = {_canonical(e["completion"]) for e in entries if e["completion"] is not None}
        rest = {_canonical({k: v for k, v in e.items() if k not in ("completion", "commands")}) for e in entries}
        explained = len(tuples) > 1 or any(c["command"] in contradicted for e in entries for c in e["commands"])
        for run in {e["run"] for e in entries}:
            if len(tuples) > 1:
                found.add((run, "completion_conflict"))
            if len(rest) > 1 or not explained:
                found.add((run, "execution_mismatch"))
    for orphan in orphans:
        for entry in records.get(orphan["assignment"], ()):
            found |= {(entry["run"], "execution_mismatch"), (orphan["run"], "execution_mismatch")}
    found |= {(run, "execution_mismatch") for run in locks if locks.count(run) > 1}
    by_run: dict[str, list[Mapping[str, Any]]] = {}
    for entries in records.values():
        for entry in entries:
            by_run.setdefault(entry["run"], []).append(entry)
    for run, entries in by_run.items():
        highest = max(e["epoch"] for e in entries)
        unfinished = [e for e in entries if e["state"] in ("pending", "live")]
        if len({e["assignment"] for e in unfinished}) > 1 or any(e["epoch"] < highest for e in unfinished):
            found.add((run, "execution_mismatch"))
        reached: dict[int, int] = {}
        for mark in hello["watermarks"]:
            if mark["run"] == run:
                reached[mark["epoch"]] = max(mark["position"], reached.get(mark["epoch"], 0))
        for e in sorted((e for e in entries if e["buffered"] is not None), key=lambda e: (e["epoch"], e["buffered"]["first"])):
            at = reached.get(e["epoch"], 0)
            if e["buffered"]["first"] > at + 1:
                found.add((run, "execution_mismatch"))
            reached[e["epoch"]] = max(at, e["buffered"]["last"])
    return found


def _table_cause(
    catalogue: Catalogue, entry: Mapping[str, Any], records: Sequence[Mapping[str, Any]]
) -> str | None:
    """P.8's first matching row, as the hold it calls for."""
    record, tup, launcher = entry["state"], entry["completion"], entry["launcher"]
    run, epoch, assignment = entry["run"], entry["epoch"], entry["assignment"]
    state, reading = launcher["state"], entry["lock"]["reading"]
    row = catalogue.assignments.get(assignment)
    known = row if row is not None and (row["run"], row["epoch"]) == (run, epoch) else None
    later = _highest(catalogue, run) > epoch or any(o["run"] == run and o["epoch"] > epoch for o in records)
    running = record in ("pending", "live") or (state == "live" and reading == "own")
    if state in ("ambiguous", "unreadable"):
        return "launch_ambiguous"
    if running and later:
        return "stale_epoch_live"
    if running and known is not None and _verdict_of(catalogue, assignment) is not None:
        return "live_after_verdict"
    if record in ("pending", "live") and known is not None and assignment in catalogue.pending:
        return "completion_conflict"
    first = None if known is None else _committed_tuple(catalogue, assignment)
    if tup is not None and first is not None and not _same(tup, first):
        return "completion_conflict"
    holder = entry["lock"]["holder"]
    free = reading == "free" or (reading == "other" and holder["epoch"] > epoch)
    behind = (
        record == "pending" and known is not None and _position(catalogue, run, epoch) > 0
        and state in ("none", "starting", "cancelled", "refused")
    )
    if not behind:
        if record == "pending" and (
            (state in ("none", "starting") and (free or reading == "own"))
            or (state == "live" and reading == "own")
            or (state in ("exited", "cancelled", "refused") and free)
        ):
            return None
        if record == "live":
            if (state == "live" and reading == "own") or (state == "exited" and free):
                return None
            if state in NEVER_STARTED and free:
                return "execution_mismatch"
        if record == "finished" and state == "exited" and free:
            return None if _agrees(tup, launcher) else "completion_unproven"
        if record == "never_started" and state in NEVER_STARTED and free:
            return None if _agrees(tup, launcher) else "completion_unproven"
    return "execution_mismatch"


def _manifest_holds(catalogue: Catalogue, hello: Mapping[str, Any]) -> tuple[set[Cause], set[Cause]]:
    """P.7 steps 5 to 9: the holds the manifest calls for, and those due at the drain's end."""
    installation, ours = hello["identity"], catalogue.catalogue_id
    records = [e for e in hello["entries"] if e["entry"] == "assignment"]
    found = _self_conflicts(hello)

    def foreign_holder(run: str, holder: Mapping[str, Any] | None) -> bool:
        row = None if holder is None else catalogue.assignments.get(holder["assignment"])
        return row is not None and (row["installation"] != installation or row["run"] != run)

    for entry in records:  # steps 6 and 9, of each record
        run, assignment, epoch = entry["run"], entry["assignment"], entry["epoch"]
        row = catalogue.assignments.get(assignment)
        stamped = row if entry["catalogue"] == ours else None
        if (
            entry["catalogue"] != ours
            or (stamped is not None and stamped["installation"] != installation)
            or foreign_holder(run, entry["lock"]["holder"])
        ):
            found.add((run, "conflicting_copy"))
        cause = _table_cause(catalogue, entry, records)
        if cause is not None:
            found.add((run, cause))
        tup = entry["completion"]
        if tup is not None:
            named = row is not None and (row["run"], row["epoch"]) == (run, epoch)
            buffered = max(
                (o["buffered"]["last"] for o in records
                 if (o["run"], o["epoch"]) == (run, epoch) and o["buffered"] is not None),
                default=0,
            )
            committed = _position(catalogue, run, epoch) if named else 0
            found |= {(run, one) for one in _tuple_causes(catalogue, tup, assignment, run, epoch, committed, buffered)}
            if not _agrees(tup, entry["launcher"]):
                found.add((run, "completion_unproven"))

    for mark in hello["watermarks"]:
        for row in catalogue.assignments.values():
            if (row["run"], row["epoch"]) == (mark["run"], mark["epoch"]) and row["installation"] != installation:
                found.add((mark["run"], "conflicting_copy"))
    for entry in hello["entries"]:
        for command in _entry_commands(entry):
            if command["state"] == "unreadable":
                found.add((entry["run"], "command_unproven"))
            bound = None
            if command["binding"] is not None:
                bound = catalogue.assignments.get(command["binding"]["assignment"])
            if bound is not None and bound["installation"] != installation:
                found.add((bound["run"], "conflicting_copy"))
            known = catalogue.bindings.get(command["command"])
            if (
                command["reply"] is not None and known is not None and known["answer"] is not None
                and known["answer"] != _answer(command["reply"])
            ):
                found.add((known["run"], "command_conflict"))

    holders = [(e["run"], e["lock"]) for e in hello["entries"] if e["entry"] == "lock"]
    holders += [(x["body"]["run"], x["body"]["lock"]) for x in hello["evidence"] if x["kind"] == "lock_observation"]
    for run, lock in holders:  # step 7
        current = _current(catalogue, run)
        if current is None:
            found.add((run, "unknown_run"))
        elif (
            current[1]["installation"] != installation
            or foreign_holder(run, lock["holder"])
            or lock["reading"] == "other_root"
        ):
            found.add((run, "conflicting_copy"))
        elif any(e["run"] == run for e in records):
            found.add((run, "execution_mismatch"))
        elif catalogue.delivery.get(current[0]) == "sent":
            found.add((run, "unexplained_lock"))
        else:
            found.add((run, "holder_record_missing"))
    for logged in hello["evidence"]:
        if logged["kind"] != "lock_observation":
            found |= _report(catalogue, installation, logged["kind"], logged["body"])
    recorded = {e["assignment"] for e in records}
    for entry in hello["entries"]:
        if entry["entry"] != "orphan_command" or entry["command"]["binding"] is None:
            continue
        row = catalogue.assignments.get(entry["assignment"])
        if row is None or entry["assignment"] in recorded:
            continue
        cause = "holder_record_missing" if row["installation"] == installation else "conflicting_copy"
        found.add((row["run"], cause))

    due: set[Cause] = set()  # step 8
    listed = {e["assignment"] for e in records if e["catalogue"] == ours}
    for assignment, row in catalogue.assignments.items():
        if (
            row["installation"] != installation or assignment in listed
            or catalogue.delivery.get(assignment) != "accepted" or _verdict_of(catalogue, assignment) is not None
        ):
            continue
        cause = (row["run"], "holder_record_missing")
        if assignment in catalogue.pending:
            found.add(cause)
        else:
            due.add(cause)
    return found, due


def _crash_ambiguity(hello: Mapping[str, Any], died: Collection[str]) -> set[Cause]:
    """What a crash alone may have made an admitted manifest's entries show (P.15)."""
    launcher = f"launcher:{hello['name']}" in died
    return {
        (entry["run"], cause)
        for entry in hello["entries"]
        if launcher or f"engine:{entry.get('assignment')}" in died
        for cause in AMBIGUITY
    }


def predict_hello(catalogue: Catalogue, hello: Mapping[str, Any], died: Collection[str] = ()) -> Prediction:
    """What a delivered `hello`, decoded, requires and permits of the committed set. One the schema
    refuses is no hello at all. `died` is every launcher and engine actor that ever died."""
    if not _reads(hello) or not hello_passes(catalogue, hello) or not hello_verified(hello):
        return Prediction()
    stops = _header_stops(catalogue, hello)
    failed = hello["scan"] != "ok"  # a notice too, which has no entry to read
    if not failed:
        stops |= _entry_stops(catalogue, hello)
    if stops:
        return Prediction(must=frozenset(stops))  # the stop alone
    if failed:
        return Prediction()
    holds, due = _manifest_holds(catalogue, hello)
    due -= holds
    also = (due | _crash_ambiguity(hello, died)) - holds
    return Prediction(must=frozenset(holds), also=frozenset(also), due=frozenset(due))


# ---- a frame (P.3 to P.12) ----------------------------------------------------------------------------


def _frame_stops(catalogue: Catalogue, frame: Mapping[str, Any]) -> set[Cause]:
    found: set[Cause] = set()
    kind = frame["type"]
    body = frame["body"] if kind == "evidence" else None
    named = frame.get("tuple", frame) if body is None else body
    if "epoch" in named:
        run = named["run"] if "run" in named else frame["run"]
        epoch, assignment = named["epoch"], named.get("assignment")
        highest = _highest(catalogue, run)
        row = catalogue.assignments.get(assignment)
        if (
            epoch > highest if assignment is None
            else row is None or epoch > _highest(catalogue, row["run"]) or 0 < highest < epoch
        ):
            found.add((None, "unknown_assignment"))
    if kind == "result":
        bound = catalogue.bindings.get(frame["command"])
        if bound is None or any(bound[name] != frame[name] for name in ("run", "epoch", "assignment")):
            found.add((None, "unknown_binding"))
    return found


def _contradicted(catalogue: Catalogue, frame: Mapping[str, Any]) -> bool:
    """Whether an `events` frame contradicts the committed history (P.10)."""
    run, epoch = frame["run"], frame["epoch"]
    history = dict(catalogue.events.get((run, epoch), ()))
    position, final = _position(catalogue, run, epoch), _committed_final(catalogue, run, epoch)
    for event in frame["events"]:
        seq, content = event["seq"], _canonical(event["content"]).decode()
        if seq not in history:
            if seq > position + 1 or (seq == position + 1 and final is not None and seq > final):
                return True
            position, history[seq] = max(position, seq), content
        elif history[seq] != content:
            return True
    return False


def _frame_holds(catalogue: Catalogue, installation: str, frame: Mapping[str, Any]) -> set[Cause]:
    kind = frame["type"]
    if kind == "evidence":
        return _report(catalogue, installation, frame["kind"], frame["body"])
    if kind == "finished":
        tup = frame["tuple"]
        row = catalogue.assignments.get(tup["assignment"])
        if row is None:
            return set()
        run, epoch = row["run"], row["epoch"]
        found = _tuple_causes(catalogue, tup, tup["assignment"], run, epoch, _position(catalogue, run, epoch))
        if row["installation"] != installation:
            found.add("conflicting_copy")
        if frame["run"] != run or not _agrees(tup, frame["launcher"]):
            found.add("completion_unproven")
        return {(run, cause) for cause in found}
    if kind not in ("accepted", "live", "events", "result"):
        return set()
    row = catalogue.assignments.get(frame["assignment"])
    if row is None:
        return set()
    run, found = row["run"], set()
    if kind == "result":
        bound = catalogue.bindings.get(frame["command"])
        if bound is not None and bound["answer"] not in (None, _answer(frame)):
            found.add("command_conflict")
    if row["installation"] != installation:
        found.add("conflicting_copy")
    elif (row["run"], row["epoch"]) != (frame["run"], frame["epoch"]):
        found.add("execution_mismatch")
    elif kind == "events" and _contradicted(catalogue, frame):
        found.add("history_conflict")
    return {(run, cause) for cause in found}


def predict_frame(catalogue: Catalogue, installation: str, frame: Mapping[str, Any]) -> Prediction:
    """What a delivered worker frame other than a `hello`, of a current link, requires. It is one that reads
    (`Causes._applied_now`): what the codec or the schema refuses proves nothing, whatever its fields say
    (P.3), and neither does a frame of the run service's, which leave P.3 (E.1)."""
    if frame["type"] in frames.SERVICE_TYPES or (frame["type"] == "evidence" and not _reports(frame)):
        return Prediction()
    stops = _frame_stops(catalogue, frame)
    if catalogue.stop:  # judged for evidence only: both are recorded
        return Prediction(must=frozenset(stops | _frame_holds(catalogue, installation, frame)))
    if stops:
        return Prediction(must=frozenset(stops))
    return Prediction(must=frozenset(_frame_holds(catalogue, installation, frame)))


def _applied(catalogue: Catalogue, frame: Mapping[str, Any], required: frozenset[Cause]) -> Catalogue:
    """The catalogue as the frame leaves it, so that the next of one transition is judged against it:
    the causes it raises, and, of a run left unheld, what it adds."""
    stop = tuple(sorted({*catalogue.stop, *(cause for run, cause in required if run is None)}))
    holds = dict(catalogue.holds)
    for run, cause in required:
        if run is not None:
            holds[run] = tuple(sorted({*holds.get(run, ()), cause}))
    catalogue = replace(catalogue, stop=stop, holds=holds)
    kind = frame["type"]
    assignment = frame["tuple"]["assignment"] if kind == "finished" else frame.get("assignment")
    row = catalogue.assignments.get(assignment)
    if stop or required or row is None or row["run"] in holds:
        return catalogue
    key = (row["run"], row["epoch"])
    if kind == "accepted":
        return replace(catalogue, delivery={**catalogue.delivery, assignment: "accepted"})
    if kind == "result":
        bound = catalogue.bindings.get(frame["command"])
        if bound is None or bound["answer"] is not None:
            return catalogue
        answered = {**bound, "answer": _answer(frame)}
        return replace(catalogue, bindings={**catalogue.bindings, frame["command"]: answered})
    if kind == "events":
        history = dict(catalogue.events.get(key, ()))
        history.update((e["seq"], _canonical(e["content"]).decode()) for e in frame["events"])
        catalogue = replace(
            catalogue, events={**catalogue.events, key: tuple(sorted(history.items()))},
            cursors={**catalogue.cursors, key: max(history, default=0)},
        )
    elif kind == "finished" and _committed_tuple(catalogue, assignment) is None:
        catalogue = replace(catalogue, pending={**catalogue.pending, assignment: frame["tuple"]})
    else:
        return catalogue
    tup = catalogue.pending.get(assignment)
    if tup is not None and tup["final"] == _position(catalogue, *key):
        verdict = {"assignment": assignment, "outcome": tup["outcome"], "final": tup["final"], "tuple": tup}
        catalogue = replace(catalogue, verdicts={**catalogue.verdicts, key: verdict})
    return catalogue


# ---- the oracle -------------------------------------------------------------------------------------


@dataclass
class _Link:
    link: int
    attempt: int
    applied: int = 0
    kept: dict[int, Mapping[str, Any]] = field(default_factory=dict)  # arrived and not yet reached


def _causes(catalogue: Catalogue) -> set[Cause]:
    return {(None, cause) for cause in catalogue.stop} | {
        (run, cause) for run, causes in catalogue.holds.items() for cause in causes
    }


class _Step(NamedTuple):
    """Where a look's prediction stands before a delivery, or after one commit of it."""

    state: Catalogue
    must: frozenset[Cause]
    also: frozenset[Cause]
    owed: set[Cause]
    beaten: dict[str, int]


def _reached(steps: Sequence[_Step], handed: Mapping[str, Any], died: Mapping[str, Any]) -> _Step:
    """The last step committed, by what stood as the delivery was handed over and as the controller died.

    Each step is one transaction, whatever it writes, and a `counted` catalogue counts them. Of any other
    the generation tells, which only a step that writes something raises: there a commit that wrote
    nothing, a cause it owed included, reads as none.
    """
    if died["commits"]:
        return steps[min(died["commits"] - handed["commits"], len(steps) - 1)]
    raised = died["generation"] - handed["generation"]
    reached = steps[0]
    for one in steps[1:]:
        raised -= one.state != reached.state
        if raised < 0:
            break
        reached = one
    return reached


def _named(cause: Cause) -> str:
    return f"the stop's {cause[1]}" if cause[0] is None else f"{cause[1]} of run {cause[0]}"


class Causes:
    """J5 over successive looks, one after every transition. `catalogue` and `tap` are what stood
    when it began to look."""

    def __init__(self, catalogue: Catalogue, tap: Records = ()) -> None:
        self.before = catalogue
        self.read = 0
        self.links: dict[str, _Link] = {}  # installation -> its link
        self.held: set[tuple[str, str]] = set()  # (run lock dir, actor) of each lock held
        self.beaten: dict[str, int] = {}  # installation -> the highest attempt accepted or failed
        self.died: set[str] = set()  # every launcher and engine actor that ever died
        self.owed: set[Cause] = set()  # due at the drain's end
        self.stopping: set[str] = set()  # the stop causes of the evidence delivered
        # worker -> the attempt of its last hello and the link its welcome gave it, each once known
        self.dialled: dict[str, tuple[int | None, int | None]] = {}
        self.unlogged: dict[str, set[Cause]] = {}  # worker -> owed by refusals it has not logged
        for record in tap:
            self._note(record, [])
        self.read = len(tap)

    def _note(self, record: Mapping[str, Any], found: list[str], durable: Durable | None = None) -> None:
        """What a record says of links, locks and deaths, and the violations it shows by itself."""
        event, actor = record["event"], record["actor"]
        if event == "lock_acquire":
            self.held.add((os.path.normpath(record["run_dir"]), actor))
        elif event == "lock_release":
            self.held.discard((os.path.normpath(record["run_dir"]), actor))
        elif event == "process_death":
            self.held = {one for one in self.held if one[1] != actor}
            if actor == CONTROLLER:
                self.links.clear()
            self.died.add(actor)
            self.dialled.pop(actor, None)
            self.owed -= self.unlogged.pop(actor, set())
        elif event == "evidence_write" and record.get("kind") == "ack_refusal":
            self.unlogged.pop(actor, None)
        elif event == "link_acceptance":
            installation, attempt = record["installation"], record["attempt"]
            if attempt <= self.beaten.get(installation, 0):
                found.append(
                    f"J5: a hello of {record['node']} was accepted at attempt {attempt},"
                    f" not above {self.beaten[installation]}"
                )
            self.beaten[installation] = max(attempt, self.beaten.get(installation, 0))
            self.links[installation] = _Link(record["link"], attempt)
        elif event == "link_end":
            link = self.links.get(record["installation"])
            if link is not None and link.link == record["link"]:
                del self.links[record["installation"]]
        elif event == "launcher_disposition" and record.get("verb") == "write" and record["state"] in NEVER_STARTED:
            run_dir = os.path.normpath(record["run_dir"])
            others = sorted(who for where, who in self.held if where == run_dir and who != actor)
            if others:
                found.append(
                    f"J5: {actor} wrote {record['state']} for {record['assignment']} while {', '.join(others)}"
                    " held the run lock"
                )
        elif event == "grant" and durable is not None:
            self._grant(record, durable, found)
        elif event == "send" and record.get("type") == "hello":
            self.dialled[actor] = (record["frame"]["attempt"], None)
        elif event == "delivery" and actor != CONTROLLER:
            given = self._given(actor, record["frame"])
            if durable is not None:
                self._positions(actor, given, durable)

    def _given(self, actor: str, frame: Mapping[str, Any]) -> Sequence[Mapping[str, Any]]:
        """The positions a worker reads in a frame handed to it: those of the one `welcome` of its last
        dial and of that link's `event_ack` frames. It drops another link's, and ends its link on one the
        codec refuses, on a second welcome and on an ack before the first."""
        if frame.get("type") not in ("welcome", "event_ack") or not _reads(frame, frames.CONTROLLER):
            return []
        attempt, link = self.dialled.get(actor, (None, None))
        if attempt not in (None, frame["attempt"]):
            return []
        if frame["type"] == "event_ack":
            return [frame] if link == frame["link"] else []
        if link is not None:
            return []
        self.dialled[actor] = (frame["attempt"], frame["link"])
        return frame["positions"]

    def _positions(self, actor: str, given: Sequence[Mapping[str, Any]], durable: Durable) -> None:
        """Positions given to a worker, each above what the engine of its epoch produced a refusal that
        holds the run (P.10)."""
        installation = durable.catalogue.nodes.get(actor.partition(":")[2])
        for one in given:
            row = next((
                row for row in durable.catalogue.assignments.values()
                if (row["run"], row["epoch"]) == (one["run"], one["epoch"])
            ), None)
            if row is None:
                continue  # never issued: the stop's, when the refusal is delivered
            produced = max((
                event["seq"]
                for (root, run), events in durable.engines.items()
                if run == one["run"] and durable.installations.get(root) == installation
                for event in events
                if event["record"] == "event" and event["epoch"] == one["epoch"]
            ), default=0)
            if row["installation"] == installation and one["position"] <= produced:
                continue
            cause = "history_conflict" if row["installation"] == installation else "conflicting_copy"
            self.owed.add((one["run"], cause))
            self.unlogged.setdefault(actor, set()).add((one["run"], cause))

    def _grant(self, record: Mapping[str, Any], durable: Durable, found: list[str]) -> None:
        assignment, actor = record["assignment"], record["actor"]
        row = durable.catalogue.assignments.get(assignment)
        if row is None or row["epoch"] == 1:
            return
        node = actor.partition(":")[2]
        installation = durable.catalogue.nodes.get(node)
        dirs = {
            os.path.normpath(os.path.join(root, row["run"]))
            for root, identity in durable.installations.items()
            if identity == installation
        }
        own = (f"engine:{assignment}", f"launcher:{node}")
        holders = sorted(who for where, who in self.held if where in dirs and who not in own)
        if holders:
            found.append(f"J5: {actor} was granted the resumed {assignment} while {', '.join(holders)} held its lock")

    def named(self, frame: Mapping[str, Any]) -> Named | None:
        """The events and bindings the rules read to judge the delivery of `frame` to the controller: those
        it names and those the frames its links keep name, for it may release them. None is all of them, for
        a `hello` names any. What is judged is the same as over the whole catalogue: of the events the rules
        read the content at a seq they are given and which is the last, and of the bindings the one of a
        command they are given."""
        if frame.get("type") == "hello":
            return None
        events: dict[tuple[str, int], frozenset[int]] = {}
        commands = set()
        for one in (frame, *(kept for link in self.links.values() for kept in link.kept.values())):
            try:  # one that does not have the form its schema gives is refused, so the rules look nothing up
                if one["type"] == "result":
                    commands.add(_typed(one["command"], str))
                elif one["type"] == "events":
                    key = _typed(one["run"], str), _typed(one["epoch"], int)
                    seqs = {_typed(event["seq"], int) for event in one["events"]}
                    events[key] = events.get(key, frozenset()) | seqs
            except (KeyError, TypeError):
                continue
        return Named(events, frozenset(commands))

    def observe(self, durable: Durable, tap: Records) -> list[str]:
        """The violations of one look: `tap` is every record so far."""
        found: list[str] = []
        state = self.before
        must: set[Cause] = set()
        also: set[Cause] = set()
        steps: list[_Step] = []  # of the last delivery to the controller: before it, then after each commit
        handed: Mapping[str, Any] = {}  # that delivery's record
        for record in tap[self.read:]:
            self._note(record, found, durable)
            if record["event"] == "process_death" and record["actor"] == CONTROLLER and steps:
                reached = _reached(steps, handed["admission"], record["admission"])
                state, must, also = reached.state, set(reached.must), set(reached.also)
                self.owed, self.beaten = reached.owed, reached.beaten
                steps = []
            if record["event"] != "delivery" or record["actor"] != CONTROLLER:
                continue
            steps = [_Step(state, frozenset(must), frozenset(also), self.owed, self.beaten)]
            handed, frame = record, record["frame"]
            if frame.get("type") == "hello":
                if not _reads(frame) or not hello_passes(state, frame):
                    continue  # refused or dropped: nothing changes, the live link kept
                self.owed, self.beaten = set(self.owed), dict(self.beaten)  # the step before keeps its own
                prediction = predict_hello(state, frame, self.died)
                installation = frame["identity"]
                self.links.pop(installation, None)  # superseded, whether or not a link follows
                self.beaten.setdefault(installation, 0)
                if frame["scan"] != "ok" or not hello_verified(frame):
                    self.beaten[installation] = max(self.beaten[installation], frame["attempt"])
                state = replace(state, attempts={**state.attempts, frame["identity"]: frame["attempt"]})
                must |= prediction.must
                also |= prediction.also
                self.owed |= prediction.due
                state = replace(
                    state, stop=tuple(sorted({*state.stop, *(c for r, c in prediction.must if r is None)}))
                )
                steps.append(_Step(state, frozenset(must), frozenset(also), self.owed, self.beaten))
                continue
            for installation, one in self._applied_now(frame):
                prediction = predict_frame(state, installation, one)
                must |= prediction.must
                state = _applied(state, one, prediction.must)
                steps.append(_Step(state, frozenset(must), frozenset(also), self.owed, self.beaten))

        after = durable.catalogue
        self.stopping |= {cause for run, cause in must if run is None}
        was, now = _causes(self.before), _causes(after)
        found += [f"J5: {_named(one)} is gone" for one in sorted(was - now, key=str)]
        found += [f"J5: {_named(one)} was required and is not committed" for one in sorted(must - now, key=str)]
        found += [
            f"J5: {_named(one)} was committed and no delivery permits it"
            for one in sorted(now - was - must - also, key=str)
        ]
        self.owed -= now
        self.before, self.read = after, len(tap)
        return found

    def _applied_now(self, frame: Mapping[str, Any]) -> Iterable[tuple[str, Mapping[str, Any]]]:
        """The frames the controller judges on this delivery, in order, each with its installation. None of a
        link that is not its installation's now, and none of what the codec refuses, which takes no place in its
        link's order. Of a numbered one, all its link has now reached: a repeat brings nothing."""
        if not _reads(frame):
            return
        for installation, link in self.links.items():
            if (link.link, link.attempt) != (frame["link"], frame["attempt"]):
                continue
            number = frame.get("number")
            if number is None:
                yield installation, frame
                return
            if number > link.applied:
                link.kept.setdefault(number, frame)
            while (ready := link.kept.get(link.applied + 1)) is not None:
                if ready["type"] == "evidence" and not _reports(ready):
                    return  # it ends the link: nothing behind it is reached
                del link.kept[link.applied + 1]
                link.applied += 1
                yield installation, ready
            return

    def drain_end(self, durable: Durable) -> list[str]:
        """What was due by the drain's end and never raised. A stop raises no hold, so owes none."""
        if durable.catalogue.stop:
            return []
        now = _causes(durable.catalogue)
        return [
            f"J5: {_named(one)} was due by the drain's end and is not committed"
            for one in sorted(self.owed - now, key=str)
        ]
