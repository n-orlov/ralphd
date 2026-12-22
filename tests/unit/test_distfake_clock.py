"""The fake clock (PRD Decision 2): timers run in deadline order, on advance only."""

from __future__ import annotations

import asyncio
import functools
import inspect
import types

import pytest

from ralphd.dist.controller.controller import Controller
from ralphd.dist.protocol import clock as real_clock
from ralphd.dist.worker.worker import Worker
from ralphd.testing.distfake import clock as fake_clock
from ralphd.testing.distfake.clock import FakeClock
from tests.below_e2e_ratchets import fake_clock_offences


async def _turn_the_loop() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


def _recorder(clock: FakeClock, fired: list, name: str):
    return lambda: fired.append((name, clock.monotonic()))


def test_timers_fire_in_deadline_order_and_ties_in_arming_order():
    clock = FakeClock(start=100.0)
    fired: list = []
    for name, delay in (("c", 3.0), ("a", 1.0), ("b1", 2.0), ("b2", 2.0)):
        clock.call_later(delay, _recorder(clock, fired, name))
    clock.advance(10.0)
    assert fired == [("a", 101.0), ("b1", 102.0), ("b2", 102.0), ("c", 103.0)]
    assert clock.monotonic() == 110.0


def test_a_timer_fires_only_once_advance_reaches_its_deadline():
    clock = FakeClock()
    fired: list = []
    clock.call_later(0, _recorder(clock, fired, "now"))
    clock.call_later(-4, _recorder(clock, fired, "overdue"))
    clock.call_later(2.0, _recorder(clock, fired, "later"))
    assert fired == []
    clock.advance(0)
    assert fired == [("now", 0.0), ("overdue", 0.0)]
    clock.advance(1.5)
    assert len(fired) == 2
    clock.advance(0.5)
    assert fired[2:] == [("later", 2.0)]
    clock.advance(100)
    assert len(fired) == 3


async def test_nothing_fires_on_real_time_however_often_the_loop_turns(monkeypatch):
    loop = asyncio.get_running_loop()

    def refuse(*args, **kwargs):
        raise AssertionError("the fake clock armed an event loop timer")

    monkeypatch.setattr(loop, "call_later", refuse)
    monkeypatch.setattr(loop, "call_at", refuse)
    clock = FakeClock()
    fired: list = []
    clock.call_later(0, _recorder(clock, fired, "timer"))
    sleeper = asyncio.ensure_future(clock.sleep(0.001))
    await _turn_the_loop()
    assert (fired, sleeper.done(), clock.monotonic()) == ([], False, 0.0)
    clock.advance(0.001)
    await _turn_the_loop()
    assert fired == [("timer", 0.0)]
    assert sleeper.done()


def test_advance_to_next_deadline_takes_one_deadline_at_a_time():
    clock = FakeClock(start=0.1)
    fired: list = []
    clock.call_later(0.7, _recorder(clock, fired, "second"))
    clock.call_later(0.2, _recorder(clock, fired, "first"))
    assert clock.next_deadline() == 0.1 + 0.2
    assert clock.advance_to_next_deadline() is True
    assert fired == [("first", 0.1 + 0.2)]
    assert clock.advance_to_next_deadline() is True
    assert fired[1:] == [("second", 0.1 + 0.7)]
    assert clock.next_deadline() is None
    assert clock.advance_to_next_deadline() is False
    assert clock.monotonic() == 0.1 + 0.7


def test_a_timer_armed_by_a_callback_fires_in_the_same_advance_in_its_place():
    clock = FakeClock()
    fired: list = []

    def beat() -> None:
        fired.append(("beat", clock.monotonic()))
        clock.call_later(10.0, beat)

    clock.call_later(10.0, beat)
    clock.call_later(25.0, _recorder(clock, fired, "deadline"))
    clock.advance(35.0)
    assert fired == [("beat", 10.0), ("beat", 20.0), ("deadline", 25.0), ("beat", 30.0)]
    assert clock.next_deadline() == 40.0


def test_a_cancelled_timer_never_fires_and_is_not_a_deadline():
    clock = FakeClock()
    fired: list = []
    first = clock.call_later(1.0, _recorder(clock, fired, "first"))
    clock.call_later(2.0, _recorder(clock, fired, "second"))
    third = clock.call_later(3.0, _recorder(clock, fired, "third"))
    clock.call_later(1.5, third.cancel)
    first.cancel()
    assert clock.next_deadline() == 1.5
    clock.advance(5.0)
    assert fired == [("second", 2.0)]
    first.cancel()


async def test_sleepers_wake_on_advance_and_a_cancelled_one_leaves_no_timer():
    clock = FakeClock()
    woken: list = []

    async def sleep(delay: float) -> None:
        await clock.sleep(delay)
        woken.append(delay)

    short, long, dropped = (asyncio.ensure_future(sleep(d)) for d in (1.0, 5.0, 3.0))
    await _turn_the_loop()
    dropped.cancel()
    await _turn_the_loop()
    clock.advance_to_next_deadline()
    await _turn_the_loop()
    assert woken == [1.0]
    assert clock.next_deadline() == 5.0
    clock.advance_to_next_deadline()
    await _turn_the_loop()
    assert woken == [1.0, 5.0]
    assert (short.done(), long.done(), dropped.cancelled()) == (True, True, True)


def test_wall_time_moves_only_with_the_clock():
    clock = FakeClock(start=50.0, epoch=1000.0)
    assert (clock.time(), clock.time()) == (1000.0, 1000.0)
    clock.advance(21600)
    assert (clock.time(), clock.monotonic()) == (22600.0, 21650.0)


@pytest.mark.parametrize("seconds", [-1.0, float("nan"), float("inf")])
def test_time_never_moves_back_or_without_bound(seconds):
    clock = FakeClock(start=10.0)
    with pytest.raises(ValueError):
        clock.advance(seconds)
    assert clock.monotonic() == 10.0


def test_a_nan_delay_is_refused():
    clock = FakeClock()
    with pytest.raises(ValueError):
        clock.call_later(float("nan"), lambda: None)
    assert clock.next_deadline() is None


# the worker's other parts are stand-ins: only its clock is at work here
COMPONENTS = [Controller, pytest.param(functools.partial(Worker, store=None), id="Worker")]


@pytest.mark.parametrize("component", COMPONENTS)
async def test_the_controller_and_the_worker_run_on_the_clock_they_are_constructed_with(component):
    clock, other = FakeClock(start=100.0), FakeClock()
    built, bystander = component(clock=clock), component(clock=other)
    fired: list = []
    built.clock.call_later(2.0, _recorder(clock, fired, "timer"))
    sleeper = asyncio.ensure_future(built.clock.sleep(6.0))
    await _turn_the_loop()
    other.advance_to_next_deadline()
    other.advance(3600.0)
    await _turn_the_loop()
    assert (fired, sleeper.done(), built.clock.monotonic()) == ([], False, 100.0)
    assert clock.advance_to_next_deadline() is True
    assert (fired, built.clock.monotonic()) == ([("timer", 102.0)], 102.0)
    clock.advance_to_next_deadline()
    await _turn_the_loop()
    assert (sleeper.done(), built.clock.monotonic()) == (True, 106.0)
    assert bystander.clock.monotonic() == 3600.0


@pytest.mark.parametrize("component", COMPONENTS)
def test_a_controller_or_worker_built_without_a_clock_is_an_error(component):
    with pytest.raises(TypeError, match="clock"):
        component()


def test_the_fake_clock_module_reads_no_real_clock_and_never_sleeps():
    assert fake_clock_offences(inspect.getsource(fake_clock)) == []


async def test_the_system_clock_reads_time_and_uses_the_loops_timers(monkeypatch):
    monkeypatch.setattr(real_clock, "time",
                        types.SimpleNamespace(monotonic=lambda: 5.0, time=lambda: 7.0))
    clock = real_clock.SystemClock()
    assert (clock.monotonic(), clock.time()) == (5.0, 7.0)
    fired: list = []
    clock.call_later(0, lambda: fired.append("kept"))
    clock.call_later(0, lambda: fired.append("cancelled")).cancel()
    await clock.sleep(0)
    await _turn_the_loop()
    assert fired == ["kept"]
