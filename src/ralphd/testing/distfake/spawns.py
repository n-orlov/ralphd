"""The harness's own witness of process creation (PRD P.5.11, K.3).

It asks the interpreter, not the product: CPython raises an audit event before it creates a process,
whatever code asked for it. One hook, installed at the first use, tells every witness that is open. It
sees what this interpreter asks the system for; a creation that the system then refuses is still one
that was asked for, and what a created process creates in turn is not followed.

    with spawns.witnessed() as created:
        ...
    assert created == []

`at` is called at the moment of each creation, before there is a process, and its value is kept with the
creation: what stood then. It must not raise, or the creation fails.
"""

from __future__ import annotations

import contextlib
import sys
from collections.abc import Callable, Iterator
from typing import Any, NamedTuple

# the events by which CPython asks for a new process, and the member of each that is its command
EVENTS: dict[str, int | None] = {
    "subprocess.Popen": 1,
    "os.posix_spawn": 1,
    "os.spawn": 2,
    "os.system": 0,
    "os.fork": None,
    "os.forkpty": None,
}


class Creation(NamedTuple):
    event: str
    argv: tuple[str, ...]  # empty where the event says none
    seen: Any  # what `at` returned at that moment


_open: list[tuple[list[Creation], Callable[[], Any]]] = []
_installed: list[bool] = []


def _command(value: Any) -> tuple[str, ...]:
    return (str(value),) if isinstance(value, (str, bytes)) else tuple(str(one) for one in value)


def _hook(event: str, args: tuple[Any, ...]) -> None:
    if not _open or event not in EVENTS:
        return
    member = EVENTS[event]
    argv = () if member is None else _command(args[member])
    for created, at in _open:
        created.append(Creation(event, argv, at()))


@contextlib.contextmanager
def witnessed(at: Callable[[], Any] = lambda: None) -> Iterator[list[Creation]]:
    """Every creation of a process that this interpreter asks for while the block runs, as it happens."""
    if not _installed:
        sys.addaudithook(_hook)  # for the life of the interpreter: nothing removes a hook
        _installed.append(True)
    created: list[Creation] = []
    entry = (created, at)
    _open.append(entry)
    try:
        yield created
    finally:
        _open[:] = [one for one in _open if one is not entry]
