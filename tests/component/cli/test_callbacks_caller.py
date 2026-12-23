"""PRD D.1 and D.2: one call of one inbox, with real processes.

`ralphd.cli.callbacks_caller` over a temporary `RALPHD_CALLBACKS_DIR`: the
caller is a real process, the command a real `/bin/sh` script, and time limits
are small ones passed in. A command reads the event data and writes its own
start and end marks, and `check_marks` fails when two calls of one inbox
overlapped or an event was not covered by a call that ran to its end.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
import sys
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ralphd.cli import callbacks_caller as caller_module
from ralphd.cli.callbacks_caller import Call, make_call, start_caller
from ralphd.cli.callbacks_store import Run, Store
from tests.conftest import with_ralphd_importable
from tests.event_wait import scaled, wait_bound, wait_for_event

REG_A = "cb-0000000a"
REG_B = "cb-0000000b"
START = {"offset": 0, "line": None, "first": None, "endings": 0}
AFTER = {"offset": 40, "line": "l", "first": "f", "endings": 0}
# a bounded wait of a command for the file the test creates
UNTIL_RELEASED = ('i=0; while [ ! -e "$D/release" ] && [ $i -lt 3000 ]; '
                  'do sleep 0.02; i=$((i+1)); done')


class Desk:
    """One test's inbox: its store, the user's home, and the directory the
    command writes its marks to."""

    def __init__(self, tmp_path: Path) -> None:
        self.dir = tmp_path / "marks"
        self.home = tmp_path / "home"
        self.dir.mkdir()
        self.home.mkdir()
        self.store = Store(tmp_path / "callbacks")
        self.run = Run.at(tmp_path, "my-run")
        self.env = {"PATH": os.environ["PATH"], "HOME": str(self.home)}
        self.callers: list[subprocess.Popen] = []
        self.command = ""

    def script(self, body: str) -> str:
        """A command that marks its start and end around `body`."""
        self.command = f"""D={shlex.quote(str(self.dir))}
read -r payload
[ -s "$D/pid" ] && kill -0 "$(cat "$D/pid")" 2>/dev/null && echo overlap >> "$D/marks"
echo $$ > "$D/pid"
printf 'start %s\\n' "$payload" >> "$D/marks"
{body}
printf 'end %s\\n' "$payload" >> "$D/marks"
"""
        return self.command

    def register(self, registration_id: str = REG_A, *, env: dict | None = None,
                 created: str = "2026-01-02T03:04:05Z") -> None:
        with self.store.registry() as reg:
            reg.write_registration({
                "id": registration_id, "command": self.command,
                "stateDir": self.run.state_dir, "run": self.run.run_id,
                "createdAt": created, "env": self.env if env is None else env})

    def unregister(self, registration_id: str) -> None:
        with self.store.registry() as reg:
            assert reg.remove_registration(registration_id)

    def call(self, *events: str, registrations: tuple[str, ...] = (REG_A,),
             saved: dict | None = None) -> Call:
        call_id = "call-" + hashlib.sha256(" ".join(events).encode()).hexdigest()[:8]
        payload = json.dumps({"id": call_id, "events": [{"id": e} for e in events]})
        return Call(self.command, call_id, payload + "\n",
                    {r: (saved, AFTER) for r in registrations})

    def start(self, call: Call, **limits) -> subprocess.Popen:
        """The real caller process."""
        env = with_ralphd_importable(
            {**caller_module.caller_environment(os.environ),
             "RALPHD_CALLBACKS_DIR": str(self.store.root)})
        process = start_caller(call, env=env, **limits)
        self.callers.append(process)
        return process

    def finish(self, process: subprocess.Popen) -> None:
        assert process.wait(timeout=wait_bound()) == 0

    def read(self, name: str) -> str:
        return (self.dir / name).read_text()

    def marks(self) -> list[tuple[str, str]]:
        try:
            lines = self.read("marks").splitlines()
        except FileNotFoundError:
            return []
        return [(line.partition(" ")[0], line.partition(" ")[2]) for line in lines]

    def started(self, count: int = 1) -> None:
        wait_for_event(
            lambda: True if [m for m, _ in self.marks()].count("start") >= count else None,
            what=f"start mark {count}")

    def release(self) -> None:
        (self.dir / "release").touch()

    def check_marks(self, *events: str, killed: int = 0) -> None:
        """No two calls overlapped, and every event was in one that ran to its
        end. `killed` calls have a start and, since they were killed, no end."""
        running, unended, covered = None, 0, set()
        for mark, payload in self.marks():
            assert mark in ("start", "end"), "two calls of one inbox overlapped"
            if mark == "start":
                unended += running is not None
                running = payload
            else:
                assert payload == running, "two calls of one inbox overlapped"
                covered |= {e["id"] for e in json.loads(payload)["events"]}
                running = None
        assert unended + (running is not None) == killed
        assert set(events) <= covered

    def inbox(self) -> dict:
        return self.store.inbox(self.command) or {}

    def free(self) -> bool:
        lock = self.store.try_lock_inbox(self.command)
        if lock is None:
            return False
        lock.release()
        return True

    def wait_until_free(self) -> None:
        wait_for_event(lambda: True if self.free() else None, what="the inbox lock")


@pytest.fixture
def desk(tmp_path):
    desk = Desk(tmp_path)
    yield desk
    desk.release()
    for process in desk.callers:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=wait_bound())
    if desk.command:
        desk.wait_until_free()


class Alive:
    """A FIFO a command's process holds open for writing: end of file once all
    that opened it have gone."""

    def __init__(self, desk: Desk) -> None:
        os.mkfifo(desk.dir / "alive")
        self.fd = os.open(desk.dir / "alive", os.O_RDONLY | os.O_NONBLOCK)

    def wait_gone(self) -> None:
        def gone():
            try:
                return True if os.read(self.fd, 1) == b"" else None
            except BlockingIOError:
                return None

        wait_for_event(gone, what="the end of the command's child")
        os.close(self.fd)


def when_due(desk: Desk):
    """A clock that stands where the recorded pause ends."""
    due = datetime.fromisoformat(desk.inbox()["failure"]["nextTryAt"])
    return lambda: due


# -- the call -----------------------------------------------------------------

def test_the_command_gets_the_event_data_on_stdin_the_home_and_only_the_recorded_variables(
        desk, monkeypatch):
    desk.script('env > "$D/env"; pwd -P > "$D/cwd"; printf "%s\\n" "$payload" > "$D/stdin"\n'
                'cat >> "$D/stdin"\n'
                '[ /dev/stdout -ef /dev/null ] && [ /dev/stderr -ef /dev/null ] && : > "$D/discarded"')
    monkeypatch.setenv("TZ", "of-the-caller")
    recorded = {**desk.env, "LANG": "C", "XDG_STATE_HOME": str(desk.home / "s"),
                "DOCKER_HOST": "unix:///example.invalid/docker.sock"}
    desk.register(REG_A, env={**recorded, "LANG": "of-the-older"},
                  created="2026-01-02T03:04:05Z")
    desk.register(REG_B, env={**recorded, "NOT_LISTED": "x", "PYTHONPATH": "x"},
                  created="2026-01-02T03:04:06Z")
    call = desk.call("ev-1", registrations=(REG_A, REG_B))
    desk.finish(desk.start(call))

    env = dict(line.split("=", 1) for line in desk.read("env").splitlines())
    by_the_shell = {"PWD", "SHLVL", "_", "OLDPWD"}
    assert {k: v for k, v in env.items() if k not in by_the_shell} == recorded
    assert not any("ev-1" in value for value in env.values())
    assert desk.read("cwd").strip() == os.path.realpath(desk.home)
    assert desk.read("stdin") == call.payload
    assert (desk.dir / "discarded").exists()
    assert desk.inbox()["positions"] == {REG_A: AFTER, REG_B: AFTER}
    assert desk.inbox()["attempt"] is None and desk.inbox()["failure"] is None
    desk.check_marks("ev-1")


def test_no_argument_list_holds_the_command_or_the_event_data(desk):
    desk.script(': planted-secret; tr "\\0" "\\n" < /proc/$$/cmdline > "$D/shell"\n'
                'tr "\\0" "\\n" < /proc/$PPID/cmdline > "$D/caller"')
    desk.register()
    desk.finish(desk.start(desk.call("ev-1")))

    shell = desk.read("shell").splitlines()
    assert shell == ["/bin/sh", str(desk.store.script_path(desk.command))]
    assert desk.read("caller").splitlines()[1:] == [
        "-B", "-X", "pycache_prefix=/dev/null", "-P", "-m",
        "ralphd.cli.callbacks_caller"]
    for text in ("planted-secret", "ev-1"):
        assert text not in desk.read("shell") + desk.read("caller")
    desk.check_marks("ev-1")


def test_the_time_limit_is_120_seconds_and_the_kill_follows_10_seconds_later():
    for function in (caller_module.run_command, make_call, start_caller):
        defaults = function.__kwdefaults__
        assert (defaults["limit"], defaults["grace"]) == (120, 10), function.__name__


@pytest.mark.parametrize("end, body, last", [
    ("success", "exit 0", None),
    ("an exit code", "exit 3", "exit 3"),
    ("a signal", "kill -9 $$", "signal 9"),
])
def test_only_exit_code_zero_is_a_success(desk, end, body, last):
    desk.script(body)
    desk.register()
    # more than a pipe holds, and the command reads one line only
    call = desk.call(*(f"ev-{n}" for n in range(8000)))
    assert make_call(desk.store, call) == (last or "ok")
    inbox = desk.inbox()
    assert inbox["attempt"] is None
    if last is None:
        assert inbox["positions"] == {REG_A: AFTER} and inbox["failure"] is None
    else:
        assert inbox["positions"] == {}
        assert (inbox["failure"]["tries"], inbox["failure"]["last"]) == (1, last)


def test_a_shell_that_cannot_be_started_is_a_failure_and_the_log_holds_no_command(desk):
    desk.script(": planted-secret")
    desk.register(env={**desk.env, "HOME": str(desk.home / "gone")})
    assert make_call(desk.store, desk.call("ev-1")) == "not started"
    assert desk.inbox()["failure"]["last"] == "not started"
    log = (desk.store.root / "log").read_text()
    assert REG_A in log and "not started" in log
    assert "planted-secret" not in log and "ev-1" not in log
    assert desk.marks() == []


def test_a_second_failure_keeps_since_and_doubles_the_pause(desk):
    desk.script("exit 1")
    desk.register()
    start = datetime(2026, 1, 2, 3, 0, 0, tzinfo=UTC)
    make_call(desk.store, desk.call("ev-1"), clock=lambda: start)
    assert desk.inbox()["failure"] == {
        "since": "2026-01-02T03:00:00Z", "tries": 1, "last": "exit 1",
        "nextTryAt": "2026-01-02T03:00:30Z"}
    early = start + timedelta(seconds=29)
    assert make_call(desk.store, desk.call("ev-1"), clock=lambda: early) is None
    due = start + timedelta(seconds=30)
    assert make_call(desk.store, desk.call("ev-1"), clock=lambda: due) == "exit 1"
    assert desk.inbox()["failure"] == {
        "since": "2026-01-02T03:00:00Z", "tries": 2, "last": "exit 1",
        "nextTryAt": "2026-01-02T03:01:30Z"}


@pytest.mark.parametrize("change", ["removed", "another registered", "position moved"])
def test_a_call_that_is_out_of_date_is_not_made(desk, change):
    desk.script(":")
    desk.register()
    call = desk.call("ev-1")
    if change == "removed":
        desk.unregister(REG_A)
    elif change == "another registered":
        desk.register(REG_B)
    else:
        with desk.store.try_lock_inbox(desk.command) as lock:
            lock.write({"positions": {REG_A: AFTER}, "attempt": None, "failure": None})
    assert make_call(desk.store, call) is None
    assert desk.marks() == []


# -- the time limit and the process group ---------------------------------------

def test_the_time_limit_ends_the_call_and_a_child_that_ignores_sigterm(desk):
    alive = Alive(desk)
    desk.script(f"""if [ ! -e "$D/works" ]; then
  (trap '' TERM; exec 9>"$D/alive"; : > "$D/child-up"; {UNTIL_RELEASED}) &
  wait
fi""")
    desk.register()
    desk.finish(desk.start(desk.call("ev-1"), limit=scaled(2.0), grace=scaled(1.0)))
    assert (desk.dir / "child-up").exists()
    alive.wait_gone()
    assert not (desk.dir / "release").exists()
    assert desk.inbox()["failure"]["last"] == "timeout"
    assert desk.inbox()["positions"] == {}

    (desk.dir / "works").touch()
    assert make_call(desk.store, desk.call("ev-1")) is None  # the pause
    assert make_call(desk.store, desk.call("ev-1"), clock=when_due(desk)) == "ok"
    assert desk.inbox()["failure"] is None
    desk.check_marks("ev-1", killed=1)


def test_a_child_has_the_whole_grace_although_its_shell_ended_on_sigterm(desk):
    # the child starts its clean-up once the shell is gone, and takes a while
    desk.script("""(clean_up() {
   while kill -0 $$ 2>/dev/null; do sleep 0.02; done
   i=0; while [ $i -lt 20 ]; do sleep 0.02; i=$((i+1)); done
   : > "$D/cleaned-up"; exit 0; }
 trap clean_up TERM; : > "$D/child-up"
 while :; do sleep 0.02; done) &
wait""")
    desk.register()
    desk.finish(desk.start(desk.call("ev-1"), limit=scaled(2.0), grace=scaled(10.0)))
    assert (desk.dir / "child-up").exists()
    assert (desk.dir / "cleaned-up").exists()
    assert desk.inbox()["failure"]["last"] == "timeout"


@pytest.mark.parametrize("on_term", [
    "echo term > \"$D/term\"",           # goes on: only SIGKILL ends it
    "echo term > \"$D/term\"; exit 0",   # a success too late is none
])
def test_the_shell_gets_sigterm_at_the_limit_and_sigkill_after_the_grace(
        desk, monkeypatch, on_term):
    """The limit begins once the shell has its trap, and the grace once the trap
    has run, so that a slow machine does not kill the shell before either."""
    wait_for_group = caller_module._wait_for_group

    def grace_after_the_trap(shell, seconds):
        wait_for_event(lambda: (desk.dir / "term").exists()
                       and desk.read("term") == "term\n" or None, what="the trap to run")
        wait_for_group(shell, seconds)

    monkeypatch.setattr(caller_module, "_wait_for_group", grace_after_the_trap)
    monkeypatch.setattr(Call, "release", lambda _call: wait_for_event(  # the shell runs
        lambda: (desk.dir / "trapped").exists() or None, what="the shell's trap"))
    desk.script(f"trap '{on_term}' TERM\n: > \"$D/trapped\"\n{UNTIL_RELEASED}")
    desk.register()
    assert make_call(desk.store, desk.call("ev-1"),
                     limit=scaled(2.0), grace=scaled(1.0)) == "timeout"
    assert desk.read("term") == "term\n"
    assert not (desk.dir / "release").exists()
    assert desk.inbox()["failure"]["last"] == "timeout"
    assert desk.free()


def test_a_child_that_outlives_its_shell_is_killed_when_the_shell_ends(desk):
    alive = Alive(desk)
    desk.script(f"""(exec 9>"$D/alive"; : > "$D/child-up"; {UNTIL_RELEASED}) &
while [ ! -e "$D/child-up" ]; do sleep 0.02; done""")
    desk.register()
    desk.finish(desk.start(desk.call("ev-1")))
    alive.wait_gone()
    assert not (desk.dir / "release").exists()
    assert desk.inbox()["failure"] is None
    desk.check_marks("ev-1")


def test_the_caller_unlocks_although_a_detached_child_keeps_the_file_open(desk):
    detached = (f"import os, pathlib, time; os.setsid(); d = pathlib.Path({str(desk.dir)!r})\n"
                "(d / 'child-up').touch()\n"
                "for _ in range(3000):\n"
                "    if (d / 'release').exists(): break\n"
                "    time.sleep(0.02)\n"
                "(d / 'child-done').touch()\n")
    desk.script(f"""{shlex.quote(sys.executable)} -c {shlex.quote(detached)} &
while [ ! -e "$D/child-up" ]; do sleep 0.02; done""")
    desk.register()
    desk.finish(desk.start(desk.call("ev-1")))
    assert not (desk.dir / "child-done").exists()
    assert desk.free()
    desk.release()
    wait_for_event(lambda: (desk.dir / "child-done").exists() or None,
                   what="the detached child's end")


# -- a caller that dies ----------------------------------------------------------

def _waits_in_the_shell(desk: Desk) -> str:
    return desk.script(UNTIL_RELEASED)


def _replaces_the_shell(desk: Desk) -> str:
    """The script `exec`s a program that keeps the inherited file open and
    writes the end mark itself."""
    program = ("import pathlib, sys, time\n"
               "d = pathlib.Path(sys.argv[1])\n"
               "for _ in range(3000):\n"
               "    if (d / 'release').exists(): break\n"
               "    time.sleep(0.02)\n"
               "with open(d / 'marks', 'a') as marks:\n"
               "    marks.write('end ' + sys.argv[2] + '\\n')\n")
    return desk.script(f'exec {shlex.quote(sys.executable)} -c {shlex.quote(program)} '
                       '"$D" "$payload"')


@pytest.mark.parametrize("command", [_waits_in_the_shell, _replaces_the_shell])
def test_a_killed_caller_leaves_the_lock_with_the_command_and_the_attempt_interrupted(
        desk, command):
    command(desk)
    desk.register()
    call = desk.call("ev-1")
    process = desk.start(call)
    desk.started()
    process.kill()
    process.wait(timeout=wait_bound())

    assert not desk.free()
    assert make_call(desk.store, call) is None
    assert desk.inbox()["attempt"]["callId"] == call.id
    assert desk.inbox()["failure"] is None

    desk.release()
    desk.wait_until_free()
    assert make_call(desk.store, call) is None  # recorded, and the pause applies
    inbox = desk.inbox()
    assert inbox["attempt"] is None and inbox["positions"] == {}
    assert (inbox["failure"]["tries"], inbox["failure"]["last"]) == (1, "interrupted")
    desk.check_marks("ev-1")

    assert make_call(desk.store, call, clock=when_due(desk)) == "ok"
    assert desk.inbox()["failure"] is None
    assert desk.inbox()["positions"] == {REG_A: AFTER}
    desk.check_marks("ev-1")


def test_a_crash_after_the_command_and_before_the_save_repeats_the_call(desk):
    desk.script(":")
    desk.register()
    call = desk.call("ev-1")
    crashing = ("import json, os, sys\n"
                "from ralphd.cli.callbacks_caller import Call, make_call\n"
                "from ralphd.cli.callbacks_store import Store\n"
                "make_call(Store(), Call.from_json(json.load(sys.stdin)),\n"
                "          after_command=lambda: os._exit(70))\n")
    done = subprocess.run(
        [sys.executable, "-c", crashing], input=json.dumps(asdict(call)), text=True,
        env=with_ralphd_importable({**os.environ,
                                    "RALPHD_CALLBACKS_DIR": str(desk.store.root)}),
        timeout=wait_bound())
    assert done.returncode == 70
    assert [m for m, _ in desk.marks()] == ["start", "end"]
    assert desk.inbox()["attempt"]["callId"] == call.id
    assert desk.inbox()["positions"] == {}

    assert make_call(desk.store, call) is None
    assert desk.inbox()["failure"]["last"] == "interrupted"
    assert make_call(desk.store, call, clock=when_due(desk)) == "ok"
    assert [p for m, p in desk.marks() if m == "start"] == [call.payload.strip()] * 2
    desk.check_marks("ev-1")


# -- registrations that change during a call -------------------------------------

def test_a_registration_removed_and_made_again_during_a_call_keeps_its_own_position(desk):
    desk.script(UNTIL_RELEASED)
    desk.register(REG_A)
    process = desk.start(desk.call("ev-1"))
    desk.started()

    desk.unregister(REG_A)
    desk.register(REG_B)
    again = desk.call("ev-2", registrations=(REG_B,))
    assert make_call(desk.store, again) is None  # the first call still runs
    desk.release()
    desk.finish(process)

    assert desk.inbox()["positions"] == {}
    assert desk.inbox()["attempt"] is None and desk.inbox()["failure"] is None
    assert make_call(desk.store, again) == "ok"
    assert desk.inbox()["positions"] == {REG_B: AFTER}
    desk.check_marks("ev-1", "ev-2")
