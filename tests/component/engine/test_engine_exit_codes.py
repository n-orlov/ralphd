"""The engine's exit code on abort, and the record it leaves (SPEC.md, "The engine's exit
codes").

A real `ralphd-engine` process runs with scripted hats (mockagent) over a tmp run directory.
The verdict is read from `status.json`, never from the exit code: these nodes prove the fields
SPEC.md tells a reader to use once the process is gone.
"""

from __future__ import annotations

import json
import os
import select
import signal
import sys
from pathlib import Path

from tests.event_wait import scaled, wait_for_event
from tests.flowlib import events, status, wait_engine_exit

from ralphd.testing.mockagent.__main__ import write_launchers

PLAN = [{"id": "001", "title": "write part one", "successCriteria": "part1.txt exists"}]
PLANNING = [{"claim": {"tasks": PLAN}}]
LONG_AGO = "2000-01-01T00:00:00Z"
IDLING = "idling (on_complete=idle)"


def _engine(engine_factory, tmp_path, phases=None, env=None, **job):
    """An engine whose hats follow `phases`; a hat with no steps gives its happy answer."""
    bindir = tmp_path / "mockagent-bin"
    write_launchers(str(bindir))
    scenario = tmp_path / "scenario.json"
    scenario.write_text(json.dumps(
        {"name": "exit-codes", "phases": {"planning": PLANNING, **(phases or {})}}))
    path = os.pathsep.join([str(bindir), str(Path(sys.executable).parent),
                            *os.environ["PATH"].split(os.pathsep)])
    return engine_factory(
        job={"run_id": "exit-codes", "on_complete": "exit", "max_approaches": 1, **job},
        stub_env={"PATH": path, "MOCKAGENT_SCENARIO": str(scenario), **(env or {})})


def _hanging_worker(tmp_path, *, ignore_signals: bool = False) -> list:
    """Worker steps that report the agent's pid and then never return on their own."""
    pid = {"tool_call": {"name": "bash", "args": {"command": "true"},
                         "run": f"echo $PPID > {tmp_path / 'agent.pid'}"}}
    return [pid, *(["ignore_signal"] if ignore_signals else []), "hang"]


def _agent_pid(tmp_path) -> int:
    """The pid of the worker's agent process, once it is running."""
    def read():
        try:
            text = (tmp_path / "agent.pid").read_text()
        except FileNotFoundError:
            return None
        return int(text) if text.endswith("\n") else None
    return wait_for_event(read, what="the worker's agent process")


def _ignores_sigint(pid: int) -> None:
    """Wait until the hanging agent has set SIGINT to be ignored."""
    def check():
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("SigIgn:"):
                return True if int(line.split()[1], 16) & (1 << (signal.SIGINT - 1)) else None
        return None
    wait_for_event(check, what="the agent ignoring SIGINT")


def _wait_status(run, what: str, predicate) -> dict:
    def check():
        try:
            current = status(run)
        except (FileNotFoundError, json.JSONDecodeError):
            return None
        return current if predicate(current) else None
    return wait_for_event(check, what=what)


def _wait_signal_recorded(run, sig: signal.Signals) -> dict:
    return _wait_status(
        run, f"the engine recording signal {int(sig)}",
        lambda s: (s.get("termination") or {}).get("signal") == str(int(sig)))


def _exit_code(run) -> int:
    return wait_engine_exit(run, timeout=scaled(60))


def _assert_aborted(run, term_class: str) -> dict:
    assert _exit_code(run) == 1
    ended = status(run)
    assert ended["state"] == "aborted", ended
    assert ended["verdict"] == "unverified", ended
    assert ended["termination"]["class"] == term_class, ended
    assert ended["endedAt"], ended
    return ended


def _assert_unclaimed_signal(ended: dict) -> None:
    """SPEC.md's known limit: the signal nobody claimed is raised again by the API server, so
    the class reads `operator`; only the reason still says the signal was unclaimed."""
    assert ended["termination"]["signal"] == str(int(signal.SIGTERM)), ended
    assert ended["termination"]["reason"].startswith("self-inflicted termination:"), ended


def _output_until(run, needle: str) -> str:
    """The engine's merged output up to the line holding `needle`, or all of it at EOF."""
    fd = run.proc.stdout.fileno()
    seen = b""

    def check():
        nonlocal seen
        if not select.select([fd], [], [], 0)[0]:
            return None
        chunk = os.read(fd, 65536)
        seen += chunk
        return True if not chunk or needle.encode() in seen else None

    wait_for_event(check, what=f"engine output {needle!r}")
    return seen.decode(errors="replace")


# -- an abort of an active run is 1 ------------------------------------------------------

def test_an_abort_by_api_while_an_iteration_runs_exits_1(engine_factory, tmp_path):
    run = _engine(engine_factory, tmp_path, {"worker": _hanging_worker(tmp_path)})
    _agent_pid(tmp_path)
    run.api("POST", "/abort", {})
    _assert_aborted(run, "operator")


def test_an_abort_by_api_while_paused_exits_1(engine_factory, tmp_path):
    run = _engine(engine_factory, tmp_path, {
        "worker": {"visits": [_hanging_worker(tmp_path), [{"claim": "complete"}]]}})
    _agent_pid(tmp_path)
    run.api("POST", "/pause", {})
    run.api("POST", "/interrupt", {})
    _wait_status(run, "the run held paused with no iteration running",
                 lambda s: s.get("state") == "paused" and not s.get("currentIteration"))
    assert run.proc.poll() is None
    run.api("POST", "/abort", {})
    _assert_aborted(run, "operator")


def test_an_abort_by_api_while_awaiting_input_exits_1(engine_factory, tmp_path):
    run = _engine(engine_factory, tmp_path,
                  {"review": [{"claim": "rejected"}]},
                  operator_input_needed_pause=True)
    _wait_status(run, "the run awaiting input",
                 lambda s: s.get("state") == "awaiting_input")
    assert run.proc.poll() is None
    run.api("POST", "/abort", {})
    _assert_aborted(run, "operator")


def test_an_unclaimed_sigterm_exits_1_and_is_recorded_as_operator(
        engine_factory, tmp_path):
    run = _engine(engine_factory, tmp_path, {"worker": _hanging_worker(tmp_path)})
    _agent_pid(tmp_path)
    run.proc.send_signal(signal.SIGTERM)
    _assert_unclaimed_signal(_assert_aborted(run, "operator"))


def test_a_sigterm_after_an_operators_abort_leaves_the_class_operator(
        engine_factory, tmp_path):
    run = _engine(engine_factory, tmp_path,
                  {"worker": _hanging_worker(tmp_path, ignore_signals=True)})
    agent = _agent_pid(tmp_path)
    _ignores_sigint(agent)          # the abort's SIGINT must not end the run first
    run.api("POST", "/abort", {})
    run.proc.send_signal(signal.SIGTERM)
    _wait_signal_recorded(run, signal.SIGTERM)
    os.kill(agent, signal.SIGKILL)  # the one process this test's own engine reported
    _assert_aborted(run, "operator")


# -- on_complete: idle -------------------------------------------------------------------

def test_with_on_complete_idle_an_abort_by_api_idles_until_shutdown_and_exits_1(
        engine_factory, tmp_path):
    run = _engine(engine_factory, tmp_path, {"worker": _hanging_worker(tmp_path)},
                  on_complete="idle")
    _agent_pid(tmp_path)
    run.api("POST", "/abort", {})
    assert IDLING in _output_until(run, IDLING)
    assert run.proc.poll() is None
    assert status(run)["state"] == "aborted"
    run.api("POST", "/shutdown", {})
    _assert_aborted(run, "operator")


def test_with_on_complete_idle_an_abort_by_signal_ends_without_idling_and_exits_1(
        engine_factory, tmp_path):
    run = _engine(engine_factory, tmp_path, {"worker": _hanging_worker(tmp_path)},
                  on_complete="idle")
    _agent_pid(tmp_path)
    run.proc.send_signal(signal.SIGTERM)
    _assert_unclaimed_signal(_assert_aborted(run, "operator"))
    rest = run.proc.stdout.read()
    assert "job finished: aborted" in rest, rest
    assert IDLING not in rest, rest


def test_a_shutdown_of_an_idling_engine_records_a_termination_and_keeps_the_verdict(
        engine_factory, tmp_path):
    run = _engine(engine_factory, tmp_path, on_complete="idle")
    assert IDLING in _output_until(run, IDLING)
    before = status(run)
    assert before["state"] == "succeeded" and not before.get("termination"), before
    run.api("POST", "/shutdown", {})
    assert _exit_code(run) == 0
    ended = status(run)
    assert (ended["state"], ended["verdict"]) == (before["state"], before["verdict"])
    assert ended["termination"]["class"] == "operator", ended


# -- which episode status.json describes -------------------------------------------------

def _edit_status(run, edit) -> dict:
    """Rewrite status.json between two engine processes."""
    document = status(run)
    edit(document)
    (run.run_dir / "status.json").write_text(json.dumps(document))
    return document


def test_createdat_and_the_verdict_tell_the_episodes_of_a_run_apart(
        engine_factory, tmp_path):
    models = tmp_path / "home" / ".pi" / "agent" / "models.json"
    models.parent.mkdir(parents=True)
    models.write_text(json.dumps({"providers": {"test-provider": {}}}))
    first = _engine(engine_factory, tmp_path)
    assert _exit_code(first) == 0
    ended = status(first)
    assert ended["verdict"] == "verified", ended

    # A refusal with code 5 on the ended run, by a start that rebuilds spend counters.
    assert ended["spend"]["byApproach"], ended
    _edit_status(first, lambda s: s.pop("spend"))
    refused = _engine(engine_factory, tmp_path,
                      models={"worker": "no-such-provider/model"})
    assert _exit_code(refused) == 5
    after = status(refused)
    assert after["spend"]["byApproach"], after
    for key in ("createdAt", "endedAt", "state", "verdict"):
        assert after[key] == ended[key], key

    # A start that succeeds in a later second: the recorded one is put long in the past,
    # so that this start's second is later without waiting for the clock.
    _edit_status(first, lambda s: s.update(createdAt=LONG_AGO))
    resumed = _engine(engine_factory, tmp_path)
    assert _exit_code(resumed) == 0
    assert status(resumed)["createdAt"] > LONG_AGO

    # A record that cannot be written at startup: a mounted record directory with nothing
    # in it, and a record to move there that does not parse.
    (first.run_dir / ".tasks-protected" / "tasks.json").write_text("{not json")
    mount = tmp_path / "record"
    mount.mkdir()
    before = _edit_status(first, lambda s: s.update(endedAt=LONG_AGO))
    states = [e for e in events(first) if e["type"] == "state"]
    faulted = _engine(engine_factory, tmp_path,
                      env={"RALPHD_TASK_RECORD_DIR": str(mount)})
    assert _exit_code(faulted) == 1
    after = status(faulted)
    assert after["createdAt"] == before["createdAt"]
    assert after["endedAt"] > LONG_AGO
    assert (after["state"], after["verdict"], after["faultClass"]) == (
        "aborted", "unverified", "record_write"), after
    assert not after.get("termination"), after
    new_states = [e for e in events(faulted) if e["type"] == "state"][len(states):]
    assert [e["state"] for e in new_states] == ["aborted"]
