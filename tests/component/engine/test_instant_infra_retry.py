"""Task 010 (#5): an *instant* infra fault is retried like any other, but a
run of identical instant zero-work failures still fails fast.

Before this task the infra-retry wrapper handed any sub-5s no-traffic failure
straight back to the broken-environment carve-out, so a gateway that refused
one connection while coming up (0.2s, no traffic) ended the run on the third
attempt regardless of how transient it was. Now both halves coexist:

- a transient instant fault is retried on the escalating backoff and refunded;
- MAX_CONSECUTIVE_INSTANT_FAILURES attempts that all fail instantly, with no
  traffic and with the SAME error signature, stop the job in seconds with the
  pre-existing missing-credential diagnosis -- never after the multi-hour
  outage budget.

The unit half stubs `_run_iteration_once` and the backoff sleep (nothing real
is ever slept); the black-box half drives the real engine + stub-pi.
"""

from __future__ import annotations

import asyncio
import copy
import json

import pytest

from ralphd.engine.config import JobConfig
from ralphd.engine.loop import LoopSupervisor
from ralphd.engine.runner import IterationResult
from ralphd.engine.state import RunDir, atomic_write_json
from tests.conftest import ScriptedRunner, make_supervisor, supervisor_factory
from tests.event_wait import scaled

__all__ = ["engine_factory"]

REFUSED = "connect ECONNREFUSED 127.0.0.1:4000"


def _instant_infra(error: str = REFUSED, exit_code: int = 0) -> IterationResult:
    """The shape task 010 is about: sub-INSTANT_FAILURE_MAX_DURATION_S, no
    assistant text, zero tokens (pi zero-fills usage on its in-band error
    message_end), infra-shaped error, clean exit."""
    r = IterationResult(exit_code=exit_code)
    r.error_message = error
    r.duration_s = 0.2
    r.usage = {"input": 0, "output": 0, "totalTokens": 0, "costUSD": 0}
    return r


def _instant_crash(error: str = "no LLM credentials configured") -> IterationResult:
    """The broken-environment shape: the agent process dies before emitting
    a single NDJSON event, so there is no usage block at all (task 059's
    live incident: ~0.6s nonzero exits with a stable error)."""
    r = IterationResult(exit_code=1)
    r.error_message = error
    r.duration_s = 0.6
    return r


def _ok_result() -> IterationResult:
    r = IterationResult(exit_code=0)
    r.duration_s = 30.0
    r.final_text = "done"
    r.usage = {"input": 10, "output": 5, "totalTokens": 15}
    return r


def _terminated_zero_token(
        error: str = "agent replied with an unexpected shape") -> IterationResult:
    """Task 021 (requirement G): a plain (non-signature) in-band error whose
    `usage` block is pi's own zero-fill -- every counter present and 0, a
    non-empty dict -- rather than absent. Before `_classify_result` derived
    `produced_traffic` from `state.billable_tokens(usage) > 0`, `bool(usage)`
    alone read this non-empty-but-nothing-billed dict as traffic, so this
    exact shape classified `work` (a genuine failure the agent committed)
    and skipped the infra-retry wrapper -- and its instant-failure breaker --
    entirely, on every one of today's three named derivation sites."""
    r = IterationResult(exit_code=1)
    r.error_message = error
    r.duration_s = 1.0
    r.usage = {"input": 0, "output": 0, "totalTokens": 0}
    return r


def _terminated_billed(
        error: str = "agent replied with an unexpected shape") -> IterationResult:
    """Same shape as `_terminated_zero_token`, but with real billed usage --
    the counterpart proving the fix does not just flip every terminated
    in-band error to `infra`."""
    r = IterationResult(exit_code=1)
    r.error_message = error
    r.duration_s = 1.0
    r.usage = {"input": 5, "output": 2, "totalTokens": 7}
    return r


_supervisor = supervisor_factory(run_id="unit", infra_retry_backoff_s=[0.1, 0.2, 0.4],
                                 infra_retry_backoff_max_s=10.0,
                                 infra_outage_budget_s=1000.0)


def _stub_attempts(sup: LoopSupervisor, results: list[IterationResult]):
    calls: list[str] = []
    waits: list[float] = []

    async def fake_once(phase, extra="", prompt_name=None, tier=None, task_id=None):
        calls.append(phase)
        # A fresh object per attempt, like the real runner: identity is what
        # _check_instant_failure() memoises its per-attempt verdict on.
        return copy.copy(results[min(len(calls) - 1, len(results) - 1)])

    async def fake_backoff(seconds):
        # Task 015 (#5): _wait_out_backoff is the interruptible-Event seam
        # that replaced the wrapper's asyncio.sleep.
        waits.append(seconds)
        return seconds, False

    async def fake_sleep(seconds):
        return None  # back-compat no-op for call sites patching asyncio.sleep

    sup._run_iteration_once = fake_once  # type: ignore[method-assign]
    sup._wait_out_backoff = fake_backoff  # type: ignore[method-assign]
    return calls, waits, fake_sleep


def _events(run: RunDir, type_: str) -> list[dict]:
    log = run.root / "events.jsonl"
    lines = log.read_text().splitlines() if log.exists() else []
    return [ev for ev in (json.loads(x) for x in lines) if ev.get("type") == type_]


# -- unit: instant faults are retried --------------------------------------


@pytest.mark.asyncio
async def test_instant_infra_fault_recovering_on_attempt_3_is_retried(
        tmp_path, monkeypatch):
    sup = _supervisor(tmp_path)
    calls, waits, fake_sleep = _stub_attempts(
        sup, [_instant_infra(), _instant_infra(), _ok_result()])
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    result = await sup.run_iteration("worker")

    assert result.final_text == "done", "the wrapper rode the glitch out"
    assert len(calls) == 3
    assert waits == [0.1, 0.2], "escalating backoff, exactly as for any infra fault"
    assert sup._infra_refunded == 2, "the two instant attempts cost no iterations"
    assert sup._abort_reason is None
    # Below the threshold the carve-out only counted, and the recovery reset it.
    assert sup._instant_failure_streak == 0
    infra = _events(sup.run, "infra_retry")
    assert [ev["attempt"] for ev in infra] == [1, 2]
    assert all(ev["instantFailure"] is True for ev in infra), infra


@pytest.mark.asyncio
async def test_varying_instant_signatures_never_trip_the_broken_env_verdict(
        tmp_path, monkeypatch):
    # Transient faults vary: four instant failures with four different error
    # texts are four glitches, not a broken environment, so the streak keeps
    # restarting and the wrapper carries on until the healthy attempt.
    sup = _supervisor(tmp_path)
    seq = [_instant_infra("connect ECONNREFUSED 127.0.0.1:4000"),
           _instant_infra("Connection error."),
           _instant_infra("getaddrinfo EAI_AGAIN gateway.internal"),
           _instant_infra("upstream 503 Service Unavailable"),
           _ok_result()]
    calls, waits, fake_sleep = _stub_attempts(sup, seq)
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    result = await sup.run_iteration("worker")

    assert result.final_text == "done"
    assert len(calls) == 5, "no fail-fast: the signature never stayed stable"
    assert sup._abort_reason is None
    assert waits == [0.1, 0.2, 0.4, 0.4]


@pytest.mark.asyncio
async def test_digits_only_differences_still_count_as_the_same_signature(
        tmp_path, monkeypatch):
    # The same broken credential reported with a fresh request id / port each
    # time is one signature -- digits are normalised away.
    #
    # Task 017 (requirement D, #151): this now deliberately uses a
    # CREDENTIAL-shaped error text (no recognized INFRA_SIGNATURES match),
    # not `ECONNREFUSED` (which used to sit here and used to abort too --
    # see `test_a_genuine_infra_signature_streak_of_five_does_not_trip_the_
    # breaker` below for why a genuine infra signature no longer does). A
    # credential-shaped failure has no infra signature at all, so it still
    # counts towards the carve-out and still trips it at the threshold.
    sup = _supervisor(tmp_path)
    seq = [_instant_crash("no LLM credentials configured (session 4000)"),
           _instant_crash("no LLM credentials configured (session 4001)"),
           _instant_crash("no LLM credentials configured (session 4002)")]
    calls, _waits, fake_sleep = _stub_attempts(sup, seq)
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    await sup.run_iteration("worker")

    assert len(calls) == 3
    assert sup._abort_reason is not None


@pytest.mark.asyncio
async def test_a_genuine_infra_signature_streak_of_five_does_not_trip_the_breaker(
        tmp_path, monkeypatch):
    # Task 017 (requirement D, #151): before this task, an instant infra
    # fault whose error text matched a KNOWN INFRA_SIGNATURES row (here,
    # `ECONNREFUSED`) tripped the SAME breaker as a broken credential once
    # it repeated MAX_CONSECUTIVE_INSTANT_FAILURES (3) times -- ending a
    # recoverable outage the wall-clock outage budget (1000s here, the
    # default 4h in production) still had ample time for. Five identical
    # ECONNREFUSED attempts, then recovery, must never touch the carve-out
    # at all: `_check_instant_failure` ignores every one of them, leaving
    # the infra retry wrapper's own backoff/budget ladder to govern them.
    sup = _supervisor(tmp_path)
    seq = [_instant_infra()] * 5 + [_ok_result()]
    calls, waits, fake_sleep = _stub_attempts(sup, seq)
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    result = await sup.run_iteration("worker")

    assert result.final_text == "done", "the budget, not the carve-out, governed the outage"
    assert len(calls) == 6
    assert len(waits) == 5, "five backoff waits, one per failed attempt"
    assert sup._abort_reason is None
    assert sup._instant_failure_streak == 0, \
        "a genuine infra signature never touches this streak, in either direction"


# -- unit: requirement G, produced_traffic from billable tokens ------------


def test_a_zero_token_terminated_result_classifies_infra(tmp_path):
    sup = _supervisor(tmp_path)
    assert sup._classify_result(_terminated_zero_token()) == "infra"


def test_a_billed_terminated_result_still_classifies_work(tmp_path):
    sup = _supervisor(tmp_path)
    assert sup._classify_result(_terminated_billed()) == "work"


@pytest.mark.asyncio
async def test_a_zero_token_terminated_failure_is_retried_and_refunded(
        tmp_path, monkeypatch):
    """The `infra` verdict from the probe above is not just a label: it is
    what routes a zero-token in-band error through the retry wrapper at all
    (`fault != "infra"` returns the result straight back, untouched) --
    refunded here exactly like any other instant infra fault."""
    sup = _supervisor(tmp_path)
    calls, waits, fake_sleep = _stub_attempts(
        sup, [_terminated_zero_token(), _ok_result()])
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    result = await sup.run_iteration("worker")

    assert result.final_text == "done"
    assert len(calls) == 2
    assert sup._infra_refunded == 1
    assert sup._abort_reason is None


@pytest.mark.asyncio
async def test_three_consecutive_zero_token_terminated_failures_recover_without_tripping_the_breaker(
        tmp_path, monkeypatch):
    """Cure task cure-01-07 (requirement G, review finding F07): task 021's
    own shipped version of this test pinned three of these attempts as
    TRIPPING the instant-failure breaker -- the exact behaviour requirement
    G's `cured_when` forbids ("fast zero-token terminated failures use the
    infrastructure retry budget without tripping the instant-failure
    breaker solely for that zero-traffic shape"). A zero-token `terminated`
    error still carries pi's own zero-FILLED usage block (present, nothing
    billed) -- unlike the broken-credential shape below, which has no usage
    block at all -- so it is exempted from the carve-out exactly like a
    known infra signature is: three of them, followed by a healthy fourth
    attempt, must ride the infra retry budget out to that recovery, never
    abort, and refund every failed attempt."""
    sup = _supervisor(tmp_path, infra_outage_budget_s=14_400.0)
    calls, waits, fake_sleep = _stub_attempts(
        sup, [_terminated_zero_token(), _terminated_zero_token(),
              _terminated_zero_token(), _ok_result()])
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    result = await sup.run_iteration("worker")

    assert result.final_text == "done", "the fourth attempt reached recovery"
    assert len(calls) == 4, "never fail-fast at 3 -- the breaker never counted these"
    assert sup._infra_refunded == 3, "every failed attempt refunded, none charged"
    assert sup._abort_reason is None, "the zero-traffic shape alone must never abort"
    assert sup._instant_failure_streak == 0, \
        "a zero-token terminated attempt never touches this streak, in either direction"


# -- unit: the broken-environment fast-fail survives -----------------------


@pytest.mark.asyncio
async def test_stable_instant_failures_fail_fast_with_the_broken_env_diagnosis(
        tmp_path, monkeypatch):
    sup = _supervisor(tmp_path, infra_outage_budget_s=14_400.0)
    calls, waits, fake_sleep = _stub_attempts(sup, [_instant_crash()])
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    result = await sup.run_iteration("planning")

    assert result.error_message == "no LLM credentials configured"
    assert len(calls) == LoopSupervisor.MAX_CONSECUTIVE_INSTANT_FAILURES == 3, \
        "stops at the carve-out's threshold, not at the 4h outage budget"
    assert waits == [0.1, 0.2], "only the waits between those three attempts"
    reason = sup._abort_reason
    assert reason is not None
    assert "3 consecutive iterations" in reason
    assert "credential" in reason
    # The last retry event says the wrapper is not going to wait again.
    assert _events(sup.run, "infra_retry")[-1]["backoffS"] is None
    # The verdict is memoised per attempt: the planning/worker call sites
    # score the very same result again and must not inflate the streak.
    assert sup._check_instant_failure(result, 3) is True
    assert sup._instant_failure_streak == 3


@pytest.mark.asyncio
async def test_a_reached_model_between_instant_faults_resets_the_streak(
        tmp_path, monkeypatch):
    sup = _supervisor(tmp_path)
    # Fresh IterationResult per attempt, exactly as the runner produces them.
    seq = [_instant_crash(), _instant_crash(), _ok_result(),
           _instant_crash(), _instant_crash(), _ok_result()]
    calls, _waits, fake_sleep = _stub_attempts(sup, seq)
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    await sup.run_iteration("worker")   # 2 instant faults, then success
    assert sup._abort_reason is None
    assert sup._instant_failure_streak == 0, "reaching the model ended the streak"
    await sup.run_iteration("worker")   # 2 more: still below the threshold
    assert len(calls) == 6, "2+1 attempts per episode; the streak never reached 3"
    assert sup._abort_reason is None


# -- black box: through the real engine ------------------------------------


def test_instant_refused_connection_recovers_and_the_job_completes(tmp_path):
    # Two instant, exit-0, zero-token "connection refused" worker attempts
    # (each reporting a 0.2 s duration, well inside the 5 s instant window)
    # then a healthy one. Charged budget is exactly the happy path
    # (planning + worker + review == 3) plus the one spare iteration v0.36
    # requirement B needs past a verdict (a verdict on the last charged
    # iteration holds `exhausted`), so the run can only reach a verified
    # terminal state if both instant attempts were retried in place AND
    # refunded.
    #
    # Driven through the whole job loop (run_job) on scripted attempts, not
    # through a spawned engine and stub: the engine decides "instant" from
    # the attempt's own measured wall time (< INSTANT_FAILURE_MAX_DURATION_S),
    # so a loaded agent that took longer than 5 s to start the stub turned
    # the refused attempts into ordinary ones. The scripted attempt makes the
    # duration the test's input (see the broken-credentials test below).
    def plan(sup, _prompt):
        atomic_write_json(sup.run.root / "plan-proposal.json", {"version": 1, "tasks": [
            {"id": "001", "title": "do the one thing",
             "successCriteria": "the one thing named by `docs/the-one-thing.md` is done"},
        ]})
        r = _ok_result()
        r.final_text = "planned\n" + json.dumps(
            {"proposal_path": "plan-proposal.json", "summary": "planned"})
        return r

    def finish(sup, _prompt):
        task_id = sup.run.read_tasks()["tasks"][0]["id"]
        r = _ok_result()
        r.final_text = "done\n" + json.dumps({"verdict": "complete", "task_id": task_id})
        return r

    def verified(_sup, _prompt):
        r = _ok_result()
        r.final_text = "looks good\n" + json.dumps({"verdict": "verified"})
        return r

    sup = make_supervisor(
        tmp_path,
        ScriptedRunner({
            "planning": [plan],
            "worker": [lambda _sup, _prompt: _instant_infra(),
                       lambda _sup, _prompt: _instant_infra(),
                       finish],
            "review": [verified],
        }),
        run_id="refused-recovers", on_complete="exit", max_approaches=1,
        iterations=4, vigilant=False, contract_retry_max=0,
        infra_retry_backoff_s=[0.0], infra_retry_backoff_max_s=0.0,
        infra_outage_budget_s=60.0)
    sup.runner.sup = sup

    state = asyncio.run(asyncio.wait_for(sup.run_job(), scaled(30.0)))

    assert state == "succeeded"
    status = sup.run.read_status()
    assert status["state"] == "succeeded"
    assert status["verdict"] == "verified"
    assert status["iterationsUsed"] == 3, "instant infra attempts are refunded"
    assert status["approach"] == 1

    infra = _events(sup.run, "infra_retry")
    assert [ev["attempt"] for ev in infra] == [1, 2]
    assert all(ev["instantFailure"] is True for ev in infra), infra
    assert all(REFUSED in ev["error"] for ev in infra)
    metas = [json.loads((d / "meta.json").read_text())
             for d in sorted((sup.run.root / "iterations").iterdir())]
    assert [m["faultClass"] for m in metas] == [None, "infra", "infra", None, None]


def test_broken_credentials_still_fail_fast_not_after_the_outage_budget(tmp_path):
    # The missing-credential shape, on the DEFAULT 4h outage budget (task
    # 010, B.4: the backoff schedule is the shared launcher's all-zero one --
    # the carve-out, not the schedule and not the budget, is what stops this
    # run, and the schedule's own seconds were never the subject here): the
    # run must be over at once. Every attempt fails identically and
    # instantly.
    #
    # Driven through the whole job loop (run_job) on scripted attempts that
    # report a 0.6 s duration, not through a spawned engine and stub: the
    # engine decides "instant" from the attempt's own measured wall time
    # (< INSTANT_FAILURE_MAX_DURATION_S), so a loaded agent that took longer
    # than 5 s to start the stub turned the third identical failure into an
    # ordinary one (five planning iterations, main build 120). The scripted
    # attempt makes the duration the test's input, as the unit half does.
    sup = make_supervisor(
        tmp_path, ScriptedRunner({"planning": [lambda _sup, _prompt: _instant_crash()]}),
        run_id="broken-credentials", on_complete="exit", max_approaches=3,
        iterations=30, infra_retry_backoff_s=[0.0], infra_retry_backoff_max_s=0.0,
        infra_outage_budget_s=14_400.0)
    sup.runner.sup = sup

    state = asyncio.run(asyncio.wait_for(sup.run_job(), scaled(30.0)))

    assert state == "aborted"
    status = sup.run.read_status()
    assert status["state"] == "aborted"
    assert "credential" in status["reason"].lower()
    assert status["approach"] == 1, "no approach burned on a broken environment"
    # Exactly MAX_CONSECUTIVE_INSTANT_FAILURES attempts, all of them planning.
    iters = sorted((sup.run.root / "iterations").iterdir())
    assert [json.loads((d / "meta.json").read_text())["phase"] for d in iters] == \
        ["planning"] * 3
