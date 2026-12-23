"""PRD C.2: `ralphctl resume`, and `doctor --fix` through it, of a run that has
callbacks: the launch lock, the new launch and the previous one's ending.

The docker script and `ralphctl` are those of test_cli_start_on_event.py. A run
is started there with a registration, and its container then marked exited.
"""

from __future__ import annotations

import json
import shlex
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from ralphd.cli import main as cli_main
from ralphd.cli.callbacks_schedule import standing
from tests.component.cli.test_cli_start_on_event import Desk, desk  # noqa: F401
from tests.event_wait import wait_bound, wait_for_event

# the background process with small timings, as test_callbacks_process.py runs it
PROCESS = """
import sys
from ralphd.cli import callbacks_process
sys.exit(callbacks_process.main(poll=0.05, burst=0.0, gap=0.05))
"""


def begun(desk: Desk, *commands: str, more: tuple = ()) -> None:
    """A run with these callbacks whose container has exited."""
    result = desk.start(*(commands or (desk.noting(),)), more=more)
    assert result.returncode == 0, result.stderr
    desk.append("state", state="running")
    desk.mark("exited")


def resume(desk: Desk, *more: str):
    return desk.cli("--json", "resume", "my-run", *more)


def idle(desk: Desk) -> bool:
    return not standing(desk.store, desk.registrations()[0])[0]


def waits_for_a_lock(pid: int) -> bool:
    """Whether the kernel lists the process as blocked on a `flock`."""
    return any(fields[1] == "->" and fields[2] == "FLOCK" and fields[5] == str(pid)
               for fields in (line.split() for line in
                              Path("/proc/locks").read_text().splitlines()))


# -- the new launch -----------------------------------------------------------

def test_resume_adds_the_launch_and_the_ending_of_the_one_before(desk):
    begun(desk)
    [first] = desk.launches()
    size = (desk.rdir() / "events.jsonl").stat().st_size

    result = resume(desk)

    assert result.returncode == 0, result.stderr
    assert not {"callbacks", "recordOffset"} & set(json.loads(result.stdout))
    before, after = desk.launches()
    assert before["id"] == first["id"] and before["ending"]["reason"] == "container_died"
    assert (after["offset"], after["container"]) == (size, "f" * 64)
    assert "ending" not in after
    assert not desk.store.launch_lock_held(desk.run())
    assert desk.deliver() == [("run_ended", "container_died")]


def test_an_idle_registration_is_live_again_after_resume(desk):
    begun(desk)
    desk.append("state", state="succeeded")
    assert desk.deliver() == [("run_ended", "succeeded")]
    assert idle(desk)
    desk.ensured.clear()

    assert resume(desk).returncode == 0

    assert not idle(desk)
    assert len(desk.ensured) == 1, "the process is made to run"
    desk.append("task", taskId="002", newStatus="failed")
    assert desk.deliver()[1:] == [("task_failed", None)]


def test_an_idle_registration_is_live_again_after_doctor_fix(desk):
    begun(desk, more=("--auto-resume",))
    (desk.dir / "exited").unlink()  # the container is gone
    (desk.rdir() / "status.json").write_text(json.dumps({"state": "running"}))
    assert desk.watch() == "container_died"
    assert desk.deliver() == [("run_ended", "container_died")]
    assert idle(desk)
    desk.ensured.clear()

    result = desk.cli("--json", "doctor", "--fix")

    assert json.loads(result.stdout)["autoResume"]["resumed"] == ["my-run"], result.stdout
    assert len(desk.launches()) == 2 and not idle(desk)
    assert len(desk.ensured) == 1
    assert not desk.store.launch_lock_held(desk.run())


# -- what fails or stops ------------------------------------------------------

@pytest.mark.parametrize("found", [False, True], ids=["unnoticed", "found-before"])
def test_a_failed_docker_run_takes_back_what_resume_wrote(desk, found):
    begun(desk)
    if found:
        assert desk.watch() == "container_died"
    before = desk.store.run_file(desk.run())
    registrations = desk.registrations()
    desk.hook("on-run", "echo no-room >&2; exit 125")
    desk.ensured.clear()

    result = resume(desk)

    assert result.returncode == 1 and "no-room" in result.stderr
    assert desk.store.run_file(desk.run()) == before
    assert desk.registrations() == registrations
    assert not desk.store.launch_lock_held(desk.run())
    if not found:  # once before the command, once after what it took back
        assert len(desk.ensured) == 2
        assert desk.watch() == "container_died"


def test_a_refused_resume_removes_nothing_and_writes_nothing(desk):
    begun(desk)
    desk.mark("running")
    before = desk.store.run_file(desk.run())

    result = resume(desk)

    assert result.returncode == 5
    assert not desk.calls("rm")
    assert desk.store.run_file(desk.run()) == before
    assert not desk.store.launch_lock_held(desk.run())


def test_a_resume_that_stops_after_the_old_container_writes_nothing(desk):
    begun(desk)
    before = desk.store.run_file(desk.run())

    result = resume(desk, "--llm-header", "no-colon")

    assert result.returncode == 2
    assert desk.calls("rm") and len(desk.calls("run")) == 1, "only the start's"
    assert desk.store.run_file(desk.run()) == before
    assert not desk.store.launch_lock_held(desk.run())
    assert desk.watch() == "container_died"


def test_callbacks_that_cannot_be_updated_change_no_exit_code(desk):
    begun(desk)
    runs = desk.store.root / "runs"
    for path in runs.iterdir():
        path.unlink()
    runs.rmdir()
    runs.write_text("in the way")

    result = resume(desk)

    assert result.returncode == 0, result.stderr
    assert "cannot be updated" in result.stderr
    assert len(desk.calls("run")) == 2


def test_no_detach_follows_without_the_launch_lock(desk, monkeypatch):
    begun(desk)
    seen = []
    monkeypatch.setattr(cli_main, "_follow_to_the_end",
                        lambda args, run_id: seen.append(
                            desk.store.launch_lock_held(desk.run())))
    monkeypatch.setattr(cli_main, "_no_detach_exit_code", lambda *a: 0)

    assert resume(desk, "--no-detach").returncode == 0
    assert seen == [False]


def test_a_run_without_a_registration_gets_only_the_record_offset(desk):
    assert desk.start().returncode == 0
    desk.append("state", state="running")
    desk.mark("exited")

    result = resume(desk)

    assert result.returncode == 0, result.stderr
    assert not {"callbacks", "recordOffset"} & set(json.loads(result.stdout))
    host = json.loads((desk.rdir() / "host.json").read_text())
    assert host["recordOffset"] == (desk.rdir() / "events.jsonl").stat().st_size
    assert not desk.store.root.exists() and not desk.ensured


# -- beside other processes ---------------------------------------------------

def test_a_second_resume_waits_for_the_lock_and_checks_after_it(desk):
    begun(desk)
    held = desk.hold("on-run")
    desk.hook("on-run", (desk.dir / "on-run").read_text()
              + f"touch {shlex.quote(str(desk.dir / 'running'))}")
    with desk.store.try_lock_process():  # the children start no process
        first = desk.spawn("resume", "my-run")
        desk.marked(held)
        second = desk.spawn("resume", "my-run")
        wait_for_event(lambda: True if waits_for_a_lock(second.pid) else None,
                       what="the second resume to wait")
        desk.release()
        first.communicate(timeout=wait_bound())
        _out, err = second.communicate(timeout=wait_bound())

    assert first.returncode == 0
    assert second.returncode == 5 and "still running" in err
    assert len(desk.calls("run")) == 2, "the start's and one resume's"
    assert len(desk.launches()) == 2


def test_a_cli_that_dies_before_the_container_id_leaves_the_launch_to_docker(desk):
    begun(desk)
    desk.hook("on-run", f"touch {shlex.quote(str(desk.dir / 'running'))}\n"
                        "kill -KILL $PPID; exit 1")
    with desk.store.try_lock_process():
        child = desk.spawn("resume", "my-run")
        child.communicate(timeout=wait_bound())

    assert child.returncode == -signal.SIGKILL
    before, after = desk.launches()
    assert before["ending"]["reason"] == "container_died"
    assert after["container"] is None
    assert not desk.store.launch_lock_held(desk.run())
    assert desk.watch() is None, "the container runs"
    assert desk.calls("inspect")[-1].endswith(" ralphd-my-run")
    (desk.dir / "running").unlink()
    desk.mark("exited")
    assert desk.watch() == "container_died"


def witness(desk: Desk, run_id: str) -> None:
    """A registered run with a dead container, and wait until the process has
    written its death: by then it has looked, at least twice and apart."""
    desk.rdir(run_id).mkdir(parents=True)
    desk.append("state", run_id=run_id, state="running")
    [registration] = desk.registrations()
    with desk.store.registry() as reg:
        reg.write_run(desk.run(run_id), {"launches": [
            {"id": f"launch-{run_id}", "offset": 0, "container": "b" * 12,
             "startedAt": "2026-01-02T03:04:05Z"}]})
        reg.write_registration({
            **registration, "id": f"cb-{int(run_id[-1]):08x}", "command": "true",
            "run": run_id})
    wait_for_event(lambda: desk.launches(run_id)[-1].get("ending"),
                   what=f"the death of {run_id}")


@pytest.mark.parametrize("hook", ["on-rm", "on-run"])
def test_a_slow_resume_is_reported_as_no_death(desk, hook):
    begun(desk)
    if hook == "on-run":
        desk.append("state", state="exhausted")  # so resume writes no ending
    held = desk.hold(hook)
    with desk.store.try_lock_process():  # until the resume holds the launch lock
        child = desk.spawn("resume", "my-run")
        desk.marked(held)
    process = subprocess.Popen(
        [sys.executable, "-P", "-c", PROCESS], env=desk.environment(), cwd="/",
        start_new_session=True, stdin=subprocess.DEVNULL)
    desk.children.append(process)

    witness(desk, "witness-1")
    witness(desk, "witness-2")

    launches = desk.launches()
    assert len(launches) == (2 if hook == "on-run" else 1)
    assert [launch.get("ending") for launch in launches] == [None] * len(launches)
    assert process.poll() is None

    desk.release()
    _out, err = child.communicate(timeout=wait_bound())
    assert child.returncode == 0, err
    assert desk.launches()[-1]["container"] == "f" * 64
