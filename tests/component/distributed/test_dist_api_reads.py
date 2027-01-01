"""The catalogue reads of the API (PRD D.2), over the real listener and beside the admin socket's verbs
over the same catalogue."""

from __future__ import annotations

import functools
from typing import Any

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import audit, policy
from ralphd.dist.controller.controller import NodeLink
from ralphd.dist.controller.ledger import Decision, Write
from ralphd.dist.protocol import codec
from ralphd.dist.protocol import line as wire
from ralphd.dist.store import schema2
from tests.component.distributed import test_dist_api_gate as gate
from tests.component.distributed.test_dist_admin import short  # noqa: F401 - fixture
from tests.component.distributed.test_dist_api_gate import ask, refusal, token, world  # noqa: F401 - fixture

pytestmark = pytest.mark.component

API = "/api/v1/"
ANSWER = '{"answer":"applied","result":{"said":1}}'
# a run id that a row holds as its digest, as it looks like one
DIGESTED = "sha256:é"


def listening(world):  # noqa: F811
    return gate.listening(world, max_body=4096)


def at_once(world, line: bytes | str) -> dict:  # noqa: F811
    """The socket's reply to a line, from within a running loop: none of the lines asked here waits."""
    answering = world.admin.handle(line)
    with pytest.raises(StopIteration) as done:
        answering.send(None)
    return done.value.value


def submit(world, presented: str, ident: str, run: str) -> dict:  # noqa: F811
    return at_once(world, wire.encode_line("submit", {"run": run, "payload": {}}, token=presented, request_id=ident))


def open_world(world) -> None:  # noqa: F811
    """`auth: none`, so that the socket and the API are asked as one principal, `local`."""
    world.controller.auth = "none"
    world.raw = functools.partial(at_once, world)
    world.register()


def event(world, run: str, seq: int) -> None:  # noqa: F811
    world.write(("INSERT INTO events (run_id, epoch, seq, content) VALUES (?, 1, ?, ?)", (run, seq, f'{{"n":{seq}}}')))


def command(world, ident: str, run: str, *, legacy: bool = False, answer: str | None = None) -> None:  # noqa: F811
    """A command binding as the ledger writes one, or as the migration leaves a1's."""
    who = (None, None) if legacy else ("local", "local")

    def decide(view):
        return Decision([Write(
            "INSERT INTO command_bindings (command_id, run_id, epoch, assignment_id, kind, arguments,"
            " bound_generation, answer, principal, principal_name, legacy) VALUES (?, ?, 1, ?, 'note', '{}', ?, ?, ?, ?, ?)",
            (ident, run, f"a-{run}", view.next_generation, answer, *who, int(legacy)),
        )])

    world.ledger.transition(decide)


def populate(world) -> None:  # noqa: F811
    """Some of everything the reads show."""
    open_world(world)
    world.assign("run-1")
    world.assign("run-2")
    world.ask("submit", run="run-queued", payload={})
    world.hold("run-held")
    for seq in (1, 2, 3):
        event(world, "run-1", seq)
    command(world, "c-old", "run-1", legacy=True, answer=ANSWER)
    command(world, "c-new", "run-1")
    world.write((
        "INSERT INTO node_disconnects (node, link, cause, at) VALUES (?, ?, ?, ?)",
        ("node-a", 1, "closed", "2026-01-01T00:00:00+00:00"),
    ))
    world.controller.links["inst-a"] = NodeLink(2, True, attempt=1, installation="inst-a", node="node-a")


# -- (1) what the socket answers ------------------------------------------------------------------------


@pytest.mark.parametrize(("verb", "arguments"), [
    ("runs", {}), ("runs", {"limit": 1}),
    ("jobs", {}), ("jobs", {"run": "run-2"}), ("jobs", {"limit": 2}),
    ("assignments", {}), ("assignments", {"run": "run-1"}), ("assignments", {"limit": 1}),
    ("events", {"run": "run-1"}), ("events", {"run": "run-1", "limit": 2}),
    ("commands", {"run": "run-1"}), ("commands", {"run": "run-1", "limit": 1}), ("commands", {"run": "run-2"}),
    ("nodes", {}), ("catalogue", {}),
], ids=str)
async def test_a_read_answers_what_the_socket_s_verb_answers(world, verb: str, arguments: dict) -> None:  # noqa: F811
    populate(world)
    if verb == "catalogue":  # with a stop and a committed tuple beside the holds and assignments
        world.write((
            "INSERT INTO completion_pending (assignment_id, run_id, epoch, outcome, final_position, tuple_json)"
            " VALUES ('a-run-1', 'run-1', 1, 'succeeded', 3, ?)", ('{"outcome":"succeeded"}',),
        ))
        world.stop()
    said = world.raw(codec.canonical_dumps({"verb": verb, "args": arguments}))
    assert said.pop("ok"), said
    query = "&".join(f"{name}={value}" for name, value in arguments.items())
    async with listening(world) as port:
        status, document = await ask(port, f"{API}{verb}?{query}")
    assert status == 200
    assert document == codec.decode(codec.canonical_dumps(said))
    if verb == "catalogue":
        assert all(document[part] for part in ("stop", "holds", "assignments", "completion_pending"))
    assert document.get("items", True) or arguments == {"run": "run-2"}, "nothing is compared by an empty answer"


async def test_one_run_and_the_runs_of_a_node_are_as_the_socket_lists_them(world) -> None:  # noqa: F811
    populate(world)
    world.controller.links.clear()  # or the next submission dispatches the queued run
    world.ask("submit", run="run-waiting", payload={})
    world.register("node-b", "inst-b")
    world.assign("run-3", "node-b", "inst-b")
    listed = {item["run_id"]: item for item in world.ask("runs")["items"]}
    async with listening(world) as port:
        for run in ("run-1", "run-3", "run-held"):
            assert await ask(port, f"{API}runs/{run}") == (200, listed[run])
        nothing = dict.fromkeys(listed["run-1"]) | {"run_id": "run-waiting", "stale": False}
        assert "run-waiting" not in listed  # only a job names it
        assert await ask(port, f"{API}runs/run-waiting") == (200, nothing)
        for node, runs in (("node-a", ["run-1", "run-2"]), ("node-b", ["run-3"]), ("node-z", [])):
            status, page = await ask(port, f"{API}runs?node={node}")
            assert (status, [item["run_id"] for item in page["items"]]) == (200, runs), node
            assert page == {"items": [listed[run] for run in runs], "cursor": None}
        status, first = await ask(port, f"{API}runs?node=node-a&limit=1")
        status, second = await ask(port, f"{API}runs?node=node-a&limit=1&cursor={first['cursor']}")
        assert [item["run_id"] for item in first["items"] + second["items"]] == ["run-1", "run-2"]
        for query in (f"node=node-b&cursor={first['cursor']}", f"cursor={first['cursor']}"):
            assert await ask(port, f"{API}runs?{query}") == refusal("bad_cursor", 400), query


# -- (2) paging while rows are added ----------------------------------------------------------------------


def grow(world, number: int) -> None:  # noqa: F811
    """One more row in every listing."""
    world.assign(f"run-{number}")  # a run, a job, an assignment and `submit`'s audit row
    event(world, "run-1", number)
    command(world, f"c-{number:03d}", "run-1")


LISTED = {
    "runs": ("runs", "run_id", "SELECT run_id FROM runs ORDER BY created_generation, run_id"),
    "jobs": ("jobs", "job_id", "SELECT job_id FROM jobs ORDER BY submitted_generation, job_id"),
    "assignments": (
        "assignments", "assignment_id",
        "SELECT assignment_id FROM assignments ORDER BY issue_generation, assignment_id",
    ),
    "events": ("events?run=run-1", "seq", "SELECT seq FROM events WHERE run_id = 'run-1' ORDER BY epoch, seq"),
    "commands": (
        "commands?run=run-1", "command_id",
        "SELECT command_id FROM command_bindings ORDER BY bound_generation, command_id",
    ),
    "audit": ("audit", "number", "SELECT number FROM audit_log ORDER BY number"),
    "audit-newest": ("audit?order=newest", "number", "SELECT number FROM audit_log ORDER BY number"),
}


@pytest.mark.parametrize("listed", list(LISTED))
async def test_a_listing_pages_without_a_gap_or_a_repeat_while_rows_are_added(world, listed: str) -> None:  # noqa: F811
    path, key, every = LISTED[listed]
    newest = listed.endswith("newest")
    open_world(world)
    for number in range(1, 6):
        grow(world, number)
    before = [value for (value,) in world.rows(every)]
    seen: list[Any] = []
    added = iter(range(6, 9))
    cursor = None
    async with listening(world) as port:
        while True:
            query = f"{'&' if '?' in path else '?'}limit=2" + ("" if cursor is None else f"&cursor={cursor}")
            status, page = await ask(port, f"{API}{path}{query}")
            assert status == 200 and len(page["items"]) <= 2, page
            seen += [item[key] for item in page["items"]]
            cursor = page["cursor"]
            if cursor is None:
                break
            if (number := next(added, None)) is not None:
                grow(world, number)
    after = [value for (value,) in world.rows(every)]
    assert len(after) >= len(before) + 2  # rows were added between the pages
    assert seen == (before[::-1] if newest else after)


async def test_the_audit_log_is_filtered_by_principal_action_and_target(world) -> None:  # noqa: F811
    admin = token(world)
    viewer = token(world, "viewer")
    token_id = admin.split("_")[3]
    async with listening(world) as port:
        for ident, run in (("k-1", "run-1"), ("k-2", DIGESTED), ("k-3", "run-2")):
            assert (sent := submit(world, admin, ident, run))["ok"], sent
        assert await ask(port, f"{API}tokens", bearer=viewer) == refusal("not_allowed", 403)
        columns = tuple(schema2.TYPES["audit_log"])  # every column of the row is answered
        select = f"SELECT {', '.join(columns)} FROM audit_log ORDER BY number"
        held = [dict(zip(columns, row, strict=True)) for row in world.rows(select)]
        digest = next(row["target"] for row in held if row["target"] and row["target"].startswith("sha256:"))
        assert digest != DIGESTED

        async def audited(query: str) -> list[dict]:
            status, page = await ask(port, f"{API}audit?{query}", bearer=admin)
            assert (status, page["cursor"]) == (200, None), (query, page)
            return page["items"]

        assert await audited("") == held == await audited("order=oldest")
        assert await audited("order=newest") == held[::-1]
        for query, wanted in (
            (f"principal={token_id}", {"principal": token_id}),
            ("principal=local", {"principal": "local"}),
            ("action=submit", {"action": "submit"}),
            ("action=token_list", {"action": "token_list"}),
            ("target=run-1", {"target": "run-1"}),
            ("target=sha256%3A%C3%A9", {"target": digest}),
            (f"principal={token_id}&action=submit&target=run-1", {"target": "run-1", "action": "submit"}),
        ):
            expected = [row for row in held if all(row[name] == value for name, value in wanted.items())]
            assert expected and await audited(query) == expected, query
            assert await audited(f"{query}&order=newest") == expected[::-1], query
        assert await audited("action=submit&principal=nobody") == []
        _, page = await ask(port, f"{API}audit?action=submit&limit=1", bearer=admin)
        cursor = page["cursor"]
        _, rest = await ask(port, f"{API}audit?action=submit&cursor={cursor}", bearer=admin)
        assert page["items"] + rest["items"] == await audited("action=submit")
        for query in ("action=token_create", "target=run-1", "action=submit&order=newest", ""):
            sent = await ask(port, f"{API}audit?{query}&cursor={cursor}" if query else f"{API}audit?cursor={cursor}",
                             bearer=admin)
            assert sent == refusal("bad_cursor", 400), query
        for query in ("order=sideways", "order=", "run=run-1", "node=node-a", "action=submit&action=submit"):
            assert await ask(port, f"{API}audit?{query}", bearer=admin) == refusal("bad_request", 400), query


@pytest.mark.parametrize("role", ["viewer", "operator"])
async def test_a_viewer_reads_all_but_the_audit_log(world, role: str) -> None:  # noqa: F811
    weak = token(world, role)
    async with listening(world) as port:
        for path in ("runs", "jobs", "assignments", "events?run=x", "commands?run=x", "nodes", "catalogue"):
            status, _ = await ask(port, f"{API}{path}", bearer=weak)
            assert status == 200, path
        assert await ask(port, f"{API}audit", bearer=weak) == refusal("not_allowed", 403)


# -- (3) the token again, at the snapshot -----------------------------------------------------------------


@pytest.mark.parametrize("path", [
    "runs", "runs/run-1", "jobs", "assignments", "events?run=run-1", "commands?run=run-1", "nodes", "catalogue",
    "audit",
])
async def test_a_revocation_between_the_request_and_its_snapshot_is_told(world, monkeypatch, path: str) -> None:  # noqa: F811
    admin = token(world)
    assert submit(world, admin, "k-1", "run-1")["ok"]
    decide = policy.allowed
    judged: list[str] = []

    def and_then_revoke(principal, action, run=None):
        verdict = decide(principal, action, run)
        judged.append(action)
        gate.revoke(world, admin)
        return verdict

    async with listening(world) as port:
        status, _ = await ask(port, f"{API}{path}", bearer=admin)
        assert status == 200
        monkeypatch.setattr(policy, "allowed", and_then_revoke)
        assert await ask(port, f"{API}{path}", bearer=admin) == refusal("revoked", 401)
    assert len(judged) == 1  # it was authenticated, and its action allowed, before the revocation


# -- (4) what is not there, and what is old ---------------------------------------------------------------


async def test_an_unknown_run_is_not_found_and_a_listing_of_it_is_empty(world) -> None:  # noqa: F811
    populate(world)
    async with listening(world) as port:
        for run in ("run-9", ".hidden", "%00", "r" * 300):
            assert await ask(port, f"{API}runs/{run}") == refusal("run_not_found", 404), run
        for path in ("jobs", "assignments", "events", "commands"):
            assert await ask(port, f"{API}{path}?run=run-9") == (200, {"items": [], "cursor": None}), path
        for path in ("events", "commands"):
            assert await ask(port, f"{API}{path}") == refusal("run_required", 400), path
    refused = world.rows("SELECT COUNT(*) FROM audit_log WHERE reason = 'run_not_found' AND principal = 'local'")
    assert refused == [(1,)]  # counted: one row for the key in its minute


async def test_a_legacy_command_s_author_is_unknown(world) -> None:  # noqa: F811
    populate(world)
    async with listening(world) as port:
        status, page = await ask(port, f"{API}commands?run=run-1")
    assert status == 200
    common = {"run_id": "run-1", "epoch": 1, "assignment_id": "a-run-1", "kind": "note"}
    assert page["items"] == [
        common | {
            "command_id": "c-old", "principal": "unknown", "legacy": True, "state": "answered",
            "answer": "applied", "result": {"said": 1},
        },
        common | {
            "command_id": "c-new", "principal": {"id": audit.LOCAL.id, "name": audit.LOCAL.name}, "legacy": False,
            "state": "pending", "answer": None, "result": None,
        },
    ]
    assert world.ask("commands", run="run-1")["items"] == page["items"]
