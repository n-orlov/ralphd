"""Keys and enrolment under kills (PRD F.1, F.2): a revocation, a rotation (``join --rotate`` at the
controller: an enrolment of another key) and a first enrolment, each killed before its entry is appended,
inside the append, after the whole entry and after the mark, and what the next start then says of the keys.

The controllers are the product's own, over stores that `--init` made; the doomed one is a process of its
own (``killed_controllers``). A key is judged as a worker meets it, through the worker listener.
"""

from __future__ import annotations

import contextlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from websockets.exceptions import ConnectionClosed

from ralphd.dist.controller import admin_server, enrolment
from ralphd.dist.protocol import transport
from ralphd.dist.worker import keys
from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake import opening as played
from tests.component.distributed.killed_controllers import KILLS, Stores, arm, killed
from tests.component.distributed.test_dist_admin import short  # noqa: F401 - fixture
from tests.component.distributed.test_dist_enrolment import asked_for, enrolled
from tests.component.distributed.test_dist_opening import heard, listening, said, stage1
from tests.component.distributed.test_dist_revocation import asked_revocation

pytestmark = pytest.mark.component

# the change -> the node whose key it makes, and its identity
NODE = {"revoke": ("node-a", "inst-a"), "rotate": ("node-a", "inst-a"), "enrol": ("node-b", "inst-b")}
REQUEST = "v-1"


def _key(root: Path, name: str) -> keys.NodeKey:
    key = keys.read(str(root / name))
    assert key is not None
    return key


def _set_up(stores: Stores) -> None:
    """node-a is registered with the key `old`; a token is open for the node of each enrolment, and `new`
    is the key that the enrolment offers."""
    for name in ("old", "new"):
        keys.write(str(stores.root / name), keys.generate())

    async def serve(controller, ledger) -> None:
        admin = admin_server.Admin(controller, ledger, catalogue=str(stores.catalogue))
        register = {
            "verb": "register", "node": "node-a", "identity": "inst-a",
            "public_key": _key(stores.root, "old").public_key,
        }
        assert (await admin.handle(socket_line.line(register)))["ok"]
        for node, _ in (NODE["rotate"], NODE["enrol"]):
            token = enrolment.issue(controller, ledger, asked_for(node))["token"]
            (stores.root / f"token-{node}").write_text(token)

    assert stores.start(serve) == 0


async def _changed(stores: Stores, change: str, controller, ledger) -> str:
    """The change, asked as its caller asks it, and its answer."""
    node, identity = NODE[change]
    if change == "revoke":
        return str(enrolment.revoke(controller, ledger, asked_revocation(node, REQUEST)))
    token = (stores.root / f"token-{node}").read_text()
    async with listening(SimpleNamespace(controller=controller, ledger=ledger)) as url:
        with contextlib.suppress(ConnectionClosed):
            return await enrolled(url, node, identity, _key(stores.root, "new"), token)
    return ""


def doomed(root: str, change: str, kill: str) -> None:
    """A controller that is killed at `kill` of the `change` that it is asked for. It prints the answer."""
    stores = Stores(Path(root), made=True)
    fs = stores.filesystem()

    async def serve(controller, ledger) -> None:
        arm(fs, kill)
        print(await _changed(stores, change, controller, ledger), flush=True)

    stores.start(serve, fs=fs)


class Doors:
    """The worker listener of a controller: what a node meets at it with a key."""

    def __init__(self, stores: Stores, url: str) -> None:
        self.stores, self.url = stores, url

    async def answer(self, node: tuple[str, str], key: str) -> str:
        """``challenge``, where the key is the node's current one, or the reason it is refused with."""
        async with transport.dial(self.url) as worker:
            await said(worker, stage1(*node, _key(self.stores.root, key)))
            found = await heard(worker)
            return found[1] if isinstance(found, tuple) else found.type

    async def logs_in(self, node: tuple[str, str], key: str) -> bool:
        """Whether the node gets past the proof of `key`, to where its `hello` is due."""
        async with transport.dial(self.url) as worker:
            return await played.open_link(worker, *node, key=_key(self.stores.root, key))


async def _stands(doors: Doors, change: str) -> None:
    """The keys are as before the change."""
    node = NODE[change]
    if change == "enrol":
        assert await doors.answer(node, "new") == "node_unknown"
    else:
        assert await doors.logs_in(node, "old")
    if change == "rotate":
        assert await doors.answer(node, "new") == "node_key_not_current"


async def _holds(doors: Doors, change: str) -> None:
    """The change counts: an old key that it ends is refused, and a new one logs in."""
    node = NODE[change]
    if change == "revoke":
        assert await doors.answer(node, "old") == "node_revoked"
        return
    assert await doors.logs_in(node, "new")
    if change == "rotate":
        assert await doors.answer(node, "old") == "node_key_not_current"


@pytest.mark.parametrize("kill", KILLS)
@pytest.mark.parametrize("change", NODE)
def test_a_change_of_a_key_counts_from_its_entry(short, change: str, kill: str) -> None:  # noqa: F811
    stores = Stores(short)
    _set_up(stores)
    survives = KILLS[kill][2]
    entries = stores.journal.read_bytes().count(b"\n")

    assert killed(doomed, short, change, kill) == "", "the caller of a killed change was told something"

    async def next_start(controller, ledger) -> None:
        async with listening(SimpleNamespace(controller=controller, ledger=ledger)) as url:
            doors = Doors(stores, url)
            await (_holds if survives else _stands)(doors, change)
            registered = ledger.read(lambda view: view.installation_of("node-b"))
            assert registered == ("inst-b" if survives and change == "enrol" else None)
            # the same request again: the recorded answer where it counted, the change where it did not
            answer = await _changed(stores, change, controller, ledger)
            assert answer == ("{'node': 'node-a'}" if change == "revoke" else "enrolled")
            await _holds(doors, change)

    # the entry the journal took, or none of it
    assert stores.journal.read_bytes().count(b"\n") == entries + survives
    assert stores.start(next_start) == 0
