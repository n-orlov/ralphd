"""Task 015 (#5): `POST /retry` wakes an infra backoff wait immediately.

The wrapper's backoff is an interruptible `asyncio.Event` race
(`LoopSupervisor._wait_out_backoff` / `self._retry_now`), shaped like
`_pause`, so an operator who can see the endpoint is healthy again does not
have to sit out a 5-minute countdown. These tests drive the *real* wait (no
stubbed sleep) through the *real* HTTP route (ASGI, same event loop as the
loop task) and assert the wake branch, the outage-budget episode-clock reset, the
409 paths, and the deliberate non-overlap with `/resume` and steering.
"""

from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest
from tests.component.engine.test_infra_retry_schedule import INFRA_ERROR, _infra_result, _ok_result

from ralphd.engine import loop as loop_module
from ralphd.engine import petitions
from ralphd.engine.api import create_app
from ralphd.engine.config import JobConfig
from ralphd.engine.loop import LoopSupervisor
from ralphd.engine.runner import IterationResult
from ralphd.engine.state import RunDir, parse_utc, read_events
from tests.conftest import supervisor_factory
from tests.event_wait import scaled

# Task 047 (B.4 cure): this module tests the backoff/retry schedule itself,
# so it opts out of tests/conftest.py's autouse class-level
# LoopSupervisor._wait_out_backoff stub (see REAL_BACKOFF_MARKER there).
pytestmark = pytest.mark.real_backoff

# Long enough that a test finishing quickly can only mean the wait was woken.
LONG_BACKOFF = 30.0


_supervisor = supervisor_factory(run_id="unit", status={"state": "running", "health": "ok",
                                 "infraWait": None}, infra_retry_backoff_s=[LONG_BACKOFF,
                                 LONG_BACKOFF + 10.0], infra_retry_backoff_max_s=300.0,
                                 infra_outage_budget_s=1000.0, no_backoff=False, real_sleep=True)


class SkewedClock:
    """A deterministic `time` stand-in for the supervisor module: the real
    clock plus an explicit skew the test advances. `asyncio` keeps its own
    clock, so the wait is still the production race; only the seconds the
    supervisor *measures* are made exact -- no test bound depends on how
    fast the host ran."""

    def __init__(self) -> None:
        self.skew = 0.0

    def monotonic(self) -> float:
        return time.monotonic() + self.skew

    def __getattr__(self, name):
        return getattr(time, name)


def _skewed_clock(monkeypatch) -> SkewedClock:
    clock = SkewedClock()
    monkeypatch.setattr(loop_module, "time", clock)
    return clock


def _feed(sup: LoopSupervisor, results: list[IterationResult]) -> list[str]:
    """Feeds `results` to the wrapper one attempt at a time (last repeats)."""
    calls: list[str] = []

    async def fake_once(phase, extra="", prompt_name=None, tier=None, task_id=None):
        calls.append(phase)
        return results[min(len(calls) - 1, len(results) - 1)]

    sup._run_iteration_once = fake_once  # type: ignore[method-assign]
    return calls


def _client(sup: LoopSupervisor) -> httpx.AsyncClient:
    app = create_app(sup.cfg, sup.run, sup)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                             base_url="http://engine")


def _events(run: RunDir, type_: str) -> list[dict]:
    log = run.root / "events.jsonl"
    lines = log.read_text().splitlines() if log.exists() else []
    return [ev for ev in (json.loads(x) for x in lines) if ev.get("type") == type_]


def _instrument_waits(sup: LoopSupervisor,
                      returned: list[tuple[float, bool]] | None = None) -> list[float]:
    """Records every real backoff wait as it *starts* (the wait itself is the
    production one -- nothing is stubbed), so a test can tell wait #2 from
    wait #1 without racing the `_infra_waiting` flag. When `returned` is
    given, each wait's own `(seconds waited, woken-by-retry-now)` result is
    appended to it too: that is the wake branch the wait returned on."""
    real = sup._wait_out_backoff
    started: list[float] = []

    async def wrapped(backoff):
        started.append(backoff)
        result = await real(backoff)
        if returned is not None:
            returned.append(result)
        return result

    sup._wait_out_backoff = wrapped  # type: ignore[method-assign]
    return started


async def _retry_when_waiting(client, sup: LoopSupervisor,
                             started: list[float], times: int) -> list[int]:
    """For each of the first `times` backoff waits: waits until the loop is
    parked in it, then POSTs /retry. Returns the response status codes."""
    codes: list[int] = []
    for n in range(1, times + 1):
        deadline = time.monotonic() + scaled(15.0)
        while not (len(started) >= n and sup._infra_waiting):
            assert time.monotonic() < deadline, f"backoff wait #{n} never started"
            await asyncio.sleep(0.01)
        codes.append((await client.post("/retry")).status_code)
    return codes


@pytest.mark.asyncio
async def test_post_retry_cuts_a_long_backoff_short(tmp_path):
    sup = _supervisor(tmp_path)
    _feed(sup, [_infra_result(), _infra_result(), _ok_result()])
    wakes: list[tuple[float, bool]] = []
    started = _instrument_waits(sup, wakes)

    async with _client(sup) as client:
        task = asyncio.ensure_future(sup.run_iteration("worker"))
        codes = await _retry_when_waiting(client, sup, started, times=2)
        result = await asyncio.wait_for(task, timeout=scaled(10))

    assert codes == [200, 200]
    assert not result.error_message, "the third attempt succeeded"
    # Two 30s+ backoffs were scheduled; both returned on the retry-now wake
    # branch (`woken`), not on their timer, so neither long backoff was slept.
    assert started == [LONG_BACKOFF, LONG_BACKOFF + 10.0]
    assert [woken for _, woken in wakes] == [True, True], \
        f"backoff was not cut short by the retry wake: {wakes}"
    assert [ev["backoffS"] for ev in _events(sup.run, "infra_retry")] == [
        LONG_BACKOFF, LONG_BACKOFF + 10.0], \
        "the attempt counter (and so the escalating schedule) survives a manual retry"
    # The manual retries are on the record, not just in the response.
    manual = _events(sup.run, "infra_retry_now")
    assert len(manual) == 2
    assert manual[0]["source"] == "operator"
    assert manual[0]["phase"] == "worker" and manual[0]["error"] == INFRA_ERROR


@pytest.mark.asyncio
@pytest.mark.parametrize("measured_s", [0.0, 3.0, 7.5])
async def test_post_retry_resets_the_outage_budget_episode_clock(tmp_path, monkeypatch,
                                                                 measured_s):
    """The episode clock restarts on a manual retry whatever the wait measured;
    the seconds booked are the wait's own returned seconds (an exact fake-clock
    figure), never judged against a wall-time cutoff."""
    sup = _supervisor(tmp_path)
    _feed(sup, [_infra_result(), _infra_result(), _ok_result()])
    clock = _skewed_clock(monkeypatch)
    wakes: list[tuple[float, bool]] = []
    started = _instrument_waits(sup, wakes)

    async with _client(sup) as client:
        task = asyncio.ensure_future(sup.run_iteration("worker"))
        for n in (1, 2):
            while not (len(started) >= n and sup._infra_waiting):
                await asyncio.sleep(0.01)
            clock.skew += measured_s  # the fake clock moves while the wait is parked
            assert (await client.post("/retry")).status_code == 200
        await asyncio.wait_for(task, timeout=scaled(10))

    # Both waits returned on the retry wake branch: neither long backoff was slept.
    assert [woken for _, woken in wakes] == [True, True], wakes
    # Attempt 2 opened with a *zeroed* cumulative wait even though attempt 1
    # really did wait: the manual retry restarted the outage budget.
    assert [ev["waitedS"] for ev in _events(sup.run, "infra_retry")] == [0.0, 0.0]
    # The seconds booked are exactly the observed waits (each at least the
    # fake-clock advance, never the 30s backoff that was cut short) ...
    observed = [waited for waited, _ in wakes]
    assert all(measured_s <= w < LONG_BACKOFF for w in observed), observed
    total = json.loads((sup.run.root / "status.json").read_text())["infraWaitTotalS"]
    waits = [ev["waitedS"] for ev in _events(sup.run, "deadline_extended")]
    assert waits == pytest.approx(observed, abs=0.001)
    assert total == pytest.approx(sum(observed), abs=0.002)
    assert total >= 2 * measured_s
    if measured_s * 2 > 5.0:
        # correctly woken waits may add up to more than five seconds
        assert total > 5.0
    assert sup._infra_wait_total_s == pytest.approx(sum(observed), abs=0.002)


@pytest.mark.asyncio
async def test_post_retry_409s_when_the_run_is_not_waiting(tmp_path):
    sup = _supervisor(tmp_path)
    async with _client(sup) as client:
        resp = await client.post("/retry")
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["title"] == "not waiting on an infra fault"
    assert "infraWait" in detail["detail"]
    # The message points at the right verb for the *other* held state.
    assert "/resume" in detail["detail"]
    assert not _events(sup.run, "infra_retry_now")


@pytest.mark.asyncio
async def test_post_retry_409s_on_a_finished_job(tmp_path):
    sup = _supervisor(tmp_path)
    sup.run.update_status(state="succeeded")
    async with _client(sup) as client:
        resp = await client.post("/retry")
    assert resp.status_code == 409
    assert resp.json()["detail"]["title"] == "job finished"


@pytest.mark.asyncio
async def test_post_retry_does_not_unpause_or_touch_steering(tmp_path):
    sup = _supervisor(tmp_path)
    _feed(sup, [_infra_result(), _ok_result()])
    started = _instrument_waits(sup)
    sup.pause()
    assert not sup._pause.is_set()

    async with _client(sup) as client:
        task = asyncio.ensure_future(sup.run_iteration("worker"))
        assert await _retry_when_waiting(client, sup, started, times=1) == [200]
        await asyncio.wait_for(task, timeout=scaled(10))

    # /retry is only about the backoff wait: the run is still paused (that is
    # /resume's job) and no steering was consumed or created.
    assert not sup._pause.is_set(), "/retry must not unpause a paused run"
    assert sup.run.pending_steering() == []
    assert not list(sup.run.steering_dir.glob("*.md"))


def _rate_limited_result(resets_at: float) -> IterationResult:
    info = {"status": "rejected", "rateLimitType": "five_hour",
            "resetsAt": resets_at,
            "unifiedWindows": {"five_hour": {"resetsAt": resets_at}}}
    r = IterationResult(exit_code=1, harness="claude-code", rate_limit=info,
                        rate_limit_fresh=True, http_status=429,
                        error_type="rate_limit")
    r.error_message = "429 rate_limit: API Error: 429 rate_limit_error"
    r.duration_s = 2.0
    return r


@pytest.mark.asyncio
async def test_post_retry_wakes_a_rate_limit_wait(tmp_path, monkeypatch):
    """v0.30 F.2: `retry_now()` accepts a rate-limit wait too. A real 30 s
    wait (reset 30 s away, no jitter) ends at once on POST /retry, the same
    work re-runs, and the event names the rate-limit wait."""
    sup = _supervisor(tmp_path)
    sup._rate_limit_jitter_s = lambda: 0.0  # type: ignore[method-assign]
    clock = _skewed_clock(monkeypatch)
    calls = _feed(sup, [_rate_limited_result(time.time() + LONG_BACKOFF),
                        _ok_result()])
    wakes: list[tuple[float, bool]] = []
    started = _instrument_waits(sup, wakes)

    async with _client(sup) as client:
        task = asyncio.ensure_future(sup.run_iteration("worker"))
        deadline = time.monotonic() + scaled(15.0)
        while not (started and sup._rate_limit_waiting):
            assert time.monotonic() < deadline, "the rate-limit wait never started"
            await asyncio.sleep(0.01)
        assert started[0] > LONG_BACKOFF - 5.0
        clock.skew += 6.0  # a correctly woken wait of more than five seconds
        resp = await client.post("/retry")
        result = await asyncio.wait_for(task, timeout=scaled(10))

    assert resp.status_code == 200
    assert not result.error_message, "the re-run attempt succeeded"
    assert calls == ["worker", "worker"]
    # The one rate-limit wait returned on the retry-now wake branch, so the
    # ~30 s reset was not slept out.
    assert len(wakes) == 1 and wakes[0][1] is True, \
        f"the rate-limit wait was not woken by retry: {wakes}"
    manual = _events(sup.run, "infra_retry_now")
    assert len(manual) == 1 and manual[0]["phase"] == "worker"
    assert manual[0]["rateLimitWait"]["type"] == "five_hour"
    assert _events(sup.run, "rate_limit_wait_ended")[0]["wokenBy"] == "retry"
    # only the seconds actually waited extend the deadline: the deadline
    # extension books exactly the wait's own returned seconds (no bound on
    # how long that measured wait took -- the wake branch above proves it)
    waited = _events(sup.run, "deadline_extended")[0]
    assert waited["reason"] == "rate limit wait"
    assert waited["waitedS"] == pytest.approx(wakes[0][0], abs=0.01)
    assert 6.0 <= wakes[0][0] < started[0], \
        "the wake booked the observed (fake-clock) seconds, not the full reset"
    # the infra outage clock was never involved
    assert _events(sup.run, "infra_retry") == []


def test_a_backoff_reminds_of_what_waits_for_the_supervisor(tmp_path):
    """PRD v0.46 R4.4: one long wait, looked at slice by slice on a fake clock."""
    sup = _supervisor(tmp_path, tasks=[{
        "id": "001", "title": "t", "status": "petitioned",
        "successCriteria": "c", "dependsOn": []}])
    doc = sup.run.read_tasks()
    petitions.file_petition(
        doc, approach=1, task_id="001", obligation="c", ptype="external",
        evidence="e", filed_at="2026-01-01T00:00:00Z")
    sup.run.write_tasks(doc)
    clock = [parse_utc("2026-01-01T00:59:00Z")]
    sup._now_epoch = lambda: clock[0]
    sup._INPUT_WAIT_SLICE_S = 0.001
    look, looks = sup._remind_if_due, []

    def a_minute_passes():
        looks.append(look())
        clock[0] += 60
        if len(looks) == 3:
            sup.retry_now()

    sup._remind_if_due = a_minute_passes
    _, woken = asyncio.run(asyncio.wait_for(
        sup._wait_out_backoff(scaled(LONG_BACKOFF)), scaled(10)))

    assert woken
    assert [e["items"] for e in read_events(
        sup.run.root, ("input.reminder",))] == [["P1"]]
    assert looks == [parse_utc(f"2026-01-01T0{h}:00:00Z") for h in (1, 3, 3)]
