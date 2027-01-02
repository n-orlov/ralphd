"""Task 115 (#60, requirement C/F): the pure task-selection algorithm the
harness uses to decide WHICH task a worker iteration works on.

This module is deliberately inert on its own: `select_next_task()` is a pure
function over a plain task list, with no side effects and no knowledge of
`RunState`/`write_tasks()`. Task 116 is the wiring job -- calling this from
`loop.py`'s `_step_worker` BEFORE `run_iteration("worker")` is spawned, and
persisting the `in-progress` transition through the one designated writer
(`state.RunState.write_tasks`, see `tests/test_task_state_writer.py`) -- and,
in the same commit, retiring `worker.md`'s prose that currently asks the
AGENT to run this exact algorithm itself and write `tasks.json` directly
(fact 9; the harness applies, the agent no longer touches the state file).

The algorithm mirrors, byte-for-byte in its decision structure,
`worker.md`'s documented pick rule (the "## What to do" step 2 scheduler
prose) and `tests/stub-pi/pi`'s existing emulation of it
(`_TASK_SATISFIES_DEPENDENCY`/the candidates loop in the "Role: Worker"
branch) -- this is the ONE place that logic is decided in engine code,
rather than a third independent copy in a new location:

1. Any task at `validation-failed` -- the highest `priority` wins (missing
   `priority` counts as 0), ties broken by plan (list) order.
2. Otherwise any task at `in-progress` -- the highest `priority` wins (same
   default-0/list-order tie rule; a resumed, still-open claim, picking it
   again is idempotent).
3. Otherwise the pending-task scheduler: consider only `pending` tasks whose
   `dependsOn` entries (if the field is present at all) are ALL satisfied --
   `state.task_dependency_satisfied` (`TASK_DEPENDENCY_SATISFIED_STATUSES`
   plus a settled `petitioned` task, `settled`), the same rule
   `task_blocked_by()` uses, so a task whose dependency merely hasn't
   finished yet (not dead) is excluded from consideration exactly like a
   task whose dependency is dead, but for a different reason: it isn't
   accepted for cheating past the ordering, not marked doomed. Among the
   remaining candidates, the highest `priority` wins (a plain number;
   missing `priority` counts as 0); ties are broken by plain list order.
4. If nothing is viable at all, `None` -- callers keep today's behaviour for
   "nothing actionable" (task 116's problem, not this module's).

A plan with no `dependsOn`/`priority` field anywhere degenerates to exactly
"the first pending task in list order", same as `worker.md`'s prose promises
and the stub's emulation already behaves.

v0.20 task 021 (PRD requirement C.1, #156): step 3's candidate pool also
excludes any `pending` task carrying `deferredUntil` -- a worker's
`verdict: "deferred"` report moved it there deliberately, asking to be
reordered behind every runnable task. It is excluded unconditionally, the
same way a task with an unmet `dependsOn` is: never picked ahead of an
ordinary runnable task, and (for this function alone) never picked even
when it is the only `pending` task left -- resuming a deferred task once
nothing else is runnable is task 022's sleep mechanism, layered on top of
this function's `None` return, not a rule this function encodes itself.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from . import pre_review_gate, state
from .plan_ingestion import dependency_cycles
from .state import later_phase_ids, task_dependency_satisfied

# The three fields of a deferral that the plan's graph reads. Only `pending`
# tasks carry them.
DEFERRED_UNTIL_FIELD = "deferredUntil"
DEFERRED_BEHIND_FIELD = "deferredBehind"
DEFERRED_BEHIND_ADDED_FIELD = "deferredBehindAdded"


def pending_candidates(tasks: list, phases: list | None = None,
                       settled=()) -> list:
    """The full pool step 3 of `select_next_task` (below) considers --
    every `pending` task whose `dependsOn` entries are all satisfied and
    which does not carry `deferredUntil` -- in plan (list) order, WITHOUT
    collapsing it down to the single highest-priority pick.

    Task 002 (#278 B.1/B.4/B.7) split this pool out as its own pure
    function so a caller (`engine.loop.LoopSupervisor._step_worker`) can
    see how many genuinely runnable candidates the pending step actually
    has -- the router is only ever consulted when this list holds 2 or
    more entries -- without duplicating step 3's candidate-selection logic
    a second time. `select_next_task` itself is unaffected: it still
    returns exactly the same single deterministic pick as before this
    task, over exactly this same pool.

    PRD v0.37 requirement B.1: with `phases` (the tasks.json `phases` list),
    a task of a phase later than the open phase is never a candidate, however
    satisfied its `dependsOn` and however high its priority. Gating is this
    argument, never a synthetic `dependsOn` edge.
    """
    later_phases = later_phase_ids(phases)
    entries = [t for t in tasks if isinstance(t, dict)]
    status_by_id: dict[str, Any] = {
        str(t.get("id")): t.get("status", "pending")
        for t in entries if t.get("id") is not None
    }
    candidates = []
    for t in entries:
        if t.get("status", "pending") != "pending":
            continue
        # v0.20 task 021 (PRD requirement C.1, #156): a task carrying
        # `deferredUntil` (a worker's `verdict: "deferred"` report,
        # `LoopSupervisor._apply_worker_deferred_report`) has explicitly
        # asked to move BEHIND every runnable task -- excluded from the
        # ordinary candidate pool entirely, the same way an unmet
        # `dependsOn` excludes a task just below, but for a different
        # reason: it is not blocked, it was asked to wait. Whether it is
        # ever picked back up once nothing else is runnable is task 022's
        # sleep mechanism's business, not this pure function's.
        if t.get(DEFERRED_UNTIL_FIELD):
            continue
        if later_phases and t.get("phase") in later_phases:
            continue
        raw_deps = t.get("dependsOn")
        deps = raw_deps if isinstance(raw_deps, list) else []
        unmet = [dep for dep in deps
                 if not task_dependency_satisfied(
                     dep, status_by_id.get(str(dep)), settled)]
        if unmet:
            continue
        candidates.append(t)
    return candidates


def select_next_task(tasks: list, phases: list | None = None,
                     settled=()) -> dict | None:
    """Pick the next task a worker iteration should work on, or `None` if
    nothing is viable. `tasks` is the plain list from `tasks.json`'s
    `{"tasks": [...]}` doc -- pass `doc.get("tasks", [])` if you have the
    whole document. Non-dict entries are ignored (never crash on a
    malformed plan); a task with no `status` key defaults to `pending`,
    the same convention `state.task_blocked_by`/`task_is_actionable` use.

    Returns the SAME dict object passed in (never a copy), so a caller that
    mutates the returned task's `status` in place and re-serialises `tasks`
    persists the change -- exactly the shape `write_tasks()` callers need.

    PRD v0.37 requirement B.1: `phases` gates ONLY step 3 (the pending
    pool, see `pending_candidates`); the `validation-failed` and
    `in-progress` steps are not phase-gated, because a claimed task is
    work already under way.
    """
    entries = [t for t in tasks if isinstance(t, dict)]

    def _highest_priority_first(bucket: list) -> Any | None:
        """Highest `priority` wins (missing -> 0); ties keep list order.
        `enumerate` gives a stable secondary key so `max()` never needs to
        fall back to comparing the dicts themselves."""
        if not bucket:
            return None
        return max(enumerate(bucket),
                    key=lambda pair: (pair[1].get("priority", 0), -pair[0]))[1]

    validation_failed = [t for t in entries
                          if t.get("status") == "validation-failed"]
    if validation_failed:
        return _highest_priority_first(validation_failed)

    in_progress = [t for t in entries if t.get("status") == "in-progress"]
    if in_progress:
        return _highest_priority_first(in_progress)

    candidates = pending_candidates(entries, phases, settled)
    if not candidates:
        return None

    best_priority = max(c.get("priority", 0) for c in candidates)
    for c in candidates:
        if c.get("priority", 0) == best_priority:
            return c
    return None  # unreachable: candidates is non-empty and every c has a priority


# -- what runs next (v0.46 R4.1) ---------------------------------------------
STEP_EXHAUSTED = "validation_exhausted"
STEP_GATE = "pre_review_gate"
STEP_TASK = "task"
STEP_VERIFY = "verify"
STEP_REVIEW = "review"
STEP_POLL = "poll"
STEP_PARK = "park"
STEP_GRAPH_FAULT = "graph_fault"


@dataclass(frozen=True)
class Step:
    """What the engine does next. `kind` is one of the `STEP_*`; the other
    fields say about what:

    - `STEP_EXHAUSTED`: `tasks`, which used up their validation attempts and
      about which nobody was asked yet;
    - `STEP_TASK`: `task`, the one to hand to a worker;
    - `STEP_VERIFY`: `tasks`, which wait for their verifier;
    - `STEP_GATE`: the pre-review gate of a pass whose cures are done;
    - `STEP_REVIEW`: `phase`, the one to review, `None` for the final review;
    - `STEP_POLL`: `tasks`, the deferred ones that time or their condition can
      still release;
    - `STEP_PARK`: `petitioned` and `dead`, the tasks that everything open
      waits behind, and `behind`, what waits behind which of them;
    - `STEP_GRAPH_FAULT`: `fault`, as `graph_fault` describes it."""
    kind: str
    task: dict | None = None
    tasks: tuple[str, ...] = ()
    phase: str | None = None
    petitioned: tuple[str, ...] = ()
    dead: tuple[str, ...] = ()
    behind: dict[str, list[str]] = field(default_factory=dict)
    fault: dict | None = None

    @property
    def final_review(self) -> bool:
        return self.kind == STEP_REVIEW and self.phase is None

    @property
    def petition_hold(self) -> bool:
        """Whether a park is about its petitions: something waits behind them
        alone, or nothing waits at all."""
        return bool(self.petitioned) and not (self.behind and all(
            set(on) & set(self.dead) for on in self.behind.values()))


def next_step(tasks_doc: dict, *, settled=(), exhausted=(), gates=(),
              reviewing: str | None = None, unverified=()) -> Step:
    """What runs next, in the one order of v0.46 R4.1:

    1. a task that has just used up its validation attempts (`exhausted`);
    2. a runnable task, or a verification that is due (the project's own gate
       before a confirmation review is one, and comes before any task);
    3. a review of a phase or of the whole plan that is due, which none is
       while it waits for an open petition;
    4. a deferred task that its own time or condition can still release;
    5. everything open is petitioned, dead or behind such a task: a park;
    6. otherwise the task graph is at fault.

    Pure: `settled` are the settled `petitioned` tasks, `gates` the open
    pre-review gates as `state.plan_waits` reads them, `reviewing` a phase
    whose review a stopped engine had begun (it is begun again first),
    `unverified` the tasks whose verifier ended without a verdict after its
    retries: they hold up no final review, and are verified again when something
    else waits for them."""
    tasks = [t for t in tasks_doc.get("tasks") or [] if isinstance(t, dict)]
    phases = tasks_doc.get("phases")
    if exhausted:
        return Step(STEP_EXHAUSTED, tasks=tuple(sorted(exhausted)))
    if any(not gate["waits"] for gate in gates):
        return Step(STEP_GATE)
    petitioned, dead = state.blocking_task_ids(tasks, settled)
    if reviewing is not None and not gates and not any(
            t.get("phase") == reviewing and str(t.get("id")) in petitioned
            for t in tasks):
        return Step(STEP_REVIEW, phase=reviewing)
    task = select_next_task(held_back(tasks, gates), phases, settled=settled)
    if task is not None:
        return Step(STEP_TASK, task=task)
    claimed = tuple(str(t["id"]) for t in claimed_tasks(tasks_doc, gates))
    if set(claimed) - set(unverified):
        return Step(STEP_VERIFY, tasks=claimed)

    tasks = released_view(tasks)
    waits = state.plan_waits(tasks, settled=settled, phases=phases,
                             gates=gates)
    open_phase = state.earliest_open_phase_id(tasks_doc)
    if waits.get(state.phase_gate_node(str(open_phase))) == []:
        return Step(STEP_REVIEW, phase=open_phase)
    if set(waits[state.FINAL_REVIEW_NODE]) <= set(claimed):
        return Step(STEP_REVIEW)
    if claimed:
        return Step(STEP_VERIFY, tasks=claimed)
    polled = tuple(str(t["id"]) for t in tasks if _has_own_release(t)
                   and waits.get(str(t.get("id"))) == [])
    if polled:
        return Step(STEP_POLL, tasks=polled)

    # a status the engine does not know: no hat moves the task
    dead += [str(t["id"]) for t in tasks if t.get("id") not in (None, "")
             and not state.task_is_terminal(t)
             and t.get("status", "pending") != "pending"]
    behind = state.waiting_behind(waits, {*petitioned, *dead})
    fault = graph_fault(tasks, waits)
    if fault is None or all(
            node in behind or node in dead for node in waits):
        roots = set(behind.get(state.FINAL_REVIEW_NODE, ()))
        ids = {str(t.get("id")) for t in tasks}
        return Step(
            STEP_PARK,
            petitioned=tuple(t for t in petitioned if t in roots),
            dead=tuple(t for t in dead if t in roots),
            behind={node: on for node, on in behind.items() if node in ids})
    return Step(STEP_GRAPH_FAULT, fault=fault)


def claimed_tasks(tasks_doc: dict, gates=()) -> list[dict]:
    """The tasks that claim to be done and wait for their verifier. The repair
    task of an open pre-review gate is checked by that gate's own rerun."""
    return [t for t in tasks_doc.get("tasks") or []
            if isinstance(t, dict) and t.get("id") not in (None, "")
            and t.get("status") == state.TASK_STATUS_AWAITING_VALIDATION
            and not (gates and pre_review_gate.is_repair_task(t))]


def held_back(tasks: list, gates) -> list:
    """`tasks` as the scheduler is given them: one that an open pre-review gate
    holds back has a status that no step selects and no dependency accepts."""
    held = {tid for gate in gates for tid in gate["holds"]}
    return [({**t, "status": "held-by-pre-review-gate"}
             if isinstance(t, dict) and str(t.get("id")) in held else t)
            for t in tasks]


def _has_own_release(task: dict) -> bool:
    return bool(task.get("status", "pending") == "pending"
                and task.get(DEFERRED_UNTIL_FIELD))


def released_view(tasks: list) -> list:
    """`tasks` as the plan's graph reads them: a task deferred behind others
    (`untilTasks`) that its own time or condition can release as well does not
    wait for them, so the edges that the deferral added are left out. Without
    such a release they stand, like every other `dependsOn`. Never mutates
    `tasks`."""
    out = []
    for t in tasks:
        added = t.get(DEFERRED_BEHIND_ADDED_FIELD) if isinstance(t, dict) else None
        if (isinstance(added, list) and _has_own_release(t)
                and isinstance(t.get(DEFERRED_BEHIND_FIELD), list)):
            t = {**t, "dependsOn": [d for d in t.get("dependsOn") or []
                                    if d not in added]}
        out.append(t)
    return out


def graph_fault(tasks: list, waits: dict[str, list[str]]) -> dict | None:
    """What makes a task graph unschedulable, in `waits` (`state.plan_waits`):
    a circle, which can run through a gate, or else a `dependsOn` that names no
    task; `None` when there is neither.

    `{"kind": "cycle", "cycleTaskIds", "cycleEdges", "dependentTaskIds"}` or
    `{"kind": "edge", "unresolvedTaskIds", "unresolvedEdges",
    "dependentTaskIds"}`, each edge as `{"from", "to"}` (a gate by the name it
    has in `waits`) and `dependentTaskIds` the tasks that wait behind the
    fault."""
    ids = {str(t["id"]) for t in tasks
           if isinstance(t, dict) and t.get("id") not in (None, "")}

    def payload(kind: str, prefix: str, faulty: set[str],
                edges: list[dict]) -> dict:
        behind = state.waiting_behind(waits, faulty)
        return {"kind": kind, f"{prefix}TaskIds": sorted(faulty & ids),
                f"{prefix}Edges": edges,
                "dependentTaskIds": sorted((behind.keys() & ids) - faulty)}

    cycles = dependency_cycles(
        [{"id": node, "dependsOn": on} for node, on in waits.items()])
    if cycles:
        return payload("cycle", "cycle", {n for c in cycles for n in c},
                       [{"from": a, "to": b}
                        for c in cycles for a, b in zip(c, c[1:])])
    edges = [{"from": tid, "to": dep} for tid in sorted(waits)
             if tid in ids for dep in waits[tid]
             if dep not in waits and dep not in ids]
    if not edges:
        return None
    return payload("edge", "unresolved", {e["from"] for e in edges}, edges)
