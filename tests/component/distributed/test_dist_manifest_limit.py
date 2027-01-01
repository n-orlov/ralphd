"""The manifest's limit and the notice sent in place of a `hello` over it (PRD C.3).

The worker's side is its real records and its real `Scanner` over a launcher the test answers for,
the controller's its real hello admission over a real catalogue (``test_dist_manifest_admission``).
A manifest is brought to a size to the byte by one evidence entry of a kind nothing judges. The last
cases run the whole worker against the worker listener.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import os
import random
import sqlite3
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import links, reads
from ralphd.dist.controller.ledger import Decision, Write
from ralphd.dist.protocol import codec, frames, manifest, transport
from ralphd.dist.protocol.causes import STOP_CAUSES
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import consistency
from ralphd.dist.worker import start as worker_start
from ralphd.dist.worker.records import WorkerRecords
from ralphd.dist.worker.scan import Scanner, greet
from ralphd.testing.distfake import manifests, opening
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.manifests import assignment_entry, completion, hello
from tests.component.distributed.test_dist_manifest_admission import Connection, World
from tests.component.distributed.test_dist_worker_start import node  # noqa: F401 - fixtures
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

LIMIT = transport.MAX_FRAME_BYTES
# every table that says something of a run
RUN_TABLES = (
    "jobs", "runs", "queue", "assignments", "verdicts", "holds", "events", "event_cursors",
    "command_bindings", "completion_pending", "advertised_seqs", "stop",
)


@contextlib.contextmanager
def a_world(path: Path, *, delivery: str = "sent"):
    """Three runs handed to node-a, which has no key."""
    database = path / "catalogue.db"
    database.touch()
    store.create_catalogue(database, manifests.CATALOGUE).close()
    conn = sqlite3.connect(database, isolation_level=None)
    manifests.seed_catalogue(conn, delivery=delivery)
    conn.close()
    one = World(database)
    try:
        yield one
    finally:
        one.conn.close()


@pytest.fixture
def world(tmp_path):
    with a_world(tmp_path) as one:
        yield one
    assert consistency.classify_with_consistency(tmp_path / "catalogue.db").ok


def reply(state: str, assignment: str, *, lock: str = "free", outcome=None, evidence=None) -> dict:
    holder = None if lock == "free" else {"assignment": assignment, "epoch": 1, "marker": "inst-a"}
    return {
        "ok": True, "state": state, "reason": None, "outcome": outcome, "evidence": evidence, "mark": None,
        "lock": lock, "holder": holder,
    }


class Installed:
    """node-a's records: run-1 settled, run-2 live and run-3 pending, and what its launcher says."""

    def __init__(self, path: Path) -> None:
        path.mkdir(exist_ok=True)
        self.run_root = path / "runs"
        self.run_root.mkdir()
        (path / "state").mkdir(mode=0o700)
        self.records = WorkerRecords(path / "state")
        self.replies = {
            "a-1": reply("exited", "a-1", outcome="succeeded", evidence="child"),
            "a-2": reply("live", "a-2", lock="held"),
            "a-3": reply("none", "a-3"),
        }
        self.unreachable = False
        self.attempts = 0

    async def take_assignments(self) -> None:
        await self.records.bind(manifests.CATALOGUE, 5)
        for n in (1, 2, 3):
            await self.records.accept(manifests.assignment_frame(n))
        await self.records.finish("a-1", completion(1))
        await self.records.mark_live("a-2")

    def scanner(self, limit: int = LIMIT) -> Scanner:
        async def bind() -> None:
            if self.unreachable:
                raise OSError("no launcher")

        async def query(run: str, assignment: str) -> dict:
            return self.replies[assignment]

        return Scanner(
            store=self.records, bind=bind, query=query, run_root=self.run_root, node="node-a", identity="inst-a",
            clock=FakeClock(), limit=limit,
        )

    async def scan(self, limit: int = LIMIT, *, attempt: int | None = None):
        sent: list[str] = []

        async def send(message: str) -> None:
            sent.append(message)

        self.attempts = self.attempts + 1 if attempt is None else attempt
        scanned = await self.scanner(limit).hello(self.attempts, send)
        assert sent == [scanned.hello]
        return scanned

    async def pad_to(self, size: int, *, kind: str = "padding") -> None:
        """One more evidence entry, after which the next `hello` is `size` bytes to the byte (the
        attempt numbers used here have one digit)."""
        scanned = await self.scan()
        assert not scanned.too_large
        found = codec.decode(scanned.hello)
        entry = {"id": len(found["evidence"]) + 1, "kind": kind, "body": ""}
        comma = 1 if found["evidence"] else 0
        filler = size - len(scanned.hello.encode()) - len(codec.canonical_dumps(entry)) - comma
        self.attempts -= 1
        await self.records.log_evidence(kind, "x" * filler)


def rows(world, tables=RUN_TABLES) -> dict:
    return {table: world.rows(f"SELECT * FROM {table}") for table in tables}


def shown(world, name: str = "node-a") -> dict:
    """What `nodes` says of a node's manifest."""
    found = world.ledger.read(lambda view: reads.nodes(view, world.controller.links))
    [item] = [one for one in found["items"] if one["node"] == name]
    return {key: item[key] for key in ("manifest_bytes", "manifest_limit", "manifest_warning", "refused")}


def warned(capsys) -> list[str]:
    return [line for line in capsys.readouterr().err.splitlines() if line.startswith("worker: warning:")]


NOTICE_FIELDS = {
    "type", "version", "attempt", "name", "identity", "catalogue", "generation", "scan", "size", "limit", "missing",
}


def notice(*, attempt: int = 1, size: int = LIMIT + 1, **header) -> str:
    fields = {
        "version": frames.PROTOCOL_VERSION, "attempt": attempt, "name": "node-a", "identity": "inst-a",
        "catalogue": manifests.CATALOGUE, "generation": 5, "scan": "manifest_too_large", "size": size,
        "limit": LIMIT, "missing": ["watermarks", "evidence", "entries"], **header,
    }
    return codec.canonical_dumps({"type": "hello", **fields}).decode()


# --- the size, and the warning from half of the limit ---------------------------------------------------


@pytest.mark.parametrize("under", [1, 0], ids=["below-half", "at-half"])
async def test_both_sides_warn_from_half_of_the_limit(world, tmp_path, capsys, under: int) -> None:
    installed = Installed(tmp_path / "worker")
    await installed.take_assignments()
    await installed.pad_to(LIMIT // 2 - under)
    capsys.readouterr()

    scanned = await installed.scan()
    size = len(scanned.hello.encode())
    assert size == LIMIT // 2 - under
    line = f"worker: warning: the manifest is {size} bytes of at most {LIMIT}"
    assert warned(capsys) == ([] if under else [line])
    assert world.send(scanned.hello).outcome == "admitted"
    assert shown(world) == {
        "manifest_bytes": size, "manifest_limit": LIMIT, "manifest_warning": not under, "refused": None,
    }


def test_nodes_says_the_limit_of_a_node_that_never_sent_a_manifest(world) -> None:
    empty = {"manifest_bytes": None, "manifest_limit": LIMIT, "manifest_warning": False, "refused": None}
    assert shown(world) == empty
    assert shown(world, "node-b") == empty


def test_a_hello_that_is_not_admitted_leaves_the_last_manifest_s_size(world) -> None:
    first = hello(attempt=1)
    assert world.send(first).outcome == "admitted"
    assert world.send(hello(attempt=2, scan="failed")).outcome == "withdrawn"
    assert world.send(hello(attempt=2)).outcome == "dropped"
    assert shown(world)["manifest_bytes"] == len(first.encode())


# --- just under and just over the limit, over the real listener ------------------------------------------


@contextlib.asynccontextmanager
async def listening(world):
    handler = functools.partial(links.serve_link, world.controller, world.ledger, wait_bound())
    async with transport.listen(handler, "127.0.0.1", 0) as server:
        yield f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"


async def over_the_listener(world, message: str):
    """What the controller answers a `hello` of node-a with: a frame, or the reason it closed with."""
    async with listening(world) as url, transport.dial(url) as worker:
        await opening.say_hello(worker, message)
        try:
            return frames.decode_frame(await asyncio.wait_for(worker.recv(), wait_bound()), sender=frames.CONTROLLER)
        except Exception as closed:  # noqa: BLE001 - the close is the answer
            return transport.refusal_reason(closed)


@pytest.mark.parametrize("past", [0, 1], ids=["just-fitting", "just-over"])
async def test_the_manifest_at_the_limit_is_admitted_and_one_byte_more_is_a_notice(
    world, tmp_path, past: int
) -> None:
    installed = Installed(tmp_path / "worker")
    await installed.take_assignments()
    before = await installed.scan()  # settled, live and held
    assert world.send(before.hello).outcome == "admitted"
    world.write(
        "INSERT INTO holds (run_id, cause, installation, evidence, generation)"
        " VALUES ('run-3', 'execution_mismatch', 'inst-a', '{}', 6)"
    )
    assert [row[0] for row in world.rows("SELECT run_id FROM verdicts")] == ["run-1"]
    await installed.pad_to(LIMIT + past)
    kept, logged = rows(world), installed.records.evidence()

    scanned = await installed.scan()
    assert scanned.too_large is bool(past)
    answer = await over_the_listener(world, scanned.hello)

    if not past:
        assert len(scanned.hello.encode()) == LIMIT
        assert answer.type == "welcome" and [one["run"] for one in answer["positions"]] == ["run-1", "run-2", "run-3"]
        assert shown(world) == {
            "manifest_bytes": LIMIT, "manifest_limit": LIMIT, "manifest_warning": True, "refused": None,
        }
        return
    assert answer == "manifest_too_large"
    assert rows(world) == kept
    assert installed.records.evidence() == logged  # nothing of it was acknowledged
    assert shown(world) == {
        "manifest_bytes": LIMIT + 1, "manifest_limit": LIMIT, "manifest_warning": True,
        "refused": "manifest_too_large",
    }
    assert world.rows("SELECT action, target, reason FROM audit_log WHERE interface = 'worker'") == [
        ("connect", "node-a", "manifest_too_large")
    ]


# --- the notice itself ------------------------------------------------------------------------------------


@pytest.mark.parametrize("case", ["assignments", "header-alone", "header-alone-of-a-failed-scan"])
async def test_the_notice_has_only_the_fixed_fields(world, tmp_path, case: str) -> None:
    installed = Installed(tmp_path / "worker")
    if case == "assignments":
        await installed.take_assignments()
    else:
        await installed.records.bind(manifests.CATALOGUE, 5)
    await installed.records.log_evidence("padding", "x" * LIMIT)
    installed.unreachable = case == "header-alone-of-a-failed-scan"

    scanned = await installed.scan()

    assert scanned.too_large and (scanned.failed is not None) == installed.unreachable
    found = codec.decode(scanned.hello)
    assert set(found) == NOTICE_FIELDS
    assert (found["scan"], found["missing"]) == ("manifest_too_large", ["watermarks", "evidence", "entries"])
    assert found["size"] > found["limit"] == LIMIT > len(scanned.hello.encode())
    decoded = manifest.decode_manifest(frames.decode_frame(scanned.hello, sender=frames.WORKER).fields)
    assert not {"watermarks", "evidence", "entries"} & set(decoded)  # not to be taken for an empty manifest
    admission = world.send(scanned.hello)
    assert (admission.outcome, admission.reason) == ("withdrawn", "manifest_too_large")


async def test_a_failed_scan_s_notice_still_waits_for_the_controller_s_answer(tmp_path) -> None:
    installed = Installed(tmp_path / "worker")
    await installed.records.bind(manifests.CATALOGUE, 5)
    await installed.records.log_evidence("padding", "x" * LIMIT)
    installed.unreachable = True

    class Link:
        async def send(self, message: str) -> None:
            self.sent = message

        async def close(self) -> None:
            raise AssertionError("closed with its refusal unread")

    link = Link()

    async def dial(attempt: int) -> Link:
        return link

    assert await greet(installed.scanner(), dial, delay=lambda failures: 0) is link
    assert codec.decode(link.sent)["scan"] == "manifest_too_large"


@pytest.mark.parametrize(
    "fields",
    [
        {"missing": ["watermarks", "evidence"]},
        {"missing": []},
        {"watermarks": []},
        {"evidence": []},
        {"entries": []},
        {"digest": "d" * 64},
        {"size": 0},
    ],
    ids=lambda fields: next(iter(fields)) + str(len(str(fields))),
)
def test_a_notice_of_other_fields_is_no_frame(world, fields: dict) -> None:
    kept = world.snapshot()
    assert world.send(notice(**fields)).outcome == "unreadable"
    assert world.snapshot() == kept


def test_a_notice_from_an_older_link_changes_nothing(world) -> None:
    live = Connection()
    assert world.send(hello(attempt=5), live).outcome == "admitted"
    kept, link = world.snapshot(), world.controller.links["node-a"]

    assert world.send(notice(attempt=4)).outcome == "dropped"

    assert world.snapshot() == kept
    assert world.controller.links["node-a"] is link and not live.aborted


def test_a_genuine_notice_supersedes_the_live_link_and_settles_nothing(world) -> None:
    live = Connection()
    assert world.send(hello(attempt=5), live).outcome == "admitted"
    kept = rows(world)

    admission = world.send(notice(attempt=6))

    assert (admission.outcome, admission.reason) == ("withdrawn", "manifest_too_large")
    assert live.aborted and "node-a" not in world.controller.links
    assert world.attempt == 6 and rows(world) == kept


@pytest.mark.parametrize(
    "header, cause", [({"catalogue": "f" * 32}, "catalogue_mismatch"), ({"generation": 99}, "gen_ahead")],
    ids=["another-catalogue", "a-generation-ahead"],
)
def test_a_notice_can_still_prove_the_stop(world, header: dict, cause: str) -> None:
    assert world.send(notice(**header)).outcome == "stopped"
    assert world.stop == {cause}
    assert world.send(notice(attempt=2)).reason == "stopped"


@pytest.mark.parametrize(
    "header, reason",
    [({"name": "node-z"}, "node_unknown"), ({"identity": "inst-z"}, "identity_mismatch")],
    ids=["unknown", "another-identity"],
)
def test_a_notice_passes_the_admission_steps(world, header: dict, reason: str) -> None:
    tables = (*RUN_TABLES, "nodes", "connection_attempts")  # an unknown name leaves its history row
    kept = rows(world, tables)
    assert world.send(notice(**header)).reason == reason
    assert rows(world, tables) == kept


async def test_the_first_hello_that_fits_carries_what_the_notices_left_out(world, tmp_path) -> None:
    installed = Installed(tmp_path / "worker")
    await installed.take_assignments()
    await installed.records.move_watermark("run-2", 1, 7, 5)  # past what the catalogue committed
    # an observation of a holder, and a report that is a stop cause
    body = {"run": "run-1", "epoch": 1, "position": 9, "case": "not_held"}
    await installed.records.log_evidence("ack_refusal", body)
    await installed.records.log_evidence(sorted(STOP_CAUSES)[0], {"seen": "by node-a"})
    held = installed.records.evidence()

    for limit in (256, 256):
        refused = await installed.scan(limit)
        assert world.send(refused.hello).reason == "manifest_too_large"
    assert world.stop == set() and world.holds == []
    assert installed.records.evidence() == held

    fitting = await installed.scan()
    found = codec.decode(fitting.hello)
    assert found["evidence"] == held
    assert found["watermarks"] == [{"run": "run-2", "epoch": 1, "position": 7}]
    assert world.send(fitting.hello).outcome == "stopped"
    assert world.stop == {"watermark_ahead", sorted(STOP_CAUSES)[0]}


# --- the refusal the catalogue keeps ----------------------------------------------------------------------


REFUSED = {
    "manifest_bytes": 2 * LIMIT, "manifest_limit": LIMIT, "manifest_warning": True, "refused": "manifest_too_large",
}


def admitted(message: str) -> dict:
    """What `nodes` shows once `message` is the node's last manifest."""
    return {
        "manifest_bytes": len(message.encode()), "manifest_limit": LIMIT, "manifest_warning": False, "refused": None,
    }


@contextlib.contextmanager
def restarted(path: Path):
    """Another controller on the catalogue of a `World` that is closed."""
    assert consistency.classify_with_consistency(path).ok  # a start accepts it
    one = World(path)
    try:
        yield one
    finally:
        one.conn.close()


class Sending(Connection):
    """A connection on which `during` happens while a frame is being sent."""

    def __init__(self, during=lambda: None) -> None:
        super().__init__()
        self.during = during

    async def send(self, message: str, text: bool | None = None) -> None:
        self.during()


async def welcomed(world, message: str, during=lambda: None) -> None:
    """`message` admitted and its welcome sent, `during` happening before the sending is over."""
    connection = Sending(during)
    admission, link = links.accept_hello(world.controller, world.ledger, message, connection)
    assert admission.outcome == "admitted"
    await links.admit(world.controller, world.ledger, admission, link, connection)


async def test_the_refusal_stays_until_the_node_is_welcomed_after_a_restart_too(tmp_path) -> None:
    with a_world(tmp_path) as world:
        assert world.send(notice(size=2 * LIMIT)).reason == "manifest_too_large"
        assert shown(world) == REFUSED
    with restarted(world.path) as world:
        assert shown(world) == REFUSED
        world.send(hello(attempt=2, scan="failed"))  # withdrawn: not welcomed
        assert shown(world) == REFUSED
        assert world.send(hello(attempt=3)).outcome == "admitted"  # and its controller ends here
        assert shown(world) == REFUSED
    with restarted(world.path) as world:
        assert shown(world) == REFUSED
        fitting = hello(attempt=4)
        await welcomed(world, fitting, lambda: shown(world) == REFUSED or pytest.fail("ended before it was sent"))
        assert shown(world) == admitted(fitting)
    with restarted(world.path) as world:
        assert shown(world) == admitted(fitting)


async def test_a_link_lost_before_its_welcome_leaves_the_refusal(tmp_path, monkeypatch) -> None:
    send_text = transport.send_text
    lost: list[str] = []

    async def losing(connection, message: str) -> None:
        if codec.decode(message)["type"] == "welcome" and not lost:
            lost.append(message)
            transport.abort(connection)
            await connection.wait_closed()
        await send_text(connection, message)

    monkeypatch.setattr(transport, "send_text", losing)
    with a_world(tmp_path) as world:
        assert await over_the_listener(world, notice(size=2 * LIMIT)) == "manifest_too_large"
        answer = await over_the_listener(world, hello(attempt=2))
        assert lost and not isinstance(answer, frames.Frame)
        assert world.controller.links == {}
        assert shown(world) == REFUSED
    with restarted(world.path) as world:
        assert shown(world) == REFUSED
        fitting = hello(attempt=3)
        answer = await over_the_listener(world, fitting)
        assert isinstance(answer, frames.Frame) and answer.type == "welcome"
        assert shown(world) == admitted(fitting)


async def test_a_notice_that_comes_while_an_older_hello_is_welcomed_stands(world) -> None:
    world.send(notice(attempt=1))

    await welcomed(world, hello(attempt=2), lambda: world.send(notice(attempt=3, size=2 * LIMIT)))

    assert shown(world) == REFUSED


@pytest.mark.parametrize("newer_first", [False, True], ids=["in-order", "the-newer-first"])
async def test_two_welcomes_leave_the_size_of_the_newer_hello(world, newer_first: bool) -> None:
    older, newer = hello(attempt=2), hello(attempt=10)
    assert len(older) != len(newer)
    world.send(notice(attempt=1))
    connection = Sending()
    found = [links.accept_hello(world.controller, world.ledger, one, connection) for one in (older, newer)]
    assert shown(world)["refused"] == "manifest_too_large"

    for admission, link in reversed(found) if newer_first else found:
        await links.admit(world.controller, world.ledger, admission, link, connection)

    assert shown(world) == admitted(newer)


def test_a_refusal_above_the_catalogue_s_generation_is_no_catalogue_of_ours(tmp_path) -> None:
    with a_world(tmp_path) as world:
        world.send(notice())
        world.write("UPDATE nodes SET manifest_refused = 1000 WHERE name = 'node-a'")
    found = consistency.classify_with_consistency(world.path)
    assert not found.ok and "manifest_refused 1000 is above" in str(found)


async def test_a_run_that_waits_for_a_refused_node_says_so(world) -> None:
    world.write("INSERT INTO jobs VALUES ('job-q', x'7b7d', ?, 'node-a', 'run-q', 6)", (manifests.SHA,))
    world.write("INSERT INTO queue (job_id, node) VALUES ('job-q', 'node-a')")
    assert world.send(hello(attempt=1)).outcome == "admitted"

    def waiting(kind: str, key: str) -> dict:
        found = world.ledger.read(lambda view: reads.page(view, kind, controller=world.controller))
        return {item[key]: item["waiting_on"] for item in found["items"] if "waiting_on" in item}

    assert waiting("runs", "run_id") == waiting("jobs", "job_id") == {}
    world.send(notice(attempt=2))

    said = {"node": "node-a", "refused": "manifest_too_large"}
    assert waiting("runs", "run_id") == dict.fromkeys(["run-1", "run-2", "run-3"], said)
    assert waiting("jobs", "job_id") == dict.fromkeys(["job-1", "job-2", "job-3", "job-q"], said)
    assert world.ledger.read(lambda view: reads.run(view, "run-q", world.controller))["waiting_on"] == said

    await welcomed(world, hello(attempt=3))
    assert waiting("runs", "run_id") == waiting("jobs", "job_id") == {}


# --- the worker that received the refusal ----------------------------------------------------------------


class Dialled:
    """The worker listener over `world`, keeping each `hello` that arrived."""

    def __init__(self, world, monkeypatch) -> None:
        self.world = world
        self.scans: list[str] = []
        real = links.accept_hello

        def accept(controller, ledger, message, connection):
            self.scans.append(codec.decode(message)["scan"])
            return real(controller, ledger, message, connection)

        monkeypatch.setattr(links, "accept_hello", accept)


@pytest.fixture
def stopped_dialling(monkeypatch):
    """Set each time the worker's link is left undialled."""
    done = asyncio.Event()
    real = worker_start.stay_linked

    async def stay_linked(*args, **kwargs):
        await real(*args, **kwargs)
        done.set()

    monkeypatch.setattr(worker_start, "stay_linked", stay_linked)
    return done


@pytest.mark.parametrize("lost", [False, True], ids=["answered", "the-answer-lost-once"])
async def test_a_received_refusal_ends_the_dialling_until_a_restart(
    node, tmp_path, monkeypatch, capsys, stopped_dialling, lost: bool
) -> None:
    refuse = transport.refuse
    dropped: list[str] = []

    async def losing(connection, reason: str, **kwargs) -> None:
        if lost and not dropped:
            dropped.append(reason)
            transport.abort(connection)
            return
        await refuse(connection, reason, **kwargs)

    monkeypatch.setattr(transport, "refuse", losing)
    await node.take_assignments()
    await node.records.log_evidence("padding", "x" * LIMIT)
    once = 2 if lost else 1
    path = tmp_path / "controller"
    path.mkdir()
    with a_world(path) as world:
        controller = Dialled(world, monkeypatch)
        async with node.launching(), listening(world) as url:
            async with node.running(url) as worker:
                if lost:
                    node.clock.advance(await node.backoff())
                await asyncio.wait_for(stopped_dialling.wait(), wait_bound())
                node.clock.advance(1000)  # past every backoff: nothing is left to dial with
                assert controller.scans == ["manifest_too_large"] * once
                assert not worker.done()  # the worker runs on, and so do its engines
                assert not node.verbs() & {"cancel", "stop"}
                said = capsys.readouterr().err
                assert "worker: error: link refused: manifest_too_large" in said
                assert f"over the limit of {LIMIT}" in said
            assert dropped == (["manifest_too_large"] if lost else [])
            stopped_dialling.clear()
            async with node.running(url):  # a restart dials again
                await asyncio.wait_for(stopped_dialling.wait(), wait_bound())
            assert controller.scans == ["manifest_too_large"] * (once + 1)
        assert shown(world)["refused"] == "manifest_too_large"


async def test_any_other_refusal_is_dialled_again(node, tmp_path, monkeypatch) -> None:
    await node.take_assignments()
    path = tmp_path / "controller"
    path.mkdir()
    with a_world(path) as world:
        # the name's registration is another installation's now: what refers to the first one stays
        world.write("UPDATE nodes SET removed_generation = 1 WHERE name = 'node-a'")
        world.write("INSERT INTO nodes (name, installation, registered_generation) VALUES ('node-a', 'inst-z', 1)")
        dials: list[str] = []
        refuse = transport.refuse

        async def counting(connection, reason: str, **kwargs) -> None:
            dials.append(reason)
            await refuse(connection, reason, **kwargs)

        monkeypatch.setattr(transport, "refuse", counting)
        async with node.launching(), listening(world) as url, node.running(url):
            node.clock.advance(await node.backoff())
            await wait_for_event_async(lambda: len(dials) == 2 or None, what="the second dial")
        assert dials == ["identity_mismatch"] * 2


# --- every admissible hello has a welcome within the frame limit ------------------------------------------

SEED = int(os.environ.get("RALPHD_DIST_MANIFEST_SEED", "20261227"))
LAST_POSITION = codec.INT_LIMIT - 1
# the resumes of the one run of each case: none, a few, and as many as a `hello` under the limit holds
RESUMES = {"empty": 0, "a-few": 7, "many": 300, "as-many-as-fit": None}


def _entry(run: str, assignment: str, job: str, epoch: int) -> dict:
    done = {"assignment": assignment, "epoch": epoch, "outcome": "failed", "evidence": "child", "final": 0}
    return assignment_entry(
        1, run=run, assignment=assignment, job=job, epoch=epoch, state="finished", completion=done,
        launcher=manifests.launcher("exited", outcome="failed", evidence="child"),
        lock={"reading": "free", "holder": None},
    )


@pytest.mark.parametrize("case", RESUMES)
def test_the_welcome_of_an_admitted_hello_is_within_the_frame_limit(tmp_path, case: str) -> None:
    print(f"manifest seed {SEED} (replay with RALPHD_DIST_MANIFEST_SEED={SEED})")
    rng = random.Random(f"{SEED}:{case}")
    run = "run-" + "r" * rng.randint(1, 120)
    epochs = RESUMES[case]
    if epochs is None:
        room = LIMIT - len(hello([], attempt=1).encode())
        epochs = room // (len(codec.canonical_dumps(_entry(run, "a" * 32, "job-many", 9999))) + 1)
    assignments = [(f"{rng.getrandbits(128):032x}", epoch) for epoch in range(1, epochs + 1)]
    with a_world(tmp_path) as world:
        def seed(view):
            writes = [
                Write("INSERT INTO jobs VALUES ('job-many', x'7b7d', ?, 'node-a', ?, 1)", (manifests.SHA, run)),
                Write("INSERT INTO runs (run_id, owner_job, node, installation, created_generation) VALUES (?, 'job-many', 'node-a', 'inst-a', 1)", (run,)),
            ]
            for assignment, epoch in assignments:
                writes.append(Write(
                    "INSERT INTO assignments VALUES (?, ?, 'job-many', ?, 'node-a', 'inst-a', ?, 2, x'7b7d', ?,"
                    " 'sent')",
                    (assignment, run, epoch, manifests.CATALOGUE, manifests.SHA),
                ))
                writes.append(Write(
                    "INSERT INTO event_cursors (run_id, epoch, cursor) VALUES (?, ?, ?)",
                    (run, epoch, LAST_POSITION - rng.randrange(3)),
                ))
            return Decision(writes)

        world.ledger.transition(seed)
        # the worker's records may be any of them, in any order
        kept = assignments if case == "as-many-as-fit" else rng.sample(assignments, rng.randint(0, len(assignments)))
        entries = [_entry(run, assignment, "job-many", epoch) for assignment, epoch in kept]
        message = hello(rng.sample(entries, len(entries)), attempt=1)
        assert len(message.encode()) <= LIMIT, "not a hello that can be admitted"

        admission = world.send(message)

        assert admission.outcome == "admitted"
        welcome = frames.encode_frame(
            "welcome", link=codec.INT_LIMIT - 1, attempt=1, version=frames.PROTOCOL_VERSION,
            **admission.welcome,
        )
        assert sorted(one["epoch"] for one in admission.welcome["positions"]) == sorted(epoch for _, epoch in kept)
        assert len(welcome) <= LIMIT
        assert len(welcome) < len(message.encode()) or not entries
    if case == "as-many-as-fit":
        assert len(message.encode()) > LIMIT - 4096
