"""The product's side of `distfake.replay`, whose harness takes nothing of the store or the controller,
and what the directory's `conftest.py` does around every test with it."""

from __future__ import annotations

import contextlib
import functools
import json
import os
import shutil
import sys
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from ralphd.dist.controller.ledger import Ledger, View
from ralphd.dist.store import backup, journal, reading
from ralphd.dist.store import catalogue as store
from ralphd.testing.distfake import needs, replay
from tests.component.distributed.child_watch import sitecustomize as children


def _entries(path: str) -> tuple[journal.Entry, ...]:
    found = journal.read(path)
    if found is None:
        return ()
    if found.bad is not None and not found.torn_tail(0):  # a start takes none of it
        raise ValueError(found.bad.why)
    return found.entries


def _empty(path: Path, catalogue_id: str, connect: store.Connect):
    return store.create_catalogue(path, catalogue_id, store.MIGRATIONS, connect=connect)


PRODUCT = replay.Product(journal.NAME, _entries, _empty)
# the watch over the test that is running, for a helper that plants a state no journal had and says so
CURRENT: replay.Watch


def watch(patch: Any) -> replay.Watch:
    """A watch that notes what a start or `--init` reads and which audit rows the counted-refusal writer
    makes and, when asked for, looks at each controller after its start and after each of its transitions."""
    one = replay.Watch(PRODUCT)
    read = reading.read

    def noted(paths, **given):
        one.note(paths.journal, paths.catalogue)
        return read(paths, **given)

    patch.setattr(reading, "read", noted)
    made = backup.backup

    def kept(catalogue, target, **given):
        path = made(catalogue, target, **given)
        one.older(path)  # a backup is a copy from before later entries
        return path

    patch.setattr(backup, "backup", kept)
    told = _listen_to_children(one, patch)
    leaving = one.leaving

    def told_and_leaving(directory) -> None:
        told()
        leaving(directory)

    patch.setattr(one, "leaving", told_and_leaving)
    cleanup = tempfile.TemporaryDirectory.cleanup

    def judged_first(directory):
        one.leaving(directory.name)
        cleanup(directory)

    patch.setattr(tempfile.TemporaryDirectory, "cleanup", judged_first)
    removed = shutil.rmtree

    def judged_and_removed(path, *args, **given):
        one.leaving(path)
        removed(path, *args, **given)

    patch.setattr(shutil, "rmtree", judged_and_removed)
    begin = Ledger.__init__

    def begun(ledger, *args, **given) -> None:
        begin(ledger, *args, **given)
        one.began(View(ledger._conn, 0))

    patch.setattr(Ledger, "__init__", begun)
    transition = Ledger.transition
    patch.setattr(Ledger, "transition", lambda ledger, decide: transition(ledger, one.decided(decide)))
    if replay.LIVE_WITHOUT_LINK_ON and not needs.websockets_missing():
        _look_at_controllers(one, patch)
    check = one.check

    def all_told() -> list[str]:
        told()
        return check()

    patch.setattr(one, "check", all_told)
    return one


# kept from before any test: one may replace the call, to have it fail, and the file is removed all the same
_UNLINK = os.unlink


def _listen_to_children(one: replay.Watch, patch: Any):
    """Have each child process write down what its controller's ledger does (`child_watch`), and return what
    hands the watch what was written since it was last asked."""
    handle, into = tempfile.mkstemp(prefix="children-")
    one.children_say = into
    os.close(handle)
    patch.setenv(children.INTO, into)
    patch.setenv("PYTHONPATH", os.path.dirname(children.__file__), prepend=os.pathsep)
    taken = 0

    def told() -> None:
        nonlocal taken
        if not os.path.exists(into):  # a watch whose test is over, its calls not yet undone
            return
        with open(into, "rb") as said:
            said.seek(taken)
            lines = said.read()
        lines = lines[:lines.rfind(b"\n") + 1]
        taken += len(lines)
        for line in lines.splitlines():
            what, about, *rest = json.loads(line)
            if what == children.RAN:
                one.ran(about, *rest)
            elif what == children.REFUSED:
                one.refused(about, [tuple(row) for row in rest[0]])
            else:
                one.changing(about, what == children.BEGINS)

    return told


def outside_every_test(patch: Any) -> Iterator[Callable[[], list[str]]]:
    """What children say that no test's watch hears, those of a module's fixture: each controller that ran is a
    failure, since nothing reads its journal. Such a fixture has a watch of its own (`over_a_module`)."""
    replay.empty(PRODUCT)  # made here, where no test has changed anything of the store yet
    with tempfile.NamedTemporaryFile(prefix="children-") as into:
        patch.setenv(children.INTO, into.name)
        patch.setenv("PYTHONPATH", os.path.dirname(children.__file__), prepend=os.pathsep)

        def unheard() -> list[str]:
            said = [json.loads(line) for line in into.read().splitlines()]
            return [f"a controller ran on {path} ({about}) with no watch over it"
                    for what, about, path, *_ in (line for line in said if line[0] == children.RAN)]

        yield unheard


@contextlib.contextmanager
def over_a_module() -> Iterator[None]:
    """A watch over the stores that a module's fixture makes for all its tests, whose end is the fixture's."""
    with pytest.MonkeyPatch.context() as patch:
        end = to_the_end(None, patch)
        next(end)
        yield
        next(end, None)


def _look_at_controllers(one: replay.Watch, patch: Any) -> None:
    from ralphd.dist.controller import start
    from ralphd.dist.controller.controller import Controller

    made, transition, run = Controller.__init__, Ledger.transition, start._start
    last: list[Any] = [None]  # the last controller made: that of a ledger composed by hand
    of: dict[int, tuple[Any, Any]] = {}  # a started ledger's id -> itself and its controller

    def built(controller, *args, **given) -> None:
        made(controller, *args, **given)
        last[0] = controller

    def looked(ledger, decide):
        committed = transition(ledger, decide)  # the second change of a decision included
        _, controller = of.get(id(ledger), (ledger, last[0]))
        if controller is not None:
            one.look(controller, ledger)
        return committed

    def started(catalogue, config, serve, *args, **given):
        async def served(controller, config, ledger):
            of[id(ledger)] = ledger, controller
            one.look(controller, ledger)
            await serve(controller, config, ledger)

        return run(catalogue, config, served, *args, **given)

    patch.setattr(Controller, "__init__", built)
    patch.setattr(Ledger, "transition", looked)
    patch.setattr(start, "_start", functools.wraps(run)(started))


def to_the_end(root: Path | None, patch: Any) -> Iterator[replay.Watch]:
    """The watch over one test whose files are below `root`: it fails at its end for what it finds."""
    one = watch(patch)
    if root is not None:
        one.roots.append(root)
    patch.setattr(sys.modules[__name__], "CURRENT", one, raising=False)
    yield one
    if root is not None:  # the stores of a catalogue that lies in the root itself are beside it
        one.roots.extend(root.parent.glob(f"{root.name}.stores-*"))
    found = one.check()
    _UNLINK(one.children_say)
    assert found == [], "\n".join(found)
