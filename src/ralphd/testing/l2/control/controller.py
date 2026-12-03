"""Controller: client HTTP API, worker websocket endpoint, SQLite (WAL) catalogue.

The catalogue is an index; workers own the runs. Worker<->controller protocol (JSON text frames):

  worker -> controller
    hello      {worker_id, acked: {run: seq}, last_seq: {run: seq}, summaries, held: {run: job}}
    events     {run_id, epoch, items: [[seq, data], ...]}   per-run sequence numbers, 1-based
    job_state  {job_id, run_id, state, last_seq}
    answer     {id, ok, result}                              reply to a cmd
    hb         {n}
  controller -> worker
    welcome    {resume: {run_id: committed_seq}}  what the catalogue holds: replay from here
    assign     {job_id, run_id, epoch, events, interval}
    ack        {run_id, seq}      cumulative; sent only after the batch is committed
    nack       {run_id, have}     a gap was seen: rewind to ``have``
    cmd        {id, job_id, type, text}           re-sent on every reconnect until answered
    hb         {n}

Events are accepted strictly in order (seq == committed+1): a duplicate is counted and re-acked,
a gap is nacked, so the catalogue holds each (run, seq) exactly once whatever the worker replays.
Fencing (S3), on top of the above:
  * epoch    every job row carries an ``epoch`` (1 at submit); ``POST /jobs/{id}/resume`` bumps it and
             re-assigns the SAME job to the SAME worker (runs are pinned: the catalogue's worker for
             a job never changes; if that worker is gone the resume waits for it). ``assignments``
             records each epoch with its worker; the ``assign`` frame carries it.
  * identity a run has one owner: its first job that was ever assigned (``run_owner``). A second job
             for an owned run is refused at submit, at resume and at dispatch (a stray row already in
             the catalogue is reconciled to ``refused``), never assigned to any node.
  * refusals ``events`` whose epoch is not the job's current one, from a worker the job is not pinned
             to, or for a ``node_lost`` job are answered ``reject {run_id, epoch, reason, through}`` and
             never committed; a command or write (``POST /jobs/{id}/commands|writes``, epoch defaults
             to the current one) carrying another epoch, or aimed at a ``node_lost`` job, is refused
             with 409. Every refusal is a row in ``rejects`` (GET /rejects).
  * recovery a catalogue that is gone (or not the one, see below) while its ``<db>.known`` marker remains is lost: for
             ``--recovery-window`` seconds every submission and every resume is 503 ``catalogue_recovering``, since a
             worker that has not reported yet may hold the run being submitted. A worker's report
             names the job it holds each run for (``held``); for a run the catalogue has no job of,
             that becomes an assignment of kind ``reported`` (job, node, epoch): the run stays an
             orphan (not adopted, not killed) but stays pinned -- GET /jobs/{id}[/assignments] show
             the pin, a report from another node is refused, every submission for the run is 409.
             The marker also names every worker that ever connected; losing the catalogue writes
             them to a durable fence (``<db>.fence``): until EACH of them has reported every run
             its sealed hello manifest names (``reconcile_fence``) (or the
             operator releases it, ``POST /admin/fence/release``) every submission and resume is 503
             ``catalogue_fenced`` -- after the window, and across any number of controller restarts.
             Neither a restart nor elapsed time releases it. "Lost" is decided by lineage: the
             catalogue's id and generation (advanced before any assignment reaches a node) are
             recorded in ``<db>.lineage``; a file at the path that is empty, has another id or an
             older generation (a restored backup) is lost too. While fenced nothing is dispatched; a
             fenced worker's report reconciles a restored row of a job it holds (``reconcile_held``).
             A job never assigned (refused at submission) owns no run: a restored row of it never
             stands for the job a worker reports, nor fences that worker's events.
  * gate     every path that can change a run's assignment, epoch or history cursor -- submit/replay,
             resume, dispatch, the node_lost verdict, hello reconciliation, the history-gap base and
             the cumulative ACK -- asks ONE function, ``Controller.recovery_gate``, and writes only on
             admit. A run is recovering (``recovery_state``) from every catalogue open until its
             previously pinned worker's report OF THE RUN is accepted (a refused one, or a hello
             that omits the run, ends nothing), its grace (counted from the open) expires or the
             operator releases it (``GET /catalogue`` ``recovering_runs``), and every run is
             recovering while a lost catalogue's window or fence stands. A history-gap move or an
             events frame by one worker while another pinned worker is still awaited is deferred
             (``deferred_gaps``, ``deferred_events``: nothing stored or ACKed); once none is, a
             run's deferred moves are decided together and its deferred frames nacked and re-sent. ``--gate-stub admit`` (tests only) replaces the
             gate's decision with always-admit.
  * verdict  a worker whose link has been gone for --grace seconds has its assigned/running jobs
             marked ``node_lost`` (failed); ``welcome`` tells the worker, which kills them. The
             verdict wins: later events / job_state of that epoch are refused. A resume (higher epoch)
             is the only way out of ``node_lost``. The grace period is measured over the continuous
             outage: the disconnect is recorded in the catalogue (``outages``) and a restarted
             controller schedules ``since + grace`` from it for every offline worker it knows, idle
             or not (already past: the verdict falls at once); a reconnect clears it. The verdict falls on every active job of the node whose current
             assignment existed by that deadline (one queued or resumed for it mid-outage included,
             without moving the deadline, restart or not); a job assigned after it waits for the
             node. Only a link the controller never saw go (it was itself down) gets a full grace
             from the controller's start, and that start is recorded as the outage's.
  * holes    when a run's first event of a newer epoch arrives past the committed seq, the fenced
             old-epoch events in between are recorded in ``fenced_ranges`` instead of nacked.
Live view (S8): ``GET /runs/{run_id}/stream?cursor=N`` (SSE; ``Last-Event-ID`` also works) proxies the
run's log from the worker's run service: ``sopen``/``scredit``/``sclose`` go down the worker
websocket, ``slines``/``send``/``serr`` come back (see worker.py). Each viewer owns a bounded buffer
(``--stream-window`` lines, a hard byte cap behind it); the worker may send only what the viewer
has credit for, the websocket reader never awaits a viewer, and a viewer whose socket write stays
blocked longer than ``--stall-timeout`` is DROPPED: its stream is closed, its buffer freed, and if
it ever reads again it gets the lines already handed to the socket and then ``event: dropped``
with the cursor to resume from. ``id:`` of every SSE line is the line's seq (the cursor).
Run service (S13): ``GET /workers/{id}/runs`` (list), ``GET /runs/{id}/status|tasks|iterations|logs|
artifacts``, ``GET /runs/{id}/artifacts/{path}`` (Range) and ``DELETE /runs/{id}`` are proxied to the owning
worker's run service as ``rq`` requests (see worker.py). A body comes back as binary frames the controller
buffers per request only up to ``--rq-window`` chunks (credit granted as the client consumes), so a download
of any size costs a bounded amount of controller memory, and the websocket reader never awaits a client. A
worker that is offline (or goes away mid-request, or does not answer within ``--rq-head-timeout``) yields
``503`` with ``{"history": "unavailable", "reason", "summary": <catalogue summary>}`` and header
``X-History: unavailable``; the catalogue's summary of the run is always served by ``GET /runs/{id}``.
Secrets (S14): the controller never holds a secret value. A job's ``secrets`` are ``{name, ref:
"<source>:<path>"}`` (resolved on the worker, see worker.py) or ``{name, sealed, key_id}`` (a sealed box for
ONE worker's public key, which ``GET /workers/{id}/pubkey`` serves from the key the worker announced in its
``hello``; the controller cannot open it). A plaintext ``value`` is refused (422) and never stored. Placement:
a by-ref job with no ``worker_id`` goes to an online worker that advertises every source it names, or is
stored ``refused`` with ``no_worker_with_source:<source>``; a named worker that does not advertise a source
is ``worker_lacks_source:<source>``; a sealed secret needs a named worker whose ``key_id`` matches
(``409 sealed_to_wrong_key``). The ciphertext sits in the job's stored spec only until the worker answers
``secrets_stored``; after that the assignment (and every resume) carries names and refs only. Worker keys and
sources are kept in ``meta`` rows ``worker_caps:<id>`` (no schema change).
Heartbeats run both ways; the link is declared dead (``link_log``) within --hb-window of the last
frame received (``transport.silence_watchdog``).
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import contextlib
import itertools
import json
import os
import signal
import sqlite3
import sys
import time
import urllib.parse
import uuid

import uvicorn
from fastapi import FastAPI, HTTPException, Request, WebSocket
from fastapi.responses import JSONResponse, StreamingResponse

from . import common
from . import secrets as secretlib
from .transport import silence_watchdog

# Catalogue schema: version 1 is the original index; every later version is a forward migration
# (``MIGRATIONS[n]`` takes a version n-1 catalogue to n, inside one transaction, together with the
# bump of ``meta.schema_version``). A catalogue newer than SCHEMA_VERSION is refused, never opened.
SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS workers (worker_id TEXT PRIMARY KEY, last_seen REAL);
CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, worker_id TEXT, epoch INTEGER NOT NULL,
    state TEXT NOT NULL, spec TEXT NOT NULL, last_seq INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL, reason TEXT, verdict_at REAL);
CREATE TABLE IF NOT EXISTS events (
    run_id TEXT NOT NULL, seq INTEGER NOT NULL, epoch INTEGER NOT NULL, data TEXT NOT NULL,
    PRIMARY KEY (run_id, seq));
CREATE TABLE IF NOT EXISTS commands (
    command_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, payload TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending', answer TEXT, answer_msgs INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL, answered_at REAL, epoch INTEGER);
CREATE TABLE IF NOT EXISTS link_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, worker_id TEXT NOT NULL,
    ev TEXT NOT NULL, reason TEXT);
CREATE TABLE IF NOT EXISTS assignments (
    job_id TEXT NOT NULL, epoch INTEGER NOT NULL, worker_id TEXT, created_at REAL NOT NULL,
    sent_at REAL, kind TEXT NOT NULL, PRIMARY KEY (job_id, epoch));
CREATE TABLE IF NOT EXISTS kills (
    id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL, epoch INTEGER NOT NULL,
    reason TEXT, was_alive INTEGER, ts REAL NOT NULL, UNIQUE (job_id, epoch, reason));
CREATE TABLE IF NOT EXISTS rejects (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, kind TEXT NOT NULL, job_id TEXT,
    run_id TEXT, epoch INTEGER, current INTEGER, reason TEXT NOT NULL, worker_id TEXT);
CREATE TABLE IF NOT EXISTS fenced_ranges (
    run_id TEXT NOT NULL, from_seq INTEGER NOT NULL, to_seq INTEGER NOT NULL, epoch INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS stats (key TEXT PRIMARY KEY, value INTEGER NOT NULL);
"""

# v2 (S11): the run summary table the controller rebuilds from worker reports. ``summary`` is the
# worker's own report (status.json fields), ``base_seq`` the events the catalogue never held
# (history lost with a deleted catalogue: it stays on the worker), ``stale`` is set while the
# owning worker is offline.
SCHEMA_V2 = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY, worker_id TEXT, job_id TEXT, state TEXT, phase TEXT, verdict TEXT,
    epoch INTEGER, events INTEGER NOT NULL DEFAULT 0, summary TEXT NOT NULL DEFAULT '{}',
    base_seq INTEGER NOT NULL DEFAULT 0, orphan INTEGER NOT NULL DEFAULT 0,
    stale INTEGER NOT NULL DEFAULT 0, source TEXT NOT NULL DEFAULT 'worker', updated_at REAL);
CREATE TABLE IF NOT EXISTS history_gaps (
    run_id TEXT NOT NULL, from_seq INTEGER NOT NULL, to_seq INTEGER NOT NULL, ts REAL NOT NULL);
"""

SCHEMA_VERSION = 2
MIGRATIONS = {2: SCHEMA_V2}


MARKER_SUFFIX = ".known"   # beside the catalogue: it existed once (never part of a backup/restore);
                           # its lines (JSON strings) name every worker that ever connected
INVENTORY_UNKNOWN = "*inventory*"  # outstanding: a hello whose manifest was missing or torn
FENCE_SUFFIX = ".fence"    # beside the catalogue: workers that have not yet reported since it was lost
# S3: every path that can change a run's assignment, epoch or history cursor (see recovery_gate)
GATE_KINDS = ("submit", "resume", "dispatch", "node_lost", "hello", "history_gap", "ack", "reconcile")
LINEAGE_SUFFIX = ".lineage"  # beside the catalogue: {"catalogue": id, "gen": n} of the catalogue that
                             # last gave out work; a file at that path that is not it (or older) is lost


def is_epoch(value) -> bool:
    """An assignment epoch is a JSON integer, nothing else: ``1.0`` (a float), ``"1"`` and ``true``
    are not epochs, however equal they compare. Every fence -- the job-backed one and the recovered
    one -- refuses them ``epoch_required``; none of them is ever recorded as an epoch."""
    return isinstance(value, int) and not isinstance(value, bool)


def _read_lines(path: str) -> set[str]:
    out: set[str] = set()
    try:
        with open(path) as f:
            for line in f:
                try:
                    v = json.loads(line)
                except ValueError:
                    continue
                if isinstance(v, str):
                    out.add(v)
    except FileNotFoundError:
        pass
    return out


def _write_fence(path: str, pending: set[str], outstanding: dict | None = None) -> None:
    """Durably replace (or, when nothing is pending, remove) the fence file: each fenced worker ->
    the runs an earlier (non-authoritative) hello of it left outstanding (``reconcile_fence``), so
    a controller restart still waits for THOSE reports, not merely for the worker's next hello."""
    if not pending:
        try:
            os.unlink(path)
        except FileNotFoundError:
            return
    else:
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({w: sorted((outstanding or {}).get(w, ())) for w in sorted(pending)}, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    dfd = os.open(os.path.dirname(os.path.abspath(path)) or ".", os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def _read_lineage(path: str):
    """The recorded lineage: None if there is none, False if it is unreadable, else (id, gen)."""
    try:
        with open(path) as f:
            doc = json.load(f)
        return str(doc["catalogue"]), int(doc["gen"])
    except FileNotFoundError:
        return None
    except (ValueError, KeyError, TypeError, OSError):
        return False


def _write_atomic(path: str, doc) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(doc, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    dfd = os.open(os.path.dirname(os.path.abspath(path)) or ".", os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


class CatalogueError(Exception):
    """The catalogue cannot be opened (unreadable, or written by a newer controller)."""


def _user_tables(db: sqlite3.Connection) -> set[str]:
    return {r[0] for r in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}


def stored_version(db: sqlite3.Connection) -> int:
    """0 = an empty file, 1 = the unversioned original layout, else ``meta.schema_version``."""
    tables = _user_tables(db)
    if "meta" in tables:
        row = db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        return int(row[0]) if row else 1
    return 1 if tables else 0


def _newer_error(path: str, version: int) -> CatalogueError:
    return CatalogueError(
        f"catalogue {path} has schema version {version}, newer than the {SCHEMA_VERSION} "
        f"this controller understands: refusing to open it (upgrade the controller, or "
        f"restore a backup taken by this version)")


def probe_version(path: str) -> int:
    """The stored schema version, read WITHOUT writing anything the catalogue's data lives in.

    Runs before any read-write connection exists, so a refused (newer) file keeps its main database
    bytes, its WAL and its journal mode exactly as they were. With no WAL content the file is read
    ``immutable=1`` (no locks, no ``-wal``/``-shm`` created); with a live ``-wal`` (a killed writer)
    it is read ``mode=ro``, which never writes the database or the WAL and never checkpoints -- the
    only file it may touch is the ``-shm`` index, SQLite's transient shared-memory index rebuilt from
    the WAL on every open.
    """
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return 0
    wal = path + "-wal"
    live_wal = os.path.exists(wal) and os.path.getsize(wal) > 0
    flag = "mode=ro" if live_wal else "immutable=1"
    ro = sqlite3.connect(f"file:{urllib.parse.quote(os.path.abspath(path))}?{flag}", uri=True,
                         isolation_level=None)
    try:
        ro.execute("PRAGMA busy_timeout=5000")
        return stored_version(ro)
    finally:
        ro.close()


def open_catalogue(path: str, synchronous: str = "FULL") -> sqlite3.Connection:
    try:
        version = probe_version(path)
    except sqlite3.DatabaseError as exc:
        raise CatalogueError(f"catalogue {path} is not usable: {exc}") from exc
    if version > SCHEMA_VERSION:
        raise _newer_error(path, version)  # refused before anything could modify the file
    db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    try:
        db.execute("PRAGMA busy_timeout=5000")
        version = stored_version(db)  # re-read on the connection that will migrate it
        if version > SCHEMA_VERSION:
            raise _newer_error(path, version)
        db.execute("PRAGMA journal_mode=WAL")
        # WAL + FULL: a commit survives power loss too, and the controller acks a worker's events
        # only after the commit (NORMAL would let an acked batch vanish with the OS).
        db.execute(f"PRAGMA synchronous={synchronous}")
        if version == 0:
            db.executescript("BEGIN;" + SCHEMA_V1 + "CREATE TABLE meta (key TEXT PRIMARY KEY, "
                             "value TEXT NOT NULL); INSERT INTO meta VALUES ('schema_version','1'); "
                             "COMMIT;")
            version = 1
        elif version == 1 and "meta" not in _user_tables(db):
            db.executescript("BEGIN; CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL); "
                             "INSERT INTO meta VALUES ('schema_version','1'); COMMIT;")
        for target in range(version + 1, SCHEMA_VERSION + 1):  # forward migrations, one txn each
            db.executescript(f"BEGIN; {MIGRATIONS[target]} UPDATE meta SET value='{target}' "
                             f"WHERE key='schema_version'; COMMIT;")
    except sqlite3.DatabaseError as exc:
        db.close()
        raise CatalogueError(f"catalogue {path} is not usable: {exc}") from exc
    except CatalogueError:
        db.close()
        raise
    return db


def backup_catalogue(path: str, dest: str) -> dict:
    """Online backup of a live catalogue to ``dest`` while the controller keeps writing.

    A separate read-only connection takes ONE WAL read snapshot (writers are never blocked by it),
    records a manifest of it (per-run committed seq / event count, schema version) and copies that
    same snapshot with the sqlite3 backup API in a single step (``pages=-1``: a multi-step backup
    restarts whenever another connection commits in between, which a busy controller makes endless).
    The copy is a plain, WAL-less file; the manifest is exactly "the source at the backup point".
    """
    tmp = dest + ".part"
    if os.path.exists(tmp):
        os.unlink(tmp)
    src = sqlite3.connect(f"file:{path}?mode=ro", uri=True, isolation_level=None)
    out = sqlite3.connect(tmp)
    try:
        src.execute("PRAGMA busy_timeout=5000")
        src.execute("BEGIN")  # the snapshot every statement below, and the copy, will see
        manifest = {
            "schema_version": stored_version(src),
            "runs": {r: [n, m] for r, n, m in src.execute(
                "SELECT run_id, COUNT(*), COALESCE(MAX(seq),0) FROM events GROUP BY run_id")},
            "tables": {t: src.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
                       for t in sorted(_user_tables(src))},
            "taken_at": time.time()}
        src.backup(out, pages=-1)
        src.execute("COMMIT")
        out.execute("PRAGMA journal_mode=DELETE")
    finally:
        src.close()
        out.close()
    os.replace(tmp, dest)
    return manifest


class Link:
    """One worker's live websocket, with heartbeats and a missed-heartbeat watchdog."""

    def __init__(self, ctl: Controller, ws: WebSocket):
        self.ctl, self.ws = ctl, ws
        self.worker_id: str | None = None
        self.lock = asyncio.Lock()
        self.rx = time.monotonic()
        self.dead: asyncio.Future = asyncio.get_running_loop().create_future()
        self.cmds_sent: set[str] = set()  # sent on THIS link; the next link re-sends

    def declare_dead(self, reason: str) -> None:
        if not self.dead.done():
            self.dead.set_result(reason)

    async def send(self, obj: dict) -> None:
        try:
            async with self.lock:
                await self.ws.send_text(json.dumps(obj))
        except Exception:
            self.declare_dead("closed")


class Viewer:
    """One SSE client following one run (S8): a bounded buffer fed by the worker's ``slines``."""

    def __init__(self, sid: str, run_id: str, worker_id: str, cursor: int, window: int):
        self.sid, self.run_id, self.worker_id, self.window = sid, run_id, worker_id, window
        self.expect = cursor + 1       # next seq to accept from the worker
        self.sent = cursor             # last seq fully handed to the client's socket
        self.buf: collections.deque = collections.deque()   # (seq, serialised line)
        self.bytes = 0
        self.wake = asyncio.Event()
        self.ended: dict | None = None
        self.error: str | None = None
        self.dropped: str | None = None   # reason, once dropped
        self.sending_since: float | None = None   # monotonic start of the write in progress
        self.pending_grant = 0         # lines consumed but not yet re-granted to the worker
        self.opened_at = time.monotonic()


class Call:
    """One proxied run-service request (S13): a bounded buffer of body chunks fed by the worker."""

    def __init__(self, rid: str, worker_id: str, window: int, link: Link):
        self.rid, self.worker_id, self.window, self.link = rid, worker_id, window, link
        self.head: dict | None = None
        self.chunks: collections.deque = collections.deque()
        self.ended = False
        self.error: str | None = None     # set when the body can no longer be completed
        self.wake = asyncio.Event()
        self.pending_grant = 0
        self.sending_since: float | None = None
        self.received = 0


class Controller:
    def __init__(self, db_path: str, hb_interval: float, hb_window: float, grace: float = 30.0,
                 stall_timeout: float = 5.0, stream_window: int = 256,
                 stream_max_bytes: int = 4 * 1024 * 1024, synchronous: str = "FULL",
                 rq_window: int = 16, rq_head_timeout: float = 10.0,
                 dispatch_pause: float = 0.0, recovery_window: float = 30.0,
                 crash_at: str = "", gate_stub: str = ""):
        self.db_path = db_path
        # fault injection only: "admit" replaces the recovery gate's decision with always-admit, to
        # show that the gate (not some incidental guard) is what the S3 recovery regressions need
        self.gate_stub = gate_stub
        self.crash_at = crash_at   # fault injection only: a named point where the process SIGKILLs itself
        self.dispatch_pause = dispatch_pause   # fault injection only: seconds before each job
        # S3: a catalogue that is gone while its marker remains is a LOST catalogue, not a first
        # start. Until the workers have had ``recovery_window`` seconds to report, the run
        # identities they hold are unknown here, so submissions are refused (see ``recovering``).
        marker = self.marker_path = db_path + MARKER_SUFFIX
        self.fence_path = db_path + FENCE_SUFFIX
        self.lineage_path = db_path + LINEAGE_SUFFIX
        # Lost = the file at the catalogue's path is not the catalogue that gave out the work the
        # workers may still be running: gone, empty (zero bytes), or another lineage / an older
        # generation of it (a restored backup). The path alone says nothing: see ``seal``.
        lost = os.path.exists(marker) and (not os.path.exists(db_path)
                                           or os.path.getsize(db_path) == 0)
        # The fence outlives the window and the process: every worker that ever connected may hold a
        # run this catalogue no longer knows, and only ITS OWN report (or an operator saying the
        # worker is gone) releases it -- neither a restart nor elapsed time does. Written before the
        # fresh catalogue exists, so a crash in between still finds it.
        self.known_workers = _read_lines(marker)
        self.fence_pending: set[str] = set()
        # runs a fenced worker holds that no hello of it has (acceptably) reported yet: its inventory
        # is not authoritative, so its fence stays until each is accepted (``reconcile_fence``). Kept
        # in the fence file: a restart forgets none of them
        self.partial_reports: dict[str, set[str]] = {}
        if os.path.exists(self.fence_path):
            try:
                with open(self.fence_path) as f:
                    stored = json.load(f)
                self.fence_pending = {w for w in stored if isinstance(w, str)}
                if isinstance(stored, dict):
                    self.partial_reports = {
                        w: {r for r in runs if isinstance(r, str)} for w, runs in stored.items()
                        if w in self.fence_pending and isinstance(runs, list) and runs}
            except (ValueError, OSError):
                self.fence_pending = set(self.known_workers)   # unreadable: assume the worst
        if lost:
            self.fence_pending |= self.known_workers
            self.persist_fence()
        marked = os.path.exists(marker)
        self.db = open_catalogue(db_path, synchronous)
        with open(marker, "a"):
            pass
        lineage = _read_lineage(self.lineage_path)
        cid = self.meta("catalogue_id")
        gen = int(self.meta("lineage_gen") or 0)
        if marked and not lost and (lineage is False or (lineage is None and cid is not None) or (
                lineage is not None and (cid != lineage[0] or gen < lineage[1]))):
            # a restored backup (older generation), another catalogue, a catalogue with no id where
            # one was recorded, or a lineage we cannot read: fence before this file gets a new id,
            # so a crash in between finds the mismatch again
            lost = True
            self.fence_pending |= self.known_workers
            self.persist_fence()
        if lost or cid is None:
            # a recovered catalogue starts a NEW lineage: the old backup it may be can never match
            # the record again, however often it is restored
            cid, gen = uuid.uuid4().hex, 0
            self.db.execute("INSERT OR REPLACE INTO meta VALUES ('catalogue_id', ?)", (cid,))
            self.db.execute("INSERT OR REPLACE INTO meta VALUES ('lineage_gen', '0')")
        self.catalogue_id, self.lineage_gen = cid, gen
        if lineage is None or lineage is False or lineage != (cid, gen):
            _write_atomic(self.lineage_path, {"catalogue": cid, "gen": gen})
        self._seal_due = False
        self.lost = lost
        for (w,) in self.db.execute("SELECT worker_id FROM workers"):
            self.note_known(w)
        self.recovery_window = recovery_window
        self.recovery_until = time.monotonic() + recovery_window if lost else 0.0
        self.hb_interval, self.hb_window, self.grace = hb_interval, hb_window, grace
        self.stall_timeout, self.stream_window = stall_timeout, stream_window
        self.stream_max_bytes = stream_max_bytes
        self.viewers: dict[str, Viewer] = {}
        self.calls: dict[str, Call] = {}
        self.rq_window, self.rq_head_timeout = rq_window, rq_head_timeout
        self.rids = itertools.count(1)
        self.rqstats = {"calls": 0, "chunks": 0, "bytes": 0, "dropped": 0, "unavailable": 0}
        self.sids = itertools.count(1)
        self.sstats = {"viewers_opened": 0, "viewers_dropped": 0, "stream_lines": 0,
                       "viewers_closed": 0, "stream_reopens": 0}
        self.grace_tasks: dict[str, asyncio.Task] = {}
        # the moment each worker's CURRENT continuous outage was first observed, kept in the
        # catalogue so a controller restart counts the grace period from it, not from its own start
        # (a side table, not a schema bump: an older controller simply never reads it)
        self.db.execute("CREATE TABLE IF NOT EXISTS outages (worker_id TEXT PRIMARY KEY, "
                        "since REAL NOT NULL)")
        self.caps: dict[str, dict] = {}     # worker_id -> {pubkey, key_id, sources} (S14)
        for key, value in self.db.execute("SELECT key, value FROM meta WHERE key LIKE 'worker_caps:%'"):
            self.caps[key.split(":", 1)[1]] = json.loads(value)
        self.links: dict[str, Link] = {}
        self.worker_labels: dict[str, set] = {}   # L2 C1
        self.committed: dict[str, int] = {}
        self.deferred_verdicts: set[str] = set()
        # reports whose history-gap move the gate deferred (``must_wait``):
        # run -> {reporter: {"summ": its unpinned orphan report, "acked": its position}}
        self.deferred: dict[str, dict[str, dict]] = {}
        # events frames the gate deferred (``ack`` while ``must_wait``): run -> {reporter: the seq
        # before its first deferred item}, nacked from there once the run no longer waits for anyone
        self.held_events: dict[str, dict[str, int]] = {}
        self.partial_timers: dict[str, asyncio.Task] = {}
        # when each fenced worker's FIRST non-authoritative hello arrived: its grace counts from
        # then, so reconnecting with another incomplete hello never restarts it
        self.partial_since: dict[str, float] = {}
        # ack positions a hello carried for runs it did not report: worker -> {run: acked}. They move
        # no history cursor then (``not_reported``); the worker's later ACCEPTED report of the run asks
        # the gate again (``report_accepted``), so its trimmed history is recorded as a gap and its
        # events are not nacked for good
        self.unreported_acks: dict[str, dict[str, int]] = {}
        self.enter_recovery()

    # -- S3 recovery: ONE gate for every assignment-changing path ---------------
    def enter_recovery(self) -> None:
        """The per-run recovery state, entered whenever this controller opens its catalogue (a plain
        start, a restored backup, a rebuilt catalogue): every run with a previously pinned worker --
        a job row pinned to a node in queued/assigned/running/node_lost, or a run its holder's report
        pinned (``reported_pin``) -- awaits that worker. A LOST catalogue (rebuilt or restored, see
        ``lost``) adds the catalogue-wide state: during the window, and while any known worker has
        not reported (the durable fence), EVERY run is recovering, known to this file or not, since
        any of those workers may hold it. See ``recovery_state``/``recovery_gate``."""
        self.run_recovery: dict[str, set[str]] = {}
        # every awaited worker's grace, counted from this catalogue open: by then a worker that is
        # offline has had its outage's verdict (an outage is never older than its recorded start),
        # and one that is connected but never sent an accepted report of the run stops being awaited
        self.recovery_deadline = time.time() + self.grace
        rows = self.db.execute(
            "SELECT j.run_id, j.worker_id, j.job_id FROM jobs j WHERE j.worker_id IS NOT NULL AND "
            "j.state IN ('queued','assigned','running','node_lost') AND EXISTS (SELECT 1 FROM "
            "assignments a WHERE a.job_id=j.job_id)").fetchall()
        rows += self.db.execute(
            "SELECT r.run_id, a.worker_id, a.job_id FROM runs r JOIN assignments a ON "
            "a.job_id=r.job_id AND a.kind='reported' WHERE a.worker_id IS NOT NULL").fetchall()
        for run_id, worker_id, job_id in rows:
            if self.run_owner(run_id) and self.run_owner(run_id)["job_id"] == job_id:
                self.run_recovery.setdefault(run_id, set()).add(worker_id)
        if self.run_recovery:
            self.bump("recovery_entered", len(self.run_recovery))

    def leave_recovery(self, worker_id: str, why: str, *, keep=(), only=None) -> list[str]:
        """``worker_id`` has reported or its grace has expired (or the operator released it): it is
        no longer awaited by the runs it was awaited for -- except those in ``keep`` (its report of
        that run was REFUSED: a refused report is not a report, the run stays in recovery), and,
        given ``only``, just those runs (one accepted periodic report). Returns the runs whose
        recovery this ended."""
        left = []
        for run_id, awaiting in list(self.run_recovery.items()):
            if run_id in keep or (only is not None and run_id not in only):
                continue
            awaiting.discard(worker_id)
            if not awaiting:
                del self.run_recovery[run_id]
                left.append(run_id)
        if left:
            self.bump(f"recovery_left_{why}", len(left))
        return left

    def recovery_state(self, run_id: str | None) -> dict | None:
        """The run's recovery state (None = not recovering): ``catalogue_recovering`` (a lost
        catalogue's window), ``catalogue_fenced`` (a lost catalogue, some known worker has not
        reported: it may hold any run) or ``run_recovering`` (this run's pinned worker has neither
        reported nor run out of grace since the controller opened the catalogue)."""
        wait = self.recovering()
        if wait:
            return {"state": "catalogue_recovering", "retry_after": round(wait, 3),
                    "awaiting": sorted(self.fence_pending)}
        if self.fence_pending:
            return {"state": "catalogue_fenced", "awaiting": sorted(self.fence_pending)}
        awaiting = self.run_recovery.get(run_id) if run_id is not None else None
        if awaiting:
            return {"state": "run_recovering", "awaiting": sorted(awaiting)}
        return None

    def holder(self, run_id: str) -> str | None:
        """The node a run is pinned to: its owning job's, else its holder's reported pin's."""
        job = self.job_for_run(run_id)
        if job is not None:
            return job[1]
        pin = self.reported_pin(run_id)
        return pin["worker_id"] if pin else None

    def recovery_gate(self, kind: str, run_id: str | None, *, worker_id: str | None = None,
                      fence: str | None = None, verdict: str | None = None,
                      orphan: bool = False, reported: bool = True) -> str | None:
        """THE gate: every path that can change a run's assignment, epoch or history cursor asks it
        before it writes anything, and applies the change only on ``None`` (admit). Any other answer
        is the reason the change is refused (the caller answers 503/409, or a rejected frame, and
        writes nothing) or deferred (``verdict_committed``, ``catalogue_fenced`` for a verdict).
        ``fence`` is the path's own guard's finding (an epoch or pin fence): it is decided here too,
        so no change gets past a guard except through this function.

          submit, resume  refused while the run is in any recovery state (``recovery_state``).
          dispatch        held while a lost catalogue is fenced (a restored row may be stale).
          node_lost       a grace verdict on a worker a lost catalogue still awaits is deferred
                          until its report or its release (the restored row may predate what it holds).
          hello           a worker report (hello or periodic) that its guard refused changes nothing;
                          one that would replace a committed node_lost verdict is deferred (the
                          verdict stands until a resume supersedes it); an UNPINNED orphan report
                          (``orphan``: no pin, names no job) while the run ``must_wait`` is
                          indexed but deferred (``recovery_deferred``): which reporter the run row
                          names is decided by ``apply_deferred``, newest epoch first.
          history_gap     a hello may move the run's history-gap base (and so ``welcome.resume`` and
                          the cumulative ACK), and an events frame may skip a hole, only if its report
                          of the run was accepted (a run the hello merely ACKs, with no summary of it,
                          was not reported: ``not_reported``) and it comes from the run's holder (or, with no
                          pin, its latest accepted reporter). While any OTHER previously pinned worker
                          is still awaited (``gap_wait``: a lost catalogue's fence, the run's own
                          recovery) the move is deferred (``recovery_deferred``): that worker may hold
                          the run at a newer epoch. ``apply_deferred`` re-asks once none is.
          reconcile       a worker's hello ends the catalogue-wide fence (what it holds is known) only
                          if its inventory is AUTHORITATIVE: an intact sealed manifest
                          (``common.intact_manifest``), every run it names was reported and no
                          report was refused (``inventory_incomplete`` otherwise: the fence stays
                          until the missing reports are accepted -- or, for a missing or torn
                          manifest, a later intact one --, its grace, or the operator).
          ack             an events frame is committed and cumulatively ACKed only if admitted:
                          its own fence refuses it (a ``reject`` frame); while any OTHER previously
                          pinned worker is awaited (``must_wait``) it is deferred
                          (``recovery_deferred``: not stored, not ACKed) and re-sent on a ``nack``
                          once none is (``release_held_events``)."""
        if kind not in GATE_KINDS:
            raise ValueError(f"not a gated path: {kind}")
        if self.gate_stub == "admit":   # fault injection only (tests): the always-admit stub
            return None
        if fence:
            return fence
        if kind in ("submit", "resume"):
            state = self.recovery_state(run_id)
            return state and state["state"]
        if kind == "dispatch":
            return "catalogue_fenced" if self.fence_pending else None
        if kind == "node_lost":
            return "catalogue_fenced" if worker_id in self.fence_pending else None
        if kind == "hello":
            if orphan and self.must_wait(run_id, worker_id):
                return "recovery_deferred"
            return "verdict_committed" if verdict == "node_lost" else None
        if kind == "reconcile":
            return None     # (an incomplete inventory arrived as ``fence``)
        if kind == "history_gap":
            holder = self.holder(run_id)
            if holder is None:
                row = self.db.execute("SELECT worker_id FROM runs WHERE run_id=?",
                                      (run_id,)).fetchone()
                holder = row and row[0]
            if holder is not None and holder != worker_id:
                return "not_holder"
            if not reported:    # a hello that did not report the run is no report of it
                return "not_reported"
            return "recovery_deferred" if self.must_wait(run_id, worker_id) else None
        # ack: the frame's own fence (passed in) refuses it; while another previously pinned worker
        # is awaited (``must_wait``) the frame is deferred -- that worker may hold the run at a newer
        # epoch -- and re-sent once nobody is (``release_held_events``)
        return "recovery_deferred" if self.must_wait(run_id, worker_id) else None

    def gap_wait(self, run_id: str, worker_id: str | None) -> set[str]:
        """The previously pinned workers OTHER than ``worker_id`` that a move of this run's history
        cursor still waits for: every worker a lost catalogue's fence awaits (any of them may hold
        the run), and every worker the run's own recovery awaits."""
        return (set(self.fence_pending) | set(self.run_recovery.get(run_id, ()))) - {worker_id}

    def must_wait(self, run_id: str, worker_id: str | None) -> bool:
        """A history move of this run by ``worker_id`` waits while another previously pinned
        worker is awaited (``gap_wait``) -- or while another reporter's move of the run is already
        waiting: those are decided together, newest epoch first (``apply_deferred``), never by
        which report happened to arrive last."""
        return bool(self.gap_wait(run_id, worker_id)) or any(
            w != worker_id for w in self.deferred.get(run_id, ()))

    def defer(self, run_id: str, worker_id: str, **what) -> None:
        self.deferred.setdefault(run_id, {}).setdefault(worker_id, {}).update(what)

    def apply_deferred(self) -> int:
        """Decide the deferred reports of every run that no longer waits for any other worker: with
        no pin, the newest-epoch unpinned report is what the run row shows; then each deferred
        history move asks the gate again -- the holder's (the pin's node, else that newest
        reporter) lands, any other reporter's is refused ``not_holder``."""
        n = 0
        for run_id in sorted(self.deferred):
            pending = self.deferred[run_id]
            if any(self.gap_wait(run_id, w) for w in pending):
                continue
            del self.deferred[run_id]

            def epoch(item):
                summ = item[1].get("summ") or {}
                return summ["epoch"] if is_epoch(summ.get("epoch")) else -1
            order = sorted(pending.items(), key=lambda x: (-epoch(x), x[0]))
            self.db.execute("BEGIN")
            try:
                newest = next(((w, d) for w, d in order if d.get("summ")), None)
                if newest and self.reported_pin(run_id) is None and self.job_for_run(run_id) is None:
                    self.upsert_summary(newest[0], run_id, newest[1]["summ"])
                for worker_id, d in order:
                    if d.get("acked") is not None:
                        self.note_history_gap(run_id, d["acked"], worker_id)
                        n += 1
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            self.flush_seal()
        if n:
            self.bump("deferred_applied", n)
        self.release_held_events()
        return n

    def release_held_events(self) -> None:
        """Every deferred events frame whose run no longer waits for another worker: its reporter is
        sent a ``nack`` at the committed seq -- never past the seq before its own first deferred
        item, so nothing it sent counts as committed -- and re-sends; the gate decides the frame
        again (a reporter with no link re-syncs from ``welcome.resume`` when it is back)."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        for run_id in sorted(self.held_events):
            for worker_id, before in sorted(self.held_events[run_id].items()):
                if self.must_wait(run_id, worker_id):
                    continue
                del self.held_events[run_id][worker_id]
                link = self.links.get(worker_id)
                if link is not None:
                    loop.create_task(link.send({"t": "nack", "run_id": run_id,
                                                "have": min(before, self.acked(run_id))}))
            if not self.held_events[run_id]:
                del self.held_events[run_id]

    async def recovery_grace(self) -> None:
        """The awaited workers' grace, from this catalogue open (``recovery_deadline``): a worker
        still awaited then -- connected but its accepted report never named the run -- is no longer
        awaited, and the deferred moves and frames that waited for it are decided."""
        await asyncio.sleep(max(0.0, self.recovery_deadline - time.time()))
        for worker_id in sorted({w for ws in self.run_recovery.values() for w in ws}):
            self.leave_recovery(worker_id, "grace_expired")
        self.apply_deferred()

    # -- catalogue helpers -----------------------------------------------
    def acked(self, run_id: str) -> int:
        if run_id not in self.committed:
            row = self.db.execute(
                "SELECT MAX(COALESCE((SELECT MAX(seq) FROM events WHERE run_id=?1),0), "
                "COALESCE((SELECT base_seq FROM runs WHERE run_id=?1),0))", (run_id,)).fetchone()
            self.committed[run_id] = row[0]
        return self.committed[run_id]

    def bump(self, key: str, n: int = 1) -> None:
        self.db.execute("INSERT INTO stats VALUES (?,?) ON CONFLICT(key) DO UPDATE SET "
                        "value=value+excluded.value", (key, n))

    # -- run summaries (v2): an index of what the workers report ---------------
    def upsert_summary(self, worker_id: str, run_id: str, summ: dict,
                       held: str | None = None) -> str | None:
        """Record a worker's own report of one run; returns why it was refused (None = recorded).

        The worker is the source of truth for *what the run did*, the controller for *which
        assignment is current and whether its node was lost*. For a run that has an assignment
        identity (its owning job, ``run_owner``) a report goes through the same fence as events:
        a report from another node, or for an epoch other than the current one, is refused (a row
        in ``rejects``) and changes nothing; while the owner is ``node_lost`` the row keeps the
        controller's verdict (state and verdict ``node_lost``) whatever the worker still says, until
        a resume supersedes it. A run no assigned job accounts for (a lost catalogue) is held as an
        orphan, replaced by every report -- but when the worker names the job it holds the run for
        (``held``), that job's assignment at the reported epoch is recorded (kind ``reported``) and
        pins the orphan to that worker: the run's identity survives the loss of the catalogue, and
        a report of the run from any other node is refused ``not_pinned``."""
        if held and worker_id in self.fence_pending and is_epoch(summ.get("epoch")):
            self.reconcile_held(worker_id, run_id, held, summ)
        owner = self.db.execute(
            "SELECT job_id, worker_id, epoch, state FROM jobs WHERE run_id=? AND EXISTS (SELECT 1 "
            "FROM assignments a WHERE a.job_id=jobs.job_id) ORDER BY created_at LIMIT 1",
            (run_id,)).fetchone()
        state, phase, verdict = summ.get("state"), summ.get("phase"), summ.get("verdict")
        if owner is not None:
            epoch = summ.get("epoch")
            if epoch is None:
                # no epoch yet (run dir exists, engine not started): the report says nothing about
                # any assignment, so it may fill an empty row but never replace an epoch-bearing
                # one; it only tells which node holds the run
                why = None if owner[1] == worker_id else "not_pinned"
                have = self.db.execute("SELECT epoch FROM runs WHERE run_id=?", (run_id,)).fetchone()
                if why is None and have and have[0] is not None:
                    self.db.execute("UPDATE runs SET worker_id=?, stale=0 WHERE run_id=?",
                                    (worker_id, run_id))
                    return "epoch_required"
            else:   # a node_lost owner is not itself a reason to refuse: its verdict is applied below
                why = self.fence_reason((*owner[:3], None), epoch, worker_id)
            why = self.recovery_gate("hello", run_id, worker_id=worker_id, fence=why,
                                     verdict=owner[3])
            if why == "verdict_committed":
                # deferred: the report is kept, but the controller's committed verdict stays what the
                # run shows until a resume supersedes it
                state, phase, verdict = "node_lost", "finished", "node_lost"
            elif why:
                self.reject("summary", why, owner[0], run_id, epoch, owner[2], worker_id)
                return why
        # only an assigned job accounts for a worker's run: a job refused at submission (never
        # assigned, e.g. no capable node) never ran anywhere, so a restored row of it must not mask
        # the job the worker reports it holds the run for (that run is an orphan pinned by report)
        job = owner
        reported = None
        if job is None:
            pin = self.reported_pin(run_id)
            why, have, epoch = None, None, summ.get("epoch")
            if pin is not None and pin["worker_id"] != worker_id:
                why, have = "not_pinned", pin["epoch"]
            elif pin is not None:
                # the recovered assignment fences like a job row would: an epoch older than the
                # highest one established for the run (the pin's, the catalogue row's, the newest
                # committed event's) is refused and changes nothing; a newer one is the holder's
                # resume and moves the pin on below
                have = self.established_epoch(run_id, pin)
                if epoch is not None and not is_epoch(epoch):
                    why = "epoch_required"     # 1.0 / "1" / true: not an epoch, never recorded
                elif epoch is not None and epoch < have:
                    why = "stale_epoch"
                elif epoch is None and self.db.execute(
                        "SELECT 1 FROM runs WHERE run_id=? AND epoch IS NOT NULL",
                        (run_id,)).fetchone():
                    # no epoch: says nothing about an assignment, never replaces an epoch-bearing row
                    self.db.execute("UPDATE runs SET stale=0 WHERE run_id=?", (run_id,))
                    return "epoch_required"
            elif epoch is not None and not is_epoch(epoch):
                # no assignment yet: a malformed epoch must not become the run's epoch, nor pin it
                why = "epoch_required"
            why = self.recovery_gate("hello", run_id, worker_id=worker_id, fence=why)
            if why:
                self.reject("summary", why, pin["job_id"] if pin else held, run_id, epoch, have,
                            worker_id)
                return why
            reported = pin and pin["job_id"]
            if pin is None and not held and summ.get("epoch") is not None and self.recovery_gate(
                    "hello", run_id, worker_id=worker_id, orphan=True):
                # another previously pinned worker may hold this run at a newer epoch: the report is
                # indexed, but which reporter the run row names is decided with the others' reports
                self.defer(run_id, worker_id, summ=summ)
                self.bump("reports_deferred")
            if held and summ.get("epoch") is not None and not self.db.execute(
                    "SELECT 1 FROM jobs WHERE job_id=?", (held,)).fetchone() and not self.db.execute(
                    "SELECT 1 FROM runs WHERE job_id=? AND run_id!=?", (held, run_id)).fetchone():
                if self.db.execute("INSERT OR IGNORE INTO assignments(job_id, epoch, worker_id, "
                                   "created_at, kind) VALUES (?,?,?,?,'reported')",
                                   (held, summ["epoch"], worker_id, time.time())).rowcount:
                    self.seal()
                reported = reported or held
        self.db.execute(
            "INSERT INTO runs(run_id, worker_id, job_id, state, phase, verdict, epoch, summary, "
            "orphan, stale, source, updated_at) VALUES (?,?,?,?,?,?,?,?,?,0,'worker',?) "
            "ON CONFLICT(run_id) DO UPDATE SET worker_id=excluded.worker_id, job_id=excluded.job_id, "
            "state=excluded.state, phase=excluded.phase, verdict=excluded.verdict, "
            "epoch=excluded.epoch, summary=excluded.summary, orphan=excluded.orphan, stale=0, "
            "source='worker', updated_at=excluded.updated_at",
            (run_id, worker_id, job[0] if job else reported, state, phase, verdict,
             summ.get("epoch"), json.dumps(summ, sort_keys=True), 0 if job else 1, time.time()))
        return None

    def reconcile_held(self, worker_id: str, run_id: str, held: str, summ: dict) -> None:
        """Authoritative reconciliation of a lost catalogue (the reporter is still fenced): the
        catalogue may be a restored backup whose row for ``held`` predates what the worker was
        actually given -- a job still queued (never dispatched, or dispatched to no node yet) or an
        epoch a later resume replaced. The worker's own report of the job it runs the run for is
        the fact; the row is brought to it (pinned to the worker at the reported epoch, an
        assignment of kind ``reported``) so the pin names the original job, node and epoch and no
        dispatch re-sends the stale row anywhere. A row pinned to ANOTHER node, owned by another
        job, or already at/after the reported epoch is left alone (the ordinary fence decides).
        So is a run already recovered under another job by its holder's report (``reported_pin``):
        that assignment owns the run exactly like an assigned jobs row would, so a restored row of
        some other job -- e.g. one refused at submission, which names no node or the reporter --
        is never brought over it, whatever node or epoch the report names; the recovered pin's own
        fence (``upsert_summary``/``on_events``) then decides the report and the reporter's events."""
        row = self.db.execute("SELECT run_id, worker_id, epoch, state FROM jobs WHERE job_id=?",
                              (held,)).fetchone()
        if row is None:
            return   # nothing restored to reconcile
        epoch, why = summ["epoch"], None
        pin = self.reported_pin(run_id)
        owner = self.job_for_run(run_id)
        if row[0] != run_id or row[1] not in (None, worker_id):
            why = "not_held"
        elif pin is not None and pin["job_id"] != held:
            self.bump("reconcile_pin_fenced")
            why = "reconcile_pin_fenced"
        elif owner is not None and owner[0] != held and self.db.execute(
                "SELECT 1 FROM assignments WHERE job_id=?", (owner[0],)).fetchone():
            why = "run_exists"
        elif not (epoch > row[2] or (epoch == row[2] and row[3] in ("queued", "assigned"))):
            why = "not_newer"
        if self.recovery_gate("hello", run_id, worker_id=worker_id, fence=why):
            return
        state = summ.get("state") if isinstance(summ.get("state"), str) else "running"
        self.db.execute("INSERT OR IGNORE INTO assignments(job_id, epoch, worker_id, created_at, "
                        "kind) VALUES (?,?,?,?,'reported')", (held, epoch, worker_id, time.time()))
        self.db.execute("UPDATE assignments SET worker_id=? WHERE job_id=? AND worker_id IS NULL",
                        (worker_id, held))
        self.db.execute("UPDATE jobs SET worker_id=?, epoch=?, state=?, reason=NULL WHERE job_id=?",
                        (worker_id, epoch, state, held))
        self.bump("reconciled_held")
        self.seal()

    def note_history_gap(self, run_id: str, worker_acked: int, worker_id: str | None = None,
                         report: str | None = None, reported: bool = True) -> None:
        """The worker already trimmed events the catalogue does not hold (a lost or older
        catalogue): that history stays on the worker. Resume after it instead of nacking forever.
        Moving the base moves ``welcome.resume`` and every later cumulative ACK, so it goes through
        the recovery gate: only the run's holder whose report of the run (``report`` = why it was
        refused, None = accepted) was accepted moves it; a rejected hello changes nothing."""
        have = self.acked(run_id)
        if worker_acked <= have:
            return
        fence = report
        if fence is None and self.db.execute(
                "SELECT 1 FROM rejects WHERE run_id=? AND kind='events' LIMIT 1",
                (run_id,)).fetchone():
            # the worker acked refused (fenced) events: that hole is fenced_ranges' business. Only
            # an EVENTS reject says so -- a refused submission/replay of the run (a fenced catalogue
            # recovery) refused no event, and must not leave the holder's events stalled for good
            fence = "events_fenced"
        why = self.recovery_gate("history_gap", run_id, worker_id=worker_id, fence=fence,
                                 reported=reported)
        if why == "recovery_deferred":
            # another previously pinned worker may hold the run at a newer epoch: nothing moves
            # now (welcome.resume and the ACKs stay at what is committed); re-asked once it reports
            got = self.deferred.get(run_id, {}).get(worker_id, {}).get("acked") or 0
            self.defer(run_id, worker_id, acked=max(got, worker_acked))
            self.bump("history_gaps_deferred")
            return
        if why:
            if why != "events_fenced":
                self.reject("history_gap", why, None, run_id, None, have, worker_id)
            return
        self.db.execute("INSERT INTO history_gaps(run_id, from_seq, to_seq, ts) VALUES (?,?,?,?)",
                        (run_id, have + 1, worker_acked, time.time()))
        self.db.execute("INSERT INTO runs(run_id, base_seq, events, source, updated_at) "
                        "VALUES (?,?,?,'gap',?) ON CONFLICT(run_id) DO UPDATE SET "
                        "base_seq=excluded.base_seq, events=excluded.events",
                        (run_id, worker_acked, worker_acked, time.time()))
        self.committed[run_id] = worker_acked
        self.bump("history_gaps")

    def link_event(self, worker_id: str, ev: str, reason: str | None = None) -> None:
        self.db.execute("INSERT INTO link_log(ts, worker_id, ev, reason) VALUES (?,?,?,?)",
                        (time.time(), worker_id, ev, reason))

    # -- secrets (S14) --------------------------------------------------------
    def note_caps(self, worker_id: str, hello: dict) -> None:
        caps = {"pubkey": hello.get("pubkey"), "key_id": hello.get("key_id"),
                "sources": sorted(hello.get("secret_sources") or [])}
        self.caps[worker_id] = caps
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)",
                        (f"worker_caps:{worker_id}", json.dumps(caps, sort_keys=True)))

    def place_by_ref(self, worker_id: str | None, sources: set[str]) -> tuple[str | None, str | None]:
        """(worker, refusal reason) for a job whose references need ``sources``."""
        if worker_id is not None:
            have = self.caps.get(worker_id)
            if have is not None:   # known: its advertisement is binding even while it is offline
                lacking = sorted(sources - set(have["sources"]))
                if lacking:
                    return None, f"worker_lacks_source:{','.join(lacking)}"
            return worker_id, None
        online = {w: set(c["sources"]) for w, c in self.caps.items() if w in self.links}
        missing = sorted(sources - set().union(*online.values())) if online else sorted(sources)
        if missing:
            return None, f"no_worker_with_source:{','.join(missing)}"
        fit = sorted(w for w, adv in online.items() if sources <= adv)
        if not fit:
            return None, f"no_single_worker_with_sources:{','.join(sorted(sources))}"
        return fit[0], None

    def forget_ciphertext(self, job_id: str, names: list[str]) -> None:
        row = self.db.execute("SELECT spec FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if row is None:
            return
        spec = json.loads(row[0])
        for sec in spec.get("secrets", []):
            if sec["name"] in names:
                sec.pop("sealed", None)
        self.db.execute("UPDATE jobs SET spec=? WHERE job_id=?", (json.dumps(spec), job_id))

    # -- commit path ------------------------------------------------------
    # a job owns its run iff it was ever assigned (an ``assignments`` row): a job refused at submission
    # for want of a capable node never was; one a worker refused at its epoch (run dir locked) was,
    # and keeps the run. Among assigned jobs the first one wins (a catalogue holding two is reconciled).

    def note_known(self, worker_id: str) -> None:
        """Remember durably, beside the catalogue, that this worker exists (it may hold runs)."""
        if worker_id in self.known_workers:
            return
        with open(self.marker_path, "a") as f:
            f.write(json.dumps(worker_id) + "\n")
            f.flush()
            os.fsync(f.fileno())
        self.known_workers.add(worker_id)

    def fence_release(self, worker_id: str) -> bool:
        """The worker's own report has reconciled what it holds (or the operator declared it gone)."""
        if worker_id not in self.fence_pending:
            return False
        self.fence_pending.discard(worker_id)
        self.partial_reports.pop(worker_id, None)
        self.partial_since.pop(worker_id, None)
        self.persist_fence()
        return True

    def persist_fence(self) -> None:
        _write_fence(self.fence_path, self.fence_pending, self.partial_reports)

    def reconcile_fence(self, worker_id: str, outstanding=()) -> bool:
        """End ``worker_id``'s catalogue-wide fence -- through the gate, and only on an AUTHORITATIVE
        inventory: ``outstanding`` are the runs it holds whose report is missing (unreadable status,
        no summary, a run its hello names only by an ack position, a run an earlier hello left
        outstanding that this one omits) or was refused. While any is outstanding the fence stays: a
        restored unpinned job may be a run it holds, so nothing is dispatched, replayed or resumed onto
        another node. It ends on the accepted report of the last outstanding run, on the worker's
        grace counted from its FIRST incomplete hello (``partial_expired``: it stayed connected and
        still never reported), or the operator's release. Returns True when the fence is (now) not
        held by this worker."""
        outstanding = set(outstanding)
        if worker_id not in self.fence_pending:
            self.partial_reports.pop(worker_id, None)
            self.partial_since.pop(worker_id, None)
            return True
        why = self.recovery_gate("reconcile", None, worker_id=worker_id,
                                 fence="inventory_incomplete" if outstanding else None)
        timer = self.partial_timers.pop(worker_id, None)
        if timer is not None:
            timer.cancel()
        if why:
            if self.partial_reports.get(worker_id) != outstanding:
                self.partial_reports[worker_id] = outstanding
                self.persist_fence()
            since = self.partial_since.setdefault(worker_id, time.monotonic())
            self.bump("fence_kept_incomplete")
            try:
                self.partial_timers[worker_id] = asyncio.get_running_loop().create_task(
                    self.partial_expired(worker_id, self.grace - (time.monotonic() - since)))
            except RuntimeError:
                pass
            return False
        self.fence_release(worker_id)
        return True

    def outstanding_reports(self, worker_id: str, hello: dict, refused: dict) -> set[str]:
        """The runs ``worker_id`` holds that its hello did not authoritatively report: a status it
        could not read (``unreadable``), a run it names -- held, or only by an ack position
        (``acked``/``last_seq``: it has that run's events) -- with no summary, a run an EARLIER hello
        of it left outstanding that this one did not report and have accepted (omitting a run is no
        report of it), and a report the controller refused for a run it has no OTHER holder for (a
        stale or foreign copy of a run the controller already pins to another node is accounted for:
        that refusal tells it what the worker holds). A run it OMITS entirely is accounted for only
        by an intact manifest (``inventory``, sealed by the worker before any field could be torn):
        every manifest run without a summary is outstanding, and a hello with no manifest or a torn
        one leaves the whole inventory unknown (``INVENTORY_UNKNOWN``) until a later intact one."""
        summaries = set(hello.get("summaries", {}))
        named = (set(hello.get("held", {})) | set(hello.get("acked", {}))
                 | set(hello.get("last_seq", {})))
        accepted = {r for r, why in refused.items() if why in (None, "verdict_committed")}
        earlier = self.partial_reports.get(worker_id, set())
        manifest = common.intact_manifest(hello)
        if manifest is None:
            # no manifest, or a torn one: what the worker holds is unknown, so no run is accounted
            # for by its absence -- a restored unpinned job may be one it holds. The inventory stays
            # unknown until a later hello with an intact manifest (or the grace, or a release)
            named |= {INVENTORY_UNKNOWN}
        else:
            earlier = earlier - {INVENTORY_UNKNOWN}
            named |= manifest
        out = set(hello.get("unreadable", ())) | (named - summaries) | (earlier - accepted)
        for run_id, why in refused.items():
            if why in (None, "verdict_committed"):
                continue
            holder = self.holder(run_id)
            if holder is None or holder == worker_id:
                out.add(run_id)
        return out

    def report_accepted(self, worker_id: str, run_id: str) -> bool:
        """A later accepted report of ``run_id`` by a worker whose hello left it outstanding."""
        wacked = self.unreported_acks.get(worker_id, {}).pop(run_id, None)
        if wacked is not None:
            self.db.execute("BEGIN")
            try:
                self.note_history_gap(run_id, wacked, worker_id)
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
        left = self.partial_reports.get(worker_id)
        if left is None or run_id not in left:
            return False
        return self.reconcile_fence(worker_id, left - {run_id})

    async def partial_expired(self, worker_id: str, delay: float) -> None:
        await asyncio.sleep(max(0.0, delay))
        self.partial_timers.pop(worker_id, None)
        if worker_id in self.partial_reports and worker_id in self.links:
            self.bump("partial_expired")
            self.fence_release(worker_id)
            self.apply_deferred()
            await self.dispatch_queued()

    def meta(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def seal(self) -> None:
        """Advance the catalogue's generation and record it beside the catalogue, durably, BEFORE
        the assignment just written can reach a worker. A file restored at this path from a backup
        taken earlier carries a lower generation, so the next start knows it is lost and fences."""
        if self.db.in_transaction:   # recorded inside a transaction: sealed once it commits
            self._seal_due = True
            return
        self._seal_due = False
        self.lineage_gen += 1
        self.db.execute("INSERT OR REPLACE INTO meta VALUES ('lineage_gen', ?)",
                        (str(self.lineage_gen),))
        _write_atomic(self.lineage_path, {"catalogue": self.catalogue_id, "gen": self.lineage_gen})

    def flush_seal(self) -> None:
        if self._seal_due:
            self.seal()

    def recovering(self) -> float:
        """Seconds left of the rebuild of a lost catalogue (0 = not recovering)."""
        return max(0.0, self.recovery_until - time.monotonic())

    def run_owner(self, run_id: str) -> dict | None:
        """The assignment identity of a run, if it has one: its first job that was ever assigned,
        else a run a worker has reported that no job here accounts for (rebuilt catalogue)."""
        row = self.db.execute(
            "SELECT job_id, worker_id, epoch, state FROM jobs WHERE run_id=? AND EXISTS (SELECT 1 "
            "FROM assignments a WHERE a.job_id=jobs.job_id) ORDER BY created_at LIMIT 1",
            (run_id,)).fetchone()
        if row:
            return dict(zip(("job_id", "worker_id", "epoch", "state"), row))
        row = self.db.execute("SELECT job_id, worker_id, epoch, state FROM runs WHERE run_id=? "
                              "AND COALESCE(state,'')!='refused'", (run_id,)).fetchone()
        if row:
            return dict(zip(("job_id", "worker_id", "epoch", "state"), row))
        return None

    def reported_pin(self, run_id: str) -> dict | None:
        """The assignment a worker reported for an orphan run (a lost catalogue): the job it named
        and the node and epoch it holds the run at, the newest epoch first. None if none."""
        row = self.db.execute(
            "SELECT a.job_id, a.worker_id, a.epoch FROM runs r JOIN assignments a ON "
            "a.job_id=r.job_id AND a.kind='reported' WHERE r.run_id=? AND NOT EXISTS (SELECT 1 "
            "FROM jobs j WHERE j.job_id=a.job_id) ORDER BY a.epoch DESC LIMIT 1",
            (run_id,)).fetchone()
        return dict(zip(("job_id", "worker_id", "epoch"), row)) if row else None

    def established_epoch(self, run_id: str, pin: dict) -> int:
        """The highest epoch known for a run recovered from its holder's report (no jobs row): the
        reported assignment's, the catalogue row's, and the newest committed event's."""
        row = self.db.execute(
            "SELECT MAX(COALESCE((SELECT epoch FROM runs WHERE run_id=?1),0), "
            "COALESCE((SELECT MAX(epoch) FROM events WHERE run_id=?1),0), ?2)",
            (run_id, pin["epoch"])).fetchone()
        return row[0]

    def job_for_run(self, run_id: str):
        """(job, node, epoch, state) of the job that owns ``run_id`` -- the first one ever assigned.
        A job never assigned (refused at submission) owns nothing and is never returned: a worker's
        writes for the run are not fenced by a row that names no node and gave out no epoch."""
        return self.db.execute(
            "SELECT job_id, worker_id, epoch, state FROM jobs WHERE run_id=? AND EXISTS (SELECT 1 "
            "FROM assignments a WHERE a.job_id=jobs.job_id) ORDER BY created_at LIMIT 1",
            (run_id,)).fetchone()

    def reject(self, kind: str, reason: str, job_id=None, run_id=None, epoch=None, current=None,
               worker_id=None) -> None:
        self.db.execute("INSERT INTO rejects(ts, kind, job_id, run_id, epoch, current, reason, "
                        "worker_id) VALUES (?,?,?,?,?,?,?,?)",
                        (time.time(), kind, job_id, run_id, epoch, current, reason, worker_id))
        self.bump(f"{kind}_rejected")

    def fence_reason(self, job, epoch, worker_id) -> str | None:
        """Why a write of ``epoch`` for ``job`` from ``worker_id`` must be refused (None = ok)."""
        if job is None:
            return None  # a run nobody assigned has no epoch to fence
        _, pinned, current, state = job
        if worker_id is not None and pinned != worker_id:
            return "not_pinned"
        if not is_epoch(epoch):
            return "epoch_required"
        if epoch < current:
            return "stale_epoch"
        if epoch > current:
            return "epoch_ahead"
        if state == "node_lost":
            return "node_lost"
        return None

    async def on_events(self, link: Link, msg: dict) -> None:
        run_id, epoch = msg["run_id"], msg.get("epoch", 1)
        job = self.job_for_run(run_id)
        why = self.fence_reason(job, epoch, link.worker_id)
        pin = None if job else self.reported_pin(run_id)
        if pin is not None and pin["worker_id"] != link.worker_id:
            # an orphan run pinned by its holder's report: only that node writes it
            why, job = "not_pinned", (pin["job_id"], pin["worker_id"], pin["epoch"], None)
        elif pin is not None:
            # the holder, at an epoch older than the highest established for the run: fenced like
            # any stale epoch (a newer epoch is the holder's resume and is let through)
            have = self.established_epoch(run_id, pin)
            if not is_epoch(epoch):
                why = "epoch_required"
            elif epoch < have:
                why = "stale_epoch"
            if why:
                job = (pin["job_id"], pin["worker_id"], have, None)
        why = self.recovery_gate("ack", run_id, worker_id=link.worker_id, fence=why)
        if why == "recovery_deferred":
            # deferred, not refused: nothing stored or ACKed; re-sent on the nack that
            # ``release_held_events`` sends once the run no longer waits for another worker
            first = msg["items"][0][0] - 1 if msg["items"] else self.acked(run_id)
            held = self.held_events.setdefault(run_id, {})
            held[link.worker_id] = min(held.get(link.worker_id, first), first)
            self.bump("events_deferred")
            return
        if why:
            self.reject("events", why, job and job[0], run_id, epoch, job and job[2],
                        link.worker_id)
            through = msg["items"][-1][0] if msg["items"] else 0
            await link.send({"t": "reject", "run_id": run_id, "epoch": epoch, "reason": why,
                             "through": through})
            return
        last = self.acked(run_id)
        gap = False
        self.db.execute("BEGIN")
        try:
            for seq, data in msg["items"]:
                if seq == last + 1:
                    self.db.execute("INSERT INTO events VALUES (?,?,?,?)",
                                    (run_id, seq, epoch, json.dumps(data)))
                    last = seq
                elif seq <= last:
                    self.bump("events_dup")
                elif self.epoch_boundary(run_id, last, epoch) and not self.recovery_gate(
                        "history_gap", run_id, worker_id=link.worker_id):
                    # old-epoch events (last+1 .. seq-1) were fenced out: a recorded hole, not loss
                    self.db.execute("INSERT INTO fenced_ranges VALUES (?,?,?,?)",
                                    (run_id, last + 1, seq - 1, epoch))
                    self.bump("events_fenced_hole")
                    self.db.execute("INSERT INTO events VALUES (?,?,?,?)",
                                    (run_id, seq, epoch, json.dumps(data)))
                    last = seq
                else:
                    gap = True
                    self.bump("events_gap")
                    break
            self.db.execute("INSERT INTO runs(run_id, worker_id, events, source, updated_at) "
                            "VALUES (?,?,?,'events',?) ON CONFLICT(run_id) DO UPDATE SET "
                            "events=excluded.events", (run_id, link.worker_id, last, time.time()))
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.committed[run_id] = last
        if gap:
            await link.send({"t": "nack", "run_id": run_id, "have": last})
        await link.send({"t": "ack", "run_id": run_id, "seq": last})

    def epoch_boundary(self, run_id: str, last: int, epoch: int) -> bool:
        """True if ``epoch`` is newer than the epoch of the last committed event (a resume)."""
        if epoch < 2:
            return False
        row = self.db.execute("SELECT epoch FROM events WHERE run_id=? AND seq=?",
                              (run_id, last)).fetchone()
        return epoch > (row[0] if row else 0)

    def on_job_state(self, link: Link, msg: dict) -> None:
        job = self.db.execute("SELECT job_id, worker_id, epoch, state FROM jobs WHERE job_id=?",
                              (msg["job_id"],)).fetchone()
        if job is None:
            return
        why = self.fence_reason(job, msg.get("epoch", job[2]), link.worker_id)
        if why:  # a stale epoch, a stranger, or a job the verdict already failed
            self.reject("job_state", why, job[0], None, msg.get("epoch"), job[2], link.worker_id)
            return
        sets, args = "state=?, reason=?", [msg["state"], msg.get("reason")]
        if "last_seq" in msg:
            sets += ", last_seq=?"
            args.append(msg["last_seq"])
        self.db.execute(f"UPDATE jobs SET {sets} WHERE job_id=?", (*args, msg["job_id"]))
        # the frame passed the fence, so it speaks for the current epoch on the pinned node, which
        # is online (it sent it) -- but only the run's owning job speaks for the run's summary
        run_id = self.db.execute("SELECT run_id FROM jobs WHERE job_id=?", (job[0],)).fetchone()[0]
        if self.owns_run(job[0], run_id):
            self.db.execute("UPDATE runs SET state=?, epoch=?, worker_id=?, stale=0, updated_at=? "
                            "WHERE run_id=?", (msg["state"], job[2], job[1], time.time(), run_id))

    # -- fencing: node loss, resume ---------------------------------------
    def schedule_grace(self, worker_id: str, since: float | None = None) -> None:
        """Start the grace clock for a worker with no link. ``since`` is when its continuous outage
        began: a live disconnect records it now (``INSERT OR IGNORE`` keeps the first moment of an
        outage that is already on record); a restarted controller passes the recorded moment, so the
        deadline is ``since + grace`` however often the controller itself went away meanwhile."""
        old = self.grace_tasks.pop(worker_id, None)
        if old:
            old.cancel()
        if since is None:
            since = time.time()
            self.db.execute("INSERT OR IGNORE INTO outages(worker_id, since) VALUES (?,?)",
                            (worker_id, since))
            row = self.db.execute("SELECT since FROM outages WHERE worker_id=?",
                                  (worker_id,)).fetchone()
            since = row[0]
        deadline = since + self.grace
        self.grace_tasks[worker_id] = asyncio.create_task(self.grace_expired(worker_id, deadline))

    def cancel_grace(self, worker_id: str) -> None:
        """The link is back: the outage is over, so the next one is measured from its own start."""
        self.db.execute("DELETE FROM outages WHERE worker_id=?", (worker_id,))
        task = self.grace_tasks.pop(worker_id, None)
        if task:
            task.cancel()

    def outage_start(self, worker_id: str) -> float:
        """When the outage a restarted controller finds for ``worker_id`` began: the recorded
        disconnect, whatever was assigned to the node since (a job queued or resumed for it while it
        is gone does not move the deadline of the outage). With no record at all, now -- the
        controller was down while the link went, so it cannot have seen it -- and that moment is
        recorded, so a further restart inside the same outage keeps the same deadline."""
        self.db.execute("INSERT OR IGNORE INTO outages(worker_id, since) VALUES (?,?)",
                        (worker_id, time.time()))
        return self.db.execute("SELECT since FROM outages WHERE worker_id=?",
                               (worker_id,)).fetchone()[0]

    def restore_outages(self) -> list[str]:
        """At startup: every worker the catalogue knows that has no link is in an outage, and gets
        that outage's grace back, whether or not it holds a job right now (a job queued for it later
        in the same outage falls under the same verdict, as with no restart). Known = a recorded
        outage, a worker that ever said hello, or one an active job is assigned to. A recorded
        outage keeps its deadline (already past: the verdict falls at once, on the jobs that existed
        by then); a worker whose link the controller never saw go (it was down itself) gets a full
        grace from now, recorded so that a further restart keeps it. Returns the workers scheduled."""
        known = {w for (w,) in self.db.execute("SELECT worker_id FROM outages")}
        known |= {w for (w,) in self.db.execute("SELECT worker_id FROM workers")}
        known |= {w for (w,) in self.db.execute(
            "SELECT DISTINCT worker_id FROM jobs WHERE worker_id IS NOT NULL "
            "AND state IN ('assigned','running','queued')")}
        offline = sorted(known - set(self.links))
        for wid in offline:
            self.schedule_grace(wid, self.outage_start(wid))
        return offline

    def covered_jobs(self, worker_id: str, deadline: float) -> list[tuple[str, str]]:
        """The jobs an outage's verdict at ``deadline`` falls on: the node's active jobs whose
        current assignment existed by the deadline (assigned before the outage, or queued/resumed
        for the node during it). A job assigned after the verdict fell waits for its node, exactly
        as with no restart, so a restarted controller replaying a past deadline never reaches it."""
        return self.db.execute(
            "SELECT j.job_id, j.run_id FROM jobs j LEFT JOIN assignments a ON a.job_id=j.job_id "
            "AND a.epoch=j.epoch WHERE j.worker_id=? AND j.state IN ('assigned','running','queued') "
            "AND COALESCE(a.created_at, j.created_at) <= ? ORDER BY j.created_at",
            (worker_id, deadline)).fetchall()

    async def grace_expired(self, worker_id: str, deadline: float) -> None:
        """The outage's verdict, at ``deadline`` (its recorded start plus grace; already past: now)."""
        await asyncio.sleep(max(0.0, deadline - time.time()))
        self.grace_tasks.pop(worker_id, None)
        if worker_id in self.links:
            return
        self.leave_recovery(worker_id, "grace_expired")
        self.apply_deferred()
        now = time.time()
        rows, deferred = [], []
        for job_id, run_id in self.covered_jobs(worker_id, deadline):
            (deferred if self.recovery_gate("node_lost", run_id, worker_id=worker_id)
             else rows).append((job_id, run_id))
        if deferred:
            # a lost catalogue still awaits this worker: its restored rows may predate what it
            # holds, so the verdict waits for its report (or its release, which re-arms the grace)
            self.deferred_verdicts.add(worker_id)
            self.bump("verdicts_deferred", len(deferred))
        # the verdict and its projection into the run catalogue are ONE transaction: a crash leaves
        # either neither (the outage is still recorded, so the restart reaches the same verdict) or
        # both -- never a committed verdict that /runs does not show (see ``reproject_verdicts``)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            for job_id, run_id in rows:
                self.db.execute("UPDATE jobs SET state='node_lost', verdict_at=?, reason=? "
                                "WHERE job_id=?", (now, f"worker link gone longer than {self.grace}s",
                                                   job_id))
                self.crash_point("after_verdict")
                if self.crash_at == "verdict_committed":
                    # fault injection (tests) only: commit the verdict on its own, then die before
                    # the projection -- the state a two-write controller (the previous version) or
                    # any lost projection leaves; ``reproject_verdicts`` repairs it at startup
                    self.db.execute("COMMIT")
                    self.crash_point("verdict_committed")
                self.refuse_pending_commands(job_id, "node_lost")
                # the catalogue's run summary carries the controller's verdict for the fenced
                # (current) assignment, not the last report: an epoch dispatched but never reported
                # is the one lost
                self.project_assignment(job_id, "node_lost", now)
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.link_event(worker_id, "node_lost", ",".join(r[0] for r in rows))

    def reproject_verdicts(self) -> int:
        """Startup repair: every committed ``node_lost`` verdict of a run's assignment identity must
        be what the run catalogue shows (verdict, epoch, node). A row that is not is projected again
        -- the catalogue may come from a version that wrote the two separately, or have lost the
        projection some other way -- before any worker is heard from. Returns the rows repaired."""
        n = 0
        for job_id, run_id, worker_id, epoch in self.db.execute(
                "SELECT job_id, run_id, worker_id, epoch FROM jobs WHERE state='node_lost' "
                "AND run_id IS NOT NULL").fetchall():
            row = self.db.execute("SELECT job_id, worker_id, state, verdict, epoch FROM runs "
                                  "WHERE run_id=?", (run_id,)).fetchone()
            if self.owns_run(job_id, run_id) and (
                    row is None or tuple(row) != (job_id, worker_id, "node_lost", "node_lost", epoch)):
                self.project_assignment(job_id, "node_lost")
                n += 1
        return n

    def crash_point(self, name: str) -> None:
        if self.crash_at == name:   # fault injection (tests): die the way a power cut would
            os.kill(os.getpid(), signal.SIGKILL)

    def project_assignment(self, job_id: str, state: str, now: float | None = None) -> None:
        """Write the controller's own facts about a job's current assignment into its run summary:
        the epoch and node the controller fenced, and ``state``. ``node_lost`` is the controller's
        verdict (phase finished, verdict node_lost); any other state is a fresh assignment that
        supersedes whatever verdict the row carried. The worker's last report (``summary``) is kept
        as it was; only a report for this epoch (``upsert_summary``) replaces it."""
        run_id, worker_id, epoch = self.db.execute(
            "SELECT run_id, worker_id, epoch FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if not self.owns_run(job_id, run_id):
            return   # another job row of an owned run (a legacy catalogue) never speaks for the run
        lost = state == "node_lost"
        self.db.execute(
            "INSERT INTO runs(run_id, worker_id, job_id, state, phase, verdict, epoch, stale, "
            "source, updated_at) VALUES (?,?,?,?,?,?,?,?,'job',?) ON CONFLICT(run_id) DO UPDATE "
            "SET worker_id=excluded.worker_id, job_id=excluded.job_id, state=excluded.state, "
            "phase=excluded.phase, verdict=excluded.verdict, epoch=excluded.epoch, orphan=0, "
            "stale=excluded.stale, updated_at=excluded.updated_at",
            (run_id, worker_id, job_id, state, "finished" if lost else None,
             "node_lost" if lost else None, epoch, self.offline(worker_id), now or time.time()))

    def owns_run(self, job_id: str, run_id: str) -> bool:
        """True iff ``job_id`` is ``run_id``'s assignment identity (its first job ever assigned):
        only that job's controller facts (an epoch, a node, a verdict) are projected into the run."""
        owner = self.run_owner(run_id)
        return owner is not None and owner["job_id"] == job_id

    def offline(self, worker_id: str | None) -> int:
        """The summary's ``stale`` flag for a row pinned to ``worker_id``: set while that node has no
        live link (a row with no node yet, a queued unpinned job, is not stale)."""
        return int(worker_id is not None and worker_id not in self.links)

    def refuse_pending_commands(self, job_id: str, reason: str, below: int | None = None) -> None:
        q = "UPDATE commands SET state='rejected', answer=?, answered_at=? WHERE job_id=? " \
            "AND state='pending'"
        args: list = [json.dumps({"ok": False, "error": reason}), time.time(), job_id]
        if below is not None:
            q += " AND epoch < ?"
            args.append(below)
        self.db.execute(q, args)

    def on_answer(self, msg: dict) -> None:
        cur = self.db.execute(
            "UPDATE commands SET state='answered', answer=?, answered_at=?, "
            "answer_msgs=answer_msgs+1 WHERE command_id=? AND state='pending'",
            (json.dumps(msg.get("result")), time.time(), msg["id"]))
        if cur.rowcount == 0:  # already answered: the first answer stands
            self.db.execute("UPDATE commands SET answer_msgs=answer_msgs+1 WHERE command_id=?",
                            (msg["id"],))
            self.bump("answers_dup")

    # -- live view (S8) ------------------------------------------------------
    async def open_upstream(self, v: Viewer) -> None:
        """Ask the viewer's worker to (re)start its stream after the last line the viewer holds."""
        link = self.links.get(v.worker_id)
        if link is None:
            return  # the next link's welcome reopens every live viewer
        v.pending_grant = 0
        await link.send({"t": "sopen", "sid": v.sid, "run_id": v.run_id,
                         "cursor": v.expect - 1, "credit": max(0, v.window - len(v.buf))})

    async def reopen_viewers(self, worker_id: str) -> None:
        for v in list(self.viewers.values()):
            if v.worker_id == worker_id:
                self.sstats["stream_reopens"] += 1
                await self.open_upstream(v)

    def on_stream_frame(self, link: Link, msg: dict) -> None:
        """slines / send / serr from the worker. Never awaits on a viewer: a slow viewer cannot
        hold the websocket reader (and with it the event path) up."""
        v = self.viewers.get(msg["sid"])
        if v is None:
            asyncio.get_running_loop().create_task(link.send({"t": "sclose", "sid": msg["sid"]}))
            return
        kind = msg["t"]
        if kind == "slines":
            for seq, data in msg["items"]:
                if seq < v.expect:
                    continue  # duplicate after a reopen
                if seq > v.expect:  # a gap: restart the stream from what the viewer holds
                    asyncio.get_running_loop().create_task(self.open_upstream(v))
                    break
                line = json.dumps(data)
                v.buf.append((seq, line))
                v.bytes += len(line)
                v.expect += 1
                self.sstats["stream_lines"] += 1
            if len(v.buf) > 2 * v.window or v.bytes > self.stream_max_bytes:
                self.drop(v, "buffer_overflow")  # the worker ignored its credit: protect memory
                return
        elif kind == "send":
            v.ended = {"state": msg.get("state"), "last": msg.get("last")}
        elif kind == "serr":
            v.error = msg.get("error", "error")
        v.wake.set()

    def drop(self, v: Viewer, reason: str) -> None:
        if self.viewers.pop(v.sid, None) is None:
            return
        v.dropped = reason
        v.buf.clear()
        v.bytes = 0
        self.sstats["viewers_dropped"] += 1
        link = self.links.get(v.worker_id)
        if link is not None:
            asyncio.get_running_loop().create_task(link.send({"t": "sclose", "sid": v.sid}))
        v.wake.set()

    def release(self, v: Viewer) -> None:
        """The client is gone (or finished): free the buffer and stop the upstream stream."""
        if self.viewers.pop(v.sid, None) is None:
            return
        self.sstats["viewers_closed"] += 1
        v.buf.clear()
        v.bytes = 0
        link = self.links.get(v.worker_id)
        if link is not None:
            asyncio.get_running_loop().create_task(link.send({"t": "sclose", "sid": v.sid}))

    async def stall_watchdog(self) -> None:
        while True:
            await asyncio.sleep(max(0.05, min(0.25, self.stall_timeout / 4)))
            now = time.monotonic()
            for v in list(self.viewers.values()):
                if v.sending_since is not None and now - v.sending_since > self.stall_timeout:
                    self.drop(v, "stalled")
            for c in list(self.calls.values()):  # a client that stopped reading a download
                if c.sending_since is not None and now - c.sending_since > self.stall_timeout:
                    c.error = "client_stalled"
                    self.rqstats["dropped"] += 1
                    c.wake.set()

    # -- run service (S13) ---------------------------------------------------
    def worker_of_run(self, run_id: str) -> str | None:
        row = self.db.execute("SELECT worker_id FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if row and row[0]:
            return row[0]
        job = self.job_for_run(run_id)
        return job[1] if job else None

    async def rq_open(self, worker_id: str, op: str, **params) -> Call | None:
        """Send one request to the worker's run service; None if its link is not up."""
        link = self.links.get(worker_id)
        if link is None:
            return None
        c = Call(f"q{next(self.rids):07d}", worker_id, self.rq_window, link)
        self.calls[c.rid] = c
        self.rqstats["calls"] += 1
        await link.send({"t": "rq", "rid": c.rid, "op": op, "credit": c.window, **params})
        return c

    def rq_close(self, c: Call, cancel: bool = True) -> None:
        if self.calls.pop(c.rid, None) is None:
            return
        c.chunks.clear()
        link = self.links.get(c.worker_id)
        if cancel and not c.ended and link is not None:
            asyncio.get_running_loop().create_task(link.send({"t": "rcancel", "rid": c.rid}))

    def fail_calls(self, link: Link, reason: str) -> None:
        """This link is gone: every request still waiting on it ends with ``reason`` (frames of a
        request never arrive on another link, so a reconnect does not revive it)."""
        for c in list(self.calls.values()):
            if c.link is link and not c.ended:
                c.error = c.error or reason
                c.wake.set()

    def on_rq_frame(self, link: Link, msg: dict | None, data: bytes | None) -> None:
        """rhead / rend / rerr (text) and body chunks (binary: 8-byte rid + payload). Never awaits."""
        rid = (data[:8].decode(errors="replace").strip() if data is not None else msg["rid"])
        c = self.calls.get(rid)
        if c is None or c.link is not link:
            return  # cancelled or finished: late frames are ignored
        if data is not None:
            c.chunks.append(data[8:])
            c.received += len(data) - 8
            self.rqstats["chunks"] += 1
            self.rqstats["bytes"] += len(data) - 8
            if len(c.chunks) > 2 * c.window:  # the worker ignored its credit: protect memory
                c.error = "buffer_overflow"
                c.chunks.clear()
                self.rqstats["dropped"] += 1
        else:
            kind = msg["t"]
            if kind == "rhead":
                c.head = msg
            elif kind == "rend":
                c.ended = True
            elif kind == "rerr":
                c.error = msg.get("error", "error")
        c.wake.set()

    # -- dispatch -----------------------------------------------------------
    async def dispatch_queued(self, worker_id: str | None = None) -> None:
        """Send every dispatchable job to its node. Each job is decided on the catalogue as it is at
        that moment, never on a row read earlier: every ``await`` here (a send to a slow link, the
        test-only pause) lets another dispatch, a resume or a link change run, so an earlier
        snapshot can be stale (unpinned when the job was pinned meanwhile, an older epoch, a state
        that is no longer dispatchable). From the re-read to the send there is no ``await``, so the
        decision and its catalogue writes are one step on the controller's single event loop."""
        ids = [r[0] for r in self.db.execute(
            "SELECT job_id FROM jobs WHERE state IN ('queued','assigned') ORDER BY created_at")]
        for job_id in ids:
            if self.dispatch_pause:   # fault injection (tests): widen the window between jobs
                await asyncio.sleep(self.dispatch_pause)
            if self.recovery_gate("dispatch", None):
                # a lost catalogue is not reconciled yet: a job row it holds (a restored backup's
                # queued job, an epoch a resume since replaced) may be a run a fenced worker still
                # runs, so nothing is sent until every known worker has reported (or is released)
                self.bump("dispatch_fenced")
                return
            row = self.db.execute("SELECT run_id, worker_id, epoch, spec, state FROM jobs WHERE "
                                  "job_id=?", (job_id,)).fetchone()
            if row is None or row[4] not in ("queued", "assigned"):
                continue   # aborted, refused, node_lost or running since the list was read
            run_id, wanted, epoch, spec, _ = row
            owner = self.run_owner(run_id)
            if owner is not None and owner["job_id"] != job_id:
                # a second job row for an owned run (e.g. a catalogue written before submissions were
                # checked): reconciled to refused, never assigned, so never a second engine
                reason = f"run_exists:{owner['job_id']}"
                self.db.execute("UPDATE jobs SET state='refused', reason=? WHERE job_id=?",
                                (reason, job_id))
                self.reject("assign", reason, job_id, run_id, epoch, owner["epoch"], wanted)
                self.bump("duplicate_runs")
                continue
            need = set(json.loads(spec).get("labels") or [])   # L2 C1
            if wanted is None and need:
                target = next((w for w in self.links
                               if need <= self.worker_labels.get(w, set())), None)
            else:
                target = wanted if wanted in self.links else (
                    next(iter(self.links), None) if wanted is None else None)
            if target is None or (worker_id and target != worker_id):
                continue   # a pinned job waits for ITS node; it is never handed to another one
            # the pin is a compare-and-set: set once, by the first dispatch that picks a node, and
            # never moved (the job row and every assignment row of the job keep that node)
            if self.db.execute("UPDATE jobs SET worker_id=?, state='assigned' WHERE job_id=? AND "
                               "epoch=? AND (worker_id IS NULL OR worker_id=?)",
                               (target, job_id, epoch, target)).rowcount != 1:
                self.bump("dispatch_pin_conflicts")
                continue
            self.db.execute("UPDATE assignments SET worker_id=?, sent_at=COALESCE(sent_at, ?) "
                            "WHERE job_id=? AND epoch=? AND (worker_id IS NULL OR worker_id=?)",
                            (target, time.time(), job_id, epoch, target))
            # the run summary names the node the run is now pinned to (an unpinned submission's
            # row had none), so the node's loss marks it stale and its verdict lands on it
            self.db.execute("UPDATE runs SET worker_id=?, stale=0 WHERE run_id=? AND job_id=?",
                            (target, run_id, job_id))
            self.seal()   # the lineage covers this assignment before it can reach the node
            await self.links[target].send(
                {"t": "assign", "job_id": job_id, "run_id": run_id, "epoch": epoch,
                 **json.loads(spec)})

    async def dispatch_commands(self, only_command: str | None = None) -> None:
        """Send every unanswered command whose job sits on a connected worker, once per link."""
        q = ("SELECT c.command_id, c.job_id, c.payload, j.worker_id, c.epoch, j.epoch FROM "
             "commands c JOIN jobs j "
             "ON j.job_id=c.job_id WHERE c.state='pending'")
        args: tuple = ()
        if only_command:
            q += " AND c.command_id=?"
            args = (only_command,)
        for cid, job_id, payload, worker_id, c_epoch, j_epoch in self.db.execute(
                q + " ORDER BY c.created_at", args).fetchall():
            link = self.links.get(worker_id)
            if link is None or cid in link.cmds_sent:
                continue
            # re-checked after every await above: a resume may have refused it meanwhile
            if self.db.execute("SELECT 1 FROM commands WHERE command_id=? AND state='pending'",
                               (cid,)).fetchone() is None:
                continue
            link.cmds_sent.add(cid)
            await link.send({"t": "cmd", "id": cid, "job_id": job_id, "epoch": c_epoch,
                             **json.loads(payload)})


RUN_COLS = ("SELECT run_id, worker_id, job_id, state, phase, verdict, epoch, events, summary, "
            "base_seq, orphan, stale, source, updated_at FROM runs")


def run_doc(row) -> dict:
    keys = ("run_id", "worker_id", "job_id", "state", "phase", "verdict", "epoch", "events",
            "summary", "base_seq", "orphan", "stale", "source", "updated_at")
    doc = dict(zip(keys, row))
    doc["summary"] = json.loads(doc["summary"])
    doc["orphan"], doc["stale"] = bool(doc["orphan"]), bool(doc["stale"])
    return doc


def create_app(db_path: str, hb_interval: float = 0.5, hb_window: float = 2.0,
               grace: float = 30.0, stall_timeout: float = 5.0, stream_window: int = 256,
               synchronous: str = "FULL", rq_window: int = 16,
               rq_head_timeout: float = 10.0, dispatch_pause: float = 0.0,
               recovery_window: float = 30.0, crash_at: str = "",
               gate_stub: str = "") -> FastAPI:
    ctl = Controller(db_path, hb_interval, hb_window, grace, stall_timeout, stream_window,
                     synchronous=synchronous, rq_window=rq_window,
                     rq_head_timeout=rq_head_timeout, dispatch_pause=dispatch_pause,
                     recovery_window=recovery_window, crash_at=crash_at, gate_stub=gate_stub)

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        ctl.reproject_verdicts()
        ctl.restore_outages()
        watchdog = asyncio.create_task(ctl.stall_watchdog())
        rgrace = asyncio.create_task(ctl.recovery_grace())
        try:
            yield
        finally:
            watchdog.cancel()
            rgrace.cancel()

    app = FastAPI(lifespan=lifespan)
    app.state.ctl = ctl

    @app.get("/health")
    async def health():
        return {"ok": True, "workers": sorted(ctl.links)}

    def parse_secrets(items, worker_id):
        """Validate a job's ``secrets``; returns (spec entries, worker, state, reason). Only
        references and ciphertext are kept: a plaintext value is refused before anything is stored."""
        if not isinstance(items, list):
            raise HTTPException(422, "secrets must be a list")
        out, names, sources = [], set(), set()
        for item in items:
            if not isinstance(item, dict):
                raise HTTPException(422, "a secret is an object")
            if "value" in item or "plaintext" in item:
                raise HTTPException(422, "plaintext_secret_refused: seal it to the worker's key")
            name = item.get("name")
            if not isinstance(name, str) or not secretlib.NAME_RE.match(name) or name in names:
                raise HTTPException(422, "secret name invalid or repeated")
            names.add(name)
            if ("ref" in item) == ("sealed" in item):
                raise HTTPException(422, "a secret has exactly one of ref, sealed")
            if "ref" in item:
                try:
                    sources.add(secretlib.parse_ref(item["ref"])[0])
                except secretlib.SecretError:
                    raise HTTPException(422, "bad_ref: expected <source>:<path>") from None
                out.append({"name": name, "ref": item["ref"]})
            else:
                if not isinstance(item["sealed"], str) or not worker_id:
                    raise HTTPException(422, "a sealed secret needs a worker_id (its key's owner)")
                caps = ctl.caps.get(worker_id)
                if caps is None:
                    raise HTTPException(409, {"error": "worker_key_unknown", "worker_id": worker_id})
                if item.get("key_id") != caps["key_id"]:
                    raise HTTPException(409, {"error": "sealed_to_wrong_key", "worker_id": worker_id})
                out.append({"name": name, "sealed": item["sealed"], "key_id": caps["key_id"]})
        if not sources:
            return out, worker_id, "queued", None
        placed, reason = ctl.place_by_ref(worker_id, sources)
        if reason:
            return out, worker_id, "refused", reason
        return out, placed, "queued", None

    @app.get("/workers/{worker_id}/pubkey")
    async def worker_pubkey(worker_id: str):
        caps = ctl.caps.get(worker_id)
        if caps is None:
            raise HTTPException(404, "no such worker")
        return {"worker_id": worker_id, **caps, "online": worker_id in ctl.links}

    def refuse_gated(kind, why, job_id, run_id, epoch, current, worker_id):
        """Answer a submission/resume the recovery gate (``Controller.recovery_gate``) did not admit:
        503 with the reason -- nothing stored, nothing sent; the caller retries."""
        ctl.reject(kind, why, job_id, run_id, epoch, current, worker_id)
        state = ctl.recovery_state(run_id) or {}
        if why == "catalogue_recovering":
            # the catalogue was lost and workers are still reporting what they hold: a run that
            # only a worker not yet back knows about cannot be told from a new one
            ctl.bump("recovering_refusals")
            wait = state.get("retry_after", 0.0)
            raise HTTPException(503, {"error": why, "run_id": run_id, "retry_after": wait},
                                headers={"Retry-After": f"{wait:.3f}"})
        if why == "catalogue_fenced":
            # the window is over but a worker that may hold the run has not reported: still no
            # second engine; only that worker's report (or an operator release) lifts this
            ctl.bump("fenced_refusals")
        else:
            ctl.bump("run_recovering_refusals")
        raise HTTPException(503, {"error": why, "run_id": run_id,
                                  "awaiting": state.get("awaiting", [])},
                            headers={"Retry-After": "1"})

    @app.post("/jobs", status_code=202)
    async def submit(body: dict):
        job_id = body.get("job_id")
        if not job_id:
            raise HTTPException(422, "job_id required")
        spec = {"events": int(body.get("events", 0)), "interval": float(body.get("interval", 0.05)),
                "pad": int(body.get("pad", 0))}
        if body.get("workdir"):
            spec["workdir"] = str(body["workdir"])
        if body.get("labels"):   # L2 C1
            spec["labels"] = sorted(str(x) for x in body["labels"])
        if body.get("engine"):   # L2 C2
            spec["engine"] = body["engine"]
        worker_id = body.get("worker_id")
        state, reason = "queued", None
        if "secrets" in body:
            spec["secrets"], worker_id, state, reason = parse_secrets(body["secrets"], worker_id)
        run_id = body.get("run_id", job_id)
        why = ctl.recovery_gate("submit", run_id, worker_id=worker_id)
        if why:
            refuse_gated("submit", why, job_id, run_id, 1, None, worker_id)
        owner = ctl.run_owner(run_id)
        if owner and (owner["job_id"] != job_id or ctl.reported_pin(run_id)):
            # one authoritative assignment identity per run: the run is pinned to its first job, node
            # and epoch counter, and a second submission is refused, never a second engine
            ctl.reject("submit", f"run_exists:{owner['job_id']}", job_id, run_id, 1, owner["epoch"],
                       worker_id)
            ctl.bump("duplicate_runs")
            raise HTTPException(409, {"error": "run_exists", "run_id": run_id, **owner})
        if ctl.db.execute("SELECT 1 FROM assignments WHERE job_id=? AND kind='reported'",
                          (job_id,)).fetchone():
            raise HTTPException(409, "job exists")   # a worker holds a run under this job id
        try:
            ctl.db.execute(
                "INSERT INTO jobs(job_id, run_id, worker_id, epoch, state, spec, created_at, reason) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (job_id, body.get("run_id", job_id), worker_id, 1, state,
                 json.dumps(spec), time.time(), reason))
        except sqlite3.IntegrityError:
            raise HTTPException(409, "job exists")
        if state == "refused":   # nothing is assigned; the reason is the answer
            ctl.db.execute("INSERT INTO runs(run_id, worker_id, job_id, state, epoch, source, "
                           "updated_at) VALUES (?,?,?,'refused',1,'job',?) ON CONFLICT(run_id) DO "
                           "UPDATE SET job_id=excluded.job_id, state='refused'",
                           (body.get("run_id", job_id), None, job_id, time.time()))
            ctl.bump("secret_refusals")
            return await job(job_id)
        ctl.db.execute("INSERT INTO assignments(job_id, epoch, worker_id, created_at, kind) "
                       "VALUES (?,?,?,?,?)", (job_id, 1, worker_id, time.time(), "assign"))
        ctl.seal()
        ctl.db.execute("INSERT INTO runs(run_id, worker_id, job_id, state, epoch, stale, source, "
                       "updated_at) VALUES (?,?,?,'queued',1,?,'job',?) ON CONFLICT(run_id) DO "
                       "UPDATE SET job_id=excluded.job_id, worker_id=excluded.worker_id, "
                       "state='queued', epoch=1, stale=excluded.stale",
                       (body.get("run_id", job_id), worker_id, job_id, ctl.offline(worker_id),
                        time.time()))
        await ctl.dispatch_queued()
        return await job(job_id)

    @app.get("/jobs/{job_id}")
    async def job(job_id: str):
        row = ctl.db.execute(
            "SELECT job_id, run_id, worker_id, epoch, state, last_seq, reason, verdict_at FROM jobs "
            "WHERE job_id=?", (job_id,)).fetchone()
        keys = ("job_id", "run_id", "worker_id", "epoch", "state", "last_seq", "reason",
                "verdict_at")
        if not row:
            # a job known only from a worker's report (a lost catalogue): its pin and the worker's
            # account of the run, read-only (no spec here, so it cannot be resumed or commanded)
            rep = ctl.db.execute(
                "SELECT r.run_id FROM runs r JOIN assignments a ON a.job_id=r.job_id AND "
                "a.kind='reported' WHERE r.job_id=? LIMIT 1", (job_id,)).fetchone()
            pin = rep and ctl.reported_pin(rep[0])
            if not pin:
                raise HTTPException(404, "no such job")
            st = ctl.db.execute("SELECT state FROM runs WHERE run_id=?", (rep[0],)).fetchone()[0]
            return {**dict(zip(keys, (job_id, rep[0], pin["worker_id"], pin["epoch"], st, None,
                                      "reported_by_worker", None))),
                    "secrets": [], "events": ctl.acked(rep[0]), "kills": [], "reported": True}
        doc = dict(zip(keys, row))
        doc["secrets"] = [  # names and references only; ciphertext and values never leave the store
            {"name": x["name"], **({"ref": x["ref"]} if "ref" in x else
                                   {"sealed": True, "delivered": "sealed" not in x})}
            for x in json.loads(ctl.db.execute("SELECT spec FROM jobs WHERE job_id=?",
                                               (job_id,)).fetchone()[0]).get("secrets", [])]
        doc["events"] = ctl.acked(doc["run_id"])
        doc["kills"] = [{"epoch": e, "reason": r, "was_alive": bool(a), "ts": t} for e, r, a, t in
                        ctl.db.execute("SELECT epoch, reason, was_alive, ts FROM kills WHERE "
                                       "job_id=? ORDER BY id", (job_id,))]
        return doc

    @app.get("/jobs/{job_id}/assignments")
    async def assignments(job_id: str):
        return [{"epoch": e, "worker_id": w, "created_at": c, "sent_at": t, "kind": k} for
                e, w, c, t, k in ctl.db.execute(
                    "SELECT epoch, worker_id, created_at, sent_at, kind FROM assignments WHERE "
                    "job_id=? ORDER BY epoch", (job_id,))]

    @app.post("/jobs/{job_id}/resume", status_code=202)
    async def resume(job_id: str, body: dict | None = None):
        """Bump the epoch and re-assign the job to the node that owns the run (pinned). If that node
        is not connected the assignment waits for it: it is never handed to another worker."""
        row = ctl.db.execute("SELECT run_id, worker_id, epoch, state, reason FROM jobs WHERE "
                             "job_id=?", (job_id,)).fetchone()
        if not row:
            raise HTTPException(404, "no such job")
        run_id, worker_id, epoch, state, reason = row
        if state == "completed":
            raise HTTPException(409, {"error": "job_completed"})
        why = ctl.recovery_gate("resume", run_id, worker_id=worker_id)
        if why:
            refuse_gated("resume", why, job_id, run_id, epoch + 1, epoch, worker_id)
        # a resume continues the run's one assignment identity; it never creates one. Only the run's
        # owner (run_owner) resumes: a job refused at submission (no capable node) never owned its run
        # (409 job_refused), and a second job for an owned run (409 run_exists) is refused here
        # exactly as its submission would be
        owner = ctl.run_owner(run_id)
        if owner is None or owner["job_id"] != job_id:
            never = not ctl.db.execute("SELECT 1 FROM assignments WHERE job_id=?",
                                       (job_id,)).fetchone()
            error = "job_refused" if never else "run_exists"
            why = f"job_refused:{reason}" if never else f"run_exists:{owner and owner['job_id']}"
            ctl.reject("resume", why, job_id, run_id, epoch + 1, epoch, worker_id)
            raise HTTPException(409, {"error": error, "reason": reason, "run_id": run_id,
                                      "owner": owner})
        ctl.db.execute("UPDATE jobs SET epoch=epoch+1, state='assigned', reason=NULL, "
                       "verdict_at=NULL WHERE job_id=?", (job_id,))
        ctl.db.execute("INSERT INTO assignments(job_id, epoch, worker_id, created_at, kind) "
                       "VALUES (?,?,?,?,?)", (job_id, epoch + 1, worker_id, time.time(), "resume"))
        ctl.seal()
        ctl.refuse_pending_commands(job_id, "stale_epoch", below=epoch + 1)
        # the new assignment is the fenced one now: it supersedes any verdict the summary carried
        ctl.project_assignment(job_id, "assigned")
        await ctl.dispatch_queued()
        doc = await job(job_id)
        doc["waiting_for_node"] = worker_id is not None and worker_id not in ctl.links
        return doc

    @app.get("/jobs")
    async def jobs():
        return [r[0] for r in ctl.db.execute("SELECT job_id FROM jobs ORDER BY created_at")]

    @app.post("/jobs/{job_id}/commands", status_code=202)
    async def submit_command(job_id: str, body: dict):
        """Idempotent on the client-chosen ``id``: a retry (even across a controller restart)
        returns the existing command instead of creating a second one."""
        cid = body.get("id")
        if not cid:
            raise HTTPException(422, "id required")
        if not ctl.db.execute("SELECT 1 FROM jobs WHERE job_id=?", (job_id,)).fetchone():
            raise HTTPException(404, "no such job")
        return await enqueue_command(job_id, cid, body)

    async def enqueue_command(job_id: str, cid: str, body: dict, kind: str = "command"):
        epoch = body.get("epoch")
        jrow = ctl.db.execute("SELECT job_id, worker_id, epoch, state FROM jobs WHERE job_id=?",
                              (job_id,)).fetchone()
        if ctl.db.execute("SELECT 1 FROM commands WHERE command_id=?", (cid,)).fetchone() is None:
            why = ctl.fence_reason(jrow, jrow[2] if epoch is None else epoch, None)
            if why:  # refused at the controller: never stored, never sent to the worker
                ctl.reject(kind, why, job_id, None, epoch, jrow[2])
                raise HTTPException(409, {"error": why, "epoch": epoch, "current": jrow[2]})
        payload = {k: body[k] for k in ("type", "text", "path", "content") if k in body}
        payload.setdefault("type", "steer")
        if payload["type"] == "steer":
            payload.setdefault("text", "")
        ctl.db.execute("INSERT OR IGNORE INTO commands(command_id, job_id, payload, created_at, "
                       "epoch) VALUES (?,?,?,?,?)", (cid, job_id, json.dumps(payload), time.time(),
                                                     jrow[2] if epoch is None else epoch))
        await ctl.dispatch_commands(cid)
        return await command(cid)

    @app.post("/jobs/{job_id}/writes", status_code=202)
    async def submit_write(job_id: str, body: dict):
        """A run-dir write relayed to the worker (and on to the engine): same fencing as commands."""
        cid = body.get("id")
        if not cid:
            raise HTTPException(422, "id required")
        if not ctl.db.execute("SELECT 1 FROM jobs WHERE job_id=?", (job_id,)).fetchone():
            raise HTTPException(404, "no such job")
        return await enqueue_command(job_id, cid, {**body, "type": "write"}, "write")

    @app.get("/rejects")
    async def rejects():
        return [dict(zip(("ts", "kind", "job_id", "run_id", "epoch", "current", "reason",
                          "worker_id"), r)) for r in ctl.db.execute(
            "SELECT ts, kind, job_id, run_id, epoch, current, reason, worker_id FROM rejects "
            "ORDER BY id")]

    @app.get("/runs/{run_id}/fenced")
    async def fenced(run_id: str):
        return [{"from_seq": a, "to_seq": b, "epoch": e} for a, b, e in ctl.db.execute(
            "SELECT from_seq, to_seq, epoch FROM fenced_ranges WHERE run_id=? ORDER BY from_seq",
            (run_id,))]

    @app.get("/commands/{command_id}")
    async def command(command_id: str):
        row = ctl.db.execute("SELECT command_id, job_id, state, answer, answer_msgs FROM commands "
                             "WHERE command_id=?", (command_id,)).fetchone()
        if not row:
            raise HTTPException(404, "no such command")
        return {"id": row[0], "job_id": row[1], "state": row[2],
                "answer": json.loads(row[3]) if row[3] else None, "answer_msgs": row[4]}

    @app.get("/commands")
    async def commands():
        return [{"id": r[0], "state": r[1], "answer_msgs": r[2]} for r in ctl.db.execute(
            "SELECT command_id, state, answer_msgs FROM commands ORDER BY created_at").fetchall()]

    @app.get("/stats")
    async def stats():
        return dict(ctl.db.execute("SELECT key, value FROM stats").fetchall())

    @app.get("/links")
    async def links():
        return [{"ts": r[0], "worker_id": r[1], "ev": r[2], "reason": r[3]} for r in
                ctl.db.execute("SELECT ts, worker_id, ev, reason FROM link_log ORDER BY id")]

    @app.get("/workers")
    async def workers():
        return {"online": sorted(ctl.links),
                "labels": {w: sorted(v) for w, v in ctl.worker_labels.items()}}

    @app.post("/workers/{worker_id}/labels")   # L2 C1
    async def worker_labels(worker_id: str, body: dict):
        labels = ctl.worker_labels.setdefault(worker_id, set())
        labels.update(str(x) for x in body.get("add") or [])
        labels.difference_update(str(x) for x in body.get("remove") or [])
        await ctl.dispatch_queued()
        return {"worker_id": worker_id, "labels": sorted(labels)}

    @app.get("/runs")
    async def runs():
        return [run_doc(r) for r in ctl.db.execute(RUN_COLS + " ORDER BY run_id")]

    @app.get("/runs/{run_id}")
    async def run_summary(run_id: str):
        row = ctl.db.execute(RUN_COLS + " WHERE run_id=?", (run_id,)).fetchone()
        if not row:
            raise HTTPException(404, "no such run")
        return run_doc(row)

    @app.get("/catalogue")
    async def catalogue_info():
        return {"schema_version": stored_version(ctl.db),
                "supported_version": SCHEMA_VERSION,
                "journal_mode": ctl.db.execute("PRAGMA journal_mode").fetchone()[0],
                "synchronous": ctl.db.execute("PRAGMA synchronous").fetchone()[0],
                "integrity": ctl.db.execute("PRAGMA integrity_check").fetchone()[0],
                "recovering": ctl.recovering() > 0,
                "recovery_remaining": round(ctl.recovering(), 3),
                "fence": sorted(ctl.fence_pending),
                # S3: runs whose previously pinned worker has neither reported nor run out of grace
                "recovering_runs": {r: sorted(w) for r, w in sorted(ctl.run_recovery.items())},
                # events frames deferred (not stored, not ACKed) until no other worker is awaited
                "deferred_events": {r: sorted(ws) for r, ws in sorted(ctl.held_events.items())},
                # history-gap moves the gate deferred until no other pinned worker is awaited
                "deferred_gaps": {r: sorted(w for w, d in ws.items() if d.get("acked") is not None)
                                  for r, ws in sorted(ctl.deferred.items())
                                  if any(d.get("acked") is not None for d in ws.values())}}

    @app.post("/admin/fence/release")
    async def fence_release(body: dict):
        """Operator: this worker is gone for good; stop waiting for its report."""
        worker_id = body.get("worker_id")
        awaited = any(worker_id in w for w in ctl.run_recovery.values())
        if worker_id not in ctl.fence_pending and not awaited:
            raise HTTPException(404, {"error": "not_fenced", "worker_id": worker_id})
        ctl.fence_release(worker_id)                # the operator's word replaces its reports
        ctl.leave_recovery(worker_id, "released")   # no run awaits it any more either
        ctl.apply_deferred()
        if worker_id in ctl.deferred_verdicts and worker_id not in ctl.links:
            # its grace verdict was deferred while it was awaited: released, it falls now
            ctl.deferred_verdicts.discard(worker_id)
            ctl.schedule_grace(worker_id, ctl.outage_start(worker_id))
        await ctl.dispatch_queued()   # held back while fenced
        return {"released": worker_id, "fence": sorted(ctl.fence_pending)}

    @app.post("/admin/backup")
    async def admin_backup(body: dict):
        if not body.get("dest"):
            raise HTTPException(422, "dest required")
        # own connection + own thread: the event loop (and so every worker link) keeps running
        return await asyncio.to_thread(backup_catalogue, ctl.db_path, str(body["dest"]))

    @app.get("/runs/{run_id}/events")
    async def run_events(run_id: str, after: int = 0, limit: int = 100000):
        rows = ctl.db.execute(
            "SELECT seq, epoch, data FROM events WHERE run_id=? AND seq>? ORDER BY seq LIMIT ?",
            (run_id, after, limit)).fetchall()
        return [{"seq": s, "epoch": e, "data": json.loads(d)} for s, e, d in rows]

    @app.get("/runs/{run_id}/stream")
    async def run_stream(run_id: str, request: Request, cursor: int | None = None):
        """Follow a run's live log (SSE), resumable: ``cursor`` (or ``Last-Event-ID``) is the last
        seq the client already has; the stream continues with the next line."""
        if cursor is None:
            cursor = int(request.headers.get("last-event-id") or 0)
        job = ctl.job_for_run(run_id)
        if job is None or job[1] is None:
            raise HTTPException(404, "no such run")
        v = Viewer(f"v{next(ctl.sids)}", run_id, job[1], max(0, cursor), ctl.stream_window)
        ctl.viewers[v.sid] = v
        ctl.sstats["viewers_opened"] += 1
        await ctl.open_upstream(v)

        async def gen():
            try:
                yield ": open\n\n"
                while True:
                    if v.dropped:
                        yield ("event: dropped\ndata: " + json.dumps(
                            {"cursor": v.sent, "reason": v.dropped}) + "\n\n")
                        return
                    if v.buf:
                        seq, line = v.buf.popleft()
                        v.bytes -= len(line)
                        v.sending_since = time.monotonic()
                        yield f"id: {seq}\ndata: {line}\n\n"   # may block: a slow client
                        v.sending_since = None
                        v.sent = seq
                        v.pending_grant += 1
                        if v.dropped is None and (v.pending_grant >= max(1, v.window // 4)
                                                  or not v.buf):
                            n, v.pending_grant = v.pending_grant, 0
                            link = ctl.links.get(v.worker_id)
                            if link is not None:
                                await link.send({"t": "scredit", "sid": v.sid, "n": n})
                        continue
                    if v.error:
                        yield "event: error\ndata: " + json.dumps({"error": v.error}) + "\n\n"
                        return
                    if v.ended:
                        yield "event: end\ndata: " + json.dumps({**v.ended, "cursor": v.sent}) \
                            + "\n\n"
                        return
                    v.wake.clear()
                    try:
                        await asyncio.wait_for(v.wake.wait(), 1.0)
                    except TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                ctl.release(v)

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.get("/stream-stats")
    async def stream_stats():
        return {**ctl.sstats, "viewers": len(ctl.viewers),
                "buffered_lines": sum(len(v.buf) for v in ctl.viewers.values()),
                "buffered_bytes": sum(v.bytes for v in ctl.viewers.values()),
                "window": ctl.stream_window, "stall_timeout": ctl.stall_timeout}

    # -- run service routes (S13) ---------------------------------------------
    def unavailable(run_id: str | None, worker_id: str | None, reason: str) -> JSONResponse:
        ctl.rqstats["unavailable"] += 1
        row = ctl.db.execute(RUN_COLS + " WHERE run_id=?", (run_id,)).fetchone() if run_id else None
        return JSONResponse(
            {"history": "unavailable", "reason": reason, "worker_id": worker_id, "run_id": run_id,
             "summary": run_doc(row) if row else None},
            status_code=503, headers={"X-History": "unavailable", "Retry-After": "5"})

    async def proxy(run_id: str | None, worker_id: str | None, op: str, **params):
        """Forward one request to the worker's run service and stream its answer back."""
        if worker_id is None:
            raise HTTPException(404, "no such run")
        c = await ctl.rq_open(worker_id, op, **({"run_id": run_id} if run_id else {}), **params)
        if c is None:
            return unavailable(run_id, worker_id, "worker_offline")
        end = time.monotonic() + ctl.rq_head_timeout
        while c.head is None and not c.error:
            c.wake.clear()
            left = end - time.monotonic()
            if left <= 0:
                break
            try:
                await asyncio.wait_for(c.wake.wait(), left)
            except TimeoutError:
                break
        if c.head is None:
            reason = c.error or "worker_unresponsive"
            ctl.rq_close(c)
            return unavailable(run_id, worker_id,
                               "worker_offline" if reason == "worker_offline" else reason)
        head = c.head

        async def body():
            try:
                while True:
                    if c.chunks:
                        data = c.chunks.popleft()
                        c.sending_since = time.monotonic()
                        yield data   # may block: a slow client
                        c.sending_since = None
                        c.pending_grant += 1
                        if c.pending_grant >= max(1, c.window // 4) or not c.chunks:
                            n, c.pending_grant = c.pending_grant, 0
                            link = ctl.links.get(c.worker_id)
                            if link is not None and not c.ended:
                                await link.send({"t": "rcredit", "rid": c.rid, "n": n})
                        continue
                    if c.error:   # headers are out: cut the connection, never a "complete" body
                        raise RuntimeError(f"run service call failed: {c.error}")
                    if c.ended:
                        return
                    c.wake.clear()
                    try:
                        await asyncio.wait_for(c.wake.wait(), 1.0)
                    except TimeoutError:
                        pass
            finally:
                ctl.rq_close(c)

        hdrs = dict(head.get("headers") or {})
        media = hdrs.pop("Content-Type", None)
        return StreamingResponse(body(), status_code=head["status"], headers=hdrs,
                                 media_type=media)

    def run_worker(run_id: str) -> str | None:
        return ctl.worker_of_run(run_id)

    @app.get("/workers/{worker_id}/runs")
    async def rs_list(worker_id: str, offset: int = 0, limit: int = 100):
        return await proxy(None, worker_id, "list", offset=offset, limit=limit)

    @app.get("/runs/{run_id}/status")
    async def rs_status(run_id: str):
        return await proxy(run_id, run_worker(run_id), "status")

    @app.get("/runs/{run_id}/tasks")
    async def rs_tasks(run_id: str):
        return await proxy(run_id, run_worker(run_id), "tasks")

    @app.get("/runs/{run_id}/iterations")
    async def rs_iterations(run_id: str, offset: int = 0, limit: int = 100):
        return await proxy(run_id, run_worker(run_id), "iterations", offset=offset, limit=limit)

    @app.get("/runs/{run_id}/logs")
    async def rs_logs(run_id: str, iteration: int | None = None, cursor: int = 0,
                      limit: int = 1 << 20, tail: int | None = None):
        return await proxy(run_id, run_worker(run_id), "logs", iteration=iteration,
                           cursor=cursor, limit=limit, tail=tail)

    @app.get("/runs/{run_id}/artifacts")
    async def rs_artifacts(run_id: str, offset: int = 0, limit: int = 100):
        return await proxy(run_id, run_worker(run_id), "artifacts", offset=offset, limit=limit)

    @app.get("/runs/{run_id}/artifacts/{path:path}")
    async def rs_artifact(run_id: str, path: str, request: Request):
        return await proxy(run_id, run_worker(run_id), "artifact", path=path,
                           range=request.headers.get("range"))

    @app.delete("/runs/{run_id}")
    async def rs_delete(run_id: str):
        wid = run_worker(run_id)
        resp = await proxy(run_id, wid, "delete")
        if getattr(resp, "status_code", 0) == 200:  # the worker removed the files: drop the index
            for table in ("runs", "events", "history_gaps", "fenced_ranges"):
                ctl.db.execute(f"DELETE FROM {table} WHERE run_id=?", (run_id,))
        return resp

    @app.get("/rq-stats")
    async def rq_stats():
        return {**ctl.rqstats, "in_flight": len(ctl.calls), "window": ctl.rq_window,
                "buffered_chunks": sum(len(c.chunks) for c in ctl.calls.values())}

    @app.websocket("/ws/worker")
    async def worker_ws(ws: WebSocket):
        await ws.accept()
        link = Link(ctl, ws)
        tasks: list[asyncio.Task] = []
        try:
            hello = json.loads(await asyncio.wait_for(ws.receive_text(), 10))
            if hello.get("t") != "hello":
                return
            worker_id = link.worker_id = hello["worker_id"]
            ctl.worker_labels.setdefault(worker_id, set()).update(hello.get("labels") or [])
            old = ctl.links.get(worker_id)
            ctl.links[worker_id] = link  # a newer link supersedes the old one
            ctl.cancel_grace(worker_id)
            if old is not None:
                old.declare_dead("superseded")
            ctl.note_known(worker_id)
            ctl.db.execute("INSERT OR REPLACE INTO workers VALUES (?,?)", (worker_id, time.time()))
            ctl.note_caps(worker_id, hello)
            ctl.link_event(worker_id, "connected")
            # S11: the worker's own account of every run it holds rebuilds/refreshes the summaries;
            # events it already trimmed that the catalogue lacks are recorded as history on the worker
            # Reports first, then history: a run's history-gap base (welcome.resume, the cumulative
            # ACK) moves only through the recovery gate, for a run whose report from THIS hello was
            # accepted (a rejected hello changes nothing) and that this worker holds.
            ctl.db.execute("BEGIN")
            try:
                held = hello.get("held", {})
                refused = {}
                for run_id, summ in sorted(hello.get("summaries", {}).items()):
                    refused[run_id] = ctl.upsert_summary(worker_id, run_id, summ, held.get(run_id))
                ctl.unreported_acks[worker_id] = {
                    r: a for r, a in hello.get("acked", {}).items()
                    if r not in hello.get("summaries", {})}
                for run_id, wacked in sorted(hello.get("acked", {}).items()):
                    ctl.note_history_gap(run_id, wacked, worker_id, refused.get(run_id),
                                         reported=run_id in hello.get("summaries", {}))
                ctl.db.execute("UPDATE runs SET stale=0 WHERE worker_id=?", (worker_id,))
                ctl.db.execute("COMMIT")
            except BaseException:
                ctl.db.execute("ROLLBACK")
                raise
            ctl.flush_seal()               # a reported pin it recorded is covered by the lineage
            # its report is committed: what it holds is now known -- if the report is the whole
            # inventory. A run it holds that its hello did not report (a torn status read, no
            # summary) or that the controller refused leaves the fence up (``reconcile_fence``)
            ctl.reconcile_fence(worker_id, ctl.outstanding_reports(worker_id, hello, refused))
            # a run whose report from this hello was refused (a stale epoch, another node, no epoch)
            # still awaits it: only an ACCEPTED report (or one deferred behind a committed verdict)
            # ends the run's recovery -- a later accepted periodic report or its grace does it then
            # a run this hello does not report at all is not reported either: it stays awaited until
            # a later accepted report of it or the grace (``recovery_grace``, ``grace_expired``)
            ctl.leave_recovery(worker_id, "reported", only={
                r for r, why in refused.items() if why in (None, "verdict_committed")})
            ctl.apply_deferred()      # history moves that waited for this worker's report
            ctl.deferred_verdicts.discard(worker_id)
            runs = {r[0] for r in ctl.db.execute(
                "SELECT run_id FROM jobs WHERE worker_id=?", (worker_id,))}
            runs |= set(hello.get("last_seq", {}))
            verdicts = {j: {"epoch": e, "state": st} for j, e, st in ctl.db.execute(
                "SELECT job_id, epoch, state FROM jobs WHERE worker_id=?", (worker_id,))}
            await link.send({"t": "welcome", "resume": {r: ctl.acked(r) for r in sorted(runs)},
                             "jobs": verdicts})
            await ctl.dispatch_queued()
            await ctl.dispatch_commands()
            await ctl.reopen_viewers(worker_id)

            async def reader():
                try:
                    while True:
                        frame = await ws.receive()
                        if frame["type"] != "websocket.receive":
                            raise ConnectionError("worker websocket closed")
                        link.rx = time.monotonic()
                        if frame.get("bytes") is not None:   # a run-service body chunk
                            ctl.on_rq_frame(link, None, frame["bytes"])
                            continue
                        msg = json.loads(frame["text"])
                        kind = msg.get("t")
                        if kind == "events":
                            await ctl.on_events(link, msg)
                        elif kind == "job_state":
                            ctl.on_job_state(link, msg)
                        elif kind == "summary":
                            why = ctl.upsert_summary(link.worker_id, msg["run_id"], msg["summary"],
                                                     msg.get("job_id"))
                            ctl.flush_seal()
                            if why in (None, "verdict_committed"):
                                ctl.leave_recovery(link.worker_id, "reported", only={msg["run_id"]})
                                if ctl.report_accepted(link.worker_id, msg["run_id"]):
                                    ctl.apply_deferred()
                                    await ctl.dispatch_queued()
                            if ctl.deferred or ctl.held_events:
                                ctl.apply_deferred()
                        elif kind == "secrets_stored":
                            if ctl.fence_reason(ctl.db.execute(
                                    "SELECT job_id, worker_id, epoch, state FROM jobs WHERE job_id=?",
                                    (msg["job_id"],)).fetchone(), msg.get("epoch"), link.worker_id) in (
                                    None, "node_lost", "stale_epoch"):   # the worker holds it either way
                                ctl.forget_ciphertext(msg["job_id"], msg["names"])
                        elif kind == "killed":
                            ctl.db.execute("INSERT OR IGNORE INTO kills(job_id, epoch, reason, was_alive, ts)"
                                           " VALUES (?,?,?,?,?)", (
                                               msg["job_id"], msg.get("epoch"), msg.get("reason"),
                                               int(bool(msg.get("was_alive"))), time.time()))
                        elif kind == "answer":
                            ctl.on_answer(msg)
                        elif kind in ("slines", "send", "serr"):
                            ctl.on_stream_frame(link, msg)
                        elif kind in ("rhead", "rend", "rerr"):
                            ctl.on_rq_frame(link, msg, None)
                except Exception:
                    link.declare_dead("closed")

            async def heartbeats():
                n = 0
                while True:
                    n += 1
                    await link.send({"t": "hb", "n": n})
                    await asyncio.sleep(ctl.hb_interval)

            tasks.append(asyncio.create_task(reader()))
            if ctl.hb_window > 0:
                tasks += [asyncio.create_task(heartbeats()), asyncio.create_task(
                    silence_watchdog(lambda: link.rx, ctl.hb_window, link.declare_dead))]
            await link.dead
        except Exception:
            link.declare_dead("closed")
        finally:
            for t in tasks:
                t.cancel()
            if link.worker_id:
                if ctl.links.get(link.worker_id) is link:
                    del ctl.links[link.worker_id]
                    ctl.schedule_grace(link.worker_id)  # the verdict falls if it stays gone
                reason = link.dead.result() if link.dead.done() else "closed"
                ctl.link_event(link.worker_id, "dead", reason)
                ctl.fail_calls(link, "worker_offline")
                if ctl.links.get(link.worker_id) is None:  # nobody else speaks for it: stale
                    ctl.db.execute("UPDATE runs SET stale=1 WHERE worker_id=?", (link.worker_id,))

    return app


async def amain(args) -> None:
    sock = common.bind_socket(args.port)
    port = sock.getsockname()[1]
    # the catalogue is opened (migrated, or refused) BEFORE the controller says it is ready
    app = create_app(args.db, args.hb_interval, args.hb_window, args.grace, args.stall_timeout,
                     args.stream_window, args.synchronous, args.rq_window, args.rq_head_timeout,
                     args.dispatch_pause, args.recovery_window, args.crash_at, args.gate_stub)
    common.write_ready(args.ready_file, {"port": port, "db": args.db})
    server = uvicorn.Server(uvicorn.Config(
        app, log_level="warning", ws_ping_interval=None, ws_max_size=16 * 1024 * 1024))
    await server.serve(sockets=[sock])


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True, help="SQLite catalogue path")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--hb-interval", type=float, default=0.5)
    ap.add_argument("--hb-window", type=float, default=2.0,
                    help="seconds without any frame before a worker link is dead (0 = disabled)")
    ap.add_argument("--grace", type=float, default=30.0,
                    help="seconds a worker's link may be gone before its jobs are node_lost")
    ap.add_argument("--stall-timeout", type=float, default=5.0,
                    help="seconds a viewer's socket write may stay blocked before it is dropped")
    ap.add_argument("--stream-window", type=int, default=256,
                    help="lines the worker may have in flight per viewer (its buffer bound)")
    ap.add_argument("--synchronous", default="FULL", choices=["FULL", "NORMAL"],
                    help="SQLite synchronous level of the WAL catalogue (FULL: acked = durable)")
    ap.add_argument("--rq-window", type=int, default=16,
                    help="body chunks the worker may have in flight per run-service request")
    ap.add_argument("--rq-head-timeout", type=float, default=10.0,
                    help="seconds a worker may take to start answering a run-service request")
    ap.add_argument("--dispatch-pause", type=float, default=0.0,
                    help="fault injection for tests: seconds dispatch waits before each job, so "
                         "two dispatches overlap (0 = off)")
    ap.add_argument("--recovery-window", type=float, default=30.0,
                    help="seconds after opening a fresh catalogue where a marker says one existed "
                         "that submissions are refused (503) while workers report their runs")
    ap.add_argument("--crash-at", default="", choices=["", "after_verdict", "verdict_committed"],
                    help="fault injection for tests: SIGKILL this process at a named point "
                         "(after_verdict: right after a node_lost verdict is written inside its "
                         "transaction, before the run catalogue is told; verdict_committed: the "
                         "verdict is committed on its own, then the process dies before the run "
                         "catalogue is told)")
    ap.add_argument("--gate-stub", default="", choices=["", "admit"],
                    help="fault injection for tests: 'admit' replaces the S3 recovery gate's decision "
                         "with an always-admit stub (shows the gate is what fences recovery)")
    ap.add_argument("--ready-file")
    args = ap.parse_args()
    common.die_with_parent()
    try:
        asyncio.run(amain(args))
    except CatalogueError as exc:
        print(f"controller: cannot open catalogue: {exc}", file=sys.stderr, flush=True)
        sys.exit(2)


if __name__ == "__main__":
    main()
