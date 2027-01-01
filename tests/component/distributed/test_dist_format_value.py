"""B.5: the value of the two format marks, as a worker and a launcher of the format that reads it judge
it. Its own goes on; b1's passes b1's drain check and then becomes it, or is refused
``upgrade_needs_drain``; no mark, a newer and an unreadable one are refused.

The processes of the product are not of that format yet: every command here is given it by argument.
What a kill at the new mark leaves: `test_dist_format_value_kills.py`.
"""

from __future__ import annotations

import asyncio
import errno
import functools
import os
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.launcher import server
from ralphd.dist.launcher.launcher import LOCK_FILE, Launcher, LauncherRefused
from ralphd.dist.lock import try_lock_file
from ralphd.dist.protocol import codec, engine_records, transport, upgrade
from ralphd.dist.worker import start as worker_start
from ralphd.dist.worker.records import ENTRY_DIRS, WorkerRecords
from ralphd.testing.distfake.crashes import CrashFilesystem, Loss
from ralphd.testing.distfake.faults import FaultingFilesystem
from tests.component.distributed.test_dist_format_marks import (
    FRAME,
    Installed,
    Reached,
    _leave,
    tree,
)
from tests.component.distributed.test_dist_launcher_reconcile import Node

pytestmark = pytest.mark.component

OWN = upgrade.FORMAT
REPOSITORY = Path(__file__).resolve().parents[3]
TOKEN = f"rdc_n_{'0' * 32}_{'1' * 32}_{'2' * 64}"
# the mark found, by name; ``None``: none at all
MARKS = {
    "own": b'{"format":3}',
    "b1": b'{"format":2}',
    "a1": None,
    "newer": b'{"format":4,"of":"a later version"}',
    "damaged": b'{"format":',
}
# what is there and is neither a mark this process reads nor a newer one
UNREADABLE = (b"", b'{"format":1}', b'{"format":true}', b'{"format":"3"}', b'{"format":3,"more":1}', b"[3]", b"{}")
REFUSALS = {"a1": upgrade.MARK_MISSING, "newer": upgrade.MARK_NEWER, "damaged": upgrade.MARK_UNREADABLE}
FORMS = ("start", "identity", "join", "join-rotate")
WORKER_RECORDS = {"drained": ("finished", "never_started"), "undrained": ("finished", "pending", "live")}
LAUNCHER_RECORDS = {"drained": "cancelled", "undrained": "live"}


def put(path: Path, content: bytes | None) -> None:
    if content is None:
        path.unlink(missing_ok=True)
    else:
        path.write_bytes(content)


def held(path: Path) -> bytes | None:
    return path.read_bytes() if path.exists() else None


# ---- the worker's four forms --------------------------------------------------------------------


def arguments(form: str, directory: Path) -> list[str]:
    """The command line of `form` over the installation under `directory`."""
    config = str(directory / "worker.json")
    if form == "start":
        return [config]
    if form == "identity":
        return ["identity", config]
    token = directory / "token"
    token.write_text(TOKEN)
    rotate = ["--rotate"] if form == "join-rotate" else []
    return ["join", *rotate, config, "--token-file", str(token)]


@pytest.fixture
def installed(tmp_path):
    (tmp_path / "worker").mkdir(mode=0o700)
    return Installed(tmp_path / "worker")


@pytest.fixture
def past_the_check(monkeypatch) -> dict[str, list]:
    """Where a worker's command goes once its mark is admitted: a start to reconciling and a join to
    its enrolment, each stopped there. Nothing may dial before that, so a dial is kept apart."""
    reached: dict[str, list] = {"start": [], "join": [], "dialled": []}

    async def reconcile(records) -> set[str]:
        reached["start"].append(records.state_dir)
        raise Reached

    async def enrol(config, **_) -> str:
        reached["join"].append(config["state_dir"])
        raise Reached

    async def dial(*args, **kwargs):
        reached["dialled"].append(args)
        raise Reached

    monkeypatch.setattr(WorkerRecords, "unfinish_begun", reconcile)
    monkeypatch.setattr(worker_start.joining, "enrol", enrol)
    monkeypatch.setattr(transport, "dial", dial)
    return reached


def goes_on(form: str, installed, reached, capsys) -> None:
    """`form` passes the check of the mark."""
    argv = arguments(form, installed.config.parent)
    capsys.readouterr()
    if form == "identity":
        assert worker_start.main(argv, format_mark=OWN) == 0, capsys.readouterr().err
        assert codec.decode(capsys.readouterr().out)["node"] == "node-a"
        return
    with pytest.raises(Reached):
        worker_start.main(argv, format_mark=OWN)
    assert reached["start" if form == "start" else "join"] == [str(installed.state)]
    assert reached["dialled"] == []


def refused(form: str, installed, reached, capsys) -> str:
    """`form` is refused with nothing changed and nothing dialled: the words it says."""
    argv = arguments(form, installed.config.parent)
    before = tree(installed.state, installed.run_root)
    capsys.readouterr()

    assert worker_start.main(argv, format_mark=OWN) == worker_start.EXIT_REFUSED

    said = capsys.readouterr()
    assert said.out == "" and reached == {"start": [], "join": [], "dialled": []}
    assert tree(installed.state, installed.run_root) == before
    assert said.err.startswith("worker: ")
    return said.err.removeprefix("worker: ").removesuffix("\n")


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("records", sorted(WORKER_RECORDS))
@pytest.mark.parametrize("mark", MARKS)
def test_a_workers_command_goes_by_the_value_of_its_mark(
    mark: str, records: str, form: str, installed, past_the_check, capsys
) -> None:
    installed.as_b1(*WORKER_RECORDS[records])
    put(installed.state_mark, MARKS[mark])

    if mark == "own" or (mark == "b1" and records == "drained"):
        goes_on(form, installed, past_the_check, capsys)
        assert installed.state_mark.read_bytes() == MARKS["own"]
        return

    said = refused(form, installed, past_the_check, capsys)
    if mark == "b1":
        unsettled = [
            upgrade.cause(f"a-{n}", f"run-{n}", state)
            for n, state in enumerate(WORKER_RECORDS[records], 1)
            if state in ("pending", "live")
        ]
        # the causes stand in the order of the records' names, which are digests
        named = said.partition("is not drained: ")[2].partition(". Nothing")[0].split("; ")
        assert sorted(named) == sorted(unsettled)
        assert said == f"{upgrade.UNDRAINED}: {upgrade.b1_refusal(named)}"
    else:
        assert said.startswith(f"{REFUSALS[mark]}: ") and said.endswith(upgrade.UNCHANGED)


@pytest.mark.parametrize("content", UNREADABLE, ids=repr)
def test_what_is_no_mark_of_either_format_is_unreadable(content: bytes, installed, past_the_check, capsys) -> None:
    installed.as_b1("finished")
    put(installed.state_mark, content)

    assert refused("start", installed, past_the_check, capsys).startswith(f"{upgrade.MARK_UNREADABLE}: ")


def test_a_mark_that_points_nowhere_is_unreadable_and_not_missing(installed, past_the_check, capsys) -> None:
    installed.state_mark.unlink()
    installed.state_mark.symlink_to(installed.state / "nowhere")
    argv = arguments("start", installed.config.parent)
    capsys.readouterr()

    assert worker_start.main(argv, format_mark=OWN) == worker_start.EXIT_REFUSED
    assert capsys.readouterr().err.startswith(f"worker: {upgrade.MARK_UNREADABLE}: ")
    assert installed.state_mark.is_symlink() and past_the_check["start"] == []


def test_the_words_for_b1s_directory_give_the_order_of_the_upgrade() -> None:
    said = upgrade.b1_refusal(["a cause"])

    for part in (upgrade.B1_ORDER, "a cause", upgrade.UNCHANGED, "`remove_node`", "`register`", "`join`"):
        assert part in said
    assert "a1" not in said


# ---- the launcher -------------------------------------------------------------------------------


@pytest.fixture
def node(tmp_path):
    node = Node(tmp_path / "runs")
    yield node
    node.close()


def command_of_the_launcher(node: Node, directory: Path, monkeypatch, **kwargs) -> int:
    """The launcher's command over the node's run root; `Reached` where it would serve."""

    async def serve(launcher, socket_path) -> None:
        raise Reached

    monkeypatch.setattr(server, "serve_forever", serve)
    config = directory / "launcher.json"
    config.write_bytes(codec.canonical_dumps({
        "socket": str(directory / "launcher.sock"), "run_root": str(node.root), "engine_command": ["engine"],
        "launch_timeout": 10,
    }))
    return server.main([str(config)], format_mark=OWN, **kwargs)


def root_mark(node: Node) -> Path:
    return node.root / upgrade.RUN_ROOT_MARK


@pytest.mark.parametrize("records", sorted(LAUNCHER_RECORDS))
@pytest.mark.parametrize("mark", MARKS)
def test_a_launcher_goes_by_the_value_of_its_mark(
    mark: str, records: str, node, tmp_path, capsys, monkeypatch
) -> None:
    _leave(node, LAUNCHER_RECORDS[records])
    node.launcher.close()
    node.launcher = None
    put(root_mark(node), MARKS[mark])
    before = tree(node.root)
    generation = node.generation()
    capsys.readouterr()

    if mark == "own" or (mark == "b1" and records == "drained"):
        with pytest.raises(Reached):
            command_of_the_launcher(node, tmp_path, monkeypatch)
        assert root_mark(node).read_bytes() == MARKS["own"]
        assert node.generation() == generation + 1
        return

    assert command_of_the_launcher(node, tmp_path, monkeypatch) == server.EXIT_REFUSED
    said = capsys.readouterr().err
    if mark == "b1":
        words = upgrade.b1_refusal([upgrade.cause("a-1", "run-1", "live")])
        assert said == f"launcher: {upgrade.UNDRAINED}: {words}\n"
    else:
        assert said.startswith(f"launcher: {REFUSALS[mark]}: ")
        assert said.endswith(f"{upgrade.UNCHANGED}\n")
    assert tree(node.root) == before


def test_a_launcher_that_cannot_list_its_states_cannot_show_b1s_run_root_drained(node) -> None:
    _leave(node, "cancelled")
    node.launcher.close()
    node.launcher = None
    put(root_mark(node), MARKS["b1"])
    states = node.root / ".launcher" / "state"
    for path in states.iterdir():
        path.unlink()
    states.rmdir()
    states.write_bytes(b"")  # no directory: the listing fails

    with pytest.raises(LauncherRefused) as caught:
        node.open(format_mark=OWN)

    assert caught.value.reason == upgrade.UNDRAINED and "cannot be listed" in str(caught.value)
    assert root_mark(node).read_bytes() == MARKS["b1"]


def launcher_of(root: Path, **kwargs) -> Launcher:
    return Launcher(
        run_root=root, engine_command=["engine"], launch_timeout=10, clock=None, format_mark=OWN, **kwargs
    )


# what an unmarked run root holds: nothing, what no version of the product makes, or something of one
UNMARKED = {
    "nothing": (),
    "a-volumes-own": ("lost+found/",),
    "a-launchers-lock": (".launcher.lock",),
    "a-launchers-records": (".launcher/",),
    "an-installations-marker": (engine_records.RUN_ROOT_MARKER,),
    "a-run": ("run-1/",),
    "a-cut-short-mark": (f".{upgrade.RUN_ROOT_MARK}.x.tmp",),
}


@pytest.mark.parametrize("holds", UNMARKED)
def test_a_launcher_refuses_every_run_root_without_a_mark(holds: str, tmp_path) -> None:
    root = tmp_path / "runs"
    root.mkdir(mode=0o700)
    for name in UNMARKED[holds]:
        (root / name).mkdir() if name.endswith("/") else (root / name).write_bytes(b"")
    before = tree(root)

    with pytest.raises(LauncherRefused) as caught:
        launcher_of(root).open()

    assert caught.value.reason == upgrade.MARK_MISSING
    assert str(caught.value).endswith(upgrade.UNCHANGED)
    assert tree(root) == before, "a refusal made something"


def test_the_empty_run_root_a_launcher_refused_gets_its_mark_from_init(tmp_path) -> None:
    root = tmp_path / "runs"
    root.mkdir(mode=0o700)
    with pytest.raises(LauncherRefused) as caught:
        launcher_of(root).open()
    assert "the worker's `--init` marks" in str(caught.value)

    worker_start.init_installation(str(tmp_path / "state"), str(root), format_mark=OWN)

    launcher = launcher_of(root)
    launcher.open()
    launcher.close()
    assert (root / upgrade.RUN_ROOT_MARK).read_bytes() == MARKS["own"]


# ---- a run root that the launcher makes ---------------------------------------------------------


def _made(root: Path) -> None:
    """The run root is there whole, and the launcher keeps it; nothing is left beside it."""
    launcher = launcher_of(root)
    launcher.open()
    launcher.close()
    assert (root / upgrade.RUN_ROOT_MARK).read_bytes() == MARKS["own"]
    assert sorted(path.name for path in root.parent.iterdir()) == [root.name]
    assert root.stat().st_mode & 0o777 == root.parent.stat().st_mode & 0o777 == 0o700


def test_a_launcher_makes_a_missing_run_root_with_its_mark(tmp_path) -> None:
    root = tmp_path / "node" / "runs"

    _made(root)

    worker_start.init_installation(str(tmp_path / "state"), str(root), format_mark=OWN)
    assert (root / upgrade.RUN_ROOT_MARK).read_bytes() == MARKS["own"]


@pytest.mark.parametrize("fails", ["once", "from-then-on"])
def test_a_step_of_making_the_run_root_that_fails_leaves_none_without_its_mark(fails: str, tmp_path) -> None:
    def tried(root: Path, cut: int | None) -> tuple[FaultingFilesystem, bool]:
        """A launcher's start whose step number `cut` fails, and whether it was stopped."""
        fs = FaultingFilesystem()
        if cut is not None:
            fs.failing = lambda step, path: len(fs.tried) == cut or (fails == "from-then-on" and len(fs.tried) > cut)
        launcher = launcher_of(root, fs=fs)
        try:
            launcher.open()
        except (OSError, LauncherRefused):
            return fs, True
        launcher.close()
        return fs, False

    clean, _ = tried(tmp_path / "clean" / "runs", None)
    # from the first look to the sync of the new name in its directory
    steps = clean.tried[: 1 + clean.tried.index(("rename_new", str(tmp_path / "clean" / "runs"))) + 1]
    assert steps[-1] == ("fsync_dir", str(tmp_path / "clean"))
    assert {"lstat", "make_dir", "create_temp", "write", "fsync", "close", "rename"} <= {step for step, _ in steps}

    for cut, (step, path) in enumerate(steps, 1):
        root = tmp_path / str(cut) / "runs"
        _, stopped = tried(root, cut)
        assert stopped, f"{step} {path}: the launcher went on"
        assert not root.exists() or (root / upgrade.RUN_ROOT_MARK).read_bytes() == MARKS["own"], f"{step} {path}"
        _made(root)


@pytest.mark.parametrize("names", ["kept", "lost"])
def test_nothing_rests_on_a_new_run_root_while_its_name_is_not_synced(names: str, tmp_path) -> None:
    node = tmp_path / "node"
    node.mkdir(mode=0o700)
    root = node / "runs"
    fs = CrashFilesystem(node)
    fs.failing = lambda step, path: step == "fsync_dir" and path == str(node) and root.exists()

    for use in ("first", "second"):
        with pytest.raises(OSError):
            launcher_of(root, fs=fs).open()
        assert not (root / ".launcher" / "generation.json").exists(), f"the {use} use went on"

    fs.failing = lambda step, path: False
    fs.power_loss(Loss(names=names == "kept"))
    assert held(root / upgrade.RUN_ROOT_MARK) == (MARKS["own"] if names == "kept" else None)
    _made(root)


@pytest.mark.parametrize("meanwhile", ["another-launchers", "one-without-a-mark"])
def test_a_run_root_that_appears_meanwhile_is_judged_as_it_is(meanwhile: str, tmp_path) -> None:
    root = tmp_path / "node" / "runs"

    class Meanwhile(FaultingFilesystem):
        def rename_new(self, source: str, target: str) -> None:
            if not root.exists():
                root.mkdir(mode=0o700)
                if meanwhile == "another-launchers":
                    upgrade.write_mark(str(root / upgrade.RUN_ROOT_MARK), value=OWN)
            super().rename_new(source, target)

    launcher = launcher_of(root, fs=Meanwhile())
    if meanwhile == "another-launchers":
        launcher.open()
        launcher.close()
        _made(root)
        return
    with pytest.raises(LauncherRefused) as caught:
        launcher.open()
    assert caught.value.reason == upgrade.MARK_MISSING
    assert list(root.iterdir()) == [] and [path.name for path in root.parent.iterdir()] == ["runs"]


def test_a_launcher_whose_try_another_named_goes_on_with_that_one(tmp_path) -> None:
    """Two launchers make it at once under the one temporary name, and the other names it first."""
    root = tmp_path / "node" / "runs"

    class Overtaken(FaultingFilesystem):
        def create_temp(self, directory: str, name: str) -> tuple[int, str]:
            if not root.exists() and name == upgrade.RUN_ROOT_MARK:
                upgrade.write_mark(os.path.join(directory, name), value=OWN)
                os.rename(directory, root)
            return super().create_temp(directory, name)

    launcher = launcher_of(root, fs=Overtaken())
    launcher.open()
    launcher.close()
    _made(root)


def test_a_temporary_run_root_open_to_others_is_not_used(tmp_path) -> None:
    (tmp_path / ".runs.tmp").mkdir()
    (tmp_path / ".runs.tmp").chmod(0o755)

    with pytest.raises(PermissionError):
        launcher_of(tmp_path / "runs").open()
    assert not (tmp_path / "runs").exists()


# ---- --init -------------------------------------------------------------------------------------


def test_init_of_the_format_marks_both_directories_with_it(tmp_path) -> None:
    (tmp_path / "state-of").mkdir(mode=0o700)
    worker_start.init_installation(str(tmp_path / "state"), str(tmp_path / "runs"), format_mark=OWN)

    for path in (tmp_path / "state" / upgrade.STATE_MARK, tmp_path / "runs" / upgrade.RUN_ROOT_MARK):
        assert path.read_bytes() == MARKS["own"]


def test_an_init_cut_anywhere_leaves_no_installation_without_its_marks(tmp_path) -> None:
    """Else the ordinary start after a crash would take the directories for a1's."""
    cuts = 0
    for cut in range(1, 60):
        root = tmp_path / str(cut)
        root.mkdir(mode=0o700)
        fs = FaultingFilesystem()
        fs.failing = lambda step, path, fs=fs, cut=cut: len(fs.tried) >= cut
        state, runs = root / "state", root / "runs"
        try:
            worker_start.init_installation(str(state), str(runs), fs=fs, format_mark=OWN)
        except OSError:
            cuts += 1
        else:
            break
        if (state / worker_start.IDENTITY_FILE).exists() and (runs / engine_records.RUN_ROOT_MARKER).exists():
            assert (state / upgrade.STATE_MARK).read_bytes() == MARKS["own"], cut
            assert (runs / upgrade.RUN_ROOT_MARK).read_bytes() == MARKS["own"], cut
    assert cuts > 10


# ---- each step of the judgement and of the new mark fails ---------------------------------------

# the mark found, the operation that fails, which of its turns, the error and what stops the process
_STEPS = (
    *(("own", step, 1, errno.EIO, upgrade.MARK_UNREADABLE) for step in ("open_read", "read_open", "close")),
    *(("own", step, 1, errno.ENOENT, upgrade.MARK_UNREADABLE) for step in ("read_open", "close")),
    ("a1", "lstat", 1, errno.EIO, upgrade.MARK_UNREADABLE),
    *(("own", step, 1, errno.EIO, upgrade.MARK_UNREADABLE) for step in ("open_append", "fsync", "fsync_dir")),
    *(("own", step, 1, errno.ENOENT, upgrade.MARK_UNREADABLE) for step in ("open_append", "fsync")),
    ("own", "close", 2, errno.EIO, upgrade.MARK_UNREADABLE),
    *(("b1", step, 1, errno.EIO, None) for step in ("create_temp", "write", "fsync", "rename")),
    *(("b1", step, 1, errno.ENOENT, None) for step in ("write", "fsync")),
    ("b1", "close", 2, errno.EIO, None),
    ("b1", "fsync_dir", 1, errno.EIO, None),
)
# a launcher over a run root that has no lock's file yet, and over one that has
WHO = ("worker", "launcher", "launcher-again")
SYNCS = ("open_append", "fsync", "fsync_dir")
CHANGES = ("make_dir", "create", "create_temp", "write", "rename", "rename_new", "unlink")


def _mark_of(who: str, root: Path) -> Path:
    return root / (upgrade.STATE_MARK if who == "worker" else upgrade.RUN_ROOT_MARK)


def _on_the_mark(mark: Path, step: str, path: str) -> bool:
    if step == "fsync_dir":
        return path == str(mark.parent)
    name = os.path.basename(path)
    return name == mark.name or name.startswith(f".{mark.name}.")


def _judge(who: str, root: Path, fs: FaultingFilesystem, arm=lambda: None) -> None:
    """One judgement of the mark in `root` by a process of `who`, whose faults `arm` sets."""
    if who == "worker":
        records = WorkerRecords(root, fs=fs, format_mark=OWN)
        arm()
        asyncio.run(records.require_format())
        return
    launcher = launcher_of(root, fs=fs)
    arm()
    launcher.open()
    launcher.close()


def _stopped(who: str, root: Path, fs: FaultingFilesystem, arm=lambda: None) -> str | None:
    """The judgement fails: the reason of a refusal, ``None`` for an `OSError`."""
    try:
        _judge(who, root, fs, arm)
    except (upgrade.Refused, LauncherRefused) as exc:
        return exc.reason
    except OSError:
        return None
    raise AssertionError("the process went on")


def _root(who: str, tmp_path: Path, content: bytes | None) -> Path:
    root = tmp_path / "directory"
    root.mkdir(mode=0o700)
    if who != "worker":
        (root / ".launcher").mkdir()
    if who == "launcher-again":
        (root / LOCK_FILE).write_bytes(b"")
    put(_mark_of(who, root), content)
    return root


@pytest.mark.parametrize(
    "found,step,nth,code,reason", _STEPS, ids=[f"{s[0]}-{s[1]}-{s[2]}-{errno.errorcode[s[3]]}" for s in _STEPS]
)
@pytest.mark.parametrize("who", WHO)
def test_a_step_of_the_judgement_that_fails_stops_the_process(
    who: str, found: str, step: str, nth: int, code: int, reason: str | None, tmp_path
) -> None:
    root = _root(who, tmp_path, MARKS[found])
    mark = _mark_of(who, root)
    before = tree(root)
    fs = FaultingFilesystem()
    turns: list[str] = []

    def failing(at: str, path: str) -> bool:
        if at == step and _on_the_mark(mark, at, path):
            turns.append(path)
            if len(turns) == nth:
                raise OSError(code, f"no {at}", path)
        return False

    def arm() -> None:
        fs.failing = failing

    assert _stopped(who, root, fs, arm) == reason

    assert len(turns) >= nth, "the step was not reached"
    # before the rename the old mark stays; after it the new one is there and is not relied on
    assert held(mark) == (MARKS["own"] if (found, step) == ("b1", "fsync_dir") else MARKS[found])
    if reason is not None:
        assert tree(root) == before, "a refusal made something"
    if found != "a1":
        _judge(who, root, FaultingFilesystem())
        assert mark.read_bytes() == MARKS["own"]


def _judged_first(tried: list[tuple[str, str]], mark: Path, found: str) -> None:
    """Of the operations `tried`, the mark is read whole before anything is synced or changed; one that
    is this format's is then synced, and its directory, before any other thing."""
    first = next(n for n, (step, _) in enumerate(tried) if step in SYNCS + CHANGES)
    read = [step for step, path in tried[:first] if path == str(mark) and step != "lstat"]
    assert read == ["open_read", "read_open", "close"], f"{tried[first]} came before the mark was judged"
    if found == "own":
        assert tried[first : first + 4] == [
            ("open_append", str(mark)), ("fsync", str(mark)), ("close", str(mark)), ("fsync_dir", str(mark.parent)),
        ]


@pytest.mark.parametrize("found", ["own", "b1"])
@pytest.mark.parametrize("form", FORMS)
def test_a_workers_command_judges_the_mark_before_it_syncs_anything(
    form: str, found: str, installed, past_the_check, capsys, monkeypatch
) -> None:
    installed.as_b1(*WORKER_RECORDS["drained"])
    for name in ENTRY_DIRS:
        (installed.state / name).mkdir(exist_ok=True)
    put(installed.state_mark, MARKS[found])
    fs = FaultingFilesystem()
    monkeypatch.setattr(worker_start, "WorkerRecords", functools.partial(WorkerRecords, fs=fs))

    goes_on(form, installed, past_the_check, capsys)

    _judged_first(fs.tried, installed.state_mark, found)
    # what the process before left is made durable all the same, once the mark is judged
    assert {str(installed.state / name) for name in ENTRY_DIRS} <= {p for s, p in fs.tried if s == "fsync_dir"}


@pytest.mark.parametrize("found", ["own", "b1"])
@pytest.mark.parametrize("who", WHO)
def test_the_use_after_a_failed_sync_judges_the_mark_before_it_syncs_anything(
    who: str, found: str, tmp_path
) -> None:
    root = _root(who, tmp_path, MARKS[found])
    mark = _mark_of(who, root)
    fs = FaultingFilesystem()
    fs.fail_once("fsync_dir", str(root), 1, errno.EIO)
    assert _stopped(who, root, fs) == (upgrade.MARK_UNREADABLE if found == "own" else None)
    assert mark.read_bytes() == MARKS["own"]

    retried = FaultingFilesystem()
    _judge(who, root, retried)

    _judged_first(retried.tried, mark, "own")


def test_what_a_worker_finds_is_owed_until_its_mark_is_judged(tmp_path) -> None:
    """A sync that fails after the judgement leaves all of it owed, and so does no judgement at all."""
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    old = WorkerRecords(state)
    asyncio.run(old.accept({**FRAME, "assignment": "a-1", "run": "run-1"}))
    put(state / upgrade.STATE_MARK, MARKS["own"])
    record = next((state / "assignments").iterdir())
    made_durable = [("fsync", str(record)), ("fsync_dir", str(record.parent))]

    fs = FaultingFilesystem()
    records = WorkerRecords(state, fs=fs, format_mark=OWN)
    assert fs.tried == [], "the constructor touched the directory"
    assert [one["assignment"] for one in records.assignments()] == ["a-1"]
    assert [one for one in fs.tried if one in made_durable] == made_durable

    records = WorkerRecords(state, fs=fs, format_mark=OWN)
    fs.fail_once("fsync_dir", str(record.parent), 1, errno.EIO)
    with pytest.raises(OSError):
        asyncio.run(records.require_format())
    fs.tried.clear()
    assert [one["assignment"] for one in records.assignments()] == ["a-1"]
    assert [one for one in fs.tried if one in made_durable] == made_durable


@pytest.mark.parametrize("who", ["worker", "launcher"])
def test_a_directory_of_b1_whose_records_cannot_be_synced_is_not_shown_drained(
    who: str, installed, node, past_the_check, capsys
) -> None:
    """A settled record that a power loss may take back shows nothing drained."""
    fs = FaultingFilesystem()
    if who == "worker":
        installed.as_b1(*WORKER_RECORDS["drained"])
        root, records = installed.state, installed.state / "assignments"
    else:
        _leave(node, LAUNCHER_RECORDS["drained"])
        node.launcher.close()
        node.launcher = None
        root, records = node.root, node.root / ".launcher" / "state"
    mark = _mark_of(who, root)
    put(mark, MARKS["b1"])
    before = tree(root)
    fs.failing = lambda step, path: step == "fsync_dir" and path == str(records)

    assert _stopped(who, root, fs) == upgrade.UNDRAINED
    assert tree(root) == before

    fs.failing = lambda step, path: False
    fs.tried.clear()
    _judge(who, root, fs)
    assert mark.read_bytes() == MARKS["own"]
    assert fs.tried.index(("fsync_dir", str(records))) < fs.tried.index(("create_temp", str(mark)))


# ---- the launcher's lock in a run root that has none ---------------------------------------------


@pytest.mark.parametrize("meanwhile", ["runs", "ended-drained", "ended-undrained"])
def test_a_launcher_that_comes_meanwhile_has_the_run_root_or_is_judged(meanwhile: str, node) -> None:
    """Another launcher makes the lock's file after this one's judgement and before its own file has its
    name: one that runs on refuses this one, and what one that ended has left is judged anew."""
    _leave(node, LAUNCHER_RECORDS["undrained" if meanwhile == "ended-undrained" else "drained"])
    node.launcher.close()
    node.launcher = None
    mark, lock = root_mark(node), node.root / LOCK_FILE
    states = node.root / ".launcher" / "state"
    aside = node.root.parent / "aside"
    put(mark, MARKS["b1"])
    lock.unlink()
    states.rename(aside)  # no launcher has come yet
    other = []

    class Meanwhile(FaultingFilesystem):
        def rename_new(self, source: str, target: str) -> None:
            if target == str(lock) and not other:
                aside.rename(states)
                other.append(try_lock_file(str(lock)))
                if meanwhile != "runs":
                    other[0].release()
            super().rename_new(source, target)

    launcher = launcher_of(node.root, fs=Meanwhile())
    if meanwhile == "ended-drained":
        launcher.open()
        launcher.close()
        assert mark.read_bytes() == MARKS["own"]
    else:
        with pytest.raises(LauncherRefused) as caught:
            launcher.open()
        assert caught.value.reason == ("launcher_locked" if meanwhile == "runs" else upgrade.UNDRAINED)
        assert mark.read_bytes() == MARKS["b1"]
    other[0].release()
    assert not [path for path in node.root.iterdir() if path.name.endswith(".tmp")]


@pytest.mark.parametrize("found", ["own", "b1"])
@pytest.mark.parametrize("step", ["create_temp", "rename_new"])
def test_a_launcher_that_cannot_make_its_lock_changes_nothing(step: str, found: str, tmp_path) -> None:
    root = _root("launcher", tmp_path, MARKS[found])
    before = tree(root)
    fs = FaultingFilesystem()
    fs.fail_once(step, str(root / LOCK_FILE), 1, errno.EIO)

    assert _stopped("launcher", root, fs) is None
    assert fs.failed is not None
    after = tree(root)
    after.pop(str(root)), before.pop(str(root))  # whose own time a temporary file moves
    assert after == before

    launcher, second = launcher_of(root), launcher_of(root)
    launcher.open()
    with pytest.raises(LauncherRefused, match="launcher_locked"):
        second.open()
    launcher.close()
    second.open()
    second.close()


@pytest.mark.parametrize(
    ("looked_at", "there"), [("runs", True), ("runs", False), (f"runs/{upgrade.RUN_ROOT_MARK}", True)]
)
def test_a_look_that_fails_is_a_refusal_and_makes_no_run_root(looked_at: str, there: bool, tmp_path) -> None:
    """A failed look at the run root, or at a mark that is not in it, shows neither of them missing."""
    root = tmp_path / "runs"
    if there:
        root.mkdir(mode=0o700)
    fs = FaultingFilesystem()
    fs.failing = lambda step, path: step == "lstat" and path == str(tmp_path / looked_at)

    assert _stopped("launcher", root, fs) == upgrade.MARK_UNREADABLE
    assert root.exists() is there and (not there or list(root.iterdir()) == [])
    assert sorted(path.name for path in tmp_path.iterdir()) == (["runs"] if there else [])


@pytest.mark.parametrize("names", ["kept", "lost"])
@pytest.mark.parametrize("who", WHO)
def test_nothing_rests_on_the_new_mark_while_its_directory_is_not_synced(who: str, names: str, tmp_path) -> None:
    (tmp_path / "disk").mkdir(mode=0o700)
    root = _root(who, tmp_path / "disk", MARKS["b1"])
    mark = _mark_of(who, root)
    fs = CrashFilesystem(root)

    def arm() -> None:
        fs.failing = lambda step, path: step == "fsync_dir" and path == str(root)

    assert _stopped(who, root, fs, arm) is None
    assert mark.read_bytes() == MARKS["own"]
    # the second use does not go on either
    assert _stopped(who, root, fs, arm) == upgrade.MARK_UNREADABLE

    fs.failing = lambda step, path: False
    fs.power_loss(Loss(names=names == "kept"))
    assert mark.read_bytes() == MARKS["own" if names == "kept" else "b1"]
    _judge(who, root, FaultingFilesystem())
    assert mark.read_bytes() == MARKS["own"]
