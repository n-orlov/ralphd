"""Dead ends (v0.41 A): the five places a run cannot move on its own.

A *dead task* is `failed` or `skipped`; it never satisfies a `dependsOn`
edge. A *blocked task* is a non-terminal task with a dead task anywhere in
its transitive `dependsOn`. A dead end is exactly one of five kinds, each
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
  `answer` goes on without the task;
- `plan_not_accepted`: planning brought no acceptable plan within its bound
  (v0.46 R8.5), so there is no plan to repair or to archive. A bare `answer`
  plans again with a fresh bound.

Detection emits `dead_end.detected` (`kind`, `taskIds`, `approach`) and sets
`deadEnd` on status.json (`kind`, `tasks`, `approach`, `state`: `escalated`;
an engine before 0.46 also wrote `resolving`). `deadEnd` is absent when there
is none. This
module holds the pure parts (vocabulary, the payloads, the park's question);
`LoopSupervisor` owns the effects.
"""

from __future__ import annotations

import json
import shlex

from . import answer as answering

KIND_UNREACHABLE = "unreachable"
KIND_NO_SELECTABLE = "no_selectable"
KIND_STAGNATION = "stagnation"
KIND_VALIDATION_EXHAUSTED = "validation_exhausted"
KIND_PLAN_NOT_ACCEPTED = "plan_not_accepted"
DEAD_END_KINDS = (KIND_UNREACHABLE, KIND_NO_SELECTABLE, KIND_STAGNATION,
                  KIND_VALIDATION_EXHAUSTED, KIND_PLAN_NOT_ACCEPTED)

STATE_ESCALATED = "escalated"

STATUS_KEY = "deadEnd"
DETECTED_EVENT = "dead_end.detected"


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
    KIND_PLAN_NOT_ACCEPTED: (
        "planning brought no acceptable plan within its bound"),
}


def _ids(ids) -> str:
    return ", ".join(ids)


def _edge_text(edge: dict, by_id: dict) -> str:
    """One faulty edge of the plan. A circle can run through a gate, which has
    a name of several words where a task has its id."""
    source, target = edge["from"], edge["to"]
    if " " in source:
        return f"{source} waits for task {target}"
    if " " in target:
        return f"task {source} waits for {target}"
    return (f"task {source} depends on {target}"
            + ("" if target in by_id else " (not a task in the plan)"))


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


# how many bytes of its event the lint's findings take in each of the two fields
# that hold them: the callbacks read no line over 1 MiB, and JSON writes one
# character in up to twelve bytes
_FINDINGS_BYTES = 60_000


def _json_bytes(text: str) -> int:
    """What `text` takes inside a JSON string, as the event log writes it."""
    return len(json.dumps(text)) - 2


def _bounded_findings(findings: list[str]) -> list[str]:
    kept: list[str] = []
    room = _FINDINGS_BYTES
    for finding in findings:
        # beside the text: its quotes and comma, or its line break and dash
        room -= _json_bytes(finding) + 4
        if room < 0:
            break
        kept.append(finding)
    if findings and not kept:
        room, cut = _FINDINGS_BYTES, 0
        for char in findings[0]:
            room -= _json_bytes(char)
            if room < 0:
                break
            cut += 1
        kept = [findings[0][:cut] + "..."]
    if len(kept) < len(findings):
        kept.append(f"... and {len(findings) - len(kept)} more, in the last "
                    "`contract.violation` event of planning")
    return kept


def planning_question(run_id: str, *, rejected: int, cut: int, last_cut: str,
                      findings: list[str], plans: int) -> dict:
    """What `inputQuestion` says when planning brought no acceptable plan
    (`question` for the other kinds): `rejected` plans were sent back since
    the bound began, or the last `cut` sessions brought none; `plans` is how
    many a fresh bound allows. `planFindings` are those of the newest rejected
    plan."""
    saw = [_WHAT[KIND_PLAN_NOT_ACCEPTED]]
    if rejected:
        saw.append(f"{rejected} plan{'s were' if rejected > 1 else ' was'} "
                   "rejected")
    if cut:
        saw.append(f"the last {cut} planning session{'s' if cut > 1 else ''} "
                   f"brought no plan, the last one because it {last_cut}")
    kept = _bounded_findings(findings)
    answer = f"ralphctl answer {shlex.quote(run_id)}"
    commands = [
        {"command": answer,
         "effect": f"plan again with a fresh bound ({plans} "
                   f"plan{'s' if plans > 1 else ''}); planning is told the "
                   "findings, and reads a `ralphctl steer` sent before"},
        {"command": f"{answer} --note-file <file>",
         "effect": "the same, and planning is told what <file> says"}]
    text = "\n".join(
        [f"run {run_id} reached a dead end ({KIND_PLAN_NOT_ACCEPTED}): "
         f"{'; '.join(saw)}.",
         "Answer with:",
         *(f"  {c['command']}\n      {c['effect']}" for c in commands),
         *(["The newest findings:"] if kept else []),
         *(f"- {finding}" for finding in kept)])
    return {"deadEndKind": KIND_PLAN_NOT_ACCEPTED, "tasks": [],
            "waitingTasks": [], "deadTasks": [], "saw": "; ".join(saw),
            "planFindings": kept, "commands": commands, "text": text}


def question(kind: str, task_ids, run_id: str, tasks: list,
             waiting: dict[str, list[str]],
             gate_tasks: list[str] | None = None,
             edges: list[dict] | None = None, *,
             split_child: dict | None = None, approach: int = 1,
             open_findings: list[dict] | None = None,
             open_petitions: list[dict] | None = None) -> dict:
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
    `open_findings` and `open_petitions` are what a replan would close."""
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
    saw += [_edge_text(e, by_id) for e in edges]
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
        message = _steer_message(sorted(dead_ids) or ids, behind, dead_ids, {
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
        answering.replan_command(run_id, approach, open_findings or [],
                                 open_petitions))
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
