"""The witnesses of the ledger's guards, ``journal_first``, ``mark_before_effect``, ``tried_before_journal``,
``second_change_fatal``, ``journal_repeats_catalogue`` and ``no_credential_journalled``: a ledger with journal and mark over the stores of
`test_crash_points.py`."""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import audit, tokens, writes
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Decision
from ralphd.dist.controller.refusals import Refusals
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import mark, startup
from ralphd.dist.store import reading as reading_of
from ralphd.testing.distfake import crashes, nominated
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.crashes import Killed
from tests.component.distributed import stores_agree
from tests.component.distributed.test_crash_points import (
    Died,
    Disk,
    raising,
    refused_by_the_catalogue,
    register,
)

pytestmark = pytest.mark.component


@pytest.fixture
def stores():
    # gone before the harness judges the stores a test leaves: a disabled guard leaves them disagreeing
    with tempfile.TemporaryDirectory() as root:
        disk = Disk(Path(root))
        yield disk
        disk.gone()


def refusal_of_a_start(disk: Disk) -> str | None:
    disk.gone()
    found = reading_of.read(disk.paths, init=False, migrations=store.MIGRATIONS)
    return startup.decide(found).reason


@pytest.mark.parametrize("variant", ["a_kill_where_the_mark_is_replaced"])
def test_guard_journal_first(stores, variant: str) -> None:
    stores.fs.arm(crashes.MARKED)
    ledger = stores.ledger()
    stores_agree.CURRENT.crashed(stores.paths.catalogue)  # no start follows the kill: it may lack the entry

    with nominated.transition(), pytest.raises((Died, Killed)):
        stores.send(ledger, register())

    assert refusal_of_a_start(stores) is None, "drain: a kill at the commit point left stores that no start takes"


@pytest.mark.parametrize("variant", ["two_changes_and_their_frames"])
def test_guard_mark_before_effect(stores, variant: str) -> None:
    ledger = stores.ledger()

    with nominated.transition():
        stores.send(ledger, register())
        stores.send(ledger, register("node-b"))

    assert (len(stores.sent), mark.read(stores.paths.mark).entries) == (2, 3), (
        "drain: frames were sent of changes that the mark does not count"
    )


@pytest.mark.parametrize("variant", ["a_change_the_catalogue_refuses"])
def test_guard_tried_before_journal(stores, variant: str) -> None:
    ledger = stores.ledger()

    with nominated.transition(), pytest.raises(Died):
        stores.send(ledger, refused_by_the_catalogue)

    assert refusal_of_a_start(stores) is None, (
        "drain: a change that the catalogue refuses reached the journal, and no start takes the stores"
    )


@pytest.mark.parametrize("variant", ["a_second_decision_that_raises"])
def test_guard_second_change_fatal(stores, variant: str) -> None:
    ledger = stores.ledger()
    died = False

    with nominated.transition():
        try:
            stores.send(ledger, register(then=raising))
        except Died:
            died = True
        except PermissionError:
            pass

    assert died, "drain: a second change failed and the controller ran on, the frames of the first never sent"


@pytest.mark.parametrize("variant", ["a_token_made_through_the_ledger"])
def test_guard_no_credential_journalled(stores, agreeing_stores, variant: str) -> None:
    ledger = stores.ledger()
    minted = tokens.mint(ledger.read(lambda view: view.catalogue_id))

    def made(view):
        return Decision([tokens.row_of(
            view, minted, name="ci", role="viewer", actions=None, creator="local", created_at=1, expires_at=2,
        )])

    with nominated.transition():
        ledger.transition(made)

    leaked = tokens.sha256(minted.token).encode() in Path(stores.paths.journal).read_bytes()
    if leaked:
        agreeing_stores.damaged(stores.paths.catalogue)  # a journal with a credential repeats no catalogue
    assert not leaked, "leak: the journal holds a token's digest"


@pytest.mark.parametrize("variant", ["counted_refusals_between_changes"])
def test_guard_journal_repeats_catalogue(stores, agreeing_stores, variant: str) -> None:
    ledger = stores.ledger()
    controller = Controller(clock=FakeClock())
    request = audit.Request(audit.LOCAL, "socket", "submit")

    with nominated.transition():
        writes.refused(controller, ledger, request, "invalid")  # a counted change
        Refusals(controller.clock).tally(ledger, request, "invalid")  # the counted-refusal writer's, no entry
        writes.refused(controller, ledger, request, "invalid")

    assert agreeing_stores.disagreements(stores.paths.catalogue) == [], (
        "drain: after counted refusals between counted changes, the journal does not repeat the catalogue"
    )
