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
# The `phase` event `_step_planning` emits as each planning pass starts
# (`phase: planning`), the uncharged same-approach replan of a graph fault
# included: the boundary between one plan and the next (`_failure_event`).
PHASE_EVENT = "phase"
PLANNING_PHASE = "planning"
# What the resolver reads from the event log: the prompt's task sections and
# the engine's own amendment check read the same types, so they judge the
# same failure.
CONTEXT_EVENT_TYPES = (TASK_EVENT, REJECTED_EVENT, PHASE_EVENT)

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


def failure_ts(events: Iterable[dict], task_id: str,
               approach: Any = None) -> str | None:
    """When the task last moved to `failed` (the `ts` of its latest `task`
    event naming that status, see `_failure_event`), or None when no such
    event is recorded (a 0.41 run dir, or a task that has not failed)."""
    ev = _failure_event(events, task_id, approach)
    return None if ev is None else str(ev["ts"])


def _ts_epoch(ts: Any) -> float | None:
    try:
        return state.parse_utc(str(ts))
    except (ValueError, TypeError):
        return None


def _failure_event(events: Iterable[dict], task_id: str,
                   approach: Any = None) -> dict | None:
    """The latest `task` event moving this INSTANCE of the task to `failed`
    (see `failure_ts`). A task id is not an identity across plans: a later
    plan -- another approach's, or the same approach's own uncharged replan
    after a graph fault -- may plan a different task under the same id, and
    an id's failure in a prior plan is not this task's failure. So a failure
    counts only when it

    - is stamped with the `approach` asked about (an event with no stamp, as
      a 0.41 run dir wrote them, is read as this approach, like an amendment
      is),
    - comes after the latest planning pass (`phase: planning`, emitted before
      the pass installs its plan, so every task of the plan in force was
      planned after it), whatever its approach: the engine records a reused
      id's move into the new plan as an ordinary `failed -> pending`, never
      as a creation, so the planning pass is what ends the old instance, and
    - comes after the latest event that created the id (`oldStatus` absent: a
      new task, such as a mid-plan insert), since an id created again starts
      a new instance whose history begins there; the creation event itself
      may be the failure. A creation event naming the very status the log
      last recorded for the id is not a creation but a re-log: a resumed
      process whose task diff started empty (as every one did before the
      engine seeded it from the log, `state.logged_task_statuses`) logged
      each task again, unchanged, as if new -- the old plan's failed task
      too, when it resumed into a planning pass and its first diff ran
      before the new plan was written. A re-log is neither a new instance
      nor a new failure: it does not move the instance's failure later, and
      after a planning pass it does not bring the old plan's failure back.
      A creation the steer insert tool recorded (`newInstance`) is never a
      re-log: a steer pass may delete a task and insert another under the
      same id, which the plan-diff alone logs as an ordinary
      `failed -> pending`, and the insert is where the new instance begins.

    Events are read in log order, which is the order they happened in."""
    found = None
    last = None              # the id's last logged status, across plans too
    for ev in events:
        if (ev.get("type") == PHASE_EVENT
                and ev.get("phase") == PLANNING_PHASE):
            found = None                       # a new plan: a new instance
            continue
        if ev.get("type") != TASK_EVENT or ev.get("taskId") != task_id:
            continue
        if not ev.get("oldStatus"):
            if (last is not None and ev.get("newStatus") == last
                    and not ev.get("newInstance")):
                continue                       # a resume's re-log, unchanged
            found = None                       # a new instance of this id
        last = ev.get("newStatus")
        if (ev.get("newStatus") == "failed" and ev.get("ts")
                and (approach is None or ev.get("approach") is None
                     or ev["approach"] == approach)):
            found = ev
    return found


def recorded_after(entry: dict, failure: dict) -> bool:
    """Whether a ruling was recorded strictly AFTER the failure event. Both
    stamps are second-resolution `ts`, so when each also carries a usable
    sub-second `tsEpoch` (`state.precise_epoch`) those decide; otherwise the
    ruling must fall in a LATER second, because inside one second the order
    cannot be shown and a ruling that may predate the failure is never
    carried as authority over it."""
    fine_rec = state.precise_epoch(entry.get("ts"), entry.get("tsEpoch"))
    fine_fail = state.precise_epoch(failure.get("ts"), failure.get("tsEpoch"))
    if fine_rec is not None and fine_fail is not None:
        return fine_rec > fine_fail
    rec, failed = _ts_epoch(entry.get("ts")), _ts_epoch(failure.get("ts"))
    return rec is not None and failed is not None and rec > failed


def covering_amendment(task_id: str, events: Iterable[dict],
                       amendments: Iterable[dict] | None, approach: Any,
                       applied_reopens: Iterable[str] = ()) -> dict | None:
    """The operator's replacement ruling that covers a dead-end task: the
    LATEST `amendment_entries` entry whose structured `taskId` is the task, whose
    mode is a replacement (`replace`, or a `reopen` the engine applied), that was
    recorded in this approach (an entry stamped with another approach never
    covers; one with no stamp is read as this approach, like review does) and
    after the task's failure (`recorded_after`). A task with no recorded
    failure has nothing a ruling could post-date, so nothing covers it."""
    failure = _failure_event(events, task_id, approach)
    if failure is None or _ts_epoch(failure.get("ts")) is None:
        return None
    applied = set(applied_reopens)
    chosen = None
    for entry in amendments or []:
        if str(entry.get("taskId")) != task_id:
            continue
        mode = entry.get("mode")
        if mode == state.AMENDMENT_MODE_REOPEN:
            if str(entry.get("file")) not in applied:
                continue
        elif mode != state.AMENDMENT_MODE_REPLACE:
            continue
        if entry.get("approach") is not None and entry["approach"] != approach:
            continue
        if not recorded_after(entry, failure):
            continue
        chosen = entry
    return chosen


def covering_amendments(task_ids: Iterable[str], events: Iterable[dict],
                        amendments: Iterable[dict] | None, approach: Any,
                        applied_reopens: Iterable[str] = ()
                        ) -> dict[str, dict]:
    """`covering_amendment` for every task of a dead end that has one, keyed by
    task id."""
    events = list(events)
    amendments = list(amendments or [])
    applied = list(applied_reopens)
    out: dict[str, dict] = {}
    for tid in task_ids:
        entry = covering_amendment(str(tid), events, amendments, approach,
                                   applied)
        if entry is not None:
            out[str(tid)] = entry
    return out


def _ruling_section(entry: dict) -> list[str]:
    return [
        f"- operator ruling covering this task: `{entry.get('file')}` "
        f"(mode {entry.get('mode')}, recorded {entry.get('ts')}). A recorded "
        "ruling is authority, not a question: do not escalate or petition "
        "what it already decides. The text below is the criteria the operator "
        "ruled for this task; a successor you insert carries all of it:",
        _fenced(str(entry.get("text") or ""))]


def _fenced(text: str) -> str:
    fence = "```"
    while fence in text:
        fence += "`"
    return f"{fence}text\n{text}\n{fence}"


def _list(items: Iterable[Any]) -> str:
    items = [str(i) for i in items]
    return ", ".join(items) if items else "(none)"


def _task_section(task: dict, tasks: list[dict], events: list[dict],
                  ruling: dict | None = None) -> str:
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
    if ruling is not None:
        lines.extend(_ruling_section(ruling))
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
                  detail: dict | None = None,
                  amendments: list[dict] | None = None,
                  applied_reopens: Iterable[str] = ()) -> str:
    """The `## Dead end` block of the resolver's prompt, as Markdown.

    `kind` is one of `dead_end.DEAD_END_KINDS`; `task_ids` the tasks the
    dead end names; `tasks_doc` the parsed tasks.json; `events` the run's
    event log; `open_petitions` the petitions nobody has adjudicated;
    `status` the parsed status.json (the budgets' counters); `detail` any
    extra engine facts for the kind (rendered as `key: value` lines);
    `amendments` the operator's recorded rulings (`state.amendment_entries`),
    of which each task carries the one that covers it (`covering_amendment`).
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
    parts.extend(_task_section(
        by_id[i], tasks, events,
        covering_amendment(i, events, amendments, approach, applied_reopens))
        if i in by_id else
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
    # set-equal, never a string sort: `["999", "1000"]` continues a plan
    # whose highest id is 998, though `"1000"` sorts before `"999"`
    if len(set(insert_ids)) == len(insert_ids) and set(insert_ids) == set(want):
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
    `dependsOn` still names it or names no task that supersedes it (and,
    v0.43 A.6, a dependent the edit moves off an unskipped `failed` or
    `petitioned` task a same-edit insert supersedes onto no task that
    supersedes it); inserted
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
    before_status = {tid: t.get("status", "pending")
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

    # Every dependent of a skipped task is re-pointed, a dependent the same
    # edit also skips included: its own record must not keep naming a task
    # this edit kills, and its replacement inherits nothing from it.
    for sid in skipped:
        replacements = set(superseded_by.get(sid, []))
        for task in tasks:
            tid = str(task.get("id"))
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
    # PRD v0.43 A.6: the same rule for a `failed`/`petitioned` task a
    # same-edit insert supersedes but the edit leaves unskipped: a dependent
    # the edit moves off it must wait on a task that supersedes it, or it
    # would run before any replacement validates.
    for sid, successors in superseded_by.items():
        if (sid in skipped or before_status.get(sid) not in
                state.REPOINTABLE_DONOR_STATUSES):
            continue
        replacements = set(successors)
        for task in tasks:
            tid = str(task.get("id"))
            deps = [str(d) for d in task.get("dependsOn") or []]
            if (tid in original and sid in before.get(tid, [])
                    and sid not in deps and not replacements & set(deps)):
                errors.append(
                    f"task {tid} depended on {before_status[sid]} task {sid} "
                    "and no longer names a task that supersedes it "
                    f"({', '.join(sorted(replacements))}): the obligation "
                    "would be dropped, not carried")
    # PRD v0.43 A.6: several inserts superseding one `failed`/`petitioned`
    # task the edit does not skip are never re-pointed automatically (there
    # is no single successor to take its dependents), so the lint names
    # every dependent the edit leaves on it: the resolver re-points each
    # explicitly, onto whichever successor carries its obligation.
    for sid, successors in superseded_by.items():
        if (len(set(successors)) < 2 or sid in skipped
                or before_status.get(sid) not in
                state.REPOINTABLE_DONOR_STATUSES):
            continue
        left = [str(t.get("id")) for t in tasks
                if str(t.get("id")) in original and str(t.get("id")) != sid
                and sid in [str(d) for d in t.get("dependsOn") or []]]
        if left:
            errors.append(
                f"task(s) {', '.join(left)} still depend on "
                f"{before_status[sid]} task {sid}, which "
                f"{len(set(successors))} tasks inserted in this edit "
                f"supersede ({', '.join(sorted(set(successors)))}): several "
                "successors are never re-pointed automatically; re-point "
                "each dependent (a task-update replacing "
                f"{sid} with the successor that carries its obligation) in "
                "the same edit")
    # PRD v0.43 A.6: an edge the edit ADDS may not run forward onto a later
    # phase (the gate keeps that phase closed until the dependent's own phase
    # passes). Checked once every operation has applied, against both tasks'
    # FINAL phase assignments: a `phase` change in the same update, or in a
    # separate update before or after it, counts, for the engine's implicit
    # re-points and the resolver's explicit ones alike.
    if phases:
        replacement_of = {tid: sid for sid, succ in superseded_by.items()
                          for tid in succ}
        for tid in updated:
            task = by_id[tid]
            own = state._phase_index(tasks_doc, task.get("phase"))
            for edge in task.get("dependsOn") or []:
                if str(edge) in before.get(tid, []):
                    continue
                other = by_id.get(str(edge))
                theirs = state._phase_index(
                    tasks_doc, (other or {}).get("phase"))
                if own is not None and theirs is not None and theirs > own:
                    role = (f"replacement {edge} (of {replacement_of[edge]})"
                            if edge in replacement_of else f"task {edge}")
                    errors.append(
                        f"task {tid} (phase {task.get('phase')!r}) would "
                        f"depend on {role} in the later phase "
                        f"{other.get('phase')!r}")
    errors.extend(_graph_errors(tasks, touched))
    return ({"inserted": inserted, "updated": updated, "skipped": skipped},
            errors)


class _StagedRun:
    """A run directory whose `tasks.json` is held in memory: the steer tools
    read and write `doc`, and every event they emit is buffered in `events`.
    Every other attribute is the real run's. The caller writes `doc` back in
    ONE `write_tasks` call and replays `events` only when the whole edit
    landed, so a refused edit leaves `tasks.json` and `events.jsonl`
    untouched."""

    def __init__(self, run: Any, doc: dict):
        self._run = run
        self.doc = doc
        self.events: list[tuple[str, dict]] = []

    def read_tasks(self) -> dict:
        return copy.deepcopy(self.doc)

    def write_tasks(self, data: dict) -> None:
        self.doc = copy.deepcopy(data)

    def emit(self, event_type: str, **fields: Any) -> None:
        self.events.append((event_type, fields))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._run, name)


def _insert_order(ops: list[dict]) -> list[dict]:
    """The edit's inserts, each after every insert it depends on (the lint
    already refused a cycle), so the steer tool's edge check finds every
    same-edit dependency already in the plan."""
    inserts = [op for op in ops if op.get("op") == "task-insert"]
    ids = {str(op["task"]["id"]) for op in inserts}
    placed: set[str] = set()
    ordered: list[dict] = []
    while len(ordered) < len(inserts):
        progressed = False
        for op in inserts:
            tid = str(op["task"]["id"])
            if tid in placed:
                continue
            deps = {str(d) for d in op["task"].get("dependsOn") or []} & ids
            if deps <= placed:
                ordered.append(op)
                placed.add(tid)
                progressed = True
        if not progressed:                       # pragma: no cover - linted
            ordered.extend(op for op in inserts
                           if str(op["task"]["id"]) not in placed)
            break
    return ordered


def _graph_shape(doc: dict) -> dict[str, tuple[str, tuple[str, ...]]]:
    """Each task's status and dependency set, keyed by id. Row order is not
    part of the shape: the steer path stages inserts in dependency order,
    which may differ from the order the edit listed them in."""
    return {str(t.get("id")): (str(t.get("status", "pending")),
                               tuple(sorted({str(d) for d in
                                             t.get("dependsOn") or []})))
            for t in doc.get("tasks") or [] if isinstance(t, dict)}


def _in_order_of(doc: dict, reference: dict) -> None:
    """Reorder `doc`'s task rows in place to `reference`'s row order (the
    plan the lint approved, inserts in the order the edit listed them).
    Only called once both hold the same ids."""
    position = {str(t.get("id")): i for i, t in
                enumerate(reference.get("tasks") or []) if isinstance(t, dict)}
    doc["tasks"] = sorted(doc.get("tasks") or [],
                          key=lambda t: position[str(t.get("id"))])


def apply_through_steer(run: Any, plan_edit: dict, *, vigilant: bool
                        ) -> tuple[dict | None, dict, list[tuple[str, dict]],
                                   list[str]]:
    """Lint `plan_edit` against the plan as `run` holds it now, then apply it
    through the steer application path: the steer hat's own tool broker
    (`hat_tools.SteerToolBroker`, `source: resolver`) serves one
    `task-insert` per insert (in dependency order) and one `task-update` per
    update and per skip (`{"status": "skipped"}` with the skip's
    justification, through `state.apply_task_status_change`, which audits
    the move with the status the task really held), against a staged copy
    of `tasks.json`. Inserted tasks are then stamped `origin: resolver` with
    a criteria baseline.

    Returns `(doc, summary, events, errors)`. `errors` empty means `doc` is
    the plan to write in ONE `write_tasks` call and `events` (each
    `steer.tool_call` and `amendment_status_applied` carrying `origin:
    resolver`) the audit to replay after it; otherwise `doc` is `None` and
    nothing may be written. A steer tool that refuses an operation, or a
    staged plan whose ids, statuses or edges differ from the one the lint
    approved, is an error."""
    current = run.read_tasks()
    trial = copy.deepcopy(current)
    summary, errors = apply_plan_edit(plan_edit, trial, vigilant=vigilant)
    if errors:
        return None, summary, [], errors
    # imported here: hat_tools is the steer hat's broker module, and the
    # resolver needs it only on this one path
    from . import hat_tools

    staged = _StagedRun(run, copy.deepcopy(current))
    broker = hat_tools.SteerToolBroker(
        run=staged, vigilant=vigilant, source=ORIGIN,
        tools=frozenset({"task-insert", "task-update"}))
    trial_by_id = {str(t.get("id")): t for t in trial.get("tasks") or []
                   if isinstance(t, dict)}
    ops = plan_edit.get("operations") or []
    calls: list[tuple[str, str, dict]] = []
    for op in _insert_order(ops):
        planned = trial_by_id[str(op["task"]["id"])]
        task = {k: copy.deepcopy(planned[k]) for k in (
            "id", "title", "successCriteria", "dependsOn", "supersedes",
            "tier", "estimatedIterations", "phase") if k in planned}
        calls.append(("task-insert", "task-insert", {"task": task}))
    for op in ops:
        if op.get("op") == "task-update":
            calls.append(("task-update", "task-update",
                          {"taskId": str(op["taskId"]),
                           "changes": copy.deepcopy(op["changes"])}))
        elif op.get("op") == "skip":
            tid = str(op["taskId"])
            changes: dict = {"status": "skipped"}
            held = next((t for t in staged.doc.get("tasks") or []
                         if isinstance(t, dict) and str(t.get("id")) == tid),
                        {})
            if held.get("status") != "failed":
                # a failed task's applier writes the justification into
                # `notes`; any other skip appends it to the task's notes
                prior = str(held.get("notes") or "").strip()
                changes["notes"] = (
                    f"{held['notes']}{state._JUSTIFICATION_SEPARATOR}"
                    f"{op['justification']}" if prior
                    else op["justification"])
            calls.append(("skip", "task-update",
                          {"taskId": tid, "changes": changes,
                           "justification": op["justification"]}))
    for op_name, tool, args in calls:
        before = len(staged.events)
        record = broker.execute(tool, args)
        for name, fields in staged.events[before:]:
            if name in (hat_tools.EVENT_TOOL_CALL,
                        "amendment_status_applied"):
                fields["origin"] = ORIGIN
            if name == hat_tools.EVENT_TOOL_CALL:
                fields["op"] = op_name
        if not record.get("ok"):
            errors.append(f"the steer tool refused {op_name} "
                          f"{args.get('taskId') or args['task']['id']}: "
                          f"{record.get('error')}")
    doc = staged.doc
    inserted = set(summary["inserted"])
    for task in doc.get("tasks") or []:
        if isinstance(task, dict) and str(task.get("id")) in inserted:
            task["origin"] = ORIGIN
            task["criteriaFingerprint"] = hashlib.sha256(
                task["successCriteria"].encode("utf-8")).hexdigest()
            task["criteriaOfRecord"] = task["successCriteria"]
    if not errors and _graph_shape(doc) != _graph_shape(trial):
        errors.append("the steer application path produced a plan other "
                      "than the one the lint approved (an edge or a status "
                      "differs); nothing was written")
    if not errors:
        _in_order_of(doc, trial)
    if errors:
        return None, summary, [], errors
    return doc, summary, staged.events, []


def _squash(text: Any) -> str:
    return " ".join(str(text or "").split())


def amendment_backing(plan_edit: dict, covering: dict[str, dict],
                      tasks_doc: dict) -> tuple[list[dict], list[str]]:
    """v0.42 B.6: the engine's check of what a plan edit says about the
    operator rulings that cover the dead-end tasks (`covering`, task id ->
    `covering_amendment` entry), against the plan as it stands (`tasks_doc`).
    For each covered task:

    - every successor the edit inserts for it (a `task-insert` naming it in
      `supersedes`) must carry the ruling's text in full (whitespace-
      insensitive) in its own `successCriteria`: a successor that drops it is
      not amendment-backed, whichever other successor carries it, because a
      dependent may be re-pointed onto that one alone;
    - every dependent the edit re-points off it (a `task-update` whose new
      `dependsOn` no longer names it, where the plan's did) must name at least
      one successor that carries the ruling: the replacement the dependent
      actually waits on is the one that must hold the ruled criteria.

    Returns `(backed, errors)`; `errors` holds one message per breach, and an
    edit with any is refused. `backed` lists one identity record per covered
    task whose successors all carry the ruling: `taskId`, `file`, `mode`,
    `ts`, `successor` (the first carrying successor's id) and `successors`
    (every one). A covered task the edit neither inserts a successor for nor
    re-points a dependent off is neither backed nor refused. Never mutates its
    arguments and decides no task status."""
    ops = [op for op in plan_edit.get("operations") or []
           if isinstance(op, dict)]
    inserts = [op["task"] for op in ops if op.get("op") == "task-insert"
               and isinstance(op.get("task"), dict)]
    updates = [op for op in ops if op.get("op") == "task-update"
               and isinstance(op.get("changes"), dict)
               and isinstance(op["changes"].get("dependsOn"), list)]
    before = {str(t.get("id")): [str(d) for d in t.get("dependsOn") or []]
              for t in (tasks_doc or {}).get("tasks") or []
              if isinstance(t, dict)}
    backed: list[dict] = []
    errors: list[str] = []
    for tid in sorted(covering):
        entry = covering[tid]
        wanted = _squash(entry.get("text"))
        successors = [t for t in inserts
                      if tid in [str(s) for s in t.get("supersedes") or []]]
        carriers = [str(t.get("id")) for t in successors
                    if wanted and wanted in _squash(t.get("successCriteria"))]
        dropping = [str(t.get("id")) for t in successors
                    if str(t.get("id")) not in carriers]
        breached = False
        if dropping:
            breached = True
            errors.append(
                f"task {tid} is covered by the operator ruling "
                f"{entry.get('file')}, which is authority: every successor "
                "that supersedes it must carry that ruling's text in full in "
                f"its successCriteria; {', '.join(dropping)} does not")
        for op in updates:
            dep = str(op.get("taskId"))
            new = [str(d) for d in op["changes"]["dependsOn"]]
            if tid not in before.get(dep, []) or tid in new:
                continue
            if not set(carriers) & set(new):
                breached = True
                errors.append(
                    f"task {dep} is re-pointed off task {tid}, which the "
                    f"operator ruling {entry.get('file')} covers: its "
                    "dependsOn must name a successor that carries that "
                    "ruling's text in full; "
                    f"{', '.join(new) or 'its new dependsOn'} does not")
        if breached or not carriers:
            continue
        backed.append({"taskId": tid, "file": entry.get("file"),
                       "mode": entry.get("mode"), "ts": entry.get("ts"),
                       "successor": carriers[0], "successors": carriers})
    return backed, errors


def lint_plan_edit(plan_edit: dict, tasks_doc: dict, *,
                   vigilant: bool) -> list[str]:
    """Decision 7's errors for `plan_edit` against `tasks_doc`; empty when the
    edit may be applied. Never mutates `tasks_doc`."""
    return apply_plan_edit(plan_edit, copy.deepcopy(tasks_doc),
                           vigilant=vigilant)[1]


__all__ = ["HAT", "PROMPT_NAME", "REJECTED_EVENT", "BUDGET_STATUS_KEY",
           "next_task_id", "highest_numeric_id", "budget_counters",
           "budgets_left", "parse_reply", "apply_plan_edit", "lint_plan_edit",
           "apply_through_steer", "amendment_backing", "covering_amendments",
           "ORIGIN", "RESOLVED_EVENT", "ESCALATED_EVENT", "action_of", "dependents_of",
           "status_history", "rejection_reasons", "build_context"]
