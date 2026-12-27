"""The witnesses of the guards of the one writer of a link's end: ``control_before_bulk``,
``bulk_not_starved`` and ``endings_do_not_queue`` (PRD E.3)."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import nominated

from ralphd.dist.protocol import calls, frames, writer
from ralphd.dist.worker import serving

pytestmark = pytest.mark.component


def scripted() -> tuple[writer.Writer, writer.Outbox, serving.ServedCalls]:
    """The worker's writer, on a queue of a1's frames and calls that a test fills."""
    outbox = writer.Outbox()
    served = serving.ServedCalls(calls.Calls(), lambda: {"link": 1, "attempt": 1})
    return writer.Writer(None, outbox, served), outbox, served


def opened(served: serving.ServedCalls) -> serving.ServedCall:
    served.table.issue(lambda what: None)
    return served.add(served.table.issued)


def said(frame: str | bytes) -> str:
    """What a frame is, in short: a1's by its text, a call's by its type and id."""
    if isinstance(frame, bytes):
        return f"data {frames.decode_data(frame)[0]}"
    if not frame.startswith("{"):
        return frame
    decoded = frames.decode_frame(frame, sender=frames.WORKER)
    return f"{decoded.type} {decoded['call']}"


def drained(one: writer.Writer) -> list[list[str]]:
    turns = []
    while (chosen := one.next()) is not None:
        turns.append([said(frame) for frame in chosen[0]])
    return turns


def a1(*names: str) -> list[list[str]]:
    return [[name] for name in names]


@pytest.mark.parametrize("variant", ["a1_frames_beside_a_waiting_call"])
def test_guard_control_before_bulk(variant: str) -> None:
    one, outbox, served = scripted()
    opened(served).head(None, {})
    for name in ("first", "second"):
        outbox.put_nowait(name)

    with nominated.transition():
        order = drained(one)

    assert order == [*a1("first", "second"), ["head 1"]], (
        "service: a waiting call's frame did not wait behind a1's frames"
    )


@pytest.mark.parametrize("variant", ["a_call_behind_a_long_row"])
def test_guard_bulk_not_starved(variant: str) -> None:
    one, outbox, served = scripted()
    opened(served).head(None, {})
    row = [f"a1 {n}" for n in range(writer.CONTROL_RUN + 8)]
    for name in row:
        outbox.put_nowait(name)

    with nominated.transition():
        order = drained(one)

    assert order == [*a1(*row[:32]), ["head 1"], *a1(*row[32:])], (
        "service: a waiting call's frame did not go after a row of a1's frames"
    )


@pytest.mark.parametrize("variant", ["a_cancel_behind_a_waiting_queue"])
def test_guard_endings_do_not_queue(variant: str) -> None:
    one, outbox, served = scripted()
    finite, cancelled = opened(served), opened(served)
    finite.head(4, {})
    drained(one)
    finite.take(frames.Frame("grant", {"call": 1, "credit": 1}))
    finite.data(b"body")
    finite.end()
    outbox.put_nowait("a1's")

    with nominated.transition():
        cancelled.take(frames.Frame("cancel", {"call": 2}))
        order = drained(one)

    assert order == [["error 2"], ["a1's"], ["data 1", "end 1"]], (
        "service: the answer to a cancel or the pair of an ending waited behind the queues"
    )
