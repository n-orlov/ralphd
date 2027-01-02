"""The spawn of a numbered start, under the authority lock (PRD P.5.11, P.6).

The launcher makes real processes here, of a program that ends at once, and whether it made one is the
harness's own witness's to say (`ralphd.testing.distfake.spawns`): it asks the interpreter, not the
launcher.
"""

from __future__ import annotations

import contextlib
import errno
import itertools
import os
import shutil
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.launcher.launcher import STATE_DIR, Launcher, spawn_engine, state_path
from ralphd.dist.lock import try_lock
from ralphd.dist.protocol import authority_dir
from ralphd.dist.protocol.authority_dir import AuthorityDir
from ralphd.dist.protocol.durable import Filesystem
from ralphd.testing.distfake import manifests, spawns
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.faults import FaultingFilesystem
from ralphd.testing.distfake.fs import PowerLossFilesystem
from tests.component.distributed.test_dist_launcher import Child, provision
from tests.component.distributed.test_dist_launcher_starts import (
    TIMEOUT,
    answer,
    ask,
    authority_is_free,
    commit,
    permit,
    record_of,
    start,
)
from tests.component.distributed.test_permit import Replacing, beside
from tests.event_wait import scaled

pytestmark = pytest.mark.component

ENGINE = [shutil.which("true")]
RUN, ID = "run-1", "a-1"
IO_ERROR = {"ok": False, "reason": "io_error"}
FAILED = answer("refused", reason="spawn_failed")


@pytest.fixture
def root(tmp_path) -> Path:
    provision(tmp_path / "runs")
    return tmp_path / "runs"


@pytest.fixture
def launchers():
    """Opens launchers over the real spawn; their processes are reaped and their locks given up."""
    opened: list[Launcher] = []

    def open_one(root: Path, **kwargs) -> Launcher:
        kwargs.setdefault("engine_command", ENGINE)
        kwargs.setdefault("clock", FakeClock())
        launcher = Launcher(run_root=root, launch_timeout=600, numbered_starts=True, **kwargs)
        launcher.open()
        opened.append(launcher)
        return launcher

    yield open_one
    for launcher in opened:
        for child in launcher.children.values():
            child.process.wait(scaled(10))
        launcher.close()


def committed(launcher: Launcher, root: Path, epoch: int = 1) -> None:
    """Request 1 armed, its permit saying that the worker passes its `commit` on."""
    permit(root, 1, epoch=epoch)
    assert ask(launcher, start(epoch=epoch)) == answer(armed=True)
    permit(root, 1, "committed", epoch=epoch)


def path_of(root: Path, kind: authority_dir.Kind, **names) -> Path:
    return Path(AuthorityDir(root).path_of(kind, {"run": RUN, "assignment": ID, **names}))


def permit_state(root: Path) -> str:
    return AuthorityDir(root).read(authority_dir.PERMIT, assignment=ID)["state"]


def stored(root: Path, write) -> None:
    with AuthorityDir(root).locked() as held:
        write(held)


def cut(path: Path) -> None:
    path.write_bytes(path.read_bytes()[:-2])


# ---- from the last check to the return of process creation ------------------------------------------


class Noting(Filesystem):
    """Notes the taking and giving up of the authority lock, the reads and the durable writes."""

    def __init__(self) -> None:
        self.events: list = []

    def lock_file(self, path):
        lock = super().lock_file(path)
        self.events.append("locked")
        return lock

    def unlock(self, lock) -> None:
        super().unlock(lock)
        if lock.path.endswith(authority_dir.LOCK_FILE):
            self.events.append("unlocked")

    def read(self, path):
        self.events.append(("read", path))
        return super().read(path)

    def rename(self, source, target) -> None:
        super().rename(source, target)
        self.events.append(("written", target))

    def fsync_dir(self, directory) -> None:
        super().fsync_dir(directory)
        self.events.append(("synced", directory))


def test_the_authority_lock_is_held_from_the_last_check_until_creation_has_returned(root, launchers) -> None:
    fs = Noting()

    def spawning(argv):
        process = spawn_engine(argv)
        fs.events.append(("returned", authority_is_free(root)))
        return process

    launcher = launchers(root, fs=fs, spawn=spawning)
    committed(launcher, root)
    del fs.events[:]

    def standing():
        fs.events.append("created")
        return authority_is_free(root), permit_state(root)

    with spawns.witnessed(standing) as created:
        assert ask(launcher, commit()) == answer()

    assert [one.seen for one in created] == [(False, "consumed")]
    at = fs.events.index("created")
    since = at - fs.events[:at][::-1].index("locked") - 1
    checked = fs.events[since:at]
    assert "unlocked" not in checked
    consumed = str(path_of(root, authority_dir.PERMIT))
    written = checked.index(("written", consumed))
    for one in (
        path_of(root, authority_dir.PERMIT),
        path_of(root, authority_dir.RETIREMENT),
        path_of(root, authority_dir.REFUSAL),
        path_of(root, authority_dir.FENCE),
        path_of(root, authority_dir.FLOOR),
    ):  # each that could bar it, read under this hold and before the permit says consumed
        assert ("read", str(one)) in checked[:written], one
    assert ("synced", os.path.dirname(consumed)) in checked[written:]
    assert fs.events[at + 1 : at + 3] == [("returned", False), "unlocked"]


def test_a_refusal_given_while_the_process_is_created_waits_for_it(root, launchers) -> None:
    writers = []

    def refuse(authority: AuthorityDir) -> None:
        with authority.locked() as held:
            held.refuse(manifests.refusal("abort"))

    def spawning(argv):
        writers.append(beside(str(root), refuse))
        writers.append((None, not path_of(root, authority_dir.REFUSAL).exists()))
        return spawn_engine(argv)

    launcher = launchers(root, spawn=spawning)
    committed(launcher, root)

    with spawns.witnessed() as created:
        assert ask(launcher, commit()) == answer()
    (thread, waiting), (_, absent_until_then) = writers
    thread.join(scaled(10))

    assert len(created) == 1 and waiting.waited and absent_until_then and not thread.is_alive()
    # so there is a process to stop, and the permit stays as it was when the refusal came
    assert path_of(root, authority_dir.REFUSAL).exists() and permit_state(root) == "consumed"


def beside_a_damaged_one(root: Path, write, first: Path) -> Path:
    """What `write` publishes beside a file that is damaged and then taken away: its name is not known."""
    stored(root, write)
    cut(first)
    stored(root, write)
    first.unlink()
    (left,) = [one for one in first.parent.glob(first.name.split(".")[0] + ".*.json")]
    return left


def refusing(kind: str):
    return lambda held: held.refuse(manifests.refusal(kind))


def retiring(held) -> None:
    held.retire({"reason": "removed", "stops": []})


def assigning_epoch_2(held) -> None:
    held.assign(manifests.assignment_frame(1, epoch=2, assignment="a-9"))


# what is stored and bars the spawn of epoch 1, each on its own
BARS = {
    "abort": lambda root: stored(root, refusing("abort")),
    "verdict": lambda root: stored(root, refusing("verdict")),
    "stop": lambda root: stored(root, refusing("stop")),
    "refusal_beside": lambda root: beside_a_damaged_one(
        root, refusing("abort"), path_of(root, authority_dir.REFUSAL)
    ),
    "retirement": lambda root: stored(root, retiring),
    "retirement_beside": lambda root: beside_a_damaged_one(
        root, retiring, path_of(root, authority_dir.RETIREMENT)
    ),
    "fence": lambda root: stored(root, lambda held: held.raise_fence(RUN, 1)),
    "fence_of_a_later_assignment": lambda root: stored(root, assigning_epoch_2),
    "floor": lambda root: AuthorityDir(root).raise_floor(RUN, 2),
}


def barred_and_nothing_started(launcher: Launcher, root: Path, created: list) -> None:
    assert ask(launcher, commit()) is None
    assert created == [] and launcher.starts == {}
    assert permit_state(root) == "committed"
    assert (record_of(root)["state"], record_of(root)["number"]) == ("starting", 1)
    assert ask(launcher, start()) == answer(armed=True)  # asked again it is armed, and barred again
    assert ask(launcher, commit()) is None and created == []


@pytest.mark.parametrize("when", ["before_the_commit", "before_the_last_check"])
@pytest.mark.parametrize("bar", BARS)
def test_what_is_stored_before_the_check_starts_nothing(root, launchers, monkeypatch, bar: str, when: str) -> None:
    launcher = launchers(root)
    committed(launcher, root)
    if when == "before_the_commit":
        BARS[bar](root)
    else:  # after the `commit` was taken and compared, before the authority lock is taken for the spawn
        def argument(*args, make=launcher._argument):
            BARS[bar](root)
            return make(*args)

        monkeypatch.setattr(launcher, "_argument", argument)

    with spawns.witnessed() as created:
        barred_and_nothing_started(launcher, root, created)


def test_a_fence_and_a_floor_that_do_not_reach_the_epoch_bar_nothing(root, launchers) -> None:
    launcher = launchers(root)
    committed(launcher, root, epoch=2)
    stored(root, lambda held: held.raise_fence(RUN, 1))
    AuthorityDir(root).raise_floor(RUN, 2)

    with spawns.witnessed() as created:
        assert ask(launcher, commit(epoch=2)) == answer()

    assert len(created) == 1


# ---- a listing that misses a file -------------------------------------------------------------------

# (what is stored, the file that is being replaced)
OMITTED = {
    "refusal": lambda root: (BARS["abort"](root), path_of(root, authority_dir.REFUSAL))[1],
    "refusal_beside": BARS["refusal_beside"],
    "fence": lambda root: (BARS["fence"](root), path_of(root, authority_dir.FENCE))[1],
    "fence_of_a_later_assignment": lambda root: (
        BARS["fence_of_a_later_assignment"](root), path_of(root, authority_dir.ASSIGNMENT, assignment="a-9")
    )[1],
    "retirement": lambda root: (BARS["retirement"](root), path_of(root, authority_dir.RETIREMENT))[1],
    "retirement_beside": BARS["retirement_beside"],
}


@pytest.mark.parametrize("omitted", OMITTED)
def test_no_process_follows_from_a_file_that_a_listing_misses(root, launchers, omitted: str) -> None:
    fs = Replacing(AuthorityDir(root).path)
    launcher = launchers(root, fs=fs)
    committed(launcher, root)
    victim = OMITTED[omitted](root)
    fs.victims = {str(victim)}
    # the omission is real: a listing without the lock does not hold the file
    assert victim.name not in fs.list_dir(str(victim.parent))
    assert fs.missed == 1

    with spawns.witnessed() as created:
        barred_and_nothing_started(launcher, root, created)

    assert fs.missed == 1  # no listing of the spawn's check was beside a writer


# ---- what cannot be read ----------------------------------------------------------------------------


class Failing(Filesystem):
    """Fails each reading and each listing of `path`."""

    path: str | None = None

    def read(self, path):
        if path == self.path:
            raise OSError(errno.EIO, "no reading", path)
        return super().read(path)

    def list_dir(self, directory):
        if directory == self.path:
            raise OSError(errno.EIO, "no listing", directory)
        return super().list_dir(directory)


# the names that the check looks at, whether or not something is there
LOOKED_AT = {
    "permit": lambda root: path_of(root, authority_dir.PERMIT),
    "retirement": lambda root: path_of(root, authority_dir.RETIREMENT),
    "refusal": lambda root: path_of(root, authority_dir.REFUSAL),
    "fence": lambda root: path_of(root, authority_dir.FENCE),
    "floor": lambda root: path_of(root, authority_dir.FLOOR),
    "authority_listing": lambda root: Path(AuthorityDir(root).path),
    "refusals_listing": lambda root: path_of(root, authority_dir.REFUSAL).parent,
    "assignments_listing": lambda root: path_of(root, authority_dir.ASSIGNMENT).parent,
}


@pytest.mark.parametrize("name", LOOKED_AT)
def test_a_look_that_fails_at_the_spawn_starts_nothing_and_is_taken_again(root, launchers, name: str) -> None:
    fs = Failing()
    launcher = launchers(root, fs=fs)
    committed(launcher, root)
    fs.path = str(LOOKED_AT[name](root))

    with spawns.witnessed() as created:
        assert ask(launcher, commit()) == IO_ERROR
        launcher.poll()
        assert ask(launcher, commit()) == IO_ERROR
        assert created == [] and launcher.starts[ID].armed

        fs.path = None
        assert permit_state(root) == "committed"
        assert ask(launcher, commit()) == answer()

    assert len(created) == 1


DAMAGED = {
    "retirement": (BARS["retirement"], lambda root: path_of(root, authority_dir.RETIREMENT)),
    "refusal": (BARS["abort"], lambda root: path_of(root, authority_dir.REFUSAL)),
    "fence": (BARS["fence"], lambda root: path_of(root, authority_dir.FENCE)),
    "floor": (BARS["floor"], lambda root: path_of(root, authority_dir.FLOOR)),
    "assignment": (
        BARS["fence_of_a_later_assignment"],
        lambda root: path_of(root, authority_dir.ASSIGNMENT, assignment="a-9"),
    ),
}


@pytest.mark.parametrize("name", DAMAGED)
def test_a_damaged_file_that_could_bar_starts_nothing_and_stays(root, launchers, name: str) -> None:
    write, where = DAMAGED[name]
    launcher = launchers(root)
    committed(launcher, root)
    write(root)
    cut(where(root))
    left = where(root).read_bytes()

    with spawns.witnessed() as created:
        assert ask(launcher, commit()) == IO_ERROR

    assert created == [] and where(root).read_bytes() == left and permit_state(root) == "committed"


# ---- one process ------------------------------------------------------------------------------------


def test_a_second_commit_starts_nothing_also_after_the_launcher_s_restart(root, launchers) -> None:
    first = launchers(root)
    committed(first, root)

    with spawns.witnessed() as created:
        assert ask(first, commit()) == answer()
        assert ask(first, commit())["armed"] is False  # its engine may have ended by now
        for child in first.children.values():
            child.process.wait(scaled(10))
        first.close()
        again = launchers(root)
        ask(again, start())
        ask(again, commit())

    assert len(created) == 1 and permit_state(root) == "consumed"
    assert AuthorityDir(root).read(authority_dir.PERMIT, assignment=ID)["number"] == 1


# ---- a creation that fails ----------------------------------------------------------------------------


NO_ENGINE = ["/nonexistent/engine"]


def test_a_failed_creation_ends_refused_and_is_not_tried_again(root, launchers) -> None:
    launcher = launchers(root, engine_command=NO_ENGINE)
    committed(launcher, root)

    with spawns.witnessed() as created:
        assert ask(launcher, commit()) == FAILED
        assert ask(launcher, commit()) == FAILED
        assert ask(launcher, start()) == FAILED
        launcher.poll()

    assert len(created) == 1  # asked of the system once, which refused
    assert (record_of(root)["state"], record_of(root)["reason"], record_of(root)["confirmed"]) == (
        "refused", "spawn_failed", True,
    )
    assert launcher.starts == {} and permit_state(root) == "consumed"
    launcher.close()
    again = launchers(root)
    assert ask(again, {"verb": "query", "run": RUN, "assignment": ID})["state"] == "refused"


def test_a_failed_creation_is_recorded_once_the_run_s_lock_is_free(root, launchers) -> None:
    launcher = launchers(root, engine_command=NO_ENGINE)
    committed(launcher, root)
    held = try_lock(str(root / RUN))

    assert ask(launcher, commit()) == answer()
    launcher.poll()
    assert record_of(root)["state"] == "starting" and ask(launcher, commit()) == answer()
    held.release()
    launcher.poll()

    assert ask(launcher, start()) == FAILED and launcher.starts == {}


@pytest.mark.parametrize("step", ["create_temp", "write", "fsync", "rename", "fsync_dir"])
def test_a_failed_creation_whose_record_fails_is_recorded_by_a_later_look(root, launchers, step: str) -> None:
    fs, clock = FaultingFilesystem(), FakeClock()
    launcher = launchers(root, fs=fs, clock=clock, engine_command=NO_ENGINE)
    committed(launcher, root)
    states = os.path.join(str(root), STATE_DIR)
    # of the directory itself, or of a file in it
    fs.failing = lambda done, path: done == step and (path == states or os.path.dirname(path) == states)

    assert ask(launcher, commit()) == IO_ERROR
    clock.advance(TIMEOUT)
    launcher.poll()
    assert ask(launcher, start()) == answer() and ID in launcher.starts  # not ended while it fails
    fs.failing = lambda done, path: False
    clock.advance(TIMEOUT)
    launcher.poll()

    assert ask(launcher, start()) == FAILED and launcher.starts == {}
    assert record_of(root)["confirmed"]


# ---- the write of `consumed` --------------------------------------------------------------------------


def of_the_permit(root: Path, step: str):
    """Fails `step` on the permit's file, its temporary one or its directory."""
    path = str(path_of(root, authority_dir.PERMIT))
    directory = os.path.dirname(path)
    if step == "fsync_dir":
        return lambda done, on: done == step and on == directory
    # a write and a sync are told on the temporary file, whose name begins with the permit's
    return lambda done, on: done == step and os.path.dirname(on) == directory and os.path.basename(path) in on


def after_the_check(fs: FaultingFilesystem, root: Path, step: str) -> None:
    """Fail `step` from the write of `consumed` on: the reads before it go through."""
    failing, path = of_the_permit(root, step), str(path_of(root, authority_dir.PERMIT))
    begun: list[bool] = []

    def fails(done: str, on: str) -> bool:
        if done == "create_temp" and on == path:
            begun.append(True)
        return bool(begun) and failing(done, on)

    fs.failing = fails


@pytest.mark.parametrize("step", ["create_temp", "write", "fsync", "rename"])
def test_a_consumed_permit_that_is_not_written_starts_nothing_and_leaves_the_start_armed(
    root, launchers, step: str
) -> None:
    fs = FaultingFilesystem()
    launcher = launchers(root, fs=fs)
    committed(launcher, root)
    left = path_of(root, authority_dir.PERMIT).read_bytes()
    after_the_check(fs, root, step)

    with spawns.witnessed() as created:
        assert ask(launcher, commit()) == IO_ERROR
        assert created == [] and path_of(root, authority_dir.PERMIT).read_bytes() == left
        launcher.poll()
        assert launcher.starts[ID].armed and record_of(root)["state"] == "starting"
        fs.failing = lambda done, on: False
        assert ask(launcher, commit()) == answer()

    assert len(created) == 1 and permit_state(root) == "consumed"


@pytest.mark.parametrize("look", ["a_commit", "a_poll"])
def test_a_consumed_permit_whose_directory_is_not_synced_makes_no_process_ever(root, launchers, look: str) -> None:
    fs, clock = FaultingFilesystem(), FakeClock()
    launcher = launchers(root, fs=fs, clock=clock)
    committed(launcher, root)
    after_the_check(fs, root, "fsync_dir")

    with spawns.witnessed() as created:
        assert ask(launcher, commit()) == IO_ERROR
        # the new permit can be seen and can still be lost: nothing rests on it
        assert permit_state(root) == "consumed" and record_of(root)["state"] == "starting"
        assert ask(launcher, commit()) == IO_ERROR  # the second use, while the sync still fails
        clock.advance(TIMEOUT)
        launcher.poll()
        assert record_of(root)["state"] == "starting" and ID in launcher.starts
        fs.failing = lambda done, on: False
        if look == "a_commit":
            assert ask(launcher, commit()) == FAILED
        else:
            clock.advance(TIMEOUT)
            launcher.poll()
            assert record_of(root)["state"] == "refused"
        assert ask(launcher, commit()) == FAILED

    assert created == [] and launcher.starts == {}


@pytest.mark.parametrize("survives", ["the_committed_permit", "the_consumed_permit"])
def test_after_a_power_loss_neither_permit_that_survives_gets_a_process(root, launchers, survives: str) -> None:
    class Losing(FaultingFilesystem, PowerLossFilesystem):
        pass

    fs = Losing(root)
    launcher = launchers(root, fs=fs)
    committed(launcher, root)
    after_the_check(fs, root, "fsync_dir")

    with spawns.witnessed() as created:
        assert ask(launcher, commit()) == IO_ERROR
        launcher.close()
        if survives == "the_committed_permit":
            fs.power_loss()
        assert permit_state(root) == survives.split("_")[1]
        again = launchers(root)  # which settles the `starting` record
        ask(again, start())
        ask(again, commit())
        again.poll()

    assert created == [] and record_of(root)["state"] == "ambiguous"


class Nth:
    """Fails the `left`-th operation that is tried from now on, once."""

    def __init__(self, left: int) -> None:
        self.left = left

    def __call__(self, step: str, path: str) -> bool:
        self.left -= 1
        return self.left == 0


def one_process_or_the_refused_end(root: Path, first=None, second: int | None = None) -> bool:
    """A `commit` with the fault that `first(fs, root)` arms, then, with `second`, one whose `second`-th
    operation fails, then looks with none: one process was made, or none and the assignment is ``refused``.
    Whether the last fault armed was reached."""
    provision(root)
    fs, clock, spawned = FaultingFilesystem(), FakeClock(), []
    launcher = Launcher(
        run_root=root, engine_command=ENGINE, launch_timeout=600, clock=clock, fs=fs, numbered_starts=True,
        spawn=lambda argv: spawned.append(argv) or Child(),
    )
    launcher.open()
    committed(launcher, root)
    first(fs, root)
    ask(launcher, commit())
    armed = fs.failing
    if second is not None:
        armed = fs.failing = Nth(second)
        ask(launcher, commit())
    fs.failing = lambda done, on: False
    for _ in range(2):
        clock.advance(TIMEOUT)
        launcher.poll()
        ask(launcher, commit())
    record = record_of(root)
    refused = (record["state"], record["reason"]) == ("refused", "spawn_failed")
    assert len(spawned) == (0 if refused else 1), (len(spawned), record)
    assert permit_state(root) == "consumed" and launcher.starts == {}
    launcher.close()
    return not isinstance(armed, Nth) or armed.left <= 0


def test_whichever_operation_of_a_commit_fails_there_is_one_process_or_the_refused_end(tmp_path) -> None:
    def nth(left: int):
        def arm(fs, root) -> None:
            fs.failing = Nth(left)

        return arm

    # each operation in turn, until the commit is through before its turn comes
    for place in itertools.count(1):
        arm = nth(place)
        if not one_process_or_the_refused_end(tmp_path / str(place), arm):
            break
    assert place > 40


# a failed `rename` leaves the old permit, a failed `fsync_dir` the new one that can still be lost
@pytest.mark.parametrize("step", ["rename", "fsync_dir"])
def test_a_second_fault_after_a_failed_write_of_consumed_makes_no_second_process(tmp_path, step: str) -> None:
    def arm(fs, root) -> None:
        after_the_check(fs, root, step)

    for place in itertools.count(1):
        if not one_process_or_the_refused_end(tmp_path / str(place), arm, place):
            break
    assert place > 10


class Died(BaseException):
    """The launcher's process ends here; nothing in it handles this."""


def test_a_launcher_that_dies_between_consumed_and_the_process_never_starts_it(root, launchers) -> None:
    def dying(argv):
        raise Died

    first = launchers(root, spawn=dying)
    committed(first, root)
    with pytest.raises(Died):
        ask(first, commit())
    first.close()
    assert permit_state(root) == "consumed"

    with spawns.witnessed() as created:
        again = launchers(root)
        ask(again, start())
        ask(again, commit())
        again.poll()

    assert created == [] and record_of(root)["state"] == "ambiguous"
    with AuthorityDir(root).locked() as held:  # nor does the worker ask anew
        held.assign(manifests.assignment_frame(1))
        assert held.request(RUN, ID) is None


def test_the_record_of_the_numbered_start_is_kept(root) -> None:
    """The names of the state record that the faults above are made on."""
    assert os.path.dirname(state_path(root, ID)) == os.path.join(str(root), STATE_DIR)


def test_the_witness_tells_of_a_process_that_any_code_makes() -> None:
    import subprocess

    with spawns.witnessed() as created:
        subprocess.run([ENGINE[0], "x"], check=True)
    with contextlib.suppress(OSError), spawns.witnessed() as refused:
        subprocess.run(NO_ENGINE, check=True)

    assert [(one.event, one.argv) for one in created] == [("subprocess.Popen", (ENGINE[0], "x"))]
    assert [one.argv for one in refused] == [tuple(NO_ENGINE)]
