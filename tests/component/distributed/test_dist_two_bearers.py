"""Two installations under one name (PRD B.3): what is the first one's is never asked of the second, nor
told of it. Only a removal makes a second bearer, so the rows of one are planted."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import reads
from ralphd.dist.controller.controller import NodeLink
from ralphd.testing.distfake import line as socket_line
from tests.component.distributed.test_dist_dispatch import controlling  # noqa: F401 - fixture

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
    second = NodeLink(9, True, attempt=1, installation="inst-c")
    controlling.controller.links["node-a"] = second

    told = controlling.ledger.read(lambda view: reads.run(view, "run-1", controlling.controller))
    listed = controlling.ledger.read(lambda view: reads.nodes(view, controlling.controller.links))["items"]

    # the machine that holds the run is away, whatever the name's new owner does, and its contact is its own
    assert (told["node"], told["stale"], told["last_contact"]) == ("node-a", True, OLD)
    assert [(node["identity"], node["link"]) for node in listed if node["node"] == "node-a"] == [("inst-c", 9)]
    answer = await controlling.admin.handle(socket_line.line({"verb": "abort", "id": "c-1", "run": "run-1"}))
    assert (answer["ok"], answer["reason"]) == (False, "abort_unavailable_offline")
    assert second.outbox.empty() and second.unacked == {}
