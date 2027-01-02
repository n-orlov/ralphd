"""PRD v0.46 R1.6, R10.1, R10.3: what the 0.45 engine and its resolver left.

`tests/fixtures/compat_045/resolving_*` are run directories as that engine wrote
them and left them by dying while its resolver ran, one for each kind of dead
end: the resumed run asks with the park of its row of R1, and a first graph
fault gets its uncharged replan. `resolver_escalated` is a run whose resolver
edited the plan, then asked a question: its event log still reads through the
command line, the hub and the callbacks reader.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from ralphd.cli import ui_server
from tests.component.cli.test_cli_watch_resumed_run import StubEventApi
from tests.component.engine.test_dead_end_parks import GraphHats
from tests.covers import covers
from tests.endpoint_seed import seed_endpoint
from tests.parklib import ParkedRun, commands_of, task

pytestmark = covers("SPEC §4.6", reference=True)

FIXTURES = Path(__file__).parents[2] / "fixtures" / "compat_045"


@pytest.fixture
def left_by_045(tmp_path, monkeypatch, capsys):
    """A new engine over a copy of the fixture's run directory."""
    def make(case: str, script=None, **cfg) -> ParkedRun:
        run = ParkedRun(tmp_path, monkeypatch, capsys, [task("001")], script,
                        max_approaches=3, **cfg)
        shutil.copytree(FIXTURES / case, run.root, dirs_exist_ok=True)
        run.restart()
        return run
    return make


def asked(run: ParkedRun) -> list[str]:
    """The reasons of the calls made for the events of this engine."""
    return [reason for type_, reason in run.wakes() if type_ == "input_needed"]


PARKS = {
    "resolving_unreachable": ("unreachable", ["001", "002"], "unreachable_tasks"),
    "resolving_validation_exhausted": (
        "validation_exhausted", ["001"], "validation_exhausted"),
    "resolving_stagnation": ("stagnation", ["001"], "stagnation"),
    "resolving_second_graph_fault": (
        "no_selectable", ["001", "002"], "no_selectable_tasks"),
}


@pytest.mark.parametrize("case", sorted(PARKS))
def test_a_dead_end_left_to_the_resolver_parks_with_its_row(left_by_045, case):
    kind, tasks, reason = PARKS[case]
    run = left_by_045(case)
    left = run.sup.run.read_status()
    assert (left["engineVersion"], left["phase"]) == ("0.45.0", "resolver")
    assert left["deadEnd"] == {"kind": kind, "tasks": tasks, "approach": 1,
                               "state": "resolving"}

    assert run.drive() is None

    assert run.hats.phases_seen == []
    [status] = run.parks
    question = status["inputQuestion"]
    assert (status["state"], status["deadEnd"]["state"]) == (
        "awaiting_input", "escalated")
    assert (question["kind"], question["deadEndKind"], question["tasks"]) == (
        "dead_end", kind, tasks)
    assert [c for c in commands_of(question) if c.startswith("ralphctl answer")] == [
        "ralphctl answer parked-run", "ralphctl answer parked-run --replan"]
    assert asked(run) == [reason]
    assert status["approach"] == 1
    assert not (run.root / "approaches" / "01").exists()


def test_a_first_graph_fault_left_to_the_resolver_gets_its_uncharged_replan(
        left_by_045):
    hats = GraphHats("cycle", breaks=0)
    run = left_by_045("resolving_graph_fault", hats.script())
    assert run.sup.run.read_status()["deadEnd"]["kind"] == "no_selectable"

    assert run.drive() == "succeeded"

    assert run.parks == [] and asked(run) == []
    assert run.hats.phases_seen[:2] == ["planning", "worker"]
    status = run.sup.run.read_status()
    assert (status["approach"], status["graphFaultApproaches"]) == (1, [1])
    assert "deadEnd" not in status
    assert not (run.root / "approaches" / "01").exists()


class Killed(BaseException):
    """The engine process is gone."""


def die_before_write(sup, n: int) -> list[str]:
    """Kill the engine before its `n`-th write to the run directory. Returns
    the writes it made, which a run that is not killed fills too."""
    made: list[str] = []

    def armed(name: str):
        real = getattr(sup.run, name)

        def write(*args, **kwargs):
            if len(made) == n:
                raise Killed(name)
            made.append(name)
            return real(*args, **kwargs)
        return write

    for name in ("update_status", "emit", "write_tasks", "update_answers"):
        setattr(sup.run, name, armed(name))
    return made


def test_a_stagnation_parks_whenever_the_resumed_engine_dies_before_it(
        left_by_045):
    """The other kinds are read from the plan again; this one is not in it."""
    run = left_by_045("resolving_stagnation")
    for deaths in range(100):
        made = die_before_write(run.sup, deaths)
        try:
            run.drive()
        except Killed:
            pass
        if run.parks:                            # it lived to its park
            break
        run.restart()
        assert run.drive() is None, made
        assert run.hats.phases_seen == [], made
        [status] = run.parks
        assert status["inputQuestion"]["deadEndKind"] == "stagnation", made
        start_over(run, "resolving_stagnation")
    assert "update_status" in made and deaths > 3


def start_over(run: ParkedRun, case: str) -> None:
    """The fixture's run directory once more, and a new engine over it."""
    for path in run.root.iterdir():
        if path.name != "host.json":
            shutil.rmtree(path) if path.is_dir() else path.unlink()
    shutil.copytree(FIXTURES / case, run.root, dirs_exist_ok=True)
    run.parks.clear()
    run.restart()


# -- the event log of a run whose resolver acted -----------------------------

def resolver_events(events: list[dict]) -> list[tuple]:
    return [(e["type"], e.get("action") or e.get("reason") or e.get("source"))
            for e in events if e["type"].startswith("dead_end.")
            or e.get("source") == "resolver"]


def test_the_question_of_a_resolver_waits_for_its_answer(left_by_045):
    run = left_by_045("resolver_escalated")

    assert run.drive(lambda status: run.cli("answer", run.id)) == "succeeded"

    assert run.parks[0]["inputQuestion"]["deadEndKind"] == "stagnation"
    assert run.statuses() == {"001": "skipped", "002": "completed",
                              "003": "completed"}


def test_its_event_log_still_reads_through_every_reader(left_by_045):
    run = left_by_045("resolver_escalated")
    log = run.events()
    acted = resolver_events(log)
    assert {("dead_end.resolved", "plan_edit"), ("dead_end.escalated", "resolver"),
            ("steer.tool_call", "resolver")} <= set(acted)

    # the callbacks reader: the failed task and the park, nothing for the resolver
    assert run.wakes() == [("task_failed", None), ("input_needed", "stagnation")]

    # the command line, over the stream and over the directory
    (run.root / "events.jsonl").open("a").write(json.dumps(
        {"id": len(log) + 1, "ts": "2026-12-01T23:00:00Z", "type": "state",
         "state": "aborted"}) + "\n")
    api = StubEventApi(run.root / "events.jsonl", "aborted")
    try:
        seed_endpoint(run.ctl.registry, run.id, api.port)
        plain = run.cli("watch", run.id)
        seen = [json.loads(line) for line in
                run.cli("--json", "watch", run.id).splitlines()]
    finally:
        api.close()
    assert resolver_events(seen) == acted and len(seen) == len(log) + 1
    assert "dead_end.resolved" in plain and "dead_end.escalated" in plain
    assert "Which of the two inputs is the right one?" in run.cli(
        "--json", "status", run.id)
    for words in (("tasks", run.id), ("logs", run.id), ("cost", run.id),
                  ("iteration", run.id, "7")):
        assert run.cli(*words).strip(), words

    # the hub, whose page and log read the same directory
    page = ui_server.run_detail(run.ctl.registry, run.id)
    tasks = {t["id"]: t for t in page["tasks"]["tasks"]}
    assert [m["newStatus"] for m in tasks["001"]["transitionHistory"]] == [
        "failed", "skipped"]
    assert {i["phase"] for i in page["iterations"]} == {"worker", "resolver"}
