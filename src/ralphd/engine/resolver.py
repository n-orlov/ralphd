"""v0.41 B: the dead-end resolver hat -- what it is shown and what it may say.

The resolver is dispatched by the engine at a dead end (`engine/dead_end.py`
names the four kinds). It restructures the plan or asks; it never relaxes an
obligation. This module holds the pure parts:

- `build_context(...)`: the `## Dead end` block appended to `prompts/
  resolver.md`'s own text -- the kind, every task involved with its
  `successCriteria`, `dependsOn`, dependents, status history, every verify
  rejection `reason` and `tierLadderExhausted`, the open petitions, the
  plan's numbering and the budgets left. Everything it renders comes from
  its arguments (the task table, the event log, the petitions and the
  budgets); it never reads git or the workspace, so it assembles the same
  way in a workspace with no repository.
- `parse_reply(...)`: a reply checked against the one resolver contract
  (`transitions.RESOLVER_SCHEMA` through the single schema validator, plus
  `transitions.resolver_report_errors`): exactly one of `plan_edit`,
  `petition` or `escalate`.
- the numbering and budget helpers the applier (`LoopSupervisor`) and the
  prompt share.

Nothing here knows about CI, git, providers or hosts: the engine only shows
the resolver the plan and its own history.
"""

from __future__ import annotations

import copy
import hashlib
import re
from typing import Any, Iterable

from . import contract_enforcement, dead_end, state, transitions

HAT = "resolver"
PROMPT_NAME = "resolver"

# One event per verify rejection (`taskId`, `attempt`, `reason`): the task
# record keeps only the latest `validationNotes`, the resolver is shown all.
REJECTED_EVENT = "task.verify_rejected"
TASK_EVENT = "task"

# The `origin` a task a resolver edit inserted carries (the sibling of
# `state.TASK_ORIGIN_STEER`), and the `source` / `origin` its audit events name.
ORIGIN = "resolver"
RESOLVED_EVENT = "dead_end.resolved"
ESCALATED_EVENT = "dead_end.escalated"
ESCALATION_REASONS = ("resolver", "budget", "contract")

# Statuses a resolver may never write (Decision 7: they are earned, not set).
FORBIDDEN_STATUSES = ("validated", "completed", "done", "in-progress")

# `status.json`'s counters of resolver dispatches (written by the applier):
# `{"run": N, "tasks": {"<id>": N}}`.
BUDGET_STATUS_KEY = "deadEndResolutions"

_NUMERIC_ID = re.compile(r"^\d+$")


def next_task_id(tasks: Iterable[Any]) -> str:
    """The id a resolver edit's first inserted task takes: the plan's
    highest numeric id plus one, zero-padded to the widest numeric id the
    plan holds (three digits when it holds none). Non-numeric ids are
    ignored, and the count never restarts at `001`."""
    widest = 0
    highest = 0
    for task in tasks:
        tid = task.get("id") if isinstance(task, dict) else None
        if isinstance(tid, str) and _NUMERIC_ID.match(tid):
            highest = max(highest, int(tid))
            widest = max(widest, len(tid))
    return str(highest + 1).zfill(widest or 3)


def highest_numeric_id(tasks: Iterable[Any]) -> int:
    """The plan's highest numeric task id, 0 when it holds none."""
    best = 0
    for task in tasks:
        tid = task.get("id") if isinstance(task, dict) else None
        if isinstance(tid, str) and _NUMERIC_ID.match(tid):
            best = max(best, int(tid))
    return best


def budget_counters(status: dict | None) -> tuple[int, dict[str, int]]:
    """`(run count, {task id: count})` of resolver dispatches recorded in a
    status.json document; zeros when none is recorded (a 0.40 run dir)."""
    raw = (status or {}).get(BUDGET_STATUS_KEY)
    if not isinstance(raw, dict):
        return 0, {}
    run_count = raw.get("run")
    per_task = raw.get("tasks")
    return (run_count if isinstance(run_count, int) and run_count > 0 else 0,
            {str(k): v for k, v in per_task.items()
             if isinstance(v, int) and v > 0}
            if isinstance(per_task, dict) else {})


def budgets_left(run_limit: int, task_limit: int, status: dict | None,
                 task_ids: Iterable[str]) -> dict:
    """What is left of the two budgets for a dead end naming `task_ids`:
    `{"run": N, "perTask": {"<id>": N}}`, never negative. A dead end with a
    spent budget escalates without dispatching the resolver."""
    used_run, used_tasks = budget_counters(status)
    return {"run": max(0, run_limit - used_run),
            "perTask": {str(t): max(0, task_limit - used_tasks.get(str(t), 0))
                        for t in task_ids}}


def parse_reply(raw: str | None) -> tuple[dict | None, list[str]]:
    """A resolver reply as `(payload, errors)`; `errors` is empty iff the
    payload carries exactly one well-formed action. The same parse every
    other hat's reply goes through, with the resolver's own schema."""
    return contract_enforcement.parse_response(
        HAT, raw, extra_validate=transitions.resolver_report_errors,
        schema=transitions.RESOLVER_SCHEMA)


def action_of(payload: dict) -> str:
    """The one action key of a payload `parse_reply` accepted."""
    return next(a for a in transitions.RESOLVER_ACTIONS if a in payload)


# -- the prompt's `## Dead end` block ----------------------------------------


def dependents_of(tasks: list[dict], task_id: str) -> list[str]:
    """Ids of every task whose `dependsOn` names `task_id`, in plan order."""
    return [str(t["id"]) for t in tasks
            if isinstance(t, dict) and t.get("id") is not None
            and task_id in (t.get("dependsOn") or [])]


def status_history(events: Iterable[dict], task_id: str) -> list[str]:
    """`<ts> <old> -> <new>` for each recorded status change of the task, in
    order. Empty for a run dir that carries no such events."""
    out = []
    for ev in events:
        if ev.get("type") == TASK_EVENT and ev.get("taskId") == task_id:
            out.append(f"{ev.get('ts', '?')} {ev.get('oldStatus') or '(new)'}"
                       f" -> {ev.get('newStatus')}")
    return out


def rejection_reasons(events: Iterable[dict], task: dict) -> list[dict]:
    """Every verify rejection of the task as `{"attempt", "reason"}`, oldest
    first. A run dir recorded before the rejection events existed falls back
    to the task record's own latest `validationNotes`."""
    tid = task.get("id")
    out = [{"attempt": ev.get("attempt"), "reason": str(ev.get("reason") or "")}
           for ev in events
           if ev.get("type") == REJECTED_EVENT and ev.get("taskId") == tid]
    if not out and str(task.get("validationNotes") or "").strip():
        out.append({"attempt": task.get("validationAttempts"),
                    "reason": str(task["validationNotes"])})
    return out


def _fenced(text: str) -> str:
    fence = "```"
    while fence in text:
        fence += "`"
    return f"{fence}text\n{text}\n{fence}"


def _list(items: Iterable[Any]) -> str:
    items = [str(i) for i in items]
    return ", ".join(items) if items else "(none)"


def _task_section(task: dict, tasks: list[dict], events: list[dict]) -> str:
    tid = str(task.get("id"))
    lines = [f"\n### Task {tid}: {task.get('title') or '(untitled)'}\n",
             f"- status: {task.get('status')}",
             f"- failureKind: {task.get('failureKind') or '(none)'}",
             f"- validationAttempts: {task.get('validationAttempts', 0)}",
             f"- tierLadderExhausted: "
             f"{bool(task.get('tierLadderExhausted'))}",
             f"- dependsOn: {_list(task.get('dependsOn') or [])}",
             f"- dependents: {_list(dependents_of(tasks, tid))}",
             "- successCriteria (an obligation: you may not change it):",
             _fenced(str(task.get("successCriteria") or "")),
             "- status history:"]
    history = status_history(events, tid)
    if history:
        lines.extend(f"  - {h}" for h in history)
    else:
        lines.append("  - (no status change recorded)")
    lines.append("- verify rejection reasons (oldest first):")
    reasons = rejection_reasons(events, task)
    if reasons:
        for r in reasons:
            lines.append(f"  - attempt {r['attempt']}:")
            lines.append(_fenced(r["reason"]))
    else:
        lines.append("  - (none recorded)")
    return "\n".join(lines) + "\n"


def _petition_section(open_petitions: list[dict]) -> str:
    if not open_petitions:
        return "\n### Open petitions\n\n(none)\n"
    lines = ["\n### Open petitions\n"]
    for p in open_petitions:
        lines.append(f"- obligation: {p.get('obligation')}\n"
                     f"  type: {p.get('type')}\n"
                     f"  evidence: {p.get('evidence')}")
    return "\n".join(lines) + "\n"


def build_context(*, kind: str, task_ids: Iterable[str], tasks_doc: dict,
                  events: list[dict], open_petitions: list[dict],
                  approach: Any, run_limit: int, task_limit: int,
                  status: dict | None = None,
                  detail: dict | None = None) -> str:
    """The `## Dead end` block of the resolver's prompt, as Markdown.

    `kind` is one of `dead_end.DEAD_END_KINDS`; `task_ids` the tasks the
    dead end names; `tasks_doc` the parsed tasks.json; `events` the run's
    event log; `open_petitions` the petitions nobody has adjudicated;
    `status` the parsed status.json (the budgets' counters); `detail` any
    extra engine facts for the kind (rendered as `key: value` lines).
    """
    if kind not in dead_end.DEAD_END_KINDS:
        raise ValueError(f"unknown dead-end kind {kind!r}")
    tasks = [t for t in (tasks_doc.get("tasks") or []) if isinstance(t, dict)]
    ids = sorted({str(t) for t in task_ids})
    by_id = {str(t.get("id")): t for t in tasks}
    left = budgets_left(run_limit, task_limit, status, ids)
    parts = [
        "\n\n## Dead end\n",
        f"- kind: {kind}",
        f"- approach: {approach}",
        f"- tasks involved: {_list(ids)}",
    ]
    for key, value in sorted((detail or {}).items()):
        parts.append(f"- {key}: {value}")
    parts.append("\n### Tasks involved\n")
    parts.extend(_task_section(by_id[i], tasks, events) if i in by_id else
                 f"\n### Task {i}\n\n(not in the plan)\n" for i in ids)
    parts.append(_petition_section(open_petitions))
    parts.append(
        "\n### Plan numbering\n\n"
        f"- highest numeric task id: {highest_numeric_id(tasks):0>3}\n"
        f"- the first task you insert takes id `{next_task_id(tasks)}`, the "
        "next one the id after it, and so on (continue the plan's "
        "numbering; never restart at 001)\n"
        f"- every id in the plan: {_list(str(t.get('id')) for t in tasks)}\n")
    parts.append(
        "\n### Budgets left\n\n"
        f"- resolver dispatches left in this run: {left['run']} "
        f"(of {run_limit})\n"
        + "".join(f"- resolver dispatches left for task {t}: {n} "
                  f"(of {task_limit})\n"
                  for t, n in left["perTask"].items())
        + "- when either is spent the next dead end escalates to the "
          "operator without asking you\n")
    return "".join(parts)


# -- the plan edit: Decision 7's lint and the one-write apply ---------------


def _numbering_errors(insert_ids: list[str], tasks: list[dict]) -> list[str]:
    """Decision 8: the ids a resolver edit inserts are the plan's highest
    numeric id plus one, then the ids after it, never a restart."""
    first = next_task_id(tasks)
    width = len(first)
    start = int(first)
    want = [str(start + i).zfill(width) for i in range(len(insert_ids))]
    if sorted(insert_ids) == want:
        return []
    return [f"inserted task ids {insert_ids} do not continue the plan's "
            f"numbering: the plan's highest numeric id is "
            f"{highest_numeric_id(tasks):0>{width}}, so the inserted ids must "
            f"be exactly {want} (highest id + 1, then the ids after it)"]


def _graph_errors(tasks: list[dict], touched: set[str]) -> list[str]:
    """Edges of the edited plan: every edge of a touched task names a task of
    the plan and not itself, and no cycle runs through a touched task."""
    ids = {str(t["id"]) for t in tasks
           if isinstance(t, dict) and t.get("id") not in (None, "")}
    edges = {str(t["id"]): [str(d) for d in (t.get("dependsOn") or [])]
             for t in tasks
             if isinstance(t, dict) and t.get("id") not in (None, "")}
    errors = []
    for tid in sorted(touched):
        for dep in edges.get(tid, []):
            if dep == tid:
                errors.append(f"task {tid} depends on itself")
            elif dep not in ids:
                errors.append(f"task {tid} depends on {dep}, which is not in "
                              "the plan")
    for start in sorted(touched):
        stack, seen = list(edges.get(start, [])), set()
        while stack:
            node = stack.pop()
            if node == start:
                errors.append(f"task {start} is on a dependsOn cycle after "
                              "this edit")
                break
            if node in seen:
                continue
            seen.add(node)
            stack.extend(edges.get(node, []))
    return errors


def apply_plan_edit(plan_edit: dict, tasks_doc: dict, *,
                       vigilant: bool) -> tuple[dict, list[str]]:
    """Apply a well-formed `plan_edit` to `tasks_doc` IN PLACE and lint it
    against Decision 7. Returns `(summary, errors)`; `errors` empty means the
    edit is allowed and `tasks_doc` is the plan it produces. A caller that
    only wants the verdict passes a copy (`lint_plan_edit`); the applier
    passes a copy too and writes it back in one `write_tasks` call only when
    `errors` is empty, so a refused edit never touches `tasks.json`.

    Refused, as a whole: a change to an existing task's `successCriteria`; a
    status written through `task-update` (`validated`, `completed`, `done`
    and `in-progress` by name, every other status because `skip` is the only
    status move a resolver has); a `skip` of a task no task inserted in the
    same edit names in `supersedes`; a dependent of a skipped task whose
    `dependsOn` still names it or names no task that supersedes it; inserted
    ids that do not continue the plan's numbering; a dependency the edit
    breaks (an id the plan does not hold, a self-edge, a cycle).
    """
    errors: list[str] = []
    tasks = tasks_doc.setdefault("tasks", [])
    by_id = {str(t["id"]): t for t in tasks
             if isinstance(t, dict) and t.get("id") not in (None, "")}
    ops = plan_edit.get("operations") or []
    original = set(by_id)
    superseded_by: dict[str, list[str]] = {}
    insert_ids: list[str] = []
    touched: set[str] = set()
    inserted: list[str] = []
    updated: list[str] = []
    skipped: list[str] = []
    phases = state.plan_phase_ids(tasks_doc)
    before = {tid: [str(d) for d in t.get("dependsOn") or []]
              for tid, t in by_id.items()}

    # inserts first, so a skip / update can name a task the same edit adds
    for index, op in enumerate(ops):
        if op.get("op") != "task-insert":
            continue
        new = op["task"]
        tid = str(new["id"])
        where = f"plan_edit.operations[{index}]"
        if tid in by_id:
            errors.append(f"{where}: task id {tid} is already in the plan "
                          "(or inserted twice in this edit)")
            continue
        supersedes = [str(s) for s in new.get("supersedes") or []]
        for sid in supersedes:
            if sid not in original:
                errors.append(f"{where}: supersedes {sid}, which is not in "
                              "the plan")
            superseded_by.setdefault(sid, []).append(tid)
        task = {"id": tid, "title": new["title"],
                "successCriteria": new["successCriteria"],
                "dependsOn": [str(d) for d in new.get("dependsOn") or []],
                "status": "pending", "origin": ORIGIN}
        if supersedes:
            task["supersedes"] = supersedes
        donor = by_id.get(supersedes[0]) if supersedes else None
        for key in ("tier", "estimatedIterations"):
            if donor is not None and donor.get(key) is not None:
                task[key] = donor[key]
        task["criteriaFingerprint"] = hashlib.sha256(
            task["successCriteria"].encode("utf-8")).hexdigest()
        task["criteriaOfRecord"] = task["successCriteria"]
        if phases:
            own = (donor or {}).get("phase")
            gate_open = state.earliest_open_phase_id(tasks_doc)
            task["phase"] = own if own in phases and (
                (state.phase_entry(tasks_doc, own) or {}).get("gate")
                != state.PHASE_GATE_PASSED) else gate_open
        tasks.append(task)
        by_id[tid] = task
        insert_ids.append(tid)
        inserted.append(tid)
        touched.add(tid)
    if insert_ids:
        errors.extend(_numbering_errors(
            insert_ids, [t for t in tasks if str(t.get("id")) not in
                         set(insert_ids)]))

    for index, op in enumerate(ops):
        kind = op.get("op")
        where = f"plan_edit.operations[{index}]"
        if kind == "task-update":
            tid = str(op["taskId"])
            if tid not in original:
                errors.append(f"{where}: task {tid} is not in the plan")
                continue
            task = by_id[tid]
            changes = op["changes"]
            if "successCriteria" in changes:
                errors.append(
                    f"{where}: a resolver may not change task {tid}'s "
                    "successCriteria (an obligation); put a new criterion in "
                    "a task you insert")
            for key in ("id", "origin", "criteriaFingerprint",
                        "criteriaOfRecord"):
                if key in changes:
                    errors.append(f"{where}: a resolver may not change a "
                                  f"task's {key}")
            if "status" in changes:
                target = changes["status"]
                if target in FORBIDDEN_STATUSES:
                    errors.append(
                        f"{where}: a resolver may not set task {tid} to "
                        f"{target!r} ({', '.join(FORBIDDEN_STATUSES)} are "
                        "earned, never set)")
                else:
                    errors.append(
                        f"{where}: a task-update may not change a status "
                        f"({target!r} for task {tid}); `skip` is the only "
                        "status move a resolver has")
            if "dependsOn" in changes:
                if task.get("status") in state.TASK_CLAIMED_STATUSES:
                    errors.append(
                        f"{where}: " + state._depends_on_claimed_refusal(
                            tid, task.get("status")))
                elif not (isinstance(changes["dependsOn"], list)
                          and all(isinstance(d, str)
                                  for d in changes["dependsOn"])):
                    errors.append(f"{where}: dependsOn must be a list of "
                                  "task ids")
            if any(e.startswith(where + ":") for e in errors):
                continue
            for key, value in changes.items():
                task[key] = ([str(d) for d in value]
                             if key == "dependsOn" else value)
            updated.append(tid)
            if "dependsOn" in changes:
                touched.add(tid)
        elif kind == "skip":
            tid = str(op["taskId"])
            if tid not in original:
                errors.append(f"{where}: task {tid} is not in the plan")
                continue
            if tid not in superseded_by:
                errors.append(
                    f"{where}: task {tid} is skipped but no task inserted in "
                    "this edit names it in `supersedes`; a resolver may skip "
                    "only a task a same-edit insert supersedes")
                continue
            task = by_id[tid]
            current = task.get("status", "pending")
            refusal = state.task_status_change_refusal(
                current, "skipped", vigilant, source="steer",
                justification=op["justification"])
            if refusal:
                errors.append(f"{where}: task {tid} cannot be skipped from "
                              f"{current!r}: {refusal}")
                continue
            task["status"] = "skipped"
            note = op["justification"]
            if current != "failed" and str(task.get("notes") or "").strip():
                note = f"{task['notes']}{state._JUSTIFICATION_SEPARATOR}{note}"
            task["notes"] = note
            skipped.append(tid)

    skipped_set = set(skipped)
    for sid in skipped:
        replacements = set(superseded_by.get(sid, []))
        for task in tasks:
            tid = str(task.get("id"))
            if tid in skipped_set:
                continue
            deps = [str(d) for d in task.get("dependsOn") or []]
            if sid in deps:
                errors.append(
                    f"task {tid} still depends on skipped task {sid}: "
                    "re-point it (a task-update replacing "
                    f"{sid} with the task that supersedes it) in the same "
                    "edit")
            elif (sid in before.get(tid, [])
                  and not replacements & set(deps)):
                errors.append(
                    f"task {tid} depended on skipped task {sid} and no "
                    "longer names a task that supersedes it "
                    f"({', '.join(sorted(replacements))}): the obligation "
                    "would be dropped, not carried")
    errors.extend(_graph_errors(tasks, touched))
    return ({"inserted": inserted, "updated": updated, "skipped": skipped},
            errors)


def lint_plan_edit(plan_edit: dict, tasks_doc: dict, *,
                   vigilant: bool) -> list[str]:
    """Decision 7's errors for `plan_edit` against `tasks_doc`; empty when the
    edit may be applied. Never mutates `tasks_doc`."""
    return apply_plan_edit(plan_edit, copy.deepcopy(tasks_doc),
                           vigilant=vigilant)[1]


__all__ = ["HAT", "PROMPT_NAME", "REJECTED_EVENT", "BUDGET_STATUS_KEY",
           "next_task_id", "highest_numeric_id", "budget_counters",
           "budgets_left", "parse_reply", "apply_plan_edit", "lint_plan_edit",
           "ORIGIN", "RESOLVED_EVENT", "ESCALATED_EVENT", "action_of", "dependents_of",
           "status_history", "rejection_reasons", "build_context"]
