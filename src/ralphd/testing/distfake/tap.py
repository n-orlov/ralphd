"""The observation tap (PRD F): an append-only record of what the composition root's seams saw.

The oracles (`ralphd.testing.distfake.oracles`) read it beside the durable records. The code under
test never reads it: every seam here wraps something a test hands to the controller, a worker, a
launcher or an engine, and passes each call on unchanged.

| Seam | Wraps | Writes |
|---|---|---|
| `Tap.links` | the controller's links, and each link's queue | `link_acceptance`, `link_end`, `send`, `retransmission`, `disposition` |
| `Tap.connection` | the connection the controller is given | `send` of the `welcome`, the one frame not queued |
| `Tap.sender` | a worker session's `send` | `send`, `retransmission`, `disposition` |
| `Tap.receiver`, `Tap.delivered` | what an end is handed | `delivery` |
| `Tap.request` | a worker's launcher request | `start_request` |
| `Tap.launches` | a worker's launch authority | `grant` |
| `Tap.store` | a worker's records | `admission` of a command, executed or answered in the negative |
| `Tap.launcher` | the launcher's `handle` | `launcher_disposition` |
| `Tap.spawn` | the launcher's `spawn` | `spawn` |
| `Tap.filesystem` | a process's filesystem | `lock_acquire`, `lock_release`, `evidence_write`, `launcher_disposition` of a state written |

`Tap.started` and `Tap.died` are the test's to call as it builds and discards a process.

Every record holds ``n`` (its position, from 0), ``at`` (the clock's reading), ``event``, ``actor``
and ``admission``, what the snapshot said of admission state as it was written. An actor is
``controller``, or a role and its node or assignment: ``worker:node-a``, ``launcher:node-a``,
``engine:<assignment>``. A frame a test injects itself, and the spawn of an injected copy
(`Tap.copy_injected`), are marked ``injected``.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable, Mapping
from types import MappingProxyType
from typing import Any

from ralphd.dist.lock import RunLock
from ralphd.dist.protocol import codec, engine_records
from ralphd.dist.protocol.clock import Clock
from ralphd.dist.protocol.durable import REAL, Filesystem
from ralphd.dist.protocol.writer import Outbox
from ralphd.testing.distfake.proxy import of_opening

EVENTS: tuple[str, ...] = (
    "process_start",
    "process_death",
    "start_request",
    "grant",
    "admission",
    "spawn",
    "send",
    "retransmission",
    "delivery",
    "disposition",
    "launcher_disposition",
    "link_acceptance",
    "link_end",
    "evidence_write",
    "lock_acquire",
    "lock_release",
)

CONTROLLER = "controller"
# the directory of a worker's evidence log under its state directory
EVIDENCE_DIR = "evidence"
# where a worker numbers its dials, in that state directory
ATTEMPT_FILE = "attempt.json"
# where a launcher keeps its state records under its run root
STATE_DIR = os.path.join(".launcher", "state")


def _decoded(message: str | bytes) -> dict[str, Any] | None:
    try:
        found = codec.decode(message)
    except codec.CodecError:
        return None
    return found if isinstance(found, dict) else None


class Tap:
    def __init__(self, *, clock: Clock, snapshot: Callable[[], Mapping[str, Any]], observer: Any = None) -> None:
        """`snapshot` gives the admission state each record carries (`Observer.admission`), and
        `observer` is reopened after each death of the controller."""
        self.clock = clock
        self.snapshot = snapshot
        self.observer = observer
        # the files its filesystems made, appended to, replaced and unlinked. The number of a dial is
        # none of them: a worker that never gets through goes on counting its dials
        self.written = 0
        self._records: list[Mapping[str, Any]] = []
        self._numbered: set[tuple[str, int, int, int, str]] = set()  # the numbered frames sent
        self._copies: set[tuple[str, str]] = set()  # (launcher, assignment) of each injected copy

    # ---- the record ----------------------------------------------------------------------------

    def write(self, event: str, actor: str, **fields: Any) -> None:
        if event not in EVENTS:
            raise ValueError(f"not a tap event: {event!r}")
        record = {
            **fields,
            "n": len(self._records),
            "at": self.clock.monotonic(),
            "event": event,
            "actor": actor,
            "admission": self.snapshot(),
        }
        self._records.append(MappingProxyType(record))

    @property
    def records(self) -> tuple[Mapping[str, Any], ...]:
        return tuple(self._records)

    def since(self, position: int) -> tuple[Mapping[str, Any], ...]:
        """The records from `position` on."""
        return tuple(self._records[position:])

    def copy_injected(self, launcher: str, assignment: str) -> None:
        """A test put a copy of `assignment` on `launcher`'s node: its spawn there is the test's."""
        self._copies.add((launcher, assignment))

    # ---- processes -----------------------------------------------------------------------------

    def started(self, actor: str) -> None:
        self.write("process_start", actor)

    def died(self, actor: str) -> None:
        self.write("process_death", actor)
        if actor == CONTROLLER and self.observer is not None:
            self.observer.reopen()

    # ---- frames --------------------------------------------------------------------------------

    def sent(self, actor: str, message: str, *, injected: bool = False) -> None:
        """A frame handed over to be sent. A numbered one sent before on its link, byte for byte, is a
        retransmission; a link ack also writes each disposition it reports."""
        if of_opening(message):
            return  # a frame of the opening commits nothing and is none of the schedule's
        frame = _decoded(message) or {}
        link, attempt, number = frame.get("link"), frame.get("attempt"), frame.get("number")
        event = "send"
        if number is not None:
            key = (actor, link, attempt, number, message)
            if key in self._numbered:
                event = "retransmission"
            self._numbered.add(key)
        self.write(
            event, actor, type=frame.get("type"), link=link, attempt=attempt, number=number, frame=frame,
            injected=injected,
        )
        if frame.get("type") == "link_ack" and event == "send":
            for one in frame.get("dispositions", []):
                self.write(
                    "disposition", actor, number=one["number"], disposition=one["disposition"], link=link,
                    attempt=attempt, injected=injected,
                )

    def delivered(self, actor: str, message: str | bytes, *, injected: bool = False) -> None:
        """A message `actor` is about to handle. One that is no frame, a binary one included, is written
        with an empty `frame`: nothing in it is ever read."""
        if of_opening(message):
            return
        frame = (_decoded(message) if isinstance(message, str) else None) or {}
        self.write("delivery", actor, type=frame.get("type"), frame=frame, injected=injected)

    def sender(self, actor: str, send: Callable[[str], Awaitable[None]]) -> Callable[[str], Awaitable[None]]:
        async def tapped(message: str) -> None:
            self.sent(actor, message)
            await send(message)

        return tapped

    def receiver(self, actor: str, handle: Callable[[str], Any]) -> Callable[[str], Awaitable[Any]]:
        async def tapped(message: str) -> Any:
            self.delivered(actor, message)
            found = handle(message)
            return await found if asyncio.iscoroutine(found) else found

        return tapped

    def connection(self, connection: Any) -> Any:
        return _Connection(self, connection)

    def links(self, controller: Any) -> None:
        """Watch the links of a composed controller: each one installed is an accepted link, each one
        taken out, its transport over or superseded, has ended, and each frame queued on one is sent."""
        links = _Links(self)
        controller.links, standing = links, controller.links
        for installation, link in standing.items():
            links[installation] = link

    # ---- the worker ----------------------------------------------------------------------------

    def request(
        self, actor: str, request: Callable[[Mapping[str, Any]], Awaitable[Any]]
    ) -> Callable[[Mapping[str, Any]], Awaitable[Any]]:
        async def tapped(message: Mapping[str, Any]) -> Any:
            if message.get("verb") == "start":
                self.write("start_request", actor, **{name: message[name] for name in ("run", "assignment", "epoch")})
            return await request(message)

        return tapped

    def launches(self, actor: str, launches: Any) -> Any:
        grant = launches.grant

        def tapped(assignment: str) -> None:
            self.write("grant", actor, assignment=assignment)
            grant(assignment)

        launches.grant = tapped
        return launches

    def store(self, actor: str, store: Any) -> Any:
        """A command is admitted as its ``begin`` is written, and one whose write failed is noted
        again. One answered with no ``begin`` is refused admission, noted once that answer is durable:
        a write that failed answered nothing."""
        begin, answer = store.begin_command, store.answer_command

        async def begin_command(command: str, binding: Mapping[str, Any], generation: int | None = None) -> Any:
            judged = self._judged(store, command, binding)
            self.write("admission", actor, **judged, admitted=True, answer=None, failed=False)
            try:
                return await begin(command, binding, generation)
            except BaseException:
                self.write("admission", actor, **judged, admitted=True, answer=None, failed=True)
                raise

        async def answer_command(
            command: str, binding: Mapping[str, Any], reply: Mapping[str, Any], generation: int | None = None
        ) -> Any:
            judged = self._judged(store, command, binding) if store.command(command) is None else None
            logged = await answer(command, binding, reply, generation)
            if judged is not None:
                self.write("admission", actor, **judged, admitted=False, answer=reply["answer"], failed=False)
            return logged

        store.begin_command, store.answer_command = begin_command, answer_command
        return store

    def _judged(self, store: Any, command: str, binding: Mapping[str, Any]) -> dict[str, Any]:
        """The command, the record of its assignment as it stands now, and the catalogue the worker's
        installation is durably bound to."""
        record = store.assignment(binding["assignment"])
        if record is not None and (record["run"], record["epoch"]) != (binding["run"], binding["epoch"]):
            record = None  # as the worker reads it
        later = record is not None and any(
            one["run"] == record["run"] and one["epoch"] > record["epoch"] for one in store.assignments()
        )
        return {
            "command": command, "assignment": binding["assignment"], "run": binding["run"],
            "epoch": binding["epoch"], "kind": binding["kind"],
            "state": None if record is None else record["state"], "superseded": later,
            "bound": store.binding()["catalogue"],
        }

    # ---- the launcher --------------------------------------------------------------------------

    def launcher(self, actor: str, launcher: Any) -> Any:
        handle = launcher.handle

        def tapped(request: Any) -> dict[str, Any]:
            reply = handle(request)
            asked = request if isinstance(request, Mapping) else _decoded(request) or {}
            if asked.get("verb") in ("start", "cancel", "stop"):
                self.write(
                    "launcher_disposition", actor, verb=asked["verb"], assignment=asked.get("assignment"),
                    run=asked.get("run"), command=asked.get("command"), ok=reply.get("ok"),
                    state=reply.get("state"), effect=reply.get("effect"),
                )
            return reply

        launcher.handle = tapped
        return launcher

    def spawn(self, actor: str, spawn: Callable[[Any], Any]) -> Callable[[Any], Any]:
        def tapped(argv: Any) -> Any:
            launch = engine_records.read_launch_argument(argv[-1])
            process = spawn(argv)
            self.write(
                "spawn", actor, assignment=launch["assignment"], epoch=launch["epoch"],
                run=os.path.basename(launch["run_dir"]), pid=process.pid,
                injected=(actor, launch["assignment"]) in self._copies,
            )
            return process

        return tapped

    # ---- locks and the evidence log ------------------------------------------------------------

    def filesystem(self, actor: str, inner: Filesystem = REAL) -> Filesystem:
        return _Filesystem(self, actor, inner)


class _Links(dict):
    def __init__(self, tap: Tap) -> None:
        super().__init__()
        self.tap = tap

    def __setitem__(self, installation: str, link: Any) -> None:
        self.tap.write(
            "link_acceptance", CONTROLLER, node=link.node, installation=installation, link=link.link,
            attempt=link.attempt,
        )
        queue = _Queue(self.tap)
        while not link.outbox.empty():
            queue.put_nowait(link.outbox.get_nowait())
        link.outbox = queue
        super().__setitem__(installation, link)

    def __delitem__(self, installation: str) -> None:
        link = self[installation]
        super().__delitem__(installation)
        self.tap.write(
            "link_end", CONTROLLER, node=link.node, installation=installation, link=link.link, attempt=link.attempt,
        )

    def pop(self, installation: str, default: Any = None) -> Any:
        link = self.get(installation, default)
        if installation in self:
            del self[installation]
        return link


class _Queue(Outbox):
    """A link's queue: a frame is sent when it is queued, under the ledger lock where that matters."""

    def __init__(self, tap: Tap) -> None:
        super().__init__()
        self.tap = tap

    def put_nowait(self, item: str) -> None:
        self.tap.sent(CONTROLLER, item)
        super().put_nowait(item)


class _Connection:
    def __init__(self, tap: Tap, inner: Any) -> None:
        self._tap = tap
        self._inner = inner

    async def send(self, message: str, *args: Any, **kwargs: Any) -> None:
        if (_decoded(message) or {}).get("type") == "welcome":
            self._tap.sent(CONTROLLER, message)
        await self._inner.send(message, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _Lock(RunLock):
    """A run lock whose release is written, whichever way it is released."""

    def __init__(self, inner: RunLock, released: Callable[[], None]) -> None:
        self.path = inner.path
        self.inner = inner
        self._released = released

    @property
    def held(self) -> bool:
        return self.inner.held

    def release(self) -> None:
        held = self.inner.held
        self.inner.release()
        if held:
            self._released()


class _Filesystem(Filesystem):
    """`inner`, with each run lock taken or released, each evidence record written and each launcher
    state written noted. A state is noted as a `launcher_disposition` of verb ``write``."""

    def __init__(self, tap: Tap, actor: str, inner: Filesystem) -> None:
        self.tap = tap
        self.actor = actor
        self.inner = inner

    def _lock_event(self, event: str, run_dir: str) -> None:
        self.tap.write(event, self.actor, run=os.path.basename(run_dir), run_dir=run_dir)

    def lock(self, run_dir: str) -> RunLock | None:
        lock = self.inner.lock(run_dir)
        if lock is None:
            return None
        run_dir = os.fspath(run_dir)
        self._lock_event("lock_acquire", run_dir)
        return _Lock(lock, lambda: self._lock_event("lock_release", run_dir))

    def unlock(self, lock: RunLock) -> None:
        if isinstance(lock, _Lock):
            lock.release()
        else:
            self.inner.unlock(lock)

    def rename(self, source: str, target: str) -> None:
        self.inner.rename(source, target)
        directory, name = os.path.split(target)
        self.tap.written += name != ATTEMPT_FILE
        if directory.endswith(os.sep + STATE_DIR) and name.endswith(".json"):
            record = _decoded(self.inner.read(target)) or {}
            run_root = directory[: -len(os.sep + STATE_DIR)]
            self.tap.write(
                "launcher_disposition", self.actor, verb="write", assignment=record.get("assignment"),
                run=record.get("run"), run_dir=os.path.join(run_root, str(record.get("run"))), command=None,
                ok=True, state=record.get("state"), effect=None,
            )
        if os.path.basename(directory) == EVIDENCE_DIR and name.endswith(".json"):
            record = _decoded(self.inner.read(target)) or {}
            body = _decoded(str(record.get("body"))) or {}
            self.tap.write(
                "evidence_write", self.actor, id=record.get("id"), kind=record.get("kind"), acked=record.get("acked"),
                run=body.get("run"),
            )

    def make_dir(self, path: str, mode: int = 0o777) -> None:
        self.inner.make_dir(path, mode)


    def create(self, path: str) -> int:
        self.tap.written += 1
        return self.inner.create(path)

    def open_append(self, path: str) -> int:
        self.tap.written += 1
        return self.inner.open_append(path)

    def create_temp(self, directory: str, name: str) -> tuple[int, str]:
        return self.inner.create_temp(directory, name)

    def write(self, fd: int, data: bytes) -> None:
        self.inner.write(fd, data)

    def fsync(self, fd: int) -> None:
        self.inner.fsync(fd)

    def close(self, fd: int) -> None:
        self.inner.close(fd)

    def fsync_dir(self, directory: str) -> None:
        self.inner.fsync_dir(directory)

    def list_dir(self, directory: str) -> list[str]:
        return self.inner.list_dir(directory)

    def unlink(self, path: str) -> None:
        self.inner.unlink(path)
        self.tap.written += 1

    def read(self, path: str) -> bytes:
        return self.inner.read(path)

    def open_read(self, path: str) -> tuple[int, os.stat_result]:
        return self.inner.open_read(path)

    def read_range(self, fd: int, start: int, stop: int) -> bytes:
        return self.inner.read_range(fd, start, stop)
