"""The witnesses of the guards of a link's credit account: ``credit_conserved``,
``credit_bounds_sender``, ``credit_reserved_per_call`` and ``credit_freed_when_consumed`` (PRD E.2).

Each is on the account itself, the frames a client has not taken in a queue of the witness's own."""

from __future__ import annotations

from collections import deque

import pytest

from ralphd.dist.controller import credit
from ralphd.testing.distfake import nominated

pytestmark = pytest.mark.component

PLACES, POOL = 32, 64


def opened(account: credit.Account, call: int) -> tuple[credit.Charge, int]:
    """One call, its `open` and its first grant handed to the socket."""
    charge = account.open()
    account.opened(charge, call)
    return charge, account.grant(charge)


@pytest.mark.parametrize("variant", ["a_frame_its_client_has_not_taken"])
def test_guard_credit_conserved(variant: str) -> None:
    account = credit.Account(PLACES, POOL)
    charge, granted = opened(account, 1)
    queue: deque[bytes] = deque()

    with nominated.transition():
        assert account.received(1)
        queue.append(b"frame")

    assert account.free + (granted - 1) + len(queue) == POOL, (
        "service: the credit account does not balance with a frame its client has not taken"
    )
    queue.popleft()
    account.taken(charge)
    assert account.free + account.unreceived == POOL


@pytest.mark.parametrize("variant", ["a_frame_past_its_credit"])
def test_guard_credit_bounds_sender(variant: str) -> None:
    account = credit.Account(PLACES, POOL)
    _, granted = opened(account, 1)
    queue = deque(b"frame" for _ in range(granted))
    while queue:
        queue.popleft()
        account.received(1)

    ended = False
    with nominated.transition():
        try:
            account.received(1)  # one more than was granted
        except credit.Excess:
            ended = True

    assert ended, "service: a data frame past its call's credit did not end the link"


@pytest.mark.parametrize("variant", ["every_other_call_full"])
def test_guard_credit_reserved_per_call(variant: str) -> None:
    account = credit.Account(PLACES, POOL)
    held: dict[int, deque[bytes]] = {}
    with nominated.transition():
        for call in range(1, PLACES):  # each holds all it can: its client takes nothing more
            charge, granted = opened(account, call)
            held[call] = deque(b"frame" for _ in range(granted))
            for _ in held[call]:
                account.received(call)
            account.takes(charge, False)
        _, found = opened(account, PLACES)

    assert found >= 1, "service: a new call found no frame of its own with every other call full"


@pytest.mark.parametrize("variant", ["an_end_ahead_of_a_slow_client"])
def test_guard_credit_freed_when_consumed(variant: str) -> None:
    account = credit.Account(PLACES, POOL)
    charge, _ = opened(account, 1)
    queue: deque[bytes] = deque()
    for _ in range(3):
        account.received(1)
        queue.append(b"frame")

    with nominated.transition():
        account.ended(1)

    assert (account.free, account.taken_places) == (POOL - len(queue), 1), (
        "service: an ending ahead of a slow client did not leave what it holds charged"
    )
    while queue:
        queue.popleft()
        account.taken(charge)
    assert (account.free, account.taken_places) == (POOL, 0)
