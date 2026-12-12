"""H.3: a protected task-record write that fails twice ends the run as the
resumable `record_write` infrastructure fault.

One failure is repaired by `privsep.write_protected_tasks_json` and the run
continues; a failure that survives the repair ends the run `aborted` with
`faultClass: "record_write"` on status.json and on a `run.fault` event, no
reflect iteration, and a `resume` over the same run dir continues the
approach from the last record that landed and finishes the job.
"""

from __future__ import annotations

import asyncio

from tests.component.engine.test_engine_finishing_state import (
    _events,
    _finish_task,
    _plan,
    _review_ok,
    _supervisor,
)

from ralphd.engine import privsep
from ralphd.engine.state import RunDir
from tests.event_wait import scaled


def _bounded(coro, timeout: float = 30.0):
    return asyncio.run(asyncio.wait_for(coro, scaled(timeout)))


class _RecordWrites:
    """Fails `_write_protected_once` for the writes that follow `arm()`:
    `failures` consecutive PermissionErrors, then success."""

    def __init__(self, monkeypatch, failures: int):
        self.real = privsep._write_protected_once
        self.failures = failures
        self.armed = False
        self.raised = 0
        monkeypatch.setattr(privsep, "_write_protected_once", self)

    def arm(self) -> None:
        self.armed = True

    def disarm(self) -> None:
        self.armed = False

    def __call__(self, protected_path, view_path, text):
        if self.armed and self.raised < self.failures:
            self.raised += 1
            raise PermissionError(13, "Permission denied", str(protected_path))
        return self.real(protected_path, view_path, text)


def _arming_finish(writes: _RecordWrites):
    def step(sup):
        writes.arm()          # the engine records this task's outcome next
        return _finish_task(sup)
    return step


def test_one_failed_write_is_repaired_and_the_run_continues(
        tmp_path, monkeypatch):
    writes = _RecordWrites(monkeypatch, failures=1)
    root = tmp_path / "run"
    RunDir(root=root).update_status(state="starting")
    sup = _supervisor(root, [_plan, _arming_finish(writes), _review_ok])
    assert _bounded(sup.run_job()) == "succeeded"
    assert writes.raised == 1
    status = sup.run.read_status()
    assert status.get("faultClass") is None
    assert not _events(root, "run.fault")


def test_a_second_failure_ends_the_run_as_a_record_write_fault(
        tmp_path, monkeypatch):
    writes = _RecordWrites(monkeypatch, failures=2)
    root = tmp_path / "run"
    RunDir(root=root).update_status(state="starting")
    sup = _supervisor(root, [_plan, _arming_finish(writes), _review_ok])
    assert _bounded(sup.run_job()) == "aborted"
    assert writes.raised == 2
    status = sup.run.read_status()
    assert status["state"] == "aborted"
    assert status["faultClass"] == "record_write"
    assert "record_write" in status["reason"]
    [fault] = _events(root, "run.fault")
    assert fault["faultClass"] == "record_write"
    assert _events(root, "state")[-1]["state"] == "aborted"


def test_resume_continues_the_run_after_a_record_write_fault(
        tmp_path, monkeypatch):
    writes = _RecordWrites(monkeypatch, failures=2)
    root = tmp_path / "run"
    RunDir(root=root).update_status(state="starting")
    first = _supervisor(root, [_plan, _arming_finish(writes), _review_ok])
    assert _bounded(first.run_job()) == "aborted"
    assert first.run.read_status()["faultClass"] == "record_write"

    writes.disarm()           # the operator fixed the directory; `resume`
    resumed = _supervisor(root, [_finish_task, _review_ok])
    assert _bounded(resumed.run_job()) == "succeeded"
    status = resumed.run.read_status()
    assert status["state"] == "succeeded"
    assert status.get("faultClass") is None
    assert resumed.run.read_tasks()["tasks"][0]["status"] in (
        "completed", "validated")
