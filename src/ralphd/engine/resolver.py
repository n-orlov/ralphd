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

import re
from typing import Any, Iterable

from . import contract_enforcement, dead_end, transitions

HAT = "resolver"
PROMPT_NAME = "resolver"

# One event per verify rejection (`taskId`, `attempt`, `reason`): the task
# record keeps only the latest `validationNotes`, the resolver is shown all.
REJECTED_EVENT = "task.verify_rejected"
TASK_EVENT = "task"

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


__all__ = ["HAT", "PROMPT_NAME", "REJECTED_EVENT", "BUDGET_STATUS_KEY",
           "next_task_id", "highest_numeric_id", "budget_counters",
           "budgets_left", "parse_reply", "action_of", "dependents_of",
           "status_history", "rejection_reasons", "build_context"]
