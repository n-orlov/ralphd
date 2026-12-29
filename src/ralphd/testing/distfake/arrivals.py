"""Delivery milestones: a refusal is asserted only after its evidence is shown to have arrived
(PRD D.3: a refusal test that passes because the evidence never arrived counts as missing).

A test watches the functions that receive messages (`recording`) and, before it asserts what was
refused, names the evidence with `assert_delivered`: by link and number for a numbered frame, else by
correlation id. A `hello`'s correlation id is its node and attempt (`hello_id`), an admin request's
its verb and command id (or run), any other frame's its type, link and attempt.

A message arrives once however many watched functions it is handed through: one called inside another
is passing on what that one received. The arrivals are counted exactly, so evidence that repeats a
message delivered earlier is shown only by its second arrival (``times=2``), never by the first.

A message is what was handed over, not what it decodes to: a binary message is not the text frame of
the same bytes, and has no link and number. Field values are equal only with their JSON type, so
``true`` is not the number 1.

The receivers are the caller's: this package imports nothing of the controller or the worker.
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import inspect
from collections.abc import Iterable, Iterator
from typing import Any, NamedTuple

from ralphd.dist.protocol import codec


class Arrival(NamedTuple):
    message: str | bytes  # as its receiver was handed it
    fields: dict[str, Any]  # what it says: empty when the codec cannot read it


# the messages that reached a watched receiver; None while nothing is watched
_arrived: list[Arrival] | None = None


class _Call:
    """One run of a watched function: what is handed on inside it did not arrive again."""

    running = True


# the watched function this one runs inside. A task started there may outlive it, so it is asked
_inside: contextvars.ContextVar[_Call | None] = contextvars.ContextVar("arrivals_inside", default=None)


def identity(fields: dict[str, Any]) -> tuple:
    """What names one message: ``("link", link, number)``, else its correlation id."""
    if "link" in fields and "number" in fields:
        return ("link", fields["link"], fields["number"])
    if fields.get("type") == "hello":
        return hello_id(fields.get("name"), fields.get("attempt"))
    if "verb" in fields:
        # a command and an abort are named by their id, every other request by its run
        verb, args = fields["verb"], fields.get("args", fields)
        if verb in ("command", "abort"):
            return (verb, fields.get("id", args.get("run")))
        return (verb, args.get("run"))
    return (fields.get("type"), fields.get("link"), fields.get("attempt"))


def hello_id(node: str, attempt: int) -> tuple:
    return ("hello", node, attempt)


def fields_of(message: str | bytes) -> dict[str, Any]:
    """What a message says, empty when the codec cannot read it."""
    try:
        fields = codec.decode(message)
    except codec.CodecError:
        return {}
    return fields if isinstance(fields, dict) else {}


def _same(one: Any, other: Any) -> bool:
    """Equal as JSON, where true is not 1."""
    return codec.canonical_dumps(one) == codec.canonical_dumps(other)


def _is(arrival: Arrival, message: str | bytes) -> bool:
    return type(arrival.message) is type(message) and arrival.message == message


def _has_identity(arrival: Arrival, name: tuple) -> bool:
    """`name` is this arrival's: a frame's when it came as text, an admin request's either way."""
    own = identity(arrival.fields)
    if not isinstance(arrival.message, str) and own[0] != arrival.fields.get("verb", ""):
        return False
    return _same(list(own), list(name))


def note(message: str | bytes) -> None:
    """`message` reached its receiver: for a receiver a test writes itself."""
    if _arrived is None:
        raise AssertionError("no delivery is being recorded")
    _arrived.append(Arrival(message, fields_of(message)))


@contextlib.contextmanager
def _receiving(message: str | bytes) -> Iterator[None]:
    outer = _inside.get()
    if outer is not None and outer.running:
        yield
        return
    note(message)
    call = _Call()
    token = _inside.set(call)
    try:
        yield
    finally:
        call.running = False
        _inside.reset(token)


def _watched(real: Any, position: int) -> Any:
    if inspect.iscoroutinefunction(real):

        @functools.wraps(real)
        async def receive(*args, **kwargs):
            with _receiving(args[position]):
                return await real(*args, **kwargs)

    else:

        @functools.wraps(real)
        def receive(*args, **kwargs):
            with _receiving(args[position]):
                return real(*args, **kwargs)

    return receive


@contextlib.contextmanager
def recording(patch: Any, receivers: Iterable[tuple[object, str, int]]) -> Iterator[None]:
    """Record what reaches each receiver, ``(owner, name, position of the message)``, through `patch`
    (pytest's ``monkeypatch``, which puts the receivers back)."""
    global _arrived
    before, _arrived = _arrived, []
    try:
        for owner, name, position in receivers:
            patch.setattr(owner, name, _watched(getattr(owner, name), position))
        yield
    finally:
        _arrived = before


def times_arrived(message: str | bytes) -> int:
    """How often `message` has reached a receiver: for evidence that may repeat an earlier message."""
    if _arrived is None:
        raise AssertionError("no delivery is being recorded")
    return sum(_is(one, message) for one in _arrived)


def assert_delivered(
    message: str | bytes | None = None,
    *,
    link: int | None = None,
    number: int | None = None,
    correlation: tuple | None = None,
    times: int = 1,
    **fields: Any,
) -> dict[str, Any]:
    """Assert that the named evidence reached a receiver exactly `times` times, and return it.

    It is named by exactly one of: the `message` itself, which must have arrived as it is, text or
    binary; a `link` and `number`; or a `correlation` id. `fields` are what that message must also say."""
    by_frame = link is not None and number is not None
    if (message is not None) + by_frame + (correlation is not None) != 1 or (link is None) != (number is None):
        raise TypeError("name the evidence by its message, its link and number, or its correlation id")
    if _arrived is None:
        raise AssertionError("no delivery is being recorded")
    if message is not None:
        name = (type(message).__name__, *identity(fields_of(message)))
        found = [one for one in _arrived if _is(one, message)]
    else:
        name = ("link", link, number) if by_frame else correlation
        found = [one for one in _arrived if _has_identity(one, name)]
    found = [
        one for one in found
        if all(key in one.fields and _same(one.fields[key], value) for key, value in fields.items())
    ]
    assert len(found) == times, (
        f"{name} {fields or ''} arrived {len(found)} times, not {times}; what arrived: "
        f"{[(type(one.message).__name__, *identity(one.fields)) for one in _arrived]}"
    )
    return found[-1].fields
