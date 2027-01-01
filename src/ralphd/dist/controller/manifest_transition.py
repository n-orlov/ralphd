"""The manifest transition (PRD P.7): what a `hello` changes, in one ledger transition.

`apply_hello` decodes the message and judges it against the catalogue as it stood before:

1. **hello admission**, in order, each refusal changing nothing: the envelope decodes (else the
   connection ends); an unregistered name is refused ``node_unknown``; another identity
   ``identity_mismatch`` [``impostor_refused``]; an attempt not above the highest the installation has
   used is dropped, whatever else the hello says: it leaves no contact, no size of a manifest and no
   counted refusal (P.4.2) [``hello_newer_only``]; a node whose key is no longer what the connection's
   opening proved ``node_key_not_current`` [``key_current_at_admission``]; an unbound hello with entries
   ``unbound_manifest`` [``first_binding_needs_empty_manifest``]; while the stop stands it is refused
   ``stopped`` [``stop_admission``]. Past these the hello supersedes the node's live link and its attempt
   becomes the last accepted, whatever follows [``failed_scan_counts_attempt``]. A digest that does
   not verify then withdraws the node, and no cause is read from the manifest
   [``manifest_digest_check``].
2. **header stop evidence**: another catalogue id, a generation or a watermark ahead of the
   catalogue's, logged evidence of a stop cause.
3. **a failed scan** (any scan result but ``ok``), after step 2 [``header_before_withdrawal``]: nothing more applies and the node
   is not eligible [``withdraw_on_failed_scan``].
4. **entry stop evidence**: an assignment stamped with this catalogue's id, or a command binding,
   that the catalogue lacks or has differently. A completion tuple (here) or a watermark (step 2) at
   an epoch the catalogue never issued for its run is that evidence too. Every stop cause of steps 2
   and 4 commits together [``stop_records_every_cause``], and nothing else.
5. **the manifest against itself** [``manifest_self_consistent``]: a conflict holds the run.

A notice sent in place of a `hello` over the limit (``manifest_too_large``) is judged by step 1
whole and by step 2's catalogue id and generation, has no digest, and ends the link as at step 3,
refused ``manifest_too_large``; `nodes` keeps its two numbers until a later hello's welcome is sent
(`welcomed`), which its admission alone does not say.

Steps 6-11, the entries against the catalogue, are ``ralphd.dist.controller.manifest_entries``. An
admitted hello's holds and ordinary entries commit in this one transition, and its welcome
(``Admission.welcome``) says what stands committed after it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from ralphd.dist.controller.assignments import highest_epoch
from ralphd.dist.controller.delivery import contacted
from ralphd.dist.controller.ledger import Decision, Ledger, View, Write
from ralphd.dist.controller.manifest_entries import judge_entries, welcome_positions
from ralphd.dist.controller.stop_holds import HoldCause, StopCause, stop_causes, stop_writes
from ralphd.dist.protocol import codec, equality, frames, seam, transport
from ralphd.dist.protocol.causes import STOP_CAUSES
from ralphd.dist.protocol.manifest import (
    COMPLETE_STATES,
    ACK_REFUSAL_KIND,
    BINDING_REFUSAL_KIND,
    HISTORY_KIND,
    PREDECESSOR_KIND,
    decode_manifest,
    digest_verifies,
    entry_commands,
)

# unreadable: the connection ends. refused, dropped: nothing changes, the live link is kept.
# withdrawn, stopped, admitted: the hello supersedes the node's live link.
OUTCOMES: tuple[str, ...] = ("unreadable", "refused", "dropped", "withdrawn", "stopped", "admitted")
_SUPERSEDING = frozenset({"withdrawn", "stopped", "admitted"})

NODE_UNKNOWN = "node_unknown"
IDENTITY_MISMATCH = "identity_mismatch"
UNBOUND_MANIFEST = "unbound_manifest"
STOPPED = "stopped"
NODE_KEY_NOT_CURRENT = "node_key_not_current"
# why a notice's link ends (C.3): the worker is told, and stops dialling
MANIFEST_TOO_LARGE = frames.MANIFEST_TOO_LARGE
# the refusals of this module; a hello the schema refuses carries the frames module's own
REFUSAL_REASONS: tuple[str, ...] = (
    NODE_UNKNOWN, IDENTITY_MISMATCH, UNBOUND_MANIFEST, NODE_KEY_NOT_CURRENT, MANIFEST_TOO_LARGE,
)
# those of them that are judged once the hello is known to be the node's own
_REFUSED_THE_NODE = frozenset({UNBOUND_MANIFEST, STOPPED})


@dataclass(frozen=True)
class Admission:
    """What a `hello` came to. `manifest` is the decoded one, None when it did not decode."""

    outcome: str  # one of OUTCOMES
    reason: str = ""  # why it was refused or withdrawn
    manifest: Mapping[str, Any] | None = None
    # of an admitted one: the welcome's catalogue, generation and positions
    welcome: Mapping[str, Any] | None = None
    # an admitted hello's size, when the node still stands refused ``manifest_too_large``: `welcomed`
    # writes it. None when the admission did
    unshown: int | None = None
    # of one that supersedes: the installation it was admitted as, the one registered under its name,
    # whose link this one is (P.4.1)
    installation: str | None = None

    @property
    def supersedes(self) -> bool:
        return self.outcome in _SUPERSEDING

    @property
    def contact(self) -> bool:
        """Whether the node itself said it, by its installation and key, whatever it came to."""
        return self.outcome in _SUPERSEDING or self.reason in _REFUSED_THE_NODE


@dataclass(frozen=True)
class Proven:
    """What the opening of the `hello`'s connection proved: the id of the key, ``None`` for a link
    without one, and the controller's `node_auth` mode."""

    key: str | None = None
    node_auth: str = "none"


KEYLESS = Proven()


def apply_hello(
    ledger: Ledger, message: str | bytes, proven: Proven = KEYLESS, at: float | None = None
) -> Admission:
    """Judge one `hello` and commit, in one transition, all it calls for. An admitted one is a contact
    with its node at the time `at` (E.5)."""
    try:
        if not isinstance(message, str):
            return Admission("unreadable")
        frame = frames.decode_frame(message, sender=frames.WORKER)
        if frame.type != "hello":
            return Admission("unreadable")
        manifest = decode_manifest(frame.fields)
    except codec.CodecError:
        return Admission("unreadable")
    except frames.FrameRefusal as refusal:
        return Admission("refused", refusal.reason)
    found: list[Admission] = []
    size = len(message.encode("utf-8"))

    def decide(view: View) -> Decision:
        outcome, reason, writes = _judge(view, frame.fields, manifest, proven)
        welcome = unshown = None
        if outcome == "admitted":
            if at is not None:
                writes.append(contacted(manifest["identity"], at))
            if _refused_at(view, manifest["identity"]) is None:
                writes.append(_manifest_size(manifest["identity"], size, transport.MAX_FRAME_BYTES))
            else:
                unshown = size
            # nothing this transition writes moves a committed position
            welcome = {"catalogue": view.catalogue_id, "positions": welcome_positions(view, manifest)}
        admitted_as = view.installation_of(manifest["name"]) if outcome in _SUPERSEDING else None
        found.append(Admission(outcome, reason, manifest, welcome, unshown, admitted_as))
        return Decision(writes)

    committed = ledger.transition(decide)
    admission = found[0]
    if admission.welcome is None:
        return admission
    return replace(admission, welcome={**admission.welcome, "generation": committed.generation})


def _still_proven(view: View, installation: str, proven: Proven) -> bool:
    """Whether what the opening proved still holds of `installation`: its key is the node's current one, or,
    without a key, the node still never had one and the mode still asks for none."""
    revoked = view.one("SELECT revoked_generation FROM nodes WHERE installation = ?", (installation,))
    if revoked is None or revoked[0] is not None:
        return False
    current = view.one("SELECT key_id FROM node_keys WHERE installation = ? AND current = 1", (installation,))
    if proven.key is None:
        return current is None and proven.node_auth == "none"
    return current is not None and current[0] == proven.key


def welcomed(ledger: Ledger, admission: Admission) -> None:
    """The welcome of an admitted hello was sent: its node stands refused ``manifest_too_large`` no
    more, unless a notice came after the hello, and its size is the one `nodes` shows (C.3)."""
    if admission.unshown is None:
        return
    manifest = admission.manifest

    def decide(view: View) -> Decision:
        refused = _refused_at(view, manifest["identity"])
        if refused is None:  # an earlier hello's welcome ended it: the newest one's size stays
            newest = view.one("SELECT attempt FROM connection_attempts WHERE installation = ?", (manifest["identity"],))
            superseded = newest is not None and newest[0] > manifest["attempt"]
        else:
            superseded = refused > admission.welcome["generation"]
        if superseded:
            return Decision()
        return Decision([_manifest_size(manifest["identity"], admission.unshown, transport.MAX_FRAME_BYTES)])

    ledger.transition(decide)


def _refused_at(view: View, installation: str) -> int | None:
    """The generation of the notice `installation` stands refused for, None when it does not."""
    found = view.one("SELECT manifest_refused FROM nodes WHERE installation = ?", (installation,))
    return None if found is None else found[0]


def _manifest_size(installation: str, size: int, limit: int, *, refused: int | None = None) -> Write:
    """What `nodes` shows of the node's last manifest (C.3); `refused` is a notice's generation."""
    return Write(
        "UPDATE nodes SET manifest_bytes = ?, manifest_limit = ?, manifest_refused = ? WHERE installation = ?",
        (size, limit, refused, installation),
    )


def _judge(
    view: View, hello: Mapping[str, Any], manifest: Mapping[str, Any], proven: Proven
) -> tuple[str, str, list[Write]]:
    # 1. admission
    installation = view.installation_of(manifest["name"])
    if installation is None:
        return "refused", NODE_UNKNOWN, []
    if manifest["identity"] != installation and seam.enabled("impostor_refused"):
        return "refused", IDENTITY_MISMATCH, []
    # of the installation's hellos the one with the higher attempt number is the newer (P.4.2)
    last = view.one("SELECT attempt FROM connection_attempts WHERE installation = ?", (installation,))
    if last is not None and manifest["attempt"] <= last[0] and seam.enabled("hello_newer_only"):
        return "dropped", "", []
    if not _still_proven(view, installation, proven) and seam.enabled("key_current_at_admission"):
        return "refused", NODE_KEY_NOT_CURRENT, []
    if manifest["catalogue"] is None and manifest.get("entries") and seam.enabled("first_binding_needs_empty_manifest"):
        return "refused", UNBOUND_MANIFEST, []
    if stop_causes(view) and seam.enabled("stop_admission"):
        return "refused", STOPPED, []

    notice = manifest["scan"] == MANIFEST_TOO_LARGE  # which has no manifest to digest
    verified = notice or digest_verifies(hello)
    writes: list[Write] = []
    if (verified and manifest["scan"] == "ok") or seam.enabled("failed_scan_counts_attempt"):
        writes.append(
            Write(
                "INSERT INTO connection_attempts (installation, attempt) VALUES (?, ?)"
                " ON CONFLICT (installation) DO UPDATE SET attempt = MAX(attempt, excluded.attempt)",
                (installation, manifest["attempt"]),
            )
        )
    if not verified:
        return "withdrawn", "bad_digest", writes

    # a notice has no entry to read, whatever else: step 2 has its catalogue and generation alone to
    # judge, and the link ends as at step 3
    failed = notice or (manifest["scan"] != "ok" and seam.enabled("withdraw_on_failed_scan"))
    withdrawn = "launcher_mismatch" if manifest["scan"] == "launcher_mismatch" else "failed_scan"
    if notice:
        withdrawn = MANIFEST_TOO_LARGE
        writes.append(
            _manifest_size(manifest["identity"], manifest["size"], manifest["limit"], refused=view.next_generation)
        )
    if failed and not seam.enabled("header_before_withdrawal"):
        return "withdrawn", withdrawn, writes
    stops = header_stop_causes(view, manifest)  # 2
    if not failed:  # 3: a failed scan's entries are never read
        stops += entry_stop_causes(view, manifest)  # 4
    if stops:
        if not seam.enabled("stop_records_every_cause"):
            stops = [one for one in stops if one.cause == stops[0].cause]
        return "stopped", "", writes + stop_writes(view, stops)
    if failed:
        return "withdrawn", withdrawn, writes

    holds: list[HoldCause] = []
    if seam.enabled("manifest_self_consistent"):
        holds = self_conflicts(manifest, installation)  # 5
    return "admitted", "", writes + judge_entries(view, manifest, holds)  # 6-11


def header_stop_causes(view: View, manifest: Mapping[str, Any]) -> list[StopCause]:
    """P.7 step 2."""
    found: list[StopCause] = []

    def stop(cause: str, **evidence: Any) -> None:
        found.append(StopCause(cause, {"node": manifest["name"], "installation": manifest["identity"], **evidence}))

    if manifest["catalogue"] is not None and manifest["catalogue"] != view.catalogue_id:
        stop("catalogue_mismatch", catalogue=manifest["catalogue"])
    if manifest["generation"] is not None and manifest["generation"] > view.generation:
        stop("gen_ahead", generation=manifest["generation"], committed=view.generation)
    for mark in manifest.get("watermarks", ()):  # a notice has no position and no evidence
        row = view.one("SELECT cursor FROM event_cursors WHERE run_id = ? AND epoch = ?", (mark["run"], mark["epoch"]))
        committed = 0 if row is None else row[0]
        if mark["position"] > committed:
            stop("watermark_ahead", **mark, committed=committed)
        elif manifest["catalogue"] == view.catalogue_id and 0 < highest_epoch(view, mark["run"]) < mark["epoch"]:
            stop("unknown_assignment", **mark)
    for logged in manifest.get("evidence", ()):
        if logged["kind"] in STOP_CAUSES:
            stop(logged["kind"], logged=logged["id"], body=logged["body"])
        elif logged["kind"] == BINDING_REFUSAL_KIND:
            # the worker was given one binding of an id and has another logged: one is not ours
            body = logged["body"]
            if not all(_bound_as(view, body["command"], body[one]) for one in ("logged", "received")):
                stop("unknown_binding", logged=logged["id"], body=body)
    return found


def entry_stop_causes(view: View, manifest: Mapping[str, Any]) -> list[StopCause]:
    """P.7 step 4. An assignment entry is of the catalogue it is stamped with, whichever one the worker
    is bound to: one stamped with another catalogue's id is no `unknown_assignment` of this one. An
    orphan command entry has no stamp and is of the worker's bound catalogue."""
    found: list[StopCause] = []
    ours = view.catalogue_id

    def stop(cause: str, **evidence: Any) -> None:
        found.append(StopCause(cause, {"node": manifest["name"], "installation": manifest["identity"], **evidence}))

    for entry in manifest["entries"]:
        if entry["entry"] == "assignment":
            if entry["catalogue"] == ours:
                known = _assignment(view, entry["assignment"])
                completion = entry["completion"]
                if known is None or not equality.same_assignment(entry, known):
                    stop("unknown_assignment", assignment=entry["assignment"], run=entry["run"], epoch=entry["epoch"])
                elif completion is not None and completion["epoch"] > highest_epoch(view, entry["run"]):
                    stop("unknown_assignment", assignment=entry["assignment"], run=entry["run"], epoch=completion["epoch"])
        elif entry["entry"] == "orphan_command":
            if manifest["catalogue"] == ours and _assignment(view, entry["assignment"]) is None:
                stop("unknown_assignment", assignment=entry["assignment"], run=entry["run"])
        for command in entry_commands(entry):
            binding = command["binding"]
            if binding is None:  # unreadable: nothing to compare (command_unproven is step 7's)
                continue
            if not _bound_as(view, command["command"], binding):
                stop("unknown_binding", command=command["command"], binding=binding)
    for logged in manifest["evidence"]:  # a report names an assignment, or a run's epoch, too
        if logged["kind"] == ACK_REFUSAL_KIND and manifest["catalogue"] == ours:
            body = logged["body"]
            if body["epoch"] > highest_epoch(view, body["run"]):
                stop("unknown_assignment", run=body["run"], epoch=body["epoch"])
        elif logged["kind"] in (HISTORY_KIND, PREDECESSOR_KIND) and manifest["catalogue"] == ours:
            body = logged["body"]
            known = _assignment(view, body["assignment"])
            if (
                known is None
                or body["epoch"] > highest_epoch(view, known["run"])
                or 0 < highest_epoch(view, body["run"]) < body["epoch"]
            ):
                stop("unknown_assignment", assignment=body["assignment"], run=body["run"], epoch=body["epoch"])
    return found


def _bound_as(view: View, command: str, binding: Mapping[str, Any]) -> bool:
    """Whether the catalogue binds the id `command`, and binds it as `binding` says."""
    row = view.one(
        "SELECT run_id, epoch, assignment_id, kind, arguments, principal, principal_name FROM command_bindings"
        " WHERE command_id = ?",
        (command,),
    )
    if row is None:
        return False
    *values, principal, name = row
    bound = dict(zip(("run", "epoch", "assignment", "kind", "arguments"), values, strict=True))
    bound["principal"] = None if principal is None else {"id": principal, "name": name}
    return equality.same_binding(binding, bound)


def _assignment(view: View, assignment: str) -> dict[str, Any] | None:
    """The catalogue's assignment by the names a manifest entry carries."""
    row = view.one(
        "SELECT assignment_id, run_id, job_id, epoch, node, installation, catalogue_id, issue_generation,"
        " payload_sha256 FROM assignments WHERE assignment_id = ?",
        (assignment,),
    )
    return None if row is None else dict(zip(equality.ASSIGNMENT_FIELDS, row, strict=True))


def self_conflicts(manifest: Mapping[str, Any], installation: str) -> list[HoldCause]:
    """P.7 step 5: the holds the manifest calls for by contradicting itself, the same causes in any
    entry order.

    Entries of one assignment that carry different tuples hold `completion_conflict`, ones that
    differ in anything else `execution_mismatch`; one command id twice holds `command_conflict`.
    Two lock entries of a run dir, a run with two unfinished records or one below its highest epoch,
    and buffered events that leave a gap above the watermark hold `execution_mismatch`.
    """
    records: dict[str, list[Mapping[str, Any]]] = {}
    orphans: list[Mapping[str, Any]] = []
    locks: dict[str, int] = {}
    commands: dict[str, list[tuple[bytes, str]]] = {}  # id -> (content, run) of each occurrence
    for entry in manifest["entries"]:
        if entry["entry"] == "assignment":
            records.setdefault(entry["assignment"], []).append(entry)
        elif entry["entry"] == "lock":
            locks[entry["run"]] = locks.get(entry["run"], 0) + 1
        else:
            orphans.append(entry)
        for command in entry_commands(entry):
            commands.setdefault(command["command"], []).append((codec.canonical_dumps(command), entry["run"]))

    found: list[HoldCause] = []

    def hold(run: str, cause: str, **evidence: Any) -> None:
        found.append(HoldCause(run, cause, {"node": manifest["name"], **evidence}, installation))

    contradicted: set[str] = set()  # command ids with two contents
    for command, seen in sorted(commands.items()):
        if len({content for content, _ in seen}) > 1:
            contradicted.add(command)
            for run in sorted({run for _, run in seen}):
                hold(run, "command_conflict", command=command)

    for assignment, entries in sorted(records.items()):
        if len(entries) == 1:
            continue
        tuples = {codec.canonical_dumps(e["completion"]) for e in entries if e["completion"] is not None}
        rest = {
            codec.canonical_dumps({k: v for k, v in e.items() if k not in ("completion", "commands")}) for e in entries
        }
        explained = len(tuples) > 1 or any(c["command"] in contradicted for e in entries for c in e["commands"])
        for run in sorted({e["run"] for e in entries}):
            if len(tuples) > 1:
                hold(run, "completion_conflict", assignment=assignment)
            if len(rest) > 1 or not explained:
                hold(run, "execution_mismatch", assignment=assignment, check="assignment_repeated")

    for orphan in orphans:
        for entry in records.get(orphan["assignment"], ()):
            for run in sorted({entry["run"], orphan["run"]}):
                hold(run, "execution_mismatch", assignment=orphan["assignment"], check="orphan_with_record")

    for run, count in sorted(locks.items()):
        if count > 1:
            hold(run, "execution_mismatch", check="lock_entries")

    by_run: dict[str, list[Mapping[str, Any]]] = {}
    for entries in records.values():
        for entry in entries:
            by_run.setdefault(entry["run"], []).append(entry)
    for run, entries in sorted(by_run.items()):
        highest = max(e["epoch"] for e in entries)
        unfinished = [e for e in entries if e["state"] not in COMPLETE_STATES]
        if len({e["assignment"] for e in unfinished}) > 1 or any(e["epoch"] < highest for e in unfinished):
            hold(run, "execution_mismatch", check="unfinished_records")

    watermarks: dict[tuple[str, int], int] = {}
    for mark in manifest["watermarks"]:
        key = (mark["run"], mark["epoch"])
        watermarks[key] = max(mark["position"], watermarks.get(key, 0))
    ranges: dict[tuple[str, int], list[tuple[int, int]]] = {}
    for run, entries in by_run.items():
        for e in entries:
            if e["buffered"] is not None:
                ranges.setdefault((run, e["epoch"]), []).append((e["buffered"]["first"], e["buffered"]["last"]))
    for (run, epoch), spans in sorted(ranges.items()):
        reached = watermarks.get((run, epoch), 0)
        for first, last in sorted(spans):
            if first > reached + 1:
                hold(run, "execution_mismatch", check="buffered_gap", epoch=epoch, missing=reached + 1)
                break
            reached = max(reached, last)
    return found
