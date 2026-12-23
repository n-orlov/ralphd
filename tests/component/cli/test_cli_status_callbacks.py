"""PRD E.3: what `ralphctl status` says of a run's callbacks.

The desk of `test_cli_start_on_event`, where a recorder stands for the start of
the background process. The test of a killed process uses the desk of
`test_callbacks_process`, which starts real ones and stops them by their pid.
"""

from __future__ import annotations

import errno
import json
import os

import pytest

from ralphd.cli import callbacks_process
from tests.component.cli.test_callbacks_process import desk as real_processes  # noqa: F401
from tests.component.cli.test_cli_start_on_event import Desk, desk  # noqa: F401
from tests.event_wait import wait_bound


def status_document(run_id: str = "my-run", state: str = "succeeded") -> str:
    return json.dumps({
        "runId": run_id, "state": state, "schemaVersion": 1,
        "startedAt": "2026-01-02T03:04:05Z", "endedAt": "2026-01-02T03:14:05Z"})


def seed(desk: Desk, run_id: str = "my-run") -> None:
    """A run that has ended, so that its `status` does not change with time."""
    desk.rdir(run_id).mkdir(parents=True)
    (desk.rdir(run_id) / "status.json").write_text(status_document(run_id))
    desk.append("state", run_id, state="succeeded")


def register(desk: Desk, command: str = "true", run_id: str = "my-run") -> None:
    result = desk.cli("on-event", run_id, "--exec", command)
    assert result.returncode == 0, result.stderr


def status(desk: Desk) -> tuple[list[str], dict | None]:
    """The `callbacks` lines of the text and the `callbacks` of `--json`."""
    text, document = desk.cli("status", "my-run"), desk.cli("--json", "status", "my-run")
    assert (text.returncode, document.returncode) == (0, 0), text.stderr
    return ([line for line in text.stdout.splitlines() if line.startswith("callbacks:")],
            json.loads(document.stdout).get("callbacks"))


def test_running(desk):
    seed(desk)
    register(desk)
    register(desk, "false")
    desk.ensured.clear()

    with desk.store.try_lock_process():
        lines, said = status(desk)

    assert lines == ["callbacks: 2 registered, process running"]
    assert said == {"registered": 2, "process": "running", "failing": []}
    assert desk.ensured == []


def test_restarted(desk):
    seed(desk)
    register(desk)
    desk.ensured.clear()

    lines, said = status(desk)

    assert lines == ["callbacks: 1 registered, process restarted"]
    assert said == {"registered": 1, "process": "restarted", "failing": []}
    assert desk.ensured  # the recorder stands for the start


def test_down_with_its_error(desk, monkeypatch):
    seed(desk)
    register(desk)

    def refuse(store):
        raise OSError(errno.ENOMEM, os.strerror(errno.ENOMEM))

    monkeypatch.setattr(callbacks_process, "start_process", refuse)
    error = f"the callback process cannot be started: {os.strerror(errno.ENOMEM)}"

    lines, said = status(desk)

    assert lines == [f"callbacks: 1 registered, process down ({error})"]
    assert said == {"registered": 1, "process": "down", "error": error, "failing": []}


def test_not_needed_once_every_registration_of_the_run_is_idle(desk):
    seed(desk)
    seed(desk, "other-run")
    register(desk)
    desk.deliver()  # the ending, which was all that waited
    register(desk, "false", "other-run")  # live, but another run's
    desk.ensured.clear()

    lines, said = status(desk)

    assert lines == ["callbacks: 1 registered, process not needed"]
    assert said == {"registered": 1, "process": "not needed", "failing": []}


def test_the_failing_inboxes_are_listed(desk):
    seed(desk)
    register(desk, "exit 3")
    register(desk, "true")
    desk.deliver()

    with desk.store.try_lock_process():
        lines, said = status(desk)

    failure = desk.store.inbox("exit 3")["failure"]
    assert said["failing"] == [failure]
    assert sorted(failure) == ["last", "nextTryAt", "since", "tries"]
    assert lines == [
        "callbacks: 2 registered, process running; failing: exit 3, 1 tries "
        f"since {failure['since']}, next {failure['nextTryAt']}"]


@pytest.mark.parametrize("flags", [(), ("--json",)])
def test_without_registrations_the_output_is_as_it_was(desk, flags):
    seed(desk)
    seed(desk, "other-run")

    def shown():
        result = desk.cli(*flags, "status", "my-run")
        assert result.returncode == 0, result.stderr
        return result.stdout, result.stderr

    before = shown()
    assert not desk.store.root.exists()  # nothing is created by looking
    register(desk, run_id="other-run")
    beside_another_runs = shown()
    register(desk)
    with_one = shown()
    assert desk.cli("on-event", "my-run", "--remove").returncode == 0
    after = shown()

    assert "callbacks" not in "".join(before)
    assert beside_another_runs == before and after == before
    assert "callbacks" in with_one[0]


def test_status_restarts_a_killed_process_and_says_so(real_processes):
    processes = real_processes
    run = processes.registry / "runs" / "my-run"
    run.mkdir(parents=True)
    (run / "status.json").write_text(status_document(state="running"))
    (run / "events.jsonl").write_text("")
    registered = processes.cli("on-event", "my-run", "--exec", processes.command())
    assert registered.returncode == 0, registered.stderr
    processes.wait_started()
    killed = processes.started[-1]
    killed.kill()
    killed.wait(timeout=wait_bound())

    first = processes.cli("status", "my-run")
    processes.wait_started(2)
    second = processes.cli("--json", "status", "my-run")

    assert "callbacks: 1 registered, process restarted" in first.stdout.splitlines()
    assert json.loads(second.stdout)["callbacks"]["process"] == "running"
    assert len(processes.started) == 2
