"""Task 002 (#15): the hardened `tasks.json` read path.

`tasks.json` is written by the agent, not the engine, so any reader can land
inside a rewrite window. These tests pin the three-way result
(absent / unparseable / parsed-empty), the bounded re-read, the last-good
fallback and its survival across an engine restart, and the property the whole
feature exists for: a reader polling a file that is being rewritten never
observes an empty task list.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from ralphd.engine import privsep
from ralphd.engine import state as state_mod
from ralphd.engine.state import (
    TASKS_LAST_GOOD_NAME,
    RunDir,
    read_json,
    read_tasks_doc,
)

PLAN = {
    "version": 1,
    "tasks": [
        {"id": "001", "title": "one", "status": "completed"},
        {"id": "002", "title": "two", "status": "in-progress"},
        {"id": "003", "title": "three", "status": "pending"},
    ],
}


def _write(root: Path, doc: dict) -> None:
    (root / "tasks.json").write_text(json.dumps(doc, indent=2) + "\n")


def _forget_process_cache() -> None:
    """Drop the in-memory last-good map -- what an engine restart looks like."""
    with state_mod._tasks_last_good_lock:
        state_mod._tasks_last_good.clear()


# -- the three-way distinction ---------------------------------------------

def test_absent_tasks_file_is_absent_not_stale(tmp_path):
    _forget_process_cache()
    res = read_tasks_doc(tmp_path)
    assert (res.source, res.stale, res.tasks, res.present) == ("absent", False, [], False)
    assert res.counts == {"total": 0}


def test_parsed_but_empty_plan_is_the_truth(tmp_path):
    _forget_process_cache()
    _write(tmp_path, {"version": 1, "tasks": []})
    res = read_tasks_doc(tmp_path)
    assert (res.source, res.stale, res.tasks) == ("file", False, [])
    # ... and is distinguishable from "no plan at all"
    assert res.present is True


def test_unparseable_serves_last_good_flagged_stale(tmp_path):
    _forget_process_cache()
    _write(tmp_path, PLAN)
    assert read_tasks_doc(tmp_path).source == "file"
    (tmp_path / "tasks.json").write_text('{"version": 1, "tas')
    res = read_tasks_doc(tmp_path, attempts=2, delay=0.001)
    assert res.source == "last-good"
    assert res.stale is True
    assert res.doc == PLAN
    assert [t["id"] for t in res.tasks] == ["001", "002", "003"]
    assert "JSONDecodeError" in (res.error or "")


def test_unparseable_with_no_last_good_is_unreadable_not_empty(tmp_path):
    _forget_process_cache()
    (tmp_path / "tasks.json").write_text("{{{")
    res = read_tasks_doc(tmp_path, attempts=2, delay=0.001)
    assert res.source == "unreadable"
    assert res.stale is True
    assert res.tasks == []
    # emptiness here is ignorance, and says so: present + stale, not absent
    assert res.present is True


def test_valid_json_of_the_wrong_shape_is_treated_as_unparseable(tmp_path):
    _forget_process_cache()
    _write(tmp_path, PLAN)
    read_tasks_doc(tmp_path)
    (tmp_path / "tasks.json").write_text("[1, 2, 3]")
    res = read_tasks_doc(tmp_path, attempts=1)
    assert res.source == "last-good"
    assert res.doc == PLAN


# -- bounded re-read --------------------------------------------------------

def test_bounded_reread_recovers_a_write_that_lands_mid_read(tmp_path):
    _forget_process_cache()
    (tmp_path / "tasks.json").write_text('{"version": 1, "tas')

    def finish_the_write():
        time.sleep(0.02)
        _write(tmp_path, PLAN)

    writer = threading.Thread(target=finish_the_write)
    writer.start()
    try:
        res = read_tasks_doc(tmp_path, attempts=40, delay=0.01)
    finally:
        writer.join()
    # fresh data off disk, no fallback, not stale
    assert (res.source, res.stale) == ("file", False)
    assert res.doc == PLAN


def test_happy_path_does_a_single_read(tmp_path, monkeypatch):
    _forget_process_cache()
    _write(tmp_path, PLAN)
    slept: list[float] = []
    monkeypatch.setattr(state_mod.time, "sleep", lambda s: slept.append(s))
    assert read_tasks_doc(tmp_path).source == "file"
    assert slept == []


# -- the last-good cache file ----------------------------------------------

def test_no_cache_file_is_written_on_the_happy_path(tmp_path):
    _forget_process_cache()
    _write(tmp_path, PLAN)
    for _ in range(3):
        read_tasks_doc(tmp_path)
    assert not (tmp_path / TASKS_LAST_GOOD_NAME).exists()


def test_last_good_survives_an_engine_restart(tmp_path):
    _forget_process_cache()
    _write(tmp_path, PLAN)
    read_tasks_doc(tmp_path)                      # populates the in-memory copy
    (tmp_path / "tasks.json").write_text('{"version": 1, "tas')
    assert read_tasks_doc(tmp_path, attempts=1).source == "last-good"
    cache = tmp_path / TASKS_LAST_GOOD_NAME       # persisted only now
    assert json.loads(cache.read_text()) == PLAN

    _forget_process_cache()                        # engine restart
    res = read_tasks_doc(tmp_path, attempts=1)
    assert res.source == "last-good"
    assert res.stale is True
    assert res.doc == PLAN


def test_persist_false_never_writes_into_the_run_dir(tmp_path):
    _forget_process_cache()
    _write(tmp_path, PLAN)
    read_tasks_doc(tmp_path, persist=False)
    (tmp_path / "tasks.json").write_text("nope")
    res = read_tasks_doc(tmp_path, attempts=1, persist=False)
    assert res.source == "last-good"
    assert not (tmp_path / TASKS_LAST_GOOD_NAME).exists()


# -- the property the feature exists for -----------------------------------

def test_a_poller_never_observes_an_empty_list_during_agent_rewrites(tmp_path):
    """Agent-style truncate + rewrite in a loop; every poll sees the plan."""
    _forget_process_cache()
    _write(tmp_path, PLAN)
    read_tasks_doc(tmp_path)
    stop = threading.Event()
    tasks_file = tmp_path / "tasks.json"

    def rewriter():
        while not stop.is_set():
            # non-atomic write, exactly like a naive `json.dump(open(...))`
            with open(tasks_file, "w") as fh:
                fh.write('{"version": 1, "tasks": [')
                fh.flush()
                time.sleep(0.001)
                fh.write(json.dumps(PLAN["tasks"])[1:-1])
                fh.write("]}")
            time.sleep(0.001)

    writer = threading.Thread(target=rewriter)
    writer.start()
    try:
        observations = []
        for _ in range(300):
            res = read_tasks_doc(tmp_path, attempts=3, delay=0.005)
            observations.append((res.source, len(res.tasks), res.counts["total"]))
        # Control: the pre-task-002 reader (`read_json(path, {})`) really does
        # observe the plan as empty on this exact workload -- otherwise the
        # assertions above would pass on a workload that never races.
        # The naive reads are microseconds apart, so a fast agent can finish a fixed 300 of them inside one
        # of the writer's whole-file windows: keep reading until one lands in a half-written file (a window
        # opens every couple of milliseconds, so this ends at the first race), capped so a reader that can
        # never race still fails the assertion below instead of looping.
        naive_empty = 0
        for _ in range(200_000):
            if not (read_json(tasks_file, {}) or {}).get("tasks"):
                naive_empty += 1
                break
    finally:
        stop.set()
        writer.join()
    assert all(n == 3 for _, n, _ in observations), observations
    assert all(total == 3 for _, _, total in observations), observations
    assert all(src in ("file", "last-good") for src, _, _ in observations)
    assert naive_empty > 0, "the rewrite workload never raced"


# -- RunDir integration -----------------------------------------------------

def test_rundir_read_tasks_uses_the_hardened_path(tmp_path, monkeypatch):
    """Task 004 (requirement B): `RunDir.read_tasks()`/`read_tasks_result()`
    read the PROTECTED copy (`protected_tasks_dir`), never `tasks_file` (the
    agent-readable view) -- so this exercises the hardened path against
    the authoritative location the engine actually reads."""
    _forget_process_cache()
    run = RunDir(root=tmp_path)
    run.protected_tasks_dir.mkdir(parents=True, exist_ok=True)
    _write(run.protected_tasks_dir, PLAN)
    assert run.read_tasks() == PLAN
    assert run.read_tasks_result().source == "file"
    run.protected_tasks_file.write_text('{"version": 1, "tas')
    assert run.read_tasks() == PLAN               # not {}
    res = run.read_tasks_result()
    assert (res.source, res.stale) == ("last-good", True)
    assert res.counts == {"total": 3, "completed": 1, "inProgress": 1, "pending": 1}

    # ... and with a record mount in force (task 004's second attempt: the
    # authoritative copy lives OUTSIDE the agent-owned run dir, under
    # `privsep.task_record_dir()`, whose every container ancestor is
    # root-owned) the read follows it there and never falls back into the
    # run dir at all -- not onto the view copy, and not onto a
    # `.tasks-protected` directory an agent planted in the run root, which
    # is exactly how the first attempt was falsified.
    record = tmp_path / "record-mount"
    record.mkdir()
    monkeypatch.setenv(privsep.TASK_RECORD_DIR_ENV, str(record))
    _forget_process_cache()
    mounted = RunDir(root=tmp_path / "mounted-run")
    assert mounted.protected_tasks_dir == record
    mounted.write_tasks(PLAN)
    assert json.loads((record / "tasks.json").read_text()) == PLAN
    assert json.loads(mounted.tasks_file.read_text()) == PLAN     # the view
    assert not (mounted.root / privsep.PROTECTED_TASKS_DIRNAME).exists()
    substituted = {"version": 1, "tasks": [
        {"id": "1", "title": "substituted", "successCriteria": "x",
         "status": "pending"}]}
    mounted.tasks_file.write_text(json.dumps(substituted))
    planted = mounted.root / privsep.PROTECTED_TASKS_DIRNAME
    planted.mkdir()
    (planted / "tasks.json").write_text(json.dumps(substituted))
    assert mounted.read_tasks() == PLAN, (
        "a planted run-dir record reached the engine's own read -- requirement "
        "B.1's ancestor clause")

    # a run dir carrying the FIRST attempt's in-run-dir record is lifted
    # into the mount once, at startup (`privsep.migrate_task_record`,
    # called from `engine.main.amain()` before the API listens and before
    # any iteration exists), and the superseded copy is removed rather than
    # left behind as a second, agent-writable source of truth.
    record2 = tmp_path / "record-mount-2"
    record2.mkdir()
    monkeypatch.setenv(privsep.TASK_RECORD_DIR_ENV, str(record2))
    _forget_process_cache()
    legacy_run = RunDir(root=tmp_path / "legacy-run")
    legacy_dir = privsep.legacy_protected_tasks_dir(legacy_run.root)
    legacy_dir.mkdir(parents=True)
    _write(legacy_dir, PLAN)
    privsep.migrate_task_record(legacy_run)
    assert json.loads((record2 / "tasks.json").read_text()) == PLAN
    assert not legacy_dir.exists()
    assert legacy_run.read_tasks() == PLAN


def test_rundir_read_tasks_on_a_run_dir_with_no_plan(tmp_path):
    _forget_process_cache()
    run = RunDir(root=tmp_path)
    assert run.read_tasks() == {}
    assert run.read_tasks_result().source == "absent"


# -- PRD v0.42 B.3.2: an out-of-band edit of the tasks.json view ------------

def _external_edit_events(run: RunDir) -> list[dict]:
    lines = (run.root / "events.jsonl").read_text().splitlines() \
        if (run.root / "events.jsonl").exists() else []
    return [e for e in map(json.loads, lines)
            if e["type"] == "plan.external_edit_refused"]


def test_an_out_of_band_write_to_tasks_json_is_reported_and_undone(tmp_path):
    _forget_process_cache()
    run = RunDir(root=tmp_path)
    run.write_tasks(PLAN)
    forged = json.loads(json.dumps(PLAN))
    forged["tasks"][1]["status"] = "completed"
    run.tasks_file.write_text(json.dumps(forged))   # a host edit of the view
    assert run.read_tasks() == PLAN                 # the engine never reads it

    advanced = json.loads(json.dumps(PLAN))
    advanced["tasks"][2]["status"] = "in-progress"
    run.write_tasks(advanced)                       # the next plan write

    events = _external_edit_events(run)
    assert len(events) == 1
    message = events[0]["message"]
    assert "steer" in message and "amend --reopen" in message
    assert events[0]["taskIds"] == ["002"]
    assert run.read_tasks() == advanced             # the engine's plan stands
    assert json.loads(run.tasks_file.read_text()) == advanced   # view restored


def test_an_unparseable_view_is_reported_too(tmp_path):
    _forget_process_cache()
    run = RunDir(root=tmp_path)
    run.write_tasks(PLAN)
    run.tasks_file.write_text('{"version": 1, "tas')
    run.write_tasks(PLAN)
    events = _external_edit_events(run)
    assert [e["viewReadable"] for e in events] == [False]
    assert json.loads(run.tasks_file.read_text()) == PLAN


def test_an_ordinary_refresh_reports_nothing(tmp_path):
    _forget_process_cache()
    run = RunDir(root=tmp_path)
    told: list[str] = []
    run.set_external_edit_hook(told.append)
    run.write_tasks(PLAN)                    # first write: no view yet
    step = json.loads(json.dumps(PLAN))
    step["tasks"][1]["status"] = "completed"
    run.write_tasks(step)                    # ordinary refresh
    run.write_tasks(step)                    # and an identical one
    assert _external_edit_events(run) == []
    assert told == []


def test_a_plan_seeded_straight_onto_the_view_is_not_an_external_edit(tmp_path):
    """A run dir (or fixture) whose only record IS the view file, before any
    `write_tasks`, has no protected plan to differ from."""
    _forget_process_cache()
    run = RunDir(root=tmp_path)
    run.tasks_file.write_text(json.dumps(PLAN))
    run.write_tasks(PLAN)
    assert _external_edit_events(run) == []


@pytest.mark.parametrize("view", [
    {"version": 1, "tasks": None},
    {"version": 1, "tasks": 7},
    {"version": 1, "tasks": "001"},
    {"version": 1, "tasks": [1, None, "x"]},
    {"version": 1, "tasks": [{"id": ["001"]}, {"id": {"k": 1}}, {"id": 2}]},
    {"version": 1},
    [],
    "tasks",
    None,
], ids=["tasks-null", "tasks-int", "tasks-str", "tasks-non-dicts",
        "unhashable-ids", "no-tasks", "list-doc", "str-doc", "null-doc"])
def test_a_valid_json_view_of_any_shape_is_still_reported(tmp_path, view):
    """Retry of task 015: a view that parses but is not a plan (`"tasks":
    null`, unhashable ids, ...) once made naming the changed tasks raise, so
    the restore went ahead with no `plan.external_edit_refused` at all."""
    _forget_process_cache()
    run = RunDir(root=tmp_path)
    run.write_tasks(PLAN)
    run.tasks_file.write_text(json.dumps(view))
    run.write_tasks(PLAN)
    events = _external_edit_events(run)
    assert len(events) == 1
    assert "steer" in events[0]["message"]
    assert "amend --reopen" in events[0]["message"]
    assert events[0]["viewReadable"] is isinstance(view, dict)
    assert all(isinstance(i, str) for i in events[0]["taskIds"])
    assert run.read_tasks() == PLAN
    assert json.loads(run.tasks_file.read_text()) == PLAN
