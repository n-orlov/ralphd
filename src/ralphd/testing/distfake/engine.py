"""The fake engine (PRD Decision 10): the engine a distributed run is driven by in tests.

Not the harness's `l2engine`. It is started with a JSON script as its payload and keeps the engine
records of `ralphd.dist.protocol.engine_records` in P.2's order: it takes the run's lock, creates the
source, writes a zero mark, then its identity record; per event it writes the line, then the mark;
its exit record, with the final mark, is durable before it releases the lock. An engine is never
restarted: a source already there stops it before it writes a mark or an identity.

The script is one JSON object:

* ``events``: how many events it emits in all;
* ``hold_at`` (optional): it holds once that many are emitted, until a ``release`` command;
* ``during_hold`` (optional): how many of the remaining events it emits while holding;
* ``hold_timeout`` (optional): whole seconds on its clock after which the hold releases itself;
* ``outcome`` (optional): what its exit record says, ``succeeded`` by default.

Commands come from its epoch's inbox in the run dir (`engine_records.send_command`), whether it runs in
process or as a child. It takes them until its exit record, waiting ones before its next event and
before its exit, and replies to each. ``release`` ends the hold. A command naming another assignment or
epoch, or of a kind it does not know, is refused and has no effect. Commands waiting together are taken
in no promised order.

A `FakeEngine` moves one unit at a time (`step`), so a schedule drives it in process.
``python -m ralphd.testing.distfake.engine <launch argument>`` runs one as a child process.

For the oracles it keeps ``oracle.jsonl`` in the run dir, apart from the records above, which a fault
may truncate: one line per start, lock take or refusal, event (with its epoch), applied command
(with its id), exit and kill, in the order they happened, each with the clock's reading. A killed process cannot record its own death
unless the signal lets it (SIGTERM does): whoever kills it calls `record_kill`.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
from typing import Any, NamedTuple

from ralphd.dist.lock import RunLock
from ralphd.dist.protocol import codec, engine_records, seam
from ralphd.dist.protocol.clock import Clock, SystemClock, Timer
from ralphd.dist.protocol.durable import (
    REAL,
    Filesystem,
    UnreadableRecord,
    is_temporary,
    read_record,
    write_record,
)

ORACLE_FILE = "oracle.jsonl"

EXIT_FINISHED = 0
EXIT_BAD_LAUNCH = 2
EXIT_REFUSED = 3  # the lock is held, or the source is already there

INBOX_POLL = 0.05  # seconds between looks at the inbox while `run` waits in a hold

_SCRIPT_NUMBERS = ("events", "hold_at", "during_hold", "hold_timeout")


class ScriptError(ValueError):
    """The payload is not a script."""


class Script(NamedTuple):
    events: int
    hold_at: int | None = None
    during_hold: int = 0
    hold_timeout: int | None = None
    outcome: str = "succeeded"


def parse_script(payload: str) -> Script:
    try:
        value = codec.decode(payload)
        if not isinstance(value, dict):
            raise ScriptError("a script is a JSON object")
        unknown = sorted(set(value) - set(Script._fields))
        if unknown:
            raise ScriptError(f"unknown script field: {','.join(unknown)}")
        if "events" not in value:
            raise ScriptError("a script says how many events it emits")
        for name in _SCRIPT_NUMBERS:
            if name in value:
                codec.UINT.check(value[name])
    except codec.CodecError as exc:
        raise ScriptError(str(exc)) from None
    script = Script(**value)
    if script.outcome not in engine_records.OUTCOMES:
        raise ScriptError(f"an outcome is one of {', '.join(engine_records.OUTCOMES)}")
    if script.hold_at is None:
        if script.during_hold or script.hold_timeout is not None:
            raise ScriptError("during_hold and hold_timeout need hold_at")
    elif script.hold_at + script.during_hold > script.events:
        raise ScriptError("the hold point and the events emitted in it are among the events")
    return script


def oracle_path(run_dir: str | os.PathLike[str]) -> str:
    return os.path.join(os.fspath(run_dir), ORACLE_FILE)


def _append_oracle(run_dir: str, record: dict[str, Any]) -> None:
    os.makedirs(run_dir, exist_ok=True)
    fd = os.open(oracle_path(run_dir), os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        line = json.dumps(record, sort_keys=True).encode("utf-8") + b"\n"
        size = os.fstat(fd).st_size
        if size and os.pread(fd, 1, size - 1) != b"\n":  # a torn line stays its own line
            line = b"\n" + line
        os.write(fd, line)
        os.fsync(fd)
    finally:
        os.close(fd)


def read_oracle(run_dir: str | os.PathLike[str]) -> list[dict[str, Any]]:
    """The run dir's oracle records, oldest first; a line a kill tore is not one."""
    try:
        with open(oracle_path(run_dir), "rb") as handle:
            data = handle.read()
    except FileNotFoundError:
        return []
    records = []
    for line in data.split(b"\n")[:-1]:
        try:
            records.append(json.loads(line))
        except ValueError:
            continue
    return records


def record_kill(run_dir: str | os.PathLike[str], *, assignment: str, epoch: int, clock: Clock) -> None:
    """Record that the engine of `assignment` was killed now."""
    record = {"record": "kill", "assignment": assignment, "epoch": epoch, "at": clock.monotonic()}
    _append_oracle(os.fspath(run_dir), record)


class FakeEngine:
    """One engine of one assignment: `start`, then `step` until `done`.

    `pid`, `start_time` and `argv` default to this process's own; a schedule that runs several engines
    in one process gives its own.
    """

    def __init__(
        self,
        run_dir: str | os.PathLike[str],
        *,
        assignment: str,
        epoch: int,
        marker: str,
        payload: str,
        clock: Clock,
        fs: Filesystem = REAL,
        pid: int | None = None,
        start_time: int | None = None,
        argv: list[str] | None = None,
    ) -> None:
        self.script = parse_script(payload)
        self.run_dir = os.fspath(run_dir)
        self.assignment = assignment
        self.epoch = epoch
        self.marker = marker
        self.clock = clock
        self.fs = fs
        self.pid = os.getpid() if pid is None else pid
        self.start_time = engine_records.proc_start_time(self.pid) if start_time is None else start_time
        self.argv = list(sys.orig_argv) if argv is None else list(argv)
        self.count = 0
        self.done = False  # exited or killed
        self.released = False
        self._lock: RunLock | None = None
        self._source: int | None = None
        self._device = self._inode = ""
        self._length = 0
        self._chain = engine_records.EMPTY_CHAIN
        self._holding = False
        self._timer: Timer | None = None
        self._wake: asyncio.Event | None = None
        self._taken: set[str] = set()  # the inbox files already replied to

    @property
    def held(self) -> bool:
        """At its hold point with no event left to emit until it is released."""
        return self._holding and self.count >= (self.script.hold_at or 0) + self.script.during_hold

    def start(self) -> bool:
        """Take the lock and write the first records.

        False, and the engine is done, when another holds the lock or the source is already there.
        """
        self._record("start", pid=self.pid)
        self._lock = self.fs.lock(self.run_dir)
        if self._lock is None:
            self.done = True
            self._record("lock_refused")
            return False
        self._record("lock")
        try:
            if seam.enabled("source_before_identity"):
                self._create_source()
                self._write_identity()
            else:
                self._write_identity()
                self._create_source()
        except FileExistsError:  # an engine is never restarted
            self.done = True
            self._record("source_exists")
            self.fs.unlock(self._lock)
            return False
        self._enter_hold()
        return True

    def step(self) -> bool:
        """Take one waiting command, or emit the next event, or exit after the last.

        False when there is nothing to do now.
        """
        if self._source is None or self.done:
            return False
        if self._take_command():
            return True
        if self.held:
            return False
        if self.count < self.script.events:
            self._emit()
            self._enter_hold()
        else:
            self._exit()
        return True

    def release(self) -> None:
        """End the hold, as a ``release`` command does. Before the hold point: there will be no hold."""
        self.released = True
        self._holding = False
        self._cancel_timer()
        if self._wake is not None:
            self._wake.set()

    def kill(self) -> None:
        """Die now, as SIGKILL would: no exit record, and the lock is free."""
        if self.done:
            return
        self.done = True
        self._cancel_timer()
        record_kill(self.run_dir, assignment=self.assignment, epoch=self.epoch, clock=self.clock)
        if self._source is not None:
            os.close(self._source)
            self._source = None
        if self._lock is not None:
            self._lock.release()
        if self._wake is not None:
            self._wake.set()  # a waiting `run` ends

    async def run(self) -> int:
        """Start and step to the end, waiting out a hold. The process's exit status."""
        self._wake = asyncio.Event()
        if not self.start():
            return EXIT_REFUSED
        while not self.done:
            if self.step():
                await asyncio.sleep(0)  # the hold's timer gets its turn between events
            else:
                poll = self.clock.call_later(INBOX_POLL, self._wake.set)
                await self._wake.wait()
                self._wake.clear()
                poll.cancel()
        return EXIT_FINISHED

    def _record(self, record: str, **fields: Any) -> None:
        _append_oracle(
            self.run_dir,
            {"record": record, "assignment": self.assignment, "epoch": self.epoch,
             "at": self.clock.monotonic(), **fields},
        )

    def _mark(self) -> dict[str, Any]:
        return {
            "device": self._device,
            "inode": self._inode,
            "length": self._length,
            "count": self.count,
            "chain": self._chain,
        }

    def _write_mark(self) -> None:
        write_record(engine_records.mark_path(self.run_dir, self.epoch), self._mark(), self.fs)

    def _write_identity(self, exit_record: dict[str, Any] | None = None) -> None:
        identity = {
            "pid": self.pid,
            "start_time": self.start_time,
            "argv": self.argv,
            "assignment": self.assignment,
            "epoch": self.epoch,
            "marker": self.marker,
            "exit": exit_record,
        }
        write_record(engine_records.identity_path(self.run_dir), identity, self.fs)

    def _create_source(self) -> None:
        events = engine_records.events_dir(self.run_dir)
        self.fs.make_dir(events)
        self.fs.fsync_dir(self.run_dir)
        self.fs.fsync_dir(os.path.dirname(self.run_dir) or ".")  # the lock may have made the run dir
        self._source = self.fs.create(engine_records.source_path(self.run_dir, self.epoch))
        status = os.fstat(self._source)
        self._device, self._inode = str(status.st_dev), str(status.st_ino)
        self.fs.fsync(self._source)
        self.fs.fsync_dir(events)
        self._write_mark()

    def _emit(self) -> None:
        assert self._source is not None
        seq = self.count + 1
        content = {"assignment": self.assignment, "epoch": self.epoch, "n": seq}
        line = codec.canonical_dumps(content) + b"\n"
        self.fs.write(self._source, line)
        self.fs.fsync(self._source)
        self._record("event", seq=seq, content=content)
        self.count = seq
        self._length += len(line)
        self._chain = engine_records.chain_hash(self._chain, line)
        self._write_mark()

    def _take_command(self) -> bool:
        inbox = engine_records.inbox_dir(self.run_dir, self.epoch)
        try:
            names = sorted(set(os.listdir(inbox)) - self._taken)
        except FileNotFoundError:  # nobody has sent one
            return False
        for name in names:
            if is_temporary(name):
                continue
            try:
                command = read_record(os.path.join(inbox, name), engine_records.COMMAND_FIELDS, self.fs)
            except UnreadableRecord:
                command = None
            if command is None:  # not a command: it gets no reply
                continue
            self._taken.add(name)
            self._reply(command["command"], *self._apply(command))
            return True
        return False

    def _apply(self, command: dict[str, Any]) -> tuple[str, Any]:
        """The answer to a command and its result, once it has had its effect."""
        if command["assignment"] != self.assignment:
            return "refused", "other_assignment"
        if command["epoch"] != self.epoch:
            return "refused", "other_epoch"
        if command["kind"] != "release":
            return "refused", "unknown_kind"
        self.release()
        self._record("command", command=command["command"], kind=command["kind"])
        return "ok", None

    def _reply(self, command: str, answer: str, result: Any) -> None:
        engine_records.make_epoch_dir(engine_records.replies_dir(self.run_dir, self.epoch), self.fs)
        reply = {
            "command": command,
            "assignment": self.assignment,
            "epoch": self.epoch,
            "answer": answer,
            "result": codec.canonical_dumps(result).decode("utf-8"),
        }
        write_record(engine_records.reply_path(self.run_dir, self.epoch, command), reply, self.fs)

    def _enter_hold(self) -> None:
        if self._holding or self.released or self.count != self.script.hold_at:
            return
        self._holding = True
        if self.script.hold_timeout is not None:
            self._timer = self.clock.call_later(self.script.hold_timeout, self.release)

    def _cancel_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _exit(self) -> None:
        assert self._source is not None and self._lock is not None
        self._cancel_timer()
        self.fs.close(self._source)
        self._source = None
        self._write_identity(
            {"assignment": self.assignment, "outcome": self.script.outcome, "mark": self._mark()}
        )
        self._record("exit", outcome=self.script.outcome)
        self.done = True
        self.fs.unlock(self._lock)


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: python -m ralphd.testing.distfake.engine <launch argument>", file=sys.stderr)
        return EXIT_BAD_LAUNCH
    try:
        launch = engine_records.read_launch_argument(argv[0])
        engine = FakeEngine(launch.pop("run_dir"), clock=SystemClock(), **launch)
    except (codec.CodecError, ScriptError) as exc:
        print(f"fake engine: {exc}", file=sys.stderr)
        return EXIT_BAD_LAUNCH

    def terminated(signum: int, frame: object) -> None:
        record_kill(engine.run_dir, assignment=engine.assignment, epoch=engine.epoch, clock=engine.clock)
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)  # the launcher sees a death by signal

    signal.signal(signal.SIGTERM, terminated)
    return asyncio.run(engine.run())


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
