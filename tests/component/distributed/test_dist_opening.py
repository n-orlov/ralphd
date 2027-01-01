"""The opening of a version 2 link (PRD C.2), at both ends: the state table, the frames a stage takes,
their bounds, the one deadline from the dial to the `welcome`, the connections without one, and the
key a worker dials with."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import socket
import sqlite3
from types import SimpleNamespace

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from websockets.asyncio.client import connect as websocket
from websockets.asyncio.server import serve as websocket_server
from websockets.exceptions import ConnectionClosed, InvalidStatus

from ralphd.dist.controller import assignments, commands, links, opening, start
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Decision, Write
from ralphd.dist.protocol import codec, frames, names, transport
from ralphd.dist.store import catalogue as store
from ralphd.dist.worker import keys
from ralphd.dist.worker import link as worker_link
from ralphd.dist.worker.scan import Scanned
from ralphd.dist.worker.session import Unacceptable
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake import opening as played
from ralphd.testing.distfake.clock import FakeClock
from tests.component.distributed.test_dist_manifest_admission import World
from tests.component.distributed.test_dist_worker_start import Admitting, node  # noqa: F401  (a fixture)
from tests.event_wait import wait_bound, wait_for_event_async
from tests.component.distributed import journalled

pytestmark = pytest.mark.component

MODES = ("none", "key")
DEADLINE = 100.0
CURRENT, OTHER = keys.generate(), keys.generate()


@contextlib.contextmanager
def a_world(tmp_path, node_auth: str = "key"):
    """node-a has the key `CURRENT`, node-b none, and node-r is revoked."""
    path = tmp_path / "catalogue.db"
    path.touch()
    store.create_catalogue(path, manifests.CATALOGUE).close()
    conn = sqlite3.connect(path, isolation_level=None)
    manifests.seed_catalogue(conn, delivery="sent")
    conn.close()
    one = World(path)
    one.controller = Controller(clock=FakeClock(), node_auth=node_auth)
    one.ledger.transition(lambda view: Decision([
        Write(
            "INSERT INTO node_keys (key_id, node, public_key, current, created_generation, installation) VALUES (?, ?, ?, 1, 5, 'inst-a')",
            (CURRENT.key_id, "node-a", CURRENT.public_key),
        ),
        Write(
            "INSERT INTO nodes (name, installation, registered_generation, revoked_generation)"
            " VALUES ('node-r', 'inst-r', 1, 5)"
        ),
    ]))
    try:
        yield one
    finally:
        one.conn.close()


@pytest.fixture
def world(tmp_path):
    with a_world(tmp_path) as one:
        yield one


@contextlib.asynccontextmanager
async def listening(world, deadline: float | None = None):
    """The worker listener as `serve_forever` opens it."""
    deadline = wait_bound() if deadline is None else deadline
    handler = functools.partial(links.serve_link, world.controller, world.ledger, deadline)
    watcher = opening.Openings(world.controller, world.ledger, deadline)
    async with transport.listen(handler, "127.0.0.1", 0, watcher=watcher) as server:
        yield f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"


def counted(world) -> list[tuple]:
    return world.rows("SELECT action, target, reason FROM audit_log WHERE interface = 'worker' ORDER BY number")


async def heard(connection):
    """The next frame, or how the connection ended: ``("closed", reason)``."""
    try:
        message = await asyncio.wait_for(connection.recv(), wait_bound())
    except ConnectionClosed as closed:
        return "closed", "" if closed.rcvd is None else closed.rcvd.reason
    return frames.decode_frame(message, sender=frames.CONTROLLER)


async def said(connection, message) -> None:
    with contextlib.suppress(ConnectionClosed):
        await connection.send(message, text=isinstance(message, str))


def stage1(name: str = "node-a", identity: str = "inst-a", key=None, frame_type: str = "connect") -> str:
    return played.connect(name, identity, key=key, frame_type=frame_type)


# ---- the state table ----------------------------------------------------------------------------

# state of the node -> what its `connect` says, and what each mode answers
TABLE = {
    "unknown": (("node-z", "inst-z", None), {"none": "node_unknown", "key": "node_unknown"}),
    "another_identity": (("node-a", "inst-z", CURRENT), {"none": "identity_mismatch", "key": "identity_mismatch"}),
    "keyless": (("node-b", "inst-b", None), {"none": "proceed", "key": "node_key_missing"}),
    "keyless_offered_a_key": (("node-b", "inst-b", OTHER), {"none": "proceed", "key": "node_key_missing"}),
    "keyed_current": (("node-a", "inst-a", CURRENT), {"none": "challenge", "key": "challenge"}),
    "keyed_another": (("node-a", "inst-a", OTHER), {"none": "node_key_not_current", "key": "node_key_not_current"}),
    "keyed_none": (("node-a", "inst-a", None), {"none": "node_key_not_current", "key": "node_key_not_current"}),
    "revoked": (("node-r", "inst-r", None), {"none": "node_revoked", "key": "node_revoked"}),
    "revoked_with_a_key": (("node-r", "inst-r", CURRENT), {"none": "node_revoked", "key": "node_revoked"}),
}


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("state", TABLE)
async def test_a_connect_is_answered_by_the_node_s_state(tmp_path, mode: str, state: str) -> None:
    (name, identity, key), answers = TABLE[state]
    with a_world(tmp_path, mode) as world:
        async with listening(world) as url, transport.dial(url) as worker:
            message = stage1(name, identity, key)
            await said(worker, message)
            answer = await heard(worker)
            if answers[mode] == "challenge":
                assert answer.type == "challenge" and answer["catalogue"] == manifests.CATALOGUE
                asked = codec.canonical_dumps({"type": "challenge", **answer.fields}).decode()
                await said(worker, played.proof(asked, message, key))
                answer = await heard(worker)
                assert answer.type == "proceed"
            if answers[mode] in ("proceed", "challenge"):
                assert answer.type == "proceed"
                await said(worker, manifests.hello(name=name, identity=identity))
                assert (await heard(worker)).type == "welcome"
                assert list(world.controller.links) == [identity] and counted(world) == []
            else:
                assert answer == ("closed", answers[mode])
                assert counted(world) == [("connect", name, answers[mode])]
                assert world.controller.links == {}
                # the one refusal that leaves a row of the disconnect history, written at the `connect`
                assert [row[0] for row in world.disconnects()] == (["node-z"] if state == "unknown" else [])


async def test_each_challenge_has_random_bytes_of_its_own(world) -> None:
    async with listening(world) as url:
        seen = []
        for _ in range(3):
            async with transport.dial(url) as worker:
                await said(worker, stage1(key=CURRENT))
                seen.append((await heard(worker))["random"])
    assert len(set(seen)) == 3


@pytest.mark.parametrize(
    "proof",
    ["another_key", "another_challenge", "another_stage_1", "no_signature", "the_enrol_label"],
)
async def test_a_proof_that_does_not_verify_is_refused(world, proof: str) -> None:
    async with listening(world) as url, transport.dial(url) as worker:
        message = stage1(key=CURRENT)
        await said(worker, message)
        asked = await heard(worker)
        parts = {"version": frames.PROTOCOL_VERSION, "catalogue": asked["catalogue"], "random": asked["random"],
                 "stage1": message}
        signature = {
            "another_key": lambda: OTHER.sign_proof(**parts),
            "another_challenge": lambda: CURRENT.sign_proof(**parts | {"random": "0" * 64}),
            "another_stage_1": lambda: CURRENT.sign_proof(**parts | {"stage1": message + " "}),
            "no_signature": lambda: "not one",
            "the_enrol_label": lambda: CURRENT.sign_enrol(**parts),
        }[proof]()
        await said(worker, frames.encode_frame("proof", signature=signature).decode())
        assert await heard(worker) == ("closed", "bad_proof")
    assert counted(world) == [("connect", "node-a", "bad_proof")] and world.controller.links == {}


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name, identity", [("node-z", "inst-z"), ("node-a", "inst-a"), ("node-r", "inst-r")])
async def test_a_join_is_always_challenged_and_its_enrol_refused(tmp_path, mode: str, name, identity) -> None:
    with a_world(tmp_path, mode) as world:
        async with listening(world) as url, transport.dial(url) as worker:
            message = stage1(name, identity, OTHER, frame_type="join")
            await said(worker, message)
            asked = await heard(worker)
            assert asked.type == "challenge"
            signature = OTHER.sign_enrol(
                version=frames.PROTOCOL_VERSION, catalogue=asked["catalogue"], random=asked["random"], stage1=message
            )
            token = "rdc_n_" + "0" * 32 + "_" + "1" * 32 + "_" + "2" * 64
            await said(worker, frames.encode_frame(
                "enrol", public_key=OTHER.public_key, signature=signature, token=token
            ).decode())
            assert await heard(worker) == ("closed", "enrolment_token_invalid")
        assert counted(world) == [("enrol", name, "enrolment_token_invalid")]
        assert world.disconnects() == [] and token not in str(world.rows("SELECT * FROM audit_log"))


# ---- what a stage takes -------------------------------------------------------------------------


def _frame(frame_type: str) -> str:
    fields = {
        "proof": {"signature": "0" * 128},
        "proceed": {"catalogue": "f" * 32},
        "enrol": {"public_key": "0" * 64, "signature": "0" * 128, "token": "t"},
        "enrolled": {},
        "heartbeat": {"link": 1, "attempt": 1},
    }
    if frame_type == "hello":
        return manifests.hello()
    if frame_type in ("connect", "join"):
        return stage1(key=CURRENT, frame_type=frame_type)
    return frames.encode_frame(frame_type, **fields[frame_type]).decode()


# what comes before -> the frames that are not the one the stage takes
OUT_OF_PLACE = {
    "stage_1": ("proof", "proceed", "enrol", "enrolled", "hello", "heartbeat", "{", b"binary", "bad_key_id",
                '{"type":"log"}'),
    "proof_after_connect": ("connect", "join", "enrol", "hello", "heartbeat", b"binary"),
    "enrol_after_join": ("connect", "join", "proof", "hello", "heartbeat"),
    "hello": ("connect", "join", "proof", "enrol", "heartbeat", "{", b"binary"),
}


@pytest.mark.parametrize(
    "stage, frame", [(stage, frame) for stage, frames_ in OUT_OF_PLACE.items() for frame in frames_],
)
async def test_any_other_frame_at_a_stage_ends_the_link(world, stage: str, frame) -> None:
    if frame == "bad_key_id":
        message = stage1(key=CURRENT).replace(CURRENT.key_id, "x" * 64)
    elif isinstance(frame, bytes) or frame.startswith("{"):
        message = frame
    else:
        message = _frame(frame)
    async with listening(world) as url, transport.dial(url) as worker:
        if stage in ("proof_after_connect", "enrol_after_join"):
            await said(worker, stage1(key=CURRENT, frame_type="join" if stage == "enrol_after_join" else "connect"))
            assert (await heard(worker)).type == "challenge"
        elif stage == "hello":
            await said(worker, stage1("node-b", "inst-b"))
        if stage == "hello":
            world.controller.node_auth = "none"
            async with transport.dial(url) as keyless:
                await said(keyless, stage1("node-b", "inst-b"))
                assert (await heard(keyless)).type == "proceed"
                await said(keyless, message)
                assert await heard(keyless) == ("closed", "")
        else:
            await said(worker, message)
            assert await heard(worker) == ("closed", "")
    assert "unreadable" in [reason for _, _, reason in counted(world)]
    assert world.controller.links == {} and world.attempt is None


_CHALLENGE = frames.encode_frame("challenge", catalogue="f" * 32, random="f" * 64).decode()
_WELCOME = frames.encode_frame(
    "welcome", link=1, attempt=1, version=frames.PROTOCOL_VERSION, catalogue="f" * 32, generation=1, positions=[]
).decode()
# what the controller sends -> whether the worker has a key, and what it sends before it gives up
UNWANTED = {
    "a_welcome_at_stage_1": ((_WELCOME,), CURRENT, 1),
    "a_heartbeat_at_stage_1": ((frames.encode_frame("heartbeat", link=1, attempt=1).decode(),), CURRENT, 1),
    "a_worker_s_frame_at_stage_1": ((_frame("proof"),), CURRENT, 1),
    "no_frame_at_stage_1": (("{",), CURRENT, 1),
    "binary_at_stage_1": ((b"binary",), CURRENT, 1),
    "a_challenge_of_a_worker_without_a_key": ((_CHALLENGE,), None, 1),
    "a_second_challenge": ((_CHALLENGE, _CHALLENGE), CURRENT, 2),
    "a_welcome_at_stage_2": ((_CHALLENGE, _WELCOME), CURRENT, 2),
}


@pytest.mark.parametrize("case", UNWANTED)
async def test_any_other_frame_at_a_stage_ends_the_link_at_the_worker(case: str) -> None:
    answers, key, heard_before = UNWANTED[case]
    received: list = []
    ended = asyncio.Event()

    async def controller(connection) -> None:
        with contextlib.suppress(ConnectionClosed):
            for answer in answers:
                received.append(await connection.recv())
                await connection.send(answer, text=isinstance(answer, str))
            received.append(await connection.recv())  # nothing: the worker ends the link
        ended.set()

    async with transport.listen(controller, "127.0.0.1", 0) as server:
        link = worker_link.SocketLink(clock=FakeClock(), deadline=DEADLINE, attempt=1)
        await link.open(f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}")
        try:
            with pytest.raises((Unacceptable, transport.TransportRefusal)):
                await link.authenticate(node="node-a", identity="inst-a", key=key)
        finally:
            link.abort()
        await asyncio.wait_for(ended.wait(), wait_bound())
    assert len(received) == heard_before


@pytest.mark.parametrize("named", [("node-b", "inst-a"), ("node-a", "inst-b"), ("node-z", "inst-z")])
async def test_a_hello_that_names_another_node_than_stage_1_is_refused(world, named) -> None:
    async with listening(world) as url, transport.dial(url) as worker:
        assert await played.open_link(worker, "node-a", "inst-a", key=CURRENT)
        await said(worker, manifests.hello(name=named[0], identity=named[1]))
        assert await heard(worker) == ("closed", "identity_mismatch")
    assert world.controller.links == {} and world.attempt is None and world.disconnects() == []


def _version_1_hello(size: int) -> str:
    base = codec.canonical_dumps({"type": "hello", "version": 1, "name": "node-a", "pad": ""}).decode()
    return base.replace('"pad":""', f'"pad":"{"x" * max(0, size - len(base))}"')


@pytest.mark.parametrize("size", [0, frames.OPENING_MAX_BYTES + 1, transport.MAX_FRAME_BYTES])
async def test_a_version_1_hello_of_any_size_is_refused_as_that(world, size: int) -> None:
    message = _version_1_hello(size)
    assert len(message) >= size
    async with listening(world) as url, transport.dial(url) as worker:
        await said(worker, message)
        assert await heard(worker) == ("closed", "unsupported_version")
    assert counted(world) == [("connect", None, "unsupported_version")]


@pytest.mark.parametrize("frame_type", ["connect", "join"])
async def test_a_connect_of_another_version_is_refused_as_that(world, frame_type: str) -> None:
    ours = frames.PROTOCOL_VERSION
    message = stage1(key=CURRENT, frame_type=frame_type).replace(f'"version":{ours}', f'"version":{ours + 1}')
    async with listening(world) as url, transport.dial(url) as worker:
        await said(worker, message)
        assert await heard(worker) == ("closed", "unsupported_version")


# ---- sizes ----------------------------------------------------------------------------------------

# the longest name and identity, every byte of which the codec escapes
LONGEST = "\x01" * names.MAX_NAME_BYTES
_OPENING = {"version": frames.PROTOCOL_VERSION, "name": LONGEST, "identity": LONGEST, "key": "f" * 64}
LARGEST = {
    "connect": _OPENING,
    "join": _OPENING,
    "challenge": {"catalogue": "f" * 32, "random": "f" * 64},
    "proof": {"signature": "f" * 128},
    "proceed": {"catalogue": "f" * 32},
    "enrol": {"public_key": "f" * 64, "signature": "f" * 128, "token": f"rdc_n_{'f' * 32}_{'f' * 32}_{'f' * 64}"},
    "enrolled": {},
}


def test_the_largest_message_of_each_type_of_the_opening_fits() -> None:
    assert set(LARGEST) == set(frames.OPENING_TYPES)
    assert not names.too_long(LONGEST) and names.too_long(LONGEST + "\x01")
    sizes = {kind: len(frames.encode_frame(kind, **fields)) for kind, fields in LARGEST.items()}
    assert max(sizes.values()) == sizes["connect"] > 3000
    assert all(size <= frames.OPENING_MAX_BYTES for size in sizes.values()), sizes
    # a refusal is a close's reason, which a close frame holds in 123 bytes
    refusals = (*opening.REFUSAL_REASONS, "unsupported_version")
    assert max(len(reason.encode()) for reason in refusals) <= 123


async def test_the_largest_connect_is_judged(world) -> None:
    async with listening(world) as url, transport.dial(url) as worker:
        await said(worker, frames.encode_frame("connect", **LARGEST["connect"]).decode())
        assert await heard(worker) == ("closed", "node_unknown")


@pytest.mark.parametrize("past", [0, 1])
async def test_the_bound_of_the_opening_is_of_the_frame_received_at_the_controller(world, past: int) -> None:
    message = stage1(key=CURRENT)
    padded = message + " " * (frames.OPENING_MAX_BYTES - len(message) + past)
    async with listening(world) as url, transport.dial(url) as worker:
        await said(worker, padded)
        answer = await heard(worker)
    if past:
        assert answer == ("closed", "opening_too_long")
    else:
        assert answer.type == "challenge"


@pytest.mark.parametrize("past", [0, 1])
async def test_the_bound_of_the_opening_is_of_the_frame_received_at_the_worker(past: int) -> None:
    async def controller(connection) -> None:
        await connection.recv()
        message = frames.encode_frame("proceed", catalogue="f" * 32).decode()
        await connection.send(message + " " * (frames.OPENING_MAX_BYTES - len(message) + past))
        await connection.wait_closed()

    async with transport.listen(controller, "127.0.0.1", 0) as server:
        link = worker_link.SocketLink(clock=FakeClock(), deadline=DEADLINE, attempt=1)
        await link.open(f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}")
        try:
            authenticating = link.authenticate(node="node-a", identity="inst-a", key=None)
            if past:
                with pytest.raises(Unacceptable, match="too long"):
                    await authenticating
            else:
                await authenticating
        finally:
            link.abort()


# ---- a refused opening changes nothing --------------------------------------------------------------


async def test_a_refused_opening_changes_nothing_of_the_catalogue_or_the_links(world) -> None:
    world.controller.node_auth = "none"

    def tables() -> dict:
        found = world.snapshot()
        del found["audit_log"]
        found["catalogue_meta"] = world.rows("SELECT id, catalogue_id FROM catalogue_meta")
        return found

    async with listening(world) as url, transport.dial(url) as live:
        assert await played.open_link(live, "node-b", "inst-b")
        await said(live, manifests.hello(name="node-b", identity="inst-b"))
        assert (await heard(live)).type == "welcome"
        await wait_for_event_async(lambda: world.controller.links["inst-b"].eligible or None, what="the welcome")
        link, before = world.controller.links["inst-b"], tables()

        for message in (
            stage1("node-z", "inst-z"),
            stage1("node-b", "inst-z"),
            stage1("node-a", "inst-a", OTHER),
            stage1("node-r", "inst-r"),
            _version_1_hello(0),
            stage1() + " " * frames.OPENING_MAX_BYTES,
            _frame("heartbeat"),
        ):
            async with transport.dial(url) as refused:
                await said(refused, message)
                assert (await heard(refused))[0] == "closed"
        async with transport.dial(url) as refused:
            await said(refused, stage1(key=CURRENT))
            assert (await heard(refused)).type == "challenge"
            await said(refused, _frame("proof"))
            assert await heard(refused) == ("closed", "bad_proof")
        async with transport.dial(url) as refused:
            await said(refused, stage1("node-b", "inst-b", frame_type="join"))
            assert (await heard(refused)).type == "challenge"
            await said(refused, _frame("enrol"))  # its key and signature are none
            assert await heard(refused) == ("closed", "bad_proof")

        after = tables()
        assert {table for table in after if after[table] != before[table]} == set()
        assert world.disconnects() == [("node-z", world.disconnects()[0][1], "closed")]
        assert world.controller.links == {"inst-b": link} and link.eligible


async def test_an_upgrade_with_an_origin_is_refused(world) -> None:
    async with listening(world) as url:
        with pytest.raises(InvalidStatus) as refused:
            async with websocket(url, additional_headers={"Origin": "http://controller.example"}, proxy=None):
                pass
        assert refused.value.response.status_code == 403
        await wait_for_event_async(lambda: not world.controller.unwelcomed or None, what="the connection's end")
    assert counted(world) == [("connect", None, "browser_request_refused")]


# ---- one deadline at the controller -----------------------------------------------------------------

STAGES_OF_THE_CONTROLLER = ("upgrade", "connect", "proof", "hello")


async def _controller_stages(world, delays: dict[str, float]) -> str:
    """A keyed node's link, each stage sent `delays` of the limit after the one before; how far it got."""
    clock = world.controller.clock
    reached = "nothing"
    async with listening(world, DEADLINE) as url:
        host, port = url.removeprefix("ws://").split(":")
        held = socket.create_connection((host, int(port)))
        held.setblocking(False)
        await wait_for_event_async(lambda: world.controller.unwelcomed or None, what="the accept")
        try:
            clock.advance(delays.get("upgrade", 0) * DEADLINE)
            async with websocket(url, sock=held, proxy=None, compression=None) as worker:
                reached = "upgrade"
                message = stage1(key=CURRENT)
                clock.advance(delays.get("connect", 0) * DEADLINE)
                await worker.send(message)
                asked = codec.decode(await asyncio.wait_for(worker.recv(), wait_bound()))
                reached = "connect"
                clock.advance(delays.get("proof", 0) * DEADLINE)
                await worker.send(played.proof(codec.canonical_dumps(asked).decode(), message, CURRENT))
                await asyncio.wait_for(worker.recv(), wait_bound())
                reached = "proof"
                clock.advance(delays.get("hello", 0) * DEADLINE)
                await worker.send(manifests.hello())
                welcome = codec.decode(await asyncio.wait_for(worker.recv(), wait_bound()))
                assert welcome["type"] == "welcome"
                reached = "welcome"
        except transport.LINK_ERRORS:
            pass
        finally:
            held.close()
    return reached


async def test_the_controller_welcomes_stages_whose_sum_is_below_the_limit(world) -> None:
    assert await _controller_stages(world, dict.fromkeys(STAGES_OF_THE_CONTROLLER, 0.24)) == "welcome"


@pytest.mark.parametrize("crossed_at", range(1, len(STAGES_OF_THE_CONTROLLER)))
async def test_no_stage_restarts_the_controller_s_deadline(world, crossed_at: int) -> None:
    """The stage before and this one are each delayed less than the limit, and more together."""
    before, at = STAGES_OF_THE_CONTROLLER[crossed_at - 1 : crossed_at + 1]
    reached = await _controller_stages(world, {before: 0.6, at: 0.6})
    assert reached == before
    await wait_for_event_async(lambda: not world.controller.unwelcomed or None, what="the connection's end")
    assert world.controller.links == {} and world.attempt is None


# ---- one deadline at the worker ---------------------------------------------------------------------

STAGES_OF_THE_WORKER = ("upgrade", "challenge", "proceed", "welcome")


async def _worker_stages(delays: dict[str, float]) -> tuple[str, str | None]:
    """The worker's dial of a controller that sends each stage `delays` of the limit after the one
    before; how far it got, and why its link was aborted."""
    clock = FakeClock()
    arrived = {stage: asyncio.Event() for stage in STAGES_OF_THE_WORKER}
    released = {stage: asyncio.Event() for stage in STAGES_OF_THE_WORKER}

    async def stage(name: str) -> None:
        arrived[name].set()
        await released[name].wait()

    async def upgrade(connection, request) -> None:
        await stage("upgrade")

    async def controller(connection) -> None:
        with contextlib.suppress(ConnectionClosed):
            await connection.recv()
            await stage("challenge")
            await connection.send(frames.encode_frame("challenge", catalogue="f" * 32, random="f" * 64).decode())
            await connection.recv()
            await stage("proceed")
            await connection.send(frames.encode_frame("proceed", catalogue="f" * 32).decode())
            await connection.recv()
            await stage("welcome")
            await connection.send(frames.encode_frame(
                "welcome", link=1, attempt=1, version=frames.PROTOCOL_VERSION, catalogue="f" * 32, generation=1, positions=[]
            ).decode())
            await connection.wait_closed()

    link = worker_link.SocketLink(clock=clock, deadline=DEADLINE, attempt=1)
    welcomed = asyncio.Event()

    async def handle(message: str) -> None:
        welcomed.set()

    async def dial(url: str) -> None:
        await link.open(url)
        await link.authenticate(node="node-a", identity="inst-a", key=CURRENT)
        await link.send("hello")
        await link.serve(handle, await link.welcome())

    reached = "nothing"
    async with websocket_server(controller, "127.0.0.1", 0, process_request=upgrade, open_timeout=None) as server:
        dialling = asyncio.ensure_future(dial(f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"))
        try:
            for name in STAGES_OF_THE_WORKER:
                await asyncio.wait_for(arrived[name].wait(), wait_bound())
                clock.advance(delays.get(name, 0) * DEADLINE)
                if link.cause is not None:
                    break
                released[name].set()
                reached = name
            else:
                await asyncio.wait_for(welcomed.wait(), wait_bound())
        finally:
            for event in released.values():
                event.set()
            dialling.cancel()
            with contextlib.suppress(asyncio.CancelledError, TimeoutError, ConnectionClosed):
                await dialling
            link.abort()
    return reached, link.cause


async def test_the_worker_takes_a_welcome_when_the_sum_of_its_stages_is_below_the_limit() -> None:
    assert await _worker_stages(dict.fromkeys(STAGES_OF_THE_WORKER, 0.24)) == ("welcome", None)


@pytest.mark.parametrize("crossed_at", range(1, len(STAGES_OF_THE_WORKER)))
async def test_no_stage_restarts_or_ends_the_worker_s_deadline(crossed_at: int) -> None:
    before, at = STAGES_OF_THE_WORKER[crossed_at - 1 : crossed_at + 1]
    assert await _worker_stages({before: 0.6, at: 0.6}) == (before, "handshake_timeout")


# ---- the connections without a welcome ---------------------------------------------------------------


async def test_the_sixty_fifth_connection_without_a_welcome_is_closed_at_once(world) -> None:
    assert world.controller.max_unwelcomed == 64
    async with listening(world) as url:
        held = [await transport.dial(url) for _ in range(64)]
        try:
            with pytest.raises(transport.LINK_ERRORS):
                async with transport.dial(url, open_timeout=wait_bound()):
                    pass
            assert len(world.controller.unwelcomed) == 64
            await wait_for_event_async(lambda: counted(world) or None, what="the count")
            assert counted(world) == [("connect", None, "too_many_unwelcomed")]

            await held.pop().close()
            await wait_for_event_async(lambda: len(world.controller.unwelcomed) == 63 or None, what="its end")
            async with transport.dial(url) as worker:  # there is room again
                await said(worker, stage1(key=CURRENT))
                assert (await heard(worker)).type == "challenge"
        finally:
            for connection in held:
                transport.abort(connection)


async def test_a_welcomed_connection_is_no_longer_one_of_them(world, monkeypatch) -> None:
    monkeypatch.setattr(assignments, "resends_for", lambda view, manifest: [])
    monkeypatch.setattr(commands, "deliveries", lambda view, installation: [])
    world.controller.max_unwelcomed = 1
    async with listening(world) as url, transport.dial(url) as first:
        assert await played.open_link(first, "node-a", "inst-a", key=CURRENT)
        await said(first, manifests.hello())
        assert (await heard(first)).type == "welcome"
        await wait_for_event_async(lambda: not world.controller.unwelcomed or None, what="the welcome")
        async with transport.dial(url) as second:
            await said(second, stage1(key=CURRENT))
            assert (await heard(second)).type == "challenge"


def test_the_start_gives_the_controller_its_configuration_s_mode_and_bound(tmp_path) -> None:
    config = {
        "catalogue": str(tmp_path / "catalogue.db"), **journalled.directories(str(tmp_path / "catalogue.db")), "admin_socket": str(tmp_path / "admin.sock"),
        "listen_host": "127.0.0.1", "listen_port": 0, "heartbeat_interval": 5, "heartbeat_deadline": 15,
        "auth": "none", "node_auth": "none", "max_unwelcomed_connections": 3,
    }
    path = tmp_path / "controller.json"
    path.write_bytes(codec.canonical_dumps(config))
    built: list = []

    async def serve(controller, config, ledger) -> None:
        built.append(controller)

    assert start.main(["--init", str(path)]) == 0
    assert start.main([str(path)], serve=serve) == 0
    [controller] = built
    assert (controller.node_auth, controller.max_unwelcomed) == ("none", 3)


# ---- the keys a worker dials with --------------------------------------------------------------------


class _Scans:
    """What `stay_linked` asks of a scanner, with a `hello` nobody reads."""

    def __init__(self) -> None:
        self.clock = FakeClock()
        self.store = self
        self.node, self.identity = "node-a", "inst-a"
        self.attempts = 0

    async def dial(self, connect):
        self.attempts += 1
        return await connect(self.attempts)

    async def hello(self, attempt: int, send) -> Scanned:
        await send('{"type":"hello"}')
        return Scanned(None)


async def _keys_named(controller, held, dials: int) -> list:
    """The key ids that the first `dials` dials of a worker with the keys `held` name, `controller`
    answering each one's connection, given what its `connect` named."""
    named: list = []

    async def answering(connection) -> None:
        named.append(codec.decode(await connection.recv())["key"])
        with contextlib.suppress(ConnectionClosed):
            await controller(connection)

    async def handled(message: str) -> None: ...

    scanner = _Scans()
    async with transport.listen(answering, "127.0.0.1", 0) as server:
        config = {
            "controller_url": f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}", "heartbeat_deadline": 1000,
            "backoff_base": 1, "backoff_ceiling": 1,
        }
        dialling = asyncio.ensure_future(worker_link.stay_linked(
            scanner, config, lambda send: SimpleNamespace(handle=handled, let_go=lambda: None, close=lambda: None),
            jitter=lambda: 0.0, keys=lambda: held,
        ))
        try:
            for count in range(1, dials + 1):
                await wait_for_event_async(lambda count=count: len(named) == count or None, what=f"dial {count}")
                # the backoff's wait, once the link and its deadline are over
                await wait_for_event_async(
                    lambda: scanner.clock.next_deadline() == scanner.clock.monotonic() + 1 or None,
                    what="the backoff",
                )
                scanner.clock.advance(1)
        finally:
            dialling.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await dialling
    return named[:dials]


@pytest.mark.parametrize("held", [(), (CURRENT,), (CURRENT, OTHER)], ids=["no-key", "one", "two"])
async def test_each_refused_dial_gives_the_other_key_its_turn(held) -> None:
    async def controller(connection) -> None:
        await connection.close(1008, "node_key_not_current")

    ids = [key.key_id for key in held] or [None]
    assert await _keys_named(controller, held, 4) == [ids[turn % len(ids)] for turn in range(4)]


_PROCEED = frames.encode_frame("proceed", catalogue="f" * 32).decode()


_NUMBERED = frames.encode_frame("evidence_ack", link=1, attempt=1, number=1, id=1, generation=1).decode()

# what a controller sends after the `hello` -> none of them is this link's `welcome`
NO_WELCOME = {
    "nothing": (),
    "a_second_proceed": (_PROCEED,),
    "a_challenge": (_CHALLENGE,),
    "a_heartbeat": (frames.encode_frame("heartbeat", link=1, attempt=1).decode(),),
    "a_numbered_frame": (_NUMBERED,),
    "a_worker_s_frame": (_frame("proof"),),
    "no_frame": ("{",),
    "binary": (b"binary",),
    "a_welcome_that_does_not_decode": (_WELCOME.replace('"generation":1', '"generation":"1"'),),
    "a_welcome_behind_another_frame": (_PROCEED, _WELCOME),
}


@pytest.mark.parametrize("case", NO_WELCOME)
async def test_a_link_that_ends_without_its_welcome_gives_the_other_key_its_turn(case: str) -> None:
    async def controller(connection) -> None:
        await connection.send(_PROCEED)
        await connection.recv()  # the hello
        for message in NO_WELCOME[case]:
            attempt = f'"attempt":{len(dials)}'
            await connection.send(
                message if isinstance(message, bytes) else message.replace('"attempt":1', attempt),
                text=isinstance(message, str),
            )
        if not NO_WELCOME[case]:
            await connection.close()
        await connection.wait_closed()  # the worker ends it

    dials: list = []

    async def counting(connection) -> None:
        dials.append(connection)
        await controller(connection)

    assert await _keys_named(counting, (CURRENT, OTHER), 3) == [CURRENT.key_id, OTHER.key_id, CURRENT.key_id]


async def test_a_link_lost_after_its_welcome_gives_no_other_key_a_turn() -> None:
    dials: list = []

    async def controller(connection) -> None:
        dials.append(connection)
        if len(dials) == 1:
            await connection.send(_PROCEED)
            await connection.recv()
            await connection.send(_WELCOME)
        await connection.close()

    assert await _keys_named(controller, (CURRENT, OTHER), 3) == [CURRENT.key_id, CURRENT.key_id, OTHER.key_id]


async def test_a_worker_with_two_keys_tries_them_in_turn_and_deletes_neither(
    node, tmp_path, monkeypatch, capsys  # noqa: F811
) -> None:
    """The real worker: its current key is not the node's, its candidate is. The refusal deletes
    neither; the welcome that the candidate's proof opened makes it the current one."""
    monkeypatch.setattr(assignments, "resends_for", lambda view, manifest: [])
    monkeypatch.setattr(commands, "deliveries", lambda view, installation: [])
    old, new = keys.generate(), keys.generate()
    keys.write(node.state / keys.CURRENT_FILE, old)
    keys.write(node.state / keys.CANDIDATE_FILE, new)
    stored = {name: (node.state / name).read_bytes() for name in (keys.CURRENT_FILE, keys.CANDIDATE_FILE)}
    (tmp_path / "admitting").mkdir()
    controller = Admitting(tmp_path / "admitting", monkeypatch)
    controller.controller = Controller(clock=FakeClock())
    controller.ledger.transition(lambda view: Decision([Write(
        "INSERT INTO node_keys (key_id, node, public_key, current, created_generation, installation) VALUES (?, ?, ?, 1, 5, 'inst-a')",
        (new.key_id, "node-a", new.public_key),
    )]))
    await node.take_assignments()

    with contextlib.closing(controller.conn):
        async with node.launching(), controller.listening() as url, node.running(url):
            assert await node.backoff() == 1
            assert {name: (node.state / name).read_bytes() for name in stored} == stored
            node.clock.advance(1)
            await controller.welcomed()
            await wait_for_event_async(
                lambda: not (node.state / keys.CANDIDATE_FILE).exists() or None, what="the candidate to be promoted"
            )

    assert [(name, reason) for name, _, reason in controller.connects] == [
        ("node-a", "node_key_not_current"), ("node-a", None)
    ]
    assert "worker: link refused: node_key_not_current" in capsys.readouterr().err
    assert (node.state / keys.CURRENT_FILE).read_bytes() == stored[keys.CANDIDATE_FILE]


# ---- a worker bound to another catalogue (C.2) --------------------------------------------------------

ANOTHER_CATALOGUE = "f" * 32


def _everything(ledger) -> dict[str, list]:
    """Every row of the catalogue but what a refusal's count takes: its audit row and that commit's
    generation."""

    def read(view) -> dict[str, list]:
        tables = [name for (name,) in view.rows("SELECT name FROM sqlite_master WHERE type = 'table'")]
        rows = {table: view.rows(f"SELECT * FROM {table}") for table in tables if table != "audit_log"}
        return rows | {"catalogue_meta": view.rows("SELECT id, catalogue_id FROM catalogue_meta")}

    found = ledger.read(read)
    assert {"stop", "holds", "runs", "nodes", "node_keys", "connection_attempts", "node_disconnects"} <= set(found)
    return found


def _stop(admitting: Admitting) -> list:
    return admitting.ledger.read(lambda view: view.rows("SELECT cause FROM stop"))


async def _elsewhere(node, tmp_path, monkeypatch, mode: str, key) -> Admitting:  # noqa: F811
    """The controller of node-a, which has `key` or never had one; its worker is bound to another catalogue."""
    (tmp_path / "admitting").mkdir()
    controller = Admitting(tmp_path / "admitting", monkeypatch)
    controller.controller = Controller(clock=FakeClock(), node_auth=mode)
    if key is not None:
        controller.ledger.transition(lambda view: Decision([Write(
            "INSERT INTO node_keys (key_id, node, public_key, current, created_generation, installation)"
            " VALUES (?, 'node-a', ?, 1, 5, 'inst-a')",
            (key.key_id, key.public_key),
        )]))
    await node.records.bind(ANOTHER_CATALOGUE, 5)
    return controller


BOTH_IDS = (
    f"worker: the controller has catalogue '{manifests.CATALOGUE}',"
    f" this worker is bound to catalogue '{ANOTHER_CATALOGUE}'"
)

# the node's mode and key, and the worker's -> why it is refused
WITHOUT_THE_NODE_S_KEY = {
    "no_key-none": ("none", CURRENT, None, "node_key_not_current"),
    "no_key-key": ("key", CURRENT, None, "node_key_not_current"),
    "another_key-none": ("none", CURRENT, OTHER, "node_key_not_current"),
    "another_key-key": ("key", CURRENT, OTHER, "node_key_not_current"),
    "a_node_without_one-no_key": ("key", None, None, "node_key_missing"),
    "a_node_without_one-a_key": ("key", None, OTHER, "node_key_missing"),
}


@pytest.mark.parametrize("case", WITHOUT_THE_NODE_S_KEY)
async def test_a_worker_of_another_catalogue_without_the_node_s_key_changes_nothing(
    node, tmp_path, monkeypatch, case: str  # noqa: F811
) -> None:
    """The real worker, over two dials: neither reaches the `hello`, so neither the stop."""
    mode, current, held, refusal = WITHOUT_THE_NODE_S_KEY[case]
    controller = await _elsewhere(node, tmp_path, monkeypatch, mode, current)
    if held is not None:
        keys.write(node.state / keys.CURRENT_FILE, held)

    with contextlib.closing(controller.conn):
        before = _everything(controller.ledger)
        async with node.launching(), controller.listening() as url, node.running(url):
            node.clock.advance(await node.backoff())
            await node.backoff()
        assert controller.connects == [("node-a", "inst-a", refusal)] * 2
        assert controller.hellos == [] and controller.controller.links == {}
        assert _everything(controller.ledger) == before and _stop(controller) == []


@pytest.mark.parametrize("mode", MODES)
async def test_the_current_key_s_id_without_the_key_reaches_no_stop(tmp_path, mode: str) -> None:
    forged = SimpleNamespace(key_id=CURRENT.key_id, sign_proof=OTHER.sign_proof)
    with a_world(tmp_path, mode) as world:
        before = _everything(world.ledger)
        async with listening(world) as url:
            link = worker_link.SocketLink(clock=FakeClock(), deadline=DEADLINE, attempt=1)
            await link.open(url)
            with pytest.raises(ConnectionClosed) as closed:
                await link.authenticate(node="node-a", identity="inst-a", key=forged, bound=ANOTHER_CATALOGUE)
            link.abort()
        assert closed.value.rcvd.reason == "bad_proof"
        assert _everything(world.ledger) == before and world.controller.links == {}


@pytest.mark.parametrize("mode, keyed", [("none", True), ("key", True), ("none", False)])
async def test_a_worker_of_another_catalogue_reaches_the_stop_and_logs_both_ids(
    node, tmp_path, monkeypatch, capsys, mode: str, keyed: bool  # noqa: F811
) -> None:
    """The real worker, which proves the node's key, or whose node never had one under ``none``: there
    its registered identity is all that is asked of it, as of any keyless link."""
    controller = await _elsewhere(node, tmp_path, monkeypatch, mode, CURRENT if keyed else None)
    if keyed:
        keys.write(node.state / keys.CURRENT_FILE, CURRENT)

    with contextlib.closing(controller.conn):
        assert _stop(controller) == []
        async with node.launching(), controller.listening() as url, node.running(url):
            await node.backoff()
        assert _stop(controller) == [("catalogue_mismatch",)]
    assert capsys.readouterr().err.count(BOTH_IDS) == 1
