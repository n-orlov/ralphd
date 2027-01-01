"""The witnesses of the guards of a run service call's lifetime: ``unsent_open_is_bounded``,
``cancel_is_bounded``, ``call_limit_covers_heartbeat``, ``abandoned_call_is_disposed`` and
``call_ends_once`` (PRD E.2)."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs, nominated

needs.require_websockets()

from ralphd.dist.controller import calling, config, credit
from ralphd.dist.controller.controller import NodeLink
from ralphd.dist.protocol import codec, frames
from ralphd.dist.worker import serving
from ralphd.testing.distfake.clock import FakeClock
from tests.component.distributed import journalled

pytestmark = pytest.mark.component

LIMIT = 10


def link_calls(overdue: list[str]) -> tuple[calling.LinkCalls, FakeClock]:
    clock = FakeClock()
    link = NodeLink(1, True, attempt=1, credit=credit.Account(32, 64))
    return calling.LinkCalls(link, clock=clock, limit=LIMIT, overdue=overdue.append), clock


def follower(service: calling.LinkCalls) -> calling.Call:
    """A stream opened and granted, its head received."""
    call = service.open("logs", {"run": "run-1"})
    call.hand()
    call.hand()
    call.receive(frames.Frame("head", {"call": call.id, "length": None, "about": {}}))
    return call


@pytest.mark.parametrize("variant", ["a_writer_that_never_takes_the_open"])
def test_guard_unsent_open_is_bounded(variant: str) -> None:
    service, clock = link_calls([])
    call = service.open("status", {})

    with nominated.transition():
        clock.advance(LIMIT)

    assert (call.outcome, len(service), call.ready) == (calling.WORKER_SILENT, 0, False), (
        "service: an open no writer took was not disposed of at the call limit"
    )


@pytest.mark.parametrize("variant", ["a_cancel_never_answered"])
def test_guard_cancel_is_bounded(variant: str) -> None:
    overdue: list[str] = []
    service, clock = link_calls(overdue)
    call = follower(service)
    call.leave()
    call.hand()

    with nominated.transition():
        clock.advance(LIMIT)

    assert overdue == [calling.CANCEL_UNANSWERED], (
        "service: a cancel not answered within the call limit did not end the link"
    )


@pytest.mark.parametrize("variant", ["a_limit_under_the_deadline"])
def test_guard_call_limit_covers_heartbeat(variant: str, tmp_path) -> None:
    path = tmp_path / "controller.json"
    path.write_bytes(
        codec.canonical_dumps(
            {
                "listen_host": "127.0.0.1",
                "listen_port": 0,
                "catalogue": str(tmp_path / "catalogue.db"), **journalled.directories(str(tmp_path / "catalogue.db")),
                "admin_socket": str(tmp_path / "admin.sock"),
                "heartbeat_interval": 1,
                "heartbeat_deadline": 15,
                "call_limit": 14,
            }
        )
    )

    refused = False
    with nominated.transition():
        try:
            config.load_config(str(path))
        except config.BadConfig:
            refused = True

    assert refused, "service: a call limit shorter than heartbeat_deadline did not refuse the start"


@pytest.mark.parametrize("variant", ["a_client_that_leaves_a_stream"])
def test_guard_abandoned_call_is_disposed(variant: str) -> None:
    service, _ = link_calls([])
    call = follower(service)
    assert service.link.credit.received(call.id)
    call.receive(b"a line")

    with nominated.transition():
        call.leave()

    cancel = call.hand()
    assert (cancel is not None and '"type":"cancel"' in cancel, service.link.credit.untaken) == (True, 0), (
        "service: a stream its client left was not given one cancel with its buffer freed"
    )


@pytest.mark.parametrize("variant", ["a_cancel_behind_a_queued_end"])
def test_guard_call_ends_once(variant: str) -> None:
    served = serving.ServedCall(1)
    served.end()

    with nominated.transition():
        served.take(frames.Frame("cancel", {"call": 1}))

    sent = []
    while (one := served.pop()) is not None:
        sent.append(one[0])
    assert sent == ["end"], "service: a cancel behind a queued end got a second answer"
