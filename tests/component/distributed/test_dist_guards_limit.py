"""The witnesses of the manifest limit's guards (PRD C.3): ``oversize_notice_is_fixed_size`` and
``oversize_evidence_kept``."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec
from ralphd.testing.distfake import nominated
from tests.component.distributed.test_dist_manifest_limit import LIMIT, Installed, a_world

pytestmark = pytest.mark.component


@pytest.mark.parametrize("variant", ["a_header_over_the_limit"])
async def test_guard_oversize_notice_is_fixed_size(variant: str, tmp_path) -> None:
    installed = Installed(tmp_path / "worker")
    await installed.take_assignments()
    await installed.records.log_evidence("padding", "x" * LIMIT)  # the header alone is over

    with nominated.transition():
        scanned = await installed.scan()

    assert len(scanned.hello.encode()) <= LIMIT and "evidence" not in codec.decode(scanned.hello), (
        "refusal: a hello over the limit was not replaced by a notice and refused manifest_too_large"
    )
    with a_world(tmp_path) as world:
        assert world.send(scanned.hello).reason == "manifest_too_large"


@pytest.mark.parametrize("variant", ["a_position_left_out"])
async def test_guard_oversize_evidence_kept(variant: str, tmp_path) -> None:
    installed = Installed(tmp_path / "worker")
    await installed.take_assignments()
    await installed.records.move_watermark("run-2", 1, 7, 5)  # the catalogue committed no event
    with a_world(tmp_path) as world:
        small = installed.scanner(limit=256)  # everything is over it
        sent: list[str] = []

        async def send(message: str) -> None:
            sent.append(message)

        await small.hello(1, send)
        assert world.send(sent[0]).reason == "manifest_too_large"
        assert world.stop == set(), "a notice has no position to prove anything with"
        small.limit = LIMIT

        with nominated.transition():
            await small.hello(2, send)

        world.send(sent[1])
        assert world.stop == {"watermark_ahead"}, (
            "J7: a position ahead of the catalogue's, left out of a notice, never reached the stop"
        )
