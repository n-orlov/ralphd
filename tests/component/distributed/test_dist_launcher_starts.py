"""The launcher's numbered starts (PRD P.5.7, P.5.9): a request is armed, committed and then spawned.

No process of the product asks for one yet: the launcher here is made with `numbered_starts`, and the
permit that the worker writes before it asks is written by the test.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import math
import os
import signal
import sys
import tempfile
import types
from pathlib import Path

import pytest

from ralphd.dist.launcher.launcher import Child, Launcher, spawn_engine, state_path
from ralphd.dist.launcher.server import serve
from ralphd.dist.lock import try_lock, try_lock_file
from ralphd.dist.protocol import authority_dir, codec, engine_records, launcher_wire
from ralphd.dist.protocol.authority_dir import AuthorityDir
from ralphd.dist.protocol.durable import Filesystem
from ralphd.dist.worker.launcher_client import LauncherClient
from ralphd.testing.distfake.clock import FakeClock
from tests.component.distributed.test_dist_launcher import Spawns, provision
from tests.component.distributed.test_dist_wire_version import exchange
from tests.event_wait import wait_bound, wait_for_event, wait_for_event_async

pytestmark = pytest.mark.component

ENGINE = [sys.executable, "-m", "ralphd.testing.distfake.engine"]
PAYLOAD = '{"events":2,"hold_at":1,"hold_timeout":120}'
TIMEOUT = 40  # of a stop: not the default


@pytest.fixture
def root(tmp_path) -> Path:
    provision(tmp_path / "runs")
    return tmp_path / "runs"


def opened(root: Path, **kwargs) -> Launcher:
    kwargs.setdefault("spawn", Spawns(root))
    kwargs.setdefault("numbered_starts", True)
    kwargs.setdefault("clock", FakeClock())
    launcher = Launcher(run_root=root, engine_command=ENGINE, launch_timeout=600, **kwargs)
    launcher.open()
    return launcher


def permit(root: Path, number: int, state: str = "asked", *, run="run-1", assignment="a-1", epoch=1) -> None:
    """What the worker writes before it asks, and before it passes a `commit` on."""
    record = {"run": run, "assignment": assignment, "epoch": epoch, "number": number, "state": state,
              "reason": "abort" if state == "revoked" else None}
    with AuthorityDir(root).locked() as held:
        held.write(authority_dir.PERMIT, record)


def start(number: int = 1, *, run="run-1", assignment="a-1", epoch=1, payload=PAYLOAD) -> dict:
    return {"verb": "start", "run": run, "assignment": assignment, "epoch": epoch, "payload": payload,
            "number": number, "stop_timeout_seconds": TIMEOUT}


def commit(number: int = 1, *, run="run-1", assignment="a-1", epoch=1) -> dict:
    return {"verb": "commit", "run": run, "assignment": assignment, "epoch": epoch, "number": number}


def answer(state: str = "starting", *, number: int = 1, armed: bool = False, reason: str | None = None) -> dict:
    return {"ok": True, "state": state, "reason": reason, "number": number, "armed": armed}


def ask(launcher: Launcher, request: dict) -> dict | None:
    """The answer, or ``None`` where the launcher gives none."""
    return launcher.handle(codec.canonical_dumps(request))


def record_of(root: Path, assignment: str = "a-1") -> dict | None:
    path = Path(state_path(root, assignment))
    return json.loads(path.read_bytes()) if path.exists() else None


# ---- armed, then committed ------------------------------------------------------------------------


def test_a_numbered_start_is_armed_and_its_commit_starts_the_engine_once(root) -> None:
    spawns = Spawns(root)
    launcher = opened(root, spawn=spawns)
    permit(root, 1)

    reply = ask(launcher, start())

    assert reply == answer(armed=True) == launcher_wire.decode_start_reply(reply)
    assert ask(launcher, start()) == reply  # asked again: how far it is
    assert spawns.argvs == []
    assert (record_of(root)["number"], record_of(root)["stop_timeout_seconds"]) == (1, TIMEOUT)
    assert ask(launcher, commit()) == reply  # the permit does not say `committed` yet
    assert spawns.argvs == []

    permit(root, 1, "committed")
    assert ask(launcher, commit()) == answer()
    assert ask(launcher, commit()) == answer()
    assert ask(launcher, start()) == answer()

    (argv,) = spawns.argvs
    launch = engine_records.read_launch_argument(argv[-1])
    assert (launch["assignment"], launch["epoch"], launch["payload"]) == ("a-1", 1, PAYLOAD)


def test_the_stop_timeout_stays_in_the_record_over_a_restart(root) -> None:
    launcher = opened(root)
    permit(root, 1)
    ask(launcher, start())
    launcher.close()

    again = opened(root)
    ask(again, {"verb": "query", "run": "run-1", "assignment": "a-1"})

    assert (record_of(root)["number"], record_of(root)["stop_timeout_seconds"]) == (1, TIMEOUT)
    assert ask(again, commit())["armed"] is False  # what was armed is gone with its launcher


def test_a_payload_that_no_engine_can_be_handed_is_refused(root) -> None:
    spawns = Spawns(root)
    launcher = opened(root, spawn=spawns)
    permit(root, 1)

    assert ask(launcher, start(payload="x")) == answer("refused", reason="invalid_payload")
    assert spawns.argvs == [] and launcher.starts == {}


def test_only_a_launcher_of_numbered_starts_takes_one(root) -> None:
    permit(root, 1)
    plain = opened(root, numbered_starts=False)
    bad = {"ok": False, "reason": "bad_request"}
    assert ask(plain, start()) == ask(plain, commit()) == bad
    plain.close()

    numbered = opened(root)
    unnumbered = {k: v for k, v in start().items() if k not in ("number", "stop_timeout_seconds")}
    assert ask(numbered, unnumbered) == bad
    assert record_of(root) is None


@pytest.mark.parametrize("missing", ["number", "stop_timeout_seconds"])
def test_a_numbered_start_says_both_its_number_and_the_stop_timeout(root, missing: str) -> None:
    launcher = opened(root)
    permit(root, 1)

    assert ask(launcher, {k: v for k, v in start().items() if k != missing}) == {"ok": False, "reason": "bad_request"}
    assert record_of(root) is None


def test_a_cancel_and_a_stop_may_say_the_stop_timeout() -> None:
    for verb in ("cancel", "stop"):
        request = {"verb": verb, "run": "run-1", "assignment": "a-1", "epoch": 1, "command": "c-1",
                   "stop_timeout_seconds": TIMEOUT}
        assert launcher_wire.decode_request(request) == request


# ---- the request that is current ------------------------------------------------------------------


@pytest.mark.parametrize("state", [None, "revoked", "damaged"])
def test_without_a_permit_that_counts_nothing_is_started(root, state: str | None) -> None:
    launcher = opened(root)
    if state is not None:
        permit(root, 1, "asked" if state == "damaged" else state)
    if state == "damaged":
        path = Path(AuthorityDir(root).path_of(authority_dir.PERMIT, {"assignment": "a-1"}))
        path.write_bytes(path.read_bytes()[:-2])

    assert ask(launcher, start()) == ask(launcher, commit()) is None
    assert record_of(root) is None


class Hooked(Filesystem):
    """Calls `hook` once, at the named step on the named file; or fails its reading there."""

    def __init__(self) -> None:
        self.at: tuple[str, str] | None = None
        self.hook = None
        self.failing: str | None = None

    def _reached(self, step: str, path: str) -> None:
        if self.at == (step, path):
            self.at = None
            self.hook()

    def read(self, path: str) -> bytes:
        if path == self.failing:
            raise OSError(errno.EIO, "no reading")
        data = super().read(path)
        self._reached("read", path)
        return data

    def rename(self, source: str, target: str) -> None:
        super().rename(source, target)
        self._reached("rename", target)


def test_a_permit_that_cannot_be_read_decides_nothing_and_is_looked_at_once_per_timeout(root) -> None:
    clock, fs = FakeClock(), Hooked()
    launcher = opened(root, clock=clock, fs=fs)
    permit(root, 1)
    held = try_lock(str(root / "run-1"))
    assert ask(launcher, start()) == answer()
    fs.failing = AuthorityDir(root).path_of(authority_dir.PERMIT, {"assignment": "a-1"})
    held.release()

    assert ask(launcher, start()) == {"ok": False, "reason": "io_error"}
    launcher.poll()
    assert "a-1" in launcher.starts and not launcher.starts["a-1"].armed
    fs.failing = None
    launcher.poll()
    assert not launcher.starts["a-1"].armed  # looked at again after the stop timeout only
    clock.advance(TIMEOUT)
    launcher.poll()
    assert ask(launcher, start()) == answer(armed=True)


# ---- a newer number -------------------------------------------------------------------------------


def test_a_start_with_a_newer_number_takes_over_and_the_older_one_ends_there(root) -> None:
    spawns = Spawns(root)
    launcher = opened(root, spawn=spawns)
    permit(root, 1)
    assert ask(launcher, start(1)) == answer(armed=True)
    permit(root, 2)

    assert ask(launcher, start(2)) == answer(number=2, armed=True)
    taken_over = record_of(root)
    assert taken_over["number"] == 2
    permit(root, 2, "committed")

    assert ask(launcher, start(1)) == ask(launcher, commit(1)) is None
    assert record_of(root) == taken_over and spawns.argvs == []
    assert ask(launcher, commit(2)) == answer(number=2)
    assert len(spawns.argvs) == 1


@pytest.mark.parametrize("step", ["taken", "starting", "kill", "arm", "answer", "arm_later", "spawn", "at_the_spawn"])
def test_a_request_that_is_replaced_ends_at_its_next_step_without_an_answer(root, monkeypatch, step: str) -> None:
    spawns, clock, fs = Spawns(root), FakeClock(), Hooked()
    launcher = opened(root, spawn=spawns, clock=clock, fs=fs)
    signals: list[int] = []
    replace = lambda state="asked": permit(root, 2, state)

    def sending(*args, send=launcher._send):
        sent = send(*args)
        if step in ("arm", "answer"):  # replaced once the lower epoch is signalled
            replace()
        return sent

    monkeypatch.setattr(signal, "pidfd_send_signal", lambda handle, number: signals.append(number))
    monkeypatch.setattr(launcher, "_send", sending)
    permit(root, 1)

    if step == "taken":
        replace()
        assert ask(launcher, start(1)) is None
        assert record_of(root) is None
    elif step == "starting":  # replaced after the request was taken, before `starting`
        def reading(assignment, read=launcher._read):
            replace()
            return read(assignment)

        monkeypatch.setattr(launcher, "_read", reading)
        assert ask(launcher, start(1)) is None
        assert record_of(root) is None
    elif step in ("kill", "arm", "answer"):
        if step == "kill":  # replaced once `starting` is written, before a lower epoch is signalled
            fs.at, fs.hook = ("rename", state_path(root, "a-1")), replace
        monkeypatch.setattr(launcher, "_engine_on_lock", lambda run_dir: {
            "marker": "install-1", "epoch": 0, "pid": os.getpid(),
            "start_time": engine_records.proc_start_time(os.getpid()),
        })
        held = try_lock(str(root / "run-1")) if step == "answer" else None  # it would wait for the lower epoch
        assert ask(launcher, start(1)) is None
        assert launcher.starts == {}
        if held is not None:
            held.release()
    elif step == "arm_later":  # replaced while it waits for the lower epoch
        held = try_lock(str(root / "run-1"))
        assert ask(launcher, start(1)) == answer()
        replace()
        held.release()
        launcher.poll()
        assert launcher.starts == {}
    else:
        assert ask(launcher, start(1)) == answer(armed=True)
        if step == "spawn":
            replace("committed")
        else:  # replaced after the `commit` was taken, before the spawn
            permit(root, 1, "committed")

            def observing(record, observe=launcher._observe):
                replace("committed")
                return observe(record)

            monkeypatch.setattr(launcher, "_observe", observing)
        assert ask(launcher, commit(1)) is None

    assert signals == ([signal.SIGKILL] if step in ("arm", "answer") else []) and spawns.argvs == []
    left = record_of(root)
    assert left is None or (left["state"], left["number"]) == ("starting", 1)  # from when it was current
    assert ask(launcher, start(1)) is None and ask(launcher, commit(1)) is None
    assert record_of(root) == left and launcher.starts == {}


class Watched(Filesystem):
    """Replaces the request after the `nth` file operation that a worker could come between: one that
    the launcher does without the authority lock, which the worker takes to write a permit. `late` are
    the steps that the launcher began after that."""

    def __init__(self, root: Path) -> None:
        self.nth: int | None = None
        self.replace = lambda: permit(root, 2, "committed")
        self.replaced = False
        self.locked = False
        self.late: list[str] = []

    def reached(self) -> None:
        if self.nth is not None and not self.locked and not self.replaced:
            self.nth -= 1
            if self.nth == 0:
                with contextlib.suppress(authority_dir.Refused):  # a consumed permit is nobody's to replace
                    self.replace()
                    self.replaced = True

    def step(self, name: str) -> None:
        if self.replaced:
            self.late.append(name)

    def lock_file(self, path):
        lock = super().lock_file(path)
        self.locked = True
        return lock

    def unlock(self, lock) -> None:
        super().unlock(lock)
        if self.locked:  # the comparison's own end: the step is the very next thing
            self.locked = False
        else:
            self.reached()

    def lock(self, run_dir):
        lock = super().lock(run_dir)
        self.reached()
        return lock

    def read(self, path):
        try:
            return super().read(path)
        finally:
            self.reached()

    def create_temp(self, directory, name):
        if not self.locked:
            self.step("record")  # an operation inside a write that began in time belongs to that step
        made = super().create_temp(directory, name)
        self.reached()
        return made

    def rename(self, source, target) -> None:
        super().rename(source, target)
        self.reached()

    def fsync_dir(self, directory) -> None:
        super().fsync_dir(directory)
        self.reached()


def through_with_replacement(root: Path, monkeypatch, case: str, nth: int) -> bool:
    """Replace the request of `case` after its `nth` operation. Whether it was through before that."""
    provision(root)
    fs, spawns = Watched(root), Spawns(root)
    launcher = opened(root, fs=fs, spawn=lambda argv: fs.step("spawn") or spawns(argv))

    def engine_on_lock(run_dir):  # a lower epoch, which the look at the processes finds
        fs.reached()
        return {"marker": "install-1", "epoch": 0, "pid": os.getpid(),
                "start_time": engine_records.proc_start_time(os.getpid())}

    monkeypatch.setattr(launcher, "_engine_on_lock", engine_on_lock)
    monkeypatch.setattr(signal, "pidfd_send_signal", lambda handle, number: fs.step("signal"))
    permit(root, 1)
    request = commit() if case == "commit" else start(payload="x" if case == "payload" else PAYLOAD)
    if case in ("again", "commit"):
        assert ask(launcher, start()) == answer(armed=True)
        permit(root, 1, "committed")
    held = try_lock(str(root / "run-1")) if case == "waits" else None
    if case == "no_marker":
        Path(engine_records.run_root_marker_path(root)).unlink()

    fs.nth = nth
    reply = ask(launcher, request)
    fs.nth = None

    assert fs.late == [], f"begun after operation {nth}, where the request was replaced"
    assert (reply is None) == fs.replaced, f"after operation {nth}"
    if fs.replaced:
        assert launcher.starts == {}
        assert case == "no_marker" or ask(launcher, start(2))["number"] == 2  # the newer one goes on
    if held is not None:
        held.release()
    launcher.close()
    return not fs.replaced


@pytest.mark.parametrize("case", ["start", "waits", "payload", "no_marker", "again", "commit"])
def test_a_request_replaced_between_any_two_operations_takes_no_later_step(tmp_path, monkeypatch, case: str) -> None:
    """Every place where the worker can replace request 1 while the launcher carries it out, one after
    the other, until the request is through before its turn comes."""
    places = 0
    while not through_with_replacement(tmp_path / str(places), monkeypatch, case, places + 1):
        places += 1
    assert places > 0


def test_a_request_replaced_between_two_signals_sends_no_second_one(root, monkeypatch) -> None:
    launcher = opened(root)
    lower = {pid: engine_records.proc_start_time(pid) for pid in (os.getpid(), os.getppid())}
    monkeypatch.setattr(launcher, "_engine_on_lock", lambda run_dir: {
        "marker": "install-1", "epoch": 1, "pid": os.getpid(), "start_time": lower[os.getpid()],
    })
    process = types.SimpleNamespace(pid=os.getppid(), poll=lambda: None)
    launcher.children["a-0"] = Child(process, lower[os.getppid()], "install-1", "", math.inf, "run-1", 2)
    signals: list[int] = []

    def sending(*args, send=launcher._send):
        sent = send(*args)
        permit(root, 2, epoch=3)
        return sent

    monkeypatch.setattr(signal, "pidfd_send_signal", lambda handle, number: signals.append(number))
    monkeypatch.setattr(launcher, "_send", sending)
    permit(root, 1, epoch=3)

    assert ask(launcher, start(epoch=3)) is None
    assert signals == [signal.SIGKILL] and launcher.starts == {}


@pytest.fixture
def short_dir():
    with tempfile.TemporaryDirectory(prefix="ls-") as made:
        yield Path(made)


async def test_a_replaced_request_gets_no_line_and_its_connection_goes_on(root, short_dir) -> None:
    fs = Hooked()
    launcher = opened(root, fs=fs)
    permit(root, 1)
    # the first is replaced while the launcher carries it out, after its record is written
    fs.at, fs.hook = ("rename", state_path(root, "a-1")), lambda: permit(root, 2)

    async with await serve(launcher, str(short_dir / "s")):
        reader, writer = await asyncio.open_unix_connection(str(short_dir / "s"))
        try:
            for request in (start(1), start(1), commit(1), start(2)):
                writer.write(launcher_wire.line_of(request))
            writer.write_eof()
            lines = (await asyncio.wait_for(reader.read(), wait_bound())).splitlines()
        finally:
            writer.close()

    assert [launcher_wire.message_of(line) for line in lines] == [answer(number=2, armed=True)]


async def test_a_worker_that_gives_an_unanswered_request_up_gets_the_answer_to_its_next(
    root, short_dir, monkeypatch
) -> None:
    launcher = opened(root)
    permit(root, 2)
    handled = []

    def handle(request, handle=launcher.handle):
        handled.append(handle(request))
        return handled[-1]

    monkeypatch.setattr(launcher, "handle", handle)
    client = LauncherClient(socket_path=short_dir / "s", run_root=root, identity="install-1")

    async with await serve(launcher, str(short_dir / "s")):
        try:
            await client.bind()
            older = asyncio.create_task(client.request(start(1)))
            newer = asyncio.create_task(client.request(start(2)))  # waits for its turn
            await wait_for_event_async(lambda: None in handled or None, what="the older request to be handled")
            older.cancel()
            assert await asyncio.wait_for(newer, wait_bound()) == answer(number=2, armed=True)
            with pytest.raises(asyncio.CancelledError):
                await older
        finally:
            await client.close()


# ---- a lower epoch --------------------------------------------------------------------------------


class Engines:
    """The launcher's spawn with real engine processes, which the test reaps."""

    def __init__(self) -> None:
        self.processes = []

    def __call__(self, argv):
        self.processes.append(spawn_engine(argv))
        return self.processes[-1]


@pytest.fixture
def engines():
    spawned = Engines()
    yield spawned
    for process in spawned.processes:
        process.kill()
        process.wait()


def running(launcher: Launcher, root: Path) -> None:
    """Epoch 1 of run-1 under assignment a-1, its engine matched and holding the run's lock."""
    permit(root, 1)
    assert ask(launcher, start())["armed"]
    permit(root, 1, "committed")
    ask(launcher, commit())

    def live():
        launcher.poll()
        return True if record_of(root)["state"] == "live" else None

    wait_for_event(live, what="the first engine to be matched")


def armed(launcher: Launcher, assignment: str = "a-2"):
    def look():
        launcher.poll()
        return True if launcher.starts[assignment].armed else None

    return wait_for_event(look, what="the lower epoch to be gone and the start armed")


SECOND = {"assignment": "a-2", "epoch": 2}


def test_a_lower_epoch_is_killed_before_the_newer_one_is_armed(root, engines) -> None:
    launcher = opened(root, spawn=engines)
    running(launcher, root)
    permit(root, 1, **SECOND)

    ask(launcher, start(**SECOND))
    armed(launcher)

    assert engines.processes[0].wait() == -signal.SIGKILL
    assert len(engines.processes) == 1  # armed is not started


def test_an_engine_of_an_earlier_launcher_is_killed_too(root, engines) -> None:
    first = opened(root, spawn=engines)
    running(first, root)
    first.close()
    launcher = opened(root, spawn=engines)
    permit(root, 1, **SECOND)

    ask(launcher, start(**SECOND))
    armed(launcher)

    assert engines.processes[0].wait() == -signal.SIGKILL


def test_a_lower_epoch_that_stays_is_said_and_tried_once_per_stop_timeout(root, engines, monkeypatch) -> None:
    clock = FakeClock()
    launcher = opened(root, spawn=engines, clock=clock)
    running(launcher, root)
    permit(root, 1, **SECOND)
    signals: list[int] = []
    real = signal.pidfd_send_signal
    # the engine stays, as one in an uninterruptible sleep does
    monkeypatch.setattr(signal, "pidfd_send_signal", lambda handle, number: signals.append(number))
    waiting, alive = answer(), answer(reason="predecessor_alive")

    def looked(seconds: float) -> dict:
        clock.advance(seconds)
        launcher.poll()
        launcher.poll()
        return ask(launcher, start(**SECOND))

    assert ask(launcher, start(**SECOND)) == waiting
    assert signals == [signal.SIGKILL]
    assert looked(TIMEOUT - 1) == waiting and len(signals) == 1
    assert looked(1) == alive and len(signals) == 2
    assert looked(0) == alive and len(signals) == 2  # asking again is no further try
    assert looked(TIMEOUT - 1) == alive and len(signals) == 2
    assert looked(1) == alive and len(signals) == 3

    monkeypatch.setattr(signal, "pidfd_send_signal", real)
    clock.advance(TIMEOUT)
    armed(launcher)

    assert ask(launcher, start(**SECOND)) == answer(armed=True)
    assert engines.processes[0].wait() == -signal.SIGKILL


def test_the_stop_timeout_runs_from_the_signal_and_not_from_before_it(root, monkeypatch) -> None:
    clock = FakeClock()
    launcher = opened(root, clock=clock)
    monkeypatch.setattr(launcher, "_engine_on_lock", lambda run_dir: {
        "marker": "install-1", "epoch": 1, "pid": os.getpid(),
        "start_time": engine_records.proc_start_time(os.getpid()),
    })
    signalled: list[float] = []

    def slow(handle, number):  # the launcher gets to it late, each time
        clock.advance(7)
        signalled.append(clock.monotonic())

    monkeypatch.setattr(signal, "pidfd_send_signal", slow)
    held = try_lock(str(root / "run-1"))
    permit(root, 1, **SECOND)
    waiting, alive = answer(), answer(reason="predecessor_alive")
    assert ask(launcher, start(**SECOND)) == waiting

    for said in (waiting, alive):
        last = signalled[-1]
        clock.advance(TIMEOUT - 1)
        launcher.poll()
        assert ask(launcher, start(**SECOND)) == said and signalled[-1] == last
        clock.advance(1)
        launcher.poll()
        assert ask(launcher, start(**SECOND)) == alive and signalled[-1] == last + TIMEOUT + 7
    assert len(signalled) == 3
    held.release()


# ---- a signal and the request it is sent for --------------------------------------------------------


def lower_holder(launcher: Launcher, monkeypatch) -> list[int]:
    """This process stands for the identified engine of a lower epoch; the signals that reach it."""
    monkeypatch.setattr(launcher, "_engine_on_lock", lambda run_dir: {
        "marker": "install-1", "epoch": 1, "pid": os.getpid(),
        "start_time": engine_records.proc_start_time(os.getpid()),
    })
    signals: list[int] = []
    monkeypatch.setattr(signal, "pidfd_send_signal", lambda handle, number: signals.append(number))
    return signals


def lower_child(launcher: Launcher, monkeypatch) -> list[int]:
    """This process stands for a lower child of the launcher that does not end."""
    launcher.children["a-0"] = Child(
        types.SimpleNamespace(pid=os.getpid(), poll=lambda: None),
        engine_records.proc_start_time(os.getpid()), "install-1", "", math.inf, "run-1", 1,
    )
    signals: list[int] = []
    monkeypatch.setattr(signal, "pidfd_send_signal", lambda handle, number: signals.append(number))
    return signals


def authority_is_free(root: Path) -> bool:
    lock = try_lock_file(os.path.join(AuthorityDir(root).path, authority_dir.LOCK_FILE))
    if lock is not None:
        lock.release()
    return lock is not None


@pytest.mark.parametrize("lower", [lower_holder, lower_child])
@pytest.mark.parametrize("during", ["pidfd_open", "proc_start_time"])
@pytest.mark.parametrize("state", ["asked", "revoked"])
def test_a_request_replaced_while_the_process_is_identified_sends_no_signal(
    root, monkeypatch, lower, during: str, state: str
) -> None:
    launcher = opened(root)
    signals = lower(launcher, monkeypatch)
    held = try_lock(str(root / "run-1"))
    permit(root, 1, **SECOND)
    module = os if during == "pidfd_open" else engine_records
    real, sending, replaced = getattr(module, during), [], []

    def identifying(pid, *args):
        value = real(pid, *args)
        if sending and not replaced:
            assert authority_is_free(root)  # or the worker could not write the permit
            replaced.append(pid)
            permit(root, 2 if state == "asked" else 1, state, **SECOND)
        return value

    def send(*args, send=launcher._send):
        sending.append(args[0])
        return send(*args)

    monkeypatch.setattr(module, during, identifying)
    monkeypatch.setattr(launcher, "_send", send)

    assert ask(launcher, start(**SECOND)) is None

    assert replaced == [os.getpid()] and signals == [] and launcher.starts == {}
    assert (record_of(root, "a-2")["state"], record_of(root, "a-2")["number"]) == ("starting", 1)
    held.release()


@pytest.mark.parametrize("lower", [lower_holder, lower_child])
def test_the_permit_is_compared_and_the_signal_sent_under_one_hold_of_the_authority_lock(
    root, monkeypatch, lower
) -> None:
    fs = Hooked()
    launcher = opened(root, fs=fs)
    lower(launcher, monkeypatch)
    held = try_lock(str(root / "run-1"))
    permit(root, 1, **SECOND)
    events: list[str] = []
    locked = launcher.authority.locked

    @contextlib.contextmanager
    def noting():
        with locked() as holding:
            events.append("locked")
            real = holding.permit
            holding.permit = lambda *names: events.append("permit") or real(*names)
            yield holding
        events.append("unlocked")

    monkeypatch.setattr(launcher.authority, "locked", noting)
    monkeypatch.setattr(
        signal, "pidfd_send_signal",
        lambda handle, number: events.append("signal" if not authority_is_free(root) else "signal without the lock"),
    )

    assert ask(launcher, start(**SECOND)) == answer()

    at = events.index("signal")
    assert events[at - 2 : at + 2] == ["locked", "permit", "signal", "unlocked"]
    assert authority_is_free(root)
    held.release()


# ---- a signal that is not sent ----------------------------------------------------------------------


def refusing(monkeypatch, failure: str) -> list[str]:
    """Make the delivery of a signal fail at `failure`, until the list is emptied."""
    failing = [failure]

    def failed(name, real, error):
        def call(*args):
            if name in failing:
                if error is None:
                    return -1  # the pid is another process's now
                raise error
            return real(*args)

        return call

    monkeypatch.setattr(os, "pidfd_open", failed("pidfd_open", os.pidfd_open, OSError(errno.EMFILE, "files")))
    monkeypatch.setattr(
        signal, "pidfd_send_signal",
        failed("syscall", signal.pidfd_send_signal, PermissionError(errno.EPERM, "denied")),
    )
    return failing


@pytest.mark.parametrize("failure", ["pidfd_open", "syscall", "another_process", "unidentified_holder"])
def test_without_a_signal_that_was_sent_nothing_is_said_to_have_outlived_it(
    root, monkeypatch, failure: str
) -> None:
    clock = FakeClock()
    launcher = opened(root, clock=clock)
    signals = lower_holder(launcher, monkeypatch)
    failing = refusing(monkeypatch, failure)
    holder = launcher._engine_on_lock
    if failure == "unidentified_holder":
        monkeypatch.setattr(launcher, "_engine_on_lock", lambda run_dir: None if failing else holder(run_dir))
    elif failure == "another_process":
        stale = dict(holder(None), start_time=-1)
        monkeypatch.setattr(launcher, "_engine_on_lock", lambda run_dir: stale if failing else holder(run_dir))
    held = try_lock(str(root / "run-1"))
    permit(root, 1, **SECOND)
    waiting, alive = answer(), answer(reason="predecessor_alive")

    assert ask(launcher, start(**SECOND)) == waiting
    for _ in range(3):  # the timeout passes again and again
        clock.advance(TIMEOUT)
        launcher.poll()
        assert ask(launcher, start(**SECOND)) == waiting and signals == []

    failing.clear()
    launcher.poll()  # the next look sends it: no stop timeout is waited for
    assert signals == [signal.SIGKILL]
    clock.advance(TIMEOUT - 1)  # which runs from this signal
    launcher.poll()
    assert ask(launcher, start(**SECOND)) == waiting and len(signals) == 1
    clock.advance(1)
    launcher.poll()
    assert ask(launcher, start(**SECOND)) == alive and len(signals) == 2
    held.release()


@pytest.mark.parametrize("state", ["asked", "revoked"])
@pytest.mark.parametrize("signalled", [False, True])
def test_a_waiting_request_that_no_signal_goes_out_for_is_let_go_once_refused_or_replaced(
    root, monkeypatch, signalled: bool, state: str
) -> None:
    clock = FakeClock()
    launcher = opened(root, clock=clock)
    signals = lower_holder(launcher, monkeypatch)
    holder = launcher._engine_on_lock(None)
    if not signalled:
        holder = None
    monkeypatch.setattr(launcher, "_engine_on_lock", lambda run_dir: holder)
    held = try_lock(str(root / "run-1"))
    permit(root, 1, **SECOND)
    assert ask(launcher, start(**SECOND)) == answer()
    holder = None  # from here on nothing identifies what holds the lock
    permit(root, 2 if state == "asked" else 1, state, **SECOND)

    clock.advance(TIMEOUT)
    launcher.poll()

    assert launcher.starts == {} and len(signals) == signalled
    assert ask(launcher, start(**SECOND)) is None
    held.release()


def test_a_retry_that_is_not_sent_keeps_the_cadence_and_the_reason(root, monkeypatch) -> None:
    clock = FakeClock()
    launcher = opened(root, clock=clock)
    signals = lower_holder(launcher, monkeypatch)
    held = try_lock(str(root / "run-1"))
    permit(root, 1, **SECOND)
    alive = answer(reason="predecessor_alive")
    assert ask(launcher, start(**SECOND)) == answer()
    tries: list[float] = []

    def denied(handle, number):
        tries.append(clock.monotonic())
        raise PermissionError(errno.EPERM, "denied")

    monkeypatch.setattr(signal, "pidfd_send_signal", denied)
    first = clock.monotonic()
    for seconds in (TIMEOUT - 1, 1, 0, TIMEOUT - 1, 1, TIMEOUT):
        clock.advance(seconds)
        launcher.poll()
        launcher.poll()

    assert tries == [first + TIMEOUT, first + 2 * TIMEOUT, first + 3 * TIMEOUT]
    assert signals == [signal.SIGKILL] and ask(launcher, start(**SECOND)) == alive
    held.release()
    clock.advance(TIMEOUT)
    launcher.poll()
    assert ask(launcher, start(**SECOND)) == answer(armed=True)


def test_a_permit_unread_after_a_signal_is_looked_at_a_timeout_later_and_the_signal_counts(root, monkeypatch) -> None:
    clock, fs = FakeClock(), Hooked()
    launcher = opened(root, clock=clock, fs=fs)
    signals = lower_holder(launcher, monkeypatch)
    permit(root, 1, **SECOND)
    held = try_lock(str(root / "run-1"))
    assert ask(launcher, start(**SECOND)) == answer()

    clock.advance(TIMEOUT - 1)
    held.release()  # the look gets as far as the permit, which it cannot read
    fs.failing = AuthorityDir(root).path_of(authority_dir.PERMIT, SECOND)
    launcher.poll()
    held = try_lock(str(root / "run-1"))
    fs.failing = None
    assert len(signals) == 1

    clock.advance(TIMEOUT - 1)
    launcher.poll()
    assert ask(launcher, start(**SECOND)) == answer() and len(signals) == 1  # not looked at yet
    clock.advance(1)  # the next look, a stop timeout after the unread one
    launcher.poll()
    assert ask(launcher, start(**SECOND)) == answer(reason="predecessor_alive") and len(signals) == 2
    held.release()


def test_a_holder_that_nothing_identifies_is_waited_for_and_not_signalled(root, monkeypatch) -> None:
    clock = FakeClock()
    launcher = opened(root, clock=clock)
    signals: list[int] = []
    monkeypatch.setattr(signal, "pidfd_send_signal", lambda handle, number: signals.append(number))
    held = try_lock(str(root / "run-1"))
    permit(root, 1, **SECOND)

    assert ask(launcher, start(**SECOND)) == answer()
    clock.advance(TIMEOUT)
    launcher.poll()
    assert ask(launcher, start(**SECOND)) == answer()  # no signal, so none is outlived
    held.release()
    launcher.poll()

    assert ask(launcher, start(**SECOND)) == answer(armed=True)
    assert signals == []


# ---- nothing else waits ---------------------------------------------------------------------------


async def test_an_armed_start_and_a_waiting_one_hold_up_no_other_request(root) -> None:
    spawns, clock = Spawns(root), FakeClock()
    launcher = opened(root, spawn=spawns, clock=clock)
    permit(root, 1)  # run-1: armed, its `commit` never comes
    held = try_lock(str(root / "run-2"))  # run-2: its lower epoch does not end
    permit(root, 1, run="run-2", assignment="a-2", epoch=2)
    for run, assignment in (("run-3", "a-3"), ("run-4", "a-4")):
        permit(root, 1, run=run, assignment=assignment)
    cancel = {"verb": "cancel", "run": "run-5", "assignment": "a-5", "epoch": 1, "command": "c-1"}
    requests = [
        start(),
        start(run="run-2", assignment="a-2", epoch=2),
        start(run="run-3", assignment="a-3"),
        cancel,
        start(run="run-4", assignment="a-4"),
        {"verb": "query", "run": "run-1", "assignment": "a-1"},
    ]
    with tempfile.TemporaryDirectory(prefix="ls-") as short:
        server = await serve(launcher, os.path.join(short, "s"))
        async with server:
            replies = await exchange(Path(short) / "s", *(launcher_wire.line_of(one) for one in requests))

    assert [one["state"] for one in replies] == [
        "starting", "starting", "starting", "cancelled", "starting", "starting"
    ]
    assert [one.get("armed") for one in replies] == [True, False, True, None, True, None]
    permit(root, 1, "committed", run="run-3", assignment="a-3")
    assert ask(launcher, commit(run="run-3", assignment="a-3")) == answer()
    clock.advance(TIMEOUT)
    launcher.poll()
    assert ask(launcher, start(run="run-2", assignment="a-2", epoch=2)) == answer()  # nothing was signalled
    assert ask(launcher, start()) == answer(armed=True)
    assert len(spawns.argvs) == 1
    held.release()

