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
* `untilTasks` and `until` together: the first condition met releases.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
from pathlib import Path

import pytest

from ralphd.engine import deferral_poll, redact
from ralphd.engine.config import CONTROL_PLANE_ENV_VARS
from ralphd.engine.deferral_poll import PollResult
from ralphd.engine.loop import LoopSupervisor
from ralphd.engine.runner import IterationResult, PiRunner
from ralphd.engine.state import RunDir, atomic_write_json, utc_from_epoch
from tests.conftest import scripted_supervisor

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
    return asyncio.run(asyncio.wait_for(sup._run_job_core(), 30.0))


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


# -- E.7 + Decision 10: both conditions, the first one met releases ------------------


def _both(tmp_path, polls, fix_step):
    """001 defers on `untilTasks` [003] (proposed in the same report) and an
    `until` condition; the next worker call is the fix task's."""
    clock = Clock()
    snapshots: list[dict] = []

    def snap(sup, prompt):
        snapshots.append({t["id"]: t["status"]
                          for t in sup.run.read_tasks()["tasks"]})
        return _complete(_assigned(prompt))

    def fix_call(sup, prompt):
        assert _assigned(prompt) == FIX
        return fix_step(sup, prompt, clock)

    report = _defer(_cond(), untilTasks=[FIX], proposed_tasks=[
        {"id": FIX, "title": "fix the red measurement",
         "successCriteria": "the measurement is green"}])
    sup = _sup(tmp_path / "run", {
        "worker": [lambda s, p: _reply(report), fix_call, snap, snap],
        "review": [_verified]}, _tasks(M), polls, clock)
    return sup, snapshots, _go(sup)


def test_the_condition_met_first_releases_a_task_also_behind_tasks(tmp_path):
    polls = Polls(_exit(0, "ready"))

    def fix_still_pending(sup, prompt, clock):
        clock.now = NOW + 31  # the first poll is due; the fix is not done
        return _ok(json.dumps({"verdict": "no_verdict"}))

    sup, snapshots, state = _both(tmp_path, polls, fix_still_pending)
    assert state == "succeeded", sup.run.read_status()
    released = _events(sup.run.root, "task.deferral_released")
    assert [(e["taskId"], e["releasedBy"]) for e in released] == [
        (M, "condition")]
    # released while the fix task was still open
    assert snapshots[0][FIX] not in ("completed", "validated")
    assert _record(sup)["status"] == "completed"
    assert "deferredBehind" not in _record(sup)
    assert FIX not in (_record(sup).get("dependsOn") or [])


def test_the_fix_task_validating_first_releases_by_tasks(tmp_path):
    polls = Polls(_exit(1, "not yet"))

    def fix_done(sup, prompt, clock):
        clock.now = NOW + 31
        return _complete(FIX)

    sup, snapshots, state = _both(tmp_path, polls, fix_done)
    assert state == "succeeded", sup.run.read_status()
    released = _events(sup.run.root, "task.deferral_released")
    assert [(e["taskId"], e["releasedBy"]) for e in released] == [
        (M, "tasks")]
    # no poll ever exited 0, so waiting for the condition too would hang
    assert not _events(sup.run.root, "task.deferral_condition_met")
    assert _record(sup)["status"] == "completed"
    assert "deferredCondition" not in _record(sup)
    assert "deferredUntil" not in _record(sup)


def test_untiltasks_with_a_time_string_until_is_still_refused():
    from ralphd.engine import transitions
    errors = transitions.worker_deferred_report_errors(
        {"verdict": "deferred", "reason": REASON, "untilTasks": [FIX],
         "until": "2099-01-01T00:00:00Z"})
    assert errors and "not both" in errors[0]
    assert transitions.worker_deferred_report_errors(
        {"verdict": "deferred", "reason": REASON, "untilTasks": [FIX],
         "until": _cond()}) == []
    # the condition is linted as it is alone: a bound is required
    assert transitions.worker_deferred_report_errors(
        {"verdict": "deferred", "reason": REASON, "untilTasks": [FIX],
         "until": {"cmd": CMD, "pollEvery": "30s"}})
