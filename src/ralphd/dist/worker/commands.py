"""Commands at the worker (PRD P.12 worker table and engine application, P.2 line 5).

`Commands` is one per worker process: its executions outlive the link that brought their frame. A
`command` or `lookup` frame (`receive`) is judged under its id's lock, held across the lookup, the
registration of the execution and ``begin``.

A logged id answers from its log: ``done`` its answer, ``unfinished`` `indeterminate`, and ``begin``
of this process joins the execution in flight. A ``begin`` that no execution of this process holds is
``unfinished`` for good [``unfinished_is_final``], one whose write failed too, though nothing was
forwarded: no frame starts a logged id. A log that cannot be read answers nothing. A logged
id with another binding is refused here: nothing is answered and the refusal is logged as evidence
(``manifest.BINDING_REFUSAL_KIND``).

An id with no log is executed only for a `command` frame whose binding's assignment has a ``live``
record, or for an ``abort`` a ``pending`` one, that no later epoch of its run supersedes
[``command_admission``]. ``begin`` is durable before the engine is given the command, or the launcher
is sent the abort, and ``done`` is written only from the evidence [``answer_from_evidence``]: the
engine's reply, or the launcher's reading that the engine is gone or cannot be told; of an abort, the
effect the launcher recorded for this id and what became of the assignment. Every other case has its
negative answer, durable before it is sent [``durable_negative_answer``]. A `command` frame for a
``finished`` record is answered ``engine_gone``, an abort ``already_exited``, never ``superseded``: its
engine ran [``finished_record_answer``].

An ``abort`` is a ``cancel`` of a ``pending`` assignment and a ``stop`` of a ``live`` one, sent under its
command id again and again until the launcher's reply answers it: an id acts once, however often it is
sent. A request that is lost is sent again [``abort_request_retried``].

A process's start (`reissue`) sends the launcher again the request of every ``unfinished`` abort whose
assignment is still open [``abort_reissued_at_start``], also of one an earlier start marked
[``reissue_every_start``]. It only makes the abort act: the id answers `indeterminate` from its log.

The answer of an execution is given to `answered`, for the newest link to send; a link that is gone
loses it, and the next welcome delivers the binding again, which the log then answers.
"""

from __future__ import annotations

import asyncio
import os
import sys
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass
from typing import Any

from ralphd.dist.protocol import (
    codec,
    command_records,
    engine_records,
    equality,
    frames,
    launcher_wire,
    manifest,
    seam,
)
from ralphd.dist.protocol.clock import Clock
from ralphd.dist.protocol.durable import REAL, Filesystem, UnreadableRecord, read_record
from ralphd.dist.worker.launcher_client import LauncherMismatch
from ralphd.dist.worker.records import (
    ABORTED,
    ABORTED_REPLY,
    RecordConflict,
    ScanFailed,
    WorkerRecords,
    superseded,
)

# the seconds between two looks for what became of an execution
REPLY_PAUSE = 0.1

OK = "ok"
REFUSED = "refused"  # the engine's own: a kind it does not know
ENGINE_GONE = "engine_gone"
INDETERMINATE = "indeterminate"
SUPERSEDED = "superseded"
ALREADY_EXITED = "already_exited"
CANCELLED = "cancelled"
STOPPED = "stopped"
ANSWERS: tuple[str, ...] = (
    OK, REFUSED, ENGINE_GONE, INDETERMINATE, SUPERSEDED, ALREADY_EXITED, CANCELLED, STOPPED, ABORTED,
)

# the evidence an answer was read from
ENGINE = "engine"
LAUNCHER = "launcher"
EFFECT = "effect"  # the launcher's effect record of an abort's id
RECORD = "record"
LOG = "log"

# the launcher states that say an assignment has ended, or never starts
ENDED: tuple[str, ...] = ("exited", "cancelled", "refused")
# those an abort is not sent again at: nothing there is left for it to end
CLOSED: tuple[str, ...] = (*ENDED, "ambiguous")

# the records whose assignment may still run
OPEN_RECORDS: tuple[str, ...] = ("pending", "live")

# the errors of a launcher or a disk that is asked again
_ASKED_AGAIN = (
    OSError, EOFError, codec.CodecError, LauncherMismatch, UnreadableRecord, ScanFailed, RecordConflict,
)

# `query(run, assignment)`: the launcher's reply to that request (``launcher_wire``)
Query = Callable[[str, str], Awaitable[Mapping[str, Any]]]
# `request(message)`: the launcher's reply to that request
Request = Callable[[Mapping[str, Any]], Awaitable[Any]]
# `answered(command, binding, reply)`: send an execution's answer on the newest link, if there is one
Answered = Callable[[str, Mapping[str, Any], Mapping[str, Any]], Awaitable[None]]


def _reply(answer: str, source: str, result: Any = None) -> dict[str, Any]:
    return {"answer": answer, "result": result, "source": source}


def _negative(frame_type: str, kind: str, record: Mapping[str, Any] | None) -> dict[str, Any]:
    """The answer of a command that is not executed (P.12's table)."""
    if record is None:
        return _reply(SUPERSEDED, LOG)
    abort = kind == frames.ABORT_KIND
    if frame_type == "command":
        # the engine of a finished record ran, so its command is not `superseded`
        if record["state"] == "finished" and seam.enabled("finished_record_answer"):
            return _reply(ALREADY_EXITED if abort else ENGINE_GONE, RECORD)
        if record["state"] == "never_started" and abort:
            return _reply(ALREADY_EXITED, RECORD)
    return _reply(SUPERSEDED, RECORD)


def _abort_answer(ending: Mapping[str, Any]) -> str | None:
    """An abort's answer from the launcher's reply for its id, whose acting id is not ``uncertain``;
    ``None`` while the assignment has not ended."""
    effect, state = ending["effect"], ending["state"]
    if effect == "cancelled":
        return CANCELLED
    if effect == "uncertain" or state == "ambiguous":
        return INDETERMINATE
    if effect is None or state not in ENDED:
        return None
    stopped = effect == "signalled" and state == "exited" and ending["outcome"] == "aborted"
    return STOPPED if stopped else ALREADY_EXITED


@dataclass
class _Forward:
    """How far a command got towards its engine."""

    begun: bool = False  # the engine may have it
    sent: bool = False  # the write to its inbox succeeded


class Commands:
    def __init__(
        self,
        *,
        store: WorkerRecords,
        run_root: str | os.PathLike[str],
        query: Query,
        request: Request,
        clock: Clock,
        answered: Answered,
        acted: Callable[[str], None] = lambda assignment: None,
        fs: Filesystem = REAL,
    ) -> None:
        """`acted` is told of each abort sent at the start that the launcher took: its assignment may
        have ended. `fs` reaches the engines' inboxes and replies."""
        self.store = store
        self.run_root = os.fspath(run_root)
        self.query = query
        self.request = request
        self.clock = clock
        self.answered = answered
        self.acted = acted
        self.fs = fs
        self._locks: dict[str, asyncio.Lock] = {}  # by command id
        self._running: dict[str, asyncio.Task[None] | None] = {}  # the executions in flight
        self._of: dict[str, str] = {}  # command id -> assignment, of those executions
        self._receiving: Counter[str] = Counter()  # assignment -> the frames being answered
        self._reissued: set[asyncio.Task[None]] = set()  # the aborts being sent again
        self._lost: set[str] = set()  # the ids whose latest abort request was lost

    def close(self) -> None:
        """The process is stopping: the executions in flight stay ``begin`` in the log."""
        for task in (*self._running.values(), *self._reissued):
            if task is not None:
                task.cancel()

    def answering(self, assignment: str) -> bool:
        """Whether an answer of a command of `assignment` is still being made: its execution runs or a
        frame of it is being received."""
        return bool(self._receiving[assignment]) or any(self._of[command] == assignment for command in self._running)

    async def reissue(self, marked: Collection[str]) -> None:
        """At a process's start, before its first hello: send the launcher again the request of each
        ``unfinished`` abort on an open record. `marked` are the ids this start marked
        ``unfinished``. Each is sent by a task of its own, so a launcher that cannot be reached holds
        up nothing."""
        for command, binding in self.store.unfinished_commands():
            if binding["kind"] != frames.ABORT_KIND or not seam.enabled("abort_reissued_at_start"):
                continue
            if command not in marked and not seam.enabled("reissue_every_start"):
                continue
            task = asyncio.ensure_future(self._reissue(command, binding))
            self._reissued.add(task)
            task.add_done_callback(self._reissued.discard)

    async def _reissue(self, command: str, binding: Mapping[str, Any]) -> None:
        """Send the abort until the launcher has taken it, while its assignment is open."""
        run, assignment = binding["run"], binding["assignment"]
        while True:
            try:
                record = self.store.durable_assignment(assignment)
                if record is None or record["state"] not in OPEN_RECORDS:
                    return
                reading = launcher_wire.decode_query_reply(await self.query(run, assignment))
                if reading["state"] in CLOSED:
                    return
                ending = await self._ask_end(command, binding)
                if ending is None:
                    return
                if ending["effect"] is not None:
                    self.acted(assignment)
                    return
            except _ASKED_AGAIN as exc:
                print(f"worker: abort {command!r} is not sent yet: {exc}", file=sys.stderr, flush=True)
            await self.clock.sleep(REPLY_PAUSE)

    async def receive(
        self, frame_type: str, command: str, binding: Mapping[str, Any], generation: int
    ) -> dict[str, Any] | None:
        """What a `command` or `lookup` frame of `command` is answered with now, ``None`` when it is
        answered later or not at all. `binding` is the frame's, `generation` its binding's commit."""
        assignment = binding["assignment"]
        self._receiving[assignment] += 1
        try:
            return await self._received(frame_type, command, binding, generation)
        finally:
            self._receiving[assignment] -= 1

    async def _received(
        self, frame_type: str, command: str, binding: Mapping[str, Any], generation: int
    ) -> dict[str, Any] | None:
        async with self._locks.setdefault(command, asyncio.Lock()):
            held = self.store.command(command)
            if held is None:
                return await self._unlogged(frame_type, command, binding, generation)
            if held["state"] == "unreadable":
                return None
            if not equality.same_binding(held["binding"], binding):
                await self._refuse(command, held["binding"], binding, generation)
                return None
            if held["state"] == "done":
                # written again as it stands: durable before it is sent
                again = await self.store.answer_command(command, held["binding"], held["reply"], generation)
                return again["reply"]
            if held["state"] == "begin":
                # before any await: an execution leaves `_running` only once ``done`` is written
                if command in self._running:
                    return None
                if not seam.enabled("unfinished_is_final"):
                    await self._start(command, held["binding"], generation)
                    return None
                proven = await self._proven(command, held["binding"])
                if proven is None:
                    return None
                if proven:
                    logged = await self.store.answer_command(command, held["binding"], ABORTED_REPLY, generation)
                    return logged["reply"]
            await self.store.mark_unfinished(command)
            await self.store.see_generation(generation)
            return _reply(INDETERMINATE, LOG)

    async def _unlogged(
        self, frame_type: str, command: str, binding: Mapping[str, Any], generation: int
    ) -> dict[str, Any] | None:
        record = self.store.durable_assignment(binding["assignment"])
        if record is not None and (record["run"], record["epoch"]) != (binding["run"], binding["epoch"]):
            record = None
        if record is not None and frame_type == "command":
            running = ("pending", "live") if binding["kind"] == frames.ABORT_KIND else ("live",)
            later = self.store.later(record["run"], record["epoch"]) if record["state"] in running else []
            admitted = record["state"] in running and not superseded(record, later)
            if admitted or not seam.enabled("command_admission"):
                await self._start(command, binding, generation)
                return None
        proven = await self._proven(command, binding)
        if proven is None:
            return None
        reply = dict(ABORTED_REPLY) if proven else _negative(frame_type, binding["kind"], record)
        if seam.enabled("durable_negative_answer"):
            logged = await self.store.answer_command(command, binding, reply, generation)
            return logged["reply"]
        await self.store.see_generation(generation)
        return reply

    async def _refuse(
        self, command: str, logged: Mapping[str, Any], received: Mapping[str, Any], generation: int
    ) -> None:
        print(f"worker: command {command!r} is refused: it is logged with another binding", file=sys.stderr, flush=True)
        await self.store.see_generation(generation)
        kind = manifest.BINDING_REFUSAL_KIND
        body = {"command": command, "logged": dict(logged), "received": dict(received)}
        # every delivery of the frame is refused: one entry for one refusal
        if self.store.evidence_acknowledged(kind, body):
            return
        if self.store.logged_evidence(kind, body) is None:
            await self.store.log_evidence(kind, body)
        else:
            await self.store.settle_evidence()

    async def _proven(self, command: str, binding: Mapping[str, Any]) -> bool | None:
        """`WorkerRecords.abort_proven`, of an abort where there is an authority directory; ``False`` otherwise,
        without a wait for a turn."""
        if binding["kind"] != frames.ABORT_KIND or self.store.authority is None:
            return False
        return await self.store.abort_proven(command, binding)

    # ---- execution -------------------------------------------------------------------------------

    async def _start(self, command: str, binding: Mapping[str, Any], generation: int) -> None:
        """Register the execution, write ``begin`` and only then run it. With an authority directory an
        abort is first taken there as a refusal (P.7.1): that one write is its ``begin``, and the log's
        follows from it."""
        self._running[command], self._of[command] = None, binding["assignment"]
        try:
            if binding["kind"] == frames.ABORT_KIND and self.store.authority is not None:
                await self.store.refuse(
                    "abort", binding["run"], binding["epoch"], binding["assignment"], "abort",
                    command=command, binding=binding,
                )
            await self.store.begin_command(command, binding, generation)
        except BaseException:
            del self._running[command]
            raise
        self._running[command] = asyncio.ensure_future(self._execute(command, dict(binding)))

    async def _execute(self, command: str, binding: Mapping[str, Any]) -> None:
        """Carry the command out and write ``done`` from what becomes of it, however long that takes:
        a launcher or a disk that fails is asked again."""
        forward = _Forward()
        found: dict[str, Any] | None = None  # the answer, once read: it does not change
        while True:
            try:
                if found is None and binding["kind"] == frames.ABORT_KIND:
                    found = await self._end(command, binding)
                    if found is not None:  # what the refusal proves goes before the launcher's reading
                        proven = await self._proven(command, binding)
                        found = None if proven is None else dict(ABORTED_REPLY) if proven else found
                elif found is None:
                    found = await self._apply(command, binding, forward)
                if found is not None:
                    logged = await self.store.answer_command(command, binding, found)
                    break
            except _ASKED_AGAIN as exc:
                print(f"worker: command {command!r} is not answered yet: {exc}", file=sys.stderr, flush=True)
            await self.clock.sleep(REPLY_PAUSE)
        del self._running[command]
        await self.answered(command, binding, logged["reply"])

    async def _end(self, command: str, binding: Mapping[str, Any]) -> dict[str, Any] | None:
        """Send the launcher the abort and read its answer, ``None`` while there is none."""
        ending = await self._ask_end(command, binding)
        if ending is None:
            return None
        if ending["effect"] == "none" and ending["acting"] is not None:
            # its own request repeats what the acting id did, and does nothing more
            acting = await self._ask_end(ending["acting"], binding)
            if acting is None or acting["effect"] is None:
                return None
            if acting["effect"] == "uncertain":
                return _reply(INDETERMINATE, EFFECT)
        answer = _abort_answer(ending)
        if answer is None and not seam.enabled("answer_from_evidence"):
            answer = STOPPED
        return None if answer is None else _reply(answer, EFFECT)

    async def _ask_end(self, command: str, binding: Mapping[str, Any]) -> dict[str, Any] | None:
        """The launcher's reply to the abort's `cancel` or `stop`. A request that was lost, or whose
        reply was, is sent again with its id [``abort_request_retried``]; ``None`` when it is not."""
        if command in self._lost and not seam.enabled("abort_request_retried"):
            return None
        record = self.store.durable_assignment(binding["assignment"])
        pending = record is not None and record["state"] == "pending"
        try:
            reply = launcher_wire.decode_end_reply(await self.request({
                "verb": "cancel" if pending else "stop",
                **{name: binding[name] for name in ("run", "assignment", "epoch")},
                "command": command,
            }))
        except _ASKED_AGAIN:
            self._lost.add(command)
            raise
        self._lost.discard(command)
        return reply

    async def _apply(
        self, command: str, binding: Mapping[str, Any], forward: _Forward
    ) -> dict[str, Any] | None:
        """Give the engine the command, once it is seen ``live``, and read its answer, ``None`` while
        there is none."""
        run_dir = os.path.join(self.run_root, binding["run"])
        reading = launcher_wire.decode_query_reply(await self.query(binding["run"], binding["assignment"]))
        state = reading["state"]
        if forward.begun:
            # read after the launcher's state: an engine replies before its exit record
            found = self._engine_reply(run_dir, command, binding)
            if found is not None:
                return found
            if state in ("exited", "ambiguous"):
                return _reply(INDETERMINATE, LAUNCHER)
        elif state in ENDED:
            return _reply(ENGINE_GONE, LAUNCHER)
        elif state == "ambiguous":
            return _reply(INDETERMINATE, LAUNCHER)
        if state == "live" and not forward.sent:
            forward.begun = True  # whatever becomes of the write
            self._forward(run_dir, command, binding)
            forward.sent = True
            if not seam.enabled("answer_from_evidence"):
                return _reply(OK, LAUNCHER)
        return None

    def _forward(self, run_dir: str, command: str, binding: Mapping[str, Any]) -> None:
        """Put the command in the inbox of its binding's engine. Written again, it is the same file,
        which an engine takes once."""
        command_records.send_command(
            run_dir,
            inbox=binding["epoch"],
            command=command,
            assignment=binding["assignment"],
            epoch=binding["epoch"],
            kind=binding["kind"],
            arguments=binding["arguments"],
            principal=binding["principal"],
            fs=self.fs,
        )

    def _engine_reply(self, run_dir: str, command: str, binding: Mapping[str, Any]) -> dict[str, Any] | None:
        """The reply of the binding's own engine to `command`, ``None`` while there is none to read."""
        path = engine_records.reply_path(run_dir, binding["epoch"], command)
        try:
            found = read_record(path, engine_records.REPLY_FIELDS, self.fs)
            if found is None or (found["command"], found["assignment"], found["epoch"]) != (
                command, binding["assignment"], binding["epoch"]
            ):
                return None
            result = codec.decode_canonical(found["result"].encode("utf-8"))
        except (UnreadableRecord, codec.CodecError) as exc:
            print(f"worker: the reply to command {command!r} cannot be read: {exc}", file=sys.stderr, flush=True)
            return None
        return _reply(found["answer"], ENGINE, result)
