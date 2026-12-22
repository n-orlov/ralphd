"""A launcher process and its engines, which a test can stop, gate and compete with (PRD E.2).

A test composes the real launcher with a `Barrier` and a `BarrierFilesystem` in a child process of its
own. The process is stopped once, inside its work, at the barrier it was given: it writes
``<dir>/reached`` and waits there until the test kills it, or lets it go on with `open_fifo` of
``<dir>/release``. The filesystem reaches these barriers:

* the name of a state (``starting``, ``live``, ``exited``, ...): its record is durable;
* ``unconfirmed``: a never-started decision's first write is durable;
* ``decided``: its confirmed write is durable;
* ``exit_record``: an identity record with its exit record has been read and nothing done about it.

``python -m ralphd.testing.distfake.children engine <dir> <launch argument>`` is the fake engine behind
a gate, for an engine command. It adds its pid and start time to ``<dir>/engines`` and, while
``<dir>/gate`` is a FIFO, waits for the test to open it. Sent ``die`` it ends with no record of its
own.

``... hold <run dir>`` competes for a run's lock: it takes it without waiting and prints ``held``, or
prints ``busy``; either way it then echoes each line it is given until its input ends, so a test can
see that nothing signalled it. ``... wait <run dir>`` competes by waiting: it prints ``waiting``, then
``held`` once it has the lock, and echoes the same way.

``... detach <dir> <when> <launch argument>`` is an engine that detaches: it forks twice, with a new
session between, and ends, leaving the run's lock with a process that is nobody's child and that no
identity record names. ``when`` is ``unidentified``, to do so holding the lock with no record
written, or ``identified``, to start as the fake engine does and detach once ``<dir>/gate`` is opened.
The process left behind adds its pid and start time to ``<dir>/detached-engines`` and ends when the
test opens the FIFO ``<dir>/detached``.
"""

from __future__ import annotations

import fcntl
import json
import os
import sys
from collections.abc import Collection

from ralphd.dist.lock import RunLock, lock_path, try_lock
from ralphd.dist.protocol import engine_records
from ralphd.dist.protocol.clock import SystemClock
from ralphd.dist.protocol.durable import Filesystem
from ralphd.testing.distfake import engine

REACHED_FILE = "reached"
RELEASE_FIFO = "release"
GATE_FIFO = "gate"
ENGINES_FILE = "engines"
DETACHED_FIFO = "detached"
DETACHED_FILE = "detached-engines"


class Barrier:
    """Stops the process the first time `name` is reached."""

    def __init__(self, directory: str, name: str) -> None:
        self.directory = directory
        self.name: str | None = name

    def reach(self, name: str) -> None:
        if name != self.name:
            return
        self.name = None
        with open(os.path.join(self.directory, REACHED_FILE), "w", encoding="ascii") as reached:
            reached.write(name)
        with open(os.path.join(self.directory, RELEASE_FIFO), "rb") as release:
            release.read()


class BarrierFilesystem(Filesystem):
    """The real filesystem, telling `barrier` which durable step of a launcher has just ended.

    `states` is the launcher's directory of state records and `never_started` the states of a
    never-started decision.
    """

    def __init__(self, states: str, never_started: Collection[str], barrier: Barrier) -> None:
        self.states = states
        self.never_started = never_started
        self.barrier = barrier
        self._renamed: str | None = None  # the state record not yet synced

    def rename(self, source: str, target: str) -> None:
        super().rename(source, target)
        if os.path.dirname(target) == self.states:
            self._renamed = target

    def fsync_dir(self, directory: str) -> None:
        super().fsync_dir(directory)
        if directory != self.states or self._renamed is None:
            return
        record, self._renamed = json.loads(super().read(self._renamed)), None
        if not record["confirmed"]:
            self.barrier.reach("unconfirmed")
        else:
            self.barrier.reach("decided" if record["state"] in self.never_started else record["state"])

    def read(self, path: str) -> bytes:
        data = super().read(path)
        if os.path.basename(path) == engine_records.IDENTITY_FILE and json.loads(data)["exit"]:
            self.barrier.reach("exit_record")
        return data


def _note_process(directory: str, name: str) -> None:
    pid = os.getpid()
    with open(os.path.join(directory, name), "a", encoding="ascii") as handle:
        handle.write(f"{pid} {engine_records.proc_start_time(pid)}\n")


def gated_engine(directory: str, argument: str) -> int:
    _note_process(directory, ENGINES_FILE)
    gate = os.path.join(directory, GATE_FIFO)
    if os.path.exists(gate):
        with open(gate, "rb") as handle:
            if handle.read() == b"die":
                return 1
    return engine.main([argument])


def detaching_engine(directory: str, when: str, argument: str) -> int:
    """The ``detach`` engine: the process its spawner sees ends, and another keeps the run's lock."""
    launch = engine_records.read_launch_argument(argument)
    run_dir = launch.pop("run_dir")
    if when == "identified":
        if not engine.FakeEngine(run_dir, clock=SystemClock(), **launch).start():
            return engine.EXIT_REFUSED
        with open(os.path.join(directory, GATE_FIFO), "rb") as gate:
            gate.read()
    elif try_lock(run_dir) is None:  # held by its descriptor, which the forks take with them
        return engine.EXIT_REFUSED
    middle = os.fork()
    if middle:
        os.waitpid(middle, 0)
        return 0
    os.setsid()
    if os.fork():
        os._exit(0)
    _note_process(directory, DETACHED_FILE)
    with open(os.path.join(directory, DETACHED_FIFO), "rb") as release:
        release.read()
    os._exit(0)


def engines_of(directory: str | os.PathLike[str], name: str = ENGINES_FILE) -> list[tuple[int, int]]:
    """The pid and start time of each engine process the gate directory has seen; with
    `DETACHED_FILE`, of each process a ``detach`` engine left behind."""
    try:
        with open(os.path.join(directory, name), encoding="ascii") as handle:
            lines = handle.read().splitlines()
    except FileNotFoundError:
        return []
    return [(int(pid), int(start)) for pid, start in (line.split() for line in lines)]


def open_fifo(path: str | os.PathLike[str], data: bytes = b"") -> bool | None:
    """Let the reader of the FIFO go on, handing it `data`. ``None`` while nobody is reading it."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    return True


def _echo() -> int:
    for line in sys.stdin:
        print(line, end="", flush=True)
    return 0


def hold(run_dir: str) -> int:
    lock: RunLock | None = try_lock(run_dir)
    print("busy" if lock is None else "held", flush=True)
    return _echo()


def wait(run_dir: str) -> int:
    os.makedirs(run_dir, exist_ok=True)
    lock = os.open(lock_path(run_dir), os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    print("waiting", flush=True)
    fcntl.flock(lock, fcntl.LOCK_EX)
    print("held", flush=True)
    return _echo()


def main(argv: list[str]) -> int:
    commands = {"engine": (gated_engine, 2), "hold": (hold, 1), "wait": (wait, 1), "detach": (detaching_engine, 3)}
    name, arguments = (argv[0], argv[1:]) if argv else ("", [])
    if name not in commands or len(arguments) != commands[name][1]:
        print("usage: python -m ralphd.testing.distfake.children engine|hold|wait|detach ...", file=sys.stderr)
        return 2
    return commands[name][0](*arguments)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
