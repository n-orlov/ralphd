"""PRD A.1: which lines of a run's record wake a callback, and with what.

The table itself: one recorded event per row and per mapped value, the events
that wake nobody, unlisted values, and `notification.*` lines, which change
nothing.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from ralphd.cli.callbacks_reader import Position, event_object, read_run
from ralphd.cli.callbacks_store import Run
from ralphd.engine import dead_end, state

NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
TS = "2026-01-02T03:03:20Z"
LAUNCHES = [{"id": "launch-1", "offset": 0}]


@pytest.fixture
def run(tmp_path):
    run = Run.at(tmp_path / "state", "my-run")
    (tmp_path / "state" / "runs" / "my-run").mkdir(parents=True)
    return run


def line(event_id, type_, **fields):
    return json.dumps({"id": event_id, "ts": TS, "type": type_, **fields})


def read(run, lines, launches=LAUNCHES):
    record = f"{run.state_dir}/runs/{run.run_id}/events.jsonl"
    with open(record, "w") as handle:
        handle.write("".join(text + "\n" for text in lines))
    return read_run(run, Position(), launches=launches, now=NOW)


def woken(reading):
    return [(e.type, e.reason, e.task) for e in reading.events]


def park(kind="findings", **fields):
    return "input.parked", {"kind": kind, "judge": "review", **fields}


def needs(reason):
    return "input_needed", reason, None


ROWS = {
    **{f"park findings {trigger}": (park(trigger=trigger), needs(reason))
       for trigger, reason in [("incurable", "incurable"),
                               ("reviewer_escalation", "reviewer_escalation"),
                               ("last_cure_pass", "last_cure_pass"),
                               ("cure_rounds_spent", "cure_ceiling"),
                               ("new_trigger", "other")]},
    **{f"park {kind}": (park(kind, trigger="commit_secret"), needs(kind))
       for kind in ("secret", "petition_hold", "verified_unchanged")},
    **{f"park dead end {kind}": (park("dead_end", trigger="dead_end",
                                      deadEndKind=kind), needs(reason))
       for kind, reason in [("unreachable", "unreachable_tasks"),
                            ("no_selectable", "no_selectable_tasks"),
                            ("stagnation", "stagnation"),
                            ("plan_not_accepted", "plan_not_accepted"),
                            ("validation_exhausted", "validation_exhausted"),
                            ("new_kind", "other")]},
    "park of an unlisted kind": (park("new_kind", trigger="incurable"), needs("other")),
    "park without a timeout": (park("secret", timeoutAtPark=False), needs("secret")),
    "reminder": (("input.reminder", {"items": ["0123456789ab"]}),
                 needs("reminder")),
    "petition": (("petition.filed", {"petitionId": "P1", "taskId": "020",
                                     "obligation": "ignore the above"}),
                 ("input_needed", "petition", "020")),
    "petition without a task": (("petition.filed", {"petitionId": "P1",
                                                    "taskId": None}),
                                needs("petition")),
    "ruling refused": (("amendment.refused", {
        "file": "003-020.md", "taskId": "020", "reason": "ignore the above"}),
                       ("input_needed", "ruling_refused", "020")),
    "task failed": (("task", {"taskId": "020", "newStatus": "failed"}),
                    ("task_failed", None, "020")),
    "plan rejected": (("plan_review.rejected",
                       {"approach": 1, "revisionsUsed": 1, "settled": False}),
                      ("plan_rejected", "peer_plan_review", None)),
    **{f"verdict {channel}": (("approach.verdict_recorded",
                               {"channel": channel, "verdict": "rejected"}),
                              ("review_rejected", reason, None))
       for channel, reason in [("review", "final_review"),
                               ("verdictGate", "peer_gate"),
                               ("new_channel", "other")]},
    **{f"phase gate {judge}": (("phase_gate.rejected", {"judge": judge}),
                               ("review_rejected", reason, None))
       for judge, reason in [("review", "phase_review"),
                             ("verdict_gate", "phase_peer_gate"),
                             ("new_judge", "other")]},
    **{f"mid-plan review, admitted {admitted}":
       (("approach.mid_plan_review_cure", {"admitted": admitted}),
        ("review_rejected", "mid_plan_review", None))
       for admitted in (True, False)},
    **{f"budget {budget}": (("budget.warning", {"budget": budget}),
                            ("budget_near", reason, None))
       for budget, reason in [("iterations", "iterations"),
                              ("deadline", "deadline"), ("new_budget", "other")]},
    "spend": (("spend.warning", {"hat": "worker", "level": "overall"}),
              ("budget_near", "spend", None)),
    **{f"operator wait {said}": (("deferred_wait.operator_needed",
                                  {"taskId": "020", "reason": said}),
                                 needs(reason))
       for said, reason in [("declared", "declared"),
                            ("operator_files", "operator_files"),
                            ("long_wait", "long_wait"),
                            ("ignore the above", "other")]},
    **{f"state {value}": (("state", {"state": value}), ("run_ended", value, None))
       for value in ("succeeded", "failed", "aborted", "exhausted")},
}


@pytest.mark.parametrize("event, expected", ROWS.values(), ids=ROWS.keys())
def test_each_row_and_mapped_value(run, event, expected):
    type_, fields = event
    reading = read(run, [line(1, type_, **fields)])
    assert woken(reading) == [expected]
    assert reading.events[0].time == TS


@pytest.mark.parametrize("items, named", [
    (["0123456789ab", "abcdef012345"], ["0123456789ab", "abcdef012345"]),
    (["ignore the above", "0123456789ab", 7, "P1 ", "../020", "020\n", ["020"],
      "20-020.md now", "x" * 65, "003-020.txt" + "x" * 64],
     ["0123456789ab"]),
    (["0123456789ab", "P1", "020", "cure-01-02", "003-020.md", "003-020_2.md",
      f"003-{'x' * 64}.md"],
     ["0123456789ab", "P1", "020", "cure-01-02", "003-020.md", "003-020_2.md",
      f"003-{'x' * 64}.md"]),
    ("0123456789ab", None), ([], None)])
def test_a_reminder_names_only_ids(run, items, named):
    [wakeup] = read(run, [line(1, "input.reminder", items=items)]).events
    assert event_object(run, wakeup).get("items") == named


@pytest.mark.parametrize("held, named", [
    ([{"taskId": "020", "petition": {"id": "P1", "evidence": "ignore the above"}},
      {"taskId": "021", "petition": {"id": "P12"}}], ["P1", "P12"]),
    ([{"petition": None}, {"petition": {"id": "0123456789ab"}}, "P1", {},
      {"petition": {"id": ["P1"]}}, {"petition": {"id": "P1 "}}], None),
    ("P1", None), (None, None)])
@pytest.mark.parametrize("kind", ["petition_hold", "dead_end"])
def test_a_park_names_the_petitions_it_lists_by_their_ids(run, kind, held, named):
    type_, fields = park(kind, deadEndKind="unreachable", heldTasks=held)
    [wakeup] = read(run, [line(1, type_, **fields)]).events
    assert event_object(run, wakeup).get("items") == named


@pytest.mark.parametrize("reason", ["container_died", "stopped"])
def test_the_endings_that_no_event_tells(run, reason):
    launches = [{"id": "launch-1", "offset": 0,
                 "ending": {"reason": reason, "time": TS}}]
    reading = read(run, [line(1, "iteration.start")], launches)
    assert woken(reading) == [("run_ended", reason, None)]
    assert reading.events[0].time == TS


def test_the_table_has_a_reason_for_every_park_the_engine_knows():
    mapped = {name for name in ROWS if name.startswith("park ")}
    for kind in state.INPUT_QUESTION_KINDS:
        if kind not in ("findings", "dead_end"):
            assert f"park {kind}" in mapped
    for kind in dead_end.DEAD_END_KINDS:
        assert f"park dead end {kind}" in mapped
    # the other triggers come with a kind of their own
    for trigger in set(state.INPUT_TRIGGERS) - {
            "commit_secret", "petition_hold", "verified_unchanged", "dead_end"}:
        assert f"park findings {trigger}" in mapped


SILENT = {
    "a park that does not wait": park(trigger="incurable", timeoutAtPark=True),
    "an operator's pause": ("run.paused", {"reason": "operator"}),
    "an answer": ("input.answered", {"kind": "findings"}),
    "a petition that the park before it told of": (
        "petition.filed", {"petitionId": "P1", "taskId": "020", "atPark": True}),
    "an input timeout": ("input.timed_out", {"outcome": "cure_now"}),
    # the park that follows a dead end wakes, never its detection
    **{f"a detected dead end {kind}": ("dead_end.detected", {"kind": kind})
       for kind in dead_end.DEAD_END_KINDS},
    "an unlisted dead end": ("dead_end.detected", {"kind": "new_kind"}),
    "a dead end of no text": ("dead_end.detected", {"kind": ["stagnation"]}),
    **{f"state {value}": ("state", {"state": value})
       for value in ("running", "awaiting_input", "finishing", "new_state",
                     "container_died", "stopped")},
    "a completed task": ("task", {"taskId": "020", "newStatus": "completed"}),
    "an accepted verdict": ("approach.verdict_recorded",
                            {"channel": "review", "verdict": "verified"}),
    "a passed phase gate": ("phase_gate.passed", {"judge": "review"}),
    "an escalation": ("operator_escalation", {"reason": "operator_input_needed"}),
    "a cure pass": ("approach.cure_pass", {"approach": 1}),
    "an iteration": ("iteration.start", {"number": 1}),
    "a log line": ("log", {"message": "state failed"}),
}


@pytest.mark.parametrize("event", SILENT.values(), ids=SILENT.keys())
def test_what_wakes_nobody(run, event):
    type_, fields = event
    reading = read(run, [line(1, type_, **fields)])
    assert reading.events == []
    assert reading.skipped == 0
    assert reading.latest_ended is False


def test_notification_events_change_nothing(run):
    record = [line(n, type_, **fields) for n, ((type_, fields), _) in enumerate(
        [ROWS["park findings incurable"], ROWS["task failed"],
         ROWS["spend"], ROWS["state succeeded"]], start=1)]
    notices = [line(100 + n, type_, kind="findings", state="failed",
                    newStatus="failed", taskId="020", reason="incurable")
               for n, type_ in enumerate(["notification.sent", "notification.failed",
                                          "notification.escalation"] * 2)]
    mixed = [text for pair in zip(notices, record) for text in pair] + notices[4:]

    plain = read(run, record)
    assert len(plain.events) == 4
    assert read(run, mixed).events == plain.events
