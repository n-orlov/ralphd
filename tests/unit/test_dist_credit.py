"""A link's credit account and the controller's clients (PRD E.2).

The property test runs random sequences of the account's steps against queues of its own: what a worker
was granted and has sent, what is on the wire and what a client holds. Its seed is logged, and
``RALPHD_DIST_CREDIT_SEED`` replays one."""

from __future__ import annotations

import os
import random
from collections import Counter, deque
from types import SimpleNamespace

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist import admin
from ralphd.dist.controller import credit, service
from ralphd.dist.controller.controller import Controller, NodeLink
from ralphd.dist.protocol import frames
from ralphd.dist.protocol.clock import SystemClock

PLACES, POOL = 32, 64
SEEDS = [int(one) for one in os.environ.get("RALPHD_DIST_CREDIT_SEED", "1 2 3 4 5 6").split()]
BUSY = {"ok": False, "status": 503, "reason": "busy"}


def opened(account: credit.Account, call: int) -> credit.Charge:
    charge = account.open()
    account.opened(charge, call)
    account.grant(charge)
    return charge


def receive(account: credit.Account, call: int, frames_: int) -> None:
    for _ in range(frames_):
        assert account.received(call)


def refused(ask) -> dict:
    with pytest.raises(admin.Refused) as caught:
        ask()
    return admin.refusal(caught.value.reason)


def test_the_limits_left_out_are_32_calls_64_frames_and_256_clients() -> None:
    account = NodeLink(1, True).credit
    assert (account.places, account.pool, account.free) == (PLACES, POOL, POOL)
    assert Controller(clock=SystemClock()).clients.limit == 256


def test_a_call_past_the_places_of_its_link_is_busy() -> None:
    account = credit.Account(PLACES, POOL)
    charges = [account.open() for _ in range(PLACES)]

    assert refused(account.open) == BUSY
    assert account.taken_places == PLACES
    account.give_up(charges[0])
    assert account.open() is not None


def test_a_client_past_the_controller_s_limit_is_busy() -> None:
    clients = credit.Clients(256)
    for _ in range(256):
        clients.enter()

    assert refused(clients.enter) == BUSY
    clients.leave()
    clients.enter()
    assert clients.count == 256


def test_a_call_alone_is_lent_the_lent_half_beside_its_own_frame() -> None:
    account = credit.Account(PLACES, POOL)
    charge = account.open()

    assert account.grant(charge) == 0, "no credit goes out before the open"
    account.opened(charge, 1)
    assert account.grant(charge) == 1 + (POOL - PLACES)
    assert account.grant(charge) == 0 and account.free == POOL - 33


def test_shares_are_equal_and_shrink_only_as_frames_return() -> None:
    account = credit.Account(PLACES, POOL)
    first = opened(account, 1)
    second = opened(account, 2)
    # the second found its own frame, and nothing of the first is taken back
    assert (first.holding, second.holding) == (33, 1)
    receive(account, 1, 33)
    receive(account, 2, 1)

    account.taken(first, 16)
    assert (first.holding, second.holding) == (17, 1 + 16)
    account.taken(first, 17)
    account.grant(first)
    account.grant(second)
    assert (first.holding, second.holding) == (17, 17)


@pytest.mark.parametrize("unused, takers", [(2, 2), (3, 2), (6, 3), (20, 3), (32, 5)])
def test_what_an_ended_call_did_not_use_goes_in_equal_shares_to_the_others(unused: int, takers: int) -> None:
    account = credit.Account(PLACES, POOL)
    slow = opened(account, 1)
    receive(account, 1, 33 - unused)  # its client takes none of them
    others = [opened(account, call) for call in range(2, 2 + takers)]
    assert [other.holding for other in others] == [1] * takers

    account.ended(1)

    assert [account.grant(other) for other in others] == [unused // takers] * takers
    assert slow.held == 33 - unused


def test_frames_that_return_one_at_a_time_go_to_the_calls_that_hold_least() -> None:
    account = credit.Account(PLACES, POOL)
    first = opened(account, 1)
    others = [opened(account, call) for call in (2, 3)]
    receive(account, 1, 33)

    for returned in range(1, 21):
        account.taken(first)
        assert first.holding == 33 - returned
        assert sorted(other.holding - 1 for other in others) == [returned // 2, (returned + 1) // 2]
    account.taken(first)  # 32 frames, 3 calls: 10 each, and 2 stay free beside those set aside
    account.taken(first)
    assert [charge.lent for charge in (first, *others)] == [10, 10, 10]


def test_a_call_whose_client_takes_nothing_is_lent_nothing() -> None:
    account = credit.Account(PLACES, POOL)
    slow = account.open()
    account.takes(slow, False)
    account.opened(slow, 1)
    receive(account, 1, account.grant(slow))
    account.taken(slow, slow.held)
    assert slow.holding == 1  # its own frame alone, once what it was lent has returned

    other = opened(account, 2)
    assert other.holding == 33
    account.takes(slow, True)
    assert slow.holding == 1  # until a frame of the other returns
    receive(account, 2, 33)
    account.taken(other, 33)
    assert (slow.holding, other.holding) == (17, 17)


def test_an_end_ahead_of_a_slow_client_frees_the_grant_at_once_and_the_rest_when_taken() -> None:
    account = credit.Account(PLACES, POOL)
    charge = opened(account, 1)
    receive(account, 1, 3)

    account.ended(1)

    assert (account.free, account.unreceived, account.untaken, account.taken_places) == (POOL - 3, 0, 3, 1)
    account.taken(charge, 2)
    assert (account.free, account.taken_places) == (POOL - 1, 1)
    account.taken(charge)
    assert (account.free, account.taken_places) == (POOL, 0)


def test_a_call_given_up_is_free_at_once_but_for_what_its_worker_may_still_send() -> None:
    account = credit.Account(PLACES, POOL)
    unsent = account.open()
    assert account.give_up(unsent) is False
    assert (account.free, account.taken_places) == (POOL, 0)

    ended = opened(account, 1)
    receive(account, 1, 2)
    account.ended(1)
    assert account.give_up(ended) is False
    assert (account.free, account.taken_places) == (POOL, 0)

    live = opened(account, 2)
    receive(account, 2, 2)
    assert account.give_up(live) is True and account.give_up(live) is False
    assert (account.free, account.unreceived, account.untaken, account.taken_places) == (POOL - 31, 31, 0, 1)
    assert account.received(2) is False  # on its way when the cancel was sent: counted, and dropped
    assert account.free == POOL - 30
    account.ended(2)
    assert (account.free, account.taken_places) == (POOL, 0)
    account.taken(live)  # a write that was under way finishes: what was dropped is free already
    assert account.free == POOL


def test_a_lost_link_ends_every_call_and_leaves_what_was_received_charged() -> None:
    account = credit.Account(PLACES, POOL)
    buffered = opened(account, 1)
    receive(account, 1, 4)
    account.open()  # its open not handed over
    account.give_up(opened(account, 2))

    account.lose()

    assert (account.free, account.unreceived, account.untaken, account.taken_places) == (POOL - 4, 0, 4, 1)
    account.taken(buffered, 4)
    assert (account.free, account.taken_places) == (POOL, 0)


# ---- random sequences -------------------------------------------------------------------------------


class Call:
    """What the two ends hold of one call, counted by the test."""

    def __init__(self, charge: credit.Charge) -> None:
        self.charge = charge
        self.id: int | None = None
        self.credit = 0  # what the worker may still send
        self.wire: deque[str] = deque()  # what it sent and has not come
        self.said = False  # its ending is sent
        self.unreceived = 0  # credit handed to the socket, the frames not come
        self.queue = 0  # the frames the client holds
        self.ended = self.cancelled = False

    @property
    def gone(self) -> bool:
        """It holds no place any more."""
        if self.cancelled:
            return self.ended
        return self.ended and not self.queue


class Link:
    """One link's account behind the controller's two ways in, and the calls on it."""

    def __init__(self, places: int, pool: int) -> None:
        self.account = credit.Account(places, pool)
        self.connection = object()
        self.node = NodeLink(1, True, attempt=1, connection=self.connection, credit=self.account)
        self.controller = SimpleNamespace(links={"node-a": self.node})
        self.calls: list[Call] = []
        self.lost = False
        self.unsent: dict[Call, int] = {}  # each call's waiting grant after the step before

    def data(self, call: int) -> bool:
        """One data frame of `call` comes; false when it ends the link."""
        return service.take_data(self.controller, "node-a", self.connection, frames.encode_data(call, b"body"))

    def ending(self, call: int, kind: str) -> bool:
        fields = {"reason": "busy"} if kind == "error" else {}
        message = frames.encode_frame(kind, link=1, attempt=1, call=call, **fields).decode()
        return service.take_text(self.controller, None, "node-a", "inst-a", message)

    def open(self) -> None:
        if len(self.calls) == self.account.places:
            assert refused(self.account.open) == BUSY
            return
        self.calls.append(Call(self.account.open()))

    def hand_open(self, one: Call) -> None:
        def take(what) -> None:
            if isinstance(what, bytes):
                one.queue += 1

        one.id = self.node.calls.issue(take)
        self.account.opened(one.charge, one.id)

    def grant(self, one: Call) -> None:
        granted = self.account.grant(one.charge)
        one.credit += granted
        one.unreceived += granted

    def arrive(self, one: Call) -> None:
        item = one.wire.popleft()
        if item == "data":
            one.unreceived -= 1
            assert self.data(one.id), "a frame its call had credit for ended the link"
        else:
            assert self.ending(one.id, item)
            one.ended, one.unreceived, one.credit = True, 0, 0

    def give_up(self, one: Call) -> None:
        cancel = self.account.give_up(one.charge)
        assert cancel == (one.id is not None and not one.ended and not one.cancelled)
        one.queue = 0
        if cancel:
            one.cancelled = True
        elif not one.cancelled:
            one.ended, one.unreceived = True, 0

    def take(self, one: Call, count: int) -> None:
        self.account.taken(one.charge, count)
        one.queue -= count

    def lose(self) -> None:
        self.account.lose()
        self.lost = True
        for one in self.calls:
            one.wire.clear()
            one.ended, one.unreceived, one.credit = True, 0, 0
            if one.id is None or one.cancelled:
                one.queue = 0

    def step(self, rng: random.Random) -> str:
        """One step of what can be done now, and its name."""
        self.calls = [one for one in self.calls if not one.gone]
        if self.lost:
            can = [("take", one, 4) for one in self.calls] + [("give_up", one, 1) for one in self.calls]
        else:
            can = [("open", None, 8), ("lose", None, 0.3)]
            for one in self.calls:
                if one.ended:
                    can += [("take", one, 3), ("give_up", one, 0.3)]
                    continue
                can += [("give_up", one, 0.3), ("takes", one, 1)]
                if one.id is None:
                    can.append(("hand_open", one, 4))
                    continue
                can.append(("grant", one, 4))
                if one.wire:
                    can.append(("arrive", one, 8))
                if not one.said:
                    can += [("send", one, 4 * min(one.credit, 3)), ("end", one, 0.3), ("error", one, 0.2)]
                    if not one.credit and not one.wire:
                        can.append(("excess", one, 0.05))
                if one.queue:
                    can.append(("take", one, 3))
        can = [each for each in can if each[2] and (each[0] != "take" or each[1].queue)]
        if not can:
            return "idle"
        ((name, one, _),) = rng.choices(can, weights=[weight for _, _, weight in can])
        if name == "open":
            self.open()
        elif name == "takes":
            self.account.takes(one.charge, rng.random() < 0.6)
        elif name == "send":
            one.credit -= 1
            one.wire.append("data")
        elif name in ("end", "error"):
            one.said = True
            one.wire.append(name)
        elif name == "excess":
            assert not self.data(one.id), "a frame past its call's credit left the link up"
            self.lose()
        elif name == "take":
            self.take(one, rng.randint(1, one.queue))
        elif name == "lose":
            self.lose()
        else:
            getattr(self, name)(one)
        return name

    def check(self) -> None:
        account = self.account
        here = [one for one in self.calls if not one.gone]
        waiting = sum(one.charge.unsent for one in here)
        assert account.free + waiting + sum(one.unreceived + one.queue for one in here) == account.pool
        assert account.free >= 0 and account.taken_places == len(here) <= account.places
        # a place that holds nothing, open or not, has its frame free
        holding = sum(1 for one in here if one.charge.unsent + one.unreceived + one.queue)
        assert account.free >= account.places - holding
        if not self.lost:
            self.check_shares(here, account.free - (account.places - holding))

    def check_shares(self, here: list[Call], left: int) -> None:
        """What is lent is in equal shares to the calls whose client takes data, `left` frames being free
        to lend: a call is below its share only while there is none, and one that was just granted credit
        is level with the call that holds least."""
        lent = {one: max(0, one.charge.unsent + one.unreceived + one.queue - 1) for one in here}
        takers = [one for one in here if one.charge.taking and not (one.ended or one.cancelled)]
        for one in here:
            if one in takers and one.charge.unsent > self.unsent.get(one, 0) and lent[one]:
                assert lent[one] - min(lent[other] for other in takers) <= (0 if left else 1)
        if takers:
            others = sum(count for one, count in lent.items() if one not in takers)
            share = (self.account.pool - self.account.places - others) // len(takers)
            assert left == 0 or min(lent[one] for one in takers) >= share
        self.unsent = {one: one.charge.unsent for one in here}


@pytest.mark.parametrize("places, pool", [(3, 6), (4, 13), (PLACES, POOL)])
@pytest.mark.parametrize("seed", SEEDS)
def test_the_account_balances_after_every_step_of_random_sequences(seed: int, places: int, pool: int) -> None:
    print(f"credit seed {seed}")
    rng = random.Random(seed * 1000 + places)
    done: Counter[str] = Counter()
    link = Link(places, pool)
    for step in range(3000):
        name = link.step(rng)
        done[name] += 1
        try:
            link.check()
        except AssertionError as error:
            raise AssertionError(f"seed {seed}, step {step} ({name}): {error}") from None
        if link.lost and (name == "idle" or rng.random() < 0.05):
            link = Link(places, pool)
    steps = "open hand_open grant send arrive take takes give_up end error lose excess"
    assert set(steps.split()) <= set(done), f"seed {seed}: {done}"
