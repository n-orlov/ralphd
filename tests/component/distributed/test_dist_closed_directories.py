"""What a fresh installation creates is closed to others (PRD A.3), whatever the umask, and what
`ralphd.dist.protocol.private` passes. The refusals are in ``test_dist_guards_closed.py``."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import start
from ralphd.dist.launcher.launcher import Launcher
from ralphd.dist.protocol import private
from ralphd.dist.protocol.durable import REAL
from ralphd.dist.worker import start as worker_start
from ralphd.testing.distfake.clock import FakeClock
from tests.component.distributed import journalled

pytestmark = pytest.mark.component


@pytest.fixture
def open_umask():
    """Nothing is left out of a new file's mode, so whatever is closed was closed on purpose."""
    previous = os.umask(0)
    yield
    assert os.umask(previous) == 0  # and the umask was put back


def modes(root: Path) -> dict[str, int]:
    return {str(path.relative_to(root)): stat.S_IMODE(path.lstat().st_mode) for path in root.rglob("*")}


@pytest.mark.parametrize(
    ("state", "run_root"),
    [("node/a/state", "node/b/runs"), ("node/runs/state", "node/runs")],
    ids=["apart", "state-inside"],
)
def test_a_worker_init_creates_every_directory_closed(state: str, run_root: str, tmp_path, open_umask) -> None:
    worker_start.init_installation(str(tmp_path / state), str(tmp_path / run_root))

    found = modes(tmp_path)
    assert {name: mode for name, mode in found.items() if (tmp_path / name).is_dir() and mode != 0o700} == {}
    assert {name: mode for name, mode in found.items() if mode & 0o077} == {}
    assert private.problem((str(tmp_path / state), str(tmp_path / run_root))) is None


def test_a_launcher_creates_its_run_root_closed(tmp_path, open_umask) -> None:
    launcher = Launcher(
        run_root=tmp_path / "node" / "runs", engine_command=["engine"], launch_timeout=10, clock=FakeClock()
    )
    launcher.open()
    launcher.close()

    found = modes(tmp_path)
    assert (found["node"], found["node/runs"]) == (0o700, 0o700)


def test_a_controller_init_creates_its_files_closed(tmp_path, open_umask) -> None:
    data = tmp_path / "data"
    data.mkdir(mode=0o700)

    catalogue = str(data / "catalogue.db")
    stores = journalled.directories(catalogue)
    start._init(catalogue, {}, start.Stores(stores["journal_dir"], stores["marks_dir"], REAL))

    assert modes(data) == {"catalogue.db": 0o600, "catalogue.db.lock": 0o600}
    assert list(modes(Path(stores["journal_dir"])).values()) == [0o600]
    assert list(modes(Path(stores["marks_dir"])).values()) == [0o600]


@pytest.mark.parametrize("mode", [0o700, 0o500])
def test_an_owner_only_directory_passes(mode: int, tmp_path) -> None:
    directory = tmp_path / "own"
    directory.mkdir()
    directory.chmod(mode)

    assert private.problem((str(directory),)) is None


@pytest.mark.parametrize("bit", [stat.S_IRGRP, stat.S_IWGRP, stat.S_IXGRP, stat.S_IROTH, stat.S_IWOTH, stat.S_IXOTH])
def test_any_one_bit_of_group_or_others_refuses(bit: int, tmp_path) -> None:
    directory = tmp_path / "open"
    directory.mkdir()
    directory.chmod(0o700 | bit)

    assert private.problem((str(directory),)) == f"{directory} is open to group or others (mode {0o700 | bit:04o})"


def test_what_is_not_there_or_is_no_directory_is_left_to_whatever_needs_it(tmp_path) -> None:
    (tmp_path / "file").touch(mode=0o644)

    assert private.problem((str(tmp_path / "absent"), str(tmp_path / "file"), "")) is None
