"""The format marks, and a worker's and a launcher's refusal of an undrained directory of b1's (PRD C.8,
B.5).

A directory "as b1 writes it" is one this build's own writers made, records and all, with the format
marks at b1's value. Every start is the command's own, stopped where it would begin to reconcile or to
serve.
"""

from __future__ import annotations

import asyncio
import os
import stat
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.launcher import server
from ralphd.dist.launcher.launcher import Launcher
from ralphd.dist.lock import try_lock
from ralphd.dist.protocol import codec, upgrade
from ralphd.dist.worker import start as worker_start
from ralphd.dist.worker.records import WorkerRecords
from ralphd.testing.distfake import manifests
from tests.component.distributed.test_dist_launcher_reconcile import PAYLOAD, Node, ask
from tests.component.distributed.test_dist_worker_records import BINDING, CANCELLED, EXITED, FRAME

pytestmark = pytest.mark.component

MARK = b'{"format":3}'
B1_MARK = b'{"format":2}'


class Reached(Exception):
    """The start passed the format check and got to what comes after it."""


def tree(*roots: Path) -> dict[str, tuple[int, int, bytes | None]]:
    found = {}
    for root in roots:
        for path in [root, *root.rglob("*")]:
            status = os.lstat(path)
            data = path.read_bytes() if stat.S_ISREG(status.st_mode) else None
            found[str(path)] = (status.st_mode, status.st_mtime_ns, data)
    return found


class Installed:
    """A worker's two directories, made by ``--init``."""

    def __init__(self, root: Path) -> None:
        self.state, self.run_root = root / "state", root / "runs"
        self.config = root / "worker.json"
        self.config.write_bytes(codec.canonical_dumps({
            "node": "node-a", "controller_url": "ws://127.0.0.1:9", "state_dir": str(self.state),
            "run_root": str(self.run_root), "launcher_socket": str(root / "launcher.sock"),
            "heartbeat_interval": 5, "heartbeat_deadline": 15, "backoff_base": 1, "backoff_ceiling": 30,
            "retransmit_interval": 2,
        }))
        assert worker_start.main(["--init", str(self.config)]) == 0
        self.state_mark = self.state / upgrade.STATE_MARK
        self.root_mark = self.run_root / upgrade.RUN_ROOT_MARK

    def as_b1(self, *states: str) -> None:
        """With b1's marks, bound, with one assignment record at each of `states`, a command at
        ``begin`` and an unacked evidence entry, so that a reconciliation would show."""
        self.state_mark.write_bytes(B1_MARK)
        self.root_mark.write_bytes(B1_MARK)

        async def write() -> None:
            records = WorkerRecords(self.state)
            await records.bind(manifests.CATALOGUE, 5)
            for n, state in enumerate(states, 1):
                name = f"a-{n}"
                await records.accept({**FRAME, "assignment": name, "run": f"run-{n}"})
                if state == "live":
                    await records.mark_live(name)
                elif state == "finished":
                    await records.finish(name, {**EXITED, "assignment": name})
                elif state == "never_started":
                    await records.never_start(name, {**CANCELLED, "assignment": name})
                assert records.assignment(name)["state"] == state
            await records.begin_command("c-1", BINDING)
            await records.log_evidence("kind", {})

        asyncio.run(write())

    def start(self) -> int:
        return worker_start.main([str(self.config)])


@pytest.fixture
def installed(tmp_path):
    (tmp_path / "worker").mkdir(mode=0o700)  # beside the launcher tests' run root
    return Installed(tmp_path / "worker")


@pytest.fixture
def reconciling(monkeypatch) -> list[str]:
    """The state directories whose start got to reconciling, each stopped there."""
    reached: list[str] = []

    async def stop(records) -> set[str]:
        reached.append(records.state_dir)
        raise Reached

    monkeypatch.setattr(WorkerRecords, "unfinish_begun", stop)
    return reached


@pytest.mark.parametrize("state", ["pending", "live"])
def test_a_worker_refuses_a_b1_state_directory_with_an_unsettled_record(
    state: str, installed, reconciling, capsys, monkeypatch
) -> None:
    installed.as_b1("finished", state)
    before = tree(installed.state, installed.run_root)
    capsys.readouterr()

    assert installed.start() == worker_start.EXIT_REFUSED

    said = capsys.readouterr()
    assert said.err == f"worker: upgrade_needs_drain: {upgrade.b1_refusal([f'assignment a-2 of run run-2 is {state}'])}\n"
    assert said.out == "" and reconciling == []
    assert tree(installed.state, installed.run_root) == before

    # b1's start is this one without the format check: it accepts the directory as it was left
    monkeypatch.setattr(WorkerRecords, "_require_format", WorkerRecords._open)
    with pytest.raises(Reached):
        installed.start()
    assert reconciling == [str(installed.state)]


def test_a_worker_refuses_a_record_it_cannot_read(installed, reconciling, capsys) -> None:
    installed.as_b1("finished")
    [record] = (installed.state / "assignments").iterdir()
    record.write_bytes(b'{"run":')
    before = tree(installed.state)

    assert installed.start() == worker_start.EXIT_REFUSED

    assert "upgrade_needs_drain" in capsys.readouterr().err
    assert reconciling == [] and tree(installed.state) == before


def test_a_drained_b1_state_directory_is_marked_an_unfinished_command_notwithstanding(installed, reconciling) -> None:
    installed.as_b1("finished", "never_started")

    async def unfinished() -> None:
        await WorkerRecords(installed.state).mark_unfinished("c-1")

    asyncio.run(unfinished())
    assert WorkerRecords(installed.state).command("c-1")["state"] == "unfinished"

    with pytest.raises(Reached):  # the mark is there by the time the start reconciles
        installed.start()

    assert reconciling == [str(installed.state)]
    assert installed.state_mark.read_bytes() == MARK
    assert installed.root_mark.read_bytes() == B1_MARK  # the launcher's to raise


def test_a_marked_state_directory_with_a_live_record_is_not_checked(installed, reconciling, monkeypatch) -> None:
    installed.as_b1("live", "pending")
    upgrade.write_mark(str(installed.state_mark))
    monkeypatch.setattr(WorkerRecords, "_undrained", lambda records: pytest.fail("a marked directory was checked"))

    with pytest.raises(Reached):
        installed.start()

    assert reconciling == [str(installed.state)]


def test_a_fresh_init_marks_both_directories(installed) -> None:
    for mark in (installed.state_mark, installed.root_mark):
        assert mark.read_bytes() == MARK
        assert stat.S_IMODE(mark.stat().st_mode) == 0o600
    assert not os.path.samefile(installed.state_mark, installed.root_mark)


def test_init_over_a_run_root_a_launcher_has_records_in_leaves_its_mark_to_the_launcher(tmp_path) -> None:
    (tmp_path / "runs").mkdir(mode=0o700)
    (tmp_path / "runs" / ".launcher").mkdir()

    installed = Installed(tmp_path)

    assert installed.state_mark.read_bytes() == MARK
    assert not installed.root_mark.exists()


def _b1(node: Node) -> Path:
    """Close the node's launcher and give it b1's mark: what is left is b1's."""
    node.launcher.close()
    node.launcher = None
    mark = node.root / upgrade.RUN_ROOT_MARK
    mark.write_bytes(B1_MARK)
    return mark


def _leave(node: Node, state: str, assignment: str = "a-1") -> None:
    """Have the launcher record `state` for an assignment of its own run."""
    run = f"run-{assignment[-1]}"
    launcher = node.launcher or node.open()
    if state in ("starting", "live"):
        answer = launcher.handle(
            {"verb": "start", "run": run, "assignment": assignment, "epoch": 1, "payload": PAYLOAD}
        )
        assert answer["state"] == "starting"
        assert node.spawned[-1].engine.start()
        if state == "live":
            launcher.poll()
    elif state == "ambiguous":
        held = try_lock(node.root / run)
        launcher.handle({"verb": "start", "run": run, "assignment": assignment, "epoch": 1, "payload": PAYLOAD})
        held.release()
    else:
        assert state == "cancelled"
        launcher.handle({"verb": "cancel", "run": run, "assignment": assignment, "epoch": 1, "command": "c-9"})
    assert node.record(assignment)["state"] == state


def _launch(node: Node, path: Path, monkeypatch) -> int:
    """The launcher's command over the node's run root; `Reached` where it would serve."""

    async def serve(launcher, socket_path) -> None:
        raise Reached

    monkeypatch.setattr(server, "serve_forever", serve)
    config = path / "launcher.json"
    config.write_bytes(codec.canonical_dumps({
        "socket": str(path / "launcher.sock"), "run_root": str(node.root), "engine_command": ["engine"],
        "launch_timeout": 10,
    }))
    return server.main([str(config)])


@pytest.fixture
def node(tmp_path):
    node = Node(tmp_path / "runs")
    yield node
    node.close()


@pytest.mark.parametrize("state", ["starting", "live", "ambiguous"])
def test_a_launcher_refuses_a_b1_run_root_with_an_unsettled_state(
    state: str, node, tmp_path, capsys, monkeypatch
) -> None:
    _leave(node, state)
    node.write_effect("begin", assignment="a-2")  # a start that reconciled would finish it
    _b1(node)
    generation = node.generation()
    before = tree(node.root)

    assert _launch(node, tmp_path, monkeypatch) == server.EXIT_REFUSED

    said = capsys.readouterr().err
    assert said == f"launcher: upgrade_needs_drain: {upgrade.b1_refusal([f'assignment a-1 of run run-1 is {state}'])}\n"
    assert tree(node.root) == before

    # b1's start is this one without the format check: it accepts the run root as it was left
    monkeypatch.setattr(Launcher, "_require_format", lambda launcher: None)
    node.open()
    assert node.generation() == generation + 1


def test_both_processes_name_every_cause_in_the_same_words(node, installed, tmp_path, capsys, monkeypatch) -> None:
    for n, state in enumerate(("starting", "ambiguous"), 1):
        _leave(node, state, f"a-{n}")
    _b1(node)
    installed.as_b1("pending", "live")
    capsys.readouterr()

    assert installed.start() == worker_start.EXIT_REFUSED
    worker = capsys.readouterr().err.strip()
    assert _launch(node, tmp_path, monkeypatch) == server.EXIT_REFUSED
    launcher = capsys.readouterr().err.strip()

    for said, causes in ((worker, ("pending", "live")), (launcher, ("starting", "ambiguous"))):
        for n, state in enumerate(causes, 1):
            assert f"assignment a-{n} of run run-{n} is {state}" in said

    def words(said: str) -> str:
        reason, _, rest = said.partition(": ")[2].partition(": this directory")
        return reason + "|" + rest[rest.index(". Nothing in the directory"):]

    assert words(worker) == words(launcher)


def test_a_drained_b1_run_root_is_marked_an_uncertain_effect_notwithstanding(node) -> None:
    _leave(node, "cancelled")
    node.write_effect("uncertain", assignment="a-1")
    mark = _b1(node)

    node.open()

    assert mark.read_bytes() == MARK
    assert node.effect(assignment="a-1") == "uncertain"


def test_a_marked_run_root_with_a_live_engine_starts_by_a1s_rules(node, monkeypatch) -> None:
    _leave(node, "live")
    monkeypatch.setattr(upgrade, "b1_refusal", lambda causes: pytest.fail("a marked run root was checked"))

    again = node.open()

    assert ask(again)["state"] == "live"
    assert (node.root / upgrade.RUN_ROOT_MARK).read_bytes() == MARK


def test_a_launcher_that_makes_its_run_root_marks_it_and_init_keeps_the_mark(tmp_path) -> None:
    launcher = Launcher(run_root=tmp_path / "runs", engine_command=["engine"], launch_timeout=10, clock=None)
    launcher.open()
    launcher.close()
    assert (tmp_path / "runs" / upgrade.RUN_ROOT_MARK).read_bytes() == MARK

    assert Installed(tmp_path).root_mark.read_bytes() == MARK
