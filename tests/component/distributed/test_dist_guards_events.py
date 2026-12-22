"""F.2 rows of history and ingestion: each scenario passes on the real code and reaches its guard.

A fake engine stops between two of its durable writes, as a death there would leave them, and the
worker's real ingestion reads what is left and reports to a real controller
(``tests.component.distributed.test_dist_ingest.Rig``).
"""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import engine_records, seam
from ralphd.dist.protocol.durable import Filesystem, read_record
from tests.component.distributed.test_dist_ingest import WatchedReads, rig_at

pytestmark = pytest.mark.component


class Died(Exception):
    """The engine's process ends here."""


class DiesAtTheMark(Filesystem):
    """Once `armed`, the next mark is never written: its line is in the source already."""

    armed = False

    def create_temp(self, directory: str, name: str) -> tuple[int, str]:
        if self.armed and name.endswith(".mark"):
            raise Died
        return super().create_temp(directory, name)


class DiesAfterItsIdentity(Filesystem):
    """The engine ends as soon as its identity record is durably in place."""

    def rename(self, source: str, target: str) -> None:
        super().rename(source, target)
        if target.endswith(engine_records.IDENTITY_FILE):
            raise Died


@pytest.fixture
def rig(tmp_path):
    with rig_at(tmp_path) as one:
        yield one


@pytest.mark.parametrize("variant", ["ingest_before_mark_fsync"])
async def test_guard_ingest_within_mark(rig, variant: str) -> None:
    """J2: the second event's line is written, and the mark that would cover it is not."""
    await rig.prepare()
    await rig.link()
    fs = DiesAtTheMark()
    engine = rig.engine(fs=fs)
    assert engine.start()
    assert engine.step()
    fs.armed = True
    with pytest.raises(Died):
        engine.step()
    assert len(rig.lines()) == 2

    rig.ingestor.fs = reads = WatchedReads()
    await rig.ingestor.ingest()

    mark = read_record(engine_records.mark_path(rig.run_dir, 1), engine_records.MARK_FIELDS)
    assert rig.buffered() == list(range(1, mark["count"] + 1)), "J2: an event past the durable mark was taken"
    assert reads.furthest == mark["length"], "J2: bytes past the durable mark were read"
    assert rig.holds() == []
    assert seam.hits()["ingest_within_mark"] > 0


@pytest.mark.parametrize("variant", ["live_before_source"])
async def test_guard_source_before_identity(rig, variant: str) -> None:
    """J5: the worker reads as soon as the launcher can read the engine `live`."""
    await rig.prepare()
    await rig.link()
    engine = rig.engine(fs=DiesAfterItsIdentity())
    with pytest.raises(Died):
        engine.start()

    await rig.ingestor.ingest()

    assert rig.holds() == [], "J5: a hold with no evidence: the history was only not there yet"
    assert rig.reports() == [] and rig.buffered() == []
    assert seam.hits()["source_before_identity"] > 0
