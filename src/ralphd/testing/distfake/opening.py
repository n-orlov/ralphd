"""The opening of a version 2 link, for a test that plays one of its ends (PRD C.2, C.6).

a1's scenarios begin a connection with its `hello`. `say_hello` puts before it the opening that the
`hello` calls for, so that each keeps its stimulus: the `connect` of the name and identity it says
and, for a node with a `key`, the `proof`. `answer` is the other end, for a test that plays the
controller of a worker without a key, and `Dialer` a connection handed to the link server itself.

`enrol` is the worker's end of an enrolment.

A refused opening is the connection's close, which is left for the caller to read, and the `hello` is
then not sent. It imports nothing of the controller or the worker: a `key` is anything that signs as
the worker's does.
"""

from __future__ import annotations

from typing import Any

from websockets.exceptions import ConnectionClosed

from ralphd.dist.protocol import codec, frames
from ralphd.testing.distfake.manifests import CATALOGUE


def _fields(message: object) -> dict[str, Any]:
    if not isinstance(message, str):
        return {}
    try:
        value = codec.decode(message)
    except codec.CodecError:
        return {}
    return value if isinstance(value, dict) else {}


def connect(name: str, identity: str, *, key: Any = None, frame_type: str = "connect") -> str:
    """The text of stage 1."""
    return frames.encode_frame(
        frame_type, version=frames.PROTOCOL_VERSION, name=name, identity=identity,
        key=None if key is None else key.key_id,
    ).decode()


def proof(challenge: str, stage1: str, key: Any) -> str:
    """The `proof` that answers `challenge`, for the stage 1 text `stage1`."""
    asked = frames.decode_frame(challenge, sender=frames.CONTROLLER)
    signature = key.sign_proof(
        version=frames.PROTOCOL_VERSION, catalogue=asked["catalogue"], random=asked["random"], stage1=stage1
    )
    return frames.encode_frame("proof", signature=signature).decode()


async def open_link(connection: Any, name: str, identity: str, *, key: Any = None) -> bool:
    """Take the worker's end of `connection` to where its `hello` is due; whether it got there."""
    stage1 = connect(name, identity, key=key)
    try:
        await connection.send(stage1, text=True)
        answer = await connection.recv()
        if _fields(answer).get("type") == "challenge":
            await connection.send(proof(answer, stage1, key), text=True)
            answer = await connection.recv()
    except ConnectionClosed:
        return False
    frames.decode_frame(answer, sender=frames.CONTROLLER)
    assert _fields(answer)["type"] == "proceed", answer
    return True


def _announced(message: object) -> tuple[str, str] | None:
    """The name and identity of a `hello` this version's opening can lead to, else ``None``."""
    hello = _fields(message)
    if hello.get("type") != "hello" or hello.get("version") != frames.PROTOCOL_VERSION:
        return None
    name, identity = hello.get("name"), hello.get("identity")
    return (name, identity) if isinstance(name, str) and isinstance(identity, str) else None


async def say_hello(connection: Any, message: str | bytes, *, key: Any = None) -> None:
    """Send `message` as the first thing after the opening it calls for. What is no `hello` of this
    version calls for none and is the connection's first frame."""
    if (announced := _announced(message)) is not None and not await open_link(connection, *announced, key=key):
        return
    try:
        await connection.send(message, text=isinstance(message, str))
    except ConnectionClosed:
        pass


async def enrol(connection: Any, name: str, identity: str, *, key: Any, token: str) -> str:
    """The worker's end of an enrolment on `connection`: the `join`, and the `enrol` of `key` with
    `token`. Gives ``enrolled``, or the reason the connection was closed with."""
    stage1 = connect(name, identity, key=key, frame_type="join")
    try:
        await connection.send(stage1, text=True)
        asked = frames.decode_frame(await connection.recv(), sender=frames.CONTROLLER)
        signature = key.sign_enrol(
            version=frames.PROTOCOL_VERSION, catalogue=asked["catalogue"], random=asked["random"], stage1=stage1
        )
        sent = frames.encode_frame("enrol", public_key=key.public_key, signature=signature, token=token)
        await connection.send(sent.decode(), text=True)
        return frames.decode_frame(await connection.recv(), sender=frames.CONTROLLER).type
    except ConnectionClosed as closed:
        return "" if closed.rcvd is None else closed.rcvd.reason


async def answer(connection: Any) -> str:
    """The controller's end for a worker without a key: read its `connect`, say `proceed` and give the
    `connect` as received."""
    message = await connection.recv()
    frames.decode_frame(message, sender=frames.WORKER)
    assert _fields(message)["type"] == "connect", message
    await connection.send(frames.encode_frame("proceed", catalogue=CATALOGUE).decode(), text=True)
    return message


class Dialer:
    """A connection of the link server's that says the opening of `message`, then `message`, and hears
    nothing."""

    def __init__(self, message: str, *, peer: str = "127.0.0.1") -> None:
        announced = _announced(message)
        self.said = [message] if announced is None else [connect(*announced), message]
        self.remote_address = (peer, 1)
        self.sent: list[str] = []
        self.closed_with: str | None = None
        self.transport = self  # what a connection that is cut aborts

    def abort(self) -> None:
        self.said.clear()

    async def recv(self) -> str:
        return self.said.pop(0)

    async def send(self, message: str, **options: Any) -> None:
        self.sent.append(message)

    async def close(self, code: int, reason: str) -> None:
        self.closed_with = reason
