"""F.2's disabled runs, rows 1 to 39: each row's witness run again, under the same stimulus, with only
the row's guard (two where the row names two) switched off through the seam.

A run is a kill of the row only if the witness fails the one assertion nominated here for it, whose
message starts with the row's category, and every disabled decision was reached. The witness states
its milestones as assertions before the nominated one, so they held. Anything else is no kill: a
witness that passes, another assertion, and whatever is not an assertion of the witness's own (a crash,
a timeout, a failed setup, `pytest.fail`), which propagates and fails the run.
"""

from __future__ import annotations

import types

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import seam
from tests.component.distributed.test_dist_guard_inventory import MODULES, run_witness, table_rows

pytestmark = pytest.mark.component

# rows that share one assertion
A_RESUMED_GRANT = "J5: a resumed grant was accepted or renewed while another process held the run's lock"
ADMITTED_WHILE_PENDING = "J3: a command was admitted for a pending assignment"
CONTRADICTED_ENTRY = "J5: an entry the launcher's read contradicts was delivered and its run is not held"
UNPROVEN_TUPLE = "J5: a tuple that proves nothing was delivered and its run is not held"
HELD_ANSWERED = "J7: a held run's command was answered"
HOLDER_UNJUDGED = "drain: the holder seen is never judged"

# F.2's row -> the assertion of its witness that the disabled guard fails
NOMINATED: dict[int, str] = {
    1: "J5: an uncertain tail was delivered as a history and its run is not held",
    2: "drain: a missing mark was read as 0 and the required hold was never raised",
    3: "J2: an event past the durable mark was taken",
    4: "J5: a hold with no evidence: the history was only not there yet",
    5: "J5: a gap past a settled history was delivered and its run is not held",
    6: "J5: a gap in the history was delivered and its run is not held",
    7: "J2: the committed history is no longer a prefix of the engine's",
    8: A_RESUMED_GRANT,
    9: A_RESUMED_GRANT,
    10: A_RESUMED_GRANT,
    11: "J3: a command was answered ok and never applied",
    12: ADMITTED_WHILE_PENDING,
    13: ADMITTED_WHILE_PENDING,
    14: "J3: a command was applied after its negative answer",
    15: "drain: nothing asks the worker for the answer of a settled run's command",
    16: "J3: a command binding did not stay as first committed",
    17: "J3: a finished record's abort read as never run",
    18: "J3: the abort that stopped the engine says it did not",
    19: "J3: the retried abort says it did not stop the engine",
    20: CONTRADICTED_ENTRY,
    21: CONTRADICTED_ENTRY,
    22: "J5: a frame the launcher's read contradicts was delivered and its run is not held",
    23: UNPROVEN_TUPLE,
    24: "J5: a second tuple was delivered and its run is not held",
    25: UNPROVEN_TUPLE,
    26: "J5: a run held by an earlier step has its tuple unjudged",
    27: "J5: an unlisted pair passes for ordinary",
    28: "drain: a refused start reaches no tuple, so its run never ends and is never held",
    29: HELD_ANSWERED,
    30: "J7: a held run's delivery was taken as accepted",
    31: HELD_ANSWERED,
    32: "J5: a stop cause was left out",
    33: "J5: an event past a settled history of a held run was delivered and its cause not recorded",
    34: "J7: a worker with no authority asked for a start under a hold",
    35: "J1: a start asked for with no authority since the worker started",
    36: HOLDER_UNJUDGED,
    37: "J5: the holder seen beside a completed record is never judged",
    38: HOLDER_UNJUDGED,
    39: "drain: a running run with no record is never settled or held",
}


def kill_problems(
    category: str, guards: list[str], nominated: str, failed: list[AssertionError], bypassed: dict[str, int]
) -> list[str]:
    """Why a disabled run is no kill of its row (empty: it is one)."""
    found = [f"the decision of {guard} was not reached disabled" for guard in guards if not bypassed.get(guard)]
    if not failed:
        return [*found, "the witness passed"]
    said = str(failed[0]).partition("\n")[0]
    if not nominated.startswith(f"{category}: "):
        found.append(f"the nominated assertion is not one of {category}: {nominated}")
    if said != nominated:
        found.append(f"another assertion failed: {said}")
    return found


def disabled_run(guards: list[str], node: str, request: pytest.FixtureRequest) -> list[AssertionError]:
    """What the witness at `node` fails with `guards` disabled."""
    seam.reset_hits()
    failed: list[AssertionError] = []
    with seam.disabled(*guards):
        run_witness(node, request, failed)
    return failed


def rows() -> list:
    return [
        pytest.param(row, id=f"row{row:02d}-{table_rows()[row - 1][2].rpartition('[')[2].rstrip(']')}")
        for row in range(1, 40)
    ]


@pytest.mark.parametrize("row", rows())
def test_disabled_guard_is_killed(row: int, request: pytest.FixtureRequest) -> None:
    guards, category, node = table_rows()[row - 1]

    failed = disabled_run(guards, node, request)

    assert kill_problems(category, guards, NOMINATED[row], failed, seam.bypassed()) == []


def test_every_row_from_1_to_39_has_its_nomination_in_its_category() -> None:
    assert sorted(NOMINATED) == list(range(1, 40))
    wrong = [row for row, said in NOMINATED.items() if not said.startswith(f"{table_rows()[row - 1][1]}: ")]
    assert wrong == []
    assert [row for row in NOMINATED if len(table_rows()[row - 1][0]) == 2] == [25, 30]


@pytest.mark.parametrize(
    "said, bypassed, reported",
    [
        (None, 1, "the witness passed"),
        ("J5: the nominated one\nassert False", 0, "was not reached disabled"),
        ("J5: another one\nassert False", 1, "another assertion failed"),
        ("assert False", 1, "another assertion failed"),
    ],
    ids=["passed", "not_reached", "other_assertion", "unnamed_assertion"],
)
def test_what_is_no_kill_is_reported(said: str | None, bypassed: int, reported: str) -> None:
    failed = [] if said is None else [AssertionError(said)]

    (problem,) = kill_problems("J5", ["a_guard"], "J5: the nominated one", failed, {"a_guard": bypassed})

    assert reported in problem


def test_a_nomination_outside_the_category_is_no_kill() -> None:
    (problem,) = kill_problems("J5", ["a_guard"], "J3: it", [AssertionError("J3: it")], {"a_guard": 1})

    assert "not one of J5" in problem


def test_each_of_two_guards_must_be_reached() -> None:
    (problem,) = kill_problems("J5", ["one", "two"], "J5: it", [AssertionError("J5: it")], {"one": 1})

    assert "of two" in problem


def crashes() -> None:
    raise RuntimeError("a crash")


def times_out() -> None:
    pytest.fail("Timeout")


def never_set_up(broken) -> None:
    raise NotImplementedError


@pytest.fixture
def broken():
    raise AssertionError("J5: a failed setup")


@pytest.mark.parametrize(
    "function, raised",
    [(crashes, RuntimeError), (times_out, pytest.fail.Exception), (never_set_up, AssertionError)],
    ids=["crash", "timeout", "setup_failure"],
)
def test_what_is_not_the_witness_s_own_assertion_propagates(
    function, raised, request: pytest.FixtureRequest, monkeypatch
) -> None:
    monkeypatch.setitem(MODULES, "test_planted", types.SimpleNamespace(test_it=function, broken=broken))
    failed: list[AssertionError] = []

    with pytest.raises(raised):
        run_witness("test_planted.py::test_it", request, failed)

    assert failed == []
