"""Black-box end-to-end tests.

Each test launches the real `ralphd-engine` process (the same entrypoint the
container runs) with a stub `pi` on PATH, then observes it strictly from the
outside: the HTTP API and the run-dir files. No engine internals are imported
(the two verify-error retry tests start theirs through a launcher of their own,
which sets one engine limit first).

The launcher itself is `tests/conftest.py::LiveRun` and its `engine_factory`
fixture (task 021, requirement G.1): this module used to carry its own
near-identical `EngineProc`, which ~47 other modules imported from here.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from ralphd.engine.state import read_events
from tests.conftest import RALPHD_ENGINE, wait_hold_entered
from tests.docker_default import stub_client_calls, stub_client_env
from tests.event_wait import scaled, wait_for_event
from tests.flowlib import (answer_dead_end_parks, replan_at_findings_parks,
                           wait_engine_exit)


# --------------------------------------------------------------------------
def test_happy_path_exit_mode(engine_factory):
    e = engine_factory(job={"on_complete": "exit"})
    assert wait_engine_exit(e, timeout=60) == 0
    status = json.loads((e.run_dir / "status.json").read_text())
    assert status["state"] == "succeeded"
    assert status["verdict"] == "verified"
    tasks = json.loads((e.run_dir / "tasks.json").read_text())["tasks"]
    assert tasks and all(t["status"] == "completed" for t in tasks)
    # iteration records exist: planning + 2 workers + review
    iters = sorted((e.run_dir / "iterations").iterdir())
    assert len(iters) == 4
    metas = [json.loads((d / "meta.json").read_text()) for d in iters]
    assert [m["phase"] for m in metas] == ["planning", "worker", "worker", "review"]
    assert all((d / "output.jsonl").exists() for d in iters)
    # usage accumulated across iterations
    assert status["usage"]["totalTokens"] == 4 * 110


def test_review_rejection_starts_new_approach(engine_factory):
    e = engine_factory(job={"on_complete": "exit", "cure_pass_ceiling": 0},
                       stub_env={"STUB_REVIEW_CURABLE_REJECT_COUNT": "1"})
    replan_at_findings_parks(e)
    assert wait_engine_exit(e, timeout=60) == 0
    status = json.loads((e.run_dir / "status.json").read_text())
    assert status["state"] == "succeeded"
    assert status["approach"] == 2
    composite = (e.run_dir / "composite-prd.md").read_text()
    assert "finding from review #1" in composite
    assert "E2E test PRD" in composite
    assert (e.run_dir / "approaches" / "01" / "review-findings.md").exists()


def test_stagnation_guard_parks_the_job(engine_factory):
    """Genuine no-progress (`STUB_WORKER_STALLS`) parks the real engine on the
    `stagnation` question: nothing is archived, no verdict is settled, and a
    bare answer sends the worker on in the same approach, up to the next park."""
    e = engine_factory(job={"on_complete": "exit", "max_approaches": 1},
                       stub_env={"STUB_WORKER_STALLS": "1"})
    status = e.wait_state(("awaiting_input",), timeout=60)
    question = status["inputQuestion"]
    assert (question["kind"], question["deadEndKind"]) == (
        "dead_end", "stagnation")
    assert status.get("verdict") is None, status
    used = status["iterationsUsed"]
    code, record = e.api("POST", "/answer", {})
    assert (code, record["outcome"]) == (200, "dead_end_released")
    wait_for_event(
        lambda: len(read_events(e.run_dir, types=("input.parked",))) == 2 or None,
        what="the second park")
    status = e.wait_state(("awaiting_input",))
    assert status["approach"] == 1
    assert status["iterationsUsed"] == used + 3
    assert not (e.run_dir / "approaches" / "01").exists()


def test_budget_exhaustion_fails_job(engine_factory):
    e = engine_factory(job={"on_complete": "exit", "iterations": 2,
                            "max_approaches": 1},
                       stub_env={"STUB_TASKS": "5"})
    assert wait_engine_exit(e, timeout=60) == 1
    status = json.loads((e.run_dir / "status.json").read_text())
    # Task 011 (v0.24 requirement C.1, #169): a plain out-of-budget ending
    # now holds `exhausted` (verdict null) through the same `_finish_
    # exhausted()` path task 010 established, never `"failed"`.
    assert status["state"] == "exhausted"
    assert status["verdict"] is None
    assert status["iterationsUsed"] == 2
    # Negative case retained after task 015 (requirement E.1, #169) removed
    # the off-budget grace review: `graceReview` is a dead field now (no
    # code path ever sets it again) -- still worth pinning that it stays
    # absent rather than silently reappearing.
    assert not status.get("graceReview")


def test_budget_exhausted_with_all_tasks_completed_holds_exhausted(engine_factory):
    """Task 015 (requirement E.1, #169), inverting the old `test_grace_
    review_when_budget_exhausts_with_all_tasks_completed`/`test_grace_
    review_not_granted_twice_and_can_fail`: budget sized so the worker
    iteration that completes the LAST task is also the iteration that
    exhausts the budget (planning=1, worker=2, worker=3 == the whole
    3-iteration budget). The off-budget grace review this used to grant
    is gone -- the run now holds `exhausted`/`verdict: null` through the
    same plain out-of-budget path C.1 (task 011) established, with no
    review iteration ever dispatched, REGARDLESS of what the stub review
    would have said -- proved by running the exact same budget/task shape
    with `STUB_REVIEW_FAILS` both unset and set and observing the SAME
    outcome either way, which is the surviving cover for both retired
    tests."""
    for stub_review_fails in (False, True):
        stub_env = {"STUB_TASKS": "2"}
        if stub_review_fails:
            stub_env["STUB_REVIEW_FAILS"] = "1"
        e = engine_factory(job={"on_complete": "exit", "iterations": 3,
                                "max_approaches": 1},
                           stub_env=stub_env)
        assert wait_engine_exit(e, timeout=60) == 1
        status = json.loads((e.run_dir / "status.json").read_text())
        assert status["state"] == "exhausted", stub_review_fails
        assert status["verdict"] is None, stub_review_fails
        assert not status.get("graceReview"), stub_review_fails
        tasks = json.loads((e.run_dir / "tasks.json").read_text())["tasks"]
        assert tasks and all(t["status"] == "completed" for t in tasks)
        iters = sorted((e.run_dir / "iterations").iterdir())
        metas = [json.loads((d / "meta.json").read_text()) for d in iters]
        # no review iteration -- the budget ran out before one could be
        # dispatched, and there is no off-budget shot left to grant one.
        assert [m["phase"] for m in metas] == ["planning", "worker", "worker"]
        assert status["iterationsUsed"] == 3


def test_api_observation_and_idle_lifecycle(engine_factory):
    e = engine_factory()  # idle mode
    e.wait_api()
    e.wait_state(("succeeded",))

    code, status = e.api("GET", "/status")
    assert code == 200 and status["verdict"] == "verified"
    assert status["tasks"]["completed"] == status["tasks"]["total"] == 2

    code, tasks = e.api("GET", "/tasks")
    assert len(tasks["tasks"]) == 2

    code, iterations = e.api("GET", "/iterations")
    assert [i["phase"] for i in iterations] == \
        ["planning", "worker", "worker", "review"]

    code, meta = e.api("GET", "/iterations/1")
    assert meta["phase"] == "planning" and meta["exitCode"] == 0

    # steering a finished job is rejected
    code, _ = e.api("POST", "/steering", {"message": "late"}, expect_error=True)
    assert code == 409
    # so is aborting or pausing it
    code, _ = e.api("POST", "/abort", {}, expect_error=True)
    assert code == 409
    code, _ = e.api("POST", "/pause", expect_error=True)
    assert code == 409

    # events replay contains the full story. Task 032 (#13): the *first*
    # `state` event used to be the `running` transition every engine emits
    # at startup. Task 010 (#51) then made `_seed_iteration_budget` emit a
    # `budget_seeded` event before `loop.run_job()` ever starts (so the
    # winning iteration budget is logged exactly once before any iteration
    # can consume it) -- that event is now unconditionally the very first
    # thing in the log, ahead of the startup `running` transition, for
    # every fresh run. Task 040 (#51) updated this assertion to match
    # rather than move the emit later, since moving it would either delay
    # the seeding past code that already reads `cfg.iterations` (the
    # `maxApproaches`/budget-carrying initial status write in
    # engine/main.py's `amain`) or split "seeded" from "logged" across two
    # places -- both worse than a startup event ordering that never
    # changes. Task 011 (v0.20.2, PRD requirement B.3, #197) inserted one
    # more startup-only event between the two: `LoopSupervisor.__init__`
    # (constructed after `budget_seeded`, before `run_job()`'s own
    # `running` transition) now warns once, here, that this engine_factory
    # run's `notifier_url` is unconfigured (its default) -- so `types[1]`
    # is that warning, not the `running` transition, for THIS run. Task 030
    # (v0.21, PRD requirement F.4, #159/#194) inserted a further startup-only
    # event right after that one, still inside the same constructor pass:
    # `engine.started`, naming this build's own `ralphd.__version__`,
    # unconditional on every run -- so `types[2]` is that event now, and
    # `types[3]` is the `running` transition. The replay still ends on a
    # *terminal* state event, not any.
    req = urllib.request.Request(
        f"http://127.0.0.1:{e.port}/events?since=0")
    types = []
    with urllib.request.urlopen(req, timeout=scaled(10)) as resp:
        for raw in resp:
            line = raw.decode().strip()
            if line.startswith("data: "):
                ev = json.loads(line[6:])
                types.append(ev["type"])
                if ev["type"] == "state" and ev["state"] in (
                        "succeeded", "failed", "aborted"):
                    break
    assert types[0] == "budget_seeded"  # task 010 (#51): seeded before the loop starts
    assert types[1] == "notifier.unconfigured"  # task 011 (B.3): this run has no notifier_url
    assert types[2] == "engine.started"  # task 030 (F.4): unconditional, every run
    assert types[3] == "state"  # the startup `running` transition, right after
    assert "iteration.start" in types and "signal" in types
    assert types.count("phase") >= 2  # planning + review

    # engine stays up (idle), then shuts down on request
    assert e.proc.poll() is None
    code, _ = e.api("POST", "/shutdown")
    assert code == 200
    assert wait_engine_exit(e, timeout=10) == 0


def test_steering_reaches_next_iteration(engine_factory, tmp_path):
    # task 009 (B.3): STUB_HOLD_FILE/STUB_HOLD_PHASE="worker" holds the
    # first worker iteration open (after its own in-progress write)
    # deterministically until the steering POST below has landed, instead
    # of racing a fixed STUB_SLEEP window against how fast three tasks
    # with no padding would finish.
    hold_file = tmp_path / "hold-steering-next"
    e = engine_factory(job={"on_complete": "exit"},
                       stub_env={"STUB_TASKS": "3", "STUB_HOLD_FILE": str(hold_file),
                                "STUB_HOLD_PHASE": "worker", "STUB_HOLD_TIMEOUT_S": "30"})
    e.wait_api()
    code, res = e.api("POST", "/steering", {"message": "prefer the shortcut",
                                            "name": "hint"})
    assert code == 202 and res["file"] == "001-hint.md"
    hold_file.touch()  # release: let the held worker iteration proceed
    assert wait_engine_exit(e, timeout=90) == 0
    # the stub records steering text it saw in the final worker prompt
    saw = (e.run_dir / ".stub-saw-steering").read_text()
    assert "prefer the shortcut" in saw
    # and the API/journal marks it consumed
    consumed = json.loads((e.run_dir / "steering" / ".consumed.json").read_text())
    assert "001-hint.md" in consumed


def test_abort_via_api(engine_factory, tmp_path):
    # task 009 (B.3): STUB_HOLD_FILE/STUB_HOLD_PHASE="worker" keeps the job
    # deterministically non-terminal (mid worker iteration) until the abort
    # arrives below -- never released; the abort ends the run without the
    # held iteration ever needing to finish -- instead of racing a fixed
    # STUB_SLEEP window across ten tasks against how fast the abort lands.
    hold_file = tmp_path / "hold-abort"
    e = engine_factory(stub_env={"STUB_TASKS": "10", "STUB_HOLD_FILE": str(hold_file),
                                 "STUB_HOLD_PHASE": "worker", "STUB_HOLD_TIMEOUT_S": "30"})
    e.wait_api()
    e.wait_state(("running",))
    # Task 019 follow-on: wait for the worker child to be provably INSIDE the
    # hold before aborting. `running` is already true during planning, so the
    # abort could otherwise land in the gap before the worker child is
    # spawned -- the child-killer then has nothing to interrupt and the run
    # stays `running` until the hold's own bound expires, which is exactly how
    # the hosted gate failed at `e7115f2` (check run 102652158913: "never
    # reached ('aborted',)", state `running`, phase `worker`).
    assert wait_hold_entered(hold_file) == "worker"
    code, _ = e.api("POST", "/abort", {"reason": "test abort"})
    assert code == 200
    status = e.wait_state(("aborted",), timeout=30)
    assert status["reason"] == "test abort"
    # Task 029 (#8): the engine records the operator's intent on disk the
    # moment the abort arrives, so `doctor --fix` can never auto-resume a run
    # the operator killed -- even if this container had died before writing
    # its terminal state.
    term = json.loads((e.run_dir / "operator-termination.json").read_text())
    assert term["action"] == "abort" and term["source"] == "engine"
    assert "test abort" in term["reason"]
    # idle mode: engine still up and queryable after abort
    code, s = e.api("GET", "/status")
    assert code == 200 and s["state"] == "aborted"
    e.api("POST", "/shutdown")
    assert wait_engine_exit(e, timeout=10) == 1


def test_terminal_status_surfaces_unconsumed_steering(engine_factory, tmp_path):
    """Task 006: a run that goes terminal (aborted here, but the same
    ``_unconsumed_steering_patch`` call covers failed/succeeded) with a
    steering file that never got consumed must not bury that fact -- it
    must be loudly discoverable straight from status.json's
    ``unconsumedSteering`` field, since a terminal run never reads pending
    steering again."""
    # task 009 (B.3): see the hold rationale on test_abort_via_api above.
    hold_file = tmp_path / "hold-unconsumed-steering"
    e = engine_factory(stub_env={"STUB_TASKS": "10", "STUB_HOLD_FILE": str(hold_file),
                                 "STUB_HOLD_PHASE": "worker", "STUB_HOLD_TIMEOUT_S": "30"})
    e.wait_api()
    e.wait_state(("running",))
    # Task 019 follow-on: same latent race as test_abort_via_api above --
    # observe the worker child inside its hold before posting anything.
    assert wait_hold_entered(hold_file) == "worker"
    code, res = e.api("POST", "/steering",
                      {"message": "never gets acted on", "name": "stranded"})
    assert code == 202 and res["file"] == "001-stranded.md"
    code, _ = e.api("POST", "/abort", {"reason": "test abort with pending steering"})
    assert code == 200
    status = e.wait_state(("aborted",), timeout=30)
    assert status["unconsumedSteering"] == ["001-stranded.md"]

    status_file = json.loads((e.run_dir / "status.json").read_text())
    assert status_file["unconsumedSteering"] == ["001-stranded.md"]

    consumed = json.loads((e.run_dir / "steering" / ".consumed.json").read_text()) \
        if (e.run_dir / "steering" / ".consumed.json").exists() else []
    assert "001-stranded.md" not in consumed

    e.api("POST", "/shutdown")
    assert wait_engine_exit(e, timeout=10) == 1


def test_steering_during_review_iteration_never_silently_dropped(engine_factory, tmp_path):
    """Task 007: steering that lands WHILE a review iteration that would
    otherwise verify the run is still in flight (i.e. before its
    ``saw_verified``/pending-steering check even runs, per task 005) must
    never be silently dropped. The only two acceptable outcomes are: (a) a
    subsequent worker iteration consumes it before the run goes terminal, or
    (b) it is loudly reported via the terminal status.json
    ``unconsumedSteering`` field (task 006). What must NEVER happen is the
    run going terminal ``succeeded``/``verified`` with the steering file
    present on disk but absent from BOTH the consumed-steering record AND
    the terminal status's ``unconsumedSteering`` list -- that would be a
    silent drop."""
    # task 009 (B.3): STUB_HOLD_FILE/STUB_HOLD_PHASE="review" holds exactly
    # the review invocation, at the very top of its own dispatch (before
    # any role logic runs, `tests/stub-pi/pi`'s own `_apply_hold` position
    # for every phase except worker) -- deterministically inside the same
    # open window the removed STUB_SLEEP comment described, instead of
    # racing a fixed real-time sleep against the engine's own
    # saw_verified/pending_steering check. Still confirmed via status.json's
    # phase (the same signal the removed comment relied on), just without
    # depending on a fixed-duration real sleep to keep it open.
    hold_file = tmp_path / "hold-mid-review"
    e = engine_factory(stub_env={"STUB_TASKS": "1", "STUB_HOLD_FILE": str(hold_file),
                                 "STUB_HOLD_PHASE": "review", "STUB_HOLD_TIMEOUT_S": "30"})
    e.wait_api()
    e.wait_state(("running",))

    deadline = time.time() + 30
    phase = None
    while time.time() < deadline:
        status = json.loads((e.run_dir / "status.json").read_text()) \
            if (e.run_dir / "status.json").exists() else {}
        phase = status.get("phase")
        if phase == "review":
            break
        time.sleep(0.05)
    assert phase == "review", f"never observed the review iteration start; last phase: {phase}"

    code, res = e.api("POST", "/steering",
                      {"message": "land mid-review", "name": "mid-review"})
    assert code == 202
    steering_file = res["file"]
    assert steering_file == "001-mid-review.md"

    hold_file.touch()  # release: let the held review iteration proceed

    status = e.wait_state(("awaiting_input", "succeeded", "failed", "aborted"),
                          timeout=90)

    consumed = json.loads((e.run_dir / "steering" / ".consumed.json").read_text()) \
        if (e.run_dir / "steering" / ".consumed.json").exists() else []
    unconsumed = status.get("unconsumedSteering") or []

    consumed_it = steering_file in consumed
    reported_it = steering_file in unconsumed
    # explicit non-silent-drop assertion: it must be one or the other, never
    # neither (the pre-task-005/006 behaviour: a VERIFIED run that simply
    # never looked at the file again).
    assert consumed_it or reported_it, (
        f"steering {steering_file} silently dropped: not consumed "
        f"({consumed}) and not reported as unconsumed ({unconsumed}) at "
        f"terminal state {status['state']!r}")
    # in this scenario (review passes on the first real attempt, worker has
    # nothing left to do once its one task is already completed) the fix in
    # task 005 routes the run back to a worker iteration specifically to
    # consume the steering before re-reviewing, so the expected concrete
    # outcome is full consumption -- assert that too, not just the weaker
    # either/or. v0.38 B.2 (#320): the steer settled the message without
    # moving HEAD or the task, so the review state key equals the one the
    # deferred VERIFIED already judged: the run never goes terminal on the
    # remembered verdict, it parks `verified_unchanged` for the operator.
    assert status["state"] == "awaiting_input"
    assert status["pauseReason"] == "verified_unchanged"
    assert status.get("verdict") is None
    assert consumed_it, f"expected steering to be consumed, not merely reported: {status}"
    assert not reported_it
    phases = [json.loads((d / "meta.json").read_text())["phase"]
              for d in sorted((e.run_dir / "iterations").iterdir())]
    assert phases.count("review") == 1, phases
    # `/shutdown` is refused (409) while the run is parked; the fixture's
    # teardown stops the engine, as for the parked run in
    # test_verified_review_refused_while_steering_pending.


def test_huge_output_line_does_not_kill_job(engine_factory):
    """pi emits full message snapshots per NDJSON event; a single line can be
    hundreds of KiB. Regression: this used to raise 'Separator is not found'
    and fail the entire job instead of at most one iteration.

    Task 002 (A.6, #216/#217): this body makes exactly one `engine_factory()`
    call, so exactly one engine starts over the run dir it uses -- there is
    no second, overlapping engine here to name. `tests/conftest.py`'s
    `LiveRun` derives the registry-less run dir from `tmp_path` alone, not
    from `run_id` (`self.run_dir = tmp / "run"`), so every `LiveRun` this
    ONE test's body constructs would land on the same path -- that is the
    latent collision this class of test can hit, but only across multiple
    `engine_factory()` calls inside one test body, which this test does not
    make. No barrier is added here: there is nothing to serialize against.
    """
    e = engine_factory(job={"on_complete": "exit"},
                       stub_env={"STUB_HUGE_LINE": "1"})
    assert wait_engine_exit(e, timeout=60) == 0
    status = json.loads((e.run_dir / "status.json").read_text())
    assert status["state"] == "succeeded"
    assert status["verdict"] == "verified"


def test_vigilant_happy_path(engine_factory):
    """Vigilant mode: every completed task gets one verify iteration; phases are
    planning → (worker, verify) × n → review; job succeeds with verdict verified."""
    e = engine_factory(job={"on_complete": "idle", "vigilant": True})
    e.wait_api()
    e.wait_state(("succeeded",), timeout=90)
    status = json.loads((e.run_dir / "status.json").read_text())
    assert status["state"] == "succeeded"
    assert status["verdict"] == "verified"

    # Phase sequence: planning, worker, verify, worker, verify, review (2 tasks)
    iters = sorted((e.run_dir / "iterations").iterdir())
    metas = [json.loads((d / "meta.json").read_text()) for d in iters]
    phases = [m["phase"] for m in metas]
    assert phases == ["planning", "worker", "verify", "worker", "verify", "review"]

    # Verify iterations carry task metadata and show passing outcome
    verify_metas = [m for m in metas if m["phase"] == "verify"]
    assert len(verify_metas) == 2
    for vm in verify_metas:
        assert "verifiedTask" in vm
        assert vm["verifyOutcome"] == "pass"

    # All tasks completed AND vigilant-validated (task 020: the terminal is
    # `validated`, not the raw worker claim `completed`)
    tasks = json.loads((e.run_dir / "tasks.json").read_text())["tasks"]
    assert all(t["status"] == "validated" for t in tasks)

    # taskVerified signal emitted once per task
    events_text = (e.run_dir / "events.jsonl").read_text()
    events = [json.loads(line) for line in events_text.splitlines() if line.strip()]
    tv_events = [ev for ev in events
                 if ev.get("type") == "signal" and ev.get("signal") == "taskVerified"]
    assert len(tv_events) == 2

    # API: /iterations also shows the verify phases
    _, iterations = e.api("GET", "/iterations")
    assert [i["phase"] for i in iterations] == phases

    # API: /status works after vigilant run
    _, api_status = e.api("GET", "/status")
    assert api_status["state"] == "succeeded" and api_status["verdict"] == "verified"


def test_steering_not_lost_across_verify_phase(engine_factory):
    """Regression (task 046): steering that arrives while a worker iteration is
    in flight must be seen by the very next iteration boundary regardless of
    phase. If that next iteration happens to be a vigilant "verify" (a pure
    verification role whose prompt never tells the agent to act on operator
    guidance), the engine must NOT mark the steering consumed there -- doing
    so would silently discard it forever, since nothing ever acts on it. It
    must stay pending until an actionable phase (planning/worker) runs."""
    # task 009 (B.3): reduced -- no immediate-state race here (iteration 2's
    # meta.json presence is itself the signal the polling loop below waits
    # for, and it is written before the stub's own sleep position), so this
    # needs no more real delay than it takes each iteration to actually run.
    e = engine_factory(job={"on_complete": "idle", "vigilant": True},
                       stub_env={"STUB_SLEEP": "0.3"})
    e.wait_api()

    def iter_meta(n: int) -> dict | None:
        p = e.run_dir / "iterations" / f"{n:04d}" / "meta.json"
        return json.loads(p.read_text()) if p.exists() else None

    # Wait for iteration 2 (the first worker iteration) to have started -- by
    # the time its meta.json exists it has already computed its own pending
    # steering (there was none yet), so anything we send now is guaranteed to
    # be missed by iteration 2 and first visible to iteration 3.
    deadline = time.time() + 30
    while time.time() < deadline and iter_meta(2) is None:
        time.sleep(0.05)
    assert iter_meta(2) is not None, "worker iteration 2 never started"
    assert iter_meta(2)["phase"] == "worker"

    code, res = e.api("POST", "/steering",
                      {"message": "double-check the edge cases", "name": "midrun"})
    assert code == 202 and res["file"] == "001-midrun.md"

    e.wait_state(("succeeded",), timeout=90)

    iters = sorted((e.run_dir / "iterations").iterdir())
    metas = [json.loads((d / "meta.json").read_text()) for d in iters]
    phases = [m["phase"] for m in metas]
    # Task 012 (PRD requirement I, #98): the OLD claim here was that the
    # very next ACTIONABLE phase (planning/worker) is what finally sees and
    # consumes steering that arrived mid-flight -- true before this task,
    # because nothing else ever took the `worker -> steer` edge (it was
    # legal but unreachable, task 009). The NEW, STRONGER claim: the very
    # next `worker` pass no longer consumes it inline at all -- it is
    # ABSOLUTE TOP PRIORITY, so a dedicated `steer` iteration runs first and
    # settles it, and the worker pass after THAT never even sees it (already
    # consumed). Same underlying regression guarantee either way -- verify
    # never marks it consumed, and it is never lost -- expressed against one
    # more real phase than before.
    assert phases == ["planning", "worker", "verify", "steer", "worker",
                      "verify", "review"]

    # Iteration 3 is the verify iteration that immediately follows the worker
    # iteration during which we sent steering. It must NOT claim to have
    # consumed it, and its prompt must not present it as an actionable
    # instruction (message text withheld -- only a passive notice, if any).
    verify1_meta = metas[2]
    verify1_prompt = (iters[2] / "prompt.md").read_text()
    assert verify1_meta["steeringConsumed"] == []
    assert "MUST take priority" not in verify1_prompt
    # Task 014 (requirement J, #98) changed the last assertion of this block.
    # The OLD claim was that the message text appears NOWHERE in a `verify`
    # prompt -- a proxy for "this phase must not act on it", made false by
    # design by requirement J's read-only context echo of recent operator
    # messages in EVERY hat's prompt. The NEW claim is stricter about what
    # matters: the text appears ONLY below the read-only echo heading (marked
    # as carrying no consumption semantics), never in the act-on-this part of
    # the prompt above it, and the iteration still consumed nothing.
    # (literal heading, not an import: this module reads the engine only
    # through its HTTP API and run-dir files)
    head, echo = verify1_prompt.split(
        "## Recent operator messages (read-only context)", 1)
    assert "double-check the edge cases" not in head
    assert "double-check the edge cases" in echo
    assert "no consumption semantics" in echo

    # (verify1_meta["steeringConsumed"] == [] above already proves the verify
    # iteration itself did not mark it consumed; .consumed.json is checked
    # for its final state below, once the whole job has finished.)

    # Iteration 4 is the dedicated `steer` iteration -- the FIRST actionable
    # phase after verify1, taken deterministically ahead of the ordinary
    # worker self-loop (requirement I's absolute-top-priority rule) -- and
    # it is the one that finally sees and consumes the steering, now that
    # `STEERING_ACTIONABLE_PHASES` includes `"steer"`.
    steer_meta = metas[3]
    steer_prompt = (iters[3] / "prompt.md").read_text()
    assert steer_meta["phase"] == "steer"
    assert "001-midrun.md" in steer_meta["steeringConsumed"]
    assert "MUST take priority" in steer_prompt
    assert "double-check the edge cases" in steer_prompt

    # Iteration 5 is the next worker iteration -- by now the steering is
    # already settled, so it must NOT see it again (no double-delivery) and
    # must not claim to have consumed anything itself.
    worker2_meta = metas[4]
    worker2_prompt = (iters[4] / "prompt.md").read_text()
    assert worker2_meta["phase"] == "worker"
    assert worker2_meta["steeringConsumed"] == []
    assert "MUST take priority" not in worker2_prompt
    # Task 014 (requirement J, #98): the OLD claim was that the message text is
    # absent from this later prompt entirely -- a proxy for "it was not
    # re-delivered". Requirement J's read-only context echo keeps RECENT
    # operator messages in every hat's prompt precisely so a settled message
    # stays visible as context, so the new claim is stronger: the text appears
    # only below the echo heading and there labelled `applied (settled)`, while
    # the actionable delivery path (a MUST-take-priority block, a
    # `steeringConsumed` entry) is still empty for this iteration.
    head2, echo2 = worker2_prompt.split(
        "## Recent operator messages (read-only context)", 1)
    assert "double-check the edge cases" not in head2
    assert "double-check the edge cases" in echo2
    assert "applied (settled)" in echo2

    consumed_final = json.loads((e.run_dir / "steering" / ".consumed.json").read_text())
    assert "001-midrun.md" in consumed_final

    status = json.loads((e.run_dir / "status.json").read_text())
    assert status["state"] == "succeeded" and status["verdict"] == "verified"


def test_verified_review_refused_while_steering_pending(engine_factory, tmp_path):
    """Task 005 regression: steering that lands during the review iteration of
    what would otherwise be the final VERIFIED verdict must not be silently
    stranded by a terminal-succeeded run. The engine must discard that verdict,
    route back so the steering is actually settled, then re-review -- only
    succeeding once no steering is left pending (v0.38 B.2: on the state the
    deferred VERIFIED already judged the review is not re-dispatched, and the
    run parks `verified_unchanged` rather than going terminal).

    Task 013 (requirement I, #98) strengthens WHAT settles it. The old claim
    was `phases == [planning, worker, review, worker, review]` with the file
    consumed by iteration 4 -- a no-task `worker` iteration `_step_review`
    dispatched by hand from inside its own in-place discard loop. That loop is
    replaced by ONE deferral through the declared
    `steering_pending_at_verified` edge, so the ordinary dispatch loop routes
    the message to the hat that exists for it: `planning, worker, review,
    steer, worker, review`, with `001-lastcall.md` consumed by the `steer`
    iteration. The guarantee this test exists for is unchanged -- the run
    still may not go terminal-succeeded with the file unconsumed -- and the
    consumer is now a hat whose whole prompt is about operator messages
    instead of a worker iteration with no task in hand."""
    # task 009 (B.3): STUB_HOLD_FILE/STUB_HOLD_PHASE="review" holds exactly
    # the first review invocation at the top of its own dispatch,
    # deterministically, giving a real window to land steering while it's
    # in flight, strictly before the engine's post-review pending-steering
    # check can run -- instead of a fixed STUB_SLEEP window.
    hold_file = tmp_path / "hold-lastcall"
    e = engine_factory(job={"on_complete": "idle"},
                       stub_env={"STUB_TASKS": "1", "STUB_HOLD_FILE": str(hold_file),
                                "STUB_HOLD_PHASE": "review", "STUB_HOLD_TIMEOUT_S": "30"})
    e.wait_api()

    def iter_meta(n: int) -> dict | None:
        p = e.run_dir / "iterations" / f"{n:04d}" / "meta.json"
        return json.loads(p.read_text()) if p.exists() else None

    # Iteration 3 is the first review (1=planning, 2=worker with a single
    # task -> COMPLETE), held above before it does anything.
    deadline = time.time() + 30
    while time.time() < deadline and iter_meta(3) is None:
        time.sleep(0.05)
    assert iter_meta(3) is not None, "review iteration 3 never started"
    assert iter_meta(3)["phase"] == "review"

    code, res = e.api("POST", "/steering",
                      {"message": "hold on, check one more thing", "name": "lastcall"})
    assert code == 202 and res["file"] == "001-lastcall.md"

    hold_file.touch()  # release: let the held review iteration proceed

    status = e.wait_state(("awaiting_input", "succeeded", "failed", "aborted"),
                          timeout=90)
    # The engine must NOT go terminal after the first review: it defers and
    # the dispatch loop routes to `steer` (task 012/013). v0.38 B.2 (#320):
    # the steer settled the message without moving HEAD or any task, so the
    # state is the one the deferred VERIFIED already judged -- the review is
    # not dispatched a second time, and no remembered verdict is taken in its
    # place: the run parks `verified_unchanged` for the operator.
    assert status["state"] == "awaiting_input"
    assert status["pauseReason"] == "verified_unchanged"

    iters = sorted((e.run_dir / "iterations").iterdir())
    metas = [json.loads((d / "meta.json").read_text()) for d in iters]
    phases = [m["phase"] for m in metas]
    assert phases == ["planning", "worker", "review", "steer", "worker"]

    review1_meta = metas[2]
    assert review1_meta["steeringConsumed"] == []

    steer_meta = metas[3]
    assert steer_meta["phase"] == "steer"
    assert "001-lastcall.md" in steer_meta["steeringConsumed"]

    # ...and the worker iteration that follows it is handed nothing to
    # consume, because the steer hat already settled it.
    assert metas[4]["phase"] == "worker"
    assert metas[4]["steeringConsumed"] == []

    # It was never silently discarded: recorded consumed.
    consumed_final = json.loads((e.run_dir / "steering" / ".consumed.json").read_text())
    assert "001-lastcall.md" in consumed_final

    events_text = (e.run_dir / "events.jsonl").read_text()
    events = [json.loads(line) for line in events_text.splitlines() if line.strip()]
    warnings = [ev for ev in events
                if ev.get("type") == "log" and ev.get("level") == "warning"
                and "deferring" in ev.get("message", "")]
    assert warnings, "expected a deferred-VERIFIED warning log event"
    assert "001-lastcall.md" in warnings[0]["message"]
    assert not [ev for ev in events if ev.get("type") == "review_verdict_reused"]


def test_vigilant_verify_fail_then_recovery(engine_factory):
    """Vigilant mode: one task fails verification once, then the worker retries it
    and the second verification passes; job ends succeeded."""
    e = engine_factory(
        job={"on_complete": "idle", "vigilant": True},
        stub_env={"STUB_VERIFY_FAILS": "1"},
    )
    e.wait_api()
    e.wait_state(("succeeded",), timeout=120)

    status = json.loads((e.run_dir / "status.json").read_text())
    assert status["state"] == "succeeded"
    assert status["verdict"] == "verified"

    # Phase sequence: planning, worker, verify(fail), worker(retry),
    # verify(pass), worker(task2+COMPLETE), verify(task2 pass), review
    iters = sorted((e.run_dir / "iterations").iterdir())
    metas = [json.loads((d / "meta.json").read_text()) for d in iters]
    phases = [m["phase"] for m in metas]
    assert phases == [
        "planning",
        "worker", "verify",  # task 1: first verify fails
        "worker", "verify",  # task 1: worker retries, second verify passes
        "worker", "verify",  # task 2: worker completes, verify passes
        "review",
    ]

    # Failed verify iteration recorded outcome "fail"
    verify_metas = [m for m in metas if m["phase"] == "verify"]
    assert len(verify_metas) == 3
    assert verify_metas[0]["verifyOutcome"] == "fail"
    assert verify_metas[1]["verifyOutcome"] == "pass"
    assert verify_metas[2]["verifyOutcome"] == "pass"

    # The retried task (task 1) should show validationAttempts==1 and validationNotes
    tasks = json.loads((e.run_dir / "tasks.json").read_text())["tasks"]
    assert all(t["status"] == "validated" for t in tasks)
    retried = [t for t in tasks if t.get("validationAttempts", 0) >= 1]
    assert len(retried) == 1, "exactly one task should have been retried"
    rt = retried[0]
    assert rt["validationAttempts"] == 1
    assert rt.get("validationNotes"), "validationNotes should be set after failed verify"

    # events.jsonl: exactly 2 taskVerified signals (one for each task's final pass)
    events_text = (e.run_dir / "events.jsonl").read_text()
    events = [json.loads(line) for line in events_text.splitlines() if line.strip()]
    tv_events = [ev for ev in events
                 if ev.get("type") == "signal" and ev.get("signal") == "taskVerified"]
    assert len(tv_events) == 2

    # events.jsonl also captured the task going to validation-failed
    task_events = [ev for ev in events
                   if ev.get("type") == "task"
                   and ev.get("newStatus") == "validation-failed"]
    assert len(task_events) >= 1


def test_criteria_edited_via_the_agent_readable_view_never_reaches_the_record(engine_factory):
    """Task 008 + task 024 (requirement E.3, #116 section 2) built the
    detect-and-refuse machinery this test used to pin under the title
    `..._is_refused` -- a task that fails verification once, then gets its
    successCriteria rewritten by the worker instead of the actual work being
    fixed. Task 004 (requirement B, #202) closes the vector this stub used to
    reach the record at all: `STUB_REWRITE_CRITERIA` opens `tasks.json` (now
    only the agent-readable VIEW copy, `run.tasks_file`) directly and
    rewrites `successCriteria` in place -- exactly the shape a fully dropped
    agent uid can still perform against that copy, since it is a courtesy
    mirror, never trusted. `RunDir.read_tasks`/`read_tasks_result` read only
    the protected copy, so this lands nowhere the engine ever looks: the run
    proceeds exactly like `test_vigilant_verify_fail_then_recovery` above
    (one retry, then both tasks validated), oblivious, and the persisted
    record -- live and archived alike -- carries the ORIGINAL criteria
    throughout. task 008/024's own detect-and-refuse marker
    (`LoopSupervisor._check_criteria_edits`) is still very much alive --
    `tests/test_criteria_fingerprint.py`/`test_contract_events.py` pin it
    against a rewrite landed the one way that still reaches the record,
    through `write_tasks()` itself -- this test just no longer has a way to
    DEMONSTRATE that path, because the raw-file-write vector it used to use
    no longer lands anywhere that matters.
    """
    e = engine_factory(
        job={"on_complete": "idle", "vigilant": True},
        stub_env={"STUB_TASKS": "2", "STUB_VERIFY_FAILS": "1",
                  "STUB_REWRITE_CRITERIA": "1"},
    )
    e.wait_api()
    e.wait_state(("succeeded",), timeout=120)

    status = json.loads((e.run_dir / "status.json").read_text())
    assert status["state"] == "succeeded" and status["verdict"] == "verified", (
        "a rewrite confined to the view copy must never keep the run from "
        f"verifying normally, got {status}")

    # No refusal, no forced finding -- there was never anything on the
    # AUTHORITATIVE record to refuse in the first place.
    events = [json.loads(line) for line
              in (e.run_dir / "events.jsonl").read_text().splitlines()
              if line.strip()]
    assert not [ev for ev in events
                if ev.get("type") == "task.criteria_edit_refused"]
    assert not [ev for ev in events
                if ev.get("type") == "review.criteria_tamper_finding"]
    assert not (e.run_dir / "review-findings.json").exists() or json.loads(
        (e.run_dir / "review-findings.json").read_text()) == []

    # Both tasks validated, the retried one carrying validationAttempts==1 --
    # exactly `test_vigilant_verify_fail_then_recovery`'s shape -- and neither
    # carries the stub's rewrite suffix or the tamper marker anywhere. A run
    # that verifies on its first approach archives nothing under
    # `approaches/` at all (that only happens at a rejection/replan
    # boundary, which never occurs here), so the live record is the whole
    # check.
    doc_path = e.run_dir / "tasks.json"
    tasks = json.loads(doc_path.read_text())["tasks"]
    assert len(tasks) == 2, (doc_path, tasks)
    assert all(t["status"] == "validated" for t in tasks), (doc_path, tasks)
    retried = [t for t in tasks if t.get("validationAttempts", 0) >= 1]
    assert len(retried) == 1, (doc_path, tasks)
    for t in tasks:
        assert "(rewritten by worker)" not in t["successCriteria"], (doc_path, t)
        assert t.get("criteriaEditedAfterValidationFailure") is not True, (doc_path, t)


# The engine calls a failed attempt "instant" from its measured wall time (under
# INSTANT_FAILURE_MAX_DURATION_S, 5 s). The stub's verify error reports billed
# tokens and reads as an infra fault: under that time the verify phase's own
# bounded retry counts it, at or over it the infra wrapper refunds it and runs
# one verify more, which a slow agent's start of the stub was enough for.
UNTIMED_ENGINE = """#!{python}
import sys

from ralphd.engine.loop import LoopSupervisor
from ralphd.engine.main import main

LoopSupervisor.INSTANT_FAILURE_MAX_DURATION_S = float("inf")
sys.exit(main())
"""


@pytest.fixture
def untimed_engine_factory(engine_factory, tmp_path, monkeypatch):
    """`engine_factory`, starting the same engine but one on which no attempt's
    real duration can reach the instant-failure limit."""
    launcher = tmp_path / "untimed" / "ralphd-engine"
    launcher.parent.mkdir()
    launcher.write_text(UNTIMED_ENGINE.format(python=sys.executable))
    launcher.chmod(0o755)
    # the name the factory's own `LiveRun` spawns: pytest's copy of conftest
    monkeypatch.setitem(engine_factory.__globals__, "RALPHD_ENGINE", launcher)
    return engine_factory


def test_vigilant_verify_transient_error_retries(untimed_engine_factory):
    """Regression (task 050): a verify iteration that errors out mid-stream
    (agent/provider failure, e.g. a Bedrock 502) before ever emitting a
    verdict sentinel must NOT be scored as a validation failure -- the
    engine retries verification instead, leaving the task's status and
    validationAttempts completely untouched, and the retry succeeds."""
    e = untimed_engine_factory(
        job={"on_complete": "idle", "vigilant": True},
        stub_env={"STUB_TASKS": "1", "STUB_VERIFY_ERRORS": "1"},
    )
    e.wait_api()
    e.wait_state(("succeeded",), timeout=90)

    status = json.loads((e.run_dir / "status.json").read_text())
    assert status["state"] == "succeeded"
    assert status["verdict"] == "verified"

    # Phase sequence: planning, worker, verify(error), verify(pass), review
    iters = sorted((e.run_dir / "iterations").iterdir())
    metas = [json.loads((d / "meta.json").read_text()) for d in iters]
    phases = [m["phase"] for m in metas]
    assert phases == ["planning", "worker", "verify", "verify", "review"]

    verify_metas = [m for m in metas if m["phase"] == "verify"]
    assert len(verify_metas) == 2
    assert verify_metas[0]["verifyOutcome"] == "error"
    assert verify_metas[1]["verifyOutcome"] == "pass"

    # The task was never scored as a validation failure: status went
    # straight to validated (task 020), validationAttempts was never
    # incremented, and no validationNotes were ever set.
    tasks = json.loads((e.run_dir / "tasks.json").read_text())["tasks"]
    assert len(tasks) == 1
    assert tasks[0]["status"] == "validated"
    assert tasks[0].get("validationAttempts", 0) == 0
    assert not tasks[0].get("validationNotes")

    # taskVerified signal emitted once (for the retry that actually passed)
    events_text = (e.run_dir / "events.jsonl").read_text()
    events = [json.loads(line) for line in events_text.splitlines() if line.strip()]
    tv_events = [ev for ev in events
                 if ev.get("type") == "signal" and ev.get("signal") == "taskVerified"]
    assert len(tv_events) == 1

    # Never recorded as a task validation failure
    task_events = [ev for ev in events
                   if ev.get("type") == "task" and ev.get("newStatus") == "validation-failed"]
    assert task_events == []

    # A warning log names the retry and makes explicit that no validation
    # attempt was consumed
    warn_logs = [ev for ev in events
                 if ev.get("type") == "log" and ev.get("level") == "warning"
                 and "retrying verification" in ev.get("message", "")]
    assert len(warn_logs) == 1
    assert "without consuming a validation attempt" in warn_logs[0]["message"]


def test_vigilant_verify_error_exhausts_retries_without_failing_task(
        untimed_engine_factory):
    """Regression (task 050): if a verify iteration keeps erroring out past
    the bounded retry budget, the engine still must not mark the task
    validation-failed or touch validationAttempts -- it just gives up on
    verifying (for now) and surfaces an error log, leaving the task's status
    exactly as the worker left it."""
    e = untimed_engine_factory(
        job={"on_complete": "idle", "vigilant": True},
        stub_env={"STUB_TASKS": "1", "STUB_VERIFY_ERRORS": "999"},
    )
    e.wait_api()
    e.wait_state(("succeeded",), timeout=90)

    # Phase sequence: planning, worker, verify x4 (1 initial + 3 retries,
    # all erroring), review -- the un-verified task doesn't block review.
    iters = sorted((e.run_dir / "iterations").iterdir())
    metas = [json.loads((d / "meta.json").read_text()) for d in iters]
    phases = [m["phase"] for m in metas]
    assert phases == ["planning", "worker", "verify", "verify", "verify", "verify", "review"]

    verify_metas = [m for m in metas if m["phase"] == "verify"]
    assert len(verify_metas) == 4
    assert all(m["verifyOutcome"] == "error" for m in verify_metas)

    # Task 020: the vigilant claim state the worker left behind was
    # relabelled `awaiting-validation` before verify ever ran; verify never
    # reached a verdict (infra error, retries exhausted), so that is
    # EXACTLY where it stays -- "leaving the task's status ... exactly as
    # the worker left it" now reads as this docstring's promise about the
    # vigilant claim state, not the pre-020 literal `completed`.
    tasks = json.loads((e.run_dir / "tasks.json").read_text())["tasks"]
    assert len(tasks) == 1
    assert tasks[0]["status"] == "awaiting-validation"
    assert tasks[0].get("validationAttempts", 0) == 0
    assert not tasks[0].get("validationNotes")

    events_text = (e.run_dir / "events.jsonl").read_text()
    events = [json.loads(line) for line in events_text.splitlines() if line.strip()]
    tv_events = [ev for ev in events
                 if ev.get("type") == "signal" and ev.get("signal") == "taskVerified"]
    assert tv_events == []
    task_events = [ev for ev in events
                   if ev.get("type") == "task" and ev.get("newStatus") == "validation-failed"]
    assert task_events == []
    error_logs = [ev for ev in events
                 if ev.get("type") == "log" and ev.get("level") == "error"
                 and "kept erroring" in ev.get("message", "")]
    assert len(error_logs) == 1
    assert "not a validation failure" in error_logs[0]["message"]


def test_vigilant_three_strikes_are_labelled_and_routed_to_review(engine_factory):
    """Vigilant 3-strikes: a task that persistently fails verification is set to
    `failed` after exactly 3 attempts.

    RETARGETED by task 024 (#33), a documented contract change. This test used
    to assert `e.proc.wait() != 0` and `state != "succeeded"`: with every task
    `failed` no `<promise>COMPLETE</promise>` was ever legitimate again, so the
    run could not reach `review` at all and died unverified with nobody having
    looked at it (the `043d` incident, escapable only by an operator editing
    `tasks.json`). Now the engine labels its own verdict
    (`failureKind: "validation-exhausted"`, which tells "the rounds are used up"
    apart from "a requirement was judged unmet") and, once no task is actionable,
    routes to `review` -- which decides. The three-strikes bookkeeping itself is
    unchanged and still asserted here."""
    e = engine_factory(
        job={"on_complete": "exit", "vigilant": True,
             "iterations": 20, "max_approaches": 1},
        stub_env={"STUB_VERIFY_FAILS": "999"},
    )
    # v0.41 A.4: under `dead_end: pause` each exhausted task parks the run;
    # the operator answers it and the run carries on as before.
    answer_dead_end_parks(e)
    assert wait_engine_exit(e, timeout=120) == 0

    status = json.loads((e.run_dir / "status.json").read_text())
    assert status["state"] == "succeeded" and status["verdict"] == "verified"

    tasks = json.loads((e.run_dir / "tasks.json").read_text())["tasks"]
    failed_tasks = [t for t in tasks if t["status"] == "failed"]
    assert len(failed_tasks) >= 1
    for ft in failed_tasks:
        assert ft.get("validationAttempts") == 3
        # the verdict was not bought by relabelling the record
        assert ft.get("failureKind") == "validation-exhausted"

    # The first-worked task had exactly 3 verify iterations, all failing
    first_failed = failed_tasks[0]
    fid = first_failed["id"]
    iters = sorted((e.run_dir / "iterations").iterdir())
    metas = [json.loads((d / "meta.json").read_text()) for d in iters]
    verify_metas_for_fid = [
        m for m in metas
        if m.get("phase") == "verify" and m.get("verifiedTask") == fid
    ]
    assert len(verify_metas_for_fid) == 3
    assert all(m["verifyOutcome"] == "fail" for m in verify_metas_for_fid)

    # No taskVerified signals emitted (all verifications failed)
    events_text = (e.run_dir / "events.jsonl").read_text()
    events = [json.loads(line) for line in events_text.splitlines() if line.strip()]
    tv_events = [ev for ev in events
                 if ev.get("type") == "signal" and ev.get("signal") == "taskVerified"]
    assert len(tv_events) == 0

    # The route into review is the engine's, taken deliberately and loudly --
    # not the worker claiming COMPLETE, and not the stagnation guard.
    logs = "\n".join(ev.get("message") or "" for ev in events
                     if ev.get("type") == "log")
    assert "routing to review" in logs, logs
    assert "(validation-exhausted)" in logs, logs
    assert "no task progress" not in logs, logs
    assert not [ev for ev in events
                if ev.get("type") == "signal" and ev.get("signal") == "COMPLETE"]


def test_non_vigilant_no_verify_iterations(engine_factory):
    """Non-vigilant mode: no verify iterations are produced; the job runs the
    standard planning → worker×n → review sequence and ends succeeded."""
    e = engine_factory(job={"on_complete": "exit"})  # vigilant not set
    assert wait_engine_exit(e, timeout=60) == 0

    status = json.loads((e.run_dir / "status.json").read_text())
    assert status["state"] == "succeeded"
    assert status["verdict"] == "verified"

    # No iteration should have phase 'verify' in meta.json files
    iters = sorted((e.run_dir / "iterations").iterdir())
    metas = [json.loads((d / "meta.json").read_text()) for d in iters]
    phases = [m["phase"] for m in metas]
    assert "verify" not in phases

    # Standard planning + 2 workers + review
    assert phases == ["planning", "worker", "worker", "review"]

    # Confirm via API as well
    e2 = engine_factory(job={"on_complete": "idle"})  # second engine to check API
    e2.wait_api()
    e2.wait_state(("succeeded",), timeout=60)
    _, iterations = e2.api("GET", "/iterations")
    assert all(i["phase"] != "verify" for i in iterations)


def test_docker_siblings_guidance_in_prompt(engine_factory, tmp_path):
    """With RALPHD_HOST_WORKSPACE set (ralphctl --allow-docker), every prompt
    carries a Docker siblings section pointing the agent at HOST paths."""
    e = engine_factory(job={"on_complete": "exit"},
                       stub_env={**stub_client_env(tmp_path),
                                 "RALPHD_HOST_WORKSPACE": "/host/path/ws",
                                 "RALPHD_HOST_RUN_DIR": "/host/path/run",
                                 "RALPHD_RUN_ID": "e2e"})
    assert wait_engine_exit(e, timeout=60) == 0
    # the terminal reap asked the stub client, never the host's
    assert ("ps -a --no-trunc --filter label=ralphd.run=e2e "
            "--filter label=ralphd.role=sibling --format "
            '{{.ID}}\t{{.Label "ralphd.role"}}\t{{.Label "ralphd.reap"}}\t{{.Names}}') in stub_client_calls(tmp_path)
    prompt = (e.run_dir / "iterations" / "0001" / "prompt.md").read_text()
    assert "## Docker siblings" in prompt
    assert "/host/path/ws" in prompt
    assert "/host/path/run" in prompt
    assert "ralphd.run=$RALPHD_RUN_ID" in prompt


def test_no_docker_siblings_guidance_without_env(engine_factory):
    e = engine_factory(job={"on_complete": "exit"})
    assert wait_engine_exit(e, timeout=60) == 0
    prompt = (e.run_dir / "iterations" / "0001" / "prompt.md").read_text()
    assert "Docker siblings" not in prompt


def test_api_token_auth(engine_factory, tmp_path, monkeypatch):
    # monkeypatch.setenv (task 003, G.3): scoped to this test, restored
    # automatically even on failure -- a plain `os.environ[...] =` write
    # here is a global mutation any other test in the same worker process
    # could observe under a parallel (`-n 8`) run.
    monkeypatch.setenv("RALPHD_API_TOKEN", "sekret")
    e = engine_factory()
    e.wait_api()  # healthz is unauthenticated
    with pytest.raises(urllib.error.HTTPError) as exc:
        e.api("GET", "/status")
    assert exc.value.code == 401
    req = urllib.request.Request(f"http://127.0.0.1:{e.port}/status")
    req.add_header("Authorization", "Bearer sekret")
    with urllib.request.urlopen(req, timeout=scaled(10)) as resp:
        assert resp.status == 200


# -- self-protection: --help/--version must be pristine (PRD req 29a) -----
def _snapshot(path: Path) -> set[str]:
    return {str(p.relative_to(path)) for p in path.rglob("*")}


@pytest.mark.parametrize("flag", ["--help", "-h", "--version"])
def test_engine_help_version_pristine_and_exit_zero(tmp_path, flag):
    """In an empty tmp dir with no RALPHD_* env, --help/--version must exit 0,
    print usage/version, and leave the cwd byte-identical: no dirs/files
    created, no server started, no port bound."""
    workdir = tmp_path / "pristine"
    workdir.mkdir()
    before = _snapshot(workdir)

    env = {k: v for k, v in os.environ.items() if not k.startswith("RALPHD_")}
    env["PATH"] = f"{RALPHD_ENGINE.parent}:{os.environ['PATH']}"
    # task 010: --help/--version exit inside argparse, before any HOME-
    # touching code runs (engine/main.py's own comment on this), but this
    # spawn is still isolated from the real ambient $HOME on principle --
    # never rely on "this particular flag happens to be safe" surviving a
    # future refactor.
    env["HOME"] = str(tmp_path / "home")

    proc = subprocess.run(
        [str(RALPHD_ENGINE), flag], cwd=workdir, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=10)

    assert proc.returncode == 0
    if flag == "--version":
        assert "ralphd-engine" in proc.stdout
    else:
        assert "usage:" in proc.stdout

    after = _snapshot(workdir)
    assert before == after, f"pristine-dir violated: created {after - before}"

    # No server was started / port bound: subprocess.run() only returns
    # because the process exited on its own (a bound uvicorn server would
    # block forever serving, not return within the timeout), and the
    # "API listening" log line the real startup path emits is absent.
    assert "API listening" not in proc.stdout


# -- self-protection: exclusive run-dir lock (PRD req 29b) ----------------

def test_second_engine_on_locked_run_dir_refused_first_keeps_serving(
        engine_factory):
    """A second ralphd-engine pointed at a run dir a live engine already
    holds must exit with a documented distinct exit code and a clear
    diagnostic on stderr, while the first engine keeps serving /healthz."""
    e1 = engine_factory(job={"on_complete": "idle"})
    e1.wait_api()

    # engine_factory() reuses the same tmp_path -> same run_dir/config_dir,
    # so e2 points at the exact run dir e1 already holds the flock on.
    e2 = engine_factory(job={"on_complete": "idle"})
    rc = wait_engine_exit(e2, timeout=15)
    out = e2.proc.stdout.read()

    assert rc == 3, f"expected documented lock-refused exit code 3, got {rc}: {out}"
    assert "locked by another live engine" in out
    assert str(e1.run_dir) in out

    # e1 is unaffected and still serving.
    status, _ = e1.api("GET", "/healthz")
    assert status == 200


def test_locked_run_dir_available_again_after_sigkill(engine_factory):
    """flock releases on process death: after SIGKILL of the holder, a new
    engine started against the same run dir must NOT see a stale-lock false
    positive."""
    e1 = engine_factory(job={"on_complete": "idle"})
    e1.wait_api()

    e1.proc.kill()  # SIGKILL, not a pattern-based pkill; we own this PID
    assert wait_engine_exit(e1, timeout=10) == -9 or e1.proc.returncode is not None

    e2 = engine_factory(job={"on_complete": "idle"})
    e2.wait_api(timeout=15)
    status, _body = e2.api("GET", "/healthz")
    assert status == 200


def test_get_logs_whole_job_merge_and_tail(engine_factory):
    """GET /logs merges every iteration's transcript in order, bracketed by
    synthetic ralphd.iteration start/end boundary lines carrying
    number/phase/model/approach (end also exit/error/usage); ?tail=N bounds
    transcript lines only, boundaries are not counted."""
    e = engine_factory(job={"on_complete": "idle"})
    e.wait_api()
    e.wait_state(("succeeded",), timeout=60)

    iters = sorted((e.run_dir / "iterations").iterdir())
    metas = [json.loads((d / "meta.json").read_text()) for d in iters]
    transcripts = [(d / "output.jsonl").read_text().splitlines() for d in iters]

    raw = e.api_raw("/logs")
    lines = [json.loads(line) for line in raw.splitlines() if line.strip()]

    # boundaries frame every iteration, in order, carrying the right fields
    boundary_pairs = []
    idx = 0
    for meta, transcript in zip(metas, transcripts):
        start = lines[idx]
        assert start["type"] == "ralphd.iteration" and start["event"] == "start"
        assert start["number"] == meta["number"]
        assert start["phase"] == meta["phase"]
        assert start["model"] == meta["model"]
        assert start["approach"] == meta["approach"]
        idx += 1
        for raw_line in transcript:
            assert lines[idx] == json.loads(raw_line)
            idx += 1
        end = lines[idx]
        assert end["type"] == "ralphd.iteration" and end["event"] == "end"
        assert end["number"] == meta["number"]
        assert end["exitCode"] == meta["exitCode"]
        assert end["error"] == meta.get("error")
        assert end["usage"] == meta.get("usage")
        idx += 1
        boundary_pairs.append((start, end))
    assert idx == len(lines)  # nothing extra, nothing missing

    total_content_lines = sum(len(t) for t in transcripts)
    assert total_content_lines >= len(iters)  # sanity: every iteration produced output

    # ?tail=N bounds transcript (non-boundary) lines only
    tail_n = 3
    tail_raw = e.api_raw(f"/logs?tail={tail_n}")
    tail_lines = [json.loads(line) for line in tail_raw.splitlines() if line.strip()]
    content = [l for l in tail_lines if l.get("type") != "ralphd.iteration"]
    assert len(content) == tail_n
    # the tailed content lines are exactly the last tail_n transcript lines
    all_content_raw = [json.loads(l) for t in transcripts for l in t]
    assert content == all_content_raw[-tail_n:]


def test_get_logs_follow_streams_across_iteration_boundaries(engine_factory):
    """GET /logs?follow=true&tail=N opened early on a slow multi-iteration
    job delivers lines from at least two different iterations on the same
    open connection, and the stream closes once the job reaches a terminal
    state (never hangs forever, never truncates before the job finishes)."""
    # task 009 (B.3): reduced -- no immediate-state race (the assertion is
    # over the whole connection's lifetime, not a single instant), so this
    # just needs enough real spacing between iterations for the follow
    # stream's reader to observe >=2 distinct iteration numbers before the
    # job (3 fast tasks) reaches its terminal state.
    e = engine_factory(job={"on_complete": "idle"},
                       stub_env={"STUB_SLEEP": "0.1", "STUB_TASKS": "3"})
    e.wait_api()

    req = urllib.request.Request(
        f"http://127.0.0.1:{e.port}/logs?follow=true&tail=5")
    seen_iteration_numbers = set()
    saw_end_of_stream = False
    with urllib.request.urlopen(req, timeout=scaled(90)) as resp:
        for raw in resp:
            line = raw.decode().strip()
            if not line:
                continue
            obj = json.loads(line)
            if obj.get("type") == "ralphd.iteration":
                seen_iteration_numbers.add(obj["number"])
        saw_end_of_stream = True  # the generator returned -> server closed cleanly

    assert saw_end_of_stream
    assert len(seen_iteration_numbers) >= 2
    # the stream only closed because the job had already reached a terminal
    # state by then (never truncates mid-job)
    status = json.loads((e.run_dir / "status.json").read_text())
    assert status["state"] == "succeeded"

    # a plain (non-follow) /logs now matches: every iteration present, in order
    full_raw = e.api_raw("/logs")
    full_numbers = [json.loads(l)["number"] for l in full_raw.splitlines()
                    if json.loads(l).get("type") == "ralphd.iteration"
                    and json.loads(l)["event"] == "start"]
    assert full_numbers == sorted(full_numbers)
    assert seen_iteration_numbers <= set(full_numbers)

    # engine stays up (idle mode); shut it down cleanly
    e.api("POST", "/shutdown")
    assert wait_engine_exit(e, timeout=10) == 0


def test_task_in_progress_visible_while_worker_iteration_running(engine_factory, tmp_path):
    """`GET /tasks` re-reads `tasks.json` from disk on every call, so an
    operator watching `ralphctl tasks` (or the hub) during an iteration
    sees the exact task being worked *while the iteration is still
    running* -- with no engine-side poll required (task 022, requirement
    F: the engine's own `_poll_task_changes`, the 0.25s background poller
    that used to re-read `tasks.json` purely to turn this into a live
    `task` *event*, is retired). Since task 116, the harness itself claims
    the task -- writes `in-progress` and emits the matching `task` event --
    strictly BEFORE spawning the worker subprocess for iteration 2, so the
    stub's `STUB_SLEEP` window (it does no file write of its own for this
    any more; the harness's pre-spawn write already happened) gives this
    test a real window in which the iteration is still running (no
    meta.json endedAt yet) but tasks.json already shows in-progress.

    The second half proves both halves of requirement F's rule at once:
    a status never changes mid-hat (so the ONLY `task` events for 001 are
    the harness's own pending->in-progress claim, which lands strictly
    BEFORE iteration 2 even starts, and the pending->completed... no --
    in-progress->completed move applied from the worker's JSON verdict,
    which lands strictly AFTER iteration 2's `iteration.end`) -- there is
    no third, mid-hat event for the transient state, because there is no
    transient state left to observe: the harness already committed
    in-progress before iteration 2's subprocess so much as started."""
    # task 009 (B.3): STUB_HOLD_FILE/STUB_HOLD_PHASE="worker" holds the
    # single task's worker iteration open, deterministically, after the
    # harness's own pre-spawn in-progress write -- the polling loop below
    # is now guaranteed to observe in-progress-while-running on its very
    # first pass, instead of racing a fixed STUB_SLEEP window.
    hold_file = tmp_path / "hold-in-progress-visible"
    e = engine_factory(job={"on_complete": "idle"},
                       stub_env={"STUB_TASKS": "1", "STUB_HOLD_FILE": str(hold_file),
                                "STUB_HOLD_PHASE": "worker", "STUB_HOLD_TIMEOUT_S": "30"})
    e.wait_api()
    e.wait_state(("running",))

    # -- poll GET /tasks until we observe in-progress while iteration 2
    # (the first worker iteration) has not yet ended -----------------------
    deadline = time.time() + 20
    observed_in_progress_while_running = False
    while time.time() < deadline:
        _code, tasks = e.api("GET", "/tasks")
        if "tasks" not in tasks:
            time.sleep(0.1)
            continue
        statuses = {t["id"]: t["status"] for t in tasks["tasks"]}
        meta_path = e.run_dir / "iterations" / "0002" / "meta.json"
        iteration_still_running = (
            meta_path.exists()
            and "endedAt" not in json.loads(meta_path.read_text()))
        if statuses.get("001") == "in-progress" and iteration_still_running:
            observed_in_progress_while_running = True
            break
        if statuses.get("001") == "completed":
            break  # too slow to catch it -- fail below with context
        time.sleep(0.1)
    assert observed_in_progress_while_running, (
        f"never observed task 001 as in-progress while its worker iteration "
        f"was still running; last statuses seen: {statuses}")

    hold_file.touch()  # release: let the held worker iteration finish

    e.wait_state(("succeeded",))

    # -- exactly the two "task" events requirement F's step-transition rule
    # allows: the harness's own pending -> in-progress claim (strictly
    # BEFORE iteration 2 starts) and the completed move applied from the
    # worker's JSON verdict (strictly AFTER iteration 2's "iteration.end") --
    # never a change while the hat itself is running -----------------------
    req = urllib.request.Request(f"http://127.0.0.1:{e.port}/events?since=0")
    task_events_for_001 = []
    saw_iteration_2_start_idx = None
    saw_iteration_2_end_idx = None
    with urllib.request.urlopen(req, timeout=scaled(10)) as resp:
        for idx, raw in enumerate(resp):
            line = raw.decode().strip()
            if not line.startswith("data: "):
                continue
            obj = json.loads(line[6:])
            if obj.get("type") == "task" and obj.get("taskId") == "001":
                task_events_for_001.append((idx, obj))
            if (obj.get("type") == "iteration.start" and obj.get("number") == 2
                    and saw_iteration_2_start_idx is None):
                saw_iteration_2_start_idx = idx
            if (obj.get("type") == "iteration.end" and obj.get("number") == 2
                    and saw_iteration_2_end_idx is None):
                saw_iteration_2_end_idx = idx
            if obj.get("type") == "state" and obj.get("state") in (
                    "succeeded", "failed", "aborted"):
                # /events replays the log then holds the connection open
                # with a keepalive forever (steering note 004) -- it never
                # ends on its own, so this reader must break on the
                # terminal state event itself rather than rely on EOF.
                break
    in_progress_events = [(idx, obj) for idx, obj in task_events_for_001
                          if obj.get("newStatus") == "in-progress"]
    completed_events = [(idx, obj) for idx, obj in task_events_for_001
                        if obj.get("newStatus") == "completed"]
    assert len(in_progress_events) == 1, task_events_for_001
    assert in_progress_events[0][1].get("oldStatus") == "pending"
    assert saw_iteration_2_start_idx is not None
    assert in_progress_events[0][0] < saw_iteration_2_start_idx
    assert completed_events, task_events_for_001
    assert saw_iteration_2_end_idx is not None
    assert all(idx > saw_iteration_2_end_idx for idx, _obj in completed_events)


def test_worker_dispatch_write_records_assigned_task_and_tier(engine_factory, tmp_path):
    """Task 027 (PRD requirement F.1, #158/#194): `iterations/NNNN/meta.json`
    carries the assigned task id and the effective tier from its DISPATCH
    write -- the one made before the subprocess is even spawned -- not only
    once the iteration ends. Uses the same `STUB_HOLD_FILE`/`STUB_HOLD_PHASE`
    seam as `test_task_in_progress_visible_while_worker_iteration_running`
    just above to observe the held (still-running, no `endedAt` yet) worker
    iteration's own `meta.json` mid-flight, and `wait_hold_entered` to avoid
    racing the held child's own startup the way task 019's follow-on fix
    already documents.
    """
    hold_file = tmp_path / "hold-dispatch-meta"
    e = engine_factory(job={"on_complete": "idle"},
                       stub_env={"STUB_TASKS": "1", "STUB_HOLD_FILE": str(hold_file),
                                "STUB_HOLD_PHASE": "worker", "STUB_HOLD_TIMEOUT_S": "30"})
    e.wait_api()
    e.wait_state(("running",))
    assert wait_hold_entered(hold_file) == "worker"

    # iteration 2 is the first worker iteration (1 is planning) -- its
    # meta.json must already carry both new keys while the held subprocess
    # is still running (no `endedAt` yet: this IS the dispatch write, not
    # the end-of-iteration one).
    meta_path = e.run_dir / "iterations" / "0002" / "meta.json"
    deadline = time.time() + 20
    meta = {}
    while time.time() < deadline:
        if meta_path.exists():
            meta = json.loads(meta_path.read_text())
            if meta.get("phase") == "worker":
                break
        time.sleep(0.05)
    assert meta.get("phase") == "worker", meta
    assert "endedAt" not in meta, (
        "observed meta.json after it ended -- no longer proves this is the "
        "dispatch write")
    assert meta.get("assignedTaskId") == "001", meta
    assert meta.get("effectiveTier") == "normal", meta

    # the existing keys this write already made are untouched additions,
    # not replacements
    for key in ("number", "phase", "model", "approach", "startedAt",
               "steeringDelivered", "steeringConsumed"):
        assert key in meta, (key, meta)

    hold_file.touch()  # release: let the held worker iteration finish
    e.wait_state(("succeeded",))
    e.api("POST", "/shutdown")
    assert wait_engine_exit(e, timeout=10) == 0


def test_open_events_reader_does_not_hold_an_exhausted_engine_up(
        engine_factory, tmp_path):
    """A run that holds `exhausted` (v0.36 requirement G) is resumable, so the
    engine process exits on its own at once -- `--no-detach` and `watch` follow
    `/events` and only stop reading on a terminal state they recognise, which a
    resumable hold is not. The API therefore has to end an `/events` stream
    itself once this process's job is over; before it did, the open reader
    held uvicorn's graceful shutdown (and so the engine) up forever while the
    reader waited for the engine to go away."""
    hold_file = tmp_path / "hold-exhausted"
    e = engine_factory(job={"on_complete": "exit", "iterations": 3,
                            "max_approaches": 1},
                       stub_env={"STUB_TASKS": "5", "STUB_HOLD_FILE": str(hold_file),
                                 "STUB_HOLD_PHASE": "worker",
                                 "STUB_HOLD_TIMEOUT_S": "30"})
    e.wait_api()
    assert wait_hold_entered(hold_file) == "worker"
    req = urllib.request.Request(f"http://127.0.0.1:{e.port}/events?since=0")
    states = []
    deadline = time.time() + 45
    with urllib.request.urlopen(req, timeout=scaled(60)) as resp:
        hold_file.touch()
        for raw in resp:  # no break on the state: the stream must reach EOF
            assert time.time() < deadline, f"stream never ended: {states}"
            line = raw.decode().strip()
            if line.startswith("data: "):
                obj = json.loads(line[6:])
                if obj.get("type") == "state":
                    states.append(obj.get("state"))
    assert states[-1] == "exhausted", states
    assert wait_engine_exit(e, timeout=30) == 1
