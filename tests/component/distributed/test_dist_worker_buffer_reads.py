"""A worker's event buffer is read for every frame of events and every ack, and holds whatever the link has
not taken yet: a line that was judged at the last read is not decoded again, so that a backlog does not
make each ack slower than the one before it. The file is still read each time, and whatever it holds that
it did not hold then is judged.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec
from ralphd.dist.protocol.durable import UnreadableRecord
from ralphd.dist.worker import records as layout
from ralphd.dist.worker.records import WorkerRecords
from tests.component.distributed.test_dist_worker_records import event

pytestmark = pytest.mark.component

BACKLOG = 40


async def buffered(tmp_path: Path) -> tuple[WorkerRecords, Path]:
    (tmp_path / "state").mkdir()
    records = WorkerRecords(tmp_path / "state")
    for seq in range(1, BACKLOG + 1):
        await records.buffer_event(event(seq))
    (path,) = (tmp_path / "state" / "events").iterdir()
    return records, path


def lines(first: int) -> bytes:
    return b"".join(codec.canonical_dumps(event(seq)) + b"\n" for seq in range(first, BACKLOG + 1))


async def test_an_ack_decodes_no_line_again_and_trims_as_before(tmp_path, monkeypatch) -> None:
    records, path = await buffered(tmp_path)
    assert records.buffer("run-1", 1) == [event(seq) for seq in range(1, BACKLOG + 1)]
    decoded: list[bytes] = []
    decode = layout.codec.decode_canonical

    def counting(line, *args, **kwargs):
        if b'"seq"' in line:  # a buffer's line: a watermark has none
            decoded.append(line)
        return decode(line, *args, **kwargs)

    monkeypatch.setattr(layout.codec, "decode_canonical", counting)
    for watermark in (1, 11, 11, BACKLOG, BACKLOG + 5):
        await records.move_watermark("run-1", 1, watermark)
        kept = min(watermark, BACKLOG)  # the one at the watermark stays, and always the last
        assert path.read_bytes() == lines(kept)
        assert records.buffer("run-1", 1) == [event(seq) for seq in range(kept, BACKLOG + 1)]
    assert decoded == []

    await records.buffer_event(event(BACKLOG + 1))
    assert [one["seq"] for one in records.buffer("run-1", 1)] == [BACKLOG, BACKLOG + 1]
    assert len(decoded) == 1


async def test_what_the_file_holds_anew_is_judged(tmp_path) -> None:
    records, path = await buffered(tmp_path)
    records.buffer("run-1", 1)[0]["seq"] = 99  # what a caller does with a record stays the caller's
    assert records.buffer("run-1", 1)[0] == event(1)
    whole = path.read_bytes()

    path.write_bytes(whole.replace(b'"run":"run-1"', b'"run": "run-1"', 1))
    with pytest.raises(UnreadableRecord):
        records.buffer("run-1", 1)

    first, second, rest = whole.split(b"\n", 2)
    path.write_bytes(b"\n".join((second, first, rest)))  # every line known, their order not
    with pytest.raises(UnreadableRecord, match="out_of_order"):
        records.buffer("run-1", 1)

    path.write_bytes(whole + whole.split(b"\n")[0][:-3])  # a torn last record
    assert [one["seq"] for one in records.buffer("run-1", 1)] == list(range(1, BACKLOG + 1))
