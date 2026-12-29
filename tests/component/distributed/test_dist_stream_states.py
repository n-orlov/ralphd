"""E.5's state table, its columns for the two streams: what the log stream and the event stream say while a
run, a file or the run's node is not there, and how the log stream goes on after a failure that passes.

The cells that other modules name already: the event stream of a run not yet assigned is
``test_a_run_that_no_node_has_yet_is_answered`` of ``test_dist_stream_events``. A missing file and an
iteration missing before a later one have no answer of the event stream, and no cell of its column.

The controller, its API, node-a's worker and the link are real, as in ``test_dist_stream_logs``.
"""

from __future__ import annotations

import asyncio
import shutil
import threading
from typing import Any

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import calling, following
from ralphd.dist.protocol import frames
from ralphd.dist.worker import following as worker_following
from ralphd.testing.distfake.proxy import of_type
from tests.component.distributed.test_dist_guards_calls import LIMIT, follower, link_calls
from tests.component.distributed.test_dist_history_acceptance import around, resumed  # noqa: F401 - a fixture
from tests.component.distributed.test_dist_history_follow import (
    engine_of, growing, log, logs_of, ran, ran_as_legacy,  # noqa: F401 - a fixture
)
from tests.component.distributed.test_dist_history_reads import reading, world, written  # noqa: F401
from tests.component.distributed.test_dist_history_states import queued, silent
from tests.component.distributed.test_dist_service_frames import hold_and_stop
from tests.component.distributed.test_dist_stream_events import (
    commit, opened, positions, served, settled, stepping, told,
)
from tests.component.distributed.test_dist_stream_logs import (
    Event, Stream, clocks, cursorless, settle, whole, written_logs,  # noqa: F401 - a fixture
)
from tests.component.distributed.test_dist_worker_start import node  # noqa: F401 - a fixture
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

# several data frames of lines that are all different, so that a gap and a duplicate both show
TEXT = b"".join(b"line %05d of the log\n" % number for number in range(3000))
OFFLINE = ("source", {"state": following.OFFLINE})
ONLINE = ("source", {"state": "online"})


async def turns(clocks) -> None:  # noqa: F811
    """What a follower would do by itself, over several polls of both clocks, is done."""
    for _ in range(20):
        clocks()
        for _ in range(10):
            await asyncio.sleep(0)


async def the_epoch(world, api_) -> str:  # noqa: F811
    """Run-1's second epoch, accepted by node-a, whose assignment is returned."""
    _, assignment = resumed(world)
    await api_.accepted(assignment)
    api_.run_dir.mkdir(parents=True, exist_ok=True)
    return assignment


# --- the log stream: no such run, not assigned ---------------------------------------------------------


async def test_no_such_run_in_a_log_stream(world, node) -> None:  # noqa: F811
    async with reading(world, node) as api_:
        stream = await Stream.open(api_.port, api_.bearer, run="run-zz")

        assert await stream.refusal() == (404, "run_not_found")
        await api_.freed()


async def test_a_run_not_assigned_in_a_log_stream(world, node, clocks) -> None:  # noqa: F811
    queued(world)
    async with reading(world, node) as api_:
        stream = await Stream.open(api_.port, api_.bearer, run="run-q")

        assert stream.status == 200
        said = await stream.message(clocks)
        assert cursorless([said]) == [("source", {"state": following.WAITING})]
        await turns(clocks)
        assert not stream.events and api_.link.calls.issued == 0  # it stays open, and asks nothing
        stream.close()
        await api_.freed()


# --- the log stream: connected, and what is not there --------------------------------------------------


@pytest.mark.parametrize("latest", ["ends_by_the_mark", "a_legacy_epoch_that_ran"])
async def test_a_file_that_does_not_exist_in_a_log_stream(world, node, around, clocks, latest: str) -> None:  # noqa: F811
    async with around() as api_:
        assignment = await the_epoch(world, api_)
        if latest == "a_legacy_epoch_that_ran":
            await ran(api_, assignment, 2)
            ran_as_legacy(node, assignment)
        stream = await Stream.open(api_.port, api_.bearer)

        if latest == "a_legacy_epoch_that_ran":
            found = await whole(stream, clocks)
            assert (cursorless(found.others), found.messages) == ([("error", {"reason": "not_recorded"})], [])
        else:
            [one] = clocks.followers
            await wait_for_event_async(
                lambda: (one._call is not None and one._call.caught_up) or clocks(), what="the follower's wait"
            )
            written_logs(api_, b"at last\n", epoch=2, assignment=assignment)
            await ran(api_, assignment, 2)
            settle(api_, 2, assignment)
            found = await whole(stream, clocks)
            assert (found.data, cursorless(found.others)) == (
                b"at last\n", [("end", {"epoch": 2, "verdict": "succeeded"})]
            )
        await api_.freed()


async def test_an_iteration_missing_before_a_later_one_in_a_log_stream(world, node, around, clocks) -> None:  # noqa: F811
    async with around() as api_:
        assignment = await the_epoch(world, api_)
        written_logs(api_, b"one\n", b"two\n", epoch=2, assignment=assignment)
        await ran(api_, assignment, 2)
        first = min(int(one.name) for one in (api_.run_dir / "iterations").iterdir())
        shutil.rmtree(api_.run_dir / "iterations" / f"{first:04d}")

        found = await whole(await Stream.open(api_.port, api_.bearer), clocks)

        assert cursorless(found.others) == [("error", {"reason": "history_incomplete", "iteration": first})]
        assert not found.messages
        await api_.freed()


# --- the log stream: no welcomed link ------------------------------------------------------------------


@pytest.mark.parametrize("link", ["not_welcomed", "lost_before_the_head"])
async def test_a_node_without_a_welcomed_link_in_a_log_stream(
    world, node, around, clocks, monkeypatch, link: str  # noqa: F811
) -> None:
    async with around() as api_:
        assignment = await the_epoch(world, api_)
        written_logs(api_, b"once back\n", epoch=2, assignment=assignment)
        await ran(api_, assignment, 2)
        settle(api_, 2, assignment)
        if link == "not_welcomed":
            await api_.cut()
            stream = await Stream.open(api_.port, api_.bearer)
        else:
            head = Held(monkeypatch, "head")
            head.arm()
            stream = await Stream.open(api_.port, api_.bearer)
            await head.entered()
            await api_.cut()
            head.release()

        assert stream.status == 200
        assert cursorless([await stream.message(clocks)]) == [OFFLINE]
        await turns(clocks)
        assert not stream.events and not stream.ended  # it stays open
        await api_.welcomed_again()
        found = await whole(stream, clocks)

        assert found.data == b"once back\n"
        assert cursorless(found.others) == [ONLINE, ("end", {"epoch": 2, "verdict": "succeeded"})]
        await api_.freed()


# --- the log stream: failures that pass (E.5, E.2) -----------------------------------------------------


class Held:
    """The worker's followers' `head` or `read` waits in its thread, once after each `arm`, and a `read`
    once it has given `after` data frames."""

    def __init__(self, monkeypatch, method: str, *, after: int = 0) -> None:
        self.waits = 0  # how many times one has begun to
        self._armed = False
        self._open = threading.Event()
        self._frames = 0
        real = getattr(worker_following.Following, method)

        def held(body, *args: Any):
            if self._armed and self._frames >= after:
                self._armed = False
                self.waits += 1
                self._open.wait(wait_bound())
            found = real(body, *args)
            if method == "read" and found:
                self._frames += 1
            return found

        monkeypatch.setattr(worker_following.Following, method, held)

    def arm(self) -> None:
        self._open.clear()
        self._armed = True

    async def entered(self) -> None:
        await wait_for_event_async(lambda: self.waits or None, what="the worker's thread to wait")

    def release(self) -> None:
        self._open.set()


class CallTable:
    """The follower's calls in the order it opened them, the frames handed to the socket for each, and
    what of an earlier one was still in the table or held a place when a later one was opened."""

    def __init__(self, monkeypatch) -> None:
        self.calls: list[calling.Call] = []
        self.early: list[int] = []
        self.unsent: int | None = None  # the call, by its number, whose `open` the writer never takes
        self._handed: list[tuple[calling.Call, str]] = []
        opening, hand, turn = calling.LinkCalls.open, calling.Call.hand, calling.LinkCalls.turn

        def opened_call(service, operation, arguments):
            self.early += [
                number for number, one in enumerate(self.calls)
                if one.service.credit.holds(one.charge) or one in one.service._calls
            ]
            self.calls.append(opening(service, operation, arguments))
            return self.calls[-1]

        def handed(call):
            text = hand(call)
            if text is not None:
                self._handed.append((call, frames.decode_frame(text, sender=frames.CONTROLLER).type))
            return text

        def taken(service):
            if self.unsent is not None and len(self.calls) > self.unsent:
                if not self.calls[self.unsent].given_up:
                    return None  # the only call of the link waits, and so nothing else does
            return turn(service)

        monkeypatch.setattr(calling.LinkCalls, "open", opened_call)
        monkeypatch.setattr(calling.Call, "hand", handed)
        monkeypatch.setattr(calling.LinkCalls, "turn", taken)

    def handed(self, call: calling.Call) -> list[str]:
        return [kind for one, kind in self._handed if one is call and kind != "grant"]


async def cancel_answer_held(api_, clocks, table: CallTable, clock_past_the_limit) -> None:  # noqa: F811
    """Let the call's deadline pass with the worker's answer to its `cancel` kept in transit: the call
    keeps its place, and no other is opened meanwhile."""
    api_.proxy.set_mode("delay", sender=frames.WORKER, match=of_type("error"), seconds=3600)
    made = len(table.calls)
    clock_past_the_limit()
    await wait_for_event_async(lambda: api_.proxy.held() or None, what="the answer to the cancel")
    await turns(clocks)
    assert len(table.calls) == made, "a call was opened before the place of the last one was free"
    given_up = table.calls[-1]
    assert given_up.given_up and given_up.service.credit.holds(given_up.charge)
    api_.proxy.set_mode("pass", sender=frames.WORKER)
    [answer] = api_.proxy.held()
    api_.proxy.release(answer)


FAILURES = {
    # which call of the follower fails, the outcome it has, the frames handed to the socket for it, and what
    # the client is told of the node meanwhile
    "open_not_sent": (1, calling.WORKER_SILENT, [], [OFFLINE, ONLINE]),
    "no_head": (1, calling.WORKER_SILENT, ["open", "cancel"], [OFFLINE, ONLINE]),
    "silent_in_the_body": (0, calling.WORKER_SILENT, ["open", "cancel"], []),
    "busy": (0, "busy", ["open"], []),
    "link_lost": (0, calling.LINK_LOST, ["open"], [OFFLINE, ONLINE]),
}


@pytest.mark.parametrize("failure", list(FAILURES))
async def test_a_failure_that_passes_goes_on_from_the_last_cursor(
    world, node, around, clocks, monkeypatch, failure: str  # noqa: F811
) -> None:
    number, outcome, handed, sources = FAILURES[failure]
    async with around() as api_:
        assignment = await the_epoch(world, api_)
        written_logs(api_, TEXT, b"the last\n", epoch=2, assignment=assignment)
        await ran(api_, assignment, 2)
        settle(api_, 2, assignment)
        table = CallTable(monkeypatch)
        body = Held(monkeypatch, "read", after=2)
        body.arm()
        limit = world.controller.call_limit
        stream = await Stream.open(api_.port, api_.bearer)
        found = [await stream.logged(clocks)]  # the client has a cursor past the start
        await body.entered()  # the worker is inside the body, its credit out

        def too_busy() -> None:  # the step's budget at the worker, half the call limit, is spent
            node.clock.advance(limit / 2)

        def silent() -> None:
            world.controller.clock.advance(limit)

        if failure == "silent_in_the_body":
            await cancel_answer_held(api_, clocks, table, silent)
        elif failure == "busy":
            too_busy()
        elif failure == "link_lost":
            await api_.cut()
        elif failure == "open_not_sent":
            table.unsent = 1
            too_busy()  # the first call ends, and the second one is the one that fails
            await wait_for_event_async(lambda: len(table.calls) == 2 or None, what="the second call")
            silent()
        else:
            head = Held(monkeypatch, "head")
            head.arm()
            too_busy()
            await head.entered()
            await cancel_answer_held(api_, clocks, table, silent)
        while sources and (not found or found[-1].name != "source"):
            found.append(await stream.message(clocks))  # said before anything can come again
        if failure == "link_lost":
            await api_.welcomed_again()
        while (event := await stream.message(clocks)) is not None:
            found.append(event)
        stream.close()
        body.release()
        if failure == "no_head":
            head.release()

        messages = [one for one in found if one.name == "log"]
        assert b"".join(one.bytes for one in messages) == logs_of(api_.run_dir) == TEXT + b"the last\n"
        assert len({one.id for one in messages}) == len(messages)
        others = [one for one in found if one.name != "log"]
        assert cursorless(others) == [*sources, ("end", {"epoch": 2, "verdict": "succeeded"})]
        failed = table.calls[number]
        assert (failed.outcome, table.handed(failed)) == (outcome, handed)
        assert (failed.id is None) is (failure == "open_not_sent")
        assert len(table.calls) == number + 2 and not table.early, "two calls of one stream at a time"
        await api_.freed()  # every place is free and the account is whole


async def test_a_place_that_others_took_meanwhile_is_waited_for(world, node, around, clocks, monkeypatch) -> None:  # noqa: F811
    async with around() as api_:
        assignment = await the_epoch(world, api_)
        written_logs(api_, TEXT, epoch=2, assignment=assignment)
        await ran(api_, assignment, 2)
        settle(api_, 2, assignment)
        body = Held(monkeypatch, "read", after=2)
        body.arm()
        stream = await Stream.open(api_.port, api_.bearer)
        found = [await stream.logged(clocks)]
        await body.entered()
        link = api_.link
        link.credit.places = 0  # as if every one were taken as soon as the follower gave its own up
        node.clock.advance(world.controller.call_limit / 2)
        await wait_for_event_async(lambda: not len(link.service) or clocks(), what="the call to be over")
        await turns(clocks)
        assert not stream.ended

        link.credit.places = 32
        while (event := await stream.message(clocks)) is not None:
            found.append(event)
        stream.close()
        body.release()

        assert b"".join(one.bytes for one in found if one.name == "log") == TEXT
        assert cursorless([found[-1]]) == [("end", {"epoch": 2, "verdict": "succeeded"})]
        await api_.freed()


async def test_a_follower_that_waits_for_growth_is_never_cut(world, node, around, clocks, monkeypatch) -> None:  # noqa: F811
    async with around() as api_:
        assignment = await the_epoch(world, api_)
        engine = engine_of(api_.run_dir, epoch=2, assignment=assignment, events=1, log_bytes=0)
        engine.start()
        number = max(int(one.name) for one in (api_.run_dir / "iterations").iterdir())
        log(api_.run_dir, number).write_bytes(b"before\n")
        table = CallTable(monkeypatch)
        stream = await Stream.open(api_.port, api_.bearer)
        assert (await stream.logged(clocks)).bytes == b"before\n"
        [call] = table.calls
        await wait_for_event_async(lambda: call.caught_up or clocks(), what="the mark")

        for _ in range(5):  # five call limits, in which nothing is logged
            world.controller.clock.advance(world.controller.call_limit)
            await turns(clocks)
        assert (table.calls, call.given_up) == ([call], False)

        with log(api_.run_dir, number).open("ab") as file:
            file.write(b"after\n")
        assert (await stream.logged(clocks)).bytes == b"after\n"
        engine.close()
        stream.close()
        await api_.freed()


@pytest.mark.parametrize("after", ["the_head", "data_that_followed_a_mark"])
def test_a_follower_s_body_is_timed_while_more_is_to_come(after: str) -> None:
    service, clock = link_calls([])
    call = follower(service)
    if after == "data_that_followed_a_mark":
        mark = frames.Frame("mark", {"call": call.id, "cursor": "c", "complete": None})
        call.receive(mark)
        clock.advance(3 * LIMIT)
        assert call.outcome is None
        service.credit.received(call.id)
        call.receive(b"x")

    clock.advance(LIMIT)

    assert call.outcome == calling.WORKER_SILENT


# --- the log stream: any other failure, and the stop ----------------------------------------------------


async def test_any_other_failure_after_the_head_is_the_log_stream_s_last(world, node, clocks) -> None:  # noqa: F811
    async with reading(world, node) as api_:
        engine = engine_of(api_.run_dir, events=1, log_bytes=0)
        engine.start()
        log(api_.run_dir, 1).write_bytes(b"one\ntwo\n")
        stream = await Stream.open(api_.port, api_.bearer)
        assert (await stream.logged(clocks)).bytes == b"one\ntwo\n"
        log(api_.run_dir, 1).write_bytes(b"one\n")

        found = await whole(stream, clocks)

        assert cursorless(found.others) == [("error", {"reason": "history_unreadable"})]
        engine.close()
        await api_.freed()


async def test_a_held_run_under_the_stop_in_a_log_stream(world, node, clocks) -> None:  # noqa: F811
    async with reading(world, node) as api_:
        written_logs(api_, b"held\n")
        await ran(api_)
        settle(api_)
        hold_and_stop(world)

        found = await whole(await Stream.open(api_.port, api_.bearer), clocks)

        assert (found.data, cursorless(found.others)) == (
            b"held\n", [("end", {"epoch": 1, "verdict": "succeeded"})]
        )
        await api_.freed()


# --- the event stream ----------------------------------------------------------------------------------


async def test_no_such_run_in_an_event_stream(world) -> None:  # noqa: F811
    async with served(world) as (port, bearer):
        stream = await Stream.open(port, bearer, of="events", run="run-zz")

        assert await stream.refusal() == (404, "run_not_found")


@pytest.mark.parametrize("link", ["not_welcomed", "lost_while_it_is_open"])
async def test_a_node_without_a_welcomed_link_in_an_event_stream(
    world, node, around, monkeypatch, link: str  # noqa: F811
) -> None:
    """The link that is lost while the stream is open is lost before the head of another read of the run."""
    async with around() as api_:
        await the_epoch(world, api_)
        written(node)
        commit(world, 2, epoch=2)
        if link == "not_welcomed":
            await api_.cut()
        stream = await opened(api_.port, api_.bearer)
        first = await told(stream, 2)
        if link == "lost_while_it_is_open":
            hung, read = silent(api_, monkeypatch, "no_head")
            await wait_for_event_async(lambda: hung.entered or None, what="the read at the worker")
            await api_.cut()
            status, _, said = await read
            assert (status, said["reason"]) == (503, calling.LINK_LOST)
            hung.release()
        commit(world, 1, epoch=2)

        more = await told(stream, 1, stepping(world))

        assert positions(first + more) == [(2, 1), (2, 2), (2, 3)]
        stream.close()
        await wait_for_event_async(lambda: not world.controller.clients.count or None, what="the stream's end")


@pytest.mark.parametrize("missed", ["the_open_not_sent", "no_head"])
async def test_a_worker_that_gives_no_head_in_an_event_stream(world, node, monkeypatch, missed: str) -> None:  # noqa: F811
    """A read of the same run has no head yet, its `open` never handed to the socket or the worker's thread
    hung: the stream opens and goes on while it waits and once it has failed, and asks the worker nothing."""
    commit(world, 2)
    async with reading(world, node) as api_:
        written(node)
        hung, read = silent(api_, monkeypatch, missed)
        await wait_for_event_async(
            lambda: (hung.entered if missed == "no_head" else len(api_.link.service)) or None, what="the call"
        )
        clock, limit = world.controller.clock, world.controller.call_limit
        failing = clock.monotonic() + limit
        issued = 1 if missed == "no_head" else 0

        def the_read_waits() -> None:
            assert (api_.link.calls.issued, len(api_.link.service), read.done()) == (issued, 1, False)

        the_read_waits()
        stream = await opened(api_.port, api_.bearer)
        found = await told(stream, 2)
        the_read_waits()
        commit(world, 1)
        found += await told(stream, 1, stepping(world, until=failing - 1))
        the_read_waits()

        clock.advance(failing - clock.monotonic())
        status, _, said = await read
        assert (status, said["reason"]) == (503, calling.WORKER_SILENT)
        commit(world, 1)
        found += await told(stream, 1, stepping(world))

        assert positions(found) == [(1, 1), (1, 2), (1, 3), (1, 4)]
        assert api_.link.calls.issued == issued
        hung.release()
        stream.close()
        await api_.freed()


async def test_a_held_run_under_the_stop_in_an_event_stream(world) -> None:  # noqa: F811
    commit(world, 2)
    settled(world)
    hold_and_stop(world)
    async with served(world) as (port, bearer):
        stream = await opened(port, bearer)

        found: list[Event] = await told(stream, 3, stepping(world))

        assert positions(found[:2]) == [(1, 1), (1, 2)]
        assert cursorless(found[2:]) == [("end", {"epoch": 1, "verdict": "succeeded"})]
        stream.close()
