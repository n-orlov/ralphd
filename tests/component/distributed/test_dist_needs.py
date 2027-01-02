"""Which files of the authority directory a worker's inventory cannot do without (PRD P.6).

A scan fails for a permit with a read error of an unfinished assignment, and for any other file there that
cannot be read or is damaged and is needed to complete a record, decide a start or take a refusal's stop;
a damaged permit alone fails none. What is needed ends: no file of a finished record fails a scan, but one
whose failed check barred an acceptance is needed until a scan reads it or finds it gone, the worker
restarts or the installation is retired. Nothing of a need is stored. And no listing that misses a file
being replaced completes a record, answers an abort, drops a stop, ends a need or passes an inventory.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.lock import try_lock_file
from ralphd.dist.protocol import authority_dir
from ralphd.dist.protocol.authority_dir import AuthorityDir
from ralphd.dist.protocol.durable import UnreadableRecord
from ralphd.dist.worker.scan import Scanner
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.launcher_answers import ScriptedLauncher
from tests.component.distributed import test_permit as permits
from tests.component.distributed import test_refusal as refusals
from tests.component.distributed.test_dist_worker_pace import syncs_not_made
from tests.component.distributed.test_refusal import (
    BINDING,
    ID,
    NAMES,
    NEW,
    OTHER,
    RUN,
    STOPS,
    Node,
    assert_abort_answered,
    inventory,
    node_of,
)

pytestmark = pytest.mark.component

NEXT = manifests.assignment_frame(1, epoch=2, assignment="a-3")  # the resume of the first run
FILES = ("assignment", "permit", "refusal", "refusal_beside", "fence", "floor", "retirement", "retirement_beside")
UNREADABLE = ("damaged", "read_error")


@pytest.fixture(autouse=True)
def unsynced(monkeypatch: pytest.MonkeyPatch) -> None:
    syncs_not_made(monkeypatch)


def written(node: Node, name: str) -> Path:
    """Store the file of `name` that concerns the first assignment, and say where it is."""
    authority = node.authority
    refusal = {**NAMES, "kind": "stop", "reason": "copy"}
    retirement = {"reason": "removed", "stops": STOPS[:1]}
    if name == "assignment":
        return Path(authority.path_of(authority_dir.ASSIGNMENT, {"run": RUN, "assignment": ID}))
    if name == "permit":
        return Path(authority.path_of(authority_dir.PERMIT, NAMES))
    if name.startswith("refusal"):
        node.held(lambda held: held.refuse(refusal))
        path = Path(authority.path_of(authority_dir.REFUSAL, NAMES))
        if name == "refusal_beside":
            node.held(lambda held: held.refuse({**refusal, "reason": "again"}))
            path = path.with_name(path.stem + ".1.json")
        return path
    if name == "fence":
        node.held(lambda held: held.raise_fence(RUN, 1))
        return Path(authority.path_of(authority_dir.FENCE, NAMES))
    if name == "floor":
        authority.raise_floor(RUN, 1)
        return Path(authority.path_of(authority_dir.FLOOR, NAMES))
    node.held(lambda held: held.retire(retirement))
    path = Path(authority.path_of(authority_dir.RETIREMENT, {}))
    if name == "retirement_beside":
        node.held(lambda held: held.retire({**retirement, "reason": "again"}))
        path = path.with_name("retirement.1.json")
    assert path.exists()
    return path


def spoil(node: Node, path: Path, how: str) -> Callable[[], None]:
    """Make the file unreadable as `how` says, and what repairs it."""
    whole = path.read_bytes()
    if how == "damaged":
        path.write_bytes(whole[:-2])
        return lambda: path.write_bytes(whole) and None
    node.fs.failing = lambda step, tried: step == "open_read" and tried == str(path)
    return node.fs.live


async def failed(node: Node) -> str | None:
    return (await inventory(node))[0]


# ---- the lock ----------------------------------------------------------------------------------------


async def test_the_authority_lock_is_let_go_before_the_launcher_is_asked_anything(tmp_path) -> None:
    node = await node_of(tmp_path)
    lock = str(Path(node.authority.path) / authority_dir.LOCK_FILE)
    asked: list[bool] = []

    def free() -> None:
        taken = try_lock_file(lock)
        asked.append(taken is not None)
        if taken is not None:
            taken.release()

    async def bind() -> None:
        free()

    launcher = ScriptedLauncher()

    async def query(run: str, assignment: str) -> dict:
        free()
        return await launcher.query(run, assignment)

    async def keep(message: str) -> None:
        pass

    scanner = Scanner(
        store=node.records, bind=bind, query=query, run_root=node.tmp_path / "runs", node="node-a",
        identity="inst-a", clock=node.clock,
    )

    assert (await scanner.hello(1, keep)).failed is None

    assert len(asked) > 1 and all(asked)


# ---- needed by an unfinished record ------------------------------------------------------------------


@pytest.mark.parametrize("how", UNREADABLE)
@pytest.mark.parametrize("name", FILES)
async def test_a_file_that_an_unfinished_record_needs_fails_the_inventory_while_it_cannot_be_read(
    tmp_path, name: str, how: str
) -> None:
    node = await node_of(tmp_path)
    path = written(node, name)
    repair = spoil(node, path, how)
    damaged = path.read_bytes()
    node.restart()

    first, second = await failed(node), await failed(node)

    if (name, how) == ("permit", "damaged"):
        assert (first, second) == (None, None)  # it counts as consumed
    else:
        assert str(path) in first and second == first
    assert path.read_bytes() == damaged
    repair()
    assert await failed(node) is None


@pytest.mark.parametrize("how", UNREADABLE)
@pytest.mark.parametrize("name", FILES)
async def test_no_file_of_a_finished_record_fails_an_inventory(tmp_path, name: str, how: str) -> None:
    node = await node_of(tmp_path)
    path = written(node, name)
    assert await failed(node) is None
    await node.records.finish(ID, manifests.completion(1))
    await node.records.finish(OTHER[1], manifests.completion(2))
    spoil(node, path, how)

    assert await failed(node) is None  # what was needed has ended
    node.restart()
    assert await failed(node) is None


@pytest.mark.parametrize("name", ["assignment", "refusal"])
async def test_a_file_whose_assignment_cannot_be_told_is_needed(tmp_path, name: str) -> None:
    node = await node_of(tmp_path)
    if name == "assignment":
        node.held(lambda held: held.assign(NEW))
        path = Path(node.authority.path_of(authority_dir.ASSIGNMENT, NEW))
    else:
        refusal = {"run": NEW["run"], "epoch": 1, "assignment": NEW["assignment"], "kind": "stop", "reason": "copy"}
        node.held(lambda held: held.refuse(refusal))
        path = Path(node.authority.path_of(authority_dir.REFUSAL, refusal))
    repair = spoil(node, path, "damaged")

    assert str(path) in await failed(node)
    assert node.records.assignment(NEW["assignment"]) is None
    repair()
    assert await failed(node) is None


async def test_a_directory_that_cannot_be_listed_fails_the_inventory(tmp_path) -> None:
    node = await node_of(tmp_path)
    root = str(Path(node.authority.path) / "refusals")
    written(node, "refusal")
    node.fs.failing = lambda step, path: step == "list_dir" and path == root

    assert root in await failed(node)
    node.fs.live()
    assert await failed(node) is None


# ---- needed because it barred an acceptance ----------------------------------------------------------


BARRING = ("fence", "refusal", "assignment", "retirement")  # each read before a resume is accepted


async def barred(tmp_path: Path, name: str, how: str) -> tuple[Node, Path, Callable[[], None]]:
    """A machine with only finished records, and a resume that the file of `name` bars."""
    node = await node_of(tmp_path)
    await node.records.finish(ID, manifests.completion(1))
    await node.records.finish(OTHER[1], manifests.completion(2))
    if name == "fence":
        node.held(lambda held: held.raise_fence(RUN, 1))
        path = Path(node.authority.path_of(authority_dir.FENCE, NAMES))
    elif name == "retirement":  # one that retires nothing: its repair is that the look finds none
        node.held(lambda held: held.retire({"reason": "removed", "stops": []}))
        path = Path(node.authority.path_of(authority_dir.RETIREMENT, {}))
    else:
        path = written(node, name)
    assert await failed(node) is None
    repair = spoil(node, path, how)
    assert await failed(node) is None  # no finished record needs it
    with pytest.raises(UnreadableRecord):
        await node.records.accept(NEXT)
    return node, path, path.unlink if name == "retirement" else repair


@pytest.mark.parametrize("how", UNREADABLE)
@pytest.mark.parametrize("name", BARRING)
async def test_a_file_that_barred_an_acceptance_fails_each_inventory_until_it_is_repaired(
    tmp_path, name: str, how: str
) -> None:
    node, path, repair = await barred(tmp_path, name, how)

    assert str(path) in await failed(node)
    assert str(path) in await failed(node)
    node.fs.live()
    repair()
    assert await failed(node) is None
    if name == "retirement":
        spoil(node, written(node, "fence"), "damaged")  # of the finished record: no need is left
        assert await failed(node) is None
        return
    if name != "refusal":  # which bars its own epoch, and nothing of the next
        assert (await node.records.accept(NEXT))["state"] == "pending"
    spoil(node, path, "damaged")
    if name != "refusal":
        assert await failed(node) is not None  # the resumed record is unfinished
    else:
        assert await failed(node) is None  # the need ended with the good look


@pytest.mark.parametrize("name", BARRING)
async def test_a_restart_ends_the_need_and_not_the_bar(tmp_path, name: str) -> None:
    node, path, _ = await barred(tmp_path, name, "damaged")
    node.restart()

    assert await failed(node) is None
    with pytest.raises(UnreadableRecord):
        await node.records.accept(NEXT)
    assert str(path) in await failed(node)


async def test_the_installation_s_retirement_ends_what_barred_acceptances_need(tmp_path) -> None:
    node, path, _ = await barred(tmp_path, "fence", "damaged")
    assert str(path) in await failed(node)

    await node.records.retire("removed", [])

    assert await failed(node) is None


async def test_a_file_that_reads_well_while_its_sync_fails_keeps_the_inventory_failing(tmp_path) -> None:
    node, path, repair = await barred(tmp_path, "fence", "damaged")
    repair()
    node.fs.failing = lambda step, tried: step == "fsync" and tried == str(path)

    assert str(path) in await failed(node)
    assert str(path) in await failed(node)
    node.fs.live()
    assert await failed(node) is None


async def test_a_refusal_that_is_not_there_and_could_not_be_looked_at_once_is_found_gone(tmp_path) -> None:
    node = await node_of(tmp_path)
    await node.records.finish(ID, manifests.completion(1))
    absent = node.authority.path_of(authority_dir.REFUSAL, NEXT)  # of the resume: nothing refused it
    node.fs.failing = lambda step, tried: step == "open_read" and tried == absent
    with pytest.raises(UnreadableRecord):
        await node.records.accept(NEXT)
    node.fs.live()

    assert await failed(node) is None
    assert (await node.records.accept(NEXT))["state"] == "pending"


async def test_nothing_of_a_need_is_stored(tmp_path) -> None:
    node, _, _ = await barred(tmp_path, "fence", "damaged")
    before = refusals.files_of(node)

    assert await failed(node) is not None

    after = refusals.files_of(node)
    assert {name for name in after if after[name][1] != before.get(name, (0, None))[1]} == {
        str(node.tmp_path / "state" / "attempt.json")
    } & set(after)


# ---- a listing that misses a file --------------------------------------------------------------------


def missing(node: Node, *victims: Path) -> permits.Replacing:
    """From here on a listing taken beside a replacement of a file of `victims` misses it, in a new
    worker process."""
    seen = permits.Replacing(node.authority.path, *victims)
    node.fs, node.authority = seen, AuthorityDir(node.authority.run_root, fs=seen)
    node.restart()
    lock = try_lock_file(seen.lock_path)
    assert lock is not None  # nobody holds it, so this listing is one that a replacement can be beside
    lock.release()
    for victim in victims:
        assert victim.name not in seen.list_dir(str(victim.parent))
    return seen


async def test_no_listing_that_misses_an_assignment_leaves_its_record_out(tmp_path) -> None:
    node = await node_of(tmp_path)
    node.held(lambda held: held.assign(NEW))
    victim = Path(node.authority.path_of(authority_dir.ASSIGNMENT, NEW))
    missing(node, victim)

    assert await failed(node) is None
    assert node.records.assignment(NEW["assignment"])["state"] == "pending"


async def test_no_listing_that_misses_a_damaged_assignment_passes_an_inventory(tmp_path) -> None:
    node = await node_of(tmp_path)
    node.held(lambda held: held.assign(NEW))
    victim = Path(node.authority.path_of(authority_dir.ASSIGNMENT, NEW))
    victim.write_bytes(b"damaged")
    missing(node, victim)

    assert str(victim) in await failed(node)


async def abort_beside(node: Node) -> Path:
    """An abort's refusal written beside another, whose name only a listing gives, and its begin."""
    await node.records.begin_command("c-1", BINDING)
    await node.records.refuse("stop", RUN, 1, ID, "copy")
    await node.records.refuse("abort", RUN, 1, ID, "abort", command="c-1", binding=BINDING)
    first = Path(node.authority.path_of(authority_dir.REFUSAL, NAMES))
    victim = first.with_name(first.stem + ".1.json")
    assert victim.exists()
    return victim


async def test_no_listing_that_misses_a_refusal_leaves_its_abort_unanswered(tmp_path) -> None:
    node = await node_of(tmp_path)
    missing(node, await abort_beside(node))

    await refusals.start(node)
    first, hello = await inventory(node)

    assert first is None
    assert_abort_answered(node, hello)
    assert await node.owed() == [ID]


async def test_no_listing_that_misses_the_refusal_of_a_finished_record_leaves_its_abort_unanswered(tmp_path) -> None:
    """Its command has no log, so only the listing tells of the abort."""
    node = await node_of(tmp_path)
    await node.records.refuse("stop", RUN, 1, ID, "copy")
    await node.records.refuse("abort", RUN, 1, ID, "abort", command="c-1", binding=BINDING)
    await node.records.never_start(ID, manifests.completion(1, outcome="aborted", evidence="cancelled", final=0))
    first = Path(node.authority.path_of(authority_dir.REFUSAL, NAMES))
    missing(node, first, first.with_name(first.stem + ".1.json"))

    await refusals.start(node)
    reason, hello = await inventory(node)

    assert reason is None
    assert_abort_answered(node, hello)


async def test_no_listing_that_misses_a_damaged_refusal_passes_an_inventory(tmp_path) -> None:
    node = await node_of(tmp_path)
    victim = await abort_beside(node)
    victim.write_bytes(b"damaged")
    missing(node, victim)

    await refusals.start(node)

    assert str(victim) in await failed(node)
    assert node.records.command("c-1")["state"] == "begin"


@pytest.mark.parametrize("name", ["fence", "floor", "permit", "retirement", "retirement_beside"])
async def test_no_listing_that_misses_a_file_passes_an_inventory_or_ends_a_need(tmp_path, name: str) -> None:
    """A fence, a floor and a permit are looked at by their names; the retirement beside another is listed
    under the lock."""
    node = await node_of(tmp_path)
    victim = written(node, name)
    spoil(node, victim, "damaged")
    if name == "permit":
        node.held(lambda held: held.raise_fence(RUN, 1))
        await node.records.refuse("abort", RUN, 1, ID, "abort", command="c-1", binding=BINDING)
    missing(node, victim)

    await refusals.start(node)
    first = await failed(node)

    if name == "permit":  # damaged, so consumed: what a listing misses is not taken for never consumed
        assert first is None and node.records.command("c-1") is None
    else:
        assert str(victim) in first


@pytest.mark.parametrize("name", ["retirement", "retirement_beside"])
async def test_no_listing_that_misses_a_retirement_drops_its_stops(tmp_path, name: str) -> None:
    node = await node_of(tmp_path)
    missing(node, written(node, name))

    assert await failed(node) is None
    assert await node.owed() == [ID]


async def test_no_listing_that_misses_a_barring_assignment_ends_its_need(tmp_path) -> None:
    node, path, _ = await barred(tmp_path, "assignment", "damaged")
    seen = permits.Replacing(node.authority.path, path)
    node.fs, node.authority.fs = seen, seen  # the same worker process: its need is in memory

    assert str(path) in await failed(node)
    assert str(path) in await failed(node)
