"""The stratified mix of the fault schedules (PRD F.1): the table's counts, and every planting.

The table is a function of a schedule's index alone, so the counts are checked at both sizes the suite
may run at without running a schedule. Every contradiction schedule of the larger size is then started:
its prefix and its injection, which must raise what each kind it plants requires, the oracles asked
after every transition. Of two kinds, the one manifest the controller was handed must carry the evidence
of the first before that of the second.
"""

from __future__ import annotations

import math
from collections import Counter

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.testing.distfake import schedule as scheduling
from ralphd.testing.distfake.schedule import Schedule, contradictions, draw, ordinal_of, planting, prefix
from tests.component.distributed.test_dist_schedule_driver import composed

pytestmark = pytest.mark.component

SIZES = (300, 600)


def table(count: int) -> list[scheduling.Planting]:
    """What the contradiction schedules among `count` plant, in the order of their indexes."""
    ordinals = [ordinal_of(index, count) for index in range(count)]
    found = [one for one in ordinals if one is not None]
    assert found == list(range(len(found)))  # each row of the table once
    return [planting(one) for one in found]


def test_the_injectable_kinds_are_the_matrix_rows() -> None:
    # D.3 rows 11 to 15 stop the controller, rows 17 to 30 hold a run
    assert len(scheduling.INJECTIONS) == len(set(scheduling.INJECTIONS)) == 19
    assert len(scheduling.STOP_KINDS) == 5 and scheduling.STOP_KINDS <= set(scheduling.INJECTIONS)
    assert set(scheduling.REQUIRED) == set(scheduling.INJECTIONS)


@pytest.mark.parametrize("count, expected", [(300, 100), (600, 150)])
def test_the_table_gives_every_kind_its_quota(count, expected) -> None:
    planted = table(count)
    assert len(planted) == expected == contradictions(count) == max(math.ceil(count / 4), 100)

    first = Counter(one.kinds[0] for one in planted)
    assert set(first) == set(scheduling.INJECTIONS)
    assert min(first.values()) >= 5 and max(first.values()) - min(first.values()) <= 1  # round-robin
    assert [one.kinds[0] for one in planted[:19]] == list(scheduling.INJECTIONS)

    pairs = [one for one in planted if len(one.kinds) == 2]
    assert {kind for one in pairs for kind in one.kinds} <= set(EVIDENCE)  # each has a place in the order
    assert len(pairs) >= math.ceil(expected / 10)
    orders = Counter(one.kinds for one in pairs)
    assert all(orders[later, earlier] == orders[earlier, later] for earlier, later in orders)
    assert all(one.kinds[0] != one.kinds[1] and one.runs[0] != one.runs[1] for one in pairs)
    # a stop beside a hold in both orders, two stops and two holds
    stops = Counter(tuple(kind in scheduling.STOP_KINDS for kind in one.kinds) for one in pairs)
    assert set(stops) == {(True, False), (False, True), (True, True), (False, False)}


@pytest.mark.parametrize("count", SIZES)
def test_the_contradiction_schedules_are_spread_over_the_indexes(count) -> None:
    share = contradictions(count) / count
    for start in range(0, count, 20):  # as any 20 schedules of the suite see it
        found = sum(ordinal_of(index, count) is not None for index in range(start, start + 20))
        assert abs(found - 20 * share) <= 1


@pytest.mark.parametrize("count", SIZES)
def test_a_contradiction_schedule_begins_with_its_prefix(count) -> None:
    for index in range(count):
        steps = draw(Schedule(1, index), 30, count)
        ordinal = ordinal_of(index, count)
        assert len(steps) == 30
        if ordinal is None:
            continue
        plan = planting(ordinal)
        begun = prefix(plan)
        assert steps[:len(begun)] == begun and begun[-1].name == "inject"
        assert begun[-1].args[0] == plan.kinds[0] and len(begun[-1].args) == (5 if len(plan.kinds) == 2 else 3)
    assert ordinal_of(count + 3, count) == ordinal_of(3, count)  # a replay may name any index


def of_run(kind: str, run: str, found) -> bool:
    return found["entry"] == kind and found["run"] == run


# the manifest entry that is the evidence of each kind planted beside another: of the hello, an entry of it
# and the run planted in
EVIDENCE = {
    "execution_mismatch": lambda hello, one, run: (
        of_run("assignment", run, one) and one["launcher"]["state"] == "refused"
    ),
    "unknown_assignment": lambda hello, one, run: of_run("assignment", run, one) and one["assignment"] == "a-forged",
    "unknown_binding": lambda hello, one, run: of_run("orphan_command", run, one),
    "command_conflict": lambda hello, one, run: (
        of_run("assignment", run, one) and any(each["state"] == "done" for each in one["commands"])
    ),
    "completion_unproven": lambda hello, one, run: (
        of_run("assignment", run, one) and one["completion"] is not None and one["completion"]["evidence"] is None
    ),
    "launch_ambiguous": lambda hello, one, run: (
        of_run("assignment", run, one) and one["launcher"]["state"] == "ambiguous"
    ),
    "unknown_run": lambda hello, one, run: of_run("lock", scheduling.UNKNOWN_RUN, one),
    "conflicting_copy": lambda hello, one, run: (
        of_run("assignment", run, one) and one["installation"] != hello["identity"]
    ),
    "rolled_back_record": lambda hello, one, run: (
        of_run("assignment", run, one) and (one["state"], one["launcher"]["state"]) == ("live", "exited")
    ),
}


def handed_over_in_order(one, plan: scheduling.Planting) -> None:
    """The one manifest the controller was handed carries both kinds, in the order of the table."""
    [hello] = [
        record["frame"] for record in one.tap.records
        if (record["event"], record["actor"]) == ("delivery", "controller")
        and record["type"] == "hello" and record["injected"]
    ]
    assert hello["name"] == plan.node
    places = []
    for kind, run in zip(plan.kinds, plan.runs):
        [place] = [at for at, entry in enumerate(hello["entries"]) if EVIDENCE[kind](hello, entry, run)]
        places.append(place)
    assert places[0] < places[1], (plan, hello["entries"])


def required(one, plan: scheduling.Planting) -> None:
    """Each kind planted raised a cause it requires; a stop among them is all that is committed."""
    found = one.observer.catalogue()
    stops = {kind for kind in plan.kinds if kind in scheduling.STOP_KINDS}
    if stops:
        assert set(found.stop) == stops and found.holds == {}, (found.stop, found.holds)
        return
    assert not found.stop, found.stop
    for kind, run in zip(plan.kinds, plan.runs):
        held = scheduling.UNKNOWN_RUN if kind == "unknown_run" and len(plan.kinds) == 2 else run
        causes = found.holds.get(held, ())
        assert scheduling.REQUIRED[kind] & set(causes), (kind, held, found.holds)


@pytest.mark.parametrize("ordinal", range(contradictions(max(SIZES))), ids=lambda one: "-".join(
    [str(one), *planting(one).kinds]
))
async def test_every_planting_raises_what_it_requires(tmp_path, monkeypatch, ordinal) -> None:
    plan = planting(ordinal)
    one = composed(tmp_path, monkeypatch.setattr, Schedule(1, ordinal))
    one.synced = False  # a process death here discards objects and loses nothing that was written
    try:
        await one.start()
        *before, injection = prefix(plan)
        await one.run(before)
        found = one.observer.catalogue()
        assert not found.stop and not found.holds  # the prefix is a healthy one
        # no launch authority for a planted run is outstanding
        assert all(found.delivery[name] == "accepted" for name in found.assignments)

        assert await one.apply(injection), "nothing was injected"

        required(one, plan)
        if len(plan.kinds) == 2:
            handed_over_in_order(one, plan)
    finally:
        await one.close()
