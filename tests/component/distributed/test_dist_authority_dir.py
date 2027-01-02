"""The authority directory of a node and its fence (PRD P.6, P.5.4; C.5 as the worker alone shows it).

``<run root>/.launcher/authority/`` holds what the worker and the launcher both decide by. An assignment
is stored there in one write that raises its run's fence, and the worker stores it there before its own
record. No process of the product does so yet. The faults of each step are in
``test_dist_authority_dir_faults.py``.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import stat
import threading
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.launcher import server
from ralphd.dist.launcher.launcher import Launcher
from ralphd.dist.lock import try_lock_file, wait_lock_file
from ralphd.dist.protocol import authority_dir, codec, frames, private, upgrade
from ralphd.dist.protocol.authority_dir import AuthorityDir
from ralphd.dist.protocol.durable import REAL, Filesystem, UnreadableRecord
from ralphd.dist.worker import start as worker_start
from ralphd.dist.worker.records import WorkerRecords
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.faults import FaultingFilesystem
from ralphd.testing.distfake.fs import RecordingFilesystem
from tests.component.distributed.test_dist_admin import short  # noqa: F401 - fixture
from tests.component.distributed.test_dist_binding import Welcomed
from tests.component.distributed.test_dist_guards_closed import Processes
from tests.event_wait import scaled

pytestmark = pytest.mark.component

RUN = "run-1"

RECORDS = {
    "assignment": (authority_dir.ASSIGNMENT, manifests.assignment_frame(1)),
    "permit": (
        authority_dir.PERMIT,
        {"run": RUN, "epoch": 1, "assignment": "a-1", "number": 3, "state": "revoked", "reason": "abort"},
    ),
    "refusal": (authority_dir.REFUSAL, manifests.refusal("abort")),
    "fence": (authority_dir.FENCE, {"run": RUN, "epoch": 4}),
    "floor": (authority_dir.FLOOR, {"run": RUN, "floor": 2}),
    "retirement": (
        authority_dir.RETIREMENT, {"reason": "removed", "stops": [{"run": RUN, "epoch": 1, "assignment": "a-1"}]},
    ),
}


def frame(epoch: int, assignment: str | None = None, run: int = 1) -> dict:
    return manifests.assignment_frame(run, epoch=epoch, assignment=assignment or f"a-{epoch}")


def authority_of(tmp_path: Path, fs: Filesystem = REAL) -> AuthorityDir:
    (tmp_path / "runs").mkdir(mode=0o700, exist_ok=True)
    return AuthorityDir(tmp_path / "runs", fs=fs)


def assign(authority: AuthorityDir, assigned: dict) -> None:
    with authority.locked() as held:
        held.assign(assigned)


def fence(authority: AuthorityDir, run: str = RUN) -> int:
    with authority.locked() as held:
        return held.fence(run)


def names_of(record: dict, kind: authority_dir.Kind) -> dict:
    return {name: record[name] for name in kind.names}


def put(authority: AuthorityDir, kind: authority_dir.Kind, record: dict) -> None:
    if kind == authority_dir.FLOOR:  # under its run's lock, not the authority lock
        authority.raise_floor(record["run"], record["floor"])
        return
    with authority.locked() as held:
        if kind == authority_dir.REFUSAL:  # never replaced
            held.refuse(record)
        elif kind == authority_dir.RETIREMENT:  # nor this one
            held.retire(record)
        else:
            held.write(kind, record)


def files(authority: AuthorityDir) -> dict[str, bytes]:
    root = Path(authority.path)
    return {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()}


# ---- where it is and what it holds ---------------------------------------------------------------


@pytest.mark.parametrize("name", RECORDS)
def test_each_kind_of_file_is_kept_closed_under_the_launchers_directory(tmp_path, name: str) -> None:
    kind, record = RECORDS[name]
    authority = authority_of(tmp_path)
    previous = os.umask(0)
    try:
        put(authority, kind, record)
    finally:
        os.umask(previous)

    path = Path(authority.path_of(kind, record))
    assert path.is_relative_to(tmp_path / "runs" / ".launcher" / "authority")
    assert path.read_bytes() == codec.canonical_dumps(record)
    assert authority.read(kind, **names_of(record, kind)) == record
    for made in Path(authority.path).rglob("*"):
        assert stat.S_IMODE(made.lstat().st_mode) == (0o700 if made.is_dir() else 0o600), made


@pytest.mark.parametrize("name", RECORDS)
def test_what_a_kind_refuses_is_neither_written_nor_read(tmp_path, name: str) -> None:
    kind, record = RECORDS[name]
    authority = authority_of(tmp_path)

    refused = {**record, "floor": 0} if kind == authority_dir.FLOOR else {**record, "more": 1}

    with pytest.raises(codec.CodecError):
        put(authority, kind, refused)
    assert [one for one in files(authority) if one != authority_dir.LOCK_FILE] == []

    put(authority, kind, record)
    path = Path(authority.path_of(kind, record))
    for damaged in (path.read_bytes()[:-2], codec.canonical_dumps({**record, "more": 1}), b""):
        path.write_bytes(damaged)
        with pytest.raises(UnreadableRecord):
            authority.read(kind, **names_of(record, kind))
        assert path.read_bytes() == damaged


@pytest.mark.parametrize("name", [one for one in RECORDS if one != "retirement"])
def test_a_file_that_says_other_names_than_its_place_is_damaged(tmp_path, name: str) -> None:
    kind, record = RECORDS[name]
    authority = authority_of(tmp_path)
    put(authority, kind, record)
    other = {**record, "run": "run-2", "assignment": "a-9"}
    other = {member: other[member] for member in record}
    if "binding" in record:  # of the same command, which the record's names are
        other["binding"] = {**record["binding"], "run": "run-2", "assignment": "a-9"}

    path = Path(authority.path_of(kind, record))
    path.write_bytes(codec.canonical_dumps(other))

    with pytest.raises(UnreadableRecord, match="misnamed"):
        authority.read(kind, **names_of(record, kind))


def test_a_floor_and_a_fence_only_rise(tmp_path) -> None:
    authority = authority_of(tmp_path)
    assert (authority.floor(RUN), fence(authority)) == (None, 0)

    for epoch in (3, 2, 3):
        authority.raise_floor(RUN, epoch)
        with authority.locked() as held:
            held.raise_fence(RUN, epoch)
        assert (authority.floor(RUN), fence(authority)) == (3, 3)


def test_nothing_is_done_with_the_lock_once_it_is_given_back(tmp_path) -> None:
    authority = authority_of(tmp_path)
    lock = os.path.join(authority.path, authority_dir.LOCK_FILE)

    with authority.locked() as held:
        assert try_lock_file(lock) is None
        with pytest.raises(RuntimeError, match="its run's lock"):
            held.write(authority_dir.FLOOR, {"run": RUN, "floor": 1})

    taken = try_lock_file(lock)
    assert taken is not None
    taken.release()
    with pytest.raises(RuntimeError, match="not held"):
        held.fence(RUN)
    with pytest.raises(RuntimeError, match="not held"):
        held.assign(frame(1))


def test_the_authority_lock_is_waited_for(tmp_path) -> None:
    authority = authority_of(tmp_path)
    got: list[str] = []

    def second() -> None:
        with authority.locked():
            got.append("second")

    other = threading.Thread(target=second, daemon=True)
    with authority.locked():
        other.start()
        got.append("first gives it back")
    other.join(scaled(10))

    assert not other.is_alive() and got == ["first gives it back", "second"]
    wait_lock_file(os.path.join(authority.path, authority_dir.LOCK_FILE)).release()


# ---- the assignment and the fence ----------------------------------------------------------------


def test_an_assignment_is_one_write_that_raises_the_fence(tmp_path) -> None:
    fs = RecordingFilesystem()
    authority = authority_of(tmp_path, fs)
    assign(authority, frame(1))
    del fs.ops[:]

    assign(authority, frame(4))

    stored = authority.path_of(authority_dir.ASSIGNMENT, frame(4))
    assert [op.target for op in fs.ops if op.op == "rename"] == [stored]
    assert fence(authority) == 3


def test_the_lock_is_held_from_the_check_until_the_write_is_durable(tmp_path) -> None:
    fs = RecordingFilesystem()
    authority = authority_of(tmp_path, fs)
    assign(authority, frame(1))
    del fs.ops[:]

    assign(authority, frame(2))

    done = [(op.op, op.path) for op in fs.ops]
    stored = authority.path_of(authority_dir.ASSIGNMENT, frame(2))
    taken = done.index(("lock_file", os.path.join(authority.path, authority_dir.LOCK_FILE)))
    [renamed] = [at for at, op in enumerate(fs.ops) if op.op == "rename"]
    synced = done.index(("fsync_dir", os.path.dirname(stored)), renamed)
    [given] = [at for at, (op, _) in enumerate(done) if op == "unlock"]
    assert taken < done.index(("fsync", authority.path_of(authority_dir.ASSIGNMENT, frame(1)))) < renamed
    assert renamed < synced < given == len(done) - 1


@pytest.mark.parametrize("epoch", [1, 3], ids=["below_the_fence", "at_the_fence"])
def test_an_epoch_at_or_below_the_fence_is_refused(tmp_path, epoch: int) -> None:
    authority = authority_of(tmp_path)
    assign(authority, frame(4))
    stored = files(authority)

    with pytest.raises(authority_dir.Refused, match="its fence is 3"):
        assign(authority, frame(epoch))

    assert files(authority) == stored


def test_a_fence_that_a_verdict_stored_bars_an_assignment_never_got(tmp_path) -> None:
    authority = authority_of(tmp_path)
    with authority.locked() as held:
        held.raise_fence(RUN, 2)

    with pytest.raises(authority_dir.Refused, match="its fence is 2"):
        assign(authority, frame(2))
    assign(authority, frame(3))
    assert fence(authority) == 2


def test_a_stored_assignment_is_answered_again_and_not_changed(tmp_path) -> None:
    authority = authority_of(tmp_path)
    assign(authority, frame(1))
    assign(authority, frame(2))
    stored = files(authority)

    assign(authority, frame(1))  # settled since, and known: recorded once
    assign(authority, frame(2))
    with pytest.raises(authority_dir.Refused, match="stored otherwise"):
        assign(authority, {**frame(2), "epoch": 5})

    assert files(authority) == stored


def test_the_fence_of_a_run_is_that_run_s_alone(tmp_path) -> None:
    authority = authority_of(tmp_path)
    assign(authority, frame(5))
    assign(authority, frame(1, "b-1", run=2))

    assert (fence(authority), fence(authority, "run-2")) == (4, 0)


@pytest.mark.parametrize("damaged", [authority_dir.ASSIGNMENT, authority_dir.FENCE], ids=["assignment", "fence"])
def test_what_of_a_run_cannot_be_read_bars_its_next_assignment_only(tmp_path, damaged) -> None:
    authority = authority_of(tmp_path)
    assign(authority, frame(1))
    with authority.locked() as held:
        held.raise_fence(RUN, 1)
    path = Path(authority.path_of(damaged, frame(1)))
    path.write_bytes(b"{")

    for assigned in (frame(2), frame(1)):
        with pytest.raises(UnreadableRecord):
            assign(authority, assigned)
    assign(authority, frame(1, "b-1", run=2))

    assert path.read_bytes() == b"{"


# ---- a listing that misses a file ------------------------------------------------------------------


class Replacing(Filesystem):
    """A listing taken beside a replacement of `victim` misses it. A replacement can be under way only
    while nobody holds the authority lock, since every writer of the file takes it."""

    def __init__(self, authority_path: str, victim: str) -> None:
        self.lock_path = os.path.join(authority_path, authority_dir.LOCK_FILE)
        self.victim = victim
        self.missed = 0

    def list_dir(self, directory: str) -> list[str]:
        names = super().list_dir(directory)
        free = try_lock_file(self.lock_path)
        if free is None:
            return names
        free.release()
        if directory != os.path.dirname(self.victim):
            return names
        self.missed += 1
        return [name for name in names if name != os.path.basename(self.victim)]


@pytest.mark.parametrize("left_out", ["assignment", "fence"])
def test_no_acceptance_follows_from_a_file_that_a_listing_misses(tmp_path, left_out: str) -> None:
    authority = authority_of(tmp_path)
    assign(authority, frame(3))  # the fence is 2 by this file
    if left_out == "fence":
        with authority.locked() as held:
            held.raise_fence(RUN, 4)
        record = {"run": RUN, "epoch": 4}
        kind, epoch = authority_dir.FENCE, 4
    else:
        record, kind, epoch = frame(3), authority_dir.ASSIGNMENT, 2
    victim = authority.path_of(kind, record)
    seen = Replacing(authority.path, victim)
    # the omission is real: a listing without the lock does not hold the file
    assert os.path.basename(victim) not in seen.list_dir(os.path.dirname(victim))
    assert seen.missed == 1
    stored = files(authority)

    with pytest.raises(authority_dir.Refused, match="is over"):
        assign(authority_of(tmp_path, seen), frame(epoch, "late"))

    assert files(authority) == stored and seen.missed == 1  # no listing of the acceptance was beside a writer


# ---- the worker alone: C.5 ---------------------------------------------------------------------------


class Fenced(Welcomed):
    """`Welcomed` whose records keep an authority directory."""

    def __init__(self, path: Path, fs: Filesystem | None = None) -> None:
        super().__init__(path, fs)
        self.authority = authority_of(path)
        self.records = WorkerRecords(path / "state", authority=self.authority, **({} if fs is None else {"fs": fs}))
        self.launches = type(self.launches)(
            store=self.records, request=self.request, clock=FakeClock(), delay=lambda n: 1
        )
        self.session = self.link()
        self.number = 0

    async def take(self, epoch: int) -> None:
        self.number += 1
        await self.session.handle(
            frames.encode_frame("assignment", link=1, attempt=1, number=self.number, **frame(epoch)).decode()
        )


EARLIER = ("no_record", "pending", "live", "finished", "never_started")


@pytest.mark.parametrize("earlier", EARLIER)
async def test_a_later_epoch_needs_no_record_of_the_one_before(tmp_path, earlier: str) -> None:
    worker = Fenced(tmp_path)
    await worker.welcome()
    if earlier != "no_record":
        await worker.take(1)
    if earlier == "live":
        await worker.records.mark_live("a-1")
    if earlier == "finished":
        await worker.records.finish("a-1", manifests.completion(1))
    if earlier == "never_started":
        unstarted = {**manifests.completion(1), "evidence": "refused", "outcome": "failed"}
        await worker.records.never_start("a-1", unstarted, "invalid_payload")

    await worker.take(2)

    assert worker.sent == ["accepted"] * worker.number
    assert worker.records.assignment("a-2")["state"] == "pending"
    assert fence(worker.authority) == 1
    assert worker.records.stops_owed(RUN) == (["a-1"] if earlier in ("pending", "live") else [])
    assert worker.records.stops_owed("run-2") == []


async def test_a_running_lower_epoch_is_owed_its_stop_until_its_tuple_is_recorded(tmp_path) -> None:
    worker = Fenced(tmp_path)
    await worker.welcome()
    await worker.take(1)
    await worker.records.mark_live("a-1")
    assert worker.records.stops_owed(RUN) == []

    await worker.take(2)
    assert worker.records.stops_owed(RUN) == ["a-1"]
    await worker.records.finish("a-1", manifests.completion(1))

    assert worker.records.stops_owed(RUN) == []


class NoRecord(FaultingFilesystem):
    """The record of assignment a-2 cannot be written: the process ends after its authority write."""

    def arm(self, state_dir: Path) -> None:
        records = str(state_dir / "assignments") + os.sep
        self.failing = lambda step, path: step == "rename" and path.startswith(records)


async def test_the_stop_is_owed_from_the_authority_write_on(tmp_path) -> None:
    fs = NoRecord()
    worker = Fenced(tmp_path, fs)
    await worker.welcome()
    await worker.take(1)
    await worker.records.mark_live("a-1")
    fs.arm(tmp_path / "state")

    with pytest.raises(OSError):
        await worker.take(2)

    after = WorkerRecords(tmp_path / "state", authority=AuthorityDir(tmp_path / "runs"))
    assert after.assignment("a-2") is None and worker.sent == ["accepted"]
    assert after.stops_owed(RUN) == ["a-1"]


async def test_the_worker_refuses_a_settled_epoch_that_it_has_no_record_of(tmp_path) -> None:
    worker = Fenced(tmp_path)
    await worker.welcome()
    with worker.authority.locked() as held:
        held.raise_fence(RUN, 1)

    with pytest.raises(Exception, match="epoch 1 of run run-1 is over"):
        await worker.take(1)

    assert worker.records.assignments() == [] and worker.sent == []


# ---- the directory is closed ---------------------------------------------------------------------


@contextlib.contextmanager
def open_umask():
    previous = os.umask(0)
    try:
        yield
    finally:
        os.umask(previous)


def authority_path(one: Processes) -> Path:
    return one.root / "worker-runs" / authority_dir.AUTHORITY_DIR


@pytest.mark.parametrize("form", ["start", "--init"])
def test_the_worker_refuses_an_open_authority_directory(short, capsys, monkeypatch, form: str) -> None:  # noqa: F811
    one = Processes(short, monkeypatch)
    assert one.controller("--init") == 0
    assert one.worker("--init") == 0
    directory = authority_path(one)
    directory.chmod(0o750)
    capsys.readouterr()
    before = one.tree()

    if form == "start":
        status = one.worker()
    else:
        status = one.worker("--init", state="fresh-state")

    assert status == worker_start.EXIT_REFUSED
    assert f"worker: {private.NOT_PRIVATE}: {directory} " in capsys.readouterr().err
    assert one.tree() == before and one.served == []


def test_the_launcher_refuses_an_open_authority_directory(short, capsys, monkeypatch) -> None:  # noqa: F811
    one = Processes(short, monkeypatch)
    assert one.launcher() == 0
    directory = one.root / "runs" / authority_dir.AUTHORITY_DIR
    directory.chmod(0o707)
    capsys.readouterr()
    before = one.tree()

    assert one.launcher() == server.EXIT_REFUSED

    assert f"launcher: {private.NOT_PRIVATE}: {directory} " in capsys.readouterr().err
    assert one.tree() == before and one.served == ["launcher"]


def test_init_makes_a_missing_authority_directory_closed(tmp_path) -> None:
    with open_umask():
        worker_start.init_installation(str(tmp_path / "state"), str(tmp_path / "runs"))

    for part in (".launcher", authority_dir.AUTHORITY_DIR):
        assert stat.S_IMODE((tmp_path / "runs" / part).stat().st_mode) == 0o700


def test_init_over_a_launcher_s_run_root_makes_the_missing_directory(tmp_path) -> None:
    launcher = Launcher(run_root=tmp_path / "runs", engine_command=["engine"], launch_timeout=10, clock=FakeClock())
    launcher.open()
    launcher.close()
    shutil.rmtree(tmp_path / "runs" / authority_dir.AUTHORITY_DIR)  # as b1's launcher left it

    with open_umask():
        worker_start.init_installation(str(tmp_path / "state"), str(tmp_path / "runs"))

    assert stat.S_IMODE((tmp_path / "runs" / authority_dir.AUTHORITY_DIR).stat().st_mode) == 0o700


def test_a_launcher_s_start_makes_a_missing_authority_directory_closed(tmp_path) -> None:
    launcher = Launcher(run_root=tmp_path / "runs", engine_command=["engine"], launch_timeout=10, clock=FakeClock())
    launcher.open()
    launcher.close()
    shutil.rmtree(tmp_path / "runs" / authority_dir.AUTHORITY_DIR)

    with open_umask():
        launcher.open()
        launcher.close()

    assert stat.S_IMODE((tmp_path / "runs" / authority_dir.AUTHORITY_DIR).stat().st_mode) == 0o700


@pytest.mark.parametrize("missing", [authority_dir.AUTHORITY_DIR, ".launcher"])
def test_a_worker_s_start_makes_a_missing_authority_directory_closed(short, monkeypatch, missing: str) -> None:  # noqa: F811
    one = Processes(short, monkeypatch)
    assert one.worker("--init") == 0
    shutil.rmtree(one.root / "worker-runs" / missing)
    there: list[bool] = []

    async def serving(worker, config, installation) -> None:
        there.append(authority_path(one).is_dir())

    monkeypatch.setattr(one, "_worker", serving)
    with open_umask():
        assert one.worker() == 0

    assert there == [True]
    for part in (".launcher", authority_dir.AUTHORITY_DIR):
        assert stat.S_IMODE((one.root / "worker-runs" / part).stat().st_mode) == 0o700


async def test_the_serving_worker_makes_a_missing_authority_directory_before_it_dials(tmp_path, monkeypatch) -> None:
    state, runs = tmp_path / "state", tmp_path / "runs"
    identity = worker_start.init_installation(str(state), str(runs))
    authority = runs / authority_dir.AUTHORITY_DIR
    shutil.rmtree(authority)
    there: list[bool] = []

    async def linked(*args, **kwargs) -> None:
        there.append(authority.is_dir())
        raise EOFError

    monkeypatch.setattr(worker_start, "stay_linked", linked)
    worker = worker_start.Worker(clock=FakeClock(), store=WorkerRecords(state))
    config = {
        "node": "node-a", "controller_url": "ws://127.0.0.1:9", "state_dir": str(state), "run_root": str(runs),
        "launcher_socket": str(tmp_path / "l"), "ca_file": None, "heartbeat_interval": 5, "heartbeat_deadline": 15,
        "backoff_base": 1, "backoff_ceiling": 30, "retransmit_interval": 2,
    }
    with pytest.raises(ExceptionGroup):
        await worker_start.serve_forever(worker, config, worker_start.Installation(identity, None, None))

    assert there == [True]


@pytest.mark.parametrize("why", ["undrained", "ca_file", "fsync_dir"])
def test_a_refused_worker_s_start_makes_the_directory_only_after_its_checks(short, capsys, monkeypatch, why: str) -> None:  # noqa: F811
    one = Processes(short, monkeypatch)
    assert one.worker("--init") == 0
    state = one.root / "state"
    shutil.rmtree(authority_path(one))
    config, expected = one.root / "worker.json", worker_start.EXIT_REFUSED
    if why == "undrained":  # b1's, and its assignment is pending
        records = WorkerRecords(state)
        asyncio.run(records.bind(manifests.CATALOGUE, 2))
        asyncio.run(records.accept(frame(1)))
        upgrade.write_mark(str(state / upgrade.STATE_MARK), value=upgrade.B1_FORMAT)
    elif why == "ca_file":
        changed = codec.decode(config.read_bytes()) | {
            "controller_url": "wss://controller.example", "ca_file": str(one.root / "none.pem"),
        }
        config.write_bytes(codec.canonical_dumps(changed))
        expected = worker_start.EXIT_BAD_CONFIG
    else:  # the directory's entry cannot be made durable: nothing is served
        real = Filesystem.fsync_dir

        def failing(self, directory: str) -> None:
            if directory == os.path.dirname(authority_path(one)):
                raise OSError("no fsync_dir")
            real(self, directory)

        monkeypatch.setattr(Filesystem, "fsync_dir", failing)
    capsys.readouterr()

    for _ in range(2):  # the second start finds what the first left
        assert worker_start.main([str(config)]) == expected

        said = capsys.readouterr()
        assert "checked" not in said.out
        reason = {"undrained": upgrade.UNDRAINED, "ca_file": "ca_file cannot be loaded", "fsync_dir": "no fsync_dir"}
        assert reason[why] in said.err
        assert authority_path(one).exists() == (why == "fsync_dir")


def test_an_init_that_loses_the_marker_to_another_leaves_nothing_of_its_own(tmp_path) -> None:
    class Anothers(Filesystem):
        def create(self, path: str) -> int:
            if os.path.basename(path) == ".installation":
                raise FileExistsError(path)
            return super().create(path)

    with pytest.raises(worker_start.StartRefused):
        worker_start.init_installation(str(tmp_path / "state"), str(tmp_path / "runs"), fs=Anothers())

    assert list((tmp_path / "runs").iterdir()) == []


def test_no_process_of_the_product_keeps_an_authority_directory_yet(tmp_path) -> None:
    (tmp_path / "state").mkdir()
    assert WorkerRecords(tmp_path / "state").authority is None
