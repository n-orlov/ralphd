"""PRD C.2: `ralphctl resume`, and `doctor --fix` through it, of a run that has
callbacks: the launch lock, the new launch and the previous one's ending.

The docker script and `ralphctl` are those of test_cli_start_on_event.py. A run
is started there with a registration, and its container then marked exited.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import shlex
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from ralphd.cli import callbacks_launches, callbacks_schedule
from ralphd.cli import main as cli_main
from ralphd.cli.callbacks_caller import caller_environment, start_caller
from ralphd.cli.callbacks_launches import DockerWatch
from ralphd.cli.callbacks_reader import Position, read_run
from ralphd.cli.callbacks_schedule import Scheduler, standing
from ralphd.cli.callbacks_store import Store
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


@contextlib.contextmanager
def unsearchable_runs(desk: Desk):
    """`runs/` leads through a directory that cannot be searched, so no run
    file can be looked up, and ralphctl cannot give itself the permission."""
    runs = desk.store.root / "runs"
    locked = desk.dir / "locked"
    locked.mkdir()
    if runs.exists():
        runs.rename(locked / "runs")
    else:
        (locked / "runs").mkdir(parents=True)
    desk.store.root.mkdir(exist_ok=True)
    runs.symlink_to(locked / "runs")
    locked.chmod(0)
    try:
        yield
    finally:
        locked.chmod(0o700)


@contextlib.contextmanager
def runs_is_a_file(desk: Desk):
    desk.store.root.mkdir(exist_ok=True)
    (desk.store.root / "runs").write_text("in the way")
    yield


def said(result) -> tuple[dict, str]:
    """What a `resume` printed, without what differs from one to the next."""
    printed = json.loads(result.stdout)
    for name in ("port", "apiUrl", "startedAt"):
        printed.pop(name)
    return printed, result.stderr


@pytest.mark.parametrize("registered", ["nothing", "another-run"])
@pytest.mark.parametrize("broken", [unsearchable_runs, runs_is_a_file])
def test_a_run_without_a_registration_needs_no_run_file_lookup(desk, registered, broken):
    assert desk.start().returncode == 0
    desk.append("state", state="running")
    desk.mark("exited")
    before = resume(desk)  # with no callbacks directory at all
    assert before.returncode == 0, before.stderr
    (desk.store.root / "registrations").mkdir(parents=True)
    if registered == "another-run":
        with desk.store.registry() as reg:
            reg.write_registration({
                "id": "cb-0000000a", "command": "true", "run": "another-run",
                "stateDir": desk.run().state_dir})
    desk.append("state", state="running")
    desk.mark("exited")

    with broken(desk):
        result = resume(desk)

    assert result.returncode == 0, result.stderr
    assert said(result) == said(before)
    assert len(desk.calls("run")) == 3, "the start's and two resumes'"
    host = json.loads((desk.rdir() / "host.json").read_text())
    assert host["recordOffset"] == (desk.rdir() / "events.jsonl").stat().st_size


@contextlib.contextmanager
def unsearchable_root(desk: Desk):
    locked = desk.dir / "locked"
    locked.mkdir()
    desk.store.root.symlink_to(locked / "callbacks")
    locked.chmod(0)
    try:
        yield
    finally:
        locked.chmod(0o700)


@contextlib.contextmanager
def root_is_a_file(desk: Desk):
    desk.store.root.write_text("in the way")
    yield


@contextlib.contextmanager
def root_is_a_loop(desk: Desk):
    desk.store.root.symlink_to(desk.store.root)
    yield


@contextlib.contextmanager
def nothing_can_be_listed(desk: Desk):
    """Neither the run file can be looked up nor the registrations listed."""
    desk.store.root.mkdir()
    (desk.store.root / "registrations").write_text("in the way")
    with unsearchable_runs(desk):
        yield


@pytest.mark.parametrize("broken", [
    root_is_a_file, unsearchable_root, root_is_a_loop, nothing_can_be_listed])
def test_a_run_without_a_registration_needs_no_callbacks_directory(desk, broken):
    assert desk.start().returncode == 0
    desk.append("state", state="running")
    desk.mark("exited")
    before = resume(desk)  # with no callbacks directory at all
    assert before.returncode == 0 and not desk.store.root.exists(), before.stderr
    desk.append("state", state="running")
    desk.mark("exited")

    with broken(desk):
        result = resume(desk)

    assert result.returncode == 0, result.stderr
    assert said(result) == said(before)
    assert len(desk.calls("run")) == 3, "the start's and two resumes'"
    host = json.loads((desk.rdir() / "host.json").read_text())
    assert host["recordOffset"] == (desk.rdir() / "events.jsonl").stat().st_size


def test_a_run_with_a_run_file_says_that_its_registrations_cannot_be_listed(desk):
    begun(desk)
    registrations = desk.store.root / "registrations"
    registrations.rename(desk.store.root / "set-aside")
    locked = desk.dir / "locked"
    locked.mkdir()
    registrations.symlink_to(locked / "registrations")
    locked.chmod(0)
    try:
        result = resume(desk)
    finally:
        locked.chmod(0o700)

    assert result.returncode == 0, result.stderr
    assert "the callbacks of this run cannot be updated" in result.stderr
    assert len(desk.calls("run")) == 2


@pytest.mark.parametrize("broken", [unsearchable_runs, runs_is_a_file])
def test_a_run_with_a_registration_says_that_it_cannot_be_updated(desk, broken):
    begun(desk)
    if broken is runs_is_a_file:
        (desk.store.root / "runs").rename(desk.store.root / "set-aside")

    with broken(desk):
        result = resume(desk)

    assert result.returncode == 0, result.stderr
    assert "the callbacks of this run cannot be updated" in result.stderr
    assert len(desk.calls("run")) == 2


@pytest.mark.parametrize("lost", ["before", "at-the-lookup"])
def test_a_registered_run_gets_the_launch_although_runs_cannot_be_searched(
        desk, lost, monkeypatch):
    """`ralphctl` gives its own directory the permission back when it opens a
    lock there: in the check of the callback process, or after the lookup of
    the run file has failed and a registration that can be read has told."""
    begun(desk)
    runs = desk.store.root / "runs"
    lookup, failed = Store.has_run_file, []

    def denied(store, run):
        runs.chmod(0)
        try:
            return lookup(store, run)
        except PermissionError as exc:
            failed.append(exc)
            raise

    with monkeypatch.context() as patched:
        if lost == "before":
            runs.chmod(0)
        else:
            patched.setattr(Store, "has_run_file", denied)
        try:
            result = resume(desk)
        finally:
            runs.chmod(0o700)

    assert len(failed) == (lost == "at-the-lookup")
    assert result.returncode == 0, result.stderr
    assert "callbacks" not in result.stderr
    before, after = desk.launches()
    assert before["ending"]["reason"] == "container_died"
    assert after["take"] and after["container"] == "f" * 64
    assert desk.deliver() == [("run_ended", "container_died")]


def test_a_registration_that_cannot_be_read_still_gets_the_launch(desk):
    """With a run file it can be this run's, which the process reads again."""
    begun(desk)
    [path] = (desk.store.root / "registrations").iterdir()
    path.chmod(0)
    try:
        result = resume(desk)
    finally:
        path.chmod(0o600)

    assert result.returncode == 0, result.stderr
    assert "callbacks" not in result.stderr
    before, after = desk.launches()
    assert before["ending"]["reason"] == "container_died"
    assert after["take"] and after["container"] == "f" * 64
    assert desk.deliver() == [("run_ended", "container_died")]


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


def begin_slow_resume(desk: Desk, hook: str, then: str = "") -> subprocess.Popen:
    """A `resume` that docker holds at `hook`, and does `then` when released, with
    the background process looking on. It has looked at the run meanwhile: it
    has delivered an event written during the wait."""
    held = desk.hold(hook)
    desk.hook(hook, (desk.dir / hook).read_text() + then)
    with desk.store.try_lock_process():  # until the resume holds the launch lock
        child = desk.spawn("resume", "my-run")
        desk.marked(held)
    process = subprocess.Popen(
        [sys.executable, "-P", "-c", PROCESS], env=desk.environment(), cwd="/",
        start_new_session=True, stdin=subprocess.DEVNULL)
    desk.children.append(process)
    witness(desk, "witness-1")
    witness(desk, "witness-2")
    desk.append("task", taskId="001", newStatus="failed")
    wait_for_event(lambda: saved_position(desk), what="the call for the event")
    assert process.poll() is None
    return child


def called(desk: Desk) -> list[dict]:
    """The events the run's command was called with so far."""
    path = desk.dir / "calls-made"
    lines = path.read_text().splitlines(keepends=True) if path.exists() else []
    return [event for line in lines if line.endswith("\n")
            for event in json.loads(line)["events"]]


def saved_position(desk: Desk) -> dict | None:
    """The run's position, None until the first call's result is saved."""
    [registration] = desk.registrations()
    inbox = desk.store.inbox(registration["command"]) or {}
    return inbox.get("positions", {}).get(registration["id"])


def ended(desk: Desk) -> list[dict]:
    return [event for event in called(desk) if event["type"] == "run_ended"]


def assert_no_ending_was_told(desk: Desk) -> None:
    assert [event["type"] for event in called(desk)] == ["task_failed"]
    assert saved_position(desk)["endings"] == 0
    assert not idle(desk)


@pytest.mark.parametrize("hook, state, reason", [
    ("on-rm", None, "container_died"),
    ("on-run", None, "container_died"),  # noted by resume itself before docker run
    ("on-run", "exhausted", "exhausted"),
])
def test_a_slow_resume_is_reported_as_no_death(desk, hook, state, reason):
    begun(desk)
    if state:
        desk.append("state", state=state)
    child = begin_slow_resume(desk, hook, f"touch {shlex.quote(str(desk.dir / 'running'))}"
                              if hook == "on-run" else "")
    if hook == "on-rm":
        desk.hook("on-run", f"touch {shlex.quote(str(desk.dir / 'running'))}")

    launches = desk.launches()
    assert len(launches) == (2 if hook == "on-run" else 1)
    assert "ending" not in launches[-1]
    assert_no_ending_was_told(desk)

    desk.release()
    _out, err = child.communicate(timeout=wait_bound())
    assert child.returncode == 0, err
    [event] = wait_for_event(lambda: ended(desk) or None,
                             what="the ending of the launch before")
    assert event["reason"] == reason
    assert desk.launches()[-1]["container"] == "f" * 64
    assert "ending" not in desk.launches()[-1], "the new container runs"


def lock_is_free(desk: Desk) -> bool:
    """Whether a `resume` would get the run's launch lock now."""
    path = desk.store.root / "runs" / f"{desk.run().key}.lock"
    if not path.exists():
        return True
    with path.open("rb") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
    return True


@pytest.mark.parametrize("locked_before", [True, False],
                         ids=["lock-file", "no-lock-file"])
def test_a_resume_between_the_run_file_and_the_record_mixes_no_endings(
        desk, monkeypatch, locked_before):
    """The new launch ends at once. A look that knew the old launches and read
    the new record would tell that ending under the old launch's id."""
    begun(desk)
    if not locked_before:  # as for a run registered by `on-event`
        (desk.store.root / "runs" / f"{desk.run().key}.lock").unlink()
    line = json.dumps({"id": 3, "ts": "2026-01-02T03:04:05Z", "type": "state",
                       "state": "succeeded"})
    desk.hook("on-run", f"echo {shlex.quote(line)} >> "
                        f"{shlex.quote(str(desk.rdir() / 'events.jsonl'))}")
    results, looks = [], []
    read = callbacks_schedule.read_run

    def read_after_a_resume(*args, **kwargs):
        # the scheduler has the run file and has not opened the record yet
        looks.append(args)
        if len(looks) == 1 and lock_is_free(desk):  # `resume` looks too
            results.append(resume(desk))
        return read(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(callbacks_schedule, "read_run", read_after_a_resume)
        desk.deliver()
    assert looks
    if not results:  # it had to wait for the look
        results.append(resume(desk))
    desk.deliver()
    desk.deliver()

    assert [result.returncode for result in results] == [0]
    assert len(desk.launches()) == 2
    told = [(event["type"], event["reason"]) for event in called(desk)]
    assert told == [("run_ended", "container_died"), ("run_ended", "succeeded")]
    assert len({event["id"] for event in called(desk)}) == 2
    assert idle(desk)


def test_an_ending_that_a_slow_resume_takes_back_is_not_told(desk):
    begun(desk)
    before = desk.store.run_file(desk.run())
    running = shlex.quote(str(desk.dir / "running"))
    # the old container shows as running again, so docker shows no death either
    child = begin_slow_resume(desk, "on-run",
                              f"touch {running}; echo no-room >&2; exit 125")
    assert desk.launches()[0]["ending"]["reason"] == "container_died"
    assert_no_ending_was_told(desk)

    desk.release()
    _out, err = child.communicate(timeout=wait_bound())
    assert child.returncode == 1 and "no-room" in err
    assert desk.store.run_file(desk.run()) == before
    # the process has looked again: it delivers what is written now
    desk.append("task", taskId="002", newStatus="failed")
    wait_for_event(lambda: called(desk)[1:] or None, what="the event after it")
    assert [event["type"] for event in called(desk)] == ["task_failed"] * 2

    (desk.dir / "running").unlink()
    [event] = wait_for_event(lambda: ended(desk) or None, what="the death")
    assert event["reason"] == "container_died"
    assert len(desk.launches()) == 1


@pytest.mark.parametrize("fails", [False, True], ids=["resumed", "failed"])
def test_registering_during_a_resume_returns_and_follows_what_became_of_it(desk, fails):
    begun(desk)
    held = desk.hold("on-run")
    desk.hook("on-run", (desk.dir / "on-run").read_text()
              + ("exit 125" if fails else f"touch {shlex.quote(str(desk.dir / 'running'))}"))
    with desk.store.try_lock_process():
        resuming = desk.spawn("resume", "my-run")
        desk.marked(held)
        registering = desk.spawn("on-event", "my-run", "--exec", desk.noting("second"))
        _out, err = registering.communicate(timeout=wait_bound())
        assert registering.returncode == 0, err
        assert resuming.poll() is None, "it did not wait for the resume"
        assert desk.deliver("second") == []
        desk.release()
        resuming.communicate(timeout=wait_bound())

    assert resuming.returncode == (1 if fails else 0)
    if fails:  # the launch before is the latest one still, and it is over
        assert desk.watch() == "container_died"
        assert desk.deliver("second") == [("run_ended", "container_died")]
    else:  # the ending of the launch before is not in force any more
        assert desk.deliver("second") == []
        assert desk.deliver() == [("run_ended", "container_died")]


def test_a_call_during_a_failing_resume_does_not_cover_the_death_it_takes_back(desk):
    """Registered on a parked run while `resume` is in `docker run`: the park is
    due at once, and the launch before is the latest again when that fails. Another
    run has the same command, so that a call does go out and is saved meanwhile."""
    assert desk.start(desk.noting("second"), run_id="other").returncode == 0
    desk.append("spend.warning", run_id="other")
    begun(desk)
    desk.append("input.parked", kind="secret")
    held = desk.hold("on-run")
    desk.hook("on-run", (desk.dir / "on-run").read_text() + "exit 125")
    with desk.store.try_lock_process():
        resuming = desk.spawn("resume", "my-run")
        desk.marked(held)
        assert desk.cli("on-event", "my-run", "--exec",
                        desk.noting("second")).returncode == 0
        for _look in range(2):  # the second one after the call was saved
            assert desk.deliver("second") == [("budget_near", "spend")]
        desk.release()
        resuming.communicate(timeout=wait_bound())
    assert resuming.returncode == 1

    assert desk.deliver("second")[1:] == [("input_needed", "secret")]
    assert desk.watch() == "container_died"
    assert desk.deliver("second")[2:] == [("run_ended", "container_died")]


def ending_id(desk: Desk) -> str:
    """The event id of the first launch's ending."""
    events = read_run(desk.run(), Position(), launches=desk.launches()).events
    return next(event.id for event in events if event.type == "run_ended")


def test_a_resume_waits_for_a_call_to_start_and_not_for_its_command(desk, tmp_path):
    """The scheduler has decided on a call with the run's ending, and its caller,
    a real process, is held at the start of its interpreter. The command then
    runs until the test ends it."""
    reached, may_go_on, started, go = (
        desk.dir / name for name in ("reached", "may-go-on", "started", "go"))
    os.mkfifo(may_go_on)
    os.mkfifo(go)
    site = tmp_path / "site"
    site.mkdir()
    (site / "sitecustomize.py").write_text(
        f"open({str(reached)!r}, 'w').close()\nopen({str(may_go_on)!r}).read()\n")
    command = (f"{desk.noting()}; : > {shlex.quote(str(started))}; "
               f"read line < {shlex.quote(str(go))}")
    begun(desk, command)
    desk.append("state", state="succeeded")
    ending = ending_id(desk)
    environ = desk.environment()
    env = {**caller_environment(environ),
           "PYTHONPATH": f"{site}{os.pathsep}{environ['PYTHONPATH']}"}

    callers = []

    def start(call):
        callers.append(start_caller(call, env=env))
        return callers[-1]

    try:
        with desk.store.try_lock_process():  # the resume starts no process
            [call] = Scheduler(desk.store, start=start).look().started
            wait_for_event(lambda: reached.exists() or None, what="the caller")
            resuming = desk.spawn("resume", "my-run")
            wait_for_event(lambda: True if waits_for_a_lock(resuming.pid) else None,
                           what="the resume to wait for the call to start")
            assert not called(desk) and len(desk.launches()) == 1

            may_go_on.write_text("")
            _out, err = resuming.communicate(timeout=wait_bound())

        assert resuming.returncode == 0, err
        assert len(desk.launches()) == 2
        wait_for_event(lambda: started.exists() or None, what="the command")
        with desk.store.try_lock_process():  # one that starts while the command runs
            again = desk.spawn("resume", "my-run")
            _out, err = again.communicate(timeout=wait_bound())
        assert again.returncode == 0, err
        assert len(desk.launches()) == 3
        assert desk.store.inbox(command)["attempt"]["callId"] == call.id, "it runs on"
        go.write_text("\n")
        assert callers[0].wait(wait_bound()) == 0
        assert saved_position(desk)["endings"] == 1
        assert [(event["type"], event["id"]) for event in called(desk)] == [
            ("run_ended", ending)]
    finally:
        for caller in callers:
            if caller.poll() is None:
                caller.kill()
                caller.wait(wait_bound())
        with contextlib.suppress(OSError):  # a command that still reads
            fd = os.open(go, os.O_WRONLY | os.O_NONBLOCK)
            os.write(fd, b"\n")
            os.close(fd)


@pytest.mark.parametrize("number", [1, 2], ids=["first-look", "confirming-look"])
def test_a_resume_that_comes_as_a_docker_look_begins_waits_until_docker_runs(
        desk, monkeypatch, number):
    """The look has read the run file and is about to start docker. A real
    `resume` gets the lock only once it has, and stops at its `docker rm`: that
    look counts for nothing, and none begins until the lock is free."""
    begun(desk)
    watch = DockerWatch(desk.store, gap=0.0)
    env = desk.registrations()[0]["env"]
    if number == 2:
        assert not watch.look(desk.run(), env)
    before = desk.calls()
    held = desk.hold("on-rm")
    real_sh, resuming, came = cli_main.sh, [], []

    def lock_or_wait():
        if waits_for_a_lock(resuming[0].pid):
            return "it waits"
        return "it has the lock" if (desk.dir / held).exists() else None

    def sh(cmd, *, started, **kwargs):
        def now_started():
            started()
            desk.marked(held)
            came.append("it has the lock")

        resuming.append(desk.spawn("resume", "my-run"))
        came.append(wait_for_event(lock_or_wait, what="the resume at the lock"))
        came.append(desk.calls() == before)
        return real_sh(cmd, started=now_started, **kwargs)

    with desk.store.try_lock_process():  # the resume starts no process
        with monkeypatch.context() as patch:
            patch.setattr(cli_main, "sh", sh)
            assert not watch.look(desk.run(), env)
        # noted there and compared here: the look reads an error as no answer
        assert came == ["it waits", True, "it has the lock"]
        asked = desk.calls("inspect")
        assert desk.store.launch_lock_held(desk.run())
        for _look in range(2):
            assert not watch.look(desk.run(), env)
        assert desk.calls("inspect") == asked, "nothing is asked during the resume"
        assert "ending" not in desk.launches()[0]
        desk.release()
        _out, err = resuming[0].communicate(timeout=wait_bound())

    assert resuming[0].returncode == 0, err
    assert len(desk.launches()) == 2
    ending = ending_id(desk)
    assert desk.deliver() == [("run_ended", "container_died")]
    assert [event["id"] for event in called(desk)] == [ending]
    # the new container's death takes two looks of its own
    assert not watch.look(desk.run(), env)
    assert watch.look(desk.run(), env)


@pytest.mark.parametrize("how", ["refused", "docker-run-fails"])
def test_a_resume_during_a_docker_look_voids_the_look(desk, monkeypatch, how):
    """A real `resume` that leaves the latest launch as it was, while docker
    answers the look that would have confirmed the death."""
    begun(desk)
    watch = DockerWatch(desk.store, gap=0.0)
    env = desk.registrations()[0]["env"]
    watch.look(desk.run(), env)
    ask, results = callbacks_launches.ask_docker, []

    def resume_meanwhile(*args):
        answer = ask(*args)
        if how == "refused":
            desk.mark("running")
            results.append(resume(desk))
            (desk.dir / "running").unlink()
        else:
            desk.hook("on-run", "exit 125")
            results.append(resume(desk))
        return answer

    with monkeypatch.context() as patch:
        patch.setattr(callbacks_launches, "ask_docker", resume_meanwhile)
        assert not watch.look(desk.run(), env)

    assert [r.returncode for r in results] == [5 if how == "refused" else 1]
    [launch] = desk.launches()
    assert "ending" not in launch
    assert desk.watch() == "container_died"
    ending = ending_id(desk)
    assert desk.deliver() == [("run_ended", "container_died")]
    [event] = called(desk)
    assert event["id"] == ending


def test_a_run_without_a_launch_record_resumed_with_the_choice_wakes_the_callback_once(desk):
    """A run from before 0.44.0 (PRD v0.44 H.3): the explicit choice adds one launch, and the
    end of that one is called once."""
    begun(desk)
    (desk.cdir() / "launch.json").unlink()
    [first] = desk.launches()

    result = resume(desk, "--no-workspace", "--default-image")

    assert result.returncode == 0, result.stderr
    before, after = desk.launches()
    assert before["id"] == first["id"] != after["id"]
    assert after["container"] == "f" * 64 and "ending" not in after
    assert desk.deliver() == [("run_ended", "container_died")], "the launch before"
    desk.append("state", state="succeeded")
    assert desk.deliver()[1:] == [("run_ended", "succeeded")]
    assert desk.deliver()[1:] == [("run_ended", "succeeded")], "no second call"
