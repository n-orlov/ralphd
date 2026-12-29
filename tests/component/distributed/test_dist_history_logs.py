"""The logs of a run over the API (PRD E.4): one byte stream over the iterations, or one iteration's,
read in windows by cursor and limit, or from its tail.

The controller, its API, node-a's worker and launcher are the real ones in this process, the link a
loopback websocket; the run directory holds what the fake engine writes.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import shutil
from pathlib import Path

import pytest

from ralphd.dist.protocol import codec, cursors, frames
from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol.durable import Filesystem
from ralphd.dist.worker import history, serving
from ralphd.dist.worker.reading import CHANGED, Refused
from ralphd.log_merge import ITERATIONS_DIR, OUTPUT_FILENAME
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.history import META_FILE, History, Shape
from ralphd.testing.distfake.proxy import of_type
from tests.component.distributed.test_dist_history_acceptance import around, resumed  # noqa: F401 - a fixture
from tests.component.distributed.test_dist_history_reads import Turns, raw, reading, world  # noqa: F401
from tests.component.distributed.test_dist_worker_start import node  # noqa: F401 - a fixture
from tests.event_wait import wait_for_event_async

pytestmark = pytest.mark.component

FRAME = frames.MAX_DATA_BYTES


def engine_of(run_dir: Path, *, epoch: int = 1, assignment: str = "a-1", **shape) -> History:
    return History(
        run_dir, assignment=assignment, epoch=epoch, clock=FakeClock(), fs=Filesystem(), shape=Shape(**shape)
    )


def finished(run_dir: Path, **shape) -> None:
    engine = engine_of(run_dir, **shape)
    engine.start()
    engine.finish("succeeded")


def log(run_dir: Path, number: int) -> Path:
    return run_dir / ITERATIONS_DIR / f"{number:04d}" / OUTPUT_FILENAME


def logs_of(run_dir: Path) -> list[bytes]:
    numbers = sorted(int(one.name) for one in (run_dir / ITERATIONS_DIR).iterdir())
    return [log(run_dir, number).read_bytes() for number in numbers]


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


async def window(api_, query: str = "") -> tuple[bytes, int, int, str, bool]:
    """A window's bytes and what its headers say: the stream's size, its start, the next cursor and
    whether it reaches the end."""
    status, headers, body = await api_.get(f"logs?{query}" if query else "logs")
    assert status == 200, (query, body)
    assert headers["content-type"] == "text/plain; charset=utf-8"
    assert headers["x-content-type-options"] == "nosniff"
    size, start = int(headers["x-log-size"]), int(headers["x-log-start"])
    end = {"1": True, "0": False}[headers["x-log-eof"]]
    assert end == (start + len(body) == size)
    return body, size, start, headers["x-log-next"], end


async def walked(api_, *, limit: int, cursor: str | None = None, query: str = "") -> tuple[bytes, str]:
    """All the bytes from `cursor` to the end, `limit` at a time, and the cursor there."""
    said = b""
    while True:
        asked = f"limit={limit}{query}" + ("" if cursor is None else f"&cursor={cursor}")
        body, size, start, cursor, end = await window(api_, asked)
        assert len(body) == min(limit, size - start)
        said += body
        if end:
            return said, cursor


async def incomplete(api_, query: str) -> int:
    status, _, body = await api_.get(f"logs?{query}")
    said = codec.decode(body)
    assert (status, said["reason"]) == (502, "history_incomplete"), said
    return said["iteration"]


# --- one stream over the iterations ---------------------------------------------------------------------


@pytest.mark.parametrize("limit", [999, FRAME, 40_000, 1 << 20])
async def test_windows_join_to_the_bytes_of_the_files(world, node, limit: int) -> None:
    async with reading(world, node) as api_:
        finished(api_.run_dir, iterations=3, log_bytes=40_000)
        files = logs_of(api_.run_dir)
        whole = b"".join(files)

        said, _ = await walked(api_, limit=limit)

        assert (len(said), digest(said)) == (120_000, digest(whole))
        for number, data in enumerate(files, 1):
            alone, _ = await walked(api_, limit=limit, query=f"&iteration={number}")
            assert digest(alone) == digest(data), number
        await api_.freed()


async def test_the_headers_say_where_a_window_is(world, node) -> None:
    async with reading(world, node) as api_:
        finished(api_.run_dir, iterations=2, log_bytes=100)
        whole = b"".join(logs_of(api_.run_dir))

        body, size, start, after, end = await window(api_)  # no limit: all of a short stream
        assert (body, size, start, end) == (whole, 200, 0, True)
        body, size, start, after, end = await window(api_, "limit=30")
        assert (body, size, start, end) == (whole[:30], 200, 0, False)
        body, size, start, after, end = await window(api_, f"limit=90&cursor={after}")  # over the border
        assert (body, size, start, end) == (whole[30:120], 200, 30, False)
        body, size, start, last, end = await window(api_, f"cursor={after}")
        assert (body, size, start, end) == (whole[120:], 200, 120, True)
        # at the end: empty, and the same place again
        assert await window(api_, f"cursor={last}") == (b"", 200, 200, last, True)
        body, size, start, after, end = await window(api_, "iteration=2&limit=10")
        assert (body, size, start, end) == (whole[100:110], 100, 0, False)
        await api_.freed()


async def test_a_run_with_no_bytes_yet_stands_at_its_start(world, node) -> None:
    async with reading(world, node) as api_:
        engine = engine_of(api_.run_dir, events=1, log_bytes=50)
        engine.start()

        body, size, start, first, end = await window(api_)
        assert (body, size, start, end) == (b"", 0, 0, True)
        assert cursors.log_place(first, "run-1") == (0, 0)

        engine.event(1)
        assert (await window(api_, f"cursor={first}"))[0] == log(api_.run_dir, 1).read_bytes()
        engine.close()
        await api_.freed()


async def test_a_walk_goes_on_while_the_log_grows_and_across_a_resume(world, node, around) -> None:
    async with around() as api_:
        engine = engine_of(api_.run_dir, events=7, iterations=3, log_bytes=21_000)
        engine.start()
        said, cursor = await walked(api_, limit=4_000)
        for seq in range(1, 8):
            engine.event(seq)
            more, cursor = await walked(api_, limit=4_000, cursor=cursor)
            said += more
        engine.finish("succeeded")
        more, cursor = await walked(api_, limit=4_000, cursor=cursor)
        said += more
        assert len(said) == 63_000 and said == b"".join(logs_of(api_.run_dir))

        _, assignment = resumed(world)
        await api_.accepted(assignment)
        finished(api_.run_dir, epoch=2, assignment=assignment, iterations=2, log_bytes=5_000, seed=1)

        more, _ = await walked(api_, limit=4_000, cursor=cursor)

        assert len(more) == 10_000
        assert digest(said + more) == digest(b"".join(logs_of(api_.run_dir)))
        await api_.freed()


# --- the tail -------------------------------------------------------------------------------------------


def line_starts(files: list[bytes]) -> list[int]:
    """Where a line starts in the files joined: each file's start, and after each newline."""
    found, base = {0}, 0
    for data in files:
        found.add(base)
        found.update(base + at + 1 for at, byte in enumerate(data) if byte == ord("\n"))
        base += len(data)
    return sorted(found | {base})


# lines longer than a data frame among short ones; each log's last line is cut short, without a newline
LINES = {"iterations": 3, "log_bytes": 50_000, "line_bytes": (100, 40_000, 7)}


@pytest.mark.parametrize(
    "tail", [0, 1, 7, 100, 9_000, 9_893, 40_000, 49_999, 50_000, 50_001, 100_003, 150_000, 150_001]
)
async def test_a_tail_starts_at_a_line_start(world, node, monkeypatch, tail: int) -> None:
    async with reading(world, node) as api_:
        finished(api_.run_dir, **LINES)
        files = logs_of(api_.run_dir)
        for query, taken in (("", files), ("&iteration=2", files[1:2])):
            whole = b"".join(taken)
            expected = next(at for at in line_starts(taken) if at >= len(whole) - tail)
            turns = Turns(monkeypatch)

            body, size, start, after, end = await window(api_, f"tail={tail}{query}")

            assert (body, size, start, end) == (whole[expected:], len(whole), expected, True), query
            turns.bounded()  # the search for the line start reads a frame's worth in a turn
            assert (await window(api_, f"cursor={after}{query}"))[0] == b""
            monkeypatch.undo()
        await api_.freed()


async def test_many_logs_are_sized_and_read_a_frame_s_worth_in_a_turn(world, node, monkeypatch) -> None:
    async with reading(world, node) as api_:
        finished(api_.run_dir, iterations=70, log_bytes=1_000)
        turns = Turns(monkeypatch)

        said, _ = await walked(api_, limit=1 << 20)

        assert said == b"".join(logs_of(api_.run_dir))
        assert turns.bounded() > 70_000
        await api_.freed()


# --- cursors and parameters -----------------------------------------------------------------------------


def _text(value: object) -> str:
    said = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")
    return base64.urlsafe_b64encode(said).decode("ascii").rstrip("=")


@pytest.mark.parametrize("cursor", [
    "x", "!!!", "%C3%A9", "", _text([1, 2]), _text({"run": "run-1", "iteration": 1}),
    _text({"run": "run-1", "iteration": 1, "offset": -1}), cursors.after_iteration("run-1", 1),
    cursors.in_log("run-2", 1, 0),  # another run's
    cursors.in_log("run-1", 1, 101), cursors.in_log("run-1", 2, 101),  # past an iteration's end
    cursors.in_log("run-1", 3, 0),  # no such iteration
    cursors.in_log("run-1", 0, 1),
], ids=[
    "text", "no_base64", "not_ascii", "empty", "a_list", "a_field_short", "negative", "a_page_s",
    "another_run", "past_the_first", "past_the_end", "no_iteration", "past_the_start",
])
async def test_a_cursor_that_names_no_place_is_refused(world, node, cursor: str) -> None:
    async with reading(world, node) as api_:
        finished(api_.run_dir, iterations=2, log_bytes=100)

        assert await api_.refused(f"logs?cursor={cursor}") == (400, "bad_cursor")
        await api_.freed()


async def test_a_cursor_of_another_iteration_is_no_place_of_one_iteration_s_log(world, node) -> None:
    async with reading(world, node) as api_:
        finished(api_.run_dir, iterations=2, log_bytes=100)

        for place in ((0, 0), (1, 100), (2, 101)):
            asked = f"logs?iteration=2&cursor={cursors.in_log('run-1', *place)}"
            assert await api_.refused(asked) == (400, "bad_cursor"), place
        body, *_ = await window(api_, f"iteration=2&cursor={cursors.in_log('run-1', 2, 100)}")
        assert body == b""
        await api_.freed()


@pytest.mark.parametrize(("query", "status", "reason"), [
    ("limit=0", 400, "bad_limit"), ("limit=x", 400, "bad_limit"), ("limit=-1", 400, "bad_limit"),
    ("tail=-1", 400, "bad_limit"), ("tail=", 400, "bad_limit"), ("tail=3&limit=3", 400, "bad_request"),
    (f"tail=3&cursor={cursors.in_log('run-1', 0, 0)}", 400, "bad_request"),
    ("iteration=0", 400, "bad_request"), ("iteration=x", 400, "bad_request"), ("run=run-1", 400, "bad_request"),
    ("iteration=3", 404, "not_found"),
])
async def test_a_window_that_cannot_be_asked_for(world, node, query: str, status: int, reason: str) -> None:
    async with reading(world, node) as api_:
        finished(api_.run_dir, iterations=2, log_bytes=100)

        assert await api_.refused(f"logs?{query}") == (status, reason)
        await api_.freed()


# --- what is missing, and what is none of the logs ------------------------------------------------------


@pytest.mark.parametrize("gone", ["the_iteration", "its_log", "its_record"])
async def test_an_iteration_missing_before_a_later_one_is_named(world, node, gone: str) -> None:
    async with reading(world, node) as api_:
        finished(api_.run_dir, iterations=3, log_bytes=100)
        if gone == "its_log":
            log(api_.run_dir, 2).unlink()
        elif gone == "its_record":
            log(api_.run_dir, 2).with_name(META_FILE).unlink()
        else:
            shutil.rmtree(log(api_.run_dir, 2).parent)

        for query in ("", "limit=10", "tail=1", "iteration=2"):
            assert await incomplete(api_, query) == 2, query
        assert (await window(api_, "iteration=3"))[0] == log(api_.run_dir, 3).read_bytes()
        await api_.freed()


async def test_the_latest_log_not_written_yet_is_empty(world, node) -> None:
    async with reading(world, node) as api_:
        finished(api_.run_dir, iterations=2, log_bytes=100)
        log(api_.run_dir, 2).unlink()

        body, size, _, after, end = await window(api_)

        assert (body, size, end) == (log(api_.run_dir, 1).read_bytes(), 100, True)
        assert cursors.log_place(after, "run-1") == (1, 100)
        assert (await window(api_, "iteration=2"))[:2] == (b"", 0)
        await api_.freed()


async def test_a_log_that_leads_out_of_the_iterations_is_not_found(world, node) -> None:
    async with reading(world, node) as api_:
        finished(api_.run_dir, iterations=2, log_bytes=100)
        log(api_.run_dir, 1).unlink()
        log(api_.run_dir, 1).symlink_to("../../identity.json")
        (api_.run_dir / "identity.json").write_bytes(b"not a log\n")

        for query in ("", "tail=1", "iteration=1"):
            assert await api_.refused(f"logs?{query}") == (404, "not_found"), query
        await api_.freed()


@pytest.mark.parametrize("change", ["shrunk", "replaced"])
@pytest.mark.parametrize("number", [1, 2], ids=["an_earlier_log", "the_last_log"])
async def test_a_log_changed_while_it_is_read_drops_the_client(
    world, node, monkeypatch, change: str, number: int
) -> None:
    async with reading(world, node) as api_:
        finished(api_.run_dir, iterations=2, log_bytes=3 * FRAME)
        read = history.Window.read

        def changed(body, limit):
            data = read(body, limit)
            path = log(api_.run_dir, number)
            if body.left[0][0].number == number and path.exists():
                if change == "shrunk":
                    path.write_bytes(path.read_bytes()[:10])
                elif body.fd is not None:
                    whole = path.read_bytes()
                    path.unlink()
                    path.write_bytes(whole)
            return data

        monkeypatch.setattr(history.Window, "read", changed)

        status, headers, body = await _raw(api_, "")

        assert status == 200 and len(body) < int(headers["content-length"]) == 6 * FRAME
        await api_.freed()


# --- a cut body is never passed off as whole ------------------------------------------------------------


async def _raw(api_, query: str) -> tuple[int, dict[str, str], bytes]:
    return await raw(api_.port, f"/api/v1/runs/run-1/logs?{query}", api_.bearer)


@pytest.mark.parametrize("query", ["", "limit=40000", "limit=100", "at_the_end"])
async def test_an_error_after_the_data_drops_the_client(world, node, monkeypatch, query: str) -> None:
    async with reading(world, node) as api_:
        finished(api_.run_dir, iterations=2, log_bytes=30_000)
        if query == "at_the_end":  # an empty window: the answer itself waits for `end`
            query = f"cursor={cursors.in_log('run-1', 2, 30_000)}"

        def failing(body):
            raise Refused(CHANGED)

        monkeypatch.setattr(history.Window, "check", failing)

        status, headers, body = await _raw(api_, query)

        assert status == 200 and len(body) < int(headers["content-length"])
        await api_.freed()


@pytest.mark.parametrize("off", [1, -1], ids=["more_announced", "less_announced"])
async def test_a_length_other_than_the_head_s_drops_the_client(world, node, monkeypatch, off: int) -> None:
    async with reading(world, node) as api_:
        finished(api_.run_dir, iterations=2, log_bytes=30_000)
        head = serving.ServedCall.head
        monkeypatch.setattr(serving.ServedCall, "head", lambda call, length, about: head(call, length + off, about))

        status, headers, body = await _raw(api_, "limit=40000")

        assert status == 200 and len(body) < int(headers["content-length"]) == 40_000 + off
        await api_.freed()


async def test_a_link_lost_after_the_last_data_drops_the_client(world, node, around) -> None:
    async with around() as api_:
        finished(api_.run_dir, iterations=2, log_bytes=30_000)
        api_.proxy.set_mode("drop", sender=frames.WORKER, match=of_type("end"))
        read = asyncio.ensure_future(_raw(api_, "limit=40000"))
        await wait_for_event_async(
            lambda: any(of_type("end")(one.data) for one in api_.proxy.lost) or None, what="the lost end"
        )
        assert not read.done()

        await api_.cut()
        status, headers, body = await read

        assert status == 200 and len(body) < int(headers["content-length"]) == 40_000
        await wait_for_event_async(
            lambda: not world.controller.clients.count or None, what="the client's place to be free"
        )
