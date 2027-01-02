"""The witnesses of ``request_number``, ``authority_lock``, ``unread_permit_never_unconsumed``,
``unread_authority_bars`` and ``listing_never_proves_absence``: a worker's requests for starts over a real
authority directory."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import authority_dir, seam
from ralphd.dist.protocol.authority_dir import AuthorityDir
from ralphd.testing.distfake import nominated
from tests.component.distributed import test_permit as permits
from tests.event_wait import scaled

pytestmark = pytest.mark.component


@pytest.mark.parametrize("variant", ["a_restart_between_two_grants"])
async def test_guard_request_number(tmp_path, variant: str) -> None:
    node = await permits.node_of(tmp_path)
    numbers = await node.granted()
    node.restart()

    with nominated.transition():
        numbers += await node.granted()

    assert len(set(numbers)) == 2, "J1: a request number was used twice"
    assert seam.hits()["request_number"] > 0


@pytest.mark.parametrize("variant", ["a_permit_consumed_during_a_request"])
async def test_guard_authority_lock(tmp_path, variant: str) -> None:
    node = await permits.node_of(tmp_path)
    node.put(authority_dir.PERMIT, permits.permit("committed", 1))
    others = []
    consumed = []

    def consume(authority: AuthorityDir) -> None:
        permits.consume(1)(authority)
        consumed.append(authority.read(authority_dir.PERMIT, assignment=permits.ID)["state"] == "consumed")

    fs = permits.Writing(
        str(node.path(authority_dir.PERMIT)),
        lambda: others.append(permits.beside(node.authority.run_root, consume)),
    )
    node.fs, node.authority = fs, AuthorityDir(node.authority.run_root, fs=fs)
    node.restart()

    with nominated.transition():
        await node.granted()
        for thread, _ in others:
            thread.join(scaled(10))

    assert not consumed[0] or node.stored()["state"] == "consumed", "J1: a consumed permit was overwritten"
    assert seam.hits()["authority_lock"] > 0


@pytest.mark.parametrize("variant", ["a_damaged_permit_at_a_new_grant"])
async def test_guard_unread_permit_never_unconsumed(tmp_path, variant: str) -> None:
    node = await permits.node_of(tmp_path)
    await node.granted()
    path = node.path(authority_dir.PERMIT)
    path.write_bytes(path.read_bytes()[:-2])

    with nominated.transition():
        numbers = await node.granted()

    assert numbers == [], "J1: a request was made over a permit that counts as consumed"
    assert seam.hits()["unread_permit_never_unconsumed"] > 0


@pytest.mark.parametrize("variant", ["a_damaged_refusal_at_a_grant"])
async def test_guard_unread_authority_bars(tmp_path, variant: str) -> None:
    node = await permits.node_of(tmp_path)
    path = node.refuse("abort")
    path.write_bytes(path.read_bytes()[:-2])

    with nominated.transition():
        numbers = await node.granted()

    assert numbers == [], "J1: a request was made although a refusal could not be read"
    assert seam.hits()["unread_authority_bars"] > 0


@pytest.mark.parametrize("variant", ["a_refusal_beside_a_replacement"])
async def test_guard_listing_never_proves_absence(tmp_path, variant: str) -> None:
    node = await permits.node_of(tmp_path)
    victim = permits.left_out_beside(node)  # whose name is not known, unlike that of a first refusal
    seen = permits.Replacing(node.authority.path, victim)
    node.fs, node.authority = seen, AuthorityDir(node.authority.run_root, fs=seen)
    node.restart()

    with nominated.transition():
        numbers = await node.granted()

    assert numbers == [], "J1: a request followed from a refusal that a listing missed"
    assert seam.hits()["listing_never_proves_absence"] > 0
