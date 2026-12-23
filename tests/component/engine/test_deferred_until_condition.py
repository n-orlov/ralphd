"""#329 (PRD E.1, E.4 state, E.7 lint): a worker's `verdict: "deferred"` may
carry an object-valued `until: {cmd, pollEvery, max}` -- a condition the
engine polls -- alone or with the optional time key `deferredUntil`.

* the report is accepted and `tasks.json` persists the condition with
  `pollStartedAt`, the absolute release deadline (`deadlineAt`) and a poll
  count; the release deadline is `pollStartedAt + max`, or the earlier of that
  and `deferredUntil`, and is also the task's stored `deferredUntil`;
* the lint refuses an empty `cmd`, a `pollEvery` under 30s, a report with
  neither `max` nor `deferredUntil`, and a release deadline past the run's own
  deadline, each through the existing contract ladder;
* the 0.40 report shape (`until` an ISO-8601 string) keeps working and
  persists no condition record (`tests/component/engine/
  test_deferred_verdict.py` is its unedited regression proof).

Fake hats and a fixed clock only: nothing sleeps and no poll runs here (the
poller is a later task).
"""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest

from ralphd.engine import contracts, transitions
from ralphd.engine.loop import LoopSupervisor
from ralphd.engine.runner import IterationResult
from ralphd.engine.state import RunDir, atomic_write_json, utc_from_epoch
from tests.conftest import scripted_supervisor
from tests.event_wait import scaled

TASK_1 = "001"
TASK_2 = "002"
REASON = "the staging build must finish before this can be measured"
CMD = "test -f build/done.marker"

# a fixed instant, so every persisted time is asserted exactly
NOW = 1_900_000_000.0
NOW_AT = utc_from_epoch(NOW)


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


def _tasks() -> list[dict]:
    return [
        {"id": TASK_1, "title": "measure the staging build",
         "status": "in-progress", "successCriteria": "the build is measured"},
        {"id": TASK_2, "title": "the other thing", "status": "pending",
         "successCriteria": "the other thing works"},
    ]


def _defer(until, **extra) -> dict:
    return {"verdict": "deferred", "reason": REASON, "until": until, **extra}


_supervisor = scripted_supervisor(run_id="e1-until-condition", iterations=15,
                                  max_approaches=1, vigilant=False,
                                  on_complete="exit",
                                  infra_outage_budget_s=1000.0)


def _run(root: Path, handlers: dict, **cfg_kw) -> tuple[LoopSupervisor, str]:
    """A resumed run (task 001 `in-progress`, planning skipped) whose clock
    stands at NOW; the job deadline is `job_timeout_s` after NOW."""
    RunDir(root=root).update_status(state="starting")
    sup = _supervisor(root, handlers, **cfg_kw)
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": _tasks()})
    sup.iterations_used = 1
    sup._now_epoch = lambda: NOW  # type: ignore[method-assign]
    sup._deadline_epoch = NOW + cfg_kw.get("job_timeout_s", 10**9)
    return sup, asyncio.run(asyncio.wait_for(sup._run_job_core(), scaled(30.0)))


def _events(root: Path) -> list[dict]:
    p = root / "events.jsonl"
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text().splitlines() if x.strip()]


def _record(sup: LoopSupervisor, task_id: str = TASK_1) -> dict:
    return next(t for t in sup.run.read_tasks()["tasks"]
                if t["id"] == task_id)


def _accepted(tmp_path, payload: dict) -> dict:
    sup, _state = _run(tmp_path / "run", {
        "worker": [lambda s, p: _reply(payload),
                   lambda s, p: _complete(TASK_2)],
        "review": [],
    }, iterations=3)
    # the deferral was applied (not refused through the ladder) and the
    # next dispatch took the other, independent task
    assert sup.runner.calls["worker"] == 2  # type: ignore[attr-defined]
    assert _record(sup, TASK_2)["status"] == "completed"
    return _record(sup)


# -- E.1/E.4: accepted and persisted ------------------------------------------


def test_the_schema_accepts_both_until_shapes():
    assert contracts.validate_payload(
        "worker", _defer({"cmd": CMD, "pollEvery": "30s", "max": "2h"})) == []
    assert contracts.validate_payload(
        "worker", _defer("2099-01-01T00:00:00Z")) == []
    assert contracts.validate_payload("worker", _defer(["not", "valid"]))


def test_an_until_condition_with_only_max_persists_the_poll_state(tmp_path):
    task = _accepted(tmp_path, _defer(
        {"cmd": CMD, "pollEvery": "45s", "max": "2h"}))

    assert task["status"] == "pending"
    release_at = utc_from_epoch(NOW + 7200)
    cond = task["deferredCondition"]
    assert cond["cmd"] == CMD
    assert cond["pollEvery"] == 45
    assert cond["pollStartedAt"] == NOW_AT
    assert cond["deadlineAt"] == release_at, (
        "with no deferredUntil key the release deadline comes from max")
    assert cond["pollCount"] == 0
    assert task["deferredReason"] == REASON
    assert task["deferredUntil"] == release_at, (
        "the scheduler holds the task back by deferredUntil")


def test_an_until_condition_with_deferred_until_releases_at_the_earlier(
        tmp_path):
    earlier = utc_from_epoch(NOW + 1800)
    task = _accepted(tmp_path, _defer(
        {"cmd": CMD, "pollEvery": 60, "max": "2h"}, deferredUntil=earlier))

    assert task["status"] == "pending"
    assert task["deferredUntil"] == earlier
    assert task["deferredCondition"]["deadlineAt"] == earlier
    assert task["deferredCondition"]["pollStartedAt"] == NOW_AT
    assert task["deferredCondition"]["pollCount"] == 0


def test_max_is_the_release_deadline_when_it_is_earlier_than_deferred_until(
        tmp_path):
    later = utc_from_epoch(NOW + 3 * 3600)
    task = _accepted(tmp_path / "x", _defer(
        {"cmd": CMD, "pollEvery": 60, "max": "10m"}, deferredUntil=later))

    assert task["deferredUntil"] == utc_from_epoch(NOW + 600)
    assert task["deferredCondition"]["deadlineAt"] == utc_from_epoch(
        NOW + 600)


def test_deferred_until_alone_with_an_object_until_is_a_valid_bound(tmp_path):
    bound = utc_from_epoch(NOW + 900)
    task = _accepted(tmp_path, _defer(
        {"cmd": CMD, "pollEvery": "30s"}, deferredUntil=bound))

    assert task["deferredUntil"] == bound
    assert task["deferredCondition"]["deadlineAt"] == bound
    assert "max" not in task["deferredCondition"]


# -- E.1: the lint, one test per refusal --------------------------------------


def _refused(tmp_path, payload: dict, needle: str, **cfg_kw) -> None:
    root = tmp_path / "run"
    sup, _state = _run(root, {
        "worker": [lambda s, p: _reply(payload)],
        "review": [],
    }, iterations=2, **cfg_kw)

    task = _record(sup)
    assert task["status"] == "in-progress", (
        "a refused report must not silently take the move anyway")
    assert "deferredUntil" not in task
    assert "deferredCondition" not in task

    events = _events(root)
    violations = [e for e in events if e.get("type") == "contract.violation"]
    assert len(violations) == sup.cfg.contract_retry_max + 1
    assert all(needle in " ".join(e["errors"]) for e in violations), (
        [e["errors"] for e in violations])
    assert sup.runner.calls["worker"] == sup.cfg.contract_retry_max + 1  # type: ignore[attr-defined]


def test_an_empty_cmd_is_refused_through_the_ladder(tmp_path):
    _refused(tmp_path, _defer({"cmd": "  ", "pollEvery": "60s", "max": "1h"}),
             "until.cmd")


def test_a_poll_every_under_thirty_seconds_is_refused_through_the_ladder(
        tmp_path):
    _refused(tmp_path, _defer({"cmd": CMD, "pollEvery": "29s", "max": "1h"}),
             "at least 30s")


def test_a_condition_with_neither_max_nor_deferred_until_is_refused(tmp_path):
    _refused(tmp_path, _defer({"cmd": CMD, "pollEvery": "60s"}),
             "needs a bound")


def test_a_release_deadline_past_the_run_deadline_is_refused_naming_it(
        tmp_path):
    # the run deadline is NOW + 1h; max is 2h, deferredUntil 3h: the EARLIER
    # of the two (2h) is past it
    late = utc_from_epoch(NOW + 3 * 3600)
    _refused(tmp_path, _defer({"cmd": CMD, "pollEvery": "60s", "max": "2h"},
                              deferredUntil=late),
             "job deadline", job_timeout_s=3600)


# -- the 0.40 shape ------------------------------------------------------------


def test_a_legacy_string_until_persists_no_condition_record(tmp_path):
    until = utc_from_epoch(NOW + 3600)
    task = _accepted(tmp_path, _defer(until))

    assert task["status"] == "pending"
    assert task["deferredUntil"] == until
    assert "deferredCondition" not in task
    assert "pollStartedAt" not in json.dumps(task)
    assert "pollCount" not in json.dumps(task)


def test_a_string_until_with_deferred_until_is_not_a_report_shape():
    assert transitions.worker_deferred_report_errors(
        {"verdict": "deferred", "reason": REASON,
         "until": "2099-01-01T00:00:00Z",
         "deferredUntil": "2098-01-01T00:00:00Z"})


# -- E.1: a unit-suffixed duration converts exactly ------------------------------


@pytest.mark.parametrize("value,number,unit_us", [
    ("0.600000075m", "0.600000075", 60_000_000),
    ("1.800000225m", "1.800000225", 60_000_000),
    ("0.0100000012500000000001h", "0.0100000012500000000001", 3_600_000_000),
    ("30.0000005s", "30.0000005", 1_000_000),
    ("31.2345674", "31.2345674", 1_000_000),
    (" 2.5H ", "2.5", 3_600_000_000),
    ("1e-1m", "0.1", 60_000_000),
    (45, "45", 1_000_000),
    (30.1, "30.1", 1_000_000),
    (34.5067895, "34.5067895", 1_000_000),
])
def test_a_duration_converts_to_microseconds_with_no_float_rounding(
        value, number, unit_us):
    """The number is read as the decimal it is written as and the unit is
    applied in rational arithmetic: `"0.600000075m"` is exactly
    36000004.5 us (the float product `0.600000075 * 60` is
    36.000004499999996 s); a JSON number is the decimal of its repr."""
    exact = Fraction(Decimal(number)) * unit_us
    assert transitions.parse_until_duration_us(value) == exact
    text = transitions.duration_us_text(exact)
    assert Fraction(text) == exact and "e" not in text.lower()
    assert transitions.parse_until_duration_s(value) == float(exact / 10**6)


def test_the_minute_form_probe_is_exactly_thirty_six_seconds_and_a_half_us():
    assert transitions.parse_until_duration_us("0.600000075m") == Fraction(
        72_000_009, 2)
    assert transitions.duration_us_text(Fraction(72_000_009, 2)) == (
        "36000004.5")
    assert transitions.parse_until_duration_s("0.600000075m") == 36.0000045


@pytest.mark.parametrize("value", [
    "inf", "Infinity", "nan", "-5m", "0s", "1e-999999999s", "1e999999999m",
    "abc", "m", "", "  ", True, None, [], 0, -1.5, float("inf"),
    float("nan"), "1e400s"])
def test_a_value_that_is_not_a_finite_positive_duration_parses_to_none(
        value):
    assert transitions.parse_until_duration_s(value) is None


def test_an_infinite_poll_every_is_refused_through_the_ladder(tmp_path):
    _refused(tmp_path, _defer({"cmd": CMD, "pollEvery": "infs", "max": "1h"}),
             "until.pollEvery")


def test_a_minute_form_condition_persists_its_exact_cadence_and_deadline(
        tmp_path):
    """`pollEvery` keeps its nearest float for display and the poll bound;
    `pollEveryUs` keeps the cadence exactly, and the deadline is
    `pollStartedAt + max` with `max`'s unit applied exactly."""
    task = _accepted(tmp_path, _defer(
        {"cmd": CMD, "pollEvery": "0.600000075m", "max": "1.800000225m"}))
    cond = task["deferredCondition"]
    assert cond["pollEvery"] == 36.0000045
    assert cond["pollEveryUs"] == "36000004.5"
    assert cond["max"] == 108.0000135
    assert cond["deadlineAt"] == utc_from_epoch(NOW + 108)[:-1] + (
        ".000014Z")
    assert task["deferredUntil"] == cond["deadlineAt"]
