"""A lost history is reported by one evidence entry, however often a link or a look finds it, whatever
case each finds, and whichever step of its write failed.

The worker is that of ``test_dist_worker_looks``: the one `serve_forever` wires, on a fake clock. What
the evidence log holds is read from its files.
"""

from __future__ import annotations

import errno
import json
import os

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import engine_records, manifest
from ralphd.dist.protocol.durable import Filesystem, UnreadableRecord
from ralphd.dist.worker.ingest import INGEST_PAUSE, HistoryUnavailable
from ralphd.testing.distfake import manifests
from tests.component.distributed.test_dist_worker_looks import RETRANSMIT, Wired
from tests.component.distributed.test_dist_worker_looks_lost import full, room, say

pytestmark = pytest.mark.component


class Failing(Filesystem):
    """Fails the named step on the evidence log while it is set, and each reading of `unreadable`."""

    step: str | None = None
    unreadable: str | None = None
    failed = 0

    def _fail(self, step: str, path: str) -> None:
        if step == self.step and "evidence" in path.split(os.sep):
            self.failed += 1
            raise OSError(errno.EIO, f"no {step}", path)

    def rename(self, source: str, target: str) -> None:
        self._fail("rename", target)
        super().rename(source, target)

    def fsync_dir(self, directory: str) -> None:
        self._fail("fsync_dir", directory)
        super().fsync_dir(directory)

    def open_read(self, path: str):
        if path == self.unreadable:
            self.failed += 1
            raise OSError(errno.EIO, "no read", path)
        return super().open_read(path)


@pytest.fixture
async def wired(tmp_path, monkeypatch):
    found = Wired(tmp_path, monkeypatch)
    yield found
    await found.stop()


def logged(wired: Wired) -> list[tuple[int, str, bool]]:
    """The id, case and ack of each report of a lost history that the log's files hold."""
    entries = [json.loads(path.read_bytes()) for path in sorted((wired.state / "evidence").glob("*.json"))]
    return [
        (one["id"], json.loads(one["body"])["case"], one["acked"])
        for one in entries
        if one["kind"] == manifest.HISTORY_KIND
    ]


def reports(wired: Wired) -> dict[int, tuple[int, str]]:
    """Of each `evidence` frame, by its number, the id and case. One that is repeated keeps its number."""
    return {one["number"]: (one["id"], one["body"]["case"]) for one in wired.of("evidence")}


@pytest.mark.parametrize("acked", [True, False], ids=["acked", "not_acked"])
@pytest.mark.parametrize("pauses", [(RETRANSMIT,), (INGEST_PAUSE, RETRANSMIT)], ids=["the_link", "a_look"])
@pytest.mark.parametrize("step", ["rename", "fsync_dir"])
async def test_a_link_reports_a_loss_once_after_a_failed_write(wired, step: str, pauses, acked: bool) -> None:
    """The write failed before or after the entry was at its path. The link finds the loss again at its
    next interval, or after a look has met the entry and sent it, and it was acknowledged meanwhile."""
    disk = Failing()
    await full(wired, fs=disk)
    if not acked:
        wired.on_send = None
    disk.step = step
    await room(wired)
    await wired.idle()
    assert disk.failed and not reports(wired)
    assert len(logged(wired)) == (step == "fsync_dir")

    disk.step = None
    for pause in (*pauses, RETRANSMIT):
        await wired.interval(pause)

    assert logged(wired) == [(1, "hash_differs", acked)]
    assert list(reports(wired).values()) == [(1, "hash_differs")]


@pytest.mark.parametrize("step", ["rename", "fsync_dir"])
async def test_a_look_reports_a_loss_once_after_a_failed_write(wired, step: str) -> None:
    disk = Failing()
    await wired.open(disk)
    await wired.records.accept(manifests.assignment_frame(1))
    wired.engine(1, 3, hold_at=3)
    os.unlink(engine_records.source_path(str(wired.runs / "run-1"), 1))
    disk.step = step
    await wired.serve()
    assert disk.failed and len(logged(wired)) == (step == "fsync_dir")

    disk.step = None
    await wired.interval()
    await wired.link()
    await wired.interval()

    assert logged(wired) == [(1, "source_missing", False)]
    assert list(reports(wired).values()) == [(1, "source_missing")]


@pytest.mark.parametrize("acked", [True, False], ids=["acked", "not_acked"])
async def test_a_loss_that_a_look_and_then_links_find_has_one_report(wired, acked: bool) -> None:
    """The source goes: a look and each link after it meet that, and the second link another case. Each
    link carries the first report until it is acknowledged, and none after that."""
    await full(wired)
    if not acked:
        wired.on_send = None
    os.unlink(engine_records.source_path(str(wired.runs / "run-1"), 1))
    await wired.interval()
    assert logged(wired) == [(1, "source_missing", acked)]
    await room(wired)
    await wired.idle()
    assert list(reports(wired).values()) == [(1, "source_missing")]

    def replaced(event):
        raise HistoryUnavailable("source_replaced")

    for case in (None, replaced):
        wired.session.close()
        wired.sent.clear()
        make = wired.factory

        def session(send, case=case, make=make):
            found = make(send)
            found.read_event = case or found.read_event
            return found

        wired.factory = session
        await wired.link()
        await wired.interval(RETRANSMIT)
        wired.factory = make
        assert ("run-1", 1) in wired.session._lost, "this link met the loss"
        assert list(reports(wired).values()) == ([] if acked else [(1, "source_missing")])
    assert logged(wired) == [(1, "source_missing", acked)]


@pytest.mark.parametrize("acked", [True, False], ids=["acked", "not_acked"])
async def test_a_new_process_that_finds_the_loss_again_logs_no_second_report(wired, acked: bool) -> None:
    await full(wired)
    if not acked:
        wired.on_send = None
    os.unlink(engine_records.source_path(str(wired.runs / "run-1"), 1))
    await wired.interval()
    await wired.stop()

    await wired.open()
    wired.sent.clear()
    await wired.serve()
    await wired.link()
    await wired.interval()

    assert logged(wired) == [(1, "source_missing", acked)]
    assert list(reports(wired).values()) == ([] if acked else [(1, "source_missing")])
    assert wired.record(1)["state"] == "live"


@pytest.mark.parametrize("process", ["the_same", "a_new_one"])
async def test_a_report_that_cannot_be_read_gets_no_second_one(wired, process: str) -> None:
    """While its entry cannot be read, a loss that is found again is not logged; the entry that reads
    well again is its report."""
    disk = Failing()
    await full(wired, fs=disk)
    wired.on_send = None
    os.unlink(engine_records.source_path(str(wired.runs / "run-1"), 1))
    await wired.interval()
    assert logged(wired) == [(1, "source_missing", False)]
    disk.unreadable = wired.records._evidence_path(1)
    if process == "the_same":
        await room(wired)
    else:
        await wired.stop()
        wired.sent.clear()
        await wired.open(disk)
        await wired.serve()
    for _ in range(3):
        await wired.interval(RETRANSMIT)
    assert disk.failed and logged(wired) == [(1, "source_missing", False)]

    disk.unreadable = None
    await wired.interval(RETRANSMIT)
    if process == "a_new_one":
        await wired.link()
    await wired.interval(RETRANSMIT)

    assert logged(wired) == [(1, "source_missing", False)]
    assert list(reports(wired).values()) == [(1, "source_missing")]


async def test_another_entry_that_cannot_be_read_does_not_stop_the_report(wired) -> None:
    disk = Failing()
    await full(wired, fs=disk)
    other = await wired.records.log_evidence(manifest.OBSERVATION_KIND, {"run": "run-9"})
    disk.unreadable = wired.records._evidence_path(other)
    with pytest.raises(UnreadableRecord):
        wired.records.evidence()

    await room(wired)
    await wired.idle()

    assert wired.records.found_unreadable() and logged(wired) == [(other + 1, "hash_differs", True)]
    assert list(reports(wired).values()) == [(other + 1, "hash_differs")]


async def test_the_losses_of_two_runs_have_a_report_each(wired) -> None:
    await wired.open()
    for n in (1, 2):
        await wired.records.accept(manifests.assignment_frame(n))
        wired.engine(n, 3, hold_at=3)
        os.unlink(engine_records.source_path(str(wired.runs / f"run-{n}"), 1))
    await wired.serve()
    await wired.link()
    assert [one[:2] for one in logged(wired)] == [(1, "source_missing"), (2, "source_missing")]
    assert sorted(reports(wired).values()) == [(1, "source_missing"), (2, "source_missing")]
    wired.number += 1
    await say(wired, "evidence_ack", number=wired.number, id=1, generation=5)
    await wired.interval()
    assert [one[2] for one in logged(wired)] == [True, False]
