"""`python -m ralphd.dist.worker join` (C.4): a new installation, a lost answer, a rotation and the way
back after a revocation through a real controller, which leave identity, bound catalogue and records
as they were; the refusals and lost links that keep every key; the token that is never an argument and
never sent to another catalogue; the one deadline of its exchange; and the starts that refuse."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from websockets.exceptions import ConnectionClosed

from ralphd.dist.controller import opening, tokens
from ralphd.dist.controller.controller import Controller
from ralphd.dist.protocol import codec, frames, transport
from ralphd.dist.protocol.clock import SystemClock
from ralphd.dist.worker import join as joining
from ralphd.dist.worker import keys
from ralphd.dist.worker import start as worker_start
from ralphd.dist.worker.records import WorkerRecords
from ralphd.testing.distfake.clock import FakeClock
from tests.component.distributed.test_dist_admin import short  # noqa: F401 - fixture
from tests.component.distributed.test_dist_enrolment import (
    issue,
    keys_of,
    nodes_of,
    register,
    served,  # noqa: F401 - fixture
    stopped,
    tokens_of,
)
from tests.component.distributed.test_dist_format_marks import installed, tree  # noqa: F401 - fixture
from tests.component.distributed.test_dist_identity import held, store
from tests.component.distributed.test_dist_opening import listening
from tests.component.distributed.test_dist_revocation import revoke
from tests.component.distributed.test_dist_worker_records import FRAME
from tests.event_wait import wait_bound

pytestmark = pytest.mark.component

REPOSITORY = Path(__file__).resolve().parents[3]
CURRENT, LEFT = keys.generate(), keys.generate()
CATALOGUE, ANOTHER, BOUND = "a" * 32, "b" * 32, "c" * 32
USAGE = worker_start.USAGE + "\n"


def point(installed, url: str) -> None:  # noqa: F811
    """The installation's configuration names `url`, with deadlines no test comes to."""
    config = codec.decode(installed.config.read_bytes())
    config.update(controller_url=url, heartbeat_interval=1000, heartbeat_deadline=3000)
    installed.config.write_bytes(codec.canonical_dumps(config))


def identity_of(installed) -> str:  # noqa: F811
    return codec.decode((installed.state / worker_start.IDENTITY_FILE).read_bytes())["identity"]


def all_but_keys(installed) -> dict[str, bytes | None]:  # noqa: F811
    """Every file of the two directories but the node's keys: identity, binding and records."""
    names = (keys.CURRENT_FILE, keys.CANDIDATE_FILE)
    return {
        path: data for path, (_, _, data) in tree(installed.state, installed.run_root).items()
        if os.path.basename(path) not in names
    }


async def join(installed, token: str, *options: str) -> int:  # noqa: F811
    """The command in this process, beside the controller of this loop."""
    file = installed.config.with_name("token")
    file.write_text(token + "\n")
    arguments = ["join", *options, str(installed.config), "--token-file", str(file)]
    return await asyncio.to_thread(worker_start.main, arguments)


def worker_said(errors: str) -> str:
    """The worker's own lines of the standard error it shares here with a controller."""
    return "".join(line for line in errors.splitlines(True) if line.startswith("worker: "))


async def command(*arguments: str, given: bytes = b"") -> tuple[int, str, str]:
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "ralphd.dist.worker", *arguments, cwd=REPOSITORY, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    output, errors = await asyncio.wait_for(process.communicate(given), wait_bound())
    return process.returncode, output.decode(), errors.decode()


def make_records(installed, catalogue: str) -> None:  # noqa: F811
    """Bound to `catalogue`, with one assignment record."""

    async def write() -> None:
        records = WorkerRecords(installed.state)
        await records.bind(catalogue, 5)
        await records.accept({**FRAME, "catalogue": catalogue})

    asyncio.run(write())


@pytest.fixture
def world(served, installed, capsys):  # noqa: F811
    """A controller, and a worker's installation that is bound to its catalogue and has a record."""
    served.controller = Controller(clock=FakeClock(), node_auth="key")
    make_records(installed, served.id)
    before = all_but_keys(installed)
    capsys.readouterr()
    yield served, installed
    assert all_but_keys(installed) == before


async def enrolled(served, installed, *options: str, token: str | None = None) -> int:  # noqa: F811
    """One `join` through the worker listener, with a new token unless one is given."""
    async with listening(served) as url:
        point(installed, url)
        return await join(installed, token or served_token(served), *options)


def served_token(served) -> str:  # noqa: F811
    return issue(served)["token"]


def as_it_stands(served, installed) -> tuple[str | None, str | None]:  # noqa: F811
    """The installation's keys, its current one being the node's on the controller."""
    current, candidate = held(installed.state)
    assert [key for key, is_current in keys_of(served) if is_current] == [current]
    assert nodes_of(served) == [("node-a", identity_of(installed), None)]
    return current, candidate


# ---- through a real controller ------------------------------------------------------------------------


@pytest.mark.parametrize("from_", ["a_file", "standard_input"])
async def test_the_command_enrols_a_new_installation(served, installed, tmp_path, from_: str) -> None:  # noqa: F811
    served.controller = Controller(clock=FakeClock(), node_auth="key")
    token = issue(served)["token"]
    async with listening(served) as url:
        point(installed, url)
        before = all_but_keys(installed)
        if from_ == "a_file":
            file = tmp_path / "token"
            file.write_text(f"{token}\n")
            done = await command("join", str(installed.config), "--token-file", str(file))
        else:
            done = await command("join", str(installed.config), given=f"{token}\n".encode())

    status, output, errors = done
    assert (status, errors) == (0, "")
    assert output == "worker: node node-a enrolled: the candidate key is now the current one\n"
    current, candidate = as_it_stands(served, installed)
    assert current is not None and candidate is None
    assert all_but_keys(installed) == before  # nothing is bound and nothing recorded by an enrolment
    assert tokens_of(served) == [("node-a", "used", current)]


def test_a_lost_answer_is_repeated_by_the_same_token(world, monkeypatch, capsys) -> None:
    served, installed = world  # noqa: F811
    token = served_token(served)
    send = opening._send

    async def lost(connection, frame_type, **fields):
        if frame_type == "enrolled":
            transport.abort(connection)
        else:
            await send(connection, frame_type, **fields)

    monkeypatch.setattr(opening, "_send", lost)
    assert asyncio.run(enrolled(served, installed, token=token)) == worker_start.EXIT_REFUSED
    said = worker_said(capsys.readouterr().err)
    assert said.startswith("worker: link_lost: ") and "every key is kept" in said and token not in said
    current, candidate = held(installed.state)
    assert current is None and candidate is not None
    assert tokens_of(served) == [("node-a", "used", candidate)]  # the controller had committed it

    monkeypatch.setattr(opening, "_send", send)
    assert asyncio.run(enrolled(served, installed, token=token)) == 0
    assert as_it_stands(served, installed) == (candidate, None)
    assert keys_of(served) == [(candidate, 1)]


@pytest.mark.parametrize("left", [None, LEFT], ids=["a_new_one", "one_left_unfinished"])
def test_a_rotation_makes_another_key_current(world, left, capsys) -> None:
    served, installed = world  # noqa: F811
    register(served, identity=identity_of(installed), key=CURRENT)
    store(installed.state, CURRENT, left)

    assert asyncio.run(enrolled(served, installed, "--rotate")) == 0

    current, candidate = as_it_stands(served, installed)
    assert candidate is None and current != CURRENT.key_id
    assert keys_of(served) == [(CURRENT.key_id, 0), (current, 1)]
    said = capsys.readouterr().out
    if left is None:
        assert said == "worker: node node-a enrolled: the candidate key is now the current one\n"
    else:
        assert current == LEFT.key_id
        assert "the rotation that was left unfinished is finished" in said


def test_without_rotate_the_current_key_is_offered_and_no_key_made(world, capsys) -> None:
    served, installed = world  # noqa: F811
    register(served, identity=identity_of(installed), key=CURRENT)
    store(installed.state, CURRENT)

    assert asyncio.run(enrolled(served, installed)) == 0

    assert as_it_stands(served, installed) == (CURRENT.key_id, None)
    assert keys_of(served) == [(CURRENT.key_id, 1)]
    assert capsys.readouterr().out == "worker: node node-a enrolled with the current key\n"


@pytest.mark.parametrize("options", [(), ("--rotate",)], ids=["plain", "rotate"])
def test_after_a_revocation_a_new_token_brings_the_node_back(world, options) -> None:
    served, installed = world  # noqa: F811
    assert asyncio.run(enrolled(served, installed)) == 0
    first, _ = as_it_stands(served, installed)
    revoke(served)

    assert asyncio.run(enrolled(served, installed, *options)) == 0

    current, candidate = as_it_stands(served, installed)
    assert candidate is None and current != first
    assert keys_of(served) == [(first, 0), (current, 1)]


# ---- what ends it with every key kept -----------------------------------------------------------------


@pytest.mark.parametrize("options", [(), ("--rotate",)], ids=["plain", "rotate"])
@pytest.mark.parametrize("reason", ["enrolment_token_revoked", "enrolment_token_used", "stopped"])
def test_another_refusal_is_named_and_keeps_every_key(world, reason: str, options, capsys) -> None:
    served, installed = world  # noqa: F811
    register(served, identity=identity_of(installed), key=CURRENT)
    token = served_token(served)
    if reason == "enrolment_token_revoked":
        served_token(served)  # a newer one
    elif reason == "enrolment_token_used":
        served.write(("UPDATE enrolment_tokens SET state = 'used', key_id = ?", (LEFT.key_id,)))
    else:
        stopped(served)
    store(installed.state, CURRENT, LEFT)

    assert asyncio.run(enrolled(served, installed, *options, token=token)) == worker_start.EXIT_REFUSED

    said = capsys.readouterr()
    assert said.out == ""
    assert worker_said(said.err) == f"worker: {reason}: the controller refused the enrolment; every key is kept\n"
    assert held(installed.state) == (CURRENT.key_id, LEFT.key_id)
    assert keys_of(served) == [(CURRENT.key_id, 1)]


@pytest.mark.parametrize("lost_at", ["no_listener", "before_the_challenge", "before_the_answer"])
def test_a_lost_link_is_named_and_keeps_every_key(world, lost_at: str, monkeypatch, capsys) -> None:
    served, installed = world  # noqa: F811
    register(served, identity=identity_of(installed), key=CURRENT)
    store(installed.state, CURRENT, LEFT)
    token = served_token(served)
    send = opening._send
    cut = {"before_the_challenge": "challenge", "before_the_answer": "enrolled"}.get(lost_at)

    async def lost(connection, frame_type, **fields):
        if frame_type == cut:
            transport.abort(connection)
        else:
            await send(connection, frame_type, **fields)

    monkeypatch.setattr(opening, "_send", lost)
    if lost_at == "no_listener":
        point(installed, "ws://127.0.0.1:1")
        status = asyncio.run(join(installed, token))
    else:
        status = asyncio.run(enrolled(served, installed, token=token))

    assert status == worker_start.EXIT_REFUSED
    said = worker_said(capsys.readouterr().err)
    assert said.startswith("worker: link_lost: ") and said.endswith("every key is kept: run join again\n")
    assert held(installed.state) == (CURRENT.key_id, LEFT.key_id)


Answer = Callable[[object], Awaitable[None]]


async def _refuse_the_key(connection) -> None:
    await transport.refuse(connection, "key_not_acceptable", clock=SystemClock(), deadline=wait_bound())


@contextlib.asynccontextmanager
async def played_controller(
    catalogue: str, answer: Answer = _refuse_the_key
) -> AsyncIterator[tuple[str, list[str], asyncio.Semaphore]]:
    """A controller that challenges for `catalogue` and answers an `enrol` with `answer`: its URL,
    every frame it received, and a permit for each connection that has ended."""
    heard: list[str] = []
    ended = asyncio.Semaphore(0)

    async def serve(connection) -> None:
        try:
            with contextlib.suppress(ConnectionClosed):
                heard.append(await connection.recv())
                asked = frames.encode_frame("challenge", catalogue=catalogue, random="ab" * 32)
                await transport.send_text(connection, asked.decode())
                heard.append(await connection.recv())
                await answer(connection)
        finally:
            ended.release()

    async with transport.listen(serve, "127.0.0.1", 0) as server:
        yield f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}", heard, ended


def enrolment_token(catalogue: str = CATALOGUE) -> str:
    return tokens.mint(catalogue, worker_start.ENROLMENT_PREFIX).token


async def test_a_key_refused_twice_is_not_replaced_again(installed, capsys) -> None:  # noqa: F811
    store(installed.state, CURRENT)
    capsys.readouterr()
    async with played_controller(CATALOGUE) as (url, heard, _):
        point(installed, url)
        assert await join(installed, enrolment_token()) == worker_start.EXIT_REFUSED

    assert capsys.readouterr().err.startswith("worker: key_not_acceptable: ")
    offered = [codec.decode(one)["public_key"] for one in heard if codec.decode(one)["type"] == "enrol"]
    current, candidate = held(installed.state)
    assert current == CURRENT.key_id and candidate is not None
    assert offered == [CURRENT.public_key, keys.read(installed.state / keys.CANDIDATE_FILE).public_key]


async def withheld(installed, variant: str) -> tuple[int, list[str], str]:  # noqa: F811
    """A `join` whose controller's catalogue is not the token's, or not the one the worker is bound
    to: its status, what the controller received and the token."""
    if variant == "another_than_the_bound_one":
        await asyncio.to_thread(make_records, installed, BOUND)
        offered = CATALOGUE
    else:
        offered = ANOTHER
    token = enrolment_token()
    async with played_controller(offered) as (url, heard, ended):
        point(installed, url)
        status = await join(installed, token)
        await asyncio.wait_for(ended.acquire(), wait_bound())  # whatever was sent has arrived
    return status, heard, token


def holds_the_token(heard: list[str], token: str) -> bool:
    secret = token.rsplit("_", 1)[1]
    return any(secret in one for one in heard)


@pytest.mark.parametrize("variant", ["another_than_the_token_s", "another_than_the_bound_one"])
async def test_no_frame_with_the_token_goes_to_another_catalogue(installed, variant: str, capsys) -> None:  # noqa: F811
    store(installed.state, CURRENT)
    capsys.readouterr()

    status, heard, token = await withheld(installed, variant)

    assert status == worker_start.EXIT_REFUSED
    assert [codec.decode(one)["type"] for one in heard] == ["join"] and not holds_the_token(heard, token)
    said = worker_said(capsys.readouterr().err)
    assert said.startswith("worker: catalogue_mismatch: ") and "the token is not sent" in said
    assert token.rsplit("_", 1)[1] not in said
    assert held(installed.state) == (CURRENT.key_id, None)


@pytest.mark.parametrize(
    "late", [("challenge",), ("enrolled",), ("challenge", "enrolled")], ids=["the_first", "the_last", "both"]
)
async def test_one_deadline_covers_the_exchange(installed, late: tuple[str, ...]) -> None:  # noqa: F811
    """Each answer that is late takes 0.6 of the heartbeat's deadline, so only both pass it."""
    clock = FakeClock()

    async def answer(connection) -> None:
        if "enrolled" in late:
            clock.advance(6)
        await transport.send_text(connection, frames.encode_frame("enrolled").decode())

    async def serve(connection) -> None:
        with contextlib.suppress(ConnectionClosed):
            await connection.recv()
            if "challenge" in late:
                clock.advance(6)
            asked = frames.encode_frame("challenge", catalogue=CATALOGUE, random="ab" * 32)
            await transport.send_text(connection, asked.decode())
            await connection.recv()
            await answer(connection)

    async with transport.listen(serve, "127.0.0.1", 0) as server:
        config = {
            "node": "node-a", "state_dir": str(installed.state), "heartbeat_deadline": 10,
            "controller_url": f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}",
        }
        enrolling = joining.enrol(
            config, identity="inst-a", bound=None, token=enrolment_token(), catalogue=CATALOGUE,
            rotate=False, context=None, clock=clock,
        )
        if len(late) == 1:
            assert await asyncio.wait_for(enrolling, wait_bound()) == "enrolled: the candidate key is now the current one"
        else:
            with pytest.raises(joining.Refused, match="handshake_timeout") as refused:
                await asyncio.wait_for(enrolling, wait_bound())
            assert refused.value.reason == "link_lost"
            assert held(installed.state)[0] is None


# ---- what it takes and what it does not ---------------------------------------------------------------

AS_AN_ARGUMENT = {
    "after_the_config": lambda config, token: [config, token],
    "for_the_config": lambda config, token: [token],
    "under_an_option": lambda config, token: [config, "--token", token],
    "for_the_file": lambda config, token: [config, "--token-file", token],
    "with_an_equals": lambda config, token: [config, f"--token-file={token}"],
    "after_rotate": lambda config, token: ["--rotate", config, token],
    "no_config": lambda config, token: ["--rotate"],
}


@pytest.mark.parametrize("form", AS_AN_ARGUMENT)
def test_a_token_given_as_an_argument_is_refused_as_usage(installed, form: str, capsys) -> None:  # noqa: F811
    token = enrolment_token()
    before = tree(installed.state, installed.run_root)
    capsys.readouterr()

    status = worker_start.main(["join", *AS_AN_ARGUMENT[form](str(installed.config), token)])

    said = capsys.readouterr()
    assert (status, said.out, said.err) == (worker_start.EXIT_BAD_CONFIG, "", USAGE)
    assert tree(installed.state, installed.run_root) == before


@pytest.mark.parametrize(
    "content",
    ["", "secret-looking", "rdc_t_" + "a" * 32 + "_" + "b" * 32 + "_" + "c" * 64, "two tokens"],
    ids=["empty", "no_token", "an_api_token", "two"],
)
def test_what_is_no_enrolment_token_is_not_used_or_shown(installed, content: str, capsys) -> None:  # noqa: F811
    if content == "two tokens":
        content = f"{enrolment_token()}\n{enrolment_token()}"
    file = installed.config.with_name("token")
    file.write_text(content)
    before = tree(installed.state, installed.run_root)
    capsys.readouterr()

    status = worker_start.main(["join", str(installed.config), "--token-file", str(file)])

    said = capsys.readouterr()
    assert (status, said.out) == (worker_start.EXIT_BAD_CONFIG, "")
    assert said.err == f"worker: {file} holds no enrolment token\n"
    assert tree(installed.state, installed.run_root) == before


def test_a_token_file_that_is_not_there_is_named(installed, capsys) -> None:  # noqa: F811
    capsys.readouterr()
    missing = installed.config.with_name("no-token")
    assert worker_start.main(["join", str(installed.config), "--token-file", str(missing)]) == 2
    assert capsys.readouterr().err.startswith("worker: the token cannot be read: ")


async def test_join_refuses_an_undrained_b1_directory_as_the_start_does(installed, capsys) -> None:  # noqa: F811
    await asyncio.to_thread(installed.as_b1, "finished", "live")
    dialled: list[object] = []

    async def serve(connection) -> None:
        dialled.append(connection)

    async with transport.listen(serve, "127.0.0.1", 0, watcher=None) as server:
        point(installed, f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}")
        before = tree(installed.state, installed.run_root)
        capsys.readouterr()

        assert await join(installed, enrolment_token()) == worker_start.EXIT_REFUSED

        said = capsys.readouterr()
        assert await asyncio.to_thread(installed.start) == worker_start.EXIT_REFUSED
        assert said.err == capsys.readouterr().err and said.err.startswith("worker: upgrade_needs_drain: ")
    assert said.out == "" and dialled == []
    assert tree(installed.state, installed.run_root) == before


def test_join_beside_a_worker_is_worker_locked(installed, capsys) -> None:  # noqa: F811
    capsys.readouterr()
    with worker_start.sole_worker(str(installed.state)):
        assert asyncio.run(join(installed, enrolment_token())) == worker_start.EXIT_REFUSED
    assert capsys.readouterr().err.startswith("worker: worker_locked: ")
    assert held(installed.state) == (None, None)
