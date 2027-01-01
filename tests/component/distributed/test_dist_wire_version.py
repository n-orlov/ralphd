"""B.5: the launcher's wire says its version, 3, in every request and answer.

b1's wire is this one without it: its launcher is `Launcher.handle` over the socket, which takes no
``version`` and says none, and its requests are this wire's requests without one. With either beside a
process of this version nothing starts, shown with a real start request between fitting ones.
"""

from __future__ import annotations

import asyncio
import contextlib
import tempfile
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.launcher.launcher import state_path
from ralphd.dist.launcher.server import serve
from ralphd.dist.protocol import codec, launcher_wire
from ralphd.dist.worker.launch import Launches
from ralphd.dist.worker.launcher_client import LauncherClient
from ralphd.testing.distfake import manifests
from tests.component.distributed.test_dist_launcher import Spawns, open_launcher, provision, start
from tests.component.distributed.test_dist_worker_start import Node, controller  # noqa: F401 - fixture
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component


@pytest.fixture
def short_dir():
    with tempfile.TemporaryDirectory(prefix="wv-") as directory:
        yield Path(directory)


def b1s_launcher(launcher, heard: list, *, lenient: bool = False):
    """The socket of b1's launcher over `launcher`. A `lenient` one does not mind a request's version
    and still says none: it would start what it is asked to."""

    async def answer(reader, writer) -> None:
        while line := await reader.readline():
            request = codec.decode(line)
            heard.append(request["verb"])
            if lenient:
                request.pop("version", None)
            writer.write(codec.canonical_dumps(launcher.handle(codec.canonical_dumps(request))) + b"\n")
            await writer.drain()
        writer.close()

    return answer


async def exchange(path: Path, *lines: bytes) -> list[dict]:
    reader, writer = await asyncio.open_unix_connection(str(path))
    try:
        writer.write(b"".join(lines))
        await writer.drain()
        return [codec.decode(await asyncio.wait_for(reader.readline(), wait_bound())) for _ in lines]
    finally:
        writer.close()


def b1s_line(request: dict) -> bytes:
    return codec.canonical_dumps(request) + b"\n"


def another_versions_line(version):
    return lambda request: codec.canonical_dumps({**request, "version": version}) + b"\n"


@pytest.mark.parametrize(
    "line", [b1s_line, *(another_versions_line(v) for v in (2, 4, "3", True, None))],
    ids=["b1s", "2", "4", "a-string", "true", "null"],
)
async def test_requests_of_another_wire_start_nothing_at_a_new_launcher(line, short_dir) -> None:
    root, socket = short_dir / "runs", short_dir / "s"
    provision(root)
    spawns = Spawns(root)
    launcher = open_launcher(root, spawn=spawns)
    server = await serve(launcher, str(socket))
    refused = {"ok": False, "reason": "bad_request", "version": 3}
    second = start(run="run-2", assignment="a-2")
    theirs = {"run": "run-2", "assignment": "a-2"}
    try:
        [first] = await exchange(socket, launcher_wire.line_of(start()))
        assert (first["state"], first["version"], len(spawns.argvs)) == ("starting", 3, 1)

        answers = await exchange(socket, *map(line, (
            {"verb": "root", "device": "1", "inode": "2", "marker": "install-1"}, second,
            {"verb": "query", **theirs},
            {"verb": "cancel", **theirs, "epoch": 1, "command": "c-1"},
            {"verb": "stop", **theirs, "epoch": 1, "command": "c-2"},
        )))

        assert answers == [refused] * 5
        assert len(spawns.argvs) == 1 and not Path(state_path(root, "a-2")).exists()
        assert list((root / ".launcher" / "effects").iterdir()) == []

        # the same request of this wire starts
        [again] = await exchange(socket, launcher_wire.line_of(second))
        assert (again["state"], len(spawns.argvs)) == ("starting", 2)
    finally:
        server.close()
        launcher.close()


@pytest.mark.parametrize("lenient", [False, True], ids=["as-b1", "one-that-would-start"])
async def test_the_start_of_a_new_worker_reaches_no_launcher_of_b1(
        lenient: bool, short_dir, launch_grants) -> None:
    """The worker's own start request (`Launches`), over its own client: a fitting launcher takes the
    first, b1's is sent none, and the fitting one takes the same again."""
    (short_dir / "w").mkdir()
    node = Node(short_dir / "w", short_dir)
    await node.take_assignments()
    spawns = Spawns(node.run_root)
    node.launcher.close()
    launcher = open_launcher(node.run_root, spawn=spawns)
    first, second = (manifests.assignment_frame(n)["assignment"] for n in (1, 2))
    client = LauncherClient(socket_path=node.socket, run_root=node.run_root, identity=node.identity)
    launches = Launches(store=node.records, request=client.request, clock=node.clock, delay=lambda n: 1)
    heard: list = []

    @contextlib.asynccontextmanager
    async def served(server):
        async with server:
            try:
                yield
            finally:  # the server's end waits for every connection to close
                await client.close()

    try:
        async with served(await serve(launcher, str(node.socket))):
            launch_grants(launches, first)
            assert await launches.start_pending()
        assert len(spawns.argvs) == 1

        theirs = b1s_launcher(launcher, heard, lenient=lenient)
        async with served(await asyncio.start_unix_server(theirs, str(node.socket))):
            launch_grants(launches, second)
            assert not await launches.start_pending()
            with pytest.raises(codec.CodecError):
                await client.bind()
        assert heard == ["root", "root"], "something was sent past the answer without a version"
        assert len(spawns.argvs) == 1 and not Path(state_path(node.run_root, second)).exists()

        async with served(await serve(launcher, str(node.socket))):
            assert await launches.start_pending()
        assert len(spawns.argvs) == 2 and Path(state_path(node.run_root, second)).exists()
    finally:
        launcher.close()


async def test_a_new_worker_over_b1s_launcher_says_a_failed_scan(short_dir, controller) -> None:  # noqa: F811
    (short_dir / "w").mkdir()
    node = Node(short_dir / "w", short_dir)
    await node.take_assignments()
    heard: list = []
    try:
        server = await asyncio.start_unix_server(b1s_launcher(node.launcher, heard), str(node.socket))
        async with server, controller.listening() as url, node.running(url):
            await wait_for_event_async(lambda: controller.hellos or None, what="the hello")
        hello = controller.hellos[0]
        assert (hello["scan"], hello["entries"]) == ("failed", [])
        assert set(heard) == {"root"} and not controller.eligible()
    finally:
        node.launcher.close()


@pytest.mark.parametrize("version", [None, 2, 4, "3", True], ids=["none", "2", "4", "a-string", "true"])
@pytest.mark.parametrize("answer", ["to-root", "to-a-request"])
async def test_the_worker_takes_no_answer_of_another_version(answer: str, version, short_dir) -> None:
    """Each answer says the version, not the first of a connection alone."""
    (short_dir / "w").mkdir()
    node = Node(short_dir / "w", short_dir)
    node.launcher.close()
    heard: list = []

    async def launcher(reader, writer) -> None:
        while line := await reader.readline():
            request = launcher_wire.message_of(line)
            heard.append(request["verb"])
            if request["verb"] == "root":
                reply = {"ok": True, **{name: request[name] for name in ("device", "inode", "marker")}}
            else:
                reply = {"ok": True, "state": "starting", "reason": None}
            if (request["verb"] == "root") == (answer == "to-root"):
                said = {} if version is None else {"version": version}
                writer.write(codec.canonical_dumps({**reply, **said}) + b"\n")
            else:
                writer.write(launcher_wire.line_of(reply))
        writer.close()

    async with await asyncio.start_unix_server(launcher, str(node.socket)):
        client = LauncherClient(socket_path=node.socket, run_root=node.run_root, identity=node.identity)
        try:
            with pytest.raises(codec.CodecError):
                await asyncio.wait_for(client.request(start()), wait_bound())
        finally:
            await client.close()

    assert heard == (["root"] if answer == "to-root" else ["root", "start"])
