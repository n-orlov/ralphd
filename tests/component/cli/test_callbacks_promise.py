"""PRD F: the promise of the run callbacks, end to end.

The real `ralphctl` code registers, launches and resumes, and starts the real
background process, which starts the real callers, with small timings. The
command is a shell script that appends its stdin to a file, docker is a script,
and each run's record is written by the test. No notifier is configured.

The command marks its own start and end, so every test also shows that no two
calls of the inbox overlapped. Events are told apart by what they say (each
line has a time of its own), and every one must keep one id however often it
arrives.
"""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest
import yaml

from ralphd.cli import callbacks_process
from ralphd.cli.callbacks_caller import FROM_SOURCE
from ralphd.cli.callbacks_store import Run
from tests.component.cli.test_cli_start_on_event import SECRET, Desk
from tests.conftest import with_ralphd_importable
from tests.event_wait import wait_bound, wait_for_event

# The background process with the test's timings. It notes each look, so that a
# test can tell that it has seen what was written before. While the file
# `crash-before-save` exists it starts its callers as CALLER, else as they are.
PROCESS = """
import json, os, subprocess, sys, types
from ralphd.cli import callbacks_caller, callbacks_process as process
crash, program = sys.argv[3:]
def popen(argv, **options):
    if os.path.exists(crash):
        assert argv[-2:] == ["-m", "ralphd.cli.callbacks_caller"]
        argv = [*argv[:-2], "-c", program, crash]
    return subprocess.Popen(argv, **options)
callbacks_caller.subprocess = types.SimpleNamespace(
    **{**vars(subprocess), "Popen": popen})
from ralphd.cli.callbacks_schedule import Scheduler
look = Scheduler.look
def noted(self):
    result = look(self)
    with open(sys.argv[2], "a") as looks:
        looks.write(".")
    return result
Scheduler.look = noted
sys.exit(process.main(**json.loads(sys.argv[1])))
"""
# The caller, killed once: its shell has ended with exit code 0 and has been waited
# for, and nothing of that is saved yet. It says so among the command's own marks.
CALLER = """
import os, signal, sys
from ralphd.cli import callbacks_caller as caller
crash = sys.argv[1]
run_command = caller.run_command
def killed_after(*args, **options):
    last = run_command(*args, **options)
    if last is None:
        os.unlink(crash)
        with open(os.path.join(os.path.dirname(crash), "marks"), "a") as marks:
            marks.write("crashed\\n")
        os.kill(os.getpid(), signal.SIGKILL)
    return last
caller.run_command = killed_after
sys.exit(caller.main())
"""
SMALL = {"poll": 0.05, "burst": 0.05, "gap": 0.05, "pauses": [0.05]}

# one event as the receiver tells it apart, without its id
Key = tuple[str, str, str, str | None, str | None, str]


def key_of(event: dict) -> Key:
    return (event.get("stateDir"), event["run"], event["type"],
            event.get("reason"), event.get("task"), event["time"])


class Promise(Desk):
    """The desk with two state directories, one shared command and the process
    that `ralphctl` itself starts."""

    def __init__(self, tmp_path: Path, capsys) -> None:
        super().__init__(tmp_path, capsys)
        self.first = self.registry
        self.second = tmp_path / "second-registry"
        self.second.mkdir()
        self.timings = dict(SMALL)
        self.processes: list[subprocess.Popen] = []
        self.seconds = 0
        here = shlex.quote(str(self.dir))
        self.hook("on-run", f"touch {here}/running; rm -f {here}/exited")
        self.command = f"""D={here}; : {SECRET}
if [ -e "$D/busy" ]; then rm "$D/busy"; echo refused >> "$D/marks"; exit 1; fi
echo start >> "$D/marks"
cat >> "$D/received"
while [ -e "$D/hold" ]; do sleep 0.02; done
echo end >> "$D/marks"
if [ -e "$D/kill-caller" ]; then rm "$D/kill-caller"; kill -KILL $PPID; fi
"""

    # -- runs ---------------------------------------------------------------

    def launch(self, run_id: str, registry: Path | None = None,
               *, register: str = "start") -> Path:
        """A run that goes on, with the command registered for it by `start
        --on-event` or, afterwards, by `on-event --exec`."""
        self.registry = registry or self.first
        at_start = (self.command,) if register == "start" else ()
        result = self.start(*at_start, run_id=run_id)
        assert result.returncode == 0, result.stderr
        if register == "exec":
            result = self.cli("on-event", run_id, "--exec", self.command)
            assert result.returncode == 0, result.stderr
        job = yaml.safe_load((self.cdir(run_id) / "job.yaml").read_text())
        assert "notifier_url" not in job and not job.get("on_complete_cmd")
        return self.registry

    def write(self, registry: Path, run_id: str, type_: str, **fields) -> str:
        """Append one line to the run's record; its time."""
        self.seconds += 1
        ts = f"2026-01-02T03:{self.seconds // 60:02d}:{self.seconds % 60:02d}Z"
        record = registry / "runs" / run_id / "events.jsonl"
        number = len(record.read_text().splitlines()) + 1 if record.exists() else 1
        with record.open("a") as handle:
            handle.write(json.dumps(
                {"id": number, "ts": ts, "type": type_, **fields}) + "\n")
        return ts

    def parked(self, registry: Path, run_id: str) -> Key:
        ts = self.write(registry, run_id, "input.parked", kind="secret")
        return (Run.at(registry, run_id).state_dir, run_id, "input_needed",
                "secret", None, ts)

    def failed(self, registry: Path, run_id: str, task: str) -> Key:
        ts = self.write(registry, run_id, "task", taskId=task, newStatus="failed")
        return (Run.at(registry, run_id).state_dir, run_id, "task_failed",
                None, task, ts)

    def ended(self, registry: Path, run_id: str) -> Key:
        ts = self.write(registry, run_id, "state", state="succeeded")
        return (Run.at(registry, run_id).state_dir, run_id, "run_ended",
                "succeeded", None, ts)

    # -- the process --------------------------------------------------------

    def process_command(self) -> list[str]:
        return [sys.executable, *FROM_SOURCE, "-P", "-c", PROCESS,
                json.dumps(self.timings), str(self.dir / "looks"),
                str(self.dir / "crash-before-save"), CALLER]

    def running_process(self) -> None:
        wait_for_event(lambda: True if self.store.process_running() else None,
                       what="the process to hold its lock")

    def looked(self) -> None:
        """Wait for a whole look that began after this moment."""
        def looks() -> int:
            path = self.dir / "looks"
            return path.stat().st_size if path.exists() else 0

        before = looks()
        wait_for_event(lambda: True if looks() >= before + 2 else None,
                       what="two more looks of the process")

    def kill_process(self) -> None:
        for process in self.processes:
            process.kill()
            process.wait(timeout=wait_bound())
        assert not self.store.process_running()

    def next_command(self) -> None:
        """Any `ralphctl` command, which starts a process that is down."""
        before = len(self.processes)
        result = self.cli("runs")
        assert result.returncode == 0, result.stderr
        assert len(self.processes) == before + 1

    def process_ends(self) -> None:
        """The process leaves by itself once nothing is live."""
        wait_for_event(
            lambda: True if all(p.poll() is not None for p in self.processes)
            else None, what="the process to end")
        assert not self.store.process_running()

    # -- what arrived -------------------------------------------------------

    def marks(self) -> list[str]:
        path = self.dir / "marks"
        return path.read_text().split() if path.exists() else []

    def received(self) -> list[list[dict]]:
        """The events of each call that reached the receiver."""
        path = self.dir / "received"
        text = path.read_text() if path.exists() else ""
        return [json.loads(line)["events"]
                for line in text.splitlines(keepends=True) if line.endswith("\n")]

    def times(self) -> Counter[Key]:
        """How often each event arrived."""
        return Counter(key_of(event) for call in self.received() for event in call)

    def arrive(self, *keys: Key, count: int = 1) -> None:
        wait_for_event(
            lambda: True if all(self.times()[k] >= count for k in keys) else None,
            what=f"{count} deliveries of {keys}")

    def saved(self) -> None:
        """Wait until the call that is under way has saved its result."""
        def done():
            lock = self.store.try_lock_inbox(self.command)
            if lock is None:
                return None
            with lock:
                record = lock.read() or {}
            return True if record.get("positions") and not record.get("attempt") else None

        wait_for_event(done, what="the result of the call")

    def check(self, *keys: Key) -> None:
        """Every one of `keys` arrived, nothing else did, each event kept one id
        and no id stood for two, and the calls did not overlap."""
        times = self.times()
        assert set(times) == set(keys)
        ids: dict[Key, set[str]] = {}
        for call in self.received():
            for event in call:
                ids.setdefault(key_of(event), set()).add(event["id"])
        assert all(len(of_one) == 1 for of_one in ids.values()), ids
        assert len(set().union(*ids.values())) == len(ids)
        marks = [mark for mark in self.marks() if mark in ("start", "end")]
        assert marks == ["start", "end"] * (len(marks) // 2), "calls overlapped"

    def stop(self) -> None:
        for process in self.processes:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=wait_bound())
        (self.dir / "hold").unlink(missing_ok=True)

        def free():
            lock = self.store.try_lock_inbox(self.command)
            if lock is None:
                return None
            lock.release()
            return True

        if self.store.root.is_dir():  # a caller outlives its process
            wait_for_event(free, what="the inbox lock")
        super().stop()


@pytest.fixture
def promise(tmp_path, monkeypatch, capsys):
    promise = Promise(tmp_path, capsys)
    start = callbacks_process.start_process
    environment = callbacks_process.process_environment

    def record(store):
        promise.processes.append(start(store))
        return promise.processes[-1]

    monkeypatch.setattr(callbacks_process, "start_process", record)
    monkeypatch.setattr(callbacks_process, "process_command", promise.process_command)
    # the checkout's code, in the process that a command starts
    monkeypatch.setattr(
        callbacks_process, "process_environment",
        lambda store, environ: with_ralphd_importable(environment(store, environ)))
    yield promise
    promise.stop()


# -- 1 ------------------------------------------------------------------------

def test_a_run_parks_is_answered_fails_a_task_and_ends(promise):
    first = promise.launch("run-a")
    second = promise.launch("run-b", promise.second, register="exec")
    runs = ((first, "run-a"), (second, "run-b"))

    parks = [promise.parked(*run) for run in runs]
    promise.arrive(*parks)
    for run in runs:
        promise.write(*run, "input.answered")
    rest = [key for run in runs
            for key in (promise.failed(*run, "001"), promise.ended(*run))]
    promise.arrive(*rest)

    promise.process_ends()
    promise.check(*parks, *rest)
    assert {key[0] for key in promise.times()} == {
        Run.at(first, "run-a").state_dir, Run.at(second, "run-b").state_dir}


# -- 2 ------------------------------------------------------------------------

def test_no_event_is_lost_when_the_process_or_a_caller_is_killed(promise):
    # a burst so long that the first process sees the events and calls nothing
    promise.timings["burst"] = 1e9
    run = (promise.launch("my-run"), "my-run")
    promise.running_process()

    before = promise.failed(*run, "001")
    promise.looked()
    assert promise.marks() == [], "killed before a call"
    promise.kill_process()
    promise.timings = dict(SMALL)
    (promise.dir / "busy").touch()  # and the receiver refuses the next call
    promise.next_command()
    promise.arrive(before)
    assert promise.marks()[0] == "refused"
    promise.saved()

    (promise.dir / "hold").touch()
    during = promise.failed(*run, "002")
    promise.arrive(during)
    promise.kill_process()  # during a call, whose caller lives on
    meanwhile = promise.failed(*run, "003")
    promise.next_command()
    promise.looked()
    assert promise.times()[meanwhile] == 0, "no call beside the one under way"
    (promise.dir / "hold").unlink()
    promise.arrive(meanwhile)
    promise.saved()

    (promise.dir / "kill-caller").touch()  # by the command, as its last act
    unfinished = promise.failed(*run, "004")
    promise.arrive(unfinished, count=2)
    promise.saved()
    assert not (promise.dir / "kill-caller").exists()

    # the command has succeeded and ended, and its caller dies before the save
    (promise.dir / "crash-before-save").touch()
    unsaved = promise.failed(*run, "005")
    promise.arrive(unsaved, count=2)
    promise.saved()
    assert promise.marks()[-5:] == ["start", "end", "crashed", "start", "end"]
    assert promise.times()[unsaved] == 2, "made again once, and then saved"

    promise.check(before, during, meanwhile, unfinished, unsaved)


# -- 3 ------------------------------------------------------------------------

def test_what_was_written_while_the_process_was_down_is_one_call(promise):
    first = promise.launch("run-a")
    promise.launch("run-b")
    second = promise.launch("run-c", promise.second)
    promise.running_process()
    promise.kill_process()

    backlog = [promise.parked(first, "run-a"), promise.failed(first, "run-b", "001"),
               promise.failed(second, "run-c", "002"), promise.ended(first, "run-a"),
               promise.parked(second, "run-c")]
    assert promise.received() == []
    promise.next_command()
    promise.arrive(*backlog)
    promise.saved()
    promise.looked()

    [call] = promise.received()
    assert sorted(map(key_of, call)) == sorted(backlog)
    promise.check(*backlog)


# -- 4 ------------------------------------------------------------------------

def test_a_run_killed_and_resumed_while_the_process_is_down_loses_nothing(promise):
    registry = promise.launch("my-run")
    run = (registry, "my-run")
    told = promise.failed(*run, "001")
    promise.arrive(told)
    promise.saved()
    promise.kill_process()

    last = promise.failed(*run, "002")
    (promise.dir / "running").unlink()  # killed, without a last event
    promise.mark("exited")
    # the call that brings the death is made twice
    (promise.dir / "kill-caller").touch()
    with promise.store.try_lock_process():  # down until the resume has returned
        result = promise.cli("resume", "my-run")
    assert result.returncode == 0, result.stderr
    promise.next_command()

    old, new = promise.launches()
    assert old.get("ending"), "the resume records no ending of the launch before"
    death = (Run.at(*run).state_dir, "my-run", "run_ended", "container_died",
             None, old["ending"]["time"])
    promise.arrive(death, last, count=2)
    later = [promise.failed(*run, "003"), promise.ended(*run)]
    promise.arrive(*later)

    promise.process_ends()
    promise.check(told, last, death, *later)
    assert promise.times()[told] == 1, "what was delivered is not numbered anew"
    assert "ending" not in new
