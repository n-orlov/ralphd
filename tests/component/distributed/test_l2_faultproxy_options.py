"""The fault proxy's two options: the address its route ports listen on, and a route that holds an
EOF or connection error while its mode is ``stall`` or ``blackhole``."""
from __future__ import annotations

import asyncio
import json
import os
import socket
import struct
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from ralphd.testing.l2 import faultproxy
from tests.event_wait import scaled, wait_bound, wait_for_event, wait_for_event_async

pytestmark = pytest.mark.component

LOOPBACK = "127.0.0.1"
OTHER = "127.0.0.2"                    # a second loopback address: nothing leaves the machine
SIDES = ("client", "target")
ENDINGS = ("eof", "reset")


# ---- the route-listen address -------------------------------------------------------------------
def reachable(address: str, port: int) -> bool:
    try:
        with socket.create_connection((address, port), timeout=scaled(5)):
            return True
    except ConnectionRefusedError:
        return False


def listening_on(pid: int, port: int) -> set[str]:
    """The IPv4 addresses on which process `pid` itself listens at `port`. Another process may hold
    the same port number on another loopback address, so a connection there proves nothing."""
    held = set()
    for entry in Path(f"/proc/{pid}/fd").iterdir():
        try:
            held.add(os.readlink(entry))
        except FileNotFoundError:
            pass  # closed meanwhile
    found = set()
    for line in Path("/proc/net/tcp").read_text().splitlines()[1:]:
        fields = line.split()
        address, at = fields[1].split(":")
        if fields[3] == "0A" and int(at, 16) == port and f"socket:[{fields[9]}]" in held:
            found.add(socket.inet_ntoa(struct.pack("=I", int(address, 16))))
    return found


@pytest.mark.parametrize("flags, listens", [
    ([], LOOPBACK),
    (["--route-listen", OTHER], OTHER),
], ids=["default", "route-listen"])
def test_serve_listens_for_routes_on_the_address_and_for_control_on_loopback(
        tmp_path, flags, listens):
    ready = tmp_path / "ready.json"
    child = subprocess.Popen([sys.executable, "-m", faultproxy.__name__, "serve",
                              "--control-port", "0", "--ready-file", str(ready), *flags])
    try:
        def control_port():
            assert child.poll() is None, "the proxy exited"
            text = Path(ready).read_text() if ready.exists() else ""
            return json.loads(text)["control_port"] if text.endswith("}") else None

        control = wait_for_event(control_port, what="the proxy's ready file")
        answer = faultproxy.ctl(control, "route", "r", f"{LOOPBACK}:9", timeout=scaled(10))
        route = int(answer.removeprefix("ok "))
        assert reachable(listens, route) and listening_on(child.pid, route) == {listens}
        assert reachable(LOOPBACK, control) and listening_on(child.pid, control) == {LOOPBACK}
    finally:
        child.kill()
        child.wait()


def test_a_route_holds_ends_only_when_its_command_says_so():
    async def scenario():
        router = faultproxy.Router()
        try:
            assert (await router.command(f"route plain {LOOPBACK}:9")).startswith("ok ")
            assert (await router.command(f"route held {LOOPBACK}:9 hold-ends")).startswith("ok ")
            assert (await router.command(f"route bad {LOOPBACK}:9 hold")).startswith("error ")
            return {name: route.hold_ends for name, route in router.routes.items()}
        finally:
            await router.close()

    assert asyncio.run(scenario()) == {"plain": False, "held": True}


# ---- one link through one route, watched from inside the proxy ----------------------------------
async def until(check, what: str):
    await wait_for_event_async(lambda: check() or None, what=what)


async def read_to_end(reader) -> bytes:
    return await asyncio.wait_for(reader.read(), wait_bound())


class Pipe:
    """One direction inside the proxy: the source it reads, the output it writes, what it has read."""

    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer
        self.got: list[bytes] = []
        self.task: asyncio.Task | None = None

    async def read(self, size: int) -> bytes:
        data = await self.reader.read(size)
        self.got.append(data)
        return data

    @property
    def done(self) -> bool:
        return self.task is not None and self.task.done()

    @property
    def end_arrived(self) -> bool:
        return self.reader.at_eof() or self.reader.exception() is not None


class Rig:
    """A route to a target on this loop. ``holding`` is the proxy's tasks that reached the end of a
    source and asked whether to act on it."""

    def __init__(self, hold_ends: bool):
        self.hold_ends = hold_ends
        self.pipes: list[Pipe] = []              # [0] reads the client, [1] reads the target
        self.holding: set = set()
        self.ends: dict = {}                     # side -> (reader, writer) of the test's own end
        self.accepted: asyncio.Queue = asyncio.Queue()

    async def open(self, target_port: int | None = None) -> None:
        self.router = faultproxy.Router()
        self.target = await asyncio.start_server(
            lambda r, w: self.accepted.put_nowait((r, w)), LOOPBACK, 0)
        port = target_port or self.target.sockets[0].getsockname()[1]
        route = self.route = await self.router.add("r", LOOPBACK, port, hold_ends=self.hold_ends)
        pipe, hold_end = route._pipe, route._hold_end

        def watched_pipe(reader, writer):
            seen = Pipe(reader, writer)
            self.pipes.append(seen)

            async def run():
                seen.task = asyncio.current_task()
                await pipe(seen, writer)

            return run()

        async def watched_hold_end():
            self.holding.add(asyncio.current_task())
            await hold_end()

        route._pipe, route._hold_end = watched_pipe, watched_hold_end

    async def dial(self) -> None:
        self.ends["client"] = await asyncio.open_connection(LOOPBACK, self.route.port)

    async def connect(self) -> None:
        """A client through the route, with a round trip done so both directions are running."""
        await self.dial()
        self.ends["target"] = await asyncio.wait_for(self.accepted.get(), wait_bound())
        for side, other in (SIDES, SIDES[::-1]):
            self.ends[side][1].write(b"a")
            assert await asyncio.wait_for(self.ends[other][0].readexactly(1), wait_bound()) == b"a"

    def pipe(self, side: str) -> Pipe:
        return self.pipes[SIDES.index(side)]

    def finish(self, side: str, ending: str) -> None:
        writer = self.ends[side][1]
        if ending == "eof":
            writer.write_eof()
        else:                                    # linger 0: the close sends RST, not FIN
            writer.get_extra_info("socket").setsockopt(
                socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            writer.transport.abort()

    async def close(self) -> None:
        for _, writer in self.ends.values():
            writer.close()
        await self.router.close()
        self.target.close()


@asynccontextmanager
async def rig(hold_ends: bool, target_port: int | None = None):
    r = Rig(hold_ends)
    await r.open(target_port)
    try:
        yield r
    finally:
        await r.close()


async def end_behind(r: Rig, side: str, ending: str, mode: str, first_byte: bool) -> None:
    """Under ``mode``, end ``side``'s source, behind a byte the proxy has already taken if asked,
    and return once the proxy has seen as much of that end as it is going to."""
    r.route.set_mode(mode)
    pipe = r.pipe(side)
    if first_byte:
        r.ends[side][1].write(b"x")
        await until(lambda: b"x" in pipe.got, "the proxy to take the byte")
    r.finish(side, ending)
    if mode == "stall" and first_byte:           # the pipe waits with the byte, short of the end
        await until(lambda: pipe.end_arrived, "the end to reach the proxy")
    elif r.hold_ends:
        await until(lambda: pipe.task in r.holding, "the pipe to meet the end")


def other(side: str) -> str:
    return SIDES[1 - SIDES.index(side)]


# ---- the option on ------------------------------------------------------------------------------
@pytest.mark.parametrize("first_byte", [False, True], ids=["before-a-byte", "behind-a-byte"])
@pytest.mark.parametrize("ending", ENDINGS)
@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("mode", faultproxy.HELD_MODES)
def test_a_held_route_neither_forwards_nor_acts_on_an_end_until_the_mode_changes(
        mode, side, ending, first_byte):
    async def scenario():
        async with rig(hold_ends=True) as r:
            await r.connect()
            await end_behind(r, side, ending, mode, first_byte)
            pipe = r.pipe(side)
            assert not pipe.done and not pipe.writer.is_closing()
            assert not r.ends[other(side)][0].at_eof()
            r.route.set_mode("pass")
            # A stall delivers what it held, then the end; leaving a blackhole cuts the link.
            expected = b"x" if first_byte and mode == "stall" else b""
            assert await read_to_end(r.ends[other(side)][0]) == expected
            await until(lambda: pipe.done, "the pipe to act on the end")

    asyncio.run(scenario())


@pytest.mark.parametrize("ending", ENDINGS)
def test_a_held_route_holds_both_directions_of_a_blackhole(ending):
    """Both sources ended is what makes an unheld blackhole close both outputs."""
    async def scenario():
        async with rig(hold_ends=True) as r:
            await r.connect()
            await end_behind(r, "client", "eof", "blackhole", False)
            await end_behind(r, "target", ending, "blackhole", False)
            assert not any(p.done for p in r.pipes)
            assert not r.pipe("target").writer.is_closing()      # the client's side of the link
            assert len(r.route.conns) == 2
            r.route.set_mode("pass")
            await until(lambda: all(p.done for p in r.pipes), "both pipes to act")

    asyncio.run(scenario())


@pytest.mark.parametrize("released_by", ["pass", "drop"])
def test_an_end_stays_held_from_one_held_mode_to_the_other(released_by):
    async def scenario():
        async with rig(hold_ends=True) as r:
            await r.connect()
            await end_behind(r, "client", "eof", "stall", False)
            r.route.set_mode("blackhole")
            await asyncio.sleep(0)               # the woken pipe looks at the mode again
            pipe = r.pipe("client")
            assert not pipe.done and not pipe.writer.is_closing()
            r.route.set_mode(released_by)
            assert await read_to_end(r.ends["target"][0]) == b""

    asyncio.run(scenario())


@pytest.mark.parametrize("ending", ENDINGS)
def test_a_held_route_holds_an_end_in_a_blackhole_from_the_connect_on(ending):
    async def scenario():
        async with rig(hold_ends=True) as r:
            r.route.set_mode("blackhole")
            await r.dial()
            await until(lambda: r.route.conns, "the proxy to accept")
            proxy_side = next(iter(r.route.conns))
            r.ends["client"][1].write(b"swallowed")
            r.finish("client", ending)
            await until(lambda: r.holding, "the handler to meet the end")
            assert not any(task.done() for task in r.holding)
            assert r.route.conns == {proxy_side}
            if ending == "eof":                  # a reset source is closed by asyncio itself
                assert not proxy_side.is_closing()
            assert r.accepted.empty() and not r.pipes
            r.route.set_mode("pass")
            await until(lambda: all(task.done() for task in r.holding), "the handler to finish")
            assert proxy_side.is_closing()

    asyncio.run(scenario())


def refused_port() -> socket.socket:
    """A socket bound to a port and never listening: a connect to that port is refused, and no other
    process can take the port while the socket is open. The caller closes it."""
    s = socket.socket()
    s.bind((LOOPBACK, 0))
    return s


def test_a_held_route_holds_a_refused_connection_to_the_target_while_stalled():
    async def scenario(target_port: int):
        async with rig(hold_ends=True, target_port=target_port) as r:
            r.route.set_mode("stall")
            await r.dial()
            await until(lambda: r.holding, "the handler to meet the refusal")
            assert not any(task.done() for task in r.holding)
            assert not next(iter(r.route.conns)).is_closing()
            r.route.set_mode("pass")
            assert await read_to_end(r.ends["client"][0]) == b""

    with refused_port() as held:
        asyncio.run(scenario(held.getsockname()[1]))


# ---- the option off: as before ------------------------------------------------------------------
@pytest.mark.parametrize("ending", ENDINGS)
@pytest.mark.parametrize("side", SIDES)
def test_an_unheld_stall_closes_the_other_output_on_an_end_before_a_held_byte(side, ending):
    async def scenario():
        async with rig(hold_ends=False) as r:
            await r.connect()
            await end_behind(r, side, ending, "stall", False)
            assert await read_to_end(r.ends[other(side)][0]) == b""
            assert r.route.mode == "stall"

    asyncio.run(scenario())


@pytest.mark.parametrize("ending", ENDINGS)
@pytest.mark.parametrize("side", SIDES)
def test_an_unheld_stall_keeps_an_end_behind_a_held_byte_waiting(side, ending):
    async def scenario():
        async with rig(hold_ends=False) as r:
            await r.connect()
            await end_behind(r, side, ending, "stall", True)
            pipe = r.pipe(side)
            assert not pipe.done and not pipe.writer.is_closing()
            r.route.set_mode("pass")
            assert await read_to_end(r.ends[other(side)][0]) == b"x"

    asyncio.run(scenario())


@pytest.mark.parametrize("ending", ENDINGS)
@pytest.mark.parametrize("side", SIDES)
def test_an_unheld_blackhole_closes_both_outputs_once_both_directions_end(side, ending):
    async def scenario():
        async with rig(hold_ends=False) as r:
            await r.connect()
            await end_behind(r, side, ending, "blackhole", False)
            await until(lambda: r.pipe(side).done, "the ended direction to finish")
            assert not r.pipe(side).writer.is_closing()      # nothing is forwarded yet
            r.finish(other(side), "eof")
            await until(lambda: all(p.done for p in r.pipes) and not r.route.conns, "the close")
            assert all(p.writer.is_closing() for p in r.pipes)
            assert r.route.mode == "blackhole"

    asyncio.run(scenario())


@pytest.mark.parametrize("ending", ENDINGS)
def test_an_unheld_blackhole_from_the_connect_on_closes_on_an_end(ending):
    async def scenario():
        async with rig(hold_ends=False) as r:
            r.route.set_mode("blackhole")
            await r.dial()
            await until(lambda: r.route.conns, "the proxy to accept")
            proxy_side = next(iter(r.route.conns))
            r.finish("client", ending)
            await until(lambda: not r.route.conns, "the handler to finish")
            assert proxy_side.is_closing() and r.route.mode == "blackhole"

    asyncio.run(scenario())
