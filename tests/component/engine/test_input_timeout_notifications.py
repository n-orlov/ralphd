"""The message of an `awaiting_input` park.

A fake notifier at `notifier_url` (the engine's `notifier` seam, as the
escalation tests drive it) and a fake clock (`_now_epoch` and the
`_wait_pause_event` seam move together), so no test sleeps:

1. the park sends exactly one message: run id, judge, trigger, each finding's
   clause with a one-line summary and the exact `ralphctl answer` command
   lines;
2. a reminder says what waits and how to answer it, and names no expiry (the
   series is held in `test_reminder_series.py`);
3. a notifier that errors, or none at all, never holds or fails the run.
"""

from __future__ import annotations

import pytest

from tests.component.engine.test_input_timeout import (
    MIN, T0, FakeClock, _events, _run_paused)
from tests.component.judges.test_rejection_ladder import (
    PARK_EDGE, _drive, _finding, _make, _status)

JUDGE_NAMES = ["review", "verdict_gate"]


class Notifier:
    """Records `(fake clock time, text)` for every message."""

    def __init__(self, clock: FakeClock | None = None):
        self.clock = clock
        self.sent: list[tuple[float, str]] = []

    def __call__(self, text: str, max_attempts: int = 1):
        self.sent.append((self.clock.t if self.clock else 0.0, text))
        return {"ok": True}

    @property
    def texts(self) -> list[str]:
        return [t for _, t in self.sent]


class RaisingNotifier:
    def __init__(self):
        self.calls = 0

    def __call__(self, text: str, max_attempts: int = 1):
        self.calls += 1
        raise RuntimeError("the notifier is down")


class FailingNotifier(RaisingNotifier):
    def __call__(self, text: str, max_attempts: int = 1):
        self.calls += 1
        return {"ok": False, "error": "refused"}


def _park(tmp_path, judge="review", notifier="fake", *, items=None,
          escalate=False, **cfg):
    clock = FakeClock()
    cfg.setdefault("cure_pass_ceiling", 3 if escalate else 1)
    sup = _make(tmp_path, judge, **cfg)
    clock.install(sup)
    if notifier == "fake":
        notifier = Notifier(clock)
    sup.notifier = notifier
    if not escalate:
        sup.run.update_status(curePasses={"1": 1})
    items = items or [_finding(True, "requirement A (#1)")]
    outcome = _drive(sup, judge, items, escalate=escalate)
    assert outcome == ("advance", "paused", PARK_EDGE[judge]), outcome
    assert _status(sup)["state"] == "awaiting_input"
    return sup, clock, notifier


# -- 1. the park message ---------------------------------------------------------

@pytest.mark.parametrize("judge", JUDGE_NAMES)
def test_the_park_sends_exactly_one_message_with_everything_to_act_on(
        tmp_path, judge):
    items = [_finding(True, "requirement A (#1)", "line one\nline two"),
             _finding(False, "requirement B (#2)")]
    sup, _clock, notifier = _park(tmp_path, judge, items=items)

    assert len(notifier.texts) == 1, notifier.texts
    text = notifier.texts[0]
    question = _status(sup)["inputQuestion"]
    run_id = sup.cfg.run_id
    assert run_id in text
    assert f"judge: {judge}" in text
    assert f"trigger: {question['trigger']}" in text
    assert question["expiresAt"] is None
    assert "expiresAt" not in text and "unanswered" not in text
    # each finding: its clause and a one-line summary on the same line
    line_a = next(ln for ln in text.splitlines() if "requirement A (#1)" in ln)
    line_b = next(ln for ln in text.splitlines() if "requirement B (#2)" in ln)
    assert line_a.startswith("F1:") and "curable" in line_a
    assert line_b.startswith("F2:") and "not curable" in line_b
    # the exact `ralphctl answer` command lines; a cure is not among them,
    # for one finding is not curable
    assert [ln for ln in text.splitlines() if ln.startswith("answer: ")] == [
        f"answer: ralphctl answer {run_id} --waive F1 F2",
        f"answer: ralphctl answer {run_id} --replan"]


def test_the_park_is_announced_once_and_recorded_once(tmp_path):
    sup, _clock, notifier = _park(tmp_path)
    assert len(notifier.texts) == 1
    assert len(_events(sup, "input.parked")) == 1


# -- 2. the reminder --------------------------------------------------------------

def _wait_out_a_reminder(sup, clock, notifier) -> None:
    """Wait until the park message has a second one, then answer."""
    async def wait(timeout_s: float) -> bool:
        clock.t += timeout_s
        if len(notifier.sent if hasattr(notifier, "sent") else ()) > 1 or (
                clock.t >= T0 + 90 * MIN):
            sup.answer(cure_rounds=1)
        return sup._pause.is_set()
    sup._wait_pause_event = wait   # type: ignore[method-assign]
    assert _run_paused(sup)[:2] == ("advance", "cure")


@pytest.mark.parametrize("judge", JUDGE_NAMES)
def test_the_reminder_names_the_answer_and_no_expiry(tmp_path, judge):
    sup, clock, notifier = _park(tmp_path, judge)
    assert len(notifier.sent) == 1                       # the park message

    _wait_out_a_reminder(sup, clock, notifier)

    (_, reminder) = notifier.sent[1]
    assert notifier.sent[1][0] == T0 + 60 * MIN, "one input timeout after"
    run_id = sup.cfg.run_id
    assert run_id in reminder and f"judge: {judge}" in reminder
    assert f"answer: ralphctl answer {run_id}" in reminder
    assert "expiresAt" not in reminder and "unanswered" not in reminder


# -- 3. a notifier that fails, or none, never holds the run ------------------------

@pytest.mark.parametrize("kind", ["raising", "failing", "none"])
@pytest.mark.parametrize("judge", JUDGE_NAMES)
def test_a_broken_or_missing_notifier_still_parks_and_still_reminds(
        tmp_path, judge, kind):
    notifier = {"raising": RaisingNotifier(), "failing": FailingNotifier(),
                "none": None}[kind]
    sup, clock, _ = _park(tmp_path, judge, notifier=notifier)
    assert _status(sup)["state"] == "awaiting_input"
    assert _events(sup, "input.parked")

    _wait_out_a_reminder(sup, clock, notifier)

    assert len(_events(sup, "input.reminder")) == 1
    assert _status(sup)["state"] == "running"
    if notifier is not None:
        assert notifier.calls >= 2, "it was tried for the park and the reminder"
