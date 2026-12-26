"""A.4 on the start path: every relation, broken alone in a whole catalogue file, refuses the start.

The version 2 files are those of ``test_dist_schema2`` and the version 1 files those of
``test_dist_catalogue_consistency``, which judge them with the check alone. Here the controller's own
start judges each: it refuses ``catalogue_inconsistent`` for the relation, opens no listener and no
socket, and leaves the catalogue, its ``-wal`` and its ``-shm`` as they were.
"""

from __future__ import annotations

import contextlib
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import start
from ralphd.dist.protocol import codec
from ralphd.dist.store import consistency, relations2
from tests.component.distributed import test_dist_admin as admin_tests
from tests.component.distributed import test_dist_catalogue_consistency as version1
from tests.component.distributed import test_dist_schema2 as version2

pytestmark = pytest.mark.component

short = admin_tests.short  # the fixture: a directory whose socket paths fit in an address

# version 2 lets no writer give a binding a principal that does not fit its legacy flag, so these two
# files are made by the migration without that check
FLAGGED: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("legacy_ids", "a_legacy_binding_with_a_principal", (
        "UPDATE command_bindings SET principal = 'local', principal_name = 'local' WHERE command_id = 'c-legacy'",)),
    ("legacy_ids", "a_binding_without_its_principals_name", (
        "UPDATE command_bindings SET principal_name = NULL WHERE command_id = 'c-answered'",)),
)
VERSION_2 = (*((*fixture, False) for fixture in version2.FIXTURES), *((*fixture, True) for fixture in FLAGGED))


def _first_of_each_relation() -> list[tuple]:
    first: dict[str, tuple] = {}
    for fixture in version1.FIXTURES:
        first.setdefault(fixture[0], fixture)
    return list(first.values())


def _files(catalogue: Path) -> dict[str, object]:
    found = version1._snapshot(catalogue)
    del found["listing"]  # the start's lock file is new
    return found


def _assert_refused(directory: Path, catalogue: Path, relation: str, capsys) -> None:
    config = directory / "controller.json"
    socket = directory / "admin.sock"
    config.write_bytes(codec.canonical_dumps({
        "listen_host": "127.0.0.1", "listen_port": 0, "catalogue": str(catalogue),
        "admin_socket": str(socket), "heartbeat_interval": 5, "heartbeat_deadline": 15,
        "auth": "none", "node_auth": "none",
    }))
    served: list[str] = []

    async def serve(controller, loaded, ledger) -> None:
        served.append("controller")

    before = _files(catalogue)
    assert start.main([str(config)], serve=serve) == start.EXIT_REFUSED
    said = capsys.readouterr().err
    assert said.startswith("controller: catalogue_inconsistent: "), said
    assert f"{relation}: " in said, said
    assert served == [] and not socket.exists()
    assert _files(catalogue) == before


@pytest.mark.parametrize(
    ("relation", "statements", "flagged"),
    [pytest.param(relation, statements, flagged, id=f"{relation}-{name}")
     for relation, name, statements, flagged in VERSION_2],
)
def test_the_start_refuses_a_version_2_catalogue_broken_in_one_relation(relation, statements, flagged, short, capsys):
    migrations = version2._relaxed() if flagged else version2.store.MIGRATIONS
    catalogue = version2._version_2(short, *statements, migrations=migrations)
    findings = consistency.inspect(catalogue)[1]
    assert {finding.relation for finding in findings} == {relation}, [str(finding) for finding in findings]
    _assert_refused(short, catalogue, relation, capsys)


def test_the_start_serves_the_version_2_catalogue_no_relation_of_which_is_broken(short):
    version2._version_2(short)
    config = short / "controller.json"
    config.write_bytes(codec.canonical_dumps({
        "listen_host": "127.0.0.1", "listen_port": 0, "catalogue": str(short / "catalogue.db"),
        "admin_socket": str(short / "admin.sock"), "heartbeat_interval": 5, "heartbeat_deadline": 15,
        "auth": "none", "node_auth": "none",
    }))
    served: list[str] = []

    async def serve(controller, loaded, ledger) -> None:
        served.append("controller")

    assert start.main([str(config)], serve=serve) == 0
    assert served == ["controller"]


@pytest.mark.parametrize(
    ("relation", "relaxed", "statements"),
    [pytest.param(relation, relaxed, statements, id=f"{relation}-{name}")
     for relation, name, relaxed, statements in _first_of_each_relation()],
)
def test_the_start_refuses_a_version_1_catalogue_broken_in_one_relation(relation, relaxed, statements, short, capsys):
    catalogue = version1._catalogue(short, relaxed=relaxed)
    with contextlib.ExitStack() as stack:
        version1._break(catalogue, statements, stack, keep_wal=False)
    _assert_refused(short, catalogue, relation, capsys)
    assert consistency.classify_with_consistency(catalogue).schema_version == 1


def test_every_relation_of_both_versions_is_broken_on_the_start_path():
    assert {relation for relation, *_ in VERSION_2} == set(relations2.RELATIONS)
    assert {relation for relation, *_ in _first_of_each_relation()} == set(consistency.RELATIONS)
    named = {name for _, name, _, _ in VERSION_2}
    assert {"pending_with_a_final_answer", "final_with_no_answer_there"} <= named
