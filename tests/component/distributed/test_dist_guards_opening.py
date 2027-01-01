"""The witnesses of the opening's guards: ``opening_always_fits``, ``key_current_at_admission``,
``mismatch_reaches_the_stop`` and ``promote_only_proven``."""

from __future__ import annotations

import asyncio
import contextlib

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import admin_server, links
from ralphd.dist.controller.controller import Controller, NodeLink
from ralphd.dist.controller.ledger import Decision, Write
from ralphd.dist.protocol import codec, frames, transport
from ralphd.dist.worker import keys
from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake import manifests, nominated, opening
from ralphd.testing.distfake.clock import FakeClock
from tests.component.distributed.test_dist_opening import (
    CURRENT,
    OTHER,
    a_world,
    heard,
    listening,
    said,
    stage1,
)
from tests.component.distributed.test_dist_worker_start import (  # noqa: F401 - fixtures
    Admitting,
    controller,
    node,
)
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component


@pytest.mark.parametrize("variant", ["one_byte_past_the_bound"])
def test_guard_opening_always_fits(variant: str, tmp_path) -> None:
    with a_world(tmp_path) as world:
        connect = opening.connect("node-a", "inst-a", key=CURRENT)
        heard = {}
        for past in (0, 1):
            connection = opening.Dialer(connect)
            connection.said = [connect + " " * (frames.OPENING_MAX_BYTES - len(connect) + past)]

            async def serve(connection=connection) -> None:
                with nominated.transition():
                    await links.serve_link(world.controller, world.ledger, wait_bound(), connection)

            connection.said.append("{")  # what follows a challenge, and ends the link
            asyncio.run(serve())
            heard[past] = connection
        assert heard[1].closed_with == "opening_too_long" and not heard[1].sent, (
            "refusal: a frame of the opening above 4,096 bytes was not refused opening_too_long"
        )
        assert [frames.decode_frame(sent).type for sent in heard[0].sent] == ["challenge"]


ANOTHER_CATALOGUE = "f" * 32


async def _to_proceed(worker, name: str, identity: str, key) -> None:
    """Stages 1 and 2 of the opening, up to the `proceed`."""
    message = stage1(name, identity, key)
    await said(worker, message)
    answer = await heard(worker)
    if answer.type == "challenge":
        asked = codec.canonical_dumps({"type": "challenge", **answer.fields}).decode()
        await said(worker, opening.proof(asked, message, key))
        answer = await heard(worker)
    assert answer.type == "proceed", answer


async def _registered(world) -> None:
    admin = admin_server.Admin(world.controller, world.ledger, catalogue=str(world.path))
    asked = {"verb": "register", "node": "node-b", "identity": "inst-b", "public_key": OTHER.public_key}
    assert await admin.handle(socket_line.line(asked)) == {"ok": True, "node": "node-b"}


async def _replaced(world) -> None:
    """What `enrol` will do: the current key dies and another is current."""
    world.ledger.transition(lambda view: Decision([
        Write("UPDATE node_keys SET current = 0 WHERE node = 'node-a'"),
        Write(
            "INSERT INTO node_keys (key_id, node, public_key, current, created_generation, installation)"
            " VALUES (?, 'node-a', ?, 1, 5, 'inst-a')",
            (OTHER.key_id, OTHER.public_key),
        ),
    ]))


async def _revoked(world) -> None:
    world.ledger.transition(lambda view: Decision([
        Write("UPDATE node_keys SET current = 0 WHERE node = 'node-a'"),
        Write("UPDATE nodes SET revoked_generation = 1 WHERE name = 'node-a'"),
    ]))


# the node, its installation, the key its opening proves, the mode, and what changes before the `hello`
CHANGES = {
    "a_first_key_by_register": ("node-b", "inst-b", None, "none", _registered),
    "a_key_replaced": ("node-a", "inst-a", CURRENT, "key", _replaced),
    "a_key_revoked": ("node-a", "inst-a", CURRENT, "key", _revoked),
}


@pytest.mark.parametrize("variant", ["a_key_changed_after_proceed"])
async def test_guard_key_current_at_admission(variant: str, tmp_path) -> None:
    came, expected = {}, {}
    for change, (name, identity, key, mode, make) in CHANGES.items():
        (tmp_path / change).mkdir()
        with a_world(tmp_path / change, mode) as world:
            # a link of the other node, and one of this node unless `register` is what ends it
            other = "node-b" if name == "node-a" else "node-a"
            kept = [other] if make is _registered else [other, name]
            ids = {"node-a": "inst-a", "node-b": "inst-b"}
            world.controller.links.update({
                ids[one]: NodeLink(n, eligible=True, attempt=1, connection=None, installation=ids[one], node=one)
                for n, one in enumerate(kept, 100)
            })
            links_before = dict(world.controller.links)
            async with listening(world) as url, transport.dial(url) as worker:
                await _to_proceed(worker, name, identity, key)
                await make(world)
                before = world.rows("SELECT * FROM connection_attempts")
                with nominated.transition():
                    await said(worker, manifests.hello(name=name, identity=identity, attempt=7))
                    answer = await heard(worker)
            came[change] = (
                answer if isinstance(answer, tuple) else answer.type,
                world.rows("SELECT * FROM connection_attempts") == before,
                all(world.controller.links.get(one) is link for one, link in links_before.items()),
            )
            expected[change] = (("closed", "node_key_not_current"), True, True)

    assert came == expected, (
        "refusal: a hello whose connection's opening no longer holds was not refused node_key_not_current"
    )


@pytest.mark.parametrize("variant", ["another_catalogue"])
async def test_guard_mismatch_reaches_the_stop(variant: str, node, tmp_path, monkeypatch, capsys) -> None:  # noqa: F811
    """The real worker, bound to another catalogue than the one that challenges it."""
    (tmp_path / "admitting").mkdir()
    admitting = Admitting(tmp_path / "admitting", monkeypatch)
    admitting.controller = Controller(clock=FakeClock())
    key = keys.generate()
    keys.write(node.state / keys.CURRENT_FILE, key)
    admitting.ledger.transition(lambda view: Decision([Write(
        "INSERT INTO node_keys (key_id, node, public_key, current, created_generation, installation) VALUES (?, 'node-a', ?, 1, 5, 'inst-a')",
        (key.key_id, key.public_key),
    )]))
    await node.records.bind(ANOTHER_CATALOGUE, 5)

    with contextlib.closing(admitting.conn):
        async with node.launching(), admitting.listening() as url:
            with nominated.transition():
                async with node.running(url):
                    await asyncio.wait_for(node.backoff(), wait_bound())
        stop = admitting.ledger.read(lambda view: view.rows("SELECT cause FROM stop"))

    assert stop == [("catalogue_mismatch",)], "J7: a worker of another catalogue that proved its key did not reach the stop"
    logged = f"has catalogue '{manifests.CATALOGUE}', this worker is bound to catalogue '{ANOTHER_CATALOGUE}'"
    assert logged in capsys.readouterr().err


@pytest.mark.parametrize("variant", ["a_welcome_without_a_key"])
async def test_guard_promote_only_proven(variant: str, node, controller) -> None:  # noqa: F811
    """A keyless node under ``node_auth: none``: its `connect` names the candidate, the controller
    asks no proof of it, and welcomes."""
    candidate = keys.generate()
    keys.write(node.state / keys.CANDIDATE_FILE, candidate)

    async with node.launching(), controller.listening() as url:
        with nominated.transition():
            async with node.running(url):
                # the welcome binds only after what it promotes is done
                await wait_for_event_async(lambda: node.records.binding()["catalogue"], what="the welcome")

    assert [found[2] for found in controller.connects] == [None]  # welcomed without a proof
    assert not (node.state / keys.CURRENT_FILE).exists(), (
        "key: a welcome of a link the candidate did not open made it the current key"
    )
    assert keys.read(node.state / keys.CANDIDATE_FILE).key_id == candidate.key_id
