"""v0.38 B.2-B.4 (#320): the review state key holds on every edge into the
final judges, not only the petition-held one.

`tests/test_review_state_key.py` covers the key itself and the board shape.
This module covers the rest of B:

* one unchanged-key park test for each of the five `worker -> review` edges
  in `transitions.TABLE["worker"]` (`verdict_ready`, `blocked_with_failures`,
  `doomed_plan_unverifiable`, `petition_held_no_task_bound` and
  `unsatisfiable_and_nothing_left`): the worker takes the edge, the final
  review answers VERIFIED and defers to the worker, the same edge is taken
  again on the same HEAD and the same task statuses, and the review hat is
  not dispatched a second time -- the run parks `verified_unchanged`;
* the final peer verdict gate shares the key: a gate dispatch on the key its
  own earlier verdict already judged is held the same way;
* a phased plan's phase review is dispatched as before: the key applies to
  the final review and the final peer gate only.

Driven through the real `_step_worker` / `_step_review` / `_step_verdict_gate`
/ `_step_paused` with fake hats and a fake clock; nothing sleeps.
"""

from __future__ import annotations

import asyncio
import copy
import json

import pytest

from ralphd.engine import findings, transitions
from ralphd.engine.runner import IterationResult
from ralphd.engine.state import atomic_write_json
from tests.conftest import ScriptedRunner, attach_runner, make_supervisor
from tests.event_wait import scaled

FAKE_NOW = 1_800_000_000.0
HEAD = "a" * 40
BLOCKER = "steering task 099 is not terminal"

EDGES = ("verdict_ready", "blocked_with_failures", "doomed_plan_unverifiable",
         "petition_held_no_task_bound", "unsatisfiable_and_nothing_left")


def _ok(payload: dict) -> IterationResult:
    r = IterationResult(exit_code=0)
    r.final_text = json.dumps(payload)
    r.duration_s = 1.0
    r.usage = {"input": 1, "output": 1, "totalTokens": 2}
    return r


def _escalate(sup, prompt=""):
    """v0.41 B: under `resolve` the resolver sees an unreachable plan first;
    this one escalates, so the plan parks as it did before the resolver ran
    (`test_resolver_actions.py` covers the escalation itself)."""
    return _ok({"escalate": {"question": "cannot be replanned"}})


def _reply(**payload):
    return lambda sup, prompt="": _ok(payload)


def _bounded(coro):
    return asyncio.run(asyncio.wait_for(coro, scaled(30.0)))


def _task(tid, status, **extra):
    return {"id": tid, "title": f"task {tid}", "status": status,
            "successCriteria": f"criterion of {tid}", **extra}


def _supervisor(tmp_path, tasks, handlers, *, phases=None, **cfg):
    sup = make_supervisor(
        tmp_path / "run", run_id="review-state-key-edges", cfg_defaults=False,
        max_approaches=1, vigilant=False, on_complete="exit", iterations=60,
        route_task_selection=False,
        infra_retry_backoff_s=[0.0], infra_retry_backoff_max_s=0.0,
        infra_outage_budget_s=0.0, approach=1, tasks=tasks, **cfg)
    if phases is not None:
        atomic_write_json(sup.run.tasks_file, {
            "version": 1, "tasks": [dict(t) for t in tasks],
            "phases": phases})
    sup._now_epoch = lambda: FAKE_NOW          # the fake clock
    sup._workspace_head_sha = lambda: HEAD     # a fixed workspace HEAD
    runner = attach_runner(sup, ScriptedRunner({"resolver": [_escalate],
                                                **handlers}))
    return sup, runner


def _hold_terminal_success(sup):
    """Something outside the plan's own statuses still blocks terminal
    success (an unconsumed steering message, a steering-origin task): the
    shape that makes a VERIFIED defer to the worker."""
    sup._terminal_success_blockers = lambda: [BLOCKER]


# ---------------------------------------------------------------------------
# B.2: one unchanged-key park per `worker -> review` edge
# ---------------------------------------------------------------------------

def _verdict_ready():
    return ([_task("001", "in-progress")],
            [_reply(verdict="complete", task_id="001")])


def _blocked_with_failures():
    return ([_task("001", "failed")], [_reply(verdict="plan_complete")])


def _doomed_plan_unverifiable():
    return ([_task("001", "failed"),
             _task("002", "pending", dependsOn=["001"])],
            [_reply(verdict="no_verdict")])


def _petition_held_no_task_bound():
    return ([_task("001", "petitioned"),
             _task("002", "pending", dependsOn=["001"]),
             _task("003", "pending", dependsOn=["001"])],
            [_reply(verdict="no_verdict")])


def _unsatisfiable_and_nothing_left():
    return ([_task("001", "in-progress")],
            [_reply(verdict="unsatisfiable", task_id="001",
                    reason="cannot be met")])


SHAPES = {
    "verdict_ready": _verdict_ready,
    "blocked_with_failures": _blocked_with_failures,
    "doomed_plan_unverifiable": _doomed_plan_unverifiable,
    "petition_held_no_task_bound": _petition_held_no_task_bound,
    "unsatisfiable_and_nothing_left": _unsatisfiable_and_nothing_left,
}


@pytest.mark.parametrize("edge", EDGES)
def test_an_unchanged_review_state_key_parks_on_every_worker_to_review_edge(
        tmp_path, edge):
    # the edge list this module covers is the table's own: a
    # `worker -> review` edge added later is a missing case here
    assert {t.guard for t in transitions.TABLE["worker"]
            if t.target == "review"} == set(EDGES) == set(SHAPES)
    tasks, worker = SHAPES[edge]()
    sup, runner = _supervisor(
        tmp_path, tasks,
        {"worker": worker, "review": [_reply(verdict="verified")]})
    _hold_terminal_success(sup)
    seeded = copy.deepcopy(sup.run.read_tasks())

    if edge == "doomed_plan_unverifiable":
        # v0.41 A (SPEC §4.6): the edge stays declared but is no longer taken:
        # an unreachable plan is a dead end and never reaches the review (or
        # its state key). The node keeps its id (the shim guard freezes the
        # reference lists) and asserts the replacement: the worker parks the
        # dead end, and the review hat is never dispatched.
        class _Parked(Exception):
            pass

        async def parked():
            raise _Parked()

        sup._park_until_resumed = parked
        with pytest.raises(_Parked):
            _bounded(sup._step_worker())
        assert runner.calls.get("review", 0) == 0
        assert sup.run.read_status()["deadEnd"]["kind"] == "unreachable"
        return

    # first visit: the worker takes the edge, the review judges the state
    # and, with something still blocking terminal success, defers
    if edge == "petition_held_no_task_bound":
        # v0.38 A.5 rewrote this edge's first visit: a hold the engine cannot
        # settle parks `petition_hold` before any review, so this edge is
        # only taken for a hold on a state a deferred VERIFIED already
        # judged. The first judgement is therefore dispatched directly; the
        # second visit below is the edge itself (covered, for the first
        # visit's park, by tests/test_petition_hold_chain_and_unfiled.py).
        pass
    else:
        first = _bounded(sup._step_worker())
        assert first == ("advance", "review", edge)
    deferred = _bounded(sup._step_review())
    assert deferred[:2] == ("advance", "worker"), deferred
    assert runner.calls["review"] == 1
    worker_calls = runner.calls.get("worker", 0)

    # second visit: the plan stands exactly as it did when the worker took
    # the edge the first time (same HEAD, same task statuses)
    sup.run.write_tasks(copy.deepcopy(seeded))
    second = _bounded(sup._step_worker())
    assert second == ("advance", "review", edge)
    if edge == "petition_held_no_task_bound":
        assert runner.calls.get("worker", 0) == worker_calls, (
            "a hold on an already-judged state spends no no-task iteration")
    parked = _bounded(sup._step_review())

    assert parked == ("advance", "paused", "verified_unchanged")
    assert runner.calls["review"] == 1, "the review hat was not dispatched again"
    status = sup.run.read_status()
    assert status["state"] == "awaiting_input"
    assert status["pauseReason"] == "verified_unchanged"
    assert status["inputQuestion"]["kind"] == "verified_unchanged"
    assert status["inputQuestion"]["judge"] == "review"
    assert status["inputQuestion"]["reviewStateKey"]["head"] == HEAD


# ---------------------------------------------------------------------------
# B.3: the final peer verdict gate shares the key
# ---------------------------------------------------------------------------

def _mixed_gate_findings():
    return [
        {"severity": "blocking", "curable": True,
         "clause": "requirement B.3 curable clause (#320)",
         "evidence": "the peer gate found a fixable gap",
         "cured_when": "a cure task adds the missing behaviour"},
        {"severity": "blocking", "curable": False,
         "clause": "requirement B.3 incurable clause (#320)",
         "evidence": "an environment fact no cure task can change"},
    ]


def _gate_supervisor(tmp_path):
    sup, runner = _supervisor(
        tmp_path, [_task("001", "completed")],
        {"verdict_gate": [_reply(verdict="rejected",
                                 reason="one finding is incurable")]},
        peer_verdict_gate=True, operator_input_needed_pause=True)
    findings.write_findings_json(sup.run.verdict_gate_findings_json_file,
                                 _mixed_gate_findings())
    return sup, runner


async def _release_with_nothing_changed(sup):
    """`_step_paused` parked on a gate question, then the park released the
    way an unpause does: nothing changed."""
    async def released(*a, **k):
        return False
    sup._wait_for_answer_or_expiry = released
    return await sup._step_paused()


def test_the_final_peer_gate_is_not_dispatched_twice_on_an_unchanged_key(
        tmp_path):
    sup, runner = _gate_supervisor(tmp_path)

    # the gate's own earlier pass: it judged this state and parked the run
    first = _bounded(sup._step_verdict_gate())
    assert first[:2] == ("advance", "paused"), first
    assert runner.calls["verdict_gate"] == 1
    assert sup.run.read_status()["inputQuestion"]["judge"] == "verdict_gate"

    # released with nothing changed: the run re-enters the gate ...
    resumed = _bounded(_release_with_nothing_changed(sup))
    assert resumed == ("advance", "verdict_gate", "paused_resumed_verdict_gate")
    # ... which does not judge the same state twice
    held = _bounded(sup._step_verdict_gate())

    assert held == ("advance", "paused", "verified_unchanged")
    assert runner.calls["verdict_gate"] == 1, "the gate hat was not dispatched"
    status = sup.run.read_status()
    assert status["state"] == "awaiting_input"
    assert status["pauseReason"] == "verified_unchanged"
    question = status["inputQuestion"]
    assert question["kind"] == "verified_unchanged"
    assert question["judge"] == "verdict_gate"
    assert "peer verdict gate" in question["text"]
    assert question["reviewStateKey"]["head"] == HEAD


def test_an_answer_with_nothing_changed_re_parks_the_final_peer_gate(tmp_path):
    sup, runner = _gate_supervisor(tmp_path)
    _bounded(sup._step_verdict_gate())
    _bounded(_release_with_nothing_changed(sup))
    assert _bounded(sup._step_verdict_gate())[2] == "verified_unchanged"

    async def answer_the_park():
        # the answer is given once the park is waiting for it, never before
        waiting = asyncio.Event()
        wait_for_answer = sup._wait_for_answer_or_expiry

        async def entered_park():
            waiting.set()
            return await wait_for_answer()

        sup._wait_for_answer_or_expiry = entered_park
        parked = asyncio.ensure_future(sup._step_paused())
        await asyncio.wait({parked, asyncio.ensure_future(waiting.wait())},
                           return_when=asyncio.FIRST_COMPLETED)
        sup.answer()
        return await parked

    # the park is released: the run re-enters the GATE, never the review
    assert _bounded(answer_the_park()) == (
        "advance", "verdict_gate", "paused_resumed_verdict_gate")
    again = _bounded(sup._step_verdict_gate())

    assert again == ("advance", "paused", "verified_unchanged")
    assert runner.calls["verdict_gate"] == 1


# ---------------------------------------------------------------------------
# B.4: a phased plan's phase review is dispatched as before
# ---------------------------------------------------------------------------

def test_a_phased_plan_s_phase_review_is_dispatched_as_before(tmp_path):
    """The key applies to the final review and the final peer gate only. On
    a state a deferred VERIFIED already judged, the open phase's review is
    still dispatched, from the same `worker -> review` edge."""
    seen: list[dict] = []

    def phase_review(sup, prompt=""):
        n = sup.iterations_used
        meta = json.loads((sup.run.iteration_dir(n) / "meta.json").read_text())
        seen.append(meta)
        return _ok({"verdict": "verified", "reason": "fine"})

    phases = [{"id": "one", "title": "Phase one", "reviewFocus": "f1",
               "gate": "closed", "records": []},
              {"id": "two", "title": "Phase two", "reviewFocus": "f2",
               "gate": "closed", "records": []}]
    tasks = [_task("001", "failed", phase="one")]
    sup, runner = _supervisor(
        tmp_path, tasks,
        {"worker": [_reply(verdict="plan_complete")], "review": [phase_review]},
        phases=phases)
    sup._phase_review_unresolved.add("one")
    # a deferred VERIFIED already judged exactly this state
    key = sup._review_state_key()
    sup._record_review_dispatch_key(1, key)
    sup._record_deferred_verified_key(1, [BLOCKER])
    entry = sup.run.read_status()["reviewStateKeys"]["1"]
    assert entry["verifiedDeferred"]["key"] == key

    outcome = _bounded(sup._step_worker())

    assert outcome == ("advance", "worker", "no_verdict_yet"), outcome
    assert len(seen) == 1, "the phase review was dispatched"
    assert seen[0]["scope"] == "phase"
    assert seen[0]["planPhase"] == "one"
    assert seen[0]["edge"] == "blocked_with_failures"
    status = sup.run.read_status()
    assert status.get("state") != "awaiting_input"
    assert status.get("pauseReason") != "verified_unchanged"


# ---------------------------------------------------------------------------
# v0.41 A (Definition of Done 7): every reviewable `worker -> review` shape
# with a blocked task beside it is an `unreachable` dead end, never reviewed.
# The docs say each of these edges is taken only by a plan with no blocked
# task (SPEC §4.6, "Dead ends"); these nodes hold the engine to that.
# ---------------------------------------------------------------------------

def _skipped_chain():
    """A dead branch beside the shape: 090 skipped, 091 waits on it."""
    return [_task("090", "skipped"),
            _task("091", "pending", dependsOn=["090"])]


def _failed_two_hop_chain():
    """A dead root two hops back: 080 failed, 081 and then 082 wait on it."""
    return [_task("080", "failed"),
            _task("081", "pending", dependsOn=["080"]),
            _task("082", "pending", dependsOn=["081"])]


def _verifier_waiting_chain():
    """A blocked task that is waiting on its verifier, not pending."""
    return [_task("090", "skipped"),
            _task("091", "awaiting-validation", dependsOn=["090"])]


def _judged_petition_hold(sup):
    """A deferred VERIFIED of this approach already judged the plan as it
    stands, so the petition-held route would go straight to `review`."""
    sup._record_review_dispatch_key(1, sup._review_state_key())
    sup._record_deferred_verified_key(1, [BLOCKER])


BLOCKED_BESIDE = {
    # review's own probe: a judged petition hold beside a skipped chain
    "petition_hold_judged_skipped_chain": (
        lambda: _petition_held_no_task_bound()[0] + _skipped_chain(),
        [_reply(verdict="no_verdict")], _judged_petition_hold,
        {"090", "091"}),
    # the same route, the dead root `failed` and two hops away
    "petition_hold_judged_failed_two_hop_chain": (
        lambda: _petition_held_no_task_bound()[0] + _failed_two_hop_chain(),
        [_reply(verdict="no_verdict")], _judged_petition_hold,
        {"080", "081", "082"}),
    # the last reachable task completes while a dead branch remains
    "verdict_ready_skipped_chain": (
        lambda: [_task("001", "in-progress")] + _skipped_chain(),
        [_reply(verdict="complete", task_id="001")], None, {"090", "091"}),
    # a failed task with nothing actionable left, a plan_complete claim
    "blocked_with_failures_verifier_waiting_chain": (
        lambda: [_task("001", "failed")] + _verifier_waiting_chain(),
        [_reply(verdict="plan_complete")], None, {"090", "091"}),
    # the last actionable task reported unsatisfiable
    "unsatisfiable_verifier_waiting_chain": (
        lambda: [_task("001", "in-progress")] + _verifier_waiting_chain(),
        [_reply(verdict="unsatisfiable", task_id="001",
                reason="cannot be met")], None, {"090", "091"}),
}


@pytest.mark.parametrize("setting", ["resolve", "pause"])
@pytest.mark.parametrize("shape", sorted(BLOCKED_BESIDE))
def test_a_reviewable_shape_with_a_blocked_task_beside_it_is_never_reviewed(
        tmp_path, shape, setting):
    plan, worker, seed, chain_ids = BLOCKED_BESIDE[shape]
    sup, runner = _supervisor(
        tmp_path, plan(),
        {"worker": worker, "review": [_reply(verdict="verified")]},
        dead_end=setting)
    _hold_terminal_success(sup)
    if seed is not None:
        seed(sup)

    class _Parked(Exception):
        pass

    snapshot: dict = {}

    async def parked():
        snapshot.update(sup.run.read_status())
        raise _Parked()

    sup._park_until_resumed = parked
    with pytest.raises(_Parked):
        _bounded(sup._step_worker())

    assert runner.calls.get("review", 0) == 0, "the review hat was dispatched"
    assert snapshot["state"] == "awaiting_input"
    assert snapshot.get("pauseReason") != "verified_unchanged"
    assert snapshot["deadEnd"]["kind"] == "unreachable"
    assert chain_ids <= set(snapshot["deadEnd"]["tasks"]), snapshot["deadEnd"]
    assert runner.calls.get("resolver", 0) == (1 if setting == "resolve" else 0)
    assert sup._cure_passes_for_approach(1) == 0
    if seed is _judged_petition_hold:
        # the judged-hold route itself: no no-task worker iteration spent
        assert runner.calls.get("worker", 0) == 0


# ---------------------------------------------------------------------------
# v0.41 A (Definition of Done 7, cure-01-05 retry 2): the plan can become
# unreachable AFTER the worker loop's own exit check -- an operator status
# ruling applied at the top of `review` (or at a restart) while the run was
# parked. Every entry into a whole-result judge (`review`, the final peer
# verdict gate) checks again, before the state key: such a plan is the
# `unreachable` dead end, never judged and never parked `verified_unchanged`.
# ---------------------------------------------------------------------------

class _Held(Exception):
    pass


def _hold_every_park(sup) -> dict:
    """Replace both park waits (the operator-input wait and the dead-end
    gate) with a snapshot of `status.json` and a raise: nothing sleeps."""
    snapshot: dict = {}

    async def held(*a, **k):
        snapshot.clear()
        snapshot.update(sup.run.read_status())
        raise _Held()

    sup._wait_for_answer_or_expiry = held
    sup._park_until_resumed = held
    return snapshot


def _config_dir(tmp_path, monkeypatch):
    """The `/config` amendments channel `_apply_operator_status_rulings`
    reads, redirected to a scratch directory."""
    from ralphd.engine import loop as loop_mod
    cdir = tmp_path / "config"
    cdir.mkdir()
    monkeypatch.setattr(loop_mod, "CONFIG_DIR", cdir)
    return cdir


def _drive_from(sup, start: str, limit: int = 20):
    async def drive():
        st = start
        for _ in range(limit):
            out = await getattr(sup, f"_step_{st}")()
            if out[0] != "advance":
                return out
            st = out[1]
        raise AssertionError("the drive never settled")
    return _bounded(drive())


def _detected(sup) -> list[dict]:
    path = sup.run.root / "events.jsonl"
    return [e for e in (json.loads(line) for line in
                        path.read_text().splitlines() if line.strip())
            if e.get("type") == "dead_end.detected"]


def _status_of(sup, tid):
    return next(t["status"] for t in sup.run.read_tasks()["tasks"]
                if t["id"] == tid)


def _assert_unreachable_not_judged(sup, runner, snapshot, setting,
                                   blocked, judge="review"):
    assert runner.calls.get(judge, 0) == 0, f"the {judge} hat was dispatched"
    assert snapshot["state"] == "awaiting_input"
    assert snapshot.get("pauseReason") != "verified_unchanged"
    assert snapshot["inputQuestion"]["kind"] == "dead_end"
    assert snapshot["deadEnd"]["kind"] == "unreachable"
    assert blocked <= set(snapshot["deadEnd"]["tasks"]), snapshot["deadEnd"]
    events = _detected(sup)
    assert [e["kind"] for e in events] == ["unreachable"]
    assert blocked <= (set(events[0]["blockedTaskIds"])
                       | set(events[0]["deadTaskIds"]))
    assert events[0]["blockedTaskIds"], "a blocked task is named"
    assert runner.calls.get("resolver", 0) == (1 if setting == "resolve"
                                               else 0)
    assert sup._cure_passes_for_approach(1) == 0


def _board_plan(hold="101", dependents=("102", "103")):
    return ([_task(hold, "petitioned")]
            + [_task(t, "pending", dependsOn=[hold]) for t in dependents])


@pytest.mark.parametrize("setting", ["resolve", "pause"])
def test_a_ruling_made_while_parked_verified_unchanged_dooms_the_plan_and_the_answer_never_reviews_it(
        tmp_path, monkeypatch, setting):
    """Review's own probe: parked `verified_unchanged` on a petition hold,
    the operator rules the petitioned task `skipped` (a legal operator exit)
    and answers. The plan now holds blocked tasks, so the released park is a
    dead end, never a review dispatch."""
    cdir = _config_dir(tmp_path, monkeypatch)
    sup, runner = _supervisor(
        tmp_path, _board_plan(),
        {"review": [_reply(verdict="verified")]}, dead_end=setting)
    _hold_terminal_success(sup)
    _judged_petition_hold(sup)
    snapshot = _hold_every_park(sup)

    with pytest.raises(_Held):
        _drive_from(sup, "review")
    assert snapshot["pauseReason"] == "verified_unchanged"
    assert runner.calls.get("review", 0) == 0

    from ralphd.engine.state import write_amendment
    write_amendment(cdir, "101", "cannot be met here", status="skipped")
    sup.answer()
    with pytest.raises(_Held):
        _drive_from(sup, "paused")

    assert _status_of(sup, "101") == "skipped"
    _assert_unreachable_not_judged(sup, runner, snapshot, setting,
                                   {"101", "102", "103"})


# Rulings the finding did not list, each entering `review` by a released park
# (`paused_resumed`, no answer recorded: the ladder park's plain resume) with
# a key no earlier verdict judged, so without the entry check the review hat
# would be dispatched.
RULINGS = {
    # a petitioned root two hops back: 103 waits on 102, which waits on 101
    "petition_skipped_two_hops": (
        [_task("101", "petitioned"),
         _task("102", "pending", dependsOn=["101"]),
         _task("103", "pending", dependsOn=["102"])],
        "101", "skipped", {"101", "102", "103"}),
    # the dependent is waiting on its verifier, beside a finished task
    "petition_skipped_verifier_waiting": (
        [_task("100", "completed"), _task("101", "petitioned"),
         _task("102", "awaiting-validation", dependsOn=["101"])],
        "101", "skipped", {"101", "102"}),
    # a validation-failed task ruled skipped strands its dependent
    "validation_failed_skipped": (
        [_task("101", "validation-failed"),
         _task("102", "pending", dependsOn=["101"])],
        "101", "skipped", {"101", "102"}),
}


@pytest.mark.parametrize("setting", ["resolve", "pause"])
@pytest.mark.parametrize("ruling", sorted(RULINGS))
def test_a_ruling_applied_at_the_top_of_review_that_dooms_the_plan_is_never_reviewed(
        tmp_path, monkeypatch, ruling, setting):
    plan, tid, status, blocked = RULINGS[ruling]
    cdir = _config_dir(tmp_path, monkeypatch)
    sup, runner = _supervisor(
        tmp_path, plan, {"review": [_reply(verdict="verified")]},
        dead_end=setting)
    from ralphd.engine.state import write_amendment
    write_amendment(cdir, tid, "operator ruling", status=status)
    snapshot = _hold_every_park(sup)

    with pytest.raises(_Held):
        _bounded(sup._step_review())

    assert _status_of(sup, tid) == status
    _assert_unreachable_not_judged(sup, runner, snapshot, setting, blocked)


@pytest.mark.parametrize("setting", ["resolve", "pause"])
def test_a_doomed_plan_on_a_judged_key_is_a_dead_end_not_a_verified_unchanged_park(
        tmp_path, setting):
    """The entry check runs before the state key: a plan that holds a
    blocked task on a state an earlier deferred VERIFIED judged (the ruling
    was applied at a restart, before the key was recorded) is neither
    reviewed nor parked `verified_unchanged`."""
    sup, runner = _supervisor(
        tmp_path, [_task("101", "skipped"),
                   _task("102", "pending", dependsOn=["101"])],
        {"review": [_reply(verdict="verified")]}, dead_end=setting)
    _hold_terminal_success(sup)
    sup._record_review_dispatch_key(1, sup._review_state_key())
    sup._record_deferred_verified_key(1, [BLOCKER])
    snapshot = _hold_every_park(sup)

    with pytest.raises(_Held):
        _bounded(sup._step_review())

    _assert_unreachable_not_judged(sup, runner, snapshot, setting,
                                   {"101", "102"})


@pytest.mark.parametrize("setting", ["resolve", "pause"])
def test_the_final_peer_gate_never_judges_a_plan_that_became_unreachable_while_it_was_parked(
        tmp_path, setting):
    """The gate is re-entered straight from its released park
    (`paused_resumed_verdict_gate`); a status ruling applied at a restart
    while it was parked can leave a blocked task behind. The gate is not
    dispatched: the plan is the `unreachable` dead end."""
    sup, runner = _supervisor(
        tmp_path, [_task("100", "completed"), _task("101", "skipped"),
                   _task("102", "pending", dependsOn=["101"])],
        {"verdict_gate": [_reply(verdict="verified")]},
        peer_verdict_gate=True, dead_end=setting)
    snapshot = _hold_every_park(sup)

    with pytest.raises(_Held):
        _bounded(sup._step_verdict_gate())

    _assert_unreachable_not_judged(sup, runner, snapshot, setting,
                                   {"101", "102"}, judge="verdict_gate")


def test_a_ruling_that_leaves_no_blocked_task_still_dispatches_the_review(
        tmp_path, monkeypatch):
    """The converse: a ruling that settles the hold (`validated`) leaves a
    reviewable plan, and the changed key dispatches the review as before."""
    cdir = _config_dir(tmp_path, monkeypatch)
    sup, runner = _supervisor(
        tmp_path, [_task("101", "petitioned"),
                   _task("102", "completed", dependsOn=["101"])],
        {"review": [_reply(verdict="verified")]})
    from ralphd.engine.state import write_amendment
    write_amendment(cdir, "101", "accepted as met", status="validated")

    out = _bounded(sup._step_review())

    assert _status_of(sup, "101") == "validated"
    assert runner.calls.get("review", 0) == 1
    assert "unreachable_not_reviewed" not in out, out
    assert _detected(sup) == []
