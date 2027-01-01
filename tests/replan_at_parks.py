"""A test-side stand-in for a supervisor who answers each findings park at once.

The engine waits at every park (PRD v0.46 R5.4). Many modules drive a rejection
through to its next approach for the sake of what happens around it, with nobody
in the test to answer. This releases their park as soon as it is raised: a
reviewer's escalation or a last-round question that still has a round cures, every other park
archives the approach and replans (`--cure-rounds 0`), or holds `exhausted` with
no approach left. A stalled approach (`stagnation`) does not park at all: it is
archived and replanned the same way. A module whose subject is the park does not use it
(`make_supervisor(..., replan_at_parks=False)`).
"""

from __future__ import annotations


def _cures(sup, question: dict) -> bool:
    approach = int(question["approach"])
    return (question["trigger"] in ("reviewer_escalation", "last_cure_pass")
            and sup._cure_rounds_allowed(approach)
            > sup._cure_rounds_used(approach)
            and all(f.get("curable") is True for f in question["findings"]))


def _release(sup, judge: str, guard: str) -> dict:
    question = sup.run.read_status()["inputQuestion"]
    sup.resume()
    sup._advance("paused", judge, guard)
    return question


def install_at_stalls(sup) -> None:
    """Only for a stalled approach: a module whose worker never finishes, and
    whose subject is something else, ends its worker step this way. The guard
    in the outcome is this stand-in's own label, not an edge of the table."""
    step_worker, park = sup._step_worker, sup._park_for_dead_end
    stalled: list[bool] = []

    def park_unless_stalled(kind, *args, **kw):
        if kind == "stagnation":
            stalled.append(True)
        else:
            park(kind, *args, **kw)

    async def step_worker_then_replan():
        outcome = await step_worker()
        if not stalled:
            return outcome
        stalled.clear()
        sup._archive_approach(sup._approach)
        return ("advance", "replan", "stagnation_exhausted")

    sup._park_for_dead_end = park_unless_stalled
    sup._step_worker = step_worker_then_replan


def install(sup) -> None:
    ladder = sup._run_rejection_ladder
    phase_park = sup._park_phase_gate

    def answering_ladder(judge, approach, findings_list, **kw):
        outcome = ladder(judge, approach, findings_list, **kw)
        if outcome is None or outcome[:2] != ("advance", "paused"):
            return outcome
        question = _release(sup, judge, "paused_resumed_verdict_gate"
                            if judge == "verdict_gate" else "paused_resumed")
        if _cures(sup, question):
            return sup._rejection_cure_outcome(judge, approach)
        return sup._archive_and_replan_outcome(
            judge, approach, kw.get("signature"))

    async def answering_phase_park(pid, judge, *args, **kw):
        await phase_park(pid, judge, *args, **kw)
        question = _release(sup, "worker", "paused_resumed_phase_gate")
        taken = await sup._take_phase_input_outcome(
            pid, judge, "cure" if _cures(sup, question) else "next_approach")
        return None if taken[:2] == ("advance", "worker") else taken

    install_at_stalls(sup)
    sup._run_rejection_ladder = answering_ladder
    sup._park_phase_gate = answering_phase_park
