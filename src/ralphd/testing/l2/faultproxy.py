"""A TCP fault proxy with one named route per scenario (stdlib only: it also runs in the cli image).

A route is a listening port that forwards to one target. Every route has its own mode, so a fault
set on a scenario's route reaches only the traffic that scenario sends through it. Modes:

  pass       forward both directions
  drop       sever: close every open connection of the route now, and new ones on accept
  stall      keep connections open but forward nothing. Bytes already read are held and
             delivered when the mode returns to ``pass``
  blackhole  keep connections open, swallow every byte in both directions, never send FIN or RST

A route added with ``hold-ends`` also holds an EOF or connection error from either side while the
mode is ``stall`` or ``blackhole``: it is neither forwarded nor acted on until the mode changes to
one of the other two.

Route ports listen on loopback unless ``serve --route-listen ADDRESS`` names another address. The
control port takes one line per command and answers one line (loopback only)::

    route NAME HOST:PORT [hold-ends]
                              add a route, answer ``ok <listen port>``
    mode NAME MODE            set a route's mode, answer ``ok <mode>``
    routes                    answer the routes as JSON ({name: {port, mode, target}})

``python faultproxy.py serve`` runs it as a process (the harness starts it once per stack, in the
cli container), and ``python faultproxy.py ctl PORT <command...>`` sends one command.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import socket
import sys
from dataclasses import dataclass, field

MODES = ("pass", "drop", "stall", "blackhole")
HELD_MODES = ("stall", "blackhole")
LOOPBACK = "127.0.0.1"


@dataclass
class Route:
    name: str
    target_host: str
    target_port: int
    mode: str = "pass"
    hold_ends: bool = False
    port: int = 0
    conns: set = field(default_factory=set)
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    server: asyncio.AbstractServer | None = None

    def set_mode(self, mode: str) -> None:
        if mode not in MODES:
            raise ValueError(f"unknown mode {mode!r}")
        was, self.mode = self.mode, mode
        # Bytes a black hole swallowed are gone for good, unlike packet loss, which TCP
        # retransmits, so ending the outage cuts the connections instead of resuming mid-stream.
        if mode == "drop" or (was == "blackhole" and mode != "blackhole"):
            for w in list(self.conns):
                w.close()
            self.conns.clear()
        self.changed.set()
        self.changed = asyncio.Event()

    async def _hold_end(self) -> None:
        """Returns once an EOF or error just met may be acted on: at once without ``hold_ends``."""
        while self.hold_ends and self.mode in HELD_MODES:
            await self.changed.wait()

    async def _pipe(self, reader, writer) -> None:
        try:
            try:
                while data := await reader.read(65536):
                    while self.mode == "stall":
                        await self.changed.wait()
                    if self.mode == "drop":
                        break
                    if self.mode == "blackhole":
                        continue
                    writer.write(data)
                    await writer.drain()
            except (ConnectionError, OSError):
                pass
            await self._hold_end()
        finally:
            if self.mode != "blackhole":
                writer.close()

    async def handle(self, creader, cwriter) -> None:
        if self.mode == "drop":
            cwriter.close()
            return
        self.conns.add(cwriter)
        uwriter = None
        try:
            if self.mode == "blackhole":
                try:
                    while await creader.read(65536):
                        pass
                except (ConnectionError, OSError):
                    pass
                await self._hold_end()
                return
            try:
                ureader, uwriter = await asyncio.open_connection(self.target_host,
                                                                 self.target_port)
            except (ConnectionError, OSError):
                await self._hold_end()
                raise
            self.conns.add(uwriter)
            await asyncio.gather(self._pipe(creader, uwriter), self._pipe(ureader, cwriter))
        except (ConnectionError, OSError):
            pass
        finally:
            for w in (cwriter, uwriter):
                if w is not None:
                    self.conns.discard(w)
                    w.close()


class Router:
    """The routes of one proxy process, and the control protocol over them."""

    def __init__(self, host: str = LOOPBACK):
        self.host = host
        self.routes: dict[str, Route] = {}

    async def add(self, name: str, target_host: str, target_port: int,
                  hold_ends: bool = False) -> Route:
        if name in self.routes:
            raise ValueError(f"route {name!r} exists")
        route = Route(name, target_host, target_port, hold_ends=hold_ends)
        route.server = await asyncio.start_server(route.handle, self.host, 0)
        route.port = route.server.sockets[0].getsockname()[1]
        self.routes[name] = route
        return route

    def set_mode(self, name: str, mode: str) -> Route:
        if name not in self.routes:
            raise ValueError(f"no route {name!r}")
        route = self.routes[name]
        route.set_mode(mode)
        return route

    def listing(self) -> dict:
        return {n: {"port": r.port, "mode": r.mode, "target": f"{r.target_host}:{r.target_port}"}
                for n, r in self.routes.items()}

    async def command(self, line: str) -> str:
        words = line.split()
        try:
            if words[:1] == ["route"] and len(words) >= 3 and words[3:] in ([], ["hold-ends"]):
                host, _, port = words[2].rpartition(":")
                route = await self.add(words[1], host, int(port), hold_ends=bool(words[3:]))
                return f"ok {route.port}"
            if words[:1] == ["mode"] and len(words) == 3:
                return f"ok {self.set_mode(words[1], words[2]).mode}"
            if words[:1] == ["routes"] and len(words) == 1:
                return json.dumps(self.listing())
        except (ValueError, OSError) as exc:
            return f"error {exc}"
        return f"error unknown command {line!r}"

    async def control(self, reader, writer) -> None:
        try:
            while line := await reader.readline():
                writer.write((await self.command(line.decode().strip()) + "\n").encode())
                await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            writer.close()

    async def close(self) -> None:
        for route in self.routes.values():
            route.set_mode("drop")          # also wakes whatever a stall or a held end has waiting
            if route.server:
                route.server.close()
        self.routes.clear()


async def serve(control_port: int, ready_file: str | None = None,
                route_listen: str = LOOPBACK) -> None:
    router = Router(route_listen)
    ctl = await asyncio.start_server(router.control, LOOPBACK, control_port)
    if ready_file:
        with open(ready_file, "w") as fh:
            json.dump({"control_port": ctl.sockets[0].getsockname()[1]}, fh)
    await asyncio.Event().wait()


def ctl(port: int, *words: str, timeout: float = 10.0) -> str:
    with socket.create_connection((LOOPBACK, port), timeout=timeout) as s:
        s.sendall((" ".join(words) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
    return buf.decode().strip()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--control-port", type=int, required=True)
    s.add_argument("--ready-file")
    s.add_argument("--route-listen", default=LOOPBACK, metavar="ADDRESS",
                   help="the address route ports listen on; the control port stays on loopback")
    c = sub.add_parser("ctl")
    c.add_argument("port", type=int)
    c.add_argument("words", nargs="+")
    a = ap.parse_args(argv)
    if a.cmd == "serve":
        asyncio.run(serve(a.control_port, a.ready_file, a.route_listen))
        return 0
    out = ctl(a.port, *a.words)
    print(out)
    return 0 if out.startswith(("ok", "{")) else 1


if __name__ == "__main__":
    sys.exit(main())
