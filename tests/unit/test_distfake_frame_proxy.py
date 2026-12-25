"""The frame fault proxy: what each mode does to a sequence of frames, and release onto a superseded link."""

from __future__ import annotations

import logging

import pytest

from ralphd.dist.protocol import frames
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.proxy import MODES, FrameProxy, LinkRefused, of_type

W, C = frames.WORKER, frames.CONTROLLER
SEQUENCE = ["f1", "f2", "f3", "f4", "f5", "f6"]


class End:
    """A sink that records what reached it, in order."""

    def __init__(self) -> None:
        self.got: list[str] = []

    def frame(self, data) -> None:
        self.got.append(data)

    def eof(self) -> None:
        self.got.append("<eof>")

    def closed(self) -> None:
        self.got.append("<closed>")


def _link(proxy: FrameProxy, name: str = "node-a"):
    worker, controller = End(), End()
    return proxy.open(name, worker, controller), worker, controller


def _send(link, *data: str, sender: str = W) -> None:
    for one in data:
        link.send(sender, one)


def test_the_modes_are_the_nine_named():
    assert MODES == ("pass", "drop", "duplicate", "reorder", "delay", "cut", "stall", "blackhole", "half-close")


def test_the_seed_is_logged_and_kept(caplog):
    with caplog.at_level(logging.INFO, logger="ralphd.testing.distfake.proxy"):
        given, drawn = FrameProxy(seed=4711), FrameProxy()
    assert given.seed == 4711
    assert [record.getMessage() for record in caplog.records] == [
        "frame proxy seed 4711",
        f"frame proxy seed {drawn.seed}",
    ]


def test_pass_delivers_every_frame_once_in_order_both_ways():
    link, worker, controller = _link(FrameProxy(seed=1))
    _send(link, *SEQUENCE)
    _send(link, *SEQUENCE, sender=C)
    assert controller.got == SEQUENCE
    assert worker.got == SEQUENCE


def test_a_frame_sent_from_inside_a_delivery_keeps_its_turn():
    proxy = FrameProxy(seed=1)
    order: list[str] = []

    class Echo(End):
        def frame(self, data) -> None:
            order.append(f"in {data}")
            link.send(C, f"re {data}")
            order.append(f"out {data}")

    class Note(End):
        def frame(self, data) -> None:
            order.append(data)

    link = proxy.open("node-a", Note(), Echo())
    link.send(W, "f1")
    assert order == ["in f1", "out f1", "re f1"]


def test_drop_loses_only_what_the_rule_takes():
    proxy = FrameProxy(seed=1)
    link, worker, controller = _link(proxy)
    rule = proxy.set_mode("drop", sender=W, match=lambda data: data in ("f2", "f5", "f6"), count=2)
    _send(link, *SEQUENCE)
    _send(link, "f2", sender=C)
    assert controller.got == ["f1", "f3", "f4", "f6"]
    assert worker.got == ["f2"]
    assert rule.applied == 2
    assert [(lost.data, lost.why) for lost in proxy.lost] == [("f2", "drop"), ("f5", "drop")]


def test_match_by_frame_type_reads_the_frame():
    proxy = FrameProxy(seed=1)
    link, _, controller = _link(proxy)
    beat = frames.encode_frame("heartbeat", link=1, attempt=1)
    nack = frames.encode_frame("nack", link=1, attempt=1, missing=2)
    proxy.set_mode("drop", match=of_type("heartbeat"))
    for data in (beat, nack, b"not a frame", beat):
        link.send(W, data)
    assert controller.got == [nack, b"not a frame"]


def test_a_probability_is_decided_by_the_seed():
    def run(seed: int) -> list[str]:
        proxy = FrameProxy(seed=seed)
        link, _, controller = _link(proxy)
        proxy.set_mode("drop", probability=0.5)
        _send(link, *[f"f{n}" for n in range(40)])
        return controller.got

    assert run(7) == run(7)
    assert run(7) != run(8)
    assert 0 < len(run(7)) < 40


def test_duplicate_delivers_each_frame_twice():
    proxy = FrameProxy(seed=1)
    link, _, controller = _link(proxy)
    proxy.set_mode("duplicate", count=2)
    _send(link, "f1", "f2", "f3")
    assert controller.got == ["f1", "f1", "f2", "f2", "f3"]


@pytest.mark.parametrize("seed", range(20))
def test_reorder_delivers_each_window_in_another_order(seed):
    proxy = FrameProxy(seed=seed)
    link, _, controller = _link(proxy)
    proxy.set_mode("reorder", window=3)
    _send(link, "f1", "f2")
    assert controller.got == []
    assert [(held.data, held.why) for held in proxy.held()] == [("f1", "reorder"), ("f2", "reorder")]
    _send(link, "f3", "f4", "f5", "f6")
    first, second = controller.got[:3], controller.got[3:]
    assert sorted(first) == ["f1", "f2", "f3"] and first != ["f1", "f2", "f3"]
    assert sorted(second) == ["f4", "f5", "f6"] and second != ["f4", "f5", "f6"]
    assert proxy.held() == []


def test_reorder_flushes_a_short_window_when_its_count_is_spent_or_on_pass():
    proxy = FrameProxy(seed=1)
    link, _, controller = _link(proxy)
    proxy.set_mode("reorder", window=4, count=2)
    _send(link, "f1", "f2", "f3")
    assert controller.got == ["f2", "f1", "f3"]
    proxy.set_mode("reorder", window=4)
    _send(link, "f4", "f5")
    proxy.set_mode("pass")
    assert controller.got[3:] == ["f5", "f4"]


def test_held_frames_can_be_released_in_any_order():
    proxy = FrameProxy(seed=1)
    link, _, controller = _link(proxy)
    proxy.set_mode("delay", count=3)
    _send(link, *SEQUENCE[:4])
    assert controller.got == ["f4"]
    one, two, three = proxy.held()
    for held in (three, one, two):
        proxy.release(held)
    assert controller.got == ["f4", "f3", "f1", "f2"]
    with pytest.raises(ValueError, match="not held"):
        proxy.release(one)


def test_delay_delivers_when_the_clock_reaches_it_and_not_before():
    clock = FakeClock()
    proxy = FrameProxy(seed=1, clock=clock)
    link, _, controller = _link(proxy)
    proxy.set_mode("delay", seconds=10, match=lambda data: data == "f1")
    _send(link, "f1", "f2")
    proxy.set_mode("pass")  # lifts the rule; the frame already delayed stays delayed
    _send(link, "f3")
    clock.advance(9.9)
    assert controller.got == ["f2", "f3"]
    clock.advance(0.1)
    assert controller.got == ["f2", "f3", "f1"]
    assert proxy.held() == []


def test_a_drawn_delay_is_decided_by_the_seed():
    def deadline(seed: int) -> float:
        clock = FakeClock()
        proxy = FrameProxy(seed=seed, clock=clock)
        link, _, _ = _link(proxy)
        proxy.set_mode("delay", seconds=(1.0, 5.0))
        link.send(W, "f1")
        return clock.next_deadline()

    assert deadline(3) == deadline(3) != deadline(4)
    assert 1.0 <= deadline(3) <= 5.0


def test_delay_past_a_reconnect_arrives_on_the_superseded_link():
    clock = FakeClock()
    proxy = FrameProxy(seed=1, clock=clock)
    old, _, old_controller = _link(proxy)
    proxy.set_mode("delay", seconds=60, count=1)
    _send(old, "f1")
    proxy.set_mode("cut", notify=(W,))
    proxy.set_mode("pass")
    new, _, new_controller = _link(proxy)
    _send(new, "f2")
    clock.advance(60)
    assert old.superseded and not new.superseded
    assert old_controller.got == ["f1"]
    assert new_controller.got == ["f2"]


def test_a_held_frame_is_released_onto_a_superseded_link():
    proxy = FrameProxy(seed=1)
    old, old_worker, old_controller = _link(proxy)
    proxy.set_mode("delay")
    _send(old, "welcome", sender=C)
    _send(old, "events")
    proxy.set_mode("cut", notify=(W,))
    proxy.set_mode("pass")
    _, new_worker, new_controller = _link(proxy)
    welcome, events = proxy.held()
    assert welcome.link is old and events.link.superseded
    proxy.release(events)
    proxy.release(welcome)
    assert old_controller.got == ["events"]
    assert old_worker.got == ["<closed>", "welcome"]
    assert new_controller.got == new_worker.got == []


def test_cut_closes_both_ends_loses_what_follows_and_refuses_until_pass():
    proxy = FrameProxy(seed=1)
    link, worker, controller = _link(proxy)
    other, _, other_controller = _link(proxy, "node-b")
    _send(link, "f1")
    proxy.set_mode("cut", name="node-a")
    _send(link, "f2")
    _send(link, "f3", sender=C)
    _send(other, "g1")
    assert controller.got == ["f1", "<closed>"]
    assert worker.got == ["<closed>"]
    assert [(lost.data, lost.why) for lost in proxy.lost] == [("f2", "down"), ("f3", "down")]
    assert other_controller.got == ["g1"]
    with pytest.raises(LinkRefused):
        proxy.open("node-a", End(), End())
    proxy.set_mode("pass")
    fresh, _, fresh_controller = _link(proxy)
    _send(fresh, "f4")
    assert fresh_controller.got == ["f4"]


@pytest.mark.parametrize("seconds", [1, 30, 600, 6 * 3600])
def test_a_timed_cut_ends_on_the_clock(seconds):
    clock = FakeClock()
    proxy = FrameProxy(seed=1, clock=clock)
    proxy.set_mode("cut", seconds=seconds)
    clock.advance(seconds - 0.5)
    assert proxy.refuses("node-a")
    clock.advance(0.5)
    assert not proxy.refuses("node-a")


def test_stall_holds_frames_and_the_close_and_delivers_them_in_order_on_pass():
    proxy = FrameProxy(seed=1)
    link, worker, controller = _link(proxy)
    proxy.set_mode("stall")
    _send(link, "f1", "f2")
    _send(link, "g1", sender=C)
    _send(link, "f3")
    assert controller.got == worker.got == []
    assert [held.why for held in proxy.held()] == ["stall"] * 4
    link.close(W)
    assert controller.got == []  # the controller's end is not told yet
    proxy.set_mode("pass")
    assert controller.got == ["f1", "f2", "f3", "<closed>"]
    assert worker.got == []  # it closed: what was on its way to it is lost
    assert [(lost.data, lost.why) for lost in proxy.lost] == [("g1", "down")]


def test_a_stall_of_one_direction_leaves_the_other_flowing():
    proxy = FrameProxy(seed=1)
    link, worker, controller = _link(proxy)
    proxy.set_mode("stall", sender=W)
    _send(link, "f1")
    _send(link, "g1", sender=C)
    assert (controller.got, worker.got) == ([], ["g1"])
    proxy.set_mode("pass", sender=W)
    assert controller.got == ["f1"]


def test_blackhole_swallows_everything_and_tells_no_end_until_pass_cuts():
    proxy = FrameProxy(seed=1)
    link, worker, controller = _link(proxy)
    _send(link, "f1")
    proxy.set_mode("blackhole")
    _send(link, "f2")
    _send(link, "g1", sender=C)
    link.close(W)
    assert (controller.got, worker.got) == (["f1"], [])
    assert proxy.held() == []
    proxy.set_mode("pass")
    assert (controller.got, worker.got) == (["f1", "<closed>"], [])
    assert [(lost.data, lost.why) for lost in proxy.lost] == [("f2", "blackhole"), ("g1", "blackhole")]
    assert not proxy.refuses("node-a")


def test_half_close_ends_one_direction_after_what_was_sent():
    proxy = FrameProxy(seed=1)
    link, worker, controller = _link(proxy)
    _send(link, "f1", "f2")
    proxy.set_mode("half-close", sender=W)
    _send(link, "f3")
    _send(link, "g1", sender=C)
    assert controller.got == ["f1", "f2", "<eof>"]
    assert worker.got == ["g1"]
    assert [(lost.data, lost.why) for lost in proxy.lost] == [("f3", "down")]


def test_half_close_behind_a_stall_arrives_after_the_stalled_frames():
    proxy = FrameProxy(seed=1)
    link, _, controller = _link(proxy)
    proxy.set_mode("stall")
    _send(link, "f1")
    proxy.set_mode("half-close", sender=W)
    assert controller.got == []
    proxy.set_mode("pass")
    assert controller.got == ["f1", "<eof>"]


@pytest.mark.parametrize(
    ("mode", "options", "message"),
    [
        ("sever", {}, "unknown mode"),
        ("drop", {"sender": "launcher"}, "unknown sender"),
        ("drop", {"seconds": 1}, "takes no seconds"),
        ("stall", {"count": 1}, "takes no count"),
        ("half-close", {}, "needs a sender"),
        ("cut", {"sender": W}, "both directions"),
        ("cut", {"notify": ("launcher",)}, "notify"),
        ("reorder", {"window": 1}, "at least 2"),
        ("delay", {"seconds": 1}, "needs a clock"),
    ],
)
def test_a_wrong_request_is_refused(mode, options, message):
    with pytest.raises(ValueError, match=message):
        FrameProxy(seed=1).set_mode(mode, **options)
