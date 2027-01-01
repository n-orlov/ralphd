"""Two installations under one name (PRD B.3): what is the first one's is never asked of the second, nor
told of it. Only a removal makes a second bearer, so the rows of one are planted."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import enrolment, reads
from ralphd.dist.controller.controller import NodeLink
from ralphd.dist.worker import keys
from ralphd.testing.distfake import line as socket_line
from tests.component.distributed.test_dist_dispatch import controlling  # noqa: F401 - fixture
from tests.component.distributed.test_dist_enrolment import (  # noqa: F401 - fixtures
    enrol,
    issue,
    keys_of,
    register,
    served,
    short,
    tokens_of,
)

pytestmark = pytest.mark.component

OLD = "2026-01-01T00:00:00+00:00"
NEW = "2026-06-01T00:00:00+00:00"


async def test_the_run_of_the_first_bearer_is_read_as_its_own_and_not_the_second_s(controlling) -> None:  # noqa: F811
    controlling.welcome("node-a")
    await controlling.submit("run-1", node="node-a")
    controlling.write("UPDATE assignments SET delivery = 'accepted' WHERE run_id = 'run-1'")
    controlling.write(
        "UPDATE nodes SET removed_generation = 2, contact_at = ? WHERE installation = 'inst-a'", (OLD,))
    controlling.write(
        "INSERT INTO nodes (name, installation, registered_generation, contact_at)"
        " VALUES ('node-a', 'inst-c', 2, ?)", (NEW,))
    second = NodeLink(9, True, attempt=1, installation="inst-c", node="node-a")
    del controlling.controller.links["inst-a"]  # the machine that holds the run is away
    controlling.controller.links["inst-c"] = second

    told = controlling.ledger.read(lambda view: reads.run(view, "run-1", controlling.controller))
    listed = controlling.ledger.read(lambda view: reads.nodes(view, controlling.controller.links))["items"]

    # the machine that holds the run is away, whatever the name's new owner does, and its contact is its own
    assert (told["node"], told["stale"], told["last_contact"]) == ("node-a", True, OLD)
    assert [(node["identity"], node["link"]) for node in listed if node["node"] == "node-a"] == [("inst-c", 9)]
    # a person's filter by the name means the machine that has it now, which holds no run
    runs = controlling.ledger.read(lambda view: reads.page(
        view, "runs", limit=None, cursor=None, run=None, where={"node": "node-a"}, controller=controlling.controller))
    assert runs["items"] == []
    answer = await controlling.admin.handle(socket_line.line({"verb": "abort", "id": "c-1", "run": "run-1"}))
    assert (answer["ok"], answer["reason"]) == (False, "abort_unavailable_offline")
    assert second.outbox.empty() and second.unacked == {}


@pytest.mark.parametrize("current", [1, 0], ids=["current-there", "dead-there"])
def test_a_key_of_the_first_bearer_is_no_key_of_the_second(served, current: int) -> None:  # noqa: F811
    """A name's new owner can't enrol with what was the first one's key, as if it were its own."""
    first, second = keys.generate(), keys.generate()
    register(served, key=first)
    served.write(
        ("UPDATE node_keys SET current = ?", (current,)),
        ("UPDATE nodes SET removed_generation = 1 WHERE installation = 'inst-a'", ()),
    )
    register(served, identity="inst-c", key=second)
    token = issue(served)["token"]

    assert enrol(served, first, token, identity="inst-c") == enrolment.KEY_NOT_ACCEPTABLE

    assert keys_of(served) == [(first.key_id, current), (second.key_id, 1)]
    assert tokens_of(served) == [("node-a", "open", None)]
    assert enrol(served, second, token, identity="inst-c") == "enrolled"  # its own key is taken
