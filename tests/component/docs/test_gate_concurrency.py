"""The gate runs wide (PRD E.3, steer 002): at the default target of recorded test time the checked-in
shard plan yields at least 15 shard stages, and the shard stages of a build overlap in time.

The overlap is read from a Jenkins ``wfapi/describe`` timeline by ci/stage_timeline.py. The checked-in
fixture (tests/data/stage-timeline/) is a build on two labels with two executors each, and carries no
host name. A planted serial timeline, the same stages shifted so each starts when the one before ended,
must fail the same check. The Jenkinsfile side (no lock inside the shard closure but the per-node L2
one) is checked in test_jenkinsfile_gate_guard.py.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
FIXTURE = REPO / "tests" / "data" / "stage-timeline" / "wfapi-two-labels-two-slots.json"
PLAN = REPO / "ci" / "shard-plan.json"
MIN_GATE_SHARDS = 15
SLOTS = 4  # two labels, two executors each


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, REPO / "ci" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


shard_plan = _load("shard_plan")
timeline = _load("stage_timeline")


@pytest.fixture
def describe() -> dict:
    return json.loads(FIXTURE.read_text())


def _serial(describe: dict) -> dict:
    """The same shard stages, each starting when the previous one ended (a single executor)."""
    planted = copy.deepcopy(describe)
    clock = None
    for stage in sorted(planted["stages"], key=lambda s: s["startTimeMillis"]):
        if not timeline.SHARD_NAME.match(stage["name"]):
            continue
        if clock is not None:
            stage["startTimeMillis"] = clock
        clock = stage["startTimeMillis"] + stage["durationMillis"]
    return planted


def test_the_default_target_yields_at_least_fifteen_gate_shards():
    plan = json.loads(PLAN.read_text())
    assert plan["generated_with"]["target_seconds"] == shard_plan.DEFAULT_TARGET_SECONDS == 240.0
    resolved = shard_plan.resolve_plan(plan, {})
    lines = shard_plan.emit_lines(resolved)
    ids = [line.split("\t")[0] for line in lines]
    assert len(ids) == len(set(ids))
    assert len(ids) >= MIN_GATE_SHARDS, ids


def test_every_shard_of_the_plan_is_a_shard_stage_name():
    plan = json.loads(PLAN.read_text())
    ids = timeline.plan_shard_ids(plan)
    assert ids and all(timeline.SHARD_NAME.match(i) for i in ids), sorted(ids)


def test_the_fixture_has_two_labels_with_two_slots_each(describe):
    nodes = {s["execNode"] for s in describe["stages"] if timeline.SHARD_NAME.match(s["name"])}
    assert len(nodes) == SLOTS
    assert not any("." in n for n in nodes), "a fixture names no real host"


def test_shard_stages_of_two_labels_with_two_slots_overlap(describe):
    stages = timeline.shard_stages(describe)
    assert len(stages) > SLOTS
    offsets = timeline.start_offsets(stages)
    assert min(offsets.values()) == 0.0
    # The first four shards start within seconds of one another, before any of them has ended.
    first = sorted(offsets.values())[:SLOTS]
    shortest = min((s["end"] - s["start"]) / 1000 for s in stages)
    assert first[-1] < shortest
    assert timeline.peak_concurrency(stages) == SLOTS
    assert timeline.check(describe, min_concurrent=2) == []
    assert timeline.check(describe, min_concurrent=SLOTS) == []


def test_a_serial_timeline_fails_the_overlap_check(describe):
    planted = _serial(describe)
    assert timeline.peak_concurrency(timeline.shard_stages(planted)) == 1
    problems = timeline.check(planted, min_concurrent=2)
    assert problems and "one after another" in problems[0]


def test_a_timeline_with_one_shard_stage_is_not_a_pass(describe):
    only = copy.deepcopy(describe)
    only["stages"] = [s for s in only["stages"] if s["name"] in ("Prepare", "unit-01")]
    assert timeline.check(only, min_concurrent=2)


def test_a_stage_that_starts_when_another_ends_does_not_overlap_it():
    d = {"stages": [{"name": "unit-01", "startTimeMillis": 0, "durationMillis": 1000},
                    {"name": "component-01", "startTimeMillis": 1000, "durationMillis": 1000}]}
    assert timeline.peak_concurrency(timeline.shard_stages(d)) == 1
    d["stages"][1]["startTimeMillis"] = 999
    assert timeline.peak_concurrency(timeline.shard_stages(d)) == 2


def test_the_plan_ids_pick_the_shard_stages(describe):
    plan = json.loads(PLAN.read_text())
    ids = timeline.plan_shard_ids(plan)
    stages = timeline.shard_stages(describe, ids)
    assert {s["name"] for s in stages} <= ids and stages


def test_a_stage_without_a_start_is_refused(describe):
    broken = copy.deepcopy(describe)
    next(s for s in broken["stages"] if s["name"] == "unit-01").pop("startTimeMillis")
    with pytest.raises(timeline.TimelineError):
        timeline.shard_stages(broken)


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(REPO / "ci" / "stage_timeline.py"), *args],
                          capture_output=True, text=True, timeout=60)


def test_the_cli_passes_the_fixture_and_fails_the_serial_one(describe, tmp_path):
    ok = _run(str(FIXTURE), "--min-concurrent", "2")
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert "overlap: yes" in ok.stdout and "peak concurrent: 4" in ok.stdout
    serial = tmp_path / "serial.json"
    serial.write_text(json.dumps(_serial(describe)))
    bad = _run(str(serial), "--min-concurrent", "2")
    assert bad.returncode == 1 and "overlap: none" in bad.stdout
    assert _run(str(tmp_path / "missing.json")).returncode == 2
