"""F.2's guards outside the table that show as a refusal, and the drain's: each scenario passes on the
real code and reaches its guard at its nominated transition (``ralphd.testing.distfake.nominated``).
"""

from __future__ import annotations

import asyncio

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.lock import try_lock_directory
from ralphd.dist.protocol import codec, engine_records, launcher_wire, upgrade
from ralphd.dist.protocol.durable import write_record
from ralphd.dist.worker import start as worker_start
from ralphd.dist.worker.launcher_client import LauncherClient, LauncherMismatch
from ralphd.dist.worker.records import WorkerRecords
from ralphd.dist.worker.session import Unacceptable
from ralphd.testing.distfake import manifests, nominated
from tests.component.distributed.test_dist_abort import Aborts, not_accepted
from tests.component.distributed.test_dist_abort import refused as abort_refused
from tests.component.distributed.test_dist_admin import Served, short  # noqa: F401 - fixtures
from tests.component.distributed.test_dist_admin import refused as admin_refused
from tests.component.distributed.test_dist_binding import OTHER, Welcomed
from tests.component.distributed.test_dist_classification import controller  # noqa: F401 - fixtures
from tests.component.distributed.test_dist_commands_controller import Commanding, refused
from tests.component.distributed.test_dist_links import Wire, emitted
from tests.component.distributed.test_dist_worker_records import Node
from tests.event_wait import wait_bound

pytestmark = pytest.mark.component


@pytest.mark.parametrize("variant", ["three_refusals"])
async def test_guard_abort_needs_live_link(tmp_path, variant: str) -> None:
    """Refusals: an abort with no link, of an unaccepted assignment and of a finished one."""
    aborts = Aborts(tmp_path)
    try:
        answers = []
        with nominated.transition():
            answers.append(await aborts.abort("c-1"))
        await aborts.connect()
        not_accepted(aborts)
        answers.append(await aborts.abort("c-2"))
        aborts.settle()
        answers.append(await aborts.abort("c-3"))

        assert answers == [
            abort_refused("abort_unavailable_offline", 503),
            abort_refused("abort_not_accepted", 409),
            abort_refused("already_finished", 409),
        ], "refusal: an abort was not refused abort_unavailable_offline, abort_not_accepted, already_finished"
    finally:
        aborts.conn.close()


@pytest.mark.parametrize("variant", ["repeated_key"])
def test_guard_codec_before_compare(controller, variant: str) -> None:  # noqa: F811
    """Refusal: a frame with a repeated key, which only the codec refuses."""
    message = controller.events().replace('"run":"run-1"', '"run":"run-1","run":"run-1"')

    with nominated.transition():
        kind = controller.send(message).kind

    assert kind == "codec", "refusal: a frame the codec refuses was not classified codec"
    assert controller.committed("run-1") == []


@pytest.mark.parametrize("variant", ["no_link"])
async def test_guard_command_refused_offline(tmp_path, variant: str) -> None:
    """Refusal: a new command id for a node with no welcomed link."""
    commanding = Commanding(tmp_path)
    try:
        with nominated.transition():
            answer = await commanding.ask()

        assert answer == refused("node_unreachable", 503), (
            "refusal: a command for an offline node was not refused node_unreachable"
        )
        assert commanding.rows() == []
    finally:
        commanding.conn.close()


@pytest.mark.parametrize("variant", ["second_job"])
def test_guard_owner_check(short, variant: str) -> None:  # noqa: F811
    """Refusal: a second job for a run that has an owner."""
    served = Served(short)
    try:
        served.register()
        served.assign("run-1")

        with nominated.transition():
            answer = served.ask("submit", run="run-1", payload={})

        assert answer == admin_refused("run_owned", 409), "refusal: a second job for a run was not refused run_owned"
    finally:
        served.conn.close()


@pytest.mark.parametrize("variant", ["another_marker"])
async def test_guard_run_root_binding(short, variant: str) -> None:  # noqa: F811
    """Refusal: the worker's launcher names a run root of another installation."""

    async def answer(reader, writer) -> None:
        while line := await reader.readline():
            request = codec.decode(line)
            reply = {"ok": True, **{name: request[name] for name in ("device", "inode", "marker")}}
            writer.write(launcher_wire.line_of({**reply, "marker": "inst-z"}))
        writer.close()

    run_root = short / "runs"
    run_root.mkdir()
    write_record(engine_records.run_root_marker_path(run_root), {"identity": "inst-a"})
    socket = str(short / "s")
    async with await asyncio.start_unix_server(answer, socket):
        client = LauncherClient(socket_path=socket, run_root=run_root, identity="inst-a")
        said = []
        try:
            with nominated.transition():
                try:
                    await asyncio.wait_for(client.bind(), wait_bound())
                except LauncherMismatch:
                    said.append("launcher_mismatch")
        finally:  # the server's end waits for every connection to close
            await client.close()

        assert said == ["launcher_mismatch"], "refusal: a launcher of another run root was not refused launcher_mismatch"


@pytest.mark.parametrize("variant", ["b1s_mark_beside_an_unfinished_record"])
async def test_guard_format_value_read(tmp_path, variant: str) -> None:
    """Refusal: a process of the format whose value is read over b1's state directory with work unfinished."""
    mark = tmp_path / upgrade.STATE_MARK
    records = WorkerRecords(tmp_path)
    await records.bind(manifests.CATALOGUE, 5)
    await records.accept(manifests.assignment_frame(1))
    upgrade.write_mark(str(mark), value=upgrade.B1_FORMAT)
    keeper = WorkerRecords(tmp_path, format_mark=upgrade.READ_FORMAT)
    said = []
    with nominated.transition():
        try:
            await keeper.require_format()
        except upgrade.Refused as exc:
            said.append(exc.reason)

    assert said == ["upgrade_needs_drain"], "refusal: b1's undrained state directory was not refused upgrade_needs_drain"


@pytest.mark.parametrize("variant", ["other_catalogue"])
async def test_guard_welcome_catalogue_check(tmp_path, variant: str) -> None:
    """Refusal: a welcome of another catalogue than the one the worker is bound to."""
    worker = Welcomed(tmp_path)
    await worker.records.bind(manifests.CATALOGUE, 5)
    said = []

    with nominated.transition():
        try:
            await worker.welcome(OTHER)
        except Unacceptable as exc:
            said.append(str(exc).partition(":")[0])

    assert said == ["catalogue_mismatch"], "refusal: a welcome of another catalogue was not refused catalogue_mismatch"
    assert worker.records.binding()["catalogue"] == manifests.CATALOGUE


@pytest.mark.parametrize("variant", ["second_worker"])
def test_guard_worker_locked(tmp_path, capsys, variant: str) -> None:
    """Refusal: a worker started on a state directory another holds."""
    node = Node(tmp_path)

    with try_lock_directory(node.state):
        with nominated.transition():
            status = worker_start.main([str(node.config)], serve=_serve_nothing)
        said = capsys.readouterr().err

    assert (status, said.startswith("worker: worker_locked: ")) == (worker_start.EXIT_REFUSED, True), (
        "refusal: a second worker on a state directory was not refused worker_locked"
    )


async def _serve_nothing(worker, config, installation) -> None:
    return None


@pytest.mark.parametrize("variant", ["lost_acks"])
async def test_guard_event_ack_recovery(tmp_path, variant: str) -> None:
    """Drain: every event_ack is lost, the link staying up."""
    wire = Wire(tmp_path)
    try:
        await emitted(wire)

        # the decision is the session's: to keep its timer for what no event_ack covers
        with nominated.transition():
            await wire.pump(lose=("event_ack",))
            assert wire.watermark() == 0
            await wire.interval()
            await wire.pump()

        assert wire.watermark() == 3, "drain: a lost event ack was never recovered"
    finally:
        wire.close()
