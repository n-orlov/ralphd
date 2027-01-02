"""The faults of the authority directory's files and of the directory itself (PRD P.6, "How failures and
recoveries are built and judged"), each at a step of a write or of the reading that a decision rests on.

Every kind of file is written and read by the same two steps (`ralphd.dist.protocol.authority_dir`), so
each row is run for each kind. The rows of the one write of an assignment with its fence, and of a
listing, come after.
"""

from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import authority_dir, codec, private
from ralphd.dist.protocol.durable import UnreadableRecord
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.faults import FaultingFilesystem
from ralphd.testing.distfake.fs import PowerLossFilesystem
from tests.component.distributed.test_dist_authority_dir import (
    RUN,
    assign,
    authority_of,
    fence,
    files,
    frame,
    names_of,
    put,
)

pytestmark = pytest.mark.component

# of each kind, what is stored first and what replaces it
CHANGES = {
    "assignment": (authority_dir.ASSIGNMENT, frame(1), {**frame(1), "generation": 3}),
    "permit": (
        authority_dir.PERMIT,
        {"run": RUN, "epoch": 1, "assignment": "a-1", "number": 1, "state": "asked", "reason": None},
        {"run": RUN, "epoch": 1, "assignment": "a-1", "number": 1, "state": "committed", "reason": None},
    ),
    "refusal": (
        authority_dir.REFUSAL,
        manifests.refusal("stop"),
        manifests.refusal("abort"),
    ),
    "fence": (authority_dir.FENCE, {"run": RUN, "epoch": 1}, {"run": RUN, "epoch": 2}),
    "floor": (authority_dir.FLOOR, {"run": RUN, "floor": 1}, {"run": RUN, "floor": 2}),
    "retirement": (
        authority_dir.RETIREMENT,
        {"reason": "removed", "stops": []},
        {"reason": "removed", "stops": [{"run": RUN, "epoch": 1, "assignment": "a-1"}]},
    ),
}
# a refusal, the retirement among them, is never replaced: the steps of its write are those of a
# publication, below
PUBLISHED = ["refusal", "retirement"]
REPLACED = [name for name in CHANGES if name not in PUBLISHED]


class Faulting(FaultingFilesystem, PowerLossFilesystem):
    """Fails the steps it is told to, and leaves what a power loss leaves."""


class HalfWriting(Faulting):
    """A write that fails after half of its bytes."""

    half = False

    def write(self, fd: int, data: bytes) -> None:
        if self.half:
            PowerLossFilesystem.write(self, fd, data[: len(data) // 2])
            raise OSError(errno.ENOSPC, "no room", self._open[fd])
        super().write(fd, data)


class Stored:
    """A kind's first record, durably stored, and the record that replaces it."""

    def __init__(self, tmp_path: Path, name: str, filesystem: type[Faulting] = Faulting) -> None:
        self.kind, self.old, self.new = CHANGES[name]
        self.tmp_path = tmp_path
        (tmp_path / "runs").mkdir(mode=0o700)
        self.fs = filesystem(tmp_path)
        self.authority = authority_of(tmp_path, self.fs)
        put(self.authority, self.kind, self.old)
        self.target = self.authority.path_of(self.kind, self.old)

    def read(self) -> dict | None:
        return self.authority.read(self.kind, **names_of(self.old, self.kind))

    def replace(self) -> None:
        put(self.authority, self.kind, self.new)

    def content(self) -> bytes:
        return Path(self.target).read_bytes()

    def on_the_write(self, step: str):
        """The faults of `step` of the replacement: of the target's temporary file, or of the rename."""
        name = os.path.basename(self.target)

        def failing(tried: str, path: str) -> bool:
            if tried != step:
                return False
            if step in ("create_temp", "rename", "rename_new"):
                return path == self.target
            return os.path.basename(path).startswith(f".{name}.")

        return failing


# ---- a step of the write fails ---------------------------------------------------------------------


@pytest.mark.parametrize("step", ["create_temp", "write", "fsync", "close", "rename"])
@pytest.mark.parametrize("name", REPLACED)
def test_a_step_before_the_rename_fails_and_the_old_file_stays(tmp_path, name: str, step: str) -> None:
    one = Stored(tmp_path, name)
    held = one.content()
    one.fs.failing = one.on_the_write(step)

    with pytest.raises(OSError, match=f"no {step}"):
        one.replace()

    one.fs.failing = lambda tried, path: False
    assert one.content() == held and one.read() == one.old
    one.replace()
    assert one.read() == one.new


@pytest.mark.parametrize("name", REPLACED)
def test_a_half_written_file_is_never_taken_for_the_real_one(tmp_path, name: str) -> None:
    one = Stored(tmp_path, name, HalfWriting)
    one.fs.half = True

    with pytest.raises(OSError, match="no room"):
        one.replace()

    one.fs.half = False
    assert one.read() == one.old
    one.fs.power_loss()
    assert one.read() == one.old


@pytest.mark.parametrize("names", ["kept", "lost"])
@pytest.mark.parametrize("name", REPLACED)
def test_a_directory_sync_that_fails_after_the_rename_leaves_nothing_to_rest_on(
    tmp_path, name: str, names: str
) -> None:
    one = Stored(tmp_path, name)
    directory = os.path.dirname(one.target)

    def failing(step: str, path: str) -> bool:
        return step == "fsync_dir" and path == directory and any(op.target == one.target for op in one.fs.ops)

    del one.fs.ops[:]
    one.fs.failing = failing
    with pytest.raises(OSError, match="no fsync_dir"):
        one.replace()
    assert one.content() == codec.canonical_dumps(one.new)  # the new file may be visible

    for use in (one.read, one.replace):  # the second use, while it still fails
        with pytest.raises((UnreadableRecord, OSError)):
            use()

    one.fs.failing = lambda step, path: False
    if names == "lost":
        one.fs.power_loss()
        assert one.read() == one.old
    else:
        assert one.read() == one.new
        one.fs.power_loss()
        assert one.read() == one.new  # what a reading gave is durable
    one.replace()
    one.fs.power_loss()
    assert one.read() == one.new


# ---- a step of the publication of a refusal fails --------------------------------------------------


def publishing(tmp_path: Path, name: str, filesystem: type[Faulting] = Faulting) -> Stored:
    """One refusal stored, and another one to give: `target` is the name beside the first that it gets."""
    one = Stored(tmp_path, name, filesystem)
    one.target = one.target.removesuffix(".json") + ".1.json"
    return one


def refused(one: Stored) -> list[dict]:
    """The refusals stored of the assignment, by their kinds, or the retirements, the longer list first:
    the one given after comes first."""
    with one.authority.locked() as held:
        if one.kind == authority_dir.RETIREMENT:
            return sorted(held.retirements(), key=lambda retirement: -len(retirement["stops"]))
        return sorted(held.refusals(RUN, "a-1"), key=lambda refusal: refusal["kind"])


@pytest.mark.parametrize("step", ["create_temp", "write", "fsync", "close", "rename_new"])
@pytest.mark.parametrize("name", PUBLISHED)
def test_a_step_of_a_publication_fails_and_nothing_is_stored_or_replaced(tmp_path, name: str, step: str) -> None:
    one = publishing(tmp_path, name)
    held = files(one.authority)
    one.fs.failing = one.on_the_write(step)

    with pytest.raises(OSError, match=f"no {step}"):
        one.replace()

    one.fs.failing = lambda tried, path: False
    assert files(one.authority) == held  # no temporary file is left either
    one.replace()
    assert refused(one) == [one.new, one.old]


@pytest.mark.parametrize("name", PUBLISHED)
def test_a_half_written_refusal_gets_no_name(tmp_path, name: str) -> None:
    one = publishing(tmp_path, name, HalfWriting)
    held = files(one.authority)
    one.fs.half = True

    with pytest.raises(OSError, match="no room"):
        one.replace()

    one.fs.half = False
    assert files(one.authority) == held
    one.fs.power_loss()
    assert refused(one) == [one.old]


@pytest.mark.parametrize("names", ["kept", "lost"])
@pytest.mark.parametrize("name", PUBLISHED)
def test_a_directory_sync_that_fails_after_a_publication_takes_no_refusal(tmp_path, name: str, names: str) -> None:
    one = publishing(tmp_path, name)
    directory = os.path.dirname(one.target)

    def failing(step: str, path: str) -> bool:
        return step == "fsync_dir" and path == directory and any(op.target == one.target for op in one.fs.ops)

    def published() -> int:
        stem = os.path.basename(one.target).removesuffix(".1.json")
        return sum(path.name.startswith(stem) for path in Path(directory).iterdir())

    del one.fs.ops[:]
    one.fs.failing = failing
    for _ in range(2):  # given again while the sync still fails
        with pytest.raises((UnreadableRecord, OSError), match="no fsync_dir"):
            one.replace()
    assert one.content() == codec.canonical_dumps(one.new)  # named, and no other beside it
    assert published() == 2

    one.fs.failing = lambda step, path: False
    if names == "lost":
        one.fs.power_loss()
        assert refused(one) == [one.old]
    one.replace()
    one.fs.power_loss()
    assert refused(one) == [one.new, one.old]


@pytest.mark.parametrize("step", ["make_dir", "fsync_dir"])
@pytest.mark.parametrize("name", CHANGES)
def test_a_new_directory_that_cannot_be_made_durable_holds_nothing(tmp_path, name: str, step: str) -> None:
    kind, _, new = CHANGES[name]
    (tmp_path / "runs").mkdir(mode=0o700)
    fs = Faulting(tmp_path)
    authority = authority_of(tmp_path, fs)
    home = os.path.dirname(authority.path_of(kind, new))
    # the directory itself, or the sync of its parent, which makes its entry
    at = home if step == "make_dir" else os.path.dirname(home)
    fs.failing = lambda tried, path: tried == step and path == at

    for _ in range(2):  # the second use, while it still fails
        # a floor is looked at first, and that look rests on the same sync
        with pytest.raises((UnreadableRecord, OSError), match=f"no {step}"):
            put(authority, kind, new)
        assert not any(op.target == authority.path_of(kind, new) for op in fs.ops)  # renamed to it: never

    fs.failing = lambda tried, path: False
    put(authority, kind, new)
    fs.power_loss()
    assert authority.read(kind, **names_of(new, kind)) == new


# a kind's directory, or where it is one per run also the one above it: the level that is made last
LEVELS = [(name, 1) for name in CHANGES if name != "retirement"] + [("assignment", 2), ("refusal", 2)]


@pytest.mark.parametrize(("name", "level"), LEVELS)
def test_an_empty_directory_whose_entry_is_not_confirmed_proves_no_absence(tmp_path, name: str, level: int) -> None:
    kind, _, new = CHANGES[name]
    (tmp_path / "runs").mkdir(mode=0o700)
    fs = Faulting(tmp_path)
    authority = authority_of(tmp_path, fs)
    with authority.locked():
        pass  # the directory itself is there, and durable
    made = os.path.dirname(authority.path_of(kind, new))
    for _ in range(level - 1):
        made = os.path.dirname(made)
    parent = os.path.dirname(made)
    fs.failing = lambda step, path: step == "fsync_dir" and path == parent
    with pytest.raises(OSError, match="no fsync_dir"):
        # a floor's own look needs the sync too: this is its directory made, and the sync failing
        private.make_directories(made, fs=fs)
    assert os.listdir(made) == []

    looks = [lambda: authority.read(kind, **names_of(new, kind))]
    if name == "floor":
        looks.append(lambda: authority.floor(RUN))
    for look in looks * 2:  # the second use and the third, while it still fails
        del fs.tried[:]
        with pytest.raises(UnreadableRecord, match="no fsync_dir"):
            look()
        assert ("fsync_dir", parent) in fs.tried
    assert os.listdir(made) == []

    fs.failing = lambda step, path: False
    for look in looks:
        assert look() is None
    fs.power_loss()
    assert os.path.isdir(made)  # what the absence rested on is durable
    put(authority, kind, new)
    fs.power_loss()
    assert authority.read(kind, **names_of(new, kind)) == new


@pytest.mark.parametrize("name", CHANGES)
@pytest.mark.parametrize("fault", ["fsync_dir", "lstat"])
def test_a_directory_that_cannot_be_looked_at_or_synced_proves_no_absence(tmp_path, name: str, fault: str) -> None:
    # of a file that is not there in a directory that is, as after a removal that was not synced
    one = Stored(tmp_path, name)
    os.unlink(one.target)
    home = os.path.dirname(one.target)
    one.fs.failing = lambda step, path: step == fault and path == home

    for _ in range(2):
        with pytest.raises(UnreadableRecord, match=f"no {fault}"):
            one.read()

    one.fs.failing = lambda step, path: False
    assert one.read() is None


@pytest.mark.parametrize("name", CHANGES)
def test_a_directory_that_is_a_link_to_nowhere_proves_no_absence(tmp_path, name: str) -> None:
    one = Stored(tmp_path, name)
    home = os.path.dirname(one.target)
    os.rename(home, home + ".aside")
    os.symlink(str(tmp_path / "nowhere"), home)

    with pytest.raises(UnreadableRecord):
        one.read()


@pytest.mark.parametrize("name", [one for one in CHANGES if one != "floor"])
def test_a_lock_that_cannot_be_taken_writes_nothing(tmp_path, name: str) -> None:
    one = Stored(tmp_path, name)
    held = files(one.authority)
    one.fs.failing = lambda step, path: step == "lock_file"

    with pytest.raises(OSError, match="no lock_file"):
        one.replace()

    assert files(one.authority) == held


# ---- a step of the reading fails -------------------------------------------------------------------

# the step of one reading, which of its turns, and the error
READS = {
    "open_read": ("open_read", 1, errno.EIO),
    "read_open": ("read_open", 1, errno.EIO),
    "read_open-not-found": ("read_open", 1, errno.ENOENT),
    "close-after-a-good-read": ("close", 1, errno.EIO),
    "close-not-found": ("close", 1, errno.ENOENT),
    "open_append": ("open_append", 1, errno.EIO),
    "fsync": ("fsync", 1, errno.EIO),
    "fsync-not-found": ("fsync", 1, errno.ENOENT),
    "close-after-the-sync": ("close", 2, errno.EIO),
    "fsync_dir": ("fsync_dir", 1, errno.EIO),
}


@pytest.mark.parametrize("fault", READS)
@pytest.mark.parametrize("name", CHANGES)
def test_a_step_of_a_reading_fails_and_says_no_absence(tmp_path, name: str, fault: str) -> None:
    one = Stored(tmp_path, name)
    held = one.content()
    step, turn, code = READS[fault]
    path = os.path.dirname(one.target) if step == "fsync_dir" else one.target
    one.fs.fail_once(step, path, turn, code)

    with pytest.raises(UnreadableRecord):
        one.read()

    assert one.fs.failed is not None
    assert one.content() == held
    assert one.read() == one.old  # the next use begins again


@pytest.mark.parametrize("name", CHANGES)
def test_a_look_that_fails_after_nothing_was_opened_is_no_absence(tmp_path, name: str) -> None:
    one = Stored(tmp_path, name)
    os.rename(one.target, one.target + ".aside")
    one.fs.failing = lambda step, path: step == "lstat" and path == one.target

    with pytest.raises(UnreadableRecord):
        one.read()

    one.fs.failing = lambda step, path: False
    assert one.read() is None  # really absent: nothing to read or to sync
    os.rename(one.target + ".aside", one.target)
    assert one.read() == one.old


# ---- the assignment, its fence and the listing ---------------------------------------------------


class Run:
    """run-1 with its first assignment and a stored fence, and the next assignment to come."""

    def __init__(self, tmp_path: Path) -> None:
        (tmp_path / "runs").mkdir(mode=0o700)
        self.fs = Faulting(tmp_path)
        self.authority = authority_of(tmp_path, self.fs)
        assign(self.authority, frame(1))
        with self.authority.locked() as held:
            held.raise_fence(RUN, 1)
        self.next = self.authority.path_of(authority_dir.ASSIGNMENT, frame(2))
        self.listed = os.path.dirname(self.next)

    def stored(self) -> bool:
        return self.authority.read(authority_dir.ASSIGNMENT, run=RUN, assignment="a-2") is not None


@pytest.mark.parametrize("code", [errno.EIO, errno.ENOENT, errno.EACCES], ids=["eio", "not-found", "denied"])
def test_a_listing_that_fails_bars_the_assignment(tmp_path, code: int) -> None:
    run = Run(tmp_path)
    run.fs.fail_once("list_dir", run.listed, 1, code)

    with pytest.raises(UnreadableRecord):
        assign(run.authority, frame(2))

    assert run.fs.failed is not None and not run.stored()
    assign(run.authority, frame(2))
    assert run.stored()


def test_a_listing_s_directory_that_points_nowhere_is_no_absence(tmp_path) -> None:
    run = Run(tmp_path)
    os.rename(run.listed, run.listed + ".aside")
    os.symlink(str(tmp_path / "nowhere"), run.listed)

    with pytest.raises(UnreadableRecord):
        fence(run.authority)


@pytest.mark.parametrize("there", [True, False], ids=["empty", "missing"])
def test_a_listing_that_finds_nothing_rests_on_a_directory_that_is_durable(tmp_path, there: bool) -> None:
    (tmp_path / "runs").mkdir(mode=0o700)
    fs = Faulting(tmp_path)
    authority = authority_of(tmp_path, fs)
    listed = os.path.dirname(authority.path_of(authority_dir.ASSIGNMENT, frame(1)))
    above = os.path.dirname(listed)
    with authority.locked():
        pass
    private.make_directories(above, fs=fs)
    fs.failing = lambda step, path: step == "fsync_dir" and path == above
    if there:
        with pytest.raises(OSError, match="no fsync_dir"):
            private.make_directories(listed, fs=fs)
    assert os.path.isdir(listed) == there

    for _ in range(2):  # no acceptance follows from it either
        with pytest.raises(UnreadableRecord, match="no fsync_dir"):
            fence(authority)
        with pytest.raises(UnreadableRecord, match="no fsync_dir"):
            assign(authority, frame(1))
    assert os.path.isdir(listed) == there

    fs.failing = lambda step, path: False
    assert fence(authority) == 0
    assign(authority, frame(1))
    fs.power_loss()
    with authority.locked() as held:
        assert [one["assignment"] for one in held.listed(authority_dir.ASSIGNMENT, RUN)] == ["a-1"]


def test_a_run_of_which_nothing_is_stored_has_no_fence(tmp_path) -> None:
    run = Run(tmp_path)

    assert fence(run.authority, "run-2") == 0


@pytest.mark.parametrize("names", ["kept", "lost"])
def test_a_crash_at_any_step_leaves_the_assignment_whole_or_not_there(tmp_path, names: str) -> None:
    class Killed(BaseException):
        pass

    cuts, whole = 0, []
    for cut in range(1, 200):
        (tmp_path / str(cut)).mkdir()
        run = Run(tmp_path / str(cut))
        del run.fs.tried[:]

        def failing(step: str, path: str, fs: Faulting = run.fs, cut: int = cut) -> bool:
            if len(fs.tried) == cut:
                raise Killed
            return False

        run.fs.failing = failing
        try:
            assign(run.authority, frame(2))
        except Killed:
            cuts += 1
        else:
            break
        run.fs.failing = lambda step, path: False
        if names == "lost":
            run.fs.power_loss()
        whole.append(run.stored())
        assert fence(run.authority) == 1  # the fence stored before, and this one raises it no further
        assign(run.authority, frame(2))
        run.fs.power_loss()
        assert run.stored()
    assert cuts > 20
    # the sync of the directory, the last step, makes it durable; a kill alone keeps it from the rename on
    assert whole == sorted(whole) and set(whole) == ({False} if names == "lost" else {False, True})


@pytest.mark.parametrize("names", ["kept", "lost"])
def test_the_fence_of_an_assignment_rests_on_it_only_once_durable(tmp_path, names: str) -> None:
    run = Run(tmp_path)

    def failing(step: str, path: str) -> bool:
        return step == "fsync_dir" and path == run.listed and any(op.target == run.next for op in run.fs.ops)

    assign(run.authority, frame(1))
    run.fs.failing = failing
    with pytest.raises(OSError):
        assign(run.authority, frame(3, "a-2"))

    # neither an acceptance nor a refusal follows from it while it is not durable
    for assigned in (frame(3, "a-2"), frame(2, "late")):
        with pytest.raises(UnreadableRecord):
            assign(run.authority, assigned)

    run.fs.failing = lambda step, path: False
    if names == "lost":
        run.fs.power_loss()
        assert fence(run.authority) == 1
        assign(run.authority, frame(2, "late"))
    else:
        with pytest.raises(authority_dir.Refused):
            assign(run.authority, frame(2, "late"))
        run.fs.power_loss()
        assert fence(run.authority) == 2
