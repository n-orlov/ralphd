"""The one write of a refusal and what follows from it (PRD P.7.1, P.7.2, D.1), at the worker.

A verdict, an abort, a stop and the installation's retirement are each taken by one atomic write in the
authority directory; so is the assignment of a later epoch, which owes the epoch below it a stop. The
worker is killed after every step of each of these and loses power inside the write: before the write the
refusal is not received and is given again, after it no permit of the named assignment counts and the stop
is owed. No process of the product keeps an authority directory yet: here the worker's records do.
"""

from __future__ import annotations

import asyncio
import errno
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import authority_dir
from ralphd.dist.protocol.authority_dir import AuthorityDir
from ralphd.dist.worker.commands import Commands
from ralphd.dist.worker.launch import Launches
from ralphd.dist.worker.records import ScanFailed, WorkerRecords
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.faults import FaultingFilesystem
from ralphd.testing.distfake.fs import PowerLossFilesystem
from tests.component.distributed import journalled
from tests.component.distributed import test_permit as permits
from tests.component.distributed.test_dist_worker_pace import syncs_not_made
from tests.event_wait import wait_for_event_async

pytestmark = pytest.mark.component

RUN = "run-1"
ID = "a-1"
OTHER = ("run-2", "a-2")  # of the second assignment, which a retirement names too
NEXT = "a-3"  # of the second epoch of the first run
STOP_TIMEOUT = 30.0
NAMES = {"run": RUN, "epoch": 1, "assignment": ID}
BINDING = {**NAMES, "kind": "abort", "arguments": "{}", "principal": None}
STOPS = [NAMES, {"run": OTHER[0], "epoch": 1, "assignment": OTHER[1]}]


@pytest.fixture(autouse=True)
def unsynced(monkeypatch: pytest.MonkeyPatch) -> None:
    """A power loss is the filesystem's to bring about, from what was asked to be synced: nothing here needs
    the disk's own sync, which the kills at every step would wait for a thousand times."""
    syncs_not_made(monkeypatch)


class Killed(BaseException):
    """The process is gone."""


class Dying(FaultingFilesystem, PowerLossFilesystem):
    """Takes `steps` more steps and then none, and keeps what a power loss leaves."""

    def die_after(self, steps: int) -> None:
        del self.tried[:]

        def dead(step: str, path: str) -> bool:
            if len(self.tried) > steps:
                raise Killed
            return False

        self.failing = dead

    def live(self) -> None:
        self.failing = lambda step, path: False


class Launcher:
    """A launcher as the worker's requests see it: it notes each and says it sent the signal. A `restart`
    is a new incarnation, which has had nothing."""

    def __init__(self) -> None:
        self.had: list[dict] = []
        self.effects: list[str] = []  # of the replies to come, before it says ``signalled``

    async def request(self, message: Mapping[str, Any]) -> Any:
        self.had.append(dict(message))
        effect = self.effects.pop(0) if self.effects else "signalled"
        return {"ok": True, "state": "live", "reason": None, "effect": effect, "acting": None}

    def restart(self) -> None:
        del self.had[:]

    def told(self) -> list[tuple[str, str, str]]:
        return [(one["verb"], one["assignment"], one["command"]) for one in self.had]


class Node:
    """A worker with two accepted assignments, a permit asked of each, and a launcher."""

    def __init__(self, tmp_path: Path) -> None:
        tmp_path.mkdir(exist_ok=True)
        (tmp_path / "state").mkdir(mode=0o700)
        (tmp_path / "runs").mkdir(mode=0o700)
        self.tmp_path = tmp_path
        self.fs = Dying(tmp_path)
        self.authority = AuthorityDir(tmp_path / "runs", fs=self.fs)
        self.clock = FakeClock()
        self.launcher = Launcher()
        self.restart()

    def restart(self) -> None:
        """A new process over the same files."""
        self.records = journalled.opened(
            WorkerRecords(self.tmp_path / "state", fs=self.fs, authority=self.authority)
        )
        self.launches = Launches(
            store=self.records, request=self.launcher.request, clock=self.clock, delay=float,
            start_request=self._send, look_again=STOP_TIMEOUT,
        )

    async def _send(self, request: dict) -> None:
        pass

    async def accept(self) -> Node:
        await self.records.bind(manifests.CATALOGUE, 5)
        for run, assignment, number in ((RUN, ID, 1), (*OTHER, 2)):
            await self.records.accept(manifests.assignment_frame(number))
            assert await self.records.number_request(run, assignment)
        return self

    def held(self, call: Callable[[authority_dir.Held], Any]) -> Any:
        with self.authority.locked() as held:
            return call(held)

    def bar(self, run: str, assignment: str) -> str | None:
        return self.held(lambda held: held.bar(run, 1, assignment))

    def permit(self, run: str, assignment: str) -> tuple[str, str | None]:
        record = self.authority.read(authority_dir.PERMIT, assignment=assignment)
        return record["state"], record["reason"]

    async def owed(self) -> list[str]:
        return [stop.assignment for stop in await self.records.owed_stops()]


async def node_of(tmp_path: Path) -> Node:
    return await Node(tmp_path).accept()


# ---- the five writes ---------------------------------------------------------------------------------


class Case:
    def __init__(
        self,
        give: Callable[[Node], Awaitable[Any]],
        taken: Callable[[Node], bool],
        named: tuple[tuple[str, str], ...],
        reason: str,
        bar: str,
    ) -> None:
        self.give, self.taken, self.named, self.reason, self.bar = give, taken, named, reason, bar


def _refused(kind: str) -> Callable[[Node], bool]:
    return lambda node: node.held(lambda held: [one["kind"] for one in held.refusals(RUN, ID)]) == [kind]


FIRST = ((RUN, ID),)
CASES: dict[str, Case] = {
    "verdict": Case(
        lambda node: node.records.refuse("verdict", RUN, 1, ID, "node_lost"),
        _refused("verdict"), FIRST, "node_lost", "refusal",
    ),
    "abort": Case(
        lambda node: node.records.refuse("abort", RUN, 1, ID, "abort", command="c-1", binding=BINDING),
        _refused("abort"), FIRST, "abort", "refusal",
    ),
    "stop": Case(
        lambda node: node.records.refuse("stop", RUN, 1, ID, "copy"),
        _refused("stop"), FIRST, "copy", "refusal",
    ),
    "retirement": Case(
        lambda node: node.records.retire("removed", STOPS),
        lambda node: bool(node.held(lambda held: held.retirements())), (*FIRST, OTHER), "removed", "retirement",
    ),
    "assignment": Case(
        lambda node: node.records.accept(manifests.assignment_frame(1, epoch=2, assignment=NEXT)),
        lambda node: node.authority.read(authority_dir.ASSIGNMENT, run=RUN, assignment=NEXT) is not None,
        FIRST, "superseded", "fence",
    ),
}


async def assert_taken(node: Node, case: Case) -> None:
    """No permit of a named assignment counts, and its stop is owed, sent and then said in its permit."""
    for run, assignment in case.named:
        assert node.bar(run, assignment) == case.bar
        assert await node.records.number_request(run, assignment) is None
    node.launcher.restart()
    assert await node.launches.send_stops()
    assert await node.owed() == [assignment for _, assignment in case.named]
    assert [one["assignment"] for one in node.launcher.had] == [assignment for _, assignment in case.named]
    for run, assignment in case.named:
        assert node.permit(run, assignment) == ("revoked", case.reason)


@pytest.mark.parametrize("names", ["kept", "lost"])
@pytest.mark.parametrize("name", CASES)
async def test_a_kill_at_any_step_leaves_the_refusal_not_received_or_taken_whole(
    tmp_path, name: str, names: str
) -> None:
    case = CASES[name]
    found: list[bool] = []
    for steps in range(1, 400):
        node = await node_of(tmp_path / str(steps))
        node.fs.die_after(steps)
        try:
            await case.give(node)
        except Killed:
            pass
        else:
            break
        node.fs.live()
        if names == "lost":
            node.fs.power_loss()
        node.restart()
        taken = case.taken(node)
        found.append(taken)
        if not taken:  # not received: nothing follows from it, and it is given again
            assert [node.permit(run, assignment) for run, assignment in case.named] == [("asked", None)] * len(
                case.named
            )
            assert await node.owed() == []
            await case.give(node)
            node.fs.power_loss()
            node.restart()
            assert case.taken(node)
        await assert_taken(node, case)
    else:
        pytest.fail("the write never ran to its end")

    assert found == sorted(found) and found[0] is False and found[-1] is True  # one step takes it


# ---- what the one write holds ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "held"),
    [
        ("verdict", {"kind": "verdict", "reason": "node_lost", "owes": "stop"}),
        ("abort", {"kind": "abort", "reason": "abort", "command": "c-1", "binding": BINDING}),
        ("stop", {"kind": "stop", "reason": "copy"}),
    ],
)
async def test_the_one_write_names_the_assignment_and_holds_what_follows(tmp_path, name: str, held: dict) -> None:
    node = await node_of(tmp_path)

    await CASES[name].give(node)

    assert node.held(lambda one: one.refusals(RUN, ID)) == [{**NAMES, **held}]


async def test_the_retirement_is_one_write_with_the_exact_list_of_stops(tmp_path) -> None:
    node = await node_of(tmp_path)

    await CASES["retirement"].give(node)

    assert node.held(lambda held: held.retirements()) == [{"reason": "removed", "stops": STOPS}]


async def test_a_retirement_with_another_list_is_written_beside_the_first_and_both_are_owed(tmp_path) -> None:
    node = await node_of(tmp_path)
    await node.records.retire("removed", STOPS[:1])
    first = Path(node.authority.path_of(authority_dir.RETIREMENT, {}))
    original = first.read_bytes()

    await node.records.retire("removed", STOPS[1:])
    node.restart()

    assert first.read_bytes() == original
    assert await node.owed() == [ID, OTHER[1]]


async def test_a_retirement_given_again_is_taken_beside_one_that_cannot_be_read(tmp_path) -> None:
    node = await node_of(tmp_path)
    await node.records.retire("removed", STOPS[:1])
    first = Path(node.authority.path_of(authority_dir.RETIREMENT, {}))
    first.write_bytes(first.read_bytes()[:-2])
    damaged = first.read_bytes()

    await node.records.retire("removed", STOPS)

    assert first.read_bytes() == damaged
    assert first.with_name("retirement.1.json").exists()
    assert await node.owed() == [ID, OTHER[1]]
    node.restart()
    assert await node.owed() == [ID, OTHER[1]]  # from the one that can be read


async def test_a_verdict_of_a_finished_record_owes_its_report_and_no_stop(tmp_path) -> None:
    node = await node_of(tmp_path)
    await node.records.finish(ID, manifests.completion(1))

    await node.records.refuse("verdict", RUN, 1, ID, "node_lost")

    assert node.held(lambda held: held.refusals(RUN, ID))[0]["owes"] == "finished"
    assert await node.owed() == []
    node.restart()
    assert await node.owed() == []


@pytest.mark.parametrize("step", ["create_temp", "write", "fsync", "rename_new"])
async def test_a_refusal_whose_write_fails_is_not_taken_and_nothing_follows(tmp_path, step: str) -> None:
    node = await node_of(tmp_path)
    place = str(Path(node.authority.path_of(authority_dir.REFUSAL, NAMES)).parent)
    assert await node.owed() == []  # what was stored before is read
    node.fs.failing = lambda tried, path: tried == step and path.startswith(place)

    with pytest.raises(OSError, match=f"no {step}"):
        await node.records.refuse("stop", RUN, 1, ID, "copy")

    assert node.permit(RUN, ID) == ("asked", None)
    node.fs.live()
    assert await node.owed() == []
    await node.records.refuse("stop", RUN, 1, ID, "copy")
    assert await node.owed() == [ID]
    assert node.permit(RUN, ID) == ("revoked", "copy")


@pytest.mark.parametrize("name", ["verdict", "abort", "stop", "retirement"])
async def test_a_refusal_that_stands_though_its_directory_s_sync_failed_is_found_and_followed(
    tmp_path, name: str
) -> None:
    """It is not said to be taken, and nothing rests on it until a look has made it durable. An idle worker
    makes that look itself: the refusal is not given again here."""
    case = CASES[name]
    node = await node_of(tmp_path)
    task = await running(node)
    await wait_for_event_async(lambda: node.records._owed_found or None, what="the first look")
    kind, names = (authority_dir.RETIREMENT, {}) if name == "retirement" else (authority_dir.REFUSAL, NAMES)
    stored = Path(node.authority.path_of(kind, names))
    node.fs.failing = lambda step, path: step == "fsync_dir" and path == str(stored.parent) and stored.exists()

    with pytest.raises(OSError, match="no fsync_dir"):
        await case.give(node)
    await settled(node)
    node.fs.live()
    assert node.launcher.had == []  # a power loss may still take it back
    assert node.permit(RUN, ID) == ("asked", None)
    node.clock.advance(STOP_TIMEOUT)

    await told(node, len(case.named))
    node.fs.power_loss()
    assert case.taken(node)
    assert await node.owed() == [assignment for _, assignment in case.named]
    assert [node.permit(*one) for one in case.named] == [("revoked", case.reason)] * len(case.named)
    await ended(task)


@pytest.mark.parametrize("step", ["create_temp", "write", "fsync", "rename", "fsync_dir"])
async def test_a_revocation_whose_write_fails_is_done_later_and_holds_no_stop_up(tmp_path, step: str) -> None:
    node = await node_of(tmp_path)
    place = str(Path(node.authority.path_of(authority_dir.PERMIT, NAMES)).parent)
    node.fs.failing = lambda tried, path: tried == step and path.startswith(place)

    await node.records.refuse("stop", RUN, 1, ID, "copy")
    assert await node.launches.send_stops()

    assert [one["assignment"] for one in node.launcher.had] == [ID]
    assert node.bar(RUN, ID) == "refusal"
    node.fs.live()
    assert await node.owed() == [ID]
    node.fs.power_loss()
    assert node.permit(RUN, ID) == ("revoked", "copy")


async def test_a_permit_that_cannot_be_read_is_revoked_later_and_holds_no_stop_up(tmp_path) -> None:
    node = await node_of(tmp_path)
    path = node.authority.path_of(authority_dir.PERMIT, NAMES)
    node.fs.failing = lambda step, tried: step == "open_read" and tried == path

    await node.records.refuse("stop", RUN, 1, ID, "copy")
    assert await node.launches.send_stops()

    assert [one["assignment"] for one in node.launcher.had] == [ID]
    node.fs.live()
    assert node.permit(RUN, ID) == ("asked", None)
    assert await node.owed() == [ID]
    assert node.permit(RUN, ID) == ("revoked", "copy")


async def test_a_consumed_permit_stays_consumed_and_the_stop_is_owed(tmp_path) -> None:
    node = await node_of(tmp_path)
    permits.consume(1)(node.authority)

    await node.records.refuse("stop", RUN, 1, ID, "copy")

    assert node.permit(RUN, ID) == ("consumed", None)
    assert await node.owed() == [ID]


# ---- the stop stays owed -----------------------------------------------------------------------------


async def running(node: Node) -> asyncio.Task[None]:
    return asyncio.ensure_future(node.launches.run())


async def told(node: Node, count: int) -> None:
    await wait_for_event_async(lambda: len(node.launcher.had) >= count or None, what=f"{count} requests")


async def ended(task: asyncio.Task[None]) -> None:
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.parametrize("name", ["verdict", "abort", "stop"])
async def test_an_owed_stop_is_sent_again_until_the_record_is_finished(tmp_path, name: str) -> None:
    node = await node_of(tmp_path)
    await node.records.mark_live(ID)
    command = "c-1" if name == "abort" else f"refusal:{ID}"
    task = await running(node)

    await CASES[name].give(node)
    await told(node, 1)
    assert node.launcher.told() == [("stop", ID, command)]

    node.launcher.restart()  # a new incarnation
    node.clock.advance(STOP_TIMEOUT)
    await told(node, 1)
    assert node.launcher.told() == [("stop", ID, command)]

    await ended(task)
    node.restart()  # the worker's
    node.launcher.restart()
    task = await running(node)
    await told(node, 1)
    assert node.launcher.told() == [("stop", ID, command)]

    await node.records.finish(ID, manifests.completion(1))
    node.launcher.restart()
    node.clock.advance(STOP_TIMEOUT)
    assert await node.launches.send_stops()
    assert (node.launcher.had, await node.owed()) == ([], [])
    await ended(task)


async def test_a_launcher_is_not_told_twice_between_two_looks(tmp_path) -> None:
    node = await node_of(tmp_path)
    await node.records.refuse("stop", RUN, 1, ID, "copy")

    for _ in range(3):
        assert await node.launches.send_stops()

    assert node.launcher.told() == [("cancel", ID, f"refusal:{ID}")]


async def test_a_stop_that_did_nothing_at_starting_is_sent_under_a_new_id(tmp_path) -> None:
    node = await node_of(tmp_path)
    await node.records.mark_live(ID)
    node.launcher.effects = ["not_acted", "not_acted"]
    task = await running(node)
    await node.records.refuse("stop", RUN, 1, ID, "copy")
    await told(node, 1)

    for count in (2, 3, 4):
        node.clock.advance(STOP_TIMEOUT)
        await told(node, count)

    first = f"refusal:{ID}"
    assert [one["command"] for one in node.launcher.had] == [first, f"{first}#1", f"{first}#2", f"{first}#2"]
    await ended(task)


async def test_a_stop_the_launcher_did_not_take_is_sent_again(tmp_path) -> None:
    node = await node_of(tmp_path)
    taken = node.launcher.request

    async def down(message: Mapping[str, Any]) -> Any:
        raise OSError(errno.ECONNREFUSED, "no launcher")

    node.launches.request = down
    await node.records.refuse("stop", RUN, 1, ID, "copy")
    assert not await node.launches.send_stops()

    node.launches.request = taken
    assert await node.launches.send_stops()
    assert [one["assignment"] for one in node.launcher.had] == [ID]


async def test_a_refusal_is_taken_and_its_stop_sent_beside_a_record_that_cannot_be_read(tmp_path) -> None:
    node = await node_of(tmp_path)
    path = Path(node.records._assignment_path(ID))
    path.write_bytes(path.read_bytes()[:-2])
    node.restart()

    await node.records.refuse("stop", RUN, 1, ID, "copy")
    assert await node.launches.send_stops()

    assert node.launcher.told() == [("stop", ID, f"refusal:{ID}")]
    assert node.permit(RUN, ID) == ("revoked", "copy")


# what the worker's own record of the lower epoch may be when a new process looks for what is owed, other
# than good: it is not known to be finished
def _unread(node: Node, path: Path) -> None:
    node.fs.failing = lambda step, tried: step == "open_read" and tried == str(path)


UNREADABLE: dict[str, Callable[[Node, Path], Any]] = {
    "read_error": _unread,
    "look_error": lambda node, path: setattr(
        node.fs, "failing", lambda step, tried: step == "lstat" and tried == str(path)
    ),
    "damaged": lambda node, path: path.write_bytes(path.read_bytes()[:-2]),
    "gone": lambda node, path: path.unlink(),
    "no_listing": lambda node, path: setattr(
        node.fs, "failing", lambda step, tried: step == "list_dir" and tried == str(path.parent)
    ),
}


@pytest.mark.parametrize("record", UNREADABLE)
@pytest.mark.parametrize("higher", ["pending", "live", "finished", "never_recorded"])
async def test_a_new_launcher_has_the_stop_of_a_live_lower_epoch_whose_record_cannot_be_read(
    tmp_path, higher: str, record: str
) -> None:
    """The one write of the higher epoch owes it (P.5.4). The record stays so for as long as it lasts, also
    past later looks, and each new launcher has the stop."""
    node = await node_of(tmp_path)
    await node.records.mark_live(ID)
    if higher == "never_recorded":  # killed between the authority write and the worker's record
        records = str(tmp_path / "state" / "assignments")
        node.fs.failing = lambda step, path: step == "create_temp" and path.startswith(records)
        with pytest.raises(OSError, match="no create_temp"):
            await CASES["assignment"].give(node)
        node.fs.live()
    else:
        await CASES["assignment"].give(node)
    if higher == "live":
        await node.records.mark_live(NEXT)
    if higher == "finished":
        await node.records.finish(NEXT, {**manifests.completion(1), "assignment": NEXT, "epoch": 2})
    path = Path(node.records._assignment_path(ID))
    content = path.read_bytes()
    UNREADABLE[record](node, path)
    node.restart()
    task = await running(node)

    await told(node, 1)
    for _ in range(2):
        assert node.launcher.told() == [("stop", ID, f"refusal:{ID}")]
        node.launcher.restart()
        node.clock.advance(STOP_TIMEOUT)
        await told(node, 1)
    assert node.permit(RUN, ID) == ("revoked", "superseded")

    node.fs.live()
    path.write_bytes(content)
    await node.records.finish(ID, manifests.completion(1))
    assert await node.owed() == []
    await ended(task)


@pytest.mark.parametrize("damaged", [ID, NEXT])
async def test_one_damaged_assignment_of_a_run_keeps_no_stop_of_it_from_being_told(tmp_path, damaged: str) -> None:
    """The worker's record of it, which follows from the same write, says its epoch as well."""
    node = await node_of(tmp_path)
    await node.records.mark_live(ID)
    await CASES["assignment"].give(node)
    path = Path(node.authority.path_of(authority_dir.ASSIGNMENT, {"run": RUN, "assignment": damaged}))
    content = path.read_bytes()
    path.write_bytes(content[:-2])
    node.restart()

    assert await node.launches.send_stops()

    assert node.launcher.told() == [("stop", ID, f"refusal:{ID}")]
    assert node.records.owed_unread  # another epoch may be owed one too
    with pytest.raises(ScanFailed, match="not every assignment"):
        node.records.stops_owed(RUN)
    path.write_bytes(content)
    assert await node.owed() == [ID] == node.records.stops_owed(RUN)
    assert not node.records.owed_unread


async def test_a_lock_that_cannot_be_taken_holds_no_known_stop_up(tmp_path) -> None:
    node = await node_of(tmp_path)
    permit = node.authority.path_of(authority_dir.PERMIT, NAMES)
    node.fs.failing = lambda step, path: step == "open_read" and path == permit
    await node.records.refuse("stop", RUN, 1, ID, "copy")  # its permit is still to be revoked
    lock = str(Path(node.authority.path) / authority_dir.LOCK_FILE)
    node.fs.failing = lambda step, path: path == lock

    assert await node.launches.send_stops()

    assert [one["assignment"] for one in node.launcher.had] == [ID]
    assert node.records.owed_unread
    node.fs.live()
    assert await node.owed() == [ID]
    assert node.permit(RUN, ID) == ("revoked", "copy")


async def finish_next(node: Node) -> None:
    """Assign the run's second epoch and finish it, which leaves the first owed its stop."""
    await CASES["assignment"].give(node)
    await node.records.finish(NEXT, {**manifests.completion(1), "assignment": NEXT, "epoch": 2})


OWED: dict[str, Callable[[Node], Awaitable[Any]]] = {
    "refusal": CASES["stop"].give,
    "retirement": lambda node: node.records.retire("removed", STOPS[:1]),
    "lower_epoch": finish_next,
}


async def settled(node: Node) -> None:
    """Until the worker has told a stop or waits for a time to look again: an idle one does neither."""
    await wait_for_event_async(
        lambda: bool(node.launcher.had) or node.clock.next_deadline() is not None or None,
        what="a stop that is told, or a next look",
    )


@pytest.mark.parametrize("name", OWED)
async def test_a_new_process_tells_what_is_owed_whatever_its_first_look_could_not_read(tmp_path, name: str) -> None:
    """Each step of the first look fails until that look is over, and then none does. Nothing else happens
    to the worker: no frame and no refusal wakes it."""
    node = await node_of(tmp_path / "clean")
    await OWED[name](node)
    node.restart()
    del node.fs.tried[:]
    assert await node.owed() == [ID]
    steps = list(dict.fromkeys((step, str(Path(path).relative_to(node.tmp_path))) for step, path in node.fs.tried
                               if path.startswith(str(node.tmp_path))))
    read = {step for step, _ in steps}
    assert {"lstat", "open_read", "list_dir", "fsync_dir"} <= read, steps
    held_up = 0

    for number, (step, place) in enumerate(steps):
        node = await node_of(tmp_path / str(number))
        await OWED[name](node)
        node.restart()
        failing = (step, str(node.tmp_path / place))
        node.fs.failing = lambda tried, path, failing=failing: (tried, path) == failing
        task = await running(node)
        await settled(node)
        node.fs.live()

        if not node.launcher.had:
            held_up += 1
            node.clock.advance(STOP_TIMEOUT)
            await told(node, 1)

        assert node.launcher.told() == [("cancel", ID, f"refusal:{ID}")], failing
        await ended(task)

    assert held_up > 0  # some step kept the first look from finding it


async def test_a_worker_that_read_all_and_is_owed_nothing_does_not_look_again(tmp_path) -> None:
    node = await node_of(tmp_path)

    assert await node.launches.send_stops()

    assert node.clock.next_deadline() is None


@pytest.mark.parametrize("failing", ["the_record_s_write", "the_sync_of_the_stored_name"])
async def test_a_lower_epoch_is_told_its_stop_though_accepting_the_higher_one_failed(tmp_path, failing: str) -> None:
    node = await node_of(tmp_path)
    task = await running(node)
    await wait_for_event_async(lambda: node.records._owed_found or None, what="the first look")
    stored = Path(node.authority.path_of(authority_dir.ASSIGNMENT, {"run": RUN, "assignment": NEXT}))
    fault = {
        "the_record_s_write": ("create_temp", str(tmp_path / "state" / "assignments")),
        "the_sync_of_the_stored_name": ("fsync_dir", str(stored.parent)),
    }[failing]
    node.fs.failing = lambda step, path: step == fault[0] and path.startswith(fault[1]) and stored.exists()

    with pytest.raises(OSError, match=f"no {fault[0]}"):
        await CASES["assignment"].give(node)
    await settled(node)
    node.fs.live()
    node.clock.advance(STOP_TIMEOUT)

    await told(node, 1)
    assert node.launcher.told()[0] == ("cancel", ID, f"refusal:{ID}")
    await ended(task)


async def test_a_refusal_withdraws_the_start(tmp_path) -> None:
    node = await node_of(tmp_path)
    journalled.launch_grant(node.launches, ID)

    await node.records.refuse("stop", RUN, 1, ID, "copy")
    assert await node.launches.send_stops()

    assert ID not in node.launches._authority


async def test_an_abort_is_taken_by_its_one_write_before_the_command_log_s_begin(tmp_path) -> None:
    node = await node_of(tmp_path)

    async def query(run: str, assignment: str) -> Any:
        raise OSError(errno.ECONNREFUSED, "no launcher")

    async def answered(command: str, binding: Mapping[str, Any], reply: Mapping[str, Any]) -> None:
        pass

    commands = Commands(
        store=node.records, run_root=node.tmp_path / "runs", query=query, request=query, clock=node.clock,
        answered=answered,
    )
    del node.fs.ops[:]

    assert await commands.receive("command", "c-1", BINDING, 6) is None
    commands.close()

    written = [op.target for op in node.fs.ops if op.op in ("rename", "rename_new")]
    refusal = node.authority.path_of(authority_dir.REFUSAL, NAMES)
    assert written.index(refusal) < written.index(node.records._command_path("c-1"))
    assert node.held(lambda held: held.refusals(RUN, ID))[0]["binding"] == BINDING
    assert node.permit(RUN, ID) == ("revoked", "abort")


# ---- found without reading all records ---------------------------------------------------------------


async def looked(tmp_path: Path, finished: int) -> tuple[list[int], list[str]]:
    """The reads of assignments, the worker's records and those stored in the authority directory, that a new
    process makes to find what is owed, at its first look and at its next, beside `finished` runs that are
    refused and finished at two epochs each."""
    node = await node_of(tmp_path)
    for number in range(10, 10 + finished):
        for epoch, assignment in ((1, f"a-{number}"), (2, f"b-{number}")):
            frame = manifests.assignment_frame(number, epoch=epoch, assignment=assignment)
            await node.records.accept(frame)
            await node.records.refuse("stop", frame["run"], epoch, assignment, "copy")
            ended = {**manifests.completion(number), "assignment": assignment, "epoch": epoch}
            await node.records.finish(assignment, ended)
    await node.records.refuse("stop", RUN, 1, ID, "copy")
    node.restart()
    places = (str(tmp_path / "state" / "assignments"), str(Path(node.authority.path) / "assignments"))
    reads = []
    for _ in range(2):
        del node.fs.tried[:]
        owed = await node.owed()
        reads.append(sum(step == "open_read" and path.startswith(places) for step, path in node.fs.tried))
    return reads, owed


async def test_what_is_owed_is_found_without_reading_all_records(tmp_path) -> None:
    few = await looked(tmp_path / "few", 2)
    many = await looked(tmp_path / "many", 20)

    # the two are those of the runs with an unfinished record, each of which has one assignment
    assert few == many == ([2, 0], [ID])


# ---- a listing that misses a file --------------------------------------------------------------------


async def test_that_nothing_was_refused_rests_on_durable_directories(tmp_path) -> None:
    node = await node_of(tmp_path)
    node.fs.failing = lambda step, path: step == "fsync_dir" and path == node.authority.path

    assert node.held(lambda held: held.refused()) == ([], [], False)  # it is looked for again

    node.fs.live()
    assert node.held(lambda held: held.refused()) == ([], [], True)


async def test_no_owed_stop_is_dropped_for_a_file_that_a_listing_misses(tmp_path) -> None:
    node = await node_of(tmp_path)
    await node.records.retire("removed", STOPS[:1])
    await node.records.retire("removed", STOPS[1:])  # beside the first: its name is not known
    victim = Path(node.authority.path_of(authority_dir.RETIREMENT, {})).with_name("retirement.1.json")
    assert victim.exists()
    seen = permits.Replacing(node.authority.path, victim)
    node.fs, node.authority = seen, AuthorityDir(node.authority.run_root, fs=seen)
    node.restart()

    assert await node.owed() == [ID, OTHER[1]]
    assert len(node.held(lambda held: held.retirements())) == 2


async def test_no_lower_epoch_loses_its_stop_for_an_assignment_that_a_listing_misses(tmp_path) -> None:
    node = await node_of(tmp_path)
    await finish_next(node)
    Path(node.records._assignment_path(ID)).write_bytes(b"damaged")  # only the authority directory names it
    victim = Path(node.authority.path_of(authority_dir.ASSIGNMENT, {"run": RUN, "assignment": ID}))
    seen = permits.Replacing(node.authority.path, victim)
    node.fs, node.authority = seen, AuthorityDir(node.authority.run_root, fs=seen)
    node.restart()

    assert await node.owed() == [ID]
