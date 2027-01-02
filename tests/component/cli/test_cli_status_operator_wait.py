"""`ralphctl status` shows the waits that `status.json`'s `operatorNeeded` holds
as going on: the deferred task, the reason and since when. The whole waiting list
is in `engine/test_waiting_list.py`."""

from __future__ import annotations

import json

import pytest
from tests.component.cli.test_cli_docker import Ctl, ctl, unix_sock
from tests.component.cli.test_cli_resume import _seed_run
from tests.endpoint_seed import seed_endpoint
from tests.engine_listener import listening

from ralphd.engine.state import format_local_time

__all__ = ["ctl", "unix_sock"]

RUN = "waiting-run"
CONTAINER = f"ralphd-{RUN}"
SINCE = "2026-01-02T03:04:05Z"


def _entry(task: str, reason: str, waiting: bool = True) -> dict:
    return {"taskId": task, "reason": reason, "since": SINCE,
            "condition": "c", "inputs": "i", "waiting": waiting}


def _seed(ctl: Ctl, record: dict | None, state: str = "running") -> dict:
    rdir, _ = _seed_run(ctl, RUN)
    doc = {"runId": RUN, "state": state, "phase": "worker",
           "startedAt": "2026-01-01T00:00:00Z"}
    if record is not None:
        doc["operatorNeeded"] = record
    (rdir / "status.json").write_text(json.dumps(doc))
    return doc


def _waiting(ctl: Ctl, *, container_runs: bool = True) -> list[str]:
    res = ctl.run("status", RUN, live=(CONTAINER,) if container_runs else ())
    assert res.returncode == 0, res.stderr
    assert "tasks:" in res.stdout
    return [line for line in res.stdout.splitlines()
            if line.startswith("waiting:")]


def _line(task: str, reason: str) -> str:
    return (f"waiting:   task {task} ({reason}) since "
            f"{format_local_time(SINCE)}")


@pytest.mark.parametrize("reason", ["declared", "operator_files"])
def test_a_wait_that_goes_on_is_shown(ctl, reason):
    _seed(ctl, {"waits": [_entry("004", reason),
                          _entry("005", "declared", waiting=False)],
                "idle": {"since": SINCE}})
    assert _waiting(ctl) == [_line("004", reason)]


def test_a_long_wait_is_shown_since_the_idle_time_began(ctl):
    _seed(ctl, {"waits": [], "idle": {
        "since": SINCE.replace("Z", ".250000+00:00"), "taskId": "004"}})
    assert _waiting(ctl) == [_line("004", "long_wait")]


def test_the_engines_answer_is_shown_too(ctl):
    doc = _seed(ctl, {"waits": [_entry("004", "declared")]})
    body = ("application/json", json.dumps(doc).encode())
    with listening(RUN, bodies={"/status": body}) as engine:
        seed_endpoint(ctl.registry, RUN, engine.port)
        assert _waiting(ctl) == [_line("004", "declared")]
        assert any(path == "/status" for _, path, *_ in engine.heard)


@pytest.mark.parametrize("record", [
    None,
    {"waits": [], "idle": {"since": SINCE}},
    {"waits": [_entry("004", "declared", waiting=False)]},
], ids=["no key", "idle under six hours", "the wait is over"])
def test_a_run_that_waits_for_nothing_shows_no_line(ctl, record):
    _seed(ctl, record)
    assert _waiting(ctl) == []


def test_a_run_that_is_over_shows_no_line(ctl):
    _seed(ctl, {"waits": [_entry("004", "declared")]}, state="aborted")
    assert _waiting(ctl) == []


def test_a_wait_outlives_the_container(ctl):
    """v0.46 R4.6: what waits can be found when the engine is gone."""
    _seed(ctl, {"waits": [_entry("004", "declared")]})
    assert _waiting(ctl, container_runs=False) == [_line("004", "declared")]


@pytest.mark.parametrize("task, shown", [
    ({"status": "pending", "deferredUntil": SINCE}, True),
    ({"status": "pending"}, False), ({"status": "completed"}, False)],
    ids=["deferred", "released", "done"])
def test_the_plan_outranks_an_older_note(ctl, task, shown):
    _seed(ctl, {"waits": [_entry("004", "declared")]})
    (ctl.registry / "runs" / RUN / "tasks.json").write_text(
        json.dumps({"tasks": [{"id": "004", **task}]}))
    assert _waiting(ctl) == ([_line("004", "declared")] if shown else [])
