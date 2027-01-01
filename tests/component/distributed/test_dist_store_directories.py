"""The directories of the journal and of the mark (A.3, P.1.5): `--init` makes a missing one closed and
durable, an open one is refused, and a second controller on the journal directory writes nothing.

The two directories are given to the controller's `main`, as no configuration names them yet.
"""

from __future__ import annotations

import errno
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import start
from ralphd.dist.lock import try_lock_directory
from ralphd.dist.protocol import codec
from ralphd.dist.protocol.durable import REAL, Filesystem
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import initialise, journal, mark, startup
from ralphd.testing.distfake.crashes import LOST, CrashFilesystem, Killed, Point
from tests.component.distributed.test_dist_init import MIGRATIONS
from tests.event_wait import wait_bound

pytestmark = pytest.mark.component

STORES = ("journal", "marks")


class Site:
    """A controller's directories under `root`. Those of the journal and of the mark are under `disk`,
    which can lose power; the catalogue's and the admin socket's are beside it."""

    def __init__(self, root: Path, journal: str = "journal", marks: str = "marks", fs: Filesystem | None = None):
        self.root = root.resolve()
        self.disk = self.root / "disk"
        for directory in ("data", "admin", "disk"):
            (self.root / directory).mkdir(mode=0o700, exist_ok=True)
        # open, so that the syncs of what may have been made go no higher than this directory
        self.root.chmod(0o755)
        self.fs = fs if fs is not None else CrashFilesystem(self.disk)
        self.directories = {"journal": self.disk / journal, "marks": self.disk / marks}
        self.served = 0

    @property
    def stores(self) -> start.Stores:
        return start.Stores(*(str(self.directories[name]) for name in STORES), fs=self.fs)

    def levels(self) -> list[Path]:
        """Every directory below `disk` on the way to the two, the shallowest first."""
        found = {
            path for one in self.directories.values() for path in (one, *one.parents) if self.disk in path.parents
        }
        return sorted(found, key=lambda path: len(path.parts))

    def modes(self) -> list[int | None]:
        return [stat.S_IMODE(path.stat().st_mode) if path.is_dir() else None for path in self.levels()]

    async def _serve(self, controller, config, ledger) -> None:
        self.served += 1

    def run(self, form: str, catalogue: str = "catalogue.db", serve=None) -> int:
        """`form` of the controller's command: ``start``, ``init`` or ``recover``."""
        config = {
            "listen_host": "127.0.0.1", "listen_port": 0, "catalogue": str(self.root / "data" / catalogue),
            "admin_socket": str(self.root / "admin" / "s"), "heartbeat_interval": 5, "heartbeat_deadline": 15,
            "auth": "none", "node_auth": "none",
            "journal_dir": str(self.directories["journal"]), "marks_dir": str(self.directories["marks"]),
        }
        path = self.root / "controller.json"
        path.write_bytes(codec.canonical_dumps(config))
        argv = {
            "start": [str(path)],
            "init": ["--init", str(path)],
            "recover": ["--new-admin-token", str(path), "--token-file", str(self.root / "admin-token")],
        }[form]
        return start.main(argv, serve=serve or self._serve, fs=self.fs)

    def tree(self) -> dict[str, tuple[int, bytes | None]]:
        return {
            str(path.relative_to(self.root)): (path.lstat().st_mode, path.read_bytes() if path.is_file() else None)
            for path in self.root.rglob("*")
            if path.name != "controller.json"
        }

    def forget_locks(self) -> None:
        """Remove the lock files, so that a command that makes one shows."""
        for path in self.root.rglob("*.lock"):
            path.unlink()


@pytest.fixture
def open_umask():
    """A creation that names no mode is open to group and others."""
    previous = os.umask(0)
    yield
    os.umask(previous)


# --- a missing directory is made closed, and durable --------------------------------------------------


@pytest.mark.parametrize("nested", ["", "new/deeper/"], ids=["one-level", "three-levels"])
@pytest.mark.parametrize("which", STORES)
def test_init_makes_a_missing_directory_closed_and_durable_before_it_uses_it(
    tmp_path, monkeypatch, open_umask, which, nested
):
    site = Site(tmp_path, **{which: f"{nested}{which}"})
    at_the_first_store: list[tuple[set[str], bool]] = []
    real = start.initialise.perform

    def making(found, **given) -> str:
        held = try_lock_directory(site.directories["journal"]) is None
        at_the_first_store.append(({op.path for op in site.fs.ops if op.op == "fsync_dir"}, held))
        return real(found, **given)

    monkeypatch.setattr(start.initialise, "perform", making)

    assert site.run("init") == 0

    assert site.modes() == [0o700] * len(site.levels())
    # every level was durable in its parent, and the lock in the journal's held, before a store was made
    parents = {str(path.parent) for path in site.levels()}
    assert [(parents - synced, held) for synced, held in at_the_first_store] == [(set(), True)]
    site.fs.power_loss(LOST)
    assert site.modes() == [0o700] * len(site.levels())


@pytest.mark.parametrize("which", STORES)
def test_the_stores_made_in_new_directories_outlive_a_power_loss(tmp_path, open_umask, which):
    site = Site(tmp_path, **{which: f"new/deeper/{which}"})
    directories = site.stores.journal_dir, site.stores.marks_dir
    paths = startup.Paths(
        mark.path_in(site.stores.marks_dir), journal.path_in(site.stores.journal_dir),
        str(site.root / "data" / "new.db"),
    )

    initialise.make_directories(*directories, fs=site.fs)
    initialise.init(paths, migrations=MIGRATIONS, now=lambda: 7, fs=site.fs)
    site.fs.power_loss(LOST)

    assert site.modes() == [0o700] * len(site.levels())
    assert mark.read(paths.mark).state == mark.READY
    assert len(journal.read(paths.journal).entries) == 1


class Inheriting(CrashFilesystem):
    """Under a parent with a default ACL the umask is set aside: only the mode the call gives closes."""

    def make_dir(self, path: str, mode: int = 0o777) -> None:
        previous = os.umask(0)
        try:
            super().make_dir(path, mode)
        finally:
            os.umask(previous)


def test_a_directory_is_closed_where_the_umask_is_set_aside(tmp_path):
    site = Site(tmp_path, journal="new/journal", marks="new/marks")

    initialise.make_directories(site.stores.journal_dir, site.stores.marks_dir, fs=Inheriting(site.disk))

    assert site.modes() == [0o700] * 3


# each level of three below `disk` on each side, killed after it is made and before its parent is synced; the
# journal's own is made under a temporary name
INTERRUPTIONS = [
    Point(f"{step}-{name}", step, name, before=step == "fsync_dir")
    for name in ("j1", "j2", "journal", "m1", "m2", "marks")
    for step in ("rename_new" if name == "journal" else "make_dir", "fsync_dir")
]
INTERRUPTIONS.append(Point("make_dir-journal", "make_dir", ".journal.tmp"))


@pytest.mark.parametrize("point", INTERRUPTIONS, ids=lambda point: point.name)
def test_an_init_after_a_kill_syncs_what_the_killed_one_made(tmp_path, point):
    site = Site(tmp_path, journal="j1/j2/journal", marks="m1/m2/marks")
    site.fs.arm(point)
    with pytest.raises(Killed):
        site.run("init")
    site.fs.restart()

    assert site.run("init") == 0, "the retry failed"

    assert list(site.disk.rglob("*.tmp")) == []  # what was made under a temporary name got its own
    site.fs.power_loss(LOST)
    assert site.modes() == [0o700] * 6


class Failing(CrashFilesystem):
    """One operation on one path fails for as long as `broken` names it."""

    broken: tuple[str, str] | None = None

    def _at(self, step: str, path: str, before: bool) -> None:
        if before and self.broken == (step, path):
            raise OSError(errno.EIO, f"no {step}", path)
        super()._at(step, path, before)


@pytest.mark.parametrize("which, step", [
    *((which, step) for which in STORES for step in ("lstat", "make_dir", "fsync_dir")), ("journal", "rename_new")])
def test_a_step_of_the_making_that_fails_leaves_nothing_relied_on(tmp_path, capsys, which, step):
    site = Site(tmp_path, **{which: f"new/{which}"})
    site.fs = Failing(site.disk)
    directory = site.directories[which]
    # the parent of the deepest level is what is synced for it, and the journal's is made under another name
    made = directory.with_name(".journal.tmp") if which == "journal" else directory
    site.fs.broken = (step, str({"fsync_dir": directory.parent, "make_dir": made}.get(step, directory)))

    for _ in range(2):  # also while it still fails, when the level may be there already
        assert site.run("init") == start.EXIT_REFUSED
        assert f"no {step}" in capsys.readouterr().err
        assert not (site.root / "data" / "catalogue.db").exists()
        assert [path for path in site.disk.rglob("*") if path.is_file()] == []

    site.fs.broken = None
    assert site.run("init") == 0
    site.fs.power_loss(LOST)
    assert site.modes() == [0o700] * len(site.levels())


def test_a_temporary_directory_that_is_open_does_not_become_the_journals(tmp_path, capsys):
    site = Site(tmp_path)
    left = site.disk / ".journal.tmp"
    left.mkdir()
    left.chmod(0o755)
    before = site.tree()

    assert site.run("init") == start.EXIT_REFUSED

    assert f"{left} is open to group or others" in capsys.readouterr().err
    site.forget_locks()
    assert site.tree() == before
    left.chmod(0o700)
    assert site.run("init") == 0
    assert site.modes() == [0o700] * 2


@pytest.mark.parametrize("writable", [False, True])
def test_a_parent_that_cannot_be_read_fails_the_making_only_if_an_entry_could_be_made_there(
    tmp_path, monkeypatch, writable
):
    directory = tmp_path / "journal"
    directory.mkdir(mode=0o700)

    class Unreadable(Filesystem):
        def fsync_dir(self, path: str) -> None:
            if path == str(tmp_path):
                raise PermissionError(errno.EACCES, "not to be read", path)
            REAL.fsync_dir(path)

    monkeypatch.setattr(os, "access", lambda path, mode: writable)

    if writable:
        with pytest.raises(PermissionError):
            initialise.make_directories(str(directory), fs=Unreadable())
    else:
        initialise.make_directories(str(directory), fs=Unreadable())


@pytest.mark.parametrize("form", ["start", "recover"])
def test_no_other_form_makes_a_missing_journal_directory(tmp_path, form):
    site = Site(tmp_path)
    before = site.tree()

    assert site.run(form) == start.EXIT_REFUSED

    after = site.tree()
    after.pop("data/catalogue.db.lock", None)  # a1's lock file, which a refusal may leave (P.3)
    assert (after, site.served) == (before, 0)


# --- an open directory is refused ---------------------------------------------------------------------


@pytest.mark.parametrize("form", ["start", "init", "recover"])
@pytest.mark.parametrize("which", STORES)
def test_an_open_directory_is_refused_and_nothing_is_written(tmp_path, capsys, agreeing_stores, which, form):
    site = Site(tmp_path)
    assert site.run("init") == 0
    if form == "init":  # over nothing, and the other directory is not there to be made
        other = "marks" if which == "journal" else "journal"
        site.directories[other] = site.disk / "not-there" / other
        for store_file in (*site.directories[which].iterdir(), *(site.root / "data").glob("catalogue.db*")):
            store_file.unlink()
        agreeing_stores.damaged(site.root / "data" / "catalogue.db")  # removed, its journal with it
    site.forget_locks()
    capsys.readouterr()
    directory = site.directories[which]

    for mode in (0o750, 0o705):
        directory.chmod(mode)
        before = site.tree()

        status = site.run(form, catalogue="fresh.db" if form == "init" else "catalogue.db")

        assert status == start.EXIT_REFUSED
        assert f"controller: directory_not_private: {directory} " in capsys.readouterr().err
        assert (site.tree(), site.served) == (before, 0)
        directory.chmod(0o700)

    # closed again, the same command goes through
    assert site.run(form, catalogue="fresh.db" if form == "init" else "catalogue.db") == 0, capsys.readouterr().err


# --- one controller on a journal ----------------------------------------------------------------------


@pytest.mark.parametrize("catalogue", ["catalogue.db", "other.db", "not-a-database.db"])
@pytest.mark.parametrize("form", ["start", "init", "recover"])
def test_a_second_controller_on_the_journal_is_refused_and_writes_nothing(tmp_path, capsys, form, catalogue):
    site = Site(tmp_path)
    assert site.run("init") == 0
    other = site.root / "data" / "other.db"
    other.touch(mode=0o600)
    store.create_catalogue(other, "e" * 32).close()
    (site.root / "data" / "not-a-database.db").write_bytes(b"not a database" * 100)
    seen: list[tuple[int, str, bool]] = []

    async def serving(controller, config, ledger) -> None:
        # beside the first controller, as it serves
        (site.root / "data" / "other.db.lock").unlink(missing_ok=True)
        capsys.readouterr()
        before = site.tree()
        status = site.run(form, catalogue=catalogue)
        seen.append((status, capsys.readouterr().err, site.tree() == before))

    assert site.run("start", serve=serving) == 0

    held = site.directories["journal"]
    refusal = f"controller: controller_locked: another process holds {held}\n"
    assert seen == [(start.EXIT_REFUSED, refusal, True)]
    # the lock goes with its holder
    assert site.run("start") == 0


# --- through the command as it is run ------------------------------------------------------------------


def _command_init(root: Path) -> subprocess.CompletedProcess:
    """``python -m ralphd.dist.controller --init`` over the configuration written below `root`."""
    config = {
        "listen_host": "127.0.0.1", "listen_port": 0, "catalogue": str(root / "data" / "catalogue.db"),
        "admin_socket": str(root / "admin" / "s"), "heartbeat_interval": 5, "heartbeat_deadline": 15,
        "auth": "none", "node_auth": "none",
        "journal_dir": str(root / "disk" / "journal"), "marks_dir": str(root / "disk" / "marks"),
    }
    (root / "controller.json").write_bytes(codec.canonical_dumps(config))
    return subprocess.run(
        [sys.executable, "-m", "ralphd.dist.controller", "--init", str(root / "controller.json")],
        capture_output=True, text=True, timeout=wait_bound(), check=False,
    )


def _closed_root(root: Path) -> Path:
    root.chmod(0o755)
    for name in ("data", "admin"):
        (root / name).mkdir(mode=0o700)
    return root


def test_the_command_s_init_makes_the_missing_directories_closed(tmp_path, open_umask) -> None:
    root = _closed_root(tmp_path)

    done = _command_init(root)

    assert done.returncode == 0, done.stderr
    for name in ("journal", "marks"):
        assert stat.S_IMODE((root / "disk" / name).stat().st_mode) == 0o700, name


@pytest.mark.parametrize("which", ["journal", "marks"])
def test_the_command_s_init_refuses_an_open_directory(tmp_path, which: str) -> None:
    root = _closed_root(tmp_path)
    directory = root / "disk" / which
    directory.mkdir(parents=True)
    directory.chmod(0o750)

    done = _command_init(root)

    assert done.returncode == start.EXIT_REFUSED, done.stderr
    assert f"controller: directory_not_private: {directory} " in done.stderr
    assert list(directory.iterdir()) == [] and not (root / "data" / "catalogue.db").exists()
