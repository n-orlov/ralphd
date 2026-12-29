"""C.8: a whole a1 installation is drained, then upgraded by the steps docs/distributed.md lists.

An undrained catalogue is refused by the controller's own start; a worker's and a launcher's refusals
of their undrained directories are in test_dist_format_marks. The upgrade runs real processes over an
installation made as a1 writes one (``test_dist_history_upgrade.as_a1``).
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import stat
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import start
from ralphd.dist.protocol import codec, engine_records, frames, private, transport, upgrade
from ralphd.dist.protocol.durable import read_record
from ralphd.dist.store import consistency
from ralphd.dist.worker.records import WorkerRecords
from ralphd.testing.distfake.proxy import of_type
from tests.component.distributed.test_dist_admin import short  # noqa: F401 - fixture
from tests.component.distributed.test_dist_api_gate import ask
from tests.component.distributed.test_dist_history_upgrade import as_a1
from tests.component.distributed.test_dist_loopback import NODE, RUN, Loopback, loopback
from tests.component.distributed.test_dist_opening import _version_1_hello, heard, said
from tests.component.distributed.test_dist_upgrade_check import STATES, _catalogue
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

DONE, AFTER = "run-ok", "run-after"
# the failed run, held after its first event so that it takes a command
FAILS = {"events": 2, "hold_at": 1, "hold_timeout": 600, "outcome": "failed"}


def _a1_config(directory: Path, path: Path) -> Path:
    """A controller's configuration with a1's keys and no others."""
    config = directory / "controller.json"
    config.write_bytes(codec.canonical_dumps({
        "listen_host": "127.0.0.1", "listen_port": 0, "catalogue": str(path),
        "admin_socket": str(directory / "admin.sock"), "heartbeat_interval": 5, "heartbeat_deadline": 15,
    }))
    return config


@pytest.mark.parametrize("state", STATES)
def test_the_controller_does_not_start_over_an_undrained_a1_catalogue(state, short, capsys) -> None:  # noqa: F811
    statements, cause = STATES[state]
    path = _catalogue(short, *statements)
    before = path.read_bytes()
    served: list[str] = []

    async def serve(controller, config, ledger) -> None:
        served.append("controller")

    assert start.main([str(_a1_config(short, path))], serve=serve) == start.EXIT_REFUSED

    refused = capsys.readouterr().err
    assert refused.startswith(f"controller: upgrade_needs_drain: this catalogue is a1's and is not drained: {cause}.")
    assert "Start the old version again" in refused or "stays on the old version" in refused
    assert served == []
    assert path.read_bytes() == before
    assert sorted(p.name for p in short.glob("catalogue.db*") if p.stat().st_size) == ["catalogue.db"]
    assert consistency.classify_with_consistency(path).ok, "a1 itself starts from this file"


class Upgraded:
    """The upgraded installation as its admin sees it: the API, with the first admin's token."""

    def __init__(self, one: Loopback) -> None:
        self.one = one
        self.port = 0
        self.token = ""

    async def start_controller(self) -> None:
        await self.one.start_controller()

        def serving() -> str | None:
            log = max(self.one.directory.glob("controller-*.log"), key=lambda path: int(path.stem.split("-")[1]))
            lines = log.read_text().splitlines()
            found = [line for line in lines if line.startswith("controller: API listening on ")]
            return found[0].rsplit(":", 1)[1].strip("/") if found else None

        self.port = int(await wait_for_event_async(serving, what="the API to listen"))
        self.token = (self.one.directory / "first-admin").read_text().strip()

    async def get(self, path: str) -> Any:
        status, found = await ask(self.port, f"/api/v1/{path}", bearer=self.token)
        assert status == 200, found
        return found

    async def post(self, path: str, request: str, **body: Any) -> tuple[int, Any]:
        return await ask(
            self.port, f"/api/v1/{path}", method="POST", bearer=self.token, body=codec.canonical_dumps(body),
            headers=("Content-Type: application/json", f"Idempotency-Key: {request}"),
        )

    async def eligible(self) -> None:
        async def welcomed() -> bool:
            return any(node["eligible"] for node in (await self.get("nodes"))["items"])

        await _until(welcomed)

    async def verdict(self, run: str, epoch: int) -> str:
        async def found() -> str | None:
            pending = (await self.get("catalogue"))["completion_pending"]
            return next((e["tuple"]["outcome"] for e in pending if (e["run"], e["epoch"]) == (run, epoch)), None)

        return await _until(found)


async def _until(found) -> Any:
    """Ask `found` again until it answers something."""

    async def asked() -> Any:
        while not (value := await found()):
            pass
        return value

    return await asyncio.wait_for(asked(), wait_bound())


def _tables(one: Loopback) -> dict[str, list[tuple]]:
    """What the catalogue holds of jobs, runs, assignments, verdicts and nodes, by a1's columns."""
    path = one.directory / "catalogue.db"
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as conn:
        return {
            table: conn.execute(f"SELECT {columns} FROM {table} ORDER BY 1, 2").fetchall()
            for table, columns in {
                "catalogue_meta": "id, catalogue_id",
                "nodes": "name, installation, registered_generation",
                "jobs": "job_id, run_id, payload_sha256",
                "runs": "run_id, owner_job, node, installation, created_generation",
                "assignments": "assignment_id, run_id, epoch, node, payload_sha256",
                "verdicts": "*",
            }.items()
        }


def _kept(one: Loopback) -> dict[str, bytes]:
    """The worker's identity and records, and the run root's marker, as their bytes."""
    found = [one.directory / "state" / "installation.json", Path(engine_records.run_root_marker_path(one.root))]
    for name in ("assignments", "commands"):
        found += sorted((one.directory / "state" / name).glob("*.json"))
    return {str(path): path.read_bytes() for path in found}


async def _a1_history(one: Loopback) -> None:
    """Under this build with no token and no node key: a run that succeeds, then one that takes two
    commands and fails, whose events and completion the worker never sees acknowledged."""
    losing = []
    acks = of_type("event_ack", "link_ack")
    one.relay.proxy.set_mode("drop", sender=frames.CONTROLLER, match=lambda data: bool(losing) and acks(data))
    await one.join()
    await one.linked()

    async def settled(run: str) -> None:
        def found() -> bool | None:
            return any(e["run"] == run for e in one.look("catalogue")["completion_pending"]) or None

        await wait_for_event_async(found, what=f"the verdict of {run}")

    await one.ask("submit", id="s-ok", run=DONE, payload={"events": 1}, node=NODE)
    await settled(DONE)
    losing.append(True)
    await one.ask("submit", id="s-1", run=RUN, payload=FAILS, node=NODE)
    await one.committed(1)
    for command, kind in (("a1-note", "note"), ("a1-release", "release")):
        await one.command(command, kind)
    await settled(RUN)
    for role in ("worker", "launcher", "controller"):
        one.kill(role)
    losing.clear()


async def test_a_drained_a1_installation_is_upgraded_by_the_documented_steps() -> None:
    async with loopback() as one:
        await _a1_history(one)
        state = one.directory / "state"
        as_a1(one.directory / "catalogue.db", state, one.root)
        os.chmod(one.directory, 0o755)  # as the umask left the catalogue's directory and a1 the run root
        os.chmod(one.root, 0o755)
        assert WorkerRecords(state).watermark(RUN, 1) < FAILS["events"], "an acknowledgement was lost"
        before, kept = _tables(one), _kept(one)
        bound = read_record(state / "binding.json", None)["catalogue"]
        identity = read_record(state / "installation.json", None)["identity"]
        upgraded = Upgraded(one)
        a1_keys = {
            name: value for name, value in codec.decode((one.directory / "controller.json").read_bytes()).items()
            if name not in ("auth", "node_auth")
        }
        one.configure(
            "controller", **a1_keys, api_host="127.0.0.1", api_port=0,
            first_admin_file=str(one.directory / "first-admin"),
        )

        # step 3: close the directories
        status, output = await one.run(*one.command_line("controller"))
        assert status != 0 and private.NOT_PRIVATE in output, output
        os.chmod(one.directory, 0o700)
        os.chmod(one.root, 0o700)
        assert stat.S_IMODE(os.stat(state).st_mode) == 0o700

        # step 5: start the controller
        await upgraded.start_controller()

        async with transport.dial(one.relay.target) as old:  # a1's worker
            await said(old, _version_1_hello(0))
            assert await heard(old) == ("closed", "unsupported_version")

        one.spawn("launcher")
        one.spawn("worker")  # upgraded, not yet joined

        async def keyless() -> bool:
            rows = (await upgraded.get("audit?order=newest"))["items"]
            return any(row["reason"] == "node_key_missing" for row in rows)

        await _until(keyless)
        assert [node["eligible"] for node in (await upgraded.get("nodes"))["items"]] == [False]
        one.kill("worker")

        # steps 6 and 7: an enrolment token for each node's existing name, and `join`
        for node in (await upgraded.get("nodes"))["items"]:
            status, issued = await upgraded.post("nodes/enrolment-tokens", f"e-{node['node']}", node=node["node"])
            assert status == 200, issued
            token = one.directory / "enrolment-token"
            token.write_text(issued["token"] + "\n")
            status, output = await one.run(*one.command_line("worker", "join"), "--token-file", str(token))
            assert status == 0, output

        # step 8: start
        one.spawn("worker")
        await upgraded.eligible()

        await wait_for_event_async(
            lambda: WorkerRecords(state).watermark(RUN, 1) == FAILS["events"] or None,
            what="the lost acknowledgement to be made good",
        )

        # what is kept
        assert _tables(one) == before
        assert _kept(one) == kept
        assert read_record(state / "binding.json", None)["catalogue"] == bound
        assert (await upgraded.get("catalogue"))["id"] == bound
        assert [(n["node"], n["identity"]) for n in (await upgraded.get("nodes"))["items"]] == [(NODE, identity)]
        assert (state / upgrade.STATE_MARK).exists() and (one.root / upgrade.RUN_ROOT_MARK).exists()

        # the settled runs of a1 are readable, and say what they are
        runs = {run["run_id"]: run["legacy"] for run in (await upgraded.get("runs"))["items"]}
        assert runs == {DONE: True, RUN: True}
        assert (await upgraded.get(f"runs/{RUN}"))["legacy"] is True
        commands = (await upgraded.get(f"commands?run={RUN}"))["items"]
        assert [(c["command_id"], c["principal"], c["legacy"], c["state"]) for c in commands] == [
            ("a1-note", "unknown", True, "answered"), ("a1-release", "unknown", True, "answered")
        ]
        events = (await upgraded.get(f"events?run={RUN}"))["items"]
        assert [(e["epoch"], e["seq"]) for e in events] == [(1, 1), (1, 2)]

        # the failed one is resumed to success, and only its new epoch records history
        status, resumed = await upgraded.post(f"runs/{RUN}/resume", "r-1", payload={"events": 2})
        assert (status, resumed["epoch"]) == (200, 2), resumed
        assert await upgraded.verdict(RUN, 2) == "succeeded"
        status, refused = await upgraded.post(f"runs/{RUN}/resume", "r-2")
        assert (status, refused["reason"]) == (409, "succeeded")
        records = [read_record(path, None) for path in (state / "assignments").glob("*.json")]
        assert sorted((r["run"], r["epoch"], r.get("history")) for r in records) == [
            (RUN, 1, None), (RUN, 2, True), (DONE, 1, None)
        ]
        found = (one.root / RUN / "iterations").iterdir()
        assert [json.loads((path / "meta.json").read_bytes())["epoch"] for path in found] == [2]
        assert not (one.root / DONE / "iterations").exists()

        # a run made since the upgrade is not a1's
        status, submitted = await upgraded.post("runs", "s-2", run=AFTER, payload={"events": 1}, node=NODE)
        assert status == 200, submitted
        assert await upgraded.verdict(AFTER, 1) == "succeeded"
        assert (await upgraded.get(f"runs/{AFTER}"))["legacy"] is False
