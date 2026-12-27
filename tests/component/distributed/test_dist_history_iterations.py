"""The iteration list and the cost of a run over the API (PRD E.4), answered from the ``meta.json`` of
each iteration in the run directory of the worker that has the run.

The controller, its API, node-a's worker and its launcher are the real ones in this process, the link a
loopback websocket; the run directory holds what the fake engine writes, without its fsyncs.
"""

from __future__ import annotations

import json
import math
import os
import shutil
from pathlib import Path
from typing import Any

import pytest

from ralphd.dist.protocol import codec
from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import api
from ralphd.dist.protocol import cursors, engine_records, frames
from ralphd.dist.protocol.durable import Filesystem, write_record
from ralphd.dist.worker import history
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.history import History, Shape
from tests.component.distributed.test_dist_api_gate import revoke, token
from tests.component.distributed.test_dist_history_reads import Reading, reading, world  # noqa: F401
from tests.component.distributed.test_dist_worker_start import node  # noqa: F401 - a fixture

pytestmark = pytest.mark.component

MANY = 1200


class _NoSync(Filesystem):
    def fsync(self, fd: int) -> None:
        pass

    def fsync_dir(self, directory: str) -> None:
        pass


def written(node, iterations: int, run: str = "run-1") -> Path:
    """What the engine of `run`'s first epoch writes of `iterations` iterations, one event each."""
    engine = History(
        node.run_root / run, assignment=run.replace("run", "a"), epoch=1, clock=FakeClock(), fs=_NoSync(),
        shape=Shape(events=iterations, iterations=iterations),
    )
    engine.start()
    for seq in range(1, iterations + 1):
        engine.event(seq)
    engine.finish("succeeded")
    return node.run_root / run


def meta_of(run_dir: Path, number: int) -> Path:
    return run_dir / "iterations" / f"{number:04d}" / "meta.json"


def recorded(run_dir: Path, number: int) -> dict[str, Any]:
    return json.loads(meta_of(run_dir, number).read_bytes())


def rewrite(run_dir: Path, number: int, **changed: Any) -> None:
    """Iteration `number`'s record with `changed`; a member given as ``...`` is taken out."""
    record = {**recorded(run_dir, number), **changed}
    meta_of(run_dir, number).write_text(json.dumps({k: v for k, v in record.items() if v is not ...}))


async def said(api_: Reading, path: str, **more: Any) -> dict[str, Any]:
    status, headers, body = await api_.get(path, **more)
    assert (status, headers["content-type"]) == (200, "application/json"), body
    return json.loads(body)


async def pages(api_: Reading, limit: int | None = None) -> list[list[dict[str, Any]]]:
    found, cursor = [], None
    while True:
        asked = [f"limit={limit}"] if limit else []
        asked += [f"cursor={cursor}"] if cursor else []
        page = await said(api_, "iterations" + ("?" + "&".join(asked) if asked else ""))
        found.append(page["items"])
        if (cursor := page["cursor"]) is None:
            return found


def opened_records(monkeypatch) -> list[str]:
    """Every iteration's file that is opened from here on, by its path."""
    opened: list[str] = []
    real = os.open

    def traced(path, flags, *rest, dir_fd=None):
        name = os.fspath(path)
        if isinstance(name, str) and os.path.basename(name) in ("meta.json", "output.jsonl"):
            opened.append(name if dir_fd is None else os.path.join(os.readlink(f"/proc/self/fd/{dir_fd}"), name))
        return real(path, flags, *rest, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", traced)
    return opened


# --- the list ------------------------------------------------------------------------------------------


async def test_the_iterations_page_in_order_without_gap_or_repeat(world, node) -> None:
    async with reading(world, node) as api_:
        run_dir = written(node, MANY)

        first = await said(api_, "iterations")
        assert [one["number"] for one in first["items"]] == list(range(1, 101))  # 100 when none is said
        assert first["items"][0] == recorded(run_dir, 1)
        for limit, sizes in ((None, [100] * 12), (500, [500, 500, 200]), (7, [7] * 171 + [3])):
            walked = await pages(api_, limit)
            assert [len(page) for page in walked] == sizes
            assert [one for page in walked for one in page] == [recorded(run_dir, n) for n in range(1, MANY + 1)]
        await api_.freed()


async def test_a_page_opens_its_own_iterations_records_and_no_others(world, node, monkeypatch) -> None:
    async with reading(world, node) as api_:
        run_dir = written(node, MANY)
        opened = opened_records(monkeypatch)

        page = await said(api_, f"iterations?limit=20&cursor={cursors.after_iteration('run-1', 600)}")

        assert [one["number"] for one in page["items"]] == list(range(601, 621))
        assert opened == [str(meta_of(run_dir.resolve(), number)) for number in range(601, 621)]
        await api_.freed()


@pytest.mark.parametrize(("query", "reason"), [
    ("limit=0", "bad_limit"), ("limit=501", "bad_limit"), ("limit=ten", "bad_limit"), ("limit=", "bad_limit"),
    ("cursor=", "bad_cursor"), ("cursor=none", "bad_cursor"), ("cursor={other}", "bad_cursor"),
    ("after=3", "bad_request"),
])
async def test_a_page_that_names_none_is_refused_before_any_call(world, node, query: str, reason: str) -> None:
    async with reading(world, node) as api_:
        written(node, 3)

        query = query.format(other=cursors.after_iteration("run-2", 1))

        assert await api_.refused(f"iterations?{query}") == (400, reason)
        assert api_.link.calls.issued == 0


# --- what one turn of a thread reads -------------------------------------------------------------------


@pytest.mark.parametrize("size", [
    frames.MAX_DATA_BYTES - 1, frames.MAX_DATA_BYTES, frames.MAX_DATA_BYTES + 1, 2 * frames.MAX_DATA_BYTES,
    history.META_BYTES,
])
@pytest.mark.parametrize("path", ["iterations", "cost"])
async def test_a_turn_reads_one_data_frame_s_worth_at_most(world, node, monkeypatch, path: str, size: int) -> None:
    turns: list[list[int]] = []  # of each turn, what each of its reads asked for and got
    head, pread = history.Made.head, os.pread

    def turn(body):
        turns.append([])
        return head(body)

    def traced(fd, asked, offset):
        got = pread(fd, asked, offset)
        turns[-1].append((asked, len(got)))
        return got

    async with reading(world, node) as api_:
        run_dir = written(node, 3)
        for number in (1, 2, 3):
            padded = {**recorded(run_dir, number), "note": ""}
            padded["note"] = "x" * (size - len(json.dumps(padded)))
            meta_of(run_dir, number).write_text(json.dumps(padded))
            assert meta_of(run_dir, number).stat().st_size == size
        monkeypatch.setattr(history.Made, "head", turn)
        monkeypatch.setattr(os, "pread", traced)

        answered = await said(api_, path)

        assert [one["number"] for one in answered["items"]] == [1, 2, 3]
        assert sum(got for one in turns for _, got in one) == 3 * size
        assert max(asked for one in turns for asked, _ in one) <= frames.MAX_DATA_BYTES
        assert max(sum(got for _, got in one) for one in turns) <= frames.MAX_DATA_BYTES
        await api_.freed()


# --- the epochs asked for ------------------------------------------------------------------------------


async def test_the_list_ends_before_an_iteration_of_an_epoch_not_asked_for(world, node) -> None:
    async with reading(world, node) as api_:
        run_dir = written(node, 5)
        for number in (3, 4, 5):
            rewrite(run_dir, number, epoch=2)

        assert await said(api_, "iterations") == {"items": [recorded(run_dir, n) for n in (1, 2)], "cursor": None}
        after = cursors.after_iteration("run-1", 3)
        assert await said(api_, f"iterations?cursor={after}") == {"items": [], "cursor": None}
        cost = await said(api_, "cost")
        assert [one["number"] for one in cost["items"]] == [1, 2]
        assert cost["total"]["input"] == 20
        await api_.freed()


@pytest.mark.parametrize("last", [None, 1, 2], ids=["no_engine", "the_epoch_asked_for", "a_later_epoch"])
async def test_records_without_an_epoch_are_those_asked_for_unless_a_later_engine_came(
    world, node, last: int | None
) -> None:
    """A record of 0.x's layout says no epoch. An engine creates its source before its first iteration."""
    async with reading(world, node) as api_:
        run_dir = written(node, 2)
        for number in (1, 2):
            rewrite(run_dir, number, epoch=...)
        if last is not None:
            for epoch in range(1, last + 1):
                source = Path(engine_records.source_path(run_dir, epoch))
                source.parent.mkdir(exist_ok=True)
                source.touch()

        for path in ("iterations", "cost"):
            if last == 2:
                assert await api_.refused(path) == (502, "history_unreadable")
            else:
                assert [one["number"] for one in (await said(api_, path))["items"]] == [1, 2]
        await api_.freed()


# --- the cost ------------------------------------------------------------------------------------------


def _added(usages: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "input": sum(one.get("input", 0) for one in usages),
        "output": sum(one.get("output", 0) for one in usages),
        "cost": {"total": math.fsum(one["cost"]["total"] for one in usages if "cost" in one)},
    }


async def test_the_cost_is_each_iteration_s_usage_and_their_total(world, node) -> None:
    async with reading(world, node) as api_:
        run_dir = written(node, MANY)
        rewrite(run_dir, 3, usage=...)
        rewrite(run_dir, 4, usage=None)
        rewrite(run_dir, 5, usage={})  # recorded: it reached no model
        rewrite(run_dir, 700, usage={"input": 7, "costPriced": False, "costBasis": "subscription"})

        cost = await said(api_, "cost")
        listed = [one for page in await pages(api_, 500) for one in page]

        assert cost["items"] == [{"number": one["number"], "usage": one.get("usage")} for one in listed]
        assert [one["usage"] for one in cost["items"][2:5]] == [None, None, {}]
        paged = [one["usage"] for one in listed if one.get("usage") is not None]
        assert cost["total"] == _added(paged)
        assert cost["total"]["input"] == 10 * (MANY - 4) + 7
        await api_.freed()


# --- what is not there ---------------------------------------------------------------------------------


@pytest.mark.parametrize("gone", ["record", "directory"])
async def test_an_iteration_missing_before_a_later_one_is_named(world, node, gone: str) -> None:
    async with reading(world, node) as api_:
        run_dir = written(node, 12)
        if gone == "record":
            meta_of(run_dir, 7).unlink()
        else:
            shutil.rmtree(meta_of(run_dir, 7).parent)

        for path in ("iterations", "iterations?limit=7", "cost"):
            status, _, body = await api_.get(path)
            assert (status, codec.decode(body)) == (
                502, {"ok": False, "status": 502, "reason": "history_incomplete", "iteration": 7}
            )
        # a page that does not hold it reads none of it
        assert [one["number"] for one in (await said(api_, "iterations?limit=6"))["items"]] == list(range(1, 7))
        after = cursors.after_iteration("run-1", 7)
        assert len((await said(api_, f"iterations?cursor={after}"))["items"]) == 5
        await api_.freed()


async def test_the_latest_iteration_without_its_record_is_not_listed_yet(world, node) -> None:
    async with reading(world, node) as api_:
        run_dir = written(node, 4)
        meta_of(run_dir, 4).unlink()

        for path in ("iterations", "cost"):
            assert [one["number"] for one in (await said(api_, path))["items"]] == [1, 2, 3]
        assert await said(api_, "iterations?limit=3") == {
            "items": [recorded(run_dir, n) for n in (1, 2, 3)], "cursor": cursors.after_iteration("run-1", 3),
        }
        assert await said(api_, f"iterations?cursor={cursors.after_iteration('run-1', 3)}") == {
            "items": [], "cursor": None,
        }
        await api_.freed()


async def test_a_run_without_iterations_has_an_empty_list_unless_it_records_none(world, node) -> None:
    async with reading(world, node) as api_:
        assert await said(api_, "iterations", run="run-2") == {"items": [], "cursor": None}
        assert await said(api_, "cost", run="run-2") == {"items": [], "total": {}}

        record = node.records.assignment("a-2")
        del record["history"]  # as a1 wrote it: its engine records no history
        write_record(node.records._assignment_path("a-2"), record)

        for path in ("iterations", "cost"):
            assert await api_.refused(path, run="run-2") == (404, "not_recorded")
        await api_.freed()


@pytest.mark.parametrize(("record", "status", "reason"), [
    ("not json", 502, "history_unreadable"),
    ("[1]", 502, "history_unreadable"),
    ('{"usage": {"input": NaN}}', 502, "history_unreadable"),
    ('{"usage": {"input": 1e999}}', 502, "history_unreadable"),
    (" " * (history.META_BYTES + 1), 502, "history_unreadable"),
    (None, 404, "not_found"),  # a link to a file that is none of the operation's own
], ids=["text", "a_list", "nan", "too_large_a_number", "too_long", "a_link_out"])
async def test_a_record_that_is_none_is_said(world, node, record, status: int, reason: str) -> None:
    async with reading(world, node) as api_:
        run_dir = written(node, 2)
        meta_of(run_dir, 1).unlink()
        if record is None:
            meta_of(run_dir, 1).symlink_to(meta_of(run_dir, 2))
        else:
            meta_of(run_dir, 1).write_text(record)

        for path in ("iterations", "cost"):
            assert await api_.refused(path) == (status, reason)
        await api_.freed()


async def test_an_iterations_directory_that_is_a_link_is_not_listed(world, node) -> None:
    async with reading(world, node) as api_:
        run_dir = written(node, 2)
        (run_dir / "iterations").rename(node.run_root / "elsewhere")
        (run_dir / "iterations").symlink_to(node.run_root / "elsewhere")

        for path in ("iterations", "cost"):
            assert await api_.refused(path) == (404, "not_found")
        await api_.freed()


# --- the token and the policy --------------------------------------------------------------------------


async def test_both_routes_judge_the_token_as_the_call_is_admitted(world, node, monkeypatch) -> None:
    async with reading(world, node) as api_:
        written(node, 2)
        narrowed = token(world, "viewer", actions=["runs"])
        for path in ("iterations", "cost"):
            assert await api_.refused(path, bearer=narrowed) == (403, "not_allowed")
        body = api.Gate._body

        async def revoked_meanwhile(gate, request):
            revoke(world, api_.bearer)
            return await body(gate, request)

        monkeypatch.setattr(api.Gate, "_body", revoked_meanwhile)
        for path in ("iterations", "cost"):
            api_.bearer = token(world, "viewer")
            assert await api_.refused(path) == (401, "revoked")

        assert (api_.link.calls.issued, len(api_.link.service)) == (0, 0)
        await api_.freed()
