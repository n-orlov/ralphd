"""The controller's command over journalled stores (P.2, P.3, A.3): `--init`, the start, which keeps the
journal and the mark and applies the one entry a catalogue lacks, and the offline tool, which judges the
stores as a start does. With the witnesses of ``crash_never_refuses``, ``predecessor_fits`` and
``offline_same_table``.

The product's command keeps no journal yet, so the command is given the directories and the migrations.
"""

from __future__ import annotations

import errno
import functools
import sqlite3
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import start as command
from ralphd.dist.protocol import codec
from ralphd.dist.protocol.durable import REAL, Filesystem
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import journal, mark

pytestmark = pytest.mark.component


class Stores:
    """An installation under `root` whose commands keep a journal. `--init` is not run here."""

    def __init__(self, root: Path) -> None:
        self.root = root
        root.chmod(0o755)  # the walk that syncs the new directories' names ends here
        self.state = root / "state"
        self.state.mkdir(mode=0o700)
        (root / "admin").mkdir(mode=0o700)
        self.catalogue = self.state / "catalogue.db"
        self.journal_dir = root / "disk" / "journal"
        self.marks_dir = root / "disk" / "marks"
        self.journal = Path(journal.path_in(str(self.journal_dir)))
        self.mark = Path(mark.path_in(str(self.marks_dir)))
        self.served = 0
        self.tokens = 0
        self.fs: Filesystem = REAL  # the command's
        self.connect: dict[str, object] = {}  # the command's `connect` seam, when a test gives one

    async def _serve(self, controller, config, ledger) -> None:
        self.served += 1

    def run(self, form: str = "start", capsys=None) -> tuple[int, str]:
        config = {
            "listen_host": "127.0.0.1", "listen_port": 0, "catalogue": str(self.catalogue),
            "admin_socket": str(self.root / "admin" / "s"), "heartbeat_interval": 5, "heartbeat_deadline": 15,
            "auth": "token", "node_auth": "none", "first_admin_file": str(self.state / "first-admin"),
        }
        path = self.root / "controller.json"
        path.write_bytes(codec.canonical_dumps(config))
        self.tokens += form == "recover"
        argv = {
            "start": [str(path)],
            "init": ["--init", str(path)],
            "recover": ["--new-admin-token", str(path), "--token-file", str(self.state / f"token-{self.tokens}")],
        }[form]
        if capsys is not None:
            capsys.readouterr()
        status = command.main(
            argv, serve=self._serve, stores=command.Stores(str(self.journal_dir), str(self.marks_dir), self.fs),
            migrations=store.JOURNALLED, **self.connect,
        )
        return status, "" if capsys is None else capsys.readouterr().err

    def ran(self, form: str = "start") -> None:
        assert self.run(form)[0] == 0

    def entries(self) -> int:
        found = journal.read(str(self.journal))
        assert found is not None and found.bad is None
        return len(found.entries)

    def counted(self) -> int:
        return mark.read(str(self.mark)).entries

    def position(self) -> int:
        conn = sqlite3.connect(self.catalogue)
        try:
            return conn.execute("SELECT position FROM catalogue_meta").fetchone()[0]
        finally:
            conn.close()

    def tokens_stored(self) -> int:
        conn = sqlite3.connect(self.catalogue)
        try:
            return conn.execute("SELECT COUNT(*) FROM api_tokens").fetchone()[0]
        finally:
            conn.close()

    def kept(self) -> dict[Path, bytes]:
        """What each store holds now, kept in memory: a copy beside them would be judged as a catalogue."""
        return {path: path.read_bytes() for path in (self.catalogue, self.journal, self.mark)}

    def put_back(self, kept: dict[Path, bytes], *paths: Path) -> None:
        for path in paths:
            for beside in (f"{path}-wal", f"{path}-shm"):
                Path(beside).unlink(missing_ok=True)
            path.write_bytes(kept[path])

    def files(self) -> dict[str, bytes]:
        return {str(path): path.read_bytes() for path in (self.catalogue, self.journal, self.mark)}

    def all_three(self) -> tuple[int, int, int]:
        """The journal's entries, what the mark counts and the catalogue's position."""
        return self.entries(), self.counted(), self.position()


def made(root: Path) -> Stores:
    """Stores that `--init` made and that one start used: the first admin's token is the journal's second
    entry."""
    one = Stores(root)
    one.ran("init")
    one.ran()
    assert one.all_three() == (2, 2, 2)
    return one


def test_init_makes_the_stores_and_every_counted_change_is_journalled(tmp_path, capsys) -> None:
    one = Stores(tmp_path)

    assert one.run("init")[0] == 0
    assert (one.all_three(), one.served) == ((1, 1, 1), 0)

    one.ran()  # the first admin's token
    assert one.all_three() == (2, 2, 2)
    one.ran()  # nothing is left to do
    one.ran("recover")
    assert (one.all_three(), one.tokens_stored(), one.served) == ((3, 3, 3), 2, 2)
    # over stores that hold more than `init`, `--init` makes nothing
    status, said = one.run("init", capsys)
    assert (status, said.split(": ")[1]) == (1, "already_initialised")


def test_init_over_finished_stores_that_hold_nothing_answers_their_id(tmp_path, capsys) -> None:
    one = Stores(tmp_path)
    answers = []
    for _ in range(2):
        capsys.readouterr()
        one.ran("init")
        answers.append(capsys.readouterr().out)

    assert answers[0] == answers[1] != ""
    assert one.all_three() == (1, 1, 1)


@pytest.mark.parametrize("form", ["start", "recover"])
def test_the_entry_that_the_catalogue_lacks_is_applied_before_anything_acts(tmp_path, form: str) -> None:
    """Row 14, and one entry past the mark: a kill after the journal's append or after the mark's move."""
    one = made(tmp_path)
    before = one.kept()
    one.ran("recover")
    for lost in ((one.catalogue,), (one.catalogue, one.mark)):
        after = one.kept()
        one.put_back(before, *lost)
        assert one.position() == 2

        one.ran(form)

        grown = 1 if form == "recover" else 0
        assert one.all_three() == (3 + grown, 3 + grown, 3 + grown), lost
        assert one.tokens_stored() == 2 + grown
        one.put_back(after, one.catalogue, one.journal, one.mark)


def test_a_torn_tail_is_cut_before_anything_is_appended(tmp_path) -> None:
    one = made(tmp_path)
    with open(one.journal, "ab") as tail:
        tail.write(b'{"torn')

    one.ran("recover")

    assert one.all_three() == (3, 3, 3)


class Unreadable(Filesystem):
    """The journal's openings work `works` times and fail from then on."""

    def __init__(self, journal_path: Path, opening: str, works: int) -> None:
        self.path, self.opening, self.works = str(journal_path), opening, works
        self.seen = 0

    def _count(self, opening: str, path: str) -> None:
        if opening == self.opening and path == self.path:
            self.seen += 1
            if self.seen > self.works:
                raise OSError(errno.EIO, "the journal cannot be opened", path)

    def open_read(self, path: str):
        self._count("open_read", path)
        return super().open_read(path)

    def open_append(self, path: str) -> int:
        self._count("open_append", path)
        return super().open_append(path)


@pytest.mark.parametrize("opening", ["open_read", "open_append"])
@pytest.mark.parametrize("form", ["start", "recover"])
def test_a_journal_that_cannot_be_opened_lets_nothing_act(tmp_path, capsys, form: str, opening: str) -> None:
    """Every opening of the journal, the ledger's own included, fails in turn."""
    one = made(tmp_path)
    failed = 0
    for works in range(8):
        held, served = one.files(), one.served
        one.fs = Unreadable(one.journal, opening, works)
        status, said = one.run(form, capsys)
        one.fs = REAL
        if status == 0:
            break
        failed += 1
        assert (status, said.startswith("controller: "), one.files() == held, one.served) == (1, True, True, served), (
            works, said
        )
    assert (status, failed >= 1) == (0, True)
    one.ran()


def failing_on(statement: str) -> dict[str, object]:
    """A `connect` seam whose connections meet an I/O error at the statements that start with `statement`."""

    class Failing(sqlite3.Connection):
        def execute(self, sql, params=()):
            if sql.startswith(statement):
                raise sqlite3.OperationalError("disk I/O error")
            return super().execute(sql, params)

    return {"connect": functools.partial(sqlite3.connect, check_same_thread=False, factory=Failing)}


def test_an_entry_that_cannot_be_applied_leaves_the_catalogue_for_the_next_start(tmp_path, capsys) -> None:
    one = made(tmp_path)
    before = one.kept()
    one.ran("recover")
    one.put_back(before, one.catalogue)
    one.connect = failing_on("INSERT INTO api_tokens")

    status, said = one.run("start", capsys)

    assert (status, said.split(": ")[1], one.all_three(), one.served) == (1, "catalogue_unusable", (3, 3, 2), 1)
    one.connect = {}
    one.ran()
    assert one.all_three() == (3, 3, 3)


def test_an_init_that_sqlite_fails_is_finished_by_the_next(tmp_path, capsys) -> None:
    one = Stores(tmp_path)
    one.connect = failing_on("PRAGMA wal_checkpoint")

    status, said = one.run("init", capsys)

    assert (status, said.split(": ")[1]) == (1, "init_unfinished")
    one.connect = {}
    one.ran("init")
    assert one.all_three() == (1, 1, 1)

