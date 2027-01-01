"""`register` with a public key (C.1, C.4, C.5): a new name, a keyless node's first key and the end of
its link, and what is refused."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import admin_server
from ralphd.dist.controller.controller import NodeLink
from ralphd.dist.protocol import transport
from ralphd.dist.worker import keys
from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake import manifests
from tests.component.distributed.test_dist_admin import Served, refused, short  # noqa: F401 - fixtures
from tests.component.distributed.test_dist_opening import a_world, heard, listening, said, stage1

pytestmark = pytest.mark.component

KEY, OTHER = keys.generate(), keys.generate()
# a point of small order, which no private key has
SMALL_ORDER = "01" + "00" * 31
MODES = ("none", "key")


@pytest.fixture
def served(short):  # noqa: F811
    served = Served(short)
    yield served
    served.conn.close()


class Cut:
    """A link's connection, of which only its end matters."""

    def __init__(self) -> None:
        self.aborted = 0
        self.transport = self

    def abort(self) -> None:
        self.aborted += 1


def linked(served, node: str, number: int = 100) -> Cut:
    connection = Cut()
    identity = manifests.NODES[node]
    served.controller.links[identity] = NodeLink(
        number, eligible=True, attempt=1, connection=connection, installation=identity, node=node
    )
    return connection


def register(served, node: str = "node-a", identity: str = "inst-a", key=None, **more) -> dict:
    if key is not None:
        more["public_key"] = key if isinstance(key, str) else key.public_key
    return served.ask("register", node=node, identity=identity, **more)


def stored(served) -> tuple[list, list]:
    return (
        served.rows("SELECT name, installation FROM nodes ORDER BY name"),
        served.rows("SELECT key_id, node, public_key, current FROM node_keys ORDER BY node"),
    )


def done(node: str = "node-a") -> dict:
    return {"ok": True, "node": node}


@pytest.mark.parametrize("mode", MODES)
def test_register_takes_a_new_name_with_its_key_once(served, mode: str) -> None:
    served.controller.node_auth = mode
    assert register(served, key=KEY, id="r-1") == done()
    made = stored(served)
    assert made == ([("node-a", "inst-a")], [(KEY.key_id, "node-a", KEY.public_key, 1)])
    assert register(served, key=KEY, id="r-1") == done()  # a retry gets the first answer
    assert register(served, key=OTHER, id="r-1") == refused("command_id_reused", 409)
    assert register(served, key=KEY) == refused("node_registered", 409)  # another request is no retry
    assert stored(served) == made


def test_a_keyless_node_s_first_key_ends_its_link(served) -> None:
    assert register(served) == done()
    old = linked(served, "node-a")
    assert register(served, key=KEY, id="r-1") == done()
    assert (served.controller.links, old.aborted) == ({}, 1)
    assert served.rows("SELECT node, link, cause FROM node_disconnects") == [("node-a", 100, "closed")]
    assert stored(served)[1] == [(KEY.key_id, "node-a", KEY.public_key, 1)]

    newer = linked(served, "node-a", 101)
    assert register(served, key=KEY, id="r-1") == done()  # a retry changes nothing, a link included
    assert (list(served.controller.links), newer.aborted) == (["inst-a"], 0)


def _keyed(served) -> None:
    assert register(served, key=KEY) == done()


def _revoked(served) -> None:
    served.write(
        ("INSERT INTO nodes (name, installation, registered_generation) VALUES ('node-a', 'inst-a', 1)", ()),
        ("UPDATE nodes SET revoked_generation = 1 WHERE name = 'node-a'", ()),
    )


def _keyless(served) -> None:
    assert register(served) == done()


@pytest.mark.parametrize(
    "state, identity, key",
    [
        (_keyed, "inst-a", KEY), (_keyed, "inst-a", OTHER), (_keyed, "inst-a", None),
        (_revoked, "inst-a", OTHER), (_revoked, "inst-a", None),
        (_keyless, "inst-z", KEY), (_keyless, "inst-a", None),
    ],
    ids=[
        "keyed-its-key", "keyed-another", "keyed-no-key", "revoked-a-key", "revoked-no-key",
        "keyless-another-identity", "keyless-no-key",
    ],
)
def test_a_registration_is_never_replaced(served, state, identity: str, key) -> None:
    state(served)
    link = linked(served, "node-a")
    before = stored(served)
    assert register(served, identity=identity, key=key) == refused("node_registered", 409)
    assert (stored(served), link.aborted, list(served.controller.links)) == (before, 0, ["inst-a"])


def test_a_new_name_without_a_key_is_registered_only_under_node_auth_none(served) -> None:
    served.controller.node_auth = "key"
    assert register(served) == refused("node_key_missing", 400)
    assert stored(served) == ([], [])
    assert served.audited()[-1] == ("register", "refused", "node_key_missing")
    served.controller.node_auth = "none"
    assert register(served) == done()


@pytest.mark.parametrize(
    "key", ["", "ab", "Z" * 64, KEY.public_key.upper(), KEY.public_key + "00", SMALL_ORDER],
    ids=["empty", "short", "not-hex", "upper-case", "long", "small-order"],
)
def test_a_key_that_is_none_is_refused(served, key: str) -> None:
    assert register(served, key=key) == refused("bad_request", 400)
    assert stored(served) == ([], [])


@pytest.mark.parametrize("dead", [False, True], ids=["current", "dead"])
def test_another_node_s_key_is_refused(served, dead: bool) -> None:
    assert register(served, "node-b", "inst-b", key=KEY) == done("node-b")
    if dead:
        served.write(("UPDATE node_keys SET current = 0", ()))
    assert register(served) == done()  # keyless
    link, before = linked(served, "node-a"), stored(served)
    for name, identity in (("node-a", "inst-a"), ("node-c", "inst-c")):
        assert register(served, name, identity, key=KEY) == refused("key_not_acceptable", 409)
    assert (stored(served), link.aborted) == (before, 0)


def test_another_name_s_identity_is_refused_with_a_key(served) -> None:
    assert register(served) == done()
    assert register(served, "node-b", "inst-a", key=KEY) == refused("identity_registered", 409)
    assert stored(served) == ([("node-a", "inst-a")], [])


def test_under_the_stop_no_node_takes_a_key(served) -> None:
    assert register(served) == done()
    served.write(("INSERT INTO stop (id, cause, evidence, generation) VALUES (1, 'gen_ahead', '{}', 1)", ()))
    link = linked(served, "node-a")
    assert register(served, key=KEY) == refused("stopped", 503)
    assert (stored(served)[1], link.aborted) == ([], 0)


async def test_a_first_key_cuts_the_keyless_worker_s_link_and_only_the_key_opens_the_next(tmp_path) -> None:
    with a_world(tmp_path, "none") as world:
        admin = admin_server.Admin(world.controller, world.ledger, catalogue=str(world.path))
        async with listening(world) as url:
            async with transport.dial(url) as worker:
                await said(worker, stage1("node-b", "inst-b"))
                assert (await heard(worker)).type == "proceed"
                await said(worker, manifests.hello(name="node-b", identity="inst-b"))
                assert (await heard(worker)).type == "welcome"
                asked = {"verb": "register", "node": "node-b", "identity": "inst-b", "public_key": KEY.public_key}
                assert await admin.handle(socket_line.line(asked)) == done("node-b")
                assert "inst-b" not in world.controller.links
                while not isinstance(ended := await heard(worker), tuple):
                    pass  # what was queued on the link before it was cut
                assert ended == ("closed", "")
            async with transport.dial(url) as worker:
                await said(worker, stage1("node-b", "inst-b"))
                assert await heard(worker) == ("closed", "node_key_not_current")

