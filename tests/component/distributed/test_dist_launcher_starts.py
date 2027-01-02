"""The launcher's numbered starts (PRD P.5.7, P.5.9): a request is armed, committed and then spawned.

No process of the product asks for one yet: the launcher here is made with `numbered_starts`, and the
permit that the worker writes before it asks is written by the test.
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
import signal
import sys
import tempfile
from pathlib import Path

import pytest

from ralphd.dist.launcher.launcher import Launcher, spawn_engine, state_path
from ralphd.dist.launcher.server import serve
from ralphd.dist.lock import try_lock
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

    def signalled(handle, number):
        signals.append(number)
        if step in ("arm", "answer"):  # replaced once the lower epoch is signalled
            replace()

    monkeypatch.setattr(signal, "pidfd_send_signal", signalled)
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
    assert ask(launcher, start(**SECOND)) == answer(reason="predecessor_alive")
    held.release()
    clock.advance(TIMEOUT)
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
    assert ask(launcher, start(run="run-2", assignment="a-2", epoch=2)) == answer(reason="predecessor_alive")
    assert ask(launcher, start()) == answer(armed=True)
    assert len(spawns.argvs) == 1
    held.release()

