"""The hub's routes follow no link below the run directory in the shared readers (PRD B.1, B.3).

For each shared reader of `engine/state.py` that opens a file and that the hub
calls, the file is a link to a marked copy outside the run directory, and one route
that calls the reader is asked: no marker, no error, no traceback. A linked
archived approach or iteration directory is absent. `ralphctl`'s commands are in
`tests/component/cli/test_cli_shared_reader_links.py`.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

import pytest

from ralphd.engine import state
from tests.event_wait import wait_bound
from tests.linked_reader_run import MARKER, RUN, TS, link_outside, seed


@pytest.fixture
def seeded(tmp_path):
    registry = tmp_path / "registry"
    return registry, seed(registry)


@pytest.fixture
def ask(hub_ui, seeded, capsys):
    server = hub_ui(seeded[0])

    def call(path: str) -> tuple[int, str]:
        try:
            with urllib.request.urlopen(f"{server.base}/api/runs{path}",
                                        timeout=wait_bound()) as answer:
                status, body = answer.status, answer.read()
        except urllib.error.HTTPError as error:
            status, body = error.code, error.read()
        assert status < 500, (path, status, body)
        assert "Traceback" not in capsys.readouterr().err, path
        return status, body.decode()

    return call


def fetched(ask, path: str) -> dict:
    status, body = ask(path)
    assert status == 200 and MARKER not in body, (path, status, body)
    return json.loads(body)


# (the file behind the reader, the reader, the route below /api/runs/<run>)
ROUTES = [
    ("notes.md", "run_document", "/documents/notes"),
    ("notes.md", "run_documents", "/documents"),
    ("artifacts/run-record.md", "run_documents", "/documents/run-record"),
    ("artifacts", "run_documents", "/documents/run-record"),
    ("tasks.json", "read_tasks_doc", ""),
    ("status.json", "cost_breakdown", "/cost"),
    ("status.json", "fault_explanation", "/fault"),
    ("events.jsonl", "fault_explanation", "/fault"),
    ("events.jsonl", "run_timing", ""),
    ("events.jsonl", "task_transition_history", ""),
    ("events.jsonl", "router_call_entries", "/router"),
    ("artifacts/router/decisions.jsonl", "router_call_entries", "/router"),
    ("artifacts/router", "router_call_entries", "/router"),
    ("iterations/0001/meta.json", "iteration_detail", "/iterations/1?log=0"),
    ("iterations/0001/meta.json", "iteration_detail", ""),
    ("iterations/0001/meta.json", "fault_explanation", "/fault"),
    ("iterations", "fault_explanation", "/fault"),
    ("iterations/0001/prompt.md", "read_iteration_prompt", "/iterations/1?log=0"),
    ("approaches/01/tasks.json", "archived_approaches_list", "/approaches"),
    ("approaches", "archived_approach_numbers", "/approaches"),
    ("approaches/01/notes.md", "archived_approach_view", "/approaches/1"),
    ("composite-prd.md", "prd_path", "/prd"),
    ("steering/001-note.md", "steering_entries", "/steering"),
    ("steering/.ledger.json", "steering_entries", "/steering"),
    ("steering", "steering_entries", "/steering"),
]


@pytest.mark.parametrize("name, reader, route", ROUTES,
                         ids=[f"{reader}-{name}{route}" for name, reader, route in ROUTES])
def test_a_route_shows_nothing_of_what_a_link_leads_to(tmp_path, seeded, ask, name, reader, route):
    link_outside(tmp_path, seeded[1], name)

    status, body = ask(f"/{RUN}{route}")

    assert status == 200, (status, body)
    assert MARKER not in body, f"{reader} followed {name}"


@pytest.mark.parametrize("name", ["approaches/01", "approaches"])
def test_a_linked_archived_approach_is_absent(tmp_path, seeded, ask, name):
    link_outside(tmp_path, seeded[1], name)

    assert fetched(ask, f"/{RUN}/approaches")["approaches"] == []
    status, body = ask(f"/{RUN}/approaches/1")
    assert status == 404 and MARKER not in body, body


def test_another_spelling_of_an_approach_number_is_no_archive(tmp_path, seeded, ask):
    (seeded[1] / "approaches" / "1").mkdir()
    listed = fetched(ask, f"/{RUN}/approaches")["approaches"]
    assert [row["approach"] for row in listed] == [1]
    link_outside(tmp_path, seeded[1], "approaches/01")

    assert fetched(ask, f"/{RUN}/approaches")["approaches"] == []


@pytest.mark.parametrize("name", ["iterations/0001", "iterations"])
def test_a_linked_iteration_directory_is_absent(tmp_path, seeded, ask, name):
    link_outside(tmp_path, seeded[1], name)

    status, body = ask(f"/{RUN}/iterations/1?log=0")

    assert status == 404 and MARKER not in body, body
    assert fetched(ask, f"/{RUN}")["iterations"] == []


def test_a_linked_prd_gives_way_to_the_file_beside_it(tmp_path, seeded, ask):
    link_outside(tmp_path, seeded[1], "composite-prd.md")

    assert fetched(ask, f"/{RUN}/prd")["text"] == "inside\n"

    link_outside(tmp_path, seeded[1], "prd.md")

    assert state.prd_path(seeded[1]) is None and state.prd_path(seeded[1], original=True) is None
    fetched(ask, f"/{RUN}/prd")


def test_a_linked_event_log_holds_no_escalation(tmp_path, seeded, ask):
    run_dir = seeded[1]
    (run_dir / "status.json").write_text(json.dumps({"runId": RUN, "state": "running"}))
    events = json.dumps({"ts": TS, "type": "operator_escalation",
                         "reason": state.IN_MEMORY_ESCALATION_PAUSE_REASON}) + "\n"
    (run_dir / "events.jsonl").write_text(events)
    held = state.escalation_pause_markers(run_dir, {"state": "running"})
    assert held["pauseMarker"] == state.ESCALATION_HOLD_MARKER, "while the log is a file"
    link_outside(tmp_path, run_dir, "events.jsonl", events)

    (row,) = fetched(ask, "")["runs"]

    assert row["pauseMarker"] != state.ESCALATION_HOLD_MARKER


@pytest.mark.parametrize("name", ["events.jsonl", "review-findings.json"])
def test_a_parked_question_takes_nothing_from_a_link(tmp_path, seeded, ask, name):
    run_dir = seeded[1]
    (run_dir / "status.json").write_text(json.dumps(
        {"runId": RUN, "state": "awaiting_input", "pauseReason": "operator_input_needed"}))
    marked = {
        "events.jsonl": json.dumps(
            {"ts": TS, "type": "operator_escalation", "reason": "operator_input_needed",
             "findings": [{"clause": "A", "evidence": MARKER}]}) + "\n",
        "review-findings.json": json.dumps([{"severity": "residual", "evidence": MARKER}]),
    }
    link_outside(tmp_path, run_dir, name, marked[name])

    question = fetched(ask, f"/{RUN}")["parkedQuestion"]

    assert question["findings"] == []


def test_a_linked_waiver_settles_nothing(tmp_path, seeded, ask):
    run_dir = seeded[1]
    (run_dir / "tasks.json").write_text(json.dumps({"tasks": [
        {"id": "001", "title": "a", "status": "petitioned", "successCriteria": "s"},
        {"id": "002", "title": "b", "status": "pending", "dependsOn": ["001"]}]}))
    (run_dir / "waivers").mkdir()
    link_outside(tmp_path, run_dir, "waivers/001-w.json",
                 json.dumps({"clause": "Task 001: a", "finding": "f", "judge": "review"}))

    detail = fetched(ask, f"/{RUN}")

    assert not detail["tasks"].get(state.TASK_SETTLED_FIELD)
    assert "002" in detail["tasks"][state.TASK_BLOCKED_FIELD]


def test_a_linked_iteration_record_adds_no_provider_spend(tmp_path, seeded, ask):
    registry, run_dir = seeded
    (registry / "configs" / RUN).mkdir(parents=True)
    (registry / "configs" / RUN / "job.yaml").write_text(
        "spend_caps:\n  overall:\n    anthropic: 100\n")
    (run_dir / "status.json").write_text(json.dumps({"runId": RUN, "state": "succeeded"}))
    link_outside(tmp_path, run_dir, "iterations/0001/meta.json", json.dumps(
        {"number": 1, "endedAt": TS, "approach": 1, "phase": "worker",
         "model": "anthropic/m", "usage": {"costUSD": 4321.5, "totalTokens": 1}}))

    status, body = ask(f"/{RUN}/cost")

    assert status == 200 and "4321" not in body, body
