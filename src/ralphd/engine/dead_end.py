"""Dead ends (v0.41 A): the four places a run cannot move on its own.

A *dead task* is `failed` or `skipped`; it never satisfies a `dependsOn`
edge. A *blocked task* is a non-terminal task with a dead task anywhere in
its transitive `dependsOn`. A dead end is exactly one of four kinds, each
detected by the engine (never by a hat):

- `unreachable`: the worker loop is about to leave for review (no task is
  selectable and none is in progress) while at least one task is blocked;
- `no_selectable`: no task is selectable, none is blocked and non-terminal
  tasks remain (the dependency-graph fault: a cycle, an edge to nothing), for
  the second time in one approach -- the first replans it, uncharged, and is
  no dead end;
- `stagnation`: three iterations in a row made no progress, or a task split
  off another one used up its own progress budget. A bare `answer` goes on in
  the same approach with a fresh count, and gives that task one more budget;
- `validation_exhausted`: a task's validation attempts ran out and it became
  `failed`, whether or not anything depends on it. It parks once: a bare
  `answer` goes on without the task.

Detection emits `dead_end.detected` (`kind`, `taskIds`, `approach`) and sets
`deadEnd` on status.json (`kind`, `tasks`, `approach`, `state`: `escalated`;
an engine before 0.46 also wrote `resolving`). `deadEnd` is absent when there
is none. This
module holds the pure parts (vocabulary, the setting's validation, the
payloads, the park's question); `LoopSupervisor` owns the effects.
"""

from __future__ import annotations

import shlex

from . import answer as answering

KIND_UNREACHABLE = "unreachable"
KIND_NO_SELECTABLE = "no_selectable"
KIND_STAGNATION = "stagnation"
KIND_VALIDATION_EXHAUSTED = "validation_exhausted"
DEAD_END_KINDS = (KIND_UNREACHABLE, KIND_NO_SELECTABLE, KIND_STAGNATION,
                  KIND_VALIDATION_EXHAUSTED)

SETTING_RESOLVE = "resolve"
SETTING_PAUSE = "pause"
DEAD_END_SETTINGS = (SETTING_RESOLVE, SETTING_PAUSE)
DEFAULT_DEAD_END = SETTING_RESOLVE
# Where the recorded value came from (`job.yaml`'s `dead_end_source`).
DEAD_END_SOURCES = ("default", "template", "flag", "resume")

# Every kind parks in `awaiting_input` under either setting (v0.46): the
# setting is still read and recorded, and decides nothing.

STATE_ESCALATED = "escalated"

STATUS_KEY = "deadEnd"
DETECTED_EVENT = "dead_end.detected"


def validate_dead_end_setting(value) -> str:
    """The setting normalised, or `ValueError` naming the choices."""
    if value is None:
        return DEFAULT_DEAD_END
    text = str(value).strip().lower()
    if text not in DEAD_END_SETTINGS:
        raise ValueError(
            f"dead_end: {value!r} is not one of "
            f"{', '.join(DEAD_END_SETTINGS)}")
    return text


def record(kind: str, task_ids, approach, state: str) -> dict:
    """The `deadEnd` object status.json carries."""
    return {"kind": kind, "tasks": sorted(str(t) for t in task_ids),
            "approach": approach, "state": state}


_WHAT = {
    KIND_UNREACHABLE: (
        "the plan can no longer reach its end: a task failed or was "
        "skipped, and the tasks that depend on it can never run"),
    KIND_VALIDATION_EXHAUSTED: (
        "a task used up its validation attempts and is now failed"),
    KIND_NO_SELECTABLE: (
        "no task can be selected: the task graph cannot be scheduled, for "
        "the second time in this approach"),
    KIND_STAGNATION: "three iterations in a row made no progress",
}


def _ids(ids) -> str:
    return ", ".join(ids)


# how much of a verifier's last rejection the question quotes
_REJECTION_CHARS = 400


def _last_rejection(task: dict) -> str:
    """How often the verifier rejected `task`, and its last reason."""
    reason = " ".join(str(task.get("validationNotes") or "").split())
    if len(reason) > _REJECTION_CHARS:
        reason = reason[:_REJECTION_CHARS] + "..."
    attempts = task.get("validationAttempts")
    how_often = f"was rejected {attempts} times" if attempts else "was rejected"
    return (f"task {task['id']} {how_often}, the last time with: "
            f"{reason or '(no reason recorded)'}")


def _steer_message(task_ids: list[str], waiting: dict[str, list[str]],
                   dead_ids, depends_on: dict[str, list[str]]) -> str:
    """The plan edit a supervisor asks for: one clause for each waiting task
    with a dead task in its own `dependsOn` (the tasks further down the chain
    are freed with it)."""
    edits = []
    for tid in waiting:
        direct = [d for d in depends_on.get(tid, []) if d in dead_ids]
        if direct:
            edits.append(f"in dependsOn of task {tid} replace {_ids(direct)} "
                         "with <task id>, or drop it")
    if edits:
        return "Change the plan: " + "; ".join(edits)
    return (f"Change the plan: <what to change about task "
            f"{_ids(task_ids) or 'id'}>")


def question(kind: str, task_ids, run_id: str, tasks: list,
             waiting: dict[str, list[str]],
             gate_tasks: list[str] | None = None,
             edges: list[dict] | None = None, *,
             split_child: dict | None = None, approach: int = 1,
             open_findings: list[dict] | None = None) -> dict:
    """What `inputQuestion` says about a dead end, beside the fields every
    park has: the kind, the tasks (`waitingTasks`: what waits, and behind
    which dead tasks; `deadTasks`: with their status), what the engine saw
    (`saw`), the commands that answer it with the run's and the tasks' ids
    (`commands`: `command` and `effect`), and all of it as `text`.

    `waiting` maps each blocked task to the dead tasks it waits behind; those
    behind none of `task_ids` are left out. `gate_tasks` are the tasks a
    closed pre-review gate waits for, which no answer opens. `edges` are
    the faulty `dependsOn` edges of a graph fault (`from`, `to`).
    `split_child` is the part of a split task that used up its own progress
    budget (`id`, `splitFrom`, `used`, `budget`), when that is the stagnation.
    `open_findings` are the findings a replan would close."""
    ids = sorted(str(t) for t in task_ids)
    by_id = {str(t["id"]): t for t in tasks
             if isinstance(t, dict) and t.get("id") not in (None, "")}
    dead = [{"taskId": tid, "status": by_id[tid]["status"],
             **({"failureKind": by_id[tid]["failureKind"]}
                if by_id[tid].get("failureKind") else {})}
            for tid in ids
            if by_id.get(tid, {}).get("status") in ("failed", "skipped")]
    dead_ids = {d["taskId"] for d in dead}
    behind = {tid: kept for tid, roots in sorted(waiting.items())
              if (kept := [r for r in roots if r in dead_ids])}

    saw = [_WHAT.get(kind, "the run cannot move") if split_child is None else
           f"task {split_child['id']}, split from task "
           f"{split_child['splitFrom']}, used up its progress budget "
           f"({split_child['used']} of {split_child['budget']} iterations) and "
           "is not done; a part of a split task is not split again"]
    saw += [f"task {d['taskId']} is {d['status']}"
            + (f" ({d['failureKind']})" if d.get("failureKind") else "")
            for d in dead]
    if kind == KIND_VALIDATION_EXHAUSTED:
        saw += [_last_rejection(by_id[d["taskId"]]) for d in dead]
    saw += [f"task {tid} waits behind {_ids(roots)}"
            for tid, roots in behind.items()]
    edges = [{"from": str(e.get("from")), "to": str(e.get("to"))}
             for e in edges or []]
    saw += [f"task {e['from']} depends on {e['to']}"
            + ("" if e["to"] in by_id else " (not a task in the plan)")
            for e in edges]
    if kind == KIND_STAGNATION:
        if split_child is None:
            saw.append("tasks still open: " + (_ids(
                f"{tid} ({by_id.get(tid, {}).get('status', 'pending')})"
                for tid in ids) or "none"))
    elif not dead and not behind and not edges:
        saw.append(f"tasks involved: {_ids(ids) or '(none named)'}")
    if gate_tasks:
        saw.append(f"the pre-review gate stays closed until {_ids(gate_tasks)}"
                   " is settled or replaced")

    run = shlex.quote(run_id)
    commands = [
        {"command": f"ralphctl amend {run} {shlex.quote(d['taskId'])} "
                    "--reopen --file <file>",
         "effect": f"do task {d['taskId']} again with the criteria in <file>; "
                   "this releases the park, no `answer` is needed"}
        for d in dead if d["status"] == "failed"]
    if kind == KIND_VALIDATION_EXHAUSTED:
        on = (f"go on without {_ids(ids)}: what does not depend on it runs; "
              "then the run parks on what waits behind it, or is reviewed")
    elif kind == KIND_NO_SELECTABLE:
        on = ("replan this approach once more, under the same approach "
              "number; planning is told the faulty edges")
    elif kind == KIND_STAGNATION:
        on = ("go on in this approach, with a fresh count of iterations "
              "without progress")
        if split_child is not None:
            on = (f"give task {split_child['id']} one more progress budget of "
                  f"{split_child['budget']} iterations and {on}")
    else:
        message = _steer_message(ids, behind, dead_ids, {
            tid: [str(d) for d in by_id.get(tid, {}).get("dependsOn") or []]
            for tid in behind})
        commands.append(
            {"command": f"ralphctl steer {run} {shlex.quote(message)}",
             "effect": "ask for a plan edit; it is made once the park is "
                       "answered, so send the next command too"})
        on = ("the run re-reads the plan and goes on; a plan that is still "
              "stuck parks again")
    if gate_tasks:
        on += "; this does not open the pre-review gate"
    commands.append({"command": f"ralphctl answer {run}", "effect": on})
    commands.append(
        answering.replan_command(run_id, approach, open_findings or []))
    text = "\n".join(
        [f"run {run_id} reached a dead end ({kind}): {'; '.join(saw)}.",
         "Answer with:",
         *(f"  {c['command']}\n      {c['effect']}" for c in commands)])
    return {"deadEndKind": kind, "tasks": ids,
            "waitingTasks": [{"taskId": tid, "behind": roots}
                             for tid, roots in behind.items()],
            "deadTasks": dead, "saw": "; ".join(saw), "commands": commands,
            "text": text, **({"edges": edges} if edges else {}),
            **({"splitChild": split_child} if split_child else {})}
