"""b1's drained installation for the tests of the upgrade (B.5): its catalogue, of version 2, with a row in
every table it may have rows in, the new controller's command over it, and the upgrade in a process that
is killed (``python -m tests.component.distributed.b1_stores``).

The journal and the mark lie under ``disk``, which can lose power; the catalogue is SQLite's to sync and
lies beside it. A kill is SIGKILL, of a process of its own.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from ralphd.dist.controller import start as command
from ralphd.dist.protocol import codec
from ralphd.dist.protocol.durable import REAL, Filesystem
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import from_b1, journal, mark, reading, startup
from ralphd.testing.distfake.crashes import CUT, KILL, LOST, CrashFilesystem, Loss, Point
from tests.component.distributed.test_dist_init import MIGRATIONS, Stepper
from tests.event_wait import scaled

CATALOGUE_ID = "0123456789abcdef0123456789abcdef"
API_TOKEN, ENROLMENT_TOKENS = "rdc_t_canary-api", ("rdc_n_canary-open", "rdc_n_canary-used", "rdc_n_canary-closed")
SECRETS = (API_TOKEN, *ENROLMENT_TOKENS)
PAYLOAD = b'{"events":1}'
_SHA = hashlib.sha256(PAYLOAD).hexdigest()
_AT = "2027-01-01T00:00:00+00:00"
_NO_ARGUMENTS = hashlib.sha256(b"{}").hexdigest()


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _audited(
    number: int, principal: str, action: str, run: str, request: str, *, outcome: str = "accepted",
    reason: str | None = None, state: str | None = "final", count: int = 1,
) -> tuple:
    return (
        number, _AT, principal, principal, None, "socket", None, action, run, request, outcome, reason, state,
        None, None, None, count,
    )


def _tuple(assignment: str, epoch: int, outcome: str) -> str:
    return f'{{"assignment":"{assignment}","epoch":{epoch},"evidence":"child","final":0,"outcome":"{outcome}"}}'


# a node with a dead and a current key, a revoked one with a dead and a revoked key, and one of each
# without a key
NODES = (
    ("node-a", "inst-a", 2, None, 10, 20, None, _AT),
    ("node-b", "inst-b", 3, 10, None, None, None, None),
    ("node-c", "inst-c", 4, None, None, None, None, None),
    ("node-d", "inst-d", 5, 11, None, None, None, None),
)
NODE_KEYS = (
    ("key-a1", "node-a", "a1" * 32, 0, 6), ("key-a2", "node-a", "a2" * 32, 1, 7),
    ("key-b1", "node-b", "b1" * 32, 0, 8), ("key-b2", "node-b", "b2" * 32, 0, 9),
)
_ROWS: tuple[tuple[str, tuple[tuple, ...]], ...] = (
    ("nodes", NODES),
    ("node_keys", NODE_KEYS),
    ("jobs", (
        ("job-1", PAYLOAD, _SHA, None, "run-1", 11),
        ("job-2", PAYLOAD, _SHA, "node-a", "run-2", 12),
    )),
    ("runs", (
        ("run-1", "job-1", "node-a", "inst-a", 13),
        ("run-2", "job-2", "node-a", "inst-a", 14),
    )),
    ("assignments", (
        ("as-1", "run-1", "job-1", 1, "node-a", "inst-a", CATALOGUE_ID, 14, PAYLOAD, _SHA, "accepted"),
        ("as-2", "run-1", "job-1", 2, "node-a", "inst-a", CATALOGUE_ID, 16, PAYLOAD, _SHA, "accepted"),
        ("as-3", "run-2", "job-2", 1, "node-a", "inst-a", CATALOGUE_ID, 17, PAYLOAD, _SHA, "sent"),
    )),
    ("verdicts", (
        ("run-1", 1, "as-1", "failed", _tuple("as-1", 1, "failed"), 0, 15),
        ("run-1", 2, "as-2", "succeeded", _tuple("as-2", 2, "succeeded"), 0, 19),
        ("run-2", 1, "as-3", "aborted", _tuple("as-3", 1, "aborted"), 0, 20),
    )),
    ("completion_pending", (("as-2", "run-1", 2, "succeeded", "child", 0, _tuple("as-2", 2, "succeeded")),)),
    ("command_bindings", (
        # a1's, which has no principal, and one of b1's
        ("legacy-1", "run-1", 1, "as-1", "note", "{}", 21, '{"ok":true}', None, None, 1),
        ("cmd-2", "run-1", 2, "as-2", "release", "{}", 22, '{"ok":true}', "local", "local", 0),
        ("cmd-3", "run-2", 1, "as-3", "abort", "{}", 23, '{"ok":true}', "tok-1", "ops", 0),
    )),
    ("run_summaries", (("run-1", '{"state":"succeeded"}'),)),
    ("events", ()),
    ("event_cursors", ()),
    ("connection_attempts", (("inst-a", 4),)),
    ("node_disconnects", ((1, "node-a", 1, "closed", _AT),)),
    ("api_tokens", (
        ("tok-1", "ops", "admin", None, token_hash(API_TOKEN), "bootstrap", 100, 900, None, 24),
        ("tok-2", "eyes", "viewer", '["runs"]', token_hash("gone"), "tok-1", 101, 901, 500, 25),
    )),
    ("enrolment_tokens", (
        ("ent-1", "node-e", token_hash(ENROLMENT_TOKENS[0]), "local", 102, 902, "open", None, 26),
        ("ent-2", "node-a", token_hash(ENROLMENT_TOKENS[1]), "local", 103, 903, "used", "key-a2", 27),
        ("ent-3", "node-b", token_hash(ENROLMENT_TOKENS[2]), "local", 104, 904, "closed", None, 28),
    )),
    ("request_bindings", (
        ("cmd-2", "local", "release", "run-1", _NO_ARGUMENTS, "final", None, 22),
        ("cmd-3", "tok-1", "abort", "run-2", _NO_ARGUMENTS, "final", None, 23),
        ("req-1", "local", "submit", "run-2", "e" * 64, "final", '{"run":"run-2"}', 12),
    )),
    ("audit_log", (
        _audited(1, "local", "submit", "run-2", "req-1"),
        _audited(2, "local", "release", "run-1", "cmd-2", state="pending"),
        _audited(3, "tok-1", "abort", "run-2", "cmd-3", state="pending"),
        _audited(4, "local", "submit", "run-9", "req-2", outcome="refused", reason="held", count=3),
    )),
)
GENERATION = 30


def b1_catalogue(path: str | Path) -> None:
    """Make at `path`, where nothing is or a catalogue that is replaced, b1's drained catalogue."""
    path = Path(path)
    for one in (path, path.with_name(f"{path.name}-wal"), path.with_name(f"{path.name}-shm")):
        one.unlink(missing_ok=True)
    path.touch(mode=0o600)
    store.create_catalogue(path, CATALOGUE_ID, store.MIGRATIONS).close()
    conn = sqlite3.connect(path)
    with conn:
        for table, rows in _ROWS:
            for row in rows:
                conn.execute(f"INSERT INTO {table} VALUES ({', '.join('?' * len(row))})", row)
        # a queue that is empty again, whose positions are not given twice
        conn.execute("INSERT INTO queue (position, job_id, node) VALUES (7, 'job-2', NULL)")
        conn.execute("DELETE FROM queue")
        conn.execute(
            "UPDATE catalogue_meta SET generation = ?, first_admin_generation = 24, upgraded_generation = 10",
            (GENERATION,),
        )
    conn.close()


# --- the installation and the upgrade over it -----------------------------------------------------------

ROOT = Path(__file__).resolve().parents[3]
ACTIONS = {startup.UPGRADE: from_b1.upgrade, startup.CONTINUE_UPGRADE: from_b1.continue_upgrade}


def paths_of(root: Path) -> startup.Paths:
    disk = root / "disk"
    return startup.Paths(
        mark.path_in(str(disk / "marks")), journal.path_in(str(disk / "journal")),
        str(root / "state" / "catalogue.db"),
    )


class Installation:
    """b1's installation under `root`, with its catalogue and no directory of a journal or of a mark, and
    the new controller's command over it."""

    def __init__(self, root: Path, *, directories: bool = False) -> None:
        self.root = root
        self.disk = root / "disk"
        self.paths = paths_of(root)
        for name in (self.root, self.disk, root / "state", root / "admin"):
            name.mkdir(mode=0o700, parents=True, exist_ok=True)
        # open to others: the walk that syncs what an earlier try may have made ends here, whatever is above
        self.root.chmod(0o755)
        if directories:
            for path in (self.paths.mark, self.paths.journal):
                Path(path).parent.mkdir(mode=0o700)
        b1_catalogue(self.paths.catalogue)
        self._as_new()

    def _as_new(self) -> None:
        self.served = 0
        self.config: dict = {"auth": "none", "node_auth": "none"}
        self.fs: Filesystem = REAL  # the command's

    @classmethod
    def over(cls, root: Path) -> Installation:
        """The one that is under `root` already."""
        one = cls.__new__(cls)
        one.root, one.disk, one.paths = root, root / "disk", paths_of(root)
        one._as_new()
        return one

    async def _serve(self, controller, config, ledger) -> None:
        self.served += 1

    def run(self, form: str = "start", **seams) -> int:
        config = {
            "listen_host": "127.0.0.1", "listen_port": 0, "catalogue": self.paths.catalogue,
            "admin_socket": str(self.root / "admin" / "s"), "heartbeat_interval": 5, "heartbeat_deadline": 15,
            **self.config,
        }
        path = self.root / "controller.json"
        path.write_bytes(codec.canonical_dumps(config))
        argv = {
            "start": [str(path)],
            "init": ["--init", str(path)],
            "recover": ["--new-admin-token", str(path), "--token-file", str(self.root / "token")],
        }[form]
        stores = command.Stores(os.path.dirname(self.paths.journal), os.path.dirname(self.paths.mark), self.fs)
        return command.main(argv, serve=self._serve, stores=stores, **{"migrations": MIGRATIONS, **seams})

    def refused(self, capsys, form: str = "start", **seams) -> tuple[str, str]:
        capsys.readouterr()
        status = self.run(form, **seams)
        said = capsys.readouterr().err
        assert status == command.EXIT_REFUSED, (form, status, said)
        return said.split(": ")[1], said

    def started(self, capsys) -> None:
        served = self.served
        assert self.run() == 0, capsys.readouterr().err
        assert self.served == served + 1

    def files(self) -> dict[str, bytes | None]:
        """Every file and directory but the catalogue's lock, the admin socket's and the command's
        configuration."""
        exempt = (os.path.basename(self.paths.catalogue) + ".lock", "controller.json", "admin")
        return {
            str(path.relative_to(self.root)): path.read_bytes() if path.is_file() else None
            for path in sorted(self.root.rglob("*"))
            if not path.name.endswith("-shm") and path.name not in exempt
        }

    def mark(self) -> mark.Mark | None:
        return mark.read(self.paths.mark)

    def rows(self, sql: str) -> list[tuple]:
        conn = sqlite3.connect(self.paths.catalogue)
        try:
            return conn.execute(sql).fetchall()
        finally:
            conn.close()

    def entries(self) -> tuple[journal.Entry, ...]:
        found = journal.read(self.paths.journal)
        assert found.bad is None
        return found.entries

    def stores(self) -> tuple:
        """The three stores of a finished upgrade, with what differs from one upgrade to the next, the journal's
        id, the clock readings and with them the digests, checked and left out."""
        found, entries = self.mark(), self.entries()
        last = entries[-1]
        assert found == mark.Mark(mark.READY, found.journal, 2, last.digest)
        assert self.rows("SELECT schema_version, position, digest, journal_id FROM catalogue_meta") == [
            (3, 2, last.digest, found.journal)]
        conn = sqlite3.connect(self.paths.catalogue)
        try:
            dump = [line.replace(found.journal, "<journal>").replace(last.digest, "<digest>")
                    for line in conn.iterdump()]
        finally:
            conn.close()
        said = [
            (entry.position, entry.statements, [
                {**fact, "journal": "<journal>"} if fact["fact"] == "init" else fact for fact in entry.facts])
            for entry in entries
        ]
        return dump, said, [name for name in self.files() if name != "token"]


def killed(one: Installation, where: str, loss: str = "killed") -> None:
    """The upgrade of `one`, or the rest of it, in a process that is killed at `where`: a statement of
    `STATEMENTS`, or `after-<k>` or `before-<k>` of the seam's operations; or the whole start, at a point of
    `MAKING`."""
    child = subprocess.run(
        [sys.executable, "-m", "tests.component.distributed.b1_stores", str(one.root), where, loss],
        cwd=ROOT, timeout=scaled(10), capture_output=True, text=True, check=False)
    assert child.returncode == -signal.SIGKILL, (child.returncode, child.stderr)


def copy_of(root: Path, to: Path) -> Installation:
    """A test's own copy, at `to`, of the installation that a process left under `root`. Nothing stored
    names the place, and what was there counts as durable for a test that loses power later on."""
    shutil.copytree(root, to)
    return Installation.over(to)


@pytest.fixture(scope="module")
def ahead_of_the_position(tmp_path_factory):
    """The root of an installation whose upgrade was killed ahead of the catalogue's position: one process
    for a module, and `copy_of` it for each test."""
    one = Installation(tmp_path_factory.mktemp("killed") / "one")
    killed(one, "ahead-of-the-position")
    return one.root


def _made(directory: str) -> list[tuple[str, str]]:
    """The steps that make a missing `directory` in ``disk``, and sync what an earlier try may have made."""
    return [
        ("lstat", directory), ("lstat", "."), ("make_dir", directory), ("fsync_dir", "."),
        ("lstat", "."), ("fsync_dir", ".."), ("lstat", ".."),
    ]


def _replaced() -> list[tuple[str, str]]:
    """The steps of a write of the ``upgrading`` or ``ready`` mark."""
    steps = ("create_temp", "write", "fsync", "close", "rename")
    return [*((step, "marks/mark.json") for step in steps), ("fsync_dir", "marks")]


TEMPORARY = "journal/.journal-upgrade.<id>.tmp"
# the seam's steps of an upgrade over b1's installation, in B.5's order; SQLite's are between them
STEPS: list[tuple[str, str]] = [
    *_made("journal"), *_made("marks"),
    ("list_dir", "marks"), *_replaced(),  # upgrading; then the migration
    ("lstat", TEMPORARY), ("fsync_dir", "journal"),
    *((step, TEMPORARY) for step in ("create", "write", "fsync", "close")),
    ("rename_new", "journal/journal.jsonl"), ("fsync_dir", "journal"),  # then the position
    *_replaced(),  # ready
]
MARKED = STEPS.index(("fsync_dir", "marks")) + 1  # the step that makes the upgrading mark durable
NAMING = [k for k, (step, _) in enumerate(STEPS, 1) if step in ("rename", "rename_new", "fsync_dir")]
# the looks that find nothing: there is no "after" an operation that raised
LOOKS = [k for k, (step, path) in enumerate(STEPS, 1) if step == "lstat" and path in ("journal", "marks", TEMPORARY)]
LOOKS = [k for k in LOOKS if STEPS[k - 2][0] != "make_dir"]
KILLS = [f"after-{k}" for k in range(1, len(STEPS) + 1) if k not in LOOKS]
KILLS += [f"before-{k}" for k in sorted({*LOOKS, *NAMING})]
def _found(directory: str) -> list[tuple[str, str]]:
    """The steps over a `directory` of ``disk`` that is there, which sync what an earlier try may have made."""
    return [("lstat", directory), ("lstat", directory), ("fsync_dir", "."), ("lstat", "."), ("fsync_dir", ".."),
            ("lstat", "..")]


def _compared() -> list[tuple[str, str]]:
    """The steps that copy the catalogue and its ``-wal``, on which the journal is compared with it."""
    path = "../state/catalogue.db"
    reads = [(step, path) for step in ("open_read", "read_range", "read_range", "close")]
    wal = [(step, f"{path}-wal") for step, _ in reads]
    return [("lstat", path), ("lstat", path), ("lstat", f"{path}-wal"), *reads, *wal]


# the seam's steps of the rest of an upgrade whose journal is named and whose position is not stored
REST: list[tuple[str, str]] = [
    *_compared(), *_found("journal"), *_found("marks"), ("list_dir", "marks"), *_replaced(),
    *((step, "journal/journal.jsonl") for step in ("open_append", "fsync", "close")), ("fsync_dir", "journal"),
    *_replaced(),
]


# name: the statement of the catalogue's connection before which the process is killed, and the how-manieth
STATEMENTS = {
    "in-the-migration": ("UPDATE catalogue_meta SET journal_id", 1),
    "at-the-migrations-commit": ("COMMIT", 1),
    "past-the-migrations-commit": ("PRAGMA foreign_keys=ON", 2),
    "ahead-of-the-position": ("UPDATE catalogue_meta SET position", 1),
    "past-the-position": ("close", 1),
}
# the start's own steps ahead of the upgrade's: the journal's directory, made with its lock already taken
MAKING = {point.name: point for point in (
    Point("before-the-directory-is-made", "make_dir", ".journal.tmp", before=True),
    Point("the-directory-is-made", "make_dir", ".journal.tmp"),
    Point("before-it-has-its-name", "rename_new", "journal", before=True),
    Point("it-has-its-name", "rename_new", "journal"),
    Point("its-name-is-synced", "fsync_dir", "journal"),
)}
LOSSES = {"killed": None, "power-lost": LOST, "power-lost-names-kept": Loss(names=True)}


def _steps(steps: list[tuple[str, str]]) -> list[tuple[str, str]]:
    return [
        (step, re.sub(r"\.journal-upgrade\.[0-9a-f]{32}\.tmp", ".journal-upgrade.<id>.tmp", path))
        for step, path in steps
    ]


class Killing(Stepper):
    """A `Stepper` whose end is the process's: SIGKILL."""

    def arm(self, point, loss=None, *, nth=1, end=CUT):
        super().arm(point, loss, nth=nth, end=KILL)


def upgrade_in_process(one: Installation, fs: Stepper, where: str = "", loss: str = "killed", connect=None) -> None:
    """What an ordinary start does to upgrade `one`, on `fs`, which ends at `where`."""
    found = reading.read(one.paths, init=False, migrations=MIGRATIONS, fs=fs)
    action = ACTIONS[startup.decide(found).action]
    fs.begin()
    if where.startswith(("after-", "before-")):
        side, k = where.split("-")
        fs.die = (int(k), side == "before", LOSSES[loss])
    given = {} if connect is None else {"connect": connect}
    action(found, migrations=MIGRATIONS, now=lambda: 7, fs=fs, **given)


def _dying(statement: str, nth: int):
    seen = [0]

    def reached(said: str) -> None:
        if said.startswith(statement):
            seen[0] += 1
            if seen[0] == nth:
                os.kill(os.getpid(), signal.SIGKILL)

    class Dying(sqlite3.Connection):
        def execute(self, sql, *given):
            reached(sql)
            return super().execute(sql, *given)

        def close(self):
            reached("close")
            super().close()

    return lambda *given, **more: sqlite3.connect(*given, factory=Dying, **more)


@pytest.fixture(scope="module")
def without_a_kill(tmp_path_factory):
    """The stores of an upgrade that nothing ended."""
    one = Installation(tmp_path_factory.mktemp("unkilled") / "one")
    upgrade_in_process(one, Stepper(one.disk))
    return one.stores()


def ends_as_without(one: Installation, capsys, without_a_kill) -> None:
    """The next start finishes, with the id of the mark if one was left, and leaves what an upgrade leaves
    that nothing ended."""
    left = one.mark()
    one.started(capsys)
    assert one.stores() == without_a_kill
    assert left is None or one.mark().journal == left.journal


if __name__ == "__main__":
    _root, _where, _loss = sys.argv[1:]
    _one = Installation.over(Path(_root))
    if _where in MAKING:
        _one.fs = _fs = CrashFilesystem(_one.disk)
        _fs.arm(MAKING[_where], LOSSES[_loss], end=KILL)
        _one.run()
        sys.exit("the start ended and was not killed")
    upgrade_in_process(
        _one, Killing(_one.disk), _where, _loss,
        connect=_dying(*STATEMENTS[_where]) if _where in STATEMENTS else None)
