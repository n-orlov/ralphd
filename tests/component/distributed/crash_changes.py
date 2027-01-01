"""The crash cases of the facts (PRD A.4, P.14), which the `test_crash_points*.py` modules run: the
product's own controller on stores that `--init` made, with each change asked over the admin line or said by
a played worker on a link of the controller's listener, as its caller does it.

A doomed controller prints what it sends (`SENT`) and what its worker says to it (`SAID`), so that the test
holds every frame and answer that left it against the journal that the next start goes on from.

The cases are split over the modules by subject (`KILLED_IN`, `RESTARTED_IN`), which
`test_crash_points.py` holds to every change, every kill and every step of the restart.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

from ralphd.dist.controller import admin_server, links, opening, start
from ralphd.dist.controller.ledger import Ledger
from ralphd.dist.protocol import codec, frames, transport
from ralphd.dist.protocol.manifest import record_digest
from ralphd.dist.store import journal, mark, startup
from ralphd.testing.distfake import crashes, manifests
from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake import opening as played
from ralphd.testing.distfake.crashes import KILL, LOST, CrashFilesystem, Loss, Point
from tests.component.distributed.killed_controllers import Stores, killed, patched
from tests.event_wait import wait_bound, wait_for_event_async

SENT, SAID, BASE = "sent ", "said ", "base "
RUN, OTHER_RUN = "run-1", "run-2"
REQUEST = "r-change"  # of the change itself, where it is asked over the admin line
NOTE = "c-1"

# P.14: (the point, what the power loses, the entries of the journal and of the mark that are left of a
# change that would be the third entry)
KILLS = {
    "decided": (crashes.DECIDED, None, (2, 2)),
    "decided-power-loss": (crashes.DECIDED, LOST, (2, 2)),
    "appended-whole": (crashes.APPENDED, None, (3, 2)),
    "appended-lost": (crashes.APPENDED, LOST, (2, 2)),
    "appended-torn": (crashes.APPENDED, Loss("torn"), (2, 2)),
    "appended-kept-by-the-power-loss": (crashes.APPENDED, Loss("kept"), (3, 2)),
    "journalled": (crashes.JOURNALLED, None, (3, 2)),
    "journalled-power-loss": (crashes.JOURNALLED, LOST, (3, 2)),
    "marked": (crashes.MARKED, None, (3, 3)),
    "marked-power-loss": (crashes.MARKED, LOST, (3, 3)),
    "committed": (crashes.COMMITTED, None, (3, 3)),
    "committed-power-loss": (crashes.COMMITTED, LOST, (3, 3)),
}


def say(line: str) -> None:
    print(line, flush=True)


class Machine:
    """node-a's worker, played on the worker listener of one controller."""

    def __init__(self, url: str, catalogue: str, *, attempt: int = 0, record: Callable[[str], None]) -> None:
        self.url, self.catalogue, self.attempt = url, catalogue, attempt
        self.record = record
        self.heard: list[dict[str, Any]] = []
        self.connection: Any = None
        self.number = self.link_id = 0

    async def link(self, *entries: dict[str, Any]) -> None:
        """A new link whose inventory is `entries`, up to its `welcome`."""
        await self.drop()
        self.attempt += 1
        self.number = 0
        self.connection = await transport.dial(self.url)
        hello = manifests.hello(entries, attempt=self.attempt, catalogue=self.catalogue, generation=1)
        self.record(SAID + hello)
        await played.say_hello(self.connection, hello)
        self.link_id = (await self.hear("welcome"))["link"]

    async def drop(self) -> None:
        if self.connection is not None:
            await self.connection.close()
            self.connection = None

    async def say(self, frame_type: str, **fields: Any) -> int:
        """One numbered frame; its number."""
        self.number += 1
        text = frames.encode_frame(
            frame_type, link=self.link_id, attempt=self.attempt, number=self.number, **fields
        ).decode()
        self.record(SAID + text)
        await self.connection.send(text, text=True)
        return self.number

    async def beat(self) -> None:
        """A heartbeat, which has no number."""
        text = frames.encode_frame("heartbeat", link=self.link_id, attempt=self.attempt).decode()
        self.record(SAID + text)
        await self.connection.send(text, text=True)

    async def hear(self, *types: str) -> dict[str, Any]:
        """The next frame of one of `types`; what comes before it is kept in `heard` too."""
        while True:
            frame = codec.decode(await asyncio.wait_for(transport.recv_text(self.connection), wait_bound()))
            self.heard.append(frame)
            if frame["type"] in types:
                return frame

    async def acked(self, number: int) -> None:
        while number not in [one["number"] for one in (await self.hear("link_ack"))["dispositions"]]:
            pass


class World:
    """One controller with its admin verbs and node-a's worker."""

    def __init__(self, controller: Any, ledger: Any, stores: Any, url: str, **machine: Any) -> None:
        self.controller, self.ledger, self.stores = controller, ledger, stores
        self.admin = admin_server.Admin(controller, ledger, catalogue=str(stores.catalogue))
        conn = sqlite3.connect(f"file:{stores.catalogue}?mode=ro", uri=True)
        try:
            [catalogue] = conn.execute("SELECT catalogue_id FROM catalogue_meta").fetchone()
        finally:
            conn.close()
        self.machine = Machine(url, catalogue, **machine)
        self.asking: asyncio.Future[Any] | None = None  # a command that is still to be answered

    async def ask(self, verb: str, request: str, **args: Any) -> dict[str, Any]:
        answer = await self.admin.handle(socket_line.line({"verb": verb, "id": request, **args}))
        assert answer["ok"], answer
        self.machine.record(SENT + codec.canonical_dumps({"type": "answer", "id": request, "verb": verb}).decode())
        return answer


@contextlib.asynccontextmanager
async def world(controller: Any, ledger: Any, stores: Any, *, record_contacts: bool = False, **machine: Any):
    """A `World` over the worker listener, as `serve_forever` opens it. That commits each second's contact
    with a linked node too; here only with `record_contacts`, so that a case makes its own changes alone."""
    deadline = wait_bound()
    handler = functools.partial(links.serve_link, controller, ledger, deadline, record_contacts=record_contacts)
    watcher = opening.Openings(controller, ledger, deadline)
    async with transport.listen(handler, "127.0.0.1", 0, watcher=watcher) as server:
        made = World(controller, ledger, stores, f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}", **machine)
        try:
            yield made
        finally:
            await made.machine.drop()


# --- what the worker says of an assignment --------------------------------------------------------------


def _ids(assigned: dict[str, Any]) -> dict[str, Any]:
    return {name: assigned[name] for name in ("run", "epoch", "assignment")}


def held(assigned: dict[str, Any], state: str = "live", final: int | None = None) -> dict[str, Any]:
    """The inventory's entry of the assignment that the frame `assigned` handed out."""
    changes = {
        name: assigned[name]
        for name in ("run", "assignment", "job", "epoch", "node", "installation", "catalogue", "generation")
    }
    changes["sha256"] = record_digest(assigned["payload"].encode(), assigned["sha256"])
    changes["state"] = state
    changes["lock"] = {"reading": "own", "holder": {name: assigned[name] for name in ("assignment", "epoch")}}
    if final is not None:
        changes.update(
            state="finished", completion=_tuple(assigned, final), lock={"reading": "free", "holder": None},
            launcher=_exited(),
        )
    return manifests.assignment_entry(**changes)


def _tuple(assigned: dict[str, Any], final: int) -> dict[str, Any]:
    return {
        "assignment": assigned["assignment"], "epoch": assigned["epoch"], "outcome": "succeeded", "evidence": "child",
        "final": final,
    }


def _exited() -> dict[str, Any]:
    return manifests.launcher("exited", outcome="succeeded", evidence="child")


async def register(world: World, node: str = "node-a", request: str = "r-node") -> None:
    await world.ask("register", request, node=node, identity=manifests.NODES[node])


async def submit(world: World, run: str = RUN, request: str = "r-submit") -> None:
    await world.ask("submit", request, run=run, payload={}, node="node-a")


async def handed_out(world: World) -> dict[str, Any]:
    """node-a is registered and linked, and has heard the assignment of run-1."""
    await register(world)
    await world.machine.link()
    await submit(world)
    return await world.machine.hear("assignment")


async def accepted(world: World) -> dict[str, Any]:
    assigned = await handed_out(world)
    await world.machine.acked(await world.machine.say("accepted", **_ids(assigned)))
    return assigned


def note(world: World) -> Awaitable[dict[str, Any]]:
    return world.ask("command", NOTE, run=RUN, kind="note", arguments={})


def result(assigned: dict[str, Any]) -> dict[str, Any]:
    return {**_ids(assigned), "command": NOTE, "answer": "ok", "result": {}, "source": "engine"}


# --- the changes --------------------------------------------------------------------------------------
# Each has a `setup`, whose frames and answers have left the controller when it returns, the `act` that
# makes the one counted change that is judged, and `again`: what the callers do after the next start.


async def _ready(world: World) -> None:
    await register(world)


async def _act_node(world: World, _: None) -> None:
    await register(world, "node-b", REQUEST)


async def _again_node(world: World, _: None) -> None:
    await register(world, "node-b", REQUEST)


async def _act_unsaid(world: World, _: None) -> None:
    await submit(world, RUN, REQUEST)


async def _again_unsaid(world: World, _: None) -> None:
    await submit(world, RUN, REQUEST)


async def _queued(world: World) -> None:
    await register(world)
    await submit(world)


async def _act_reserve(world: World, _: None) -> None:
    await world.machine.link()
    await world.machine.hear("assignment")


async def _again_reserve(world: World, _: None) -> None:
    await world.machine.link()
    await world.machine.hear("assignment", "resend")


async def _act_accept(world: World, assigned: dict[str, Any]) -> None:
    await world.machine.acked(await world.machine.say("accepted", **_ids(assigned)))


async def _again_accept(world: World, assigned: dict[str, Any]) -> None:
    await world.machine.link(held(assigned, "pending"))
    await world.machine.acked(await world.machine.say("accepted", **_ids(assigned)))


async def _finish(world: World, assigned: dict[str, Any], final: int) -> None:
    said = await world.machine.say(
        "finished", run=assigned["run"], tuple=_tuple(assigned, final), launcher=_exited()
    )
    await world.machine.acked(said)


async def _act_verdict(world: World, assigned: dict[str, Any]) -> None:
    await _finish(world, assigned, 0)


async def _again_verdict(world: World, assigned: dict[str, Any]) -> None:
    await world.machine.link(held(assigned))
    await _finish(world, assigned, 0)


async def _act_command(world: World, _: dict[str, Any]) -> None:
    await note(world)  # no answer: the kill comes first


async def _again_command(world: World, assigned: dict[str, Any]) -> None:
    await world.machine.link(held(assigned))
    asked = asyncio.ensure_future(note(world))
    await world.machine.hear("command", "lookup")
    await world.machine.acked(await world.machine.say("result", **result(assigned)))
    assert (await asked)["ok"]


async def _commanded(world: World) -> dict[str, Any]:
    assigned = await accepted(world)
    asked = asyncio.ensure_future(note(world))
    await world.machine.hear("command")
    world.asking = asked  # answered only by the change itself
    return assigned


async def _act_answer(world: World, assigned: dict[str, Any]) -> None:
    await world.machine.acked(await world.machine.say("result", **result(assigned)))


async def _again_answer(world: World, assigned: dict[str, Any]) -> None:
    await world.machine.link(held(assigned))
    await world.machine.acked(await world.machine.say("result", **result(assigned)))
    assert (await note(world))["ok"]


def _mismatched(assigned: dict[str, Any]) -> dict[str, Any]:
    return {**_ids(assigned), "run": OTHER_RUN}


async def _act_hold(world: World, assigned: dict[str, Any]) -> None:
    await world.machine.acked(await world.machine.say("live", **_mismatched(assigned)))


async def _again_hold(world: World, assigned: dict[str, Any]) -> None:
    await world.machine.link(held(assigned))
    await _act_hold(world, assigned)


async def finished_short(world: World, final: int = 1) -> dict[str, Any]:
    """The tuple is taken and the `final` events of its history are still to come; the last makes the
    verdict."""
    assigned = await accepted(world)
    await _finish(world, assigned, final)
    return assigned


async def _events(world: World, assigned: dict[str, Any]) -> None:
    await world.machine.say("events", **_ids(assigned), events=[{"seq": 1, "content": {"n": 1}}])
    while (await world.machine.hear("event_ack"))["position"] != 1:
        pass


async def _again_last_event(world: World, assigned: dict[str, Any]) -> None:
    await world.machine.link(held(assigned, final=1))
    await _events(world, assigned)


async def _unheard(world: World) -> dict[str, Any]:
    """The assignment is handed out, and its link ends before the worker says that it accepts it."""
    assigned = await handed_out(world)
    await world.machine.drop()
    await wait_for_event_async(lambda: not world.controller.links or None, what="the end of the link")
    return assigned


async def _act_inventory(world: World, assigned: dict[str, Any]) -> None:
    await world.machine.link(held(assigned))


class Change(NamedTuple):
    fact: str | None  # the fact that the change is judged by; None for one without facts
    setup: Callable[[World], Awaitable[Any]]
    act: Callable[[World, Any], Awaitable[None]]
    again: Callable[[World, Any], Awaitable[None]]
    where: dict[str, Any] = {}  # what else the fact holds, to tell it from those of the setup
    mixed: bool = False  # its entry holds statements that P.2.1 excepts beside the counted ones


CHANGES: dict[str, Change] = {
    "node": Change("node", _ready, _act_node, _again_node, {"name": "node-b"}),
    "reserve": Change("reserve", _queued, _act_reserve, _again_reserve, {"run": RUN}),
    "accept": Change("accept", handed_out, _act_accept, _again_accept, {"run": RUN}),
    "verdict": Change("verdict", accepted, _act_verdict, _again_verdict, {"run": RUN}),
    "command": Change("command", accepted, _act_command, _again_command, {"command": NOTE}),
    "command_answer": Change("command_answer", _commanded, _act_answer, _again_answer, {"command": NOTE}),
    "hold": Change("hold", accepted, _act_hold, _again_hold, {"run": RUN, "cause": "execution_mismatch"}),
    "no-fact": Change(None, _ready, _act_unsaid, _again_unsaid),
    "last-event-with-its-verdict": Change(
        "verdict", finished_short, _events, _again_last_event, {"run": RUN}, mixed=True
    ),
    "inventory-with-an-acceptance": Change(
        "accept", _unheard, _act_inventory, _act_inventory, {"run": RUN}, mixed=True
    ),
}


def held_in(change: Change, entries: tuple[journal.Entry, ...]) -> list[journal.Entry]:
    """The entries that hold the change, one for each time it is there."""
    if change.fact is None:  # the job of the run, which no fact says
        return [
            entry for entry in entries
            for one in entry.statements if one.sql.startswith("INSERT INTO jobs") and RUN in one.params
        ]
    wanted = {"fact": change.fact, **change.where}
    return [
        entry for entry in entries for fact in entry.facts
        if all(fact.get(key) == value for key, value in wanted.items())
    ]


# --- the oracle -----------------------------------------------------------------------------------------


def _fact(entries: tuple[journal.Entry, ...], name: str, **holds: Any) -> bool:
    return any(
        fact["fact"] == name and all(fact[key] == value for key, value in holds.items())
        for entry in entries for fact in entry.facts
    )


def _statements(entries: tuple[journal.Entry, ...], start_: str) -> list[journal.Statement]:
    return [one for entry in entries for one in entry.statements if one.sql.startswith(start_)]


def _events_held(entries: tuple[journal.Entry, ...], run: str, epoch: int) -> int:
    return sum(tuple(one.params[:2]) == (run, epoch) for one in _statements(entries, "INSERT INTO events"))


def _tuple_is_held(entries: tuple[journal.Entry, ...], run: str, said: dict[str, Any]) -> bool:
    """Whether the completion tuple `said` is in the journal, and its verdict too once its history is."""
    taken = any(
        said["assignment"] in one.params for one in _statements(entries, "INSERT OR IGNORE INTO completion_pending")
    )
    due = _events_held(entries, run, said["epoch"]) >= said["final"]
    return taken and (not due or _fact(entries, "verdict", run=run, epoch=said["epoch"]))


def _reported_is_held(entries: tuple[journal.Entry, ...], reported: dict[str, Any]) -> bool:
    """Whether what an inventory's entry says is in the journal: that the assignment was accepted, and its
    completion tuple where it has one."""
    if reported["entry"] != "assignment" or reported["buffered"] is not None or reported["commands"]:
        raise AssertionError(f"the oracle has no rule for the inventory's entry {reported!r}")
    return _fact(entries, "accept", assignment=reported["assignment"]) and (
        reported["completion"] is None or _tuple_is_held(entries, reported["run"], reported["completion"])
    )


def _welcome_is_held(entries: tuple[journal.Entry, ...], frame: dict[str, Any], hello: dict[str, Any]) -> bool:
    """A `welcome` answers the inventory of its `hello`: it says that every entry of it is taken, and the
    position up to which the events of each are."""
    if hello["evidence"] or hello["watermarks"]:
        raise AssertionError("the oracle has no rule for an inventory's evidence and watermarks")
    return all(_reported_is_held(entries, one) for one in hello["entries"]) and all(
        _events_held(entries, one["run"], one["epoch"]) >= one["position"] for one in frame["positions"]
    )


def _acked_is_held(entries: tuple[journal.Entry, ...], frame: dict[str, Any]) -> bool:
    """Whether what the acknowledged frame `frame` of the worker said is in the journal."""
    match frame["type"]:
        case "accepted":
            return _fact(entries, "accept", assignment=frame["assignment"])
        case "finished":
            return _tuple_is_held(entries, frame["run"], frame["tuple"])
        case "result":
            return _fact(entries, "command_answer", command=frame["command"])
        case "live":  # the one that contradicts: it is recorded as a hold
            return _fact(entries, "hold", run=RUN)
        case "events":
            return _events_held(entries, frame["run"], frame["epoch"]) >= max(one["seq"] for one in frame["events"])
    raise AssertionError(f"the oracle has no rule for an acknowledged {frame['type']!r}")


def unheld(lines: list[str], entries: tuple[journal.Entry, ...]) -> list[str]:
    """The frames and answers that left the controller and that `entries` do not hold. `lines` are what the
    doomed process printed, `sent` and `said` in their order."""
    said: dict[tuple[int, int], dict[str, Any]] = {}
    hellos: dict[int, dict[str, Any]] = {}
    lost = []
    for line in lines:
        if line.startswith(SAID):
            frame = codec.decode(line.removeprefix(SAID))
            if frame["type"] == "hello":
                hellos[frame["attempt"]] = frame
            else:
                said[frame["link"], frame["number"]] = frame
        if not line.startswith(SENT):
            continue
        frame = codec.decode(line.removeprefix(SENT))
        match frame["type"]:
            case "heartbeat":
                kept = True  # it has no content
            case "proceed":  # only a registered node is let in, and the played worker is node-a's
                kept = _fact(entries, "node", installation=manifests.NODES["node-a"])
            case "welcome":
                kept = _welcome_is_held(entries, frame, hellos[frame["attempt"]])
            case "answer" if frame["verb"] == "command":  # its caller is told the worker's result
                kept = _fact(entries, "command_answer", command=frame["id"])
            case "answer":
                kept = any(frame["id"] in one.params for one in _statements(entries, "INSERT"))
            case "assignment" | "resend":
                kept = _fact(entries, "reserve", assignment=frame["assignment"])
            case "command" | "lookup":
                kept = _fact(entries, "command", command=frame["command"])
            case "link_ack":
                kept = all(
                    _acked_is_held(entries, said[frame["link"], one["number"]]) for one in frame["dispositions"]
                )
            case "event_ack":
                kept = _events_held(entries, frame["run"], frame["epoch"]) >= frame["position"]
            case other:
                raise AssertionError(f"the oracle has no rule for a sent {other!r}")
        if not kept:
            lost.append(line)
    return lost


def sent_assignment(lines: list[str]) -> dict[str, Any] | None:
    """The `assignment` frame that the doomed process sent, if it sent one."""
    sent = [codec.decode(line.removeprefix(SENT)) for line in lines if line.startswith(SENT)]
    return next((frame for frame in sent if frame["type"] == "assignment"), None)


# --- the processes --------------------------------------------------------------------------------------


def send_and_record(record: Callable[[str], None]) -> Callable[[Any, str], Awaitable[None]]:
    """`transport.send_text` that records each text frame as it is handed to the socket. The played
    worker's own frames go past this, by its connection."""
    real = transport.send_text

    async def send_text(connection: Any, text: str) -> None:
        record(SENT + text)
        await real(connection, text)

    return send_text


def reach_committed(fs: Any, ledger: Any) -> None:
    """The point `committed` of P.2.2, where a change that made an entry has returned and no effect is out."""
    real = ledger.transition
    records = ledger._records

    def transition(decide):
        before = records.journal.position
        committed = real(decide)
        if records.journal.position > before:
            fs.reach("committed")
        return committed

    ledger.transition = transition


@dataclass(frozen=True)
class Doomed:
    """What a doomed process printed."""

    lines: list[str]
    base: int  # the entries of the journal when the change was asked

    @classmethod
    def of(cls, output: str) -> Doomed:
        lines = output.splitlines()
        [base] = [int(line.removeprefix(BASE)) for line in lines if line.startswith(BASE)]
        return cls(lines, base)


def changing(root: str, name: str, kill: str) -> None:
    """The doomed controller of one case: on the stores under `root`, it makes the change `name` and is
    killed at the `kill` of `KILLS`. It prints what it sends."""
    stores = Stores(Path(root), made=True)
    fs = stores.filesystem()
    change = CHANGES[name]
    point, loss, _ = KILLS[kill]
    transport.send_text = send_and_record(say)

    async def serve(controller, ledger) -> None:
        reach_committed(fs, ledger)
        async with world(controller, ledger, stores, record=say) as made:
            kept = await change.setup(made)
            say(f"{BASE}{ledger._records.journal.position}")
            fs.arm(point, loss, end=KILL)
            await change.act(made, kept)
            await asyncio.sleep(wait_bound())  # the kill ends this process

    stores.start(serve, fs=fs)


def change_made(stores: Stores, name: str, lines: list[str]) -> int:
    """A controller that nothing kills makes the change `name`. `lines` takes what it sends and what its
    worker says, up to the change's own effects; the entries of the journal when the change was asked."""
    change = CHANGES[name]
    base = 0

    async def serve(controller, ledger) -> None:
        nonlocal base
        async with world(controller, ledger, stores, record=lines.append) as made:
            kept = await change.setup(made)
            base = ledger._records.journal.position
            acting = asyncio.ensure_future(change.act(made, kept))
            if name == "command":  # its caller waits for the worker, which has not answered yet
                await made.machine.hear("command")
                acting.cancel()
                await asyncio.wait([acting])
            else:
                await acting
            if made.asking is not None:
                await made.asking

    assert stores.start(serve) == 0
    return base


# --- what a case judges -------------------------------------------------------------------------------


def _committed(stores: Stores, number: str) -> int:
    conn = sqlite3.connect(f"file:{stores.catalogue}?mode=ro", uri=True)
    try:
        return conn.execute(f"SELECT {number}").fetchone()[0]
    finally:
        conn.close()


def _generations(lines: list[str]) -> list[int]:
    """The catalogue generations that the frames sent have named."""
    sent = [codec.decode(line.removeprefix(SENT)) for line in lines if line.startswith(SENT)]
    return [frame["generation"] for frame in sent if "generation" in frame]


def started_twice(stores: Stores, name: str, doomed: Doomed, survives: bool) -> None:
    """Two ordinary starts, each of which holds what survived of the change, once, and everything that left
    the doomed controller. Then the callers do theirs again, and the change is there once."""
    change = CHANGES[name]

    def judge(ledger: Ledger, times: int) -> None:
        entries = journal.read(str(stores.journal)).entries
        assert [entry.position for entry in entries] == list(range(1, len(entries) + 1))
        assert len(held_in(change, entries)) == times
        assert _committed(stores, "position FROM catalogue_meta") == len(entries)
        if name == "last-event-with-its-verdict":
            assert _committed(stores, "COUNT(*) FROM events") == times

    async def first(controller, ledger) -> None:
        judge(ledger, survives)
        # also of a change that P.2.1 excepts, which the catalogue alone holds
        named = _generations(doomed.lines)
        assert _committed(stores, "generation FROM catalogue_meta") >= max(named, default=0)
        assert unheld(doomed.lines, journal.read(str(stores.journal)).entries) == []

    async def second(controller, ledger) -> None:
        judge(ledger, survives)
        redone: list[str] = []
        # past every attempt of the doomed controller's links
        async with world(controller, ledger, stores, attempt=10, record=redone.append) as made:
            await change.again(made, sent_assignment(doomed.lines))
            redone += [SENT + codec.canonical_dumps(frame).decode() for frame in made.machine.heard]
        judge(ledger, 1)
        entries = journal.read(str(stores.journal)).entries
        assert unheld(doomed.lines, entries) == [] and unheld(redone, entries) == []
        assert any(line.startswith(SAID) for line in redone) or name in ("node", "no-fact", "reserve",
                                                                           "inventory-with-an-acceptance")

    assert stores.start(first) == 0
    assert stores.start(second) == 0


# which changes each module kills a controller in
KILLED_IN = {
    "test_crash_points": ("last-event-with-its-verdict", "inventory-with-an-acceptance"),
    "test_crash_points_assignments": ("node", "reserve", "accept", "verdict", "no-fact"),
    "test_crash_points_commands": ("command", "command_answer", "hold"),
}


def kill_at_each_point(root: Path, name: str, kill: str) -> None:
    """One case: the change `name` killed at `kill`, and the two starts after it."""
    stores = Stores(root, node_auth="none")

    doomed = Doomed.of(killed(changing, root, name, kill))

    _, loss, (entries, marked) = KILLS[kill]
    survives = entries == 3  # `KILLS` counts for a change that would be the third entry
    found = journal.read(str(stores.journal))
    assert len(found.entries) == doomed.base + survives
    assert mark.read(str(stores.mark)).entries == doomed.base + (marked == 3)
    assert (found.bad is not None) is (loss == Loss("torn"))
    if survives and CHANGES[name].mixed:
        assert {one.counted for one in found.entries[-1].statements} == {True, False}
    started_twice(stores, name, doomed, survives)


# --- a second kill at each step of the restart (P.3, P.14) --------------------------------------------

# what the first kill left: (the kill, whether the entry is there)
LEFT = {"torn-tail": ("appended-torn", False), "an-entry-past-the-mark": ("appended-whole", True)}


def _seam(step: str, file: str, **options) -> Point:
    return Point(f"{step}-{file}", step, file, **options)


# a step of the restart that the seam sees: the operation on the file
SEAM_STEPS = {
    "mark-read": _seam("read_open", mark.NAME),
    "journal-read": _seam("read_open", journal.NAME),
    "tail-cut": _seam("truncate", journal.NAME),
    "journal-synced": _seam("fsync", journal.NAME),
    "journal-directory-synced": _seam("fsync_dir", journal.NAME),
    "mark-written": _seam("write", mark.NAME),
    "mark-renamed": crashes.MARK_RENAMED,
    "mark-durable": crashes.MARKED,
}
# and one it does not see: where the start calls this function, before it or after it
CALL_STEPS = {
    "journal-locked": (start, "take_lock", "before"),
    "locked": (start, "_judge", "before"),
    "judged": (start, "_settle", "before"),
    "row14-open": (startup, "set_position", "in-row14"),
    "row14-applied": (startup, "apply_last_entry", "after"),
}
# in the order a start passes them. Opening the outages comes with package 15, and its step here with it
STEPS = (
    "journal-locked", "locked", "mark-read", "journal-read", "judged", "tail-cut", "journal-synced",
    "journal-directory-synced", "mark-written", "mark-renamed", "mark-durable", "row14-open", "row14-applied",
    "settled",
)
ONLY = {"tail-cut": "torn-tail", "row14-open": "an-entry-past-the-mark", "row14-applied": "an-entry-past-the-mark"}
# the steps at which the entry that no sync confirmed can still be lost
BEFORE_THE_SYNC = STEPS[: STEPS.index("journal-synced")]
RESTARTS = [
    (left, step, loss)
    for left in LEFT for step in STEPS if ONLY.get(step, left) == left for loss in (False, True)
]
# what each module's second kills find: what the first kill left
RESTARTED_IN = {"test_crash_points_restart": "torn-tail", "test_crash_points_row14": "an-entry-past-the-mark"}
# the change whose first kill leaves those states: of both kinds, so that row 14 has the history to apply
RESTARTED = "last-event-with-its-verdict"


def _arm_restart(fs: CrashFilesystem, step: str, loss: Loss | None) -> None:
    """Have the start that follows killed at `step`."""
    if step in SEAM_STEPS:
        fs.arm(SEAM_STEPS[step], loss, end=KILL)
        return
    fs.arm(Point(step), loss, end=KILL)
    if step == "settled":
        return  # the start's `serve` says it
    module, function, when = CALL_STEPS[step]

    def around(real, *args, **kwargs):
        if when == "before":
            fs.reach(step)
        done = real(*args, **kwargs)
        if when == "after":
            fs.reach(step)
        return done

    if when != "in-row14":
        patched(module, function, around)
        return

    def in_row14(real, *args, **kwargs):
        # the trial of the entry on a private copy sets a position too: this is the catalogue's own
        patched(module, function, lambda set_position, *one: (set_position(*one), fs.reach(step)))
        return real(*args, **kwargs)

    patched(startup, "apply_last_entry", in_row14)


def restarting(root: str, step: str, loss: str) -> None:
    """The doomed start of one case: an ordinary start on what the first kill left, killed at `step`."""
    stores = Stores(Path(root), made=True)
    fs = stores.filesystem()
    _arm_restart(fs, step, LOST if loss == "True" else None)

    async def serve(controller, ledger) -> None:
        fs.reach("settled")

    stores.start(serve, fs=fs)


def restarts_of(module: str) -> list[tuple[str, str, bool]]:
    return [case for case in RESTARTS if case[0] == RESTARTED_IN[module]]


def restart_id(case: tuple[str, str, bool]) -> str:
    left, step, loss = case
    return f"{left}-{step}-{'power-loss' if loss else 'killed'}"


def kill_in_the_restart(root: Path, left: str, step: str, loss: bool) -> None:
    """One case: the stores that a first kill left, a start on them killed at `step`, and the two starts
    after it."""
    stores = Stores(root, node_auth="none")
    kill, there = LEFT[left]
    doomed = Doomed.of(killed(changing, root, RESTARTED, kill))

    killed(restarting, root, step, loss)

    survives = there and not (loss and step in BEFORE_THE_SYNC)
    assert len(journal.read(str(stores.journal)).entries) == doomed.base + survives
    started_twice(stores, RESTARTED, doomed, survives)
