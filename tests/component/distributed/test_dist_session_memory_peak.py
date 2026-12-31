"""What the session itself stores does not grow with a run's buffered events, at its peak during a
drain, and neither do the entries it visits in memory for one `link_ack` or one `event_ack` (PRD A.5,
A.1), with the event acks arriving behind the link acks, and with all of them lost.
"""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import json
import sys
from collections import OrderedDict
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import frames
from ralphd.dist.protocol.ordering import Inbound
from ralphd.testing.distfake.counting import settled
from tests.component.distributed.test_dist_session_memory import Worker

pytestmark = pytest.mark.component

RUN = ("run-1", 1)
SIZES = (1000, 4000)
# what the session is given: what these keep is theirs
COLLABORATORS = {
    "store", "launches", "send", "clock", "read_event", "read_launcher", "commands", "handled", "history_lost", "over",
}
# objects that keep nothing for an event
OPAQUE = {"Lock", "FakeTimer", "Task"}
SCALARS = frozenset({type(None), bool, int, float, str, bytes, bytearray})
# of the moments at which what is stored is measured, so that none of the items runs long: together
# they measure at every moment
PARTS = 8


@functools.cache
def fields_of(kind: type) -> tuple[str, ...]:
    # a buffer's `Place.of` is the records' own facts
    return tuple(field.name for field in dataclasses.fields(kind) if field.name != "of")


def stored(value: object) -> tuple[int, int]:
    """The entries that `value` keeps, and their bytes."""
    if type(value) in SCALARS:
        return 0, sys.getsizeof(value)
    if isinstance(value, dict):
        parts = [*dict.keys(value), *dict.values(value)]
        entries = len(value)
    elif isinstance(value, (list, tuple, set, frozenset)):
        kind = next(base for base in (list, tuple, set, frozenset) if isinstance(value, base))
        parts = list(kind.__iter__(value))
        entries = len(parts)
    elif isinstance(value, (bool, int, float, str, bytes, bytearray)):
        return 0, sys.getsizeof(value)
    elif dataclasses.is_dataclass(value):
        parts = [getattr(value, name) for name in fields_of(type(value))]
        entries = 0
    elif isinstance(value, Inbound):
        parts, entries = list(vars(value).values()), 0
    else:
        assert type(value).__name__ in OPAQUE, f"unmeasured: {value!r}"
        return 0, 0
    size = 0
    for part in parts:
        if type(part) in SCALARS:  # most are: no call for each
            size += sys.getsizeof(part)
        else:
            more, its = stored(part)
            entries += more
            size += its
    return entries, size


def everything(session: object) -> tuple[int, int]:
    found = [stored(value) for name, value in vars(session).items() if name not in COLLABORATORS]
    return sum(one for one, _ in found), sum(size for _, size in found)


class Given(Worker):
    """The same worker, to which the harness writes the acks that it gives by hand with less work of its
    own. They are the codec's bytes, which the first one of each type is compared for; the session judges
    each as it does any, and what the session sends is read as strictly as `Worker` reads it."""

    def __init__(self, *args) -> None:
        super().__init__(*args)
        self.compared: set[str] = set()  # the types

    async def handle(self, frame_type: str, **fields) -> None:
        frame = {"type": frame_type, "link": 1, "attempt": 1, **fields}
        message = json.dumps(frame, sort_keys=True, separators=(",", ":"))
        if frame_type not in self.compared:
            self.compared.add(frame_type)
            assert message == frames.encode_frame(frame_type, link=1, attempt=1, **fields).decode()
        await self.session.handle(message)


class Visits:
    """Counts the entries that the session's own containers are asked for, one by one."""

    def __init__(self, session: object) -> None:
        self.count = 0
        self.containers = {}
        for name, value in list(vars(session).items()):
            if name not in COLLABORATORS and type(value) in (dict, set, list, OrderedDict):
                self.containers[name] = self.wrapped(type(value), value)
                setattr(session, name, self.containers[name])
        self.session = session

    def wrapped(self, kind: type, value: object) -> object:
        """`value` as one that counts, what is put into it later too."""
        visits = self

        def one(method):
            def counted(own, *args):
                visits.count += 1
                return method(own, *args)

            return counted

        def __iter__(own):
            for entry in kind.__iter__(own):
                visits.count += 1
                yield entry

        def counting(entry: object) -> object:
            """A container that is put into one of them is counted as well."""
            return visits.wrapped(type(entry), entry) if type(entry) in (dict, set, list) else entry

        methods = {"__iter__": __iter__}
        for name in ("__getitem__", "__contains__", "get", "pop", "add", "append"):
            if hasattr(kind, name):
                methods[name] = one(getattr(kind, name))
        if issubclass(kind, dict):
            put, ensure = one(kind.__setitem__), one(kind.setdefault)
            methods["__setitem__"] = lambda own, key, entry: put(own, key, counting(entry))
            methods["setdefault"] = lambda own, key, entry=None: ensure(own, key, counting(entry))
            methods["keys"] = lambda own: list(__iter__(own))
            methods["values"] = lambda own: [kind.__getitem__(own, key) for key in __iter__(own)]
            methods["items"] = lambda own: [(key, kind.__getitem__(own, key)) for key in __iter__(own)]
        return type(f"Counted{kind.__name__}", (kind,), methods)(value)

    def check(self) -> None:
        for name, container in self.containers.items():
            assert vars(self.session)[name] is container, f"{name} was replaced, and is not counted"


class Measured:
    def __init__(self, part: int) -> None:
        self.part, self.moment = part, 0  # this part measures at every `PARTS`th moment
        self.measured = 0  # how many moments those were
        self.entries = self.bytes = 0  # the most that was stored
        self.of: dict[str, int] = {"link_ack": 0, "event_ack": 0}  # the most visited for one

    def look(self, session: object) -> None:
        self.moment += 1
        if self.moment % PARTS != self.part:
            return
        self.measured += 1
        entries, size = everything(session)
        self.entries, self.bytes = max(self.entries, entries), max(self.bytes, size)


async def drain(root: Path, count: int, part: int, *, event_acks: bool) -> Measured:
    """All `count` events are sent and get their link ack, one at a time. With `event_acks` one follows
    every 50, 20 events behind; without, the only ones come once all is sent."""
    worker, found = Given(root, {RUN: count}), Measured(part)
    await worker.start()
    visits = Visits(worker.session)
    worker.on_send = lambda: found.look(worker.session)

    async def measured(kind: str, ack) -> None:
        before = visits.count
        await ack
        found.of[kind] = max(found.of[kind], visits.count - before)
        found.look(worker.session)

    await worker.welcome()
    acked = 0
    while worker.unacked:
        assert acked < count, "no more link acks than events"
        await measured("link_ack", worker.link_ack(worker.unacked[:1]))
        acked += 1
        if event_acks and not acked % 50:
            await measured("event_ack", worker.event_ack(RUN, acked - 20))
            await settled(worker.records)
    assert len(worker.events) == count
    for position in (count // 2, count):  # one that leaves some uncovered, and one that covers all
        await measured("event_ack", worker.event_ack(RUN, position))
        await settled(worker.records)
    await asyncio.sleep(0)
    visits.check()
    return found


@pytest.mark.parametrize("part", range(PARTS))
@pytest.mark.parametrize("event_acks", [True, False], ids=["event_acks_arrive", "event_acks_lost"])
async def test_the_session_keeps_and_visits_the_same_at_1000_and_4000_buffered_events(
    tmp_path, event_acks: bool, part: int
) -> None:
    small, large = [
        await drain(tmp_path / str(count), count, part, event_acks=event_acks) for count in SIZES
    ]
    assert small.measured >= SIZES[0] // PARTS and large.measured >= SIZES[1] // PARTS, (small.measured, large.measured)
    assert large.entries == small.entries, (small.entries, large.entries)
    # the frames of the window name higher numbers, which is a few digits of each
    assert large.bytes <= small.bytes + 1024, (small.bytes, large.bytes)
    assert large.of == small.of, (small.of, large.of)
    assert all(small.of.values()), "the acks were counted"
