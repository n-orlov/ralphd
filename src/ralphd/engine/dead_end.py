"""v0.41 A: dead ends -- the four places a run cannot move on its own.

A *dead task* is `failed` or `skipped`; it never satisfies a `dependsOn`
edge. A *blocked task* is a non-terminal task with a dead task anywhere in
its transitive `dependsOn`. A dead end is exactly one of four kinds, each
detected by the engine (never by a hat):

- `unreachable`: the worker loop is about to leave for review (no task is
  selectable and none is in progress) while at least one task is blocked;
- `no_selectable`: no task is selectable, none is blocked and non-terminal
  tasks remain (the dependency-graph fault: a cycle, an edge to nothing);
- `stagnation`: the no-progress stagnation guard fires;
- `validation_exhausted`: a task's validation attempts ran out and it became
  `failed`, whether or not anything depends on it yet.

Detection emits `dead_end.detected` (`kind`, `taskIds`, `approach`) and sets
`deadEnd` on status.json (`kind`, `tasks`, `approach`, `state`:
`resolving` | `escalated`). `deadEnd` is absent when there is none. This
module holds the pure parts (vocabulary, the setting's validation, the
payloads, the park question text); `LoopSupervisor` owns the effects.
"""

from __future__ import annotations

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

# Under `pause` these two kinds park in `awaiting_input` for the operator;
# the other two keep their 0.40 behaviour (the uncharged graph-fault replan,
# the archive-and-replan of a stalled approach).
PAUSE_PARKED_KINDS = (KIND_UNREACHABLE, KIND_VALIDATION_EXHAUSTED)

STATE_RESOLVING = "resolving"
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


def question_text(kind: str, task_ids, run_id: str) -> str:
    """The park question of a dead end: names the kind and the tasks."""
    ids = ", ".join(sorted(str(t) for t in task_ids)) or "(none named)"
    what = {
        KIND_UNREACHABLE: (
            "the plan can no longer reach its end: a task failed or was "
            "skipped, and the tasks that depend on it can never run"),
        KIND_VALIDATION_EXHAUSTED: (
            "a task used up its validation attempts and is now failed"),
        KIND_NO_SELECTABLE: "no task can be selected",
        KIND_STAGNATION: "the approach made no progress",
    }.get(kind, "the run cannot move")
    return (
        f"run {run_id} reached a dead end ({kind}): {what}. "
        f"Tasks involved: {ids}. Repair the plan (`ralphctl steer {run_id} "
        f"...` or an edit of those tasks), then run `ralphctl answer "
        f"{run_id}` so the run re-reads the plan; a plan that is still "
        "stuck parks again.")
