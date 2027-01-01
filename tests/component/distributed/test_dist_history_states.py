"""E.5's state table, its columns for the catalogue reads and the history reads: what each says while a
run, a file or the run's node is not there, and the stale summary and ``X-History`` that say so.

The controller, its API, node-a's worker and the link are real, as in ``test_dist_history_reads``.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import shutil
import sqlite3
from datetime import datetime
from typing import Any

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from websockets.exceptions import ConnectionClosed

from ralphd.dist.controller import audit, calling, enrolment, links, reads
from ralphd.dist.controller.admin_server import Admin
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.delivery import stamp
from ralphd.dist.controller.ledger import Decision, Write
from ralphd.dist.protocol import codec, frames, line as wire, transport
from ralphd.testing.distfake import manifests, opening
from ralphd.testing.distfake.clock import FakeClock
from tests.component.distributed.test_dist_api_gate import listening, token
from tests.component.distributed.test_dist_history_acceptance import OPERATIONS, around  # noqa: F401 - a fixture
from tests.component.distributed.test_dist_history_reads import Hung, raw, reading, world, written  # noqa: F401
from tests.component.distributed.test_dist_loopback import NODE, RUN, loopback
from tests.component.distributed.test_dist_service_frames import hold_and_stop
from tests.component.distributed.test_dist_worker_start import node  # noqa: F401 - a fixture
from tests.event_wait import scaled, wait_bound, wait_for_event_async

pytestmark = pytest.mark.component


async def asked(port: int, path: str, bearer: str) -> tuple[int, dict[str, str], Any]:
    """The status, the headers and the decoded document of one read of the API."""
    status, headers, body = await raw(port, f"/api/v1/{path}", bearer)
    return status, headers, codec.decode(body)


def by_socket(world, bearer: str, verb: str = "runs") -> dict:  # noqa: F811
    answering = Admin(world.controller, world.ledger, catalogue="").handle(wire.encode_line(verb, {}, token=bearer))
    with pytest.raises(StopIteration) as done:  # a read waits for nothing
        answering.send(None)
    return done.value.value


async def of_the_run(world, port: int, bearer: str, run: str = "run-1") -> list[dict]:  # noqa: F811
    """The run as ``GET /runs/{id}``, the API's listing and the socket's each say it."""
    status, _, one = await asked(port, f"runs/{run}", bearer)
    assert status == 200
    status, _, listed = await asked(port, "runs", bearer)
    assert status == 200
    socket = by_socket(world, bearer)
    assert socket["ok"]
    return [one, *(item for items in (listed["items"], socket["items"]) for item in items if item["run_id"] == run)]


def summaries(found: list[dict]) -> list[tuple]:
    return [(item["node"], item["stale"], item["last_contact"]) for item in found]


def queued(world, run: str = "run-q") -> None:  # noqa: F811
    world.ledger.transition(lambda view: Decision([Write(
        "INSERT INTO jobs VALUES ('job-q', ?, ?, 'node-a', ?, 1)", (manifests.PAYLOAD, manifests.SHA, run)
    )]))


def now(world) -> str:  # noqa: F811
    return stamp(world.controller.clock.time())


async def unavailable(api_, reason: str, *, stale: bool, last_contact: str | None) -> None:
    """Every history operation answers `503` `reason` within E.5's two seconds, saying of whom it is."""
    for path in OPERATIONS.values():
        status, headers, said = await asyncio.wait_for(
            asked(api_.port, f"runs/run-1/{path}", api_.bearer), scaled(2.0)
        )
        assert (status, headers["x-history"]) == (503, "unavailable"), path
        assert said == {
            "ok": False, "status": 503, "reason": reason, "history": "unavailable", "node": "node-a",
            "run": "run-1", "stale": stale, "last_contact": last_contact,
        }, path


# --- no such run ---------------------------------------------------------------------------------------


async def test_no_such_run_in_a_catalogue_read(world) -> None:  # noqa: F811
    async with listening(world) as port:
        bearer = token(world, "viewer")

        status, _, said = await asked(port, "runs/run-zz", bearer)
        assert (status, said["reason"]) == (404, "run_not_found")
        status, _, said = await asked(port, "runs?node=node-zz", bearer)
        assert (status, said["items"]) == (200, [])


async def test_no_such_run_in_a_history_read(world, node) -> None:  # noqa: F811
    async with reading(world, node) as api_:
        for path in OPERATIONS.values():
            assert await api_.refused(path, run="run-zz") == (404, "run_not_found"), path


# --- not assigned to a node yet ------------------------------------------------------------------------


async def test_a_run_not_assigned_in_a_catalogue_read(world) -> None:  # noqa: F811
    queued(world)
    async with listening(world) as port:
        bearer = token(world, "viewer")

        status, _, said = await asked(port, "runs/run-q", bearer)

        assert status == 200
        assert (said["node"], said["stale"], said["last_contact"]) == (None, False, None)


async def test_a_run_not_assigned_in_a_history_read(world, node) -> None:  # noqa: F811
    queued(world)
    async with reading(world, node) as api_:
        for path in OPERATIONS.values():
            assert await api_.refused(path, run="run-q") == (404, "not_assigned"), path


# --- connected, and what is not there ------------------------------------------------------------------


async def test_a_file_that_does_not_exist_in_a_history_read(world, node) -> None:  # noqa: F811
    async with reading(world, node) as api_:
        written(node)
        (api_.run_dir / "status.json").unlink()

        for path in ("status", "documents/none.md", "artifacts/none.txt"):
            assert await api_.refused(path) == (404, "not_found"), path
        await api_.freed()


async def test_an_iteration_missing_before_a_later_one_in_a_history_read(world, node) -> None:  # noqa: F811
    async with reading(world, node) as api_:
        written(node, finished=True)  # both of its iterations
        shutil.rmtree(api_.run_dir / "iterations" / "0001")

        status, _, body = await api_.get("logs")

        said = codec.decode(body)
        assert (status, said["reason"], said["iteration"]) == (502, "history_incomplete", 1)
        await api_.freed()


# --- no welcomed link ----------------------------------------------------------------------------------


async def test_a_run_whose_node_has_no_welcomed_link_reads_stale(world, node, around) -> None:  # noqa: F811
    async with around() as api_:
        written(node)
        there = await of_the_run(world, api_.port, api_.bearer)
        assert summaries(there) == [("node-a", False, None)] * 3
        world.controller.clock.advance(5)
        assert (await api_.get("status"))[0] == 200  # the worker's answer is the last heard of it
        heard = now(world)
        world.controller.clock.advance(5)

        await api_.cut()

        assert summaries(await of_the_run(world, api_.port, api_.bearer)) == [("node-a", True, heard)] * 3
        await api_.welcomed_again()
        assert summaries(await of_the_run(world, api_.port, api_.bearer)) == [("node-a", False, None)] * 3


@pytest.fixture
def recording(monkeypatch) -> None:
    """The listener of `world` records contacts, as the process start has it."""
    monkeypatch.setattr(links, "serve_link", functools.partial(links.serve_link, record_contacts=True))


def after_a_kill(world) -> tuple:  # noqa: F811
    """What another controller over the same catalogue says of run-1, this one's link ends unseen."""
    other = Controller(clock=FakeClock())
    said = world.ledger.read(lambda view: reads.run(view, "run-1", other))
    return said["stale"], said["last_contact"]


async def test_a_killed_controller_leaves_the_last_frame_s_time(world, node, recording) -> None:  # noqa: F811
    async with reading(world, node) as api_:
        assert after_a_kill(world) == (True, now(world))  # the hello's
        for _ in range(2):
            world.controller.clock.advance(5)
            node.clock.advance(1000)  # the worker's heartbeat, which commits nothing else
            await wait_for_event_async(
                lambda: api_.link.heard_at == world.controller.clock.time() or None, what="the heartbeat"
            )
            assert after_a_kill(world) == (True, now(world))


async def test_a_history_answer_is_a_contact_that_leaves_the_catalogue_as_it_was(  # noqa: F811
    world, node, around, recording, tmp_path
) -> None:
    """The run service's frames never change what is durable (E.1), at once, later or as their link ends:
    the running controller tells their time, and the next one that of the last other frame."""

    def catalogue() -> list[str]:
        with contextlib.closing(sqlite3.connect(tmp_path / "catalogue.db")) as conn:
            return list(conn.iterdump())

    async with around() as api_:
        written(node)
        # the worker's one other frame: how run-1's cancelled epoch finished
        await wait_for_event_async(lambda: api_.link.heard_at, what="the last frame but the run service's")
        other, before = now(world), catalogue()
        world.controller.clock.advance(2)
        for path in OPERATIONS.values():
            assert (await api_.get(path))[0] == 200, path
        await api_.freed()
        heard = now(world)
        world.controller.clock.advance(1)  # whatever a frame has left to be done by then
        assert catalogue() == before

        await api_.cut()

        assert summaries(await of_the_run(world, api_.port, api_.bearer)) == [("node-a", True, heard)] * 3
        await unavailable(api_, "node_unreachable", stale=True, last_contact=heard)
        assert after_a_kill(world) == (True, other)


async def test_the_heartbeat_after_a_history_answer_is_recorded(world, node, recording) -> None:  # noqa: F811
    """In the second of the answer too: what the answer leaves unrecorded hides no other frame."""
    async with reading(world, node) as api_:
        written(node)
        world.controller.clock.advance(5)
        hello = after_a_kill(world)
        assert (await api_.get("status"))[0] == 200
        assert after_a_kill(world) == hello
        node.clock.advance(1000)
        await wait_for_event_async(lambda: api_.link.heard_at, what="the heartbeat")
        assert after_a_kill(world) == (True, now(world))


async def test_frames_of_one_second_record_one_contact(world, node, recording) -> None:  # noqa: F811
    async with reading(world, node) as api_:
        world.controller.clock.advance(5)
        before = world.ledger.read(lambda view: view.generation)
        for _ in range(2):
            api_.link.heard = None
            node.clock.advance(1000)
            await wait_for_event_async(lambda: api_.link.heard, what="the heartbeat")
            world.controller.clock.advance(0.25)
        assert world.ledger.read(lambda view: view.generation) == before + 1


async def test_a_controller_process_killed_during_a_link_says_the_last_heartbeat() -> None:
    """Real processes: the worker is heard for seconds after its hello, then the controller is killed
    with ``SIGKILL`` and the next one never sees the worker."""
    async with loopback() as one:
        await one.join()
        await one.linked()
        assert (await one.ask("submit", run=RUN, payload={"events": 1}, node=NODE))["ok"]
        await one.completed(final=1)

        def contact() -> str:
            with sqlite3.connect(f"file:{one.directory / 'catalogue.db'}?mode=ro", uri=True) as conn:
                [(found,)] = conn.execute("SELECT contact_at FROM nodes WHERE name = ?", (NODE,))
            conn.close()
            return found

        first = contact()  # nothing but heartbeats is left to come
        for _ in range(2):
            earlier = contact()
            await wait_for_event_async(lambda: contact() > earlier or None, what="a later heartbeat")
        one.kill("controller")
        last = contact()
        one.kill("worker")
        await one.start_controller()

        [run] = one.items("runs")
        assert (run["stale"], run["last_contact"]) == (True, last)
        assert (datetime.fromisoformat(last) - datetime.fromisoformat(first)).total_seconds() >= 2


@pytest.mark.parametrize("answer", ["bad_digest", "stopped", "stopped_before", "dropped"])
async def test_a_hello_that_gets_no_link_is_a_contact(world, node, around, recording, answer: str) -> None:  # noqa: F811
    """The registered worker said it, whatever it came to; one of another installation is no contact, and
    nor is one dropped for its attempt number."""
    async with around() as api_:
        await api_.cut()
        last = world.hellos[-1]["attempt"]
        hellos = {
            "bad_digest": manifests.hello([], attempt=last + 1, digest="0" * 64),
            "stopped": manifests.hello([], attempt=last + 1, generation=10**6),  # of a later catalogue
            "stopped_before": manifests.hello([], attempt=last + 1),
            "dropped": manifests.hello([], attempt=last),
        }
        if answer == "stopped_before":
            hold_and_stop(world)
        unchanged = after_a_kill(world)
        said = []
        for changes in ({}, {"identity": "inst-z"}):
            world.controller.clock.advance(7)
            said.append(now(world))
            hello = codec.canonical_dumps({**codec.decode(hellos[answer]), **changes}).decode()
            async with world.listening() as url, transport.dial(url) as worker:
                await opening.say_hello(worker, hello)
                with pytest.raises(ConnectionClosed):
                    await asyncio.wait_for(worker.recv(), wait_bound())
        assert after_a_kill(world) == (unchanged if answer == "dropped" else (True, said[0]))


async def test_a_node_without_a_welcomed_link_in_a_history_read(world, node, around) -> None:  # noqa: F811
    async with around() as api_:
        written(node)
        heard = now(world)
        await api_.cut()

        await unavailable(api_, "node_unreachable", stale=True, last_contact=heard)

        await api_.welcomed_again()
        assert (await api_.get("status"))[0] == 200  # the same request


async def test_a_link_lost_before_the_head_in_a_history_read(world, node, around, monkeypatch) -> None:  # noqa: F811
    async with around() as api_:
        written(node)
        hung = Hung(monkeypatch)
        read = asyncio.ensure_future(asked(api_.port, "runs/run-1/status", api_.bearer))
        await wait_for_event_async(lambda: hung.entered or None, what="the read at the worker")
        heard = now(world)
        try:
            api_.proxy.set_mode("cut", name="node-a")

            status, headers, said = await asyncio.wait_for(read, scaled(2.0))
        finally:
            hung.release()

        assert (status, headers["x-history"], said["reason"]) == (503, "unavailable", "link_lost")
        assert (said["history"], said["node"], said["run"], said["stale"], said["last_contact"]) == (
            "unavailable", "node-a", "run-1", True, heard
        )


async def test_a_revoked_node_is_named_by_its_refusal(world, node, around) -> None:  # noqa: F811
    async with around() as api_:
        written(node)
        heard = now(world)

        enrolment.revoke(
            world.controller, world.ledger,
            audit.Request(audit.LOCAL, "api", "node_revoke", "node-a", request_id="revoke-1"),
        )
        await wait_for_event_async(lambda: not world.eligible() or None, what="the link to be gone")

        await unavailable(api_, "node_revoked", stale=True, last_contact=heard)


async def test_a_node_refused_its_manifest_is_named_by_that_until_it_is_welcomed(
    world, node, around  # noqa: F811
) -> None:
    async with around() as api_:
        written(node)
        heard = now(world)
        await api_.cut()
        world.ledger.transition(lambda view: Decision([Write(  # as a notice leaves the node
            "UPDATE nodes SET manifest_bytes = 2, manifest_limit = 1, manifest_refused = ? WHERE name = 'node-a'",
            (view.next_generation,),
        )]))

        await unavailable(api_, frames.MANIFEST_TOO_LARGE, stale=True, last_contact=heard)

        await api_.welcomed_again()
        assert (await api_.get("status"))[0] == 200  # the same request


# --- connected, and no head ----------------------------------------------------------------------------


@pytest.mark.parametrize("missed", ["the_open_not_sent", "no_head"])
async def test_a_worker_that_gives_no_head_in_a_catalogue_read(world, node, monkeypatch, missed: str) -> None:  # noqa: F811
    async with reading(world, node) as api_:
        written(node)
        hung, read = silent(api_, monkeypatch, missed)
        await wait_for_event_async(lambda: len(api_.link.service) or None, what="the call")

        assert summaries(await of_the_run(world, api_.port, api_.bearer)) == [("node-a", False, None)] * 3

        world.controller.clock.advance(world.controller.call_limit)
        await read
        hung.release()


@pytest.mark.parametrize("missed", ["the_open_not_sent", "no_head"])
async def test_a_worker_that_gives_no_head_in_a_history_read(world, node, monkeypatch, missed: str) -> None:  # noqa: F811
    async with reading(world, node) as api_:
        written(node)
        hung, read = silent(api_, monkeypatch, missed)
        await wait_for_event_async(
            lambda: (hung.entered if missed == "no_head" else len(api_.link.service)) or None, what="the call"
        )

        world.controller.clock.advance(world.controller.call_limit)
        status, headers, said = await read

        assert (status, headers["x-history"]) == (503, "unavailable")
        assert said == {
            "ok": False, "status": 503, "reason": "worker_silent", "history": "unavailable", "node": "node-a",
            "run": "run-1", "stale": False, "last_contact": None,
        }
        assert api_.link.calls.issued == (1 if missed == "no_head" else 0)
        hung.release()
        await api_.freed()  # the call is disposed of


def silent(api_, monkeypatch, missed: str):
    """A read of run-1's status that gets no head: its ``open`` is never handed to the socket, or the
    worker's read of the file hangs."""
    hung = Hung(monkeypatch)
    if missed == "the_open_not_sent":
        monkeypatch.setattr(calling.LinkCalls, "turn", lambda calls: None)
    return hung, asyncio.ensure_future(asked(api_.port, "runs/run-1/status", api_.bearer))


# --- held, and the stop --------------------------------------------------------------------------------


async def test_a_held_run_under_the_stop_in_a_catalogue_read(world, node) -> None:  # noqa: F811
    async with reading(world, node) as api_:
        for found in await of_the_run(world, api_.port, api_.bearer):
            assert "held" not in found and "stopped" not in found
        hold_and_stop(world)

        for found in await of_the_run(world, api_.port, api_.bearer):
            assert (found["held"], found["stopped"], found["stale"]) == (
                ["history_conflict"], ["unknown_assignment"], False
            )
        _, _, other = await asked(api_.port, "runs/run-2", api_.bearer)
        assert "held" not in other and other["stopped"] == ["unknown_assignment"]


async def test_a_held_run_under_the_stop_in_a_history_read(world, node) -> None:  # noqa: F811
    async with reading(world, node) as api_:
        written(node)
        hold_and_stop(world)

        for path in OPERATIONS.values():
            assert (await api_.get(path))[0] == 200, path
        await api_.freed()
