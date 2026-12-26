"""`ralphctl`'s reading commands follow no link below the run directory (PRD B.1, B.3).

For each shared reader of `engine/state.py` that opens a file, the file is a link to
a marked copy outside the run directory, and one command that calls the reader is
run: no marker, no traceback. A linked archived approach or iteration directory is
absent. The hub's routes are in `tests/component/hub/test_hub_shared_reader_links.py`.
"""

from __future__ import annotations

import json
import os

import pytest

from ralphd.engine import state
from ralphd.engine.state import write_run_namespace
from tests.conftest import call_ralphctl_in_process
from tests.docker_boundary import fake_docker_installed
from tests.linked_reader_run import MARKER, RUN, TS, link_outside, seed


@pytest.fixture
def ctl(tmp_path, capsys):
    registry = tmp_path / "registry"
    run_dir = seed(registry)

    def call(*argv: str):
        answer = call_ralphctl_in_process(
            list(argv), capsys=capsys, env={**os.environ, "RALPHD_REGISTRY": str(registry)})
        assert "Traceback" not in answer.stderr, answer.stderr
        return answer

    call.run_dir, call.registry = run_dir, registry
    return call


def output(answer) -> str:
    return answer.stdout + answer.stderr


# (the file behind the reader, the reader, the command)
COMMANDS = [
    ("notes.md", "run_document", ("docs", RUN, "notes")),
    ("notes.md", "run_documents", ("--json", "docs", RUN)),
    ("artifacts/run-record.md", "run_documents", ("docs", RUN, "run-record")),
    ("artifacts", "run_documents", ("docs", RUN, "run-record")),
    ("tasks.json", "read_tasks_doc", ("tasks", RUN)),
    ("status.json", "cost_breakdown", ("--json", "cost", RUN)),
    ("status.json", "fault_explanation", ("--json", "fault", RUN)),
    ("events.jsonl", "fault_explanation", ("--json", "fault", RUN)),
    ("events.jsonl", "run_timing", ("status", RUN)),
    ("events.jsonl", "refused_amendment_rulings", ("--json", "amend", RUN, "--list")),
    ("events.jsonl", "router_call_entries", ("--json", "router", RUN)),
    ("artifacts/router/decisions.jsonl", "router_call_entries", ("--json", "router", RUN)),
    ("artifacts/router", "router_call_entries", ("--json", "router", RUN)),
    ("host.json", "image_record", ("status", RUN)),
    ("iterations/0001/meta.json", "iteration_detail", ("--json", "iteration", RUN, "1", "--no-log")),
    ("iterations/0001/meta.json", "fault_explanation", ("--json", "fault", RUN)),
    ("iterations", "fault_explanation", ("--json", "fault", RUN)),
    ("iterations/0001/prompt.md", "read_iteration_prompt",
     ("--json", "iteration", RUN, "1", "--no-log")),
    ("approaches/01/tasks.json", "archived_approach_numbers", ("--json", "tasks", RUN, "--all")),
    ("approaches", "archived_approach_numbers", ("--json", "tasks", RUN, "--all")),
    ("steering/001-note.md", "steering_entries", ("--json", "steer", RUN, "--list")),
    ("steering/.ledger.json", "steering_entries", ("--json", "steer", RUN, "--list")),
    ("steering", "steering_entries", ("--json", "steer", RUN, "--list")),
]


@pytest.mark.parametrize("name, reader, argv", COMMANDS,
                         ids=[f"{reader}-{name}" for name, reader, _argv in COMMANDS])
def test_a_command_shows_nothing_of_what_a_link_leads_to(tmp_path, ctl, name, reader, argv):
    (ctl.registry / "configs" / RUN / "amendments").mkdir(parents=True)
    (ctl.registry / "configs" / RUN / "amendments" / "001-001.md").write_text(
        f"task: 001\nts: {TS}\n\nwaived\n")
    link_outside(tmp_path, ctl.run_dir, name)

    answer = ctl(*argv)

    # a document behind a link was never written; every other command goes on
    expected = 1 if argv[0] == "docs" else 0
    assert answer.returncode == expected, output(answer)
    assert MARKER not in output(answer), f"{reader} followed {name}"


def test_a_linked_tasks_json_reads_as_unreadable(tmp_path, ctl):
    link_outside(tmp_path, ctl.run_dir, "tasks.json")

    plan = json.loads(ctl("--json", "tasks", RUN).stdout)

    assert plan["tasksSource"] == "unreadable" and plan["tasksStale"] is True
    assert not plan.get("tasks")


def test_a_link_in_the_place_of_the_last_good_plan_is_not_read(tmp_path, ctl):
    (ctl.run_dir / "tasks.json").write_text("{")
    link_outside(tmp_path, ctl.run_dir, state.TASKS_LAST_GOOD_NAME,
                 json.dumps({"tasks": [{"id": "001", "title": MARKER}]}))

    answer = ctl("--json", "tasks", RUN)

    assert MARKER not in output(answer)
    assert json.loads(answer.stdout)["tasksSource"] == "unreadable"


@pytest.mark.parametrize("name", ["approaches/01", "approaches"])
def test_a_linked_archived_approach_was_never_archived(tmp_path, ctl, name):
    link_outside(tmp_path, ctl.run_dir, name)

    one = ctl("tasks", RUN, "--approach", "1")
    every = ctl("--json", "tasks", RUN, "--all")

    assert one.returncode == 1 and "was never archived" in one.stderr, output(one)
    assert json.loads(every.stdout) == {"approaches": []}
    assert MARKER not in output(one) + output(every)


@pytest.mark.parametrize("other", ["1", "001"])
def test_another_spelling_of_an_approach_number_is_no_archive(tmp_path, ctl, other):
    (ctl.run_dir / "approaches" / other).mkdir()
    (every,) = json.loads(ctl("--json", "tasks", RUN, "--all").stdout)["approaches"]
    assert every["approach"] == 1 and every["counts"]["completed"] == 1
    link_outside(tmp_path, ctl.run_dir, "approaches/01")

    answer = ctl("--json", "tasks", RUN, "--all")

    assert json.loads(answer.stdout) == {"approaches": []}, "the archive is a link"


def test_an_archived_approach_with_a_linked_plan_is_not_listed(tmp_path, ctl):
    link_outside(tmp_path, ctl.run_dir, "approaches/01/tasks.json")

    answer = ctl("--json", "tasks", RUN, "--all")

    assert ctl("tasks", RUN, "--approach", "1").returncode == 1
    assert json.loads(answer.stdout) == {"approaches": []}


@pytest.mark.parametrize("name", ["iterations/0001", "iterations"])
def test_a_linked_iteration_directory_is_no_iteration(tmp_path, ctl, name):
    link_outside(tmp_path, ctl.run_dir, name)

    answer = ctl("iteration", RUN, "1", "--no-log")

    assert answer.returncode == 1 and MARKER not in output(answer), output(answer)
    assert state.iteration_detail(ctl.run_dir, 1) is None


def test_a_linked_event_log_holds_no_escalation(tmp_path, ctl):
    (ctl.run_dir / "status.json").write_text(json.dumps({"runId": RUN, "state": "running"}))
    events = json.dumps({"ts": TS, "type": "operator_escalation",
                         "reason": state.IN_MEMORY_ESCALATION_PAUSE_REASON}) + "\n"
    (ctl.run_dir / "events.jsonl").write_text(events)
    held = ctl("status", RUN)
    assert state.ESCALATION_HOLD_MARKER in held.stdout, "while the log is a file"
    link_outside(tmp_path, ctl.run_dir, "events.jsonl", events)

    answer = ctl("status", RUN)

    assert answer.returncode == 0 and state.ESCALATION_HOLD_MARKER not in output(answer)


def test_a_linked_waiver_settles_nothing(tmp_path, ctl):
    tasks = [{"id": "001", "title": "a", "status": "petitioned",
              "successCriteria": "s"},
             {"id": "002", "title": "b", "status": "pending", "dependsOn": ["001"]}]
    (ctl.run_dir / "tasks.json").write_text(json.dumps({"tasks": tasks}))
    waiver = json.dumps({"clause": "Task 001: a", "finding": "f", "judge": "review"})
    (ctl.run_dir / "waivers").mkdir()
    (ctl.run_dir / "waivers" / "001-w.json").write_text(waiver)
    settled = state.settled_petitioned_task_ids_on_disk(
        ctl.run_dir, tasks, config_root=ctl.registry / "configs" / RUN)
    assert settled == {"001"}, "the fixture's waiver settles the task while it is a file"
    link_outside(tmp_path, ctl.run_dir, "waivers/001-w.json", waiver)

    plan = json.loads(ctl("--json", "tasks", RUN).stdout)

    assert "002" in plan[state.TASK_BLOCKED_FIELD]
    assert not plan.get(state.TASK_SETTLED_FIELD)


def test_a_linked_steering_marker_consumes_nothing(tmp_path, ctl):
    link_outside(tmp_path, ctl.run_dir, f"steering/{state.STEERING_CONSUMED_FILE}",
                 '["001-note.md"]')

    (entry,) = json.loads(ctl("--json", "steer", RUN, "--list").stdout)["entries"]

    assert entry["consumed"] is False


def test_a_linked_iteration_record_adds_no_provider_spend(tmp_path, ctl):
    cdir = ctl.registry / "configs" / RUN
    cdir.mkdir(parents=True)
    (cdir / "job.yaml").write_text(
        "spend_caps:\n  overall:\n    anthropic: 100\n")
    (ctl.run_dir / "status.json").write_text(json.dumps({"runId": RUN, "state": "succeeded"}))
    link_outside(tmp_path, ctl.run_dir, "iterations/0001/meta.json", json.dumps(
        {"number": 1, "endedAt": TS, "approach": 1, "phase": "worker",
         "model": "anthropic/m", "usage": {"costUSD": 4321.5, "totalTokens": 1}}))

    answer = ctl("--json", "cost", RUN)

    assert answer.returncode == 0 and "4321" not in output(answer), output(answer)


def test_a_link_in_the_place_of_the_stop_marker_is_no_operator_stop(tmp_path, ctl, monkeypatch):
    (ctl.run_dir / "status.json").write_text(json.dumps({"runId": RUN, "state": "running"}))
    (ctl.registry / "configs" / RUN).mkdir(parents=True)
    write_run_namespace(ctl.registry / "configs" / RUN, "ralphd", "c" * 64)
    link_outside(tmp_path, ctl.run_dir, state.OPERATOR_TERMINATION_FILE,
                 json.dumps({"action": "abort", "reason": MARKER}))

    with fake_docker_installed(monkeypatch, tmp_path):
        fixed = ctl("--json", "doctor", "--fix")

    assert MARKER not in output(fixed)
    sweep = json.loads(fixed.stdout)["autoResume"]
    # the run goes on to the resume, which this hand-built run cannot do
    assert [entry["runId"] for entry in sweep["failed"]] == [RUN]
    assert sweep["operatorTerminated"] == []
