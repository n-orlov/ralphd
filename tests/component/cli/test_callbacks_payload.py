"""PRD B.3: the JSON of a call, its order, its id and its folding over 64 KiB."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ralphd.cli.callbacks_payload import build_call
from ralphd.cli.callbacks_reader import Wakeup
from ralphd.cli.callbacks_store import Run

NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
LIMIT = 64 * 1024


def default_run(run_id: str) -> Run:
    return Run.at(Path.home() / ".ralphd", run_id)


def wakeup(number: int, type_: str = "task_failed", at: int = 0,
           reason: str | None = None, task: str | None = None) -> Wakeup:
    time = (NOW + timedelta(seconds=at)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return Wakeup(f"ev-{number:024x}", time, type_, reason, task)


def made(runs: dict, now: datetime = NOW) -> tuple[str, dict, str]:
    identity, line = build_call(runs, now=now)
    return identity, json.loads(line), line


def numbers(events: list[dict]) -> list[int]:
    return [int(event["id"][3:], 16) for event in events]


def test_a_call_is_one_line_with_its_id_time_and_events():
    identity, document, line = made({default_run("my-run"): [
        wakeup(1, task="020"), wakeup(2, "input_needed", 38, reason="cure_ceiling")]})
    assert line.endswith("\n") and line.count("\n") == 1
    line.encode("utf-8")
    assert document == {"id": identity, "time": "2026-01-02T03:04:05Z", "events": [
        {"id": "ev-000000000000000000000001", "run": "my-run",
         "time": "2026-01-02T03:04:05Z", "type": "task_failed", "task": "020"},
        {"id": "ev-000000000000000000000002", "run": "my-run",
         "time": "2026-01-02T03:04:43Z", "type": "input_needed",
         "reason": "cure_ceiling"}]}
    assert list(document) == ["id", "time", "events"]


def test_runs_are_merged_by_their_first_remaining_event_and_keep_their_order(tmp_path):
    elsewhere = Run.at(tmp_path, "a")
    _, document, _ = made({
        # its second event is older than its first, and stays behind it
        default_run("b"): [wakeup(1, at=10), wakeup(2, at=1)],
        default_run("c"): [wakeup(3, at=5), wakeup(4, at=20)],
        default_run("a"): [wakeup(5, at=20)],
        elsewhere: [wakeup(6, at=20)]})
    order = numbers(document["events"])
    tied = sorted([(default_run("a").state_dir, "a", 5), (elsewhere.state_dir, "a", 6),
                   (default_run("c").state_dir, "c", 4)])
    assert order == [3, 1, 2] + [number for *_, number in tied]
    assert {e["id"]: e.get("stateDir") for e in document["events"]}[
        "ev-000000000000000000000006"] == elsewhere.state_dir
    assert [e for e in document["events"] if "stateDir" in e] == [
        document["events"][order.index(6)]]


def test_the_id_is_over_the_sorted_event_ids_and_changes_only_with_them():
    run, other = default_run("one"), default_run("two")
    events = {run: [wakeup(2)], other: [wakeup(1, at=1)]}
    identity = made(events)[0]
    covered = f"{wakeup(1).id}\n{wakeup(2).id}"
    assert identity == "call-" + hashlib.sha256(covered.encode()).hexdigest()[:24]
    assert made(events, NOW + timedelta(minutes=10))[0] == identity
    assert made({other: [wakeup(1, at=1)], run: [wakeup(2)]})[0] == identity
    assert made({run: [wakeup(2), wakeup(3)], other: [wakeup(1, at=1)]})[0] != identity


def backlog() -> dict:
    """600 failed tasks of one run, with rejections of its plan and the two
    types that are folded last among them."""
    events = [wakeup(n, task=f"{n:03d}", at=n) for n in range(600)]
    events[3] = wakeup(3, "input_needed", 3, reason="secret")
    events[4] = wakeup(4, "run_ended", 4, reason="failed")
    events[5] = wakeup(5, "plan_rejected", 5, reason="peer_plan_review")
    return {default_run("my-run"): events}


def test_a_backlog_over_the_limit_is_folded_oldest_first_into_counted_groups():
    identity, document, line = made(backlog())
    kept = numbers(document["events"])
    assert len(line.encode()) <= LIMIT
    (failed, plan) = document["folded"]
    folded = failed["count"] + plan["count"]
    # only as much as needed: the last one folded would not have fitted
    assert len(line.encode()) > LIMIT - 200
    assert kept[:2] == [3, 4]
    first_kept = kept[2]
    assert kept[2:] == list(range(first_kept, 600))
    assert folded + len(kept) == 600
    # 0, 1, 2 and 6 onwards: the other three before the first kept one are not of it
    assert failed == {"run": "my-run", "type": "task_failed",
                      "count": first_kept - 3, "firstId": wakeup(0).id,
                      "lastId": wakeup(first_kept - 1).id}
    assert plan == {"run": "my-run", "type": "plan_rejected", "count": 1,
                    "firstId": wakeup(5).id, "lastId": wakeup(5).id}
    every = [w.id for w in backlog()[default_run("my-run")]]
    assert identity == "call-" + hashlib.sha256(
        "\n".join(sorted(every)).encode()).hexdigest()[:24]


def test_questions_and_endings_are_folded_only_when_the_rest_is_not_enough(tmp_path):
    events = [wakeup(n, "input_needed", n, reason="secret") for n in range(700)]
    events[350] = wakeup(350, task="001", at=350)
    run = Run.at(tmp_path, "my-run")
    _, document, line = made({run: events})
    assert len(line.encode()) <= LIMIT
    assert [group["type"] for group in document["folded"]] == [
        "task_failed", "input_needed"]
    questions = document["folded"][1]
    assert questions["stateDir"] == run.state_dir
    assert (questions["firstId"], questions["count"] + len(document["events"])) == (
        wakeup(0).id, 699)
    assert numbers(document["events"]) == list(range(700 - len(document["events"]), 700))


def test_groups_are_never_dropped_even_when_they_alone_pass_the_limit():
    _, document, line = made({default_run(f"run-{n:04d}"): [wakeup(n)]
                              for n in range(700)})
    assert document["events"] == []
    assert [group["count"] for group in document["folded"]] == [1] * 700
    assert len(line.encode()) > LIMIT
