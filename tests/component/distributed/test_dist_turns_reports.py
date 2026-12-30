"""`finished` and `live` wait neither for event acks nor for room in the event window, and after a
`welcome` the reports take turns with the events of other runs (PRD C.2). On a welcomed link a run
whose history is lost, whose source is unreadable or for which the launcher answers with an error loses
its own turn only (PRD C.4): the worker's real records, session and reader of sources.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec, engine_records, frames
from ralphd.dist.worker.ingest import read_event
from ralphd.dist.worker.records import WorkerRecords
from ralphd.dist.worker.session import Session
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.counting import passes
from ralphd.testing.distfake.launcher_answers import reply

pytestmark = pytest.mark.component

FINISHED = 200  # runs that ended and have only their report to send
BACKLOG = 300  # events of the live run, more than the reports
REFUSED = 20  # ended runs for which the launcher refuses each query


class Worker:
    """A welcomed link whose events are read back from real source files under the run root. Its link
    acks arrive only for a test that says `prompt`, each while the pass that sent the frame still runs,
    as for a pass that the ingestor makes."""

    def __init__(self, root: Path) -> None:
        (root / "state").mkdir()
        self.root = root / "runs"
        self.records = WorkerRecords(root / "state")
        self.prompt = False
        self.sent: list[dict] = []
        self.log: list[tuple[str, str]] = []  # frames and launcher queries, in order: what, and whose
        self.refused: set[str] = set()  # runs for which the launcher answers with an error
        self.after_report = None
        self.while_asked = None  # called while a launcher query is open
        self.frames: dict[int, str] = {}  # event frames that are not acked: the run of each, by number
        self.acks: list[asyncio.Task] = []
        self.buffered: dict[str, int] = {}
        self.session = Session(
            store=self.records, launches=None, send=self.send, node="node-a", identity="inst-a",
            clock=FakeClock(), retransmit_interval=5, read_launcher=self.query,
            read_event=lambda event: read_event(os.path.join(self.root, event["run"]), event),
        )

    async def handle(self, frame_type: str, **fields) -> None:
        await self.session.handle(frames.encode_frame(frame_type, link=1, attempt=1, **fields).decode())

    async def welcome(self) -> None:
        await self.handle(
            "welcome", version=frames.PROTOCOL_VERSION, catalogue=manifests.CATALOGUE, generation=5, positions=[]
        )

    async def send(self, message: str) -> None:
        frame = codec.decode(message)
        self.sent.append(frame)
        if frame["type"] == "events":
            self.frames[frame["number"]] = frame["run"]
        whose = frame["tuple"]["assignment"] if frame["type"] == "finished" else frame.get("run", "")
        self.log.append((frame["type"], whose))
        if self.prompt and "number" in frame:
            dispositions = [{"number": frame["number"], "disposition": "applied"}]
            self.acks.append(asyncio.ensure_future(self.handle("link_ack", dispositions=dispositions)))
            await asyncio.sleep(0)  # the ack takes its frame out of the window
        if frame["type"] == "finished" and self.after_report is not None:
            await self.after_report()

    async def query(self, run: str, assignment: str) -> dict:
        self.log.append(("query", assignment))
        if run in self.refused:
            return {"ok": False, "reason": "unknown_run"}
        if self.while_asked is not None:
            await self.while_asked()
        return reply("exited", outcome="succeeded", evidence="child")

    async def ack(self, most: int = 1) -> None:
        """A link ack of the `most` oldest event frames that have none. The pass that waits for the
        launcher holds the session's lock, so the handler takes them out of the window and then waits."""
        numbers = sorted(self.frames)[:most]
        for number in numbers:
            del self.frames[number]
        dispositions = [{"number": number, "disposition": "applied"} for number in numbers]
        if dispositions:
            self.acks.append(asyncio.ensure_future(self.handle("link_ack", dispositions=dispositions)))
            await asyncio.sleep(0)

    async def assign(self, n: int) -> str:
        await self.records.accept(manifests.assignment_frame(n))
        return f"run-{n}"

    async def buffer(self, run: str, events: int = 1) -> None:
        """`events` more lines in the run's source, and the record of each."""
        path = Path(engine_records.source_path(self.root / run, 1))
        path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(events):
            seq = self.buffered[run] = self.buffered.get(run, 0) + 1
            line = codec.canonical_dumps({"n": seq}) + b"\n"
            with path.open("ab") as source:
                start = source.tell()
                source.write(line)
            found = path.stat()
            await self.records.buffer_event({
                "run": run, "epoch": 1, "seq": seq, "device": str(found.st_dev), "inode": str(found.st_ino),
                "start": start, "end": start + len(line), "sha256": hashlib.sha256(line).hexdigest(),
                "chain": "0" * 64,
            })

    async def finish(self, n: int) -> str:
        done = {"epoch": 1, "outcome": "succeeded", "evidence": "child", "final": self.buffered.get(f"run-{n}", 0)}
        await self.records.finish(f"a-{n}", {"assignment": f"a-{n}", **done})
        return f"a-{n}"

    async def drained(self) -> None:
        """One `publish`, then until no query of the launcher is open and nothing that an ack or an
        answer started still runs."""
        await self.session.publish()
        await self.idle()

    async def idle(self) -> None:
        for _ in passes(2000, "no query open and no publish left"):
            running = [*self.acks, *self.session._again]
            if self.session._asking is not None:
                running.append(self.session._asking[1])
            if not running:
                return
            self.acks.clear()
            await asyncio.gather(*running)
            await asyncio.sleep(0)  # a task that has ended leaves the session's set

    def events(self, run: str) -> list[int]:
        return [one["events"][0]["seq"] for one in self.sent if one["type"] == "events" and one["run"] == run]

    def reported(self) -> list[str]:
        return [one["tuple"]["assignment"] for one in self.sent if one["type"] == "finished"]


@pytest.fixture
async def worker(tmp_path) -> Worker:
    found = Worker(tmp_path)
    await found.records.bind(manifests.CATALOGUE, 5)
    return found


@pytest.mark.parametrize("when", ["before_the_welcome", "once_the_window_is_full"])
async def test_reports_are_sent_past_a_full_window_whose_events_are_not_acked(worker, when: str) -> None:
    long, ended, started = [await worker.assign(n) for n in (1, 2, 3)]
    await worker.buffer(long, 100)
    record = next(one for one in worker.records.assignments() if one["run"] == started)

    async def news() -> None:
        await worker.finish(2)
        await worker.session.live(await worker.records.mark_live(record["assignment"]))

    if when == "before_the_welcome":
        await news()
        await worker.welcome()
    else:
        await worker.welcome()
        assert worker.events(long) == list(range(1, 33)), "the window is full"
        await news()
        await worker.session.publish()

    assert worker.events(long) == list(range(1, 33)), "no event ack came, nor a link ack"
    assert worker.reported() == ["a-2"]
    assert [one["run"] for one in worker.sent if one["type"] == "live"] == [started]


async def many_finished(worker: Worker, finished: int = FINISHED) -> str:
    """`finished` runs that ended and one live one, whose name is returned."""
    for n in range(1, finished + 1):
        await worker.assign(n)
        await worker.finish(n)
    return await worker.assign(finished + 1)


def between_reports(log: list[tuple[str, str]], what: str) -> list[int]:
    """How many `events` frames were sent between each `what` of the log and the next."""
    at = [index for index, (kind, _) in enumerate(log) if kind == what]
    return [sum(kind == "events" for kind, _ in log[a:b]) for a, b in zip(at, at[1:])]


async def test_reports_take_turns_with_a_backlog(worker, monkeypatch) -> None:
    monkeypatch.setattr(os, "fsync", lambda fd: None)  # hundreds of records are set up: durability is not asked
    live = await many_finished(worker)
    await worker.buffer(live, BACKLOG)
    worker.prompt = True  # the window has room at every turn
    await worker.welcome()
    await worker.drained()

    assert worker.events(live) == list(range(1, BACKLOG + 1)) and len(set(worker.reported())) == FINISHED
    assert between_reports(worker.log, "finished") == [1] * (FINISHED - 1), "one turn of the run, one report"


async def test_an_event_that_waits_is_sent_before_the_next_report(worker, monkeypatch) -> None:
    """The live run's events arrive one by one, one while each report is handed over."""
    monkeypatch.setattr(os, "fsync", lambda fd: None)
    live = await many_finished(worker)
    await worker.buffer(live)
    worker.after_report = lambda: worker.buffer(live)
    worker.prompt = True
    await worker.welcome()
    await worker.drained()

    assert len(worker.reported()) == FINISHED and worker.events(live) == list(range(1, FINISHED + 2))
    assert between_reports(worker.log, "finished") == [1] * (FINISHED - 1)


async def test_a_query_that_is_refused_is_followed_by_the_runs_turn_too(worker, monkeypatch) -> None:
    monkeypatch.setattr(os, "fsync", lambda fd: None)
    live = await many_finished(worker, REFUSED)
    await worker.buffer(live, 2 * REFUSED)
    worker.refused = {f"run-{n}" for n in range(1, REFUSED + 1)}
    worker.prompt = True
    await worker.welcome()
    await worker.drained()

    assert not worker.reported() and worker.events(live) == list(range(1, 2 * REFUSED + 1))
    assert between_reports(worker.log, "query")[: REFUSED - 1] == [1] * (REFUSED - 1)


async def test_between_two_reports_each_run_with_an_event_to_send_gets_a_frame(worker) -> None:
    """Three live runs with backlogs beside ended runs, some of which have events still to send: their
    reports do not go behind their last event before the other runs have had their turns."""
    events = {await worker.assign(n): count for n, count in zip(range(1, 7), (40, 40, 40, 1, 2, 5))}
    for run, count in events.items():
        await worker.buffer(run, count)
    for n in range(4, 27):  # three with events, twenty with none
        if n > 6:
            await worker.assign(n)
        await worker.finish(n)
    worker.prompt = True
    await worker.welcome()
    await worker.drained()

    left, since, reports = dict(events), set(), 0
    for frame in worker.sent:
        if frame["type"] == "events":
            left[frame["run"]] -= 1
            since.add(frame["run"])
        elif frame["type"] == "finished":
            waiting = {run for run, count in left.items() if count} - since
            assert not reports or not waiting, f"report {reports + 1} goes while {waiting} had no frame"
            since, reports = set(), reports + 1
    assert reports == 23 and not any(left.values())


async def test_room_that_opens_while_the_launcher_is_asked_goes_to_the_waiting_event_first(
    worker, monkeypatch
) -> None:
    """The window fills, one more report goes, and one link ack comes while the next one's query is open."""
    monkeypatch.setattr(os, "fsync", lambda fd: None)
    live = await many_finished(worker)
    await worker.buffer(live, 40)
    opened: list[int] = []

    async def one_slot() -> None:
        if len(worker.frames) == 32 and worker.log[-2][0] == "finished" and not opened:
            opened.append(len(worker.log))
            await worker.ack()

    worker.while_asked = one_slot
    await worker.welcome()
    await worker.drained()

    before, after = worker.log[: opened[0]], worker.log[opened[0]:]
    assert before[-1][0] == "query" and after[0] == ("events", live), after[:3]
    assert after[1] == ("finished", before[-1][1]), "then the report, with the answer it has"
    asked = [whose for kind, whose in worker.log if kind == "query"]
    assert len(asked) == len(set(asked)) == len(worker.reported()) == FINISHED
    assert worker.events(live) == list(range(1, 34)), "one slot, one event"


async def test_a_window_that_only_queries_make_room_in_still_gives_each_run_its_frame(
    worker, monkeypatch
) -> None:
    """Every link ack comes while a query is open. Two live runs with backlogs, and ended runs with
    none, one or three events, whose own reports were asked for with the window full."""
    monkeypatch.setattr(os, "fsync", lambda fd: None)
    left = {}
    for n in range(1, 63):
        run = await worker.assign(n)
        left[run] = 90 if n < 3 else (0, 1, 3)[n % 3]
        await worker.buffer(run, left[run])
        if n > 2:
            await worker.finish(n)
    room: dict[int, int] = {}  # what the window had left as each frame went, by its place in `sent`
    hand_over = worker.session.send

    async def send(message: str) -> None:
        room[len(worker.sent)] = 32 - len(worker.frames)
        await hand_over(message)

    worker.session.send = send
    worker.while_asked = lambda: worker.ack(3)
    await worker.welcome()
    await worker.drained()
    for _ in range(100):  # what no query makes room for any more
        if not worker.frames:
            break
        await worker.ack(32)
        await worker.drained()

    since, reports = set(), 0
    for place, frame in enumerate(worker.sent):
        if frame["type"] == "events":
            left[frame["run"]] -= 1
            since.add(frame["run"])
        elif frame["type"] == "finished":
            waiting = {run for run, count in left.items() if count} - since
            assert not (reports and room[place] and waiting), f"report {reports + 1} goes before {waiting}"
            since, reports = set(), reports + 1
    asked = [whose for kind, whose in worker.log if kind == "query"]
    assert reports == len(asked) == len(set(asked)) == 60 and not any(left.values())


async def test_a_run_whose_window_opens_while_its_report_is_asked_for_sends_its_events_first(worker) -> None:
    run, other = [await worker.assign(n) for n in (1, 2)]
    await worker.buffer(run, 40)
    for n in (1, 2):
        await worker.finish(n)
    worker.refused = {other}  # and keeps no answer of its own
    worker.while_asked = lambda: worker.ack(32)
    await worker.welcome()
    await worker.drained()

    kinds = [kind for kind, whose in worker.log if whose in (run, "a-1")]
    assert kinds == ["events"] * 32 + ["query"] + ["events"] * 8 + ["finished"]


async def test_an_answer_is_not_used_once_the_report_is_withheld(worker) -> None:
    """A slot opens during the query, and the turn it goes to meets a damaged assignment record: the
    report that has its answer stays back too, and goes once the record reads well again."""
    _, live, _ = [await worker.assign(n) for n in (1, 2, 3)]
    await worker.finish(3)
    await worker.welcome()
    assert worker.reported() == ["a-3"], "a report that the next one takes turns after"
    worker.log.clear()
    record = Path(worker.records._assignment_path("a-2"))
    good = record.read_bytes()
    await worker.finish(1)

    async def event_and_damage() -> None:
        await worker.buffer(live)
        record.write_bytes(b"{")

    worker.while_asked = event_and_damage
    await worker.session.publish()
    assert worker.log == [("query", "a-1")], "neither the event nor the outcome"

    record.write_bytes(good)
    worker.while_asked = None
    await worker.session.publish()
    assert worker.events(live) == [1] and worker.reported() == ["a-3", "a-1"]


async def sick_beside_healthy(worker: Worker) -> tuple[str, str]:
    """Two runs with three events each, both ended."""
    sick, well = [await worker.assign(n) for n in (1, 2)]
    for n, run in enumerate((sick, well), 1):
        await worker.buffer(run, 3)
        await worker.finish(n)
    return sick, well


def evidence(worker: Worker) -> list[tuple[str, str]]:
    return [(one["body"]["run"], one["body"]["case"]) for one in worker.sent if one["type"] == "evidence"]


async def test_a_run_whose_history_is_lost_loses_only_its_own_turn(worker) -> None:
    await worker.welcome()
    sick, well = await sick_beside_healthy(worker)
    os.remove(engine_records.source_path(worker.root / sick, 1))

    await worker.session.publish()

    assert worker.events(sick) == [] and evidence(worker) == [(sick, "source_missing")]
    assert worker.events(well) == [1, 2, 3] and "a-2" in worker.reported()


async def test_a_run_whose_source_is_unreadable_loses_only_its_own_turn(worker) -> None:
    await worker.welcome()
    sick, well = await sick_beside_healthy(worker)
    source = Path(engine_records.source_path(worker.root / sick, 1))
    source.unlink()
    source.mkdir()  # it can be opened and not read, whoever the user is

    await worker.session.publish()

    assert worker.events(sick) == [] and [run for run, _ in evidence(worker)] == [sick]
    assert worker.events(well) == [1, 2, 3] and "a-2" in worker.reported()


async def test_a_run_for_which_the_launcher_answers_with_an_error_loses_only_its_own_turn(worker) -> None:
    await worker.welcome()
    sick, well = await sick_beside_healthy(worker)
    worker.refused = {sick}

    await worker.session.publish()

    assert ("query", "a-1") in worker.log, "the launcher was asked, and refused"
    assert worker.reported() == ["a-2"]
    assert worker.events(sick) == worker.events(well) == [1, 2, 3]
