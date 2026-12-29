"""The worker's reading of files for the run service's calls (PRD E.2): a small pool of threads with
small stacks, and the disk budget of each call.

A call's files are a `Body`, one for each `open`. All its disk work runs in a thread of the worker's one
`Pool`, one frame's worth at a time, and never on the event loop. A head that needs more reading than
that takes as many turns of a thread. A call has one task of its own, so at most one read of it waits or
runs; while it waits for its turn on the link, for credit or for growth it holds no thread. A `cancel`
and the loss of the link stop the task and remove a read that still waits.
**A read that hangs keeps its thread until it returns, cancelled or not**
[``hung_read_keeps_its_thread``], so new calls cannot pile up more.

**Each step with the disk has a budget** [``disk_read_is_bounded``], which the call's `open` carries:
one deadline, from the moment the step could begin, over waiting for a thread, reading and the last
check of the file; all the turns of a head are one step. A step that passes it ends its call with
`busy`, and what the thread brings later is dropped. **The last check is made in the step of the last
data frame** (of the head, for an empty body), so that frame is handed over only once the check is done,
with `end` or `error` right behind it.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import sys
import threading
from collections import deque
from collections.abc import Callable, Mapping
from functools import partial
from typing import Any, Protocol, TypeVar

from ralphd.dist.protocol import frames, seam
from ralphd.dist.protocol.clock import Clock
from ralphd.dist.worker.serving import ServedCall

THREADS = 4  # the worker's `read_threads`, left out
STACK_BYTES = 256 * 1024  # of each thread of the pool
M_ARENA_MAX = -8  # the number of glibc's `mallopt` parameter
# the reasons a call ends with
BUSY = "busy"
CHANGED = "changed"  # the file ends before the length its head announced
UNREADABLE = "unreadable"

Result = TypeVar("Result")


class Refused(Exception):
    """A body ends its call with the error `reason`."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class Body(Protocol):
    """What one call reads. `head`, `read` and `check` run in a thread of the pool, one at a time."""

    def head(self) -> tuple[int | None, dict[str, Any]] | None:
        """The body's exact length, None for a follower's, and what its head says of it. None alone when
        one frame's worth was read and the head needs more: it is asked again, in the same step."""

    def read(self, limit: int) -> bytes | None:
        """The next bytes, at most `limit`; none when there is no more for now. None, a follower's alone,
        when one frame's worth was read and it is asked again, in the same step."""

    def mark(self) -> tuple[str, int | None] | None:
        """A follower's alone, after `read` gave none: the cursor up to which all was given, and the
        epoch whose log is complete, after which nothing more comes. Called on the loop."""

    def check(self) -> None:
        """The last check of the file, after its last read; raises `Refused`."""

    async def grown(self) -> None:
        """A follower's alone: return once there may be more than the last read found, also when it came
        before this call. Awaited on the loop, with no thread."""

    def close(self) -> None:
        """Give back what is held; never while a thread is in another method."""


# `operation(arguments)`: the body of one call; it does nothing with the disk yet
Operation = Callable[[Mapping[str, Any]], Body]


class Job:
    def __init__(
        self,
        work: Callable[[], Any],
        loop: asyncio.AbstractEventLoop,
        done: Callable[[Any, BaseException | None], None],
    ) -> None:
        self.work = work
        self.loop = loop
        self.done = done  # told, on the loop, what `work` returned or raised
        self.running = False
        self.abandoned = False  # its thread is no longer one of the pool's
        self.cleanup: Callable[[], None] | None = None  # to run once `work` has returned


def keep_arenas() -> None:
    """Let the process make no further malloc arena. A thread of glibc's that allocates takes one of its
    own otherwise, 64 MiB of address space each, so that a few threads are most of what a process may have
    under a limit on it, and an allocation of the rest of the worker fails. Another C library has no such
    arenas."""
    mallopt = getattr(ctypes.CDLL(None), "mallopt", None)
    if mallopt is not None:
        mallopt(M_ARENA_MAX, 1)


class Pool:
    """A fixed number of daemon threads, which take the waiting jobs in their order. A thread is started
    when a job first needs it, so a hung one never keeps the process from exiting."""

    def __init__(self, threads: int = THREADS) -> None:
        keep_arenas()  # before its first thread
        self.threads = threads
        self.held = 0  # threads of the pool that a job holds now
        self._started = 0
        self._idle = 0
        self._closed = False
        self._jobs: deque[Job] = deque()
        self._turn = threading.Condition()

    def submit(
        self,
        work: Callable[[], Any],
        loop: asyncio.AbstractEventLoop,
        done: Callable[[Any, BaseException | None], None],
    ) -> Job:
        job = Job(work, loop, done)
        with self._turn:
            self._jobs.append(job)
            self._staff()
            self._turn.notify()
        return job

    def drop(self, job: Job) -> None:
        """Its call waits for `job` no more: a waiting one is removed, and a running one keeps its
        thread until it returns [``hung_read_keeps_its_thread``]."""
        with self._turn:
            if job in self._jobs:
                self._jobs.remove(job)
            elif job.running and not job.abandoned and not seam.enabled("hung_read_keeps_its_thread"):
                job.abandoned = True
                self.held -= 1
                self._started -= 1
                self._staff()

    def release(self, job: Job | None, cleanup: Callable[[], None]) -> None:
        """Run `cleanup` now, or once `job` has returned."""
        with self._turn:
            if job is not None and job.running:
                job.cleanup = cleanup
                return
        _quietly(cleanup)

    def close(self) -> None:
        """Start nothing more. A thread ends once its job returns."""
        with self._turn:
            self._closed = True
            self._jobs.clear()
            self._turn.notify_all()

    def _staff(self) -> None:
        """Start a thread, with a small stack, if a job waits for one and the pool is not full."""
        if len(self._jobs) <= self._idle or self._started >= self.threads or self._closed:
            return
        previous = threading.stack_size(STACK_BYTES)
        try:
            threading.Thread(target=self._work, name="ralphd-read", daemon=True).start()
        finally:
            threading.stack_size(previous)
        self._started += 1

    def _work(self) -> None:
        while True:
            with self._turn:
                while not self._jobs and not self._closed:
                    self._idle += 1
                    self._turn.wait()
                    self._idle -= 1
                if not self._jobs:
                    return
                job = self._jobs.popleft()
                job.running = True
                self.held += 1
            result, error = None, None
            try:
                result = job.work()
            except BaseException as exc:  # handed to the call: the thread stays
                error = exc
            with self._turn:
                job.running = False
                abandoned = job.abandoned
                if not abandoned:
                    self.held -= 1
                cleanup, job.cleanup = job.cleanup, None
            if cleanup is not None:
                _quietly(cleanup)
            with contextlib.suppress(RuntimeError):  # the loop is closed: nobody waits
                job.loop.call_soon_threadsafe(job.done, result, error)
            if abandoned:
                return


def _quietly(cleanup: Callable[[], None]) -> None:
    with contextlib.suppress(OSError):
        cleanup()


class Readers:
    """What reads for the calls of a worker, on all its links: the pool and the operations it serves."""

    def __init__(self, pool: Pool, clock: Clock, operations: Mapping[str, Operation] | None = None) -> None:
        self.pool = pool
        self.clock = clock
        self.operations: dict[str, Operation] = dict(operations or {})
        self._running: set[asyncio.Task[None]] = set()

    def serve(
        self, call: ServedCall, operation: str, arguments: Mapping[str, Any], budget: int
    ) -> None:
        """Answer `call` from the body of `operation`, each step with the disk within `budget`
        milliseconds. An operation that is not served is left as it is: it answers its `cancel` alone."""
        if (make := self.operations.get(operation)) is None:
            return
        reading = _Reading(self, call, budget / 1000)
        call.moved = reading.moved.set
        task = asyncio.ensure_future(reading.run(make, arguments))
        call.stopped = lambda: reading.stop(task)
        self._running.add(task)
        task.add_done_callback(self._running.discard)

    def __len__(self) -> int:
        """The calls being read for."""
        return len(self._running)


class _Reading:
    """The reading for one call."""

    def __init__(self, readers: Readers, call: ServedCall, budget: float) -> None:
        self.readers = readers
        self.call = call
        self.budget = budget  # seconds
        self.moved = asyncio.Event()  # the call's credit or its queue changed
        self.job: Job | None = None  # of the latest step

    def stop(self, task: asyncio.Task[None]) -> None:
        """The call wants no more: a read that waits is removed now."""
        if self.job is not None:
            self.readers.pool.drop(self.job)
        task.cancel()

    async def run(self, make: Operation, arguments: Mapping[str, Any]) -> None:
        body: Body | None = None
        try:
            body = make(arguments)
            await self._send(body)
        except Refused as refused:
            self.call.error(refused.reason)
        except Exception as exc:
            print(f"worker: call {self.call.call} failed: {exc!r}", file=sys.stderr, flush=True)
            self.call.error(UNREADABLE)
        finally:
            if body is not None:
                self.readers.pool.release(self.job, body.close)

    async def _send(self, body: Body) -> None:
        def opening() -> tuple[int | None, dict[str, Any], str | None] | None:
            if (said := body.head()) is None:
                return None
            length, about = said
            return length, about, _checked(body) if length == 0 else None

        # one step under one deadline, however many turns of a thread the head needs
        deadline = self.readers.clock.monotonic() + self.budget
        while (opened := await self._step(opening, deadline)) is None:
            pass
        length, about, failed = opened
        self.call.head(length, about)
        if length is None:
            await self._follow(body)
            return
        sent = 0
        while sent < length:
            while not self.call.wants:  # one frame ahead at most, and only with credit for it
                self.moved.clear()
                await self.moved.wait()
            limit = min(frames.MAX_DATA_BYTES, length - sent)

            def frame() -> tuple[bytes, str | None]:
                data = body.read(limit)
                assert data is not None  # only a follower's read takes more turns than one
                return data, _checked(body) if sent + len(data) >= length else None

            data, failed = await self._step(frame)
            if not data:
                raise Refused(CHANGED)
            sent += len(data)
            self.call.data(data)
        # nothing is awaited since the last data frame or the head of an empty body: one turn
        if failed is None:
            self.call.end()
        else:
            self.call.error(failed)

    async def _follow(self, body: Body) -> None:
        """What a follower's body gives, one frame read ahead at most: data, which waits for its credit,
        and a mark when there is no more for now, which waits for none. Returns once the mark names an
        epoch: nothing more is to be read, and the call stays until its `cancel`."""
        clock = self.readers.clock
        said = None  # the latest mark, so that the same is not said again
        while True:
            while self.call.holds_data:
                self.moved.clear()
                await self.moved.wait()
            deadline = clock.monotonic() + self.budget
            while (data := await self._step(partial(body.read, frames.MAX_DATA_BYTES), deadline)) is None:
                pass
            if data:
                self.call.data(data)
                continue
            if (mark := body.mark()) is not None:
                if mark != said:
                    self.call.mark(*mark)
                    said = mark
                if mark[1] is not None:
                    return
            await body.grown()

    async def _step(self, work: Callable[[], Result], deadline: float | None = None) -> Result:
        """One step with the disk, `work` in a thread of the pool, under one deadline from now, or what
        is left of a longer one's until `deadline` [``disk_read_is_bounded``]."""
        loop = asyncio.get_running_loop()
        clock, pool = self.readers.clock, self.readers.pool
        answer: asyncio.Future[Result] = loop.create_future()
        bounded = seam.enabled("disk_read_is_bounded")
        now = clock.monotonic()
        until = now + self.budget if deadline is None else deadline

        def expire() -> None:
            if not answer.done():
                answer.set_exception(Refused(BUSY))

        def done(result: Result, error: BaseException | None) -> None:
            if answer.done():  # after `busy` or a `cancel`: dropped
                return
            if bounded and clock.monotonic() >= until:
                expire()
            elif error is not None:
                answer.set_exception(error)
            else:
                answer.set_result(result)

        timer = clock.call_later(max(until - now, 0), expire) if bounded else None
        self.job = pool.submit(work, loop, done)
        try:
            return await answer
        finally:
            if timer is not None:
                timer.cancel()
            pool.drop(self.job)


def _checked(body: Body) -> str | None:
    """Why the last check of `body` fails, None when it holds."""
    try:
        body.check()
    except Refused as refused:
        return refused.reason
    return None
