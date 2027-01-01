"""B.5: upgraded, drained directories in use.

b1's processes here are b1's own code: the package as `main` had it before this wave, taken out of the
repository's history. It writes the finished records that the upgrade takes, and it is started again by
mistake over what the upgrade left, and over what a refused upgrade left.
"""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import io
import json
import os
import socket
import sqlite3
import subprocess
import tarfile
import tempfile
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec, upgrade
from ralphd.dist.protocol import line as wire
from ralphd.dist.store import journal, mark
from ralphd.testing.distfake.engine import read_oracle
from ralphd.testing.distfake.proxy import FrameProxy
from ralphd.testing.distfake.relay import FrameRelay
from tests.component.distributed import journalled
from tests.component.distributed.child_watch import sitecustomize as children
from tests.component.distributed.test_dist_loopback import NODE, REPOSITORY, Loopback
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

B1 = "3b4c327e74a4ecfb1b6cb3e82eb71ff37b064658"  # `main` as this wave found it
SUCCEEDS = {"events": 2}
FAILS = {"events": 2, "hold_at": 1, "hold_timeout": 600, "outcome": "failed"}
DONE, FAILED = "run-done", "run-failed"


def _git(directory: str, *arguments: str) -> bytes:
    done = subprocess.run(
        ["git", "-C", directory, *arguments], capture_output=True, timeout=wait_bound(), check=False)
    assert done.returncode == 0, f"b1's code is this test's input and is read from the history: {done.stderr!r}"
    return done.stdout


@pytest.fixture(scope="module")
def b1_source(tmp_path_factory) -> Path:
    """The directory that b1's package is imported from."""
    # from the top: a copy of the tree below a checkout, as a mutation run makes one, has no history of its own
    top = _git(str(REPOSITORY), "rev-parse", "--show-toplevel").decode().strip()
    made = _git(top, "archive", "--format=tar", B1, "src/ralphd")
    into = tmp_path_factory.mktemp("b1")
    with tarfile.open(fileobj=io.BytesIO(made)) as archive:
        archive.extractall(into, filter="data")
    return into / "src"


class Installation(Loopback):
    """A `Loopback` whose processes are b1's inside `b1`, with the API listening and its tokens on."""

    def __init__(self, directory: Path, relay: FrameRelay, source: Path) -> None:
        self.source = source
        super().__init__(directory, relay, node_auth="key")
        self.catalogue = directory / "catalogue.db"
        self.first_admin = directory / "first-admin"
        self.controller_config = json.loads((directory / "controller.json").read_bytes())
        self.controller_config.update(auth="token", first_admin_file=str(self.first_admin),
                                      api_host="127.0.0.1", api_port=0)
        self.upgraded_controller()

    def upgraded_controller(self) -> None:
        self.configure("controller", **self.controller_config)

    def b1s_controller(self) -> None:
        """b1 knows neither of this wave's two directories."""
        self.configure("controller", **{name: value for name, value in self.controller_config.items()
                                        if name not in ("journal_dir", "marks_dir")})

    @contextlib.contextmanager
    def b1(self) -> Iterator[None]:
        """What is started in this block is b1's: processes and the admin client."""
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("PYTHONPATH", str(self.source))
            patch.delenv(children.INTO, raising=False)  # b1's ledger has no journal for the watch to read
            yield

    # ---- the admin socket, which asks for a token too --------------------------------------------

    def token(self) -> str:
        return self.first_admin.read_text().strip()

    def _answer(self, verb: str, arguments: dict[str, Any]) -> dict:
        """The admin socket's reply, asked in this process: a process of the admin client for each request
        would be most of what a test here costs."""
        ident = arguments.pop("id", None)
        if ident is None and verb in wire.WRITE_VERBS:
            ident = uuid.uuid4().hex
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(wait_bound())
            client.connect(self.admin)
            client.sendall(wire.encode_line(verb, arguments, token=self.token(), request_id=ident) + b"\n")
            with client.makefile("rb") as replies:
                return json.loads(replies.readline())

    async def ask(self, verb: str, **arguments: Any) -> dict:
        return await asyncio.to_thread(self._answer, verb, arguments)  # the relay goes on meanwhile

    def look(self, verb: str, **arguments: Any) -> dict:
        reply = self._answer(verb, arguments)
        assert reply.pop("ok"), reply
        return reply

    # ---- processes --------------------------------------------------------------------------------

    async def start(self, role: str) -> Path:
        """Start a launcher or a worker, and wait until the launcher serves."""
        if role != "launcher":
            return self.spawn(role)
        path = str(self.directory / "launcher.sock")
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)  # left by a killed one
        log = self.spawn(role)

        def serving() -> bool | None:
            assert self.processes[role].poll() is None, log.read_text()
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client, contextlib.suppress(OSError):
                client.connect(path)
                return True
            return None

        await wait_for_event_async(serving, what="the launcher's socket")
        return log

    async def node_up(self) -> None:
        await self.start("launcher")
        await self.start("worker")
        await self.linked()

    def node_down(self) -> None:
        for role in ("worker", "launcher"):
            self.kill(role)

    # ---- the runs ---------------------------------------------------------------------------------

    def outcomes(self) -> dict[str, list[tuple[int, str]]]:
        """Each run's verdicts, by epoch."""
        catalogue = self.look("catalogue")
        runs = {one["assignment"]: one["run"] for one in catalogue["assignments"]}
        found: dict[str, list[tuple[int, str]]] = {}
        for pending in catalogue["completion_pending"]:
            given = pending["tuple"]
            found.setdefault(runs[given["assignment"]], []).append((given["epoch"], given["outcome"]))
        return {run: sorted(verdicts) for run, verdicts in found.items()}

    def queued(self) -> list[tuple]:
        with contextlib.closing(sqlite3.connect(self.catalogue)) as conn:
            return conn.execute("SELECT job_id FROM queue").fetchall()

    async def verdict(self, run: str, epoch: int, outcome: str) -> None:
        await wait_for_event_async(
            lambda: (epoch, outcome) in self.outcomes().get(run, []) or None, what=f"the verdict of {run}")

    def engines(self, run: str) -> list[tuple[str, int]]:
        """What the engine of `run` recorded of its starts and locks."""
        return [(one["record"], one["epoch"]) for one in read_oracle(self.root / run)
                if one["record"] in ("start", "lock")]

    async def fail_a_run(self, run: str, epoch: int) -> None:
        """See the held engine of `run` at `epoch` through: two commands once it is at its hold point,
        and it fails."""
        def held() -> bool | None:
            return any(event["epoch"] == epoch for event in self.items("events", run=run)) or None

        await wait_for_event_async(held, what=f"the engine of {run} at its hold point")
        for kind in ("note", "release"):

            async def answered(kind=kind) -> dict:
                while True:  # a reply of `pending` is asked for again with the same id, as a client does
                    reply = await self.ask("command", id=f"{kind}-{epoch}", run=run, kind=kind, arguments={})
                    if (reply["ok"], reply.get("state")) != (True, "pending"):
                        return reply

            reply = await asyncio.wait_for(answered(), wait_bound())
            assert (reply["ok"], reply.get("state")) == (True, "answered"), reply
        await self.verdict(run, epoch, "failed")

    async def history(self) -> None:
        """b1's history: a run that succeeded and one that failed, both finished and recorded."""
        await self.ask("submit", id="submit-done", run=DONE, payload=SUCCEEDS, node=NODE)
        await self.verdict(DONE, 1, "succeeded")
        await self.ask("submit", id="submit-failed", run=FAILED, payload=FAILS, node=NODE)
        await self.fail_a_run(FAILED, 1)

    # ---- the API ----------------------------------------------------------------------------------

    async def api(
        self, method: str, path: str, token: str, body: dict | None = None, **headers: str,
    ) -> tuple[int, Any]:
        log = max(self.directory.glob("controller-*.log"), key=lambda one: int(one.stem.rsplit("-", 1)[1]))
        [url] = [line.rsplit(" ", 1)[1] for line in log.read_text().splitlines()
                 if line.startswith("controller: API listening on ")]
        where = urlsplit(url)

        def asked() -> tuple[int, Any]:
            connection = http.client.HTTPConnection(where.hostname, where.port, timeout=wait_bound())
            try:
                sent = {"Authorization": f"Bearer {token}", **headers}
                if body is not None:
                    sent["Content-Type"] = "application/json"
                connection.request(method, path, None if body is None else codec.canonical_dumps(body), sent)
                reply = connection.getresponse()
                return reply.status, json.loads(reply.read())
            finally:
                connection.close()

        return await asyncio.to_thread(asked)

    async def recorded(self, token: str) -> dict[str, Any]:
        """What the worker's records and the run directories say of the finished runs."""
        said = {}
        for run in (DONE, FAILED):
            for what in ("status", "iterations"):
                status, body = await self.api("GET", f"/api/v1/runs/{run}/{what}", token)
                assert status == 200, (run, what, body)
                said[f"{run}/{what}"] = body
        return said

    def run_files(self) -> dict[str, bytes]:
        """Every file of the two runs' directories."""
        return {
            str(path.relative_to(self.root)): path.read_bytes()
            for run in (DONE, FAILED) for path in sorted((self.root / run).rglob("*")) if path.is_file()
        }

    def node_files(self) -> dict[str, bytes]:
        """Every file of the state directory and of the run root."""
        return {
            str(path.relative_to(self.directory)): path.read_bytes()
            for top in (self.directory / "state", self.root) for path in sorted(top.rglob("*")) if path.is_file()
        }

    def marks(self) -> tuple[bytes, bytes]:
        return ((self.directory / "state" / upgrade.STATE_MARK).read_bytes(),
                (self.root / upgrade.RUN_ROOT_MARK).read_bytes())


def _marks(value: int) -> tuple[bytes, bytes]:
    return (codec.canonical_dumps({"format": value}),) * 2


@contextlib.asynccontextmanager
async def b1_installation(source: Path) -> AsyncIterator[Installation]:
    """An installation of b1's with node-a joined and its processes running."""
    with tempfile.TemporaryDirectory(prefix="b1-") as short:  # a socket path is short
        async with FrameRelay(FrameProxy(seed=98), "", name=NODE) as relay:
            one = Installation(Path(os.path.realpath(short)), relay, source)
            try:
                with one.b1():
                    one.b1s_controller()
                    status, output = await one.run(*one.command_line("controller", "--init"))
                    assert status == 0, output
                    await one.start_controller()
                    await one.join()
                    await one.linked()
                yield one
            except BaseException:
                print(one.logs())
                raise
            finally:
                one.close()


def _legacy_command(catalogue: Path) -> None:
    """A command that a1 had bound and answered, as b1's migration of an a1 catalogue keeps it."""
    with contextlib.closing(sqlite3.connect(catalogue)) as conn, conn:
        [(run, epoch, assignment, issued)] = conn.execute(
            "SELECT run_id, epoch, assignment_id, issue_generation FROM assignments WHERE run_id = ?",
            (DONE,)).fetchall()
        conn.execute(
            "INSERT INTO command_bindings (command_id, run_id, epoch, assignment_id, kind, arguments,"
            " bound_generation, answer, principal, principal_name, legacy)"
            " VALUES ('legacy-1', ?, ?, ?, 'note', '{}', ?, '{\"answer\":\"ok\",\"result\":7}', NULL, NULL, 1)",
            (run, epoch, assignment, issued + 1))  # bound after its assignment was issued


# What is started by mistake: b1's worker, its launcher, or both.
MISTAKES = {"worker": ("worker",), "launcher": ("launcher",), "both": ("launcher", "worker")}
# what each of them writes as it starts, before it speaks to anybody
COUNTER = {"worker": "state/attempt.json", "launcher": "runs/.launcher/generation.json"}


async def _by_mistake(one: Installation, roles: tuple[str, ...]) -> None:
    """Start b1's `roles` over the upgraded directories, let each do what it does at its start, and stop
    them. b1's binaries don't read the mark's value."""
    with one.b1():
        for role in roles:
            log = await one.start(role)
            if role == "worker":
                # it has read its records and written what it writes at a start by the time it dials
                def refused(log=log) -> bool | None:
                    assert one.processes["worker"].poll() is None, log.read_text()
                    dialled = "worker: link failed: " in log.read_text()
                    return (dialled and "an opening is refused: unsupported_version" in one.logs()) or None

                await wait_for_event_async(refused, what="b1's worker to be refused")
        assert one.node() is None  # the upgraded controller welcomes no worker of b1's
    for role in roles:
        one.kill(role)


@pytest.mark.parametrize("mistake", MISTAKES)
async def test_b1s_processes_started_by_mistake_leave_the_finished_records_usable(b1_source, mistake) -> None:
    async with b1_installation(b1_source) as one:
        with one.b1():
            await one.history()
        assert one.marks() == _marks(upgrade.B1_FORMAT)
        one.node_down()
        one.kill("controller")

        # the upgrade: the controller first, then each directory by its new process
        one.upgraded_controller()
        await one.start_controller()
        await one.node_up()
        assert one.marks() == _marks(upgrade.FORMAT)
        bearer = one.token()
        recorded, files = await one.recorded(bearer), one.run_files()
        engines = {run: one.engines(run) for run in (DONE, FAILED)}
        assert engines == {run: [("start", 1), ("lock", 1)] for run in (DONE, FAILED)}
        one.node_down()

        was = one.node_files()
        await _by_mistake(one, MISTAKES[mistake])
        now = one.node_files()
        # b1's processes did write over these directories, each its own counter and nothing of a run
        assert {name for name in {*was, *now} if was.get(name) != now.get(name)} == {
            COUNTER[role] for role in MISTAKES[mistake]}

        await one.node_up()
        assert one.marks() == _marks(upgrade.FORMAT)
        assert await one.recorded(bearer) == recorded
        assert one.run_files() == files
        assert {run: one.engines(run) for run in (DONE, FAILED)} == engines
        catalogue = one.look("catalogue")
        assert (catalogue["stop"], catalogue["holds"]) == (None, [])
        # the records are those a resume goes on from: the next epoch, and the one before stays
        assert await one.ask("resume", run=DONE) == {"ok": False, "status": 409, "reason": "succeeded"}
        assert (await one.ask("resume", id="again", run=FAILED))["epoch"] == 2
        await one.fail_a_run(FAILED, 2)
        assert one.outcomes() == {DONE: [(1, "succeeded")], FAILED: [(1, "failed"), (2, "failed")]}
        assert one.engines(DONE) == engines[DONE]
        assert one.engines(FAILED) == [("start", 1), ("lock", 1), ("start", 2), ("lock", 2)]


async def test_what_b1_gave_out_holds_after_the_upgrade_and_b1_refuses_the_catalogue(b1_source) -> None:
    async with b1_installation(b1_source) as one:
        with one.b1():
            await one.history()
            first = one.token()
            status, made = await one.api(
                "POST", "/api/v1/tokens", first, {"name": "eyes", "role": "viewer"},
                **{"Idempotency-Key": uuid.uuid4().hex})
            assert status == 200, made
            one.node_down()
            one.kill("controller")
        _legacy_command(one.catalogue)
        verdicts = {DONE: [(1, "succeeded")], FAILED: [(1, "failed")]}

        one.upgraded_controller()
        await one.start_controller()
        for token in (first, made["token"]):
            status, said = await one.api("GET", "/api/v1/whoami", token)
            assert status == 200, said
        assert await one.ask("command", id="legacy-1", run=DONE, kind="note", arguments={}) == {
            "ok": False, "status": 409, "reason": "command_id_reused"}
        assert one.queued() == []
        await one.node_up()
        assert one.queued() == [] and one.outcomes() == verdicts
        assert (await one.ask("resume", id="again", run=FAILED))["epoch"] == 2
        await one.fail_a_run(FAILED, 2)
        # a whole dispatch later, no finished job has been queued or reserved again
        assert one.queued() == []
        assert sorted((a["run"], a["epoch"]) for a in one.look("catalogue")["assignments"]) == [
            (DONE, 1), (FAILED, 1), (FAILED, 2)]
        assert one.engines(DONE) == [("start", 1), ("lock", 1)]
        one.node_down()
        one.kill("controller")

        with one.b1():
            one.b1s_controller()
            status, said = await one.run(*one.command_line("controller"))
        assert status != 0 and "too_new" in said, said


async def test_a_drained_machine_beside_an_undrained_controller_leaves_the_three_stores_b1s(b1_source) -> None:
    async with b1_installation(b1_source) as one:
        with one.b1():
            await one.history()
            one.node_down()  # the machine is drained
            await one.unlinked()  # a controller that still counts the link would reserve for it
            await one.ask("submit", id="submit-waiting", run="run-waiting", payload=SUCCEEDS, node=NODE)
            one.kill("controller")

        def dump() -> list[str]:
            with contextlib.closing(sqlite3.connect(one.catalogue)) as conn:
                return list(conn.iterdump())

        held, stores = one.node_files(), dump()

        one.upgraded_controller()
        status, said = await one.run(*one.command_line("controller"))

        assert status != 0 and "upgrade_needs_drain" in said and "run run-waiting is queued" in said, said
        assert dump() == stores
        where = journalled.directories(one.catalogue)
        assert mark.read(mark.path_in(where["marks_dir"])) is None
        assert not os.path.exists(journal.path_in(where["journal_dir"]))
        assert one.node_files() == held and one.marks() == _marks(upgrade.B1_FORMAT)

        # and b1 may run again to finish the drain
        with one.b1():
            one.b1s_controller()
            await one.start_controller()
            await one.node_up()
            await one.verdict("run-waiting", 1, "succeeded")
