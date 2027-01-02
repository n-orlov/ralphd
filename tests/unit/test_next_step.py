"""What the engine does next (v0.46 R4.1): `scheduler.next_step` over the plan,
case by case, and the graph it follows (`state.plan_waits`)."""

from __future__ import annotations

import pytest

from ralphd.engine import scheduler, state

LATER = "2999-01-01T00:00:00Z"


def row(tid: str, status: str = "pending", *behind: str, **over) -> dict:
    return {"id": tid, "status": status, "dependsOn": list(behind), **over}


def phases(*gates: str) -> list[dict]:
    """Phases `p1`, `p2`, ... with these gates."""
    return [{"id": f"p{n}", "title": f"phase {n}", "gate": gate}
            for n, gate in enumerate(gates, 1)]


def deferred(tid: str, *behind: str, until_tasks=(), until=None) -> dict:
    """A task deferred to a time, behind other tasks, or both."""
    return row(tid, "pending", *behind, *until_tasks,
               **({"deferredUntil": until} if until else {}),
               **({"deferredBehind": list(until_tasks),
                   "deferredBehindAdded": list(until_tasks)}
                  if until_tasks else {}))


def gate(waits=(), holds=()) -> dict:
    return {"id": "a1-final-1", "waits": list(waits), "holds": set(holds)}


CLOSED = phases("closed", "closed")
PETITIONED = row("p", "petitioned")
DEAD = row("d", "failed")
CYCLE = [row("x", "pending", "y"), row("y", "pending", "x")]

# name: (tasks, what `next_step` is told beside them, the step it returns)
CASES = {
    # 1. a task that has just used up its attempts
    "exhausted, and others can run": (
        [DEAD, row("a")], {"exhausted": ["d"]},
        {"kind": scheduler.STEP_EXHAUSTED, "tasks": ("d",)}),
    "exhausted, and it is the last": (
        [row("a", "validated"), DEAD], {"exhausted": ["d"]},
        {"kind": scheduler.STEP_EXHAUSTED, "tasks": ("d",)}),
    "exhausted and answered, and others can run": (
        [DEAD, row("a")], {}, {"kind": scheduler.STEP_TASK, "task": "a"}),
    "exhausted and answered, and it is the last": (
        [row("a", "validated"), DEAD], {},
        {"kind": scheduler.STEP_REVIEW, "phase": None}),
    "exhausted and answered, and one waits behind it": (
        [DEAD, row("a", "pending", "d")], {},
        {"kind": scheduler.STEP_PARK, "dead": ("d",), "petitioned": (),
         "behind": {"a": ["d"]}}),

    # 2. a runnable task, or a verification that is due
    "a runnable task beside all that waits": (
        [PETITIONED, row("b", "pending", "p"), DEAD, row("c", "pending", "d"),
         deferred("e", until=LATER), *CYCLE, row("a")], {},
        {"kind": scheduler.STEP_TASK, "task": "a"}),
    "a runnable task before a review that is due": (
        [row("old", "pending", phase="p1"), row("b", "validated", phase="p2"),
         row("c", phase="p3")],
        {"phases": phases("passed", "closed", "closed")},
        {"kind": scheduler.STEP_TASK, "task": "old"}),
    "a verification beside all that waits": (
        [PETITIONED, row("b", "pending", "p"), deferred("e", until=LATER),
         *CYCLE, row("a", "awaiting-validation")], {},
        {"kind": scheduler.STEP_VERIFY, "tasks": ("a",)}),
    "the project's own gate before the work it holds back": (
        [row("cure", "validated"), row("s", "pending", sweep=True)],
        {"gates": [gate(holds="s")]}, {"kind": scheduler.STEP_GATE}),
    "a verifier that gave no verdict keeps no review back": (
        [row("a", "awaiting-validation")], {"unverified": {"a"}},
        {"kind": scheduler.STEP_REVIEW, "phase": None}),
    "a verifier that gave no verdict runs again for what waits behind it": (
        [row("a", "awaiting-validation"), row("b", "pending", "a")],
        {"unverified": {"a"}}, {"kind": scheduler.STEP_VERIFY, "tasks": ("a",)}),

    # 3. a review that is due and holds no open petition
    "the gate of a phase whose tasks have all ended": (
        [row("a", "validated", phase="p1"), row("d", "failed", phase="p1"),
         row("b", phase="p2")], {"phases": CLOSED},
        {"kind": scheduler.STEP_REVIEW, "phase": "p1"}),
    "a petition of a later phase holds no earlier gate": (
        [row("a", "validated", phase="p1"), row("p", "petitioned", phase="p2")],
        {"phases": CLOSED}, {"kind": scheduler.STEP_REVIEW, "phase": "p1"}),
    "a gate before a deferral that can still end": (
        [row("a", "validated", phase="p1"),
         deferred("b", until=LATER) | {"phase": "p2"}], {"phases": CLOSED},
        {"kind": scheduler.STEP_REVIEW, "phase": "p1"}),
    "a phase review that a stopped engine had begun": (
        [row("a", "validated", phase="p1"), row("b", phase="p2")],
        {"phases": phases("reviewing", "closed")},
        {"kind": scheduler.STEP_REVIEW, "phase": "p1"}),
    "a begun phase review, and a task of its phase can run": (
        [row("a", phase="p1"), row("b", phase="p2")],
        {"phases": phases("reviewing", "closed")},
        {"kind": scheduler.STEP_TASK, "task": "a"}),
    "a begun phase review that is due, and another task can run": (
        [row("old", phase="p1"), row("a", "validated", phase="p2"),
         row("b", phase="p3")],
        {"phases": phases("passed", "reviewing", "closed")},
        {"kind": scheduler.STEP_TASK, "task": "old"}),
    "a begun phase review that is due, and a verification is": (
        [row("old", "awaiting-validation", phase="p1"),
         row("a", "validated", phase="p2"), row("b", phase="p3")],
        {"phases": phases("passed", "reviewing", "closed")},
        {"kind": scheduler.STEP_VERIFY, "tasks": ("old",)}),
    "a begun phase review over an open petition": (
        [row("p", "petitioned", phase="p1"), row("b", phase="p2")],
        {"phases": phases("reviewing", "closed")},
        {"kind": scheduler.STEP_PARK, "petitioned": ("p",)}),
    "the last phase has no gate of its own": (
        [row("a", "validated", phase="p1"), row("b", "validated", phase="p2")],
        {"phases": phases("passed", "closed")},
        {"kind": scheduler.STEP_REVIEW, "phase": None}),
    "the final review": (
        [row("a", "validated"), row("b", "completed"), row("c", "superseded"),
         row("d", "skipped")], {}, {"kind": scheduler.STEP_REVIEW, "phase": None}),
    "a phase whose only task is petitioned": (
        [row("p", "petitioned", phase="p1"), row("b", phase="p2")],
        {"phases": CLOSED},
        {"kind": scheduler.STEP_PARK, "petitioned": ("p",), "dead": (),
         "behind": {"b": ["p"]}}),
    "the same once the petition is settled": (
        [row("p", "petitioned", phase="p1"), row("b", phase="p2")],
        {"phases": CLOSED, "settled": {"p"}},
        {"kind": scheduler.STEP_REVIEW, "phase": "p1"}),
    "a finished plan but for a petition": (
        [row("a", "validated"), PETITIONED], {},
        {"kind": scheduler.STEP_PARK, "petitioned": ("p",), "behind": {}}),

    # 4. a deferral that can still end by itself
    "a deferred task beside a petition and what is behind it": (
        [PETITIONED, row("b", "pending", "p"), deferred("e", until=LATER)], {},
        {"kind": scheduler.STEP_POLL, "tasks": ("e",)}),
    "deferred behind a petitioned task, with a time of its own": (
        [PETITIONED, deferred("e", until_tasks=["p"], until=LATER)], {},
        {"kind": scheduler.STEP_POLL, "tasks": ("e",)}),
    "a deferral whose end would free nothing": (
        [PETITIONED, deferred("e", "p", until=LATER)], {},
        {"kind": scheduler.STEP_PARK, "petitioned": ("p",),
         "behind": {"e": ["p"]}}),
    "a deferral before a circle elsewhere": (
        [*CYCLE, deferred("e", until=LATER)], {},
        {"kind": scheduler.STEP_POLL, "tasks": ("e",)}),

    # 5. everything open is petitioned, dead or behind such a task
    "deferred behind a petitioned task": (
        [PETITIONED, deferred("e", until_tasks=["p"])], {},
        {"kind": scheduler.STEP_PARK, "petitioned": ("p",),
         "behind": {"e": ["p"]}}),
    "a petitioned and a dead chain together": (
        [PETITIONED, row("b", "pending", "p"), row("b2", "pending", "b"),
         DEAD, row("c", "pending", "d"), row("c2", "pending", "c", "b")], {},
        {"kind": scheduler.STEP_PARK, "petitioned": ("p",), "dead": ("d",),
         "behind": {"b": ["p"], "b2": ["p"], "c": ["d"], "c2": ["d", "p"]}}),
    "a petitioned cure before the pre-review gate": (
        [row("a", "validated"), row("cure", "petitioned"),
         row("s", "pending", "a", sweep=True)],
        {"gates": [gate(["cure"], "s")]},
        {"kind": scheduler.STEP_PARK, "petitioned": ("cure",),
         "behind": {"s": ["cure"]}}),
    "a failed cure before the pre-review gate, and nothing else": (
        [row("a", "validated"), row("cure", "failed")],
        {"gates": [gate(["cure"])]},
        {"kind": scheduler.STEP_PARK, "petitioned": (), "dead": ("cure",),
         "behind": {}}),
    "a circle that is itself behind a petition": (
        [PETITIONED, row("x", "pending", "y", "p"), row("y", "pending", "x")],
        {}, {"kind": scheduler.STEP_PARK, "petitioned": ("p",),
             "behind": {"x": ["p"], "y": ["p"]}}),
    "a status that no hat moves": (
        [row("a", "nonsense"), row("b", "pending", "a")], {},
        {"kind": scheduler.STEP_PARK, "dead": ("a",), "behind": {"b": ["a"]}}),

    # 6. only then a graph fault
    "a circle": (CYCLE, {}, {
        "kind": scheduler.STEP_GRAPH_FAULT, "fault": {
            "kind": "cycle", "cycleTaskIds": ["x", "y"], "dependentTaskIds": [],
            "cycleEdges": [{"from": "x", "to": "y"}, {"from": "y", "to": "x"}]}}),
    "a circle beside a petition and a dead chain": (
        [PETITIONED, row("b", "pending", "p"), DEAD, row("c", "pending", "d"),
         *CYCLE], {}, {"kind": scheduler.STEP_GRAPH_FAULT}),
    "a dependency that is no task": (
        [row("a", "pending", "gone"), row("b", "pending", "a")], {},
        {"kind": scheduler.STEP_GRAPH_FAULT, "fault": {
            "kind": "edge", "unresolvedTaskIds": ["a"], "dependentTaskIds": ["b"],
            "unresolvedEdges": [{"from": "a", "to": "gone"}]}}),
    "a task deferred behind one of a later phase": (
        [deferred("a", until_tasks=["b"]) | {"phase": "p1"}, row("b", phase="p2")],
        {"phases": CLOSED}, {"kind": scheduler.STEP_GRAPH_FAULT, "fault": {
            "kind": "cycle", "cycleTaskIds": ["a", "b"], "dependentTaskIds": [],
            "cycleEdges": [
                {"from": "a", "to": "b"},
                {"from": "b", "to": "the gate of phase p1"},
                {"from": "the gate of phase p1", "to": "a"}]}}),
    "a cure that waits for work its gate holds back": (
        [row("cure", "pending", "s"), row("s", "pending", sweep=True)],
        {"gates": [gate(["cure"], "s")]},
        {"kind": scheduler.STEP_GRAPH_FAULT}),
}


@pytest.mark.parametrize("case", CASES)
def test_the_next_step(case):
    tasks, told, expected = CASES[case]
    told = dict(told)
    doc = {"tasks": tasks, **({"phases": told.pop("phases")}
                              if "phases" in told else {})}
    step = scheduler.next_step(doc, **told)
    seen = {key: getattr(step, key) for key in expected}
    if "task" in expected:
        seen["task"] = step.task["id"]
    assert seen == expected


def test_the_graph_follows_tasks_gates_and_deferrals_to_what_they_wait_behind():
    """Two levels of `dependsOn`, a closed phase gate, the hold of a pre-review
    gate and `untilTasks`, each on the way to one petition."""
    tasks = [
        row("p", "petitioned", phase="p1"),
        row("one", "pending", "p", phase="p1"),
        row("two", "pending", "one", phase="p1"),
        deferred("deferred", until_tasks=["two"]) | {"phase": "p1"},
        row("cure", "pending", "deferred", phase="p1"),
        row("held", phase="p1"),
        row("next", phase="p2"),
        row("last", phase="p3"),
        row("free", "validated", phase="p1")]
    step = scheduler.next_step(
        {"tasks": tasks, "phases": phases("closed", "closed", "closed")},
        gates=[gate(["cure"], ["held"])])

    assert step.kind == scheduler.STEP_PARK and step.petition_hold
    assert step.behind == {tid: ["p"] for tid in (
        "one", "two", "deferred", "cure", "held", "next", "last")}
    # the last phase is reached through both gates before it
    waits = state.plan_waits(tasks, phases=phases("closed", "closed", "closed"))
    assert waits["last"] == ["the gate of phase p2"]
    assert "the gate of phase p1" in waits["the gate of phase p2"]


@pytest.mark.parametrize("dead,petitions_hold", [
    (["c"], True),      # `b` waits behind the petition alone
    (["c", "b"], False)])
def test_a_park_over_petitions_and_dead_tasks_is_one_of_the_two(
        dead, petitions_hold):
    step = scheduler.next_step({"tasks": [
        PETITIONED, DEAD, *(row(tid, "pending", "p", *(["d"] if tid in dead else []))
                            for tid in ("b", "c"))]})
    assert step.kind == scheduler.STEP_PARK
    assert (step.petitioned, step.dead) == (("p",), ("d",))
    assert step.petition_hold is petitions_hold
