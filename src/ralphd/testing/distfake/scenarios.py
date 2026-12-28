"""The four scenarios of the distributed controller's end-to-end suite (PRD H.1), one body of code for
both setups.

A scenario does everything through the client, ``python -m ralphd.dist.client``. A `Setup` says how the
processes start and how the two nodes of `NODES` come to be known, and gives what no client does: it
stops and starts a node's worker and the controller, and lets a run's engine go on
(`ralphd.testing.distfake.paced`, each engine emitting one event of its own). A setup is handed over up:
the controller listens and both nodes are known.

What a run holds is computed from the script it was submitted with, so a scenario needs no access to a
worker's files.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from typing import Any, NamedTuple, Protocol, TypeVar

from ralphd.testing.distfake import history

T = TypeVar("T")

NODES = ("node-a", "node-b")

# the client's exit codes (docs/controller-api.md)
DONE, REFUSED, UNREACHABLE = 0, 1, 4

EVENTS = 30
ITERATIONS = 3
SCRIPT: dict[str, Any] = {
    "events": EVENTS,
    "iterations": ITERATIONS,
    "log_bytes": 20_000,  # of each iteration
    "line_bytes": [60, 300],
    "artifacts": {"report.txt": 1_000, "data/blob.bin": 100_000},
    "documents": {"notes.md": 400, "review-findings.md": 200},
    "seed": 67,
}
SHAPE = history.Shape(
    events=EVENTS,
    iterations=ITERATIONS,
    log_bytes=SCRIPT["log_bytes"],
    line_bytes=tuple(SCRIPT["line_bytes"]),
    artifacts=SCRIPT["artifacts"],
    documents=SCRIPT["documents"],
    seed=SCRIPT["seed"],
)


class Answer(NamedTuple):
    code: int
    out: bytes
    said: str  # to standard error


class Followed(Protocol):
    """A client that goes on: a follow of a log, or a wait for a verdict."""

    def output(self) -> bytes: ...

    def said(self) -> str: ...

    def code(self) -> int | None:
        """The exit code, ``None`` while it runs."""

    def answered(self) -> bool:
        """The controller has answered its stream."""


class Client(Protocol):
    scratch: str  # a directory the client may write in

    def run(self, *argv: str, stdin: bytes = b"") -> Answer: ...

    def follow(self, *argv: str) -> AbstractContextManager[Followed]: ...

    def tree(self, directory: str) -> dict[str, bytes]:
        """The files under a directory of the client's, by their names there."""


class Setup(Protocol):
    clients: Sequence[Client]  # two

    def allow(self, node: str, run: str, count: int) -> None:
        """Let the engine of `run` on `node` emit up to event `count`, whether or not the node or the
        controller is up."""

    def take_offline(self, node: str) -> None: ...

    def bring_back(self, node: str) -> None: ...

    def stop_controller(self) -> None: ...

    def start_controller(self) -> None: ...

    def until(self, check: Callable[[], T | None], what: str) -> T:
        """What `check` gives once it gives something, within the setup's bound."""


# --- what a scenario asks -----------------------------------------------------------------------------


def said(client: Client, *argv: str, code: int = DONE, stdin: bytes = b"") -> Answer:
    answer = client.run(*argv, stdin=stdin)
    assert answer.code == code, (argv, answer.code, answer.out[-2000:], answer.said[-2000:])
    return answer


def document(client: Client, *argv: str, code: int = DONE, stdin: bytes = b"") -> dict[str, Any]:
    return json.loads(said(client, *argv, "--json", code=code, stdin=stdin).out)


def refusal(client: Client, *argv: str, code: int, reason: str) -> dict[str, Any]:
    """The command is refused with `reason`, which it says by name; what the controller answered."""
    answer = said(client, *argv, "--json", code=code)
    found = json.loads(answer.out) if answer.out else {}
    found = found.get("refusal", found)
    assert found.get("reason") == reason and reason in answer.said, (argv, found, answer.said)
    return found


def unavailable(client: Client, verb: str, run: str) -> None:
    """A read of a run's history is refused and says that the history is unavailable and stale."""
    found = refusal(client, verb, run, code=UNREACHABLE, reason="node_unreachable")
    assert (found["history"], found["stale"]) == ("unavailable", True), found
    assert "the history is unavailable" in client.run(verb, run).said


def start(client: Client, run: str, node: str) -> None:
    made = document(client, "start", "--run-id", run, "--node", node, "--payload", "-",
                    stdin=json.dumps(SCRIPT).encode())
    assert made["run"] == run, made


def events(client: Client, run: str) -> list[tuple[int, int]]:
    """The epoch and position of each event of `run` that the catalogue holds."""
    return [(one["epoch"], one["seq"]) for one in document(client, "events", run)["items"]]


def arrived(setup: Setup, client: Client, run: str, count: int, epoch: int = 1) -> None:
    """Wait until the catalogue holds `count` events of `run`'s epoch: its engine is then live."""
    setup.until(
        lambda: len([one for one in events(client, run) if one[0] == epoch]) >= count or None,
        f"event {count} of {run}",
    )


def connected(setup: Setup) -> None:
    """Wait until both nodes have connected."""
    every = dict.fromkeys(NODES, True)
    setup.until(lambda: nodes(setup.clients[0]) == every or None, "both nodes to connect")


def rows(client: Client) -> dict[str, dict[str, Any]]:
    return {row["run_id"]: row for row in document(client, "runs")["items"]}


def nodes(client: Client) -> dict[str, bool]:
    """Whether each node is online."""
    return {one["node"]: one["eligible"] for one in document(client, "nodes")["items"]}


def verdict(client: Client, run: str, epoch: int, expected: str) -> None:
    code = DONE if expected == "succeeded" else REFUSED
    ended = document(client, "status", run, "--wait", code=code)
    assert (ended["epoch"], ended["verdict"]) == (epoch, expected), ended


def command(client: Client, *argv: str) -> None:
    answered = document(client, *argv)
    assert (answered["state"], answered["answer"]) == ("answered", "ok"), (argv, answered)


def whole_log() -> bytes:
    """The log of a run of one epoch that emitted all its events."""
    return b"".join(history.log_of(SHAPE, number) for number in range(1, ITERATIONS + 1))


def log(client: Client, run: str) -> bytes:
    return said(client, "logs", run).out


# --- 1: two nodes ------------------------------------------------------------------------------------


def two_nodes(setup: Setup) -> None:
    """Two nodes connect, a run starts on each, two clients read and follow them, the runs take commands
    and both are waited for."""
    first, second = setup.clients
    runs = dict(zip(("one", "two"), NODES, strict=True))
    connected(setup)
    for client in setup.clients:
        assert nodes(client) == dict.fromkeys(NODES, True)
    for client, (run, node) in zip(setup.clients, runs.items(), strict=True):
        start(client, run, node)
    for run in runs:
        arrived(setup, first, run, 1)
    for client in setup.clients:
        found = rows(client)
        assert {run: (row["node"], row["stale"]) for run, row in found.items()} == {
            run: (node, False) for run, node in runs.items()
        }
        for run in runs:
            assert document(client, "status", run)["status"]["state"] == "running"

    with first.follow("logs", "one", "--follow") as one, second.follow("logs", "two", "--follow") as two, \
            second.follow("logs", "one", "--follow") as other:
        following = (("one", one), ("two", two), ("one", other))
        for run, node in runs.items():
            setup.allow(node, run, 12)
        for _, follower in following:
            setup.until(lambda f=follower: f.output() or None, "a follower to have some of the log")
        assert [follower.code() for _, follower in following] == [None] * 3

        command(first, "steer", "one", "go left")
        command(second, "budget", "one", "+5")
        command(first, "answer", "two", "--accept", "F1")
        for run, actions in (("one", ["steer", "budget"]), ("two", ["answer"])):
            audited = document(second, "audit", "--target", run)["items"]
            assert [
                row["action"] for row in audited if row["outcome"] == "accepted" and row["action"] in actions
            ] == actions, audited

        for run, node in runs.items():
            setup.allow(node, run, EVENTS)
        for client, run in zip(setup.clients, runs, strict=True):
            verdict(client, run, 1, "succeeded")
        for run, follower in following:
            setup.until(lambda f=follower: None if f.code() is None else True, "a follower to end")
            assert (follower.code(), follower.output()) == (DONE, whole_log()), (run, follower.said())
            assert log(first, run) == whole_log()


# --- 2: abort, resume, browse -------------------------------------------------------------------------

# the events the first epoch emits before its abort: its second iteration is then open
_ABORTED_AT = 12


def aborted_and_resumed(setup: Setup) -> None:
    """A run is aborted, resumed on its own worker and finishes; its tasks, iterations, logs, documents
    and artifacts are browsed."""
    client, other = setup.clients
    run, node = "again", NODES[1]
    connected(setup)
    start(client, run, node)
    arrived(setup, client, run, 1)
    setup.allow(node, run, _ABORTED_AT)
    arrived(setup, client, run, _ABORTED_AT)

    ended = document(client, "abort", run)
    assert (ended["state"], ended["answer"]) == ("answered", "stopped"), ended
    verdict(other, run, 1, "aborted")
    aborted = log(client, run)

    resumed = document(client, "resume", run)
    assert (resumed["run"], resumed["epoch"]) == (run, 2), resumed
    arrived(setup, client, run, 1, epoch=2)
    assert rows(client)[run]["node"] == node
    setup.allow(node, run, EVENTS)
    verdict(other, run, 2, "succeeded")

    assert [one["status"] for one in document(client, "tasks", run)["tasks"]] == ["completed"]

    # the aborted epoch opened iterations 1 and 2, the resumed one the next three
    logs = []
    for number, epoch in enumerate((1, 1, 2, 2, 2), start=1):
        found = document(client, "iteration", run, str(number))
        assert (found["iteration"]["number"], found["iteration"]["epoch"]) == (number, epoch), found
        logs.append(found["log"]["text"].encode())
        assert said(client, "logs", run, "--iteration", str(number)).out == logs[-1]
    absent = client.run("iteration", run, "6")
    assert absent.code == REFUSED and "no iteration 6" in absent.said, absent
    whole = history.log_of(SHAPE, 1), history.log_of(SHAPE, 2)
    assert logs[0] == whole[0]
    assert logs[1] and len(logs[1]) < len(whole[1]) and whole[1].startswith(logs[1])  # cut by the abort
    assert logs[2:] == [history.log_of(SHAPE, number) for number in (3, 4, 5)]
    assert log(client, run) == b"".join(logs) and b"".join(logs).startswith(aborted)
    cost = document(client, "cost", run)
    assert [item["number"] for item in cost["items"]] == [1, 2, 3, 4, 5] and cost["total"], cost

    listed = {item["name"]: item["size"] for item in document(client, "docs", run)["items"]}
    assert listed == SCRIPT["documents"]
    for name in SCRIPT["documents"]:
        assert said(client, "docs", run, name).out == history.document_of(SHAPE, name)

    artifacts = {name: history.artifact_of(SHAPE, name) for name in SCRIPT["artifacts"]}
    listed = {item["name"]: item["size"] for item in document(client, "artifacts", run)["items"]}
    assert listed == SCRIPT["artifacts"]
    for name, data in artifacts.items():
        assert said(client, "artifacts", run, "show", name).out == data
    pulled = f"{client.scratch}/pulled"
    said(client, "artifacts", run, "pull", pulled)
    assert client.tree(pulled) == artifacts


# --- 3: a worker offline ------------------------------------------------------------------------------


def browsed(client: Client, run: str) -> list[dict[str, Any]]:
    """What of a live run's history does not change as its engine goes on."""
    return [document(client, verb, run) for verb in ("tasks", "docs", "artifacts")]


def a_worker_offline(setup: Setup) -> None:
    """One node's worker goes away: its runs are stale, its history unavailable and its commands refused
    by name, the other node's run goes on. Back, the catalogue catches up and the same history is
    served."""
    client, other = setup.clients
    kept, lost = "kept", "lost"
    runs = dict(zip((kept, lost), NODES, strict=True))
    connected(setup)
    for run, node in runs.items():
        start(client, run, node)
        arrived(setup, client, run, 1)
        setup.allow(node, run, 8)
        arrived(setup, client, run, 8)
    before = log(client, lost)
    unchanging = browsed(client, lost)
    first = document(client, "iteration", lost, "1")["iteration"]
    kept_before = log(client, kept)
    assert before and kept_before

    setup.take_offline(runs[lost])
    setup.until(lambda: rows(client)[lost]["stale"] or None, "the run to be stale")
    assert rows(other)[lost]["last_contact"] is not None and rows(other)[kept]["stale"] is False
    assert nodes(client) == {runs[kept]: True, runs[lost]: False}
    for verb in ("status", "logs", "tasks", "docs", "artifacts"):
        unavailable(client, verb, lost)
    refusal(client, "steer", lost, "go left", code=REFUSED, reason="node_unreachable")
    refusal(client, "abort", lost, code=REFUSED, reason="abort_unavailable_offline")

    # its engine goes on without it, and nothing of that reaches the catalogue
    setup.allow(runs[lost], lost, 16)
    setup.allow(runs[kept], kept, 16)
    arrived(setup, other, kept, 16)
    command(other, "steer", kept, "go on")
    assert document(other, "status", kept)["status"]["state"] == "running"
    grown = log(other, kept)
    assert grown.startswith(kept_before) and len(grown) > len(kept_before)
    assert len(events(other, lost)) == 8

    setup.bring_back(runs[lost])
    setup.until(lambda: not rows(client)[lost]["stale"] or None, "the run to be heard of again")
    arrived(setup, client, lost, 16)
    assert events(client, lost) == [(1, seq) for seq in range(1, 17)]
    after = log(client, lost)
    assert after.startswith(before) and len(after) > len(before)
    assert browsed(client, lost) == unchanging
    assert document(client, "iteration", lost, "1")["iteration"]["startedAt"] == first["startedAt"]

    for run, node in runs.items():
        setup.allow(node, run, EVENTS)
        verdict(client, run, 1, "succeeded")
        assert log(client, run) == whole_log()


# --- 4: a controller restart --------------------------------------------------------------------------


def a_controller_restart(setup: Setup) -> None:
    """The controller is restarted while one client follows a run and another waits for it."""
    client, other = setup.clients
    run, node = "through", NODES[0]
    connected(setup)
    start(client, run, node)
    arrived(setup, client, run, 1)
    setup.allow(node, run, 10)
    arrived(setup, client, run, 10)

    with client.follow("logs", run, "--follow") as follower, other.follow("status", run, "--wait") as waiter:
        both = (follower, waiter)
        setup.until(lambda: follower.output() or None, "the follower to have some of the log")
        setup.until(lambda: waiter.answered() or None, "the waiting client's stream")
        assert [one.code() for one in both] == [None, None]

        setup.stop_controller()
        for one in both:
            setup.until(lambda one=one: "reconnecting" in one.said() or None, "a client to miss the controller")
        setup.allow(node, run, 20)  # the engine goes on meanwhile
        assert [one.code() for one in both] == [None, None]
        setup.start_controller()

        half = len(history.log_of(SHAPE, 1)) + len(history.log_of(SHAPE, 2)) // 2
        setup.until(lambda: len(follower.output()) >= half or None, "the follower to go on")
        setup.allow(node, run, EVENTS)
        for one in both:
            setup.until(lambda one=one: None if one.code() is None else True, "a client to end")
        assert (follower.code(), follower.output()) == (DONE, whole_log()), follower.said()
        assert waiter.code() == DONE and waiter.output().endswith(b"  verdict=succeeded\n"), waiter.said()
    assert log(other, run) == whole_log()
