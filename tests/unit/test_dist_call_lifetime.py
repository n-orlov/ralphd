"""The lifetime of a run service's call (PRD E.1, E.2): its deadlines on the fake clock, its disposal
and its one ending.

The two ends are joined by hand: each frame the controller hands to the writer is given to a worker's
call, and each frame the worker's call releases goes to the controller's two ways in."""

from __future__ import annotations

import json

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist import admin
from ralphd.dist.controller import calling, credit, service
from ralphd.dist.controller.controller import Controller, NodeLink
from ralphd.dist.protocol import calls, frames
from ralphd.dist.worker import serving
from ralphd.testing.distfake.clock import FakeClock

LIMIT = 10
JUST_UNDER = 9.999


class Wire:
    """node-a's link: the controller's account and calls, and a worker's calls at the other end."""

    def __init__(self, places: int = 32, pool: int = 64) -> None:
        self.clock = FakeClock()
        self.controller = Controller(clock=self.clock)
        self.connection = object()
        self.link = NodeLink(
            1, True, attempt=1, connection=self.connection, credit=credit.Account(places, pool)
        )
        self.overdue: list[str] = []
        self.link.service = calling.LinkCalls(
            self.link, clock=self.clock, limit=LIMIT, overdue=self.overdue.append
        )
        self.controller.links["inst-a"] = self.link
        self.table = calls.Calls()  # the worker's
        self.served: dict[int, serving.ServedCall] = {}
        self.sent: list[tuple[str, int]] = []  # what the controller handed over: each type and call
        # whether the worker's end reads and writes its text frames with the protocol's coding, or as
        # plain JSON
        self.real_coding = True

    @property
    def calls(self) -> calling.LinkCalls:
        return self.link.service

    @property
    def account(self) -> credit.Account:
        return self.link.credit

    def open(self) -> calling.Call:
        return self.calls.open("logs", {"run": "run-1"})

    def read(self, message: str) -> frames.Frame:
        """A text frame of the controller, as the worker's end reads it."""
        if self.real_coding:
            return frames.decode_frame(message, sender=frames.CONTROLLER)
        fields = json.loads(message)
        return frames.Frame(fields["type"], fields)

    def write(self, frame_type: str, **fields) -> str:
        """A text frame of the worker's end, as it goes to the controller."""
        fields = {"link": 1, "attempt": 1, **fields}
        if self.real_coding:
            return frames.encode_frame(frame_type, **fields).decode()
        return json.dumps({"type": frame_type, **fields})

    def hand(self, call: calling.Call) -> str:
        """The call's next frame goes to the socket and reaches the worker; its type."""
        message = call.hand()
        assert message is not None
        frame = self.read(message)
        self.sent.append((frame.type, frame["call"]))
        if frame.type == "open":
            self.served[frame["call"]] = serving.ServedCall(frame["call"])
            self.table.opened(frame["call"], self.served[frame["call"]].take)
        else:
            self.table.take(frame["call"], frame)
        return frame.type

    def hand_all(self, call: calling.Call) -> None:
        while call.ready:
            self.hand(call)

    def flush(self, call: calling.Call) -> list[str]:
        """Everything the worker's call may send reaches the controller; the types."""
        sent = []
        while (one := self.served[call.id].pop()) is not None:
            kind, what = one
            sent.append(kind)
            if kind == "data":
                assert service.take_data(
                    self.controller, "inst-a", self.connection, frames.encode_data(call.id, what)
                )
            else:
                self.text(kind, call=call.id, **what)
        return sent

    def text(self, frame_type: str, **fields) -> None:
        message = self.write(frame_type, **fields)
        assert service.take_text(self.controller, None, "node-a", "inst-a", message)

    def started(self, length: int | None) -> calling.Call:
        """A call opened and granted, its head of `length` received. A follower's, of no length, has said
        that there is nothing to send for now, as one that waits for growth does."""
        call = self.open()
        self.hand_all(call)
        self.served[call.id].head(length, {})
        self.flush(call)
        assert call.head is not None
        if length is None:
            self.caught_up(call)
        return call

    def caught_up(self, call: calling.Call) -> None:
        self.served[call.id].mark("cursor", None)
        assert self.flush(call) == ["mark"]

    def send(self, call: calling.Call, body: bytes) -> None:
        self.served[call.id].data(body)
        assert self.flush(call) == ["data"]

    def balanced(self, *held: calling.Call) -> None:
        """The account is whole, and only `held` have places and credit."""
        account = self.account
        assert account.free + account.unreceived + account.untaken == account.pool
        assert account.free == account.pool - sum(call.charge.holding for call in held)
        assert account.taken_places == len(held) == len(self.calls)


# --- each deadline ------------------------------------------------------------------------------------


def test_an_open_not_handed_over_within_the_limit_is_worker_silent_with_no_id() -> None:
    wire = Wire()
    other = wire.started(None)
    call = wire.open()
    wire.clock.advance(JUST_UNDER)
    assert call.outcome is None and call.ready

    wire.clock.advance(1)

    assert call.outcome == calling.WORKER_SILENT and call.changed.is_set()
    assert admin.refusal(call.outcome) == {"ok": False, "status": 503, "reason": "worker_silent"}
    assert call.id is None and wire.link.calls.issued == 1 and call.hand() is None
    assert wire.sent == [("open", 1), ("grant", 1)] and wire.overdue == []
    wire.balanced(other)
    assert other.outcome is None


def test_the_head_deadline_starts_when_the_open_is_handed_over_and_stops_on_the_head() -> None:
    wire = Wire()
    call = wire.open()
    wire.clock.advance(JUST_UNDER)  # waiting for the writer is not the head's time
    wire.hand_all(call)
    wire.clock.advance(JUST_UNDER)
    assert call.outcome is None

    wire.clock.advance(1)

    assert call.outcome == calling.WORKER_SILENT and wire.overdue == []
    assert wire.hand(call) == "cancel"  # the link is left alone

    prompt = wire.started(None)
    wire.clock.advance(100 * LIMIT)
    assert prompt.outcome is None


def test_silence_in_a_body_with_credit_out_counts_from_the_last_progress() -> None:
    wire = Wire()
    call = wire.started(100)
    wire.clock.advance(JUST_UNDER)
    wire.send(call, b"one")
    wire.clock.advance(JUST_UNDER)
    assert call.outcome is None

    wire.clock.advance(1)

    assert call.outcome == calling.WORKER_SILENT and wire.overdue == []
    assert wire.hand(call) == "cancel"


def test_a_top_up_of_credit_does_not_start_the_silence_anew() -> None:
    wire = Wire()
    call = wire.started(10_000)
    wire.send(call, b"one")
    wire.clock.advance(5)
    assert call.take() == b"one" and call.charge.sent > 0
    assert wire.hand(call) == "grant"

    wire.clock.advance(4.999)
    assert call.outcome is None
    wire.clock.advance(0.002)

    assert call.outcome == calling.WORKER_SILENT


def test_credit_that_goes_from_none_to_some_starts_the_silence_anew() -> None:
    wire = Wire(places=1, pool=2)
    call = wire.started(100)
    wire.send(call, b"one")
    wire.send(call, b"two")
    assert call.charge.sent == 0
    wire.clock.advance(100 * LIMIT)  # nothing is outstanding: the client's time, not the worker's
    assert call.outcome is None

    assert call.take() == b"one"
    wire.clock.advance(100 * LIMIT)  # the grant waits for the writer
    assert call.outcome is None
    assert wire.hand(call) == "grant"
    wire.clock.advance(JUST_UNDER)
    assert call.outcome is None
    wire.clock.advance(1)

    assert call.outcome == calling.WORKER_SILENT


def test_a_head_before_the_first_grant_starts_no_silence_until_the_grant_is_handed_over() -> None:
    wire = Wire()
    call = wire.open()
    wire.hand(call)
    wire.served[call.id].head(100, {})
    wire.flush(call)
    wire.clock.advance(100 * LIMIT)
    assert call.outcome is None

    wire.hand(call)
    wire.clock.advance(LIMIT)

    assert call.outcome == calling.WORKER_SILENT


@pytest.mark.parametrize("length", [8, 0])
@pytest.mark.parametrize("ending", ["end", "error", None])
def test_the_ending_is_due_from_the_last_announced_byte_or_an_empty_body_s_head(
    length: int, ending: str | None
) -> None:
    wire = Wire()
    call = wire.started(length)
    if length:
        wire.clock.advance(JUST_UNDER)
        wire.send(call, b"12345678")  # the deadline is the ending's from here
    assert call.charge.sent > 0  # whatever credit is left
    wire.clock.advance(JUST_UNDER)
    assert wire.overdue == []

    if ending is None:
        wire.clock.advance(1)
        assert wire.overdue == [calling.ENDING_OVERDUE]
        return
    wire.text(ending, call=call.id, **({"reason": "busy"} if ending == "error" else {}))
    wire.clock.advance(100 * LIMIT)

    assert wire.overdue == [] and call.outcome == ("end" if ending == "end" else "busy")


def test_a_grant_after_the_last_byte_does_not_start_the_ending_anew() -> None:
    wire = Wire(places=1, pool=2)
    call = wire.started(6)
    wire.send(call, b"one")
    wire.send(call, b"two")
    wire.clock.advance(5)
    assert call.take() == b"one" and wire.hand(call) == "grant"

    wire.clock.advance(5)

    assert wire.overdue == [calling.ENDING_OVERDUE]


@pytest.mark.parametrize("ending", ["end", "error", None])
def test_the_cancel_is_due_from_when_it_is_handed_over(ending: str | None) -> None:
    wire = Wire()
    call = wire.started(None)
    call.leave()
    wire.clock.advance(100 * LIMIT)  # a cancel that waits for the writer has no timer
    assert wire.overdue == [] and wire.account.taken_places == 1
    assert wire.hand(call) == "cancel"
    wire.clock.advance(JUST_UNDER)
    assert wire.overdue == []

    if ending is None:
        wire.clock.advance(1)
        assert wire.overdue == [calling.CANCEL_UNANSWERED]
        return
    wire.text(ending, call=call.id, **({"reason": "cancelled"} if ending == "error" else {}))
    wire.clock.advance(100 * LIMIT)

    assert wire.overdue == [] and call.outcome == calling.LEFT
    wire.balanced()


# --- disposal ------------------------------------------------------------------------------------------


def test_an_unsent_call_given_up_is_removed_with_its_place_and_credit() -> None:
    wire = Wire()
    call = wire.open()
    assert call.charge.unsent > 0

    call.leave()

    assert call.id is None and not call.ready and wire.clock.next_deadline() is None
    assert wire.link.calls.issued == 0
    wire.balanced()


def test_a_live_call_given_up_gets_one_cancel_and_keeps_its_place_until_the_ending() -> None:
    wire = Wire()
    call = wire.started(10_000)
    wire.send(call, b"one")
    on_its_way = frames.encode_data(call.id, b"two")

    call.leave()
    call.leave()

    assert not call.data and call.outcome == calling.LEFT
    assert call.charge.unsent == call.charge.held == 0 and call.charge.sent > 0
    assert wire.hand(call) == "cancel" and not call.ready
    outstanding = call.charge.sent
    assert service.take_data(wire.controller, "inst-a", wire.connection, on_its_way)
    assert not call.data and call.charge.sent == outstanding - 1
    wire.balanced(call)

    wire.flush(call)

    wire.balanced()
    assert wire.clock.next_deadline() is None and call.outcome == calling.LEFT


def test_a_call_given_up_after_its_ending_drops_its_buffer_with_no_cancel() -> None:
    wire = Wire()
    other = other_call(wire)
    call = wire.started(3)
    wire.send(call, b"one")
    wire.served[call.id].end()
    wire.flush(call)
    assert list(call.data) == [b"one"] and call.charge.held == 1
    wire.balanced(call, other)

    call.leave()

    assert not call.data and not call.ready and wire.clock.next_deadline() is None
    assert call.outcome == "end"
    wire.balanced(other)
    undisturbed(wire, other)


def test_the_loss_of_the_link_does_what_is_outstanding_once() -> None:
    wire = Wire()
    complete = wire.started(3)
    wire.send(complete, b"one")
    wire.served[complete.id].end()
    wire.flush(complete)
    cancelled = wire.started(None)
    cancelled.leave()
    wire.hand(cancelled)
    live = wire.started(10_000)
    wire.send(live, b"two")
    unsent = wire.open()

    wire.calls.lose()
    wire.account.lose()

    assert wire.clock.next_deadline() is None
    assert [c.outcome for c in (complete, cancelled, live, unsent)] == [
        "end", calling.LEFT, calling.LINK_LOST, calling.LINK_LOST
    ]
    assert not live.data and list(complete.data) == [b"one"]
    wire.balanced(complete)
    assert complete.take() == b"one"
    wire.balanced()


# --- one ending ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("first", ["the_end", "the_cancel"])
def test_a_cancel_crossing_a_queued_end_gets_one_answer(first: str) -> None:
    wire = Wire()
    call = wire.started(10_000)
    served = wire.served[call.id]
    served.data(b"not yet sent")
    call.leave()
    if first == "the_end":
        served.end()
        wire.hand(call)
    else:
        wire.hand(call)
        served.end()
        served.data(b"late")
        served.error("busy")

    assert wire.flush(call) == (["end"] if first == "the_end" else ["error"])
    assert served.ending == ("end" if first == "the_end" else "error")
    assert call.outcome == calling.LEFT and wire.overdue == []
    wire.balanced()


@pytest.mark.parametrize("ending", ["end", "error"])
def test_an_ending_already_on_its_way_satisfies_the_cancel_and_a_later_one_is_dropped(ending: str) -> None:
    wire = Wire()
    call = wire.started(None)
    call.leave()  # the ending is under way
    wire.text(ending, call=call.id, **({"reason": "busy"} if ending == "error" else {}))
    assert not call.ready and call.hand() is None
    wire.text("error", call=call.id, reason="cancelled")

    assert call.outcome == calling.LEFT
    wire.balanced()


def test_the_client_is_told_the_first_outcome_only() -> None:
    wire = Wire()
    call = wire.started(None)
    wire.served[call.id].error("busy")
    wire.flush(call)
    call.leave()

    assert call.outcome == "busy"


# --- the balance over many calls -------------------------------------------------------------------


def other_call(wire: Wire) -> calling.Call:
    return wire.started(None)


def undisturbed(wire: Wire, other: calling.Call) -> None:
    assert other.outcome is None and wire.overdue == []
    wire.send(other, b"still here")
    assert other.take() == b"still here"
    wire.hand_all(other)


def test_33_heads_in_a_row_that_never_come_leave_the_places_free() -> None:
    wire = Wire()
    other = other_call(wire)
    for _ in range(33):
        call = wire.open()
        wire.hand_all(call)
        wire.clock.advance(LIMIT)
        assert call.outcome == calling.WORKER_SILENT
        assert wire.hand(call) == "cancel"
        assert wire.flush(call) == ["error"]
        wire.balanced(other)
    undisturbed(wire, other)


def test_33_calls_given_up_before_their_open_leave_the_places_free() -> None:
    wire = Wire()
    other = other_call(wire)
    for _ in range(33):
        call = wire.open()
        call.leave()
        assert call.outcome == calling.LEFT and call.id is None
        wire.balanced(other)
    assert wire.link.calls.issued == 1
    undisturbed(wire, other)


def test_33_followers_that_end_in_turn_leave_the_places_free() -> None:
    wire = Wire()
    other = other_call(wire)
    for _ in range(33):
        call = wire.started(None)
        served = wire.served[call.id]
        served.data(b"a line")
        served.mark("cursor", 1)
        served.end()
        assert wire.flush(call) == ["data", "mark", "end"]
        assert call.take() == b"a line" and call.take() is None
        assert call.mark["cursor"] == "cursor" and call.outcome == "end"
        wire.balanced(other)
    undisturbed(wire, other)


def test_an_idle_follower_older_than_each_deadline_stays() -> None:
    wire = Wire()
    other = other_call(wire)
    call = wire.started(None)
    wire.send(call, b"a line")
    wire.caught_up(call)
    assert call.take() == b"a line"
    wire.hand_all(call)

    wire.clock.advance(1000 * LIMIT)

    assert call.outcome is None
    wire.balanced(call, other)
    undisturbed(wire, other)


def test_10_000_short_calls_on_one_link_leave_the_exact_balance() -> None:
    wire = Wire()
    other = other_call(wire)
    for number in range(10_000):
        # the unit tier's time: the worker's end codes 1 call in 20 for real
        wire.real_coding = number % 20 == 0
        call = wire.started(4)
        wire.send(call, b"body")
        wire.served[call.id].end()
        wire.flush(call)
        assert call.take() == b"body" and call.outcome == "end"
        if number % 500 == 0:
            wire.balanced(other)
    wire.real_coding = True
    wire.balanced(other)
    assert wire.link.calls.issued == 10_001
    assert wire.clock.next_deadline() is None
    undisturbed(wire, other)
