"""The worker's scan and the hello it builds from it (PRD P.6).

The worker's records are real files in a temporary state directory and the run root is a real
directory; the launcher's answers are written by the test (``ralphd.testing.distfake.launcher_answers``)
and time is the fake clock. A hello is read back through the codec, and judged by the controller's
own manifest transition on a real catalogue where the outcome at the controller is the claim.
"""

from __future__ import annotations

import asyncio
import hashlib
import sqlite3
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller.ledger import Ledger
from ralphd.dist.controller.manifest_transition import apply_hello
from ralphd.dist.launcher.launcher import Launcher
from ralphd.dist.lock import try_lock
from ralphd.dist.protocol import codec, frames, launcher_wire, seam
from ralphd.dist.protocol.manifest import decode_manifest, digest_verifies
from ralphd.dist.store import catalogue as store
from ralphd.dist.worker.records import WorkerRecords
from ralphd.dist.worker.scan import NO_ASSIGNMENT, SCAN_READS, Scanner, greet
from ralphd.dist.worker.start import init_installation
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.launcher_answers import ScriptedLauncher, drive, holder, live, reply

pytestmark = pytest.mark.component

EXITED = reply("exited", outcome="succeeded", evidence="child")
TUPLE = {"assignment": "a-1", "epoch": 1, "outcome": "succeeded", "evidence": "child", "final": 0}
CANCELLED = {"assignment": "a-1", "epoch": 1, "outcome": "aborted", "evidence": "cancelled", "final": 0}


class Node:
    """One installation's worker: its state directory, its run root and its launcher's answers."""

    def __init__(self, path: Path, identity: str = "inst-a") -> None:
        self.state = path / "state"
        self.run_root = path / "runs"
        self.state.mkdir(parents=True)
        self.run_root.mkdir()
        (self.run_root / ".installation").write_text("{}")  # no run dir, whatever its name
        self.identity = identity
        self.launcher = ScriptedLauncher()
        self.clock = FakeClock()
        self.sent: list[str] = []
        self.records = WorkerRecords(self.state)

    def restart(self) -> None:
        """What a restarted worker has: its durable state alone."""
        self.records = WorkerRecords(self.state)

    async def accept(self, n: int = 1, state: str = "pending", **frame) -> None:
        (self.run_root / f"run-{n}").mkdir(exist_ok=True)
        held = await self.records.accept(manifests.assignment_frame(n, **frame))
        completion = {**(TUPLE if state == "finished" else CANCELLED), "assignment": held["assignment"]}
        completion["epoch"] = held["epoch"]
        if state == "live":
            await self.records.mark_live(held["assignment"])
        elif state == "finished":
            await self.records.finish(held["assignment"], completion)
        elif state == "never_started":
            await self.records.never_start(held["assignment"], completion)

    def scanner(self) -> Scanner:
        return Scanner(
            store=self.records,
            bind=self.launcher.bind,
            query=self.launcher.query,
            run_root=self.run_root,
            node="node-a",
            identity=self.identity,
            clock=self.clock,
        )

    async def scan(self) -> dict:
        """One dial's scan and hello, read back as the controller would."""

        async def send(message: str) -> None:
            self.sent.append(message)

        attempt = await self.records.next_attempt()
        scanned = await drive(self.clock, self.scanner().hello(attempt, send))
        assert scanned.hello == self.sent[-1]
        hello = read(scanned.hello)
        assert hello["scan"] == ("ok" if scanned.failed is None else "failed")
        return hello

    def observations(self) -> list[tuple[str, str]]:
        """The logged lock observations, as (run, reading)."""
        return [(one["body"]["run"], one["body"]["lock"]["reading"]) for one in self.records.evidence()]


def read(message: str) -> dict:
    frame = frames.decode_frame(message, sender=frames.WORKER)
    assert digest_verifies(frame.fields)
    return decode_manifest(frame.fields)


@pytest.fixture
async def node(tmp_path) -> Node:
    one = Node(tmp_path / "node-a")
    await one.records.bind(manifests.CATALOGUE, 5)
    return one


@pytest.fixture
def ledger(tmp_path):
    path = tmp_path / "catalogue.db"
    path.touch()
    store.create_catalogue(path, manifests.CATALOGUE).close()
    conn = sqlite3.connect(path, isolation_level=None)
    manifests.seed_catalogue(conn)
    conn.close()
    conn = store.open_connection(path)
    yield Ledger(conn, die=pytest.fail)
    conn.close()


def holds(ledger: Ledger) -> list:
    return ledger.read(lambda view: view.rows("SELECT run_id, cause FROM holds ORDER BY run_id, cause"))


# ---- the reads and the manifest ------------------------------------------------------------------


async def test_the_scan_reads_every_state_until_two_reads_agree(node, ledger) -> None:
    await node.accept(1, "live")
    await node.accept(2)
    await node.accept(3, "finished")
    (node.run_root / "run-9").mkdir()  # no record, but something holds its lock
    node.launcher.answers("run-1", "a-1", live("a-1"))
    node.launcher.answers("run-2", "a-2", reply(), live("a-2"))  # the second read differs
    node.launcher.answers("run-3", "a-3", EXITED)
    node.launcher.answers("run-9", NO_ASSIGNMENT, reply(held=True))
    await node.records.move_watermark("run-1", 1, 0)
    await node.records.buffer_event(
        {"run": "run-1", "epoch": 1, "seq": 1, "device": "8", "inode": "1", "start": 0, "end": 2,
         "sha256": "h", "chain": "c"}
    )
    before_send: list[bool] = []
    waiting = []

    def write_during_the_scan(run: str, assignment: str) -> None:
        if not waiting:
            waiting.append(asyncio.ensure_future(node.records.see_generation(40)))

    async def send(message: str) -> None:
        before_send.append(waiting[0].done())
        node.sent.append(message)

    node.launcher.before = write_during_the_scan
    await drive(node.clock, node.scanner().hello(await node.records.next_attempt(), send))

    asked = {("run-1", "a-1"), ("run-2", "a-2"), ("run-3", "a-3"), ("run-9", NO_ASSIGNMENT)}
    assert set(node.launcher.asked) == asked
    assert all(node.launcher.reads(*one) == 3 for one in asked)
    assert before_send == [False], "a write ran while the scan was open"
    await waiting[0]
    hello = read(node.sent[0])
    assert (hello["name"], hello["identity"], hello["attempt"], hello["scan"]) == ("node-a", "inst-a", 1, "ok")
    assert (hello["catalogue"], hello["generation"]) == (manifests.CATALOGUE, 5)
    assert hello["watermarks"] == [{"run": "run-1", "epoch": 1, "position": 0}]
    assert hello["evidence"] == node.records.evidence()
    first, second, third, lock = hello["entries"]
    assert (first["state"], first["lock"]["reading"], first["buffered"]) == ("live", "own", {"first": 1, "last": 1})
    assert first["sha256"] == hashlib.sha256(b"{}").hexdigest()
    assert (second["state"], second["launcher"]["state"], second["lock"]["reading"]) == ("pending", "live", "own")
    assert (third["state"], third["completion"]["outcome"], third["launcher"]) == (
        "finished", "succeeded", {"state": "exited", "outcome": "succeeded", "evidence": "child", "mark": None},
    )
    assert lock == {"entry": "lock", "run": "run-9", "lock": {"reading": "unidentified", "holder": None}}


async def test_a_healthy_scan_is_welcomed_by_the_controller(node, ledger) -> None:
    for n in (1, 2, 3):
        await node.accept(n, "live")
        node.launcher.answers(f"run-{n}", f"a-{n}", live(f"a-{n}"))

    await node.scan()
    admission = apply_hello(ledger, node.sent[-1])

    assert admission.welcome is not None
    assert holds(ledger) == []
    assert node.records.evidence() == []


@pytest.mark.parametrize(
    ("answered", "reading"),
    [
        (reply("live", by=holder("a-1", marker="elsewhere")), "other_root"),
        (live("a-7"), "other"),  # this installation's engine, of an assignment it has no record of
        (live("a-1", epoch=2), "other"),
        (reply("ambiguous", held=True, reason="lock_held"), "unidentified"),
        (reply("unreadable"), "free"),
    ],
)
async def test_an_entry_types_the_lock_it_read(node, answered: dict, reading: str) -> None:
    await node.accept(1, "live")
    node.launcher.answers("run-1", "a-1", answered)

    [entry] = (await node.scan())["entries"]

    assert entry["lock"]["reading"] == reading
    assert entry["launcher"]["state"] == answered["state"]


async def test_scan_repeats_on_live_with_free_lock(node) -> None:
    await node.accept(1, "live")
    node.launcher.answers("run-1", "a-1", reply("live"), reply("live"), EXITED)

    hello = await node.scan()

    assert node.launcher.reads("run-1", "a-1") == 4, "two identical reads were taken for settled"
    assert hello["entries"][0]["launcher"]["state"] == "exited"


async def test_scan_repeats_on_starting_with_unidentified_holder(node) -> None:
    await node.accept(1)
    starting = reply("starting", held=True)
    node.launcher.answers("run-1", "a-1", starting, starting, live("a-1"))

    hello = await node.scan()

    assert node.launcher.reads("run-1", "a-1") == 4, "two identical reads were taken for settled"
    assert hello["entries"][0]["launcher"]["state"] == "live"


# ---- failed scans --------------------------------------------------------------------------------

NEVER_SETTLES = {
    "reads_never_agree": [live("a-1"), reply()] * SCAN_READS,
    "live_with_a_free_lock": [reply("live")],
    "starting_with_an_unidentified_holder": [reply("starting", held=True)],
}


@pytest.mark.parametrize("never", NEVER_SETTLES)
async def test_scan_fails_after_bounded_repeats(node, ledger, never: str) -> None:
    await node.accept(1, "live")
    node.launcher.answers("run-1", "a-1", *NEVER_SETTLES[never])
    await node.records.log_evidence("ack_refused", {"run": "run-1"})

    hello = await node.scan()

    assert node.launcher.reads("run-1", "a-1") == SCAN_READS
    assert (hello["scan"], hello["entries"]) == ("failed", [])
    assert (hello["identity"], hello["catalogue"], hello["attempt"]) == ("inst-a", manifests.CATALOGUE, 1)
    assert [one["kind"] for one in hello["evidence"]] == ["ack_refused"]
    admission = apply_hello(ledger, node.sent[-1])
    assert (admission.outcome, admission.welcome) == ("withdrawn", None), "the node is eligible"
    assert holds(ledger) == []


async def test_a_failed_scan_is_retried_after_the_backoff(node) -> None:
    await node.accept(1, "live")
    node.launcher.answers("run-1", "a-1", *[reply("live")] * (2 * SCAN_READS), EXITED)
    dialled: list[float] = []
    closed: list[int] = []

    class Link:
        async def send(self, message: str) -> None:
            node.sent.append(message)

        async def close(self) -> None:
            closed.append(len(node.sent))

    async def dial(attempt: int) -> Link:
        dialled.append(node.clock.monotonic())
        return Link()

    await drive(node.clock, greet(node.scanner(), dial, delay=lambda failures: 100.0 * failures))

    assert [read(message)["attempt"] for message in node.sent] == [1, 2, 3]
    assert [read(message)["scan"] for message in node.sent] == ["failed", "failed", "ok"]
    assert closed == [1, 2]
    assert dialled[1] - dialled[0] >= 100.0 and dialled[2] - dialled[1] >= 200.0


@pytest.mark.parametrize("fault", ["unreadable_record", "launcher_gone", "request_refused", "no_run_root"])
async def test_a_scan_that_cannot_read_is_failed_and_header_only(node, fault: str) -> None:
    await node.accept(1, "live")
    node.launcher.answers("run-1", "a-1", live("a-1"))
    query = node.launcher.query
    if fault == "unreadable_record":
        [record] = (node.state / "assignments").iterdir()
        record.write_text("{")
    elif fault == "no_run_root":
        node.run_root = node.run_root / "absent"
    else:

        async def query(run: str, assignment: str) -> dict:
            if fault == "launcher_gone":
                raise ConnectionError("gone")
            return {"ok": False, "reason": "assignment_mismatch"}

    node.launcher.query = query

    hello = await node.scan()

    assert (hello["scan"], hello["entries"], hello["identity"]) == ("failed", [], "inst-a")


async def test_an_unbound_worker_says_no_catalogue_and_no_generation(tmp_path) -> None:
    unbound = Node(tmp_path / "unbound")

    hello = await unbound.scan()

    assert (hello["catalogue"], hello["generation"], hello["scan"], hello["entries"]) == (None, None, "ok", [])


# ---- observations --------------------------------------------------------------------------------

FOREIGN = {
    "unidentified": reply(held=True),
    "other_engine": reply(by=holder("a-7")),
    "other_root": reply(by=holder("a-1", marker="elsewhere")),
}


@pytest.mark.parametrize("state", ["pending", "live", "finished", "never_started", None])
@pytest.mark.parametrize("held_by", FOREIGN)
async def test_every_foreign_holder_is_logged_as_it_is_read(node, state: str | None, held_by: str) -> None:
    if state is None:
        (node.run_root / "run-1").mkdir()
    else:
        await node.accept(1, state)
    assignment = NO_ASSIGNMENT if state is None else "a-1"
    node.launcher.answers("run-1", assignment, FOREIGN[held_by])
    logged_at_query: list[int] = []
    node.launcher.before = lambda run, one: logged_at_query.append(len(node.records.evidence()))

    await node.scan()

    reading = "other" if held_by == "other_engine" else held_by
    assert node.observations() == [("run-1", reading)] * 2
    assert logged_at_query == [0, 1]


async def test_the_workers_own_identified_engine_is_not_logged(node) -> None:
    await node.accept(1, "finished")
    await node.accept(1, "live", epoch=2, assignment="a-1b")
    node.launcher.answers("run-1", "a-1", reply("exited", by=holder("a-1b", 2)))
    node.launcher.answers("run-1", "a-1b", live("a-1b", 2))

    first, second = (await node.scan())["entries"]

    assert (first["lock"]["reading"], second["lock"]["reading"]) == ("other", "own")
    assert node.observations() == []


async def test_starting_unidentified_holder_not_logged(node) -> None:
    await node.accept(1, "finished")  # an earlier epoch's record reads the same lock
    await node.accept(1, epoch=2, assignment="a-1b")
    node.launcher.answers("run-1", "a-1b", reply("starting", held=True), live("a-1b", 2))
    node.launcher.answers("run-1", "a-1", reply("exited", held=True), reply("exited", by=holder("a-1b", 2)))

    await node.scan()

    assert node.observations() == []


async def test_an_identified_holder_of_a_starting_run_is_logged(node) -> None:
    await node.accept(1)
    node.launcher.answers("run-1", "a-1", reply("starting", by=holder("a-7")))

    await node.scan()

    assert set(node.observations()) == {("run-1", "other")}


async def test_an_observation_is_durable_before_the_next_query(node) -> None:
    await node.accept(1)
    await node.accept(2)
    node.launcher.answers("run-1", "a-1", reply(held=True))

    def die(run: str, assignment: str) -> None:
        if run == "run-2":
            raise RuntimeError("the worker dies here")

    node.launcher.before = die

    with pytest.raises(RuntimeError):
        await node.scan()

    node.restart()
    assert node.observations() == [("run-1", "unidentified")]


async def test_probe_observation_lifetime(tmp_path, node) -> None:
    other = Node(tmp_path / "node-b", "inst-b")
    await other.records.bind(manifests.CATALOGUE, 5)
    await node.accept(1)
    node.launcher.answers("run-1", "a-1", reply(held=True))
    first = await node.scan()

    # scoped to its installation
    assert (await other.scan())["evidence"] == []
    # kept across a worker death
    node.restart()
    assert node.records.evidence() == first["evidence"] != []
    # replaced by the next scan: its entry says what it reads now, and the log keeps what was seen
    node.launcher.answers("run-1", "a-1", reply())
    second = await node.scan()
    assert first["entries"][0]["lock"]["reading"] == "unidentified"
    assert second["entries"][0]["lock"] == {"reading": "free", "holder": None}
    assert second["evidence"] == first["evidence"]


# ---- command entries -----------------------------------------------------------------------------


async def test_a_command_without_its_record_is_an_orphan_entry(node) -> None:
    await node.accept(1, "live")
    node.launcher.answers("run-1", "a-1", live("a-1"))
    bound = {"run": "run-1", "epoch": 1, "assignment": "a-1", "kind": "note", "arguments": "{}", "principal": {"id": "local", "name": "local"}}
    lost = {**bound, "run": "run-2", "assignment": "a-2"}
    await node.records.begin_command("c-1", bound)
    await node.records.begin_command("c-2", lost)

    entry, orphan = (await node.scan())["entries"]

    assert [command["command"] for command in entry["commands"]] == ["c-1"]
    assert (orphan["entry"], orphan["run"], orphan["assignment"]) == ("orphan_command", "run-2", "a-2")
    assert orphan["command"] == {"command": "c-2", "state": "begin", "binding": lost, "reply": None}


# ---- the real launcher's answers -----------------------------------------------------------------


async def test_the_real_launchers_answers_are_the_ones_the_scan_reads(tmp_path) -> None:
    identity = init_installation(str(tmp_path / "state"), str(tmp_path / "runs"))
    (tmp_path / "runs" / "run-1").mkdir()
    records = WorkerRecords(tmp_path / "state")
    await records.bind(manifests.CATALOGUE, 5)
    launcher = Launcher(
        run_root=str(tmp_path / "runs"), engine_command=["/bin/true"], launch_timeout=1, clock=FakeClock()
    )
    launcher.open()
    held = try_lock(str(tmp_path / "runs" / "run-1"))

    async def query(run: str, assignment: str) -> dict:
        request = {"verb": "query", "run": run, "assignment": assignment}
        return launcher.handle(codec.canonical_dumps(launcher_wire.decode_request(request)))

    sent: list[str] = []

    async def send(message: str) -> None:
        sent.append(message)

    scanner = Scanner(
        store=records, bind=ScriptedLauncher().bind, query=query, run_root=tmp_path / "runs", node="node-a", identity=identity, clock=FakeClock()
    )
    try:
        seam.reset_hits()
        scanned = await scanner.hello(1, send)
    finally:
        held.release()
        launcher.close()

    assert scanned.failed is None
    [entry] = read(sent[0])["entries"]
    assert entry == {"entry": "lock", "run": "run-1", "lock": {"reading": "unidentified", "holder": None}}
