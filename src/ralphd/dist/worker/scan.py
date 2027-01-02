"""The scan a worker makes before each `hello`, and the manifest it builds from it (PRD P.6).

A scan holds the worker's serializer from before its first query until its hello is sent. Before anything
else the records are completed from the authority directory (PRD P.6), whatever the launcher is or says;
the directory's lock is let go before the launcher is asked anything. Then the scan binds the launcher
(``ralphd.dist.worker.launcher_client``), also where that completion failed: a launcher on another run
root is asked nothing, and the scan fails as ``launcher_mismatch``. It then asks the launcher for every
assignment record's state with the run's lock, and for the lock of every run dir it has no record of,
then asks again, until two successive reads agree. It reads again however well they agree while a `live`
state meets a free lock, or a `starting` one a holder nothing identifies [``scan_until_stable``].
`SCAN_READS` reads that never settle fail the scan, as does a record or a launcher answer that cannot be
read. A failed scan's hello is its header only [``failed_scan_header_only``].

Every held lock that is not the worker's own identified engine goes into the evidence log as it is
read [``log_every_foreign_lock``], but for an unidentified holder of a run that is `starting`. It is
there, durably, before the `hello` that carries it is sent [``evidence_logged_before_send``].
"""

from __future__ import annotations

import os
import sys
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from ralphd.dist.protocol import codec, engine_records, frames, launcher_wire, manifest, seam, transport
from ralphd.dist.protocol.clock import Clock
from ralphd.dist.worker.launcher_client import LauncherMismatch
from ralphd.dist.worker.records import ScanFailed, Scan, Snapshot, WorkerRecords

# the reads of one scan, and the seconds it waits before each one after the second
SCAN_READS = 10
SCAN_PAUSE = 0.05
# what a `query` for the lock of a run without a record names: no assignment has this id
NO_ASSIGNMENT = ""

# `bind()`: check the launcher's run root, before it is asked anything
Bind = Callable[[], Awaitable[None]]
# `query(run, assignment)`: the launcher's reply to that request (``launcher_wire``)
Query = Callable[[str, str], Awaitable[Mapping[str, Any]]]
# one read: the reply for each (run, assignment) asked about
Read = dict[tuple[str, str], dict[str, Any]]


class Link(Protocol):
    async def send(self, message: str) -> None: ...

    async def close(self) -> None: ...


@dataclass(frozen=True)
class Scanned:
    hello: str
    failed: str | None = None  # why the scan failed
    too_large: bool = False  # a notice went in the `hello`'s place, which the controller refuses


def _is_run_dir(name: str) -> bool:
    try:
        return engine_records.is_run_id(name)
    except UnicodeEncodeError:  # a name that is not UTF-8 is no run id
        return False


def _by_run(snapshot: Snapshot) -> dict[str, list[Mapping[str, Any]]]:
    """Each run's assignment records, the highest epoch first: only it can be `starting`."""
    records: dict[str, list[Mapping[str, Any]]] = {}
    for record in sorted(snapshot.assignments, key=lambda one: -one["epoch"]):
        records.setdefault(record["run"], []).append(record)
    return records


def _compared(read: Read) -> bytes:
    return codec.canonical_dumps([[run, assignment, reply] for (run, assignment), reply in sorted(read.items())])


def _unsettled(read: Read) -> bool:
    return any(
        (reply["state"] == "live" and reply["lock"] == "free")
        or (reply["state"] == "starting" and reply["lock"] == "held" and reply["holder"] is None)
        for reply in read.values()
    )


def _is_engine_of(holder: Mapping[str, Any], record: Mapping[str, Any]) -> bool:
    return (holder["assignment"], holder["epoch"]) == (record["assignment"], record["epoch"])


def _also(failed: str | None, why: str) -> str:
    return why if failed is None else f"{failed}; {why}"


class Scanner:
    def __init__(
        self,
        *,
        store: WorkerRecords,
        bind: Bind,
        query: Query,
        run_root: str | os.PathLike[str],
        node: str,
        identity: str,
        clock: Clock,
        limit: int = transport.MAX_FRAME_BYTES,
    ) -> None:
        """`identity` is the installation's, which its engines carry as their run-root marker. `limit`
        is the most bytes of a `hello`, the controller's frame limit."""
        self.store = store
        self.bind = bind
        self.query = query
        self.run_root = os.fspath(run_root)
        self.node = node
        self.identity = identity
        self.clock = clock
        self.limit = limit
        self._left_out = False  # whether a notice has left positions and evidence out
        self._unlogged: list[dict[str, Any]] = []  # [``evidence_logged_before_send``] disabled

    async def hello(self, attempt: int, send: Callable[[str], Awaitable[None]]) -> Scanned:
        """Scan and `send` the hello of dial `attempt`; no other write runs until it is sent."""
        async with self.store.scan() as scan:
            self._unlogged = []
            scanned = await self._scan(scan, attempt)
            await send(scanned.hello)
            for body in self._unlogged:  # disabled, what was sent is logged only now
                scan.log_evidence(manifest.OBSERVATION_KIND, body)
        return scanned

    async def _scan(self, scan: Scan, attempt: int) -> Scanned:
        snapshot = read = failed = None
        result = "failed"
        try:  # first, and without the launcher: the records say what the authority directory's writes said
            scan.complete()
        except ScanFailed as exc:
            failed = str(exc)
        try:
            await self.bind()
            if failed is None:
                snapshot = scan.snapshot()
                read, failed = await self._until_stable(scan, snapshot)
        except LauncherMismatch as exc:
            failed, result = _also(failed, str(exc)), "launcher_mismatch"
        except (OSError, EOFError, codec.CodecError) as exc:  # of `bind`
            failed = _also(failed, f"the launcher cannot be reached: {exc}")
        except ScanFailed as exc:
            failed = str(exc)
        entries: list[dict[str, Any]] = []
        if read is not None and (failed is None or not seam.enabled("failed_scan_header_only")):
            entries = self._entries(snapshot, read)
        header = scan.header()
        evidence = list(header.evidence)
        for offset, body in enumerate(self._unlogged):
            entry = {"id": scan.next_evidence_id() + offset, "kind": manifest.OBSERVATION_KIND, "body": body}
            evidence.append(entry)
        watermarks = header.watermarks
        if self._left_out and not seam.enabled("oversize_evidence_kept"):
            watermarks, evidence = [], []  # disabled, what a notice left out is not said again
        catalogue = header.binding["catalogue"]
        fields = {
            "version": frames.PROTOCOL_VERSION,
            "attempt": attempt,
            "name": self.node,
            "identity": self.identity,
            "catalogue": catalogue,
            "generation": None if catalogue is None else header.binding["generation"],
            "scan": "ok" if failed is None else result,
            "watermarks": watermarks,
            "evidence": evidence,
            "entries": entries,
        }
        fields["digest"] = manifest.manifest_digest(fields)
        return self._fitted(codec.canonical_dumps({"type": "hello", **fields}), fields, failed)

    def _fitted(self, hello: bytes, fields: Mapping[str, Any], failed: str | None) -> Scanned:
        """The `hello`, or, when it is over the limit, the notice in its place
        [``oversize_notice_is_fixed_size``]: of the header only what has a bounded size, and no part
        of the positions, evidence or entries, which the worker keeps [``oversize_evidence_kept``]
        for the first `hello` that fits."""
        size = len(hello)
        if size <= self.limit or not seam.enabled("oversize_notice_is_fixed_size"):
            if manifest.warns(size, self.limit):
                self._warn(f"the manifest is {size} bytes of at most {self.limit}")
            return Scanned(hello.decode("utf-8"), failed)
        self._warn(f"the manifest is {size} bytes, over the limit of {self.limit}: a notice is sent in its place")
        self._left_out = True
        notice = frames.encode_frame(
            "hello",
            **{name: fields[name] for name in ("version", "attempt", "name", "identity", "catalogue", "generation")},
            scan=frames.MANIFEST_TOO_LARGE,
            size=size,
            limit=self.limit,
            missing=list(frames.NOTICE_MISSING),
        )
        return Scanned(notice.decode("utf-8"), failed, too_large=True)

    def _warn(self, message: str) -> None:
        print(f"worker: warning: {message}", file=sys.stderr, flush=True)

    # ---- the reads ------------------------------------------------------------------------------

    async def _until_stable(self, scan: Scan, snapshot: Snapshot) -> tuple[Read, str | None]:
        """The last read, and why the scan failed when the reads never settled."""
        records = _by_run(snapshot)
        previous = await self._read(scan, records)
        for made in range(2, SCAN_READS + 1):
            if made > 2:
                await self.clock.sleep(SCAN_PAUSE)
            read = await self._read(scan, records)
            stable = _compared(read) == _compared(previous) and not _unsettled(read)
            if not seam.enabled("scan_until_stable") or stable:
                return read, None
            previous = read
        return previous, f"the launcher's state did not settle in {SCAN_READS} reads"

    async def _read(self, scan: Scan, records: Mapping[str, list[Mapping[str, Any]]]) -> Read:
        read: Read = {}
        for run in sorted({*records, *self._run_dirs()}):
            of_run = records.get(run, [])
            starting = False
            for assignment in [record["assignment"] for record in of_run] or [NO_ASSIGNMENT]:
                reply = await self._ask(run, assignment)
                starting = starting or reply["state"] == "starting"
                self._observe(scan, run, reply, of_run, starting)
                read[run, assignment] = reply
        return read

    async def _ask(self, run: str, assignment: str) -> dict[str, Any]:
        try:
            return launcher_wire.decode_query_reply(await self.query(run, assignment))
        except (OSError, EOFError, codec.CodecError) as exc:
            raise ScanFailed(f"the launcher's state of run {run!r} cannot be read: {exc}") from None

    def _run_dirs(self) -> list[str]:
        try:
            with os.scandir(self.run_root) as found:
                names = [entry.name for entry in found if entry.is_dir()]
        except OSError as exc:
            raise ScanFailed(f"the run root cannot be listed: {exc}") from None
        return [name for name in names if _is_run_dir(name)]

    def _lock(self, reply: Mapping[str, Any], record: Mapping[str, Any] | None) -> dict[str, Any]:
        """The lock as a manifest types it, seen beside `record`."""
        holder = reply["holder"]
        if reply["lock"] == "free":
            return {"reading": "free", "holder": None}
        if holder is None:
            return {"reading": "unidentified", "holder": None}
        if holder["marker"] != self.identity:
            reading = "other_root"
        elif record is not None and _is_engine_of(holder, record):
            reading = "own"
        else:
            reading = "other"
        return {"reading": reading, "holder": {name: holder[name] for name in ("assignment", "epoch")}}

    def _observe(
        self,
        scan: Scan,
        run: str,
        reply: Mapping[str, Any],
        records: list[Mapping[str, Any]],
        starting: bool,
    ) -> None:
        """Log the lock just read when a holder that is not the worker's own engine has it."""
        holder = reply["holder"]
        if reply["lock"] == "free":
            return
        if holder is None:
            if starting:  # a start in progress: its engine has not yet said who it is
                return
        elif holder["marker"] == self.identity and any(_is_engine_of(holder, record) for record in records):
            return
        running = any(record["state"] in ("pending", "live") for record in records)
        if not seam.enabled("log_every_foreign_lock") and running:
            return
        body = {"run": run, "lock": self._lock(reply, None)}
        if seam.enabled("evidence_logged_before_send"):
            scan.log_evidence(manifest.OBSERVATION_KIND, body)
        else:
            self._unlogged.append(body)

    # ---- the manifest ---------------------------------------------------------------------------

    def _entries(self, snapshot: Snapshot, read: Read) -> list[dict[str, Any]]:
        entries = []
        recorded = set()
        for record in sorted(snapshot.assignments, key=lambda one: (one["run"], one["epoch"])):
            run, assignment, epoch = record["run"], record["assignment"], record["epoch"]
            recorded.add(assignment)
            reply = read[run, assignment]
            buffered = snapshot.buffered.get((run, epoch))
            entries.append(
                {
                    "entry": "assignment",
                    **{
                        name: record[name]
                        for name in (
                            "run", "assignment", "job", "epoch", "node", "installation",
                            "catalogue", "generation", "state", "completion",
                        )
                    },
                    "sha256": manifest.record_digest(record["payload"].encode("utf-8"), record["sha256"]),
                    "launcher": {name: reply[name] for name in frames.LAUNCHER_FIELDS},
                    "lock": self._lock(reply, record),
                    "buffered": None
                    if buffered is None
                    else {"first": buffered[0]["seq"], "last": buffered[-1]["seq"]},
                    "commands": [
                        logged.entry for logged in snapshot.commands if logged.assignment == assignment
                    ],
                }
            )
        for (run, assignment), reply in sorted(read.items()):
            if assignment == NO_ASSIGNMENT and reply["lock"] == "held":
                entries.append({"entry": "lock", "run": run, "lock": self._lock(reply, None)})
        for logged in snapshot.commands:
            if logged.assignment not in recorded and seam.enabled("orphan_command_entries"):
                entries.append(
                    {
                        "entry": "orphan_command",
                        "run": logged.run,
                        "assignment": logged.assignment,
                        "command": logged.entry,
                    }
                )
        return entries


async def greet(
    scanner: Scanner, dial: Callable[[int], Awaitable[Link]], *, delay: Callable[[int], float]
) -> Link:
    """Dial, scan and say hello until a scan does not fail, and return that hello's link.

    Each dial takes the next attempt number, which `dial` is given. A failed scan's link is
    closed once its header is sent, and the `n`-th failure in a row waits `delay(n)` seconds before the next dial.
    The link of a notice is returned whatever its scan came to: the controller's refusal is to be read
    from it.
    """
    failures = 0

    async def connect(attempt: int) -> tuple[int, Link]:
        return attempt, await dial(attempt)

    while True:
        attempt, link = await scanner.store.dial(connect)
        scanned = await scanner.hello(attempt, link.send)
        if scanned.failed is not None:
            print(f"worker: scan failed: {scanned.failed}", file=sys.stderr, flush=True)
        if scanned.failed is None or scanned.too_large:
            return link
        await link.close()
        failures += 1
        await scanner.clock.sleep(delay(failures))
