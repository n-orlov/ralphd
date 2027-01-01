"""The follower of a run's logs (PRD E.4, E.1): the records its data frames hold, its marks, and the epochs
it follows.

The controller, node-a's worker and its launcher are the real ones in this process, the link a loopback
websocket; the run directory holds what the fake engine writes. The follower is the controller's own, read
as a stream of the live view reads it.
"""

from __future__ import annotations

import asyncio
import json
import shutil

import pytest

from ralphd.dist.protocol import codec, cursors, frames
from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist import admin
from ralphd.dist.controller import assignments, audit, calling, credentials, following
from ralphd.dist.controller.ledger import Decision, Write
from ralphd.dist.protocol.durable import Filesystem
from ralphd.dist.worker import following as worker_following
from ralphd.dist.worker import serving
from ralphd.log_merge import ITERATIONS_DIR, OUTPUT_FILENAME
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.history import History, Shape
from ralphd.testing.distfake.proxy import of_type
from tests.component.distributed.test_dist_api_gate import revoke, token
from tests.component.distributed.test_dist_history_acceptance import around, resumed  # noqa: F401 - a fixture
from tests.component.distributed.test_dist_history_reads import Turns, reading, world  # noqa: F401
from tests.component.distributed.test_dist_worker_start import node  # noqa: F401 - a fixture
from tests.event_wait import wait_for_event_async

pytestmark = pytest.mark.component

FRAME = frames.MAX_DATA_BYTES


class Growth:
    """The worker's followers that wait for growth, so that a test moves the worker's clock only while one
    does, and how often one has begun to."""

    def __init__(self) -> None:
        self.waiting = 0
        self.begun = 0


@pytest.fixture
def growing(monkeypatch):
    growth = Growth()
    grown = worker_following.Following.grown

    async def counted(body):
        growth.waiting += 1
        growth.begun += 1
        try:
            await grown(body)
        finally:
            growth.waiting -= 1

    monkeypatch.setattr(worker_following.Following, "grown", counted)
    return growth


class Followed:
    """A follower of a run's logs, and what it gave."""

    def __init__(self, api_, growing: Growth, run: str = "run-1", **start) -> None:
        self.api = api_
        self.growing = growing
        asked = audit.Request(audit.LOCAL, "api", "run_read", run)
        self.follower = following.Follower(api_.world.controller, api_.world.ledger, asked, **start)
        self.records: list[frames.Record] = []
        self.pending: asyncio.Task | None = None

    def data(self, since: int = 0) -> bytes:
        return b"".join(record.data for record in self.records[since:])

    async def next(self) -> following.Item:
        """The next item, with the two clocks moved past a poll while a poll is all there is to wait for."""
        task, self.pending = self.pending or asyncio.ensure_future(self.follower.next()), None
        follower, controller, node = self.follower, self.api.world.controller, self.api.node

        def look():
            if task.done():
                return True
            if follower._call is None or follower._ended:
                controller.clock.advance(following.POLL_SECONDS)
            if self.growing.waiting:
                node.clock.advance(worker_following.POLL_SECONDS)
            return None

        await wait_for_event_async(look, what="the follower's next item")
        item = task.result()
        if isinstance(item, frames.Record):
            self.records.append(item)
        return item

    async def until(self, wanted) -> following.Item:
        """The first item, records aside, that `wanted` takes."""
        while True:
            item = await self.next()
            if not isinstance(item, frames.Record) and wanted(item):
                return item

    async def complete(self, epoch: int) -> following.Mark:
        """The mark that names `epoch`; nothing but data and marks of no epoch comes before it."""
        while True:
            item = await self.next()
            if isinstance(item, frames.Record):
                continue
            assert isinstance(item, following.Mark) and item.epoch in (None, epoch), item
            if item.epoch == epoch:
                return item

    async def caught_up(self) -> following.Mark:
        """The next mark that names no epoch."""
        while True:
            item = await self.next()
            if not isinstance(item, frames.Record):
                assert isinstance(item, following.Mark) and item.epoch is None, item
                return item

    async def says(self, *expected: following.Item) -> None:
        for one in expected:
            assert await self.next() == one

    async def silent(self) -> None:
        """The follower has nothing to tell while the clocks move past several polls, each of a worker's
        follower that waits for growth seen to the end of its next look."""
        task = self.pending or asyncio.ensure_future(self.follower.next())
        self.pending = task
        growth = self.growing
        for _ in range(3):
            if self.follower._call is None or self.follower._ended:
                self.api.world.controller.clock.advance(following.POLL_SECONDS)
            if growth.waiting:
                begun = growth.begun
                self.api.node.clock.advance(worker_following.POLL_SECONDS)
                await wait_for_event_async(lambda: growth.begun > begun or task.done() or None, what="a look")
            for _ in range(20):  # what was woken runs
                await asyncio.sleep(0)
        assert not task.done(), task.result()

    async def freed(self) -> None:
        if self.pending is not None:
            self.pending.cancel()
        self.follower.close()
        await self.api.freed()


def engine_of(run_dir, *, epoch: int = 1, assignment: str = "a-1", **shape) -> History:
    return History(
        run_dir, assignment=assignment, epoch=epoch, clock=FakeClock(), fs=Filesystem(), shape=Shape(**shape)
    )


def wrote(run_dir, **more) -> None:
    engine = engine_of(run_dir, **more)
    engine.start()
    engine.finish("succeeded")


def log(run_dir, number: int):
    return run_dir / ITERATIONS_DIR / f"{number:04d}" / OUTPUT_FILENAME


def logs_of(run_dir) -> bytes:
    numbers = sorted(int(one.name) for one in (run_dir / ITERATIONS_DIR).iterdir())
    return b"".join(log(run_dir, number).read_bytes() for number in numbers)


async def ran(api_, assignment: str = "a-1", epoch: int = 1) -> None:
    """The worker's record says that the engine of `assignment` is over."""
    await api_.node.records.mark_live(assignment)
    done = manifests.completion(outcome="succeeded", evidence="child")
    await api_.node.records.finish(assignment, {**done, "assignment": assignment, "epoch": epoch})


def rewritten(node, assignment: str, **changes) -> None:
    """The worker's record of `assignment` with `changes`."""
    path = node.records._assignment_path(assignment)
    node.records._replace(path, {**node.records.assignment(assignment), **changes})


def ran_as_legacy(node, assignment: str) -> None:
    """The record of an epoch that ran before histories were recorded. Its tuple stays, which the
    controller has."""
    rewritten(node, assignment, history=False, state="finished", reason=None)


def checked(run_dir, records: list[frames.Record], run: str = "run-1") -> None:
    """Each record says where its bytes are, which are the files' there."""
    for record in records:
        data = log(run_dir, record.iteration).read_bytes()
        end = record.offset + len(record.data)
        assert data[record.offset : end] == record.data and record.data
        assert cursors.log_place(record.next, run) == (record.iteration, end)
        assert record.inside is (record.offset > 0 and data[record.offset - 1 : record.offset] != b"\n")
        assert len(frames.encode_record(*record)) <= FRAME
        if record.part == frames.LINE:
            assert record.data.endswith(b"\n")
        elif record.part == frames.PIECE:
            assert b"\n" not in record.data and end < len(data)
        else:
            assert end == len(data)


# --- the records ------------------------------------------------------------------------------------


# lines longer than a data frame among short ones; each log's last line is cut short, without a newline
LINES = {"iterations": 3, "log_bytes": 50_000, "line_bytes": (100, 40_000, 7)}


async def test_the_records_say_where_their_bytes_are(world, node, growing, monkeypatch) -> None:
    async with reading(world, node) as api_:
        wrote(api_.run_dir, **LINES)
        await ran(api_)
        turns = Turns(monkeypatch)
        followed = Followed(api_, growing)

        mark = await followed.complete(1)

        whole = logs_of(api_.run_dir)
        assert followed.data() == whole
        checked(api_.run_dir, followed.records)
        parts = {record.part for record in followed.records}
        assert parts == {frames.LINE, frames.PIECE, frames.LAST}
        assert {(record.part, record.inside) for record in followed.records} >= {
            (frames.PIECE, False), (frames.PIECE, True), (frames.LINE, True)
        }
        assert [record.iteration for record in followed.records if record.part == frames.LAST] == [1, 2, 3]
        assert cursors.log_place(mark.cursor, "run-1") == (3, 50_000)
        assert turns.bounded() >= len(whole)
        await followed.silent()  # nothing more comes of a complete log
        await followed.freed()


async def test_an_unfinished_line_waits_for_its_newline_or_its_iteration_s_end(world, node, growing) -> None:
    async with reading(world, node) as api_:
        engine = engine_of(api_.run_dir, events=1, log_bytes=0)
        engine.start()
        path = log(api_.run_dir, 1)
        followed = Followed(api_, growing)
        assert cursors.log_place((await followed.caught_up()).cursor, "run-1") == (0, 0)

        with path.open("ab") as file:
            file.write(b"one\ntw")
        mark = await followed.caught_up()
        assert [(one.data, one.part) for one in followed.records] == [(b"one\n", frames.LINE)]
        assert cursors.log_place(mark.cursor, "run-1") == (1, 4)
        await followed.silent()  # the same mark is not said again

        with path.open("ab") as file:
            file.write(b"o\nthr")
        await followed.caught_up()
        assert followed.records[-1].data == b"two\n"

        # a later iteration: the first one has ended, so its last line is all there will be of it
        log(api_.run_dir, 2).parent.mkdir()
        log(api_.run_dir, 2).write_bytes(b"")
        (log(api_.run_dir, 2).parent / "meta.json").write_text(json.dumps({"epoch": 1, "endedAt": None}))
        mark = await followed.caught_up()
        assert (followed.records[-1].data, followed.records[-1].part) == (b"thr", frames.LAST)
        assert cursors.log_place(mark.cursor, "run-1") == (1, 11)  # an empty iteration moves no cursor
        checked(api_.run_dir, followed.records)

        # a cursor at the mark's place gets what is appended later
        later = Followed(api_, growing, cursor=mark.cursor)
        assert await later.caught_up() == mark
        assert later.records == []
        log(api_.run_dir, 2).write_bytes(b"four\n")
        for one in (followed, later):
            await one.caught_up()
            assert (one.records[-1].iteration, one.records[-1].offset, one.records[-1].data) == (2, 0, b"four\n")

        engine.close()
        later.follower.close()
        await followed.freed()


@pytest.mark.parametrize("tail", [0, 9, 40_000, 100_001, 1 << 20])
async def test_a_tail_starts_at_a_line_start(world, node, growing, tail: int) -> None:
    async with reading(world, node) as api_:
        wrote(api_.run_dir, **LINES)
        await ran(api_)
        whole = logs_of(api_.run_dir)
        status, headers, expected = await api_.get(f"logs?tail={tail}")
        assert status == 200
        followed = Followed(api_, growing, tail=tail)

        await followed.complete(1)

        assert followed.data() == expected == whole[int(headers["x-log-start"]) :]
        await followed.freed()


def test_at_most_one_mark_waits_in_a_call() -> None:
    call = serving.ServedCall(1)
    call.head(None, {})
    call.mark("a", None)
    call.data(b"x")
    call.mark("b", None)
    call.mark("c", 1)
    call.credit = 1

    sent = []
    while (frame := call.pop()) is not None:
        sent.append(frame)

    assert sent == [
        ("head", {"length": None, "about": {}}), ("data", b"x"), ("mark", {"cursor": "c", "complete": 1}),
    ]


def test_a_mark_that_data_followed_is_not_the_client_s() -> None:
    """A client takes the data before the mark, so a mark that data came after would be told too late."""
    call = calling.Call(None, None, following.OPERATION, {})
    said = frames.encode_frame("mark", link=1, attempt=1, call=1, cursor="c", complete=None)
    mark = frames.decode_frame(said, sender=frames.WORKER)

    call.receive(mark)
    assert call.mark == mark
    call.receive(b"x")

    assert call.mark is None and list(call.data) == [b"x"]


@pytest.mark.parametrize(
    "body",
    [
        b"", b"{}", b"{}\nx", b'{"inside":false,"iteration":1,"next":"c","offset":0,"part":"line"}\n', b"\nx",
        b'{"inside":0,"iteration":1,"next":"c","offset":0,"part":"line"}\nx',
        b'{"iteration":1,"next":"c","offset":0,"part":"line"}\nx',
    ],
)
def test_bytes_that_are_no_record_are_refused(body: bytes) -> None:
    with pytest.raises(codec.CodecError):
        frames.decode_record(body)


# --- where a follower cannot start or go on ----------------------------------------------------------


async def test_a_follower_is_refused_or_fails_as_a_read_would(world, node, growing) -> None:
    async with reading(world, node) as api_:
        wrote(api_.run_dir, iterations=3, log_bytes=100)
        await ran(api_)
        for bad in ("nonsense", cursors.in_log("run-2", 1, 0)):
            with pytest.raises(admin.Refused, match="bad_cursor"):
                Followed(api_, growing, cursor=bad)
        with pytest.raises(admin.Refused, match="run_not_found"):
            Followed(api_, growing, run="run-none")

        for place in ((4, 0), (3, 101), (0, 1)):
            followed = Followed(api_, growing, cursor=cursors.in_log("run-1", *place))
            await followed.says(following.Failed("bad_cursor"), following.Failed("bad_cursor"))
            await followed.freed()

        log(api_.run_dir, 2).unlink()
        followed = Followed(api_, growing)
        assert await followed.until(lambda item: True) == following.Failed("history_incomplete", 2)
        assert {record.iteration for record in followed.records} == {1}
        await followed.freed()


@pytest.mark.parametrize("change", ["shrunk", "replaced"])
async def test_a_log_that_shrinks_or_is_replaced_ends_the_follower(world, node, growing, change: str) -> None:
    async with reading(world, node) as api_:
        engine = engine_of(api_.run_dir, events=1, log_bytes=0)
        engine.start()
        path = log(api_.run_dir, 1)
        path.write_bytes(b"one\ntwo\n")
        followed = Followed(api_, growing)
        await followed.caught_up()

        if change == "shrunk":
            with path.open("r+b") as file:
                file.truncate(4)
        else:
            (path.parent / "new").write_bytes(b"one\ntwo\nthree\n")
            (path.parent / "new").replace(path)

        assert await followed.until(lambda item: True) == following.Failed("history_unreadable")
        engine.close()
        await followed.freed()


# --- the mark that names an epoch ---------------------------------------------------------------------


@pytest.mark.parametrize("state", ["pending", "live"])
async def test_only_a1_s_evidence_names_an_epoch_in_a_mark(world, node, growing, state: str) -> None:
    """The fake engine's files are whole and ended, and the run has a verdict: the worker's record is
    what counts."""
    async with reading(world, node) as api_:
        wrote(api_.run_dir, iterations=2, log_bytes=100)
        if state == "live":
            await api_.node.records.mark_live("a-1")
        api_.world.ledger.transition(lambda view: verdict("run-1", 1, "a-1"))
        followed = Followed(api_, growing)
        caught_up = await followed.caught_up()
        assert followed.data() == logs_of(api_.run_dir)
        await followed.silent()

        if state == "pending":
            await api_.node.records.mark_live("a-1")
        await api_.node.records.finish("a-1", manifests.completion(1, outcome="succeeded", evidence="child"))

        assert await followed.complete(1) == following.Mark(caught_up.cursor, 1)
        # on each open, at the end of the log too
        again = Followed(api_, growing, cursor=caught_up.cursor)
        assert await again.complete(1) == following.Mark(caught_up.cursor, 1)
        assert again.records == []
        again.follower.close()
        await followed.freed()


def verdict(run: str, epoch: int, assignment: str, outcome: str = "succeeded") -> Decision:
    return Decision([Write(
        "INSERT INTO verdicts (run_id, epoch, assignment_id, outcome, tuple_json, final_position, committed_generation) VALUES (?, ?, ?, ?, '{}', 0, 5)", (run, epoch, assignment, outcome)
    )])


@pytest.mark.parametrize("ended", ["ran", "never_started"])
async def test_an_epoch_that_logged_nothing_is_marked_too(world, node, growing, ended: str) -> None:
    async with reading(world, node) as api_:
        if ended == "ran":
            await ran(api_)
        else:
            await api_.node.records.never_start(
                "a-1", manifests.completion(1, outcome="aborted", evidence="cancelled"), "cancelled"
            )
        for _ in range(2):
            followed = Followed(api_, growing)
            mark = await followed.complete(1)
            assert cursors.log_place(mark.cursor, "run-1") == (0, 0) and not followed.records
            await followed.freed()


def named(item: following.Item) -> bool:
    """What ends a wait for a follower's verdict on its epoch: anything but a mark that names none."""
    return not isinstance(item, following.Mark) or item.epoch is not None


@pytest.mark.parametrize("lost", ["its_log", "the_iteration"])
async def test_the_latest_iteration_s_lost_log_never_ends_an_epoch(world, node, growing, lost: str) -> None:
    async with reading(world, node) as api_:
        wrote(api_.run_dir, iterations=2, log_bytes=100)
        await ran(api_)
        first = log(api_.run_dir, 1).read_bytes()
        if lost == "its_log":
            log(api_.run_dir, 2).unlink()
        else:
            shutil.rmtree(log(api_.run_dir, 2).parent)

        def at(number: int, offset: int) -> dict[str, str]:
            return {"cursor": cursors.in_log("run-1", number, offset)}

        # where to start, and what comes before the refusal
        for start, expected in (
            ({}, first), ({"tail": 0}, b""), ({"tail": 1000}, first), (at(1, 0), first), (at(1, 100), b""),
            (at(2, 0), b""), (at(2, 40), b""), (at(2, 100), b""),
        ):
            followed = Followed(api_, growing, **start)
            assert await followed.until(named) == following.Failed("history_incomplete", 2), start
            assert followed.data() == expected, start
            await followed.freed()


async def test_the_lost_log_of_an_iteration_that_logged_nothing_is_missed(world, node, growing) -> None:
    async with reading(world, node) as api_:
        wrote(api_.run_dir, iterations=1, log_bytes=0)
        await ran(api_)
        log(api_.run_dir, 1).unlink()

        for start in ({}, {"tail": 10}, {"cursor": cursors.in_log("run-1", 0, 0)}):
            followed = Followed(api_, growing, **start)
            assert await followed.until(named) == following.Failed("history_incomplete", 1), start
            await followed.freed()


@pytest.mark.parametrize("logged", [b"", b"one\n"], ids=["nothing", "a_line"])
async def test_a_log_lost_while_its_engine_runs_ends_the_follower(world, node, growing, logged: bytes) -> None:
    async with reading(world, node) as api_:
        engine = engine_of(api_.run_dir, events=1, log_bytes=0)
        engine.start()
        log(api_.run_dir, 1).write_bytes(logged)
        followed = Followed(api_, growing)
        waits = await followed.caught_up()

        log(api_.run_dir, 1).unlink()

        assert await followed.until(named) == following.Failed("history_incomplete", 1)
        again = Followed(api_, growing, cursor=waits.cursor)
        assert await again.until(named) == following.Failed("history_incomplete", 1)
        again.follower.close()
        engine.close()
        await followed.freed()


@pytest.mark.parametrize(
    "sizes", [(0,), (0, 0), (100, 0), (0, 100)], ids=["empty", "two_empty", "empty_last", "empty_first"]
)
async def test_intact_logs_of_no_bytes_end_their_epoch(world, node, growing, sizes: tuple[int, ...]) -> None:
    async with reading(world, node) as api_:
        wrote(api_.run_dir, iterations=len(sizes), log_bytes=100)
        for number, size in enumerate(sizes, 1):
            if not size:
                log(api_.run_dir, number).write_bytes(b"")
        await ran(api_)
        end = max(((number, size) for number, size in enumerate(sizes, 1) if size), default=(0, 0))

        followed = Followed(api_, growing)
        mark = await followed.complete(1)
        assert cursors.log_place(mark.cursor, "run-1") == end
        assert followed.data() == logs_of(api_.run_dir)
        for start in ({"cursor": mark.cursor}, {"cursor": cursors.in_log("run-1", len(sizes), sizes[-1])}):
            again = Followed(api_, growing, **start)
            assert await again.complete(1) == mark, start
            assert not again.records
            again.follower.close()
        await followed.freed()


async def test_an_epoch_that_never_started_is_not_ended_over_a_lost_log(world, node, around, growing) -> None:
    async with around() as api_:
        wrote(api_.run_dir, iterations=2, log_bytes=100)
        _, assignment = resumed(world)
        await api_.accepted(assignment)
        done = manifests.completion(2, outcome="aborted", evidence="cancelled")
        await node.records.never_start(assignment, {**done, "assignment": assignment, "epoch": 2}, "cancelled")
        followed = Followed(api_, growing)
        assert cursors.log_place((await followed.complete(2)).cursor, "run-1") == (2, 100)
        await followed.freed()

        log(api_.run_dir, 2).unlink()
        followed = Followed(api_, growing)
        assert await followed.until(named) == following.Failed("history_incomplete", 2)
        assert followed.data() == log(api_.run_dir, 1).read_bytes()
        await followed.freed()


# --- committed, and not yet accepted ------------------------------------------------------------------


@pytest.mark.parametrize("transit", ["held_in_transit", "across_a_reconnect"])
async def test_a_follower_waits_for_the_acceptance_of_the_latest_epoch(
    world, node, around, growing, transit: str
) -> None:
    async with around() as api_:
        given = of_type("assignment", "resend")
        if transit == "held_in_transit":
            api_.proxy.set_mode("delay", sender=frames.CONTROLLER, match=given, seconds=3600)
        else:
            api_.proxy.set_mode("drop", sender=frames.CONTROLLER, match=given)
        wrote(api_.run_dir, iterations=2, log_bytes=100)
        followed = Followed(api_, growing)
        first = await followed.complete(1)  # the first epoch never started, its files aside
        before = len(followed.records)

        _, assignment = resumed(world)

        await followed.says(following.Source(following.WAITING))
        await followed.silent()
        waiting = Followed(api_, growing)  # one that starts while it waits is told no earlier mark
        await waiting.says(following.Source(following.WAITING))
        await waiting.silent()
        if transit == "across_a_reconnect":
            await api_.cut()
            await api_.welcomed_again()
            await waiting.silent()
            api_.proxy.set_mode("pass", sender=frames.CONTROLLER)
            await api_.cut()
            await api_.welcomed_again()
        else:
            await wait_for_event_async(lambda: api_.proxy.held() or None, what="the assignment in transit")
            [held] = api_.proxy.held()
            api_.proxy.release(held)
        await api_.accepted(assignment)
        wrote(api_.run_dir, epoch=2, assignment=assignment, iterations=1, log_bytes=30, seed=1)
        await ran(api_, assignment, 2)

        mark = await followed.complete(2)
        await waiting.complete(2)

        assert waiting.data() == followed.data() == logs_of(api_.run_dir)
        assert followed.data(before) == log(api_.run_dir, 3).read_bytes()
        assert mark.cursor != first.cursor
        checked(api_.run_dir, followed.records)
        waiting.follower.close()
        await followed.freed()


async def test_a_follower_waits_for_a_first_assignment_and_for_its_acceptance(
    world, node, around, growing
) -> None:
    async with around() as api_:
        (node.run_root / "run-q").mkdir()
        world.ledger.transition(lambda view: Decision([
            Write("INSERT INTO jobs VALUES ('job-q', ?, ?, 'node-a', 'run-q', 1)", (manifests.PAYLOAD, manifests.SHA)),
            Write("INSERT INTO queue (job_id, node) VALUES ('job-q', 'node-a')"),
        ]))
        api_.proxy.set_mode("delay", sender=frames.CONTROLLER, match=of_type("assignment", "resend"), seconds=3600)
        followed = Followed(api_, growing, run="run-q")
        await followed.says(following.Source(following.WAITING))  # not assigned to a node yet
        await followed.silent()

        assignments.dispatch(world.controller, world.ledger)
        await wait_for_event_async(lambda: api_.proxy.held() or None, what="the assignment in transit")
        await followed.silent()
        assert api_.link.calls.issued == 0
        [held] = api_.proxy.held()
        api_.proxy.release(held)

        assert (await followed.caught_up()).cursor == cursors.in_log("run-q", 0, 0)
        followed.follower.close()
        await api_.freed()


async def test_a_record_lost_after_the_acceptance_is_history_incomplete(world, node, around, growing) -> None:
    async with around() as api_:
        wrote(api_.run_dir)
        api_.proxy.set_mode("delay", sender=frames.WORKER, match=of_type("accepted"), seconds=3600)
        _, assignment = resumed(world)
        followed = Followed(api_, growing)
        await followed.says(following.Source(following.WAITING))
        await wait_for_event_async(lambda: node.records.assignment(assignment), what="the worker's record")
        await wait_for_event_async(lambda: api_.proxy.held() or None, what="the acceptance in transit")
        api_.lose_record(assignment)
        holding = api_.proxy.held()  # the worker may have repeated the frame behind a gap
        assert len({(one.data, one.link) for one in holding}) == 1  # at least one, all alike
        held = holding[0]
        api_.proxy.release(held)

        assert await followed.until(lambda item: True) == following.Failed("history_incomplete")
        await followed.freed()


async def test_a_lost_link_drops_what_was_not_given_and_the_next_call_asks_again(
    world, node, around, growing
) -> None:
    async with around() as api_:
        _, assignment = resumed(world)
        await api_.accepted(assignment)
        wrote(api_.run_dir, epoch=2, assignment=assignment, iterations=2, log_bytes=100_000)
        await ran(api_, assignment, 2)
        followed = Followed(api_, growing)
        assert isinstance(await followed.next(), frames.Record)
        await api_.cut()

        item = await followed.until(lambda item: True)

        assert item == following.Source(following.OFFLINE)
        await followed.silent()
        await api_.welcomed_again()
        await followed.complete(2)
        assert followed.data() == logs_of(api_.run_dir)
        checked(api_.run_dir, followed.records)
        await followed.freed()


# --- what is read for the call's epoch ----------------------------------------------------------------


async def test_a_mark_that_names_an_earlier_epoch_does_not_end_the_follower(world, node, around, growing) -> None:
    async with around() as api_:
        api_.proxy.set_mode("delay", sender=frames.WORKER, match=of_type("mark"), seconds=3600)
        api_.proxy.set_mode("delay", sender=frames.WORKER, match=of_type("accepted"), seconds=3600)
        wrote(api_.run_dir, iterations=1, log_bytes=100)
        followed = Followed(api_, growing)
        assert isinstance(await followed.next(), frames.Record)
        waits = asyncio.ensure_future(followed.follower.next())
        await wait_for_event_async(lambda: api_.proxy.held() or None, what="the mark in transit")

        _, assignment = resumed(world)
        await wait_for_event_async(lambda: len(api_.proxy.held()) == 2 or None, what="the acceptance in transit")
        api_.proxy.set_mode("pass", sender=frames.WORKER)
        late, acceptance = api_.proxy.held()
        api_.proxy.release(late)

        followed.pending = waits
        await followed.says(following.Source(following.WAITING))
        api_.proxy.release(acceptance)
        await api_.accepted(assignment)
        wrote(api_.run_dir, epoch=2, assignment=assignment, iterations=1, log_bytes=30, seed=1)
        await ran(api_, assignment, 2)
        await followed.complete(2)
        assert followed.data() == logs_of(api_.run_dir)
        await followed.freed()


@pytest.mark.parametrize("epochs", ["ran", "never_started"])
async def test_a_legacy_epoch(world, node, around, growing, epochs: str) -> None:
    """A legacy epoch that never started logged nothing; one that ran answers ``not_recorded``. A resumed
    legacy run is followed in its first epoch that records history."""
    async with around() as api_:
        if epochs == "ran":
            ran_as_legacy(node, "a-1")
            followed = Followed(api_, growing)
            assert await followed.until(lambda item: True) == following.Failed("not_recorded")
        else:
            rewritten(node, "a-1", history=False)
            followed = Followed(api_, growing)
            assert cursors.log_place((await followed.complete(1)).cursor, "run-1") == (0, 0)
        assert not followed.records
        await followed.freed()

        _, assignment = resumed(world)
        await api_.accepted(assignment)
        followed = Followed(api_, growing)
        assert (await followed.caught_up()).epoch is None  # it waits there as for any run
        wrote(api_.run_dir, epoch=2, assignment=assignment, iterations=1, log_bytes=30)
        await ran(api_, assignment, 2)
        await followed.complete(2)
        assert followed.data() == logs_of(api_.run_dir)
        await followed.freed()


def forgets_its_epoch(run_dir, number: int) -> None:
    """Iteration `number`'s record as an engine that knows no epochs writes it, longer than a data frame."""
    path = run_dir / ITERATIONS_DIR / f"{number:04d}" / "meta.json"
    path.write_text(json.dumps({"number": number, "startedAt": 1.5, "endedAt": 2.5, "note": "n" * 40_000}))


def unrecorded(run_dir, *numbers: int) -> None:
    for number in numbers:
        (run_dir / ITERATIONS_DIR / f"{number:04d}" / "meta.json").unlink()


@pytest.mark.parametrize("left", ["named", "no_epoch", "no_record", "no_records", "no_log"])
async def test_a_resumed_legacy_run_s_old_bytes_are_not_followed(
    world, node, around, growing, monkeypatch, left: str
) -> None:
    """What the run directory holds of the legacy epoch is not of the stream, wherever it is told to start
    and at each opening: it begins at the first epoch that records history, and waits there."""
    async with around() as api_:
        wrote(api_.run_dir, iterations=2, log_bytes=100)
        if left == "no_epoch":
            forgets_its_epoch(api_.run_dir, 1)
            forgets_its_epoch(api_.run_dir, 2)
        elif left == "no_record":
            unrecorded(api_.run_dir, 1)
        elif left == "no_records":
            unrecorded(api_.run_dir, 1, 2)
        elif left == "no_log":
            log(api_.run_dir, 1).unlink()
        ran_as_legacy(node, "a-1")
        _, assignment = resumed(world)
        await api_.accepted(assignment)

        early = Followed(api_, growing)
        waits = await early.caught_up()
        assert not early.records
        assert waits.epoch is None and cursors.log_place(waits.cursor, "run-1") == (2, 100)

        wrote(api_.run_dir, epoch=2, assignment=assignment, iterations=2, log_bytes=30)
        await ran(api_, assignment, 2)
        recorded = log(api_.run_dir, 3).read_bytes() + log(api_.run_dir, 4).read_bytes()
        assert cursors.log_place((await early.complete(2)).cursor, "run-1") == (4, 30)
        assert early.data() == recorded
        await early.freed()

        starts = [
            {},
            {"tail": 1000},  # more than the new epoch logged
            {"cursor": waits.cursor},
            {"cursor": cursors.in_log("run-1", 2, 40)},
        ]
        turns = Turns(monkeypatch)
        for start in starts:
            followed = Followed(api_, growing, **start)
            await followed.complete(2)
            assert followed.data() == recorded, start
            checked(api_.run_dir, followed.records)
            await followed.freed()
        assert turns.bounded() >= len(recorded) * len(starts)


@pytest.mark.parametrize("legacy", ["recorded", "unrecorded", "logged_nothing"])
@pytest.mark.parametrize("lost", [(0,), (1,), (0, 1)])
async def test_an_iteration_of_the_recording_epoch_without_its_record_is_history_incomplete(
    world, node, around, growing, legacy: str, lost: tuple[int, ...]
) -> None:
    """It is not passed over as a legacy one, whatever those before it have; nor is the latest one's taken
    for one that is not written yet, once the engine is over."""
    async with around() as api_:
        first = 1
        if legacy != "logged_nothing":
            wrote(api_.run_dir, iterations=2, log_bytes=100)
            first = 3
        if legacy == "unrecorded":
            unrecorded(api_.run_dir, 1, 2)
        ran_as_legacy(node, "a-1")
        _, assignment = resumed(world)
        await api_.accepted(assignment)
        wrote(api_.run_dir, epoch=2, assignment=assignment, iterations=2, log_bytes=30)
        await ran(api_, assignment, 2)
        unrecorded(api_.run_dir, *(first + one for one in lost))

        followed = Followed(api_, growing)
        failed = await followed.until(lambda item: not isinstance(item, following.Mark) or item.epoch)
        assert failed == following.Failed("history_incomplete", first + lost[-1])
        assert {record.iteration for record in followed.records} == ({first} if lost == (1,) else set())
        await followed.freed()


async def test_a_first_iteration_whose_record_is_still_to_come_is_followed(world, node, around, growing) -> None:
    """The recording epoch's first iteration beside legacy ones without a record: until its own is written
    the follower waits, and passes over no byte of it."""
    async with around() as api_:
        wrote(api_.run_dir, iterations=2, log_bytes=100)
        unrecorded(api_.run_dir, 1, 2)
        ran_as_legacy(node, "a-1")
        _, assignment = resumed(world)
        await api_.accepted(assignment)
        engine = engine_of(api_.run_dir, epoch=2, assignment=assignment, events=1, log_bytes=30)
        engine.start()
        meta = log(api_.run_dir, 3).parent / "meta.json"
        record = meta.read_bytes()
        meta.unlink()

        followed = Followed(api_, growing)
        assert cursors.log_place((await followed.caught_up()).cursor, "run-1") == (2, 100)
        await followed.silent()
        meta.write_bytes(record)
        engine.event(1)
        engine.finish("succeeded")
        await ran(api_, assignment, 2)

        await followed.complete(2)
        assert followed.data() == log(api_.run_dir, 3).read_bytes()
        checked(api_.run_dir, followed.records)
        await followed.freed()


async def test_records_that_an_earlier_recording_epoch_lost_are_not_passed_over(
    world, node, around, growing
) -> None:
    """Of iterations without a record nothing says which epoch's they are, when all of one's are lost."""
    async with around() as api_:
        ran_as_legacy(node, "a-1")
        _, second = resumed(world)
        await api_.accepted(second)
        wrote(api_.run_dir, epoch=2, assignment=second, iterations=2, log_bytes=30)
        world.ledger.transition(lambda view: verdict("run-1", 2, second, "failed"))
        _, third = resumed(world, 3)
        await api_.accepted(third)
        # only now: the worker reports the end, which holds the run over the verdict committed above, and a
        # report that overtook the third acceptance would leave that unrecorded
        await ran(api_, second, 2)
        wrote(api_.run_dir, epoch=3, assignment=third, iterations=1, log_bytes=30)
        await ran(api_, third, 3)
        unrecorded(api_.run_dir, 1, 2)

        followed = Followed(api_, growing)
        assert await followed.until(lambda item: True) == following.Failed("history_incomplete", 1)
        assert not followed.records
        await followed.freed()


@pytest.mark.parametrize("left", ["named", "no_epoch", "no_record", "no_records", "no_log", "no_files"])
@pytest.mark.parametrize("latest", ["never_started", "ran"])
async def test_the_latest_of_epochs_that_are_all_legacy_decides(
    world, node, around, growing, left: str, latest: str
) -> None:
    """One that never started gets its mark, one that ran ``not_recorded``, whatever the run directory holds
    or lacks of the one before it, and with nothing of that one."""
    async with around() as api_:
        wrote(api_.run_dir, iterations=2, log_bytes=100)
        if left == "no_epoch":
            forgets_its_epoch(api_.run_dir, 1)
        elif left == "no_record":
            unrecorded(api_.run_dir, 1)
        elif left == "no_records":
            unrecorded(api_.run_dir, 1, 2)
            (api_.run_dir / "status.json").write_bytes(b"no JSON")
        elif left == "no_log":
            log(api_.run_dir, 1).unlink()
        elif left == "no_files":
            shutil.rmtree(api_.run_dir / ITERATIONS_DIR)
        ran_as_legacy(node, "a-1")
        _, assignment = resumed(world)
        await api_.accepted(assignment)
        if latest == "ran":
            await ran(api_, assignment, 2)
            rewritten(node, assignment, history=False)
        else:
            rewritten(node, assignment, history=False)
            done = manifests.completion(2, outcome="aborted", evidence="cancelled")
            await node.records.never_start(assignment, {**done, "assignment": assignment, "epoch": 2})

        starts = [{}, {"tail": 50}]
        if left != "no_files":
            starts.append({"cursor": cursors.in_log("run-1", 2, 40)})
        for start in starts:
            followed = Followed(api_, growing, **start)
            if latest == "ran":
                assert await followed.until(lambda item: True) == following.Failed("not_recorded")
            else:
                place = cursors.log_place((await followed.complete(2)).cursor, "run-1")
                assert place == ((0, 0) if left == "no_files" else (2, 100))
            assert not followed.records
            await followed.freed()


async def test_not_recorded_that_arrives_after_a_resume_goes_on_into_the_new_epoch(
    world, node, around, growing
) -> None:
    async with around() as api_:
        ran_as_legacy(node, "a-1")
        api_.proxy.set_mode("delay", sender=frames.WORKER, match=of_type("error"), seconds=3600)
        api_.proxy.set_mode("delay", sender=frames.WORKER, match=of_type("accepted"), seconds=3600)
        followed = Followed(api_, growing)
        waits = asyncio.ensure_future(followed.follower.next())
        await wait_for_event_async(lambda: api_.proxy.held() or None, what="the error in transit")

        _, assignment = resumed(world)
        await wait_for_event_async(lambda: len(api_.proxy.held()) == 2 or None, what="the acceptance in transit")
        api_.proxy.set_mode("pass", sender=frames.WORKER)
        late, acceptance = api_.proxy.held()
        api_.proxy.release(late)

        followed.pending = waits
        await followed.says(following.Source(following.WAITING))
        assert api_.link.calls.issued == 1  # the old call is disposed of
        api_.proxy.release(acceptance)
        await api_.accepted(assignment)
        wrote(api_.run_dir, epoch=2, assignment=assignment, iterations=1, log_bytes=30)
        await ran(api_, assignment, 2)
        await followed.complete(2)
        assert followed.data() == logs_of(api_.run_dir)
        await followed.freed()


async def test_a_revoked_token_fails_the_follower_at_its_next_read_of_the_catalogue(
    world, node, growing
) -> None:
    async with reading(world, node) as api_:
        wrote(api_.run_dir)
        await ran(api_)
        presented = token(world, "viewer")
        principal = world.ledger.read(lambda view: credentials.judge(
            view, credentials.Presented(presented), auth="token", now=world.controller.clock.time()
        ))
        follower = following.Follower(
            world.controller, world.ledger, audit.Request(principal, "api", "run_read", "run-1")
        )
        revoke(world, presented)

        assert await follower.next() == following.Failed("revoked")
        follower.close()
        follower.close()
        await api_.freed()
