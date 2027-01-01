"""B.5: a worker, a launcher and a run root in the making, killed before and after the new format mark, end as
ones that were not. The judgement of the marks' values: `test_dist_format_value.py`.

A kill is SIGKILL of a process of its own
(``python -m tests.component.distributed.test_dist_format_value_kills``), with and without the loss of what was
not synced.
"""

from __future__ import annotations

import functools
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.launcher import server
from ralphd.dist.launcher.launcher import LOCK_FILE, Launcher
from ralphd.dist.protocol import codec, upgrade
from ralphd.dist.worker import start as worker_start
from ralphd.dist.worker.records import WorkerRecords
from ralphd.testing.distfake.crashes import KILL, CrashFilesystem, Loss, Point
from tests.component.distributed.test_dist_format_marks import Reached, _leave
from tests.component.distributed.test_dist_format_value import (
    FORMS,
    MARKS,
    OWN,
    WORKER_RECORDS,
    _made,
    arguments,
    command_of_the_launcher,
    goes_on,
    installed,  # noqa: F401 - fixture
    node,  # noqa: F401 - fixture
    past_the_check,  # noqa: F401 - fixture
    put,
    root_mark,
)
from tests.event_wait import scaled

pytestmark = pytest.mark.component

REPOSITORY = Path(__file__).resolve().parents[3]

# ---- a kill before and after the new mark -------------------------------------------------------

# where the process is killed, and what stays of what was not synced -> the mark found afterwards
KILLS = {
    "before-killed": "b1",
    "before-lost": "b1",
    "renamed-killed": "own",
    "renamed-lost": "b1",
    "renamed-kept": "own",
    "synced-lost": "own",
}


def _point(form: str, where: str) -> tuple[Point, int]:
    """The point and at which passing of it the process is killed."""
    mark = upgrade.RUN_ROOT_MARK if form == "launcher" else upgrade.STATE_MARK
    return {
        "before": (Point("before", "rename", mark, before=True), 1),
        "renamed": (Point("renamed", "rename", mark), 1),
        # the drain check of a worker syncs the state directory once, for the records it read
        "synced": (Point("synced", "fsync_dir", mark), 1 if form == "launcher" else 2),
    }[where]


# the same for a run root that the launcher makes, over the directory it is to be in: ``None``, none there
MAKING_KILLS = {
    "marked-killed": None,
    "marked-lost": None,
    "before-killed": None,
    "before-lost": None,
    "renamed-killed": "own",
    "renamed-lost": None,
    "renamed-kept": "own",
    "synced-lost": "own",
}
MAKING_POINTS = {
    "marked": Point("marked", "rename", upgrade.RUN_ROOT_MARK),
    "before": Point("before", "rename_new", "runs", before=True),
    "renamed": Point("renamed", "rename_new", "runs"),
    "synced": Point("synced", "fsync_dir", "runs"),
}


def killed(form: str, directory: Path, kill: str) -> None:
    """The command of `form` over `directory` in a process of its own, killed at `kill`."""
    child = subprocess.run(
        [sys.executable, "-m", "tests.component.distributed.test_dist_format_value_kills", form, str(directory), kill],
        cwd=REPOSITORY, timeout=scaled(10), capture_output=True, text=True, check=False,
    )
    assert child.returncode == -signal.SIGKILL, (child.returncode, child.stdout, child.stderr)


def _in_the_child(form: str, directory: Path, kill: str) -> None:
    where, loss = kill.split("-")
    fs = CrashFilesystem(directory, directory.with_name(f"{directory.name}.unsynced"))
    point, nth = (MAKING_POINTS[where], 1) if form == "making" else _point(form, where)
    fs.arm(point, {"killed": None, "lost": Loss(), "kept": Loss(names=True)}[loss], nth=nth, end=KILL)
    if form in ("launcher", "making"):
        server.Launcher = functools.partial(Launcher, fs=fs)
        server.main([str(directory / "launcher.json")], format_mark=OWN)
    else:
        worker_start.WorkerRecords = functools.partial(WorkerRecords, fs=fs)
        worker_start.main(arguments(form, directory), format_mark=OWN)


@pytest.mark.parametrize("kill", KILLS)
@pytest.mark.parametrize("form", FORMS)
def test_a_worker_killed_at_the_new_mark_ends_as_one_that_was_not(
    form: str, kill: str, installed, past_the_check, capsys  # noqa: F811
) -> None:
    installed.as_b1(*WORKER_RECORDS["drained"])
    put(installed.state_mark, MARKS["b1"])
    arguments(form, installed.config.parent)  # the token's file, before the child's disk is taken

    killed(form, installed.config.parent, kill)

    assert installed.state_mark.read_bytes() == MARKS[KILLS[kill]]
    goes_on(form, installed, past_the_check, capsys)
    assert installed.state_mark.read_bytes() == MARKS["own"]


@pytest.mark.parametrize("lock", ["lock-there", "no-lock"])
@pytest.mark.parametrize("kill", KILLS)
def test_a_launcher_killed_at_the_new_mark_ends_as_one_that_was_not(
    kill: str, lock: str, node, tmp_path, monkeypatch  # noqa: F811
) -> None:
    _leave(node, "cancelled")
    node.launcher.close()
    node.launcher = None
    if lock == "no-lock":
        (node.root / LOCK_FILE).unlink()
    put(root_mark(node), MARKS["b1"])
    (node.root / "launcher.json").write_bytes(codec.canonical_dumps({
        "socket": str(tmp_path / "launcher.sock"), "run_root": str(node.root), "engine_command": ["engine"],
        "launch_timeout": 10,
    }))

    killed("launcher", node.root, kill)

    assert root_mark(node).read_bytes() == MARKS[KILLS[kill]]
    with pytest.raises(Reached):
        command_of_the_launcher(node, tmp_path, monkeypatch)
    assert root_mark(node).read_bytes() == MARKS["own"]


@pytest.mark.parametrize("again", [False, True], ids=["once", "twice"])
@pytest.mark.parametrize("kill", MAKING_KILLS)
def test_a_launcher_killed_while_it_makes_its_run_root_leaves_none_without_its_mark(
    kill: str, again: bool, tmp_path
) -> None:
    directory = tmp_path / "node"
    directory.mkdir(mode=0o700)
    config = directory / "launcher.json"
    config.write_bytes(codec.canonical_dumps({
        "socket": str(tmp_path / "launcher.sock"), "run_root": str(directory / "runs"),
        "engine_command": ["engine"], "launch_timeout": 10,
    }))

    killed("making", directory, kill)
    if again and MAKING_KILLS[kill] is None:  # one that is there is made no more
        killed("making", directory, kill)

    root = directory / "runs"
    assert root.exists() is (MAKING_KILLS[kill] is not None)
    if root.exists():
        assert (root / upgrade.RUN_ROOT_MARK).read_bytes() == MARKS["own"]
    config.unlink()
    _made(root)


# the first kill, then the kill of the start after it -> the mark found after that one
SECOND_KILLS = {
    ("before-lost", "before-lost"): "b1",
    ("renamed-lost", "renamed-lost"): "b1",
    # the start after a rename that nothing synced syncs it before it goes on
    ("renamed-killed", "synced-lost"): "own",
}


@pytest.mark.parametrize("first,second", SECOND_KILLS, ids=["-then-".join(pair) for pair in SECOND_KILLS])
@pytest.mark.parametrize("form", ["start", "launcher"])
def test_a_second_kill_in_the_restart_ends_the_same(
    form: str, first: str, second: str, installed, node, tmp_path, past_the_check, capsys, monkeypatch  # noqa: F811
) -> None:
    if form == "launcher":
        _leave(node, "cancelled")
        node.launcher.close()
        node.launcher = None
        directory, mark = node.root, root_mark(node)
        (directory / "launcher.json").write_bytes(codec.canonical_dumps({
            "socket": str(tmp_path / "launcher.sock"), "run_root": str(directory), "engine_command": ["engine"],
            "launch_timeout": 10,
        }))
    else:
        installed.as_b1(*WORKER_RECORDS["drained"])
        directory, mark = installed.config.parent, installed.state_mark
    put(mark, MARKS["b1"])

    killed(form, directory, first)
    killed(form, directory, second)

    assert mark.read_bytes() == MARKS[SECOND_KILLS[first, second]]
    if form == "launcher":
        with pytest.raises(Reached):
            command_of_the_launcher(node, tmp_path, monkeypatch)
    else:
        goes_on(form, installed, past_the_check, capsys)
    assert mark.read_bytes() == MARKS["own"]


if __name__ == "__main__":
    _in_the_child(sys.argv[1], Path(sys.argv[2]), sys.argv[3])
