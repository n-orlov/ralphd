"""F.2's guards outside the table for J5, exact causes: each scenario passes on the real code and
reaches its guard at its nominated transition (``ralphd.testing.distfake.nominated``).
[``record_equality``] has one scenario for each record kind its equality functions compare.
"""

from __future__ import annotations

import contextlib
import sqlite3

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.lock import RunLock, try_lock
from ralphd.dist.protocol import seam
from ralphd.dist.store import catalogue as store
from ralphd.testing.distfake import manifests, nominated
from ralphd.testing.distfake.manifests import assignment_entry, hello
from tests.component.distributed.test_dist_completion import (
    EVENTS,
    RUN,
    admit,
    buffered_past_the_committed,
    redigested,
    standing,
    while_dead_or_cut,
)
from tests.component.distributed.test_dist_guards_completion import settled
from tests.component.distributed.test_dist_launcher import (
    Disk,
    end,
    open_launcher,
    provision,
)
from tests.component.distributed.test_dist_launcher import start as start_request
from tests.component.distributed.test_dist_launcher_evidence import AsksDuringTheDecision, Watched
from tests.component.distributed.test_dist_launcher_evidence import Node as LauncherNode
from tests.component.distributed.test_dist_links import Wire, changed, decoded, emitted
from tests.component.distributed.test_dist_manifest_admission import BINDINGS, World
from tests.component.distributed.test_dist_refusal_matrix_holds import HOLDS, VERDICTS, other_tuple
from tests.component.distributed.test_dist_refusal_matrix_stop import Answering
from tests.component.distributed.test_dist_worker_scan import (
    EXITED,
    SCAN_READS,
    drive,
    greet,
    read,
    reply,
)
from tests.component.distributed.test_dist_worker_scan import Node as ScanningNode
from tests.event_wait import wait_bound

pytestmark = pytest.mark.component


@contextlib.contextmanager
def admitting(path):
    """The controller of `test_dist_manifest_admission`, its assignments sent and not accepted."""
    database = path / "catalogue.db"
    database.touch()
    store.create_catalogue(database, manifests.CATALOGUE).close()
    conn = sqlite3.connect(database, isolation_level=None)
    manifests.seed_catalogue(conn, bindings=("c-1",), delivery="sent")
    conn.close()
    world = World(database)
    try:
        yield world
    finally:
        world.conn.close()


@contextlib.contextmanager
def linked(path):
    seam.reset_hits()
    wire = Wire(path)
    try:
        yield wire
    finally:
        wire.close()


# ---- lock_held_across_decision ---------------------------------------------------------------------


class Intruder(Disk):
    """Another process that takes the run's lock at the first step of the decision at which it can."""

    def __init__(self, root, monkeypatch) -> None:
        self.lock: RunLock | None = None
        self.beside: list[tuple[str, str | None]] = []  # the decision's steps made while it held the lock
        super().__init__(root, monkeypatch)

    def note(self, step: str, state: str | None = None) -> None:
        super().note(step, state)
        if self.lock is not None:
            self.beside.append((step, state))
        else:
            self.lock = try_lock(self.run_dir)

    def leave(self) -> None:
        if self.lock is not None:
            self.lock.release()


@pytest.mark.parametrize("variant", ["holder_during_the_decision"])
def test_guard_lock_held_across_decision(tmp_path, monkeypatch, variant: str) -> None:
    """J5: another process tries to take the run's lock at each step of a never-started decision."""
    root = tmp_path / "runs"
    provision(root)
    launcher = open_launcher(root)
    intruder = Intruder(root, monkeypatch)
    try:
        with nominated.transition():
            assert launcher.handle(end("cancel"))["state"] == "cancelled"

        assert ("rename", "cancelled") not in intruder.beside, (
            "J5: `cancelled` was written while another process held the run's lock"
        )
        assert ("rename", "cancelled") in [step[:2] for step in intruder.steps] and intruder.lock is None
    finally:
        intruder.leave()
        launcher.close()


# ---- record_equality, one scenario a record kind ---------------------------------------------------


def a_binding(tmp_path) -> None:
    with admitting(tmp_path) as world:
        with nominated.transition():
            world.send(hello(BINDINGS["other_arguments"]))

        assert world.stop == {"unknown_binding"}, "J5: a binding with other arguments passed for the committed one"


def an_assignment(tmp_path) -> None:
    with admitting(tmp_path) as world:
        with nominated.transition():
            world.send(hello([assignment_entry(1, job="job-9")]))

        assert world.stop == {"unknown_assignment"}, "J5: an assignment of another job passed for the committed one"


async def a_target(tmp_path) -> None:
    answering = Answering(tmp_path)
    try:
        [frame] = await answering.told(("c-1", "run-1"))
        await answering.give_down(frame)
        [result] = [message for message in answering.take_up() if decoded(message)["type"] == "result"]

        with nominated.transition():
            answering.give_up(changed(result, run="run-2"))

        assert answering.rows("SELECT cause FROM stop") == [("unknown_binding",)], (
            "J5: a result naming another run than its binding was taken for the binding's"
        )
    finally:
        answering.close()


async def an_event(tmp_path) -> None:
    with linked(tmp_path) as wire:
        await emitted(wire)
        first, second, _ = wire.take_up()
        assert wire.give_up(first)
        [event] = decoded(first)["events"]

        with nominated.transition():
            wire.give_up(changed(second, events=[{**event, "content": {"never": "written"}}]))

        assert wire.rows(HOLDS) == [("run-1", "history_conflict")], (
            "J5: other content at a committed position passed for the committed event"
        )


async def a_tuple(tmp_path) -> None:
    with linked(tmp_path) as wire:
        _, finished = await settled(wire)
        standing_verdict = wire.rows(VERDICTS)
        second = other_tuple(finished, number=decoded(finished)["number"] + 1, outcome="failed")

        with nominated.transition():
            wire.give_up(second)

        assert wire.rows(HOLDS) == [("run-1", "completion_conflict")], (
            "J5: a tuple of another outcome passed for the committed one"
        )
        assert wire.rows(VERDICTS) == standing_verdict


RECORD_KINDS = {
    "assignment": an_assignment,
    "binding": a_binding,
    "target": a_target,
    "event": an_event,
    "tuple": a_tuple,
}


@pytest.mark.parametrize("variant", ["assignment", "binding", "target", "event", "tuple"])
async def test_guard_record_equality(tmp_path, variant: str) -> None:
    """J5: a record of one identity and other content is delivered."""
    made = RECORD_KINDS[variant](tmp_path)
    if made is not None:
        await made


# ---- the manifest ----------------------------------------------------------------------------------


@pytest.mark.parametrize("variant", ["wrong_digest"])
def test_guard_manifest_digest_check(tmp_path, variant: str) -> None:
    """J5: a manifest whose digest does not verify, its entry one that would stop the catalogue."""
    with admitting(tmp_path) as world:
        message = hello([assignment_entry(1, job="job-9")], digest="0" * 64)

        with nominated.transition():
            world.send(message)

        assert (world.stop, world.holds) == (set(), []), (
            "J5: a manifest whose digest does not verify raised what its delivery cannot prove"
        )


@pytest.mark.parametrize("variant", ["lock_under_another_root"])
def test_guard_other_root_is_copy(tmp_path, variant: str) -> None:
    """J5: a run's lock held by an engine of the assignment that runs under another run root."""
    lock = {"reading": "other_root", "holder": {"assignment": "a-1", "epoch": 1}}
    with admitting(tmp_path) as world:
        message = hello([{"entry": "lock", "run": "run-1", "lock": lock}])

        with nominated.transition():
            world.send(message)

        assert world.holds == [("run-1", "conflicting_copy")], (
            "J5: a lock held under another run root was delivered and its run is not held conflicting_copy"
        )


@pytest.mark.parametrize("variant", ["tuple_below_the_buffer"])
async def test_guard_final_not_below_buffered(tmp_path, variant: str) -> None:
    """J5: a manifest lists events 1 to 3 as buffered beside a tuple whose history ends at 2."""
    with linked(tmp_path) as wire:
        await buffered_past_the_committed(wire)
        wire.end()
        await while_dead_or_cut(wire)

        def shorten(entry: dict) -> None:
            entry["completion"]["final"] = EVENTS - 1
            entry["launcher"]["mark"]["count"] = EVENTS - 1

        message = redigested(await wire.hello(), shorten)

        with nominated.transition():
            admit(wire, message)

        assert wire.rows(HOLDS) == [(RUN, "completion_conflict")], (
            "J5: a final below the buffered events was delivered and its run is not held"
        )
        assert standing(wire) == ([], [], [1])


# ---- the launcher ----------------------------------------------------------------------------------


async def holds_of_a_scan(tmp_path, launcher) -> list[tuple[str, str]]:
    """What the controller holds once the worker of assignment 1, `pending`, has scanned `launcher`
    (its reply to a request) and its hello was delivered."""
    node = ScanningNode(tmp_path / "node-a")
    await node.records.bind(manifests.CATALOGUE, 5)
    await node.accept(1)

    async def query(run: str, assignment: str) -> dict:
        return launcher({"verb": "query", "run": run, "assignment": assignment})

    node.launcher.query = query
    assert (await node.scan())["scan"] == "ok"
    with admitting(tmp_path) as world:
        assert world.send(node.sent[-1]).outcome == "admitted"
        assert world.stop == set()
        return world.holds


@pytest.mark.parametrize("variant", ["another_launcher_beside_it"])
async def test_guard_launcher_scoped(tmp_path, variant: str) -> None:
    """J5: a launcher starts beside the run root of one whose engine it has spawned and not matched;
    the worker of that one scans it and reports."""
    for name in ("runs-a", "runs-b"):
        provision(tmp_path / name)
    other = open_launcher(tmp_path / "runs-b")
    try:
        assert other.handle(start_request())["state"] == "starting"

        with nominated.transition():
            mine = open_launcher(tmp_path / "runs-a")
        mine.close()

        assert await holds_of_a_scan(tmp_path, other.handle) == [], (
            "J5: a launcher's start raised a hold on the run of the launcher beside it"
        )
    finally:
        other.close()


@pytest.mark.parametrize("variant", ["query_during_a_decision"])
async def test_guard_launcher_probe_serialized(tmp_path, variant: str) -> None:
    """J5: the first query of a worker's scan arrives while the launcher holds the run's lock to decide
    a cancel; the scan's later ones are answered after it."""
    (tmp_path / "runs").mkdir()
    node = LauncherNode(tmp_path / "runs")
    try:
        fs = AsksDuringTheDecision()
        launcher = node.open(fs=fs)
        launcher.serial = Watched()
        fs.launcher = launcher

        request = {"verb": "cancel", "run": "run-1", "assignment": "a-1", "epoch": 1, "command": "c-1"}
        with nominated.transition():
            assert launcher.handle(request)["state"] == "cancelled"
            fs.thread.join(wait_bound())
        [first] = fs.answers

        def answers(request: dict) -> dict:
            return fs.answers.pop() if fs.answers else launcher.handle(request)

        assert await holds_of_a_scan(tmp_path, answers) == [], (
            "J5: the launcher's own decision lock was read as a holder and holds the run"
        )
        assert first["lock"] == "free" and fs.answers == []
    finally:
        node.close()


# ---- the worker's scan -----------------------------------------------------------------------------


@pytest.mark.parametrize("variant", ["unstable_reading"])
async def test_guard_failed_scan_header_only(tmp_path, variant: str) -> None:
    """J5: two scans whose launcher readings never stand still, then one that does."""
    node = ScanningNode(tmp_path / "node-a")
    await node.records.bind(manifests.CATALOGUE, 5)
    await node.accept(1, "live")
    node.launcher.answers("run-1", "a-1", *[reply("live")] * (2 * SCAN_READS), EXITED)

    class Link:
        async def send(self, message: str) -> None:
            node.sent.append(message)

        async def close(self) -> None:
            pass

    async def dial(attempt: int) -> Link:
        return Link()

    with nominated.transition():
        await drive(node.clock, greet(node.scanner(), dial, delay=lambda failures: 1.0))

    assert [read(message)["scan"] for message in node.sent] == ["failed", "failed", "ok"]
    assert [read(message)["entries"] for message in node.sent[:2]] == [[], []], (
        "J5: a failed scan's hello carries entries of what it could not read"
    )
