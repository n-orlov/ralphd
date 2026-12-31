"""The relations that schema 3 adds to the start consistency check (PRD B.4), beside a1's and b1's.

:data:`TABLE` names them, each with the package whose writer is the first to write what it is about.
One that is not yet on is not checked; that package switches it on.

``queued_abort``
    P.8.8's form, the one exception to "a command and an ended run refer to an assignment": a run that
    ended while queued has an owner job that is no longer queued, and exactly one command binding
    without an assignment, made in the generation the run ended in, with its intent. No other run has
    such a binding. (The schema holds the rest of the form; ``pins`` refuses an assignment of such a
    run.)
``outage_cover``
    an outage, open or ended, covers only live epochs of its installation's assignments: a verdict takes
    its epoch out of every outage. An ended one still covers a live epoch, which may be due by it.
    That a live epoch without a link has an outage is **no** relation of the store: a start finds none
    after an ordinary crash, and opens it.
``settled_intent``
    the intent of a settled epoch has a disposition, that of a live one none; ``honoured`` goes with the
    outcome ``aborted``, and ``superseded`` names the verdict's own outcome.
``restricted_run``
    a restricted run has no live epoch.

Two of a1's relations get what only schema 3 has, checked from the start: under ``generations``, a run
ends and an installation is removed no earlier than it was made; under ``bindings``, an intent is that
of an abort, with its binding's run, assignment and epoch.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping
from typing import Any, NamedTuple

from ralphd.dist.protocol.causes import HOLD_CAUSES
from ralphd.dist.protocol.codec import canonical_dumps
from ralphd.dist.protocol.frames import ABORT_KIND
from ralphd.dist.store.schema3 import ABORTED_ANSWER


class Rule(NamedTuple):
    package: int  # the PRD's package that brings the first writer
    on: bool


TABLE: Mapping[str, Rule] = {
    "queued_abort": Rule(13, True),  # on: the exception and its form come together
    "outage_cover": Rule(15, False),
    "settled_intent": Rule(13, False),
    "restricted_run": Rule(17, False),
}
RELATIONS: tuple[str, ...] = tuple(TABLE)

# the tables of schema 3 whose rows carry a generation, and the generations a row may have beside its own
GENERATIONS: Mapping[str, str] = {"hold_resolutions": "generation"}
MARKS: Mapping[str, tuple[str, ...]] = {"nodes": ("removed_generation",), "runs": ("ended_generation",)}

Data = Mapping[str, list[dict[str, Any]]]
Found = Iterator[tuple[str, str]]  # (relation, detail)


def check(data: Data) -> Found:
    """Each violation of a relation of schema 3; `data` is every table's rows, their types checked."""
    yield from _order(data)
    yield from _intents_of_aborts(data)
    rules = {
        "queued_abort": _queued_abort,
        "outage_cover": _outage_cover,
        "settled_intent": _settled_intent,
        "restricted_run": _restricted_run,
    }
    for name, rule in rules.items():
        if TABLE[name].on:
            for detail in rule(data):
                yield name, detail


def permitted_under_a_hold(data: Data) -> Callable[[str, Mapping[str, Any]], bool]:
    """Whether a row of `table` may be written under a hold of its run (B.6): an abort's binding, and a
    verdict of P.10's rules 1 to 4. An assignment never, nor a holder's own outcome."""
    answered = {b["command_id"] for b in data["command_bindings"] if b["answer"] == ABORTED_ANSWER}
    aborted = {(i["run_id"], i["epoch"]) for i in data["intents"] if i["command_id"] in answered}
    held = {(h["run_id"], h["cause"]) for table in ("holds", "hold_resolutions") for h in data[table]}

    def permitted(table: str, row: Mapping[str, Any]) -> bool:
        if table == "command_bindings":
            return row["kind"] == ABORT_KIND
        if table != "verdicts":
            return False
        if row["cause"] in ("node_lost", "duplicate_copy"):  # rules 1 and 2
            return True
        if row["cause"] in HOLD_CAUSES:  # rule 4, with the cause of a hold of this run
            return (row["run_id"], row["cause"]) in held
        # rule 3: the holder answered an intent `aborted`, and no process was made (P.8.4). The outcome of
        # an engine that ran, `aborted` by its signal included, is the holder's own (rule 5)
        return (row["run_id"], row["epoch"]) in aborted and row["tuple_json"] == _never_started(row)

    return permitted


def _never_started(row: Mapping[str, Any]) -> str:
    """The one completion tuple of an abort that left no process, for the epoch of the verdict `row`."""
    of = {"assignment": row["assignment_id"], "epoch": row["epoch"]}
    return canonical_dumps({**of, "outcome": "aborted", "evidence": "cancelled", "final": 0}).decode()


def _order(data: Data) -> Found:
    for run in data["runs"]:
        if run["ended_generation"] is not None and run["ended_generation"] < run["created_generation"]:
            yield "generations", f"run {run['run_id']} ended before it was created"
    for node in data["nodes"]:
        if node["removed_generation"] is not None and node["removed_generation"] < node["registered_generation"]:
            yield "generations", f"installation {node['installation']} was removed before it was registered"


def _intents_of_aborts(data: Data) -> Found:
    bindings = {b["command_id"]: b for b in data["command_bindings"]}
    for intent in data["intents"]:
        binding = bindings.get(intent["command_id"])
        if binding is None:  # a foreign key: `references` names it
            continue
        of = ("run_id", "assignment_id", "epoch")
        if binding["kind"] != ABORT_KIND or any(binding[c] != intent[c] for c in of):
            yield "bindings", f"intent {intent['command_id']} is not that of an abort of its binding's epoch"


def _queued_abort(data: Data) -> Iterator[str]:
    free: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for binding in data["command_bindings"]:
        if binding["assignment_id"] is None:
            free[binding["run_id"]].append(binding)
    ended = {r["run_id"]: r for r in data["runs"] if r["ended"] is not None}
    for run_id in sorted(set(free) - set(ended)):
        yield f"run {run_id} did not end while queued, and a command of it names no assignment"
    queued = {q["job_id"] for q in data["queue"]}
    intents = {i["command_id"] for i in data["intents"] if i["assignment_id"] is None}
    for run_id, run in sorted(ended.items()):
        ident = f"run {run_id}, which ended while queued,"
        if run["owner_job"] in queued:  # that the job exists is a foreign key's: `references`
            yield f"{ident} still has its job {run['owner_job']} in the queue"
        if len(free[run_id]) != 1:
            yield f"{ident} has {len(free[run_id])} aborts without an assignment, not one"
            continue
        binding = free[run_id][0]
        if binding["bound_generation"] != run["ended_generation"]:
            yield f"{ident} ended at generation {run['ended_generation']}, not that of its abort"
        if binding["command_id"] not in intents:
            yield f"{ident} has no intent of its abort {binding['command_id']}"


def _epochs(data: Data) -> tuple[dict[tuple[str, int], dict[str, Any]], dict[tuple[str, int], dict[str, Any]]]:
    """The assignment and the verdict of each (run, epoch)."""
    assignments = {(a["run_id"], a["epoch"]): a for a in data["assignments"]}
    return assignments, {(v["run_id"], v["epoch"]): v for v in data["verdicts"]}


def _outage_cover(data: Data) -> Iterator[str]:
    assignments, verdicts = _epochs(data)
    outages = {o["outage_id"]: o for o in data["outages"]}
    for covered in data["outage_epochs"]:
        key = (covered["run_id"], covered["epoch"])
        outage, assignment = outages.get(covered["outage_id"]), assignments.get(key)
        if outage is None or assignment is None:  # `references` names it
            continue
        ident = f"outage {covered['outage_id']} covers run {key[0]} epoch {key[1]}"
        if assignment["installation"] != outage["installation"]:
            yield f"{ident}, which is not of its installation {outage['installation']}"
        elif key in verdicts:
            yield f"{ident}, which has its verdict"


def _settled_intent(data: Data) -> Iterator[str]:
    verdicts = _epochs(data)[1]
    for intent in data["intents"]:
        if intent["epoch"] is None:  # of a queued run: the schema holds it honoured
            continue
        verdict = verdicts.get((intent["run_id"], intent["epoch"]))
        disposition, ident = intent["disposition"], f"intent {intent['command_id']}"
        if verdict is None:
            if disposition is not None:
                yield f"{ident} is {disposition}, and its epoch has no verdict"
        elif disposition is None:
            yield f"{ident} has no disposition, and its epoch has a verdict"
        elif (disposition == "honoured") != (verdict["outcome"] == "aborted"):
            yield f"{ident} is {disposition}, and the verdict is {verdict['outcome']}"
        elif disposition == "superseded" and intent["outcome"] != verdict["outcome"]:
            yield f"{ident} was superseded by {intent['outcome']}, and the verdict is {verdict['outcome']}"


def _restricted_run(data: Data) -> Iterator[str]:
    assignments, verdicts = _epochs(data)
    restricted = {r["run_id"] for r in data["restrictions"] if r["cleared"] is None}
    for run_id, epoch in sorted(set(assignments) - set(verdicts)):
        if run_id in restricted:
            yield f"run {run_id} is restricted, and its epoch {epoch} is live"
