"""Enrolment through crashes, late messages and races (C.4): a kill at each durable step of `join` and
of the controller's `enrol` and each way on from it; an `enrol` delivered late; a keyless link's `hello`
against the first enrolment; `identity`, `join` and the worker started together; and the two keys of an
ordinary start.

Run as a script this module is the worker's command, held once it has the worker's lock: what the
commands started together are.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from websockets.exceptions import ConnectionClosed

from ralphd.dist.controller import admin_server, opening, start
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Ledger
from ralphd.dist.protocol import codec, frames, transport
from ralphd.dist.protocol.clock import SystemClock
from ralphd.dist.protocol.durable import is_temporary
from ralphd.dist.worker import keys
from ralphd.dist.worker import start as worker_start
from ralphd.testing.distfake import children as fake
from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake import opening as played
from ralphd.testing.distfake.clock import FakeClock
from tests.component.distributed.test_dist_admin import (
    AFTER_COMMIT,
    BEFORE_COMMIT,
    Child,
    children,  # noqa: F401 - fixture
    short,  # noqa: F401 - fixture
)
from tests.component.distributed.test_dist_controller_kills import SELF as TRAPPED_CONTROLLER
from tests.component.distributed.test_dist_enrolment import (
    enrolled,
    issue,
    keys_of,
    register,
    served,  # noqa: F401 - fixture
    tokens_of,
)
from tests.component.distributed.test_dist_format_marks import tree
from tests.component.distributed.test_dist_identity import Killed, KilledAt, held, store
from tests.component.distributed.test_dist_opening import heard, listening, said
from tests.component.distributed.test_dist_revocation import revoke
from tests.component.distributed.test_dist_worker_start import node  # noqa: F401 - fixture
from tests.event_wait import wait_bound, wait_for_event, wait_for_event_async
from tests.component.distributed import journalled

pytestmark = pytest.mark.component

REPOSITORY = Path(__file__).resolve().parents[3]
THIS = "tests.component.distributed.test_dist_enrolment_crashes"
# the node's key, the one a rotation or an interrupted `join` left, and one the node no longer has
CURRENT, LEFT, DEAD = keys.generate(), keys.generate(), keys.generate()


def current_key(served) -> str | None:  # noqa: F811
    """The id of node-a's current key at the controller; it never has two."""
    found = [key for key, current in keys_of(served) if current]
    assert len(found) <= 1
    return found[0] if found else None


def dead(served, key: keys.NodeKey) -> None:  # noqa: F811
    """`key` was node-a's once."""
    insert = (
        "INSERT INTO node_keys (key_id, node, public_key, current, created_generation, installation)"
        " VALUES (?, 'node-a', ?, 0, 1, 'inst-a')"
    )
    served.write((insert, (key.key_id, key.public_key)))


def restarted(served) -> None:  # noqa: F811
    """A new controller process on the catalogue: what the one before it held in memory is gone."""
    served.conn.close()
    served.conn = start.open_catalogue(served.path)
    served.ledger = Ledger(served.conn, die=pytest.fail)
    served.controller = Controller(clock=FakeClock(), node_auth="key")
    served.admin = admin_server.Admin(served.controller, served.ledger, catalogue=served.path)


async def join(node, url: str, token: str, *options: str) -> int:  # noqa: F811
    node.config(url)
    file = node.path / "token"
    file.write_text(token + "\n")
    arguments = ["join", *options, str(node.config_file), "--token-file", str(file)]
    return await asyncio.to_thread(worker_start.main, arguments)


def bind(node, served) -> None:  # noqa: F811
    asyncio.run(node.records.bind(served.id, 1))


def installation(node) -> tuple:  # noqa: F811
    """The identity, both times it is held, and the catalogue the worker is bound to."""
    return (
        (node.state / worker_start.IDENTITY_FILE).read_bytes(),
        (node.run_root / ".installation").read_bytes() if (node.run_root / ".installation").exists() else None,
        node.records.binding()["catalogue"],
    )


def all_but_keys(node) -> dict:  # noqa: F811
    names = (keys.CURRENT_FILE, keys.CANDIDATE_FILE)
    return {
        path: data for path, (_, _, data) in tree(node.state, node.run_root).items()
        if os.path.basename(path) not in names and not is_temporary(os.path.basename(path))
    }


@contextlib.asynccontextmanager
async def running(node, url: str) -> AsyncIterator[list[str | None]]:  # noqa: F811
    """An ordinary start. Gives the id of the key each `welcome`'s link proved, as they come."""
    proven: list[str | None] = []
    promote = keys.promote

    def welcomed(state_dir, key, *arguments):
        done = promote(state_dir, key, *arguments)
        proven.append(None if key is None else key.key_id)
        return done

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(keys, "promote", welcomed)
        async with node.launching(), node.running(url):
            yield proven


async def let_in(node, served, url: str) -> None:  # noqa: F811
    """An ordinary start gets the node in: welcomed on the controller's current key, which the worker
    then holds as its own current one. A key it dials first and the controller has not costs one
    backoff."""
    theirs = current_key(served)
    current, candidate = held(node.state)
    assert theirs is not None and theirs in (current, candidate)
    async with running(node, url) as proven:
        if theirs != (current or candidate):
            node.clock.advance(await node.backoff())
        await wait_for_event_async(lambda: proven or None, what="the welcome")
        assert served.controller.links["node-a"].eligible
    assert proven == [theirs]
    assert held(node.state)[0] == theirs == current_key(served)


# ---- a kill at each durable step ----------------------------------------------------------------------

STEPS = ("create_temp", "write", "fsync", "rename", "fsync_dir")
CANDIDATE_KILLS = [("candidate", step, when) for step in STEPS for when in ("before", "after")]
PROMOTION_KILLS = [("promotion", step, when) for step in ("rename", "fsync_dir") for when in ("before", "after")]
CONTROLLER_KILLS = [("controller", "enrol", BEFORE_COMMIT), ("controller", "enrol", AFTER_COMMIT)]


def renamed(step: str, when: str) -> bool:
    return step == "fsync_dir" or (step, when) == ("rename", "after")


def committed(kill: tuple) -> bool:
    """Whether the controller's `enrol` was committed when the process was killed."""
    return kill[0] == "promotion" or kill == CONTROLLER_KILLS[1]


# a node that rotates its key, a new one's first enrolment, and a `join` whose candidate is dead: what
# each can be killed in (the last one's candidate is the second it writes, over the dead one)
BASES = {
    "rotation": CANDIDATE_KILLS + PROMOTION_KILLS + CONTROLLER_KILLS,
    "first": CANDIDATE_KILLS + PROMOTION_KILLS + CONTROLLER_KILLS,
    "replacement": CANDIDATE_KILLS,
}


def ways(base: str, kill: tuple) -> list[str]:
    """The ways on that C.4's crash table names from where `kill` leaves the two ends."""
    found = ["join_same", "join_new"]
    if base != "first" or committed(kill):  # else the controller has no key the worker holds
        found.append("start")
    if committed(kill) and not (kill[0] == "promotion" and renamed(*kill[1:])):
        found.append("revoked_then_join_new")
    return found


CASES = [
    pytest.param(base, kill, way, id=f"{base}-{'-'.join(kill)}-{way}")
    for base, kills in BASES.items() for kill in kills for way in ways(base, kill)
]


def prepared(base: str, node, served) -> tuple[str, ...]:  # noqa: F811
    """The two ends of `base` before its `join`, and the options of that `join`."""
    bind(node, served)
    register(served, key=None if base == "first" else CURRENT)
    if base == "first":
        return ()
    if base == "rotation":
        store(node.state, CURRENT)
        return ("--rotate",)
    dead(served, DEAD)
    store(node.state, CURRENT, DEAD)
    return ()


async def killed_worker(node, served, token: str, options: tuple, kill: tuple, monkeypatch) -> None:  # noqa: F811
    """`join`, killed at a durable step of its own."""
    kind, step, when = kill
    fs = KilledAt(step, when)
    name = "new_candidate" if kind == "candidate" else "promote"
    with monkeypatch.context() as patch:
        patch.setattr(keys, name, functools.partial(getattr(keys, name), fs=fs))
        async with listening(served) as url:
            with pytest.raises(Killed):
                await join(node, url, token, *options)


async def killed_controller(
    node, served, short, children, token: str, options: tuple, barrier: str  # noqa: F811
) -> None:
    """`join` against a controller process that is killed on one side of the commit of its `enrol`."""
    config = short / "controller.json"
    config.write_bytes(codec.canonical_dumps({
        "listen_host": "127.0.0.1", "listen_port": 0, "catalogue": served.path, **journalled.directories(served.path),
        "admin_socket": str(short / "admin.sock"), "heartbeat_interval": 1000, "heartbeat_deadline": 3000,
        "auth": "none", "node_auth": "key",
    }))
    os.mkfifo(short / fake.RELEASE_FIFO)
    served.conn.close()
    trapped: Child = children(short, [*TRAPPED_CONTROLLER, str(short), barrier, "enrol", str(config)])
    joining = asyncio.ensure_future(join(node, f"ws://127.0.0.1:{trapped.port}", token, *options))
    await wait_for_event_async(
        lambda: (short / fake.REACHED_FILE).exists() or joining.done() or None, what=f"the {barrier} barrier"
    )
    assert not joining.done() and trapped.process.poll() is None, trapped.log.read_text()
    assert "refused" not in trapped.log.read_text()  # it is an acceptance that is committing
    trapped.kill()
    assert await asyncio.wait_for(joining, wait_bound()) == worker_start.EXIT_REFUSED
    restarted(served)


@pytest.mark.parametrize("base, kill, way", CASES)
def test_after_a_kill_the_node_gets_back_in(
    base: str, kill: tuple, way: str, node, served, short, children, monkeypatch  # noqa: F811
) -> None:
    options = prepared(base, node, served)
    if kill[0] == "controller":
        served.controller.clock = SystemClock()  # the process that judges the token is on the real one
    token = issue(served)["token"]
    theirs, before, kept = current_key(served), installation(node), all_but_keys(node)
    was_current, was_candidate = held(node.state)

    async def interrupted() -> None:
        if kill[0] == "controller":
            await killed_controller(node, served, short, children, token, options, kill[2])
        else:
            await killed_worker(node, served, token, options, kill, monkeypatch)

    asyncio.run(interrupted())

    # the state that C.4's table gives for where each end stopped
    current, candidate = held(node.state)
    if kill[0] == "candidate":
        assert current == was_current
        if renamed(*kill[1:]):
            assert candidate not in (None, was_candidate, was_current)
        else:
            assert candidate == was_candidate
    elif kill[0] == "promotion" and renamed(*kill[1:]):
        assert candidate is None and current not in (None, was_current)
    else:
        assert current == was_current and candidate not in (None, was_candidate)
    if committed(kill):
        offered = candidate or current
        assert current_key(served) == offered
        assert tokens_of(served) == [("node-a", "used", offered)]
    else:
        assert current_key(served) == theirs
        assert tokens_of(served) == [("node-a", "open", None)]
    left_behind = candidate

    async def on() -> None:
        nonlocal left_behind
        async with listening(served) as url:
            if way != "start":
                # once the promotion is done `join --rotate` would be another rotation, not this one
                done = kill[0] == "promotion" and renamed(*kill[1:])
                if way == "revoked_then_join_new":
                    revoke(served)
                again = token if way == "join_same" else issue(served)["token"]
                assert await join(node, url, again, *(() if done else options)) == 0
                assert all_but_keys(node) == kept
            if way == "revoked_then_join_new":
                assert left_behind not in held(node.state)  # the dead candidate is replaced
            elif way != "start" and left_behind not in (None, DEAD.key_id):
                assert current_key(served) == left_behind  # the candidate a kill left is the one offered
            await let_in(node, served, url)

    asyncio.run(on())
    assert installation(node) == before


# ---- an `enrol` delivered late ------------------------------------------------------------------------


class Pending:
    """An `enrol` of `key` with `token` that has been signed and sent but has not arrived: the `join`
    is challenged (`begin`), and the `enrol` itself is held until `arrives`."""

    def __init__(self, connection, key: keys.NodeKey, token: str) -> None:
        self.connection, self.key, self.token = connection, key, token

    async def begin(self) -> None:
        stage1 = played.connect("node-a", "inst-a", key=self.key, frame_type="join")
        await self.connection.send(stage1, text=True)
        asked = frames.decode_frame(await self.connection.recv(), sender=frames.CONTROLLER)
        signature = self.key.sign_enrol(
            version=frames.PROTOCOL_VERSION, catalogue=asked["catalogue"], random=asked["random"], stage1=stage1
        )
        self.held = frames.encode_frame(
            "enrol", public_key=self.key.public_key, signature=signature, token=self.token
        ).decode()

    async def arrives(self) -> str:
        """``enrolled``, or the reason the connection is closed with."""
        await said(self.connection, self.held)
        try:
            answer = await asyncio.wait_for(self.connection.recv(), wait_bound())
        except ConnectionClosed as closed:
            return "" if closed.rcvd is None else closed.rcvd.reason
        return frames.decode_frame(answer, sender=frames.CONTROLLER).type


@contextlib.asynccontextmanager
async def pending(url: str, key: keys.NodeKey, token: str) -> AsyncIterator[Pending]:
    async with transport.dial(url) as connection:
        one = Pending(connection, key, token)
        await one.begin()
        yield one


def everything(served) -> tuple:  # noqa: F811
    return (
        keys_of(served), tokens_of(served), served.rows("SELECT name, installation, revoked_generation FROM nodes")
    )


@pytest.mark.parametrize("after", ["revoked", "revoked_after_it_enrolled", "a_newer_token"])
def test_a_late_enrol_of_a_closed_token_lets_nothing_in(after: str, node, served) -> None:  # noqa: F811
    bind(node, served)
    register(served, key=CURRENT)
    store(node.state, CURRENT, LEFT)
    token = issue(served)["token"]

    async def over() -> None:
        async with listening(served) as url:
            async with pending(url, LEFT, token) as late:
                if after == "revoked_after_it_enrolled":
                    assert await join(node, url, token) == 0
                if after.startswith("revoked"):
                    revoke(served)
                else:
                    issue(served)
                before = everything(served)
                answer = "enrolment_token_used" if after == "revoked_after_it_enrolled" else "enrolment_token_revoked"
                assert await late.arrives() == answer
                assert everything(served) == before
            assert current_key(served) == (None if after.startswith("revoked") else CURRENT.key_id)
            if after.startswith("revoked"):  # a new token with `join` is the way back
                assert await join(node, url, issue(served)["token"]) == 0
            await let_in(node, served, url)

    asyncio.run(over())


def test_a_late_enrol_of_a_dead_key_leaves_the_newer_token_open(node, served) -> None:  # noqa: F811
    """The `join` that was given a token after a revocation, its candidate the revoked key."""
    bind(node, served)
    register(served, key=LEFT)
    revoke(served)
    store(node.state, candidate=LEFT)
    token = issue(served)["token"]

    async def over() -> None:
        async with listening(served) as url:
            async with pending(url, LEFT, token) as late:
                before = everything(served)
                assert await late.arrives() == "key_not_acceptable"
                assert everything(served) == before and current_key(served) is None
            assert await join(node, url, token) == 0
            assert current_key(served) != LEFT.key_id
            await let_in(node, served, url)

    asyncio.run(over())


@pytest.mark.parametrize("since", ["joined_again", "joined_with_a_new_token"])
def test_a_late_enrol_after_the_worker_restarted_and_joined_changes_nothing(
    since: str, node, served  # noqa: F811
) -> None:
    bind(node, served)
    register(served, key=CURRENT)
    store(node.state, CURRENT, LEFT)
    token = issue(served)["token"]

    async def over() -> None:
        async with listening(served) as url, pending(url, LEFT, token) as late:
            again = token if since == "joined_again" else issue(served)["token"]
            assert await join(node, url, again) == 0
            async with running(node, url) as proven:
                await wait_for_event_async(lambda: proven or None, what="the welcome")
                link, before = served.controller.links["node-a"], everything(served)
                answer = "enrolled" if since == "joined_again" else "enrolment_token_revoked"
                assert await late.arrives() == answer
                assert everything(served) == before and served.controller.links == {"node-a": link}
            assert proven == [LEFT.key_id] and held(node.state) == (LEFT.key_id, None)

    asyncio.run(over())


def test_a_late_enrol_of_the_candidate_under_an_open_token_is_taken(node, served) -> None:  # noqa: F811
    """The worker restarted and is linked on its current key. The token is open and the key alive, so
    the `enrol` is good when it arrives: it ends the link, and the worker comes back on the key it
    kept."""
    bind(node, served)
    register(served, key=CURRENT)
    store(node.state, CURRENT, LEFT)
    token = issue(served)["token"]

    async def over() -> None:
        async with listening(served) as url, pending(url, LEFT, token) as late, running(node, url) as proven:
            await wait_for_event_async(lambda: proven or None, what="the welcome")
            assert await late.arrives() == "enrolled"
            assert current_key(served) == LEFT.key_id and served.controller.links == {}
            assert tokens_of(served) == [("node-a", "used", LEFT.key_id)]
            node.clock.advance(await node.backoff())  # the link is lost
            node.clock.advance(await node.backoff())  # the key that was current is refused
            await wait_for_event_async(lambda: len(proven) == 2 or None, what="the second welcome")
            assert proven == [CURRENT.key_id, LEFT.key_id]
            await wait_for_event_async(lambda: held(node.state) == (LEFT.key_id, None) or None, what="the promotion")

    asyncio.run(over())


# ---- a keyless link's `hello` against the first enrolment ----------------------------------------------


@pytest.mark.parametrize("first", ["the_hello", "the_enrol", "neither"])
async def test_a_keyless_hello_that_races_the_first_enrolment_has_two_outcomes(
    first: str, served  # noqa: F811
) -> None:
    served.controller.node_auth = "none"
    line = {"verb": "register", "node": "node-a", "identity": "inst-a"}
    assert (await served.admin.handle(socket_line.line(line)))["ok"]
    token = issue(served)["token"]
    hello = manifests.hello(name="node-a", identity="inst-a", catalogue=None, generation=None)

    async with listening(served) as url, transport.dial(url) as keyless:
        await said(keyless, played.connect("node-a", "inst-a"))
        assert (await heard(keyless)).type == "proceed"
        enrolling = functools.partial(enrolled, url, "node-a", "inst-a", CURRENT, token)
        if first == "the_hello":
            await said(keyless, hello)
            welcome = await heard(keyless)
            assert await enrolling() == "enrolled"
        elif first == "the_enrol":
            assert await enrolling() == "enrolled"
            await said(keyless, hello)
            welcome = await heard(keyless)
        else:
            _, answer = await asyncio.gather(said(keyless, hello), enrolling())
            assert answer == "enrolled"
            welcome = await heard(keyless)
        admitted = not isinstance(welcome, tuple)
        assert first == "neither" or admitted == (first == "the_hello")
        if admitted:  # admitted before the key: the enrolment ends its link
            assert welcome.type == "welcome"
            while not isinstance(ended := await heard(keyless), tuple):
                pass
            assert ended == ("closed", "")
            assert served.rows("SELECT node, cause FROM node_disconnects") == [("node-a", "closed")]
        else:  # the node had its key by then: nothing was admitted
            assert welcome == ("closed", "node_key_not_current")
            assert served.rows("SELECT * FROM connection_attempts") == []
    assert served.controller.links == {}
    assert keys_of(served) == [(CURRENT.key_id, 1)]
    assert tokens_of(served) == [("node-a", "used", CURRENT.key_id)]


# ---- `identity`, `join` and the worker started together -------------------------------------------------

ENGINE = (sys.executable, "-c", "import time; time.sleep(600)")


@pytest.mark.parametrize("first", [None, "identity", "join", "worker"], ids=["at_once", "identity", "join", "worker"])
def test_identity_join_and_the_worker_started_together_leave_one_running(
    first: str | None, node, served, tmp_path  # noqa: F811
) -> None:
    """Each command holds where it has just taken the worker's lock, so the one that has it keeps it
    until the other two have ended. An engine of the launcher runs beside them."""
    bind(node, served)
    register(served, key=CURRENT)
    store(node.state, CURRENT)
    token = tmp_path / "token"
    token.write_text(issue(served)["token"])
    gate = tmp_path / "gate"
    gate.mkdir()
    (node.run_root / "run-1").mkdir()
    node.launcher.engine_command = list(ENGINE)

    def holds() -> list[int]:
        return [int(path.name.removeprefix("holds-")) for path in gate.glob("holds-*")]

    async def over() -> None:
        processes: dict[str, asyncio.subprocess.Process] = {}

        async def begin(name: str, *arguments: str) -> None:
            with open(tmp_path / f"{name}.log", "wb") as log:
                processes[name] = await asyncio.create_subprocess_exec(
                    sys.executable, "-m", THIS, str(gate), *arguments, cwd=REPOSITORY,
                    stdin=asyncio.subprocess.DEVNULL, stdout=log, stderr=log,
                )

        async with listening(served) as url, node.launching():
            node.config(url)
            config = str(node.config_file)
            commands = {
                "identity": ["identity", config],
                "join": ["join", config, "--token-file", str(token)],
                "worker": [config],
            }
            started = node.launcher.handle({
                "verb": "start", "run": "run-1", "epoch": 1, "assignment": "a-1", "payload": "{}",
            })
            assert started["ok"], started
            engine = node.launcher.children["a-1"].process
            record = node.launcher.handle({"verb": "query", "run": "run-1", "assignment": "a-1"})
            try:
                if first is not None:
                    await begin(first, *commands[first])
                    await wait_for_event_async(lambda: holds() or None, what=f"{first} to hold the lock")
                for name, arguments in commands.items():
                    if name != first:
                        await begin(name, *arguments)
                await wait_for_event_async(
                    lambda: (len(holds()) == 1 and sum(one.returncode is not None for one in processes.values()) == 2)
                    or None,
                    what="two commands to end and one to hold the lock",
                )
                [winner] = [name for name, one in processes.items() if one.pid == holds()[0]]
                assert first in (None, winner)
                for name, one in processes.items():
                    if name != winner:
                        assert one.returncode == worker_start.EXIT_REFUSED
                        assert (tmp_path / f"{name}.log").read_text().startswith("worker: worker_locked: ")
                assert node.asked == [] and engine.poll() is None

                (gate / "release").touch()
                running = processes[winner]
                if winner == "worker":
                    await wait_for_event_async(
                        lambda: served.controller.links.get("node-a") or running.returncode is not None or None,
                        what="the worker's welcome",
                    )
                    assert running.returncode is None
                else:
                    assert await asyncio.wait_for(running.wait(), wait_bound()) == 0
                assert engine.poll() is None
                assert node.launcher.handle({"verb": "query", "run": "run-1", "assignment": "a-1"}) == record
            finally:
                for one in processes.values():
                    if one.returncode is None:
                        one.kill()
                        await one.wait()
                engine.kill()
                engine.wait(timeout=wait_bound())

    asyncio.run(over())


# ---- the two keys of an ordinary start ----------------------------------------------------------------


@pytest.mark.parametrize("holder", ["current", "candidate"])
def test_an_ordinary_start_tries_both_keys_and_promotes_the_welcomed_one(
    holder: str, node, served, monkeypatch  # noqa: F811
) -> None:
    bind(node, served)
    register(served, key=CURRENT if holder == "current" else LEFT)
    store(node.state, CURRENT, LEFT)
    dialled: list[str | None] = []
    judge = opening._judge

    def judged(view, stage1, node_auth):
        found = judge(view, stage1, node_auth)
        dialled.append((stage1["key"], found.reason))
        return found

    monkeypatch.setattr(opening, "_judge", judged)

    async def over() -> None:
        async with listening(served) as url:
            await let_in(node, served, url)

    asyncio.run(over())
    if holder == "current":
        assert dialled == [(CURRENT.key_id, None)]
        assert held(node.state) == (CURRENT.key_id, LEFT.key_id)
    else:
        assert dialled == [(CURRENT.key_id, "node_key_not_current"), (LEFT.key_id, None)]
        assert held(node.state) == (LEFT.key_id, None)


# ---- the worker's command, held once it has the lock ----------------------------------------------------


def _held_at_its_lock(gate: str, *argv: str) -> int:
    check = worker_start.check_installation

    def checked(*arguments, **more):
        found = check(*arguments, **more)
        Path(gate, f"holds-{os.getpid()}").touch()
        wait_for_event(lambda: Path(gate, "release").exists() or None, what="the release")
        return found

    worker_start.check_installation = checked
    return worker_start.main(list(argv))


if __name__ == "__main__":
    sys.exit(_held_at_its_lock(*sys.argv[1:]))
