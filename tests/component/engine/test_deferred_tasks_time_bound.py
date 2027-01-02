"""Decision 10 / D.1, D.5, E.6: the release conditions of a deferral are
independent. A worker may wait on tasks AND a time bound with no command
(`untilTasks` with `deferredUntil`, or with a time-string `until`); the bound is
validated, persisted as `deferredUntil` and releases the deferral
(`releasedBy: timeout`). `POST /tasks/{id}/undefer` recognises a deferral that
waits only on tasks, queues the release without writing state, and the loop
releases it once (`releasedBy: operator`), removing only the `dependsOn` edges
the deferral itself added. A dead task among those added edges neither masks an
alternate release trigger nor parks the plan as unreachable while that trigger
is still live; ordinary required dependencies still gate selection.

Fake hats, a fake clock and a scripted poll runner: nothing sleeps.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import re
from pathlib import Path

import httpx
import pytest

from ralphd.engine import scheduler, transitions
from ralphd.engine import state as state_module
from ralphd.engine.api import create_app
from ralphd.engine.deferral_poll import PollResult
from ralphd.engine.loop import LoopSupervisor
from ralphd.engine.runner import IterationResult
from ralphd.engine.state import RunDir, atomic_write_json, utc_from_epoch
from tests.conftest import scripted_supervisor
from tests.event_wait import scaled

M = "001"
ORD = "002"
FIX = "003"
OTHER = "004"
CMD = "test -f build/done.marker"
REASON = "the measurement is red; fixing it is its own work"
NOW = 1_900_000_000.0


def _at(seconds: float) -> str:
    return utc_from_epoch(NOW + seconds)


def _ok(text: str) -> IterationResult:
    r = IterationResult(exit_code=0)
    r.final_text = text
    r.duration_s = 5.0
    r.usage = {"input": 10, "output": 5, "totalTokens": 15}
    return r


def _reply(payload: dict) -> IterationResult:
    return _ok("waiting.\n" + json.dumps(payload))


def _complete(tid: str) -> IterationResult:
    return _ok(json.dumps({"verdict": "complete", "task_id": tid}))


def _assigned(prompt: str) -> str:
    return re.search(r"- \*\*id\*\*: (\S+)", prompt).group(1)


def _complete_assigned(sup, prompt) -> IterationResult:
    return _complete(_assigned(prompt))


def _verified(sup, prompt) -> IterationResult:
    return _ok(json.dumps({"verdict": "verified"}))


def _row(tid, status="pending", **over) -> dict:
    row = {"id": tid, "title": f"task {tid}", "status": status,
           "successCriteria": f"{tid} works"}
    row.update(over)
    return row


class Clock:
    def __init__(self, now: float = NOW):
        self.now = now

    def __call__(self) -> float:
        return self.now


class Polls:
    def __init__(self, *script):
        self.script = list(script)
        self.calls = 0

    async def __call__(self, cmd, *, cwd, bound_s, extra_env=None):
        self.calls += 1
        step = self.script[min(self.calls - 1, len(self.script) - 1)]
        return PollResult(*step)


_supervisor = scripted_supervisor(run_id="time-bound", iterations=30,
                                  max_approaches=1, vigilant=False,
                                  on_complete="exit",
                                  infra_outage_budget_s=1000.0)


def _sup(root: Path, handlers: dict, tasks: list[dict], clock: Clock,
         polls: Polls | None = None, **cfg) -> LoopSupervisor:
    RunDir(root=root).update_status(state="starting")
    sup = _supervisor(root, handlers, **cfg)
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": tasks})
    sup.iterations_used = 1
    sup._now_epoch = clock  # type: ignore[method-assign]
    sup._deadline_epoch = NOW + 10**9
    sup._poll_runner = polls or Polls((1, False, "no"))
    return sup


def _go(sup: LoopSupervisor) -> str:
    return asyncio.run(asyncio.wait_for(sup._run_job_core(), scaled(30.0)))


def _events(root: Path, *names: str) -> list[dict]:
    p = root / "events.jsonl"
    if not p.exists():
        return []
    rows = [json.loads(x) for x in p.read_text().splitlines() if x.strip()]
    return [r for r in rows if r.get("type") in names]


def _rec(sup: LoopSupervisor, tid: str = M) -> dict:
    return next(t for t in sup.run.read_tasks()["tasks"] if t["id"] == tid)


def _released(sup: LoopSupervisor) -> list[tuple[str, str]]:
    return [(e["taskId"], e["releasedBy"]) for e in
            _events(sup.run.root, "task.deferral_released")]


# -- the contract: a task wait and a time bound, with no dummy command ---------


def _report(**extra) -> dict:
    return {"verdict": "deferred", "reason": REASON, "untilTasks": [FIX],
            **extra}


@pytest.mark.parametrize("extra", [
    {"deferredUntil": "2099-01-01T00:00:00Z"},
    {"until": "2099-01-01T00:00:00Z"},
    {"until": {"cmd": CMD, "pollEvery": "30s", "max": "5m"},
     "deferredUntil": "2099-01-01T00:00:00Z"},
    {},
], ids=["deferredUntil", "string-until", "condition-and-time", "tasks-only"])
def test_untiltasks_combines_with_a_time_bound_without_a_command(extra):
    assert transitions.worker_deferred_report_errors(_report(**extra)) == []


@pytest.mark.parametrize("extra,needle", [
    ({"deferredUntil": "soon"}, "deferredUntil"),
    ({"deferredUntil": "  "}, "deferredUntil"),
    ({"until": "tomorrow-ish"}, "until"),
    ({"until": "2099-01-01T00:00:00Z",
      "deferredUntil": "2099-01-02T00:00:00Z"}, "deferredUntil"),
    ({"until": 5}, "until"),
])
def test_a_malformed_time_bound_beside_untiltasks_is_refused(extra, needle):
    errors = transitions.worker_deferred_report_errors(_report(**extra))
    assert errors and needle in errors[0]


@pytest.mark.parametrize("extra", [
    {"deferredUntil": "2099-01-01T00:00:00Z"},
    {"until": "2099-01-01T00:00:00Z"},
], ids=["deferredUntil", "string-until"])
def test_the_bound_is_persisted_and_the_wait_stays_behind_the_tasks(
        tmp_path, extra):
    sup = _sup(tmp_path / "run", {}, [_row(M, "in-progress"), _row(FIX)],
               Clock())
    extra = {k: _at(300) for k in extra}
    assert sup._apply_worker_deferred_report(_report(**extra), M) == []
    m = _rec(sup)
    assert m["status"] == "pending"
    assert m["deferredUntil"] == _at(300)
    assert m["deferredBehind"] == [FIX] and m["dependsOn"] == [FIX]
    assert m["deferredBehindAdded"] == [FIX]
    assert "deferredCondition" not in m


def test_a_bound_past_the_job_deadline_is_refused_and_writes_nothing(tmp_path):
    sup = _sup(tmp_path / "run", {}, [_row(M, "in-progress"), _row(FIX)],
               Clock())
    sup._deadline_epoch = NOW + 100
    errors = sup._apply_worker_deferred_report(
        _report(deferredUntil=_at(500)), M)
    assert errors and "deadline" in errors[0]
    assert "deferredBehind" not in _rec(sup)
    assert _rec(sup)["status"] == "in-progress"


# -- the bound releases the deferral -----------------------------------------


def _timed_tasks(**m_over) -> list[dict]:
    return [_row(M, "pending", dependsOn=[ORD, FIX], deferredBehind=[FIX],
                 deferredBehindAdded=[FIX], deferredReason=REASON,
                 deferredUntil=_at(300), **m_over),
            _row(ORD, "validated"), _row(FIX, "pending")]


def test_the_bound_passing_releases_by_timeout_dropping_only_added_edges(
        tmp_path):
    clock = Clock(NOW + 301)
    sup = _sup(tmp_path / "run", {}, _timed_tasks(), clock)
    assert sup._apply_deferred_behind_releases() == [M]
    m = _rec(sup)
    assert m["dependsOn"] == [ORD]
    assert not {"deferredUntil", "deferredBehind", "deferredBehindAdded",
                "deferredReason"} & set(m)
    assert _released(sup) == [(M, "timeout")]
    assert sup._apply_deferred_behind_releases() == []
    assert _released(sup) == [(M, "timeout")]


def test_before_the_bound_nothing_is_released(tmp_path):
    sup = _sup(tmp_path / "run", {}, _timed_tasks(), Clock(NOW + 299))
    assert sup._apply_deferred_behind_releases() == []
    assert _rec(sup)["dependsOn"] == [ORD, FIX]
    assert _released(sup) == []


def test_an_ordinary_dependency_still_gates_after_the_bound_releases(tmp_path):
    tasks = _timed_tasks()
    tasks[1]["status"] = "pending"  # ORD, an ordinary edge, is not done
    sup = _sup(tmp_path / "run", {}, tasks, Clock(NOW + 301))
    sup._apply_deferred_behind_releases()
    assert _rec(sup)["dependsOn"] == [ORD]
    from ralphd.engine import scheduler
    picked = scheduler.select_next_task(sup.run.read_tasks()["tasks"])
    assert picked is not None and picked["id"] != M


def test_a_bound_beside_tasks_in_a_full_run_releases_by_timeout(tmp_path):
    """001 defers behind 003 (proposed in the report) with a bound at +300s;
    003's first attempt ends with the clock at +301s and the work unfinished:
    001 is released by the bound, once."""
    clock = Clock()
    order: list[str] = []

    def defer(sup, prompt):
        order.append(M)
        return _reply(_report(
            deferredUntil=_at(300),
            proposed_tasks=[{"id": FIX, "title": "fix it",
                             "successCriteria": "it is fixed"}]))

    def worker(sup, prompt):
        tid = _assigned(prompt)
        order.append(tid)
        if tid == FIX and order.count(FIX) == 1:
            clock.now = NOW + 301
            return _ok(json.dumps({"verdict": "no_verdict"}))
        return _complete(tid)

    sup = _sup(tmp_path / "run", {"worker": [defer, worker, worker, worker],
                                   "review": [_verified]},
               [_row(M, "in-progress")], clock)
    state = _go(sup)
    assert state == "succeeded", sup.run.read_status()
    # the unfinished 003 is still in progress, so it is picked up again
    # first; 001 was released by the bound and runs after it
    assert order == [M, FIX, FIX, M], order
    assert _released(sup) == [(M, "timeout")]
    assert not _events(sup.run.root, "task.undeferred")
    assert _rec(sup)["status"] == "completed"
    assert FIX not in (_rec(sup).get("dependsOn") or [])


def test_the_tasks_finishing_before_the_bound_still_release_by_tasks(
        tmp_path):
    tasks = _timed_tasks()
    tasks[2]["status"] = "validated"
    sup = _sup(tmp_path / "run", {}, tasks, Clock(NOW + 100))
    assert sup._apply_deferred_behind_releases() == [M]
    assert _released(sup) == [(M, "tasks")]
    assert _rec(sup)["dependsOn"] == [ORD, FIX]


# -- the operator's undefer of a task-only wait ------------------------------


def _route(sup: LoopSupervisor, tid: str = M) -> tuple[int, dict]:
    async def post():
        app = create_app(sup.cfg, sup.run, sup)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://engine") as client:
            resp = await client.post(f"/tasks/{tid}/undefer")
        return resp.status_code, resp.json()

    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        return pool.submit(asyncio.run, post()).result(timeout=10)


def _task_only() -> list[dict]:
    return [_row(M, "pending", dependsOn=[ORD, FIX], deferredBehind=[FIX],
                 deferredBehindAdded=[FIX], deferredReason=REASON),
            _row(ORD, "validated"), _row(FIX, "pending")]


def test_the_route_accepts_a_task_only_wait_and_writes_no_state(tmp_path):
    sup = _sup(tmp_path / "run", {}, _task_only(), Clock())
    before = sup.run.tasks_file.read_bytes()
    assert _route(sup) == (200, {"undeferring": True, "taskId": M})
    assert sup.run.tasks_file.read_bytes() == before
    assert sup._undefer_requests == [M]
    assert _events(sup.run.root, "task.undeferred",
                   "task.deferral_released") == []


def test_the_loop_releases_a_task_only_wait_once_by_operator(tmp_path):
    sup = _sup(tmp_path / "run", {}, _task_only(), Clock())
    _route(sup)
    assert sup._apply_undefer_requests() == [M]
    m = _rec(sup)
    assert m["dependsOn"] == [ORD]
    assert not {"deferredBehind", "deferredBehindAdded",
                "deferredReason"} & set(m)
    assert _released(sup) == [(M, "operator")]
    (undeferred,) = _events(sup.run.root, "task.undeferred")
    assert undeferred["by"] == "operator" and undeferred["taskId"] == M
    assert sup._apply_undefer_requests() == []
    assert sup._apply_deferred_behind_releases() == []
    assert _released(sup) == [(M, "operator")]


def test_the_route_still_refuses_a_task_that_is_not_deferred(tmp_path):
    sup = _sup(tmp_path / "run", {}, [_row(M), _row(FIX)], Clock())
    assert _route(sup)[0] == 409
    assert _route(sup, "999")[0] == 404
    assert sup._undefer_requests == []


def test_a_task_waiting_on_tasks_is_released_in_a_full_run_by_the_route(
        tmp_path):
    """001 waits on 004 alone; a fake hat POSTs the real route while 004 is
    being worked: 001 is released by the operator, once, before 004 is done."""
    clock = Clock()
    answers: list[tuple[int, dict]] = []
    order: list[str] = []

    def defer(sup, prompt):
        order.append(M)
        return _reply(_report(untilTasks=[OTHER]))

    def worker(sup, prompt):
        tid = _assigned(prompt)
        order.append(tid)
        if tid == OTHER and not answers:
            answers.append(_route(sup))
            return _ok(json.dumps({"verdict": "no_verdict"}))
        return _complete(tid)

    sup = _sup(tmp_path / "run", {"worker": [defer, worker, worker, worker],
                                   "review": [_verified]},
               [_row(M, "in-progress"), _row(OTHER)], clock)
    state = _go(sup)
    assert state == "succeeded", sup.run.read_status()
    assert answers == [(200, {"undeferring": True, "taskId": M})]
    assert _released(sup) == [(M, "operator")]
    assert len(_events(sup.run.root, "task.undeferred")) == 1
    assert order == [M, OTHER, OTHER, M], order


@pytest.mark.parametrize("consumers", [
    ("undefer", "behind"), ("behind", "undefer")])
def test_an_undefer_before_the_bound_releases_by_operator_only(
        tmp_path, consumers):
    clock = Clock(NOW + 10)
    sup = _sup(tmp_path / "run", {}, _timed_tasks(), clock)
    sup.request_undefer(M)  # accepted at +10s
    clock.now = NOW + 301   # observed after the +300s bound
    for step in consumers:
        if step == "undefer":
            sup._apply_undefer_requests()
        else:
            sup._apply_deferred_behind_releases()
    assert _released(sup) == [(M, "operator")]
    assert len(_events(sup.run.root, "task.undeferred")) == 1
    assert _rec(sup)["dependsOn"] == [ORD]


@pytest.mark.parametrize("consumers", [
    ("undefer", "behind"), ("behind", "undefer")])
def test_an_undefer_after_the_bound_loses_to_the_timeout(tmp_path, consumers):
    clock = Clock(NOW + 301)
    sup = _sup(tmp_path / "run", {}, _timed_tasks(), clock)
    sup.request_undefer(M)  # accepted at +301s, after the bound
    for step in consumers:
        if step == "undefer":
            sup._apply_undefer_requests()
        else:
            sup._apply_deferred_behind_releases()
    assert _released(sup) == [(M, "timeout")]
    assert not _events(sup.run.root, "task.undeferred")
    assert sup._undefer_requests == []


# -- a dead deferral-added dependency ----------------------------------------


def _behind_dead(doc: dict) -> dict[str, list[str]]:
    """Which tasks of the plan wait behind which dead ones."""
    return state_module.task_blocked_by_chain(
        scheduler.released_view(doc["tasks"]))


def _dead_added(dead="skipped", **m_over) -> list[dict]:
    return [_row(M, "pending", dependsOn=[FIX], deferredBehind=[FIX],
                 deferredBehindAdded=[FIX], deferredReason=REASON, **m_over),
            _row(FIX, dead)]


@pytest.mark.parametrize("dead", ["skipped", "failed"])
def test_a_dead_added_dependency_with_no_other_trigger_is_unreachable(dead):
    assert _behind_dead({"tasks": _dead_added(dead)}) == {M: [FIX]}


@pytest.mark.parametrize("dead", ["skipped", "failed"])
def test_a_live_time_bound_keeps_a_dead_added_dependency_from_dooming(dead):
    doc = {"tasks": _dead_added(dead, deferredUntil=_at(300))}
    assert _behind_dead(doc) == {}
    assert scheduler.next_step(doc).kind == scheduler.STEP_POLL


def test_a_live_poll_condition_keeps_a_dead_added_dependency_from_dooming():
    doc = {"tasks": _dead_added(
        deferredUntil=_at(300),
        deferredCondition={"cmd": CMD, "pollEvery": 30,
                           "pollStartedAt": _at(0), "deadlineAt": _at(300)})}
    assert _behind_dead(doc) == {}
    assert scheduler.next_step(doc).kind == scheduler.STEP_POLL


def test_an_ordinary_dead_dependency_still_dooms_a_deferred_task():
    tasks = _dead_added(deferredUntil=_at(300))
    tasks[0]["dependsOn"] = [ORD, FIX]
    tasks.append(_row(ORD, "failed"))
    assert _behind_dead({"tasks": tasks}) == {M: [ORD]}


def test_a_dependency_the_task_already_had_is_not_an_added_edge():
    """`untilTasks` naming a task `dependsOn` already held: that edge is
    ordinary, so its death dooms the task whatever the bound."""
    tasks = _dead_added(deferredUntil=_at(300))
    tasks[0]["deferredBehindAdded"] = []
    assert _behind_dead({"tasks": tasks}) == {M: [FIX]}


def _defer_then_fix_dies(clock, **extra):
    seen: list[str] = []

    def defer(sup, prompt):
        seen.append(M)
        return _reply(_report(
            proposed_tasks=[{"id": FIX, "title": "fix it",
                             "successCriteria": "it is fixed"}], **extra))

    def worker(sup, prompt):
        if not any(t["status"] in ("pending", "in-progress")
                   for t in sup.run.read_tasks()["tasks"]):
            return _ok(json.dumps({"verdict": "plan_complete"}))
        tid = _assigned(prompt)
        seen.append(tid)
        if tid == FIX:
            doc = sup.run.read_tasks()
            next(t for t in doc["tasks"] if t["id"] == FIX)["status"] = "skipped"
            sup.run.write_tasks(doc)
            return _ok(json.dumps({"verdict": "no_verdict"}))
        return _complete(tid)

    return {"worker": [defer, worker, worker], "review": [_verified]}, seen


def test_a_fix_that_dies_does_not_park_a_time_bounded_wait_as_unreachable(
        tmp_path):
    clock = Clock()
    handlers, seen = _defer_then_fix_dies(clock, deferredUntil=_at(300))
    sup = _sup(tmp_path / "run", handlers, [_row(M, "in-progress")], clock)
    state = _go(sup)
    assert not _events(sup.run.root, "dead_end.detected"), seen
    assert _released(sup) == [(M, "timeout")]
    assert _rec(sup)["status"] == "completed", (state, seen)
    assert seen == [M, FIX, M]
    assert "deadEnd" not in sup.run.read_status()


def test_a_fix_that_dies_still_lets_the_poll_run_and_release_by_condition(
        tmp_path):
    clock = Clock()
    polls = Polls((0, False, "ready"))
    handlers, seen = _defer_then_fix_dies(
        clock, until={"cmd": CMD, "pollEvery": "30s", "max": "5m"})
    sup = _sup(tmp_path / "run", handlers, [_row(M, "in-progress")], clock,
               polls)

    original = sup._poll_deferral_conditions

    async def ticking(force=None):
        clock.now += 31  # the first poll slot passes between passes
        return await original(force)

    sup._poll_deferral_conditions = ticking  # type: ignore[method-assign]
    state = _go(sup)
    assert polls.calls >= 1, (state, seen)
    assert not _events(sup.run.root, "dead_end.detected")
    assert _released(sup) == [(M, "condition")]
    assert _rec(sup)["status"] == "completed"


# -- the bound is persisted at the instant asked for (retry 1) ----------------
#
# A release bound is a trigger moment like the others and is compared to the
# microsecond, so it is recorded to the microsecond: a bound at +300.750 s
# truncated to +300 s would hand the release to the timeout over an operator
# request accepted at +300.250 s.

FIX2 = "005"


def _iso_us(seconds: float) -> str:
    return LoopSupervisor._moment_iso(NOW + seconds)


def _bound_epoch(sup: LoopSupervisor) -> float:
    return LoopSupervisor._parse_iso_epoch(_rec(sup)["deferredUntil"])


@pytest.mark.parametrize("key", ["deferredUntil", "until"])
@pytest.mark.parametrize("consumers", [
    ("undefer", "behind"), ("behind", "undefer")])
def test_a_sub_second_bound_is_kept_and_an_earlier_undefer_wins(
        tmp_path, key, consumers):
    """The finding's own probe: two deferral-added dependencies, one of which
    dies; the bound at +300.750 s is persisted at that instant, and the real
    route's request at +300.250 s releases by operator, once."""
    clock = Clock()
    sup = _sup(tmp_path / "run", {},
               [_row(M, "in-progress"), _row(FIX), _row(FIX2)], clock)
    report = _report(untilTasks=[FIX, FIX2], **{key: _iso_us(300.75)})
    assert sup._apply_worker_deferred_report(report, M) == []
    assert _bound_epoch(sup) == pytest.approx(NOW + 300.75, abs=1e-6)
    doc = sup.run.read_tasks()
    next(t for t in doc["tasks"] if t["id"] == FIX2)["status"] = "failed"
    sup.run.write_tasks(doc)
    clock.now = NOW + 300.25
    before = sup.run.tasks_file.read_bytes()
    assert _route(sup) == (200, {"undeferring": True, "taskId": M})
    assert sup.run.tasks_file.read_bytes() == before
    clock.now = NOW + 301
    for step in consumers:
        if step == "undefer":
            sup._apply_undefer_requests()
        else:
            sup._apply_deferred_behind_releases()
    assert _released(sup) == [(M, "operator")]
    assert len(_events(sup.run.root, "task.undeferred")) == 1
    assert not _rec(sup).get("dependsOn")


def test_an_undefer_just_after_a_sub_second_bound_loses_to_the_timeout(
        tmp_path):
    clock = Clock()
    sup = _sup(tmp_path / "run", {}, [_row(M, "in-progress"), _row(FIX)],
               clock)
    assert sup._apply_worker_deferred_report(
        _report(deferredUntil=_iso_us(300.75)), M) == []
    clock.now = NOW + 300.9  # after the bound, before the next whole second
    sup.request_undefer(M)
    sup._apply_undefer_requests()
    sup._apply_deferred_behind_releases()
    assert _released(sup) == [(M, "timeout")]
    assert not _events(sup.run.root, "task.undeferred")


def test_a_whole_second_bound_keeps_the_engine_s_whole_second_form(tmp_path):
    sup = _sup(tmp_path / "run", {}, [_row(M, "in-progress"), _row(FIX)],
               Clock())
    assert sup._apply_worker_deferred_report(
        _report(deferredUntil=_iso_us(300)), M) == []
    assert _rec(sup)["deferredUntil"] == _at(300)


@pytest.mark.parametrize("extra,start,bound", [
    ({"deferredUntil": _iso_us(200.75)}, 0.0, 200.75),
    ({}, 0.6, 300.6),  # `max` counted from a start between seconds
], ids=["deferredUntil", "max"])
def test_a_condition_bound_is_kept_and_an_earlier_undefer_wins(
        tmp_path, extra, start, bound):
    """The same rule for an `until.cmd` deferral: its `deadlineAt` (from
    `deferredUntil`, or from `pollStartedAt + max`) keeps its sub-second part,
    so an operator request accepted a fraction of a second before it wins over
    the poller's timeout."""
    clock = Clock(NOW + start)
    sup = _sup(tmp_path / "run", {}, [_row(M, "in-progress")], clock,
               Polls((1, False, "not yet")))
    report = {"verdict": "deferred", "reason": REASON,
              "until": {"cmd": CMD, "pollEvery": "30s", "max": "5m"}, **extra}
    assert sup._apply_worker_deferred_report(report, M) == []
    cond = _rec(sup)["deferredCondition"]
    assert LoopSupervisor._parse_iso_epoch(cond["deadlineAt"]) == \
        pytest.approx(NOW + bound, abs=1e-6)
    assert _bound_epoch(sup) == pytest.approx(NOW + bound, abs=1e-6)
    assert LoopSupervisor._parse_iso_epoch(cond["pollStartedAt"]) == \
        pytest.approx(NOW + start, abs=1e-6)
    clock.now = NOW + bound - 0.5
    assert _route(sup)[0] == 200
    clock.now = NOW + bound + 0.1
    asyncio.run(sup._poll_deferral_conditions())
    sup._apply_undefer_requests()
    assert _released(sup) == [(M, "operator")]
    assert len(_events(sup.run.root, "task.undeferred")) == 1
    assert not _events(sup.run.root, "task.deferral_timed_out")


# -- moments compared to the microsecond, polls on the grid (retry 2) ---------
#
# Every comparison of two trigger moments -- a bound against the clock, a poll
# slot against the clock, a winner against a request's acceptance -- is made at
# the microsecond the stamps are written at, never on the raw floats; and a
# poll slot is recorded at the instant it falls on, so a poll the grid does not
# hold never runs before a deadline.


@pytest.mark.parametrize("consumers", [
    ("undefer", "behind"), ("behind", "undefer")])
def test_an_undefer_equal_to_the_bound_at_the_microsecond_loses_to_it(
        tmp_path, consumers):
    """The finding's first probe: a failed deferral-added dependency, the
    real route accepting at +60.749999762 s and a bound persisted at
    +60.750000 s. Equal to the microsecond, the tie goes to the bound."""
    clock = Clock()
    sup = _sup(tmp_path / "run", {},
               [_row(M, "in-progress"), _row(FIX), _row(FIX2)], clock)
    assert sup._apply_worker_deferred_report(
        _report(untilTasks=[FIX, FIX2], deferredUntil=_iso_us(60.75)),
        M) == []
    doc = sup.run.read_tasks()
    next(t for t in doc["tasks"] if t["id"] == FIX2)["status"] = "failed"
    sup.run.write_tasks(doc)
    clock.now = NOW + 60.749999762
    assert _route(sup)[0] == 200
    clock.now = NOW + 61
    for step in consumers:
        if step == "undefer":
            sup._apply_undefer_requests()
        else:
            sup._apply_deferred_behind_releases()
    assert _released(sup) == [(M, "timeout")]
    assert not _events(sup.run.root, "task.undeferred")
    assert sup._undefer_requests == []
    assert _rec(sup).get("dependsOn") in (None, [])


def test_an_undefer_one_microsecond_before_the_bound_still_wins(tmp_path):
    """Not over-rounded: a request accepted a whole microsecond before the
    bound came first, and releases by operator."""
    clock = Clock()
    sup = _sup(tmp_path / "run", {}, [_row(M, "in-progress"), _row(FIX)],
               clock)
    assert sup._apply_worker_deferred_report(
        _report(deferredUntil=_iso_us(60.75)), M) == []
    clock.now = NOW + 60.749999
    assert _route(sup)[0] == 200
    clock.now = NOW + 61
    sup._apply_deferred_behind_releases()
    sup._apply_undefer_requests()
    assert _released(sup) == [(M, "operator")]
    assert len(_events(sup.run.root, "task.undeferred")) == 1


class _ClockPolls(Polls):
    """A scripted poll that moves the fake clock to `ends_at` while it runs."""

    def __init__(self, clock: Clock, ends_at: float, *script):
        super().__init__(*script)
        self.clock, self.ends_at = clock, ends_at

    async def __call__(self, cmd, *, cwd, bound_s, extra_env=None):
        self.clock.now = self.ends_at
        return await super().__call__(cmd, cwd=cwd, bound_s=bound_s,
                                      extra_env=extra_env)


def test_a_poll_returning_equal_to_the_bound_at_the_microsecond_is_a_timeout(
        tmp_path):
    """The same rule on the poll path: a poll whose exit 0 is in hand at
    +60.7499998 s, a bound at +60.750000 s. The bound is met at the
    microsecond the loop compares at, and wins the tie: one release, by
    timeout, carrying the poll's exit code; no condition-met event."""
    clock = Clock()
    polls = _ClockPolls(clock, NOW + 60.7499998, (0, False, "ready"))
    sup = _sup(tmp_path / "run", {}, [_row(M, "in-progress"), _row(FIX)],
               clock, polls)
    assert sup._apply_worker_deferred_report(
        _report(until={"cmd": CMD, "pollEvery": "60s", "max": "5m"},
                deferredUntil=_iso_us(60.75)), M) == []
    clock.now = NOW + 60
    asyncio.run(sup._poll_deferral_conditions())
    assert polls.calls == 1
    assert _released(sup) == [(M, "timeout")]
    assert not _events(sup.run.root, "task.deferral_condition_met")
    [timed_out] = _events(sup.run.root, "task.deferral_timed_out")
    assert timed_out["lastExitCode"] == 0


def test_a_poll_slot_equal_to_the_clock_at_the_microsecond_is_due(tmp_path):
    """A slot at +30.625 s and the clock at +30.6249997 s: the same moment,
    so the poll runs."""
    clock = Clock(NOW + 0.625)
    polls = Polls((1, False, "not yet"))
    sup = _sup(tmp_path / "run", {}, [_row(M, "in-progress"), _row(FIX)],
               clock, polls)
    assert sup._apply_worker_deferred_report(
        _report(until={"cmd": CMD, "pollEvery": "30s", "max": "5m"}), M) == []
    clock.now = NOW + 30.6249997
    asyncio.run(sup._poll_deferral_conditions())
    assert polls.calls == 1


def _grid_deferral(tmp_path, polls: Polls) -> tuple[LoopSupervisor, Clock]:
    """The finding's second probe: a task, poll and deadline wait started at
    +0.625 s, polled every 30 s, bounded at +60.250 s; the first poll, at
    +30.625 s, fails."""
    clock = Clock(NOW + 0.625)
    sup = _sup(tmp_path / "run", {}, [_row(M, "in-progress"), _row(FIX)],
               clock, polls)
    assert sup._apply_worker_deferred_report(
        _report(until={"cmd": CMD, "pollEvery": "30s", "max": "5m"},
                deferredUntil=_iso_us(60.25)), M) == []
    clock.now = NOW + 30.625
    asyncio.run(sup._poll_deferral_conditions())
    assert polls.calls == 1 and not _released(sup)
    return sup, clock


def test_the_next_slot_is_recorded_at_the_instant_it_falls_on(tmp_path):
    sup, _ = _grid_deferral(tmp_path, Polls((1, False, "no"),
                                            (0, False, "ready")))
    cond = _rec(sup)["deferredCondition"]
    assert LoopSupervisor._parse_iso_epoch(cond["nextPollAt"]) == \
        pytest.approx(NOW + 60.625, abs=1e-6)
    assert LoopSupervisor._parse_iso_epoch(cond["lastPollAt"]) == \
        pytest.approx(NOW + 30.625, abs=1e-6)


def test_no_poll_runs_before_its_slot_and_the_deadline_wins(tmp_path):
    """At +60.125 s no slot is due (the next is +60.625 s), so no poll runs;
    once the clock passes +60.250 s the deadline releases the task."""
    polls = Polls((1, False, "no"), (0, False, "ready"))
    sup, clock = _grid_deferral(tmp_path, polls)
    clock.now = NOW + 60.125
    asyncio.run(sup._poll_deferral_conditions())
    assert polls.calls == 1 and not _released(sup)
    clock.now = NOW + 60.3
    asyncio.run(sup._poll_deferral_conditions())
    assert polls.calls == 1
    assert _released(sup) == [(M, "timeout")]
    assert not _events(sup.run.root, "task.deferral_condition_met")


def test_the_idle_wait_sleeps_to_the_deadline_not_to_a_truncated_slot(
        tmp_path):
    """The deferred wait aims at the earlier of the next slot and the bound:
    the bound (+60.250 s) comes before the slot (+60.625 s), so it releases
    by timeout without a second poll."""
    polls = Polls((1, False, "no"), (0, False, "ready"))
    sup, _ = _grid_deferral(tmp_path, polls)
    assert asyncio.run(
        sup._sleep_until_earliest_deferred(sup.run.read_tasks())) is True
    [wait] = _events(sup.run.root, "deferred_wait")
    assert wait["boundedBy"] == "until"
    assert polls.calls == 1
    assert _released(sup) == [(M, "timeout")]


def test_a_resumed_engine_keeps_the_sub_second_grid(tmp_path):
    """An engine resumed after the first poll reads the persisted slot: it
    neither polls at +60.125 s nor lets a poll beat the +60.250 s deadline."""
    polls = Polls((1, False, "no"), (0, False, "ready"))
    sup, clock = _grid_deferral(tmp_path, polls)
    again = _supervisor(sup.run.root, {})
    again._now_epoch = clock  # type: ignore[method-assign]
    again._deadline_epoch = NOW + 10**9
    resumed = Polls((0, False, "ready"))
    again._poll_runner = resumed
    clock.now = NOW + 60.125
    asyncio.run(again._poll_deferral_conditions())
    assert resumed.calls == 0
    clock.now = NOW + 60.3
    asyncio.run(again._poll_deferral_conditions())
    assert resumed.calls == 0
    assert _released(again) == [(M, "timeout")]
