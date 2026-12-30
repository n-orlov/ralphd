"""One run's new history holds no other run back (PRD C.3): in a look the runs take turns, at most 32
buffered events each, a run that becomes ready joins the next round, and what is buffered is sent
before the look ends. A completion tuple is written only once the whole history is buffered.

The worker is that of ``test_dist_worker_looks``: the one `serve_forever` wires, on a fake clock.
"""

from __future__ import annotations

import asyncio
import os
import weakref
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import engine_records, frames
from ralphd.dist.protocol.durable import Filesystem, read_record
from ralphd.dist.worker import ingest
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.counting import passes
from ralphd.testing.distfake.launcher_answers import reply
from tests.component.distributed.test_dist_worker_looks import BACKOFF, Wired

pytestmark = pytest.mark.component

TURN = 32  # the most events of one run at one turn, while another waits
LONG = 200
MANY = 1000


@pytest.fixture
async def wired(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "fsync", lambda fd: None)  # thousands of records: durability is not asked
    found = Wired(tmp_path, monkeypatch)
    found.acks = set()
    yield found
    for task in found.acks:
        task.cancel()
    await found.stop()


async def say(wired: Wired, frame_type: str, **fields) -> None:
    """A frame of the controller, with no wait for a look that is under way."""
    await wired.session.handle(
        frames.encode_frame(frame_type, link=1, attempt=wired.records.attempt(), **fields).decode()
    )


def prompt_acks(wired: Wired) -> None:
    """Every numbered frame has its link ack at once, so the window never stays full."""

    async def sent(frame: dict) -> None:
        if "number" in frame:
            task = asyncio.ensure_future(
                say(wired, "link_ack", dispositions=[{"number": frame["number"], "disposition": "applied"}])
            )
            wired.acks.add(task)
            task.add_done_callback(wired.acks.discard)

    wired.on_send = sent


class Appends:
    """The events that the ingestor buffers, in order, with what a test does after some of them."""

    def __init__(self, wired: Wired, monkeypatch: pytest.MonkeyPatch) -> None:
        self.wired = wired
        self.done: list[tuple[str, int]] = []  # run, seq
        self.sent_at: list[tuple[str, int]] = []  # frame type and run, at `len(done)`
        self.at: dict[tuple[str, int], object] = {}  # run, seq -> what is awaited once it is buffered
        self.records = wired.records
        append = wired.records.buffer_event

        async def buffer_event(event, **asked) -> bool:
            found = await append(event, **asked)
            if found is not False:  # false: nothing was appended
                key = event["run"], event["seq"]
                self.done.append(key)
                if (step := self.at.pop(key, None)) is not None:
                    await step()
            return found

        monkeypatch.setattr(wired.records, "buffer_event", buffer_event)

    def count(self, run: str) -> int:
        return sum(1 for one, _ in self.done if one == run)

    def longest(self, run: str, start: int, stop: int) -> int:
        """The most events of `run` buffered one after another among those from `start` to `stop`."""
        longest = now = 0
        for one, _ in self.done[start:stop]:
            now = now + 1 if one == run else 0
            longest = max(longest, now)
        return longest

    def last(self, run: str) -> int:
        """The place of the last event of `run`."""
        return max(place for place, (one, _) in enumerate(self.done) if one == run)


async def engine(wired: Wired, n: int, events: int, *, exits: bool = True, hold_at: int | None = None) -> None:
    """An accepted assignment of run `n` and its engine, with nothing of it ingested."""
    await wired.records.accept(manifests.assignment_frame(n))
    wired.engine(n, events, hold_at=hold_at)
    for _ in passes(events + 100, f"the engine of run-{n} is done or holds"):
        if not wired.engines[n].step():
            break
    if exits:
        wired.exits(n)


async def look(wired: Wired) -> None:
    wired.ingestor.wake()
    await wired.idle()


def finals(wired: Wired) -> dict[str, int]:
    found = {}
    for frame in wired.of("finished"):
        assert frame["run"] not in found, "one report on one link"
        found[frame["run"]] = frame["tuple"]["final"]
    return found


async def test_short_runs_of_before_and_of_the_middle_of_a_look_take_turns_with_a_long_one(
    wired, monkeypatch
) -> None:
    await wired.open()
    await wired.serve()
    await wired.link()
    prompt_acks(wired)
    for n, events in ((9, MANY), (3, 5), (7, 5)):  # run 9 is first in the order of the records
        await engine(wired, n, events)
    appends = Appends(wired, monkeypatch)
    at: dict[str, int] = {}

    async def another_appears() -> None:
        """An assignment that the link brings while the look is in the long run."""
        wired.engine(1, 5)
        wired.exits(1)
        at["appeared"] = len(appends.done)
        wired.number += 1
        await say(wired, "assignment", number=wired.number, **manifests.assignment_frame(1))

    appends.at["run-9", 300] = another_appears
    sent: dict[tuple[str, str], int] = {}
    ack = wired.on_send

    async def noted(frame: dict) -> None:
        run = frame.get("run")
        sent.setdefault((frame["type"], run), appends.count("run-9"))
        await ack(frame)

    wired.on_send = noted
    looks = wired.ingestor.looks
    await look(wired)

    assert [appends.count(f"run-{n}") for n in (9, 3, 7, 1)] == [MANY, 5, 5, 5]
    # before the look: each short run is buffered whole before the long one has a second turn
    assert appends.longest("run-9", 0, appends.last("run-3")) <= TURN
    assert appends.longest("run-9", 0, appends.last("run-7")) <= TURN
    assert max(appends.last("run-3"), appends.last("run-7")) < TURN + 10
    # in the middle: the new one joins the next round, in this look
    assert at["appeared"] == 310
    assert appends.last("run-1") < 310 + TURN + 5
    assert wired.ingestor.looks <= looks + 2  # the look itself, and the one the assignment asked for
    # and what is buffered is sent, completion and all, while the long run still has events to come
    for n in (3, 7, 1):
        assert sent["events", f"run-{n}"] < MANY
        assert sent["finished", f"run-{n}"] < MANY
    assert finals(wired) == {"run-9": MANY, "run-3": 5, "run-7": 5, "run-1": 5}


async def test_two_long_runs_take_turns_of_32(wired, monkeypatch) -> None:
    await wired.open()
    await wired.serve()
    for n in (1, 2):
        await engine(wired, n, 3 * TURN + 4)
    appends = Appends(wired, monkeypatch)
    await look(wired)

    runs = [run for run, _ in appends.done]
    first, second = runs[0], runs[TURN]
    turns = [(first, TURN), (second, TURN)] * 3 + [(first, 4), (second, 4)]
    assert runs == [run for run, count in turns for _ in range(count)]


async def test_a_start_that_the_launcher_takes_in_the_middle_of_a_look_joins_the_next_round(
    wired, monkeypatch
) -> None:
    await wired.open()
    await wired.serve()
    await wired.link()
    prompt_acks(wired)
    # accepted on this link, and its start not yet taken: the launcher reads it `none`
    wired.number += 1
    await wired.handle("assignment", number=wired.number, **manifests.assignment_frame(4))
    assert not wired.launcher.started
    await engine(wired, 9, LONG)
    appends = Appends(wired, monkeypatch)

    async def the_start_is_taken() -> None:
        wired.launcher.takes = True
        wired.engine(4, 3)
        wired.exits(4)
        wired.clock.advance(BACKOFF)  # the launch is asked again
        for _ in passes(100, "the launcher took the start"):
            if wired.launcher.started:
                break
            await asyncio.sleep(0)

    appends.at["run-9", 40] = the_start_is_taken
    await look(wired)

    assert wired.launcher.started == ["a-4"]
    assert appends.last("run-4") < LONG  # in this look, not after it
    assert appends.last("run-4") <= 2 * TURN + 3
    assert finals(wired) == {"run-9": LONG, "run-4": 3}


@pytest.mark.parametrize(
    ("how", "turns"),
    [("accepted", 1), ("accepted", 3), ("start_taken", 3)],  # one accepted before has a turn in the first round
    ids=["accepted_after_a_first_turn", "accepted_after_a_later_one", "start_taken"],
)
@pytest.mark.parametrize("waiting", [0, 1], ids=["alone", "beside_another"])
async def test_a_run_that_becomes_ready_while_a_turns_events_are_sent_goes_before_another_turn_of_that_run(
    wired, how: str, turns: int, waiting: int, monkeypatch
) -> None:
    """The turn is over and its publication is not: the next turn is still to be given."""
    await wired.open()
    await wired.serve()
    await wired.link()
    prompt_acks(wired)
    if how == "start_taken":  # accepted before, and read `none` until the launcher has its start
        wired.number += 1
        await wired.handle("assignment", number=wired.number, **manifests.assignment_frame(1))
    for n in (9, 8)[: 1 + waiting]:
        await engine(wired, n, LONG)
    appends = Appends(wired, monkeypatch)
    at: list[int] = []
    tasks: list[asyncio.Task] = []
    publish = wired.ingestor.buffered

    async def published() -> None:
        latest = appends.done[-1][0] if appends.done else None
        if not at and latest == "run-9" and appends.count("run-9") == turns * TURN:
            wired.engine(1, 5)
            wired.exits(1)
            if how == "accepted":
                wired.number += 1
                frame = manifests.assignment_frame(1)
                tasks.append(asyncio.ensure_future(say(wired, "assignment", number=wired.number, **frame)))
            else:
                wired.launcher.takes = True
                wired.clock.advance(BACKOFF)
            at.append(len(appends.done))
            for _ in passes(200, "the run is accepted and its start taken"):
                if wired.records.assignment("a-1") is not None and (how == "accepted" or wired.launcher.started):
                    break
                await asyncio.sleep(0)
            assert len(appends.done) == at[0], "nothing is buffered while a turn's events are sent"
        await publish()

    monkeypatch.setattr(wired.ingestor, "buffered", published)
    await look(wired)
    await asyncio.gather(*tasks)

    assert at, "the run became ready between two turns"
    after = [run for run, _ in appends.done[at[0] :]]
    before_it = after[: after.index("run-1")]
    assert before_it == ["run-8"] * TURN * waiting  # the one that waited, and none of run 9
    assert after[len(before_it) : len(before_it) + 5] == ["run-1"] * 5
    assert finals(wired) == {"run-1": 5, **{f"run-{n}": LONG for n in (9, 8)[: 1 + waiting]}}


@pytest.mark.parametrize("sends", [1, 2, 20, 33, 60, 64, 65, 66, 90, 129])
async def test_wherever_a_look_is_when_a_run_is_accepted_no_other_run_has_two_turns_before_it(
    wired, sends: int, monkeypatch
) -> None:
    """The real assignment comes with the frame of that number that the look has sent."""
    await wired.open()
    await wired.serve()
    await wired.link()
    prompt_acks(wired)
    for n in (9, 8):
        await engine(wired, n, LONG)
    appends = Appends(wired, monkeypatch)
    ack, seen, at = wired.on_send, [], []
    tasks: list[asyncio.Task] = []

    async def noted(frame: dict) -> None:
        await ack(frame)
        seen.append(frame["type"])
        if len(seen) == sends:
            wired.engine(1, 5)
            wired.exits(1)
            wired.number += 1
            tasks.append(
                asyncio.ensure_future(
                    say(wired, "assignment", number=wired.number, **manifests.assignment_frame(1))
                )
            )
            for _ in passes(200, "the run is accepted"):
                if wired.records.assignment("a-1") is not None:
                    break
                await asyncio.sleep(0)
            at.append(len(appends.done))

    wired.on_send = noted
    await look(wired)
    await asyncio.gather(*tasks)

    assert at[0] < 2 * (LONG - TURN), "both long runs still had more than a turn's events to come"
    after = [run for run, _ in appends.done[at[0] :]]
    before_it = after[: after.index("run-1")]
    assert max(before_it.count("run-8"), before_it.count("run-9")) <= TURN
    assert finals(wired) == {"run-1": 5, "run-8": LONG, "run-9": LONG}


async def test_an_engine_that_exits_in_a_long_look_is_completed_before_the_look_ends(
    wired, monkeypatch
) -> None:
    """Nothing tells the worker of an exit: a long look asks the live runs again, as often as
    looks are made."""
    await wired.open()
    await wired.serve()
    await wired.link()
    prompt_acks(wired)
    await engine(wired, 9, 4 * LONG)
    await engine(wired, 2, 8, exits=False, hold_at=3)
    appends = Appends(wired, monkeypatch)

    async def it_ends() -> None:
        wired.engines[2].release()
        wired.exits(2)
        wired.clock.advance(ingest.INGEST_PAUSE)

    appends.at["run-9", 100] = it_ends
    await look(wired)

    assert appends.count("run-2") == 8
    assert appends.last("run-2") < 100 + 3 * TURN + 8
    sent = [frame["run"] for frame in wired.of("finished")]
    assert sent == ["run-2", "run-9"]
    assert finals(wired) == {"run-9": 4 * LONG, "run-2": 8}


class Reads(Filesystem):
    """What is read of each engine's source: up to where, and what its mark covered then."""

    def __init__(self) -> None:
        self.of: dict[str, list[tuple[int, int]]] = {}

    def read_range(self, fd: int, start: int, stop: int) -> bytes:
        found = super().read_range(fd, start, stop)
        path = Path(os.readlink(f"/proc/self/fd/{fd}"))
        run_dir = path.parent.parent
        if str(path) == engine_records.source_path(str(run_dir), 1):
            mark = read_record(engine_records.mark_path(str(run_dir), 1), engine_records.MARK_FIELDS)
            self.of.setdefault(run_dir.name, []).append((start + len(found), mark["length"]))
        return found


def writes(wired: Wired, n: int, events: int) -> None:
    """The live engine of run `n`, past its hold, writes that many events more."""
    wired.engines[n].release()
    before = wired.engines[n].count
    for _ in range(events):
        assert wired.engines[n].step()
    assert wired.engines[n].count == before + events


async def test_what_a_live_run_writes_in_a_long_look_is_committed_before_the_long_run_is_through(
    wired, monkeypatch
) -> None:
    """It is asked again as at a first turn, behind the runs that wait: the launcher, a new mark, and
    nothing past that mark, 32 events at a turn."""
    reads = Reads()
    await wired.open(reads)
    await wired.serve()
    await wired.link()
    prompt_acks(wired)
    await engine(wired, 9, MANY)
    await engine(wired, 2, 500, exits=False, hold_at=3)
    appends = Appends(wired, monkeypatch)
    committed: list[tuple[int, int]] = []  # position of run 2 that is durable at the controller, events of run 9
    ack = wired.on_send

    async def controller(frame: dict) -> None:
        await ack(frame)
        if frame["type"] == "events" and frame["run"] == "run-2":
            position = frame["events"][-1]["seq"]
            await say(wired, "event_ack", run="run-2", epoch=1, position=position, generation=5)
            committed.append((wired.records.watermark("run-2", 1), appends.count("run-9")))

    wired.on_send = controller
    asked: list[int] = []  # events of run 2 buffered when the launcher is asked for it
    wired.launcher.on_query = lambda: (
        asked.append(appends.count("run-2")) if wired.launcher.asked[-1] == "a-2" else None
    )

    async def more() -> None:
        writes(wired, 2, 40)
        wired.clock.advance(ingest.INGEST_PAUSE)

    async def past_the_mark() -> None:
        assert len(asked) == 2, "the mark of the second asking is read"
        writes(wired, 2, 5)

    async def once_more() -> None:
        assert appends.count("run-2") == 43, "what lies past the mark is no part of what was verified"
        wired.clock.advance(ingest.INGEST_PAUSE)

    appends.at["run-9", 100] = more
    appends.at["run-2", 10] = past_the_mark
    appends.at["run-9", 500] = once_more
    looks = wired.ingestor.looks
    await look(wired)

    assert wired.ingestor.looks == looks + 1
    assert asked == [0, 3, 43]  # each a turn of its own, and none between
    assert appends.count("run-2") == 48 and appends.count("run-9") == MANY
    assert appends.longest("run-2", 0, len(appends.done)) == TURN
    first, last = (appends.done.index(("run-2", seq)) for seq in (4, 43))
    assert first < 3 + 100 + TURN  # in the round after it wrote them
    assert appends.longest("run-9", first, last) == TURN  # and run 9 has its turn between
    # committed, and not only buffered, while run 9 still has events to come
    assert [position for position, _ in committed] == list(range(1, 49))
    assert dict(committed)[43] < 500 and dict(committed)[48] < 500 + 3 * TURN
    assert reads.of["run-2"] and all(stop <= mark for stop, mark in reads.of["run-2"])


@pytest.mark.parametrize("named", [False, True], ids=["asked_again", "and_named_meanwhile"])
async def test_a_look_beside_engines_that_go_on_writing_ends_with_the_other_run(
    wired, named: bool, monkeypatch
) -> None:
    """Runs that are only asked again keep no look going, though each always has more than one turn's."""
    await wired.open()
    await wired.serve()
    await engine(wired, 9, LONG)
    for n in (2, 3):
        await engine(wired, n, 2000, exits=False, hold_at=40)
    appends = Appends(wired, monkeypatch)
    append, ended = wired.records.buffer_event, []

    async def buffer_event(event, **asked) -> bool:
        found = await append(event, **asked)
        n = int(event["run"][4:])
        if n != 9 and not ended and wired.engines[n].count < 1000:  # and past that the look has not ended
            writes(wired, n, 1)
            wired.clock.advance(ingest.INGEST_PAUSE)
        return found

    monkeypatch.setattr(wired.records, "buffer_event", buffer_event)
    ingested = wired.ingestor.ingest

    async def one_look() -> bool:
        again = await ingested()
        ended.append(len(appends.done))
        return again

    monkeypatch.setattr(wired.ingestor, "ingest", one_look)

    async def answered() -> None:
        for n in (2, 3):
            wired.ingestor.wake(f"a-{n}")

    if named:  # as by a command that is answered, once both had a whole first history
        appends.at["run-9", 70] = answered
    await look(wired)

    assert appends.count("run-9") == LONG
    assert min(appends.count("run-2"), appends.count("run-3")) > 40, "both were asked again"
    assert appends.done[ended[0] - 1] == ("run-9", LONG), "the look ended with the turn of its last run"
    # and what they had left waits for no interval
    for n in (2, 3):
        assert appends.count(f"run-{n}") == wired.engines[n].count < 1000


async def test_what_a_live_run_wrote_in_a_look_holds_no_other_live_run_back(wired, monkeypatch) -> None:
    """The long new history is that of a run which was only asked again."""
    await wired.open()
    await wired.serve()
    await engine(wired, 9, 100)
    for n in (2, 3):
        await engine(wired, n, 2000, exits=False, hold_at=3)
    appends = Appends(wired, monkeypatch)

    async def much() -> None:
        writes(wired, 2, 600)
        wired.clock.advance(ingest.INGEST_PAUSE)

    async def little() -> None:
        assert appends.count("run-9") == 100
        writes(wired, 3, 5)
        wired.clock.advance(ingest.INGEST_PAUSE)

    appends.at["run-9", 40] = much
    appends.at["run-2", 200] = little
    await look(wired)

    assert appends.count("run-2") == 603 and appends.count("run-3") == 8
    assert appends.done.index(("run-3", 8)) < appends.done.index(("run-2", 200 + 3 * TURN))


async def test_a_runs_events_are_sent_before_the_next_runs_turn(wired, monkeypatch) -> None:
    """With no acknowledgement to make the link send by itself."""
    await wired.open()
    await wired.serve()
    await wired.link()
    for n in (1, 2):
        await engine(wired, n, 3)
    appends = Appends(wired, monkeypatch)
    order: list[object] = []

    async def noted(frame: dict) -> None:
        if frame["type"] == "events":
            order.append((frame["run"], len(appends.done)))

    wired.on_send = noted
    await look(wired)

    # all three of a run are buffered before the first is sent, and nothing of the other yet
    assert order == [("run-1", 3)] * 3 + [("run-2", 6)] * 3


# ---- the tuple ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("mark", ["with_the_final_mark", "without_it"])
async def test_an_exited_history_of_several_turns_gets_one_tuple_once_it_is_whole(
    wired, mark: str, monkeypatch
) -> None:
    await wired.open()
    await wired.serve()
    await wired.link()
    prompt_acks(wired)
    for n in (1, 2):
        await engine(wired, n, 100)
        if mark == "without_it":
            wired.launcher.readings[f"a-{n}"]["mark"] = None
    appends = Appends(wired, monkeypatch)
    written: list[tuple[str, int, int]] = []  # assignment, events buffered then, final
    finish = wired.records.finish

    async def noted(assignment: str, completion) -> dict:
        written.append((assignment, appends.count("run-" + assignment[2:]), completion["final"]))
        return await finish(assignment, completion)

    monkeypatch.setattr(wired.records, "finish", noted)
    await look(wired)
    await look(wired)

    assert sorted(written) == [("a-1", 100, 100), ("a-2", 100, 100)]
    assert finals(wired) == {"run-1": 100, "run-2": 100}


@pytest.mark.parametrize("mark", ["with_the_final_mark", "without_it"])
@pytest.mark.parametrize("turns", [1, 2], ids=["after_one_turn", "after_two"])
async def test_a_crash_between_two_turns_leaves_no_tuple_and_the_next_process_one(
    wired, mark: str, turns: int, monkeypatch
) -> None:
    await wired.open()
    await wired.serve()
    for n in (1, 2):
        await engine(wired, n, 100)
        if mark == "without_it":
            wired.launcher.readings[f"a-{n}"]["mark"] = None
    appends = Appends(wired, monkeypatch)
    dead = asyncio.Event()

    async def dies() -> None:
        dead.set()
        await asyncio.Event().wait()  # nothing more of this process happens

    async def the_last_of_the_turn() -> None:
        # the other run has had its turns but one: the next event is the first of its turn
        other = next(run for run in ("run-1", "run-2") if run != appends.done[0][0])
        appends.at[other, turns * TURN] = dies

    appends.at["run-1", turns * TURN - 1] = the_last_of_the_turn
    wired.ingestor.wake()
    for _ in passes(20_000, "the process died between two turns"):
        if dead.is_set():
            break
        await asyncio.sleep(0)
    await wired.stop()

    records = await wired.open()
    assert [records.buffer(f"run-{n}", 1)[-1]["seq"] for n in (1, 2)] == [turns * TURN] * 2
    for n in (1, 2):
        assert records.assignment(f"a-{n}")["completion"] is None
    await wired.serve()
    await wired.link()

    assert [wired.record(n)["completion"]["final"] for n in (1, 2)] == [100, 100]
    assert finals(wired) == {"run-1": 100, "run-2": 100}


class Full(Filesystem):
    """A disk that lets nothing be written while `full`."""

    full = False

    def write(self, fd: int, data: bytes) -> None:
        if self.full:
            raise OSError(28, "no space left")
        super().write(fd, data)


async def test_an_append_that_fails_between_two_turns_costs_the_run_its_turn(wired, monkeypatch) -> None:
    disk = Full()
    await wired.open(disk)
    await wired.serve()
    await wired.link()
    prompt_acks(wired)
    for n in (1, 2):
        await engine(wired, n, 100)
    appends = Appends(wired, monkeypatch)
    failed: list[str] = []
    append = wired.records.buffer_event

    async def fails_once(event, **asked) -> bool:
        if event["run"] == "run-1" and event["seq"] == TURN + 1 and not failed:
            failed.append(event["run"])
            disk.full = True
            try:
                return await append(event, **asked)
            finally:
                disk.full = False
        return await append(event, **asked)

    monkeypatch.setattr(wired.records, "buffer_event", fails_once)
    await look(wired)

    assert failed and (appends.count("run-1"), appends.count("run-2")) == (TURN, 100)
    assert wired.record(1)["completion"] is None and finals(wired) == {"run-2": 100}
    await wired.interval()

    assert appends.count("run-1") == 100
    assert finals(wired) == {"run-1": 100, "run-2": 100}


async def test_a_buffer_that_moved_between_two_turns_has_the_run_verified_anew(wired, monkeypatch) -> None:
    """The rest of what was verified does not follow what is buffered: it is dropped."""
    await wired.open()
    await wired.serve()
    await wired.link()
    prompt_acks(wired)
    for n in (1, 2):
        await engine(wired, n, 100)
    verified: dict[str, list] = {}
    reads: list[str] = []
    read = ingest.read_history

    def noted(run_dir, run, epoch, **asked):
        events, identity = read(run_dir, run, epoch, **asked)
        reads.append(run)
        verified.setdefault(run, [dict(event) for event in events])
        return events, identity

    monkeypatch.setattr(ingest, "read_history", noted)
    another_writer = wired.records.buffer_event  # not counted as the ingestor's
    appends = Appends(wired, monkeypatch)

    async def in_the_other_runs_turn() -> None:
        await another_writer(dict(verified["run-1"][TURN]))

    appends.at["run-2", TURN] = in_the_other_runs_turn
    await look(wired)
    await wired.interval()

    assert reads.count("run-1") >= 2
    assert finals(wired) == {"run-1": 100, "run-2": 100}
    assert [event["seq"] for event in wired.records.buffer("run-1", 1)] == list(range(1, 101))


async def test_no_tuple_counts_short_of_the_verified_history(wired, monkeypatch) -> None:
    """The last event is taken as appended and is not there: `final` would be one too few."""
    await wired.open()
    await wired.serve()
    await wired.link()
    prompt_acks(wired)
    await engine(wired, 1, 40)
    append, lied = wired.records.buffer_event, []

    async def one_lie(event, **asked) -> bool:
        if event["seq"] == 40 and not lied:
            lied.append(True)
            return True
        return await append(event, **asked)

    monkeypatch.setattr(wired.records, "buffer_event", one_lie)
    await look(wired)

    assert lied and wired.record(1)["completion"]["final"] == 40
    assert finals(wired) == {"run-1": 40}


# ---- a run that loses its own turn -------------------------------------------------------------------


class Unopened(Filesystem):
    """A disk that cannot open the source of `run`."""

    def __init__(self, run: str) -> None:
        self.run = run

    def open_read(self, path: str):
        if f"{os.sep}{self.run}{os.sep}" in path and path.endswith(".jsonl"):
            raise OSError(5, "input/output error")
        return super().open_read(path)


@pytest.mark.parametrize("trouble", ["history_lost", "source_unreadable", "launcher_error"])
async def test_a_run_in_trouble_loses_its_own_turn_only(wired, trouble: str, monkeypatch) -> None:
    await wired.open(Unopened("run-9") if trouble == "source_unreadable" else Filesystem())
    await wired.serve()
    await wired.link()
    prompt_acks(wired)
    await engine(wired, 9, 50)  # first in the order of the records
    await engine(wired, 2, 50)
    if trouble == "history_lost":
        os.unlink(engine_records.source_path(wired.runs / "run-9", 1))
    elif trouble == "launcher_error":
        wired.launcher.readings["a-9"] = {"ok": False, "reason": "io_error"}
    appends = Appends(wired, monkeypatch)
    ack, reported_at = wired.on_send, []

    async def noted(frame: dict) -> None:
        if frame["type"] == "evidence":
            reported_at.append(appends.count("run-2"))
        await ack(frame)

    wired.on_send = noted
    looks = wired.ingestor.looks
    await look(wired)

    assert wired.ingestor.looks == looks + 1
    assert reported_at == ([] if trouble == "launcher_error" else [0])  # not held back until the end
    assert wired.record(2)["completion"]["final"] == 50 and finals(wired) == {"run-2": 50}
    assert wired.record(9)["completion"] is None
    cases = [frame["body"]["case"] for frame in wired.of("evidence")]
    expected = {"history_lost": ["source_missing"], "source_unreadable": ["unreadable"], "launcher_error": []}
    assert cases == expected[trouble]
    if trouble == "launcher_error":  # and is asked again by the next look
        wired.launcher.readings["a-9"] = reply("exited", outcome="succeeded", evidence="child")
        await wired.interval()
        assert finals(wired) == {"run-2": 50, "run-9": 50}


async def test_a_report_acknowledged_while_another_is_sent_is_not_sent(wired) -> None:
    records = await wired.open()
    await wired.serve()
    for n in (1, 2):
        await records.log_lost_history({"run": f"run-{n}", "epoch": 1, "assignment": f"a-{n}", "case": "unreadable"})
    other = records.evidence()[1]["id"]

    async def acked(frame: dict) -> None:
        if frame["type"] == "evidence":
            await records.ack_evidence(other, 5)

    wired.on_send = acked
    await wired.link()
    await wired.idle()

    assert [frame["id"] for frame in wired.of("evidence")] == [records.evidence()[0]["id"]]


# ---- what is held ------------------------------------------------------------------------------------


class Verified(dict):
    """A verified event's record, which a test can tell is still held."""


async def test_the_verified_events_are_held_only_until_they_are_buffered(wired, monkeypatch) -> None:
    await wired.open()
    await wired.serve()
    for n in (1, 2):
        await engine(wired, n, 100)
    held: list[weakref.ref] = []
    read = ingest.read_history

    def watched(*args, **asked):
        events, identity = read(*args, **asked)
        found = [Verified(event) for event in events]
        held.extend(map(weakref.ref, found))
        return found, identity

    monkeypatch.setattr(ingest, "read_history", watched)
    appends = Appends(wired, monkeypatch)
    alive: list[tuple[int, int]] = []  # buffered by then, and still held

    async def counted() -> None:
        alive.append((len(appends.done), sum(one() is not None for one in held)))

    for run in ("run-1", "run-2"):
        for seq in (TURN + 1, 3 * TURN):
            appends.at[run, seq] = counted
    await look(wired)

    assert len(held) == 200 and len(alive) == 4
    for buffered, still in alive:
        assert still <= 200 - buffered + 1  # the one in hand
    assert not [one for one in held if one() is not None]
