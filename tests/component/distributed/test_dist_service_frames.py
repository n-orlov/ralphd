"""The run service's frames on a real link (PRD E.1): what each end drops, what ends the link and what
goes to a call."""

from __future__ import annotations

import asyncio
import contextlib

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import links as controller_links
from ralphd.dist.controller import stop_holds
from ralphd.dist.controller.ledger import Decision
from ralphd.dist.protocol import frames, transport
from ralphd.dist.worker import link as worker_link
from ralphd.testing.distfake import opening
from ralphd.testing.distfake.clock import FakeClock
from tests.component.distributed.test_dist_worker_start import controller, node  # noqa: F401 - fixtures
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component


class Ends:
    """node-a's welcomed link, both ends of it, and what the worker's calls were given."""

    def __init__(self, controller, links: list) -> None:
        self.controller = controller
        self.links = links
        self.taken: list = []  # the frames the worker's calls were given, each `open` not among them

    @property
    def link(self):
        """The controller's."""
        return self.controller.controller.links.get("inst-a")

    @property
    def worker(self):
        return self.links[-1]

    def text(self, frame_type: str, *, stale: bool = False, **fields) -> str:
        link = self.link
        return frames.encode_frame(
            frame_type, link=link.link + stale, attempt=link.attempt, **fields
        ).decode()

    async def up(self, message: str | bytes) -> None:
        await self.worker.connection.send(message)

    async def down(self, message: str | bytes) -> None:
        await self.link.connection.send(message)

    async def ended(self) -> None:
        """The link is over at both ends, by the controller's history and the worker's transport."""
        connection = self.worker.connection
        await wait_for_event_async(lambda: connection.transport.is_closing() or None, what="the transport's end")
        await wait_for_event_async(self.disconnects, what="the end in the history")

    def disconnects(self) -> list:
        return self.controller.ledger.read(lambda view: view.rows("SELECT node FROM node_disconnects"))


@contextlib.asynccontextmanager
async def linked(node, controller, monkeypatch):
    links: list = []

    class Link(worker_link.SocketLink):
        def __init__(self, **kwargs) -> None:
            super().__init__(**kwargs)
            links.append(self)
            self.opener = lambda frame: ends.taken.append

    monkeypatch.setattr(worker_link, "SocketLink", Link)
    ends = Ends(controller, links)
    async with node.launching(), controller.listening() as url, node.running(url):
        await controller.welcomed()
        await wait_for_event_async(lambda: links[-1].welcomed or None, what="the worker's welcome")
        yield ends


def opening_frame(ends: Ends, call: int, **kwargs) -> str:
    return ends.text("open", call=call, operation="status", arguments={}, budget=5000, **kwargs)


def hold_and_stop(controller) -> None:
    """Run-1 held and the controller stopped."""
    hold = stop_holds.HoldCause("run-1", "history_conflict", {"node": "node-a"}, "inst-a")
    stop = stop_holds.StopCause("unknown_assignment", {"node": "node-a"})
    controller.ledger.transition(
        lambda view: Decision([*stop_holds.hold_writes(view, [hold], ("run-1",))[0],
                               *stop_holds.stop_writes(view, [stop])])
    )
    assert controller.holds() and controller.ledger.read(stop_holds.stop_causes)


def worker_files(node) -> dict:
    return {path: path.read_bytes() for path in sorted(node.state.rglob("*")) if path.is_file()}


# --- a text frame of a stale link --------------------------------------------------------------------


@pytest.mark.parametrize("end", ["controller", "worker"])
async def test_a_text_frame_of_a_stale_link_is_dropped_before_it_is_decoded(
    node, controller, monkeypatch, end: str
) -> None:
    async with linked(node, controller, monkeypatch) as ends:
        answered: list = []
        ends.link.calls.issue(answered.append)
        await ends.down(opening_frame(ends, 1))
        link, attempt = ends.link.link, ends.link.attempt
        # no codec would read this: an escape that is none, and a call that is no number
        head, sent = ("head", ends.up) if end == "controller" else ("grant", ends.down)
        stale = f'{{"attempt":{attempt},"call":"\\q","link":{link + 1},"type":"{head}"}}'
        decoded: list[str] = []
        decode = frames.decode_frame

        def recorded(data, **kwargs):
            decoded.append(data)
            return decode(data, **kwargs)

        monkeypatch.setattr(frames, "decode_frame", recorded)
        await sent(stale)
        if end == "controller":
            last = ends.text("end", call=1)
            await ends.up(last)
            await wait_for_event_async(lambda: answered or None, what="the frame behind it")
        else:
            last = ends.text("cancel", call=1)
            await ends.down(last)
            await wait_for_event_async(lambda: ends.taken or None, what="the frame behind it")

        assert stale not in decoded and last in decoded
        assert ends.link.link == link and not ends.disconnects()


# --- data frames -------------------------------------------------------------------------------------


@pytest.mark.parametrize("off", ["another_connection_is_the_link", "not_welcomed"])
async def test_a_data_frame_off_the_welcomed_link_is_dropped(node, controller, monkeypatch, off: str) -> None:
    async with linked(node, controller, monkeypatch) as ends:
        answered: list = []
        ends.link.calls.issue(answered.append)
        link = ends.link
        connection = link.connection
        judged: list = []  # every frame the server has read and asked whose it is
        of_current = controller_links.of_current_connection

        def asked_whose(*asked) -> bool:
            judged.append(asked)
            return of_current(*asked)

        monkeypatch.setattr(controller_links, "of_current_connection", asked_whose)
        if off == "not_welcomed":
            link.eligible = False
        else:
            link.connection = object()

        # whatever it holds: a body, too short, too long, a call never opened
        for message in (frames.encode_data(1, b"dropped"), b"short", bytes(8 + 16 * 1024 + 1),
                        frames.encode_data(9, b"")):
            await ends.up(message)
        # a text frame of a link not yet welcomed is not dropped, one of another connection is (P.4.1)
        await ends.up(ends.text("mark", call=1, cursor="c", complete=None))
        await wait_for_event_async(lambda: len(judged) >= 5 or None, what="the five frames to be read")
        link.eligible, link.connection = True, connection
        largest = bytes(range(256)) * 64
        await ends.up(frames.encode_data(1, largest))
        before = ["mark"] if off == "not_welcomed" else []
        await wait_for_event_async(lambda: len(answered) > len(before) or None, what="the data")

        assert [one.type for one in answered[:-1]] == before
        assert answered[-1] == largest and len(largest) == 16 * 1024
        assert not ends.disconnects()


async def test_a_data_frame_past_its_call_s_credit_ends_the_link(node, controller, monkeypatch) -> None:
    """The link's account has the controller's limits, and loses its calls with the link."""
    controller.controller.link_max_calls, controller.controller.link_credit_frames = 3, 7
    async with linked(node, controller, monkeypatch) as ends:
        account = ends.link.credit
        charge = account.open()
        account.opened(charge, ends.link.calls.issue(lambda what: None))
        granted = account.grant(charge)
        assert (account.places, account.pool, granted) == (3, 7, 5)

        for _ in range(granted):
            await ends.up(frames.encode_data(1, b"body"))
        await wait_for_event_async(lambda: account.untaken == granted or None, what="the frames it had credit for")
        assert not ends.disconnects()
        await ends.up(frames.encode_data(1, b"one too many"))

        await ends.ended()
        assert (account.free, account.unreceived, account.untaken) == (7 - granted, 0, granted)


@pytest.mark.parametrize(
    "message",
    [b"\0" * 7, b"", (1).to_bytes(8, "big") + bytes(16 * 1024 + 1)],
    ids=["seven_bytes", "empty", "one_byte_too_many"],
)
async def test_a_data_frame_of_a_wrong_size_ends_the_link(node, controller, monkeypatch, message: bytes) -> None:
    async with linked(node, controller, monkeypatch) as ends:
        answered: list = []
        ends.link.calls.issue(answered.append)

        await ends.up(message)

        await ends.ended()
        assert answered == []


async def test_a_binary_frame_sent_to_a_worker_ends_the_link(node, controller, monkeypatch) -> None:
    async with linked(node, controller, monkeypatch) as ends:
        await ends.down(opening_frame(ends, 1))

        await ends.down(frames.encode_data(1, b"body"))

        await ends.ended()
        assert ends.taken == []


@pytest.mark.parametrize("stage", ["connect", "proof", "hello"])
async def test_a_binary_frame_before_stage_4_ends_the_link(controller, stage: str) -> None:
    data = frames.encode_data(1, b"body")
    async with controller.listening() as url, transport.dial(url) as connection:
        async with asyncio.timeout(wait_bound()):
            if stage == "proof":
                await connection.send(opening.connect("node-a", "inst-a"), text=True)
                await connection.recv()
            elif stage == "hello":
                assert await opening.open_link(connection, "node-a", "inst-a")
            await connection.send(data)
            with pytest.raises(transport.LINK_ERRORS):
                await connection.recv()

    assert controller.controller.links == {}


# --- calls that are over, and ids never opened -------------------------------------------------------


@pytest.mark.parametrize("never", ["data", "text"])
async def test_the_controller_drops_a_frame_of_a_call_that_is_over_and_ends_the_link_for_one_never_opened(
    node, controller, monkeypatch, never: str
) -> None:
    async with linked(node, controller, monkeypatch) as ends:
        over: list = []
        live: list = []
        ends.link.calls.issue(over.append)
        ends.link.calls.issue(live.append)
        ends.link.calls.over(1)

        await ends.up(ends.text("head", call=1, length=4, about={}))
        await ends.up(frames.encode_data(1, b"late"))
        await ends.up(ends.text("end", call=1))
        await ends.up(frames.encode_data(2, b"here"))
        await wait_for_event_async(lambda: live or None, what="the frame behind them")
        assert over == [] and live == [b"here"] and not ends.disconnects()

        await ends.up(frames.encode_data(3, b"") if never == "data" else ends.text("end", call=3))

        await ends.ended()
        assert live == [b"here"]


@pytest.mark.parametrize("never", ["grant_of_no_call", "open_out_of_turn", "open_again"])
async def test_the_worker_drops_a_frame_of_a_call_that_is_over_and_ends_the_link_for_one_never_opened(
    node, controller, monkeypatch, never: str
) -> None:
    async with linked(node, controller, monkeypatch) as ends:
        await ends.down(opening_frame(ends, 1))
        await ends.down(opening_frame(ends, 2))
        await wait_for_event_async(lambda: ends.worker.calls.issued == 2 or None, what="both calls")
        ends.worker.calls.over(1)

        await ends.down(ends.text("grant", call=1, credit=1))
        await ends.down(ends.text("cancel", call=1))
        await ends.down(ends.text("grant", call=2, credit=3))
        await wait_for_event_async(lambda: ends.taken or None, what="the frame behind them")
        assert [(one.type, one["call"]) for one in ends.taken] == [("grant", 2)] and not ends.disconnects()

        await ends.down({
            "grant_of_no_call": ends.text("grant", call=3, credit=1),
            "open_out_of_turn": opening_frame(ends, 4),
            "open_again": opening_frame(ends, 2),
        }[never])

        await ends.ended()
        assert len(ends.taken) == 1


@pytest.mark.parametrize("end", ["controller", "worker"])
async def test_a_text_frame_of_the_link_that_does_not_decode_ends_it(
    node, controller, monkeypatch, end: str
) -> None:
    async with linked(node, controller, monkeypatch) as ends:
        ends.link.calls.issue(lambda frame: None)
        hold_and_stop(controller)  # which would dispose of an a1 frame that does not decode, and go on
        bad = f'{{"attempt":{ends.link.attempt},"call":"1","link":{ends.link.link},"type":"end"}}'

        await (ends.up if end == "controller" else ends.down)(bad)

        await ends.ended()


# --- a missed ending or cancel ends the link ----------------------------------------------------------


@pytest.mark.parametrize("missed", ["ending_overdue", "cancel_unanswered"])
async def test_a_missed_ending_or_cancel_ends_the_link_naming_the_reason(
    node, controller, monkeypatch, capsys, missed: str
) -> None:
    async with linked(node, controller, monkeypatch) as ends:
        service, clock = ends.link.service, FakeClock()
        service.clock = clock
        call = service.open("status", {})
        await ends.down(call.hand())
        if missed == "ending_overdue":
            await ends.up(ends.text("head", call=1, length=0, about={}))
            await wait_for_event_async(lambda: call.head, what="the head")
        else:
            call.leave()
            await ends.down(call.hand())
        number = ends.link.link
        capsys.readouterr()

        clock.advance(service.limit)

        await ends.ended()
        assert f"controller: link {number} of node-a ended: {missed}\n" in capsys.readouterr().err
        assert call.outcome == ("link_lost" if missed == "ending_overdue" else "left")
