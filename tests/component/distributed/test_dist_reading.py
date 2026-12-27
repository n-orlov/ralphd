"""The worker's reading of files for the run service's calls: its pool of threads and the disk budget of
each call (PRD E.2)."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Iterator

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import calling, config, credit, start
from ralphd.dist.controller.controller import NodeLink
from ralphd.dist.protocol import codec, frames
from ralphd.dist.worker import reading
from ralphd.dist.worker import start as worker_start
from ralphd.testing.distfake.clock import FakeClock
from tests.component.distributed.test_dist_tls import certificates  # noqa: F401 - a fixture
from tests.component.distributed.test_dist_worker_listener import Command, command  # noqa: F401 - fixtures
from tests.component.distributed.test_dist_admin import short  # noqa: F401 - a fixture
from tests.component.distributed.test_dist_guards_reading import Body, Gate, Served
from tests.component.distributed.test_dist_service_frames import linked
from tests.component.distributed.test_dist_worker_start import controller, node  # noqa: F401 - fixtures
from tests.event_wait import wait_for_event_async

pytestmark = pytest.mark.component

FRAME = frames.MAX_DATA_BYTES
BUDGET = 5000  # ms


class Disk:
    """One pool on a fake clock, and the calls of one link that read through it."""

    def __init__(self, threads: int = reading.THREADS) -> None:
        self.clock = FakeClock()
        self.pool = reading.Pool(threads)
        self.readers = reading.Readers(self.pool, self.clock)
        self.served = Served(self.readers)
        self.gates: list[Gate] = []
        self.unreported: set[reading.Job] = set()  # steps the loop has not heard from
        self.reports = 0
        submit, drop = self.pool.submit, self.pool.drop

        def submitted(work, loop, done):
            def reported(result, error) -> None:
                self.unreported.discard(job)
                self.reports += 1
                done(result, error)

            job = submit(work, loop, reported)
            self.unreported.add(job)
            return job

        def dropped(job) -> None:
            if job in self.pool._jobs:  # removed: it never reports
                self.unreported.discard(job)
            drop(job)

        self.pool.submit, self.pool.drop = submitted, dropped

    def gate(self) -> Gate:
        self.gates.append(Gate())
        return self.gates[-1]

    async def until(self, predicate, what: str) -> None:
        await wait_for_event_async(lambda: predicate() or None, what=what)

    async def said(self, frame: str) -> None:
        def seen() -> bool:
            self.served.taken()
            return frame in self.served.said

        await self.until(seen, frame)

    async def idle(self) -> None:
        """Every step has reported, and no task takes another in the turns it then has."""
        while True:
            await self.until(lambda: not self.unreported, "the steps to report")
            reports = self.reports
            for _ in range(10):
                await asyncio.sleep(0)
            if not self.unreported and self.reports == reports:  # none came too late for its turns
                return


@contextlib.contextmanager
def disk(threads: int = reading.THREADS) -> Iterator[Disk]:
    one = Disk(threads)
    try:
        yield one
    finally:
        for gate in one.gates:
            gate.release()
        one.pool.close()


# --- the pool -------------------------------------------------------------------------------------------


async def test_four_threads_with_small_stacks_read_off_the_loop_one_frame_at_a_time(monkeypatch) -> None:
    stacks: list[int] = []
    start = threading.Thread.start

    def started(thread: threading.Thread) -> None:
        if thread.name == "ralphd-read":
            stacks.append(threading.stack_size())
        start(thread)

    monkeypatch.setattr(threading.Thread, "start", started)
    before = threading.stack_size()
    with disk() as one:
        hung = one.gate()
        bodies = [Body(bytes(FRAME), gates={"head": hung}) for _ in range(6)]
        for body in bodies:
            one.served.open(body, credit=1)
        await one.until(lambda: hung.entered == 4, "four reads")

        assert (one.pool.threads, one.pool.held, len(one.pool._jobs)) == (4, 4, 2)
        assert stacks == [reading.STACK_BYTES] * 4 and reading.STACK_BYTES <= 512 * 1024
        assert threading.stack_size() == before
        hung.release()
        for call in range(1, 7):
            await one.said(f"end {call}")
        assert {thread for body in bodies for method, thread in body.log if method != "close"} == {"ralphd-read"}
        assert [body.limits for body in bodies] == [[FRAME]] * 6
        await one.until(lambda: all(body.closed for body in bodies), "the bodies closed")
        assert len(one.readers) == 0


async def test_a_call_reads_one_frame_ahead_at_most_and_holds_no_thread_while_it_waits() -> None:
    with disk(threads=1) as one:
        waiting = [Body(bytes(3 * FRAME)) for _ in range(5)]
        calls = [one.served.open(body) for body in waiting]
        await one.idle()
        assert [body.limits for body in waiting] == [[]] * 5  # no credit: nothing is read

        one.served.grant(calls[0], 3)
        await one.idle()
        assert waiting[0].limits == [FRAME]  # the writer has not taken it: no second read
        assert one.pool.held == 0

        other = Body(b"other")  # a call waiting for its turn or credit holds up none
        one.served.open(other, credit=1)
        await one.idle()
        assert other.limits == [5]

        first = [frame for frame in one.served.taken() if isinstance(frame, bytes)]
        assert sorted(map(len, first)) == [5, FRAME]
        await one.idle()
        assert waiting[0].limits == [FRAME] * 2
        one.served.taken()
        await one.said("end 1")
        assert waiting[0].limits == [FRAME] * 3 and [body.limits for body in waiting[1:]] == [[]] * 4


async def test_a_follower_waiting_for_growth_holds_no_thread() -> None:
    with disk(threads=1) as one:
        followed = Body(b"first", follows=True)
        call = one.served.open(followed, credit=3)
        await one.said("head 1")
        await one.until(lambda: one.served.taken() or b"first" in one.served.said, "the first bytes")
        await one.idle()
        reads = len(followed.limits)
        assert (reads, one.pool.held) == (2, 0)  # the second found nothing

        followed.grow(b"later")
        await one.until(lambda: one.served.taken() or b"later" in one.served.said, "what was appended")
        one.served.cancel(call)
        await one.said("error 1 cancelled")
        await one.until(lambda: followed.closed, "the body closed")


async def test_a_cancel_removes_a_read_that_waits_for_a_thread() -> None:
    with disk(threads=1) as one:
        hung = one.gate()
        one.served.open(Body(gates={"head": hung}))
        await one.until(lambda: hung.entered, "the thread held")
        waiting = Body(b"never read")
        call = one.served.open(waiting)
        await one.until(lambda: len(one.pool._jobs) == 1, "its read to wait")

        one.served.cancel(call)

        assert not one.pool._jobs  # removed at once, not when a thread comes to it
        assert one.served.taken() == ["error 2 cancelled"]
        hung.release()
        await one.idle()
        assert waiting.log == [("close", threading.current_thread().name)]


async def test_hung_reads_keep_their_threads_and_calls_work_again_once_they_return() -> None:
    with disk() as one:
        hung = one.gate()
        stuck = [Body(gates={"head": hung}) for _ in range(4)]
        calls = [one.served.open(body, BUDGET) for body in stuck]
        await one.until(lambda: hung.entered == 4, "four hung reads")
        for call in calls:
            one.served.cancel(call)
        await one.until(lambda: len(one.readers) == 0, "the four calls stopped")
        assert one.pool.held == 4 and not any(body.closed for body in stuck)

        fifth = one.served.open(Body(b"data"), BUDGET, credit=1)
        await one.until(lambda: one.pool._jobs, "its step to wait")
        one.clock.advance(BUDGET / 1000)
        await one.said(f"error {fifth.call} busy")

        hung.release()
        await one.until(lambda: one.pool.held == 0 and all(body.closed for body in stuck), "the threads back")
        sixth = one.served.open(Body(b"data"), BUDGET, credit=1)
        await one.said(f"end {sixth.call}")
        assert one.served.said[-3:] == ["head 6", b"data", "end 6"]


# --- the disk's budget ----------------------------------------------------------------------------------


async def test_a_step_that_waits_and_then_reads_past_its_one_deadline_is_busy() -> None:
    with disk(threads=1) as one:
        first, then = one.gate(), one.gate()
        one.served.open(Body(gates={"head": first}), 100_000)
        await one.until(lambda: first.entered, "the thread held")
        call = one.served.open(Body(gates={"head": then}), BUDGET)
        await one.until(lambda: one.pool._jobs, "the step to wait")

        one.clock.advance(BUDGET / 2000)  # half of it waiting
        first.release()
        await one.until(lambda: then.entered, "its read")
        one.clock.advance(BUDGET / 2000 - 0.001)
        assert call.ending is None
        one.clock.advance(0.001)  # and half reading

        await one.said(f"error {call.call} busy")


async def test_a_step_waiting_while_others_get_threads_is_busy() -> None:
    with disk(threads=1) as one:
        gates = [one.gate() for _ in range(3)]
        calls = [one.served.open(Body(gates={"head": gate}), BUDGET) for gate in gates]
        for gate, call in zip(gates[:2], calls):  # each of the two ahead of the last is within its budget
            await one.until(lambda: gate.entered, "the next read")
            one.clock.advance(BUDGET * 0.4 / 1000)
            gate.release()
            await one.until(lambda: call.ending, "its ending")
        await one.until(lambda: gates[2].entered, "the last one's read")
        assert [call.ending for call in calls] == ["end", "end", None]
        one.clock.advance(BUDGET * 0.2 / 1000)

        await one.said("error 3 busy")
        assert "error 1 busy" not in one.served.said and "error 2 busy" not in one.served.said


class Slow(Body):
    """A body whose head takes a turn of a thread for each of `turns`, a gate each, before it is known."""

    def __init__(self, data: bytes, turns: list[Gate]) -> None:
        super().__init__(data)
        self.turns = turns
        self.taken = 0

    def head(self):
        if self.taken == len(self.turns):
            return super().head()
        self.taken += 1
        self.turns[self.taken - 1].wait()
        return None


async def test_a_head_of_several_turns_gives_its_thread_to_others_between_them() -> None:
    with disk(threads=1) as one:
        turns = [one.gate() for _ in range(2)]
        slow = one.served.open(Slow(b"slow", turns), BUDGET, credit=1)
        await one.until(lambda: turns[0].entered, "its first turn")
        other = one.served.open(Body(b"other"), BUDGET, credit=1)
        await one.until(lambda: one.pool._jobs, "the other call to wait")
        turns[0].release()
        await one.until(lambda: turns[1].entered, "its second turn")

        await one.until(lambda: one.pool._jobs or other.ending, "the other call's next step")
        assert other.length == len(b"other") and slow.length is None

        turns[1].release()
        await one.said(f"end {slow.call}")


async def test_the_turns_of_a_head_share_one_deadline() -> None:
    with disk() as one:
        turns = [one.gate() for _ in range(3)]
        body = Slow(b"data", turns)
        call = one.served.open(body, BUDGET, credit=1)
        for gate in turns[:2]:
            await one.until(lambda: gate.entered, "the next turn")
            one.clock.advance(BUDGET * 0.4 / 1000)
            gate.release()
        await one.until(lambda: turns[2].entered, "the last turn")
        one.clock.advance(BUDGET * 0.2 / 1000 - 0.001)
        assert call.ending is None
        one.clock.advance(0.002)

        await one.said(f"error {call.call} busy")
        turns[2].release()
        await one.until(lambda: body.closed, "the body closed")
        assert one.served.said == [f"error {call.call} busy"]


async def test_a_cancel_between_the_turns_of_a_head_asks_for_no_more() -> None:
    with disk() as one:
        turns = [one.gate() for _ in range(2)]
        body = Slow(b"data", turns)
        call = one.served.open(body, BUDGET, credit=1)
        await one.until(lambda: turns[0].entered, "its first turn")
        one.served.cancel(call)
        turns[0].release()

        await one.until(lambda: body.closed, "the body closed")
        assert body.taken == 1
        await one.said(f"error {call.call} cancelled")


@pytest.mark.parametrize("body", [b"", b"last"], ids=["an_empty_body_s_head", "the_last_data_frame"])
async def test_a_late_last_check_is_busy_and_hands_nothing_over(body: bytes) -> None:
    with disk() as one:
        late = one.gate()
        checked = Body(body, gates={"check": late})
        call = one.served.open(checked, BUDGET, credit=1)
        await one.until(lambda: late.entered, "the last check")
        before = one.served.taken()
        assert not any(isinstance(frame, bytes) for frame in before) and call.ending is None

        one.clock.advance(BUDGET / 1000)

        await one.said("error 1 busy")
        late.release()  # what it brings now is dropped
        await one.idle()
        assert one.served.said == ([] if not body else ["head 1"]) + ["error 1 busy"]
        assert one.served.taken() == []


async def test_a_follower_s_hung_read_is_busy() -> None:
    with disk() as one:
        hung = one.gate()
        followed = Body(follows=True)
        call = one.served.open(followed, BUDGET, credit=1)
        await one.said("head 1")
        await one.idle()
        one.clock.advance(3600)  # waiting for growth is no part of the budget
        assert call.ending is None
        followed.gates["read"] = hung
        followed.grow(b"never brought")
        await one.until(lambda: hung.entered, "the hung read")

        one.clock.advance(BUDGET / 1000)

        await one.said("error 1 busy")


async def test_waiting_for_credit_is_no_part_of_the_budget() -> None:
    with disk() as one:
        call = one.served.open(Body(b"data"), BUDGET)
        await one.said("head 1")
        one.clock.advance(3600)
        assert call.ending is None

        one.served.grant(call, 1)

        await one.said("end 1")


async def test_a_result_after_a_cancel_is_dropped() -> None:
    with disk() as one:
        late = one.gate()
        body = Body(b"data", gates={"read": late})
        call = one.served.open(body, BUDGET, credit=1)
        await one.until(lambda: late.entered, "the read")
        one.served.cancel(call)
        assert one.served.taken() == ["head 1", "error 1 cancelled"]
        await one.until(lambda: len(one.readers) == 0, "the reading to stop")
        assert not body.closed  # its thread is in it still

        late.release()

        await one.until(lambda: body.closed, "the body closed")
        await one.idle()
        assert one.served.taken() == [] and body.log[-1] == ("close", "ralphd-read")


# --- the last check --------------------------------------------------------------------------------------


@pytest.mark.parametrize("fails", [None, "changed"], ids=["holds", "fails"])
async def test_the_last_data_frame_is_handed_over_after_the_check_with_the_ending_behind_it(fails) -> None:
    with disk() as one:
        checking = one.gate()
        body = Body(bytes(FRAME) + b"tail", gates={"check": checking}, fails=fails)
        one.served.open(body, credit=2)
        await one.until(lambda: one.served.taken() or len(one.served.said) == 2, "the head and a frame")
        await one.until(lambda: checking.entered, "the check")
        assert one.served.taken() == [] and [method for method, _ in body.log] == ["head", "read", "read", "check"]

        checking.release()

        ending = "end 1" if fails is None else "error 1 changed"
        await one.until(lambda: ending in one.served.said or one.served.taken(), "the last turn")
        assert one.served.said == ["head 1", bytes(FRAME), b"tail", ending]


async def test_an_empty_body_is_checked_in_the_step_of_its_head() -> None:
    with disk() as one:
        body = Body(fails="changed")
        one.served.open(body)

        await one.said("error 1 changed")

        assert one.served.said == ["head 1", "error 1 changed"]
        assert [method for method, _ in body.log][:2] == ["head", "check"]


class Unreadable(Body):
    def read(self, limit: int) -> bytes:
        raise PermissionError(13, "denied")


@pytest.mark.parametrize(
    "body, reason",
    [(Body(b"short", length=100), "changed"), (Unreadable(b"data"), "unreadable")],
    ids=["a_file_that_shrank", "a_file_that_cannot_be_read"],
)
async def test_a_read_that_fails_ends_its_call(body: Body, reason: str) -> None:
    with disk() as one:
        call = one.served.open(body, credit=2)

        def over() -> bool:
            one.served.taken()
            return f"error {call.call} {reason}" in one.served.said

        await one.until(over, "the ending")
        assert one.pool.held == 0


# --- what `open` carries --------------------------------------------------------------------------------


@pytest.mark.parametrize("limit, half", [(10, 5000), (15, 7500), (0.0025, 1)])
def test_open_carries_half_the_call_limit_in_whole_milliseconds(limit: float, half: int) -> None:
    link = NodeLink(1, True, attempt=1, credit=credit.Account(32, 64))
    service = calling.LinkCalls(link, clock=FakeClock(), limit=limit, overdue=pytest.fail)
    call = service.open("status", {})

    opening = frames.decode_frame(call.hand(), sender=frames.CONTROLLER)

    assert (opening.type, opening["budget"]) == ("open", half)


LARGEST = (codec.INT_LIMIT - 1) // 500  # the longest call limit whose half a frame can carry


def test_the_largest_half_a_frame_carries_and_the_next() -> None:
    half = config.disk_budget(LARGEST)
    assert half < codec.INT_LIMIT <= half + 500
    assert frames.encode_frame("open", link=1, attempt=1, call=1, operation="o", arguments={}, budget=half)
    for limit in (LARGEST + 1, 0.0019):
        with pytest.raises(config.BadConfig, match="^call_limit .* disk budget"):
            config.disk_budget(limit)


@pytest.mark.parametrize("key", ["call_limit", "heartbeat_deadline"])
def test_a_half_no_frame_carries_refuses_the_start_naming_where_the_limit_comes_from(
    command: Command, key: str  # noqa: F811
) -> None:
    command.configure(**{key: LARGEST + 1})

    command.refused(f"controller: bad config: {key} {LARGEST + 1} gives a disk budget", start.EXIT_BAD_CONFIG)


def test_the_largest_valid_call_limit_starts(command: Command) -> None:  # noqa: F811
    seen: list[int] = []

    async def serve(controller, config_, ledger) -> None:
        seen.append(config.disk_budget(controller.call_limit))

    command.configure(call_limit=LARGEST)

    assert start.main([str(command.config)], serve=serve) == 0
    assert seen == [LARGEST * 500]


# --- the worker -----------------------------------------------------------------------------------------


def configured_with(node, monkeypatch, threads: int) -> None:  # noqa: F811
    written = node.config

    def config_with(url: str) -> dict:
        written(url)
        found = codec.decode(node.config_file.read_bytes())
        node.config_file.write_bytes(codec.canonical_dumps({**found, "read_threads": threads}))
        return worker_start.load_config(str(node.config_file))

    monkeypatch.setattr(node, "config", config_with)


@pytest.mark.parametrize("threads, expected", [(None, 4), (2, 2)])
async def test_the_worker_s_pool_has_the_configured_threads_and_answers_a_call_of_its_link(
    node, controller, monkeypatch, threads, expected  # noqa: F811
) -> None:
    if threads is not None:
        configured_with(node, monkeypatch, threads)
    body = Body(b"x" * (FRAME + 1))
    async with linked(node, controller, monkeypatch) as ends:
        del ends.worker.opener  # the link's own, not the helper's
        readers = ends.worker.readers
        assert readers.pool.threads == expected
        readers.operations["status"] = lambda arguments: body
        call = ends.link.service.open("status", {})
        call.takes(True)

        def ended() -> bool | None:
            return call.outcome == "end" or None

        await wait_for_event_async(ended, what="the call's end")
        assert b"".join(call.data) == b"x" * (FRAME + 1)


async def test_a_lost_link_stops_the_reading_of_its_calls(node, controller, monkeypatch) -> None:  # noqa: F811
    hung = Gate()
    body = Body(gates={"head": hung})
    try:
        async with linked(node, controller, monkeypatch) as ends:
            del ends.worker.opener
            readers = ends.worker.readers
            readers.operations["status"] = lambda arguments: body
            ends.link.service.open("status", {})
            await wait_for_event_async(lambda: hung.entered or None, what="the hung read")

            ends.worker.abort()

            await wait_for_event_async(lambda: len(readers) == 0 or None, what="the reading to stop")
            assert readers.pool.held == 1 and not body.closed
            hung.release()
            await wait_for_event_async(lambda: body.closed or None, what="the body closed")
    finally:
        hung.release()
