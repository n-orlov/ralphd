"""Everything in a run that waits for its supervisor (v0.46 R4.6).

`waiting` is the one function that lists it: the park, the open petitions, the
refused rulings and the deferred tasks that need their operator. The engine
reminds about that list, and `ralphctl status`, `watch` and `runs` show it.
It reads records alone, so it works on a run whose engine is gone
(`waiting_in`).

Each entry is a dict:

- `kind`: `park`, `petition`, `ruling` or `deferral`;
- `id`: the question's id, the petition's, the ruling's file, the task's;
- `tasks`: the ids of the tasks it is about, empty when it is about none;
- `reason`: the word that the callbacks use for it (docs/cli.md);
- `since`: when it began to wait;
- `text`: what it is about, in the words of whoever asks;
- `commands`: the commands that answer it, complete but for `<...>`, which only
  the supervisor can write.

The records lie where the job can write, so a part with the wrong shape is left
out and never an error.
"""

from __future__ import annotations

import json
import re
import shlex
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from . import petitions, state

PARK, PETITION, RULING, DEFERRAL = "park", "petition", "ruling", "deferral"

# a run in one of these waits for nobody: what it holds open is taken up again
# by a `resume`
_OVER = (*state.TERMINAL_STATES, "finishing")

# the reason of a park: by `trigger` for findings, by `deadEndKind` for a dead
# end, else by `kind`
FINDINGS_PARKS = {"incurable": "incurable",
                  "reviewer_escalation": "reviewer_escalation",
                  "last_cure_pass": "last_cure_pass",
                  "cure_rounds_spent": "cure_ceiling"}
DEAD_END_PARKS = {"unreachable": "unreachable_tasks",
                  "no_selectable": "no_selectable_tasks",
                  "stagnation": "stagnation",
                  "plan_not_accepted": "plan_not_accepted",
                  "validation_exhausted": "validation_exhausted"}
OTHER_PARKS = {kind: kind for kind in ("secret", "petition_hold",
                                       "verified_unchanged")}


def listed(reasons: dict[str, str], value: Any) -> str:
    """The reason for `value`, or `other`: the value itself is never handed on."""
    return reasons.get(value, "other") if isinstance(value, str) else "other"


def park_reason(question: dict) -> str:
    kind = question.get("kind")
    if kind == "findings":
        return listed(FINDINGS_PARKS, question.get("trigger"))
    if kind == "dead_end":
        return listed(DEAD_END_PARKS, question.get("deadEndKind"))
    return listed(OTHER_PARKS, kind)


# -- a deferred task that needs its operator ------------------------------------

NEEDS_OPERATOR_FIELD = "deferredNeedsOperator"
# when the worker deferred a task that needs its operator
DEFERRED_AT_FIELD = "deferredAt"

# v0.45 D.1: the directories only an operator writes into. The match is on
# these three spellings, as text in a condition command: a relative name or a
# longer path that ends the same way does not count, because conditions run in
# the workspace.
_OPERATOR_PATH = re.compile(
    r"""(?:\A|(?<=[\s'"=;|&(]))"""
    r"(?:/run/ralphd/steering|/run/ralphd/rulings|/config/amendments)"
    r"""(?=\Z|[/\s'";|&)])""")


def names_operator_files(cmd: object) -> bool:
    """True when the condition command `cmd` names one of the directories an
    operator writes into."""
    return isinstance(cmd, str) and _OPERATOR_PATH.search(cmd) is not None


def operator_wait_reason(task: dict) -> str | None:
    """Why the wait for the deferred `task` needs an operator, or `None`. The
    first row that holds gives the reason."""
    if task.get(NEEDS_OPERATOR_FIELD) is True:
        return "declared"
    cond = task.get("deferredCondition")
    if isinstance(cond, dict) and names_operator_files(cond.get("cmd")):
        return "operator_files"
    return None


def is_deferred(task: dict) -> bool:
    """A pending task with a deferral, also one that only waits behind others."""
    return task.get("status", "pending") == "pending" and bool(
        task.get("deferredUntil") or isinstance(task.get("deferredBehind"), list))


# -- the list ---------------------------------------------------------------------

def amend_command(run_id: str, task_id: str | None,
                  petition: str | None = None) -> str:
    """The ruling on a task, or on a petition without one."""
    return (f"ralphctl amend {shlex.quote(run_id)} "
            + (shlex.quote(task_id) if task_id else "--wave")
            + ' "<new criteria>"'
            + (f" --petition {shlex.quote(petition)}" if petition else ""))


def _rows(holder: Any, key: str) -> list[dict]:
    rows = holder.get(key) if isinstance(holder, dict) else None
    return [r for r in rows if isinstance(r, dict)] if isinstance(
        rows, list) else []


def _one_line(text: Any) -> str:
    return " ".join(str(text or "").split())


def _park(status: dict, run: str) -> list[dict]:
    question = status.get("inputQuestion")
    if (status.get("state") != state.AWAITING_INPUT_STATE
            or not isinstance(question, dict)):
        return []
    held = [str(h.get("taskId")) for h in _rows(question, "heldTasks")]
    tasks = question.get("tasks")
    commands = [str(c["command"]) for c in _rows(question, "commands")
                if c.get("command")]
    if not commands and question.get("kind") == state.PETITION_HOLD_KIND:
        commands = [amend_command(run, tid) for tid in held]
    return [{
        "kind": PARK, "id": str(state.waiting_item_id(question)),
        "tasks": list(dict.fromkeys(
            [str(t) for t in tasks if t] if isinstance(tasks, list) else [])
            | dict.fromkeys(held)),
        "reason": park_reason(question), "since": question.get("parkedAt"),
        "text": _one_line(question.get("saw") or question.get("trigger")),
        "commands": commands or [
            f"ralphctl answer {shlex.quote(run)}"
            + (" --secret-handled" if question.get("kind") == "secret" else "")]}]


def _deferrals(status: dict, tasks: dict[str, dict], run: str) -> list[dict]:
    """The deferred tasks that need their operator, by the plan, and the wait
    that has gone on for 6 hours, which the engine notes in `operatorNeeded`."""
    noted = status.get("operatorNeeded")
    found = {str(w["taskId"]): (w.get("reason"), w.get("since"))
             for w in _rows(noted, "waits")
             if w.get("taskId") and w.get("waiting") is True}
    idle = noted.get("idle") if isinstance(noted, dict) else None
    if isinstance(idle, dict) and idle.get("taskId"):
        found.setdefault(str(idle["taskId"]), ("long_wait", idle.get("since")))
    # the plan decides where it names the task: the note can be older
    found = {tid: why for tid, why in found.items()
             if tid not in tasks or is_deferred(tasks[tid])}
    for tid, task in tasks.items():
        reason = operator_wait_reason(task) if is_deferred(task) else None
        if reason:
            found[tid] = (reason, task.get(DEFERRED_AT_FIELD)
                          or found.get(tid, (None, None))[1])
    return [{"kind": DEFERRAL, "id": tid, "tasks": [tid], "reason": str(reason),
             "since": since,
             "text": _one_line(tasks.get(tid, {}).get("deferredReason")),
             "commands": [f"ralphctl undefer {shlex.quote(run)} "
                          f"{shlex.quote(tid)}"]}
            for tid, (reason, since) in found.items()]


def waiting(status: dict, tasks_doc: dict, refused: list[dict],
            run_id: str) -> list[dict]:
    """What waits for the supervisor of the run `run_id`, the park first.
    `refused` are the events of its refused rulings without a next one
    (`state.outstanding_refused_rulings`)."""
    if status.get("state") in _OVER:
        return []
    tasks = {str(t["id"]): t for t in _rows(tasks_doc, "tasks") if t.get("id")}
    open_petitions = [p for p in _rows(tasks_doc, petitions.PETITIONS_KEY)
                      if p.get("id") and p.get("state") == petitions.PETITION_OPEN]
    of_task = {str(p["task"]): str(p["id"])
               for p in reversed(open_petitions) if p.get("task")}
    entries = _park(status, run_id)
    entries += [{
        "kind": PETITION, "id": str(p["id"]),
        "tasks": [str(p["task"])] if p.get("task") else [],
        "reason": "petition", "since": p.get("filedAt"),
        "text": _one_line(p.get("obligation")),
        "commands": [amend_command(
            run_id, str(p["task"]) if p.get("task") else None, str(p["id"]))]}
        for p in open_petitions]
    for ev in refused:
        file, tid = str(ev["file"]), str(ev.get("taskId"))
        entries.append({
            "kind": RULING, "id": file, "tasks": [tid],
            "reason": "ruling_refused", "since": ev.get("ts"),
            "text": _one_line(ev.get("reason")),
            # a task that left the plan takes no new ruling: the refused one
            # goes to a task of this plan
            "commands": [amend_command(run_id, tid, of_task.get(tid))
                         if tid in tasks or not tasks else
                         f"ralphctl amend {shlex.quote(run_id)} --repoint "
                         f'{int(file[:3])} --to "<task id>"']})
    entries += _deferrals(status, tasks, run_id)
    for entry in entries:       # an older engine did not note all of them
        entry["since"] = entry["since"] or status.get("startedAt")
    return entries


def waiting_in(run_root: Path, config_root: Path, run_id: str,
               status: dict) -> list[dict]:
    """`waiting` for a run directory, with or without an engine."""
    if status.get("state") in _OVER:
        return []
    return waiting(
        status, state.read_tasks_doc(run_root, persist=False).doc,
        state.outstanding_refused_rulings(run_root, config_root), run_id)


# how much of an entry's text one line quotes
_TEXT_CHARS = 1000


def described(entry: dict) -> str:
    """An entry in one line, without its time and its commands."""
    tasks = ", ".join(entry["tasks"])
    about = f"task{'s' if len(entry['tasks']) > 1 else ''} {tasks}"
    name = (about if entry["id"] == tasks else
            entry["id"] + (f" on {about}" if tasks else ""))
    text = entry["text"]
    if len(text) > _TEXT_CHARS:
        text = text[:_TEXT_CHARS] + "..."
    return f"{name} ({entry['reason']})" + (f": {text}" if text else "")


# how many bytes the ids in a reminder take: an event of a callback has to fit
# into a call (64 KiB) with the rest of it
_IDS_BYTES = 32 * 1024


def bounded_ids(ids: Iterable[str]) -> list[str]:
    """`ids`, or as many of the first ones as a callback takes."""
    kept: list[str] = []
    room = _IDS_BYTES
    for item in ids:
        room -= len(json.dumps(item)) + len(", ")
        if room < 0:
            break
        kept.append(item)
    return kept
