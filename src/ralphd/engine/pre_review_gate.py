"""PRD v0.43 A.3: the pass-scoped state of the pre-review gate.

The project's own strict gate (`JobConfig.pre_review_gate_cmd`) runs once the
cure tasks of a granted cure pass of the final review, a phase review or the
peer verdict gate have settled, before the confirmation review is dispatched.
This module holds the pure parts: the per-pass record kept in status.json
(`preReviewGate`), the settlement test, and the redacted output tail. The
run itself (the command, the clock, the abort race, the events) is
`LoopSupervisor._run_pre_review_gate_if_due`.

One record per eligible pass, keyed by a pass id::

    {"approach": 2, "judge": "review" | "verdict_gate",
     "planPhase": "<phase id>" (phase passes only),
     "cureTaskIds": ["cure-01-01", ...],     # the pass's own cure tasks
                                             # (`pass_cure_task_ids`: never
                                             # a sweep, retake or record)
     "state": "pending" | "running" | "passed" | "failed" | "replaced",
     "exitStatus": 1, "timedOut": false, "outputTail": "..."}   # once ended

`pending` waits for the pass's surviving cure tasks and their replacements to
settle; `running` is the episode (a run stopped inside it finds it still
`running` and runs the gate again); `passed`/`failed` end it; `replaced` is a
record a later pass of the same scope took over before it ended.

A record also names, as `heldTaskIds` (only when there are any), the tasks the
pass's insertion reopened that are no cure of it -- a reopened sweep, a
retake, an evidence record and its steps. While a record is open those (and
every pending sweep task) are not selected, and no phase review or
confirmation review is dispatched: they run after the gate (`held_task_ids`).
"""

from __future__ import annotations

from . import redact, state

STATUS_KEY = "preReviewGate"

STATE_PENDING = "pending"
STATE_RUNNING = "running"
STATE_PASSED = "passed"
STATE_FAILED = "failed"
STATE_REPLACED = "replaced"
# The states in which a record still holds the pass's confirmation review.
OPEN_STATES = (STATE_PENDING, STATE_RUNNING)

EVENT_PASSED = "pre_review_gate.passed"
EVENT_FAILED = "pre_review_gate.failed"

# The most characters of a gate's output a record, an event or (later) a
# prompt carries.
OUTPUT_TAIL_CHARS = 4000


def output_tail(text: str) -> str:
    """The last `OUTPUT_TAIL_CHARS` characters of `text`, with every known
    secret value redacted FIRST (so a value the cut would split cannot leak a
    prefix of itself)."""
    return redact.scrub_text(text or "")[-OUTPUT_TAIL_CHARS:]


def _scope(entry: dict) -> tuple:
    return (entry.get("approach"), entry.get("planPhase"))


def register(gates: dict | None, *, approach: int, judge: str,
             plan_phase: str | None, cure_task_ids,
             held_task_ids=()) -> tuple[dict, str]:
    """`gates` (the current status map) with a fresh `pending` record for the
    pass whose cure tasks are `cure_task_ids`, and that record's pass id. A
    record of the same approach and scope that had not ended is `replaced`:
    the newer pass's confirmation review is the one the gate precedes."""
    out = {k: dict(v) for k, v in (gates or {}).items()
           if isinstance(v, dict)}
    probe = {"approach": approach, "planPhase": plan_phase}
    for entry in out.values():
        if _scope(entry) == _scope(probe) and entry.get("state") in OPEN_STATES:
            entry["state"] = STATE_REPLACED
    scope_name = plan_phase or "final"
    n = 1 + sum(1 for e in out.values() if _scope(e) == _scope(probe))
    pass_id = f"a{approach}-{scope_name}-{n}"
    while pass_id in out:
        n += 1
        pass_id = f"a{approach}-{scope_name}-{n}"
    entry = {"approach": approach, "judge": judge,
             "cureTaskIds": [str(t) for t in cure_task_ids],
             "state": STATE_PENDING}
    cures = frozenset(entry["cureTaskIds"])
    held = [str(t) for t in held_task_ids or [] if str(t) not in cures]
    if held:
        entry["heldTaskIds"] = list(dict.fromkeys(held))
    if plan_phase is not None:
        entry["planPhase"] = plan_phase
    out[pass_id] = entry
    return out, pass_id


def pass_cure_task_ids(inserted, lineage_passes, *, approach: int) -> list[str]:
    """The pass's own cure task ids among `inserted` (what `state.insert_cure_
    tasks` returned), in that order. That return also names every task the
    pass put back into motion -- a reopened sweep, a retake, a reopened
    evidence record and its verification steps -- and the gate must not wait
    for those: they run AFTER it. The cures are exactly the keys of the
    `findings` map of the pass's own `cure-lineage.json` entry (the newest
    granted entry of `approach` whose keys all appear in `inserted`), so the
    narrowing reads that entry and never guesses from a task's shape."""
    order = [str(t) for t in inserted or []]
    present = frozenset(order)
    for entry in reversed(list(lineage_passes or [])):
        if (not isinstance(entry, dict) or entry.get("approach") != approach
                or entry.get("kind", "granted") != "granted"):
            continue
        keys = entry.get("findings")
        if not isinstance(keys, dict) or not keys:
            continue
        cures = frozenset(str(k) for k in keys)
        if cures <= present:
            return [t for t in order if t in cures]
    return []


def surviving_tasks(tasks: list, entry: dict) -> list[dict]:
    """The pass's cure tasks that still stand, and every task that replaces
    one (its `supersedes` chain reaches a cure of this pass), in plan order.
    A task a replacement took over does not count -- one that is
    `superseded`, or one another listed task names in its `supersedes` (a
    failed cure a resolver replaced stays `failed`): its replacement carries
    the work. A `skipped` task carries nothing and does not count either. A
    later pass's cure and a retake are not this pass's, so they are never
    listed."""
    ids = frozenset(str(t) for t in entry.get("cureTaskIds") or [])
    listed = []
    for t in tasks:
        if not isinstance(t, dict) or t.get("id") is None:
            continue
        if t.get("status") in (state.TASK_STATUS_SUPERSEDED, "skipped"):
            continue
        if str(t["id"]) in ids or state.review_cure_supersedes_chain(
                tasks, t, ids) is not None:
            listed.append(t)
    replaced = {str(s) for t in listed
                for s in (t.get("supersedes") or [])
                if isinstance(t.get("supersedes"), list)}
    return [t for t in listed if str(t["id"]) not in replaced]


def settled(tasks: list, entry: dict, *, vigilant: bool) -> bool:
    """True when every surviving cure task of the pass (and replacement) is
    `validated` (vigilant) or `completed` (otherwise). A reopened sweep and a
    retake are no cure of this pass and are not waited for."""
    done = ("validated",) if vigilant else ("completed", "validated")
    return all(t.get("status") in done for t in surviving_tasks(tasks, entry))


def open_records(gates, *, approach: int) -> list[str]:
    """The pass ids of `approach`'s records that have not ended, in order."""
    if not isinstance(gates, dict):
        return []
    return [str(k) for k, v in gates.items()
            if isinstance(v, dict) and v.get("approach") == approach
            and v.get("state") in OPEN_STATES]


def held_task_ids(tasks: list, gates, *, approach: int) -> frozenset:
    """The `pending` tasks an open record of `approach` holds back from
    selection until its episode ends: the record's `heldTaskIds` (what its
    pass reopened that is no cure of it -- a sweep, a retake, an evidence
    record) and every sweep task. Empty when no record is open."""
    opened = open_records(gates, approach=approach)
    if not opened:
        return frozenset()
    named = {str(t) for pid in opened
             for t in (gates[pid].get("heldTaskIds") or [])}
    return frozenset(
        str(t["id"]) for t in tasks
        if isinstance(t, dict) and t.get("id") is not None
        and t.get("status", "pending") == "pending"
        and (str(t["id"]) in named or t.get("sweep") is True))
