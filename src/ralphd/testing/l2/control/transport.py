"""Worker-side transport state for S1: the on-disk event buffer, the command log, the backoff.

``EventBuffer``  per-run, on disk, entries kept until acknowledged:
    <dir>/<run_id>.buf   JSON lines {"seq", "data"}, appended + fsync'd before anything is sent
    <dir>/<run_id>.ack   the highest acknowledged seq, replaced atomically
  ``ingested`` (the highest seq ever buffered) is derived, never stored: max(acked, last buffered
  seq), because entries are only discarded once acked. A torn trailing line (kill mid-write) is
  ignored on load. Compaction rewrites the .buf with only the unacknowledged tail, ack file first,
  so a crash between the two steps leaves stale (already acked) lines that load() filters out.

``silence_watchdog``  the missed-heartbeat detector both ends of the link run. It sleeps until
  the exact moment the silence would reach ``window - detect_guard(window)`` (never a polling
  tick), so the declaration lands INSIDE the configured window even with event-loop jitter: the
  window is a bound on detection latency, not a minimum silence.

``CommandLog``   at-most-once command application that survives a worker restart. A ``begin``
  record is fsync'd BEFORE the command is applied and a ``done`` record (with the answer) after.
  A command seen again replays its recorded answer and is never applied again; a ``begin`` with no
  ``done`` (the worker died mid-apply) answers "indeterminate" rather than risking a second apply.
"""
from __future__ import annotations

import asyncio
import json
import os
import random
import time
from collections.abc import Callable

COMPACT_AFTER = 500  # acked-but-still-in-file lines before the buffer file is rewritten


def jittered_delay(rng: random.Random, attempt: int, base: float, cap: float) -> float:
    """'Equal jitter' backoff: half the exponential step is fixed, half is random in [0, step/2]."""
    step = min(cap, base * 2 ** attempt)
    return step / 2 + rng.uniform(0, step / 2)


def detect_guard(window: float) -> float:
    """Head start the watchdog takes on the window, absorbing event-loop scheduling lateness."""
    return min(0.1, window / 10)


async def silence_watchdog(last_rx: Callable[[], float], window: float,
                           on_dead: Callable[[str], None]) -> None:
    """Call ``on_dead("hb_timeout")`` once no frame has been received (``last_rx()``, a
    time.monotonic() stamp) for ``window - detect_guard(window)`` seconds; then return."""
    threshold = window - detect_guard(window)
    while True:
        remaining = last_rx() + threshold - time.monotonic()
        if remaining <= 0:
            on_dead("hb_timeout")
            return
        await asyncio.sleep(remaining)


def _fsync_dir(path: str) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class EventBuffer:
    def __init__(self, directory: str, run_id: str):
        self.dir = directory
        self.run_id = run_id
        self.buf_path = os.path.join(directory, f"{run_id}.buf")
        self.ack_path = os.path.join(directory, f"{run_id}.ack")
        self.acked = 0
        self.pending: list[tuple[int, dict]] = []  # contiguous seqs, all > acked
        self.in_file = 0                            # lines currently in the .buf file
        self._ack_dirty = False
        self._fh = None
        os.makedirs(directory, exist_ok=True)
        self._load()

    def _load(self) -> None:
        try:
            with open(self.ack_path) as fh:
                self.acked = int(fh.read().strip() or 0)
        except (FileNotFoundError, ValueError):
            self.acked = 0
        try:
            with open(self.buf_path, "rb") as fh:
                for line in fh:
                    if not line.endswith(b"\n"):
                        break  # torn tail
                    self.in_file += 1
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        break
                    if rec["seq"] > self.acked and (
                            not self.pending or rec["seq"] == self.pending[-1][0] + 1):
                        self.pending.append((rec["seq"], rec["data"]))
        except FileNotFoundError:
            pass
        if self.in_file and self.pending is not None:
            self._rewrite()  # drops any torn tail so appends start on a line boundary

    @property
    def ingested(self) -> int:
        return self.pending[-1][0] if self.pending else self.acked

    def append(self, entries: list[tuple[int, dict]]) -> None:
        """Buffer new entries (strictly the next seqs), durably, before they are ever sent."""
        entries = [e for e in entries if e[0] > self.ingested]
        if not entries:
            return
        if self._fh is None:
            self._fh = open(self.buf_path, "ab")
        for seq, data in entries:
            self._fh.write(json.dumps({"seq": seq, "data": data}).encode() + b"\n")
        self._fh.flush()
        os.fsync(self._fh.fileno())
        self.in_file += len(entries)
        self.pending.extend(entries)

    def get(self, after: int, limit: int = 200) -> list[tuple[int, dict]]:
        """Pending entries with seq > after (after below the buffer's start clamps to it)."""
        if not self.pending or after >= self.pending[-1][0]:
            return []
        start = max(0, after + 1 - self.pending[0][0])
        return self.pending[start:start + limit]

    def ack(self, seq: int) -> None:
        """Cumulative acknowledgement: everything <= seq may be discarded."""
        if seq <= self.acked:
            return
        self.acked = seq
        k = 0
        while k < len(self.pending) and self.pending[k][0] <= seq:
            k += 1
        del self.pending[:k]
        self._ack_dirty = True

    def flush(self) -> None:
        """Persist the ack watermark, and compact the buffer file when worth it."""
        if self._ack_dirty:
            tmp = self.ack_path + ".tmp"
            with open(tmp, "w") as fh:
                fh.write(str(self.acked))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.ack_path)
            self._ack_dirty = False
        if self.in_file - len(self.pending) >= COMPACT_AFTER:
            self._rewrite()

    def _rewrite(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None
        tmp = self.buf_path + ".tmp"
        with open(tmp, "wb") as fh:
            fh.writelines(json.dumps({"seq": seq, "data": data}).encode() + b"\n" for seq, data in self.pending)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.buf_path)
        _fsync_dir(self.dir)
        self.in_file = len(self.pending)

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None


class CommandLog:
    def __init__(self, path: str):
        self.path = path
        self.done: dict[str, dict] = {}
        begun: set[str] = set()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            with open(path, "rb") as fh:
                for line in fh:
                    if not line.endswith(b"\n"):
                        break
                    rec = json.loads(line)
                    if rec["phase"] == "begin":
                        begun.add(rec["id"])
                    else:
                        self.done[rec["id"]] = rec["result"]
        except FileNotFoundError:
            pass
        self._fh = open(path, "ab")
        for cid in begun - set(self.done):  # died between begin and done
            self._write("done", cid, {"ok": False, "error": "indeterminate: worker restarted "
                                                            "while applying; not re-applied"})

    def _write(self, phase: str, cid: str, result: dict | None = None) -> None:
        rec = {"phase": phase, "id": cid}
        if result is not None:
            rec["result"] = result
            self.done[cid] = result
        self._fh.write(json.dumps(rec).encode() + b"\n")
        self._fh.flush()
        os.fsync(self._fh.fileno())

    def begin(self, cid: str) -> None:
        self._write("begin", cid)

    def finish(self, cid: str, result: dict) -> None:
        self._write("done", cid, result)
