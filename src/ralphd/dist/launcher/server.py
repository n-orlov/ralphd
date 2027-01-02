"""The launcher's Unix socket and its configuration (PRD Decision 2, P.5).

The server also has the launcher look at its children every `POLL_SECONDS`, so an engine is matched,
timed out and reaped with no request.

The configuration is one JSON object: ``socket`` and ``run_root`` (absolute paths),
``engine_command`` (the argument list an engine is started with, before its launch argument) and
``launch_timeout`` (whole seconds). The socket is mode ``0600``; each line a client sends is one
request of `ralphd.dist.protocol.launcher_wire`, with its version, and gets one line back; a numbered
request that is not the current one of its assignment gets none, and the connection goes on.

The directory of the socket, the run root and its authority directory (``ralphd.dist.protocol.authority_dir``)
are this user's alone: a start refuses one that is open
to group or others, or another user's, before it opens anything (``ralphd.dist.protocol.private``).
"""

from __future__ import annotations

import asyncio
import functools
import os
import sys
from typing import Any

from ralphd.dist.launcher.launcher import POLL_SECONDS, Launcher, LauncherRefused
from ralphd.dist.protocol import codec, launcher_wire, private, upgrade
from ralphd.dist.protocol.authority_dir import AUTHORITY_DIR
from ralphd.dist.protocol.clock import SystemClock
from ralphd.dist.protocol.frames import array_of

EXIT_REFUSED = 1
EXIT_BAD_CONFIG = 2

CONFIG_FIELDS: dict[str, codec.Field] = {
    "socket": codec.STR,
    "run_root": codec.STR,
    "engine_command": array_of(codec.STR),
    "launch_timeout": codec.POS,
}


class BadConfig(Exception):
    """The configuration cannot be used."""


def load_config(path: str) -> dict[str, Any]:
    try:
        with open(path, "rb") as handle:
            config = codec.decode_object(handle.read(), CONFIG_FIELDS)
    except (OSError, codec.CodecError) as exc:
        raise BadConfig(str(exc)) from None
    for name in ("socket", "run_root"):
        if not os.path.isabs(config[name]) or "\0" in config[name]:
            raise BadConfig(f"{name} is an absolute path")
    command = config["engine_command"]
    if not command or any("\0" in part for part in command):
        raise BadConfig("engine_command is a list of arguments, the program first")
    return config


def check_directories(config: dict[str, Any]) -> None:
    """Refuse a directory of the socket, a run root or its authority directory that is not this user's
    alone."""
    authority = os.path.join(config["run_root"], AUTHORITY_DIR)
    why = private.problem((os.path.dirname(config["socket"]), config["run_root"], authority))
    if why is not None:
        raise LauncherRefused(private.NOT_PRIVATE, why)


async def _connection(
    launcher: Launcher, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    try:
        while line := await reader.readline():
            if not line.endswith(b"\n"):  # cut off: not a request
                break
            try:
                request = codec.canonical_dumps(launcher_wire.message_of(line))
            except codec.CodecError:
                reply = {"ok": False, "reason": "bad_request"}
            else:
                reply = launcher.handle(request)
                if reply is None:
                    continue
            writer.write(launcher_wire.line_of(reply))
            await writer.drain()
    except ConnectionError:
        pass
    finally:
        writer.close()


async def serve(launcher: Launcher, socket_path: str) -> asyncio.Server:
    """Serve an open launcher's requests on the Unix socket at `socket_path`."""
    server = await asyncio.start_unix_server(
        functools.partial(_connection, launcher),
        path=socket_path,
        limit=sys.maxsize,  # a payload too long to start an engine with is answered, not cut off
        start_serving=False,
    )
    os.chmod(socket_path, 0o600)  # before the socket listens
    await server.start_serving()
    return server


async def _poll_forever(launcher: Launcher) -> None:
    while True:
        await launcher.clock.sleep(POLL_SECONDS)
        launcher.poll()


async def serve_forever(launcher: Launcher, socket_path: str) -> None:
    """Serve an open launcher's requests and look at its children until cancelled."""
    server = await serve(launcher, socket_path)
    async with server:
        await asyncio.gather(server.serve_forever(), _poll_forever(launcher))


def main(argv: list[str], *, format_mark: int = upgrade.FORMAT) -> int:
    """`format_mark` is the format of the run root's mark that the launcher is of."""
    if len(argv) != 1:
        print("usage: python -m ralphd.dist.launcher <config>", file=sys.stderr)
        return EXIT_BAD_CONFIG
    try:
        config = load_config(argv[0])
    except BadConfig as exc:
        print(f"launcher: bad config: {exc}", file=sys.stderr)
        return EXIT_BAD_CONFIG
    launcher = Launcher(
        run_root=config["run_root"],
        engine_command=config["engine_command"],
        launch_timeout=config["launch_timeout"],
        clock=SystemClock(),
        format_mark=format_mark,
    )
    try:
        check_directories(config)
        launcher.open()
    except (LauncherRefused, OSError) as exc:  # OSError: the run root could not be reconciled
        print(f"launcher: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    asyncio.run(serve_forever(launcher, config["socket"]))
    return 0
