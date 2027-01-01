"""The schedule driver on the real parts (PRD F.1): each step of the alphabet in a fixed schedule.

This module composes `ralphd.testing.distfake.driver` with the package's controller, workers and
launchers. After every transition of every schedule the driver asks the oracles J1 to J8. A seeded
schedule is replayed with the command its failure prints.
"""

from __future__ import annotations

import signal
from collections.abc import Callable

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import admin_server, assignments, links
from ralphd.dist.controller import start as controller_start
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Ledger
from ralphd.dist.launcher import launcher
from ralphd.dist.lock import LockState, read_lock, try_lock
from ralphd.dist.protocol import frames
from ralphd.dist.worker import start as worker_start
from ralphd.dist.worker.launch import Launches
from ralphd.dist.worker.records import WorkerRecords
from ralphd.dist.worker.worker import Worker
from ralphd.testing.distfake import schedule as scheduling
from ralphd.testing.distfake.driver import CONTROLLER, Driver, Parts, ProcessDied
from ralphd.testing.distfake.schedule import (
    SETTINGS,
    Schedule,
    ScheduleFailed,
    Step,
    draw,
    seed_of,
    step,
)
from tests.component.distributed import journalled

pytestmark = pytest.mark.component

PARTS = Parts(
    controller=Controller, ledger=Ledger, links=links, admin_server=admin_server,
    controller_start=controller_start, assignments=assignments, launcher=launcher, worker=Worker,
    worker_start=worker_start, records=WorkerRecords, launches=Launches, init_catalogue=journalled.init_catalogue,
)

# F.1's step alphabet, listed apart from the driver's own list
LISTED = (
    "cut", "stall", "blackhole", "half_close", "restore", "reconnect", "kill_controller_at", "kill_controller",
    "kill_worker", "kill_launcher", "kill_engine", "detach_engine", "take_lock", "release_lock",
    "truncate_source", "duplicate_frame", "duplicate_ack", "reorder_frame", "reorder_ack", "delay_frame",
    "delay_ack", "drop_frame", "drop_ack", "submit", "dispatch", "resume", "abort", "note", "retry",
    "retry_concurrent", "finish", "advance", "inject",
)

SEEDED = "tests/component/distributed/test_dist_schedule_driver.py::test_a_seeded_schedule"
STEPS_PER_SCHEDULE = 30
SEEDED_SCHEDULES = (
    [SETTINGS.replay] if SETTINGS.replay else [Schedule(SETTINGS.base, index) for index in range(8)]
)


def composed(directory, patch, schedule: Schedule) -> Driver:
    """A driver of the real parts for one schedule, not yet started. `patch` is a `setattr` that the
    caller undoes."""
    return Driver(PARTS, directory, seed=seed_of(*schedule), patch=patch)


@pytest.fixture
async def driver(tmp_path, monkeypatch):
    one = composed(tmp_path, monkeypatch.setattr, Schedule(0, 0))
    try:
        await one.start()
        yield one
    finally:
        await one.close()


# ---- what a schedule left ----------------------------------------------------------------------------


def outcomes(one: Driver) -> dict[tuple[str, int], str]:
    return {key: verdict["outcome"] for key, verdict in one.observer.catalogue().verdicts.items()}


def holds(one: Driver) -> dict[str, tuple[str, ...]]:
    return dict(one.observer.catalogue().holds)


def records(one: Driver, event: str, **fields) -> list:
    return [
        record for record in one.tap.records
        if record["event"] == event and all(record.get(name) == value for name, value in fields.items())
    ]


def disconnects(one: Driver, node: str) -> list[str]:
    return [
        cause for (cause,) in one.control.ledger.read(
            lambda view: view.rows("SELECT cause FROM node_disconnects WHERE node = ? ORDER BY id", (node,))
        )
    ]


def answers(one: Driver, command: str) -> list[str]:
    return [reply["answer"] for reply in one.replies() if reply.get("id") == command and "answer" in reply]


def applied(one: Driver) -> int:
    return sum(rule.applied for rule in one.rules)


# ---- the fixed schedules -----------------------------------------------------------------------------

SUBMIT = step("submit", "run-1", "node-a", False)
FINISH = step("finish", "run-1")
BOTH = step("reconnect", ("node-a", "node-b"))
RESTORE = step("restore", None)
PAST_DEADLINE = step("advance", 45)
RELINK = (step("cut", "node-a"), RESTORE, BOTH)


def succeeded(one: Driver) -> None:
    assert outcomes(one) == {("run-1", 1): "succeeded"} and holds(one) == {}
    assert one.observer.catalogue().cursors[("run-1", 1)] == 3


def linked_again(one: Driver, *causes: str) -> None:
    assert set(causes) <= set(disconnects(one, "node-a")), disconnects(one, "node-a")
    assert len(records(one, "link_acceptance", node="node-a")) >= 2
    succeeded(one)


def _cut(one: Driver) -> None:
    linked_again(one, "error")  # no close handshake


def _stall(one: Driver) -> None:
    linked_again(one, "heartbeat_timeout")


def _blackhole(one: Driver) -> None:
    assert [lost for lost in one.proxy.lost if lost.why == "blackhole"]
    linked_again(one, "heartbeat_timeout")


def _half_close(one: Driver) -> None:
    assert disconnects(one, "node-a")
    linked_again(one)


def _restore(one: Driver) -> None:
    # what the stall kept arrived on the link it was sent on, which stood
    assert disconnects(one, "node-a") == []
    succeeded(one)


def _reconnect(one: Driver) -> None:
    accepted = [record["node"] for record in records(one, "link_acceptance")]
    assert accepted == ["node-a", "node-b", "node-b", "node-a"], accepted


def _killed_at(one: Driver) -> None:
    assert one.reached == {"before_event": 1} and records(one, "process_death", actor=CONTROLLER)
    succeeded(one)


def _killed_controller(one: Driver) -> None:
    assert records(one, "process_death", actor=CONTROLLER)
    succeeded(one)


def _killed_worker(one: Driver) -> None:
    assert one.reached == {"before_start": 1} and records(one, "process_death", actor="worker:node-a")
    assert len(records(one, "spawn")) == 1
    succeeded(one)


def _killed_launcher(one: Driver) -> None:
    assert one.reached == {"live": 1} and records(one, "process_death", actor="launcher:node-a")
    assert len(records(one, "spawn")) == 1
    succeeded(one)


def _killed_engine(one: Driver) -> None:
    assert [engine.status for engine in one.engines] == [-signal.SIGKILL]
    assert outcomes(one) == {("run-1", 1): "failed"}


def _detached(one: Driver) -> None:
    assert [engine.status for engine in one.engines] == [0] and outcomes(one) == {}
    assert "launch_ambiguous" in holds(one)["run-1"], holds(one)


def _released(one: Driver) -> None:
    told = [(record["event"], record["run"]) for record in one.tap.records if record["actor"] == "holder:node-a"]
    assert told == [("lock_acquire", "run-1"), ("lock_release", "run-1")]
    succeeded(one)


def _locked(one: Driver) -> None:
    assert records(one, "lock_acquire", actor="holder:node-a", run="run-1")
    assert not records(one, "lock_release", actor="holder:node-a")
    assert records(one, "spawn") == [] and outcomes(one) == {}
    assert "launch_ambiguous" in holds(one)["run-1"], holds(one)


def _truncated(one: Driver) -> None:
    assert holds(one) == {"run-1": ("history_unavailable",)} and outcomes(one) == {}


def _faulted(times: int) -> Callable[[Driver], None]:
    def check(one: Driver) -> None:
        assert applied(one) >= times, [(rule.mode, rule.applied) for rule in one.rules]
        succeeded(one)

    return check


def _late(one: Driver) -> None:
    assert applied(one) == 1 and one.late == 1
    succeeded(one)


def _dispatched(one: Driver) -> None:
    assert len(records(one, "spawn")) == 1
    succeeded(one)


def _resumed(one: Driver) -> None:
    assert outcomes(one) == {("run-1", 1): "failed", ("run-1", 2): "succeeded"}


def _aborted(one: Driver) -> None:
    assert outcomes(one) == {("run-1", 1): "aborted"} and answers(one, "c-1") == ["stopped"]


def _noted(one: Driver) -> None:
    assert answers(one, "c-1") == ["ok"]
    succeeded(one)


def _retried(one: Driver) -> None:
    assert answers(one, "c-1") == ["ok", "ok"]
    succeeded(one)


def _retried_twice(one: Driver) -> None:
    assert answers(one, "c-1") == ["ok", "ok"] and answers(one, "c-2") == ["ok", "ok"]
    succeeded(one)


def _advanced(one: Driver) -> None:
    assert one.now >= 45 and records(one, "send", actor="worker:node-a", type="heartbeat")
    assert disconnects(one, "node-a") == []
    succeeded(one)


def _injected(one: Driver) -> None:
    assert records(one, "delivery", injected=True) and holds(one) == {"run-1": ("history_conflict",)}
    assert outcomes(one) == {}


SCHEDULES: dict[str, tuple[list[Step], Callable[[Driver], None]]] = {
    "cut": ([SUBMIT, step("cut", "node-a"), FINISH, RESTORE, BOTH], _cut),
    "stall": ([SUBMIT, step("stall", "node-a", "worker"), FINISH, PAST_DEADLINE, RESTORE, BOTH], _stall),
    "blackhole": (
        [SUBMIT, step("blackhole", "node-a", "worker"), FINISH, PAST_DEADLINE, RESTORE, BOTH], _blackhole,
    ),
    "half_close": ([SUBMIT, step("half_close", "node-a", "worker"), FINISH, RESTORE, BOTH], _half_close),
    "restore": ([SUBMIT, step("stall", "node-a", "worker"), FINISH, RESTORE], _restore),
    "reconnect": (
        [step("cut", "node-a"), step("cut", "node-b"), RESTORE, step("reconnect", ("node-b", "node-a"))],
        _reconnect,
    ),
    "kill_controller_at": ([step("kill_controller_at", "before_event"), SUBMIT, BOTH, FINISH, BOTH], _killed_at),
    "kill_controller": ([SUBMIT, step("kill_controller"), FINISH, BOTH], _killed_controller),
    "kill_worker": (
        [step("kill_worker", "node-a", "before_start"), SUBMIT, step("reconnect", ("node-a",)), FINISH],
        _killed_worker,
    ),
    "kill_launcher": ([step("kill_launcher", "node-a", "live"), SUBMIT, FINISH, BOTH], _killed_launcher),
    "kill_engine": ([SUBMIT, step("kill_engine", "run-1"), step("advance", 1)], _killed_engine),
    # an ambiguous start is told in the node's next manifest
    "detach_engine": ([SUBMIT, step("detach_engine", "run-1"), step("advance", 6), *RELINK], _detached),
    "take_lock": ([step("take_lock", "run-1", "node-a"), SUBMIT, *RELINK], _locked),
    "release_lock": (
        [step("take_lock", "run-1", "node-a"), step("release_lock", "run-1", "node-a"), SUBMIT, FINISH], _released,
    ),
    "truncate_source": (
        # the worker's next look finds the source shorter than what it has read
        [SUBMIT, step("truncate_source", "run-1"), step("advance", 6), BOTH], _truncated,
    ),
    "duplicate_frame": ([SUBMIT, step("duplicate_frame", "node-a"), FINISH], _faulted(1)),
    "duplicate_ack": ([SUBMIT, step("duplicate_ack", "node-a"), FINISH], _faulted(1)),
    "reorder_frame": ([SUBMIT, step("reorder_frame", "node-a"), FINISH, step("advance", 6)], _faulted(2)),
    "reorder_ack": ([SUBMIT, step("reorder_ack", "node-a"), FINISH, step("advance", 6)], _faulted(2)),
    "delay_frame": ([SUBMIT, step("delay_frame", "node-a"), FINISH, step("cut", "node-a"), RESTORE, BOTH], _late),
    "delay_ack": ([SUBMIT, step("delay_ack", "node-a"), FINISH, step("cut", "node-a"), RESTORE, BOTH], _late),
    "drop_frame": ([SUBMIT, step("drop_frame", "node-a"), FINISH, step("advance", 20)], _faulted(1)),
    "drop_ack": ([SUBMIT, step("drop_ack", "node-a"), FINISH, step("advance", 20)], _faulted(1)),
    "submit": ([SUBMIT, FINISH], succeeded),
    "dispatch": ([step("submit", "run-1", "node-a", True), step("dispatch"), FINISH], _dispatched),
    "resume": (
        [SUBMIT, step("kill_engine", "run-1"), step("advance", 1), step("resume", "run-1"), FINISH], _resumed,
    ),
    "abort": ([SUBMIT, step("abort", "run-1"), step("advance", 6)], _aborted),
    "note": ([SUBMIT, step("note", "run-1"), FINISH], _noted),
    "retry": ([SUBMIT, step("note", "run-1"), step("retry"), FINISH], _retried),
    "retry_concurrent": (
        [SUBMIT, step("note", "run-1"), step("note", "run-1"), step("retry_concurrent"), FINISH], _retried_twice,
    ),
    "finish": ([SUBMIT, FINISH], succeeded),
    "advance": ([SUBMIT, PAST_DEADLINE, FINISH], _advanced),
    "inject": ([SUBMIT, step("inject", "history_conflict", "run-1"), FINISH], _injected),
}


def test_the_driver_takes_every_listed_step() -> None:
    assert set(scheduling.STEPS) == set(LISTED) == set(SCHEDULES) and len(scheduling.STEPS) == len(LISTED)
    taken = {name.removeprefix("_step_") for name in vars(Driver) if name.startswith("_step_")}
    assert taken - {"an_engine"} == set(LISTED)
    assert all(any(one.name == name for one in steps) for name, (steps, _) in SCHEDULES.items())


@pytest.mark.parametrize("name", LISTED)
async def test_a_fixed_schedule_of_each_step(driver, name) -> None:
    steps, check = SCHEDULES[name]
    looked, look = [], driver.look

    def counting() -> list[str]:
        looked.append(driver.transitions)
        return look()

    driver.look = counting
    first = driver.transitions
    await driver.run(steps)
    assert driver.done[name] >= 1, f"the step did nothing: {driver.done}"
    # the oracles were asked after every transition, and found nothing
    assert looked == list(range(first + 1, driver.transitions + 1)) and len(looked) >= len(steps)
    check(driver)


@pytest.mark.parametrize("barrier", scheduling.CONTROLLER_BARRIERS)
async def test_the_controller_dies_at_each_commit(driver, barrier) -> None:
    """One story that makes each of the ledger's commits, the controller killed around one of them."""
    commit = barrier.partition("_")[2]
    ending = {
        "hold": step("inject", "history_conflict", "run-1"),
        "stop": step("inject", "unknown_binding", "run-1"),
    }.get(commit, FINISH)
    await driver.run([step("kill_controller_at", barrier), SUBMIT, BOTH, step("note", "run-1"), ending, BOTH])
    assert driver.reached == {barrier: 1}, f"no {commit} was committed"
    assert len(records(driver, "process_death", actor=CONTROLLER)) == 1


# An abort of an assignment nothing started: its worker dies before asking for the start, and the
# resend that would give the next one the authority is lost. The abort then bars another, so the
# retransmission ends the link and the next welcome brings the abort alone.
AGAIN = step("reconnect", ("node-a",))
NOT_STARTED = [step("kill_worker", "node-a", "before_start"), SUBMIT, step("drop_frame", "node-a"), AGAIN]
ABORTED = [step("abort", "run-1"), AGAIN, step("advance", 6)]


def cancelled(one: Driver) -> None:
    """The abort ran a never-started decision: nothing was spawned."""
    assert records(one, "spawn") == [] and outcomes(one) == {("run-1", 1): "aborted"}, outcomes(one)


@pytest.mark.parametrize("barrier", scheduling.LAUNCHER_BARRIERS)
async def test_the_launcher_dies_at_each_of_its_points(driver, barrier) -> None:
    if barrier in ("unconfirmed", "decided"):
        steps = [step("kill_launcher", "node-a", barrier), *NOT_STARTED, *ABORTED]
    else:
        steps = [step("kill_launcher", "node-a", barrier), SUBMIT, BOTH, FINISH, PAST_DEADLINE, BOTH]
    await driver.run(steps)
    assert driver.reached[barrier] == 1, driver.reached
    assert records(driver, "process_death", actor="launcher:node-a")
    if barrier in ("unconfirmed", "decided"):
        cancelled(driver)


@pytest.mark.parametrize("barrier", scheduling.WORKER_BARRIERS)
async def test_the_worker_dies_at_each_of_its_points(driver, barrier) -> None:
    armed = step("kill_worker", "node-a", barrier)
    if barrier == "in_decision":  # the second death, during the decision the abort asks for
        steps = [*NOT_STARTED, armed, *ABORTED, AGAIN]
    else:
        steps = [armed, SUBMIT, AGAIN, FINISH, AGAIN]
    await driver.run(steps)
    assert driver.reached[barrier] == 1, driver.reached
    assert records(driver, "process_death", actor="worker:node-a")
    if barrier == "in_decision":
        cancelled(driver)
    else:
        succeeded(driver)


def dying_at(driver, patch, side: str, commit: int) -> None:
    """Have the controller die just `side` its `commit`-th commit from here."""
    name = {"before": "_reach_commit", "after": "_committed"}[side]
    real, made = getattr(driver, name), []

    def hook(*args) -> None:
        if side == "after" or args[0] == "before":
            made.append(args)
            if len(made) == commit:
                driver._die(CONTROLLER)
                raise ProcessDied(f"{side} commit {commit}")
        real(*args)

    patch.setattr(driver, name, hook)


def handed_evidence(driver, buffered: bool) -> tuple[Callable[[], None], list[str | None]]:
    """A report that the run's history is unavailable, ready to hand to the controller, and the hold each
    commit of its delivery calls for. Alone, or `buffered`: kept with a gap in history behind it until a
    frame that writes no row arrives before them, each then a commit of its own."""
    control, node = driver.control, driver.nodes["node-a"]
    link = control.controller.links[node.identity]
    catalogue = driver.observer.catalogue()
    [assignment] = catalogue.assignments
    binding = {"run": "run-1", "epoch": 1, "assignment": assignment}
    first = link.inbound.applied + 1

    def frame(frame_type: str, number: int, **payload) -> str:
        return frames.encode_frame(frame_type, link=link.link, attempt=link.attempt, number=number, **payload).decode()

    def report(number: int) -> str:
        body = {**binding, "case": "x"}
        return frame("evidence", number, id=999, kind="history_unavailable", body=body)

    if buffered:
        gap = {"seq": catalogue.cursors.get(("run-1", 1), 0) + 3, "content": 1}
        messages = [frame("events", first + 2, **binding, events=[gap]), report(first + 1), frame("live", first, **binding)]
        calls_for = [None, "history_unavailable", "history_conflict"]
    else:
        messages, calls_for = [report(first)], ["history_unavailable"]

    def hand() -> None:
        for message in messages:
            driver.tap.delivered(CONTROLLER, message)
            assert links.receive(control.controller, control.ledger, node.name, node.identity, message)

    return hand, calls_for


@pytest.mark.parametrize(
    "buffered,side,commit",
    [(False, "before", 1), (False, "after", 1), (True, "before", 2), (True, "after", 2), (True, "before", 3),
     (True, "after", 3)],
    ids=["before", "after", "buffered-before", "buffered-after", "buffered-before-next", "buffered-after-next"],
)
@pytest.mark.parametrize("omitted", [False, True], ids=["correct", "omitted"])
async def test_the_driver_counts_each_commit_of_a_delivery_its_controller_dies_in(
    driver, judging, monkeypatch, buffered, side, commit, omitted
) -> None:
    """J5 requires what the commits made call for, one that wrote no row included, and nothing of a frame
    rolled back or not reached. The driver's own count tells them: the fixture's is off."""
    judging.counting = False
    assert await driver.apply(SUBMIT)
    hand, calls_for = handed_evidence(driver, buffered)
    if omitted:  # the report's commit then writes no row
        stops, _ = assignments._REPORTS["history_unavailable"]
        monkeypatch.setitem(assignments._REPORTS, "history_unavailable", (stops, lambda *args: []))
    statements: list[str] = []
    driver.control.conn.set_trace_callback(statements.append)
    before = driver.observer.admission()
    with monkeypatch.context() as patch:
        dying_at(driver, patch, side, commit)
        with pytest.raises(ProcessDied):
            hand()
    await driver._bury()
    after = driver.observer.admission()

    made = commit - 1 if side == "before" else commit
    owed = [cause for cause in calls_for[:made] if cause]
    committed = tuple(sorted(cause for cause in owed if not (omitted and cause == "history_unavailable")))
    assert statements.count("COMMIT") == made == after["commits"] - before["commits"]
    assert after["generation"] - before["generation"] == len(committed)
    assert after["holds"] == ({"run-1": committed} if committed else {})
    lost = omitted and "history_unavailable" in owed
    assert driver.look() == (["J5: history_unavailable of run run-1 was required and is not committed"] if lost else [])
    judging.found.clear()  # it judged the sabotaged report too, without a count


async def test_a_commit_of_the_driver_counts_once_under_the_fixtures_count_too(driver) -> None:
    statements: list[str] = []
    driver.control.conn.set_trace_callback(statements.append)
    before = driver.observer.admission()["commits"]
    await driver.run([SUBMIT, FINISH])
    assert driver.observer.admission()["commits"] - before == statements.count("COMMIT") > 0


async def test_an_event_applied_before_the_frame_that_holds_its_run_is_not_gained_under_the_hold(driver) -> None:
    """The events frame is lost and sent again behind the report of the truncated source: one delivery
    commits the event and then the hold, and J7 is asked after each."""
    after, committed = [], driver._committed

    def watching() -> None:
        committed()
        found = driver.observer.catalogue()
        after.append((found.cursors.get(("run-2", 1), 0), "run-2" in found.holds))

    driver._committed = watching
    await driver.run([
        step("kill_worker", "node-a", "before_source"), step("submit", "run-2", None, False),
        step("drop_frame", "node-a"), BOTH, step("truncate_source", "run-2"),
    ])
    assert holds(driver) == {"run-2": ("history_unavailable",)}
    assert (1, False) in after and after[-1] == (1, True)


# ---- the locks J5 is told of --------------------------------------------------------------------------


async def test_a_forged_frame_goes_over_the_link_the_controller_serves_or_not_at_all(driver) -> None:
    """A frame of the served link on a new one whose hello was lost would be refused unread."""
    await driver.run([SUBMIT, step("blackhole", "node-a", "worker"), step("detach_engine", "run-1"),
                      step("advance", 6), step("reconnect", ("node-a",))])
    link = driver.control.controller.links[driver.nodes["node-a"].identity]
    assert link.eligible and driver.wire("node-a").attempt > link.attempt
    assert not await driver.apply(step("inject", "history_conflict", "run-1")) and holds(driver) == {}
    await driver.run([RESTORE, PAST_DEADLINE, BOTH, step("inject", "history_conflict", "run-1")])
    assert driver.done["inject"] == 1


def never_started_written(one: Driver, run: str) -> list[str]:
    """What the oracles say of a launcher that writes a never-started state of the run now."""
    run_dir = str(one.nodes["node-a"].run_root / run)
    one.tap.write(
        "launcher_disposition", "launcher:node-a", verb="write", assignment="a-planted", run=run,
        run_dir=run_dir, command=None, ok=True, state="refused", effect=None,
    )
    return one.look()


async def test_j5_sees_an_unrelated_lock_holder_until_it_releases(driver) -> None:
    run_dir = driver.nodes["node-a"].run_root / "run-1"
    await driver.run([step("take_lock", "run-1", "node-a")])
    assert read_lock(run_dir) is LockState.HELD
    (found,) = never_started_written(driver, "run-1")
    assert found.startswith("J5: ") and "wrote refused" in found and "holder:node-a held the run lock" in found
    assert never_started_written(driver, "run-2") == []  # another run's lock is free
    await driver.run([step("release_lock", "run-1", "node-a")])
    assert read_lock(run_dir) is LockState.FREE
    assert never_started_written(driver, "run-1") == []


async def test_j5_sees_the_lock_a_detached_engine_left_held_until_that_process_dies(driver) -> None:
    run_dir = driver.nodes["node-a"].run_root / "run-1"
    await driver.run([SUBMIT, step("detach_engine", "run-1")])
    assert read_lock(run_dir) is LockState.HELD
    (found,) = never_started_written(driver, "run-1")
    assert found.startswith("J5: ") and f"{driver.engines[0].assignment} held the run lock" in found
    await driver.run([step("kill_engine", "run-1")])
    assert read_lock(run_dir) is LockState.FREE
    assert never_started_written(driver, "run-1") == []


@pytest.mark.parametrize("taken", [True, False])
async def test_a_lock_the_tap_does_not_tell_of_as_it_is_fails_the_schedule(driver, taken) -> None:
    """After every transition the locks the tap has held are those the kernel has held."""
    node = driver.nodes["node-a"]
    held = try_lock(node.run_root / "run-1")
    if not taken:  # told of, and not there
        driver.tap.write("lock_acquire", "holder:node-a", run="run-1", run_dir=str(node.run_root / "run-1"))
        held.release()
    try:
        with pytest.raises(AssertionError, match=f"has the lock of .*run-1 {'free' if taken else 'held'}, and it is not"):
            await driver.run([step("advance", 1)])
    finally:
        held.release()


# ---- seeds -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("schedule", SEEDED_SCHEDULES, ids=lambda one: f"{one.base}:{one.index}")
async def test_a_seeded_schedule(tmp_path, monkeypatch, schedule) -> None:
    one = composed(tmp_path, monkeypatch.setattr, schedule)
    try:
        await one.start()
        await one.run_schedule(schedule, draw(schedule, STEPS_PER_SCHEDULE), SEEDED)
    finally:
        await one.close()


async def test_a_seed_gives_one_run(tmp_path, monkeypatch) -> None:
    """The same schedule twice: the same transitions, ids and catalogue."""
    schedule, runs = Schedule(SETTINGS.base, 5), []
    for name in ("first", "second"):
        (tmp_path / name).mkdir()
        with monkeypatch.context() as patch:
            one = composed(tmp_path / name, patch.setattr, schedule)
            try:
                await one.start()
                await one.run(draw(schedule, STEPS_PER_SCHEDULE))
                seen = [(record["event"], record["actor"], record.get("type")) for record in one.tap.records]
                found = one.observer.catalogue()
                runs.append((one.transitions, seen, found.assignments, found.verdicts, found.holds, found.generation))
            finally:
                await one.close()
    assert runs[0] == runs[1] and runs[0][2]


async def test_a_violated_invariant_fails_the_schedule_with_its_replay(driver) -> None:
    look = driver.look
    driver.look = lambda: [*look(), *(["J1: planted"] if records(driver, "spawn") else [])]
    with pytest.raises(ScheduleFailed) as failed:
        await driver.run_schedule(Schedule(7, 41), [step("advance", 1), SUBMIT, FINISH], SEEDED)
    report = str(failed.value)
    assert "base seed 7, index 41" in report and "J1: planted" in report
    assert "0. advance(1)\n  1. submit('run-1', 'node-a', False)\nreplay: " in report
    assert f"RALPHD_DIST_SCHEDULE=7:41 .venv/bin/python -m pytest -q '{SEEDED}'" in report
