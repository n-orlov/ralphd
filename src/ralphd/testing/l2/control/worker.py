"""Worker: dials the controller (never listens), runs jobs as fake-engine child processes.

Transport (S1), over the single outbound websocket:
  * events   every engine event is first appended to an on-disk per-run buffer
             (``transport.EventBuffer``) and only dropped once the controller acknowledged it. After
             a (re)connect the worker replays from the controller's committed seq (``welcome``),
             which also counts as a cumulative ack: acks lost with the old link never stall the
             send window.
  * commands ``cmd {id, job_id, type, ...}``: applied at most once (``transport.CommandLog``, begun
             before applying and finished after, on disk) and answered; a re-delivered id replays
             the recorded answer without applying again.
  * heartbeats  both ways every --hb-interval; no frame of any kind for --hb-window marks the link
             dead (the socket is aborted) long before TCP notices; the declaration lands inside the
             window (``transport.silence_watchdog``). 0 disables (a control).
  * reconnect   jittered exponential backoff; ``hello`` carries the last acked seq per run, a summary
             of every run dir and the job each live run is held for (``held``, so a controller that
             lost its catalogue keeps the run pinned to this node).
Every link transition is appended to ``<state-dir>/link.jsonl`` (what the tests read).

Fencing (S3):
  * epoch    ``assign`` carries the job's epoch; a resume re-assigns the SAME job id with a higher one.
             The worker keeps the highest epoch per job. It refuses (answers ``ok: false`` with
             ``stale_epoch``, records the refusal in ``<state-dir>/fenced.jsonl``) any ``cmd`` whose
             epoch is not the job's current one, and drops engine events whose epoch is older than
             the job's (a stale writer on the run dir never reaches the controller).
  * resume   before the new engine starts, the old one is fenced: the worker's own child is killed;
             a stale engine it does not own is killed only if the recorded lock holder is, per /proc,
             a live fake engine of this very run dir (same pid + start time). A lock held by anything
             else is never taken: the assignment is refused with a reason (``job_state refused``).
  * workdir  two jobs naming the same node-local workdir never run at once: the second one waits
             (``job_state queued``, reason ``waiting_for_workdir``) and starts when the first ends.
             The engine's own flock on the workdir is the backstop.
  * verdict  ``welcome`` carries the controller's state and epoch per job: a ``node_lost`` job (or one
             whose epoch is older than the controller's) is killed at once, its unsent events are
             discarded locally, and the kill is reported (``killed``). The controller wins.

Live view (S8), the worker's run service, over the same websocket:
  * ``sopen {sid, run_id, cursor, credit}``  start following a run's log from line ``cursor+1``.
             The run service reads the fake engine's SSE ``/events?after=cursor`` (and, once the
             engine is gone, the run dir's ``events.jsonl``), one task per stream, never the whole
             log in memory.
  * ``slines {sid, items: [[seq, line], ...]}`` / ``send {sid, state, last}`` (end) / ``serr {sid,
             error}`` go back. A stream may send only as many lines as it holds credit: the controller
             grants ``credit`` in ``sopen`` and more with ``scredit {sid, n}`` as the viewer consumes,
             so a stalled viewer pauses ITS stream (the engine's file is the buffer) and nothing else.
  * ``sclose {sid}`` stops it. Streams die with the connection; the controller reopens the live ones
             from their cursor on the next link.

Secrets (S14), resolved and held here only (``l2control/secrets.py``):
  * keys     a key pair is generated the first time the worker starts and kept in ``<state>/keys``;
             ``hello`` carries the public key, its ``key_id`` and ``secret_sources`` (the sources this
             worker advertises: ``--secret-sources``, ``--secret-file-root``).
  * by ref   a job names ``secrets: [{name, ref: "<source>:<path>"}]``. The worker resolves it through
             the source at EVERY launch (a resume sees the source's current value); an unadvertised or
             unresolvable source refuses the assignment with a reason that names the secret and the
             source (``secret_unresolved:NAME:...``), never a value.
  * by value ``{name, sealed, key_id}``: ``sealed`` is a sealed box only this worker's private key opens.
             It is opened once on receipt, written to the 0600 store ``<state>/secrets/<run>/<name>`` and
             acknowledged (``secrets_stored``, after which the controller forgets the ciphertext); later
             launches (a resume) read the store, so nothing is re-sent. ``DELETE`` through the run service
             removes the store with the run.
  * delivery the engine child gets each secret as an environment variable ``name`` and nowhere else
             (never argv, never a file in the run dir); environment variables the job names as ``env:``
             sources are removed from its environment, so only the name the job asked for carries them.

Run service (S13), history of finished AND live runs, same websocket, request/response with a body that
is streamed, never read whole:
  * ``rq {rid, op, credit, ...params}`` (controller -> worker), ``op`` one of ``list status tasks
             iterations logs artifacts artifact delete``. ``rcredit {rid, n}`` / ``rcancel {rid}`` follow.
  * ``rhead {rid, status, headers}``, then BINARY frames (8-byte rid + <= RQ_CHUNK bytes of body),
             then ``rend {rid}`` -- or ``rerr {rid, error}`` if the worker fails mid-body. A body chunk
             is sent only against credit (one credit = one chunk), so a slow reader pauses ITS call and
             the worker never holds more than one chunk per call (plus the one in the socket).
  * files are read in RQ_CHUNK pieces on a 2-thread pool with small stacks; a log is addressed by a
             byte cursor (``logs``: ``cursor``+``limit`` or ``tail``, optionally one ``iteration``),
             an artifact by an HTTP-style ``range``. ``--limit-as-mb`` puts RLIMIT_AS on this process
             (children get it lifted: engines are not the thing being limited).
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import random
import re
import resource
import shutil
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import websockets

from . import common, locks
from . import secrets as secretlib
from .transport import CommandLog, EventBuffer, jittered_delay, silence_watchdog

SEND_WINDOW = 2000   # max unacknowledged events in flight per run
BATCH = 200
RQ_CHUNK = 128 * 1024        # body bytes per binary frame (S13)
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
LOG_NAME = "output.jsonl"
MAX_LIST = 500


class RqError(Exception):
    """A request the run service answers with an HTTP-style error (status + JSON body)."""

    def __init__(self, status: int, code: str, **extra):
        super().__init__(code)
        self.status, self.code, self.extra = status, code, extra


def json_body(obj) -> bytes:
    return json.dumps(obj, separators=(",", ":")).encode()


def parse_range(header: str | None, size: int):
    """(start, end_exclusive, partial) for a single ``bytes=`` range; None = unsatisfiable.
    Anything that is not one valid range is ignored (the whole file), as RFC 9110 allows."""
    m = re.fullmatch(r"bytes=(\d*)-(\d*)", (header or "").strip())
    if not m or (m.group(1) == "" and m.group(2) == ""):
        return 0, size, False
    a, b = m.groups()
    if a == "":  # suffix: the last N bytes
        n = int(b)
        if n == 0:
            return None
        return max(0, size - n), size, True
    start = int(a)
    end = size if b == "" else min(int(b) + 1, size)
    if start >= size or end <= start:
        return None
    return start, end, True


def lift_limits() -> None:
    """In an engine child: the worker's RLIMIT_AS is not the engine's (the hard limit stays unlimited)."""
    resource.setrlimit(resource.RLIMIT_AS, (resource.RLIM_INFINITY, resource.RLIM_INFINITY))


class Job:
    def __init__(self, msg: dict, run_dir: str):
        self.job_id = msg["job_id"]
        self.run_id = msg["run_id"]
        self.epoch = msg["epoch"]
        self.run_dir = run_dir
        self.proc: subprocess.Popen | None = None
        self.read_off = 0        # byte offset into the engine's events.jsonl
        self.exited_seen = False  # engine exit observed and its file fully ingested
        self.sent_status: tuple | None = None   # last job_state sent on THIS connection
        self.workdir: str | None = None
        self.waiting: str | None = None    # reason, while queued behind another job's workdir
        self.refused: str | None = None    # reason, if the assignment was refused
        self.killed: dict | None = None    # {"reason", "epoch", "ts"} while the job is killed
        self.kills: list[dict] = []        # every kill ever done, each with a per-connection
                                           # "sent" flag (the controller dedupes on re-send)


class Stream:
    """One followed run log (S8): its credit and its task."""

    def __init__(self, sid: str, credit: int):
        self.sid = sid
        self.credit = credit
        self.wake = asyncio.Event()
        self.task: asyncio.Task | None = None

    def grant(self, n: int) -> None:
        self.credit += n
        self.wake.set()

    async def take(self) -> None:
        while self.credit <= 0:
            self.wake.clear()
            await self.wake.wait()
        self.credit -= 1


class Worker:
    def __init__(self, args):
        self.args = args
        self.jobs: dict[str, Job] = {}
        self.rng = random.Random(args.seed)
        os.makedirs(os.path.join(args.state_dir, "runs"), exist_ok=True)
        self.buf_dir = os.path.join(args.state_dir, "buffer")
        self.buffers: dict[str, EventBuffer] = {}
        os.makedirs(self.buf_dir, exist_ok=True)
        for name in sorted(os.listdir(self.buf_dir)):  # buffers left by a previous incarnation
            if name.endswith(".buf") or name.endswith(".ack"):
                self.buffer(name.rsplit(".", 1)[0])
        self.cmds = CommandLog(os.path.join(args.state_dir, "commands.jsonl"))
        self.cmd_tasks: dict[str, asyncio.Future] = {}
        self.sent: dict[str, int] = {}
        self.sent_summary: dict[str, dict] = {}
        self.unreadable: set[str] = set()   # run dirs whose status the last hello could not read
        self._link_fh = open(os.path.join(args.state_dir, "link.jsonl"), "a")
        self.http = None
        self.keys = secretlib.Keys(args.state_dir)       # S14: generated at the first start (join)
        self.sources = secretlib.Sources(
            [x for x in args.secret_sources.split(",") if x], args.secret_file_root)
        self.store = secretlib.Store(args.state_dir)
        self.pool = ThreadPoolExecutor(2, thread_name_prefix="rs-read")  # run-service file reads

    # -- bookkeeping -----------------------------------------------------
    def log(self, ev: str, **kw) -> None:
        self._link_fh.write(json.dumps({"ts": time.time(), "ev": ev, **kw}) + "\n")
        self._link_fh.flush()

    def hello_fault(self, hello: dict) -> dict:
        """Fault injection only (tests): ``<state>/hello-fault.json`` is a list, one entry per coming
        hello, each the fields that hello leaves EMPTY (an incomplete inventory, as an older or
        buggy worker might send). The entry is consumed when the hello is built; the file goes when
        the list is empty."""
        path = os.path.join(self.args.state_dir, "hello-fault.json")
        try:
            with open(path) as fh:
                plan = json.load(fh)
        except (FileNotFoundError, ValueError):
            return hello
        if not isinstance(plan, list) or not plan:
            return hello
        drop, rest = plan[0], plan[1:]
        omit = []
        if isinstance(drop, dict):  # {"empty": [fields], "omit": [runs]}: the worker lost track of
            omit, drop = drop.get("omit", []), drop.get("empty", [])   # those runs, manifest too
        for run_id in omit:
            for key in common.INVENTORY_KEYS:
                field = hello.get(key)
                if isinstance(field, dict):
                    field.pop(run_id, None)
                elif isinstance(field, list) and run_id in field:
                    field.remove(run_id)
        if omit and isinstance(hello.get("inventory"), dict):
            common.seal_inventory(hello, set(hello["inventory"].get("runs", ())) - set(omit))
        if rest:
            with open(path + ".tmp", "w") as fh:
                json.dump(rest, fh)
            os.replace(path + ".tmp", path)
        else:
            os.unlink(path)
        for key in drop:
            if key in hello:
                hello[key] = [] if isinstance(hello[key], list) else {}
        self.log("hello_fault", emptied=sorted(drop), **({"omitted": sorted(omit)} if omit else {}))
        return hello

    def buffer(self, run_id: str) -> EventBuffer:
        if run_id not in self.buffers:
            self.buffers[run_id] = EventBuffer(self.buf_dir, run_id)
        return self.buffers[run_id]

    def fenced(self, **rec) -> None:
        """Evidence of a refusal: <state>/fenced.jsonl (never silent)."""
        with open(os.path.join(self.args.state_dir, "fenced.jsonl"), "a") as fh:
            fh.write(json.dumps({"ts": time.time(), **rec}) + "\n")

    def stop_engine(self, job: Job) -> None:
        """Kill the worker's own engine child for ``job`` and reap it."""
        if job.proc is not None and job.proc.poll() is None:
            locks.terminate_pid(job.proc.pid)
        if job.proc is not None:
            try:
                job.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass

    def kill_job(self, job: Job, reason: str) -> None:
        """Apply the controller's verdict: kill the engine now, discard what was not yet sent."""
        alive = job.proc is not None and job.proc.poll() is None
        self.stop_engine(job)
        self.ingest_once()  # whatever the engine wrote before dying is in the buffer now
        buf = self.buffer(job.run_id)
        if buf.ingested > buf.acked:  # these never reach the controller: it would refuse them
            self.fenced(kind="events_discarded", run_id=job.run_id, epoch=job.epoch,
                        from_seq=buf.acked + 1, to_seq=buf.ingested, reason=reason)
            buf.ack(buf.ingested)
            buf.flush()
        job.killed = {"reason": reason, "epoch": job.epoch, "ts": time.time(), "was_alive": alive}
        job.kills.append({**job.killed, "sent": False})
        with open(os.path.join(job.run_dir, "killed.json"), "w") as fh:
            json.dump(job.killed, fh)
        self.log("job_killed", job_id=job.job_id, epoch=job.epoch, reason=reason, was_alive=alive)

    def workdir_busy(self, job: Job) -> str | None:
        """Reason the job's workdir is taken right now, else None."""
        if not job.workdir:
            return None
        for other in self.jobs.values():
            if (other is not job and other.workdir == job.workdir and other.proc is not None
                    and other.proc.poll() is None):
                return f"waiting_for_workdir:{other.job_id}"
        if locks.is_locked(os.path.join(job.workdir, ".engine-workdir.lock")):
            return "waiting_for_workdir:foreign_lock"
        return None

    def launch(self, job: Job, msg: dict) -> None:
        """Fence whatever holds the run dir, then start this epoch's engine (or refuse)."""
        lock = os.path.join(job.run_dir, "engine.lock")
        if locks.is_locked(lock):
            holder = locks.read_holder(lock)
            if locks.holder_is_engine(holder, job.run_dir) and holder.get("epoch", 0) < job.epoch:
                self.log("stale_engine_fenced", job_id=job.job_id, pid=holder["pid"],
                         epoch=holder.get("epoch"), new_epoch=job.epoch)
                locks.terminate_pid(holder["pid"])
            if locks.is_locked(lock):
                job.refused = f"run_dir_locked_by_live_process:{(holder or {}).get('pid')}"
                self.log("assign_refused", job_id=job.job_id, epoch=job.epoch, reason=job.refused)
                return
        job.refused = job.waiting = None
        env, why = self.job_env(job, msg)   # S14: resolved afresh at every launch, on this worker
        if why:
            job.refused = why
            self.log("assign_refused", job_id=job.job_id, epoch=job.epoch, reason=why)
            return
        if msg.get("engine"):   # L2 W1
            from . import l2engine
            job.proc = l2engine.launch(self, job, msg, env)
            job.exited_seen = False
            job.killed = None
            job.deadline_killed = False
            job.launch_msg = msg
            return
        args = [sys.executable, "-m", "l2control.fake_engine", "--run-dir", job.run_dir,
                "--run-id", job.run_id, "--epoch", str(job.epoch),
                "--events", str(msg.get("events", 0)), "--interval", str(msg.get("interval", 0.05)),
                "--pad", str(msg.get("pad", 0)),
                "--ready-file", os.path.join(job.run_dir, "engine.ready")]
        if job.workdir:
            args += ["--workdir", job.workdir]
        if msg.get("secrets"):
            args += ["--secret-names", ",".join(x["name"] for x in msg["secrets"])]
        if os.path.exists(os.path.join(job.run_dir, "engine.ready")):
            os.unlink(os.path.join(job.run_dir, "engine.ready"))
        job.proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, preexec_fn=lift_limits, env=env,
                                    stderr=open(os.path.join(job.run_dir, "engine.log"), "ab"))
        job.exited_seen = False
        job.killed = None
        job.launch_msg = msg

    # -- secrets (S14) --------------------------------------------------------
    def take_sealed(self, msg: dict) -> dict:
        """Open and store the by-value secrets an ``assign`` carries. Returns {name: error reason}
        for the ones that could not be taken; the names that are now in the store are acknowledged
        by the caller. Idempotent: a re-delivered assignment stores the same value again."""
        errors: dict[str, str] = {}
        if not secretlib.SAFE_RUN.match(str(msg.get("run_id", ""))):
            return {x.get("name", "?"): "bad_run_id" for x in msg.get("secrets", [])}
        for sec in msg.get("secrets", []):
            name = sec.get("name", "")
            if "sealed" not in sec:
                continue
            try:
                if not secretlib.NAME_RE.match(name):
                    raise secretlib.SecretError("bad_name")
                self.store.put(msg["run_id"], name, self.keys.unseal(sec["sealed"]))
            except secretlib.SecretError as exc:
                errors[name] = str(exc)
        return errors

    def job_env(self, job: Job, msg: dict) -> tuple[dict | None, str | None]:
        """The environment of this launch's engine, or (None, reason) when a secret cannot be had."""
        env = dict(os.environ)
        grants: dict[str, str] = {}
        for sec in msg.get("secrets", []):
            name = sec.get("name", "")
            try:
                if not secretlib.NAME_RE.match(name):
                    raise secretlib.SecretError("bad_name")
                if "ref" in sec:
                    value = self.sources.resolve(sec["ref"])
                    source, path = secretlib.parse_ref(sec["ref"])
                    if source == "env":
                        env.pop(path, None)
                else:
                    err = msg.get("_secret_errors", {}).get(name)
                    if err:
                        raise secretlib.SecretError(err)
                    value = self.store.get(job.run_id, name)
                grants[name] = value.decode()
            except (secretlib.SecretError, UnicodeDecodeError) as exc:
                kind = "ref" if "ref" in sec else "sealed"
                return None, f"secret_unresolved:{name}:{kind}:{exc}"
        env.update(grants)
        return env, None

    def start_job(self, msg: dict) -> None:
        job = self.jobs.get(msg["job_id"])
        if job is not None and msg["epoch"] <= job.epoch:
            if msg["epoch"] < job.epoch:
                self.fenced(kind="assign", job_id=msg["job_id"], epoch=msg["epoch"],
                            reason="stale_epoch", current=job.epoch)
            return  # re-delivered assignment: idempotent
        run_dir = os.path.join(self.args.state_dir, "runs", msg["run_id"])
        os.makedirs(run_dir, exist_ok=True)
        self.log("assign_received", job_id=msg["job_id"], epoch=msg["epoch"],
                 resume=job is not None)
        if job is None:
            job = self.jobs[msg["job_id"]] = Job(msg, run_dir)
            self.buffer(job.run_id)
        else:  # a resume: the old epoch's engine is fenced before the new one may start
            self.stop_engine(job)
            job.epoch = msg["epoch"]
            job.sent_status = None
            job.killed = None
        job.workdir = os.path.realpath(msg["workdir"]) if msg.get("workdir") else None
        if job.workdir:
            os.makedirs(job.workdir, exist_ok=True)
        job.refused = None
        job.launch_msg = msg
        job.waiting = self.workdir_busy(job)
        if job.waiting:
            job.proc = None
            self.log("assign_queued", job_id=job.job_id, epoch=job.epoch, reason=job.waiting)
            return
        self.launch(job, msg)

    def start_waiting(self) -> None:
        for job in self.jobs.values():
            if job.waiting and not job.killed:
                job.waiting = self.workdir_busy(job)
                if not job.waiting:
                    self.launch(job, job.launch_msg)

    # -- ingest: engine run dir -> on-disk buffer (independent of the link) -----
    def ingest_once(self) -> None:
        for job in self.jobs.values():
            buf = self.buffer(job.run_id)
            if job.proc is None:  # queued or refused: no engine, nothing to ingest
                continue
            try:
                with open(os.path.join(job.run_dir, "events.jsonl"), "rb") as fh:
                    fh.seek(job.read_off)
                    chunk = fh.read()
            except FileNotFoundError:
                continue
            end = chunk.rfind(b"\n") + 1
            entries = []
            for line in chunk[:end].splitlines():
                rec = json.loads(line)
                if "seq" not in rec and "id" in rec:   # L2 W2: a real engine event
                    rec = {**rec, "seq": rec["id"], "epoch": job.epoch}
                if job.killed or rec.get("epoch", 0) < job.epoch:
                    # a killed job's, or an older epoch's, writes never reach the controller
                    self.fenced(kind="event", run_id=job.run_id, seq=rec.get("seq"),
                                epoch=rec.get("epoch"), current=job.epoch,
                                reason="job_killed" if job.killed else "stale_epoch")
                    continue
                entries.append((rec["seq"], rec))
            job.read_off += end
            buf.append(entries)
            if (job.proc.poll() is not None and not entries and end == len(chunk)
                    and not job.killed):
                job.exited_seen = True
        for buf in self.buffers.values():
            buf.flush()

    async def ingest_loop(self) -> None:
        while True:
            self.ingest_once()
            self.start_waiting()
            await asyncio.sleep(0.02)

    # -- one connection --------------------------------------------------
    async def pump(self, send) -> None:
        """Ship buffered events (and final job states) the controller has not committed yet."""
        next_summary = 0.0
        while True:
            for run_id, buf in list(self.buffers.items()):  # incl. runs buffered before a restart
                sent = self.sent.get(run_id, 0)
                if sent - buf.acked < SEND_WINDOW:
                    items = buf.get(sent, BATCH)
                    if items:
                        epoch = items[0][1].get("epoch", 1)  # one epoch per batch
                        cut = next((i for i, it in enumerate(items)
                                    if it[1].get("epoch", 1) != epoch), len(items))
                        items = items[:cut]
                        await send({"t": "events", "run_id": run_id, "epoch": epoch,
                                    "items": [[s, d] for s, d in items]})
                        self.sent[run_id] = items[-1][0]
            for job in list(self.jobs.values()):
                buf = self.buffer(job.run_id)
                for k in job.kills:
                    if not k["sent"]:
                        await send({"t": "killed", "job_id": job.job_id, "run_id": job.run_id,
                                    **{x: y for x, y in k.items() if x != "sent"}})
                        k["sent"] = True
                if job.killed:
                    continue
                status = self.job_status(job, buf)
                if status is not None and status != job.sent_status:
                    await send({"t": "job_state", "job_id": job.job_id, "run_id": job.run_id,
                                "epoch": job.epoch, "state": status[0], "reason": status[1],
                                **({"last_seq": buf.ingested} if status[0] not in (
                                    "running", "queued", "refused") else {})})
                    job.sent_status = status
            if time.monotonic() >= next_summary:  # changed summaries of this worker's live jobs
                next_summary = time.monotonic() + 0.25
                for run_id in sorted(self.unreadable):    # a run the hello could not read
                    summ = self.summarise(run_id)
                    if summ is not None:
                        held = next((j.job_id for j in self.jobs.values() if j.run_id == run_id),
                                    None)
                        await send({"t": "summary", "run_id": run_id, "summary": summ,
                                    "job_id": held})
                        self.sent_summary[run_id] = summ
                        self.unreadable.discard(run_id)
                for job in list(self.jobs.values()):
                    summ = self.summarise(job.run_id)
                    if summ is not None and summ != self.sent_summary.get(job.run_id):
                        await send({"t": "summary", "run_id": job.run_id, "summary": summ,
                                    "job_id": job.job_id})
                        self.sent_summary[job.run_id] = summ
            await asyncio.sleep(0.02)

    # -- run summaries (S11): what the controller's catalogue indexes ------------------
    TERMINAL = ("completed", "succeeded", "failed", "aborted")   # L2 W3

    def summarise(self, run_id: str) -> dict | None:
        """This worker's own account of one run, read from its run dir (the source of truth)."""
        rd = os.path.join(self.args.state_dir, "runs", run_id)
        try:
            with open(os.path.join(rd, "status.json")) as fh:
                st = json.load(fh)
        except FileNotFoundError:
            return None if not os.path.isdir(rd) else {"state": "queued", "phase": "queued",
                                                       "verdict": None, "epoch": None, "events": 0}
        except ValueError:
            return None  # torn read of a file being replaced: the next report has it
        state = st.get("state")
        return {"state": state, "phase": "finished" if state in self.TERMINAL else "running",
                "verdict": state if state in self.TERMINAL else None, "epoch": st.get("epoch"),
                "events": st.get("events", 0), "steer_count": st.get("steer_count", 0),
                "updated_at": st.get("updated_at")}

    def summaries(self) -> dict[str, dict]:
        """Every run dir's summary. A run dir whose status could not be read (a torn read) is left
        out of the map AND named in ``self.unreadable``: the hello says so (``unreadable``), so the
        controller knows the inventory is not complete, and each is re-read until it can be sent."""
        out = {}
        runs_dir = os.path.join(self.args.state_dir, "runs")
        self.unreadable = set()
        for run_id in sorted(os.listdir(runs_dir)):
            summ = self.summarise(run_id)
            if summ is not None:
                out[run_id] = summ
            else:
                self.unreadable.add(run_id)
        return out

    def job_status(self, job: Job, buf: EventBuffer) -> tuple[str, str | None] | None:
        """(state, reason) the controller should hold for this job, None = nothing to say yet."""
        if job.refused:
            return ("refused", job.refused)
        if job.waiting:
            return ("queued", job.waiting)
        if job.proc is None:
            return None
        rc = job.proc.poll()
        if getattr(job, "deadline_killed", False) and rc is not None:   # L2 W5
            return ("aborted", "deadline")
        if rc in (3, 4):  # the engine's own flock backstop fired
            return ("refused", "run_dir_locked" if rc == 3 else "workdir_locked")
        if rc is None:
            return ("running", None)
        if job.exited_seen and buf.ingested == self.sent.get(job.run_id, 0):
            state = "failed"
            try:
                with open(os.path.join(job.run_dir, "status.json")) as fh:
                    state = json.load(fh)["state"]
            except (OSError, ValueError, KeyError):
                pass
            # an engine that exited with its budget spent holds `exhausted`: nothing resumes it here
            return (state if state in self.TERMINAL else "failed", None)
        return None

    # -- run service: live log streams (S8) ---------------------------------
    def file_lines(self, run_dir: str, cursor: int):
        """Complete lines of events.jsonl after ``cursor`` (read line by line, never whole)."""
        try:
            with open(os.path.join(run_dir, "events.jsonl"), "rb") as fh:
                for i, line in enumerate(fh, 1):
                    if i > cursor and line.endswith(b"\n"):
                        yield i, json.loads(line)
        except FileNotFoundError:
            return

    async def read_lines(self, run_id: str, cursor: int):
        """Async generator of ("line", seq, record) then one ("end", state) for a run's log,
        starting after ``cursor``: from the engine's SSE while the engine runs, from the run dir
        once it is gone. ("error", reason) if there is no such run here."""
        run_dir = os.path.join(self.args.state_dir, "runs", run_id)
        if not os.path.isdir(run_dir):
            yield ("error", "no_such_run")
            return
        job = next((j for j in self.jobs.values() if j.run_id == run_id), None)
        while True:
            try:
                with open(os.path.join(run_dir, "engine.json")) as fh:
                    port = json.load(fh)["port"]
            except (OSError, ValueError, KeyError):
                port = None
            if port:
                try:
                    async with self.http.stream(
                            "GET", f"http://127.0.0.1:{port}/events", params={"after": cursor},
                            timeout=httpx.Timeout(5, read=None)) as resp:
                        seq = None
                        async for raw in resp.aiter_lines():
                            if raw.startswith("id: "):
                                seq = int(raw[4:])
                            elif raw.startswith("data: ") and seq is not None and seq > cursor:
                                cursor = seq
                                yield ("line", seq, json.loads(raw[6:]))
                except (httpx.TransportError, OSError):
                    pass
            engine_alive = (job is not None and job.proc is not None
                            and job.proc.poll() is None)
            if engine_alive:
                await asyncio.sleep(0.1)  # starting up, or its SSE just ended: ask again
                continue
            for seq, rec in self.file_lines(run_dir, cursor):  # the engine is gone: the run dir
                cursor = seq
                yield ("line", seq, rec)
            state = "unknown"
            try:
                with open(os.path.join(run_dir, "status.json")) as fh:
                    state = json.load(fh).get("state", "unknown")
            except (OSError, ValueError):
                pass
            yield ("end", state, cursor)
            return

    async def run_stream(self, st: Stream, run_id: str, cursor: int, send) -> None:
        try:
            async for kind, *rest in self.read_lines(run_id, cursor):
                if kind == "line":
                    await st.take()  # no credit, no send: a stalled viewer pauses only this stream
                    await send({"t": "slines", "sid": st.sid, "items": [[rest[0], rest[1]]]})
                elif kind == "end":
                    await send({"t": "send", "sid": st.sid, "state": rest[0], "last": rest[1]})
                else:
                    await send({"t": "serr", "sid": st.sid, "error": rest[0]})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await send({"t": "serr", "sid": st.sid, "error": f"{type(exc).__name__}: {exc}"})

    # -- run service (S13): history of finished and live runs ------------------------------
    def runs_dir(self) -> str:
        return os.path.join(self.args.state_dir, "runs")

    def rs_run_dir(self, run_id: str) -> str:
        if not isinstance(run_id, str) or not SAFE_ID.match(run_id):
            raise RqError(400, "bad_run_id")
        rd = os.path.join(self.runs_dir(), run_id)
        if not os.path.isdir(rd):
            raise RqError(404, "no_such_run", run_id=run_id)
        return rd

    def run_is_live(self, run_id: str) -> bool:
        return any(j.run_id == run_id and j.proc is not None and j.proc.poll() is None
                   for j in self.jobs.values())

    @staticmethod
    def page(msg: dict) -> tuple[int, int]:
        off = max(0, int(msg.get("offset") or 0))
        lim = int(msg.get("limit") or 100)
        return off, max(1, min(lim, MAX_LIST))

    @staticmethod
    def read_small_json(path: str, cap: int = 1 << 20):
        """A small JSON file (status/meta), never more than ``cap`` bytes of it; None if absent/bad."""
        try:
            with open(path, "rb") as fh:
                raw = fh.read(cap + 1)
            return None if len(raw) > cap else json.loads(raw)
        except (OSError, ValueError):
            return None

    def iteration_dirs(self, rd: str) -> list[str]:
        """Iteration directory names in numeric order (names only: no file is opened)."""
        try:
            names = [e.name for e in os.scandir(os.path.join(rd, "iterations")) if e.is_dir()]
        except FileNotFoundError:
            return []
        return sorted(names, key=lambda n: (int(n) if n.isdigit() else 1 << 60, n))

    def log_sources(self, rd: str, iteration: int | None) -> list[tuple[str, int]]:
        """(path, size) of the run's iteration logs, in order; one iteration if asked."""
        if iteration is not None:
            names = [n for n in self.iteration_dirs(rd) if n.isdigit() and int(n) == iteration]
            if not names:
                raise RqError(404, "no_such_iteration", iteration=iteration)
        else:
            names = self.iteration_dirs(rd)
        out = []
        for n in names:
            path = os.path.join(rd, "iterations", n, LOG_NAME)
            try:
                out.append((path, os.stat(path).st_size))
            except FileNotFoundError:
                continue
        return out

    @staticmethod
    def byte_at(sources: list, pos: int, n: int) -> bytes:
        """Up to ``n`` bytes at global offset ``pos`` (within one file; short at a file's end)."""
        for path, size in sources:
            if pos < size:
                with open(path, "rb") as fh:
                    fh.seek(pos)
                    return fh.read(n)
            pos -= size
        return b""

    def align_to_line(self, sources: list, start: int, total: int) -> int:
        """First offset >= start that begins a line (start itself if the byte before it is a newline).
        Scans forward in 64 KB pieces: a line longer than memory cannot hurt it."""
        if start <= 0:
            return 0
        if self.byte_at(sources, start - 1, 1) == b"\n":
            return start
        pos = start
        while pos < total:
            block = self.byte_at(sources, pos, 65536)
            if not block:
                break
            i = block.find(b"\n")
            if i >= 0:
                return pos + i + 1
            pos += len(block)
        return total

    async def file_chunks(self, path: str, start: int, end: int):
        """``path[start:end]`` in RQ_CHUNK pieces; the read itself runs on the pool."""
        loop = asyncio.get_running_loop()
        fh = open(path, "rb")
        try:
            fh.seek(start)
            left = end - start
            while left > 0:
                data = await loop.run_in_executor(self.pool, fh.read, min(RQ_CHUNK, left))
                if not data:
                    raise OSError(f"short read: {left} bytes missing from {os.path.basename(path)}")
                left -= len(data)
                yield data
        finally:
            fh.close()

    async def range_chunks(self, sources: list, start: int, end: int):
        """The bytes [start, end) of the concatenation of ``sources``."""
        pos = 0
        for path, size in sources:
            lo, hi = max(start, pos), min(end, pos + size)
            if lo < hi:
                async for data in self.file_chunks(path, lo - pos, hi - pos):
                    yield data
            pos += size
            if pos >= end:
                return

    @staticmethod
    async def one(data: bytes):
        yield data

    def rs_json(self, obj, status: int = 200):
        body = json_body(obj)
        return status, {"Content-Type": "application/json", "Content-Length": str(len(body))}, \
            self.one(body)

    async def op_list(self, msg: dict):
        off, lim = self.page(msg)
        ids = sorted(n for n in os.listdir(self.runs_dir()) if SAFE_ID.match(n))
        items = []
        for run_id in ids[off:off + lim]:
            summ = self.summarise(run_id)
            if summ is not None:
                items.append({"run_id": run_id, "live": self.run_is_live(run_id), **summ})
        nxt = off + lim if off + lim < len(ids) else None
        return self.rs_json({"total": len(ids), "offset": off, "limit": lim, "next_offset": nxt,
                             "runs": items})

    async def op_status(self, msg: dict):
        rd = self.rs_run_dir(msg["run_id"])
        st = self.read_small_json(os.path.join(rd, "status.json"))
        sources = self.log_sources(rd, None)
        return self.rs_json({"run_id": msg["run_id"], "status": st,
                             "summary": self.summarise(msg["run_id"]),
                             "live": self.run_is_live(msg["run_id"]),
                             "iterations": len(self.iteration_dirs(rd)),
                             "log_bytes": sum(sz for _, sz in sources)})

    async def op_tasks(self, msg: dict):
        rd = self.rs_run_dir(msg["run_id"])
        path = os.path.join(rd, "tasks.json")
        try:
            size = os.stat(path).st_size
        except FileNotFoundError:
            return self.rs_json({"tasks": [], "present": False})
        return 200, {"Content-Type": "application/json", "Content-Length": str(size)}, \
            self.file_chunks(path, 0, size)

    async def op_iterations(self, msg: dict):
        rd = self.rs_run_dir(msg["run_id"])
        names = self.iteration_dirs(rd)
        off, lim = self.page(msg)
        items = []
        for n in names[off:off + lim]:
            base = os.path.join(rd, "iterations", n)
            try:
                size = os.stat(os.path.join(base, LOG_NAME)).st_size
            except FileNotFoundError:
                size = None
            item = {"iteration": int(n) if n.isdigit() else n, "log_bytes": size}
            meta = self.read_small_json(os.path.join(base, "meta.json"), 64 * 1024)
            if meta is not None:
                item["meta"] = meta
            items.append(item)
        nxt = off + lim if off + lim < len(names) else None
        return self.rs_json({"run_id": msg["run_id"], "total": len(names), "offset": off,
                             "limit": lim, "next_offset": nxt, "iterations": items})

    async def op_logs(self, msg: dict):
        """Raw log bytes by byte cursor: the run's iteration logs concatenated (or one iteration's).
        ``cursor``+``limit`` is an exact byte range; ``tail`` is the last N bytes, moved forward to the
        next line start. Headers say where the window is and where to continue."""
        rd = self.rs_run_dir(msg["run_id"])
        it = msg.get("iteration")
        sources = self.log_sources(rd, int(it) if it is not None else None)
        total = sum(sz for _, sz in sources)
        limit = int(msg.get("limit") or 1 << 20)
        if msg.get("tail") is not None:
            start = self.align_to_line(sources, max(0, total - int(msg["tail"])), total)
            end = total
        else:
            start = max(0, int(msg.get("cursor") or 0))
            end = min(total, start + limit)
        start = min(start, total)      # a cursor past the end is an empty window at the end
        end = max(start, min(end, total))
        headers = {"Content-Type": "application/x-ndjson", "Content-Length": str(end - start),
                   "X-Log-Size": str(total), "X-Log-Start": str(start), "X-Log-Next": str(end),
                   "X-Log-Eof": "1" if end >= total else "0"}
        return 200, headers, self.range_chunks(sources, start, end)

    def artifact_root(self, rd: str) -> str:
        return os.path.realpath(os.path.join(rd, "artifacts"))

    async def op_artifacts(self, msg: dict):
        rd = self.rs_run_dir(msg["run_id"])
        root = self.artifact_root(rd)
        items = []
        for dirpath, dirs, files in os.walk(root):
            dirs.sort()
            for name in sorted(files):
                full = os.path.join(dirpath, name)
                if os.path.islink(full):
                    continue
                items.append({"path": os.path.relpath(full, root), "size": os.stat(full).st_size})
        off, lim = self.page(msg)
        return self.rs_json({"run_id": msg["run_id"], "total": len(items), "offset": off,
                             "limit": lim, "artifacts": items[off:off + lim],
                             "next_offset": off + lim if off + lim < len(items) else None})

    async def op_artifact(self, msg: dict):
        rd = self.rs_run_dir(msg["run_id"])
        root = self.artifact_root(rd)
        rel = str(msg.get("path") or "")
        full = os.path.realpath(os.path.join(root, rel))
        if not rel or os.path.commonpath([root, full]) != root or not os.path.isfile(full):
            raise RqError(404, "no_such_artifact", path=rel)
        size = os.stat(full).st_size
        rng = parse_range(msg.get("range"), size)
        base = {"Content-Type": "application/octet-stream", "Accept-Ranges": "bytes"}
        if rng is None:
            return 416, {**base, "Content-Range": f"bytes */{size}", "Content-Length": "0"}, \
                self.one(b"")
        start, end, partial = rng
        headers = {**base, "Content-Length": str(end - start)}
        if partial:
            headers["Content-Range"] = f"bytes {start}-{end - 1}/{size}"
        return (206 if partial else 200), headers, self.file_chunks(full, start, end)

    async def op_delete(self, msg: dict):
        rd = self.rs_run_dir(msg["run_id"])
        run_id = msg["run_id"]
        if self.run_is_live(run_id) or locks.is_locked(os.path.join(rd, "engine.lock")):
            raise RqError(409, "run_active", run_id=run_id)
        await asyncio.get_running_loop().run_in_executor(self.pool, shutil.rmtree, rd)
        self.store.delete_run(run_id)   # the by-value secrets live exactly as long as the run
        for jid in [j.job_id for j in self.jobs.values() if j.run_id == run_id]:
            self.jobs.pop(jid, None)
        buf = self.buffers.pop(run_id, None)
        if buf is not None:
            for ext in ("buf", "ack"):
                with contextlib.suppress(OSError):
                    os.unlink(os.path.join(self.buf_dir, f"{run_id}.{ext}"))
        self.sent.pop(run_id, None)
        self.sent_summary.pop(run_id, None)
        return self.rs_json({"deleted": True, "run_id": run_id})

    async def run_rq(self, call: Stream, msg: dict, send, send_bin) -> None:
        """One run-service request: head, then body chunks against credit, then end."""
        rid = msg["rid"]
        try:
            op = getattr(self, "op_" + str(msg.get("op")), None)
            if op is None:
                raise RqError(400, "unknown_op", op=msg.get("op"))
            try:
                status, headers, body = await op(msg)
            except RqError as exc:
                status, headers, body = self.rs_json({"error": exc.code, **exc.extra}, exc.status)
            except (ValueError, TypeError) as exc:
                status, headers, body = self.rs_json({"error": "bad_request",
                                                      "detail": str(exc)}, 400)
            await send({"t": "rhead", "rid": rid, "status": status, "headers": headers})
            tag = rid.encode().ljust(8)[:8]
            async for chunk in body:
                await call.take()
                await send_bin(tag + chunk)
            await send({"t": "rend", "rid": rid})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await send({"t": "rerr", "rid": rid, "error": f"{type(exc).__name__}: {exc}"})

    async def apply_command(self, msg: dict) -> dict:
        """Apply once. Concurrent and later deliveries of the same id share one outcome."""
        cid = msg["id"]
        if cid in self.cmds.done:
            self.log("cmd_replayed", id=cid)  # seen before: answer again, never apply again
            return self.cmds.done[cid]
        if cid in self.cmd_tasks:
            self.log("cmd_replayed", id=cid)
            return await asyncio.shield(self.cmd_tasks[cid])

        async def run() -> dict:
            self.cmds.begin(cid)  # durable BEFORE the engine is touched
            try:
                result = await self._do(msg)
            except Exception as exc:
                result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            self.cmds.finish(cid, result)
            return result

        task = asyncio.ensure_future(run())
        self.cmd_tasks[cid] = task
        try:
            return await asyncio.shield(task)
        finally:
            if task.done():
                self.cmd_tasks.pop(cid, None)

    async def _do(self, msg: dict) -> dict:
        job = next((j for j in self.jobs.values() if j.job_id == msg.get("job_id")), None)
        if job is None:
            return {"ok": False, "error": "unknown job"}
        epoch = msg.get("epoch")
        reason = ("job_killed" if job.killed else "epoch_required" if not isinstance(epoch, int)
                  else "stale_epoch" if epoch < job.epoch else "epoch_ahead"
                  if epoch > job.epoch else None)
        if reason:
            self.fenced(kind="cmd", id=msg["id"], type=msg.get("type"), epoch=epoch,
                        current=job.epoch, reason=reason)
            return {"ok": False, "error": reason, "epoch": epoch, "current": job.epoch}
        if msg.get("type") == "abort" and getattr(job, "launch_msg", {}).get("engine"):
            from . import l2engine  # L2 W5
            return l2engine.deadline_kill(job)
        if msg.get("type") not in ("steer", "write", "abort"):
            return {"ok": False, "error": f"unknown command type {msg.get('type')!r}"}
        path = os.path.join(job.run_dir, "engine.json")
        for _ in range(100):
            if os.path.exists(path):
                break
            await asyncio.sleep(0.05)
        with open(path) as fh:
            port = json.load(fh)["port"]
        kind = msg["type"]
        body = {"epoch": job.epoch}
        if kind == "steer":
            body.update(text=msg.get("text", ""), command_id=msg["id"])
        elif kind == "write":
            body.update(path=msg.get("path", ""), content=msg.get("content", ""))
        resp = await self.http.post(f"http://127.0.0.1:{port}/{kind}", json=body)
        if resp.status_code == 409:  # the engine's own fence said no
            return {"ok": False, "error": "engine_rejected", "engine": resp.json()}
        resp.raise_for_status()
        return {"ok": True, "engine": resp.json()}

    async def session(self) -> None:
        a = self.args
        self.log("connecting")
        async with websockets.connect(
                a.controller, ping_interval=None, open_timeout=max(2.0, 2 * a.hb_window),
                close_timeout=0.2, max_size=None,
                compression=None) as ws:
            loop = asyncio.get_running_loop()
            dead: asyncio.Future = loop.create_future()
            state = {"rx": time.monotonic()}
            tasks: list[asyncio.Task] = []
            streams: dict[str, Stream] = {}
            calls: dict[str, Stream] = {}   # S13 run-service requests, keyed by rid

            def close_call(rid: str) -> None:
                c = calls.pop(rid, None)
                if c is not None and c.task is not None:
                    c.task.cancel()

            def close_stream(sid: str) -> None:
                st = streams.pop(sid, None)
                if st is not None and st.task is not None:
                    st.task.cancel()

            def declare_dead(reason: str) -> None:
                if not dead.done():
                    dead.set_result(reason)

            async def send(obj: dict) -> None:
                try:
                    await ws.send(json.dumps(obj))
                except Exception:
                    declare_dead("closed")
                    raise

            async def send_bin(data: bytes) -> None:
                try:
                    await ws.send(data)
                except Exception:
                    declare_dead("closed")
                    raise

            async def heartbeats() -> None:
                n = 0
                while True:
                    n += 1
                    await send({"t": "hb", "n": n})
                    await asyncio.sleep(a.hb_interval)


            async def reader() -> None:
                try:
                    async for raw in ws:
                        state["rx"] = time.monotonic()
                        msg = json.loads(raw)
                        kind = msg["t"]
                        if kind == "welcome":
                            # resume = what the catalogue has committed: that IS a cumulative
                            # ack (the acks themselves may have been lost with the old link), so
                            # the send window restarts from it instead of from a stale .ack
                            for run_id, seq in msg["resume"].items():
                                self.buffer(run_id).ack(seq)
                            self.sent = {r: s for r, s in msg["resume"].items()}
                            for job in self.jobs.values():
                                job.sent_status = None
                                for k in job.kills:
                                    k["sent"] = False
                            for job in list(self.jobs.values()):  # the controller's verdict wins
                                v = msg.get("jobs", {}).get(job.job_id)
                                if v is None or job.killed:
                                    continue
                                if v["epoch"] > job.epoch:
                                    self.kill_job(job, "stale_epoch")
                                elif v["state"] == "node_lost":
                                    self.kill_job(job, "node_lost")
                            for run_id in self.buffers:
                                self.sent.setdefault(run_id, 0)
                            self.attempt = 0
                            self.log("connected", resume=msg["resume"])
                            tasks.append(asyncio.create_task(guard(self.pump(send))))
                        elif kind == "assign":
                            errs = self.take_sealed(msg)   # S14: open + store BEFORE launching
                            self.start_job({**msg, "_secret_errors": errs} if errs else msg)
                            stored = [x["name"] for x in msg.get("secrets", [])
                                      if "sealed" in x and x["name"] not in errs]
                            if stored:
                                await send({"t": "secrets_stored", "job_id": msg["job_id"],
                                            "epoch": msg["epoch"], "names": stored})
                        elif kind == "reject":  # permanent refusal: these seqs will never commit
                            self.buffer(msg["run_id"]).ack(msg["through"])
                            self.fenced(kind="events_rejected_by_controller", **{
                                k: msg.get(k) for k in ("run_id", "epoch", "reason", "through")})
                        elif kind == "ack":
                            self.buffer(msg["run_id"]).ack(msg["seq"])
                        elif kind == "nack":  # controller is missing earlier seqs: rewind
                            self.buffer(msg["run_id"]).ack(msg["have"])  # committed up to here
                            self.sent[msg["run_id"]] = msg["have"]
                        elif kind == "cmd":
                            tasks.append(asyncio.create_task(guard(answer(msg))))
                        elif kind == "sopen":
                            close_stream(msg["sid"])  # a reopen replaces the old one
                            st = streams[msg["sid"]] = Stream(msg["sid"], msg["credit"])
                            st.task = asyncio.create_task(guard(self.run_stream(
                                st, msg["run_id"], msg["cursor"], send)))
                        elif kind == "scredit":
                            if msg["sid"] in streams:
                                streams[msg["sid"]].grant(msg["n"])
                        elif kind == "sclose":
                            close_stream(msg["sid"])
                        elif kind == "rq":
                            close_call(msg["rid"])
                            c = calls[msg["rid"]] = Stream(msg["rid"], msg.get("credit", 1))
                            c.task = asyncio.create_task(guard(self.run_rq(
                                c, msg, send, send_bin)))
                        elif kind == "rcredit":
                            if msg["rid"] in calls:
                                calls[msg["rid"]].grant(msg["n"])
                        elif kind == "rcancel":
                            close_call(msg["rid"])
                finally:
                    declare_dead("closed")

            async def answer(msg: dict) -> None:
                result = await self.apply_command(msg)
                await send({"t": "answer", "id": msg["id"], "ok": result.get("ok", False),
                            "result": result})

            async def guard(coro) -> None:
                try:
                    await coro
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    declare_dead(f"error:{type(exc).__name__}")

            await ws.send(json.dumps(self.hello_fault(common.seal_inventory({
                "t": "hello", "worker_id": a.worker_id,
                "labels": [x for x in (a.labels or "").split(",") if x],   # L2 W4
                "pubkey": self.keys.public_b64, "key_id": self.keys.key_id,
                "secret_sources": self.sources.names,
                "acked": {r: b.acked for r, b in self.buffers.items()},
                "last_seq": {r: b.ingested for r, b in self.buffers.items()},
                "summaries": self.summaries(),
                "unreadable": sorted(self.unreadable),
                "held": {j.run_id: j.job_id for j in sorted(self.jobs.values(),
                                                            key=lambda j: j.epoch)}},
                # the manifest: every run dir it has, sealed before any fault can tear a field
                os.listdir(os.path.join(a.state_dir, "runs"))))))
            self.sent_summary = {}  # a new session: live jobs re-report once
            tasks.append(asyncio.create_task(guard(reader())))
            if a.hb_window > 0:
                tasks.append(asyncio.create_task(guard(heartbeats())))
                tasks.append(asyncio.create_task(
                    silence_watchdog(lambda: state["rx"], a.hb_window, declare_dead)))
            reason = await dead
            self.log("dead", reason=reason)
            for t in tasks:
                t.cancel()
            for sid in list(streams):
                close_stream(sid)
            for rid in list(calls):
                close_call(rid)
            ws.transport.abort()  # no close handshake: on a black hole it would never finish

    async def run(self) -> None:
        a = self.args
        self.attempt = 0
        self.http = httpx.AsyncClient(timeout=10)
        asyncio.create_task(self.ingest_loop())
        while True:
            try:
                await self.session()
            except (TimeoutError, OSError, websockets.WebSocketException) as exc:
                self.log("connect_failed", error=type(exc).__name__)
            except Exception as exc:
                self.log("session_error", error=f"{type(exc).__name__}: {exc}")
            delay = jittered_delay(self.rng, self.attempt, a.backoff_base, a.backoff_cap)
            self.attempt += 1
            self.log("retry", attempt=self.attempt, delay=delay)
            await asyncio.sleep(delay)

    def shutdown(self) -> None:
        for job in self.jobs.values():
            if job.proc and job.proc.poll() is None:
                job.proc.terminate()
        for job in self.jobs.values():
            if job.proc:
                try:
                    job.proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    job.proc.kill()
                    job.proc.wait()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--controller", required=True, help="ws://127.0.0.1:PORT/ws/worker")
    ap.add_argument("--worker-id", required=True)
    ap.add_argument("--labels", default="", help="comma-separated labels for the hello")
    ap.add_argument("--state-dir", required=True)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--hb-interval", type=float, default=0.5)
    ap.add_argument("--hb-window", type=float, default=2.0,
                    help="seconds without any frame before the link is dead (0 = no heartbeats)")
    ap.add_argument("--backoff-base", type=float, default=0.1)
    ap.add_argument("--backoff-cap", type=float, default=2.0)
    ap.add_argument("--limit-as-mb", type=int, default=0,
                    help="RLIMIT_AS of this process in MB (0 = none); engine children are not limited")
    ap.add_argument("--secret-sources", default="env",
                    help="comma list of secret sources this worker advertises (env, file; '' = none)")
    ap.add_argument("--secret-file-root", help="directory the file source reads from (relative paths)")
    ap.add_argument("--ready-file")
    args = ap.parse_args()
    common.die_with_parent()
    if args.limit_as_mb:
        threading.stack_size(512 * 1024)  # every pool thread reserves its stack in the address space
        limit = args.limit_as_mb * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (limit, resource.RLIM_INFINITY))
    worker = Worker(args)
    common.write_ready(args.ready_file, {"state_dir": args.state_dir})
    signal.signal(signal.SIGTERM, lambda *_: (worker.shutdown(), os._exit(0)))
    try:
        asyncio.run(worker.run())
    finally:
        worker.shutdown()


if __name__ == "__main__":
    main()
