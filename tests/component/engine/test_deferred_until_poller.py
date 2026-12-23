"""#329 (PRD E.2-E.6): the engine polls a deferred task's `until.cmd` and
releases the task.

Everything here is scripted: a fake clock the loop reads through
`_now_epoch`, a scripted poll runner standing in for the real exec, fake hats,
and (for the exec itself) a fake spawn. Nothing sleeps.

* exit 0 releases (`releasedBy: "condition"`), anything else does not; a poll
  killed for running past `min(pollEvery, 60s)` counts as not met and the next
  poll keeps the schedule;
* the exec is the worker's: agent uid, workspace cwd, scrubbed environment,
  its own process group killed on an over-bound poll; polling is not a hat
  iteration, an iteration spend or a stagnation step;
* reaching `max`/`deferredUntil` first releases with `releasedBy: "timeout"`
  and the next worker prompt says the condition never came true; the
  operator's `/tasks/{id}/undefer` releases early with `releasedBy:
  "operator"`;
* a resumed engine keeps polling on the same schedule; the events carry the
  last exit code and a redacted output tail of at most 2 KB;
* `untilTasks` and `until` together: the first condition met releases,
  judged by the moment each became true -- never by which consumer looks first
  or by the clock at the boundary that does (Decision 10);
* an operator undefer accepted (through the real route) while a poll runs
  wins over that poll's exit 0 and over a deadline the poll overruns:
  exactly one release, `releasedBy: "operator"`, and no event for the losing
  trigger; one accepted after the deadline loses to the timeout, also when
  the selection boundary drains it after another task's worker.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import errno
import json
import logging
import os
import re
import signal
import stat
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path

import httpx
import pytest

from ralphd.engine import deferral_poll, redact
from ralphd.engine.api import create_app
from ralphd.engine.config import CONTROL_PLANE_ENV_VARS
from ralphd.engine.deferral_poll import PollResult
from ralphd.engine.loop import LoopSupervisor
from ralphd.engine.runner import IterationResult, PiRunner
from ralphd.engine.state import RunDir, atomic_write_json, utc_from_epoch
from tests.conftest import scripted_supervisor
from tests.event_wait import scaled

M = "001"
OTHER = "002"
FIX = "003"
CMD = "test -f build/done.marker"
REASON = "the staging build must finish before this can be measured"
NOW = 1_900_000_000.0


def _ok(text: str) -> IterationResult:
    r = IterationResult(exit_code=0)
    r.final_text = text
    r.duration_s = 5.0
    r.usage = {"input": 10, "output": 5, "totalTokens": 15}
    return r


def _reply(payload: dict) -> IterationResult:
    return _ok("this task must wait.\n" + json.dumps(payload))


def _complete(task_id: str) -> IterationResult:
    return _ok(json.dumps({"verdict": "complete", "task_id": task_id}))


def _verified(sup, prompt) -> IterationResult:
    return _ok(json.dumps({"verdict": "verified"}))


def _assigned(prompt: str) -> str:
    return re.search(r"- \*\*id\*\*: (\S+)", prompt).group(1)


def _complete_assigned(sup, prompt) -> IterationResult:
    return _complete(_assigned(prompt))


def _tasks(*ids: str) -> list[dict]:
    rows = []
    for i, tid in enumerate(ids):
        rows.append({"id": tid, "title": f"task {tid}",
                     "status": "in-progress" if i == 0 else "pending",
                     "successCriteria": f"{tid} works"})
    return rows


def _cond(every="30s", max_="2h", **extra) -> dict:
    return {"cmd": CMD, "pollEvery": every, "max": max_, **extra}


def _defer(until=None, **extra) -> dict:
    payload = {"verdict": "deferred", "reason": REASON, **extra}
    if until is not None:
        payload["until"] = until
    return payload


class Clock:
    def __init__(self, now: float = NOW):
        self.now = now

    def __call__(self) -> float:
        return self.now


class Polls:
    """The scripted poll runner: each call pops the next scripted result
    (the last one repeats) and records how it was called."""

    def __init__(self, *script, on_call=None):
        self.script = list(script)
        self.calls: list[dict] = []
        self.on_call = on_call

    async def __call__(self, cmd, *, cwd, bound_s, extra_env=None):
        self.calls.append({"cmd": cmd, "cwd": cwd, "bound_s": bound_s,
                           "extra_env": extra_env})
        if self.on_call:
            self.on_call(len(self.calls))
        step = self.script[min(len(self.calls) - 1, len(self.script) - 1)]
        return step if isinstance(step, PollResult) else PollResult(*step)


def _exit(code: int, output: str = "") -> PollResult:
    return PollResult(code, False, output)


_supervisor = scripted_supervisor(run_id="e2-until-poller", iterations=30,
                                  max_approaches=1, vigilant=False,
                                  on_complete="exit",
                                  infra_outage_budget_s=1000.0)


def _sup(root: Path, handlers: dict, tasks: list[dict], polls: Polls,
         clock: Clock, **cfg_kw) -> LoopSupervisor:
    RunDir(root=root).update_status(state="starting")
    sup = _supervisor(root, handlers, **cfg_kw)
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": tasks})
    sup.iterations_used = 1
    sup._now_epoch = clock  # type: ignore[method-assign]
    sup._deadline_epoch = NOW + 10**9
    sup._poll_runner = polls
    return sup


def _go(sup: LoopSupervisor) -> str:
    return asyncio.run(asyncio.wait_for(sup._run_job_core(), scaled(30.0)))


def _events(root: Path, *names: str) -> list[dict]:
    p = root / "events.jsonl"
    if not p.exists():
        return []
    rows = [json.loads(x) for x in p.read_text().splitlines() if x.strip()]
    return [r for r in rows if not names or r.get("type") in names
            or r.get("event") in names]


def _record(sup: LoopSupervisor, task_id: str = M) -> dict:
    return next(t for t in sup.run.read_tasks()["tasks"]
                if t["id"] == task_id)


def _at(seconds: float) -> str:
    return utc_from_epoch(NOW + seconds)


def _event_type(row: dict) -> str:
    return row.get("type") or row.get("event")


# -- E.2: exit 0 releases, anything else does not -------------------------------


def _basic(tmp_path, *script, until=None, handlers=None, **kw):
    clock = Clock()
    polls = Polls(*script)

    def other_done(sup, prompt):
        clock.now = NOW + 31  # the first poll is due once a worker returns
        return _complete(_assigned(prompt))

    sup = _sup(tmp_path / "run", handlers or {
        "worker": [lambda s, p: _reply(_defer(until or _cond())),
                   other_done, _complete_assigned],
        "review": [_verified],
    }, _tasks(M, OTHER), polls, clock, **kw)
    return sup, polls, _go(sup)


def test_exit_zero_releases_and_a_nonzero_exit_does_not(tmp_path):
    sup, polls, state = _basic(tmp_path, _exit(1), _exit(2), _exit(0))
    assert state == "succeeded", sup.run.read_status()
    assert len(polls.calls) == 3
    events = _events(sup.run.root)
    kinds = [_event_type(e) for e in events]
    polled = [e for e in events if _event_type(e) == "task.deferral_poll"]
    assert [e["exitCode"] for e in polled] == [1, 2, 0]
    # the two failed polls released nothing: the only release is the third
    released = [e for e in events
                if _event_type(e) == "task.deferral_released"]
    assert [(e["taskId"], e["releasedBy"]) for e in released] == [
        (M, "condition")]
    assert kinds.index("task.deferral_released") > max(
        i for i, k in enumerate(kinds) if k == "task.deferral_poll")
    assert [_event_type(e) for e in events
            if _event_type(e) == "task.deferral_condition_met"]
    assert "deferredCondition" not in _record(sup)
    assert "deferredUntil" not in _record(sup)
    assert _record(sup)["status"] == "completed"


def test_a_poll_that_overruns_its_bound_is_not_met_and_keeps_the_schedule(
        tmp_path):
    killed = PollResult(None, True, "still running")
    sup, polls, state = _basic(tmp_path, killed, _exit(0))
    assert state == "succeeded", sup.run.read_status()
    # the bound the loop hands the runner is min(pollEvery, 60s)
    assert polls.calls[0]["bound_s"] == 30.0
    polled = _events(sup.run.root, "task.deferral_poll")
    assert polled[0]["timedOut"] is True and polled[0]["exitCode"] is None
    # not met, and the next poll is on the pollEvery grid, not pushed back
    assert [e["at"] for e in polled] == [_at(31), _at(60)]
    assert [e["taskId"] for e in _events(
        sup.run.root, "task.deferral_released")] == [M]


def test_the_poll_bound_is_capped_at_sixty_seconds(tmp_path):
    sup, polls, state = _basic(tmp_path, _exit(0), until=_cond("5m"),
                               handlers=None)
    assert state == "succeeded", sup.run.read_status()
    assert polls.calls[0]["bound_s"] == 60.0
    assert deferral_poll.poll_bound_s(45) == 45.0
    assert deferral_poll.poll_bound_s(30) == 30.0


# -- E.3: the poll is the worker's exec, and not a hat iteration -----------------


def test_the_loop_polls_in_the_workspace_with_the_workers_environment(
        tmp_path, monkeypatch):
    monkeypatch.setenv("RALPHD_CONTROL_TOKEN", "must-not-reach-a-poll")
    sup, polls, state = _basic(tmp_path, _exit(0))
    assert state == "succeeded", sup.run.read_status()
    call = polls.calls[0]
    assert call["cmd"] == CMD
    assert Path(call["cwd"]) == Path(sup.workspace)


def test_run_poll_spawns_as_the_agent_in_the_workspace_scrubbed(
        tmp_path, monkeypatch):
    seen: dict = {}

    class _Stream:
        async def read(self, n):
            return b""

    class _Proc:
        pid = 987_654
        returncode = 0
        stdout = _Stream()

        async def wait(self):
            return 0

    async def fake_spawn(*argv, **kw):
        seen["argv"], seen["kw"] = argv, kw
        return _Proc()

    for name in CONTROL_PLANE_ENV_VARS:
        monkeypatch.setenv(name, "control-plane-value")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_spawn)
    monkeypatch.setattr(deferral_poll, "agent_child_kwargs",
                        lambda: {"user": 4321, "group": 4321})
    result = asyncio.run(deferral_poll.run_poll(
        CMD, cwd=tmp_path, bound_s=30.0, extra_env={"LLM_NOTE": "kept"}))
    assert result.exit_code == 0 and not result.timed_out
    kw = seen["kw"]
    assert seen["argv"] == ("/bin/sh", "-c", CMD)
    assert kw["user"] == 4321 and kw["group"] == 4321
    assert kw["cwd"] == str(tmp_path)
    assert kw["start_new_session"] is True
    assert kw["env"] == PiRunner._child_env({"LLM_NOTE": "kept"})
    assert not set(CONTROL_PLANE_ENV_VARS) & set(kw["env"])
    assert kw["env"]["LLM_NOTE"] == "kept"


def test_run_poll_kills_the_whole_process_group_past_its_bound(
        tmp_path, monkeypatch):
    signalled: list[tuple[int, int]] = []

    class _Stream:
        async def read(self, n):
            await asyncio.Event().wait()  # a command that never finishes

    class _Proc:
        pid = 987_655
        returncode = None
        stdout = _Stream()

        async def wait(self):
            self.returncode = -9
            return -9

    async def fake_spawn(*argv, **kw):
        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_spawn)
    monkeypatch.setattr(os, "killpg",
                        lambda pgid, sig: signalled.append((pgid, sig)))
    result = asyncio.run(deferral_poll.run_poll(
        CMD, cwd=tmp_path, bound_s=0.0))
    assert result.exit_code is None and result.timed_out
    assert signalled == [(987_655, signal.SIGKILL)]


def test_an_abandoned_poll_kills_its_process_group(tmp_path, monkeypatch):
    """The run ending while a poll runs (the task awaiting it is cancelled)
    must not leave the command behind."""
    signalled: list[tuple[int, int]] = []

    class _Stream:
        async def read(self, n):
            await asyncio.Event().wait()

    class _Proc:
        pid = 987_656
        returncode = None
        stdout = _Stream()

    async def fake_spawn(*argv, **kw):
        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_spawn)
    monkeypatch.setattr(os, "killpg",
                        lambda pgid, sig: signalled.append((pgid, sig)))

    async def go():
        task = asyncio.ensure_future(deferral_poll.run_poll(
            CMD, cwd=tmp_path, bound_s=30.0))
        for _ in range(5):
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert signalled == [(987_656, signal.SIGKILL)]


def test_run_poll_reports_a_real_exit_code_and_output(tmp_path):
    ok = asyncio.run(deferral_poll.run_poll(
        "pwd; exit 0", cwd=tmp_path, bound_s=30.0))
    bad = asyncio.run(deferral_poll.run_poll(
        "echo not-yet; exit 3", cwd=tmp_path, bound_s=30.0))
    assert ok.exit_code == 0 and str(tmp_path) in ok.output
    assert bad.exit_code == 3 and "not-yet" in bad.output


def test_polling_is_not_a_hat_iteration_a_spend_or_a_stagnation_step(
        tmp_path):
    # seven failed polls before the release: far more than the
    # three-pass no-progress guard, which would end this one-approach run
    sup, polls, state = _basic(tmp_path, *([_exit(1)] * 7 + [_exit(0)]))
    assert state == "succeeded", sup.run.read_status()
    assert len(polls.calls) == 8
    # the hats that ran: three worker passes and the final review -- no
    # hat ran for any of the eight polls, and none was charged for one
    assert sup.runner.calls == {"worker": 3, "review": 1}
    assert sup.iterations_used == 1 + sum(sup.runner.calls.values())
    assert _record(sup)["status"] == "completed"
    assert _events(sup.run.root, "deferred_wait")


# -- E.4: timeout, the prompt, and the operator -----------------------------------


def test_reaching_max_releases_by_timeout_and_the_prompt_says_so(tmp_path):
    prompts: list[str] = []

    def retry(sup, prompt):
        prompts.append(prompt)
        return _complete(_assigned(prompt))

    sup, polls, state = _basic(
        tmp_path, _exit(1, "marker missing"), until=_cond("30s", "1m"),
        handlers={"worker": [lambda s, p: _reply(_defer(_cond("30s", "1m"))),
                             _complete_assigned, retry],
                  "review": [_verified]})
    assert state == "succeeded", sup.run.read_status()
    released = _events(sup.run.root, "task.deferral_released")
    assert [(e["taskId"], e["releasedBy"]) for e in released] == [
        (M, "timeout")]
    timed_out = _events(sup.run.root, "task.deferral_timed_out")
    assert len(timed_out) == 1
    assert timed_out[0]["lastExitCode"] == 1
    assert "marker missing" in timed_out[0]["outputTail"]
    assert not _events(sup.run.root, "task.deferral_condition_met")
    assert prompts and "never came true" in prompts[0]


def test_reaching_deferred_until_first_releases_by_timeout(tmp_path):
    bound = utc_from_epoch(NOW + 45)
    sup, polls, state = _basic(
        tmp_path, _exit(1), until=_cond("30s", "2h"),
        handlers={"worker": [
            lambda s, p: _reply(_defer(_cond("30s", "2h"),
                                       deferredUntil=bound)),
            _complete_assigned, _complete_assigned],
            "review": [_verified]})
    assert state == "succeeded", sup.run.read_status()
    assert [e["releasedBy"] for e in _events(
        sup.run.root, "task.deferral_released")] == ["timeout"]
    assert _events(sup.run.root, "task.deferral_timed_out")[0][
        "deadlineAt"] == bound


def test_a_poll_that_returns_past_the_deadline_releases_by_timeout(tmp_path):
    """The poll is due at +30s and starts in time, but returns at +46s, past
    a +45s deadline -- and exits 0. Too late: the release is the timeout,
    carrying that poll's exit code, never the condition."""
    bound = utc_from_epoch(NOW + 45)
    clock = Clock()

    def slow_poll(n):
        clock.now = NOW + 46  # the poll ran from +31 to +46

    polls = Polls(_exit(0, "ready, but late"), on_call=slow_poll)

    def other_done(sup, prompt):
        clock.now = NOW + 31
        return _complete(_assigned(prompt))

    sup = _sup(tmp_path / "run", {
        "worker": [lambda s, p: _reply(_defer(_cond("30s", "2h"),
                                              deferredUntil=bound)),
                   other_done, _complete_assigned],
        "review": [_verified]}, _tasks(M, OTHER), polls, clock)
    assert _go(sup) == "succeeded", sup.run.read_status()
    assert len(polls.calls) == 1
    assert [e["at"] for e in _events(sup.run.root, "task.deferral_poll")] == [
        _at(31)]
    assert [(e["taskId"], e["releasedBy"]) for e in _events(
        sup.run.root, "task.deferral_released")] == [(M, "timeout")]
    (timed_out,) = _events(sup.run.root, "task.deferral_timed_out")
    assert timed_out["lastExitCode"] == 0
    assert timed_out["deadlineAt"] == bound
    assert "ready, but late" in timed_out["outputTail"]
    assert not _events(sup.run.root, "task.deferral_condition_met")
    assert _record(sup)["deferralTimedOut"]["lastExitCode"] == 0


def test_the_operators_undefer_releases_early_by_operator(tmp_path):
    clock = Clock()
    polls = Polls(_exit(1))

    def other_done(sup, prompt):
        sup.request_undefer(M)
        return _complete(_assigned(prompt))

    sup = _sup(tmp_path / "run", {
        "worker": [lambda s, p: _reply(_defer(_cond())), other_done,
                   _complete_assigned],
        "review": [_verified]}, _tasks(M, OTHER), polls, clock)
    assert _go(sup) == "succeeded", sup.run.read_status()
    released = _events(sup.run.root, "task.deferral_released")
    assert [(e["taskId"], e["releasedBy"]) for e in released] == [
        (M, "operator")]
    assert polls.calls == []
    assert "deferredCondition" not in _record(sup)
    assert _events(sup.run.root, "task.undeferred")[0]["by"] == "operator"


# -- E.3: an operator undefer racing a poll result or a deadline ------------------


class RoutedPolls(Polls):
    """A scripted poll runner that, while the poll runs, moves the fake clock
    to `accept_at`, POSTs the real `/tasks/{id}/undefer` route, then moves the
    clock to `return_at` before the poll returns."""

    def __init__(self, clock: Clock, result: PollResult, *, accept_at: float,
                 return_at: float):
        super().__init__(result)
        self.clock, self.accept_at, self.return_at = clock, accept_at, return_at
        self.sup: LoopSupervisor | None = None
        self.answers: list[tuple[int, dict]] = []

    async def __call__(self, cmd, *, cwd, bound_s, extra_env=None):
        sup = self.sup
        self.clock.now = NOW + self.accept_at
        app = create_app(sup.cfg, sup.run, sup)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://engine") as client:
            resp = await client.post(f"/tasks/{M}/undefer")
        self.answers.append((resp.status_code, resp.json()))
        # the route only queued it: nothing is released while the poll runs
        assert "deferredCondition" in _record(sup)
        result = await super().__call__(cmd, cwd=cwd, bound_s=bound_s,
                                        extra_env=extra_env)
        self.clock.now = NOW + self.return_at
        return result


def _race(tmp_path, polls: RoutedPolls, clock: Clock, *, bound=None):
    def other_done(sup, prompt):
        clock.now = NOW + 31  # the first poll (+30s) is due
        return _complete(_assigned(prompt))

    extra = {"deferredUntil": utc_from_epoch(NOW + bound)} if bound else {}
    sup = _sup(tmp_path / "run", {
        "worker": [lambda s, p: _reply(_defer(_cond("30s", "2h"), **extra)),
                   other_done, _complete_assigned],
        "review": [_verified]}, _tasks(M, OTHER), polls, clock)
    polls.sup = sup
    assert _go(sup) == "succeeded", sup.run.read_status()
    assert polls.answers == [(200, {"undeferring": True, "taskId": M})]
    assert len(polls.calls) == 1
    return sup


def _released_once_by_operator(sup: LoopSupervisor) -> None:
    root = sup.run.root
    assert [(e["taskId"], e["releasedBy"]) for e in _events(
        root, "task.deferral_released")] == [(M, "operator")]
    (undeferred,) = _events(root, "task.undeferred")
    assert undeferred["taskId"] == M and undeferred["by"] == "operator"
    assert not _events(root, "task.deferral_condition_met")
    assert not _events(root, "task.deferral_timed_out")
    record = _record(sup)
    for field in ("deferredUntil", "deferredCondition", "deferralTimedOut"):
        assert field not in record


def test_an_undefer_accepted_during_a_poll_beats_its_exit_zero(tmp_path):
    """The operator's release is accepted at +35s, while the +31s poll runs;
    the poll then returns exit 0 at +36s. The operator asked first: one
    release by operator, no condition-met event."""
    clock = Clock()
    polls = RoutedPolls(clock, _exit(0, "ready"), accept_at=35, return_at=36)
    sup = _race(tmp_path, polls, clock)
    _released_once_by_operator(sup)
    # the poll itself did run and is recorded as a poll, nothing more
    assert [e["exitCode"] for e in _events(sup.run.root,
                                            "task.deferral_poll")] == [0]


def test_an_undefer_accepted_before_the_deadline_beats_the_overrunning_poll(
        tmp_path):
    """Deadline +45s. The +31s poll is still running when the release is
    accepted at +40s, and returns at +46s, past the deadline. The operator's
    earlier request wins over the later deadline: no timed-out event and no
    `deferralTimedOut` note for the next prompt."""
    clock = Clock()
    polls = RoutedPolls(clock, _exit(0, "late"), accept_at=40, return_at=46)
    sup = _race(tmp_path, polls, clock, bound=45)
    _released_once_by_operator(sup)


def test_an_undefer_accepted_after_the_deadline_loses_to_the_timeout(
        tmp_path):
    """The control for the case above: the release is accepted at +46s,
    after the +45s deadline fired. The deadline came first, so the release
    is the timeout and the operator's request drains as a no-op."""
    clock = Clock()
    polls = RoutedPolls(clock, _exit(1, "not yet"), accept_at=46,
                        return_at=47)
    sup = _race(tmp_path, polls, clock, bound=45)
    root = sup.run.root
    assert [(e["taskId"], e["releasedBy"]) for e in _events(
        root, "task.deferral_released")] == [(M, "timeout")]
    assert len(_events(root, "task.deferral_timed_out")) == 1
    assert not _events(root, "task.undeferred")
    assert sup._undefer_requests == []


def _post_undefer_from_a_worker(sup: LoopSupervisor) -> tuple[int, dict]:
    """POST the real `/tasks/{id}/undefer` route from a fake hat, which runs
    while the loop's own event loop is busy: the client gets its own loop in
    a thread, the way an operator's request arrives on the API thread."""
    async def post():
        app = create_app(sup.cfg, sup.run, sup)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://engine") as client:
            resp = await client.post(f"/tasks/{M}/undefer")
        return resp.status_code, resp.json()

    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        return pool.submit(asyncio.run, post()).result(timeout=10)


@pytest.mark.parametrize("accept_at,winner", [(46, "timeout"),
                                              (44, "operator")])
def test_an_undefer_accepted_while_another_worker_runs_is_arbitrated_by_deadline(
        tmp_path, accept_at, winner):
    """Deadline +45s, first poll due at +60s, so no poll runs. While the
    other task's worker runs, the release is accepted through the real route
    at `accept_at`; that worker returns at +46s, past the deadline, and the
    selection boundary drains the queue. Accepted at +46s, after the
    deadline, the request loses to the timeout (SPEC 4.5): one timed-out
    release, no `task.undeferred`. Accepted at +44s it came first and wins:
    one release by operator, no timed-out event."""
    clock = Clock()
    polls = Polls(_exit(1))
    answers: list[tuple[int, dict]] = []

    def other_worker(sup, prompt):
        clock.now = NOW + accept_at
        answers.append(_post_undefer_from_a_worker(sup))
        clock.now = NOW + 46
        return _complete(_assigned(prompt))

    sup = _sup(tmp_path / "run", {
        "worker": [lambda s, p: _reply(_defer(
                       _cond("60s", "2h"),
                       deferredUntil=utc_from_epoch(NOW + 45))),
                   other_worker, _complete_assigned],
        "review": [_verified]}, _tasks(M, OTHER), polls, clock)
    assert _go(sup) == "succeeded", sup.run.read_status()
    assert answers == [(200, {"undeferring": True, "taskId": M})]
    assert polls.calls == []
    root = sup.run.root
    if winner == "operator":
        _released_once_by_operator(sup)
        return
    assert [(e["taskId"], e["releasedBy"]) for e in _events(
        root, "task.deferral_released")] == [(M, "timeout")]
    (timed_out,) = _events(root, "task.deferral_timed_out")
    assert timed_out["taskId"] == M
    assert not _events(root, "task.undeferred")
    assert _record(sup)["deferralTimedOut"]["deadlineAt"] == _at(45)
    assert sup._undefer_requests == []


# -- E.5: resume ---------------------------------------------------------------------


def test_a_resumed_engine_keeps_polling_on_the_same_schedule(tmp_path):
    root = tmp_path / "run"
    clock = Clock()
    holder: dict = {}

    def stop_after_two(n):
        if n == 2:
            holder["sup"]._abort_reason = "test: engine stopped"

    polls1 = Polls(_exit(1), _exit(1), on_call=stop_after_two)
    sup1 = _sup(root, {"worker": [lambda s, p: _reply(_defer(_cond()))],
                       "review": [_verified]}, _tasks(M), polls1, clock)
    holder["sup"] = sup1
    _go(sup1)
    assert len(polls1.calls) == 2
    stopped = _record(sup1)
    assert stopped["status"] == "pending"
    cond = stopped["deferredCondition"]
    assert cond["pollCount"] == 2 and cond["nextPollAt"] == _at(90)
    assert cond["lastExitCode"] == 1

    # a new engine process on the same run directory: the clock stands where
    # the first one left it, and the schedule continues from the record
    clock.now = NOW + 60
    polls2 = Polls(_exit(0))
    sup2 = _sup(root, {"worker": [_complete_assigned], "review": [_verified]},
                [], polls2, clock)
    atomic_write_json(sup2.run.tasks_file,
                      {"version": 1, "tasks": [stopped]})
    assert _go(sup2) == "succeeded", sup2.run.read_status()
    assert len(polls2.calls) == 1
    polled = _events(root, "task.deferral_poll")
    assert [(e["pollCount"], e["at"]) for e in polled] == [
        (1, _at(30)), (2, _at(60)), (3, _at(90))]
    assert _record(sup2)["status"] == "completed"


# -- E.6: events carry the last exit code and a redacted tail --------------------------


def test_events_carry_a_redacted_output_tail_of_at_most_2kb(
        tmp_path, monkeypatch):
    secret = "s3cr3t-token-value-for-the-test"
    monkeypatch.setattr(redact, "_map", {secret: "test:secret"})
    noisy = ("x" * 5000) + f" Authorization: {secret} " + ("y" * 3000)
    sup, polls, state = _basic(
        tmp_path, _exit(1, noisy), _exit(0, f"ready {secret}"))
    assert state == "succeeded", sup.run.read_status()
    raw = (sup.run.root / "events.jsonl").read_text()
    assert secret not in raw
    first = _events(sup.run.root, "task.deferral_poll")[0]
    assert len(first["outputTail"].encode()) <= 2048
    assert first["outputTail"].endswith("y" * 100)
    met = _events(sup.run.root, "task.deferral_condition_met")[0]
    assert met["exitCode"] == 0
    assert "[REDACTED:test:secret]" in met["outputTail"]
    assert secret not in json.dumps(sup.run.read_tasks())


def test_a_secret_at_the_edge_of_the_tail_is_redacted_before_it_is_cut(
        monkeypatch):
    secret = "edge-secret-0123456789"
    monkeypatch.setattr(redact, "_map", {secret: "test:secret"})
    # the secret begins just inside the last 2048 bytes and ends past them
    text = secret + ("z" * (deferral_poll.OUTPUT_TAIL_MAX_BYTES - 5))
    tail = deferral_poll.output_tail(text)
    assert secret[:6] not in tail
    assert len(tail.encode()) <= deferral_poll.OUTPUT_TAIL_MAX_BYTES


def test_a_tail_cut_inside_a_multibyte_character_stays_within_2kb(
        tmp_path):
    """Three-byte characters: 2048 is not a multiple of 3, so the cut lands
    inside one. The split character is dropped, never replaced by a 3-byte
    U+FFFD that would push the tail past the cap -- in the poll events and in
    both release events."""
    wide = "\u20ac" * 1000  # 3000 bytes of the euro sign
    assert len(deferral_poll.output_tail(wide).encode("utf-8")) <= 2048
    assert len(deferral_poll.output_tail("a" + wide).encode("utf-8")) <= 2048
    assert len(deferral_poll.output_tail("ab" + wide).encode("utf-8")) <= 2048
    assert deferral_poll.output_tail(wide).endswith("\u20ac" * 600)
    assert "\ufffd" not in deferral_poll.output_tail(wide)

    met_sup, _, state = _basic(tmp_path / "met", _exit(1, "x" + wide),
                               _exit(0, wide))
    assert state == "succeeded", met_sup.run.read_status()
    timed_sup, _, state = _basic(
        tmp_path / "timed", _exit(1, wide), until=_cond("30s", "1m"),
        handlers={"worker": [lambda s, p: _reply(_defer(_cond("30s", "1m"))),
                             _complete_assigned, _complete_assigned],
                  "review": [_verified]})
    assert state == "succeeded", timed_sup.run.read_status()
    (met,) = _events(met_sup.run.root, "task.deferral_condition_met")
    (timed,) = _events(timed_sup.run.root, "task.deferral_timed_out")
    tails = [met["outputTail"], timed["outputTail"]] + [
        e["outputTail"] for root in (met_sup.run.root, timed_sup.run.root)
        for e in _events(root, "task.deferral_poll")]
    for tail in tails:
        assert len(tail.encode("utf-8")) <= deferral_poll.OUTPUT_TAIL_MAX_BYTES
        assert "\ufffd" not in tail
        assert tail.endswith("\u20ac" * 600)


# -- E.7 + Decision 10: both conditions, the first one met releases ------------------


def _both(tmp_path, polls, clock, fix_step, *, on_sup=None, on_verify=None,
          prompts=None):
    """001 defers on `untilTasks` [003] (proposed in the same report) and an
    `until` condition, under vigilant verification: 003 has to be completed
    AND validated to release 001 through `untilTasks`. `order` records each
    worker dispatch, with 003's status when 001 is dispatched again, and each
    verify with the polls run so far."""
    order: list[str] = []
    fix_calls: list[int] = []

    def defer(sup, prompt):
        order.append(M)
        return _reply(_defer(_cond("30s", "5m"), untilTasks=[FIX],
                             proposed_tasks=[
                                 {"id": FIX, "title": "fix the red measurement",
                                  "successCriteria": "the measurement is green"}]))

    def worker(sup, prompt):
        tid = _assigned(prompt)
        if tid == FIX:
            order.append(FIX)
            fix_calls.append(1)
            return fix_step(sup, prompt, len(fix_calls))
        status = {t["id"]: t["status"]
                  for t in sup.run.read_tasks()["tasks"]}
        order.append(f"{M}:fix={status[FIX]}")
        if prompts is not None:
            prompts.append(prompt)
        return _complete(tid)

    def verify(sup, prompt):
        (t,) = [t for t in sup.run.read_tasks()["tasks"]
                if t["status"] == "awaiting-validation"]
        order.append(f"verify:{t['id']}:polls={len(polls.calls)}")
        if on_verify is not None:
            on_verify(t["id"])
        return _ok(json.dumps({"task_id": t["id"], "verdict": "verified"}))

    sup = _sup(tmp_path / "run", {
        "worker": [defer, worker], "verify": [verify],
        "review": [_verified]}, _tasks(M), polls, clock, vigilant=True)
    if on_sup is not None:
        on_sup(sup)
    return sup, order, _go(sup)


def test_the_condition_met_first_releases_a_task_also_behind_tasks(tmp_path):
    """The poll exits 0 while the fix task 003 is still `pending` (never
    dispatched): 001 is released by the condition and re-runs before 003.
    Waiting for both would run 003 first."""
    clock = Clock()
    seen: list[str] = []
    holder: dict = {}

    def fix_status_at_poll(n):
        seen.append(next(t["status"] for t in
                         holder["sup"].run.read_tasks()["tasks"]
                         if t["id"] == FIX))

    polls = Polls(_exit(0, "ready"), on_call=fix_status_at_poll)

    def fix_step(sup, prompt, n):
        return _complete(FIX)

    def hook(sup):
        holder["sup"] = sup
        emit = sup.run.emit

        def emit_and_tick(kind, **fields):
            emit(kind, **fields)
            if kind == "task.deferred_until_tasks":
                # the deferral is on disk (pollStartedAt = NOW): the first
                # poll slot passes before the next dispatch pass
                clock.now = NOW + 31

        sup.run.emit = emit_and_tick

    sup, order, state = _both(tmp_path, polls, clock, fix_step, on_sup=hook)
    assert state == "succeeded", sup.run.read_status()
    assert seen == ["pending"]
    released = _events(sup.run.root, "task.deferral_released")
    assert [(e["taskId"], e["releasedBy"]) for e in released] == [
        (M, "condition")]
    # 001 re-ran before 003 was ever dispatched
    assert order[:3] == [M, f"{M}:fix=pending", f"verify:{M}:polls=1"], order
    assert order.index(f"{M}:fix=pending") < order.index(FIX)
    assert _record(sup)["status"] == "validated"
    assert "deferredBehind" not in _record(sup)
    assert FIX not in (_record(sup).get("dependsOn") or [])


def test_the_fix_task_validating_first_releases_by_tasks(tmp_path):
    """Every poll exits non-zero. 003's first attempt is unfinished and the
    clock reaches the first poll slot, so a real poll runs (and fails) before
    003 completes and is validated; that validation releases 001 by
    `untilTasks`. Waiting for both would leave 001 deferred until its
    timeout."""
    clock = Clock()
    polls = Polls(_exit(1, "not yet"))

    def fix_step(sup, prompt, n):
        if n == 1:
            clock.now = NOW + 31  # the first poll slot passes mid-fix
            return _ok(json.dumps({"verdict": "no_verdict"}))
        clock.now = NOW + 40  # completed before the next slot (+60)
        return _complete(FIX)

    sup, order, state = _both(tmp_path, polls, clock, fix_step)
    assert state == "succeeded", sup.run.read_status()
    # a non-zero poll ran before 003 was validated
    verify_fix = next(o for o in order if o.startswith(f"verify:{FIX}:"))
    assert int(verify_fix.rsplit("=", 1)[1]) >= 1, order
    polled = _events(sup.run.root, "task.deferral_poll")
    assert polled and all(e["exitCode"] == 1 for e in polled)
    released = _events(sup.run.root, "task.deferral_released")
    assert [(e["taskId"], e["releasedBy"]) for e in released] == [
        (M, "tasks")]
    assert f"{M}:fix=validated" in order, order
    assert not _events(sup.run.root, "task.deferral_condition_met")
    assert not _events(sup.run.root, "task.deferral_timed_out")
    assert _record(sup)["status"] == "validated"
    assert _record(sup, FIX)["status"] == "validated"
    assert "deferredCondition" not in _record(sup)
    assert "deferredUntil" not in _record(sup)


def test_a_bound_passed_before_the_fix_validates_releases_by_timeout(
        tmp_path):
    """Every poll exits non-zero and 001's `max` (+5m) passes at +300s; 003
    is validated only at +301s. The timeout came first, so 001 is released
    by `timeout` (with `task.deferral_timed_out`), never by `untilTasks`,
    and its next prompt says the condition never came true. Checking the
    tasks before the expired bound would release it by `tasks`."""
    clock = Clock()
    polls = Polls(_exit(2, "still red"))
    prompts: list[str] = []

    def fix_step(sup, prompt, n):
        if n == 1:
            clock.now = NOW + 31  # the first poll slot passes mid-fix
            return _ok(json.dumps({"verdict": "no_verdict"}))
        clock.now = NOW + 40  # completed before the next slot (+60)
        return _complete(FIX)

    def on_verify(tid):
        if tid == FIX:
            clock.now = NOW + 301  # validated just past the +300s max

    sup, order, state = _both(tmp_path, polls, clock, fix_step,
                              on_verify=on_verify, prompts=prompts)
    assert state == "succeeded", sup.run.read_status()
    polled = _events(sup.run.root, "task.deferral_poll")
    assert polled and all(e["exitCode"] == 2 for e in polled)
    assert f"{M}:fix=validated" in order, order
    released = _events(sup.run.root, "task.deferral_released")
    assert [(e["taskId"], e["releasedBy"]) for e in released] == [
        (M, "timeout")]
    (timed_out,) = _events(sup.run.root, "task.deferral_timed_out")
    assert timed_out["taskId"] == M
    assert timed_out["lastExitCode"] == 2
    assert timed_out["deadlineAt"] == _at(300)
    assert "still red" in timed_out["outputTail"]
    assert not _events(sup.run.root, "task.deferral_condition_met")
    assert prompts and "never came true" in prompts[0]
    assert _record(sup)["status"] == "validated"
    assert "deferredBehind" not in _record(sup)


def test_untiltasks_with_a_time_string_until_is_the_time_bound():
    """Replaces the 0.41.0 pin that refused a time-string `until` beside
    `untilTasks` ("not both"): the string is the bound of an independent
    time condition (covered by test_deferred_tasks_time_bound.py). The
    object form still lints as it does alone."""
    from ralphd.engine import transitions
    assert transitions.worker_deferred_report_errors(
        {"verdict": "deferred", "reason": REASON, "untilTasks": [FIX],
         "until": "2099-01-01T00:00:00Z"}) == []
    assert transitions.worker_deferred_report_errors(
        {"verdict": "deferred", "reason": REASON, "untilTasks": [FIX],
         "until": _cond()}) == []
    # the condition is linted as it is alone: a bound is required
    assert transitions.worker_deferred_report_errors(
        {"verdict": "deferred", "reason": REASON, "untilTasks": [FIX],
         "until": {"cmd": CMD, "pollEvery": "30s"}})


# -- Decision 10: the first trigger actually met wins, whenever it is observed --


def _fix_validated_hook(sup: LoopSupervisor, then) -> None:
    """Run `then()` right after the engine writes the fix task 003 as
    `validated` (its verified `signal`) and before the loop's next selection
    boundary: the window an operator's request or the clock can land in."""
    emit = sup.run.emit
    fired: list[int] = []

    def emit_then(kind, **fields):
        emit(kind, **fields)
        if kind == "signal" and fields.get("taskId") == FIX and not fired:
            fired.append(1)
            assert next(t for t in sup.run.read_tasks()["tasks"]
                        if t["id"] == FIX)["status"] == "validated"
            then()

    sup.run.emit = emit_then


def _one_release(sup: LoopSupervisor, by: str) -> None:
    """Exactly one release of `M`, by `by`, and no event for any loser."""
    root = sup.run.root
    assert [(e["taskId"], e["releasedBy"]) for e in _events(
        root, "task.deferral_released")] == [(M, by)]
    for name, trigger in (("task.undeferred", "operator"),
                          ("task.deferral_condition_met", "condition"),
                          ("task.deferral_timed_out", "timeout")):
        assert len(_events(root, name)) == (1 if by == trigger else 0), name
    assert sup._undefer_requests == []
    record = _record(sup)
    for field in ("deferredUntil", "deferredCondition", "deferredBehind",
                  "deferredBehindSatisfiedAt"):
        assert field not in record, field
    assert ("deferralTimedOut" in record) == (by == "timeout")


def test_tasks_done_before_an_accepted_undefer_release_by_tasks(tmp_path):
    """The fix task 003 is validated at +35s; the operator's request is
    accepted (real route) at +40s, before the loop reaches a selection
    boundary. The tasks were done first: one release by `tasks`, the request
    drains as a no-op, no `task.undeferred`, and no poll runs."""
    clock = Clock()
    polls = Polls(_exit(1, "not yet"))
    answers: list[tuple[int, dict]] = []

    def on_sup(sup):
        def operator_asks():
            clock.now = NOW + 40
            answers.append(_post_undefer_from_a_worker(sup))
        _fix_validated_hook(sup, operator_asks)

    def on_verify(tid):
        if tid == FIX:
            clock.now = NOW + 35

    sup, order, state = _both(
        tmp_path, polls, clock, lambda s, p, n: _complete(FIX),
        on_sup=on_sup, on_verify=on_verify)
    assert state == "succeeded", sup.run.read_status()
    assert answers == [(200, {"undeferring": True, "taskId": M})]
    _one_release(sup, "tasks")
    assert polls.calls == []
    assert f"{M}:fix=validated" in order, order


def test_tasks_done_before_the_bound_release_by_tasks_when_seen_after_it(
        tmp_path):
    """The fix task is validated at +299s, `max` is +300s, and the loop's
    next selection boundary is at +301s. The tasks came first, so the
    release is `tasks`, not `timeout`, though the bound has passed by the
    time anything looks."""
    clock = Clock()
    polls = Polls(_exit(1, "not yet"))
    prompts: list[str] = []

    def on_sup(sup):
        _fix_validated_hook(sup, lambda: setattr(clock, "now", NOW + 301))

    def on_verify(tid):
        if tid == FIX:
            clock.now = NOW + 299

    sup, order, state = _both(
        tmp_path, polls, clock, lambda s, p, n: _complete(FIX),
        on_sup=on_sup, on_verify=on_verify, prompts=prompts)
    assert state == "succeeded", sup.run.read_status()
    _one_release(sup, "tasks")
    assert polls.calls == []
    assert not any("Your deferral condition never came true" in p
                   for p in prompts)


def test_an_undefer_accepted_before_the_tasks_were_done_releases_by_operator(
        tmp_path):
    """The control the other way round: the request is accepted at +20s,
    while the fix task's worker runs, and the fix is validated only at +50s.
    The operator asked first: one release by operator, none by tasks."""
    clock = Clock()
    polls = Polls(_exit(1, "not yet"))
    answers: list[tuple[int, dict]] = []

    def fix_step(sup, prompt, n):
        clock.now = NOW + 20
        answers.append(_post_undefer_from_a_worker(sup))
        return _complete(FIX)

    def on_verify(tid):
        if tid == FIX:
            clock.now = NOW + 50

    sup, order, state = _both(tmp_path, polls, clock, fix_step,
                              on_verify=on_verify)
    assert state == "succeeded", sup.run.read_status()
    assert answers == [(200, {"undeferring": True, "taskId": M})]
    _one_release(sup, "operator")


def _arbiter(tmp_path, *, satisfied, bound, accepted, now,
             poll_exit=None) -> LoopSupervisor:
    """001 deferred behind 003 and on a condition, as the applier leaves it.
    003 is made `validated` at `satisfied` seconds (None: the record is one
    the engine never stamped), the operator's request is accepted at
    `accepted` (None: none), and the clock then reads `now`."""
    clock = Clock()
    polls = Polls(_exit(0, "ready") if poll_exit is None
                  else _exit(poll_exit, "scripted"))
    tasks = _tasks(M, FIX)
    tasks[0].update(
        status="pending", dependsOn=[FIX], deferredBehind=[FIX],
        deferredBehindAdded=[FIX], deferredReason=REASON,
        deferredUntil=_at(bound),
        deferredCondition={"cmd": CMD, "pollEvery": 30, "max": 300,
                           "pollStartedAt": _at(0), "deadlineAt": _at(bound)})
    sup = _sup(tmp_path / "run", {}, tasks, polls, clock)
    sup.run.write_tasks({"version": 1, "tasks": tasks})
    if satisfied is None:
        sup.run.set_tasks_write_hook(None)
    clock.now = NOW + (satisfied if satisfied is not None else 0)
    doc = sup.run.read_tasks()
    next(t for t in doc["tasks"] if t["id"] == FIX)["status"] = "validated"
    sup.run.write_tasks(doc)
    if accepted is not None:
        clock.now = NOW + accepted
        sup.request_undefer(M)
    clock.now = NOW + now
    sup._polls = polls  # type: ignore[attr-defined]
    sup._clock = clock  # type: ignore[attr-defined]
    return sup


def _consume(sup: LoopSupervisor, order: tuple[str, ...]) -> None:
    for step in order:
        if step == "operator":
            sup._apply_undefer_requests()
        elif step == "tasks":
            sup._apply_deferred_behind_releases()
        else:
            asyncio.run(sup._poll_deferral_conditions())


_BOUNDARY = ("operator", "tasks", "poll")
_ORDERS = [_BOUNDARY, tuple(reversed(_BOUNDARY))]
# (satisfied, bound, accepted, now, winner): every moment in seconds.
_CASES = [
    pytest.param(35, 300, None, 61, "tasks", id="tasks-before-a-due-poll"),
    pytest.param(299, 300, None, 301, "tasks", id="tasks-1s-before-bound"),
    pytest.param(300, 300, None, 301, "timeout", id="tasks-at-the-bound"),
    pytest.param(301, 300, None, 305, "timeout", id="bound-before-tasks"),
    pytest.param(35, 300, 40, 61, "tasks", id="tasks-then-operator"),
    pytest.param(40, 300, 35, 61, "operator", id="operator-then-tasks"),
    pytest.param(35, 300, 35, 61, "tasks", id="tasks-and-operator-tie"),
    pytest.param(301, 300, 299, 305, "operator", id="operator-then-bound"),
    pytest.param(50, 300, 310, 320, "tasks", id="tasks-bound-operator"),
    pytest.param(301, 300, 302, 305, "timeout", id="bound-tasks-operator"),
    pytest.param(None, 300, None, 305, "timeout", id="unstamped-seen-late"),
    pytest.param(None, 300, None, 100, "tasks", id="unstamped-seen-early"),
]


@pytest.mark.parametrize("order", _ORDERS, ids=["-".join(o) for o in _ORDERS])
@pytest.mark.parametrize("satisfied,bound,accepted,now,winner", _CASES)
def test_the_earliest_trigger_wins_whichever_consumer_looks_first(
        tmp_path, satisfied, bound, accepted, now, winner, order):
    """Every trigger counts from the moment it became true, so the winner is
    the same whatever order the operator, tasks and poll consumers run in
    and however late the boundary is. Equal moments go to the bound, then
    the tasks, then the operator."""
    sup = _arbiter(tmp_path, satisfied=satisfied, bound=bound,
                   accepted=accepted, now=now)
    _consume(sup, order)
    _one_release(sup, winner)
    assert sup._polls.calls == []   # a release already met needs no poll


def test_tasks_finishing_while_a_poll_runs_beat_that_polls_exit_zero(tmp_path):
    """The tasks become done at +50s while the +31s poll is running; the
    poll's exit 0 is in hand at +61s. The tasks came first: one release by
    `tasks`, no condition-met event (the poll itself is recorded as a poll)."""
    sup = _arbiter(tmp_path, satisfied=None, bound=300, accepted=None, now=31)
    sup.run.set_tasks_write_hook(sup._stamp_deferral_satisfaction)
    doc = sup.run.read_tasks()
    next(t for t in doc["tasks"] if t["id"] == FIX)["status"] = "pending"
    sup.run.write_tasks(doc)
    clock, polls = sup._clock, sup._polls

    async def poll_while_tasks_finish(cmd, *, cwd, bound_s, extra_env=None):
        clock.now = NOW + 50
        d = sup.run.read_tasks()
        next(t for t in d["tasks"] if t["id"] == FIX)["status"] = "validated"
        sup.run.write_tasks(d)
        clock.now = NOW + 61
        return await polls(cmd, cwd=cwd, bound_s=bound_s,
                           extra_env=extra_env)

    sup._poll_runner = poll_while_tasks_finish
    asyncio.run(sup._poll_deferral_conditions())
    _one_release(sup, "tasks")
    assert len(polls.calls) == 1
    assert [e["exitCode"] for e in _events(sup.run.root,
                                            "task.deferral_poll")] == [0]


def test_an_undone_dependency_clears_the_satisfied_stamp_and_a_later_one_restamps(
        tmp_path):
    """The stamp records when EVERY id the deferral waits behind first
    satisfied a dependency: one that stops satisfying (a reopened task)
    clears it, and the moment it is satisfied again is the new one."""
    sup = _arbiter(tmp_path, satisfied=35, bound=300, accepted=None, now=40)

    def stamp() -> str | None:
        return _record(sup).get("deferredBehindSatisfiedAt")

    def set_fix(status: str, at: int) -> None:
        sup._clock.now = NOW + at
        doc = sup.run.read_tasks()
        next(t for t in doc["tasks"] if t["id"] == FIX)["status"] = status
        sup.run.write_tasks(doc)

    assert stamp().startswith(utc_from_epoch(NOW + 35)[:-1])
    set_fix("pending", 50)
    assert stamp() is None
    set_fix("completed", 90)
    assert stamp().startswith(utc_from_epoch(NOW + 90)[:-1])
    set_fix("completed", 120)  # a later write keeps the first moment
    assert stamp().startswith(utc_from_epoch(NOW + 90)[:-1])


def test_a_lost_request_does_not_release_a_later_deferral_of_the_task(
        tmp_path):
    """An operator request that lost to the tasks is drained with that
    release: the task deferring again afterwards is not released by it."""
    sup = _arbiter(tmp_path, satisfied=35, bound=300, accepted=40, now=61)
    _consume(sup, _BOUNDARY)
    _one_release(sup, "tasks")
    doc = sup.run.read_tasks()
    m = next(t for t in doc["tasks"] if t["id"] == M)
    m.update(deferredUntil=_at(900), deferredReason=REASON)
    sup.run.write_tasks(doc)
    assert sup._apply_undefer_requests() == []
    assert _record(sup)["deferredUntil"] == _at(900)


# -- Decision 10, retry: each moment is the one the trigger became true at, ----
# -- to the microsecond, never a later clock read --------------------------------


def _waiting(tmp_path, *, bound: float, now: float) -> LoopSupervisor:
    """001 deferred behind 003 (not yet done) and on a condition whose first
    poll is due at +30s, the satisfaction stamp hook live, clock at `now`."""
    sup = _arbiter(tmp_path, satisfied=None, bound=bound, accepted=None,
                   now=now)
    sup.run.set_tasks_write_hook(sup._stamp_deferral_satisfaction)
    doc = sup.run.read_tasks()
    next(t for t in doc["tasks"] if t["id"] == FIX)["status"] = "pending"
    sup.run.write_tasks(doc)
    assert "deferredBehindSatisfiedAt" not in _record(sup)
    return sup


def _validate_fix(sup: LoopSupervisor, at: float) -> None:
    sup._clock.now = NOW + at
    doc = sup.run.read_tasks()
    next(t for t in doc["tasks"] if t["id"] == FIX)["status"] = "validated"
    sup.run.write_tasks(doc)


def _route_undefer(sup: LoopSupervisor, at: float) -> None:
    sup._clock.now = NOW + at
    assert _post_undefer_from_a_worker(sup) == (
        200, {"undeferring": True, "taskId": M})


def _poll_returns_at(sup: LoopSupervisor, at: float, code: int = 0) -> None:
    """The scripted poll's result is in hand at `at` seconds."""
    clock, polls = sup._clock, sup._polls

    async def runner(cmd, *, cwd, bound_s, extra_env=None):
        result = await polls(cmd, cwd=cwd, bound_s=bound_s,
                             extra_env=extra_env)
        clock.now = NOW + at
        return PollResult(code, False, result.output)

    sup._poll_runner = runner


def _while_the_poll_is_recorded(sup: LoopSupervisor, then) -> None:
    """Run `then()` while the loop emits `task.deferral_poll`: after the
    poll's result is in hand and before any release is committed."""
    emit = sup.run.emit

    def emit_then(kind, **fields):
        if kind == "task.deferral_poll":
            then()
        emit(kind, **fields)

    sup.run.emit = emit_then


def test_a_poll_in_hand_before_the_bound_wins_though_recording_it_crosses_it(
        tmp_path):
    """Review probe: the poll's exit 0 is in hand at +39s, the bound is +40s,
    and the clock reads +41s by the time the poll event has been emitted. The
    condition came first: one release by `condition`, no timeout."""
    sup = _waiting(tmp_path, bound=40, now=30)
    _poll_returns_at(sup, 39)
    _while_the_poll_is_recorded(
        sup, lambda: setattr(sup._clock, "now", NOW + 41))
    assert asyncio.run(sup._poll_deferral_conditions()) == [M]
    _one_release(sup, "condition")
    assert "deferralTimedOut" not in _record(sup)


def test_a_poll_in_hand_a_millisecond_before_the_bound_wins(tmp_path):
    """The same rule below a second: the result is in hand at +39.9995s, the
    clock reads +40.0005s once the poll is recorded. Still `condition`."""
    sup = _waiting(tmp_path, bound=40, now=30)
    _poll_returns_at(sup, 39.9995)
    _while_the_poll_is_recorded(
        sup, lambda: setattr(sup._clock, "now", NOW + 40.0005))
    asyncio.run(sup._poll_deferral_conditions())
    _one_release(sup, "condition")


def test_an_undefer_accepted_while_the_poll_is_recorded_loses_to_its_exit_zero(
        tmp_path):
    """The poll's exit 0 is in hand at +31s; the operator's request reaches
    the real route at +31.5s, while the loop records the poll. The condition
    came first: one release by `condition`, no `task.undeferred`, and the
    request is drained with it."""
    sup = _waiting(tmp_path, bound=300, now=30)
    _poll_returns_at(sup, 31)
    _while_the_poll_is_recorded(sup, lambda: _route_undefer(sup, 31.5))
    asyncio.run(sup._poll_deferral_conditions())
    _one_release(sup, "condition")


def test_tasks_done_while_the_poll_is_recorded_lose_to_its_exit_zero(tmp_path):
    """The poll's exit 0 is in hand at +31s; the fix task is validated at
    +31.5s, while the poll is recorded. The condition came first."""
    sup = _waiting(tmp_path, bound=300, now=30)
    _poll_returns_at(sup, 31)
    _while_the_poll_is_recorded(sup, lambda: _validate_fix(sup, 31.5))
    asyncio.run(sup._poll_deferral_conditions())
    _one_release(sup, "condition")


@pytest.mark.parametrize("order", _ORDERS, ids=["-".join(o) for o in _ORDERS])
def test_an_undefer_600us_before_the_tasks_were_done_releases_by_operator(
        tmp_path, order):
    """Review probe: the real route accepts the request at +35.000200s and
    the fix task is validated at +35.000800s. The operator came first, by
    600 microseconds: one release by `operator` with one `task.undeferred`,
    whichever consumer looks first at the +61s boundary."""
    sup = _waiting(tmp_path, bound=300, now=30)
    _route_undefer(sup, 35.0002)
    _validate_fix(sup, 35.0008)
    sup._clock.now = NOW + 61
    _consume(sup, order)
    _one_release(sup, "operator")
    assert sup._polls.calls == []


@pytest.mark.parametrize("order", _ORDERS, ids=["-".join(o) for o in _ORDERS])
def test_tasks_done_600us_before_an_undefer_release_by_tasks(tmp_path, order):
    """The other way round: validated at +35.000200s, the request accepted
    at +35.000800s. The tasks came first: one release by `tasks`, no
    `task.undeferred`, the request drained."""
    sup = _waiting(tmp_path, bound=300, now=30)
    _validate_fix(sup, 35.0002)
    _route_undefer(sup, 35.0008)
    sup._clock.now = NOW + 61
    _consume(sup, order)
    _one_release(sup, "tasks")


def test_the_satisfaction_stamp_keeps_the_microsecond(tmp_path):
    """The stamp is written at the resolution the arbitration compares at:
    reading it back gives the moment the write made the tasks done."""
    sup = _waiting(tmp_path, bound=300, now=30)
    _validate_fix(sup, 35.000123)
    stamp = _record(sup)["deferredBehindSatisfiedAt"]
    assert stamp == _at(35)[:-1] + ".000123Z"
    assert sup._moment_us(sup._parse_iso_epoch(stamp)) == sup._moment_us(
        NOW + 35.000123)


@pytest.mark.parametrize("order", _ORDERS, ids=["-".join(o) for o in _ORDERS])
def test_a_petition_confirmed_before_an_undefer_release_by_tasks(
        tmp_path, order):
    """The fix task is `petitioned` and review CONFIRMS its petition at +35s,
    which settles it (it now satisfies a dependency); the operator's request
    is accepted at +40s and the loop looks at +61s. The settlement is
    stamped on the write that applies it, so the tasks came first: one
    release by `tasks`, no `task.undeferred`."""
    from ralphd.engine import petitions
    sup = _waiting(tmp_path, bound=300, now=30)
    doc = sup.run.read_tasks()
    fix = next(t for t in doc["tasks"] if t["id"] == FIX)
    fix["status"] = "petitioned"
    sup.run.write_tasks(doc)
    sup._clock.now = NOW + 35
    ruling = [{"obligation": petitions.task_petition_obligation(fix),
               "adjudication": "CONFIRMED"}]
    petitions.record_confirmed_adjudications(sup.run, ruling)
    assert sup._apply_confirmed_petition_adjudications(ruling) == [FIX]
    assert _record(sup)["deferredBehindSatisfiedAt"].startswith(_at(35)[:-1])
    _route_undefer(sup, 40)
    sup._clock.now = NOW + 61
    _consume(sup, order)
    _one_release(sup, "tasks")


# -- Decision 10, retry 2: a trigger is met when its moment is at or before ----
# -- the clock as the loop arbitrates, and the tasks count from the commit -----


def test_a_failed_poll_then_the_bound_then_an_undefer_releases_by_timeout(
        tmp_path):
    """Review probe: the poll returns exit 7 at +39s, the bound passes at
    +40s, and the real route accepts an undefer at +41s while the poll is
    recorded. The bound came first: one release by `timeout`, carrying the
    poll's exit code, no `task.undeferred`, the request drained."""
    sup = _waiting(tmp_path, bound=40, now=30)
    _poll_returns_at(sup, 39, code=7)
    _while_the_poll_is_recorded(sup, lambda: _route_undefer(sup, 41))
    assert asyncio.run(sup._poll_deferral_conditions()) == [M]
    _one_release(sup, "timeout")
    assert _record(sup)["deferralTimedOut"]["lastExitCode"] == 7


def test_a_failed_poll_then_the_bound_then_the_tasks_releases_by_timeout(
        tmp_path):
    """The same rule against the tasks: exit 7 at +39s, the bound at +40s,
    the fix task validated at +41s while the poll is recorded. Timeout."""
    sup = _waiting(tmp_path, bound=40, now=30)
    _poll_returns_at(sup, 39, code=7)
    _while_the_poll_is_recorded(sup, lambda: _validate_fix(sup, 41))
    asyncio.run(sup._poll_deferral_conditions())
    _one_release(sup, "timeout")


def test_a_failed_poll_before_an_undefer_before_the_bound_is_operator(
        tmp_path):
    """The bound not yet passed when the request arrives: exit 7 at +39s,
    the undefer at +39.5s, the bound at +40s. The operator came first."""
    sup = _waiting(tmp_path, bound=40, now=30)
    _poll_returns_at(sup, 39, code=7)
    _while_the_poll_is_recorded(sup, lambda: _route_undefer(sup, 39.5))
    asyncio.run(sup._poll_deferral_conditions())
    _one_release(sup, "operator")


def _validate_fix_landing(sup: LoopSupervisor, monkeypatch, *, begins: float,
                          lands: float, meanwhile=None) -> None:
    """Validate the fix task in a write that begins at `begins` seconds and
    whose record lands at `lands`; `meanwhile()` runs in between, while the
    authoritative record still shows the fix task pending."""
    from ralphd.engine import privsep
    real = privsep.write_protected_tasks_json
    state = {"first": True}

    def slow_write(protected, view, obj):
        if state["first"]:
            state["first"] = False
            assert next(t for t in sup.run.read_tasks()["tasks"]
                        if t["id"] == FIX)["status"] == "pending"
            if meanwhile is not None:
                meanwhile()
            sup._clock.now = NOW + lands
        real(protected, view, obj)

    monkeypatch.setattr(privsep, "write_protected_tasks_json", slow_write)
    _validate_fix(sup, begins)
    monkeypatch.setattr(privsep, "write_protected_tasks_json", real)


@pytest.mark.parametrize("order", _ORDERS, ids=["-".join(o) for o in _ORDERS])
def test_an_undefer_accepted_while_the_tasks_write_lands_releases_by_operator(
        tmp_path, monkeypatch, order):
    """Review probe: the write validating the fix task begins at +35s and
    lands at +37s; the real route accepts an undefer at +36s, while the
    authoritative record still shows the fix pending. The operator came
    first: one release by `operator` with one `task.undeferred`."""
    sup = _waiting(tmp_path, bound=300, now=30)
    _validate_fix_landing(sup, monkeypatch, begins=35, lands=37,
                          meanwhile=lambda: _route_undefer(sup, 36))
    assert _record(sup)["deferredBehindSatisfiedAt"] == _at(37)[:-1] + (
        ".000000Z")
    sup._clock.now = NOW + 61
    _consume(sup, order)
    _one_release(sup, "operator")


@pytest.mark.parametrize("order", _ORDERS, ids=["-".join(o) for o in _ORDERS])
def test_a_bound_passed_while_the_tasks_write_lands_releases_by_timeout(
        tmp_path, monkeypatch, order):
    """The same rule against the bound: the write begins at +35s, the bound
    passes at +36s, the record lands at +37s. The timeout came first."""
    sup = _waiting(tmp_path, bound=36, now=30)
    _validate_fix_landing(sup, monkeypatch, begins=35, lands=37)
    sup._clock.now = NOW + 61
    _consume(sup, order)
    _one_release(sup, "timeout")


@pytest.mark.parametrize("order", _ORDERS, ids=["-".join(o) for o in _ORDERS])
def test_an_undefer_after_the_tasks_write_landed_releases_by_tasks(
        tmp_path, monkeypatch, order):
    """And no later than the commit: the write begins at +35s and lands at
    +37s, the request is accepted at +38s. The tasks came first."""
    sup = _waiting(tmp_path, bound=300, now=30)
    _validate_fix_landing(sup, monkeypatch, begins=35, lands=37)
    _route_undefer(sup, 38)
    sup._clock.now = NOW + 61
    _consume(sup, order)
    _one_release(sup, "tasks")


def _slow_view_refresh(sup: LoopSupervisor, monkeypatch, *, to: float,
                       meanwhile=None, fail: bool = False) -> None:
    """Delay ONLY the agent-readable view copy's refresh: the authoritative
    record is already in place when the view's `os.replace` runs, which
    advances the fake clock to `to` seconds (and runs `meanwhile()` first, and
    optionally fails like a view that could not be written). Nothing else
    about the write moves."""
    from ralphd.engine import privsep
    real = os.replace
    view = sup.run.tasks_file
    slow = {"left": 1}   # the first refresh only: the validating write's

    def replace(src, dst, *a, **kw):
        if Path(dst) == view and slow["left"]:
            slow["left"] -= 1
            if meanwhile is not None:
                meanwhile()
            sup._clock.now = NOW + to
            if fail:
                raise OSError("view copy not writable")
        return real(src, dst, *a, **kw)

    monkeypatch.setattr(privsep.os, "replace", replace)


@pytest.mark.parametrize("order", _ORDERS, ids=["-".join(o) for o in _ORDERS])
def test_a_slow_view_refresh_past_the_bound_still_releases_by_tasks(
        tmp_path, monkeypatch, order):
    """Review probe (cure-01-02 attempt 3): the fix task is validated at
    +79.25s and the authoritative record lands then; only the view copy's
    refresh is slow and ends at +81s, past the +80s bound. The stamp is the
    landing moment, so the tasks came first: one release by `tasks`."""
    sup = _waiting(tmp_path, bound=80, now=30)
    _slow_view_refresh(sup, monkeypatch, to=81)
    _validate_fix(sup, 79.25)
    assert _record(sup)["deferredBehindSatisfiedAt"] == _at(79.25)[:-1] + (
        ".250000Z")
    sup._clock.now = NOW + 100
    _consume(sup, order)
    _one_release(sup, "tasks")


@pytest.mark.parametrize("order", _ORDERS, ids=["-".join(o) for o in _ORDERS])
def test_a_view_refresh_that_fails_after_the_bound_still_releases_by_tasks(
        tmp_path, monkeypatch, order):
    """The same rule when the view copy cannot be refreshed at all (a
    best-effort write that fails after the bound passed): the record landed
    at +79s, so the tasks came first."""
    sup = _waiting(tmp_path, bound=80, now=30)
    _slow_view_refresh(sup, monkeypatch, to=90, fail=True)
    _validate_fix(sup, 79)
    sup._clock.now = NOW + 100
    _consume(sup, order)
    _one_release(sup, "tasks")


@pytest.mark.parametrize("order", _ORDERS, ids=["-".join(o) for o in _ORDERS])
def test_an_undefer_accepted_during_the_view_refresh_loses_to_the_tasks(
        tmp_path, monkeypatch, order):
    """The record lands at +35s; the request is accepted at +36s, while the
    view copy is still being refreshed. The tasks were done at the landing,
    before the request: one release by `tasks`, no `task.undeferred`."""
    sup = _waiting(tmp_path, bound=300, now=30)
    _slow_view_refresh(sup, monkeypatch, to=37,
                       meanwhile=lambda: _route_undefer(sup, 36))
    _validate_fix(sup, 35)
    sup._clock.now = NOW + 61
    _consume(sup, order)
    _one_release(sup, "tasks")


def test_the_second_write_keeps_the_landing_moment(tmp_path, monkeypatch):
    """The stamp is the landing moment, landed before the view refresh:
    a slow refresh does not move it, and a later unrelated rewrite (with its
    own slow refresh) keeps it."""
    sup = _waiting(tmp_path, bound=300, now=30)
    _slow_view_refresh(sup, monkeypatch, to=50)
    _validate_fix(sup, 35)
    stamped = _record(sup)["deferredBehindSatisfiedAt"]
    assert stamped == _at(35)[:-1] + ".000000Z"
    doc = sup.run.read_tasks()
    sup._clock.now = NOW + 60
    sup.run.write_tasks(doc)   # an unrelated rewrite keeps the stamp
    assert _record(sup)["deferredBehindSatisfiedAt"] == stamped


# -- Decision 10, cure-01-01-2 retry: the landing moment survives a repair ----
# -- and an interruption; the record never carries a moment before it --------


class _Stopped(BaseException):
    """The engine process dying at a chosen point of a write (nothing in the
    write path may catch it, as nothing catches a killed process)."""


def _landing_at(sup: LoopSupervisor, monkeypatch, *, lands: float,
                chmod_fails_to: float | None = None,
                at_view=None) -> dict:
    """Script the write that validates the fix task: the authoritative
    record's replacement commits at `lands` seconds (the clock reaches
    `lands` while the record's temp file is first written, so the commit
    point right after it -- the last step before `os.replace` -- reads
    `lands`). Optionally the record's chmod after that replacement fails
    once with a transient PermissionError, moving the clock to
    `chmod_fails_to` (the repair and retry run then); `at_view()` runs when
    the view copy's refresh begins (with the protected record as it is on
    disk at that instant). Returns a dict counting what happened."""
    from ralphd.engine import privsep
    real_replace, real_chmod = os.replace, os.chmod
    real_write_text = Path.write_text
    protected, view = sup.run.protected_tasks_file, sup.run.tasks_file
    seen = {"record_replacements": 0, "chmod_failures": 0, "tmp_writes": 0}

    def write_text(self, *a, **kw):
        out = real_write_text(self, *a, **kw)
        if self.parent == protected.parent:
            seen["tmp_writes"] += 1
            if seen["tmp_writes"] == 1:
                sup._clock.now = NOW + lands
        return out

    def replace(src, dst, *a, **kw):
        if Path(dst) == protected:
            seen["record_replacements"] += 1
        elif Path(dst) == view and at_view is not None:
            at_view(json.loads(protected.read_text()))
        return real_replace(src, dst, *a, **kw)

    def chmod(path, mode, *a, **kw):
        if (Path(path) == protected and chmod_fails_to is not None
                and not seen["chmod_failures"]):
            seen["chmod_failures"] += 1
            sup._clock.now = NOW + chmod_fails_to
            raise PermissionError(13, "Permission denied", str(path))
        return real_chmod(path, mode, *a, **kw)

    monkeypatch.setattr(Path, "write_text", write_text)
    monkeypatch.setattr(privsep.os, "replace", replace)
    monkeypatch.setattr(privsep.os, "chmod", chmod)
    return seen


def _on_disk(sup: LoopSupervisor, task_id: str = M) -> dict:
    doc = json.loads(sup.run.protected_tasks_file.read_text())
    return next(t for t in doc["tasks"] if t["id"] == task_id)


def _resumed(sup: LoopSupervisor, at: float) -> LoopSupervisor:
    """A new engine process on the same run directory, its clock at `at`
    seconds: nothing in memory survives, only what the record holds."""
    clock = sup._clock
    clock.now = NOW + at
    again = _supervisor(sup.run.root, {})
    again.iterations_used = 1
    again._now_epoch = clock  # type: ignore[method-assign]
    again._deadline_epoch = NOW + 10**9
    again._poll_runner = sup._polls
    again._polls = sup._polls  # type: ignore[attr-defined]
    again._clock = clock  # type: ignore[attr-defined]
    return again


@pytest.mark.parametrize("order", _ORDERS, ids=["-".join(o) for o in _ORDERS])
def test_a_chmod_repair_after_the_landing_keeps_the_landing_moment(
        tmp_path, monkeypatch, order):
    """Review probe (cure-01-01-2 attempt 1): the write begins at +44.125s,
    the record first lands at +46.75s, before the +48s bound; the record's
    chmod then fails once and the repair-and-retry runs at +51.25s. The
    tasks were done at the landing: the stamp is +46.75s and the deferral is
    released once, by `tasks`."""
    sup = _waiting(tmp_path, bound=48, now=30)
    seen = _landing_at(sup, monkeypatch, lands=46.75, chmod_fails_to=51.25)
    _validate_fix(sup, 44.125)
    assert seen["chmod_failures"] == 1
    assert _on_disk(sup)["deferredBehindSatisfiedAt"] == _at(46.75)[:-1] + (
        ".750000Z")
    view = json.loads(sup.run.tasks_file.read_text())
    assert view == json.loads(sup.run.protected_tasks_file.read_text())
    sup._clock.now = NOW + 60
    _consume(sup, order)
    _one_release(sup, "tasks")


@pytest.mark.parametrize("order", _ORDERS, ids=["-".join(o) for o in _ORDERS])
def test_an_interrupted_view_refresh_leaves_the_landing_moment_for_a_resume(
        tmp_path, monkeypatch, order):
    """Review probe (cure-01-01-2 attempt 1): the write begins at +44.125s,
    the record lands at +46.75s, the engine dies during the view refresh.
    The record on disk already carries +46.75s (never the +44.125s the write
    began at), so the resumed engine honours the +46s bound: one release
    by `timeout`."""
    sup = _waiting(tmp_path, bound=46, now=30)
    at_refresh: list = []

    def die(record):
        at_refresh.append(record)
        raise _Stopped()

    _landing_at(sup, monkeypatch, lands=46.75, at_view=die)
    with pytest.raises(_Stopped):
        _validate_fix(sup, 44.125)
    stamped = _at(46.75)[:-1] + ".750000Z"
    landed = next(t for t in at_refresh[0]["tasks"] if t["id"] == M)
    assert landed["deferredBehindSatisfiedAt"] == stamped
    monkeypatch.undo()
    again = _resumed(sup, 60)
    assert _record(again)["deferredBehindSatisfiedAt"] == stamped
    _consume(again, order)
    _one_release(again, "timeout")


@pytest.mark.parametrize("order", _ORDERS, ids=["-".join(o) for o in _ORDERS])
def test_an_interrupted_view_refresh_after_an_early_landing_resumes_by_tasks(
        tmp_path, monkeypatch, order):
    """The same rule the other way round: the record lands at +45.5s,
    before the +46s bound, and the engine dies during the view refresh at
    +47s. The resumed engine (at +60s) releases by `tasks`."""
    sup = _waiting(tmp_path, bound=46, now=30)

    def die(record):
        sup._clock.now = NOW + 47
        raise _Stopped()

    _landing_at(sup, monkeypatch, lands=45.5, at_view=die)
    with pytest.raises(_Stopped):
        _validate_fix(sup, 44.125)
    monkeypatch.undo()
    again = _resumed(sup, 60)
    assert _record(again)["deferredBehindSatisfiedAt"] == _at(45.5)[:-1] + (
        ".500000Z")
    _consume(again, order)
    _one_release(again, "tasks")


@pytest.mark.parametrize("order", _ORDERS, ids=["-".join(o) for o in _ORDERS])
def test_a_write_repaired_before_its_landing_is_stamped_at_the_landing(
        tmp_path, monkeypatch, order):
    """The moment is the record's first REPLACEMENT, not the first attempt:
    the attempt begun at +44.125s fails before replacing anything (its temp
    file cannot be written); the repaired retry lands at +46.75s, past the
    +46s bound. The timeout came first."""
    sup = _waiting(tmp_path, bound=46, now=30)
    seen = _landing_at(sup, monkeypatch, lands=46.75)
    failed = {"n": 0}

    def write_text(self, *a, **kw):
        if (self.parent == sup.run.protected_tasks_file.parent
                and not failed["n"]):
            failed["n"] += 1
            raise PermissionError(13, "Permission denied", str(self))
        return real_write_text(self, *a, **kw)

    real_write_text = Path.write_text
    monkeypatch.setattr(Path, "write_text", write_text)
    _validate_fix(sup, 44.125)
    monkeypatch.undo()
    # one replacement, the repaired one, carried the statuses and the stamp
    assert failed["n"] == 1 and seen["record_replacements"] == 1
    assert _on_disk(sup)["deferredBehindSatisfiedAt"] == _at(46.75)[:-1] + (
        ".750000Z")
    sup._clock.now = NOW + 60
    _consume(sup, order)
    _one_release(sup, "timeout")


@pytest.mark.parametrize("order", _ORDERS, ids=["-".join(o) for o in _ORDERS])
def test_an_undefer_accepted_during_the_repair_loses_to_the_landed_tasks(
        tmp_path, monkeypatch, order):
    """The record lands at +46.75s; its chmod fails and, while the repair
    runs, the real route accepts an undefer (+49s) before the retry lands
    (+50s). The tasks were done at the landing, before the request: one
    release by `tasks`, no `task.undeferred`."""
    from ralphd.engine import privsep
    sup = _waiting(tmp_path, bound=300, now=30)
    _landing_at(sup, monkeypatch, lands=46.75, chmod_fails_to=48.5)
    real_repair = privsep._repair_protected_tasks_dir

    def repair(path):
        _route_undefer(sup, 49)
        sup._clock.now = NOW + 50
        return real_repair(path)

    monkeypatch.setattr(privsep, "_repair_protected_tasks_dir", repair)
    _validate_fix(sup, 44.125)
    monkeypatch.undo()
    assert sup._undefer_requests == [M]
    sup._clock.now = NOW + 61
    _consume(sup, order)
    _one_release(sup, "tasks")


def test_a_stop_between_the_landing_and_the_stamp_never_records_an_earlier_moment(
        tmp_path, monkeypatch):
    """The engine dies after the commit point stamped the moment but before
    the replacement (while the stamped temp file is written): the record on
    disk is the one before the write -- the fix pending and no stamp, never
    the fix validated without its moment and never the moment the write
    began. The tasks are counted from when a write commits them: the
    resumed engine releases nothing at +60s, then validates the fix at +62s
    and releases by `tasks`, stamped +62s."""
    sup = _waiting(tmp_path, bound=300, now=30)
    seen = _landing_at(sup, monkeypatch, lands=46.75)
    helper_write_text = Path.write_text

    def write_text(self, *a, **kw):
        if (self.parent == sup.run.protected_tasks_file.parent
                and seen["tmp_writes"] == 1):
            raise _Stopped()      # the stamped rewrite of the temp file
        return helper_write_text(self, *a, **kw)

    monkeypatch.setattr(Path, "write_text", write_text)
    with pytest.raises(_Stopped):
        _validate_fix(sup, 44.125)
    monkeypatch.undo()
    assert seen["record_replacements"] == 0
    assert "deferredBehindSatisfiedAt" not in _on_disk(sup)
    assert _on_disk(sup, FIX)["status"] == "pending"
    again = _resumed(sup, 60)
    _consume(again, ("operator", "tasks"))
    assert not _events(again.run.root, "task.deferral_released")
    _validate_fix(again, 62)
    assert _on_disk(again)["deferredBehindSatisfiedAt"] == _at(62)[:-1] + (
        ".000000Z")
    _consume(again, _BOUNDARY)
    _one_release(again, "tasks")


# -- Decision 10, cure-01-01-2 retry 2: satisfaction and its moment commit ----
# -- in ONE replacement of the record, or not at all --------------------------


def _record_replacement_fails(sup: LoopSupervisor, monkeypatch, times: int,
                              *, after_landing_chmod: bool = False) -> dict:
    """The protected record's `os.replace` raises a transient PermissionError
    `times` times (from the first replacement on, or -- with
    `after_landing_chmod` -- the first replacement lands, its chmod fails
    once, and the retry's replacement then fails)."""
    from ralphd.engine import privsep
    real_replace, real_chmod = os.replace, os.chmod
    protected = sup.run.protected_tasks_file
    seen = {"replacements": 0, "landed": 0, "failed": 0, "chmod": 0}

    def replace(src, dst, *a, **kw):
        if Path(dst) == protected:
            seen["replacements"] += 1
            first = seen["replacements"] == 1
            if seen["failed"] < times and not (after_landing_chmod and first):
                seen["failed"] += 1
                raise PermissionError(13, "Permission denied", str(dst))
            seen["landed"] += 1
        return real_replace(src, dst, *a, **kw)

    def chmod(path, mode, *a, **kw):
        if (after_landing_chmod and Path(path) == protected
                and not seen["chmod"]):
            seen["chmod"] += 1
            raise PermissionError(13, "Permission denied", str(path))
        return real_chmod(path, mode, *a, **kw)

    monkeypatch.setattr(privsep.os, "replace", replace)
    monkeypatch.setattr(privsep.os, "chmod", chmod)
    return seen


@pytest.mark.parametrize("order", _ORDERS, ids=["-".join(o) for o in _ORDERS])
@pytest.mark.parametrize("errors", [0, 1, 2], ids=["no-error", "one-error",
                                                    "two-errors"])
def test_failed_replacements_never_leave_satisfaction_without_its_moment(
        tmp_path, monkeypatch, errors, order):
    """Review probe (cure-01-01-2 attempt 2): the fix is validated at
    +62.875s, before the +63.5s bound, and the record's replacement meets
    0, 1 or 2 PermissionErrors. With 0 or 1 the record carries the fix
    validated AND +62.875s, and a fresh engine at +68.25s releases once by
    `tasks`. With 2 the write ends in RecordWriteFault and the record
    carries NEITHER (the statuses and their moment ride one replacement):
    the tasks never committed, so the fresh engine releases once by
    `timeout`, the trigger actually met first."""
    from ralphd.engine import privsep
    sup = _waiting(tmp_path, bound=63.5, now=30)
    seen = _record_replacement_fails(sup, monkeypatch, errors)
    if errors == 2:
        with pytest.raises(privsep.RecordWriteFault):
            _validate_fix(sup, 62.875)
    else:
        _validate_fix(sup, 62.875)
    monkeypatch.undo()
    assert seen["failed"] == errors and seen["landed"] == (errors < 2)
    rec, fix = _on_disk(sup), _on_disk(sup, FIX)
    if errors < 2:
        assert fix["status"] == "validated"
        assert rec["deferredBehindSatisfiedAt"] == _at(62.875)[:-1] + (
            ".875000Z")
    else:
        assert fix["status"] == "pending"
        assert "deferredBehindSatisfiedAt" not in rec
    again = _resumed(sup, 68.25)
    _consume(again, order)
    _one_release(again, "tasks" if errors < 2 else "timeout")


@pytest.mark.parametrize("order", _ORDERS, ids=["-".join(o) for o in _ORDERS])
def test_a_failed_retry_after_a_landing_keeps_the_landed_satisfaction_and_moment(
        tmp_path, monkeypatch, order):
    """Beyond the probe: the record lands at +62.875s (stamped), its chmod
    fails, and the retry's replacement fails too -- RecordWriteFault. What
    landed stands: the fix validated with +62.875s, so a fresh engine past
    the +63.5s bound releases once by `tasks`."""
    from ralphd.engine import privsep
    sup = _waiting(tmp_path, bound=63.5, now=30)
    seen = _record_replacement_fails(sup, monkeypatch, 1,
                                     after_landing_chmod=True)
    with pytest.raises(privsep.RecordWriteFault):
        _validate_fix(sup, 62.875)
    monkeypatch.undo()
    assert seen == {"replacements": 2, "landed": 1, "failed": 1, "chmod": 1}
    assert _on_disk(sup, FIX)["status"] == "validated"
    assert _on_disk(sup)["deferredBehindSatisfiedAt"] == _at(62.875)[:-1] + (
        ".875000Z")
    again = _resumed(sup, 68.25)
    _consume(again, order)
    _one_release(again, "tasks")


# -- 018 (cure-01-01-2 follow-up): the moment is read at the commit boundary --
# -- itself, after the temp write that carries the stamp, not before it -------


def _stamped_writes_move_clock(sup: LoopSupervisor, monkeypatch, to: dict,
                               *, during: dict | None = None) -> dict:
    """Script how long each temp write of the protected record takes: the
    record's temp write number `n` (1-based, across the whole write and its
    retries) ends with the clock at `to[n]` seconds, running `during[n]()`
    first (with the authoritative record still as it was before the write).
    Write 1 is each write's first, unstamped one; write 2 is the rewrite
    that carries the stamp. Returns what happened: the temp writes, the
    clock (seconds) at each replacement of the record, and the fix task's
    status on disk whenever the clock was moved."""
    real_write_text = Path.write_text
    real_replace = os.replace
    from ralphd.engine import privsep
    protected = sup.run.protected_tasks_file
    seen: dict = {"tmp_writes": 0, "replaced_at": [], "fix_on_disk": []}

    def write_text(self, *a, **kw):
        out = real_write_text(self, *a, **kw)
        if self.parent == protected.parent:
            seen["tmp_writes"] += 1
            n = seen["tmp_writes"]
            if during and n in during:
                during[n]()
            if n in to:
                seen["fix_on_disk"].append(_on_disk(sup, FIX)["status"])
                sup._clock.now = NOW + to[n]
        return out

    def replace(src, dst, *a, **kw):
        if Path(dst) == protected:
            seen["replaced_at"].append(round(sup._clock.now - NOW, 6))
        return real_replace(src, dst, *a, **kw)

    monkeypatch.setattr(Path, "write_text", write_text)
    monkeypatch.setattr(privsep.os, "replace", replace)
    return seen


@pytest.mark.parametrize("resume", [False, True], ids=["live", "resumed"])
@pytest.mark.parametrize("order", _ORDERS, ids=["-".join(o) for o in _ORDERS])
def test_a_bound_crossed_during_the_stamped_temp_write_releases_by_timeout(
        tmp_path, monkeypatch, order, resume):
    """Review probe (cure-01-01-2 attempt 3): the fix is validated at
    +42.25s; the temp write that carries the stamp takes until +43.875s,
    crossing the +43s bound while the record on disk still shows the fix
    pending; the record is replaced at +43.875s. The tasks committed after
    the bound, so the record carries +43.875s (never +42.25s), and the
    deferral is released once, by `timeout`, with no losing events -- live
    and after a resume."""
    sup = _waiting(tmp_path, bound=43, now=30)
    seen = _stamped_writes_move_clock(sup, monkeypatch, {2: 43.875})
    _validate_fix(sup, 42.25)
    monkeypatch.undo()
    assert seen["fix_on_disk"] == ["pending"]
    assert seen["replaced_at"] == [43.875]
    assert _on_disk(sup)["deferredBehindSatisfiedAt"] == _at(43.875)[:-1] + (
        ".875000Z")
    assert _on_disk(sup, FIX)["status"] == "validated"
    if resume:
        sup = _resumed(sup, 60)
    else:
        sup._clock.now = NOW + 60
    _consume(sup, order)
    _one_release(sup, "timeout")


@pytest.mark.parametrize("resume", [False, True], ids=["live", "resumed"])
@pytest.mark.parametrize("order", _ORDERS, ids=["-".join(o) for o in _ORDERS])
def test_a_bound_crossed_only_during_the_view_refresh_still_loses_to_tasks(
        tmp_path, monkeypatch, order, resume):
    """The stamped temp write takes time too (+42.25s to +42.75s) but ends
    before the +43s bound, so the record is replaced before it; only the
    view copy's refresh is slow, ending at +44s, past the bound. The tasks
    came first: the stamp lies before the bound and no later than the
    replacement, and the deferral is released once, by `tasks` -- live and
    after a resume."""
    sup = _waiting(tmp_path, bound=43, now=30)
    seen = _stamped_writes_move_clock(sup, monkeypatch, {2: 42.75})
    _slow_view_refresh(sup, monkeypatch, to=44)
    _validate_fix(sup, 42.25)
    monkeypatch.undo()
    assert seen["replaced_at"] == [42.75]
    stamp = sup._parse_iso_epoch(_on_disk(sup)["deferredBehindSatisfiedAt"])
    assert NOW + 42.25 <= stamp <= NOW + 42.75
    if resume:
        sup = _resumed(sup, 60)
    else:
        sup._clock.now = NOW + 60
    _consume(sup, order)
    _one_release(sup, "tasks")


@pytest.mark.parametrize("order", _ORDERS, ids=["-".join(o) for o in _ORDERS])
def test_an_undefer_accepted_during_the_stamped_temp_write_releases_by_operator(
        tmp_path, monkeypatch, order):
    """The same boundary against the operator: the fix is validated at
    +42.25s, the real route accepts an undefer at +43s while the stamped
    temp write is still being written, and the record is replaced at
    +43.875s. The request came before the commit: one release by
    `operator` with one `task.undeferred`."""
    sup = _waiting(tmp_path, bound=300, now=30)
    seen = _stamped_writes_move_clock(
        sup, monkeypatch, {2: 43.875},
        during={2: lambda: _route_undefer(sup, 43)})
    _validate_fix(sup, 42.25)
    monkeypatch.undo()
    assert seen["replaced_at"] == [43.875]
    assert _on_disk(sup)["deferredBehindSatisfiedAt"] == _at(43.875)[:-1] + (
        ".875000Z")
    sup._clock.now = NOW + 61
    _consume(sup, order)
    _one_release(sup, "operator")


@pytest.mark.parametrize("order", _ORDERS, ids=["-".join(o) for o in _ORDERS])
def test_every_stamped_rewrite_taking_time_still_ends_and_releases_by_timeout(
        tmp_path, monkeypatch, order):
    """Every temp write takes a whole second: the stamp read at +42.25s is
    written by +43.25s, past the +43s bound, so it is restamped +43.25s and
    written again by +44.25s. No trigger lies between +43.25s and +44.25s,
    so the record is replaced then -- three temp writes, one replacement --
    and the stamp orders the bound before the tasks: one release by
    `timeout`."""
    sup = _waiting(tmp_path, bound=43, now=30)
    seen = _stamped_writes_move_clock(
        sup, monkeypatch, {n: 42.25 + n - 1 for n in range(2, 12)})
    _validate_fix(sup, 42.25)
    monkeypatch.undo()
    assert seen["tmp_writes"] == 3
    assert seen["replaced_at"] == [44.25]
    assert _on_disk(sup)["deferredBehindSatisfiedAt"] == _at(43.25)[:-1] + (
        ".250000Z")
    sup._clock.now = NOW + 60
    _consume(sup, order)
    _one_release(sup, "timeout")


@pytest.mark.parametrize("order", _ORDERS, ids=["-".join(o) for o in _ORDERS])
@pytest.mark.parametrize("errors", [1, 2], ids=["one-error", "two-errors"])
def test_a_failed_pre_commit_replacement_after_the_crossing_keeps_atomicity(
        tmp_path, monkeypatch, errors, order):
    """The probe's write (the stamped temp write crosses the +43s bound,
    ending at +43.875s) meets 1 or 2 PermissionErrors on the record's
    replacement, before anything landed. With 1 the repaired retry lands
    the fix validated WITH a moment at or after +43.875s; with 2 the write
    ends in RecordWriteFault and the record carries NEITHER. Either way the
    bound came first: a fresh engine at +60s releases once, by `timeout`."""
    from ralphd.engine import privsep
    sup = _waiting(tmp_path, bound=43, now=30)
    failed = _record_replacement_fails(sup, monkeypatch, errors)
    seen = _stamped_writes_move_clock(sup, monkeypatch, {2: 43.875})
    if errors == 2:
        with pytest.raises(privsep.RecordWriteFault):
            _validate_fix(sup, 42.25)
    else:
        _validate_fix(sup, 42.25)
    monkeypatch.undo()
    assert failed["failed"] == errors and failed["landed"] == (errors < 2)
    assert seen["fix_on_disk"] == ["pending"]
    rec, fix = _on_disk(sup), _on_disk(sup, FIX)
    if errors < 2:
        assert fix["status"] == "validated"
        stamp = sup._parse_iso_epoch(rec["deferredBehindSatisfiedAt"])
        assert stamp >= NOW + 43.875
    else:
        assert fix["status"] == "pending"
        assert "deferredBehindSatisfiedAt" not in rec
    again = _resumed(sup, 60)
    _consume(again, order)
    _one_release(again, "timeout")


@pytest.mark.parametrize("order", _ORDERS, ids=["-".join(o) for o in _ORDERS])
def test_a_failed_post_commit_retry_after_the_crossing_keeps_both(
        tmp_path, monkeypatch, order):
    """The probe's write lands at +43.875s (stamped then, past the +43s
    bound), its chmod fails, and the retry's replacement fails too --
    RecordWriteFault after the landing. What landed stands: the fix
    validated WITH +43.875s, so a fresh engine releases once, by
    `timeout`."""
    from ralphd.engine import privsep
    sup = _waiting(tmp_path, bound=43, now=30)
    failed = _record_replacement_fails(sup, monkeypatch, 1,
                                       after_landing_chmod=True)
    _stamped_writes_move_clock(sup, monkeypatch, {2: 43.875})
    with pytest.raises(privsep.RecordWriteFault):
        _validate_fix(sup, 42.25)
    monkeypatch.undo()
    assert failed == {"replacements": 2, "landed": 1, "failed": 1, "chmod": 1}
    assert _on_disk(sup, FIX)["status"] == "validated"
    assert _on_disk(sup)["deferredBehindSatisfiedAt"] == _at(43.875)[:-1] + (
        ".875000Z")
    again = _resumed(sup, 60)
    _consume(again, order)
    _one_release(again, "timeout")


def _record_write_steps(sup: LoopSupervisor, monkeypatch, *, stop_at: int,
                        exc, sticky: bool = False) -> list:
    """Count every file step of a record write (temp writes, replacements
    and chmods of the protected record and its view) and raise `exc()` at
    step number `stop_at` (1-based) -- with `sticky`, at every step from
    there on. Returns the list of steps taken."""
    from ralphd.engine import privsep
    real_replace, real_chmod = os.replace, os.chmod
    real_write_text = Path.write_text
    protected, view = sup.run.protected_tasks_file, sup.run.tasks_file
    ours = (protected.parent, view.parent)
    steps: list = []

    def step(name):
        steps.append(name)
        if len(steps) == stop_at or (sticky and len(steps) > stop_at):
            raise exc()

    def write_text(self, *a, **kw):
        if self.parent in ours and self.name.startswith("tasks"):
            step("write")
        return real_write_text(self, *a, **kw)

    def replace(src, dst, *a, **kw):
        if Path(dst) in (protected, view):
            step("replace")
        return real_replace(src, dst, *a, **kw)

    def chmod(path, mode, *a, **kw):
        if Path(path) in (protected, view):
            step("chmod")
        return real_chmod(path, mode, *a, **kw)

    monkeypatch.setattr(Path, "write_text", write_text)
    monkeypatch.setattr(privsep.os, "replace", replace)
    monkeypatch.setattr(privsep.os, "chmod", chmod)
    return steps


@pytest.mark.parametrize("exc,sticky", [
    (_Stopped, False), (lambda: PermissionError(13, "no"), False),
    (lambda: PermissionError(13, "no"), True)],
    ids=["stopped", "permission-error", "permission-errors-from-there-on"])
def test_a_write_cut_at_any_step_never_persists_satisfaction_without_its_moment(
        tmp_path, monkeypatch, exc, sticky):
    """The rule over every step of the write, not only the probes: the
    write validating the fix at +40s is cut (the engine stops, one
    transient PermissionError, or PermissionErrors on every step from there
    on, so the repair-and-retry fails too) at each of its file steps in
    turn. Whatever
    is on disk afterwards is either the record before the write (fix
    pending, no stamp) or the fix validated WITH +40s -- never the one
    without the other."""
    stamp = _at(40)[:-1] + ".000000Z"
    k, total = 1, None
    while total is None or k <= total:
        sup = _waiting(tmp_path / f"cut-{k}", bound=300, now=30)
        steps = _record_write_steps(sup, monkeypatch, stop_at=k, exc=exc,
                                    sticky=sticky)
        try:
            _validate_fix(sup, 40)
            if len(steps) < k:
                total = len(steps)
        except BaseException as err:  # _Stopped, PermissionError, RecordWriteFault
            if isinstance(err, (KeyboardInterrupt, SystemExit)):
                raise
        monkeypatch.undo()
        status = _on_disk(sup, FIX)["status"]
        rec = _on_disk(sup)
        if status == "validated":
            assert rec.get("deferredBehindSatisfiedAt") == stamp, (k, steps)
        else:
            assert status == "pending", (k, steps)
            assert "deferredBehindSatisfiedAt" not in rec, (k, steps)
        k += 1
    assert total is not None and total >= 4


def test_an_unreadable_petition_state_still_stamps_a_committed_status(
        tmp_path, monkeypatch):
    """Beyond the probe: the petition state cannot be read while the fix's
    validation is written at +41.5s. The validated status is still
    committed with its moment (no petitioned id is in play), so the record
    never shows the fix done without +41.5s."""
    sup = _waiting(tmp_path, bound=300, now=30)

    def broken(doc=None):
        raise OSError("petitions unreadable")

    monkeypatch.setattr(sup, "_settled_petitioned_ids", broken)
    _validate_fix(sup, 41.5)
    monkeypatch.undo()
    assert _on_disk(sup, FIX)["status"] == "validated"
    assert _on_disk(sup)["deferredBehindSatisfiedAt"] == _at(41.5)[:-1] + (
        ".500000Z")
    sup._clock.now = NOW + 61
    _consume(sup, _BOUNDARY)
    _one_release(sup, "tasks")


# -- E.2 / Decision 11: polls keep their cadence while a hat is running --------------


def _let_callbacks_run(turns: int = 8):
    """Yield to the event loop `turns` times: what a running hat's own
    awaits give the other tasks of the loop."""
    async def go():
        loop = asyncio.get_running_loop()
        for _ in range(turns):
            nxt = loop.create_future()
            loop.call_soon(nxt.set_result, None)
            await nxt
    return go()


def _active_worker(sup: LoopSupervisor, clock: Clock, polls: Polls,
                   offsets, seen: list, *, task: str = FIX,
                   tail=None) -> None:
    """Make the worker of `task` a long one: it stays in its iteration across
    `offsets` (seconds after the start), the event loop serving callbacks
    at each, and `seen` collects `(poll calls so far, the deferred task's
    record)` at each. `tail` runs once before the worker returns."""
    real_run = sup.runner.run

    async def long_worker(prompt, transcript, **kw):
        found = re.search(r"- \*\*id\*\*: (\S+)", prompt)
        if found and found.group(1) == task:
            for offset in offsets:
                clock.now = NOW + offset
                await _let_callbacks_run()
                seen.append((len(polls.calls), _record(sup)))
            if tail:
                await tail()
        return await real_run(prompt, transcript, **kw)

    sup.runner.run = long_worker  # type: ignore[method-assign]


def _beside(tmp_path, *script, cond=None, offsets, handlers=None, **kw):
    clock = Clock()
    polls = kw.pop("polls", None) or Polls(*script)
    sup = _sup(tmp_path / "run", handlers or {
        "worker": [lambda s, p: _reply(_defer(cond or _cond("30s", "5m"))),
                   _complete_assigned, _complete_assigned],
        "review": [_verified]}, _tasks(M, FIX), polls, clock)
    seen: list = []
    _active_worker(sup, clock, polls, offsets, seen, **kw)
    return sup, polls, seen, _go(sup)


def test_due_polls_run_while_a_different_worker_is_still_active(tmp_path):
    """Poll every 30s, bound 300s, the other worker active at +31, +61 and
    +301s. Each slot that came due was polled while that worker ran, the
    deadline released the task by timeout then and there (no poll at +301s,
    it is past the bound), once."""
    sup, polls, seen, state = _beside(
        tmp_path, _exit(1, "not yet"), offsets=(31, 61, 301))
    assert state == "succeeded", sup.run.read_status()
    assert [n for n, _ in seen] == [1, 2, 2]
    assert [e["pollCount"] for e in _events(sup.run.root,
                                            "task.deferral_poll")] == [1, 2]
    assert "deferredUntil" in seen[1][1] and "deferredUntil" not in seen[2][1]
    assert [(e["taskId"], e["releasedBy"]) for e in _events(
        sup.run.root, "task.deferral_released")] == [(M, "timeout")]
    assert len(_events(sup.run.root, "task.deferral_timed_out")) == 1
    assert not _events(sup.run.root, "task.deferral_condition_met")
    assert all(c["bound_s"] == 30 for c in polls.calls)


def test_a_poll_that_exits_zero_beside_an_active_worker_releases_at_once(
        tmp_path):
    """The persisted release does not wait for the other worker's
    iteration: at +31s, with that worker still running, the task is
    released by the condition and polled no more."""
    sup, polls, seen, state = _beside(
        tmp_path, _exit(0, "ready"), offsets=(31, 61, 301))
    assert state == "succeeded", sup.run.read_status()
    assert [n for n, _ in seen] == [1, 1, 1]
    assert all("deferredUntil" not in rec for _, rec in seen)
    assert [(e["taskId"], e["releasedBy"]) for e in _events(
        sup.run.root, "task.deferral_released")] == [(M, "condition")]
    assert not _events(sup.run.root, "task.deferral_timed_out")


def test_a_poll_is_never_run_before_its_slot_beside_a_worker(tmp_path):
    """The cadence is the configured one, not the loop's: +29s polls
    nothing, +30s polls once, +59s nothing more, +60s the second."""
    sup, polls, seen, state = _beside(
        tmp_path, _exit(1), offsets=(29, 30, 59, 60))
    assert state == "succeeded", sup.run.read_status()
    assert [n for n, _ in seen] == [0, 1, 1, 2]
    # (the polls after the worker returned are the idle wait's own)
    assert [e["at"] for e in _events(sup.run.root, "task.deferral_poll")
            ][:2] == [_at(30), _at(60)]


def test_a_poll_beside_a_worker_that_overruns_keeps_the_schedule(tmp_path):
    """A killed poll (past its bound) counts as not met beside a worker too,
    and the following slot is polled on the grid."""
    killed = PollResult(None, True, "partial")
    sup, polls, seen, state = _beside(
        tmp_path, killed, _exit(0), offsets=(31, 61))
    assert state == "succeeded", sup.run.read_status()
    assert [n for n, _ in seen] == [1, 2]
    assert [e["timedOut"] for e in _events(sup.run.root,
                                           "task.deferral_poll")] == [
        True, False]
    assert [e["releasedBy"] for e in _events(
        sup.run.root, "task.deferral_released")] == ["condition"]


def test_a_poll_running_when_the_worker_ends_is_recorded_first(tmp_path):
    """A poll started beside the worker is still running when the worker's
    output is in: it finishes and is recorded (event, release) before that
    iteration is closed out, never abandoned."""
    gate = asyncio.Event
    holder: list[asyncio.Event] = []

    class Gated(Polls):
        async def __call__(self, cmd, *, cwd, bound_s, extra_env=None):
            self.calls.append({"cmd": cmd})
            await holder[0].wait()
            return _exit(0, "late")

    async def open_gate_soon():
        asyncio.get_running_loop().call_later(0, holder[0].set)

    polls = Gated()
    clock = Clock()
    sup = _sup(tmp_path / "run", {
        "worker": [lambda s, p: _reply(_defer(_cond("30s", "5m"))),
                   _complete_assigned, _complete_assigned],
        "review": [_verified]}, _tasks(M, FIX), polls, clock)
    seen: list = []
    _active_worker(sup, clock, polls, (31,), seen, tail=open_gate_soon)

    async def run():
        holder.append(gate())
        return await asyncio.wait_for(sup._run_job_core(), scaled(30.0))

    assert asyncio.run(run()) == "succeeded", sup.run.read_status()
    assert len(polls.calls) == 1 and seen[0][0] == 1
    rows = _events(sup.run.root)
    kinds = [_event_type(r) for r in rows]
    released = kinds.index("task.deferral_condition_met")
    # the worker passes: the one that deferred the task, the long one
    worker_ends = [i for i, r in enumerate(rows)
                   if _event_type(r) == "iteration.end"
                   and r.get("phase") == "worker"]
    worker_end = worker_ends[1]
    assert kinds.index("task.deferral_poll") < released < worker_end
    assert [e["releasedBy"] for e in _events(
        sup.run.root, "task.deferral_released")] == ["condition"]


def _stuck_worker(sup, clock, polls, *, slots: bool):
    """The FIX worker claims nothing and changes nothing, three passes in a
    row; with `slots` the clock crosses a poll slot during each pass."""
    real_run = sup.runner.run
    passes: list[int] = []

    async def stuck(prompt, transcript, **kw):
        found = re.search(r"- \*\*id\*\*: (\S+)", prompt)
        if found and found.group(1) == FIX:
            passes.append(len(polls.calls))
            if slots:
                clock.now += 31
                await _let_callbacks_run()
            return _ok("no progress.\n" + json.dumps({"verdict": "no_verdict"}))
        return await real_run(prompt, transcript, **kw)

    sup.runner.run = stuck  # type: ignore[method-assign]
    return passes


def _stagnant_run(tmp_path, *, deferred: bool):
    clock = Clock()
    polls = Polls(_exit(1))
    tasks = _tasks(M, FIX)
    handlers = {"worker": [lambda s, p: _reply(_defer(_cond("30s", "2h")))],
                "review": [_verified]}
    if not deferred:
        tasks = _tasks(FIX)
        tasks[0]["status"] = "pending"
    sup = _sup(tmp_path / "run", handlers, tasks, polls, clock,
               max_approaches=1, dead_end="pause")
    passes = _stuck_worker(sup, clock, polls, slots=deferred)
    asyncio.run(asyncio.wait_for(sup._run_job_core(), scaled(30.0)))
    return sup, polls, passes


def test_polls_beside_a_stuck_worker_are_not_progress_for_the_stagnation_count(
        tmp_path):
    """The poll's own bookkeeping, written while the worker runs, must not
    read as that worker's progress: a worker that changes nothing is
    stagnant after the same number of passes with polls running beside it as
    without any."""
    control, _, control_passes = _stagnant_run(tmp_path / "a", deferred=False)
    sup, polls, passes = _stagnant_run(tmp_path / "b", deferred=True)
    assert len(polls.calls) >= 3
    assert len(passes) == len(control_passes) == 3
    detected = [e["kind"] for e in _events(sup.run.root,
                                           "dead_end.detected")]
    assert detected == [e["kind"] for e in _events(control.run.root,
                                                   "dead_end.detected")] == [
        "stagnation"]
    assert (sup.run.read_status().get("state")
            == control.run.read_status().get("state"))


# -- E.2 / Decision 11: one task's bounded poll never holds back another's ---------

CMD_M = "test -f build/m.marker"
CMD_O = "test -f build/o.marker"


class ByCmd:
    """A poll runner that routes each call by its command to an async
    handler `(nth call of that command) -> PollResult`, and keeps the
    order of calls and the bounds it was handed."""

    def __init__(self, routes: dict):
        self.routes = routes
        self.calls: list[dict] = []

    async def __call__(self, cmd, *, cwd, bound_s, extra_env=None):
        self.calls.append({"cmd": cmd, "bound_s": bound_s, "cwd": cwd})
        nth = sum(1 for c in self.calls if c["cmd"] == cmd)
        return await self.routes[cmd](nth)

    def count(self, cmd: str) -> int:
        return sum(1 for c in self.calls if c["cmd"] == cmd)


def _returns(*codes: int):
    async def handler(nth):
        return _exit(codes[min(nth, len(codes)) - 1])
    return handler


def _held_first(gate: list, then: int = 0, first: int = 1):
    """The first poll waits until `gate[0]` is set (it runs as long as the
    test keeps it held, inside its bound); later polls return `then`."""
    async def handler(nth):
        if nth == 1:
            await gate[0].wait()
            return _exit(first, "slow check")
        return _exit(then)
    return handler


def _two_deferred(tmp_path, polls: ByCmd, clock: Clock, *, cond_m, cond_o,
                  with_worker: bool = True) -> LoopSupervisor:
    """M and OTHER are deferred on their own `until.cmd` at NOW; with
    `with_worker`, FIX's worker is then selected (and made long by the
    caller)."""
    ids = (M, OTHER, FIX) if with_worker else (M, OTHER)
    return _sup(tmp_path / "run", {
        "worker": [lambda s, p: _reply(_defer(cond_m)),
                   lambda s, p: _reply(_defer(cond_o)),
                   _complete_assigned, _complete_assigned,
                   _complete_assigned, _complete_assigned],
        "review": [_verified]}, _tasks(*ids), polls, clock)


def _long_fix_worker(sup, clock, offsets, seen, *, tail=None) -> None:
    """FIX's worker stays in its iteration across `offsets`, collecting
    `(offset, M's record, OTHER's record, poll calls so far)` at each."""
    real_run = sup.runner.run

    async def long_worker(prompt, transcript, **kw):
        found = re.search(r"- \*\*id\*\*: (\S+)", prompt)
        if found and found.group(1) == FIX:
            for offset in offsets:
                clock.now = NOW + offset
                await _let_callbacks_run(16)
                seen[offset] = (_record(sup, M), _record(sup, OTHER),
                                [c["cmd"] for c in sup._poll_runner.calls])
            if tail:
                await tail()
        return await real_run(prompt, transcript, **kw)

    sup.runner.run = long_worker  # type: ignore[method-assign]


def _open(gate: list):
    async def tail():
        gate[0].set()
        await _let_callbacks_run(16)
    return tail


def _run_gated(sup: LoopSupervisor, gate: list) -> str:
    async def run():
        gate.append(asyncio.Event())
        return await asyncio.wait_for(sup._run_job_core(), scaled(30.0))
    return asyncio.run(run())


def _polls_of(sup, task_id):
    return [(e["pollCount"], e["at"]) for e in _events(
        sup.run.root, "task.deferral_poll") if e["taskId"] == task_id]


def _released(sup):
    return [(e["taskId"], e["releasedBy"]) for e in _events(
        sup.run.root, "task.deferral_released")]


def test_a_held_poll_does_not_suppress_another_tasks_slot_beside_a_worker(
        tmp_path):
    """The finding's own case: worker FIX active; M's poll runs from +60s to
    +110s (inside its 60s bound). OTHER's +75s slot is polled at +75s while
    M's poll still runs, its exit 0 releases OTHER then and there
    (`releasedBy: "condition"`), and M's poll is recorded on its own return."""
    gate: list = []
    clock = Clock()
    polls = ByCmd({CMD_M: _held_first(gate), CMD_O: _returns(0)})
    sup = _two_deferred(tmp_path, polls, clock,
                        cond_m=_cond("60s", "5m", cmd=CMD_M),
                        cond_o=_cond("75s", "5m", cmd=CMD_O))
    seen: dict = {}
    _long_fix_worker(sup, clock, (60, 75, 101, 110), seen, tail=_open(gate))
    assert _run_gated(sup, gate) == "succeeded", sup.run.read_status()

    m60, o60, calls60 = seen[60]
    assert calls60 == [CMD_M] and m60["deferredCondition"]["pollCount"] == 0
    m75, o75, calls75 = seen[75]
    assert calls75 == [CMD_M, CMD_O]
    assert "deferredUntil" not in o75 and "deferredCondition" not in o75
    assert m75["deferredCondition"]["pollCount"] == 0  # M's poll still runs
    assert seen[101][0]["deferredCondition"]["pollCount"] == 0
    assert _polls_of(sup, OTHER)[0] == (1, _at(75))
    assert _polls_of(sup, M)[0] == (1, _at(60))
    rows = _events(sup.run.root)
    order = [(_event_type(r), r.get("taskId")) for r in rows]
    assert order.index(("task.deferral_released", OTHER)) < order.index(
        ("task.deferral_poll", M))
    assert _released(sup)[0] == (OTHER, "condition")
    # the existing bound, per task: min(pollEvery, 60s)
    assert {(c["cmd"], c["bound_s"]) for c in polls.calls} == {
        (CMD_M, 60.0), (CMD_O, 60.0)}


def test_another_tasks_deadline_is_honoured_while_a_poll_is_held(tmp_path):
    """The finding's deadline: OTHER polls every 30s (never met) with a 90s
    bound; M's poll runs from +60s to +110s. OTHER's +30s and +60s slots are
    polled on the grid, and at +90s -- with M's poll still running -- OTHER
    is released as a timeout, once, not after M's poll returns."""
    gate: list = []
    clock = Clock()
    polls = ByCmd({CMD_M: _held_first(gate), CMD_O: _returns(1)})
    sup = _two_deferred(tmp_path, polls, clock,
                        cond_m=_cond("60s", "5m", cmd=CMD_M),
                        cond_o=_cond("30s", "90s", cmd=CMD_O))
    seen: dict = {}
    _long_fix_worker(sup, clock, (30, 60, 89, 90, 100, 110), seen,
                     tail=_open(gate))
    assert _run_gated(sup, gate) == "succeeded", sup.run.read_status()

    assert seen[30][2] == [CMD_O]
    assert sorted(seen[60][2]) == sorted([CMD_O, CMD_M, CMD_O])
    assert "deferredUntil" in seen[89][1]
    m90, o90, _ = seen[90]
    assert "deferredUntil" not in o90 and "deferredCondition" not in o90
    assert o90["deferralTimedOut"]["pollCount"] == 2
    assert m90["deferredCondition"]["pollCount"] == 0  # M's poll still runs
    assert _polls_of(sup, OTHER) == [(1, _at(30)), (2, _at(60))]
    timed_out = _events(sup.run.root, "task.deferral_timed_out")
    assert [(e["taskId"], e["deadlineAt"]) for e in timed_out] == [
        (OTHER, _at(90))]
    order = [(_event_type(r), r.get("taskId"))
             for r in _events(sup.run.root)]
    assert order.index(("task.deferral_timed_out", OTHER)) < order.index(
        ("task.deferral_poll", M))
    assert _released(sup).count((OTHER, "timeout")) == 1
    assert not any(t == OTHER and by == "condition"
                   for t, by in _released(sup))


def test_every_slot_of_another_task_is_polled_across_one_held_poll(tmp_path):
    """Not the finding's own example, the same rule: M's poll is held from
    +60s to +119s; OTHER, every 30s and never met, is polled at +60s and
    again at +90s -- two of its slots inside that one poll -- and its record
    keeps the grid (pollCount 3 with +30s, nextPollAt +120s) before M's
    poll is in."""
    gate: list = []
    clock = Clock()
    polls = ByCmd({CMD_M: _held_first(gate), CMD_O: _returns(1, 1, 1, 0)})
    sup = _two_deferred(tmp_path, polls, clock,
                        cond_m=_cond("60s", "5m", cmd=CMD_M),
                        cond_o=_cond("30s", "5m", cmd=CMD_O))
    seen: dict = {}
    _long_fix_worker(sup, clock, (30, 60, 90, 119), seen, tail=_open(gate))
    assert _run_gated(sup, gate) == "succeeded", sup.run.read_status()

    m119, o119, calls = seen[119]
    assert calls.count(CMD_O) == 3 and calls.count(CMD_M) == 1
    cond = o119["deferredCondition"]
    assert cond["pollCount"] == 3 and cond["nextPollAt"] == _at(120)
    assert m119["deferredCondition"]["pollCount"] == 0
    assert _polls_of(sup, OTHER)[:3] == [(1, _at(30)), (2, _at(60)),
                                         (3, _at(90))]
    assert _polls_of(sup, M)[0] == (1, _at(60))


def test_a_held_poll_in_the_idle_wait_does_not_suppress_another_tasks_slot(
        tmp_path):
    """Not the finding's own example, the same rule with no hat running:
    every task is deferred, so the loop waits for the first poll slot (M at
    +60s) and polls it. While that poll runs to +110s, OTHER's +75s slot is
    polled and its exit 0 releases OTHER before M's poll returns."""
    clock = Clock()
    during: dict = {}

    async def slow_m(nth):
        if nth == 1:
            clock.now = NOW + 75
            await _let_callbacks_run(16)
            during["other"] = _record(sup, OTHER)
            during["calls"] = [c["cmd"] for c in polls.calls]
            clock.now = NOW + 110
            return _exit(1, "slow check")
        return _exit(0)

    polls = ByCmd({CMD_M: slow_m, CMD_O: _returns(0)})
    sup = _two_deferred(tmp_path, polls, clock,
                        cond_m=_cond("60s", "5m", cmd=CMD_M),
                        cond_o=_cond("75s", "5m", cmd=CMD_O),
                        with_worker=False)
    assert _go(sup) == "succeeded", sup.run.read_status()

    assert during["calls"] == [CMD_M, CMD_O]
    assert "deferredUntil" not in during["other"]
    assert _polls_of(sup, OTHER)[0] == (1, _at(75))
    assert _polls_of(sup, M)[0] == (1, _at(60))
    assert _released(sup)[0] == (OTHER, "condition")
    assert (M, "condition") in _released(sup)


# -- E.2 / Decision 11 (retry 2): a held poll never suppresses a repeat slot or
# a deadline -- in the idle wait, nor while an ending iteration drains it ------


def _stepping(clock: Clock, steps, during: dict, sup_box: list, *,
              then: int = 1, before=None):
    """A first poll that runs while the clock steps through `steps` (seconds
    after NOW), the event loop serving the other tasks at each step and
    `during[step]` collecting `(M's record, OTHER's record, poll cmds so
    far)`; it returns at the last step with exit 1. Later polls return
    `then`. `before` is awaited first (e.g. until the worker has ended)."""
    async def handler(nth):
        if nth > 1:
            return _exit(then)
        if before is not None:
            await before()
        sup = sup_box[0]
        for step in steps:
            clock.now = NOW + step
            await _let_callbacks_run(24)
            during[step] = (_record(sup, M), _record(sup, OTHER),
                            [c["cmd"] for c in sup._poll_runner.calls])
        return _exit(1, "slow check")
    return handler


def _order(sup) -> list[tuple[str, str]]:
    return [(_event_type(r), r.get("taskId")) for r in _events(sup.run.root)]


def test_the_idle_wait_polls_every_repeat_slot_across_a_held_poll(tmp_path):
    """The finding's idle case: no hat runs. M's poll runs from +64s to
    +116s. OTHER (every 32s, never met, bound +103s) is polled at +32s, +64s
    AND its +96s slot -- the one a once-per-call pass skipped -- and its
    +103s timeout records pollCount 3, all before M's poll returns."""
    clock = Clock()
    during: dict = {}
    box: list = []
    polls = ByCmd({CMD_M: _stepping(clock, (64, 96, 103, 116), during, box,
                                    then=0),
                   CMD_O: _returns(1)})
    sup = _two_deferred(tmp_path, polls, clock,
                        cond_m=_cond("64s", "5m", cmd=CMD_M),
                        cond_o=_cond("32s", "103s", cmd=CMD_O),
                        with_worker=False)
    box.append(sup)
    assert _go(sup) == "succeeded", sup.run.read_status()

    assert _polls_of(sup, OTHER) == [(1, _at(32)), (2, _at(64)), (3, _at(96))]
    m96, o96, calls96 = during[96]
    assert calls96.count(CMD_O) == 3 and calls96.count(CMD_M) == 1
    assert o96["deferredCondition"]["pollCount"] == 3
    assert m96["deferredCondition"]["pollCount"] == 0  # M's poll still runs
    _, o103, _ = during[103]
    assert "deferredUntil" not in o103
    assert o103["deferralTimedOut"]["pollCount"] == 3
    timed_out = _events(sup.run.root, "task.deferral_timed_out")
    assert [(e["taskId"], e["deadlineAt"], e["pollCount"])
            for e in timed_out] == [(OTHER, _at(103), 3)]
    order = _order(sup)
    assert order.index(("task.deferral_timed_out", OTHER)) < order.index(
        ("task.deferral_poll", M))
    assert _polls_of(sup, M)[0] == (1, _at(64))
    assert (M, "condition") in _released(sup)


def test_the_idle_wait_releases_on_a_repeat_slot_met_during_a_held_poll(
        tmp_path):
    """Not the finding's own example, the same rule: M's poll is held from
    +60s to +119s with no hat running; OTHER (every 30s) fails at +30s and
    +60s, and its +90s slot -- a second poll inside the same call -- exits 0
    and releases it by `condition` then, before M's poll is in."""
    clock = Clock()
    during: dict = {}
    box: list = []
    polls = ByCmd({CMD_M: _stepping(clock, (60, 90, 119), during, box,
                                    then=0),
                   CMD_O: _returns(1, 1, 0)})
    sup = _two_deferred(tmp_path, polls, clock,
                        cond_m=_cond("60s", "5m", cmd=CMD_M),
                        cond_o=_cond("30s", "5m", cmd=CMD_O),
                        with_worker=False)
    box.append(sup)
    assert _go(sup) == "succeeded", sup.run.read_status()

    assert _polls_of(sup, OTHER) == [(1, _at(30)), (2, _at(60)), (3, _at(90))]
    _, o90, _ = during[90]
    assert "deferredUntil" not in o90 and "deferredCondition" not in o90
    assert during[90][0]["deferredCondition"]["pollCount"] == 0
    assert _released(sup)[0] == (OTHER, "condition")
    order = _order(sup)
    assert order.index(("task.deferral_released", OTHER)) < order.index(
        ("task.deferral_poll", M))


def _worker_then_drain(sup: LoopSupervisor, clock: Clock, offsets,
                       ended: list) -> None:
    """FIX's worker stays in its iteration across `offsets`, then returns
    (setting `ended`) while whatever poll it started keeps running."""
    real_run = sup.runner.run

    async def long_worker(prompt, transcript, **kw):
        found = re.search(r"- \*\*id\*\*: (\S+)", prompt)
        result_is_fix = bool(found and found.group(1) == FIX)
        if result_is_fix:
            for offset in offsets:
                clock.now = NOW + offset
                await _let_callbacks_run(16)
        result = await real_run(prompt, transcript, **kw)
        if result_is_fix:
            ended.append(1)
        return result

    sup.runner.run = long_worker  # type: ignore[method-assign]


def _until(flag: list):
    async def wait():
        while not flag:
            await _let_callbacks_run(1)
    return wait


def test_a_deadline_passing_while_an_ending_iteration_drains_releases_then(
        tmp_path):
    """The finding's drain case: FIX's worker starts M's poll at +60s and
    ends at +65s while it runs; the iteration waits for that poll (to +93s).
    OTHER (every 30s, never met, bound +73s) is released as a timeout at
    +73s -- during the drain -- not when M's poll returns."""
    clock = Clock()
    during: dict = {}
    box: list = []
    ended: list = []
    polls = ByCmd({CMD_M: _stepping(clock, (73, 93), during, box, then=0,
                                    before=_until(ended)),
                   CMD_O: _returns(1)})
    sup = _two_deferred(tmp_path, polls, clock,
                        cond_m=_cond("60s", "5m", cmd=CMD_M),
                        cond_o=_cond("30s", "73s", cmd=CMD_O))
    box.append(sup)
    _worker_then_drain(sup, clock, (30, 60, 65), ended)
    assert _go(sup) == "succeeded", sup.run.read_status()

    m73, o73, _ = during[73]
    assert "deferredUntil" not in o73 and "deferredCondition" not in o73
    assert o73["deferralTimedOut"]["pollCount"] == 2
    assert m73["deferredCondition"]["pollCount"] == 0  # still draining
    assert _polls_of(sup, OTHER) == [(1, _at(30)), (2, _at(60))]
    timed_out = _events(sup.run.root, "task.deferral_timed_out")
    assert [(e["taskId"], e["deadlineAt"]) for e in timed_out] == [
        (OTHER, _at(73))]
    order = _order(sup)
    assert order.index(("task.deferral_timed_out", OTHER)) < order.index(
        ("task.deferral_poll", M))
    assert _released(sup).count((OTHER, "timeout")) == 1


def test_a_slot_coming_due_while_an_ending_iteration_drains_is_polled(
        tmp_path):
    """Not the finding's own example, the same rule: the worker ends at +65s
    while M's poll (from +60s) runs to +110s. OTHER's +90s slot falls inside
    that drain: it is polled then, its exit 0 releases OTHER by `condition`
    before M's poll is recorded, and M's poll is still recorded first thing
    after (the drain waits for it)."""
    clock = Clock()
    during: dict = {}
    box: list = []
    ended: list = []
    polls = ByCmd({CMD_M: _stepping(clock, (90, 110), during, box, then=0,
                                    before=_until(ended)),
                   CMD_O: _returns(1, 1, 0)})
    sup = _two_deferred(tmp_path, polls, clock,
                        cond_m=_cond("60s", "5m", cmd=CMD_M),
                        cond_o=_cond("30s", "5m", cmd=CMD_O))
    box.append(sup)
    _worker_then_drain(sup, clock, (30, 60, 65), ended)
    assert _go(sup) == "succeeded", sup.run.read_status()

    _, o90, calls90 = during[90]
    assert calls90.count(CMD_O) == 3 and calls90.count(CMD_M) == 1
    assert "deferredUntil" not in o90 and "deferredCondition" not in o90
    assert during[90][0]["deferredCondition"]["pollCount"] == 0
    assert _polls_of(sup, OTHER) == [(1, _at(30)), (2, _at(60)), (3, _at(90))]
    assert _polls_of(sup, M)[0] == (1, _at(60))
    order = _order(sup)
    assert order.index(("task.deferral_released", OTHER)) < order.index(
        ("task.deferral_poll", M))
    # the existing bound per task, and never two polls of one task at once
    assert {(c["cmd"], c["bound_s"]) for c in polls.calls} == {
        (CMD_M, 60.0), (CMD_O, 30.0)}


def _deferred_row(tid: str, cmd: str, *, started: float, every: float,
                  bound: float) -> dict:
    return {"id": tid, "title": f"task {tid}", "status": "pending",
            "successCriteria": f"{tid} works", "deferredUntil": _at(bound),
            "deferredReason": REASON,
            "deferredCondition": {
                "cmd": cmd, "pollEvery": every, "max": bound - started,
                "pollStartedAt": _at(started), "deadlineAt": _at(bound),
                "pollCount": 0}}


def test_no_call_is_held_by_a_poll_it_did_not_start(tmp_path):
    """The loop owns each poll, not the call that started it: a selection
    boundary's call waits for M's poll (+60s to +100s) and polls OTHER's
    +90s slot beside it, but returns once M's is in while OTHER's is still
    running -- so overlapping polls never hold the loop off selection.
    OTHER's poll then records itself on its return, and a call made while
    it runs does not start a second poll of OTHER."""
    clock = Clock(NOW + 60)
    gate: list = []
    box: list = []
    during: dict = {}

    async def other(nth):
        await gate[0].wait()
        return _exit(1, "still red")

    polls = ByCmd({CMD_M: _stepping(clock, (90, 100), during, box),
                   CMD_O: other})
    sup = _sup(tmp_path / "run", {"worker": [], "review": [_verified]},
               [_deferred_row(M, CMD_M, started=0, every=60, bound=300),
                _deferred_row(OTHER, CMD_O, started=30, every=60, bound=300)],
               polls, clock)
    box.append(sup)

    async def scenario():
        gate.append(asyncio.Event())
        assert await sup._poll_deferral_conditions() == []
        after_call = (_record(sup, M), _record(sup, OTHER),
                      sorted(sup._poll_futures))
        clock.now = NOW + 105
        assert await sup._poll_deferral_conditions() == []
        again = polls.count(CMD_O)
        gate[0].set()
        await _let_callbacks_run(16)
        return after_call, again

    (m_rec, o_rec, running), again = asyncio.run(scenario())
    assert during[90][2] == [CMD_M, CMD_O]
    assert m_rec["deferredCondition"]["pollCount"] == 1
    assert m_rec["deferredCondition"]["nextPollAt"] == _at(120)
    assert o_rec["deferredCondition"]["pollCount"] == 0
    assert running == [OTHER]
    assert again == 1
    cond = _record(sup, OTHER)["deferredCondition"]
    assert cond["pollCount"] == 1 and cond["lastPollAt"] == _at(90)
    assert cond["nextPollAt"] == _at(150)
    assert sup._poll_futures == {}


# -- E.2 / Decision 11: the next slot is strictly after the poll, on the exact grid ---


def _at_us(offset_us: int) -> str:
    """`NOW + offset_us` microseconds as the engine persists a moment with a
    fraction (ISO-8601 UTC to the microsecond), computed in integers."""
    whole, frac = divmod(int(NOW) * 1_000_000 + offset_us, 1_000_000)
    stamp = utc_from_epoch(whole)
    return stamp if frac == 0 else f"{stamp[:-1]}.{frac:06d}Z"


def _m_polls(sup: LoopSupervisor) -> list[str]:
    return [e["at"] for e in _events(sup.run.root, "task.deferral_poll")
            if e["taskId"] == M]


def test_a_30100_ms_cadence_polls_each_slot_once_beside_a_worker(tmp_path):
    """The finding's probe (cure-01-03 at ad152150c): poll every 30100 ms,
    the first poll fails, the second succeeds. With the other worker active
    at +30.1, +30.1, +45, +60.1, +60.2 and +60.2s, exactly one poll runs at
    +30100 ms and one at +60200 ms; after the first, `nextPollAt` is the
    +60200 ms slot (never `lastPollAt` again) and nothing is released
    before the second slot, which releases the task by its condition once."""
    sup, polls, seen, state = _beside(
        tmp_path, _exit(1, "not yet"), _exit(0, "ready"),
        cond=_cond("30.1s", "5m"), offsets=(30.1, 30.1, 45, 60.1, 60.2, 60.2))
    assert state == "succeeded", sup.run.read_status()
    assert [n for n, _ in seen] == [1, 1, 1, 1, 2, 2]
    for _, rec in seen[:4]:
        cond = rec["deferredCondition"]
        assert "deferredUntil" in rec
        assert cond["pollCount"] == 1
        assert cond["lastPollAt"] == _at_us(30_100_000)
        assert cond["nextPollAt"] == _at_us(60_200_000)
    assert all("deferredUntil" not in rec for _, rec in seen[4:])
    assert _m_polls(sup) == [_at_us(30_100_000), _at_us(60_200_000)]
    assert [(e["taskId"], e["releasedBy"]) for e in _events(
        sup.run.root, "task.deferral_released")] == [(M, "condition")]
    assert len(_events(sup.run.root, "task.deferral_condition_met")) == 1
    assert not _events(sup.run.root, "task.deferral_timed_out")


def test_a_late_poll_on_a_fractional_grid_waits_for_the_next_grid_slot(
        tmp_path):
    """Beyond the probe: the deferral starts at +0.4s (slots +30.5, +60.6,
    +90.7s). The poll on slot +30.5s persists +60.6s, and +30.5s again
    polls nothing. A poll that runs late at +75s persists +90.7s -- the
    first grid slot strictly after it, not +75s and not +105.1s -- +90.6s
    polls nothing more, and +90.7s polls the third time, which releases."""
    clock = Clock(NOW + 0.4)
    polls = Polls(_exit(1), _exit(1), _exit(0))
    sup = _sup(tmp_path / "run", {
        "worker": [lambda s, p: _reply(_defer(_cond("30.1s", "5m"))),
                   _complete_assigned, _complete_assigned],
        "review": [_verified]}, _tasks(M, FIX), polls, clock)
    seen: list = []
    _active_worker(sup, clock, polls, (30.5, 30.5, 75, 90.6, 90.7), seen)
    state = _go(sup)
    assert state == "succeeded", sup.run.read_status()
    assert seen[0][1]["deferredCondition"]["pollStartedAt"] == _at_us(400_000)
    assert [n for n, _ in seen] == [1, 1, 2, 2, 3]
    for _, rec in seen[:2]:
        assert rec["deferredCondition"]["lastPollAt"] == _at_us(30_500_000)
        assert rec["deferredCondition"]["nextPollAt"] == _at_us(60_600_000)
    for _, rec in seen[2:4]:
        assert rec["deferredCondition"]["lastPollAt"] == _at_us(75_000_000)
        assert rec["deferredCondition"]["nextPollAt"] == _at_us(90_700_000)
    assert _m_polls(sup) == [_at_us(30_500_000), _at_us(75_000_000),
                             _at_us(90_700_000)]
    assert [e["releasedBy"] for e in _events(
        sup.run.root, "task.deferral_released")] == ["condition"]


@pytest.mark.parametrize("every", [30.1, 30.7, 33.333333, 45.3, 59.9, 30.0])
@pytest.mark.parametrize("start_us", [0, 400_000, 123_457])
def test_the_slot_after_a_poll_is_the_next_grid_slot_at_every_index(
        tmp_path, every, start_us):
    """The rule itself, at every slot index up to 600 for several fractional
    cadences and grid origins: a poll recorded ON slot k (the fake clock's
    float `start + k * every`) persists slot k + 1; a poll one microsecond
    before slot k persists slot k; one microsecond after it, slot k + 1. The
    persisted slot is always strictly after the recorded poll time at the
    microsecond precision the due check compares at."""
    sup = _sup(tmp_path / "run", {"worker": [], "review": [_verified]},
               _tasks(M), Polls(_exit(1)), Clock())
    every_us = round(every * 1_000_000)
    cond = {"pollStartedAt": _at_us(start_us), "pollEvery": every}
    parse = sup._parse_iso_epoch
    origin = NOW + start_us / 1_000_000
    first = sup._condition_next_poll_epoch(cond)
    assert sup._bound_iso(first) == _at_us(start_us + every_us)
    for k in range(1, 601):
        slot_k = start_us + k * every_us
        on = sup._condition_slot_after(cond, origin + k * every, parse)
        assert sup._bound_iso(on) == _at_us(slot_k + every_us), k
        assert not sup._at_or_before(on, origin + k * every), k
        before = sup._condition_slot_after(
            cond, NOW + (slot_k - 1) / 1_000_000, parse)
        assert sup._bound_iso(before) == _at_us(slot_k), k
        after = sup._condition_slot_after(
            cond, NOW + (slot_k + 1) / 1_000_000, parse)
        assert sup._bound_iso(after) == _at_us(slot_k + every_us), k


def _exact_slot_us(start_us: int, every: float, k: int) -> int:
    """Slot `k` of the ORIGINAL grid in whole microseconds: the cadence as
    written times `k` plus the start, in exact decimal arithmetic, the
    absolute sum rounded once (NOW is a whole second, so rounding the sum
    relative to NOW rounds the absolute moment the same way)."""
    moment = start_us + Decimal(repr(every)) * k * 1_000_000
    return int(moment.quantize(Decimal(1), ROUND_HALF_EVEN))


@pytest.mark.parametrize("every", [31.2345674, 31.2345676, 30.0000004,
                                   47.1234567891, 30.0000005, 59.9999996])
@pytest.mark.parametrize("start_us", [0, 400_000, 123_457])
def test_a_sub_microsecond_cadence_stays_on_the_original_grid(
        tmp_path, every, start_us):
    """The same rule for an accepted cadence finer than a microsecond: the
    slots are `start + k * pollEvery` rounded once at the due check's
    microsecond precision, never `k` times a cadence rounded first (that
    drifts by up to k/2 microseconds: 31.2345674s put slot 2 at +62.469134s
    instead of +62.469135s). A poll recorded on slot k, one microsecond
    before it, or one after it persists the first original-grid slot
    strictly after the recorded poll time, at every index up to 600."""
    sup = _sup(tmp_path / "run", {"worker": [], "review": [_verified]},
               _tasks(M), Polls(_exit(1)), Clock())
    cond = {"pollStartedAt": _at_us(start_us), "pollEvery": every}
    parse = sup._parse_iso_epoch
    first = sup._condition_next_poll_epoch(cond)
    assert sup._bound_iso(first) == _at_us(_exact_slot_us(start_us, every, 1))
    for k in range(1, 601):
        slot_k = _exact_slot_us(start_us, every, k)
        slot_next = _exact_slot_us(start_us, every, k + 1)
        on = sup._condition_slot_after(cond, NOW + slot_k / 1e6, parse)
        assert sup._bound_iso(on) == _at_us(slot_next), k
        before = sup._condition_slot_after(
            cond, NOW + (slot_k - 1) / 1e6, parse)
        assert sup._bound_iso(before) == _at_us(slot_k), k
        after = sup._condition_slot_after(
            cond, NOW + (slot_k + 1) / 1e6, parse)
        assert sup._bound_iso(after) == _at_us(slot_next), k


def test_a_deadline_on_the_second_exact_slot_of_a_sub_us_cadence_times_out(
        tmp_path):
    """The verifier's probe (cure-01-01-4, attempt 1): poll every
    31.2345674s with the deadline at +62.469135s, the original grid's second
    slot at microsecond precision. The first poll (+31.234567s) fails and
    persists +62.469135s; +62.469134s polls nothing; at +62.469135s the
    deadline and the slot coincide and the deadline wins (tie order), so the
    task is released once by `timeout` without a second poll."""
    sup, polls, seen, state = _beside(
        tmp_path, _exit(1, "not yet"), _exit(0, "ready"),
        cond=_cond(31.2345674, "62.469135s"),
        offsets=(31.234567, 62.469134, 62.469135))
    assert state == "succeeded", sup.run.read_status()
    assert [n for n, _ in seen] == [1, 1, 1]
    for _, rec in seen[:2]:
        cond = rec["deferredCondition"]
        assert cond["deadlineAt"] == _at_us(62_469_135)
        assert cond["lastPollAt"] == _at_us(31_234_567)
        assert cond["nextPollAt"] == _at_us(62_469_135)
    assert "deferredUntil" not in seen[2][1]
    assert _m_polls(sup) == [_at_us(31_234_567)]
    assert [(e["taskId"], e["releasedBy"]) for e in _events(
        sup.run.root, "task.deferral_released")] == [(M, "timeout")]
    assert len(_events(sup.run.root, "task.deferral_timed_out")) == 1
    assert not _events(sup.run.root, "task.deferral_condition_met")


def test_a_cadence_rounding_up_polls_its_second_exact_slot_not_a_us_late(
        tmp_path):
    """The other direction of the same drift: 31.2345676s rounds up to
    31234568us, so the rounded cadence would put slot 2 at +62.469136s; the
    original grid holds it at +62.469135s. The first poll (+31.234568s)
    fails, persists +62.469135s, +62.469134s polls nothing, and the poll at
    +62.469135s succeeds and releases the task by its condition, once."""
    sup, polls, seen, state = _beside(
        tmp_path, _exit(1, "not yet"), _exit(0, "ready"),
        cond=_cond(31.2345676, "5m"),
        offsets=(31.234568, 62.469134, 62.469135))
    assert state == "succeeded", sup.run.read_status()
    assert [n for n, _ in seen] == [1, 1, 2]
    for _, rec in seen[:2]:
        assert rec["deferredCondition"]["lastPollAt"] == _at_us(31_234_568)
        assert rec["deferredCondition"]["nextPollAt"] == _at_us(62_469_135)
    assert _m_polls(sup) == [_at_us(31_234_568), _at_us(62_469_135)]
    assert [(e["taskId"], e["releasedBy"]) for e in _events(
        sup.run.root, "task.deferral_released")] == [(M, "condition")]
    assert len(_events(sup.run.root, "task.deferral_condition_met")) == 1
    assert not _events(sup.run.root, "task.deferral_timed_out")


def test_a_half_microsecond_tie_on_an_odd_origin_rounds_the_absolute_slot(
        tmp_path):
    """The verifier's probe (cure-01-01-4, attempt 2): the deferral starts
    at +0.700001s and polls every 34.5067895s, so slot 3 is exactly
    +104.2203695s -- a half-microsecond tie. The due check rounds that
    absolute moment half-to-even to +104.220370s; rounding the offset
    first (103520368.5us -> 103520368us) and then adding the odd origin
    lands on +104.220369s, a microsecond early. With `max` putting the
    deadline on that same exact slot, the second failed poll persists
    +104.220370s, +104.220369s polls nothing, and at +104.220370s the
    deadline wins the tie: one release, by `timeout`, after two polls."""
    clock = Clock(NOW + 0.700001)
    polls = Polls(_exit(1), _exit(1), _exit(0))
    sup = _sup(tmp_path / "run", {
        "worker": [lambda s, p: _reply(_defer(
            _cond(34.5067895, "103.5203685s"))),
                   _complete_assigned, _complete_assigned],
        "review": [_verified]}, _tasks(M, FIX), polls, clock)
    seen: list = []
    _active_worker(sup, clock, polls,
                   (35.20679, 69.71358, 104.220369, 104.22037), seen)
    state = _go(sup)
    assert state == "succeeded", sup.run.read_status()
    first = seen[0][1]["deferredCondition"]
    assert first["pollStartedAt"] == _at_us(700_001)
    assert first["deadlineAt"] == _at_us(104_220_370)
    assert [n for n, _ in seen] == [1, 2, 2, 2]
    for _, rec in seen[1:3]:
        assert rec["deferredCondition"]["lastPollAt"] == _at_us(69_713_580)
        assert rec["deferredCondition"]["nextPollAt"] == _at_us(104_220_370)
    assert "deferredUntil" not in seen[3][1]
    assert _m_polls(sup) == [_at_us(35_206_790), _at_us(69_713_580)]
    assert [(e["taskId"], e["releasedBy"]) for e in _events(
        sup.run.root, "task.deferral_released")] == [(M, "timeout")]
    assert len(_events(sup.run.root, "task.deferral_timed_out")) == 1
    assert not _events(sup.run.root, "task.deferral_condition_met")


@pytest.mark.parametrize("every", [34.5067895, 45.0000025, 30.0000015,
                                   30.0000005])
@pytest.mark.parametrize("start_us", [1, 700_001, 999_999, 2])
def test_half_microsecond_ties_round_the_absolute_slot_at_every_index(
        tmp_path, every, start_us):
    """The same rule at every half-microsecond tie up to slot 600: with an
    odd (or even) origin and a cadence whose odd multiples end in .5us,
    each slot is the ABSOLUTE `start + k * pollEvery` rounded half-to-even
    once -- the moment the due check compares -- never the offset rounded
    and then shifted by the origin. A poll on slot k, a microsecond before
    or after it persists the first such slot strictly after it, and a `max`
    of exactly k cadences puts the deadline on that same slot."""
    sup = _sup(tmp_path / "run", {"worker": [], "review": [_verified]},
               _tasks(M), Polls(_exit(1)), Clock())
    cond = {"pollStartedAt": _at_us(start_us), "pollEvery": every}
    parse = sup._parse_iso_epoch
    ties = 0
    for k in range(1, 601):
        exact = start_us + Decimal(repr(every)) * k * 1_000_000
        slot_k = int(exact.quantize(Decimal(1), ROUND_HALF_EVEN))
        ties += exact != exact.to_integral_value()
        slot_next = _exact_slot_us(start_us, every, k + 1)
        on = sup._condition_slot_after(cond, NOW + slot_k / 1e6, parse)
        assert sup._bound_iso(on) == _at_us(slot_next), k
        before = sup._condition_slot_after(
            cond, NOW + (slot_k - 1) / 1e6, parse)
        assert sup._bound_iso(before) == _at_us(slot_k), k
        after = sup._condition_slot_after(
            cond, NOW + (slot_k + 1) / 1e6, parse)
        assert sup._bound_iso(after) == _at_us(slot_next), k
    assert ties == 300
    for k in (1, 2, 3, 7, 599):
        sup._now_epoch = Clock(NOW + start_us / 1e6)  # type: ignore
        release, rec = sup._deferred_condition_record(
            {"until": _cond(every, f"{Decimal(repr(every)) * k}s")})
        assert rec["deadlineAt"] == _at_us(_exact_slot_us(start_us, every,
                                                          k)), k
        assert rec["deadlineAt"] == sup._bound_iso(release), k


def test_a_tie_rounding_down_polls_the_slot_rather_than_a_us_late(tmp_path):
    """The other direction of the half-microsecond tie: the deferral starts
    at +0.000001s and polls every 30.0000015s, so slot 1 is exactly
    +30.0000025s, which the due check rounds to +30.000002s (rounding the
    offset first gives +30.000003s, a microsecond LATE). `max` of 30.000002s
    puts the deadline at +30.000003s: the poll at +30.000002s runs on its
    slot, exits 0 and releases the task by its condition before the
    deadline, once -- it never waits into the deadline and times out."""
    clock = Clock(NOW + 0.000001)
    polls = Polls(_exit(0, "ready"))
    sup = _sup(tmp_path / "run", {
        "worker": [lambda s, p: _reply(_defer(
            _cond(30.0000015, "30.000002s"))),
                   _complete_assigned, _complete_assigned],
        "review": [_verified]}, _tasks(M, FIX), polls, clock)
    seen: list = []
    _active_worker(sup, clock, polls, (30.000001, 30.000002, 30.000003),
                   seen)
    state = _go(sup)
    assert state == "succeeded", sup.run.read_status()
    assert seen[0][1]["deferredCondition"]["deadlineAt"] == _at_us(30_000_003)
    assert sup._condition_next_poll_epoch(
        seen[0][1]["deferredCondition"]) == pytest.approx(
            NOW + 30.000002, abs=1e-7)
    assert [n for n, _ in seen] == [0, 1, 1]
    assert "deferredUntil" in seen[0][1]
    assert all("deferredUntil" not in rec for _, rec in seen[1:])
    assert _m_polls(sup) == [_at_us(30_000_002)]
    assert [(e["taskId"], e["releasedBy"]) for e in _events(
        sup.run.root, "task.deferral_released")] == [(M, "condition")]
    assert len(_events(sup.run.root, "task.deferral_condition_met")) == 1
    assert not _events(sup.run.root, "task.deferral_timed_out")


# -- E.2 / Decision 11: a unit-suffixed cadence keeps its exact grid ---------------


def _minute_form(tmp_path, polls: Polls) -> LoopSupervisor:
    """The verifier's probe (cure-01-01-4, attempt 3): the deferral starts
    at +0.250002s and polls every 0.600000075m -- exactly 36.0000045s,
    where the float product 0.600000075 * 60 is 36.000004499999996s -- with
    `max` of 1.800000225m, exactly three cadences."""
    clock = Clock(NOW + 0.250002)
    return _sup(tmp_path / "run", {
        "worker": [lambda s, p: _reply(_defer(
            _cond("0.600000075m", "1.800000225m"))),
                   _complete_assigned, _complete_assigned],
        "review": [_verified]}, _tasks(M, FIX), polls, clock)


def test_a_minute_form_cadence_persists_its_exact_third_slot_and_times_out(
        tmp_path):
    """Slot 3 of that grid is exactly +108.2500155s, which the due check
    rounds to +108.250016s; the float cadence put it at +108.250015s, so a
    third poll ran a microsecond early and released by its condition. The
    unit applied exactly, the second failed poll (+72.250011s) persists
    +108.250016s, +108.250015s polls nothing, and at +108.250016s the
    deadline (three exact cadences, the same slot) wins the tie: one
    release, by `timeout`, after two polls."""
    polls = Polls(_exit(1), _exit(1), _exit(0))
    sup = _minute_form(tmp_path, polls)
    seen: list = []
    _active_worker(sup, sup._now_epoch, polls,
                   (36.250006, 72.250011, 108.250015, 108.250016), seen)
    state = _go(sup)
    assert state == "succeeded", sup.run.read_status()
    first = seen[0][1]["deferredCondition"]
    assert first["pollStartedAt"] == _at_us(250_002)
    assert first["pollEvery"] == 36.0000045
    assert first["pollEveryUs"] == "36000004.5"
    assert first["deadlineAt"] == _at_us(108_250_016)
    assert first["lastPollAt"] == _at_us(36_250_006)
    assert first["nextPollAt"] == _at_us(72_250_011)
    assert [n for n, _ in seen] == [1, 2, 2, 2]
    for _, rec in seen[1:3]:
        assert rec["deferredCondition"]["pollCount"] == 2
        assert rec["deferredCondition"]["lastPollAt"] == _at_us(72_250_011)
        assert rec["deferredCondition"]["nextPollAt"] == _at_us(108_250_016)
    assert "deferredUntil" not in seen[3][1]
    assert _m_polls(sup) == [_at_us(36_250_006), _at_us(72_250_011)]
    assert [(e["taskId"], e["releasedBy"]) for e in _events(
        sup.run.root, "task.deferral_released")] == [(M, "timeout")]
    assert len(_events(sup.run.root, "task.deferral_timed_out")) == 1
    assert not _events(sup.run.root, "task.deferral_condition_met")


def test_a_resumed_engine_keeps_the_exact_minute_form_slot(tmp_path):
    """The same grid across a restart: two failed polls are recorded, the
    engine stops, and a new engine process on the same run directory reads
    only the record. At +108.250015s it polls nothing, at +108.250016s it
    releases the task once by `timeout`; the third poll never runs."""
    polls = Polls(_exit(1), _exit(1), _exit(0))
    clock = Clock(NOW + 0.250002)
    sup = _sup(tmp_path / "run", {"worker": [], "review": [_verified]},
               [], polls, clock)
    release, cond = sup._deferred_condition_record(
        {"until": _cond("0.600000075m", "1.800000225m")})
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": [
        {"id": M, "title": f"task {M}", "status": "pending",
         "successCriteria": f"{M} works", "deferredReason": REASON,
         "deferredUntil": sup._bound_iso(release),
         "deferredCondition": cond}]})
    for at in (36.250006, 72.250011):
        clock.now = NOW + at
        asyncio.run(sup._poll_deferral_conditions())
    on_disk = _on_disk(sup)["deferredCondition"]
    assert on_disk["pollEveryUs"] == "36000004.5"
    assert on_disk["pollCount"] == 2
    assert on_disk["nextPollAt"] == _at_us(108_250_016)
    sup._clock = clock  # type: ignore[attr-defined]
    sup._polls = polls  # type: ignore[attr-defined]
    again = _resumed(sup, 108.250015)
    asyncio.run(again._poll_deferral_conditions())
    assert len(polls.calls) == 2
    assert _record(again)["status"] == "pending"
    assert "deferredCondition" in _record(again)
    clock.now = NOW + 108.250016
    asyncio.run(again._poll_deferral_conditions())
    asyncio.run(again._poll_deferral_conditions())
    assert len(polls.calls) == 2
    assert "deferredCondition" not in _record(again)
    assert [(e["taskId"], e["releasedBy"]) for e in _events(
        sup.run.root, "task.deferral_released")] == [(M, "timeout")]
    assert len(_events(sup.run.root, "task.deferral_timed_out")) == 1
    assert not _events(sup.run.root, "task.deferral_condition_met")


@pytest.mark.parametrize("every,every_us", [
    ("36.00000450000000001s", "36000004.50000000001"),
    ("0.60000007500000000001m", "36000004.5000000000006"),
    ("0.0100000012500000000001h", "36000004.50000000000036"),
])
def test_slots_from_a_persisted_record_use_its_exact_cadence(
        tmp_path, every, every_us):
    """A cadence written with more digits than a float holds: the record
    persists it exactly (`pollEveryUs`, a decimal string of microseconds,
    beside `pollEvery`'s nearest float), and every slot computed from the
    record read back from disk -- the first slot of a fresh record and the
    slot after a poll at any index up to 600 -- is the exact absolute
    `pollStartedAt + k * pollEvery` rounded once. From an odd origin
    (+0.250001s) slot 3 is +108.25001450...s, just past the
    half-microsecond tie, so it is +108.250015s; the float cadence
    (36.0000045s) would land on the tie and round it to +108.250014s."""
    clock = Clock(NOW + 0.250001)
    sup = _sup(tmp_path / "run", {"worker": [], "review": [_verified]},
               _tasks(M), Polls(_exit(1)), clock)
    _release, rec = sup._deferred_condition_record(
        {"until": _cond(every, "2h")})
    assert rec["pollEveryUs"] == every_us
    cond = json.loads(json.dumps(rec))
    parse = sup._parse_iso_epoch
    exact = Decimal(every_us)

    def slot(k: int) -> int:
        return int((250_001 + exact * k).quantize(Decimal(1),
                                                  ROUND_HALF_EVEN))

    assert slot(3) == 108_250_015
    assert sup._bound_iso(sup._condition_next_poll_epoch(cond)) == _at_us(
        slot(1))
    for k in range(1, 601):
        on = sup._condition_slot_after(cond, NOW + slot(k) / 1e6, parse)
        assert sup._bound_iso(on) == _at_us(slot(k + 1)), k
        before = sup._condition_slot_after(
            cond, NOW + (slot(k) - 1) / 1e6, parse)
        assert sup._bound_iso(before) == _at_us(slot(k)), k


def test_a_record_without_a_usable_exact_cadence_reads_poll_every(tmp_path):
    """A record written before `pollEveryUs` existed, or one whose
    `pollEveryUs` is not a bare positive finite number of microseconds,
    reads the cadence from `pollEvery` as the decimal it was written as,
    so its grid is unchanged; a usable `pollEveryUs` wins over it."""
    sup = _sup(tmp_path / "run", {"worker": [], "review": [_verified]},
               _tasks(M), Polls(_exit(1)), Clock())
    base = {"pollStartedAt": _at_us(0), "pollEvery": 36.0000045}
    for bad in (None, "", "abc", "0", "-1", "36000004.5m", "inf",
                "1e999999999", 36000004.5):
        cond = dict(base) if bad is None else {**base, "pollEveryUs": bad}
        assert sup._condition_every_us(cond) == Decimal("36000004.5"), bad
        assert sup._bound_iso(sup._condition_next_poll_epoch(cond)) == (
            _at_us(36_000_004)), bad
    assert sup._condition_every_us(
        {**base, "pollEveryUs": "36000004.50000000001"}) == Decimal(
            "36000004.50000000001")


# -- a deadline between slots, with a dead deferral-added dependency -----------
#
# The review probe of cure-01-01 (at 7b1978c3d): `untilTasks` plus an
# `until.cmd` polled every 30.1s with `max` 45s, and the task it waits behind
# dead. After the failed poll at +30.1s the record must name the next grid
# slot, +60.2s, never +30.1s again, so no extra poll at +30.2s can win as
# `condition` over the +45s deadline -- live, beside a worker, and after a
# resume. The deadline releases the task once, by `timeout`, and the dead
# dependency the deferral added neither parks the plan as unreachable nor
# keeps gating the released task.


def _dead_fix_handlers(sup_ref: dict, assigned: list[str]) -> dict:
    """Workers that record which task each pass was given. The released
    task's own pass stops the engine (FIX stays dead, so the plan would
    otherwise end on a no-task pass); any other task completes."""

    def worker(sup, prompt):
        found = re.search(r"- \*\*id\*\*: (\S+)", prompt)
        tid = found.group(1) if found else None
        assigned.append(tid)
        if tid in (M, None):
            sup_ref["sup"]._abort_reason = "test: the released task ran"
            return _ok(json.dumps({"verdict": "no_verdict"}))
        return _complete(tid)

    return {"worker": [worker] * 6, "review": [_verified]}


def _dead_fix_deferral(tmp_path, polls: Polls, clock: Clock, cond: dict, *,
                       dead: str = "failed", others=(),
                       assigned: list | None = None) -> LoopSupervisor:
    """M deferred behind FIX (an edge the deferral adds) and on `cond`,
    pollStartedAt at the clock; then FIX dies."""
    ref: dict = {}
    sup = _sup(tmp_path / "run",
               _dead_fix_handlers(ref, assigned if assigned is not None
                                  else []),
               _tasks(M, FIX, *others), polls, clock)
    ref["sup"] = sup
    assert sup._apply_worker_deferred_report(
        _defer(cond, untilTasks=[FIX]), M) == []
    doc = sup.run.read_tasks()
    next(t for t in doc["tasks"] if t["id"] == FIX)["status"] = dead
    sup.run.write_tasks(doc)
    rec = _record(sup)
    assert rec["deferredBehindAdded"] == [FIX] and FIX in rec["dependsOn"]
    return sup


def _resume_engine(sup: LoopSupervisor, clock: Clock, polls: Polls,
                   assigned: list[str]) -> LoopSupervisor:
    """A new engine process on the same run directory: only the record
    survives."""
    ref: dict = {}
    again = _supervisor(sup.run.root, _dead_fix_handlers(ref, assigned))
    ref["sup"] = again
    again.iterations_used = 1
    again._now_epoch = clock  # type: ignore[method-assign]
    again._deadline_epoch = NOW + 10**9
    again._poll_runner = polls
    return again


def _assert_one_timeout(sup: LoopSupervisor, deadline: str,
                        last_exit) -> None:
    assert [(e["taskId"], e["releasedBy"]) for e in _events(
        sup.run.root, "task.deferral_released")] == [(M, "timeout")]
    [timed_out] = _events(sup.run.root, "task.deferral_timed_out")
    assert timed_out["deadlineAt"] == deadline
    assert timed_out["lastExitCode"] == last_exit
    assert not _events(sup.run.root, "task.deferral_condition_met")
    assert not _events(sup.run.root, "task.undeferred")
    assert not _events(sup.run.root, "dead_end.detected")
    rec = _record(sup)
    assert "deferredCondition" not in rec and "deferredUntil" not in rec
    # only the edge the deferral added is gone: FIX gates M no longer
    assert FIX not in (rec.get("dependsOn") or [])


def _pass_at(sup: LoopSupervisor, clock: Clock, offset_us: int) -> None:
    clock.now = NOW + offset_us / 1e6
    asyncio.run(sup._poll_deferral_conditions())


@pytest.mark.parametrize("dead", ["failed", "skipped"])
def test_a_failed_poll_records_the_next_slot_and_the_deadline_wins_live(
        tmp_path, dead):
    """The probe, live: the failed poll at +30.1s persists +60.2s; +30.2s
    and +44.999999s poll nothing and release nothing; the engine's own
    loop then releases the task at the +45s deadline, once, by
    `timeout` -- although the dependency it waited behind is dead -- and
    the task is offered to a worker."""
    clock = Clock()
    polls = Polls(_exit(1, "not yet"), _exit(0, "ready"))
    assigned: list[str] = []
    sup = _dead_fix_deferral(tmp_path, polls, clock, _cond("30.1s", "45s"),
                             dead=dead, assigned=assigned)
    _pass_at(sup, clock, 30_100_000)
    cond = _on_disk(sup)["deferredCondition"]
    assert cond["lastPollAt"] == _at_us(30_100_000)
    assert cond["nextPollAt"] == _at_us(60_200_000)
    assert cond["deadlineAt"] == _at_us(45_000_000)
    for offset_us in (30_200_000, 44_999_999):
        _pass_at(sup, clock, offset_us)
        assert len(polls.calls) == 1
        assert "deferredCondition" in _record(sup), offset_us
    _go(sup)
    assert len(polls.calls) == 1
    assert _m_polls(sup) == [_at_us(30_100_000)]
    _assert_one_timeout(sup, _at_us(45_000_000), 1)
    assert assigned == [M]


def test_a_resumed_engine_honours_the_recorded_slot_and_the_deadline_wins(
        tmp_path):
    """The probe after a resume: the first engine records the failed
    +30.1s poll and stops; a new engine on the same run directory reads
    +60.2s from the record, polls nothing at +30.2s or +44.999999s, and its
    own loop releases the task at +45s, once, by `timeout`."""
    clock = Clock()
    polls = Polls(_exit(1, "not yet"), _exit(0, "ready"))
    sup = _dead_fix_deferral(tmp_path, polls, clock, _cond("30.1s", "45s"))
    _pass_at(sup, clock, 30_100_000)
    assert _on_disk(sup)["deferredCondition"]["nextPollAt"] == _at_us(
        60_200_000)
    assigned: list[str] = []
    again = _resume_engine(sup, clock, polls, assigned)
    for offset_us in (30_200_000, 44_999_999):
        _pass_at(again, clock, offset_us)
        assert len(polls.calls) == 1
        assert "deferredCondition" in _record(again), offset_us
    _go(again)
    assert len(polls.calls) == 1
    _assert_one_timeout(again, _at_us(45_000_000), 1)
    assert assigned == [M]


def test_beside_a_worker_the_deadline_between_slots_wins_over_a_dead_dep(
        tmp_path):
    """Beyond the probe: the dependency is dead and another task's worker
    is active across +30.1, +30.2, +44.999999, +45 and +45.5s. One poll
    runs, at +30.1s; the record names +60.2s until the deadline; at +45s
    the task is released by `timeout` then and there, once, and the
    released task is the next one offered."""
    clock = Clock()
    polls = Polls(_exit(1, "not yet"), _exit(0, "ready"))
    assigned: list[str] = []
    sup = _dead_fix_deferral(tmp_path, polls, clock, _cond("30.1s", "45s"),
                             others=(OTHER,), assigned=assigned)
    seen: list = []
    _active_worker(sup, clock, polls,
                   (30.1, 30.2, 44.999999, 45, 45.5), seen, task=OTHER)
    _go(sup)
    assert [n for n, _ in seen] == [1, 1, 1, 1, 1]
    for _, rec in seen[:3]:
        assert rec["deferredCondition"]["lastPollAt"] == _at_us(30_100_000)
        assert rec["deferredCondition"]["nextPollAt"] == _at_us(60_200_000)
    assert all("deferredCondition" not in rec for _, rec in seen[3:])
    assert _m_polls(sup) == [_at_us(30_100_000)]
    _assert_one_timeout(sup, _at_us(45_000_000), 1)
    assert assigned == [OTHER, M]


def test_a_killed_poll_on_an_odd_origin_resumes_to_a_timeout_at_the_us(
        tmp_path):
    """Beyond the probe: the grid starts at +0.400001s (slots +30.500001,
    +60.600001s) and the bound is +50.400001s. The first poll is killed
    for overrunning; it persists +60.600001s. A resumed engine polls and
    releases nothing at +50.400000s; at +50.400001s the deadline releases
    the task once, by `timeout`, carrying the killed poll's exit code."""
    clock = Clock(NOW + 0.400001)
    polls = Polls(PollResult(None, True, "still running"), _exit(0))
    sup = _dead_fix_deferral(tmp_path, polls, clock, _cond("30.1s", "50s"))
    assert _on_disk(sup)["deferredCondition"]["pollStartedAt"] == _at_us(
        400_001)
    _pass_at(sup, clock, 30_500_000)
    assert not polls.calls  # a microsecond before the first slot
    _pass_at(sup, clock, 30_500_001)
    cond = _on_disk(sup)["deferredCondition"]
    assert cond["lastPollAt"] == _at_us(30_500_001)
    assert cond["lastExitCode"] is None
    assert cond["nextPollAt"] == _at_us(60_600_001)
    assert cond["deadlineAt"] == _at_us(50_400_001)
    again = _resume_engine(sup, clock, polls, [])
    _pass_at(again, clock, 50_400_000)
    assert len(polls.calls) == 1 and "deferredCondition" in _record(again)
    _pass_at(again, clock, 50_400_001)
    _pass_at(again, clock, 50_400_002)
    assert len(polls.calls) == 1
    _assert_one_timeout(again, _at_us(50_400_001), None)


def test_a_resumed_engine_polls_a_slot_due_before_the_deadline_never_early(
        tmp_path):
    """Beyond the probe: the bound (+75s) lies after the second slot. A
    resumed engine reads +60.2s from the record: +60.199999s polls nothing,
    +60.2s polls (and fails), persisting +90.3s -- the first slot strictly
    after it -- and +75s, between that slot and the next, releases the task
    once, by `timeout`, with the dependency dead."""
    clock = Clock()
    polls = Polls(_exit(1, "no"), _exit(2, "still no"), _exit(0, "ready"))
    sup = _dead_fix_deferral(tmp_path, polls, clock, _cond("30.1s", "75s"))
    _pass_at(sup, clock, 30_100_000)
    again = _resume_engine(sup, clock, polls, [])
    _pass_at(again, clock, 60_199_999)
    assert len(polls.calls) == 1
    _pass_at(again, clock, 60_200_000)
    assert len(polls.calls) == 2
    cond = _on_disk(again)["deferredCondition"]
    assert cond["lastPollAt"] == _at_us(60_200_000)
    assert cond["nextPollAt"] == _at_us(90_300_000)
    _pass_at(again, clock, 74_999_999)
    assert len(polls.calls) == 2 and "deferredCondition" in _record(again)
    _pass_at(again, clock, 75_000_000)
    assert len(polls.calls) == 2
    assert _m_polls(again) == [_at_us(30_100_000), _at_us(60_200_000)]
    _assert_one_timeout(again, _at_us(75_000_000), 2)


def test_a_resumed_engine_that_missed_a_slot_polls_late_and_keeps_the_grid(
        tmp_path):
    """Beyond the probe: the engine stopped before the +30.1s slot was
    polled. Resumed at +31.7s, it polls once then (late, never early) and
    persists +60.2s -- the first grid slot strictly after the poll, not
    +61.8s and not +31.7s again -- so +31.8s and +44.999999s poll nothing,
    and +45s releases the task once, by `timeout`."""
    clock = Clock()
    polls = Polls(_exit(1, "no"), _exit(0, "ready"))
    sup = _dead_fix_deferral(tmp_path, polls, clock, _cond("30.1s", "45s"))
    again = _resume_engine(sup, clock, polls, [])
    _pass_at(again, clock, 31_700_000)
    assert len(polls.calls) == 1
    cond = _on_disk(again)["deferredCondition"]
    assert cond["lastPollAt"] == _at_us(31_700_000)
    assert cond["nextPollAt"] == _at_us(60_200_000)
    for offset_us in (31_800_000, 44_999_999):
        _pass_at(again, clock, offset_us)
    assert len(polls.calls) == 1
    _pass_at(again, clock, 45_000_000)
    assert len(polls.calls) == 1
    _assert_one_timeout(again, _at_us(45_000_000), 1)


# -- H.3: a protected-record write that cannot land, during a condition poll ----------


def _fail_record_writes_from_poll(monkeypatch, polls_arm_at: int,
                                  armed: dict, *, failures: int = 2,
                                  lock: bool = False):
    """After poll number `polls_arm_at` starts, the next `failures` attempts
    to write the protected record raise PermissionError (the write, then its
    one repair-and-retry); every other write is the real one. With `lock`,
    the last failed attempt also leaves the record's directory mode 000 --
    unreadable, not only unwritable, at the engine's own uid. Returns the
    list of the failed attempts."""
    from ralphd.engine import privsep
    real = privsep._write_protected_once
    failed: list = []

    def write(protected_path, view_path, text):
        if armed.get("on") and len(failed) < failures:
            failed.append(protected_path)
            if lock and len(failed) == failures:
                os.chmod(protected_path.parent, 0)
            raise PermissionError(13, "record write failed")
        return real(protected_path, view_path, text)

    monkeypatch.setattr(privsep, "_write_protected_once", write)
    return failed


def _record_write_run(tmp_path, monkeypatch, script, *, arm_at: int,
                      offsets=(31, 61, 91), lock: bool = False):
    """An active worker beside a `30s / 5m` condition deferral; the record
    write that follows poll `arm_at` fails twice. Returns (supervisor,
    polls, failed attempts, the outcome of `run_job()`)."""
    clock = Clock()
    armed: dict = {}

    def arm(index):
        if index == arm_at:
            armed["on"] = True

    polls = Polls(*script, on_call=arm)
    sup = _sup(tmp_path / "run", {
        "worker": [lambda s, p: _reply(_defer(_cond("30s", "5m"))),
                   _complete_assigned, _complete_assigned],
        "review": [_verified]}, _tasks(M, FIX), polls, clock)
    sup._clock = clock  # type: ignore[attr-defined]
    sup._polls = polls  # type: ignore[attr-defined]
    _active_worker(sup, clock, polls, offsets, [])
    failed = _fail_record_writes_from_poll(monkeypatch, arm_at, armed,
                                           lock=lock)
    outcome = asyncio.run(asyncio.wait_for(sup.run_job(), scaled(30.0)))
    return sup, polls, failed, outcome


def _assert_record_write_fault(sup, failed, outcome):
    status = sup.run.read_status()
    assert failed == [sup.run.protected_tasks_file] * 2
    assert (outcome, status["state"], status.get("faultClass")) == (
        "aborted", "aborted", "record_write")
    assert len(_events(sup.run.root, "run.fault")) == 1
    assert _events(sup.run.root, "run.fault")[0]["faultClass"] == "record_write"


def _resume_after_fault(sup, clock_at: float):
    """A new engine process on the same run directory; its handlers finish
    both tasks. Returns the supervisor (not yet run) and the record the
    fault left on disk."""
    left = json.loads(sup.run.protected_tasks_file.read_text())
    clock = sup._clock
    clock.now = NOW + clock_at
    again = _supervisor(sup.run.root, {
        "worker": [_complete_assigned, _complete_assigned],
        "review": [_verified]})
    again.iterations_used = 1
    again._now_epoch = clock  # type: ignore[method-assign]
    again._deadline_epoch = NOW + 10**9
    again._poll_runner = sup._polls
    return again, left


def test_an_exhausted_record_write_in_a_poll_beside_a_worker_is_the_fault(
        tmp_path, monkeypatch):
    """The release a successful poll commits (exit 0 at +31s) cannot be
    written, even after the repair: the supervisor sees `record_write`, not
    an iteration that went on beside it. One run.fault, no release event,
    and the record on disk is the last committed one."""
    sup, polls, failed, outcome = _record_write_run(
        tmp_path, monkeypatch, [_exit(0, "ready")], arm_at=1)
    _assert_record_write_fault(sup, failed, outcome)
    assert not _events(sup.run.root, "task.deferral_released")
    assert "deferredCondition" in _record(sup)


def test_an_exhausted_record_write_of_a_failed_polls_bookkeeping_is_the_fault(
        tmp_path, monkeypatch):
    """Beyond the probe: the poll does not release, it records its own
    bookkeeping (pollCount, lastPollAt, nextPollAt) -- that write is the one
    that fails twice. Same fault, and the committed record has no trace of
    the poll that could not be recorded."""
    sup, polls, failed, outcome = _record_write_run(
        tmp_path, monkeypatch, [_exit(1, "not yet")], arm_at=1)
    _assert_record_write_fault(sup, failed, outcome)
    assert not _record(sup)["deferredCondition"].get("pollCount")
    assert not _record(sup)["deferredCondition"].get("lastPollAt")


def test_an_exhausted_record_write_of_a_later_poll_keeps_the_earlier_one(
        tmp_path, monkeypatch):
    """Beyond the probe: the first poll (+30s) is recorded; the write after
    the second (+60s) fails twice. The fault ends the run and the last
    committed record is the first poll's."""
    sup, polls, failed, outcome = _record_write_run(
        tmp_path, monkeypatch, [_exit(1, "not yet")], arm_at=2)
    _assert_record_write_fault(sup, failed, outcome)
    assert _record(sup)["deferredCondition"]["pollCount"] == 1
    assert len(_events(sup.run.root, "task.deferral_poll")) == 2


def test_resume_after_a_poll_record_write_fault_uses_the_committed_record(
        tmp_path, monkeypatch):
    """The resumed engine reads the record the fault left (the first poll
    recorded, the second not), picks the same deferral up on its grid and
    finishes the run."""
    sup, polls, failed, outcome = _record_write_run(
        tmp_path, monkeypatch, [_exit(1, "not yet"), _exit(1, "no"),
                                _exit(0, "ready")], arm_at=2)
    _assert_record_write_fault(sup, failed, outcome)
    monkeypatch.undo()
    again, left = _resume_after_fault(sup, 91)
    committed = next(t for t in left["tasks"] if t["id"] == M)
    assert committed["deferredCondition"]["pollCount"] == 1
    assert asyncio.run(asyncio.wait_for(again.run_job(), scaled(30.0))) == "succeeded"
    assert again.run.read_status().get("faultClass") is None


# H.3: a sibling poll's failure never hides the record write that could not land.


def _fail_one_poll_event(sup: LoopSupervisor, task_id: str) -> list:
    """`task_id`'s next `task.deferral_poll` event append raises OSError once
    (a one-off journal fault); every other event is the real one."""
    real = sup.run.emit
    failed: list = []

    def emit(type_, **data):
        if (type_ == "task.deferral_poll" and data.get("taskId") == task_id
                and not failed):
            failed.append(task_id)
            raise OSError(5, "event append failed")
        return real(type_, **data)

    sup.run.emit = emit  # type: ignore[method-assign]
    return failed


class GatedPolls(Polls):
    """`Polls` whose call number `gated` waits for `gate` before returning:
    a poll still running when a sibling poll has already failed."""

    def __init__(self, *script, gated: int, on_call=None):
        super().__init__(*script, on_call=on_call)
        self.gated = gated
        self.gate: asyncio.Event | None = None

    async def __call__(self, cmd, **kw):
        result = await super().__call__(cmd, **kw)
        if len(self.calls) == self.gated:
            self.gate = self.gate or asyncio.Event()
            await self.gate.wait()
        return result


def _two_polls_run(tmp_path, monkeypatch, *, record_at: int, emit_fails: str,
                   beside: bool = True, gated: int | None = None,
                   lock: bool = False):
    """Two `30s / 5m` condition deferrals (M, then OTHER) whose polls fall due
    together at +31s: beside an active FIX worker (`beside`), or at the
    selection boundary after FIX's worker returned. Poll `record_at` (1 = M,
    2 = OTHER) is followed by a record write that fails twice; the poll event
    of task `emit_fails` fails to append once. Returns (supervisor, failed
    record attempts, failed event appends, the outcome of `run_job()`)."""
    clock = Clock()
    armed: dict = {}

    def arm(index):
        if index == record_at:
            armed["on"] = True

    script = (_exit(1, "not yet"),)
    polls = (GatedPolls(*script, gated=gated, on_call=arm) if gated
             else Polls(*script, on_call=arm))

    def fix_done(s, p):
        clock.now = NOW + 31  # both polls are due once this worker returns
        return _complete_assigned(s, p)

    defer = lambda s, p: _reply(_defer(_cond("30s", "5m")))  # noqa: E731
    sup = _sup(tmp_path / "run", {
        "worker": [defer, defer, _complete_assigned if beside else fix_done,
                   _complete_assigned, _complete_assigned],
        "review": [_verified]}, _tasks(M, OTHER, FIX), polls, clock)
    sup._clock = clock  # type: ignore[attr-defined]
    sup._polls = polls  # type: ignore[attr-defined]
    if beside:
        async def release_gate():
            if gated and polls.gate is not None:
                polls.gate.set()
            await _let_callbacks_run()

        _active_worker(sup, clock, polls, (31, 61), [], tail=release_gate)
    failed = _fail_record_writes_from_poll(monkeypatch, record_at, armed,
                                           lock=lock)
    appends = _fail_one_poll_event(sup, emit_fails)
    outcome = asyncio.run(asyncio.wait_for(sup.run_job(), scaled(30.0)))
    return sup, failed, appends, outcome


def test_a_sibling_polls_event_fault_before_it_never_hides_the_record_fault(
        tmp_path, monkeypatch):
    """The finding: two polls due beside an active worker; the first's poll
    event fails to append (a one-off OSError), the second's record write
    fails on both attempts. The supervisor sees `record_write` -- aborted,
    one run.fault -- not a warning and a succeeded run. Neither poll reached
    the committed record."""
    sup, failed, appends, outcome = _two_polls_run(
        tmp_path, monkeypatch, record_at=2, emit_fails=M)
    assert appends == [M]
    _assert_record_write_fault(sup, failed, outcome)
    assert not _record(sup, OTHER)["deferredCondition"].get("pollCount")
    assert not _record(sup, M)["deferredCondition"].get("pollCount")


def test_a_sibling_polls_event_fault_after_it_never_hides_the_record_fault(
        tmp_path, monkeypatch):
    """Beyond the finding: the order reversed -- the first poll's record
    write is the one that fails twice, the second poll's event append fails
    after it. Still `record_write`, once."""
    sup, failed, appends, outcome = _two_polls_run(
        tmp_path, monkeypatch, record_at=1, emit_fails=OTHER)
    assert appends == [OTHER]
    _assert_record_write_fault(sup, failed, outcome)
    assert not _record(sup, M)["deferredCondition"].get("pollCount")


def test_a_record_fault_from_a_poll_still_running_outranks_an_earlier_fault(
        tmp_path, monkeypatch):
    """Beyond the finding: the first poll's event append fails while the
    second poll is still running (its command has not returned). That poll
    returns later in the worker's iteration and its record write fails
    twice: the fault is still the run's `record_write` ending."""
    sup, failed, appends, outcome = _two_polls_run(
        tmp_path, monkeypatch, record_at=2, emit_fails=M, gated=2)
    assert appends == [M] and sup._polls.gate is not None
    _assert_record_write_fault(sup, failed, outcome)
    assert len(_events(sup.run.root, "task.deferral_poll")) == 1


def test_at_the_selection_boundary_a_sibling_fault_never_hides_the_record_fault(
        tmp_path, monkeypatch):
    """Beyond the finding: no hat beside -- both polls run at the selection
    boundary after FIX's worker returned. The first poll's event append
    fails, the second's record write fails twice: `record_write`, not an
    engine crash on the OSError; resume reads the committed record (neither
    poll recorded) and finishes the run."""
    sup, failed, appends, outcome = _two_polls_run(
        tmp_path, monkeypatch, record_at=2, emit_fails=M, beside=False)
    assert appends == [M]
    _assert_record_write_fault(sup, failed, outcome)
    monkeypatch.undo()
    again, left = _resume_after_fault(sup, 31)
    for tid in (M, OTHER):
        committed = next(t for t in left["tasks"] if t["id"] == tid)
        assert not committed["deferredCondition"].get("pollCount")
    sup._polls.script[:] = [_exit(0, "ready")]
    assert asyncio.run(asyncio.wait_for(again.run_job(), scaled(30.0))) == "succeeded"
    assert again.run.read_status().get("faultClass") is None


def test_a_record_fault_still_queued_when_the_job_ends_is_the_fault(tmp_path):
    """Beyond the finding: a poll whose record write failed twice finished
    after the last caller that would raise it (the job core already chose an
    ending, beside a sibling poll's ordinary fault). Abandoning the polls
    does not drop it: the run ends `record_write`, with one run.fault."""
    from ralphd.engine import privsep
    sup = _sup(tmp_path / "run", {"worker": [], "review": []}, _tasks(M),
               Polls(_exit(1)), Clock())
    fault = privsep.RecordWriteFault(sup.run.protected_tasks_file,
                                     PermissionError(13, "denied"))

    async def core():
        sup._poll_failures.extend([OSError(5, "event append failed"), fault])
        return "succeeded"

    sup._run_job_core = core  # type: ignore[method-assign]
    outcome = asyncio.run(asyncio.wait_for(sup.run_job(), scaled(30.0)))
    status = sup.run.read_status()
    assert (outcome, status["state"], status.get("faultClass")) == (
        "aborted", "aborted", "record_write")
    assert len(_events(sup.run.root, "run.fault")) == 1
    assert sup._poll_failures == []


# H.3: a fault already queued at shutdown reaches the ending whichever way the
# job core leaves (it returns, or an ordinary error unwinds it).


def _core_ending(sup, fault, *queue, error=None, state="succeeded"):
    """Replace the job core: it queues `queue` (in order) on the supervisor's
    own poll-failure queue, then returns `state` or raises `error`."""
    async def core():
        sup._poll_failures.extend(queue)
        if error is not None:
            raise error
        return state

    sup._run_job_core = core  # type: ignore[method-assign]


def _fault_of(sup):
    from ralphd.engine import privsep
    return privsep.RecordWriteFault(sup.run.protected_tasks_file,
                                    PermissionError(13, "denied"))


def _fault_ending(sup, outcome) -> None:
    status = sup.run.read_status()
    assert (outcome, status["state"], status.get("faultClass")) == (
        "aborted", "aborted", "record_write")
    assert len(_events(sup.run.root, "run.fault")) == 1
    assert sup._poll_failures == [] and not sup._poll_futures


@pytest.mark.parametrize("error", [
    OSError(5, "core event append failed"), RuntimeError("core bug"),
    ValueError("unrelated")], ids=lambda e: type(e).__name__)
def test_a_queued_record_fault_outranks_an_ordinary_core_error(
        tmp_path, error):
    """The finding: the job core unwinds with an ordinary error while a
    poll's record write fault is already queued. The fault is the ending
    (aborted, record_write, one run.fault); the error is not."""
    sup = _sup(tmp_path / "run", {"worker": [], "review": []}, _tasks(M),
               Polls(_exit(1)), Clock())
    _core_ending(sup, None, _fault_of(sup), error=error)
    outcome = asyncio.run(asyncio.wait_for(sup.run_job(), scaled(30.0)))
    _fault_ending(sup, outcome)


def test_a_record_fault_queued_behind_an_ordinary_failure_outranks_the_error(
        tmp_path):
    """Beyond the finding: the queue holds a sibling's ordinary failure
    first and the fault second, and the core error is a third -- still the
    fault."""
    sup = _sup(tmp_path / "run", {"worker": [], "review": []}, _tasks(M),
               Polls(_exit(1)), Clock())
    _core_ending(sup, None, OSError(5, "event append failed"),
                 _fault_of(sup), error=RuntimeError("core bug"))
    _fault_ending(sup, asyncio.run(asyncio.wait_for(sup.run_job(), scaled(30.0))))


@pytest.mark.parametrize("queue", [(), ("ordinary",)], ids=["empty", "ordinary"])
def test_an_ordinary_core_error_without_a_queued_fault_stays_that_error(
        tmp_path, queue):
    """An unrelated ordinary error is never converted into a record_write
    fault: with nothing (or only an ordinary failure) queued it propagates
    unchanged, emits no run.fault and records no faultClass."""
    sup = _sup(tmp_path / "run", {"worker": [], "review": []}, _tasks(M),
               Polls(_exit(1)), Clock())
    _core_ending(sup, None, *[OSError(5, "poll event failed") for _ in queue],
                 error=OSError(5, "core event append failed"))
    with pytest.raises(OSError, match="core event append failed"):
        asyncio.run(asyncio.wait_for(sup.run_job(), scaled(30.0)))
    assert not _events(sup.run.root, "run.fault")
    assert sup.run.read_status().get("faultClass") is None
    assert sup._poll_failures == [] and not sup._poll_futures


def test_a_core_that_is_already_ending_in_the_fault_emits_one_run_fault(
        tmp_path):
    """Beyond the finding: the core itself raises the fault while another
    sits in the queue -- one ending, one run.fault."""
    sup = _sup(tmp_path / "run", {"worker": [], "review": []}, _tasks(M),
               Polls(_exit(1)), Clock())
    _core_ending(sup, None, _fault_of(sup), error=_fault_of(sup))
    _fault_ending(sup, asyncio.run(asyncio.wait_for(sup.run_job(), scaled(30.0))))


def test_a_cancelled_core_with_a_queued_fault_is_still_a_cancel(tmp_path):
    """A cancel is not an ordinary error: it keeps unwinding as a cancel
    (no record_write ending), and the polls are still abandoned."""
    sup = _sup(tmp_path / "run", {"worker": [], "review": []}, _tasks(M),
               Polls(_exit(1)), Clock())
    _core_ending(sup, None, _fault_of(sup), error=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(asyncio.wait_for(sup.run_job(), scaled(30.0)))
    assert not _events(sup.run.root, "run.fault")
    assert sup._poll_failures == [] and not sup._poll_futures


@pytest.mark.parametrize("ending", ["returns", "errors"])
def test_a_real_poll_fault_queued_at_shutdown_ends_record_write_and_resumes(
        tmp_path, monkeypatch, ending):
    """The finding's probe shape: a real due poll exhausts both protected
    write attempts beside an active worker and its fault sits in the real
    queue; the job core then leaves -- by returning, or with an ordinary
    error -- before anything raised it. Either way the run ends
    `record_write` with one run.fault, and resume uses the committed
    record."""
    clock = Clock()
    armed: dict = {}
    polls = Polls(_exit(0, "ready"),
                  on_call=lambda i: armed.update(on=True) if i == 1 else None)
    sup = _sup(tmp_path / "run", {
        "worker": [lambda s, p: _reply(_defer(_cond("30s", "5m"))),
                   _complete_assigned, _complete_assigned],
        "review": [_verified]}, _tasks(M, FIX), polls, clock)
    sup._clock = clock  # type: ignore[attr-defined]
    sup._polls = polls  # type: ignore[attr-defined]
    _active_worker(sup, clock, polls, (31, 61, 91), [])
    failed = _fail_record_writes_from_poll(monkeypatch, 1, armed)

    queued = asyncio.Event()
    parked = asyncio.Event()

    async def leave_it_queued():
        # Nobody raises the queued fault: the loop notes that it is there and
        # the caller that would have raised it stops (a fault queued at the
        # moment the core leaves), without touching the queue.
        if sup._queued_record_write_fault():
            queued.set()
            await parked.wait()
            raise asyncio.CancelledError

    real_core = sup._run_job_core

    async def core():
        inner = asyncio.ensure_future(real_core())
        seen = asyncio.ensure_future(queued.wait())
        await asyncio.wait({inner, seen}, return_when=asyncio.FIRST_COMPLETED)
        inner.cancel()
        seen.cancel()
        parked.set()
        await asyncio.gather(inner, seen, return_exceptions=True)
        assert sup._queued_record_write_fault() is not None
        if ending == "errors":
            raise OSError(5, "core event append failed")
        return "succeeded"

    sup._raise_poll_failure = leave_it_queued  # type: ignore[method-assign]
    sup._run_job_core = core  # type: ignore[method-assign]
    outcome = asyncio.run(asyncio.wait_for(sup.run_job(), scaled(30.0)))
    assert failed == [sup.run.protected_tasks_file] * 2
    status = sup.run.read_status()
    assert (outcome, status["state"], status.get("faultClass")) == (
        "aborted", "aborted", "record_write")
    assert len(_events(sup.run.root, "run.fault")) == 1
    assert "deferredCondition" in _record(sup)
    again, left = _resume_after_fault(sup, 91)
    assert not next(t for t in left["tasks"] if t["id"] == M)[
        "deferredCondition"].get("pollCount")
    sup._polls.script[:] = [_exit(0, "ready")]
    assert asyncio.run(asyncio.wait_for(again.run_job(), scaled(30.0))) == "succeeded"
    assert again.run.read_status().get("faultClass") is None


# H.3: the fault ending never reads the record the failed write left unreadable.


def _locked_fault(sup, failed, outcome, planned: dict) -> None:
    """The record_write ending with the record's directory left mode 000:
    aborted, one run.fault, and status.json still publishes the plan phase
    it published before the fault (`planned`) rather than re-deriving it
    from a record nothing can read."""
    assert os.stat(sup.run.protected_tasks_dir).st_mode & 0o777 == 0
    _assert_record_write_fault(sup, failed, outcome)
    status = sup.run.read_status()
    assert status["verdict"] == "unverified" and status["endedAt"]
    assert status["planPhase"] == planned.get("planPhase")


def _engine_start(run_root: Path) -> None:
    """What `engine/main.py` runs on a resumed run dir before anything reads
    the record: re-assert the record directory."""
    from ralphd.engine import privsep
    privsep.migrate_task_record(RunDir(run_root))


def _blocked_engine_start(run_root: Path) -> None:
    """A start whose migration is blocked (task 020): it raises the
    resumable record_write fault instead of returning with an empty mount
    for startup to plan into."""
    from ralphd.engine import privsep
    with pytest.raises(privsep.RecordWriteFault) as raised:
        _engine_start(run_root)
    assert raised.value.FAULT_CLASS == "record_write"


def test_an_unreadable_record_after_a_poll_write_fault_still_ends_record_write(
        tmp_path, monkeypatch):
    """The finding: a failed poll's bookkeeping write beside an active worker
    fails on both attempts and leaves the record's directory unreadable. The
    supervisor still ends the run aborted with faultClass record_write and
    one run.fault -- the status write does not re-read the record."""
    sup, polls, failed, outcome = _record_write_run(
        tmp_path, monkeypatch, [_exit(1, "not yet")], arm_at=1, lock=True)
    _locked_fault(sup, failed, outcome, {"planPhase": None})


def test_an_unreadable_record_after_a_poll_release_write_fault_is_the_fault(
        tmp_path, monkeypatch):
    """Beyond the finding: the write that fails is the release a successful
    poll commits (exit 0), beside the worker. Same ending; no release event,
    and once the directory is readable again the committed record still
    holds the deferral."""
    sup, polls, failed, outcome = _record_write_run(
        tmp_path, monkeypatch, [_exit(0, "ready")], arm_at=1, lock=True)
    _locked_fault(sup, failed, outcome, {"planPhase": None})
    assert not _events(sup.run.root, "task.deferral_released")
    _engine_start(sup.run.root)
    assert "deferredCondition" in _record(sup)


def test_an_unreadable_record_at_the_selection_boundary_is_the_fault(
        tmp_path, monkeypatch):
    """Beyond the finding: no hat beside -- two polls at the selection
    boundary, the first's event append fails once and the second's record
    write fails twice, leaving the directory unreadable. Still record_write,
    once, not an engine crash on the PermissionError."""
    sup, failed, appends, outcome = _two_polls_run(
        tmp_path, monkeypatch, record_at=2, emit_fails=M, beside=False,
        lock=True)
    assert appends == [M]
    _locked_fault(sup, failed, outcome, {"planPhase": None})


def test_resume_after_an_unreadable_record_fault_uses_the_committed_record(
        tmp_path, monkeypatch):
    """Beyond the finding: the first poll is recorded, the write after the
    second fails twice and locks the directory. The next engine start
    re-asserts the directory; the resumed engine reads the record the fault
    left (one poll recorded), polls on and finishes the run."""
    sup, polls, failed, outcome = _record_write_run(
        tmp_path, monkeypatch, [_exit(1, "not yet"), _exit(1, "no"),
                                _exit(0, "ready")], arm_at=2, lock=True)
    _locked_fault(sup, failed, outcome, {"planPhase": None})
    monkeypatch.undo()
    _engine_start(sup.run.root)
    again, left = _resume_after_fault(sup, 91)
    committed = next(t for t in left["tasks"] if t["id"] == M)
    assert committed["deferredCondition"]["pollCount"] == 1
    assert asyncio.run(asyncio.wait_for(again.run_job(), scaled(30.0))) == "succeeded"
    assert again.run.read_status().get("faultClass") is None


# H.3: the legacy-to-mount migration reads the authoritative record, never the view.


def _post_commit_timeout_fault(tmp_path, monkeypatch):
    """A `30s / 1m` condition deferral beside an active worker, in the legacy
    layout (no record mount). The +30s poll fails; past the +60s deadline the
    timeout release is written: its replacement LANDS, the chmod after it
    fails, and the one repaired retry fails too, leaving the record directory
    mode 000 -- a post-commit `record_write` fault. The committed record holds
    the timeout; the agent-readable view, never refreshed, still holds the
    deferral. Returns (supervisor, the legacy record directory)."""
    from ralphd.engine import privsep
    clock = Clock()
    polls = Polls(_exit(1, "not yet"))
    sup = _sup(tmp_path / "run", {
        "worker": [lambda s, p: _reply(_defer(_cond("30s", "1m"))),
                   _complete_assigned, _complete_assigned],
        "review": [_verified]}, _tasks(M, FIX), polls, clock)
    sup._clock = clock  # type: ignore[attr-defined]
    sup._polls = polls  # type: ignore[attr-defined]
    _active_worker(sup, clock, polls, (31, 61, 91), [])
    real_write, real_chmod = privsep._write_protected_once, os.chmod
    seen = {"attempts": 0, "landed": 0, "chmod_failed": 0, "arm": False}

    def releases_by_timeout(obj) -> bool:
        return any(isinstance(t, dict) and t.get("id") == M
                   and "deferralTimedOut" in t
                   for t in (obj or {}).get("tasks", []))

    def chmod(path, mode, *a, **kw):
        if seen["arm"] and Path(path) == sup.run.protected_tasks_file:
            seen["arm"] = False
            seen["chmod_failed"] += 1
            raise PermissionError(13, "chmod refused", str(path))
        return real_chmod(path, mode, *a, **kw)

    def write(protected_path, view_path, obj):
        if not releases_by_timeout(obj):
            return real_write(protected_path, view_path, obj)
        seen["attempts"] += 1
        if seen["attempts"] == 1:
            seen["arm"] = True       # the replacement lands, its chmod fails
            try:
                return real_write(protected_path, view_path, obj)
            finally:
                seen["landed"] = int(protected_path.exists())
        real_chmod(protected_path.parent, 0)
        raise PermissionError(13, "record write failed")

    monkeypatch.setattr(privsep, "_write_protected_once", write)
    monkeypatch.setattr(privsep.os, "chmod", chmod)
    outcome = asyncio.run(asyncio.wait_for(sup.run_job(), scaled(30.0)))
    monkeypatch.undo()
    legacy = sup.run.protected_tasks_dir
    assert seen == {"attempts": 2, "landed": 1, "chmod_failed": 1,
                    "arm": False}
    status = sup.run.read_status()
    assert (outcome, status["state"], status.get("faultClass")) == (
        "aborted", "aborted", "record_write")
    assert os.stat(legacy).st_mode & 0o777 == 0
    os.chmod(legacy, 0o700)
    committed = next(t for t in json.loads(
        (legacy / "tasks.json").read_text())["tasks"] if t["id"] == M)
    os.chmod(legacy, 0)
    assert committed["deferralTimedOut"]["deadlineAt"] == _at(60)
    assert "deferredCondition" not in committed
    stale = next(t for t in json.loads(sup.run.tasks_file.read_text())[
        "tasks"] if t["id"] == M)
    assert "deferredCondition" in stale and "deferralTimedOut" not in stale
    return sup, legacy


def _mount(tmp_path, monkeypatch) -> Path:
    from ralphd.engine import privsep
    mount = tmp_path / "record-mount"
    mount.mkdir()
    monkeypatch.setenv(privsep.TASK_RECORD_DIR_ENV, str(mount))
    return mount


def _m(doc: dict) -> dict:
    return next(t for t in doc["tasks"] if t["id"] == M)


def test_an_unreadable_legacy_record_is_repaired_and_migrated_not_reseeded(
        tmp_path, monkeypatch):
    """The finding: resume into an empty mount while the legacy directory is
    mode 000 after a post-commit condition-poll write fault. Startup repairs
    the directory first, lifts the committed record (the persisted timeout,
    no deferral) and never seeds from the stale public view; the resumed
    engine loads that timeout, never polls again and finishes the run."""
    sup, legacy = _post_commit_timeout_fault(tmp_path, monkeypatch)
    polled = len(sup._polls.calls)
    mount = _mount(tmp_path, monkeypatch)
    _engine_start(sup.run.root)
    migrated = _m(json.loads((mount / "tasks.json").read_text()))
    assert migrated["deferralTimedOut"]["deadlineAt"] == _at(60)
    assert "deferredCondition" not in migrated
    assert not legacy.exists()
    again, left = _resume_after_fault(sup, 91)
    assert _m(left)["deferralTimedOut"]["deadlineAt"] == _at(60)
    assert "deferredCondition" not in _m(left)
    assert asyncio.run(asyncio.wait_for(again.run_job(), scaled(30.0))) == "succeeded"
    assert again.run.read_status().get("faultClass") is None
    assert len(sup._polls.calls) == polled
    final = _record(again)
    assert final["status"] == "completed"
    assert final["deferralTimedOut"]["deadlineAt"] == _at(60)
    assert "deferredCondition" not in final and "deferredUntil" not in final
    assert not _events(again.run.root, "task.deferral_released")


def test_a_failed_legacy_repair_leaves_the_mount_unseeded(tmp_path,
                                                          monkeypatch):
    """The finding: after the same post-commit fault the legacy directory
    cannot be repaired, so the committed record stays unreadable. The mount
    is not seeded from the stale view, the legacy directory is not removed,
    and a later start that can repair it still lifts the committed timeout."""
    from ralphd.engine import privsep
    sup, legacy = _post_commit_timeout_fault(tmp_path, monkeypatch)
    mount = _mount(tmp_path, monkeypatch)
    real = privsep._repair_protected_tasks_dir

    def refuse(path):
        if Path(path) == legacy:
            raise PermissionError(13, "repair refused")
        real(path)

    monkeypatch.setattr(privsep, "_repair_protected_tasks_dir", refuse)
    _blocked_engine_start(sup.run.root)
    assert not (mount / "tasks.json").exists()
    assert legacy.exists()
    monkeypatch.setattr(privsep, "_repair_protected_tasks_dir", real)
    _engine_start(sup.run.root)
    migrated = _m(json.loads((mount / "tasks.json").read_text()))
    assert "deferredCondition" not in migrated
    assert migrated["deferralTimedOut"]["deadlineAt"] == _at(60)


def _engine_entrypoint(tmp_path, monkeypatch, sup, built: list):
    """Wire the engine's own entry point (`ralphd.engine.main.amain`, whose
    return value is the process exit code) onto `sup`'s run directory: the
    job's config dir, the env a container sets, and -- for the supervisor
    `amain()` builds, if it gets that far -- the scripted hats that finish
    both tasks, the fake clock at +91s and the scripted poll runner. Every
    supervisor built is appended to `built`. Returns `amain`."""
    from ralphd.engine import config as config_mod
    from ralphd.engine import main as main_mod
    from ralphd.engine import skills as skills_mod
    from tests.conftest import (
        DEFAULT_SUPERVISOR_CFG,
        ScriptedRunner,
        _no_backoff,
        _patch_sleep_for_this_test,
        attach_runner,
    )
    cfg_dir, ws = tmp_path / "cfg", tmp_path / "ws"
    cfg_dir.mkdir(exist_ok=True)
    ws.mkdir(exist_ok=True)
    (cfg_dir / "prd.md").write_text("# PRD\n\nDo the thing.\n")
    (cfg_dir / "job.yaml").write_text(json.dumps({
        "run_id": "e2-until-poller", "on_complete": "exit", "iterations": 30,
        "max_approaches": 1, "vigilant": False,
        "infra_outage_budget_s": 1000.0, **DEFAULT_SUPERVISOR_CFG}))
    for mod in (config_mod, main_mod, skills_mod):
        monkeypatch.setattr(mod, "CONFIG_DIR", cfg_dir)
    monkeypatch.setenv("RALPHD_RUN_DIR", str(sup.run.root))
    monkeypatch.setenv("RALPHD_WORKSPACE_DIR", str(ws))
    monkeypatch.setenv("RALPHD_PORT", "0")
    monkeypatch.setenv("RALPHD_BIND", "127.0.0.1")
    for var in ("RALPHD_HOST_WORKSPACE", "RALPHD_HOST_WORKSPACES",
                "RALPHD_HOST_RUN_DIR"):
        monkeypatch.delenv(var, raising=False)
    clock, polls = sup._clock, sup._polls

    class _Resumed(LoopSupervisor):
        def __init__(self, cfg, run, workspace):
            super().__init__(cfg, run, workspace)
            attach_runner(self, ScriptedRunner({
                "worker": [_complete_assigned, _complete_assigned],
                "review": [_verified]}))
            self._wait_out_backoff = _no_backoff  # type: ignore[method-assign]
            clock.now = NOW + 91
            self._now_epoch = clock  # type: ignore[method-assign]
            self._deadline_epoch = NOW + 10**9
            self._poll_runner = polls
            built.append(self)

    monkeypatch.setattr(main_mod, "LoopSupervisor", _Resumed)
    _patch_sleep_for_this_test()
    return lambda: asyncio.run(asyncio.wait_for(main_mod.amain(), scaled(30.0)))


def test_a_denied_legacy_repair_ends_the_real_startup_with_record_write(
        tmp_path, monkeypatch):
    """The finding (cure-01-01-7's verifier, at the real entry point): a
    0.40 run dir in the legacy layout -- its committed record holds the
    condition deferral's timeout, the stale view still holds the deferral --
    resumed into an empty record mount while the legacy directory is mode
    0500 and its repair (chmod) is denied.

    The engine's startup ends with the resumable record_write fault: exit 1,
    state aborted, faultClass record_write, exactly one run.fault, no
    supervisor built so no planner ran, and no replacement plan written. The
    mount stays empty, and the legacy record and the view are byte-for-byte
    unchanged.

    Once repair is allowed, the next start through the same entry point
    migrates the original record, loads its timeout (never polls again and
    never restores the deferral), resumes the same approach without
    planning and finishes the run; only then is the legacy directory gone."""
    sup, legacy = _post_commit_timeout_fault(tmp_path, monkeypatch)
    polled = len(sup._polls.calls)
    os.chmod(legacy, 0o500)
    source = (legacy / "tasks.json").read_bytes()
    view = sup.run.tasks_file.read_bytes()
    before = sup.run.read_status()
    mount = _mount(tmp_path, monkeypatch)
    built: list = []
    amain = _engine_entrypoint(tmp_path, monkeypatch, sup, built)
    real_chmod = os.chmod
    deny = {"on": True, "refused": 0}

    def chmod(path, mode, *a, **kw):
        if deny["on"] and Path(path) == legacy:
            deny["refused"] += 1
            raise PermissionError(1, "chmod refused", str(path))
        return real_chmod(path, mode, *a, **kw)

    monkeypatch.setattr(os, "chmod", chmod)
    mark = len(_events(sup.run.root))

    assert amain() == 1
    assert deny["refused"] >= 1
    status = sup.run.read_status()
    assert (status["state"], status.get("faultClass"), status["verdict"]) == (
        "aborted", "record_write", "unverified")
    assert status["endedAt"] and "record_write" in status["reason"]
    new = _events(sup.run.root)[mark:]
    faults = [e for e in new if _event_type(e) == "run.fault"]
    assert len(faults) == 1 and faults[0]["faultClass"] == "record_write"
    assert built == []
    assert not [e for e in new if _event_type(e) in (
        "iteration", "iteration.start", "phase", "task.status")]
    assert list(mount.iterdir()) == []
    assert (legacy / "tasks.json").read_bytes() == source
    assert sup.run.tasks_file.read_bytes() == view
    assert os.stat(legacy).st_mode & 0o777 == 0o500
    assert status.get("approach") == before.get("approach")

    deny["on"] = False
    mark = len(_events(sup.run.root))
    assert amain() == 0
    assert len(built) == 1
    again = built[0]
    assert not legacy.exists()
    status = again.run.read_status()
    assert status["state"] == "succeeded" and status.get("faultClass") is None
    assert status.get("approach") == before.get("approach")
    new = _events(sup.run.root)[mark:]
    assert not [e for e in new if _event_type(e) == "run.fault"]
    assert "planning" not in again.runner.phases_seen
    assert again.runner.phases_seen.count("worker") >= 1
    assert len(sup._polls.calls) == polled
    final = _m(json.loads((mount / "tasks.json").read_text()))
    assert final["status"] == "completed"
    assert final["deferralTimedOut"]["deadlineAt"] == _at(60)
    assert "deferredCondition" not in final and "deferredUntil" not in final
    assert not _events(again.run.root, "task.deferral_released")


def _peek(path: Path, real_chmod, name: str) -> bytes:
    """`path/name` read through whatever mode `path` is left in; the mode is
    put back exactly as it was."""
    mode = os.stat(path).st_mode & 0o777
    real_chmod(path, 0o700)
    try:
        return (path / name).read_bytes()
    finally:
        real_chmod(path, mode)


@pytest.mark.parametrize("mode,error", [
    (0o500, PermissionError(1, "chmod refused")),
    (0o000, PermissionError(13, "chmod refused")),
    (0o000, OSError(30, "read-only file system"))],
    ids=["mode-0500-eperm", "mode-000-eacces", "mode-000-erofs"])
def test_a_denied_reassertion_without_a_record_mount_ends_startup_resumably(
        tmp_path, monkeypatch, mode, error):
    """The finding (cure-01-02-2): the same resumed 0.40 run dir, but this
    container has NO record mount, so the committed record lives in the
    run-dir record directory and startup's own re-assertion of that directory
    (chmod) is denied. The real entry point ends with the resumable
    record_write fault exactly as a mounted start does -- exit 1, state
    aborted, faultClass record_write, exactly one run.fault, no supervisor
    built (no planner), no plan written -- and not a bare PermissionError out
    of startup. The committed record and the public view are byte-for-byte
    unchanged, and once the repair is allowed the next start loads that
    record: its timeout, no further poll, the same approach, no planning.
    Beyond the finding: denials by errno (EPERM, EACCES, EROFS) and a
    directory left at mode 0500 or 000."""
    from ralphd.engine import privsep
    sup, legacy = _post_commit_timeout_fault(tmp_path, monkeypatch)
    assert privsep.task_record_dir() is None
    real_chmod = os.chmod
    polled = len(sup._polls.calls)
    source = _peek(legacy, real_chmod, "tasks.json")
    real_chmod(legacy, mode)
    view = sup.run.tasks_file.read_bytes()
    before = sup.run.read_status()
    built: list = []
    amain = _engine_entrypoint(tmp_path, monkeypatch, sup, built)
    deny = {"on": True, "refused": 0}

    def chmod(path, mode, *a, **kw):
        if deny["on"] and Path(path) == legacy:
            deny["refused"] += 1
            raise error
        return real_chmod(path, mode, *a, **kw)

    monkeypatch.setattr(os, "chmod", chmod)
    mark = len(_events(sup.run.root))

    assert amain() == 1
    assert deny["refused"] >= 1
    status = sup.run.read_status()
    assert (status["state"], status.get("faultClass"), status["verdict"]) == (
        "aborted", "record_write", "unverified")
    assert status["endedAt"] and "record_write" in status["reason"]
    assert status.get("approach") == before.get("approach")
    new = _events(sup.run.root)[mark:]
    faults = [e for e in new if _event_type(e) == "run.fault"]
    assert len(faults) == 1 and faults[0]["faultClass"] == "record_write"
    assert built == []
    assert not [e for e in new if _event_type(e) in (
        "iteration", "iteration.start", "phase", "task.status")]
    assert os.stat(legacy).st_mode & 0o777 == mode
    assert _peek(legacy, real_chmod, "tasks.json") == source
    assert sup.run.tasks_file.read_bytes() == view

    deny["on"] = False
    mark = len(_events(sup.run.root))
    assert amain() == 0
    assert len(built) == 1
    again = built[0]
    status = again.run.read_status()
    assert status["state"] == "succeeded" and status.get("faultClass") is None
    assert status.get("approach") == before.get("approach")
    new = _events(sup.run.root)[mark:]
    assert not [e for e in new if _event_type(e) == "run.fault"]
    assert "planning" not in again.runner.phases_seen
    assert again.runner.phases_seen.count("worker") >= 1
    assert len(sup._polls.calls) == polled
    final = _m(json.loads((legacy / "tasks.json").read_text()))
    assert final["status"] == "completed"
    assert final["deferralTimedOut"]["deadlineAt"] == _at(60)
    assert "deferredCondition" not in final and "deferredUntil" not in final
    assert not _events(again.run.root, "task.deferral_released")


def _deny_inspection(legacy: Path, kind: str, deny: dict):
    """Replacements for `os.stat`/`os.lstat` that refuse inspecting `legacy`
    itself while `deny["on"]`: "stat-eacces" refuses every stat of it (the
    finding's probe), "lstat-eperm" only the ones that do not follow a link,
    "follow-eio" only the ones that do. Every other path is the real call."""
    real_stat, real_lstat = os.stat, os.lstat
    errors = {"stat-eacces": PermissionError(13, "stat refused"),
              "lstat-eperm": PermissionError(1, "lstat refused"),
              "follow-eio": OSError(5, "input/output error")}

    def hit(path, follow: bool) -> bool:
        if not deny["on"] or not isinstance(path, (str, os.PathLike)):
            return False
        if Path(path) != legacy:
            return False
        return (kind == "stat-eacces" or (kind == "lstat-eperm" and not follow)
                or (kind == "follow-eio" and follow))

    def fake_stat(path, *a, follow_symlinks=True, **kw):
        if hit(path, follow_symlinks):
            deny["refused"] += 1
            raise errors[kind]
        return real_stat(path, *a, follow_symlinks=follow_symlinks, **kw)

    def fake_lstat(path, *a, **kw):
        if hit(path, False):
            deny["refused"] += 1
            raise errors[kind]
        return real_lstat(path, *a, **kw)

    return fake_stat, fake_lstat


@pytest.mark.parametrize("mounted,kind", [
    (False, "stat-eacces"), (True, "stat-eacces"),
    (False, "lstat-eperm"), (True, "lstat-eperm"),
    (False, "follow-eio"), (True, "follow-eio")],
    ids=["no-mount-stat-eacces", "mount-stat-eacces",
         "no-mount-lstat-eperm", "mount-lstat-eperm",
         "no-mount-follow-eio", "mount-follow-eio"])
def test_an_uninspectable_record_directory_ends_startup_with_record_write(
        tmp_path, monkeypatch, mounted, kind):
    """The finding (cure-01-02-2's verifier): only the stat of the existing
    authoritative record directory is denied (EACCES), the directory itself
    left as the post-commit fault left it. Without a record mount the check
    of that directory ran outside the fault handler, so a bare PermissionError
    escaped startup with status still `starting` and no run.fault. Through
    the real entry point, with or without a mount, startup now ends exit 1,
    aborted, faultClass record_write, exactly one run.fault, no supervisor
    built, neither copy changed -- and once the denial clears, the next
    start loads the committed record (its timeout, no further poll) on the
    same approach without planning.
    Beyond the finding: the denial is EPERM on the inspections that do not
    follow a link (`lstat`), or EIO on the ones that do (`stat`) -- any
    directory this start cannot inspect is one it cannot re-assert."""
    from ralphd.engine import privsep
    sup, legacy = _post_commit_timeout_fault(tmp_path, monkeypatch)
    mount = _mount(tmp_path, monkeypatch) if mounted else None
    assert (privsep.task_record_dir() is None) is (not mounted)
    real_chmod = os.chmod
    polled = len(sup._polls.calls)
    source = _peek(legacy, real_chmod, "tasks.json")
    mode = os.stat(legacy).st_mode & 0o777
    view = sup.run.tasks_file.read_bytes()
    before = sup.run.read_status()
    built: list = []
    amain = _engine_entrypoint(tmp_path, monkeypatch, sup, built)
    deny = {"on": True, "refused": 0}
    fake_stat, fake_lstat = _deny_inspection(legacy, kind, deny)
    monkeypatch.setattr(os, "stat", fake_stat)
    monkeypatch.setattr(os, "lstat", fake_lstat)
    mark = len(_events(sup.run.root))

    assert amain() == 1
    deny["on"] = False
    assert deny["refused"] >= 1
    status = sup.run.read_status()
    assert (status["state"], status.get("faultClass"), status["verdict"]) == (
        "aborted", "record_write", "unverified")
    assert status["endedAt"] and "record_write" in status["reason"]
    assert status.get("approach") == before.get("approach")
    new = _events(sup.run.root)[mark:]
    faults = [e for e in new if _event_type(e) == "run.fault"]
    assert len(faults) == 1 and faults[0]["faultClass"] == "record_write"
    assert built == []
    assert not [e for e in new if _event_type(e) in (
        "iteration", "iteration.start", "phase", "task.status")]
    if mount is not None:
        assert list(mount.iterdir()) == []
    if kind != "follow-eio":
        # Nothing could be looked at, so nothing was changed -- not even the
        # directory's own mode.
        assert os.stat(legacy).st_mode & 0o777 == mode
    assert _peek(legacy, real_chmod, "tasks.json") == source
    assert sup.run.tasks_file.read_bytes() == view

    mark = len(_events(sup.run.root))
    assert amain() == 0
    assert len(built) == 1
    again = built[0]
    status = again.run.read_status()
    assert status["state"] == "succeeded" and status.get("faultClass") is None
    assert status.get("approach") == before.get("approach")
    new = _events(sup.run.root)[mark:]
    assert not [e for e in new if _event_type(e) == "run.fault"]
    assert "planning" not in again.runner.phases_seen
    assert again.runner.phases_seen.count("worker") >= 1
    assert len(sup._polls.calls) == polled
    record = (mount if mount is not None else legacy) / "tasks.json"
    if mount is not None:
        assert not legacy.exists()
    final = _m(json.loads(record.read_text()))
    assert final["status"] == "completed"
    assert final["deferralTimedOut"]["deadlineAt"] == _at(60)
    assert "deferredCondition" not in final and "deferredUntil" not in final
    assert not _events(again.run.root, "task.deferral_released")


def test_a_denied_reassertion_without_a_mount_touches_neither_copy(
        tmp_path, monkeypatch):
    """Beyond the finding, at the helper: with no record mount, the startup
    re-assertion's denial is the resumable record_write fault naming the
    record directory's record, and nothing but that directory's own mode is
    in play -- both copies stay byte-for-byte as they were."""
    from ralphd.engine import privsep
    root = tmp_path / "run"
    legacy = root / ".tasks-protected"
    legacy.mkdir(parents=True)
    atomic_write_json(legacy / "tasks.json",
                      {"version": 1, "tasks": _tasks(M, FIX)})
    atomic_write_json(root / "tasks.json", {"version": 1, "tasks": _tasks(M)})
    source = (legacy / "tasks.json").read_bytes()
    view = (root / "tasks.json").read_bytes()
    os.chmod(legacy, 0o500)
    monkeypatch.delenv(privsep.TASK_RECORD_DIR_ENV, raising=False)
    monkeypatch.setattr(privsep, "DEFAULT_TASK_RECORD_DIR",
                        tmp_path / "no-such-mount")
    real = privsep._repair_protected_tasks_dir

    def refuse(path):
        raise PermissionError(1, "chmod refused", str(path))

    monkeypatch.setattr(privsep, "_repair_protected_tasks_dir", refuse)
    with pytest.raises(privsep.RecordWriteFault) as raised:
        _engine_start(root)
    assert raised.value.FAULT_CLASS == "record_write"
    assert raised.value.path == legacy / "tasks.json"
    assert isinstance(raised.value.cause, PermissionError)
    assert (legacy / "tasks.json").read_bytes() == source
    assert (root / "tasks.json").read_bytes() == view
    monkeypatch.setattr(privsep, "_repair_protected_tasks_dir", real)
    _engine_start(root)
    assert os.stat(legacy).st_mode & 0o777 == 0o700
    assert (legacy / "tasks.json").read_bytes() == source


def _fake_uid_boundary(monkeypatch, legacy: Path, denial: str, deny: dict):
    """A fake uid boundary (no root needed): `separated()` is True, the agent
    is this process's own uid, `setresuid` is a no-op, and a chown to root is
    recorded instead of performed (a chown to the agent's own uid is real).
    While `deny["on"]`, `legacy` refuses `denial`: "chown-eperm" (the
    verifier's probe: its repair's chown to root), "chmod-eacces" (its
    repair's chmod) or "stat-eacces" (every stat of it). Returns the list of
    (path, uid) every chown was asked for."""
    from ralphd.engine import privsep
    from types import SimpleNamespace
    uid, gid = os.getuid(), os.getgid()
    chowns: list[tuple[Path, int]] = []
    real_chown, real_chmod = os.chown, os.chmod
    monkeypatch.setattr(privsep, "separated", lambda: True)
    monkeypatch.setattr(privsep, "agent_identity",
                        lambda: SimpleNamespace(name="agent", uid=uid,
                                                gid=gid))
    monkeypatch.setattr(os, "setresuid", lambda r, e, s: None)

    def chown(path, u, g, *a, **kw):
        chowns.append((Path(path), u))
        if deny["on"] and denial == "chown-eperm" and Path(path) == legacy:
            deny["refused"] += 1
            raise PermissionError(1, "chown refused", str(path))
        if u == 0:
            return None
        return real_chown(path, u, g, *a, **kw)

    def chmod(path, mode, *a, **kw):
        if deny["on"] and denial == "chmod-eacces" and Path(path) == legacy:
            deny["refused"] += 1
            raise PermissionError(13, "chmod refused", str(path))
        return real_chmod(path, mode, *a, **kw)

    monkeypatch.setattr(os, "chown", chown)
    monkeypatch.setattr(os, "chmod", chmod)
    if denial == "stat-eacces":
        fake_stat, fake_lstat = _deny_inspection(legacy, "stat-eacces", deny)
        monkeypatch.setattr(os, "stat", fake_stat)
        monkeypatch.setattr(os, "lstat", fake_lstat)
    return chowns


@pytest.mark.parametrize("mounted,denial", [
    (False, "chown-eperm"), (False, "stat-eacces"), (False, "chmod-eacces"),
    (True, "chown-eperm"), (True, "stat-eacces"), (True, "chmod-eacces")],
    ids=["no-mount-chown-eperm", "no-mount-stat-eacces",
         "no-mount-chmod-eacces", "mount-chown-eperm", "mount-stat-eacces",
         "mount-chmod-eacces"])
def test_a_blocked_start_under_the_uid_boundary_leaves_the_record_untouched(
        tmp_path, monkeypatch, mounted, denial):
    """The finding (cure-01-02-2's verifier, at b28ff9eea): under a fake uid
    boundary, with no record mount, a start whose re-assertion of the record
    directory is denied recorded the record_write fault -- but its fault
    cleanup then handed the record's directory back to the agent: the record
    chowned to the agent and widened 0600 -> 0644, the directory 0700 ->
    0755. With the directory's stat denied, that cleanup's own check raised a
    bare PermissionError out of the real entry point after the fault was
    recorded. The mounted start did neither.

    Through the real entry point, with or without a mount, the blocked start
    now returns exit 1 (no exception), aborted, faultClass record_write,
    exactly one run.fault, no supervisor built; the committed record keeps
    its bytes, its mode (0600) and its directory's mode (0700), nothing is
    chowned to the agent inside that directory, and the view is unchanged.
    Only an EMPTY record mount is handed back to the agent. Once the denial
    clears, the next start (still under the boundary) loads that record on
    the same approach without planning.
    Beyond the finding: a denied chmod (EACCES) in place of the chown, and the
    mounted counterpart of every denial."""
    sup, legacy = _post_commit_timeout_fault(tmp_path, monkeypatch)
    mount = _mount(tmp_path, monkeypatch) if mounted else None
    real_chmod = os.chmod
    real_chmod(legacy, 0o700)
    real_chmod(legacy / "tasks.json", 0o600)
    source = (legacy / "tasks.json").read_bytes()
    view = sup.run.tasks_file.read_bytes()
    polled = len(sup._polls.calls)
    before = sup.run.read_status()
    built: list = []
    amain = _engine_entrypoint(tmp_path, monkeypatch, sup, built)
    deny = {"on": True, "refused": 0}
    agent = os.getuid()
    chowns = _fake_uid_boundary(monkeypatch, legacy, denial, deny)
    mark = len(_events(sup.run.root))

    assert amain() == 1
    deny["on"] = False
    assert deny["refused"] >= 1
    status = sup.run.read_status()
    assert (status["state"], status.get("faultClass"), status["verdict"]) == (
        "aborted", "record_write", "unverified")
    assert status["endedAt"] and "record_write" in status["reason"]
    assert status.get("approach") == before.get("approach")
    new = _events(sup.run.root)[mark:]
    faults = [e for e in new if _event_type(e) == "run.fault"]
    assert len(faults) == 1 and faults[0]["faultClass"] == "record_write"
    assert built == []
    assert not [e for e in new if _event_type(e) in (
        "iteration", "iteration.start", "phase", "task.status")]
    assert os.stat(legacy).st_mode & 0o777 == 0o700
    assert os.stat(legacy / "tasks.json").st_mode & 0o777 == 0o600
    assert (legacy / "tasks.json").read_bytes() == source
    assert sup.run.tasks_file.read_bytes() == view
    assert not [p for p, u in chowns if u == agent and (
        p == legacy or legacy in p.parents)]
    if mount is not None:
        assert list(mount.iterdir()) == []
        assert (mount, agent) in chowns
        assert os.stat(mount).st_mode & 0o777 == 0o755

    mark = len(_events(sup.run.root))
    assert amain() == 0
    assert len(built) == 1
    again = built[0]
    status = again.run.read_status()
    assert status["state"] == "succeeded" and status.get("faultClass") is None
    assert status.get("approach") == before.get("approach")
    new = _events(sup.run.root)[mark:]
    assert not [e for e in new if _event_type(e) == "run.fault"]
    assert "planning" not in again.runner.phases_seen
    assert again.runner.phases_seen.count("worker") >= 1
    assert len(sup._polls.calls) == polled
    record = (mount if mount is not None else legacy) / "tasks.json"
    final = _m(json.loads(record.read_text()))
    assert final["status"] == "completed"
    assert final["deferralTimedOut"]["deadlineAt"] == _at(60)
    assert "deferredCondition" not in final and "deferredUntil" not in final


_ORIGINAL_GID = 4242


def _virtual_record_dir_owner(monkeypatch, legacy: Path, *, denial: str,
                              refuse_restore: bool = False,
                              flaky: dict | None = None) -> dict:
    """A fake uid boundary whose record directory's owner is observable: its
    owner starts as (this uid, a group no real chown could reach), a chown
    changes the owner this process then sees through `os.stat`/`os.lstat`
    (nothing real is chowned), and the directory refuses, per `denial`:
    "chmod-after-chown" -- the chmod to 0700 once the chown to root landed
    (the verifier's first probe), or "stat-after-chmod" -- every following
    stat of it once that chmod landed (its second probe). With
    `refuse_restore` the directory also refuses every chmod and chown that
    would put its original metadata back. `flaky` maps "chown", "chmod" or
    "lstat" to errnos the directory raises, once each in order, on the
    calls that put its original metadata back (for "lstat": every look at
    it once the re-assertion was refused) -- a transient refusal, not a
    standing one. Returns the shared state."""
    from ralphd.engine import privsep
    from types import SimpleNamespace
    uid, gid = os.getuid(), os.getgid()
    state = {"owner": (uid, _ORIGINAL_GID), "armed": True, "refused": 0,
             "chmods": [], "chowns": [], "transient": 0}
    pending = {k: list(v) for k, v in (flaky or {}).items()}

    def transient(kind, path):
        if state["armed"] and pending.get(kind):
            state["transient"] += 1
            code = pending[kind].pop(0)
            raise OSError(code, os.strerror(code), str(path))
    real_stat, real_lstat, real_chmod = os.stat, os.lstat, os.chmod
    monkeypatch.setattr(privsep, "separated", lambda: True)
    monkeypatch.setattr(privsep, "agent_identity",
                        lambda: SimpleNamespace(name="agent", uid=uid,
                                                gid=gid))
    monkeypatch.setattr(os, "setresuid", lambda r, e, s: None)

    def refuse(code, what, path):
        state["refused"] += 1
        raise PermissionError(code, what, str(path))

    def chown(path, u, g, *a, **kw):
        if Path(path) != legacy:
            return None
        state["chowns"].append((u, g))
        if state["armed"] and refuse_restore and (u, g) == (uid, _ORIGINAL_GID):
            refuse(1, "chown refused", path)
        if (u, g) == (uid, _ORIGINAL_GID):
            transient("chown", path)
        state["owner"] = (u, g)

    def chmod(path, mode, *a, **kw):
        if Path(path) == legacy:
            state["chmods"].append(mode)
            if state["armed"] and denial == "chmod-after-chown" and (
                    mode == 0o700 or refuse_restore):
                refuse(13, "chmod refused", path)
            if state["armed"] and refuse_restore and mode != 0o700:
                refuse(13, "chmod refused", path)
            if mode != 0o700:
                transient("chmod", path)
        real_chmod(path, mode, *a, **kw)
        if (Path(path) == legacy and mode == 0o700
                and denial == "stat-after-chmod"):
            state["chmodded"] = True

    def owned(result, path):
        if Path(path) != legacy:
            return result
        fields = list(result)
        fields[4], fields[5] = state["owner"]
        return os.stat_result(fields)

    def stat_(path, *a, **kw):
        if (state["armed"] and state.get("chmodded")
                and isinstance(path, (str, os.PathLike))
                and Path(path) == legacy):
            refuse(13, "stat refused", path)
        return owned(real_stat(path, *a, **kw), path)

    def lstat(path, *a, **kw):
        if (state["refused"] and isinstance(path, (str, os.PathLike))
                and Path(path) == legacy):
            transient("lstat", path)
        return owned(real_lstat(path, *a, **kw), path)

    monkeypatch.setattr(os, "chown", chown)
    monkeypatch.setattr(os, "chmod", chmod)
    monkeypatch.setattr(os, "stat", stat_)
    monkeypatch.setattr(os, "lstat", lstat)
    return state


@pytest.mark.parametrize("original_mode", [0o500, 0o750],
                         ids=["mode-0500", "mode-0750"])
@pytest.mark.parametrize("denial", ["chmod-after-chown", "stat-after-chmod"])
def test_a_failed_startup_reassertion_restores_the_directory_metadata(
        tmp_path, monkeypatch, denial, original_mode):
    """The finding (cure-01-02-2's verifier, at 033bf0024): with no record
    mount, a start whose re-assertion fails halfway left what had already
    landed -- a denied chmod after the chown left the group changed, a
    refused verification stat after the chmod left mode 0700 where 0500 had
    been.

    Through the real entry point the start ends exit 1, aborted, faultClass
    record_write, exactly one run.fault, no supervisor, and the directory has
    its original owner, group and mode again; both task files are byte for
    byte as they were. After the denial clears the next start (same
    boundary) re-asserts the directory root-owned 0700, loads the original
    record and finishes the same approach without planning.
    Beyond the finding: a second original mode (0750), and the restored
    directory is the one the repaired start then pins."""
    sup, legacy = _post_commit_timeout_fault(tmp_path, monkeypatch)
    real_chmod = os.chmod
    real_chmod(legacy, 0o700)
    real_chmod(legacy / "tasks.json", 0o600)
    real_chmod(legacy, original_mode)
    source = (legacy / "tasks.json").read_bytes()
    view = sup.run.tasks_file.read_bytes()
    polled = len(sup._polls.calls)
    before = sup.run.read_status()
    built: list = []
    amain = _engine_entrypoint(tmp_path, monkeypatch, sup, built)
    state = _virtual_record_dir_owner(monkeypatch, legacy, denial=denial)
    original = state["owner"]
    mark = len(_events(sup.run.root))

    assert amain() == 1
    state["armed"] = False
    assert state["refused"] >= 1
    assert state["owner"] == original
    assert os.stat(legacy).st_mode & 0o777 == original_mode
    assert (legacy / "tasks.json").read_bytes() == source
    assert sup.run.tasks_file.read_bytes() == view
    status = sup.run.read_status()
    assert (status["state"], status.get("faultClass"), status["verdict"]) == (
        "aborted", "record_write", "unverified")
    assert status.get("approach") == before.get("approach")
    new = _events(sup.run.root)[mark:]
    faults = [e for e in new if _event_type(e) == "run.fault"]
    assert len(faults) == 1 and faults[0]["faultClass"] == "record_write"
    assert built == []
    assert not [e for e in new if _event_type(e) in (
        "iteration", "iteration.start", "phase", "task.status")]

    mark = len(_events(sup.run.root))
    pinned = len(state["chowns"])
    assert amain() == 0
    assert len(built) == 1
    again = built[0]
    status = again.run.read_status()
    assert status["state"] == "succeeded" and status.get("faultClass") is None
    assert status.get("approach") == before.get("approach")
    assert not [e for e in _events(again.run.root)[mark:]
                if _event_type(e) == "run.fault"]
    assert "planning" not in again.runner.phases_seen
    assert len(sup._polls.calls) == polled
    assert state["chowns"][pinned] == (0, 0)   # re-asserted root-owned
    final = _m(json.loads((legacy / "tasks.json").read_text()))
    assert final["status"] == "completed"
    assert final["deferralTimedOut"]["deadlineAt"] == _at(60)


@pytest.mark.parametrize("denial", ["chmod-after-chown", "stat-after-chmod"])
def test_a_restore_that_is_itself_refused_still_ends_with_one_fault(
        tmp_path, monkeypatch, denial):
    """Beyond the finding: when the directory also refuses having its
    original metadata put back, the start still ends with exactly one
    resumable record_write fault (no bare PermissionError out of the entry
    point, no second fault), and nothing in either task file changes."""
    sup, legacy = _post_commit_timeout_fault(tmp_path, monkeypatch)
    real_chmod = os.chmod
    real_chmod(legacy, 0o700)
    real_chmod(legacy / "tasks.json", 0o600)
    real_chmod(legacy, 0o500)
    source = (legacy / "tasks.json").read_bytes()
    view = sup.run.tasks_file.read_bytes()
    built: list = []
    amain = _engine_entrypoint(tmp_path, monkeypatch, sup, built)
    state = _virtual_record_dir_owner(monkeypatch, legacy, denial=denial,
                                      refuse_restore=True)
    mark = len(_events(sup.run.root))

    assert amain() == 1
    state["armed"] = False
    status = sup.run.read_status()
    assert (status["state"], status.get("faultClass")) == (
        "aborted", "record_write")
    faults = [e for e in _events(sup.run.root)[mark:]
              if _event_type(e) == "run.fault"]
    assert len(faults) == 1 and built == []
    assert (legacy / "tasks.json").read_bytes() == source
    assert sup.run.tasks_file.read_bytes() == view


@pytest.mark.parametrize("denial,flaky", [
    ("chmod-after-chown", {"chown": [errno.EAGAIN]}),
    ("stat-after-chmod", {"chmod": [errno.EINTR]}),
    ("chmod-after-chown", {"lstat": [errno.EIO],
                           "chown": [errno.EAGAIN, errno.EBUSY]}),
    ("stat-after-chmod", {"chown": [errno.EAGAIN], "chmod": [errno.EAGAIN]}),
], ids=["finding-chown-eagain-once", "chmod-eintr-once",
        "look-and-chown-refused-twice", "chown-and-chmod-refused-once"])
def test_a_restore_refused_once_is_retried_until_the_metadata_reads_back(
        tmp_path, monkeypatch, denial, flaky):
    """The finding (cure-01-01-9's verifier, at ded5fa785): with no record
    mount, the chown to root landed, the repair's chmod was denied, and the
    first rollback chown met a one-time EAGAIN; the restore logged it and
    gave up, so the start ended with the directory owned 0:0 instead of its
    original owner -- although a second restore would have succeeded.

    Through the real entry point, a restore whose chown, chmod or look at
    the directory is refused transiently is re-applied until the directory
    reads back with its original owner, group and mode; the start still
    ends with exactly one resumable record_write fault, no supervisor, and
    both task files byte for byte as they were; the repaired start then
    re-asserts the directory and finishes the same approach.
    Beyond the finding: a transient chmod refusal after a refused
    verification stat, a refused look at the directory plus two refused
    chowns, and both restores refused once on the same pass."""
    sup, legacy = _post_commit_timeout_fault(tmp_path, monkeypatch)
    real_chmod = os.chmod
    real_chmod(legacy, 0o700)
    real_chmod(legacy / "tasks.json", 0o600)
    real_chmod(legacy, 0o500)
    source = (legacy / "tasks.json").read_bytes()
    view = sup.run.tasks_file.read_bytes()
    before = sup.run.read_status()
    built: list = []
    amain = _engine_entrypoint(tmp_path, monkeypatch, sup, built)
    state = _virtual_record_dir_owner(monkeypatch, legacy, denial=denial,
                                      flaky=flaky)
    original = state["owner"]
    mark = len(_events(sup.run.root))

    assert amain() == 1
    assert state["transient"] == sum(len(v) for v in flaky.values())
    state["armed"] = False
    assert state["owner"] == original
    assert os.stat(legacy).st_mode & 0o777 == 0o500
    assert (legacy / "tasks.json").read_bytes() == source
    assert sup.run.tasks_file.read_bytes() == view
    status = sup.run.read_status()
    assert (status["state"], status.get("faultClass")) == (
        "aborted", "record_write")
    assert status.get("approach") == before.get("approach")
    faults = [e for e in _events(sup.run.root)[mark:]
              if _event_type(e) == "run.fault"]
    assert len(faults) == 1 and faults[0]["faultClass"] == "record_write"
    assert built == []

    pinned = len(state["chowns"])
    assert amain() == 0
    assert len(built) == 1
    again = built[0]
    status = again.run.read_status()
    assert status["state"] == "succeeded" and status.get("faultClass") is None
    assert status.get("approach") == before.get("approach")
    assert "planning" not in again.runner.phases_seen
    assert state["chowns"][pinned] == (0, 0)   # re-asserted root-owned
    final = _m(json.loads((legacy / "tasks.json").read_text()))
    assert final["status"] == "completed"


def _fake_credentials(monkeypatch, state: dict, drops: list) -> dict:
    """A fake privilege layer with live credentials: `os.getresuid` reports
    what `os.setresuid` last set (resting at the separated shape: real and
    saved root, effective the agent's), so the real `privsep.separated()`
    answers from them. Once the re-assertion has chowned the record
    directory, each drop back to the agent uid takes the next errno from
    `drops` (None: let it through) and is refused with it, leaving the
    credentials exactly as they were, as the kernel does -- or, for a
    ("landed", errno) entry, reporting the errno after the drop took
    effect."""
    from ralphd.engine import privsep
    agent = privsep.agent_identity().uid
    creds = {"ids": (0, agent, 0), "refused": 0}
    pending = list(drops)

    def setresuid(r, e, s):
        if (e == agent and state["armed"] and state["chowns"] and pending):
            code = pending.pop(0)
            if isinstance(code, tuple):   # ("landed", errno)
                creds["ids"] = (r, e, s)
                code = code[1]
            if code is not None:
                creds["refused"] += 1
                raise OSError(code, os.strerror(code))
        creds["ids"] = (r, e, s)

    monkeypatch.setattr(os, "setresuid", setresuid)
    monkeypatch.setattr(os, "getresuid", lambda: creds["ids"])
    monkeypatch.setattr(privsep, "separated", lambda: (
        creds["ids"][0] == 0 and creds["ids"][2] == 0
        and creds["ids"][1] == agent))
    creds["agent"] = agent
    return creds


@pytest.mark.parametrize("denial,drops,dropped", [
    ("none", [errno.EAGAIN], True),
    ("none", [errno.EAGAIN, errno.EAGAIN], True),
    ("chmod-after-chown", [errno.EAGAIN], True),
    ("stat-after-chmod", [errno.EINTR, errno.EAGAIN], True),
    ("none", [errno.EPERM] * 8, False),
    ("none", [("landed", errno.EINTR)], True),
], ids=["finding-drop-eagain-once", "drop-and-redrop-refused",
        "chmod-denied-then-drop-refused", "stat-refused-then-drops-refused",
        "drop-refused-for-good", "drop-reported-failed-after-it-landed"])
def test_a_refused_privilege_drop_still_restores_the_directory(
        tmp_path, monkeypatch, denial, drops, dropped):
    """The finding (cure-01-01-9's verifier, at 2f6e463ec): with no record
    mount, the re-assertion's chown and chmod landed, then the drop back to
    the agent uid that closes the privileged window met a one-time EAGAIN.
    The start ended with one record_write fault, but the directory stayed
    0:0 mode 0700 instead of its original owner, group and mode 01750: the
    error rose outside the rollback.

    Through the real entry point, with live fake credentials, a refused
    drop after the repair started is part of the failed re-assertion: the
    directory gets its original owner, group and mode (setgid and sticky
    bits included) back, both task files are byte for byte as they were,
    the start ends with exactly one resumable record_write fault before any
    supervisor, and the engine is left at the agent uid again (real and
    saved root) whenever a re-applied drop is let through. The repaired
    start then re-asserts the directory and finishes the same approach.
    Beyond the finding: the first re-applied drop refused too, a refused
    drop after a denied chmod or a refused verification stat (restored
    inside the window), and a drop refused every time (the directory is
    still restored and the start still ends with one fault), and a drop
    reported failed after it took effect (the restore borrows a window of
    its own)."""
    sup, legacy = _post_commit_timeout_fault(tmp_path, monkeypatch)
    real_chmod = os.chmod
    real_chmod(legacy, 0o700)
    real_chmod(legacy / "tasks.json", 0o600)
    real_chmod(legacy, 0o1750)
    original_mode = stat.S_IMODE(os.stat(legacy).st_mode)
    source = (legacy / "tasks.json").read_bytes()
    view = sup.run.tasks_file.read_bytes()
    before = sup.run.read_status()
    built: list = []
    amain = _engine_entrypoint(tmp_path, monkeypatch, sup, built)
    state = _virtual_record_dir_owner(monkeypatch, legacy, denial=denial)
    creds = _fake_credentials(monkeypatch, state, drops)
    original = state["owner"]
    mark = len(_events(sup.run.root))

    assert amain() == 1
    assert creds["refused"] >= 1
    assert state["chowns"][0] == (0, 0)   # the repair did start
    resting = (0, creds["agent"], 0)
    assert (creds["ids"] == resting) is dropped
    state["armed"] = False
    assert state["owner"] == original
    assert stat.S_IMODE(os.stat(legacy).st_mode) == original_mode
    assert (legacy / "tasks.json").read_bytes() == source
    assert sup.run.tasks_file.read_bytes() == view
    status = sup.run.read_status()
    assert (status["state"], status.get("faultClass")) == (
        "aborted", "record_write")
    assert status.get("approach") == before.get("approach")
    new = _events(sup.run.root)[mark:]
    faults = [e for e in new if _event_type(e) == "run.fault"]
    assert len(faults) == 1 and faults[0]["faultClass"] == "record_write"
    assert built == []
    assert not [e for e in new if _event_type(e) in (
        "iteration", "iteration.start", "phase", "task.status")]

    creds["ids"] = resting   # a fresh process starts separated again
    pinned = len(state["chowns"])
    assert amain() == 0
    assert creds["ids"] == resting
    assert len(built) == 1
    again = built[0]
    status = again.run.read_status()
    assert status["state"] == "succeeded" and status.get("faultClass") is None
    assert status.get("approach") == before.get("approach")
    assert "planning" not in again.runner.phases_seen
    assert state["chowns"][pinned] == (0, 0)   # re-asserted root-owned
    final = _m(json.loads((legacy / "tasks.json").read_text()))
    assert final["status"] == "completed"


def test_a_denied_reassertion_helper_restores_before_it_raises(
        tmp_path, monkeypatch):
    """Beyond the finding, at the helper: the repair's chown to root lands,
    its chmod is denied, and `migrate_task_record` raises the fault naming
    the record only after the directory has its original owner, group and
    mode back."""
    from ralphd.engine import privsep
    root = tmp_path / "run"
    legacy = root / ".tasks-protected"
    legacy.mkdir(parents=True)
    atomic_write_json(legacy / "tasks.json",
                      {"version": 1, "tasks": _tasks(M, FIX)})
    atomic_write_json(root / "tasks.json", {"version": 1, "tasks": _tasks(M)})
    os.chmod(legacy / "tasks.json", 0o600)
    os.chmod(legacy, 0o500)
    monkeypatch.delenv(privsep.TASK_RECORD_DIR_ENV, raising=False)
    monkeypatch.setattr(privsep, "DEFAULT_TASK_RECORD_DIR",
                        tmp_path / "no-such-mount")
    state = _virtual_record_dir_owner(monkeypatch, legacy,
                                      denial="chmod-after-chown")
    original = state["owner"]
    with pytest.raises(privsep.RecordWriteFault) as raised:
        _engine_start(root)
    assert raised.value.path == legacy / "tasks.json"
    assert isinstance(raised.value.cause, PermissionError)
    assert state["chowns"][0] == (0, 0) and state["owner"] == original
    assert os.stat(legacy).st_mode & 0o777 == 0o500
    state["armed"] = False
    _engine_start(root)
    assert state["owner"] == (0, 0)
    assert os.stat(legacy).st_mode & 0o777 == 0o700


@pytest.mark.parametrize("layout", ["no-mount", "mount-holding-a-record",
                                    "uninspectable-mount", "empty-mount"])
def test_the_blocked_start_release_hands_back_only_an_empty_mount(
        tmp_path, monkeypatch, layout):
    """Beyond the finding, at the release a blocked start runs: a directory
    that holds the committed record -- the run-dir record directory with no
    mount, or a mount that still holds a record -- keeps its owner and both
    modes, and a mount that cannot be inspected is left alone without an
    error; only an empty mount is handed back to the agent (0755)."""
    from ralphd.engine import privsep
    root = tmp_path / "run"
    legacy = root / ".tasks-protected"
    legacy.mkdir(parents=True)
    atomic_write_json(legacy / "tasks.json",
                      {"version": 1, "tasks": _tasks(M, FIX)})
    os.chmod(legacy / "tasks.json", 0o600)
    os.chmod(legacy, 0o700)
    monkeypatch.delenv(privsep.TASK_RECORD_DIR_ENV, raising=False)
    monkeypatch.setattr(privsep, "DEFAULT_TASK_RECORD_DIR",
                        tmp_path / "no-such-mount")
    held = legacy
    if layout != "no-mount":
        mount = _mount(tmp_path, monkeypatch)
        os.chmod(mount, 0o700)
        if layout == "mount-holding-a-record":
            atomic_write_json(mount / "tasks.json",
                              {"version": 1, "tasks": _tasks(M)})
            os.chmod(mount / "tasks.json", 0o600)
            held = mount
    deny = {"on": layout == "uninspectable-mount", "refused": 0}
    chowns = _fake_uid_boundary(
        monkeypatch, tmp_path / "record-mount", "stat-eacces", deny)
    real_iterdir = Path.iterdir

    def iterdir(self):
        if deny["on"] and self == tmp_path / "record-mount":
            deny["refused"] += 1
            raise PermissionError(13, "listing refused", str(self))
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    privsep.release_unseeded_record_mount(RunDir(root))
    deny["on"] = False
    for d in {legacy, held}:
        assert os.stat(d).st_mode & 0o777 == 0o700
        assert os.stat(d / "tasks.json").st_mode & 0o777 == 0o600
    if layout == "empty-mount":
        assert chowns == [(tmp_path / "record-mount", os.getuid())]
        assert os.stat(tmp_path / "record-mount").st_mode & 0o777 == 0o755
    else:
        assert chowns == []
    if layout == "uninspectable-mount":
        assert deny["refused"] >= 1
        assert os.stat(tmp_path / "record-mount").st_mode & 0o777 == 0o700


def test_the_shutdown_release_of_an_uninspectable_directory_does_not_raise(
        tmp_path, monkeypatch):
    """Beyond the finding: the shutdown funnel's own release
    (`release_protected_tasks_dir`) of a record directory whose stat is
    denied logs and returns -- never a bare PermissionError out of the
    engine's exit -- and changes nothing."""
    from ralphd.engine import privsep
    root = tmp_path / "run"
    legacy = root / ".tasks-protected"
    legacy.mkdir(parents=True)
    atomic_write_json(legacy / "tasks.json",
                      {"version": 1, "tasks": _tasks(M, FIX)})
    os.chmod(legacy / "tasks.json", 0o600)
    os.chmod(legacy, 0o700)
    monkeypatch.delenv(privsep.TASK_RECORD_DIR_ENV, raising=False)
    monkeypatch.setattr(privsep, "DEFAULT_TASK_RECORD_DIR",
                        tmp_path / "no-such-mount")
    deny = {"on": True, "refused": 0}
    chowns = _fake_uid_boundary(monkeypatch, legacy, "stat-eacces", deny)
    privsep.release_protected_tasks_dir(RunDir(root))
    deny["on"] = False
    assert deny["refused"] >= 1
    assert chowns == []
    assert os.stat(legacy).st_mode & 0o777 == 0o700
    assert os.stat(legacy / "tasks.json").st_mode & 0o777 == 0o600


def test_a_start_without_a_mount_or_a_record_directory_is_not_a_fault(
        tmp_path, monkeypatch):
    """Beyond the finding: a fresh run dir (no record directory to
    re-assert) and a resumed one whose directory repairs cleanly both start
    without the fault -- only a denied re-assertion ends the start."""
    from ralphd.engine import privsep
    monkeypatch.delenv(privsep.TASK_RECORD_DIR_ENV, raising=False)
    monkeypatch.setattr(privsep, "DEFAULT_TASK_RECORD_DIR",
                        tmp_path / "no-such-mount")
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    _engine_start(fresh)
    assert not (fresh / ".tasks-protected").exists()
    resumed = tmp_path / "resumed"
    (resumed / ".tasks-protected").mkdir(parents=True)
    os.chmod(resumed / ".tasks-protected", 0o500)
    _engine_start(resumed)
    assert os.stat(resumed / ".tasks-protected").st_mode & 0o777 == 0o700


@pytest.mark.parametrize("mode,record,error", [
    (0o100, "plan", PermissionError(13, "chmod refused")),
    (0o755, "plan", PermissionError(1, "chown refused")),
    (0o700, "plan", OSError(30, "read-only file system")),
    (0o100, "none", PermissionError(13, "chmod refused"))],
    ids=["searchable-only-0100", "readable-0755", "readable-erofs",
         "no-record-file-0100"])
def test_any_failed_legacy_repair_leaves_the_mount_unseeded(
        tmp_path, monkeypatch, mode, record, error):
    """Beyond the finding: the legacy repair fails while the record behind
    it can still be read (a mode-0100 directory is searchable; 0755/0700 are
    readable), or is not even there. A repair that failed vouches for
    nothing, so neither the legacy record nor the view seeds the mount, the
    view is not refreshed, the legacy directory stays -- and a later start
    whose repair succeeds migrates the committed record."""
    from ralphd.engine import privsep
    root = tmp_path / "run"
    legacy = root / ".tasks-protected"
    legacy.mkdir(parents=True)
    committed = {"version": 1, "tasks": _tasks(M, FIX)}
    if record == "plan":
        atomic_write_json(legacy / "tasks.json", committed)
    atomic_write_json(root / "tasks.json", {"version": 1, "tasks": _tasks(M)})
    view = (root / "tasks.json").read_bytes()
    os.chmod(legacy, mode)
    mount = _mount(tmp_path, monkeypatch)
    real = privsep._repair_protected_tasks_dir

    def refuse(path):
        if Path(path) == legacy:
            raise error
        real(path)

    monkeypatch.setattr(privsep, "_repair_protected_tasks_dir", refuse)
    _blocked_engine_start(root)
    assert not (mount / "tasks.json").exists()
    assert (root / "tasks.json").read_bytes() == view
    assert legacy.exists()
    assert os.stat(legacy).st_mode & 0o777 == mode
    monkeypatch.setattr(privsep, "_repair_protected_tasks_dir", real)
    _engine_start(root)
    seeded = json.loads((mount / "tasks.json").read_text())
    assert seeded == (committed if record == "plan"
                      else {"version": 1, "tasks": _tasks(M)})
    assert not legacy.exists()


@pytest.mark.parametrize("record", [
    '{"version": 1}', '{"version": 1, "tasks": null}', "[]",
    '{"version": 1, "tasks": {"001": {}}}', "DIR"],
    ids=["no-tasks-field", "null-tasks", "not-an-object", "tasks-not-a-list",
         "record-is-a-directory"])
def test_a_present_legacy_record_that_is_no_plan_is_not_absent(
        tmp_path, monkeypatch, record):
    """Beyond the finding: the legacy record exists and reads, but is not a
    task record (no `tasks` list), or the record path is a directory. That
    is present, not known absent: the stale view does not seed the mount and
    the legacy directory stays."""
    root = tmp_path / "run"
    legacy = root / ".tasks-protected"
    legacy.mkdir(parents=True)
    if record == "DIR":
        (legacy / "tasks.json").mkdir()
    else:
        (legacy / "tasks.json").write_text(record)
    atomic_write_json(root / "tasks.json", {"version": 1, "tasks": _tasks(M)})
    mount = _mount(tmp_path, monkeypatch)
    _blocked_engine_start(root)
    assert not (mount / "tasks.json").exists()
    assert legacy.exists()


@pytest.mark.parametrize("repairable", [True, False],
                         ids=["repaired", "repair-refused"])
def test_a_mount_record_that_cannot_be_ruled_out_is_never_overwritten(
        tmp_path, monkeypatch, repairable):
    """Beyond the finding: the mount already holds a record but its directory
    is mode 000, so the record cannot be seen. Startup repairs the mount and
    looks again; if the repair fails the record still is not known absent.
    Either way the legacy record does not overwrite it."""
    from ralphd.engine import privsep
    root = tmp_path / "run"
    legacy = root / ".tasks-protected"
    legacy.mkdir(parents=True)
    atomic_write_json(legacy / "tasks.json",
                      {"version": 1, "tasks": _tasks(M, FIX)})
    atomic_write_json(root / "tasks.json", {"version": 1, "tasks": _tasks(M)})
    mount = _mount(tmp_path, monkeypatch)
    kept = {"version": 1, "tasks": _tasks(FIX)}
    atomic_write_json(mount / "tasks.json", kept)
    os.chmod(mount, 0)
    if not repairable:
        real = privsep._repair_protected_tasks_dir

        def refuse(path):
            if Path(path) == mount:
                raise PermissionError(13, "repair refused")
            real(path)

        monkeypatch.setattr(privsep, "_repair_protected_tasks_dir", refuse)
        _blocked_engine_start(root)
        os.chmod(mount, 0o700)
        assert legacy.exists()
    else:
        # Task 020: the legacy record differs from the mounted one, so it
        # was never copied and verified -- it is kept, unchanged.
        _engine_start(root)
        assert json.loads((legacy / "tasks.json").read_text()) == {
            "version": 1, "tasks": _tasks(M, FIX)}
    assert json.loads((mount / "tasks.json").read_text()) == kept


def test_a_legacy_record_already_verified_in_the_mount_is_removed(
        tmp_path, monkeypatch):
    """Task 020: a start that committed the mounted copy but stopped before
    removing the legacy directory left two equal records. The next start
    finds the mounted record reading as exactly the legacy one, and only
    then removes the legacy directory."""
    root = tmp_path / "run"
    legacy = root / ".tasks-protected"
    legacy.mkdir(parents=True)
    plan = {"version": 1, "tasks": _tasks(M, FIX)}
    atomic_write_json(legacy / "tasks.json", plan)
    mount = _mount(tmp_path, monkeypatch)
    atomic_write_json(mount / "tasks.json", plan)
    _engine_start(root)
    assert not legacy.exists()
    assert json.loads((mount / "tasks.json").read_text()) == plan


def test_a_migrated_copy_that_does_not_verify_keeps_the_source(
        tmp_path, monkeypatch):
    """Task 020: the migrating write lands a copy that does not read back as
    the legacy record. The copy is withdrawn, the start ends with the
    record_write fault and the legacy record stays; the next start migrates
    it intact."""
    from ralphd.engine import privsep
    root = tmp_path / "run"
    legacy = root / ".tasks-protected"
    legacy.mkdir(parents=True)
    plan = {"version": 1, "tasks": _tasks(M, FIX)}
    atomic_write_json(legacy / "tasks.json", plan)
    source = (legacy / "tasks.json").read_bytes()
    mount = _mount(tmp_path, monkeypatch)
    real = privsep.write_protected_tasks_json

    def torn(protected_path, view_path, obj):
        real(protected_path, view_path, obj)
        Path(protected_path).write_text('{"version": 1, "tasks": []}')

    monkeypatch.setattr(privsep, "write_protected_tasks_json", torn)
    _blocked_engine_start(root)
    assert not (mount / "tasks.json").exists()
    assert (legacy / "tasks.json").read_bytes() == source
    monkeypatch.setattr(privsep, "write_protected_tasks_json", real)
    _engine_start(root)
    assert json.loads((mount / "tasks.json").read_text()) == plan
    assert not legacy.exists()


def test_an_absent_legacy_record_still_seeds_the_mount_from_the_view(
        tmp_path, monkeypatch):
    """Beyond the finding: the authoritative source is known to be absent (a
    run that predates the protected record -- only the run-root file), so the
    view is the seed."""
    root = tmp_path / "run"
    root.mkdir()
    plan = {"version": 1, "tasks": _tasks(M)}
    atomic_write_json(root / "tasks.json", plan)
    mount = _mount(tmp_path, monkeypatch)
    _engine_start(root)
    assert json.loads((mount / "tasks.json").read_text()) == plan


def test_a_legacy_dir_with_no_record_file_is_absent_so_the_view_seeds(
        tmp_path, monkeypatch):
    """Beyond the finding: the legacy directory exists but holds no record
    file -- known absent, not unreadable -- so the view seeds the mount."""
    root = tmp_path / "run"
    (root / ".tasks-protected").mkdir(parents=True)
    plan = {"version": 1, "tasks": _tasks(M)}
    atomic_write_json(root / "tasks.json", plan)
    mount = _mount(tmp_path, monkeypatch)
    _engine_start(root)
    assert json.loads((mount / "tasks.json").read_text()) == plan


def test_a_corrupt_legacy_record_is_not_absent_so_the_mount_stays_unseeded(
        tmp_path, monkeypatch):
    """Beyond the finding: the legacy record exists but is not a document --
    present and unusable is not "absent", so the stale view does not seed."""
    root = tmp_path / "run"
    legacy = root / ".tasks-protected"
    legacy.mkdir(parents=True)
    (legacy / "tasks.json").write_text("{not json")
    atomic_write_json(root / "tasks.json", {"version": 1, "tasks": _tasks(M)})
    mount = _mount(tmp_path, monkeypatch)
    _blocked_engine_start(root)
    assert not (mount / "tasks.json").exists()
    assert legacy.exists()


def _phased_plan() -> dict:
    phase = lambda pid, gate: {"id": pid, "title": pid, "reviewFocus": "",  # noqa: E731
                               "gate": gate, "rounds": 0, "startHead": None,
                               "records": []}
    task = lambda tid, pid, status: {  # noqa: E731
        "id": tid, "title": tid, "successCriteria": f"{tid} is done",
        "status": status, "dependsOn": [], "phase": pid}
    return {"version": 1, "phases": [phase("one", "passed"),
                                     phase("two", "closed")],
            "tasks": [task("101", "one", "validated"),
                      task(M, "two", "pending")]}


def test_a_status_write_over_an_unreadable_record_keeps_the_last_good_phase(
        tmp_path):
    """Beyond the finding, at the one status writer: with the record's
    directory unreadable, `update_status` lands -- the engine's own record
    read serves the last good record (never `{}`, never the agent's view),
    so the published phase stays the one that record names."""
    run = RunDir(tmp_path / "run")
    run.write_tasks(_phased_plan())
    before = run.update_status(state="running")["planPhase"]
    assert before["id"] == "two"
    os.chmod(run.protected_tasks_dir, 0)
    try:
        status = run.update_status(state="aborted", faultClass="record_write")
        assert (status["state"], status["planPhase"]) == ("aborted", before)
        assert run.read_status()["faultClass"] == "record_write"
        assert [t["id"] for t in run.read_tasks()["tasks"]] == ["101", M]
    finally:
        os.chmod(run.protected_tasks_dir, 0o700)


def test_a_status_write_whose_record_read_raises_keeps_the_published_phase(
        tmp_path, monkeypatch):
    """Beyond the finding: whatever makes the record read itself raise an
    OSError, the status write still lands and keeps the `planPhase` this
    file already published -- the run's fault ending never depends on a
    record it could not write."""
    run = RunDir(tmp_path / "run")
    run.write_tasks(_phased_plan())
    before = run.update_status(state="running")["planPhase"]

    def unreadable():
        raise PermissionError(13, "record unreadable")

    monkeypatch.setattr(run, "read_tasks", unreadable)
    status = run.update_status(state="aborted", faultClass="record_write")
    assert (status["state"], status["planPhase"]) == ("aborted", before)
    assert run.read_status()["planPhase"] == before


@pytest.mark.parametrize("original_mode", [0o750, 0o500],
                         ids=["mode-0750", "mode-0500"])
@pytest.mark.parametrize("denial", ["chmod-after-chown", "stat-after-chmod"])
@pytest.mark.parametrize("occupied", [False, True], ids=["legacy", "mounted"])
def test_a_denied_mounted_start_restores_the_directory_metadata(
        tmp_path, monkeypatch, occupied, denial, original_mode):
    """H.3 startup documentation (review of cure-01-01-9): the guarantee
    that a denied start re-assertion leaves the authoritative record
    directory's owner, group and mode as it found them holds with a record
    mount too -- when the authority still sits in the legacy run-directory
    directory (`legacy`), and when the mount already holds it (`mounted`) --
    including when the failure comes after a partial change (the chown
    landed before a denied chmod, or the chmod before a refused look).

    Through the real entry point: exit 1, aborted, faultClass record_write,
    exactly one run.fault, no hat, both task copies byte for byte as they
    were, the directory's owner, group and mode as before, and the mount
    stays empty when the authority never left the legacy directory. After the
    denial clears the next start migrates or loads the original record and
    finishes the same approach without planning."""
    sup, legacy = _post_commit_timeout_fault(tmp_path, monkeypatch)
    mount = _mount(tmp_path, monkeypatch)
    real_chmod = os.chmod
    real_chmod(legacy, 0o700)
    real_chmod(legacy / "tasks.json", 0o600)
    path = mount if occupied else legacy
    if occupied:
        (legacy / "tasks.json").rename(mount / "tasks.json")
    protected = path / "tasks.json"
    real_chmod(path, original_mode)
    source = protected.read_bytes()
    view = sup.run.tasks_file.read_bytes()
    before = sup.run.read_status()
    built: list = []
    amain = _engine_entrypoint(tmp_path, monkeypatch, sup, built)
    state = _virtual_record_dir_owner(monkeypatch, path, denial=denial)
    original = state["owner"]
    mark = len(_events(sup.run.root))

    assert amain() == 1
    state["armed"] = False
    assert state["refused"] >= 1
    assert state["owner"] == original
    assert os.stat(path).st_mode & 0o777 == original_mode
    assert protected.read_bytes() == source
    assert sup.run.tasks_file.read_bytes() == view
    if not occupied:
        assert not list(mount.iterdir())
    status = sup.run.read_status()
    assert (status["state"], status.get("faultClass")) == (
        "aborted", "record_write")
    assert status.get("approach") == before.get("approach")
    new = _events(sup.run.root)[mark:]
    faults = [e for e in new if _event_type(e) == "run.fault"]
    assert len(faults) == 1 and faults[0]["faultClass"] == "record_write"
    assert built == []

    assert amain() == 0
    assert len(built) == 1
    again = built[0]
    status = again.run.read_status()
    assert status["state"] == "succeeded" and status.get("faultClass") is None
    assert status.get("approach") == before.get("approach")
    assert "planning" not in again.runner.phases_seen
    final = _m(json.loads((mount / "tasks.json").read_text()))
    assert final["deferralTimedOut"]["deadlineAt"] == _at(60)


@pytest.mark.parametrize("occupied", [False, True], ids=["legacy", "mounted"])
def test_a_denied_mounted_start_whose_restore_is_refused_ends_with_one_fault(
        tmp_path, monkeypatch, occupied):
    """Beyond the finding: when the directory also refuses having its
    metadata put back, a start with a record mount still ends with exactly
    one resumable record_write fault (no bare PermissionError out of the
    entry point) and neither task copy changes."""
    sup, legacy = _post_commit_timeout_fault(tmp_path, monkeypatch)
    mount = _mount(tmp_path, monkeypatch)
    real_chmod = os.chmod
    real_chmod(legacy, 0o700)
    real_chmod(legacy / "tasks.json", 0o600)
    path = mount if occupied else legacy
    if occupied:
        (legacy / "tasks.json").rename(mount / "tasks.json")
    protected = path / "tasks.json"
    source = protected.read_bytes()
    view = sup.run.tasks_file.read_bytes()
    built: list = []
    amain = _engine_entrypoint(tmp_path, monkeypatch, sup, built)
    state = _virtual_record_dir_owner(
        monkeypatch, path, denial="chmod-after-chown", refuse_restore=True)
    mark = len(_events(sup.run.root))

    assert amain() == 1
    state["armed"] = False
    assert protected.read_bytes() == source
    assert sup.run.tasks_file.read_bytes() == view
    assert sup.run.read_status().get("faultClass") == "record_write"
    faults = [e for e in _events(sup.run.root)[mark:]
              if _event_type(e) == "run.fault"]
    assert len(faults) == 1 and faults[0]["faultClass"] == "record_write"
    assert built == []


@pytest.mark.parametrize("occupied,denial,drops,dropped", [
    (True, "none", [errno.EAGAIN], True),
    (True, "none", [errno.EAGAIN, errno.EAGAIN], True),
    (True, "chmod-after-chown", [errno.EAGAIN], True),
    (False, "none", [errno.EAGAIN], True),
    (True, "none", [errno.EPERM] * 8, False),
    (True, "none", [("landed", errno.EINTR)], True),
], ids=["single-closing-drop", "drop-and-redrop-refused",
        "chmod-denied-then-drop-refused", "empty-mount-drop-refused",
        "drop-refused-for-good", "drop-reported-failed-after-it-landed"])
def test_an_initially_unsearchable_mount_whose_closing_drop_is_refused(
        tmp_path, monkeypatch, occupied, denial, drops, dropped):
    """The finding (cure-01-01-10's verifier, at 6bef56f17): the mounted
    record's first look (`stat`) was refused with EACCES, so startup
    repaired the mount -- nested inside the window that took the look. The
    repair landed, then the closing drop back to the agent uid was refused
    once with EAGAIN: it belonged to the OUTER window, so the BlockingIOError
    escaped with the mount left (0, 0, 0700) instead of its original owner,
    group and mode, and no new run.fault was emitted.

    Through the real entry point, a refused drop after the mount's repair is
    a failed re-assertion: the mount gets its original owner, group and mode
    back, both task copies stay byte for byte as they were, the start ends
    with exactly one NEW resumable record_write fault before any supervisor,
    and the engine is back at the agent uid (real and saved root) whenever a
    re-applied drop is let through. Beyond the finding: the first re-applied
    drop refused too, a denied chmod before the refused drop, an EMPTY mount
    beside a legacy authority (the mount stays empty), a drop refused every
    time, and a drop reported failed after it took effect. The next start
    finishes the same approach from the original record."""
    sup, legacy = _post_commit_timeout_fault(tmp_path, monkeypatch)
    mount = _mount(tmp_path, monkeypatch)
    real_chmod = os.chmod
    real_chmod(legacy, 0o700)
    real_chmod(legacy / "tasks.json", 0o600)
    if occupied:
        (legacy / "tasks.json").rename(mount / "tasks.json")
    protected = (mount if occupied else legacy) / "tasks.json"
    real_chmod(mount, 0o710)
    source = protected.read_bytes()
    view = sup.run.tasks_file.read_bytes()
    before = sup.run.read_status()
    built: list = []
    amain = _engine_entrypoint(tmp_path, monkeypatch, sup, built)
    state = _virtual_record_dir_owner(monkeypatch, mount, denial=denial)
    creds = _fake_credentials(monkeypatch, state, drops)
    original = state["owner"]
    looked = {"denied": 0}
    owned_stat = os.stat

    def first_look_refused(path, *a, **kw):
        if (not looked["denied"] and isinstance(path, (str, os.PathLike))
                and Path(path) == mount / "tasks.json"):
            looked["denied"] += 1
            raise PermissionError(13, "stat refused", str(path))
        return owned_stat(path, *a, **kw)

    monkeypatch.setattr(os, "stat", first_look_refused)
    mark = len(_events(sup.run.root))

    assert amain() == 1
    assert looked["denied"] == 1
    assert creds["refused"] >= 1
    assert state["chowns"][0] == (0, 0)   # the mount's repair did start
    resting = (0, creds["agent"], 0)
    assert (creds["ids"] == resting) is dropped
    state["armed"] = False
    # The repair's chown to root was put back to the original owner.
    assert state["chowns"][1] == original
    if occupied:
        assert state["owner"] == original
        assert stat.S_IMODE(os.lstat(mount).st_mode) == 0o710
    else:
        # An EMPTY mount, its metadata restored first, is then handed back
        # to the agent uid by the blocked start's release (the documented
        # hand-back: never a directory holding the record).
        assert not list(mount.iterdir())
        assert state["owner"] == (os.getuid(), os.getgid())
        assert stat.S_IMODE(os.lstat(legacy).st_mode) == 0o700
    assert protected.read_bytes() == source
    assert sup.run.tasks_file.read_bytes() == view
    status = sup.run.read_status()
    assert (status["state"], status.get("faultClass")) == (
        "aborted", "record_write")
    assert status.get("approach") == before.get("approach")
    new = _events(sup.run.root)[mark:]
    faults = [e for e in new if _event_type(e) == "run.fault"]
    assert len(faults) == 1 and faults[0]["faultClass"] == "record_write"
    assert built == []

    creds["ids"] = resting   # a fresh process starts separated again
    assert amain() == 0
    assert creds["ids"] == resting
    assert len(built) == 1
    again = built[0]
    status = again.run.read_status()
    assert status["state"] == "succeeded" and status.get("faultClass") is None
    assert status.get("approach") == before.get("approach")
    assert "planning" not in again.runner.phases_seen
    final = _m(json.loads((mount / "tasks.json").read_text()))
    assert final["deferralTimedOut"]["deadlineAt"] == _at(60)


@pytest.mark.parametrize("window", ["look", "verify", "remove"])
def test_a_refused_drop_closing_a_startup_look_ends_with_the_named_fault(
        tmp_path, monkeypatch, window):
    """Beyond the finding, the same rule for the startup migration's other
    windows: a drop refused (once, EAGAIN) at the close of the window that
    looks for the mounted record, of the one that verifies a freshly
    migrated copy, or of the one that removes the verified legacy copy,
    never escapes the entry point as a bare OSError. The
    start ends with exactly one new resumable record_write fault before any
    supervisor, the engine is back at the agent uid, the authoritative
    legacy record and the view are byte for byte as they were, and the next
    start finishes the same approach."""
    from ralphd.engine import privsep
    sup, legacy = _post_commit_timeout_fault(tmp_path, monkeypatch)
    mount = _mount(tmp_path, monkeypatch)
    real_chmod = os.chmod
    real_chmod(legacy, 0o700)
    real_chmod(legacy / "tasks.json", 0o600)
    source = (legacy / "tasks.json").read_bytes()
    view = sup.run.tasks_file.read_bytes()
    before = sup.run.read_status()
    built: list = []
    amain = _engine_entrypoint(tmp_path, monkeypatch, sup, built)
    agent = privsep.agent_identity().uid
    resting = (0, agent, 0)
    creds = {"ids": resting, "refused": 0, "armed": False}
    real_presence, real_loads = privsep._record_presence, json.loads

    def presence(path):
        if window == "look":
            creds["armed"] = True
        return real_presence(path)

    def loads(text, *a, **kw):
        if window == "verify" and creds.get("migrating"):
            creds["armed"] = True
        return real_loads(text, *a, **kw)

    real_write = privsep.write_protected_tasks_json
    real_rmtree = privsep.shutil.rmtree

    def rmtree(path, *a, **kw):
        if window == "remove" and Path(path) == legacy:
            creds["armed"] = True
        return real_rmtree(path, *a, **kw)

    def write(*a, **kw):
        real_write(*a, **kw)
        creds["migrating"] = True

    def setresuid(r, e, s):
        if e == agent and creds["armed"] and not creds["refused"]:
            creds["refused"] += 1
            raise OSError(errno.EAGAIN, os.strerror(errno.EAGAIN))
        creds["ids"] = (r, e, s)

    monkeypatch.setattr(privsep, "_record_presence", presence)
    monkeypatch.setattr(privsep, "write_protected_tasks_json", write)
    monkeypatch.setattr(privsep.json, "loads", loads)
    monkeypatch.setattr(privsep.shutil, "rmtree", rmtree)
    monkeypatch.setattr(os, "setresuid", setresuid)
    monkeypatch.setattr(os, "getresuid", lambda: creds["ids"])
    monkeypatch.setattr(os, "chown", lambda *a, **kw: None)
    monkeypatch.setattr(privsep, "separated", lambda: creds["ids"] == resting)
    mark = len(_events(sup.run.root))

    assert amain() == 1
    assert creds["refused"] == 1
    assert creds["ids"] == resting
    if window == "remove":
        # Removed only after the mounted copy verified as this record.
        assert not legacy.exists()
        assert json.loads((mount / "tasks.json").read_text()) == json.loads(
            source)
    else:
        assert (legacy / "tasks.json").read_bytes() == source
    if window == "look":
        assert sup.run.tasks_file.read_bytes() == view
        assert not list(mount.iterdir())
    else:
        # The migrating write had already committed the mounted copy and
        # refreshed the view from the authoritative record; the legacy
        # source is kept unless it was removed after verifying.
        assert json.loads(sup.run.tasks_file.read_text()) == json.loads(
            source)
    status = sup.run.read_status()
    assert (status["state"], status.get("faultClass")) == (
        "aborted", "record_write")
    new = _events(sup.run.root)[mark:]
    faults = [e for e in new if _event_type(e) == "run.fault"]
    assert len(faults) == 1 and faults[0]["faultClass"] == "record_write"
    assert built == []

    creds["armed"] = False
    creds["refused"] = 1   # no further refusals
    assert amain() == 0
    assert len(built) == 1
    status = built[0].run.read_status()
    assert status["state"] == "succeeded" and status.get("faultClass") is None
    assert status.get("approach") == before.get("approach")
    assert "planning" not in built[0].runner.phases_seen


def test_a_refused_drop_after_a_failed_startup_read_back_is_the_named_fault(
        tmp_path, monkeypatch):
    """Beyond the finding: the migrated copy fails its read-back (its own
    `record_write` fault, raised inside the window) AND the drop closing
    that window is refused once while the fault propagates. The start still
    ends with exactly one new record_write fault (never a bare OSError out
    of the entry point), the engine is back at the agent uid, the legacy
    record is kept byte for byte, and the next start finishes the same
    approach."""
    from ralphd.engine import privsep
    sup, legacy = _post_commit_timeout_fault(tmp_path, monkeypatch)
    _mount(tmp_path, monkeypatch)
    real_chmod = os.chmod
    real_chmod(legacy, 0o700)
    real_chmod(legacy / "tasks.json", 0o600)
    source = (legacy / "tasks.json").read_bytes()
    before = sup.run.read_status()
    built: list = []
    amain = _engine_entrypoint(tmp_path, monkeypatch, sup, built)
    agent = privsep.agent_identity().uid
    resting = (0, agent, 0)
    creds = {"ids": resting, "refused": 0, "armed": False}
    real_write, real_loads = privsep.write_protected_tasks_json, json.loads

    def write(*a, **kw):
        real_write(*a, **kw)
        creds["armed"] = True   # the next read-back fails, then the drop

    def loads(text, *a, **kw):
        if creds["armed"] and not creds["refused"]:
            raise ValueError("read-back does not parse")
        return real_loads(text, *a, **kw)

    def setresuid(r, e, s):
        if e == agent and creds["armed"] and not creds["refused"]:
            creds["refused"] += 1
            raise OSError(errno.EAGAIN, os.strerror(errno.EAGAIN))
        creds["ids"] = (r, e, s)

    monkeypatch.setattr(privsep, "write_protected_tasks_json", write)
    monkeypatch.setattr(privsep.json, "loads", loads)
    monkeypatch.setattr(os, "setresuid", setresuid)
    monkeypatch.setattr(os, "getresuid", lambda: creds["ids"])
    monkeypatch.setattr(os, "chown", lambda *a, **kw: None)
    monkeypatch.setattr(privsep, "separated", lambda: creds["ids"] == resting)
    mark = len(_events(sup.run.root))

    assert amain() == 1
    assert creds["refused"] == 1
    assert creds["ids"] == resting
    assert (legacy / "tasks.json").read_bytes() == source
    status = sup.run.read_status()
    assert (status["state"], status.get("faultClass")) == (
        "aborted", "record_write")
    new = _events(sup.run.root)[mark:]
    faults = [e for e in new if _event_type(e) == "run.fault"]
    assert len(faults) == 1 and faults[0]["faultClass"] == "record_write"
    assert built == []

    creds["armed"] = False
    assert amain() == 0
    assert len(built) == 1
    status = built[0].run.read_status()
    assert status["state"] == "succeeded" and status.get("faultClass") is None
    assert status.get("approach") == before.get("approach")
    assert "planning" not in built[0].runner.phases_seen


@pytest.mark.parametrize("second", ["verify-stat", "chmod", "look", "drop",
                                    "raise", "raise-twice", "window-raise"],
                         ids=["finding-verification-stat-refused",
                              "second-chmod-denied", "second-look-refused",
                              "second-closing-drop-refused",
                              "second-privilege-raise-refused",
                              "second-raise-refused-twice",
                              "look-window-raise-refused"])
def test_a_failed_second_mount_reassertion_restores_the_startup_metadata(
        tmp_path, monkeypatch, second):
    """The finding (cure-01-01-10's verifier, at 92a0cb78a): the occupied
    mount's first look at its record (`stat`) was refused, so startup
    repaired the mount (uid 1000, gid 4242, mode 0710 -> root, 0700) and
    that repair succeeded; the start then re-asserted the mount again and
    that second re-assertion's verification `stat` was refused. It rolled
    back only to its OWN snapshot, the first repair's result, leaving the
    mount root-owned 0700 -- not as the start found it.

    Through the real entry point, a failed re-assertion puts back what the
    directory had when the start FIRST re-asserted it: exit 1, aborted,
    faultClass record_write, exactly one new run.fault, no supervisor, both
    task copies byte for byte as they were, the mount's owner, group and
    mode as found. Beyond the finding: the second repair's chmod denied, the
    second re-assertion unable even to look at the mount (it changes
    nothing itself, and the first repair's change is still put back), and
    the drop closing the second re-assertion's window refused once (the
    engine is back at the agent uid). The next start finishes the same
    approach from the original record without planning.

    The finding of cure-01-01-10's verifier at 9464cb310 and two cases of
    its rule: the privilege RAISE that opens the second re-assertion's
    window is refused (an EAGAIN from `setresuid`, before anything of that
    window ran), once or twice running; and the raise opening the window
    that looks at the record again right after the first repair is refused.
    The first repair's change is still put back, in a window of its own once
    privilege is available again, and the engine is left at the agent
    uid."""
    from ralphd.engine import privsep
    sup, legacy = _post_commit_timeout_fault(tmp_path, monkeypatch)
    mount = _mount(tmp_path, monkeypatch)
    real_chmod = os.chmod
    real_chmod(legacy, 0o700)
    real_chmod(legacy / "tasks.json", 0o600)
    (legacy / "tasks.json").rename(mount / "tasks.json")
    protected = mount / "tasks.json"
    real_chmod(mount, 0o710)
    source = protected.read_bytes()
    view = sup.run.tasks_file.read_bytes()
    before = sup.run.read_status()
    built: list = []
    amain = _engine_entrypoint(tmp_path, monkeypatch, sup, built)
    state = _virtual_record_dir_owner(monkeypatch, mount, denial="none")
    creds = _fake_credentials(monkeypatch, state, [])
    original = state["owner"]
    fault = {"armed": False, "first_look": 0, "denied": 0, "reasserts": 0,
             "window": False}
    owned_stat, owned_lstat = os.stat, os.lstat
    owned_chmod, live_setresuid = os.chmod, os.setresuid
    real_reassert = privsep._reassert_record_dir

    def is_mount(path) -> bool:
        return isinstance(path, (str, os.PathLike)) and Path(path) == mount

    def reassert(path, *a, **kw):
        if Path(path) == mount:
            fault["reasserts"] += 1
            # Arm only the start's SECOND re-assertion of the mount.
            fault["armed"] = fault["reasserts"] == 2 and fault["first_look"]
        try:
            return real_reassert(path, *a, **kw)
        finally:
            fault["armed"] = False
            # The first repair has landed: the next window to open is the
            # one that looks at the record again.
            fault["window"] = (second == "window-raise"
                               and fault["reasserts"] == 1)

    def stat_(path, *a, **kw):
        if (not fault["first_look"] and isinstance(path, (str, os.PathLike))
                and Path(path) == protected):
            fault["first_look"] += 1
            raise PermissionError(13, "stat refused", str(path))
        if (fault["armed"] and second == "verify-stat" and is_mount(path)
                and stat.S_IMODE(owned_lstat(path).st_mode) == 0o700):
            fault["denied"] += 1
            raise PermissionError(13, "stat refused", str(path))
        return owned_stat(path, *a, **kw)

    def lstat_(path, *a, **kw):
        if (fault["armed"] and second == "look" and is_mount(path)
                and fault["denied"] < 2):
            fault["denied"] += 1   # _reassert_record_dir's look, then its own
            raise PermissionError(13, "lstat refused", str(path))
        return owned_lstat(path, *a, **kw)

    def chmod_(path, mode, *a, **kw):
        if (fault["armed"] and second == "chmod" and is_mount(path)
                and mode == 0o700):
            fault["denied"] += 1
            raise PermissionError(13, "chmod refused", str(path))
        return owned_chmod(path, mode, *a, **kw)

    def setresuid_(r, e, s):
        if (fault["armed"] and second == "drop" and e == creds["agent"]
                and not fault["denied"]):
            fault["denied"] += 1
            raise OSError(errno.EAGAIN, os.strerror(errno.EAGAIN))
        raising = (r, e, s) == (0, 0, 0)
        if (fault["armed"] and raising and fault["denied"]
                < {"raise": 1, "raise-twice": 2}.get(second, 0)):
            fault["denied"] += 1   # the raise opening the window, refused
            raise OSError(errno.EAGAIN, os.strerror(errno.EAGAIN))
        if fault["window"] and raising and not fault["denied"]:
            fault["denied"] += 1
            raise OSError(errno.EAGAIN, os.strerror(errno.EAGAIN))
        return live_setresuid(r, e, s)

    monkeypatch.setattr(privsep, "_reassert_record_dir", reassert)
    monkeypatch.setattr(os, "stat", stat_)
    monkeypatch.setattr(os, "lstat", lstat_)
    monkeypatch.setattr(os, "chmod", chmod_)
    monkeypatch.setattr(os, "setresuid", setresuid_)
    mark = len(_events(sup.run.root))

    assert amain() == 1
    assert fault["first_look"] == 1
    assert fault["reasserts"] == (1 if second == "window-raise" else 2)
    assert fault["denied"] == (2 if second in ("look", "raise-twice") else 1)
    # The first repair did land: root, before anything was put back.
    assert state["chowns"][0] == (0, 0)
    state["armed"] = False
    assert state["owner"] == original
    assert stat.S_IMODE(owned_lstat(mount).st_mode) == 0o710
    assert creds["ids"] == (0, creds["agent"], 0)
    assert protected.read_bytes() == source
    assert sup.run.tasks_file.read_bytes() == view
    status = sup.run.read_status()
    assert (status["state"], status.get("faultClass")) == (
        "aborted", "record_write")
    assert status.get("approach") == before.get("approach")
    new = _events(sup.run.root)[mark:]
    faults = [e for e in new if _event_type(e) == "run.fault"]
    assert len(faults) == 1 and faults[0]["faultClass"] == "record_write"
    assert built == []

    fault["reasserts"] = 99   # the next start's re-assertions are let through
    assert amain() == 0
    assert len(built) == 1
    again = built[0]
    status = again.run.read_status()
    assert status["state"] == "succeeded" and status.get("faultClass") is None
    assert status.get("approach") == before.get("approach")
    assert "planning" not in again.runner.phases_seen
    final = _m(json.loads((mount / "tasks.json").read_text()))
    assert final["deferralTimedOut"]["deadlineAt"] == _at(60)


@pytest.mark.parametrize("case", ["second-chmod", "legacy-stat", "mounted-chown"],
                         ids=["finding-second-chmod-and-rollback-denied",
                              "legacy-verify-stat-and-restore-refused",
                              "mounted-chown-back-refused"])
def test_a_refusal_that_outlasts_the_rollback_leaves_metadata_but_one_fault(
        tmp_path, monkeypatch, caplog, case):
    """The finding (cure-01-01-11's verifier, at d5ff2d3f1): with every
    privilege transition working, the occupied mount's first repair set it
    root-owned 0700, then the second re-assertion's chmod and all three
    rollback chmods were refused (EACCES). The docs promised the pre-start
    mode back; the mount stayed 0700. A standing filesystem refusal can
    outlast the rollback's passes, so the start's guarantee is the fault,
    not the metadata: exit 1, aborted, faultClass record_write, exactly one
    run.fault, no supervisor, both task copies byte for byte, the failed
    restore logged -- and once the refusal clears, the next start resumes
    the same approach from the original record without planning.

    Two more cases of that rule: no record mount, the chown and chmod
    landed, the verification stat and every restoring chown and chmod
    refused (the directory stays root-owned 0700); and a mounted record
    whose repair chmod is denied after the chown landed and whose chown
    back is refused for good (the mount stays root-owned, mode as found)."""
    from ralphd.engine import privsep
    sup, legacy = _post_commit_timeout_fault(tmp_path, monkeypatch)
    real_chmod = os.chmod
    real_chmod(legacy, 0o700)
    real_chmod(legacy / "tasks.json", 0o600)
    if case == "legacy-stat":
        path = legacy
    else:
        path = _mount(tmp_path, monkeypatch)
        (legacy / "tasks.json").rename(path / "tasks.json")
    protected = path / "tasks.json"
    real_chmod(path, 0o710)
    source = protected.read_bytes()
    view = sup.run.tasks_file.read_bytes()
    before = sup.run.read_status()
    built: list = []
    amain = _engine_entrypoint(tmp_path, monkeypatch, sup, built)
    denial = {"second-chmod": "none", "legacy-stat": "stat-after-chmod",
              "mounted-chown": "chmod-after-chown"}[case]
    state = _virtual_record_dir_owner(monkeypatch, path, denial=denial,
                                      refuse_restore=case != "second-chmod")
    original = state["owner"]
    fault = {"first_look": 0, "reasserts": 0, "persist": False, "denied": 0}
    owned_stat, owned_chmod = os.stat, os.chmod
    real_reassert = privsep._reassert_record_dir

    def reassert(p, *a, **kw):
        if case == "second-chmod" and Path(p) == path:
            fault["reasserts"] += 1
            # From the start's SECOND re-assertion of the mount on, every
            # chmod of it is refused: the repair's and the rollback's.
            if fault["reasserts"] == 2 and fault["first_look"]:
                fault["persist"] = True
        return real_reassert(p, *a, **kw)

    def stat_(p, *a, **kw):
        if (case == "second-chmod" and not fault["first_look"]
                and isinstance(p, (str, os.PathLike))
                and Path(p) == protected):
            fault["first_look"] += 1
            raise PermissionError(13, "stat refused", str(p))
        return owned_stat(p, *a, **kw)

    def chmod_(p, mode, *a, **kw):
        if (fault["persist"] and isinstance(p, (str, os.PathLike))
                and Path(p) == path):
            fault["denied"] += 1
            raise PermissionError(13, "chmod refused", str(p))
        return owned_chmod(p, mode, *a, **kw)

    monkeypatch.setattr(privsep, "_reassert_record_dir", reassert)
    monkeypatch.setattr(os, "stat", stat_)
    monkeypatch.setattr(os, "chmod", chmod_)
    mark = len(_events(sup.run.root))

    with caplog.at_level(logging.ERROR, logger="ralphd"):
        assert amain() == 1
    fault["persist"] = False
    state["armed"] = False
    assert any("could not restore the owner, group and mode" in r.getMessage()
               for r in caplog.records)
    mode = stat.S_IMODE(os.lstat(path).st_mode)
    if case == "second-chmod":
        # The repair's chmod and all three rollback passes, refused.
        assert fault["first_look"] == 1 and fault["denied"] >= 4
        assert state["chowns"][0] == (0, 0)
        assert mode == 0o700            # not the 0710 the start found
    elif case == "legacy-stat":
        assert state["refused"] >= 2
        assert state["owner"] == (0, 0) and mode == 0o700
    else:
        assert state["refused"] >= 2
        assert state["owner"] == (0, 0) and mode == 0o710
    assert (state["owner"], mode) != (original, 0o710)   # partly changed
    assert protected.read_bytes() == source
    assert sup.run.tasks_file.read_bytes() == view
    status = sup.run.read_status()
    assert (status["state"], status.get("faultClass")) == (
        "aborted", "record_write")
    assert status.get("approach") == before.get("approach")
    faults = [e for e in _events(sup.run.root)[mark:]
              if _event_type(e) == "run.fault"]
    assert len(faults) == 1 and faults[0]["faultClass"] == "record_write"
    assert built == []

    fault["reasserts"] = 99   # the refusal has cleared
    mark = len(_events(sup.run.root))
    assert amain() == 0
    assert len(built) == 1
    again = built[0]
    status = again.run.read_status()
    assert status["state"] == "succeeded" and status.get("faultClass") is None
    assert status.get("approach") == before.get("approach")
    assert not [e for e in _events(again.run.root)[mark:]
                if _event_type(e) == "run.fault"]
    assert "planning" not in again.runner.phases_seen
    final = _m(json.loads((path / "tasks.json").read_text()))
    assert final["deferralTimedOut"]["deadlineAt"] == _at(60)
