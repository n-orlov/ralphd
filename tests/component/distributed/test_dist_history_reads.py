"""The finite reads of a run's history over the API (PRD E.4, E.2, B.4): ``status``, ``tasks`` and the
state documents, answered from the run directory of the worker that has the run.

The controller, its API, node-a's worker and its launcher are the real ones in this process, the link a
loopback websocket; the run directory holds what the fake engine writes.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import threading
from typing import Any

import pytest

from ralphd.dist.protocol import codec, frames
from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import api
from ralphd.dist.controller.ledger import Decision, Write
from ralphd.dist.protocol.durable import Filesystem, write_record
from ralphd.dist.worker import history
from ralphd.dist.worker.reading import Pool
from ralphd.engine.state import DOC_IN_RUN, RUN_DOCUMENTS
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.history import History, Shape
from tests.component.distributed.test_dist_api_gate import listening, revoke, token
from tests.component.distributed.test_dist_service_frames import hold_and_stop
from tests.component.distributed.test_dist_worker_start import Admitting, node  # noqa: F401 - a fixture
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

HEX_CATALOGUE = "0123456789abcdef" * 2  # a token names its catalogue in hexadecimal
# the first of them spans several data frames
DOCUMENTS = {"notes.md": 50_000, "review-findings.md": 70, "composite-prd.md": 300, "debt.md": 0}


@pytest.fixture
def world(tmp_path, monkeypatch):
    """The controller's end, its API under ``auth: token``; it hands out and resends nothing."""
    from ralphd.dist.controller import assignments, commands

    monkeypatch.setattr(manifests, "CATALOGUE", HEX_CATALOGUE)
    monkeypatch.setattr(assignments, "resends_for", lambda view, manifest: [])
    monkeypatch.setattr(commands, "deliveries", lambda view, installation: [])
    one = Admitting(tmp_path, monkeypatch)
    one.controller.auth = "token"
    yield one
    one.conn.close()


def written(node, run: str = "run-1", *, finished: bool = False) -> None:
    """What the engine of `run`'s first epoch writes of its history."""
    engine = History(
        node.run_root / run, assignment=run.replace("run", "a"), epoch=1, clock=FakeClock(), fs=Filesystem(),
        shape=Shape(events=3, iterations=2, log_bytes=64, documents=DOCUMENTS, artifacts={"report.txt": 100}),
    )
    engine.start()
    if finished:
        engine.finish("succeeded")
    else:
        engine.close()


class Reading:
    """The API over `world`, node-a's worker linked to it, and a viewer's token."""

    def __init__(self, world, node, port: int) -> None:
        self.world = world
        self.node = node
        self.port = port
        self.bearer = token(world, "viewer")
        self.run_dir = node.run_root / "run-1"

    @property
    def link(self):
        return self.world.controller.links.get("inst-a")

    async def get(self, path: str, *, run: str = "run-1", bearer: str | None = None):
        """The status, the headers and the body of one read, the body as long as it came."""
        status, headers, body = await raw(self.port, f"/api/v1/runs/{run}/{path}", bearer or self.bearer)
        assert int(headers["content-length"]) == len(body)
        return status, headers, body

    async def refused(self, path: str, **more: Any) -> tuple[int, str]:
        status, headers, body = await self.get(path, **more)
        said = codec.decode(body)
        plain = {"ok": False, "status": status, "reason": said["reason"]}
        if status == 503:  # which says of whom it is (E.5)
            assert headers["x-history"] == "unavailable"
            assert (said.pop("history"), said.pop("run")) == ("unavailable", more.get("run", "run-1"))
            assert set(said) - set(plain) == {"node", "stale", "last_contact"}
            said = {name: said[name] for name in plain}
        assert said == plain
        return status, said["reason"]

    async def freed(self) -> None:
        """No call holds a place or a frame of the pool any more, and no client is counted."""
        account = self.link.credit
        await wait_for_event_async(
            lambda: (not account.taken_places and not self.world.controller.clients.count) or None,
            what="the calls to be over",
        )
        assert (account.free, len(self.link.service)) == (account.pool, 0)


async def raw(port: int, path: str, bearer: str) -> tuple[int, dict[str, str], bytes]:
    """One request, and what came until the server closed the connection."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(
            f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n"
            f"Authorization: Bearer {bearer}\r\n\r\n".encode("latin-1")
        )
        read = await asyncio.wait_for(reader.read(), wait_bound())
    finally:
        writer.close()
    head, _, body = read.partition(b"\r\n\r\n")
    status, *lines = head.decode("latin-1").split("\r\n")
    headers = {name.lower(): value.strip() for name, _, value in (line.partition(":") for line in lines)}
    return int(status.split()[1]), headers, body


@contextlib.asynccontextmanager
async def reading(world, node):
    async with node.launching(), world.listening() as url:
        await node.take_assignments()
        async with node.running(url), listening(world) as port:
            await world.welcomed()
            # the node is eligible once its `welcome` is sent. The worker sets the timer of its next heartbeat
            # when it has taken it, 1000 seconds on for this node: a clock moved before that brings no heartbeat
            await wait_for_event_async(
                lambda: node.clock.armed_in(1000) or None,
                what="the worker's heartbeat timer",
            )
            yield Reading(world, node, port)


class Hung:
    """`history.File.head` waits in its thread until the test lets it go."""

    def __init__(self, monkeypatch) -> None:
        self.entered = 0
        self._open = threading.Event()
        head = history.File.head

        def held(body):
            self.entered += 1
            self._open.wait(wait_bound())
            return head(body)

        monkeypatch.setattr(history.File, "head", held)

    def release(self) -> None:
        self._open.set()


class Turns:
    """What each turn of a thread for the worker's calls reads, whatever method it reads with: of each
    read, the most it asked for and what it got."""

    def __init__(self, monkeypatch) -> None:
        self.taken: list[list[tuple[int, int]]] = []
        self._here = threading.local()
        submit, pread, whole = Pool.submit, os.pread, Filesystem.read

        def submitted(pool, work, loop, done):
            def turn():
                with self.turn():
                    return work()

            return submit(pool, turn, loop, done)

        def traced(fd, asked, offset):
            got = pread(fd, asked, offset)
            self._add(asked, len(got))
            return got

        def traced_whole(fs, path):
            got = whole(fs, path)
            self._add(len(got), len(got))
            return got

        monkeypatch.setattr(Pool, "submit", submitted)
        monkeypatch.setattr(os, "pread", traced)
        monkeypatch.setattr(Filesystem, "read", traced_whole)

    def _add(self, asked: int, got: int) -> None:
        if (reads := getattr(self._here, "reads", None)) is not None:  # the event loop's are no turn's
            reads.append((asked, got))

    @contextlib.contextmanager
    def turn(self):
        self._here.reads = []
        self.taken.append(self._here.reads)
        try:
            yield
        finally:
            self._here.reads = None

    def bounded(self) -> int:
        """All that the turns read, none of them more than one data frame's worth."""
        assert max(asked for turn in self.taken for asked, _ in turn) <= frames.MAX_DATA_BYTES
        assert max(sum(got for _, got in turn) for turn in self.taken) <= frames.MAX_DATA_BYTES
        return sum(got for turn in self.taken for _, got in turn)


def settle(world) -> None:
    world.ledger.transition(lambda view: Decision([Write(
        "INSERT INTO verdicts (run_id, epoch, assignment_id, outcome, tuple_json, final_position, committed_generation) VALUES ('run-1', 1, 'a-1', 'succeeded', '{}', 0, 5)"
    )]))


# --- each operation answers from the run directory -----------------------------------------------------


@pytest.mark.parametrize("state", ["live", "settled", "held"])
async def test_each_operation_answers_from_the_worker_s_run_directory(world, node, state: str) -> None:
    async with reading(world, node) as api_:
        written(node, finished=state == "settled")
        if state == "settled":
            settle(world)
        if state == "held":
            hold_and_stop(world)
        run = api_.run_dir

        for operation in ("status", "tasks"):
            status, headers, body = await api_.get(operation)
            assert (status, headers["content-type"]) == (200, "application/json")
            assert body == (run / f"{operation}.json").read_bytes()
        assert codec.decode((await api_.get("status"))[2])["state"] == (
            "succeeded" if state == "settled" else "running"
        )

        status, headers, body = await api_.get("documents")
        assert (status, headers["content-type"]) == (200, "application/json")
        assert codec.decode(body) == {"items": [{"name": name, "size": size} for name, size in DOCUMENTS.items()]}
        for name, size in DOCUMENTS.items():
            status, headers, body = await api_.get(f"documents/{name}")
            assert (status, headers["content-type"]) == (200, "text/plain; charset=utf-8")
            assert headers["x-content-type-options"] == "nosniff"
            assert len(body) == size and body == (run / name).read_bytes()
        assert max(DOCUMENTS.values()) > 2 * frames.MAX_DATA_BYTES
        await api_.freed()


def test_the_documents_are_those_0x_keeps_in_a_run_directory() -> None:
    assert history.DOCUMENTS == tuple(name for _, name, where, _ in RUN_DOCUMENTS if where == DOC_IN_RUN)
    assert set(history.DOCUMENTS) == set(DOCUMENTS)


# --- the bounds of E.2 and the token at admission ------------------------------------------------------


@pytest.mark.parametrize("limit", ["calls_of_the_link", "clients_of_the_controller"])
async def test_a_read_past_a_limit_is_busy_and_the_place_is_free_after(world, node, monkeypatch, limit: str) -> None:
    if limit == "calls_of_the_link":
        world.controller.link_max_calls, world.controller.link_credit_frames = 1, 2
    else:
        world.controller.clients.limit = 1
    async with reading(world, node) as api_:
        written(node)
        hung = Hung(monkeypatch)
        first = asyncio.ensure_future(api_.get("status"))
        await wait_for_event_async(lambda: hung.entered or None, what="the first read at the worker")

        assert await api_.refused("tasks") == (503, "busy")

        hung.release()
        assert (await first)[0] == 200
        await api_.freed()
        assert (await api_.get("tasks"))[0] == 200


async def test_a_client_that_leaves_before_the_head_gives_its_call_up(world, node, monkeypatch) -> None:
    async with reading(world, node) as api_:
        written(node)
        hung = Hung(monkeypatch)
        _, writer = await asyncio.open_connection("127.0.0.1", api_.port)
        writer.write(
            f"GET /api/v1/runs/run-1/status HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            f"Authorization: Bearer {api_.bearer}\r\n\r\n".encode()
        )
        await wait_for_event_async(lambda: hung.entered or None, what="the read at the worker")

        writer.close()

        await api_.freed()  # its cancel is answered while the read still hangs
        hung.release()
        assert (await api_.get("status"))[0] == 200


async def test_a_revocation_before_the_call_is_admitted_sends_the_worker_nothing(world, node, monkeypatch) -> None:
    """The token is revoked after the request's first judgement and before the call's admission."""
    async with reading(world, node) as api_:
        written(node)
        body = api.Gate._body

        async def revoked_meanwhile(gate, request):
            revoke(world, api_.bearer)
            return await body(gate, request)

        monkeypatch.setattr(api.Gate, "_body", revoked_meanwhile)

        for path in ("status", "tasks", "documents", "documents/notes.md"):
            api_.bearer = token(world, "viewer")
            assert await api_.refused(path) == (401, "revoked")

        assert (api_.link.calls.issued, len(api_.link.service)) == (0, 0)
        await api_.freed()


# --- what is not there --------------------------------------------------------------------------------


async def test_a_file_the_run_directory_has_not_is_not_found(world, node) -> None:
    async with reading(world, node) as api_:
        written(node)
        for name in ("status.json", "tasks.json", "debt.md"):
            (api_.run_dir / name).unlink()

        for path in ("status", "tasks", "documents/debt.md", "documents/none.md"):
            assert await api_.refused(path) == (404, "not_found")
        _, _, listed = await api_.get("documents")
        assert "debt.md" not in [one["name"] for one in codec.decode(listed)["items"]]
        # an epoch whose engine wrote nothing yet
        assert await api_.refused("status", run="run-2") == (404, "not_found")
        assert codec.decode((await api_.get("documents", run="run-2"))[2]) == {"items": []}
        await api_.freed()


async def test_an_unknown_run_and_one_never_assigned_say_which(world, node) -> None:
    world.ledger.transition(lambda view: Decision([Write(
        "INSERT INTO jobs VALUES ('job-q', ?, ?, 'node-a', 'run-q', 1)", (manifests.PAYLOAD, manifests.SHA)
    )]))
    async with reading(world, node) as api_:
        for path in ("status", "tasks", "documents", "documents/notes.md"):
            assert await api_.refused(path, run="run-zz") == (404, "run_not_found")
            assert await api_.refused(path, run="run-q") == (404, "not_assigned")
        assert api_.link.calls.issued == 0


async def test_a_legacy_run_answers_what_it_holds_and_records_no_more(world, node) -> None:
    async with reading(world, node) as api_:
        for assignment in ("a-1", "a-2"):
            record = node.records.assignment(assignment)
            del record["history"]  # as a1 wrote it: its engine records no history
            write_record(node.records._assignment_path(assignment), record)
        (api_.run_dir / "notes.md").write_bytes(b"what a1 left\n")

        status, _, body = await api_.get("documents/notes.md")
        assert (status, body) == (200, b"what a1 left\n")
        assert codec.decode((await api_.get("documents"))[2]) == {"items": [{"name": "notes.md", "size": 13}]}
        for path in ("status", "tasks", "documents/debt.md", "documents/composite-prd.md"):
            assert await api_.refused(path) == (404, "not_recorded")
        assert await api_.refused("documents", run="run-2") == (404, "not_recorded")
        # what is none of history's files is not found, recorded or not
        assert await api_.refused("documents/identity.json") == (404, "not_found")


# --- a body that is not whole is never passed off as one -----------------------------------------------


@pytest.mark.parametrize("name", ["notes.md", "debt.md"], ids=["long", "empty"])
async def test_a_last_check_that_fails_drops_the_client_without_a_clean_end(
    world, node, monkeypatch, name: str
) -> None:
    async with reading(world, node) as api_:
        written(node)
        check = history.File.check

        def replaced(body):
            new = api_.run_dir / "new"
            new.write_bytes(b"x" * DOCUMENTS[name])
            new.replace(api_.run_dir / name)
            check(body)

        monkeypatch.setattr(history.File, "check", replaced)

        status, headers, body = await raw(api_.port, f"/api/v1/runs/run-1/documents/{name}", api_.bearer)

        assert status == 200 and len(body) < int(headers["content-length"])
        await api_.freed()


async def test_a_file_the_worker_cannot_read_is_said_before_the_head(world, node, monkeypatch) -> None:
    async with reading(world, node) as api_:
        written(node)

        def failing(body):
            raise OSError("the disk failed")

        monkeypatch.setattr(history.File, "head", failing)

        assert await api_.refused("status") == (502, "history_unreadable")
        await api_.freed()
