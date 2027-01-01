"""Every pair of failures over what a worker keeps: an operation of a use of its records fails, then an
operation of the next use of the same files (``ralphd.testing.distfake.pairs``).

Here are the uses and the workers they start from, and the pairs over the records that are replaced
whole. Those over an event buffer are in ``test_dist_worker_fault_pairs_buffer``, ``..._link`` and
``..._hello``.
"""

from __future__ import annotations

import asyncio
import os
from functools import partial

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec, manifest
from ralphd.dist.protocol.durable import UnreadableRecord
from ralphd.dist.worker.records import ScanFailed, WorkerRecords
from ralphd.dist.worker.session import Unacceptable
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.counting import passes, settled
from ralphd.testing.distfake.launcher_answers import ScriptedLauncher, reply
from ralphd.testing.distfake.pairs import PairFilesystem, Use, World, left_wrong, run_pairs
from tests.component.distributed.test_dist_worker_buffer_facts import RUN, Link, event, line
from tests.component.distributed import journalled

pytestmark = pytest.mark.component

ROOT = "/nowhere"  # in memory: what looks past the filesystem seam finds nothing there
STATE = f"{ROOT}/state"
KIND = manifest.HISTORY_KIND
SHOWN = {
    "run": RUN, "epoch": 1, "assignment": "a-1", "kind": "note", "arguments": "{}",
    "principal": {"id": "local", "name": "local"},
}
HELD = 3  # the events of a buffer at the start
LONGER = 5  # of a world for a late trim: more than half goes, and an event stays to be sent


def outcome(assignment: str) -> dict:
    return {"assignment": assignment, "epoch": 1, "outcome": "succeeded", "evidence": "child", "final": 0}


def body(n: int) -> dict:
    return {"run": f"run-{n}", "epoch": 1, "assignment": f"a-{n}", "case": "source_missing"}


# ---- what is said, and what makes it true -----------------------------------------------------------


def last_of(data: bytes | None) -> int:
    """The seq of the last whole line of a buffer's bytes."""
    lines = (data or b"").split(b"\n")[:-1]
    return codec.decode(lines[-1])["seq"] if lines else 0


def buffered(path: str, seq: int, run: str = RUN):
    """The event `seq` is in the buffer, or was trimmed off below what is there."""

    def claim(read) -> bool:
        data = read(path) or b""
        return line(seq, run=run) in data or (last_of(data) > seq and codec.decode(data.split(b"\n")[0])["seq"] > seq)

    return claim


def recorded(path: str, **fields):
    """The record at `path` says at least `fields`."""

    def claim(read) -> bool:
        data = read(path)
        return data is not None and fields.items() <= codec.decode(data).items()

    return claim


def moved(path: str, position: int):
    return lambda read: read(path) is not None and codec.decode(read(path))["position"] >= position


def in_state(path: str, state: str):
    states = ("begin", "done") if state in ("begin", "done") else ("pending", "live", "finished")
    return lambda read: read(path) is not None and codec.decode(read(path))["state"] in states[states.index(state) :]


def told(world: World, frame: dict) -> None:
    """A frame that a link sent."""
    records = world.records
    if frame["type"] == "events":
        path, seq = records._buffer_path(frame["run"], 1), frame["events"][0]["seq"]
        world.say(f"event {seq} sent", buffered(path, seq), path)
    elif frame["type"] == "finished":
        path = records._assignment_path(frame["tuple"]["assignment"])
        # an outcome waits for each buffer that is owed its recovery
        buffers = [one for one in world.fs.files() if one.endswith(".jsonl")]
        world.say("finished sent", in_state(path, "finished"), path, *buffers)


# ---- the uses ---------------------------------------------------------------------------------------


def once(name: str, act, appends: bool = False, reads_back: bool = False):
    """A use that is done once: later attempts of one that succeeded do it again, and it did."""

    async def attempt(world: World) -> None:
        world.of.pop(name, None)
        await act(world)
        world.of[name] = True

    return Use(attempt, lambda world: world.of.get(name, False), appends, reads_back)


async def append(world: World) -> None:
    path = world.records._buffer_path(RUN, 1)
    seq = world.of.setdefault("append", last_of(world.fs.data(path)) + 1)
    await world.records.buffer_event(event(seq))
    world.say(f"event {seq} buffered", buffered(path, seq), path)


async def look_up(world: World) -> None:
    path = world.records._buffer_path(RUN, 1)
    last = world.records.last_buffered(RUN, 1)
    if last is not None:
        world.say(f"event {last['seq']} found last", buffered(path, last["seq"]), path)


def link_of(world: World, window: int) -> Link:
    link = Link(world.records, window=window, sent=lambda _: told(world, link.sent[-1]))
    launcher = ScriptedLauncher()
    launcher.answers("run-2", "a-2", reply("exited", outcome="succeeded", evidence="child"))
    link.session.read_launcher = launcher.query
    return link


# what a session was given, which no attempt changes, and its timer and lock, which none waits for
GIVEN = (
    "store", "launches", "send", "clock", "read_event", "read_launcher", "handled", "history_lost", "over", "_publishing", "_timer",
)


def shown(link: Link) -> list:
    """All that a later use of the link can depend on."""
    session = {name: value for name, value in vars(link.session).items() if name not in GIVEN}
    session["_inbound"] = vars(link.session._inbound)
    # a place in a buffer counts only as long as the facts it was read by are the ones that are held
    held = [id(one) for one in link.session.store._held.values()]
    session["current"] = {key: id(place.of) in held for key, place in link.session._places.items()}
    return [link.sent, link.unacked, session]


async def completed(world: World) -> None:
    """A new process makes the completion durable again before it is reported, as the ingestor does."""
    if world.records.completion_owed("a-2"):
        await world.records.finish("a-2", outcome("a-2"))


async def send(world: World) -> None:
    """A new link sends all there is, the report of the finished run too."""
    await completed(world)
    link = world.of["link"] = link_of(world, 32)
    await link.welcome()


def all_sent(world: World) -> bool:
    link = world.of.get("link")
    if link is None:
        return False
    last = last_of(world.fs.data(world.records._buffer_path(RUN, 1)))
    return (not last or last in link.events()) and any(one["type"] == "finished" for one in link.sent)


async def welcomed(world: World) -> None:
    """The link of the world is there: a new process has a new one."""
    await completed(world)
    if "open" not in world.of:
        link = link_of(world, 32)
        await link.welcome()
        world.of["open"] = link


async def send_on(world: World) -> None:
    """The link that has sent the first event sends the others."""
    await welcomed(world)
    world.of["open"].session.window = 32
    await world.of["open"].session.publish()


def sent_on(world: World) -> bool:
    last = last_of(world.fs.data(world.records._buffer_path(RUN, 1)))
    return "open" in world.of and last in world.of["open"].events()


async def repeat(world: World) -> None:
    """The controller misses the report of the finished run, which goes out again as it was."""
    await welcomed(world)
    link = world.of["open"]
    world.of["repeated"] = False
    before = len(link.sent)
    if number := next((one["number"] for one in link.sent if one["type"] == "finished"), None):
        await link.handle("nack", missing=number)
    else:  # it was held back at the welcome
        await link.session.publish()
    world.of["repeated"] = any(one["type"] == "finished" for one in link.sent[before:])


async def hello(world: World) -> None:
    """What a scan finds, as its `hello` carries it."""
    records = world.records
    async with records.scan() as scan:
        found = scan.snapshot()
    for (run, _), events in found.buffered.items():
        path = records._buffer_path(run, 1)
        world.say(f"{run} advertised to {events[-1]['seq']}", buffered(path, events[-1]["seq"], run), path)
    for one in found.assignments:
        path = records._assignment_path(one["assignment"])
        world.say(f"{one['assignment']} advertised {one['state']}", in_state(path, one["state"]), path)
    for one in found.watermarks:
        path = records._watermark_path(one["run"], one["epoch"])
        world.say(f"watermark {one['position']} advertised", moved(path, one["position"]), path)
    for one in found.commands:
        if one.entry["state"] != "unreadable":  # that says only that its log could not be read
            path = records._command_path(one.entry["command"])
            world.say(f"c-1 advertised {one.entry['state']}", in_state(path, one.entry["state"]), path)
    for one in found.evidence:
        path = records._evidence_path(one["id"])
        world.say(f"evidence {one['id']} advertised", recorded(path, id=one["id"], kind=one["kind"]), path)


def acknowledged(position: int):
    async def act(world: World) -> None:
        records = world.records
        await records.move_watermark(RUN, 1, position, 6)
        path = records._watermark_path(RUN, 1)
        world.say(f"watermark {position} taken", moved(path, position), path)

    return act


async def trim_later(world: World) -> None:
    """A position past more than half of the buffer, taken where the buffer counts as a long one."""
    await acknowledged(LONGER - 1)(world)
    await settled(world.records)


def trimmed_later(world: World) -> bool:
    """What is below the position went, or is less than half of the buffer, as after appends to it."""
    data = world.fs.data(world.records._buffer_path(RUN, 1)) or b""
    lines = data.split(b"\n")[:-1]
    below = sum(len(one) + 1 for one in lines if codec.decode(one)["seq"] < LONGER - 1)
    return bool(lines) and (not below or 2 * below < len(data))


async def append_and_copy(world: World, seq: int) -> None:
    """Append the event `seq`. The trim copies on for it before, which is a step of the trim: a check that
    fails there refuses the append, which changes nothing. Its turns are the append's but for that copying,
    and what runs between them and after them is the trim's."""
    records, path = world.records, world.records._buffer_path(RUN, 1)
    copy, turn = records._copy_for, records._buffer_event

    def copying(*given) -> int:
        world.fs.between(appends=False)
        left = copy(*given)
        world.fs.between(appends=True)
        return left

    def appending(*given) -> int:
        world.fs.between(appends=True)
        left = turn(*given)
        world.fs.between(appends=False)
        return left

    records._copy_for, records._buffer_event = copying, appending
    try:
        await records.buffer_event(event(seq))
    finally:
        del records._copy_for, records._buffer_event
    world.say(f"event {seq} buffered", buffered(path, seq), path)


async def trim_while_appending(world: World) -> None:
    """A position past half of the buffer, taken where it counts as a long one, and events of the same
    run appended between the steps of the trim: one before its first step, one between each two steps of
    its copy."""
    records = world.records
    path = records._buffer_path(RUN, 1)
    world.fs.between(appends=False)
    await acknowledged(LONGER - 1)(world)
    try:
        first, turn = True, passes(1000, "the trim that is appended to has ended")
        while records._trimming:
            next(turn)
            job = records._trims.get(path)
            if first or (job is not None and job.fd is not None):
                seq = last_of(world.fs.data(path)) + 1
                await append_and_copy(world, seq)  # its turns and the steps between them are whole steps
            first = False
            await asyncio.sleep(0)  # the trim takes its step
    finally:
        await settled(records)


async def trim_the_tail(world: World) -> None:
    """The position of the only event of a buffer that counts as a long one."""
    await acknowledged(1)(world)
    await settled(world.records)


def without_a_tail(world: World) -> bool:
    return (world.fs.data(world.records._buffer_path(RUN, 1)) or b"").endswith(b"\n")


async def position(world: World) -> None:
    world.records.watermark(RUN, 1)


async def log(world: World) -> None:
    identity = await world.records.log_evidence(KIND, body(7))
    path = world.records._evidence_path(identity)
    world.say(f"evidence {identity} logged", recorded(path, id=identity, kind=KIND), path)


async def lose(world: World) -> None:
    """The report of a lost history, of which the log holds one however often it was tried."""
    entry = await world.records.log_lost_history(body(8))
    path = world.records._evidence_path(entry["id"])
    world.say(f"loss {entry['id']} logged", recorded(path, id=entry["id"], kind=KIND, acked=False), path)
    directory = os.path.dirname(path)
    held = [codec.decode(world.fs.data(one)) for one in world.fs.files() if os.path.dirname(one) == directory]
    assert [one["id"] for one in held if codec.decode(one["body"].encode()) == body(8)] == [entry["id"]]


async def ack_entry(world: World) -> None:
    await world.records.ack_evidence(1, 6)
    path = world.records._evidence_path(1)
    world.say("evidence 1 acknowledged", recorded(path, acked=True), path)


async def carry(world: World) -> None:
    """The unacknowledged entries, as they are sent on a link."""
    await world.records.settle_evidence()
    for one in world.records.evidence(KIND, settled=True):
        path = world.records._evidence_path(one["id"])
        world.say(f"evidence {one['id']} sent", recorded(path, id=one["id"], kind=KIND), path)


async def find(world: World) -> None:
    identity = world.records.logged_evidence(KIND, body(2))
    path = world.records._evidence_path(2)
    assert identity == 2
    world.say("evidence 2 found", recorded(path, id=2), path)


def move(state: str):
    async def act(world: World) -> None:
        records = world.records
        if state == "pending":
            await records.accept(manifests.assignment_frame(3))
        elif state == "live":
            await records.mark_live("a-3")
        else:
            await records.finish("a-3", outcome("a-3"))
        path = records._assignment_path("a-3")
        world.say(f"a-3 {state}", in_state(path, state), path)

    return act


async def look_up_the_record(world: World) -> None:
    found = world.records.durable_assignment("a-3")
    if found is not None:
        path = world.records._assignment_path("a-3")
        world.say(f"a-3 found {found['state']}", in_state(path, found["state"]), path)


def command(state: str):
    async def act(world: World) -> None:
        records = world.records
        if state == "begin":
            await records.begin_command("c-1", SHOWN)
        else:
            await records.answer_command("c-1", SHOWN, {"answer": "applied", "result": {}, "source": "live"})
        path = records._command_path("c-1")
        world.say(f"c-1 {state}", in_state(path, state), path)

    return act


async def source(world: World) -> None:
    await world.records.record_source(RUN, 1, "8", "42")
    path = world.records._source_path(RUN, 1)
    world.say("source recorded", recorded(path, device="8", inode="42"), path)


async def resume(world: World) -> None:
    if (found := world.records.source(RUN, 1)) is not None:
        path = world.records._source_path(RUN, 1)
        world.say("source found", recorded(path, device=found[0], inode=found[1]), path)


async def start(world: World) -> None:
    """A new process over the same files. One that could not start is started again."""
    try:
        world.restart()
    except OSError:
        world.restart()
        raise


USES = {
    "start": once("started", start),
    "append": once("appended", append, appends=True),
    "look_up": once("looked_up", look_up),
    "send": Use(send, all_sent),
    "send_on": Use(send_on, sent_on),
    "repeat": Use(repeat, lambda world: world.of.get("repeated", False)),
    "hello": once("advertised", hello),
    "trim": once("trimmed", acknowledged(2)),
    # with `TRIM_AT_ONCE` at 0; its steps read the watermark again that it made durable
    "trim_later": Use(trim_later, trimmed_later, reads_back=True),
    "trim_the_tail": Use(trim_the_tail, without_a_tail, reads_back=True),
    "trim_while_appending": Use(trim_while_appending, trimmed_later, appends=True, reads_back=True),
    "watermark": once("moved", acknowledged(5)),
    "position": once("read", position),
    "log": once("logged", log),
    "lose": once("lost", lose),
    "ack_entry": once("entry_acked", ack_entry),
    "carry": once("carried", carry),
    "find": once("found", find),
    "accept": once("accepted", move("pending")),
    "live": once("live", move("live")),
    "finish": once("finished", move("finished")),
    "record": once("record", look_up_the_record),
    "begin": once("begun", command("begin"), reads_back=True),
    "answer": once("answered", command("done"), reads_back=True),
    "source": once("sourced", source),
    "resume": once("resumed", resume),
}


# ---- the worlds -------------------------------------------------------------------------------------


async def base() -> World:
    """A worker with a finished run beside the one that the uses are of; nothing is owed."""
    fs = PairFilesystem(ROOT)
    fs.make_dir(STATE)
    fs.fsync_dir(ROOT)
    records = journalled.opened(WorkerRecords(STATE, fs=fs))
    await records.bind(manifests.CATALOGUE, 5)
    for number in (1, 2):
        await records.accept(manifests.assignment_frame(number))
    await records.finish("a-2", outcome("a-2"))
    return World(records, fs, lambda fs: journalled.opened(WorkerRecords(STATE, fs=fs)), (ScanFailed, Unacceptable), shown={Link: shown})


async def held(count: int = HELD) -> World:
    """A buffer of `count` events, whose facts are held, and a link that sent the first of them and the
    finished run's report."""
    world = await base()
    for seq in range(1, count + 1):
        await world.records.buffer_event(event(seq))
    world.of["open"] = link_of(world, 1)
    await world.of["open"].welcome()
    assert world.of["open"].events() == [1]
    return world


async def torn(count: int = HELD) -> World:
    """The same buffer, ended by half a line of an append that failed."""
    world = await held(count)
    path, fs = world.records._buffer_path(RUN, 1), world.fs
    fs.failing = lambda step, where: (step, where) == ("write", path)
    with pytest.raises(OSError):
        await world.records.buffer_event(event(count + 1))
    fs.failing = lambda step, where: False
    fs.tear(path, line(count + 1)[:40])
    return world


async def started(count: int = HELD) -> World:
    """A new process over that buffer."""
    world = await held(count)
    world.restart()
    return world


async def logged() -> World:
    """Two evidence entries that are not acknowledged."""
    world = await base()
    for n in (1, 2):
        await world.records.log_evidence(KIND, body(n))
    await world.records.settle_evidence()
    return world


async def accepted() -> World:
    world = await base()
    await world.records.accept(manifests.assignment_frame(3))
    return world


async def running() -> World:
    world = await accepted()
    await world.records.mark_live("a-3")
    return world


WORLDS = {
    "base": base, "held": held, "torn": torn, "started": started, "logged": logged, "accepted": accepted,
    "running": running,
    **{f"longer_{make.__name__}": partial(make, LONGER) for make in (held, started, torn)},
    "only_torn": partial(torn, 1),
}


async def another_run(world: World) -> None:
    """What a run whose files are well does meanwhile."""
    records, run = world.records, "run-9"
    last = records.last_buffered(run, 1)
    await records.buffer_event(event((last["seq"] if last else 0) + 1, run=run))


async def every_pair(world: str, first: str, then: str, part: tuple[int, int] = (0, 1)) -> int:
    count = await run_pairs(WORLDS[world], USES[first], USES[then], another_run, part)
    assert count, "no operation of the two uses can fail"
    print(f"{world}: {first}, then {then}, part {part[0] + 1} of {part[1]}: {count} pairs")
    return count


def in_parts(cases: list[tuple[str, ...]], parts: dict[tuple[str, ...], int]) -> list:
    """The parameters of `cases`, each with the part that its item runs. A case named in `parts` has
    that many items, so that none runs long: together they run all its pairs."""
    return [
        pytest.param(*case, (at, of), id="-".join(case) + (f"-{at + 1}of{of}" if of > 1 else ""))
        for case in cases
        for of in [parts.get(case, 1)]
        for at in range(of)
    ]


# ---- the pairs over what is replaced whole ------------------------------------------------------------

RECORDS = {  # what the uses rest on -> (the workers they start from, the uses)
    "watermark": (("base", "held"), ("watermark", "position", "hello", "trim")),
    "evidence": (("logged",), ("log", "lose", "ack_entry", "carry", "find", "hello")),
    "assignment": (("accepted", "running"), ("live", "finish", "record", "hello")),
    "first_assignment": (("base",), ("accept", "record", "hello")),
    "command": (("base",), ("begin", "answer", "hello")),
    "source": (("base",), ("source", "resume", "hello")),
}


@pytest.mark.parametrize(
    ("world", "name", "first"),
    [
        (world, name, first)
        for name, (worlds, uses) in RECORDS.items()
        for world in worlds
        for first in ("start", *uses)
    ],
)
async def test_no_pair_of_failures_makes_a_worker_rest_on_a_record_it_did_not_recover(
    world: str, name: str, first: str
) -> None:
    for then in RECORDS[name][1]:
        if (first, then) != ("finish", "live"):  # a finished record never moves back
            await every_pair(world, first, then)


# ---- the judge ----------------------------------------------------------------------------------------


async def forgets(world: World) -> None:
    """An append that a failed one before it does not concern."""
    records, path = world.records, world.records._buffer_path(RUN, 1)
    seq = world.of.setdefault("append", last_of(world.fs.data(path)) + 1)
    facts = records._held.get(path)
    try:
        await records.buffer_event(event(seq))
    except (OSError, UnreadableRecord):
        if facts is not None:
            records._held[path] = facts
        raise
    world.say(f"event {seq} buffered", buffered(path, seq), path)


async def trusts_its_memory(world: World) -> None:
    """A look-up that says what memory holds, whatever failed."""
    path = world.records._buffer_path(RUN, 1)
    world.say(f"event {HELD} found last", buffered(path, HELD), path)


async def sends_first(world: World) -> None:
    """The event is said to be buffered before it is."""
    path = world.records._buffer_path(RUN, 1)
    world.say(f"event {HELD + 1} buffered", buffered(path, HELD + 1), path)
    await append(world)


async def tries_again(world: World) -> None:
    """An append that recovers from a failure and goes on in the same attempt."""
    try:
        await append(world)
    except (OSError, UnreadableRecord):
        await append(world)


async def rewrites(world: World) -> None:
    """A buffer that is cut short before the append that then fails."""
    path = world.records._buffer_path(RUN, 1)
    before = world.fs.data(path)
    world.of.setdefault("append", last_of(before) + 1)
    world.fs._at(path).data = before[:-1]
    await append(world)
    world.fs._at(path).data = before + world.fs.data(path)[len(before) - 1 :]


def cut(world: World, lines: int) -> None:
    """Take the torn tail of the buffer off, and `lines` whole ones before it."""
    path = world.records._buffer_path(RUN, 1)
    data = world.fs.data(path)
    for _ in range(lines + 1):
        data = data[: data.rfind(b"\n") + 1]
        kept, data = data, data[:-1]
    world.fs._at(path).data = kept


def refused_too_late(step: str, of: str):
    """An append that is written, durably, before its check of the file, or of the directory `of`: that
    is refused as it must be, and all is owed, but the event is there already. It is the one that the next
    attempt would write."""

    async def attempt(world: World) -> None:
        records, fs = world.records, world.fs
        path = records._buffer_path(RUN, 1)
        checked = path if of == "file" else os.path.join(STATE, of).rstrip("/")
        try:
            await append(world)
            if step == "read":
                fs.close_read(fs.open_read(path)[0])
            elif step == "sync":
                records._sync_file(path)
            elif step == "sync_of_directory":
                fs.fsync_dir(checked)
            elif step == "list":
                fs.list_dir(checked)
            else:
                fs.lstat(checked)
        except OSError as exc:
            records._buffer_unreadable(path)
            raise UnreadableRecord(path, "cannot_read") from exc

    return attempt


async def writes_before_it_looks(world: World) -> None:
    """An append whose bytes are in the file, and not synced, when the look for the file refuses it."""
    records, fs = world.records, world.fs
    path = records._buffer_path(RUN, 1)
    seq = world.of.setdefault("append", last_of(fs.data(path)) + 1)
    if last_of(fs.data(path)) < seq and path in records._held:
        with records._owing(path):
            fd = fs.open_append(path)
            try:
                fs.write(fd, line(seq))
                fs.lstat(path)
            finally:
                fs.close(fd)
    await append(world)


def synced_elsewhere(of: str, directory: bool):
    """An append whose bytes are in the file, and not durable, when the sync of something that they do not
    need refuses it: of the directory `of` below the root, or of the record of the assignment `of`."""

    async def attempt(world: World) -> None:
        records, fs = world.records, world.fs
        path = records._buffer_path(RUN, 1)
        other = os.path.normpath(os.path.join(ROOT, of)) if directory else records._assignment_path(of)
        seq = world.of.setdefault("append", last_of(fs.data(path)) + 1)
        if last_of(fs.data(path)) < seq and path in records._held:
            with records._owing(path):
                opened = None if directory else fs.open_append(other)
                fd = fs.open_append(path)
                try:
                    fs.write(fd, line(seq))
                    if opened is None:
                        fs.fsync_dir(other)
                    else:
                        fs.fsync(opened)
                finally:
                    fs.close(fd)
                    if opened is not None:
                        fs.close(opened)
        await append(world)

    return attempt


async def writes_after_it_was_refused(world: World) -> None:
    """An append that is refused, and whose event comes into the file all the same."""
    path = world.records._buffer_path(RUN, 1)
    try:
        await append(world)
    except (OSError, UnreadableRecord):
        if last_of(world.fs.data(path)) == HELD:
            world.fs.tear(path, line(HELD + 1))
        raise


async def moves_before_it_reads(world: World) -> None:
    """A watermark that is moved, durably, before the reading of what it was refuses that."""
    path = world.records._watermark_path(RUN, 1)
    await acknowledged(5)(world)
    world.fs.close_read(world.fs.open_read(path)[0])


async def drops_a_line(world: World) -> None:
    """An append that is refused, and has dropped an event that was there."""
    try:
        await append(world)
    except (OSError, UnreadableRecord):
        cut(world, 1)
        raise


async def tidies(world: World) -> None:
    """A look-up, which appends nothing, that is refused and has dropped the torn last line."""
    try:
        await look_up(world)
    except (OSError, UnreadableRecord):
        cut(world, 0)
        raise


WRONG = {
    "keeps_what_it_held": (forgets, "not read well since it failed", held, True),
    "trusts_its_memory": (trusts_its_memory, "since it failed", held, False),
    "says_it_first": (sends_first, "which is not durable", held, True),
    "tries_again": (tries_again, "by the attempt that failed on it", held, True),
    "changes_the_file": (rewrites, "a file is not as it was", held, True),
    **{
        f"appends_before_the_{step}_of_the_{of.replace('/', '_') or 'state'}": (
            refused_too_late(step, of), f"was changed, and a check of it failed: {said}", held, True
        )
        for step, of, said in (
            ("look", "file", "lstat"),
            ("look", "events", "lstat"),
            ("look", "", "lstat"),
            ("look", "assignments", "lstat"),
            ("list", "events", "list_dir"),
            ("read", "file", "open_read"),
            ("sync", "file", "open_append"),
        )
    },
    "makes_the_file_before_it_looks": (
        refused_too_late("look", "events"), "was changed, and a check of it failed: lstat", base, True
    ),
    "appends_before_a_sync_of_another_directory": (
        refused_too_late("sync_of_directory", "assignments"),
        "was changed, and a check of it failed: fsync_dir", held, True,
    ),
    "writes_before_a_sync_of_another_directory": (
        synced_elsewhere("state/assignments", True), "was changed, and a check of it failed: fsync_dir", held, True
    ),
    "writes_before_a_sync_of_the_state_directory": (
        synced_elsewhere("state", True), "was changed, and a check of it failed: fsync_dir", held, True
    ),
    "writes_before_a_sync_of_the_directory_above_it": (
        synced_elsewhere(".", True), "was changed, and a check of it failed: fsync_dir", held, True
    ),
    "writes_before_a_sync_of_a_record": (
        synced_elsewhere("a-2", False), "was changed, and a check of it failed: fsync'", held, True
    ),
    "writes_before_it_looks": (writes_before_it_looks, "was changed, and a check of it failed: lstat", held, True),
    "writes_after_it_was_refused": (writes_after_it_was_refused, "a check of it failed: lstat", held, True),
    "moves_before_it_reads": (moves_before_it_reads, "was changed, and a check of it failed: open_read", held, False),
    "drops_a_line": (drops_a_line, "a file is not as it was", held, True),
    "drops_the_torn_line_without_an_append": (tidies, "a file is not as it was", torn, False),
}


@pytest.mark.parametrize("name", WRONG)
async def test_the_judge_finds_a_use_that(name: str) -> None:
    attempt, said, make, appends = WRONG[name]
    use = once("wrong", attempt, appends)
    with pytest.raises(AssertionError, match=said):
        await run_pairs(make, use if name != "trusts_its_memory" else USES["append"], use, another_run)


async def test_the_judge_takes_a_torn_line_that_a_refused_append_dropped() -> None:
    world = await torn()
    path = world.records._buffer_path(RUN, 1)
    before = world.fs.files()
    whole = before[path][: before[path].rfind(b"\n") + 1]
    assert whole != before[path]
    # the look for the file, after the torn line was taken off, refuses the append
    world.fs.attempt()
    world.fs.failing = lambda step, where: (step, where) == ("lstat", path)
    with pytest.raises(UnreadableRecord):
        await append(world)
    world.fs.failing = lambda step, where: False
    dropped = world.fs.files()
    assert dropped == {**before, path: whole} and not world.fs.wrong, world.fs.wrong
    world.fs.attempt()
    await append(world)
    done = world.fs.files()
    assert done[path] == whole + line(HELD + 1)
    assert left_wrong(before, dropped, done, appends=True) == []
    assert left_wrong(before, dropped, done, appends=False) == [path]
    shorter = whole[: whole[:-1].rfind(b"\n") + 1]  # an event that was there is gone too
    assert left_wrong(before, {**dropped, path: shorter}, done, appends=True) == [path]
    assert left_wrong(before, {**dropped, path: whole.replace(b'"seq":2', b'"seq":7')}, done, appends=True) == [path]


SYNCED = {  # what a failed sync is of -> the durability of the changed bytes in which it excuses the change
    "the_file": (lambda records, path: path, {False}),  # once durable, a sync of it is one more
    "its_directory": (lambda records, path: os.path.dirname(path), {False, True}),
    # the entries that lead to the file are durable: a sync of these adds nothing
    "the_state_directory": (lambda records, path: STATE, set()),
    "the_directory_above_it": (lambda records, path: ROOT, set()),
    "another_directory": (lambda records, path: os.path.join(STATE, "assignments"), set()),
    "a_record": (lambda records, path: records._assignment_path("a-2"), set()),
    "the_buffer_of_another_run": (lambda records, path: records._buffer_path("run-9", 1), set()),
}


def refused_by_a_sync(fs: PairFilesystem, path: str, synced: str, durable: bool, before: bool = False) -> list[str]:
    """What the judge finds wrong of an append to `path` that a failed sync of `synced` refuses, after a sync
    of the bytes if `durable`, and after one of `synced` that succeeded if `before`."""
    directory = fs._files[synced] is None
    opened = None if directory else fs.open_append(synced)

    def sync() -> None:
        fs.fsync_dir(synced) if directory else fs.fsync(opened)

    fs.attempt(appends=True)
    fd = fs.open_append(path)
    fs.write(fd, line(HELD + 1))
    if durable:
        fs.fsync(fd)
    if before:
        sync()
    step = "fsync_dir" if directory else "fsync"
    fs.failing = lambda done, where: (done, where) == (step, synced)
    with pytest.raises(OSError):
        sync()
    fs.over()
    assert fs.wrong in ([], [f"{os.path.relpath(path, ROOT)} was changed, and a check of it failed: {step}"])
    return fs.wrong


@pytest.mark.parametrize("durable", [False, True], ids=["not_durable", "durable"])
@pytest.mark.parametrize("name", SYNCED)
async def test_the_judge_excuses_a_changed_buffer_only_by_a_sync_that_it_needs(name: str, durable: bool) -> None:
    of, excuses = SYNCED[name]
    world = await held()
    path = world.records._buffer_path(RUN, 1)
    await another_run(world)
    wrong = refused_by_a_sync(world.fs, path, of(world.records, path), durable)
    # the name is durable since the first event, and so are the bytes once they are synced
    assert (world.fs.durable(path) == world.fs.data(path)) is durable
    assert bool(wrong) is (durable not in excuses)


# the directories whose entry that leads to the buffer is not durable
PENDING = {"root": (ROOT,), "state": (STATE,), "both": (ROOT, STATE)}


@pytest.mark.parametrize("synced", [False, True], ids=["bytes_not_synced", "bytes_synced"])
@pytest.mark.parametrize("of", [ROOT, STATE, f"{STATE}/assignments"], ids=["root", "state", "assignments"])
@pytest.mark.parametrize("pending", PENDING)
async def test_the_judge_excuses_a_sync_above_only_where_its_own_entry_is_owed(
    pending: str, of: str, synced: bool
) -> None:
    for again in (False, True):  # once that sync succeeded, the same one again is not needed
        world = await held()
        path = world.records._buffer_path(RUN, 1)
        for directory in PENDING[pending]:
            del world.fs._kept[directory]["state" if directory == ROOT else "events"]
        assert world.fs.durable(path) is None
        wrong = refused_by_a_sync(world.fs, path, of, synced, before=again)
        assert bool(wrong) is (again or of not in PENDING[pending]), (again, wrong)
