"""`plan_review.rejected` (PRD run-callbacks A.2): one event each time the peer
plan reviewer objects, or names no usable verdict, and the engine acts on it.

A real `LoopSupervisor` drives the whole loop with scripted hats, through the
scaffolding of `test_peer_plan_review_gate`.
"""

from __future__ import annotations

import json

from ralphd.engine.runner import IterationResult
from ralphd.engine.state import read_events
from tests.component.judges.test_peer_plan_review_gate import (
    TASK_1, _ok, _plan, _plan_review_approves, _plan_review_objects,
    _review_verifies, _run_job, _worker_completes)


def _run(tmp_path, plan_review: list, **cfg):
    sup, final = _run_job(
        tmp_path / "run",
        {"planning": [_plan()], "plan_review": plan_review,
         "worker": [_worker_completes(TASK_1)], "review": [_review_verifies]},
        peer_plan_review=True, **cfg)
    assert final == "succeeded", sup.run.read_status()
    return sup


def _rejections(sup) -> list[dict]:
    return [{k: v for k, v in e.items() if k not in ("id", "ts", "type")}
            for e in read_events(sup.run.root)
            if e["type"] == "plan_review.rejected"]


def _interrupted(sup, prompt=""):
    result = IterationResult(exit_code=0)
    result.interrupted = True
    result.duration_s = 5.0
    return result


def test_an_objection_with_a_revision_left_is_not_settled_and_counts_it(
        tmp_path):
    sup = _run(tmp_path, [_plan_review_objects("thin"), _plan_review_approves],
               peer_plan_review_max_revisions=2)

    assert sup.runner.phases_seen.count("planning") == 2
    assert _rejections(sup) == [
        {"approach": 1, "revisionsUsed": 1, "settled": False}]


def test_an_unusable_verdict_with_a_revision_left_is_a_rejection(tmp_path):
    sup = _run(tmp_path, [lambda s, p="": _ok("no verdict here"),
                          _plan_review_approves],
               peer_plan_review_max_revisions=2)

    assert _rejections(sup) == [
        {"approach": 1, "revisionsUsed": 1, "settled": False}]


def test_the_bound_reached_settles_with_the_revisions_already_used(tmp_path):
    sup = _run(tmp_path, [_plan_review_objects("first"),
                          _plan_review_objects("second")],
               peer_plan_review_max_revisions=1)

    assert _rejections(sup) == [
        {"approach": 1, "revisionsUsed": 1, "settled": False},
        {"approach": 1, "revisionsUsed": 1, "settled": True}]
    assert sup.run.read_status()["planReviewRevisions"] == {"1": 1}


def test_a_refused_revision_over_recorded_work_is_settled(tmp_path):
    def objects_over_worked_plan(sup, prompt=""):
        data = sup.run.read_tasks()
        data["tasks"][0]["status"] = "in-progress"
        sup.run.write_tasks(data)
        return _plan_review_objects("redo it")(sup, prompt)

    sup = _run(tmp_path, [objects_over_worked_plan],
               peer_plan_review_max_revisions=2)

    assert sup.runner.phases_seen.count("planning") == 1
    assert _rejections(sup) == [
        {"approach": 1, "revisionsUsed": 0, "settled": True}]


def test_an_approval_writes_none(tmp_path):
    sup = _run(tmp_path, [_plan_review_approves])

    assert _rejections(sup) == []


def test_the_in_place_re_ask_of_an_interrupted_peer_writes_none(tmp_path):
    sup = _run(tmp_path, [_interrupted, _plan_review_approves])

    assert sup.runner.calls["plan_review"] == 2
    assert _rejections(sup) == []


def test_an_interrupted_peer_that_then_objects_writes_one(tmp_path):
    sup = _run(tmp_path, [_interrupted, _plan_review_objects("thin"),
                          _plan_review_approves],
               peer_plan_review_max_revisions=2)

    assert _rejections(sup) == [
        {"approach": 1, "revisionsUsed": 1, "settled": False}]
    types = [json.dumps(e) for e in read_events(sup.run.root)]
    assert sum("plan_review.rejected" in t for t in types) == 1
