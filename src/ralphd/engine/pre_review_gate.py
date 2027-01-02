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
     "state": "pending" | "running" | "repair" | "passed" | "failed"
              | "replaced",
     "repairTaskId": "gate-repair-<pass id>",   # once the first run failed
     "rerunResult": {"exitStatus": .., "timedOut": .., "outputTail": ..},
                                    # a rerun that ended, until applied
     "exitStatus": 1, "timedOut": false, "outputTail": "..."}   # once ended

`pending` waits for the pass's surviving cure tasks and their replacements to
settle; `running` is the episode (a run stopped inside it finds it still
`running` and runs the gate again); `repair` is the first run having failed:
the engine inserted ONE repair task (`repair_task`, no review cure), the
record names it as `repairTaskId` and stays open until the worker completes
it, when the engine reruns the gate in place of verify (`running` again, now
carrying `repairTaskId`, so a stopped run reruns). Each step writes the
record before the plan: the first failure names `repairTaskId` before the
task lands (a resumed run inserts a task the plan lacks), and a rerun records
its `rerunResult` before the task's verdict and the end state are applied (a
resumed run applies that result and never runs the gate again).
`passed`/`failed` end the episode; `replaced` is a record a later pass of the same scope took over
before it ended.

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
STATE_REPAIR = "repair"
# The states in which a record still holds the pass's confirmation review.
OPEN_STATES = (STATE_PENDING, STATE_RUNNING, STATE_REPAIR)

# The optional key a repair task carries: the pass id of the record it
# repairs for. The engine's own marker -- nothing a hat can set.
REPAIR_KEY = "gateRepairFor"
REPAIR_ID_PREFIX = "gate-repair-"
# The record's key for a rerun's result between the rerun's end and the
# verdict it decides (`LoopSupervisor._finish_gate_rerun`).
RERUN_RESULT_KEY = "rerunResult"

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


def _links(task: dict) -> list[str]:
    """The ids `task` takes work over from: every entry of its `supersedes`
    (a replacement) and its `splitFrom` (a split child of that task)."""
    out = [str(s) for s in task.get("supersedes") or []
           if isinstance(task.get("supersedes"), list) and isinstance(s, str)]
    if isinstance(task.get("splitFrom"), str):
        out.append(task["splitFrom"])
    return out


def pass_lineage(tasks: list, entry: dict) -> list[dict]:
    """Every task, in plan order and whatever its status, that carries work
    of the pass: its cure tasks and, transitively, every task that replaces
    (`supersedes`) or is split from (`splitFrom`) one of them -- so a chain
    of replacements is followed through each link, a skipped or superseded
    middle link included. A later pass's cure and a retake take nothing over
    from this pass's cures and are never listed."""
    members = {str(t) for t in entry.get("cureTaskIds") or []}
    rows = [t for t in tasks if isinstance(t, dict) and t.get("id") is not None]
    grew = True
    while grew:
        grew = False
        for t in rows:
            tid = str(t["id"])
            if tid not in members and any(s in members for s in _links(t)):
                members.add(tid)
                grew = True
    return [t for t in rows if str(t["id"]) in members]


def surviving_tasks(tasks: list, entry: dict) -> list[dict]:
    """The pass's cure tasks that still stand, and every task that replaces
    one or is split from one (`pass_lineage`), in plan order. A task a
    replacement took over does not count -- one that is `superseded` (a
    forced split's parent: its children carry the work), or one ANY task of
    the lineage names in its `supersedes`, even a link that is itself skipped
    or superseded by now (a failed cure that was replaced stays `failed`,
    and the replacement of a replacement takes over the whole chain). A
    `skipped` task carries nothing and does not count either."""
    lineage = pass_lineage(tasks, entry)
    replaced = {str(s) for t in lineage
                for s in (t.get("supersedes") or [])
                if isinstance(t.get("supersedes"), list)}
    return [t for t in lineage
            if t.get("status") not in (state.TASK_STATUS_SUPERSEDED, "skipped")
            and str(t["id"]) not in replaced]


def waits_for(tasks: list, entry: dict, *, vigilant: bool,
              settled=()) -> list[str]:
    """The tasks that an open record still waits for, in plan order: its
    surviving cure tasks (and replacements) that are not `validated`
    (vigilant) or `completed` (otherwise); once the first run failed, the
    repair task until the worker is done with it, whatever its verifier would
    say, because the rerun of the gate checks it. A petitioned or failed one
    is waited for until a ruling settles it (`settled`) or a task replaces it.
    A reopened sweep and a retake are no cure of this pass and are not waited
    for."""
    done = ("validated",) if vigilant else ("completed", "validated")
    repair = entry.get("repairTaskId")
    if repair:
        entry = {"cureTaskIds": [str(repair)]}
        done = ("completed", "validated", state.TASK_STATUS_AWAITING_VALIDATION)
    return [str(t["id"]) for t in surviving_tasks(tasks, entry)
            if t.get("status") not in done and str(t["id"]) not in settled]


def open_findings(tasks: list, lineage_passes, *, approach: int,
                  vigilant: bool) -> list[dict]:
    """The findings of `approach` that have a cure which is not done yet, as
    `{"id": <cure task id>, "clause"}`. A finding whose cure was waived or
    skipped is not open."""
    cures = {str(cid): finding.get("clause")
             for entry in lineage_passes
             if isinstance(entry, dict) and entry.get("approach") == approach
             for cid, finding in (entry.get("findings") or {}).items()
             if isinstance(finding, dict)}
    return [{"id": cid, "clause": clause} for cid, clause in cures.items()
            if waits_for(tasks, {"cureTaskIds": [cid]}, vigilant=vigilant)]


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


def is_repair_task(task) -> bool:
    """True for the repair task a failed first gate run inserted."""
    return isinstance(task, dict) and isinstance(task.get(REPAIR_KEY), str)


def _failure_line(exit_status, timed_out: bool) -> str:
    if timed_out:
        return "timed out (no exit status)"
    if exit_status is None:
        return "failed (no exit status recorded)"
    return f"exit status {exit_status}"


def repair_task(pass_id: str, *, cmd: str, exit_status, timed_out: bool,
                output_tail: str, phase: str | None = None) -> dict:
    """The one repair task of a pass whose first gate run failed. It is no
    review cure (no `origin`, nothing in the lineage), asks the worker to make
    the gate pass, and carries the exit status and the last
    `OUTPUT_TAIL_CHARS` characters of the output in its description.
    `phase` is the phase it joins on a phased plan."""
    failure = _failure_line(exit_status, timed_out)
    task = {
        "id": f"{REPAIR_ID_PREFIX}{pass_id}",
        "title": "Make the pre-review gate pass",
        "successCriteria": (f"Running `{cmd}` in the workspace exits 0."),
        "description": (
            "The project's pre-review gate failed after a review cure pass, "
            "before the confirmation review. Make it pass: run the command "
            f"below in the workspace and fix what it reports, without "
            "weakening the gate or any test. The engine reruns the gate "
            "itself once you report this task complete.\n\n"
            f"- command: `{cmd}`\n- result: {failure}\n\n"
            f"Last {OUTPUT_TAIL_CHARS} characters of its output:\n\n"
            f"```\n{output_tail}\n```\n"),
        "status": "pending",
        "dependsOn": [],
        "tier": "normal",
        REPAIR_KEY: pass_id,
    }
    if phase is not None:
        task["phase"] = phase
    return task


def repair_note(exit_status, timed_out: bool, output_tail: str) -> str:
    """What a repair task's `notes` carries when the rerun did not pass."""
    return (f"The engine's rerun of the pre-review gate failed: "
            f"{_failure_line(exit_status, timed_out)}.\n{output_tail}")


def failed_for_review(gates, *, approach: int,
                      plan_phase: str | None) -> dict | None:
    """The newest record of this approach and scope when its episode ended
    in `failed`, else `None`: what the confirmation review is told."""
    if not isinstance(gates, dict):
        return None
    newest = None
    for entry in gates.values():
        if (isinstance(entry, dict) and entry.get("approach") == approach
                and entry.get("planPhase") == plan_phase
                and entry.get("state") != STATE_REPLACED):
            newest = entry
    if newest is not None and newest.get("state") == STATE_FAILED:
        return newest
    return None


def review_section(entry: dict) -> str:
    """The `## Pre-review gate failed` section of a confirmation review's
    prompt: the exit status and the last `OUTPUT_TAIL_CHARS` characters of
    the output of the gate's last run."""
    failure = _failure_line(entry.get("exitStatus"),
                            bool(entry.get("timedOut")))
    tail = str(entry.get("outputTail") or "")[-OUTPUT_TAIL_CHARS:]
    return ("\n## Pre-review gate failed\n\n"
            "The project's own gate ran before this review and did not pass "
            "(a repair was tried where one was possible). This is a "
            "mechanical failure to weigh like any other finding.\n\n"
            f"- result: {failure}\n\n"
            f"Last {OUTPUT_TAIL_CHARS} characters of its output:\n\n"
            f"```\n{tail}\n```\n")
