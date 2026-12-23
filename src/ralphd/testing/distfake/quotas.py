"""The coverage quotas of PRD F.1: what a schedule is seen to do, and how many of a window must.

The quotas count per window of `WINDOW` consecutive indexes of the `schedule.SCHEDULE_COUNT`
schedules, whatever the batch size is. A window meets quota `name` when at least ``QUOTAS[name]`` of its
schedules showed it (`short`). `replayed` runs one schedule for its window. What a schedule shows is read from what happened as it ran, not from the steps it
drew: the tap's records, the frames the proxy lost and the catalogue, after every transition
(`Observed`). A window is replayed without drains, so a drain shows nothing.

`Observed` also holds each piece of evidence that was planted against what its kind requires
(`unraised`).
"""

from __future__ import annotations

import itertools
import math
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

from ralphd.dist.protocol import codec
from ralphd.testing.distfake import schedule as scheduling
from ralphd.testing.distfake.batches import STEPS
from ralphd.testing.distfake.driver import CONTROLLER, DATA, DEADLINE, Driver, ProcessDied
from ralphd.testing.distfake.schedule import WINDOW


def _share(of: int) -> int:
    return math.ceil(WINDOW / of)


# F.1's quotas, in its order: name -> how many schedules of a window must show it
QUOTAS: Mapping[str, int] = {
    **dict.fromkeys(
        ("cut_past_deadline", "controller_death_unsettled", "worker_death_live_engine", "retried_command"),
        _share(5),
    ),
    **dict.fromkeys(
        (
            "launcher_death", "duplicated_frame", "reordered_frame", "dropped_last_frame",
            "concurrent_retry", "completion_across_reconnect", "legal_resume", "abort",
        ),
        _share(10),
    ),
    **dict.fromkeys(
        ("unfinished_command_across_death", "hold_or_stop_across_death"), _share(20)
    ),
    # the bounds beyond the model's
    **dict.fromkeys(
        ("three_runs_active", "two_deaths_of_one_actor", "five_links_to_a_node", "three_events_in_an_epoch",
         "two_ids_retried_at_once"),
        _share(20),
    ),
}
BOUNDS: Mapping[str, int] = {
    "three_runs_active": 3,
    "two_deaths_of_one_actor": 2,
    "five_links_to_a_node": 5,
    "three_events_in_an_epoch": 3,
    "two_ids_retried_at_once": 2,
}


def window_count() -> int:
    count, left = divmod(scheduling.SCHEDULE_COUNT, WINDOW)
    assert not left, "the windows do not hold every schedule"
    return count


def indexes(window: int) -> range:
    return range(window * WINDOW, (window + 1) * WINDOW)


def window_id(window: int) -> str:
    return f"window{window:02d}"


def chosen(window: int, replay: scheduling.Schedule | None) -> Sequence[int]:
    """The indexes a window runs: the replayed one alone where the window holds it, which no quota is
    then asked of."""
    held = indexes(window)
    return [replay.index] if replay is not None and replay.index in held else held


def short(shown: Mapping[int, set[str]]) -> dict[str, list[int]]:
    """The quotas the schedules of one window, index -> what it showed, do not meet: each with the
    indexes that did show it."""
    found = {name: [index for index, what in sorted(shown.items()) if name in what] for name in QUOTAS}
    return {name: who for name, who in found.items() if len(who) < QUOTAS[name]}


class Observed:
    """What one driver shows, told of every step it applies and every transition it makes. Attach it
    before the driver starts."""

    def __init__(self, driver: Driver) -> None:
        self.driver = driver
        self.shown: set[str] = set()
        self.unraised: list[str] = []  # each injected kind whose required cause was not committed
        self._read = 0  # the tap's records read
        self._lost = 0  # the proxy's lost frames read
        self._cut: dict[str, float] = {}  # node -> when its standing link was cut
        self._sent: Counter[bytes] = Counter()  # each data frame, as often as it was sent
        self._got: Counter[bytes] = Counter()  # and as often as it was delivered
        self._numbered: dict[tuple[str, int, int], int] = {}  # (sender, link, attempt) -> the highest sent
        self._delivered: dict[tuple[str, int, int], set[int]] = {}  # (receiver, link, attempt) -> numbers
        self._again: set[tuple[str, int, int, int]] = set()  # the frames sent more than once
        self._dropped: set[tuple[str, int, int, int]] = set()  # the last frames lost, not yet sent again
        self._deaths: Counter[str] = Counter()
        self._links: Counter[str] = Counter()
        self._exited: dict[str, int] = {}  # assignment -> the record that says its engine exited
        self._accepted: dict[str, int] = {}  # node -> its last link's record
        self._verdicts: set[tuple[str, int]] = set()  # those seen
        look, apply = driver.look, driver.apply

        def looked() -> list[str]:
            found = look()
            self._look()
            return found

        async def applied(one: scheduling.Step) -> bool:
            return await self._apply(apply, one)

        driver.look, driver.apply = looked, applied

    # ---- a step ------------------------------------------------------------------------------------

    async def _apply(self, apply: Any, one: scheduling.Step) -> bool:
        driver = self.driver
        if one.name == "cut" and driver.wire(one.args[0]) is not None:
            self._cut[one.args[0]] = driver.now
        stopped = bool(driver.observer.catalogue().stop)
        at, put, retried = len(driver.tap.records), len(driver.planted), len(driver.retried)
        acted = await apply(one)
        if plants := driver.planted[put:]:
            self._judge(plants, at, stopped)
        for ids in driver.retried[retried:]:
            bound = driver.observer.catalogue().bindings
            if not all(command in bound for command in ids):
                continue
            self.shown.add("retried_command")
            if len(ids) > 1:
                self.shown.add("concurrent_retry")
                if len(set(ids)) >= BOUNDS["two_ids_retried_at_once"]:
                    self.shown.add("two_ids_retried_at_once")
        return acted

    def _judge(self, plants: list[tuple[str, str]], at: int, stopped: bool) -> None:
        """Hold what a step planted to the causes its kinds require, after precedence: a stop outranks
        every hold, and nothing is judged of what is told under a standing one. Nor of a step in which the
        controller died inside a delivery: what it was handed may be lost before any commit, which J5
        judges by the delivery."""
        records = self.driver.tap.records[at:]
        if stopped or any(
            (first["event"], first["actor"], then["event"], then["actor"])
            == ("delivery", CONTROLLER, "process_death", CONTROLLER)
            for first, then in itertools.pairwise(records)
        ):
            return
        catalogue = self.driver.observer.catalogue()
        for kind, run in plants:
            if kind in scheduling.STOP_KINDS:
                raised = kind in catalogue.stop
            else:
                # beside a second kind, the unknown run is one no schedule submits
                held = {run, scheduling.UNKNOWN_RUN} if kind == "unknown_run" else {run}
                raised = bool(catalogue.stop) or any(
                    scheduling.REQUIRED[kind] & set(catalogue.holds.get(one, ())) for one in held
                )
            if not raised:
                self.unraised.append(f"{kind} of {run}, injected at record {at}, raised no cause it requires")

    # ---- a transition ------------------------------------------------------------------------------

    def _look(self) -> None:
        driver = self.driver
        records = driver.tap.records
        fresh, start, self._read = records[self._read:], self._read, len(records)
        catalogue = driver.observer.catalogue()
        for place, record in enumerate(fresh, start):
            self._record(place, record, catalogue)
        self._losses()
        for node, since in list(self._cut.items()):
            if not driver.proxy.refuses(node):
                del self._cut[node]
            elif driver.now - since > DEADLINE:
                self.shown.add("cut_past_deadline")
        self._catalogue(catalogue)

    def _record(self, place: int, record: Mapping[str, Any], catalogue: Any) -> None:
        event, actor = record["event"], record["actor"]
        if event == "process_death":
            self._death(actor, record, catalogue)
        elif event == "link_acceptance":
            node = record["node"]
            self._accepted[node] = place
            self._links[node] += 1
            if self._links[node] >= BOUNDS["five_links_to_a_node"]:
                self.shown.add("five_links_to_a_node")
        elif event == "launcher_disposition" and record["verb"] == "write" and record["state"] == "exited":
            self._exited.setdefault(record["assignment"], place)
        elif event in ("send", "retransmission", "delivery") and not record["injected"]:
            self._frame(event, actor, record["frame"])

    def _death(self, actor: str, record: Mapping[str, Any], catalogue: Any) -> None:
        self._deaths[actor] += 1
        if self._deaths[actor] >= BOUNDS["two_deaths_of_one_actor"]:
            self.shown.add("two_deaths_of_one_actor")
        role, _, node = actor.partition(":")
        if role == "launcher":
            self.shown.add("launcher_death")
        elif role == "worker":
            if any(engine.alive and engine.node == node for engine in self.driver.engines):
                self.shown.add("worker_death_live_engine")
        elif actor == CONTROLLER:
            if _unsettled(catalogue):
                self.shown.add("controller_death_unsettled")
            admission = record["admission"]
            if admission["stop"] or admission["holds"]:
                self.shown.add("hold_or_stop_across_death")
            if self._unfinished(catalogue):
                self.shown.add("unfinished_command_across_death")

    def _unfinished(self, catalogue: Any) -> bool:
        """A bound command without an answer whose worker's log of it says ``unfinished``."""
        for command, bound in catalogue.bindings.items():
            if bound["answer"] is None:
                node = self.driver.nodes[catalogue.assignments[bound["assignment"]]["node"]]
                logged = None if node.store is None else node.store.command(command)
                if logged is not None and logged["state"] == "unfinished":
                    return True
        return False

    def _frame(self, event: str, actor: str, frame: Mapping[str, Any]) -> None:
        kind, link, attempt, number = (frame.get(name) for name in ("type", "link", "attempt", "number"))
        if kind not in DATA:
            return
        whole = codec.canonical_dumps(dict(frame))
        if event == "delivery":
            self._got[whole] += 1
            if self._got[whole] > self._sent[whole]:
                self.shown.add("duplicated_frame")
            if number is not None:
                seen = self._delivered.setdefault((actor, link, attempt), set())
                sender = f"worker:{self._node_of(link, attempt)}" if actor == CONTROLLER else CONTROLLER
                once = (sender, link, attempt, number) not in self._again
                if once and number not in seen and seen and number < max(seen):
                    self.shown.add("reordered_frame")
                seen.add(number)
            return
        self._sent[whole] += 1
        if number is None:
            return
        key = (actor, link, attempt)
        if event == "send":
            self._numbered[key] = max(number, self._numbered.get(key, 0))
        else:
            self._again.add((*key, number))
            # the sender's timer alone recovered it: no later frame showed the gap
            if (*key, number) in self._dropped and self._numbered.get(key) == number:
                self.shown.add("dropped_last_frame")

    def _node_of(self, link: int, attempt: int) -> str | None:
        return next(
            (actor.partition(":")[2] for actor, one, two in self._numbered
             if (one, two) == (link, attempt) and actor != CONTROLLER),
            None,
        )

    def _losses(self) -> None:
        lost = self.driver.proxy.lost
        fresh, self._lost = lost[self._lost:], len(lost)
        for one in fresh:
            if one.why != "drop":
                continue
            frame = codec.decode(one.data)
            link, attempt, number = (frame.get(name) for name in ("link", "attempt", "number"))
            if frame.get("type") not in DATA or number is None:
                continue
            sender = CONTROLLER if one.sender == "controller" else f"worker:{one.link.name}"
            if self._numbered.get((sender, link, attempt)) == number:
                self._dropped.add((sender, link, attempt, number))

    def _catalogue(self, catalogue: Any) -> None:
        if len({row["run"] for row in _unsettled(catalogue)}) >= BOUNDS["three_runs_active"]:
            self.shown.add("three_runs_active")
        if any(row["epoch"] > 1 for row in catalogue.assignments.values()):
            self.shown.add("legal_resume")
        if any(bound["kind"] == "abort" for bound in catalogue.bindings.values()):
            self.shown.add("abort")
        if any(at >= BOUNDS["three_events_in_an_epoch"] for at in catalogue.cursors.values()):
            self.shown.add("three_events_in_an_epoch")
        # as each is committed: a link accepted later is no part of its drain
        for key in catalogue.verdicts.keys() - self._verdicts:
            self._verdicts.add(key)
            assignment = catalogue.verdicts[key]["assignment"]
            exited = self._exited.get(assignment)
            if exited is not None and self._accepted.get(catalogue.assignments[assignment]["node"], -1) > exited:
                self.shown.add("completion_across_reconnect")


def _unsettled(catalogue: Any) -> list[Mapping[str, Any]]:
    """The assignments with no verdict."""
    return [row for row in catalogue.assignments.values() if (row["run"], row["epoch"]) not in catalogue.verdicts]


async def replayed(
    compose: Callable[[Path, Callable[..., None], scheduling.Schedule], Driver],
    context: Callable[[], AbstractContextManager[Any]],
    directory: Path,
    schedule: scheduling.Schedule,
    node: str,
    *,
    judged: Callable[[], Sequence[str]] = lambda: (),
) -> set[str]:
    """Run schedule `schedule` without a drain; what it showed.

    It fails, as a `ScheduleFailed` that replays by the pytest id `node`, on what the oracles find, on a
    planting of the fixed table that did not take place and on planted evidence that raised no cause its
    kind requires. `compose`, `context` and `judged` are as for `batches.check_schedule`.
    """
    steps = scheduling.draw(schedule, STEPS)
    ran: list[scheduling.Step] = []
    directory.mkdir(parents=True)
    at = 0
    try:
        with context() as patch:
            driver = compose(directory, patch.setattr, schedule)
            driver.synced = False  # no copy is read after a power loss
            observed = Observed(driver)
            try:
                await driver.start()
                for one in steps:
                    ran.append(one)
                    await driver.apply(one)
            finally:
                at = driver.transitions
                await driver.close()
        problems = [*judged(), *observed.unraised, *_not_planted(schedule, driver.planted)]
        if problems:
            raise AssertionError("; ".join(problems))
    except (Exception, ProcessDied) as exc:
        why = f"as the schedule ran, at transition {at}\n{type(exc).__name__}: {exc}"
        raise scheduling.ScheduleFailed(schedule, ran, node, why) from exc
    return observed.shown


def _not_planted(schedule: scheduling.Schedule, planted: Sequence[tuple[str, str]]) -> list[str]:
    ordinal = scheduling.ordinal_of(schedule.index)
    if ordinal is None:
        return []
    plan = scheduling.planting(ordinal)
    return [
        f"the planting of {kind} in {run} did not take place"
        for kind, run in zip(plan.kinds, plan.runs) if (kind, run) not in planted
    ]
