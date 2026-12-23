"""PRD E.1 and E.2: the background process of the run callbacks, with real
processes and small timings.

`ralphd.cli.callbacks_process` over a temporary callbacks directory and run
records written by the test. The command is a shell script that notes what it
reads, docker is a script too, and every process is stopped by its own pid.
"""

from __future__ import annotations

import contextlib
import json
import os
import py_compile
import shlex
import shutil
import signal
import subprocess
import sys
from importlib.util import cache_from_source
from pathlib import Path

import pytest

import ralphd
from ralphd.cli import callbacks_process as process_module
from ralphd.cli.callbacks_caller import ENV_NAMES, caller_environment
from ralphd.cli.callbacks_launches import DockerWatch
from ralphd.cli.callbacks_schedule import Scheduler
from ralphd.cli.callbacks_store import ENV_DIR, Run, Store
from tests.conftest import call_ralphctl_in_process, with_ralphd_importable
from tests.event_wait import wait_bound, wait_for_event

# A process as ralphctl starts it, but with the timings of the test, which its
# command line carries, so that it keeps them when it replaces itself. `hold`
# names a directory in which it stops when it is about to exit, `python` the
# interpreter for whatever it starts.
CHILD = """
import json, os, sys, time
from ralphd.cli import callbacks_process as process
options = json.loads(sys.argv[1])
hold = options.pop("hold", None)
sys.executable = options.pop("python", sys.executable)
def about_to_exit():
    open(hold + "/at-exit", "w").close()
    while not os.path.exists(hold + "/go-on"):
        time.sleep(0.02)
sys.exit(process.main(before_exit=about_to_exit if hold else None, **options))
"""
SMALL = {"poll": 0.05, "burst": 0.0}
SECRET = "planted-secret-4711"
CONTAINER = "a" * 12


class Desk:
    def __init__(self, tmp_path: Path) -> None:
        self.dir = tmp_path / "marks"
        self.dir.mkdir()
        self.state = tmp_path / "state"
        self.registry = tmp_path / "registry"
        self.registry.mkdir()
        self.store = Store(tmp_path / "callbacks")
        self.processes: list[subprocess.Popen] = []
        self.commands: list[str] = []
        self.started: list[subprocess.Popen] = []  # by `ensure_process`
        self.lines = 0
        self.docker("echo true")

    # -- what the process serves ------------------------------------------

    def docker(self, body: str) -> None:
        script = self.dir / "docker"
        script.write_text(f"#!/bin/sh\nD={shlex.quote(str(self.dir))}\n{body}\n")
        script.chmod(0o755)

    def command(self, body: str = "") -> str:
        """A command that notes its start, what it reads and its end."""
        command = f"""D={shlex.quote(str(self.dir))}; : {SECRET}
read -r payload
printf 'start %s\\n' "$payload" >> "$D/marks"
{body}
printf 'end %s\\n' "$payload" >> "$D/marks"
"""
        self.commands.append(command)
        return command

    def register(self, command: str, *, run_id: str = "my-run") -> str:
        key = f"cb-{len(self.commands):08x}"
        run = Run.at(self.state, run_id)
        self.record(run_id).parent.mkdir(parents=True, exist_ok=True)
        with self.store.registry() as reg:
            reg.write_run(run, {"launches": [
                {"id": f"launch-{run_id}", "offset": 0, "container": CONTAINER,
                 "startedAt": "2026-01-02T03:04:05Z"}]})
            reg.write_registration({
                "id": key, "command": command, "stateDir": run.state_dir,
                "run": run.run_id, "createdAt": "2026-01-02T03:04:05Z",
                "start": {"offset": 0, "line": None, "first": None, "endings": 0},
                "park": None,
                "env": {"PATH": os.environ["PATH"], "HOME": str(self.dir),
                        "RALPHD_DOCKER": str(self.dir / "docker")}})
        return key

    def record(self, run_id: str = "my-run") -> Path:
        return self.state / "runs" / run_id / "events.jsonl"

    def append(self, type_: str, **fields) -> None:
        self.record().parent.mkdir(parents=True, exist_ok=True)
        self.lines += 1
        line = {"id": self.lines, "ts": "2026-01-02T03:04:05Z", "type": type_, **fields}
        with self.record().open("a") as handle:
            handle.write(json.dumps(line) + "\n")

    def failed(self, task: str) -> None:
        self.append("task", taskId=task, newStatus="failed")

    def ended(self) -> None:
        self.append("state", state="succeeded")

    # -- the processes ----------------------------------------------------

    def environment(self) -> dict[str, str]:
        return with_ralphd_importable(
            {**caller_environment(os.environ), ENV_DIR: str(self.store.root)})

    def start(self, *, env: dict | None = None, **options) -> subprocess.Popen:
        process = subprocess.Popen(
            [sys.executable, "-P", "-c", CHILD, json.dumps({**SMALL, **options})],
            env=env or self.environment(), cwd="/", start_new_session=True,
            stdin=subprocess.DEVNULL)
        self.processes.append(process)
        return process

    def cli(self, *argv: str) -> subprocess.CompletedProcess:
        env = with_ralphd_importable({
            **os.environ, ENV_DIR: str(self.store.root),
            "RALPHD_REGISTRY": str(self.registry),
            "RALPHD_DOCKER": str(self.dir / "docker")})
        return call_ralphctl_in_process(list(argv), env=env, capsys=self.capsys)

    # -- what happened ----------------------------------------------------

    def log(self) -> str:
        text = ""
        for name in ("log.1", "log"):
            with contextlib.suppress(FileNotFoundError):
                text += (self.store.root / name).read_text()
        return text

    def starts(self) -> int:
        return self.log().count("the process started")

    def wait_started(self, count: int = 1) -> None:
        wait_for_event(lambda: True if self.starts() >= count else None,
                       what=f"start {count} of the process")

    def marks(self) -> list[tuple[str, dict]]:
        try:
            lines = (self.dir / "marks").read_text().splitlines()
        except FileNotFoundError:
            return []
        return [(mark, json.loads(payload))
                for mark, _, payload in (line.partition(" ") for line in lines)]

    def wait_marks(self, mark: str, count: int = 1) -> list[dict]:
        def seen():
            found = [payload for name, payload in self.marks() if name == mark]
            return found if len(found) >= count else None

        return wait_for_event(seen, what=f"{mark} mark {count}")

    def saved(self, registration: str, command: str) -> dict | None:
        return (self.store.inbox(command) or {}).get("positions", {}).get(registration)

    def wait_free(self) -> None:
        def free():
            for command in self.commands:
                lock = self.store.try_lock_inbox(command)
                if lock is None:
                    return None
                lock.release()
            return True

        wait_for_event(free, what="the inbox locks")

    def stop(self) -> None:
        for process in [*self.processes, *self.started]:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=wait_bound())
        # whatever a command or the docker script still waits for
        (self.dir / "release").touch()
        self.wait_free()


def wait_exit(process: subprocess.Popen) -> int:
    return process.wait(timeout=wait_bound())


@pytest.fixture
def desk(tmp_path, monkeypatch, capsys):
    desk = Desk(tmp_path)
    desk.capsys = capsys
    start = process_module.start_process
    build = process_module.process_environment

    def record(store):
        desk.started.append(start(store))
        return desk.started[-1]

    monkeypatch.setattr(process_module, "start_process", record)
    # the checkout's code, also in the process that a command starts
    monkeypatch.setattr(process_module, "process_environment",
                        lambda store, environ: with_ralphd_importable(build(store, environ)))
    yield desk
    desk.stop()


WAIT_FOR_RELEASE = 'while [ ! -e "$D/release" ]; do sleep 0.02; done'


# -- one per user, started on demand ------------------------------------------

def test_two_starts_at_the_same_moment_leave_one_process(desk):
    desk.register(desk.command())
    first, second = desk.start(), desk.start()

    ended = wait_for_event(
        lambda: next((p for p in (first, second) if p.poll() is not None), None),
        what="one of the two to end")
    other = second if ended is first else first
    desk.wait_started()
    desk.failed("001")
    desk.wait_marks("end")

    assert ended.returncode == 0
    assert other.poll() is None and desk.store.process_running()
    assert desk.starts() == 1


def test_a_killed_process_is_replaced_by_the_next_command(desk):
    desk.register(desk.command())

    assert desk.cli("runs").returncode == 0
    desk.wait_started()
    assert desk.cli("runs").returncode == 0
    assert len(desk.started) == 1, "a running process is not started again"

    desk.started[0].kill()
    wait_exit(desk.started[0])
    assert not desk.store.process_running()
    assert desk.cli("runs").returncode == 0
    desk.wait_started(2)
    desk.ended()  # goes at once, with the timings ralphctl starts it with

    assert [e["type"] for e in desk.wait_marks("end")[0]["events"]] == ["run_ended"]
    assert len(desk.started) == 2


def open_descriptors(proc: Path) -> dict[int, str]:
    """What the running process has open. One that it closes while they are read
    is not open: what it was given at its start stays."""
    found = {}
    for path in (proc / "fd").iterdir():
        try:
            found[int(path.name)] = os.readlink(path)
        except FileNotFoundError:
            continue
    return found


def test_the_process_is_detached_with_only_the_variables_of_a_call(
        desk, tmp_path, monkeypatch):
    desk.register(desk.command())
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(desk.store, "root", Path("callbacks"))  # relative, as given
    monkeypatch.setenv("NOT_LISTED", "x")
    monkeypatch.setenv("TZ", "UTC")
    env = with_ralphd_importable({**os.environ, ENV_DIR: "callbacks",
                                  "RALPHD_REGISTRY": str(desk.registry),
                                  "RALPHD_DOCKER": str(desk.dir / "docker")})
    reading, writing = os.pipe()
    os.set_inheritable(writing, True)
    try:
        result = call_ralphctl_in_process(["runs"], env=env, capsys=desk.capsys)
        assert result.returncode == 0
        desk.store.root = tmp_path / "callbacks"
        desk.wait_started()
        proc = Path("/proc") / str(desk.started[0].pid)
        variables = dict(
            entry.split("=", 1) for entry in
            (proc / "environ").read_bytes().decode().split("\0") if entry)
        descriptors = open_descriptors(proc)
        inherited = os.readlink(f"/proc/self/fd/{writing}")

        assert os.getsid(desk.started[0].pid) == desk.started[0].pid
        assert os.readlink(proc / "cwd") == "/"
        assert [descriptors[n] for n in (0, 1, 2)] == ["/dev/null"] * 3
        assert inherited not in descriptors.values()
        assert set(variables) <= {*ENV_NAMES, ENV_DIR, "PYTHONPATH", "PYTHONUSERBASE"}
        assert variables["TZ"] == "UTC" and variables["HOME"] == os.environ["HOME"]
        assert variables["RALPHD_DOCKER"] == str(desk.dir / "docker")
        assert variables[ENV_DIR] == str(tmp_path / "callbacks")
    finally:
        os.close(reading)
        os.close(writing)


@pytest.mark.parametrize("argv", [("runs",), ("--json", "runs"), ("status", "no-such-run")])
def test_the_look_changes_neither_output_nor_exit_code(desk, monkeypatch, argv):
    looked = []
    ensure = process_module.ensure_process
    monkeypatch.setattr(process_module, "ensure_process",
                        lambda store: looked.append(1) or ensure(store))

    without = desk.cli(*argv)
    assert looked == [] and not desk.store.root.exists(), "one directory check"

    desk.register(desk.command())
    with_it = desk.cli(*argv)
    assert len(desk.started) == 1

    def cannot(store):
        raise OSError(12, "no memory")

    desk.started[0].kill()
    wait_exit(desk.started[0])
    monkeypatch.setattr(process_module, "start_process", cannot)
    down = desk.cli(*argv)

    for result in (with_it, down):
        assert (result.returncode, result.stdout, result.stderr) == (
            without.returncode, without.stdout, without.stderr)
    state = process_module.ensure_process(desk.store)
    assert (state.state, state.error) == (
        "down", "the callback process cannot be started: no memory")


def test_it_ends_when_no_registration_is_live_and_is_not_started_again(desk):
    key = desk.register(command := desk.command())
    desk.ended()
    process = desk.start()

    assert wait_exit(process) == 0
    assert [e["type"] for e in desk.wait_marks("end")[0]["events"]] == ["run_ended"]
    assert desk.saved(key, command)["endings"] == 1
    assert not desk.store.process_running()
    assert "no registration is live" in desk.log()

    assert process_module.ensure_process(desk.store).state == "not needed"
    assert desk.cli("runs").returncode == 0
    assert desk.started == []


def test_a_registration_made_while_it_is_about_to_exit_is_served(desk):
    process = desk.start(hold=str(desk.dir))
    wait_for_event(lambda: True if (desk.dir / "at-exit").exists() else None,
                   what="the process about to exit")

    desk.register(desk.command())
    desk.ended()
    (desk.dir / "go-on").touch()

    wait_for_event(lambda: True if desk.marks() or process.poll() is not None else None,
                   what="the call, or the end of the process")
    assert desk.wait_marks("end"), "the process left the registration unserved"
    assert wait_exit(process) == 0
    assert desk.starts() == 1


def test_it_gives_up_its_lock_while_it_holds_the_registry_lock(tmp_path):
    """Whoever registers next, under that lock, then finds the process lock free."""
    free_inside = []

    class Watching(Store):
        @contextlib.contextmanager
        def registry(self):
            with super().registry() as reg:
                yield reg
                free_inside.append(not self.process_running())

    store = Watching(tmp_path / "callbacks")
    lock = store.try_lock_process()
    watches = process_module._Watches(store, DockerWatch(store))

    assert process_module.serve(store, lock, Scheduler(store), watches, poll=0.01) == 0
    assert free_inside == [True]


# -- upgrades and the log -----------------------------------------------------

def copied_package(desk, tmp_path) -> tuple[Path, dict[str, str]]:
    """A copy of the package's `cli` directory to upgrade, and the environment of
    a process that runs it."""
    package = tmp_path / "package" / "ralphd"
    shutil.copytree(Path(ralphd.__file__).parent, package,
                    ignore=shutil.ignore_patterns("__pycache__"))
    return package / "cli", {**desk.environment(), "PYTHONPATH": str(package.parent)}


def replace(module: Path, text: str) -> None:
    new = module.with_suffix(".new")
    new.write_text(text)
    os.replace(new, module)


def replace_unnoticed(module: Path, old: str, new: str) -> None:
    """Put `new` for `old` in `module`, a new file of the same size and time, for
    which the bytecode cached for the old one looks current."""
    before, code = module.stat(), module.read_text()
    assert old in code and Path(cache_from_source(str(module))).exists()
    changed = module.with_suffix(".new")
    changed.write_text(code.replace(old, new))
    os.utime(changed, ns=(before.st_atime_ns, before.st_mtime_ns))
    os.replace(changed, module)
    after = module.stat()
    assert ((after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)
            and after.st_ino != before.st_ino)


def test_a_replaced_module_file_is_run_and_one_that_cannot_start_ends_it(desk, tmp_path):
    cli, env = copied_package(desk, tmp_path)
    module = cli / "callbacks_process.py"
    code = module.read_text()

    desk.register(desk.command())
    process = desk.start(env=env)
    desk.wait_started()

    replace(module, code + '\nwith open(__file__ + ".loaded", "a") as handle:\n'
                           '    handle.write(f"{os.getpid()}\\n")\n')
    desk.wait_started(2)
    loaded = Path(f"{module}.loaded").read_text().split()
    desk.failed("001")

    assert str(process.pid) in loaded and process.poll() is None
    assert "the process replaces itself" in desk.log()
    assert desk.wait_marks("end")[0]["events"][0]["task"] == "001"

    replace(module, "this is not python (\n")

    assert wait_exit(process) == 1
    assert "the new code cannot be started" in desk.log()
    assert not desk.store.process_running()


def test_new_code_is_run_when_the_old_bytecode_looks_current(desk, tmp_path):
    """The process, its callers and the check before the exec."""
    cli, env = copied_package(desk, tmp_path)
    module = cli / "callbacks_process.py"
    # a caller gets no PYTHONPATH, so its interpreter has to know the copy
    python = tmp_path / "python"
    python.write_text(f"#!/bin/sh\nPYTHONPATH={shlex.quote(env['PYTHONPATH'])} "
                      f'exec {shlex.quote(sys.executable)} "$@"\n')
    python.chmod(0o755)
    desk.register(desk.command("exit 3"))
    process = desk.start(env=env, python=str(python), pauses=[0.05])
    desk.failed("001")
    wait_for_event(lambda: True if ": exit 3" in desk.log() else None,
                   what="a call by the old code")

    replace_unnoticed(cli / "callbacks_caller.py", 'store.log(f"call ', 'store.log(f"CALL ')
    replace_unnoticed(module, '"the process started', '"THE PROCESS STARTED')
    wait_for_event(lambda: True if f"THE PROCESS STARTED, pid {process.pid}" in desk.log()
                   and "CALL " in desk.log() else None,
                   what="the new code of the process and of its caller")

    replace_unnoticed(module, "def main(", "def main)")

    assert wait_exit(process) == 1
    assert "the new code cannot be started" in desk.log()


def test_it_keeps_its_lock_while_it_replaces_itself(desk, tmp_path):
    """No command finds the lock free and starts a second process, also when the
    new code takes long to load. Twice, since the new code can be replaced too."""
    cli, env = copied_package(desk, tmp_path)
    module = cli / "callbacks_process.py"
    code = module.read_text()
    desk.register(desk.command())
    process = desk.start(env=env)
    desk.wait_started()

    for upgrade in (1, 2):
        loading, go_on = desk.dir / f"loading-{upgrade}", desk.dir / f"go-on-{upgrade}"
        # the process itself waits as it loads, the check of the new code does not
        replace(module, code + f"""
if os.getpid() == {process.pid}:
    open({str(loading)!r}, "w").close()
    while not os.path.exists({str(go_on)!r}):
        time.sleep(0.02)
""")
        wait_for_event(lambda path=loading: True if path.exists() else None,
                       what=f"the new code of upgrade {upgrade} being loaded")
        running = desk.store.process_running()
        assert desk.cli("runs").returncode == 0
        go_on.touch()

        assert running and desk.started == []
        desk.wait_started(upgrade + 1)

    desk.failed("001")
    assert desk.wait_marks("end")[0]["events"][0]["task"] == "001"
    assert process.poll() is None and desk.store.process_running()
    pids = [line.rpartition(" ")[2] for line in desk.log().splitlines()
            if "the process started" in line]
    assert pids == [str(process.pid)] * 3


def test_a_start_after_an_upgrade_runs_no_old_bytecode(desk, tmp_path, monkeypatch):
    """The process was down when the file was replaced, so that only its next start
    can bring in the new code."""
    cli, env = copied_package(desk, tmp_path)
    module = cli / "callbacks_process.py"
    py_compile.compile(str(module))
    replace_unnoticed(module, '"the process started', '"THE PROCESS STARTED')
    desk.register(desk.command())
    monkeypatch.setattr(process_module, "process_environment", lambda store, environ: env)

    assert process_module.ensure_process(desk.store).state == "restarted"

    wait_for_event(lambda: True if "PROCESS STARTED" in desk.log().upper() else None,
                   what="the start of the process")
    assert "THE PROCESS STARTED" in desk.log()


def test_a_module_file_replaced_while_it_loads_is_run(desk, tmp_path):
    cli, env = copied_package(desk, tmp_path)
    module = cli / "callbacks_process.py"
    new = module.with_suffix(".new")
    new.write_text(module.read_text().replace("the process started", "the process started anew"))
    # an import of the old code, during which the upgrade arrives
    with (cli / "callbacks_schedule.py").open("a") as handle:
        handle.write("\nimport contextlib, os\nwith contextlib.suppress(FileNotFoundError):\n"
                     f"    os.replace({str(new)!r}, {str(module)!r})\n")
    desk.register(desk.command())

    desk.start(env=env)

    wait_for_event(lambda: True if "the process started anew" in desk.log() else None,
                   what="the start of the new code")


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGKILL])
def test_a_killed_process_leaves_its_call_to_finish(desk, signum):
    key = desk.register(command := desk.command(WAIT_FOR_RELEASE))
    desk.ended()
    # also when whoever started it had the signal ignored
    previous = signal.signal(signal.SIGTERM, signal.SIG_IGN)
    try:
        process = desk.start()
    finally:
        signal.signal(signal.SIGTERM, previous)
    desk.wait_marks("start")

    process.send_signal(signum)

    assert wait_exit(process) == -signum
    assert [mark for mark, _ in desk.marks()] == ["start"]
    (desk.dir / "release").touch()
    desk.wait_marks("end")
    desk.wait_free()
    assert desk.saved(key, command)["endings"] == 1
    assert wait_exit(desk.start()) == 0
    assert [mark for mark, _ in desk.marks()] == ["start", "end"]


def test_a_death_found_stays_found_after_a_restart_with_docker_gone(desk):
    desk.docker("echo false")
    desk.register(desk.command('[ -e "$D/succeed" ] || exit 1'))
    timings = {"gap": 0.05, "pauses": [0.05]}
    process = desk.start(**timings)
    first = desk.wait_marks("start")[0]
    process.kill()
    wait_exit(process)
    desk.wait_free()
    run = Run.at(desk.state, "my-run")
    found = desk.store.run_file(run)["launches"][-1]["ending"]

    (desk.dir / "docker").unlink()
    (desk.dir / "succeed").touch()
    second = desk.start(**timings)

    assert wait_exit(second) == 0
    delivered = desk.wait_marks("end")[-1]
    assert [(e["type"], e["reason"]) for e in delivered["events"]] == [
        ("run_ended", "container_died")]
    assert delivered["events"] == first["events"]
    assert desk.store.run_file(run)["launches"][-1]["ending"] == found


def test_a_slow_docker_delays_no_call(desk):
    desk.docker(f'touch "$D/asked"\n{WAIT_FOR_RELEASE}\necho true')
    desk.register(desk.command())
    process = desk.start(docker_limit=600.0)
    wait_for_event(lambda: True if (desk.dir / "asked").exists() else None,
                   what="docker being asked")

    desk.failed("001")

    assert desk.wait_marks("end")[0]["events"][0]["task"] == "001"
    assert not (desk.dir / "release").exists() and process.poll() is None


def test_the_log_names_no_command_and_no_text_of_an_event(desk):
    desk.register(desk.command('[ -e "$D/succeed" ] || { : > "$D/succeed"; exit 3; }'))
    desk.failed("planted-task")
    desk.record().open("a").write("planted-text that is no JSON\n")
    process = desk.start(pauses=[0.05])
    desk.wait_marks("end")
    desk.ended()
    wait_exit(process)

    log = desk.log()
    assert "exit 3" in log and "1 bad lines" in log
    for planted in (SECRET, "planted-task", "planted-text"):
        assert planted not in log
