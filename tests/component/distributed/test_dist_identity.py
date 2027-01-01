"""`python -m ralphd.dist.worker identity` and the node key it stores (C.1, C.4): what it prints and
`register` takes, the current key and the candidate through a kill at each durable step, what alone
promotes a candidate, and the starts that refuse."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import admin_server
from ralphd.dist.controller.controller import Controller
from ralphd.dist.protocol import codec, upgrade
from ralphd.dist.protocol.durable import Filesystem, is_temporary
from ralphd.dist.worker import keys
from ralphd.dist.worker import start as worker_start
from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.fs import Op, RecordingFilesystem
from tests.component.distributed.test_dist_format_marks import MARK, installed, tree  # noqa: F401 - fixture
from tests.component.distributed.test_dist_worker_start import Admitting, node  # noqa: F401 - fixture
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

REPOSITORY = Path(__file__).resolve().parents[3]
CURRENT, CANDIDATE = keys.generate(), keys.generate()


def held(state: Path) -> tuple[str | None, str | None]:
    """The ids of the current key and of the candidate. No other file holds a key."""
    names = {name for name in os.listdir(state) if "node_key" in name and not is_temporary(name)}
    assert names <= {keys.CURRENT_FILE, keys.CANDIDATE_FILE}
    found = [keys.read(state / name) for name in (keys.CURRENT_FILE, keys.CANDIDATE_FILE)]
    return tuple(None if key is None else key.key_id for key in found)


def store(state: Path, current: keys.NodeKey | None = None, candidate: keys.NodeKey | None = None) -> None:
    for name, key in ((keys.CURRENT_FILE, current), (keys.CANDIDATE_FILE, candidate)):
        if key is not None:
            keys.write(state / name, key)


async def command(*arguments: str) -> tuple[int, str, str]:
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "ralphd.dist.worker", *arguments, cwd=REPOSITORY, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    output, errors = await asyncio.wait_for(process.communicate(), wait_bound())
    return process.returncode, output.decode(), errors.decode()


# ---- what it prints ---------------------------------------------------------------------------------


async def test_what_identity_prints_registers_the_node_whose_worker_then_promotes(
    node, tmp_path, monkeypatch  # noqa: F811
) -> None:
    (tmp_path / "admitting").mkdir()
    controller = Admitting(tmp_path / "admitting", monkeypatch, seed=False)
    controller.controller = Controller(clock=FakeClock(), node_auth="key")
    try:
        async with node.launching(), controller.listening() as url:
            node.config(url)
            status, output, errors = await command("identity", str(node.config_file))
            assert (status, errors) == (0, "")
            printed = codec.decode(output.encode())
            _, candidate = held(node.state)
            assert printed == {
                "node": "node-a", "identity": "inst-a",
                "public_key": keys.read(node.state / keys.CANDIDATE_FILE).public_key,
            }
            assert await command("identity", str(node.config_file)) == (0, output, "")  # the same candidate

            admin = admin_server.Admin(controller.controller, controller.ledger, catalogue="catalogue")
            registered = await admin.handle(socket_line.line({"verb": "register", **printed}))
            assert registered == {"ok": True, "node": "node-a"}
            async with node.running(url):
                await wait_for_event_async(
                    lambda: held(node.state) == (candidate, None) or None, what="the candidate to be promoted"
                )
                assert controller.eligible()
            assert await command("identity", str(node.config_file)) == (0, output, "")  # now the current one
    finally:
        controller.conn.close()


async def test_a_welcome_of_the_current_key_leaves_the_candidate(node, tmp_path, monkeypatch) -> None:  # noqa: F811
    (tmp_path / "admitting").mkdir()
    controller = Admitting(tmp_path / "admitting", monkeypatch, seed=False)
    controller.controller = Controller(clock=FakeClock(), node_auth="key")
    store(node.state, CURRENT, CANDIDATE)
    try:
        admin = admin_server.Admin(controller.controller, controller.ledger, catalogue="catalogue")
        asked = {"verb": "register", "node": "node-a", "identity": "inst-a", "public_key": CURRENT.public_key}
        assert (await admin.handle(socket_line.line(asked)))["ok"]
        async with node.launching(), controller.listening() as url, node.running(url):
            # the welcome binds only after what it promotes is done
            await wait_for_event_async(lambda: node.records.binding()["catalogue"], what="the welcome")
        assert held(node.state) == (CURRENT.key_id, CANDIDATE.key_id)
    finally:
        controller.conn.close()


def test_identity_prints_the_current_key_and_makes_no_candidate(installed, capsys) -> None:  # noqa: F811
    store(installed.state, current=CURRENT)
    capsys.readouterr()
    assert worker_start.main(["identity", str(installed.config)]) == 0
    assert codec.decode(capsys.readouterr().out.encode())["public_key"] == CURRENT.public_key
    assert held(installed.state) == (CURRENT.key_id, None)

    store(installed.state, candidate=CANDIDATE)
    assert worker_start.main(["identity", str(installed.config)]) == 0
    assert codec.decode(capsys.readouterr().out.encode())["public_key"] == CURRENT.public_key


def test_a_key_that_is_found_is_made_durable(tmp_path) -> None:
    store(tmp_path, candidate=CANDIDATE)
    fs = RecordingFilesystem()
    assert keys.registrable(str(tmp_path), fs).key_id == CANDIDATE.key_id
    assert fs.ops == [Op("fsync_dir", str(tmp_path))]


# ---- a kill at each durable step ----------------------------------------------------------------------


class Killed(BaseException):
    pass


class KilledAt(Filesystem):
    """A process killed just before or just after its step `step`: it does nothing more."""

    def __init__(self, step: str, when: str) -> None:
        self.step, self.when, self.dead = step, when, False

    def _do(self, step: str, *arguments):
        if self.dead:
            return None  # not even the removal of its temporary file
        if step == self.step and self.when == "before":
            self.dead = True
            raise Killed
        done = getattr(Filesystem, step)(self, *arguments)
        if step == self.step:
            self.dead = True
            raise Killed
        return done

    def create_temp(self, directory, name):
        return self._do("create_temp", directory, name)

    def write(self, fd, data):
        return self._do("write", fd, data)

    def fsync(self, fd):
        return self._do("fsync", fd)

    def rename(self, source, target):
        return self._do("rename", source, target)

    def fsync_dir(self, directory):
        return self._do("fsync_dir", directory)

    def unlink(self, path):
        return self._do("unlink", path)


STEPS = ("create_temp", "write", "fsync", "rename", "fsync_dir")
WHEN = ("before", "after")


def _renamed(step: str, when: str) -> bool:
    return step == "fsync_dir" or (step, when) == ("rename", "after")


@pytest.mark.parametrize("when", WHEN)
@pytest.mark.parametrize("step", STEPS)
@pytest.mark.parametrize("current", [None, CURRENT], ids=["no_current", "a_current"])
def test_a_kill_while_the_candidate_is_stored_leaves_a_readable_state(tmp_path, current, step, when) -> None:
    store(tmp_path, current=current)
    before = None if current is None else current.key_id
    fs = KilledAt(step, when)

    with pytest.raises(Killed):
        if current is None:
            keys.registrable(str(tmp_path), fs)
        else:  # as a rotation stores one
            keys.write(tmp_path / keys.CANDIDATE_FILE, CANDIDATE, fs)

    now, candidate = held(tmp_path)
    assert now == before
    assert (candidate is not None) is _renamed(step, when)
    again = keys.registrable(str(tmp_path))  # the next process goes on over what was left
    assert again.key_id == (before or candidate or held(tmp_path)[1])


def test_the_promotion_is_one_rename(tmp_path) -> None:
    store(tmp_path, CURRENT, CANDIDATE)
    fs = RecordingFilesystem()
    assert keys.promote(str(tmp_path), CANDIDATE, fs)
    assert fs.ops == [
        Op("rename", str(tmp_path / keys.CANDIDATE_FILE), str(tmp_path / keys.CURRENT_FILE)),
        Op("fsync_dir", str(tmp_path)),
    ]
    assert held(tmp_path) == (CANDIDATE.key_id, None)


@pytest.mark.parametrize("when", WHEN)
@pytest.mark.parametrize("step", ["rename", "fsync_dir"])
@pytest.mark.parametrize("current", [None, CURRENT], ids=["no_current", "a_current"])
def test_a_kill_while_the_candidate_is_promoted_leaves_a_readable_state(tmp_path, current, step, when) -> None:
    store(tmp_path, current, CANDIDATE)
    unpromoted = held(tmp_path)

    with pytest.raises(Killed):
        keys.promote(str(tmp_path), CANDIDATE, KilledAt(step, when))

    assert held(tmp_path) == ((CANDIDATE.key_id, None) if _renamed(step, when) else unpromoted)
    keys.promote(str(tmp_path), CANDIDATE)  # the welcome or `enrolled` that comes again
    assert held(tmp_path) == (CANDIDATE.key_id, None)


@pytest.mark.parametrize("proven", [None, CURRENT, keys.generate()], ids=["no_key", "the_current", "another"])
def test_only_the_candidate_s_own_proof_promotes_it(tmp_path, proven) -> None:
    store(tmp_path, CURRENT, CANDIDATE)
    assert keys.promote(str(tmp_path), proven) is False
    assert held(tmp_path) == (CURRENT.key_id, CANDIDATE.key_id)


def test_without_a_candidate_there_is_nothing_to_promote(tmp_path) -> None:
    store(tmp_path, current=CURRENT)
    assert keys.promote(str(tmp_path), CURRENT) is False
    assert held(tmp_path) == (CURRENT.key_id, None)


# ---- the starts that refuse ----------------------------------------------------------------------------


async def test_identity_beside_a_running_worker_is_worker_locked(installed, tmp_path) -> None:  # noqa: F811
    log = tmp_path / "worker.log"
    with open(log, "wb") as output:
        running = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "ralphd.dist.worker", str(installed.config), cwd=REPOSITORY,
            stdin=asyncio.subprocess.DEVNULL, stdout=output, stderr=output,
        )
    try:
        await wait_for_event_async(lambda: b" checked" in log.read_bytes() or None, what="the worker to start")
        status, output, errors = await command("identity", str(installed.config))
        assert (status, output) == (worker_start.EXIT_REFUSED, "")
        assert errors.startswith("worker: worker_locked: ")
        assert held(installed.state) == (None, None)
        assert running.returncode is None
    finally:
        running.kill()
        await running.wait()


@pytest.mark.parametrize("state", ["pending", "live"])
def test_identity_refuses_an_undrained_a1_directory_as_the_start_does(
    state: str, installed, capsys  # noqa: F811
) -> None:
    installed.as_b1("finished", state)
    before = tree(installed.state, installed.run_root)
    capsys.readouterr()

    assert worker_start.main(["identity", str(installed.config)]) == worker_start.EXIT_REFUSED

    said = capsys.readouterr()
    assert said.err == f"worker: upgrade_needs_drain: {upgrade.b1_refusal([f'assignment a-2 of run run-2 is {state}'])}\n"
    assert said.out == ""
    assert tree(installed.state, installed.run_root) == before
    assert installed.start() == worker_start.EXIT_REFUSED  # the start says the same
    assert capsys.readouterr().err == said.err
    assert tree(installed.state, installed.run_root) == before


def test_identity_marks_a_drained_a1_directory_before_it_makes_a_key(installed, capsys) -> None:  # noqa: F811
    installed.as_b1("finished")
    assert worker_start.main(["identity", str(installed.config)]) == 0
    assert installed.state_mark.read_bytes() == MARK
    assert held(installed.state)[1] is not None


def test_identity_refuses_a_key_it_cannot_read_and_writes_no_other(installed, capsys) -> None:  # noqa: F811
    (installed.state / keys.CANDIDATE_FILE).write_bytes(b'{"private_key":"secret-looking"}')
    before = tree(installed.state)
    capsys.readouterr()

    assert worker_start.main(["identity", str(installed.config)]) == worker_start.EXIT_REFUSED

    said = capsys.readouterr()
    assert said.out == "" and said.err.startswith("worker: installation_inconsistent: the node key cannot be read: ")
    assert "secret-looking" not in said.err
    assert tree(installed.state) == before
