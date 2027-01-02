"""The permit, the request number and the authority lock (PRD P.5.6, P.5.7, P.6), as the worker uses them.

For each granted record the worker writes, under the authority lock, a new request number and the permit in
one write, and only then sends. No process of the product does so yet: here the worker's `Launches` is
given something that sends.
"""

from __future__ import annotations

import errno
import os
import threading
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.lock import try_lock_file, wait_lock_file
from ralphd.dist.protocol import authority_dir, codec
from ralphd.dist.protocol.authority_dir import AuthorityDir
from ralphd.dist.protocol.durable import REAL, Filesystem, UnreadableRecord, write_new_record
from ralphd.dist.worker.launch import Launches
from ralphd.dist.worker.records import WorkerRecords
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.faults import FaultingFilesystem
from ralphd.testing.distfake.fs import PowerLossFilesystem, RecordingFilesystem
from tests.component.distributed import journalled
from tests.component.distributed.test_dist_authority_dir import authority_of, files
from tests.event_wait import scaled

pytestmark = pytest.mark.component

RUN = "run-1"
ID = "a-1"
STOP_TIMEOUT = 30.0
NAMES = {"run": RUN, "epoch": 1, "assignment": ID}


def permit(state: str, number: int = 1, **other) -> dict:
    return {**NAMES, "number": number, "state": state, "reason": "abort" if state == "revoked" else None, **other}


class Node:
    """A worker with one accepted assignment, whose `Launches` asks for starts."""

    def __init__(self, tmp_path: Path, fs: Filesystem = REAL) -> None:
        self.tmp_path = tmp_path
        self.fs = fs
        self.authority = authority_of(tmp_path, fs)
        (tmp_path / "state").mkdir(mode=0o700)
        self.clock = FakeClock()
        self.sent: list[dict] = []
        self.started: list[dict] = []  # what went a1's way
        self.on_send = lambda request: None
        self.restart()

    def restart(self) -> None:
        """A new process over the same files, with no grant."""
        self.records = journalled.opened(WorkerRecords(self.tmp_path / "state", fs=self.fs, authority=self.authority))
        self.launches = Launches(
            store=self.records, request=self._start, clock=self.clock, delay=float,
            start_request=self._send, look_again=STOP_TIMEOUT,
        )

    async def accept(self) -> Node:
        await self.records.bind(manifests.CATALOGUE, 5)
        await self.records.accept(manifests.assignment_frame(1))
        return self

    async def _start(self, message: dict) -> dict:
        self.started.append(message)
        return {"ok": True}

    async def _send(self, request: dict) -> None:
        self.on_send(request)
        self.sent.append(request)

    async def granted(self) -> list[int]:
        """The numbers of the requests that one new grant brings."""
        before = len(self.sent)
        journalled.launch_grant(self.launches, ID)
        assert await self.launches.start_pending()
        return [request["number"] for request in self.sent[before:]]

    def path(self, kind: authority_dir.Kind) -> Path:
        return Path(self.authority.path_of(kind, NAMES))

    def put(self, kind: authority_dir.Kind, record: dict) -> None:
        if kind == authority_dir.FLOOR:
            self.authority.raise_floor(record["run"], record["floor"])
            return
        with self.authority.locked() as held:
            if kind == authority_dir.RETIREMENT:
                held.retire(record)
            else:
                held.write(kind, record)

    def refuse(self, kind: str) -> Path:
        with self.authority.locked() as held:
            return Path(held.refuse(manifests.refusal(kind)))

    def retire(self) -> Path:
        with self.authority.locked() as held:
            return Path(held.retire({"reason": "removed", "stops": []}))

    def stored(self) -> dict | None:
        return self.authority.read(authority_dir.PERMIT, assignment=ID)


async def node_of(tmp_path: Path, fs: Filesystem = REAL) -> Node:
    return await Node(tmp_path, fs).accept()


# ---- one write, then the send ----------------------------------------------------------------------


async def test_the_number_and_the_permit_are_one_durable_write_before_the_request_is_sent(tmp_path) -> None:
    fs = RecordingFilesystem()
    node = await node_of(tmp_path, fs)
    path = str(node.path(authority_dir.PERMIT))
    lock = os.path.join(node.authority.path, authority_dir.LOCK_FILE)
    seen = []

    def at_the_send(request: dict) -> None:
        done = [(op.op, op.target or op.path) for op in fs.ops]
        renames = [at for at, op in enumerate(fs.ops) if op.op == "rename" and op.target == path]
        assert len(renames) == 1
        assert ("fsync_dir", os.path.dirname(path)) in done[renames[0] :]
        free = try_lock_file(lock)  # no answer is waited for under the lock
        assert free is not None
        free.release()
        seen.append(codec.decode(Path(path).read_bytes()))

    node.on_send = at_the_send
    del fs.ops[:]

    assert await node.granted() == [1]

    assert node.sent == [{**NAMES, "number": 1}]
    assert seen == [permit("asked")]
    assert node.started == []  # no start goes a1's way beside it


async def test_a_record_without_a_grant_is_not_asked_for_and_a_grant_asks_once(tmp_path) -> None:
    node = await node_of(tmp_path)

    assert await node.launches.start_pending()
    assert (node.sent, node.stored()) == ([], None)

    assert await node.granted() == [1]
    assert await node.launches.start_pending()
    assert [request["number"] for request in node.sent] == [1]


async def test_a_request_that_was_not_sent_is_asked_anew(tmp_path) -> None:
    node = await node_of(tmp_path)
    broken = [True]

    def lose(request: dict) -> None:
        if broken.pop() if broken else False:
            raise OSError("the link is gone")

    node.on_send = lose
    journalled.launch_grant(node.launches, ID)

    assert not await node.launches.start_pending()
    assert await node.launches.start_pending()

    assert [request["number"] for request in node.sent] == [2]  # the first number is used up


def test_the_product_s_worker_sends_no_request(tmp_path) -> None:
    launches = Launches(
        store=WorkerRecords(tmp_path), request=lambda message: None, clock=FakeClock(), delay=float
    )

    assert launches.start_request is None


# ---- a number is never used twice --------------------------------------------------------------------


async def test_a_number_is_never_used_twice_across_restarts_and_refusals(tmp_path) -> None:
    node = await node_of(tmp_path)
    numbers = await node.granted()
    numbers += await node.granted()  # a new grant, after silence
    node.restart()
    numbers += await node.granted()
    node.put(authority_dir.PERMIT, permit("committed", numbers[-1]))  # the controller's commit
    numbers += await node.granted()  # a new number replaces what the old one had reached
    assert node.stored() == permit("asked", 4)

    node.refuse("stop")

    assert await node.granted() == []
    node.restart()
    assert await node.granted() == []
    assert numbers == [1, 2, 3, 4]
    assert node.stored() == permit("asked", 4)


@pytest.mark.parametrize("state", authority_dir.FINAL_PERMIT_STATES)
async def test_a_consumed_or_revoked_permit_never_becomes_anything_else(tmp_path, state: str) -> None:
    node = await node_of(tmp_path)
    node.put(authority_dir.PERMIT, permit(state, 3))
    held = node.path(authority_dir.PERMIT).read_bytes()

    assert await node.granted() == []
    node.restart()
    assert await node.granted() == []
    for other in authority_dir.PERMIT_STATES:
        for number in (3, 4):
            if (other, number) != (state, 3):
                with pytest.raises(authority_dir.Refused, match="stays so"):
                    node.put(authority_dir.PERMIT, permit(other, number))
    node.put(authority_dir.PERMIT, permit(state, 3))  # the same again

    assert node.path(authority_dir.PERMIT).read_bytes() == held
    assert node.sent == []


# ---- the permit: absent, a read error, damaged -------------------------------------------------------


async def test_an_absent_permit_is_asked_for(tmp_path) -> None:
    node = await node_of(tmp_path)
    assert not node.path(authority_dir.PERMIT).exists()
    with node.authority.locked() as held:
        assert held.permit(RUN, 1, ID) is None

    assert await node.granted() == [1]


class Failing(FaultingFilesystem):
    """One operation of a reading of `target` fails, each time, with `code`, until `healed`."""

    step: str | None = None
    target = ""
    code = errno.EIO

    def _try(self, step: str, path: str) -> None:
        if (step, path) == (self.step, self.target):
            self.tried.append((step, path))
            raise OSError(self.code, f"no {step}", path)
        super()._try(step, path)


READ_ERRORS = {
    "the_opening": ("open_read", errno.EIO),
    "the_reading_says_not_found": ("read_open", errno.ENOENT),
    "the_close_says_not_found": ("close", errno.ENOENT),
    "the_sync": ("fsync", errno.EIO),
}


@pytest.mark.parametrize("fault", READ_ERRORS)
async def test_a_read_error_decides_nothing_and_is_looked_at_again(tmp_path, fault: str) -> None:
    fs = Failing()
    node = await node_of(tmp_path, fs)
    assert await node.granted() == [1]
    held = node.path(authority_dir.PERMIT).read_bytes()
    fs.step, fs.code = READ_ERRORS[fault]
    fs.target = str(node.path(authority_dir.PERMIT))
    with pytest.raises(UnreadableRecord), node.authority.locked() as locked:
        locked.permit(RUN, 1, ID)

    assert await node.granted() == []
    for _ in range(2):  # once per stop timeout, and not before
        node.clock.advance(STOP_TIMEOUT - 1)
        del fs.tried[:]
        assert await node.launches.start_pending()
        assert fs.tried.count((fs.step, fs.target)) == 0
        node.clock.advance(1)
        assert await node.launches.start_pending()
        assert fs.tried.count((fs.step, fs.target)) == 1
    assert node.path(authority_dir.PERMIT).read_bytes() == held
    assert len(node.sent) == 1

    fs.step = None
    node.clock.advance(STOP_TIMEOUT)
    assert await node.launches.start_pending()

    assert [request["number"] for request in node.sent] == [1, 2]


async def test_a_grant_ends_the_wait_for_the_next_look(tmp_path) -> None:
    fs = Failing()
    node = await node_of(tmp_path, fs)
    assert await node.granted() == [1]
    fs.step, fs.target = "open_read", str(node.path(authority_dir.PERMIT))
    assert await node.granted() == []
    fs.step = None

    assert await node.granted() == [2]
    node.clock.advance(STOP_TIMEOUT)
    assert await node.launches.start_pending()

    assert [request["number"] for request in node.sent] == [1, 2]


DAMAGED = {
    "cut": lambda: codec.canonical_dumps(permit("asked"))[:-2],
    "empty": lambda: b"",
    "another_assignment_s": lambda: codec.canonical_dumps(permit("asked", assignment="a-9")),
    "another_run_s": lambda: codec.canonical_dumps(permit("asked", run="run-9")),
    "another_epoch_s": lambda: codec.canonical_dumps(permit("asked", epoch=2)),
    "a_newer_field": lambda: codec.canonical_dumps(permit("asked", since="tomorrow")),
    "a_newer_state": lambda: codec.canonical_dumps(permit("parked")),
}


@pytest.mark.parametrize("damage", DAMAGED)
async def test_a_damaged_permit_counts_as_consumed_and_stays(tmp_path, damage: str) -> None:
    node = await node_of(tmp_path)
    assert await node.granted() == [1]
    content = DAMAGED[damage]()
    node.path(authority_dir.PERMIT).write_bytes(content)

    with node.authority.locked() as held:
        assert held.permit(RUN, 1, ID) == authority_dir.DAMAGED_PERMIT
    assert await node.granted() == []
    node.clock.advance(10 * STOP_TIMEOUT)  # unlike a read error it is not looked at again
    assert node.clock.next_deadline() is None
    for state in authority_dir.PERMIT_STATES:
        with pytest.raises(UnreadableRecord):
            node.put(authority_dir.PERMIT, permit(state, 2))
    node.restart()
    assert await node.granted() == []

    assert node.path(authority_dir.PERMIT).read_bytes() == content
    assert len(node.sent) == 1


# ---- the other files -----------------------------------------------------------------------------------

# kind -> a record of it that bars no start of the assignment
OTHERS = {
    "refusal": (authority_dir.REFUSAL, manifests.refusal("stop")),
    "fence": (authority_dir.FENCE, {"run": RUN, "epoch": 1}),
    "retirement": (authority_dir.RETIREMENT, {"reason": "removed", "stops": []}),
    "assignment": (authority_dir.ASSIGNMENT, manifests.assignment_frame(1)),
    "floor": (authority_dir.FLOOR, {"run": RUN, "floor": 1}),
}


def other_path(node: Node, name: str) -> Path:
    kind, record = OTHERS[name]
    return Path(node.authority.path_of(kind, record))


def broken(node: Node, name: str, how: str) -> bytes:
    """The file of `name` made unreadable; what it holds from now on."""
    kind, record = OTHERS[name]
    path = other_path(node, name)
    if name != "assignment":  # that one is stored already
        if name == "refusal":
            node.refuse(record["kind"])
        else:
            node.put(kind, record)
    if how == "damaged":
        path.write_bytes(path.read_bytes()[:-2])
    else:
        node.fs.step, node.fs.target = "open_read", str(path)
    return path.read_bytes()


@pytest.mark.parametrize("how", ["damaged", "a_read_error"])
@pytest.mark.parametrize("name", OTHERS)
async def test_a_file_that_cannot_be_read_bars_the_request_and_stays(tmp_path, name: str, how: str) -> None:
    node = await node_of(tmp_path, Failing())
    content = broken(node, name, how)

    assert await node.granted() == []
    node.restart()
    assert await node.granted() == []

    node.fs.step = None
    assert other_path(node, name).read_bytes() == content
    assert (node.sent, node.stored()) == ([], None)


@pytest.mark.parametrize("how", ["damaged", "a_read_error"])
@pytest.mark.parametrize("name", [one for one in OTHERS if one != "floor"])
async def test_a_file_that_cannot_be_read_bars_the_acceptance(tmp_path, name: str, how: str) -> None:
    node = await node_of(tmp_path, Failing())
    content = broken(node, name, how)
    stored = files(node.authority)

    for assigned in (manifests.assignment_frame(1), manifests.assignment_frame(1, epoch=2, assignment="a-2")):
        with pytest.raises(UnreadableRecord), node.authority.locked() as held:
            held.assign(assigned)

    node.fs.step = None
    assert files(node.authority) == stored
    assert other_path(node, name).read_bytes() == content


@pytest.mark.parametrize("how", ["damaged", "a_read_error"])
@pytest.mark.parametrize("name", [one for one in OTHERS if one not in ("refusal", "retirement", "floor")])
async def test_a_file_that_cannot_be_read_is_not_overwritten_by_a_write(tmp_path, name: str, how: str) -> None:
    node = await node_of(tmp_path, Failing())
    content = broken(node, name, how)
    kind, record = OTHERS[name]

    with pytest.raises(UnreadableRecord):
        node.put(kind, record)

    node.fs.step = None
    assert other_path(node, name).read_bytes() == content


@pytest.mark.parametrize("how", ["damaged", "a_read_error"])
async def test_a_floor_that_cannot_be_read_is_not_overwritten(tmp_path, how: str) -> None:
    node = await node_of(tmp_path, Failing())
    content = broken(node, "floor", how)

    with pytest.raises(UnreadableRecord):
        node.authority.raise_floor(RUN, 7)

    node.fs.step = None
    assert other_path(node, "floor").read_bytes() == content


# what can go wrong at the name of a refusal: each operation of its reading, and the look at it
REFUSAL_ERRORS = {"the_look": ("lstat", errno.EIO), **READ_ERRORS}


@pytest.mark.parametrize("how", ["damaged", *REFUSAL_ERRORS])
async def test_a_refusal_given_again_is_stored_beside_one_that_cannot_be_read(tmp_path, how: str) -> None:
    node = await node_of(tmp_path, Failing())
    first = node.refuse("abort")
    content = first.read_bytes()
    if how == "damaged":
        content = content[:-2]
        first.write_bytes(content)
    else:
        node.fs.step, node.fs.code = REFUSAL_ERRORS[how]
        node.fs.target = str(first)

    beside = node.refuse("abort")

    assert beside.name == first.name.replace(".json", ".1.json")
    assert codec.decode(beside.read_bytes()) == manifests.refusal("abort")
    assert node.refuse("abort") == beside  # given once more, it is there
    assert first.read_bytes() == content
    assert sorted(path.name for path in first.parent.iterdir()) == sorted([first.name, beside.name])
    assert await node.granted() == []


async def test_a_refusal_is_stored_beside_a_name_whose_look_fails_with_nothing_there(tmp_path) -> None:
    node = await node_of(tmp_path, Failing())
    first = node.path(authority_dir.REFUSAL)
    node.fs.step, node.fs.target = "lstat", str(first)

    beside = node.refuse("abort")

    assert [path.name for path in first.parent.iterdir()] == [beside.name] != [first.name]
    assert await node.granted() == []
    node.fs.step = None
    assert await node.granted() == []


@pytest.mark.parametrize("there", [0, 1, 40], ids=["nothing_there", "one_there", "forty_there"])
@pytest.mark.parametrize("step", ["lstat", "open_read"])
async def test_a_refusal_is_stored_whatever_number_of_names_cannot_be_looked_at(tmp_path, step: str, there: int) -> None:
    node = await node_of(tmp_path, Failing())
    first = node.path(authority_dir.REFUSAL)
    stem = str(first).removesuffix(".json")
    if there:
        node.refuse("abort")
    for n in range(1, there):
        Path(f"{stem}.{n}.json").write_bytes(first.read_bytes())
    before = {path.name: path.read_bytes() for path in first.parent.iterdir()} if there else {}
    node.fs.failing = lambda at, path: at == step and path.startswith(stem)

    given = [node.refuse("abort") for _ in range(3)]

    after = {path.name: path.read_bytes() for path in first.parent.iterdir()}
    assert {name: after[name] for name in before} == before
    assert not {path.name for path in given} & before.keys()
    assert all(codec.decode(path.read_bytes()) == manifests.refusal("abort") for path in given)
    assert await node.granted() == []
    node.fs.failing = lambda at, path: False
    with node.authority.locked() as held:  # each of them is one of this assignment's, whatever its number
        assert held.refusals(RUN, ID) == [manifests.refusal("abort")] * len(after)
    assert await node.granted() == []


# ---- a refusal is published where nothing is ----------------------------------------------------------


def contents(directory: Path) -> dict[str, object]:
    """What is at each name of `directory`: of a link where it points, of a file its bytes."""
    return {
        path.name: os.readlink(path) if path.is_symlink() else None if path.is_dir() else path.read_bytes()
        for path in directory.iterdir()
    }


def given(kind: str) -> bytes:
    return codec.canonical_dumps(manifests.refusal(kind))


# what may have the names that a refusal comes to: each is something that publication must leave
OCCUPIED = {
    "another_refusal": lambda path: path.write_bytes(given("stop")),
    "a_damaged_one": lambda path: path.write_bytes(given("abort")[:-2]),
    "an_empty_file": lambda path: path.write_bytes(b""),
    "a_directory": lambda path: path.mkdir(),
    "a_link_to_nowhere": lambda path: path.symlink_to(path.parent / "nowhere"),
}


@pytest.mark.parametrize("occupant", OCCUPIED)
@pytest.mark.parametrize("failed", ["lstat", "open_read"])
async def test_after_failed_looks_a_refusal_takes_no_occupied_name(tmp_path, failed: str, occupant: str) -> None:
    node = await node_of(tmp_path, Failing())
    first = node.refuse("abort")
    stem = str(first).removesuffix(".json")
    # every name that is looked at, and the first ones that are published at without a look
    for n in range(1, authority_dir.FAILED_LOOKS + 4):
        OCCUPIED[occupant](Path(f"{stem}.{n}.json"))
    with node.authority.locked() as held:
        held.raise_fence(RUN, 1)
    fence = node.path(authority_dir.FENCE).read_bytes()
    before = contents(first.parent)
    node.fs.failing = lambda at, path: at == failed and path.startswith(stem)

    stored = node.refuse("verdict")

    after = contents(first.parent)
    assert after.pop(stored.name) == given("verdict") and stored.name not in before
    assert after == before  # the first refusal among them, and no temporary file
    assert node.path(authority_dir.FENCE).read_bytes() == fence
    assert await node.granted() == []
    assert (node.sent, node.stored()) == ([], None)
    node.fs.failing = lambda at, path: False
    assert await node.granted() == []


async def test_a_refusal_published_past_failed_looks_is_durable(tmp_path) -> None:
    class Lossy(FaultingFilesystem, PowerLossFilesystem):
        pass

    (tmp_path / "root").mkdir()
    fs = Lossy(tmp_path / "root")
    node = await node_of(tmp_path / "root", fs)
    first = node.refuse("abort")
    stem = str(first).removesuffix(".json")
    occupied = [Path(f"{stem}.{n}.json") for n in range(1, authority_dir.FAILED_LOOKS + 2)]
    for path in occupied:
        assert write_new_record(path, manifests.refusal("stop"), fs)
    fs.failing = lambda at, path: at == "lstat" and path.startswith(stem)

    stored = node.refuse("verdict")

    fs.failing = lambda at, path: False
    fs.power_loss()
    assert stored not in occupied and (first.read_bytes(), stored.read_bytes()) == (given("abort"), given("verdict"))
    assert {path.read_bytes() for path in occupied} == {given("stop")}
    node.restart()
    assert await node.granted() == []


class Taken(RecordingFilesystem):
    """A name of `names` gets `content` after it was looked at and before the publication there, which
    must be made under the authority lock."""

    def __init__(self, lock_path: str, names: list[str], content: bytes) -> None:
        super().__init__()
        self.lock_path, self.names, self.content = lock_path, names, content
        self.published: list[str] = []

    def rename_new(self, source: str, target: str) -> None:
        assert try_lock_file(self.lock_path) is None, "a publication without the authority lock"
        self.published.append(target)
        if target in self.names:
            Path(target).write_bytes(self.content)
        super().rename_new(source, target)


@pytest.mark.parametrize("taken", [1, 3])
async def test_a_name_that_the_publication_finds_taken_is_left_and_the_next_one_tried(tmp_path, taken: int) -> None:
    node = await node_of(tmp_path)
    first = node.path(authority_dir.REFUSAL)
    stem = str(first).removesuffix(".json")
    names = [str(first), *(f"{stem}.{n}.json" for n in range(1, taken))]
    fs = Taken(os.path.join(node.authority.path, authority_dir.LOCK_FILE), names, given("stop"))
    node.authority = AuthorityDir(node.authority.run_root, fs=fs)

    stored = node.refuse("abort")

    assert fs.published == [*names, str(stored)] == [*names, f"{stem}.{taken}.json"]
    assert contents(first.parent) == {
        **{Path(name).name: given("stop") for name in names}, stored.name: given("abort")
    }
    assert await node.granted() == []


# a step of a publication that fails with what would say "taken" of the naming, or with another error of it
NOT_COLLISIONS = [
    ("create_temp", errno.EEXIST), ("write", errno.EEXIST), ("fsync", errno.EEXIST), ("fsync_dir", errno.EEXIST),
    ("rename_new", errno.EIO), ("rename_new", errno.EACCES), ("rename_new", errno.EINVAL),
    ("rename_new", errno.ENOSYS), ("rename_new", errno.ENOSPC),
]


@pytest.mark.parametrize(("step", "code"), NOT_COLLISIONS, ids=[f"{s}-{errno.errorcode[c]}" for s, c in NOT_COLLISIONS])
async def test_no_other_failure_of_a_publication_is_taken_for_a_collision(tmp_path, step: str, code: int) -> None:
    class Once(RecordingFilesystem):
        failed = 0
        refusal: str | None = None  # the start of the name of each file that a refusal is written to

        def fail(self, at: str, path: str) -> None:
            if self.refusal and at == step and os.path.basename(path).lstrip(".").startswith(self.refusal):
                self.failed += 1
                assert self.failed < 3, "the failed write was tried at name after name"
                raise OSError(code, f"no {step}", path)

        def create_temp(self, directory: str, name: str) -> tuple[int, str]:
            self.fail("create_temp", name)
            return super().create_temp(directory, name)

        def write(self, fd: int, data: bytes) -> None:
            self.fail("write", self._open[fd])
            super().write(fd, data)

        def fsync(self, fd: int) -> None:
            if os.path.basename(self._open[fd]).startswith("."):  # of the temporary file: a reading syncs too
                self.fail("fsync", self._open[fd])
            super().fsync(fd)

        def rename_new(self, source: str, target: str) -> None:
            self.fail("rename_new", target)
            super().rename_new(source, target)

        def fsync_dir(self, directory: str) -> None:
            if self.refusal and any(op.op == "rename_new" for op in self.ops):
                self.fail("fsync_dir", self.refusal)
            super().fsync_dir(directory)

    fs = Once()
    node = await node_of(tmp_path, fs)
    first = node.refuse("abort")
    original = first.read_bytes()
    del fs.ops[:]
    fs.refusal = first.name.removesuffix(".json")

    with pytest.raises(OSError, match=f"no {step}"):
        node.refuse("stop")

    assert fs.failed == 1
    assert first.read_bytes() == original
    named = {first.name: original}
    if step == "fsync_dir":  # it has its name, and was not said to be stored
        named[first.name.replace(".json", ".1.json")] = given("stop")
    assert contents(first.parent) == named
    assert await node.granted() == []


async def test_no_write_replaces_a_refusal(tmp_path) -> None:
    node = await node_of(tmp_path)
    node.refuse("stop")
    stored = files(node.authority)

    for kind in ("abort", "stop"):
        with pytest.raises(RuntimeError, match="replaces nothing"):
            node.put(authority_dir.REFUSAL, manifests.refusal(kind))

    assert files(node.authority) == stored


@pytest.mark.parametrize("fault", [("lstat", errno.EIO), ("open_read", errno.EIO), ("open_read", errno.EACCES)])
@pytest.mark.parametrize("other", [False, True], ids=["an_empty_directory", "another_refusal_in_it"])
async def test_the_first_refusal_is_looked_at_by_its_name_whatever_the_listing_says(
    tmp_path, fault: tuple[str, int], other: bool
) -> None:
    node = await node_of(tmp_path, Failing())
    first = node.path(authority_dir.REFUSAL)
    with node.authority.locked() as held:  # the directory is there, and its listing does not hold the file
        held.refuse(manifests.refusal("stop", assignment="a-0"))
    if not other:
        for path in first.parent.iterdir():
            path.unlink()
    (node.fs.step, node.fs.code), node.fs.target = fault, str(first)
    del node.fs.tried[:]

    assert await node.granted() == []
    for assigned in (manifests.assignment_frame(1), manifests.assignment_frame(1, epoch=2, assignment=ID)):
        with pytest.raises(UnreadableRecord), node.authority.locked() as held:
            held.assign(assigned)

    assert node.fs.tried.count((node.fs.step, str(first))) == 3
    assert (node.sent, node.stored()) == ([], None)
    node.fs.step = None
    assert await node.granted() == [1]  # it was really absent


class Omitting(Filesystem):
    """Every listing lacks `victim`, one under the lock too."""

    victim = ""

    def list_dir(self, directory: str) -> list[str]:
        return [name for name in super().list_dir(directory) if os.path.join(directory, name) != self.victim]


@pytest.mark.parametrize("kind", authority_dir.REFUSAL_KINDS)
async def test_a_first_refusal_that_no_listing_holds_bars(tmp_path, kind: str) -> None:
    node = await node_of(tmp_path, Omitting())
    node.fs.victim = str(node.refuse(kind))

    assert await node.granted() == []

    with node.authority.locked() as held:
        assert held.listed(authority_dir.REFUSAL, RUN) == []
        assert held.refusals(RUN, ID) == [manifests.refusal(kind)]
        assert held.bar(RUN, 1, ID) == "refusal"


async def test_refusals_of_other_kinds_stand_side_by_side(tmp_path) -> None:
    node = await node_of(tmp_path)

    paths = [node.refuse(kind) for kind in ("stop", "abort", "verdict", "stop")]

    assert paths[0] == paths[3] and len(set(paths)) == 3
    with node.authority.locked() as held:
        assert sorted(one["kind"] for one in held.refusals(RUN, ID)) == ["abort", "stop", "verdict"]
        assert held.refusals(RUN, "a-2") == []


@pytest.mark.parametrize(("kind", "fence"), [("verdict", 1), ("abort", 1), ("stop", 0)])
async def test_a_verdict_and_an_abort_raise_the_fence(tmp_path, kind: str, fence: int) -> None:
    node = await node_of(tmp_path)

    node.refuse(kind)

    with node.authority.locked() as held:
        assert held.fence(RUN) == fence


# what is there and bars, each on its own
BARS = {
    "retirement": lambda node: node.retire(),
    "refusal": lambda node: node.refuse("stop"),
    "fence": lambda node: node.put(authority_dir.FENCE, {"run": RUN, "epoch": 1}),
    "floor": lambda node: node.put(authority_dir.FLOOR, {"run": RUN, "floor": 2}),
}


@pytest.mark.parametrize("name", BARS)
async def test_what_bars_a_start_bars_the_request(tmp_path, name: str) -> None:
    node = await node_of(tmp_path)
    BARS[name](node)

    assert await node.granted() == []

    assert node.stored() is None
    with node.authority.locked() as held:
        assert held.bar(RUN, 1, ID) == name


async def test_a_floor_at_the_epoch_and_a_fence_below_it_bar_nothing(tmp_path) -> None:
    node = await node_of(tmp_path)
    node.put(authority_dir.FLOOR, {"run": RUN, "floor": 1})

    assert await node.granted() == [1]


async def test_an_assignment_that_is_not_stored_is_not_asked_for(tmp_path) -> None:
    node = await node_of(tmp_path)

    assert await node.records.number_request(RUN, "a-9") is None


@pytest.mark.parametrize("barred", ["retirement", "refusal"])
async def test_a_refused_assignment_and_a_retired_installation_take_no_new_one(tmp_path, barred: str) -> None:
    authority = authority_of(tmp_path)
    assigned = manifests.assignment_frame(1)
    with authority.locked() as held:
        if barred == "retirement":
            held.retire({"reason": "removed", "stops": []})
        else:
            held.refuse(manifests.refusal("stop"))
        stored = files(authority)
        with pytest.raises(authority_dir.Refused, match="retired" if barred == "retirement" else "was refused"):
            held.assign(assigned)

    assert files(authority) == stored


# ---- a listing that misses a file ------------------------------------------------------------------


class Replacing(Filesystem):
    """A listing taken beside a replacement of a file of `victims` misses it. A replacement can be under
    way only while nobody holds the authority lock, since every writer of such a file takes it."""

    def __init__(self, authority_path: str, *victims: Path) -> None:
        self.lock_path = os.path.join(authority_path, authority_dir.LOCK_FILE)
        self.victims = {str(victim) for victim in victims}
        self.missed = 0

    def list_dir(self, directory: str) -> list[str]:
        names = super().list_dir(directory)
        free = try_lock_file(self.lock_path)
        if free is None:
            return names
        free.release()
        kept = [name for name in names if os.path.join(directory, name) not in self.victims]
        self.missed += len(names) - len(kept)
        return kept


def left_out_permit(node: Node) -> Path:
    node.put(authority_dir.PERMIT, permit("consumed"))
    return node.path(authority_dir.PERMIT)


def left_out_refusal(node: Node) -> Path:
    return node.refuse("abort")


def left_out_beside(node: Node) -> Path:
    first = node.refuse("abort")
    first.write_bytes(first.read_bytes()[:-2])
    beside = node.refuse("abort")
    first.unlink()  # the operator takes the damaged file away: the one beside it is what bars
    return beside


LEFT_OUT = {"permit": left_out_permit, "refusal": left_out_refusal, "refusal_beside": left_out_beside}


@pytest.mark.parametrize("left_out", LEFT_OUT)
async def test_no_request_follows_from_a_file_that_a_listing_misses(tmp_path, left_out: str) -> None:
    node = await node_of(tmp_path)
    victim = LEFT_OUT[left_out](node)
    stored = node.stored()
    seen = Replacing(node.authority.path, victim)
    # the omission is real: a listing without the lock does not hold the file
    assert victim.name not in seen.list_dir(str(victim.parent))
    assert seen.missed == 1
    node.fs, node.authority = seen, AuthorityDir(node.authority.run_root, fs=seen)
    node.restart()

    assert await node.granted() == []

    assert node.stored() == stored and seen.missed == 1  # no listing of the request was beside a writer


class Listing(Filesystem):
    """Runs `beside` once, inside the first listing of `directory`."""

    def __init__(self, directory: str, beside) -> None:
        self.directory, self.beside = directory, beside

    def list_dir(self, directory: str) -> list[str]:
        if directory == self.directory and self.beside is not None:
            beside, self.beside = self.beside, None
            beside()
        return super().list_dir(directory)


class Waiting(Filesystem):
    """Says in `settled` that the lock is held and waited for."""

    def __init__(self) -> None:
        self.settled = threading.Event()
        self.waited = False

    def lock_file(self, path: str):
        free = try_lock_file(path)
        if free is None:
            self.waited = True
            self.settled.set()
            return wait_lock_file(path)
        return free


def beside(run_root: str, write) -> tuple[threading.Thread, Waiting]:
    """Start `write(authority)` in a thread of its own, and wait until it is done or waits for the lock."""
    fs = Waiting()

    def writing() -> None:
        try:
            write(AuthorityDir(run_root, fs=fs))
        finally:
            fs.settled.set()

    thread = threading.Thread(target=writing, daemon=True)
    thread.start()
    assert fs.settled.wait(scaled(10))
    return thread, fs


async def test_during_a_listing_a_writer_of_the_directory_waits_and_one_of_the_floor_goes_on(tmp_path) -> None:
    node = await node_of(tmp_path)
    node.refuse("stop")
    refusals = node.path(authority_dir.REFUSAL).parent
    others = []

    def during_the_listing() -> None:
        def refuse(authority: AuthorityDir) -> None:
            with authority.locked() as held:
                held.refuse(manifests.refusal("abort"))

        others.append(beside(node.authority.run_root, refuse))
        others.append(beside(node.authority.run_root, lambda authority: authority.raise_floor(RUN, 5)))
        assert len(list(refusals.iterdir())) == 1 and node.authority.floor(RUN) == 5

    listing = AuthorityDir(node.authority.run_root, fs=Listing(str(refusals), during_the_listing))
    with listing.locked() as held:
        assert len(held.refusals(RUN, ID)) == 1
    for thread, _ in others:
        thread.join(scaled(10))

    assert [(thread.is_alive(), fs.waited) for thread, fs in others] == [(False, True), (False, False)]
    assert len(list(refusals.iterdir())) == 2


# ---- the lock --------------------------------------------------------------------------------------


class Writing(Filesystem):
    """Runs `beside` once, when the replacement of `target` begins: after all that decided it."""

    def __init__(self, target: str, beside) -> None:
        self.target, self.beside = target, beside

    def create_temp(self, directory: str, name: str) -> tuple[int, str]:
        if os.path.join(directory, name) == self.target and self.beside is not None:
            beside, self.beside = self.beside, None
            beside()
        return super().create_temp(directory, name)


def consume(number: int):
    """The launcher's last step for the request `number`: under the lock, only of the permit that is still
    that request's."""

    def write(authority: AuthorityDir) -> None:
        with authority.locked() as held:
            there = held.permit(RUN, 1, ID)
            if there is not None and there.number == number:
                held.write(authority_dir.PERMIT, permit("consumed", number))

    return write


async def test_a_permit_that_is_consumed_at_the_moment_of_a_new_request_is_not_overwritten(tmp_path) -> None:
    node = await node_of(tmp_path)
    node.put(authority_dir.PERMIT, permit("committed", 1))
    others = []
    fs = Writing(
        str(node.path(authority_dir.PERMIT)),
        lambda: others.append(beside(node.authority.run_root, consume(1))),
    )
    node.fs, node.authority = fs, AuthorityDir(node.authority.run_root, fs=fs)
    node.restart()

    assert await node.granted() == [2]
    [(thread, waiting)] = others
    thread.join(scaled(10))

    assert not thread.is_alive() and waiting.waited
    assert node.stored() == permit("asked", 2)  # it found another request's permit, and consumed nothing
