"""A delayed trim while acks, appends, scans and connections change around it: the durable watermark is
read again once a new file is in place, a damaged line that this process has never read stops the trim,
a scan sees one whole file after the running step, and a revoked link sends nothing more.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import frames, manifest
from ralphd.dist.worker.records import WorkerRecords
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.counting import passes
from ralphd.testing.distfake.launcher_answers import ScriptedLauncher, reply
from tests.component.distributed.test_dist_worker_buffer_facts import (
    RUN,
    Link,
    backlog,
    event,
    line,
)
from tests.component.distributed.test_dist_worker_trim_pace import (
    FIRST,
    Unsynced,
    buffer_of,
    copying,
    encoded,
    padded,
    settled,
    usual,
)

pytestmark = pytest.mark.component

HELD = 4000  # events at the start, of which a trim to the middle still leaves more than 64 KiB
PIECE = 128 * 1024  # what a trim copies in one step
SCAN_PARTS = 3  # of the steps that a scan is asked for during, so that none of the items runs long
SUCCEEDED = {"epoch": 1, "outcome": "succeeded", "evidence": "child"}


def installs_of(records: WorkerRecords) -> list[int]:
    """How often a trim has put its new file in place, as a list that grows."""
    found: list[int] = []
    install = records._install_trim

    def installing(path, held, job):
        install(path, held, job)
        found.append(1)

    records._install_trim = installing
    return found


def left_over(path: Path) -> list[str]:
    return [one.name for one in path.parent.iterdir() if one.name != path.name]


# ---- the watermark, once a new file is in place --------------------------------------------------------


@pytest.mark.parametrize(
    "installed_by, moved_to, stays_from",
    [("a_step", 3200, 3200), ("an_append", 3900, 3900), ("a_step", 2900, HELD // 2)],
    ids=["past_half_a_step_installs", "past_half_an_append_installs", "short_of_half"],
)
async def test_the_watermark_moved_past_half_of_what_is_left_while_a_trim_copies_brings_a_further_trim(
    tmp_path, installed_by: str, moved_to: int, stays_from: int
) -> None:
    events = usual(HELD)
    records, path = await buffer_of(tmp_path, events, fs=Unsynced())
    installs = installs_of(records)
    await records.move_watermark(RUN, 1, FIRST + HELD // 2)  # this trim ends at the middle
    await copying(records, path)
    assert not installs and path.read_bytes() == encoded(events)
    await records.move_watermark(RUN, 1, FIRST + moved_to)  # and no ack follows
    if installed_by == "an_append":
        job, held = records._trims[str(path)], records._held[str(path)]
        for _ in passes(1000, "one step of the copy is left"):
            if held.gone + held.size - job.at <= PIECE:
                break
            await asyncio.sleep(0)
        assert not installs
        # an event as long as what is left: the append copies all of that, and puts the new file in place
        events.append(padded(FIRST + HELD, PIECE))
        owed = None
        for _ in passes(1000, "the event is buffered"):  # turn after turn, with no step between them
            if not (owed := records._buffer_event(events[-1], owed)):
                break
        assert len(installs) == 1
        # past half of what that trim left, what was appended to it included
        assert len(encoded(events[HELD // 2 : moved_to])) > len(encoded(events[moved_to:]))
    await settled(records)
    assert path.read_bytes() == encoded(events[stays_from:]) and not left_over(path)
    if stays_from > HELD // 2:
        assert len(installs) >= 2, installs
    else:
        assert len(installs) == 1, installs


# ---- a damaged line that this process has never read ---------------------------------------------------


DAMAGE = {
    "not_canonical": lambda seq: line(seq).replace(b"{", b"[", 1),
    "out_of_order": lambda seq: line(seq + 5000),
    "another_run": lambda seq: encoded([event(seq, run="run-2")]),
}


@pytest.mark.parametrize("damage", DAMAGE)
async def test_a_damaged_line_that_was_never_read_stops_the_trim_and_no_outcome_is_sent(
    tmp_path, damage: str
) -> None:
    (tmp_path / "state").mkdir()
    fs = Unsynced()
    records = WorkerRecords(tmp_path / "state", fs=fs)
    await records.bind(manifests.CATALOGUE, 5)
    for number in (1, 2):
        await records.accept(manifests.assignment_frame(number))
    await records.finish("a-2", {**SUCCEEDED, "assignment": "a-2", "final": 0})
    launcher = ScriptedLauncher()
    launcher.answers("run-2", "a-2", reply("exited", outcome="succeeded", evidence="child"))
    link = Link(records)
    link.session.read_launcher = launcher.query
    await link.welcome()
    (report,) = [frame for frame in link.sent if frame["type"] == "finished"]

    events = usual(1000)
    for one in events:  # written by this process, and read by none of its turns
        await records.buffer_event(one)
    path = Path(records._buffer_path(RUN, 1))
    seq = FIRST + 300
    found, wanted = line(seq), DAMAGE[damage](seq)
    whole = path.read_bytes()
    assert len(wanted) == len(found) and whole.count(found) == 1
    damaged = whole.replace(found, wanted)
    path.write_bytes(damaged)
    assert fs.read_of[str(path)] == 0 and not records.found_unreadable()

    await link.handle("event_ack", run=RUN, epoch=1, position=FIRST + 800, generation=5)
    await settled(records)
    assert path.read_bytes() == damaged and not left_over(path)
    assert records.found_unreadable()
    link.sent.clear()
    await link.handle("nack", missing=report["number"])
    await link.session._repeat()
    assert not [frame for frame in link.sent if frame["type"] == "finished"], link.sent

    path.write_bytes(whole)  # the hold was the buffer's
    await link.handle("nack", missing=report["number"])
    assert report in link.sent


# ---- a scan during a trim -------------------------------------------------------------------------------


async def scanned_during(root: Path, events: list[dict], step: int):
    """Trim a buffer of `events` to its last one, and ask for a scan while the `step`th step of that runs.
    The number of steps taken when the scan got the turn, the events it found and the file then; ``None``
    where the trim has no such step."""
    records, path = await buffer_of(root, events, fs=Unsynced())
    advance = records._trim_step
    steps = 0
    asked: list[asyncio.Task] = []

    async def scanned():
        async with records.scan() as scan:
            at = steps
            found = scan.snapshot().buffered[RUN, 1]
            held = path.read_bytes()
            for _ in range(20):
                await asyncio.sleep(0)
            assert steps == at and path.read_bytes() == held  # no step runs while the scan holds the turn
            return at, found, held

    def counted(trimmed, job):
        nonlocal steps
        steps += 1
        if steps == step:  # asked for while this step runs
            asked.append(asyncio.get_running_loop().create_task(scanned()))
        return advance(trimmed, job)

    records._trim_step = counted
    # the first trim ends short of the last event, and further ones follow: so a scan also meets a new
    # file while a trim runs
    await records.move_watermark(RUN, 1, events[-1]["seq"])
    await settled(records)
    if not asked:
        return None
    found = await asked[0]
    assert path.read_bytes() == encoded(events[-1:]) and not left_over(path)
    return found


async def left_by_each_step(root: Path, events: list[dict]) -> list[int]:
    """How many events the file holds after each step of that trim, where no scan is asked for."""
    records, path = await buffer_of(root, events, fs=Unsynced())
    advance = records._trim_step
    left: list[int] = []

    def counted(trimmed, job):
        more = advance(trimmed, job)
        left.append(path.read_bytes().count(b"\n"))
        return more

    records._trim_step = counted
    await records.move_watermark(RUN, 1, events[-1]["seq"])
    await settled(records)
    return left


@pytest.mark.parametrize("part", range(SCAN_PARTS))
async def test_a_scan_asked_for_during_any_step_of_a_trim_gets_the_next_turn_and_sees_one_whole_file(
    tmp_path, part: int
) -> None:
    # fewer and longer events than `HELD`, to the same bytes: a step costs its bytes and its lines
    events = [padded(seq, 1000) for seq in range(FIRST, FIRST + HELD // 4)]
    left = await left_by_each_step(tmp_path / "clean", events)
    assert {len(events), 1} < set(left), left  # the old one, the last one, and one between
    assert left[part::SCAN_PARTS], f"no step of the {len(left)} is left for this part"
    # each part goes on to the step that the trim does not have, and asks during its own and at that one
    for step in passes(100, "a trim that has fewer steps than the scan waits for"):
        if step < len(left) and step % SCAN_PARTS != part:
            continue
        if (during := await scanned_during(tmp_path / str(step), events, step + 1)) is None:
            break
        at, found, held = during
        assert at == step + 1  # it waited for the running step and for no other
        assert encoded(found) == held and found == events[-len(found) :], step  # one file, whole
        assert len(found) == left[step], step  # as that step left it
    assert step == len(left)  # so no step of this part was left out


# ---- a link that is revoked during a trim ----------------------------------------------------------------


@pytest.mark.parametrize("revoked_at", ["rest", "a_send", "a_launcher_query"])
async def test_a_link_that_is_revoked_during_a_trim_sends_no_frame_and_takes_no_number(
    tmp_path, revoked_at: str
) -> None:
    records, path = await backlog(tmp_path, HELD, first=FIRST, fs=Unsynced())
    last = FIRST + HELD - 1
    await records.finish("a-1", {**SUCCEEDED, "assignment": "a-1", "final": last})
    link = Link(records)
    session = link.session
    at_revocation: list[tuple[int, int]] = []  # frames handed over and the last number taken
    armed = False

    def revoke() -> None:
        session.close()
        at_revocation.append((len(link.sent), session._number))

    async def query(run: str, assignment: str) -> dict:
        if not armed:
            raise OSError("the launcher does not answer")  # so the link has its report still to make
        if revoked_at == "a_launcher_query":
            revoke()
        return reply("exited", outcome="succeeded", evidence="child")

    def noted(frame_type: str) -> None:
        if armed and revoked_at == "a_send" and frame_type == "events" and not at_revocation:
            revoke()

    session.read_launcher = query
    link.noted = noted
    await link.welcome()

    await link.handle("event_ack", run=RUN, epoch=1, position=FIRST + HELD // 2, generation=5)
    await copying(records, path)
    armed = True
    if revoked_at == "rest":
        revoke()
    elif revoked_at == "a_launcher_query":
        session.window = 0  # no event goes, so the query comes before any frame
        session.clock.advance(session.retransmit_interval)  # the query that failed is due again
        await session.publish()
    else:
        await link.ack()  # the window opens, and the send of the next event meets the revocation
    assert at_revocation and records._trimming  # the link ended while the trim ran

    session.window = 32
    await link.ack()  # room in the window for all there is
    await session.publish()
    await session.report({"id": 1, "kind": manifest.HISTORY_KIND, "body": {}})
    await session.live({"run": RUN, "epoch": 1, "assignment": "a-1"})
    answer = {"answer": "applied", "result": {}, "source": "live"}
    await session.result("c-1", {"run": RUN, "epoch": 1, "assignment": "a-1"}, answer)
    await session._repeat()
    await session._say_heartbeat()
    assert (len(link.sent), session._number) == at_revocation[0], link.sent[at_revocation[0][0] :]

    await settled(records)
    assert path.read_bytes() == b"".join(line(seq) for seq in range(FIRST + HELD // 2, last + 1))
    assert not left_over(path) and not records.found_unreadable()


async def test_an_assignment_whose_link_is_revoked_before_it_is_accepted_grants_no_launch(tmp_path) -> None:
    records, _ = await backlog(tmp_path, 1)
    link = Link(records)
    granted: list[str] = []
    link.session.launches = SimpleNamespace(grant=granted.append)
    await link.welcome()
    accept = records.accept

    async def accepted_and_revoked(assignment):
        await accept(assignment)
        link.session.close()

    records.accept = accepted_and_revoked
    frame = manifests.assignment_frame(2)
    link.sent.clear()
    number = link.session._number
    await link.session._assigned(
        frames.decode_frame(
            frames.encode_frame("assignment", link=1, attempt=1, number=1, **frame).decode(),
            sender=frames.CONTROLLER,
        )
    )
    assert records.durable_assignment("a-2") is not None and not granted
    assert not link.sent and link.session._number == number
