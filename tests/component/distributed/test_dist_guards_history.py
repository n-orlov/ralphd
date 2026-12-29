"""The witnesses of the guards of the history reads: ``path_confined``, with the run directory it and the
confinement's tests are made of, ``last_byte_waits_for_end``, a follower's ``log_end_is_proven`` and
``late_error_is_for_its_epoch`` (PRD E.4), ``history_unavailable_is_said`` (E.5), and the log stream's
``stream_resumes_exactly`` (F.1), and the viewers' ``stall_is_blocked_output`` (F.2)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Generator
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs, nominated

needs.require_websockets()

from ralphd.dist.controller import audit, following
from ralphd.dist.protocol import codec, frames
from ralphd.dist.worker import confine, history, reading
from ralphd.dist.worker import following as worker_following
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.proxy import of_type
from tests.component.distributed.test_dist_api_gate import listening, token
from tests.component.distributed.test_dist_history_acceptance import around, resumed  # noqa: F401 - a fixture
from tests.component.distributed.test_dist_history_follow import (
    growing,  # noqa: F401 - a fixture
    ran,
    ran_as_legacy,
)
from tests.component.distributed.test_dist_history_reads import raw, reading as api_reading, world, written  # noqa: F401
from tests.component.distributed.test_dist_stream_events import commit, stepping, turns
from tests.component.distributed.test_dist_stream_logs import (
    Stream,
    clocks,  # noqa: F401 - a fixture
    settle,
    whole,
    written_logs,
)
from tests.component.distributed.test_dist_worker_start import node  # noqa: F401 - a fixture
from tests.event_wait import scaled, wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

SECRET = b"not for any reader\n"
NOTES = b"# Notes\n"


class Records:
    """A worker's records, as far as a history read asks them: assignment ``a-1`` of run-1."""

    def __init__(self, *, records_history: bool = True) -> None:
        self.records_history = records_history

    def assignment_in_turns(self, assignment: str, limit: int) -> Generator[bytes, None, dict | None]:
        yield from ()  # read in its first turn
        return {"run": "run-1", "history": self.records_history} if assignment == "a-1" else None


class Runs:
    """A run root with run-1, and beside the run root a file that is none of its history."""

    def __init__(self, directory: Path) -> None:
        self.root = directory / "runs"
        self.run = self.root / "run-1"
        self.run.mkdir(parents=True)
        self.outside = directory / "secret"
        self.outside.write_bytes(SECRET)

    def read(self, operation: str, name: str | None = None, **fs) -> bytes | str:
        """The body the worker's operation answers, or the reason it refuses with."""
        arguments = {"run": "run-1", "assignments": ["a-1"], **({} if name is None else {"name": name})}
        body = history.operations(str(self.root), Records(), **fs)[operation](arguments)
        try:
            length, _ = body.head()
            said = b""
            while len(said) < length:
                said += body.read(length - len(said))
            body.check()
            return said
        except reading.Refused as refused:
            return refused.reason
        finally:
            body.close()


@pytest.mark.parametrize("variant", ["links_and_names_out_of_an_operation_s_files"])
def test_guard_path_confined(tmp_path, variant: str) -> None:
    runs = Runs(tmp_path)
    (runs.run / "identity.json").write_bytes(SECRET)
    (runs.run / "status.json").symlink_to("../../secret")
    (runs.run / "tasks.json").symlink_to("identity.json")
    (runs.run / "notes.md").write_bytes(NOTES)

    with nominated.transition():
        served = [
            runs.read("status"),
            runs.read("tasks"),
            runs.read("documents", "identity.json"),
            runs.read("documents", "../../secret"),
            runs.read("documents", str(runs.outside)),
        ]

    assert served == ["not_found"] * 5, "service: a file outside the operation's own was served"
    assert runs.read("documents", "notes.md") == NOTES


@pytest.mark.parametrize("variant", ["an_error_after_the_last_data_frame"])
async def test_guard_last_byte_waits_for_end(world, node, monkeypatch, variant: str) -> None:
    async with api_reading(world, node) as api_:
        written(node)

        def changed(body):
            raise reading.Refused(reading.CHANGED)

        monkeypatch.setattr(history.Window, "check", changed)

        with nominated.transition():
            status, headers, body = await raw(api_.port, "/api/v1/runs/run-1/logs", api_.bearer)

        assert status == 200 and len(body) < int(headers["content-length"]), (
            "service: a cut body was passed off as whole"
        )
        await api_.freed()


class LiveRecord:
    """A worker's records, as far as a follower asks them: assignment ``a-1`` of run-1, its engine live."""

    record = {"assignment": "a-1", "run": "run-1", "epoch": 1, "history": True, "state": "live"}

    def assignment_in_turns(self, assignment: str, limit: int) -> Generator[bytes, None, dict]:
        yield from ()
        return self.record

    def assignment_stamp(self, assignment: str) -> tuple[int, int, int]:
        return 1, 1, 1


@pytest.mark.parametrize("variant", ["files_that_look_whole_under_a_live_record"])
def test_guard_log_end_is_proven(tmp_path, variant: str) -> None:
    runs = Runs(tmp_path)
    iteration = runs.run / "iterations" / "0001"
    iteration.mkdir(parents=True)
    (iteration / "output.jsonl").write_bytes(b"one\n")
    (iteration / "meta.json").write_text(json.dumps({"epoch": 1, "endedAt": 1.0}))
    operations = worker_following.operations(str(runs.root), LiveRecord(), FakeClock())
    body = operations["follow"]({"run": "run-1", "assignments": ["a-1"], "epoch": 1})

    with nominated.transition():
        while body.head() is None:
            pass
        said = []
        while (data := body.read(frames.MAX_DATA_BYTES)) != b"":
            said += [] if data is None else [frames.decode_record(data).data]
        _, complete = body.mark()
    body.close()

    assert complete is None, "service: an epoch's log was said to be complete without proof"
    assert said == [b"one\n"]


@pytest.mark.parametrize("variant", ["not_recorded_behind_a_resume"])
async def test_guard_late_error_is_for_its_epoch(world, node, around, variant: str) -> None:
    async with around() as api_:
        ran_as_legacy(node, "a-1")
        for held in ("error", "accepted"):
            api_.proxy.set_mode("delay", sender=frames.WORKER, match=of_type(held), seconds=3600)
        follower = following.Follower(
            world.controller, world.ledger, audit.Request(audit.LOCAL, "api", "run_read", "run-1")
        )
        waits = asyncio.ensure_future(follower.next())
        await wait_for_event_async(lambda: api_.proxy.held() or None, what="the error in transit")
        resumed(world)
        await wait_for_event_async(lambda: len(api_.proxy.held()) == 2 or None, what="the acceptance in transit")
        api_.proxy.set_mode("pass", sender=frames.WORKER)
        late, _ = api_.proxy.held()

        with nominated.transition():
            api_.proxy.release(late)
            said = await asyncio.wait_for(waits, wait_bound())

        assert said == following.Source(following.WAITING), (
            "service: an earlier epoch's not_recorded ended the follower"
        )
        follower.close()
        await api_.freed()


@pytest.mark.parametrize("variant", ["a_read_of_a_run_whose_node_is_away"])
async def test_guard_history_unavailable_is_said(world, node, variant: str) -> None:
    async with node.launching(), listening(world) as port:
        bearer = token(world, "viewer")

        with nominated.transition():
            status, headers, body = await asyncio.wait_for(
                raw(port, "/api/v1/runs/run-1/status", bearer), scaled(2.0)
            )

        said = codec.decode(body)
        assert status == 503 and said["reason"] == "node_unreachable"
        assert headers.get("x-history") == "unavailable" and said.get("history") == "unavailable", (
            "service: a history read's 503 did not say that the history is unavailable"
        )
        assert (said["node"], said["run"], said["stale"], said["last_contact"]) == ("node-a", "run-1", True, None)


def test_a_refusal_of_the_confinement_is_of_no_file(tmp_path) -> None:
    runs = Runs(tmp_path)
    with pytest.raises(confine.Outside):
        confine.open_confined(str(runs.root), "run-1", "identity.json", lambda place: place == ("notes.md",))
    with pytest.raises(FileNotFoundError):
        confine.open_confined(str(runs.root), "run-1", "notes.md", lambda place: place == ("notes.md",))


@pytest.mark.parametrize("variant", ["a_restart_from_the_first_piece_of_a_record"])
async def test_guard_stream_resumes_exactly(world, node, clocks, variant: str) -> None:
    logged = b"x" * 12_000 + b"\n"  # one data frame's record, which two messages take
    async with api_reading(world, node) as api_:
        written_logs(api_, logged)
        await ran(api_)
        settle(api_)

        with nominated.transition():
            first = (await whole(await Stream.open(api_.port, api_.bearer), clocks)).messages[0]
        again = await whole(
            await Stream.open(api_.port, api_.bearer, headers=[("Last-Event-ID", first.id)]), clocks
        )

        assert first.bytes + again.data == logged, "service: a restart from a message's id did not give the rest"
        await api_.freed()


@pytest.mark.parametrize("variant", ["an_idle_and_an_offline_stream"])
async def test_guard_stall_is_blocked_output(world, variant: str) -> None:
    commit(world, 1)
    async with listening(world) as port:
        bearer = token(world, "viewer")
        idle = await Stream.open(port, bearer, of="events")
        offline = await Stream.open(port, bearer)  # no worker is linked
        assert (await idle.message()).name == "event" and (await offline.message()).name == "source"

        with nominated.transition():
            for _ in range(6 * world.controller.viewer_stall):  # three times the stall time
                world.controller.clock.advance(0.5)
                await turns()

        assert world.controller.clients.count == 2, "service: a stream with nothing waiting was dropped as stalled"
        commit(world, 1)
        assert (await idle.message(stepping(world))).data["seq"] == 2
        idle.close()
        offline.close()
        await wait_for_event_async(lambda: not world.controller.clients.count or None, what="the streams to be over")

