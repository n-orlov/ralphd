"""The witnesses of what a worker's inventory takes from the authority directory:
``authority_completes_records``, ``needed_file_fails_scan``, ``need_ends`` and
``barred_acceptance_needs_file``."""

from __future__ import annotations

from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import authority_dir, seam
from ralphd.testing.distfake import manifests, nominated
from tests.component.distributed import test_dist_needs as needed
from tests.component.distributed.test_dist_worker_pace import syncs_not_made
from tests.component.distributed.test_refusal import ID, NEW, OTHER, node_of

pytestmark = pytest.mark.component


@pytest.fixture(autouse=True)
def unsynced(monkeypatch: pytest.MonkeyPatch) -> None:
    syncs_not_made(monkeypatch)


@pytest.mark.parametrize("variant", ["an_acceptance_whose_record_was_never_written"])
async def test_guard_authority_completes_records(tmp_path, variant: str) -> None:
    node = await node_of(tmp_path)
    node.held(lambda held: held.assign(NEW))

    with nominated.transition():
        await needed.failed(node)

    assert node.records.assignment(NEW["assignment"]) is not None, (
        "J1: an inventory lacked what a write of the authority directory said"
    )
    assert seam.hits()["authority_completes_records"] > 0


@pytest.mark.parametrize("variant", ["a_damaged_fence_of_a_pending_record"])
async def test_guard_needed_file_fails_scan(tmp_path, variant: str) -> None:
    node = await node_of(tmp_path)
    needed.spoil(node, needed.written(node, "fence"), "damaged")

    with nominated.transition():
        failed = await needed.failed(node)

    assert failed is not None, "J1: an inventory passed although a needed file could not be read"
    assert seam.hits()["needed_file_fails_scan"] > 0


@pytest.mark.parametrize("variant", ["a_damaged_fence_of_finished_records"])
async def test_guard_need_ends(tmp_path, variant: str) -> None:
    node = await node_of(tmp_path)
    path = needed.written(node, "fence")
    await node.records.finish(ID, manifests.completion(1))
    await node.records.finish(OTHER[1], manifests.completion(2))
    needed.spoil(node, path, "damaged")

    with nominated.transition():
        failed = await needed.failed(node)

    assert failed is None, "J1: a file of a finished record failed an inventory"
    assert seam.hits()["need_ends"] > 0


@pytest.mark.parametrize("variant", ["a_damaged_fence_that_barred_a_resume"])
async def test_guard_barred_acceptance_needs_file(tmp_path, variant: str) -> None:
    with nominated.transition():
        node, path, _ = await needed.barred(tmp_path, "fence", "damaged")
        failed = await needed.failed(node)

    assert failed is not None and str(Path(node.authority.path_of(authority_dir.FENCE, needed.NAMES))) in failed, (
        "J1: an inventory passed although a file had barred an acceptance"
    )
    assert seam.hits()["barred_acceptance_needs_file"] > 0
