"""A long backlog delays no other run (PRD A.2, C.1, C.3), over the whole worker: a run of 1000 events
that are not buffered yet, at each place of a list with five finished runs of 5 events. From the
moment a short run has something to send, its events are committed and it has its verdict before the
long run has sent 64 more.

`Backed` is the worker `serve_forever` wires, from the engines' sources on, linked to a real controller
in this process. Only the launcher stands in, and the engines are `FakeEngine`s.
``test_dist_worker_backlog_reconnect`` takes it over a reconnect.
"""

from __future__ import annotations

import asyncio
import sqlite3
import contextlib
import hashlib
import json
import os
from collections.abc import Callable
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import assignments, links
from ralphd.dist.controller.ledger import Decision, Write
from ralphd.dist.protocol import codec, engine_records
from ralphd.dist.worker.scan import Scanner
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.counting import passes
from tests.component.distributed.test_dist_controller_queries import Plane
from tests.component.distributed.test_dist_worker_looks import Wired
from tests.component.distributed.test_dist_worker_trim_crashes import Held

pytestmark = pytest.mark.component

LONG = 1000
SHORT = 5
SHORTS = 5
MOST = 64  # events the long run may send while a short one waits for its verdict
APPEARS_AT = 300  # the long run's buffered events when the short runs appear in the middle of a look
RUNS = range(1, SHORTS + 2)
STILL = 50  # passes without any work after which the worker is idle


def _no_runs(conn: sqlite3.Connection) -> None:
    """The seeded catalogue without its jobs, runs and assignments."""
    for name, identity in manifests.NODES.items():
        conn.execute("INSERT INTO nodes (name, installation, registered_generation) VALUES (?, ?, 1)", (name, identity))
    conn.execute("UPDATE catalogue_meta SET generation = 5")


class Backed(Wired):
    """The wired worker and a controller whose catalogue holds what `assigned` gave it. Frames go both
    ways in order, one at a time; `lost` drops some of the controller's, and once `severed` nothing more
    arrives at either end."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(root, monkeypatch)
        (root / "controller").mkdir()
        self.plane = Plane(root / "controller", seed=_no_runs)  # a seeded run would be held: this worker has none
        self.up: asyncio.Queue[str | None] = asyncio.Queue()
        self.pumping: asyncio.Task[None] | None = None
        self.busy = False
        self.lost: Callable[[dict], bool] = lambda frame: False
        self.observe: Callable[[], None] = lambda: None  # after each frame the controller applied
        self.severed: Callable[[], bool] = lambda: False  # asked once the answers to a frame are in
        self.events_sent: dict[str, int] = {}

    def assigned(self, n: int, delivery: str = "accepted") -> None:
        """Run `n`, assigned to the node by the controller."""
        sha, payload = manifests.SHA, manifests.PAYLOAD
        rows = [
            Write("INSERT INTO jobs VALUES (?, ?, ?, 'node-a', ?, 1)", (f"job-{n}", payload, sha, f"run-{n}")),
            Write("INSERT INTO runs (run_id, owner_job, node, installation, created_generation) VALUES (?, ?, 'node-a', 'inst-a', 1)", (f"run-{n}", f"job-{n}")),
            Write(
                "INSERT INTO assignments VALUES (?, ?, ?, 1, 'node-a', 'inst-a', ?, 2, ?, ?, ?)",
                (f"a-{n}", f"run-{n}", f"job-{n}", manifests.CATALOGUE, payload, sha, delivery),
            ),
        ]
        self.plane.ledger.transition(lambda view: Decision(rows))

    async def link(self) -> None:
        """A new welcomed link of the next dial, its `hello` that of a real scan."""
        scanner = Scanner(
            store=self.records, bind=self.launcher.bind, query=self.launcher.query, run_root=self.runs,
            node="node-a", identity="inst-a", clock=self.clock,
        )
        said: list[str] = []

        async def dialled(attempt: int) -> int:
            return attempt

        async def say(message: str) -> None:
            said.append(message)

        scanned = await scanner.hello(await self.records.dial(dialled), say)
        assert scanned.failed is None, scanned.failed
        connection = Held()
        admission, link = links.accept_hello(self.plane.controller, self.plane.ledger, said[0], connection)
        assert admission.outcome == "admitted", admission
        await links.admit(self.plane.controller, self.plane.ledger, admission, link, connection)
        self.session = self.factory(self.send)  # as `stay_linked` does: once the `hello` is said
        self.up = asyncio.Queue()
        self.busy = True
        self.pumping = asyncio.ensure_future(self._pump(connection.messages))

    async def send(self, message: str) -> None:
        await super().send(message)
        frame = self.sent[-1]
        if frame["type"] == "events":
            self.events_sent[frame["run"]] = self.events_sent.get(frame["run"], 0) + len(frame["events"])
        self.up.put_nowait(message)

    async def _pump(self, welcome: list[str]) -> None:
        for message in welcome:
            await self.session.handle(message)
        while True:
            self.busy = False
            message = await self.up.get()
            self.busy = True
            if message is not None:  # None: the controller queued a frame of its own
                assert links.receive(self.plane.controller, self.plane.ledger, "node-a", "inst-a", message), message
                self.observe()
            outbox = self.plane.controller.links["inst-a"].outbox
            while not outbox.empty():
                answer = outbox.get_nowait()
                frame = codec.decode(answer)
                for one in frame.get("dispositions", ()):
                    assert one["disposition"] == "applied", (answer, message)
                if not self.lost(frame):
                    await self.session.handle(answer)
            if self.severed():
                self.busy = False
                return

    async def cut(self) -> None:
        """The link ends, and what is on its way is gone."""
        self.pumping.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self.pumping
        self.pumping = None
        self.session.let_go()
        self.session.close()
        self.session = None
        self.up, self.busy = asyncio.Queue(), False
        self.plane.disconnect()

    async def stop(self) -> None:
        if self.pumping is not None:
            self.pumping.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.pumping
        await super().stop()
        self.plane.close()

    async def until(self, reached: Callable[[], bool], what: str) -> None:
        for _ in passes(1_000_000, what):
            await asyncio.sleep(0)
            if self.pumping is not None and self.pumping.done():
                self.pumping.result()
            if reached():
                return

    async def settled(self) -> None:
        """Until neither end has anything left to say and no work of the worker's runs."""
        still, before = 0, None

        def idle() -> bool:
            nonlocal still, before
            running = (
                self.busy or not self.up.empty() or self.ingestor.looking or self.ingestor._wake.is_set()
                or getattr(self.records, "_trimming", None)
                or (self.session is not None and (getattr(self.session, "_again", None) or getattr(self.session, "_asking", None)))
            )
            done = len(self.sent)
            still = 0 if running or done != before else still + 1
            before = done
            return still == STILL

        await self.until(idle, "the worker and the controller are idle")

    # ---- the engines and the catalogue ----------------------------------------------------------------

    def ran(self, n: int, events: int) -> None:
        """The engine of run `n` runs its `events` to the end."""
        engine = self.engine(n, events)
        for _ in passes(events + 100, f"the engine of run-{n} is done"):
            if not engine.step():
                break
        self.exits(n)

    def emitted(self, n: int) -> list[object]:
        """The events in the source of run `n`."""
        source = Path(engine_records.source_path(self.runs / f"run-{n}", 1))
        return [json.loads(line) for line in source.read_bytes().splitlines()]

    def committed(self, n: int) -> list[tuple[int, object]]:
        rows = self.plane.rows("SELECT seq, content FROM events WHERE run_id = ? ORDER BY seq", (f"run-{n}",))
        return [(seq, json.loads(content)) for seq, content in rows]

    def cursor(self, n: int) -> int:
        rows = self.plane.rows("SELECT cursor FROM event_cursors WHERE run_id = ?", (f"run-{n}",))
        return rows[0][0] if rows else 0

    def verdicts(self) -> dict[str, int]:
        return dict(self.plane.rows("SELECT run_id, final_position FROM verdicts"))


def listed() -> list[int]:
    """The assignments a-1 to a-6 in the order of the worker's list of them, that of their files."""
    return sorted(RUNS, key=lambda n: hashlib.sha256(f"a-{n}".encode()).hexdigest())


@pytest.fixture
async def backed(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "fsync", lambda fd: None)  # thousands of appends: durability is not asked
    found = Backed(tmp_path, monkeypatch)
    yield found
    await found.stop()


@pytest.mark.parametrize("appear", ["before_the_look", "in_the_middle_of_it"])
@pytest.mark.parametrize("position", RUNS, ids=[f"long_at_{n}" for n in RUNS])
async def test_five_short_runs_have_their_verdicts_beside_a_backlog(
    backed: Backed, position: int, appear: str, monkeypatch
) -> None:
    long = listed()[position - 1]
    shorts = [n for n in listed() if n != long]
    before = shorts if appear == "before_the_look" else []
    records = await backed.open()
    await records.bind(manifests.CATALOGUE, 5)  # as a welcome before this process did
    for n in (long, *before):
        backed.assigned(n)
        await backed.records.accept(manifests.assignment_frame(n))
    await backed.serve()
    await backed.link()
    await backed.settled()

    # run -> the long run's events sent when the short one first had something to send
    since: dict[str, int] = {}
    # run -> what the controller held of it, and the long run's events sent, once it had its verdict
    ruled: dict[str, tuple[int, list, int]] = {}

    def observe() -> None:
        for run, final in backed.verdicts().items():
            if run != f"run-{long}" and run not in ruled:
                ruled[run] = (final, backed.committed(int(run[4:])), backed.events_sent.get(f"run-{long}", 0))

    backed.observe = observe
    backed.ran(long, LONG)
    for n in before:
        backed.ran(n, SHORT)
        since[f"run-{n}"] = 0
    if not before:
        append, appeared = backed.records.buffer_event, []

        async def buffer_event(event, **asked) -> bool:
            found = await append(event, **asked)
            if not appeared and event["run"] == f"run-{long}" and event["seq"] == APPEARS_AT:
                appeared.append(True)
                for n in shorts:  # submitted, run and ended while the look is in the long run
                    backed.assigned(n, "sent")
                    backed.ran(n, SHORT)
                    since[f"run-{n}"] = backed.events_sent.get(f"run-{long}", 0)
                    assignments.hand_out(
                        backed.plane.controller, backed.plane.ledger, "inst-a", f"a-{n}", assignments.ASSIGNMENT
                    )
                backed.up.put_nowait(None)
            return found

        monkeypatch.setattr(backed.records, "buffer_event", buffer_event)
    backed.ingestor.wake()

    await backed.until(lambda: len(ruled) == SHORTS, "the five short runs have their verdicts")

    for n in shorts:
        final, committed, sent = ruled[f"run-{n}"]
        assert final == SHORT and committed == list(enumerate(backed.emitted(n), 1)), n
        assert len(committed) == SHORT
        assert sent - since[f"run-{n}"] <= MOST, f"run-{n} waited for {sent - since[f'run-{n}']} events"
    assert backed.events_sent[f"run-{long}"] < LONG, "the backlog was still there"
