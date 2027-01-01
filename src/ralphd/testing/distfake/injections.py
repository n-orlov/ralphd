"""The evidence a schedule injects (PRD F.1): a contradiction of each kind `schedule.INJECTIONS` names.

`inject` acts on a `driver.Driver`. It tells the controller the evidence as the real parts would report
it where they can: a lock taken, an engine detached, a source truncated, or a record or command log of
a worker's removed or damaged before the worker starts again. Otherwise it forges: a frame
on the node's current link, or a change to the manifest of the node's next `hello`. Two kinds together
are both planted in that one manifest, those a worker logs as evidence in its own evidence log. Where the
evidence of both is an entry (`schedule.ENTRY_KINDS`), the first kind's comes before the second's.

A kind that the state does not allow injects nothing.

What was injected is a `Planted`, and `unraised` names those that did not raise the cause their kind
requires. A controller that dies before it commits what it was handed has lost it; the evidence itself still
stands, so `driver.Driver.apply` has it told once more (`tell_again`).
"""

from __future__ import annotations

import copy
import hashlib
import os
from collections.abc import Sequence
from typing import Any, NamedTuple

from ralphd.dist.protocol import codec, frames, manifest
from ralphd.testing.distfake import schedule as scheduling

EXITED = ("child", "record")
FREE = {"reading": "free", "holder": None}
# the kinds a worker finds by itself and logs, and the kind of evidence each is
LOGGED = {
    "history_conflict": manifest.ACK_REFUSAL_KIND,
    "history_unavailable": manifest.HISTORY_KIND,
    "stale_epoch_live": manifest.PREDECESSOR_KIND,
}

# how evidence reaches the controller: in the manifest of a `hello` that was changed, as a frame on a link, or
# by what the worker of the node finds or has logged, which each manifest of its own reports
HELLO, FRAME, FOUND = "hello", "frame", "found"


class Planted(NamedTuple):
    """One piece of evidence that was put there: its kind and run, the node that tells it and how, and
    whether the stop stood before."""

    kind: str
    run: str
    node: str
    told: str
    stopped: bool


def unraised(catalogue: Any, plants: Sequence[Planted]) -> list[Planted]:
    """Those of `plants`, told in one step, whose required cause `catalogue` lacks after precedence.

    Precedence is P.7's and P.13's alone. The controller refuses a `hello` under a stop that already stands and
    reads nothing of it; a frame is judged then too, so one told by a frame owes its cause all the same. Of
    a manifest that proves a stop the stop alone commits, with every stop cause: a hold told in it is
    not raised."""
    owing = [one for one in plants if one.told == FRAME or not one.stopped]
    in_stop = {
        one.node for one in owing
        if one.told == HELLO and one.kind in scheduling.STOP_KINDS and one.kind in catalogue.stop
    }

    def raised(one: Planted) -> bool:
        if one.kind in scheduling.STOP_KINDS:
            return one.kind in catalogue.stop
        # a forged manifest names a run that no schedule submits for the unknown one
        run = scheduling.UNKNOWN_RUN if one.kind == "unknown_run" and one.told == HELLO else one.run
        if scheduling.REQUIRED[one.kind] & set(catalogue.holds.get(run, ())):
            return True
        return one.told != FRAME and one.node in in_stop

    return [one for one in owing if not raised(one)]


def _current(catalogue: Any, run: str) -> tuple[str, Any] | None:
    """The run's assignment of the highest epoch, and its row."""
    found = [(row["epoch"], name, row) for name, row in catalogue.assignments.items() if row["run"] == run]
    if not found:
        return None
    _, name, row = max(found, key=lambda one: one[0])
    return name, row


def _verdict(catalogue: Any, run: str) -> Any:
    current = _current(catalogue, run)
    return None if current is None else catalogue.verdicts.get((run, current[1]["epoch"]))


def _launcher(state: str, outcome: str | None = None, evidence: str | None = None) -> dict[str, Any]:
    return {"state": state, "outcome": outcome, "evidence": evidence, "mark": None}


def _body(catalogue: Any, kind: str, run: str, node: str) -> dict[str, Any] | None:
    """The body of the evidence a worker of `node` logs for `kind`, of its own run alone."""
    current = _current(catalogue, run)
    if current is None or current[1]["installation"] != catalogue.nodes.get(node):
        return None
    name, row = current
    body = {"run": run, "epoch": row["epoch"]}
    if kind == "history_conflict":  # a position above all the engine produced
        return {**body, "position": catalogue.cursors.get((run, row["epoch"]), 0) + 100, "case": "above"}
    case = "truncated" if kind == "history_unavailable" else "predecessor_lock"
    return {**body, "assignment": name, "case": case}


# ---- a manifest changed -----------------------------------------------------------------------------


def _built(catalogue: Any, name: str) -> dict[str, Any]:
    """The entry of an issued assignment, as a worker whose engine runs would report it."""
    row = catalogue.assignments[name]
    return {
        "entry": "assignment",
        **{field: row[field] for field in ("run", "job", "epoch", "node", "installation", "catalogue", "sha256")},
        "assignment": name,
        "generation": catalogue.issued[name],
        "state": "live",
        "completion": None,
        "launcher": _launcher("live"),
        "lock": {"reading": "own", "holder": {"assignment": name, "epoch": row["epoch"]}},
        "buffered": None,
        "commands": [],
    }


def _entry(hello: dict[str, Any], catalogue: Any, name: str) -> dict[str, Any]:
    """The manifest's entry of the assignment, now its last, added when it has none."""
    for one in hello["entries"]:
        if one["entry"] == "assignment" and one["assignment"] == name:
            return _last(hello["entries"], one)
    return _last(hello["entries"], _built(catalogue, name))


def _last(entries: list[Any], one: dict[str, Any]) -> dict[str, Any]:
    """`one` as the last of the entries, among which it is once: a manifest says each thing once."""
    entries[:] = [other for other in entries if other != one]
    entries.append(one)
    return one


def forge(hello: dict[str, Any], catalogue: Any, kind: str, run: str, node: str) -> bool:
    """Change the manifest `hello` of `node` so that it carries the evidence `kind` of `run`; whether
    the catalogue allows it. The entry that is the evidence becomes the last one, whether it was there or
    not, so that kinds forged one after the other are told in that order. A kind of `LOGGED` is not forged:
    a worker logs it."""
    if kind == "gen_ahead":
        hello["generation"] = catalogue.generation + 1000
        return True
    if kind == "catalogue_mismatch":
        hello["catalogue"] = "cat-forged"
        return True
    if kind == "unknown_run":
        lock = {"reading": "unidentified", "holder": None}
        _last(hello["entries"], {"entry": "lock", "run": scheduling.UNKNOWN_RUN, "lock": lock})
        return True

    current = _current(catalogue, run)
    if current is None:
        return False
    name, row = current
    epoch, verdict = row["epoch"], _verdict(catalogue, run)
    position = catalogue.cursors.get((run, epoch), 0)
    binding = {"run": run, "epoch": epoch, "assignment": name}
    entries = hello["entries"]

    if kind == "watermark_ahead":
        hello["watermarks"] = [
            mark for mark in hello["watermarks"] if (mark["run"], mark["epoch"]) != (run, epoch)
        ] + [{"run": run, "epoch": epoch, "position": position + 10}]
    elif kind == "unknown_assignment":
        _last(entries, {**_built(catalogue, name), "assignment": "a-forged"})
    elif kind == "unknown_binding":
        command = {
            "command": "c-forged", "state": "begin",
            "binding": {**binding, "kind": "note", "arguments": "{}", "principal": None}, "reply": None,
        }
        _last(entries, {"entry": "orphan_command", "run": run, "assignment": name, "command": command})
    elif kind == "conflicting_copy":
        if row["installation"] == catalogue.nodes.get(node):
            return False
        _entry(hello, catalogue, name)
    elif kind == "foreign_lock":
        lock = {"entry": "lock", "run": run, "lock": {"reading": "unidentified", "holder": None}}
        _last(entries, next((one for one in entries if one["entry"] == "lock" and one["run"] == run), lock))
    elif kind == "completion_conflict":
        settled = None if verdict is None else verdict.get("tuple")
        if settled is None or settled["evidence"] not in EXITED:
            return False
        outcome = "succeeded" if settled["outcome"] == "failed" else "failed"
        _entry(hello, catalogue, name).update(
            state="finished", completion={**settled, "outcome": outcome},
            launcher=_launcher("exited", outcome, settled["evidence"]), lock=dict(FREE),
        )
    elif kind == "completion_unproven":
        if verdict is not None:
            return False
        entry = _entry(hello, catalogue, name)
        buffered = entry["buffered"]
        final = max(position, 0 if buffered is None else buffered["last"])
        entry.update(
            state="finished",
            completion={"assignment": name, "epoch": epoch, "outcome": "succeeded", "evidence": None, "final": final},
            launcher=_launcher("exited", "succeeded", "child"), lock=dict(FREE),
        )
    elif kind == "holder_record_missing":
        # only the assignment's own installation can be missing its record
        if row["installation"] != catalogue.nodes.get(node) or verdict is not None:
            return False
        if catalogue.delivery.get(name) != "accepted":
            return False
        hello["entries"] = [
            one for one in entries
            if not (one["entry"] == "assignment" and one["assignment"] == name)
            and not (one["entry"] == "lock" and one["run"] == run)
        ]
    elif kind == "rolled_back_record":
        if verdict is None:
            return False
        _entry(hello, catalogue, name).update(
            state="live", completion=None, launcher=_launcher("exited", verdict["outcome"], "child"),
            lock=dict(FREE),
        )
    elif kind == "execution_mismatch":
        if verdict is not None or name in catalogue.pending:
            return False
        _entry(hello, catalogue, name).update(
            state="live", completion=None, launcher=_launcher("refused"), lock=dict(FREE),
        )
    elif kind == "launch_ambiguous":
        _entry(hello, catalogue, name)["launcher"] = _launcher("ambiguous")
    elif kind == "command_unproven":
        _last(
            _entry(hello, catalogue, name)["commands"],
            {"command": "c-unreadable", "state": "unreadable", "binding": None, "reply": None},
        )
    elif kind == "command_conflict":
        answered = [
            (command, bound) for command, bound in sorted(catalogue.bindings.items())
            if bound["assignment"] == name and bound["answer"] is not None
        ]
        if not answered:
            return False
        command, bound = answered[0]
        entry = _entry(hello, catalogue, name)
        entry["commands"] = [one for one in entry["commands"] if one["command"] != command] + [{
            "command": command, "state": "done",
            "binding": {
                **binding, "kind": bound["kind"], "arguments": bound["arguments"], "principal": bound["principal"],
            },
            "reply": {"answer": "ok", "result": {"forged": True}, "source": "engine"},
        }]
    else:
        raise ValueError(f"not a kind a manifest is forged for: {kind!r}")
    return True


def altered(
    message: str, catalogue: Any, node: str, plants: Sequence[tuple[str, str]]
) -> tuple[str, list[tuple[str, str]]]:
    """A worker's `hello` with each planted kind of a run in its manifest, its digest made anew; and
    those of `plants` that the catalogue allowed then."""
    hello = codec.decode(message)
    put = [(kind, run) for kind, run in plants if forge(hello, catalogue, kind, run, node)]
    hello["digest"] = manifest.manifest_digest(hello)
    return codec.canonical_dumps(hello).decode("utf-8"), put


def _allowed(catalogue: Any, kind: str, run: str, node: str) -> bool:
    if kind in LOGGED:
        return _body(catalogue, kind, run, node) is not None
    probe = {"catalogue": catalogue.catalogue_id, "generation": 1, "watermarks": [], "entries": []}
    return forge(copy.deepcopy(probe), catalogue, kind, run, node)


# ---- what the parts do themselves -------------------------------------------------------------------


async def relink(driver: Any, node: str) -> None:
    """Cut the node's link and let its worker dial again, so that its next manifest is delivered."""
    await driver._step_cut(node)
    await driver._moved()
    await driver.settle()
    await driver._step_restore(node)
    await driver._step_reconnect((node,))


def _file(driver: Any, node: str, directory: str, identity: str) -> str:
    """The worker's durable record of an assignment or a command."""
    name = hashlib.sha256(identity.encode("utf-8")).hexdigest() + ".json"
    return os.path.join(driver.nodes[node].state, directory, name)


def _read(path: str) -> bytes | None:
    try:
        with open(path, "rb") as source:
            return source.read()
    except FileNotFoundError:
        return None


async def _start_again(driver: Any, node: str) -> None:
    """The node's worker reads what was changed under it as it starts, and says so in its `hello`."""
    await driver._restart_worker(driver.nodes[node])
    await relink(driver, node)


async def _really(driver: Any, kind: str, run: str, node: str | None) -> str | None:
    """Bring `kind` about, so that the real parts report it: the node that does, or ``None``."""
    catalogue = driver.observer.catalogue()
    current = _current(catalogue, run)
    if kind == "unknown_run":
        node = node or scheduling.NODES[0]
        if current is not None or not await driver._step_take_lock(run, node):
            return None
        await relink(driver, node)
        return node
    if current is None:
        return None
    name, row = current
    home, verdict = row["node"], _verdict(catalogue, run)

    if kind == "foreign_lock":
        node = node or home
        if not await driver._step_take_lock(run, node):
            return None
        await relink(driver, node)
        return node
    elif kind == "stale_epoch_live":
        if verdict is None or verdict["outcome"] not in ("failed", "aborted") or run in catalogue.holds:
            return None
        if not await driver._step_take_lock(run, home):
            return None
        if not await driver._step_resume(run):
            await driver._step_release_lock(run, home)
            return None
        await relink(driver, home)
    elif kind == "launch_ambiguous":
        engine = driver.engine_of(run)
        if engine is None or not await driver._step_detach_engine(run):
            return None
        await driver._step_advance(6)  # the launcher finds its child gone and the lock held
        await relink(driver, engine.node)
        return engine.node
    elif kind == "history_unavailable":
        if verdict is not None or not await driver._step_truncate_source(run):
            return None
        await driver._step_advance(6)  # the worker's next look finds the source short
        await relink(driver, home)
    elif kind == "holder_record_missing":
        path = _file(driver, home, "assignments", name)
        if verdict is not None or catalogue.delivery.get(name) != "accepted" or _read(path) is None:
            return None
        os.remove(path)
        await _start_again(driver, home)
    elif kind in ("command_unproven", "command_conflict"):
        for command, bound in sorted(catalogue.bindings.items()):
            path = _file(driver, home, "commands", command)
            logged = _read(path)
            if bound["assignment"] != name or logged is None:
                continue
            if kind == "command_unproven":
                os.truncate(path, len(logged) // 2)
            else:
                record = codec.decode(logged.decode("utf-8"))
                if record["state"] != "done" or bound["answer"] is None:
                    continue
                record["reply"]["result"] = codec.canonical_dumps({"forged": True}).decode("utf-8")
                with open(path, "wb") as target:
                    target.write(codec.canonical_dumps(record))
            await _start_again(driver, home)
            return home
        return None
    else:
        raise ValueError(f"not a kind the parts bring about: {kind!r}")
    return home


REAL: frozenset[str] = frozenset({
    "unknown_run", "foreign_lock", "stale_epoch_live", "launch_ambiguous", "history_unavailable",
    "holder_record_missing", "command_unproven", "command_conflict",
})
# the kinds told by one frame of a node's current link
FRAMES: frozenset[str] = frozenset({"history_conflict", "unknown_binding"})


def _frame(driver: Any, kind: str, run: str) -> str | None:
    """A frame no honest worker sends, on the current link of the node the run is assigned to: that node,
    or ``None`` when it has no such link."""
    found = driver.observer.catalogue()
    current = _current(found, run)
    if current is None or driver.control is None:
        return None
    assignment, row = current
    wire = driver.wire(row["node"])
    link = driver.control.controller.links.get(row["installation"])
    if wire is None or link is None or not link.eligible or wire.attempt != link.attempt:
        return None  # the last: the node's new link has not got its hello through
    epoch = row["epoch"]
    fields: dict[str, Any] = {"run": run, "epoch": epoch, "assignment": assignment}
    if kind == "history_conflict":
        seq = found.cursors.get((run, epoch), 0) or 5
        fields.update(type="events", events=[{"seq": seq, "content": {"forged": True}}])
    else:
        fields.update(type="result", command="c-forged", answer="ok", result=None, source="engine")
    message = frames.encode_frame(
        fields.pop("type"), link=link.link, attempt=link.attempt, number=link.inbound.applied + 1, **fields
    ).decode("utf-8")
    wire.forged.add(message)
    wire.queued["controller"].append(message)
    return row["node"]


async def inject(driver: Any, node: str | None, plants: Sequence[tuple[str, str]]) -> bool:
    """Inject the evidence of each (kind, run); whether any was. `node` reports it: the run's own node
    when ``None``, the other one for a `conflicting_copy`. Two go in one manifest of `node`.

    Each piece put there is added to `driver.planted`; one a forged `hello` carries, as that is sent."""
    for kind, _ in plants:
        if kind not in scheduling.INJECTIONS:
            raise ValueError(f"not an injectable kind: {kind!r}")
    catalogue = driver.observer.catalogue()
    stopped = bool(catalogue.stop)
    if len(plants) == 1:
        kind, run = plants[0]
        if kind in FRAMES or kind in REAL:
            told = FRAME if kind in FRAMES else FOUND
            teller = _frame(driver, kind, run) if told == FRAME else await _really(driver, kind, run, node)
            if teller is None:
                return False
            driver.planted.append(Planted(kind, run, teller, told, stopped))
            return True

    if node is None:
        current = _current(catalogue, plants[0][1])
        node = scheduling.NODES[0] if current is None else current[1]["node"]
        if plants[0][0] == "conflicting_copy":
            node = scheduling.other_node(node)
    plants = [(kind, run) for kind, run in plants if _allowed(catalogue, kind, run, node)]
    if not plants or driver.nodes[node].task is None:
        return False
    for kind, run in plants:
        if kind in LOGGED:
            await driver.nodes[node].store.log_evidence(LOGGED[kind], _body(catalogue, kind, run, node))
            driver.planted.append(Planted(kind, run, node, FOUND, stopped))
    forged = [(kind, run) for kind, run in plants if kind not in LOGGED]
    if forged:
        driver.plants[node] = forged
    await relink(driver, node)
    return True


async def tell_again(driver: Any, plants: Sequence[Planted]) -> None:
    """Have the controller told once more of `plants`, which it lost with the delivery it died in: the
    worker of their node dials again, and what is forged is forged anew."""
    for node in dict.fromkeys(one.node for one in plants):
        mine = [one for one in plants if one.node == node]
        if forged := [(one.kind, one.run) for one in mine if one.told == HELLO]:
            driver.plants[node] = forged
        await relink(driver, node)
        for one in mine:
            if one.told == FRAME and (teller := _frame(driver, one.kind, one.run)) is not None:
                stopped = bool(driver.observer.catalogue().stop)
                driver.planted.append(Planted(one.kind, one.run, teller, FRAME, stopped))
