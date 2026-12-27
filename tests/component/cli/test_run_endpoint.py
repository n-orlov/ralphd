"""The endpoint record `endpoint.json` and its one reader, `run_endpoint` (`SPEC.md` §3.2)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from ralphd.cli.endpoint import (
    ENDPOINT_FILE,
    ENDPOINT_MAX_BYTES,
    INVALID,
    MISSING,
    STALE,
    Endpoint,
    run_endpoint,
    write_endpoint,
)

RUN = "r1"
CID = "a" * 64
RECORD = {"schema": 1, "runId": RUN, "container": CID, "bind": "127.0.0.1", "port": 8123}
GOOD = Endpoint(RUN, CID, "127.0.0.1", 8123)


def _namespace(cdir: Path, container_id: object = CID) -> None:
    (cdir / "namespace.json").write_text(
        json.dumps({"labelPrefix": "ralphd", "containerId": container_id}))


@pytest.fixture
def root(tmp_path):
    """A state directory whose one run has a good endpoint record."""
    root = tmp_path / "state"
    cdir = root / "configs" / RUN
    cdir.mkdir(parents=True)
    _namespace(cdir)
    (cdir / ENDPOINT_FILE).write_text(json.dumps(RECORD))
    return root


def _record(root: Path) -> Path:
    return root / "configs" / RUN / ENDPOINT_FILE


def _rewrite(root: Path, **change) -> None:
    _record(root).write_text(json.dumps({**RECORD, **change}))


def test_a_good_record_gives_the_endpoint(root):
    endpoint, reason = run_endpoint(root, RUN)
    assert (endpoint, reason) == (GOOD, None)
    assert endpoint.url == "http://127.0.0.1:8123"


@pytest.mark.parametrize("bind, url", [
    ("0.0.0.0", "http://0.0.0.0:8123"),
    ("localhost", "http://localhost:8123"),
    ("engine-1.example.invalid", "http://engine-1.example.invalid:8123"),
    ("::1", "http://[::1]:8123"),
    ("::ffff:127.0.0.1", "http://[::ffff:127.0.0.1]:8123"),
])
def test_the_address_is_composed_from_bind_and_port(root, bind, url):
    _rewrite(root, bind=bind)
    endpoint, reason = run_endpoint(root, RUN)
    assert reason is None
    assert endpoint.url == url


@pytest.mark.parametrize("port", [1, 65535])
def test_the_ends_of_the_port_range_are_accepted(root, port):
    _rewrite(root, port=port)
    assert run_endpoint(root, RUN)[0].port == port


def test_a_link_in_the_last_component_is_invalid(root, tmp_path):
    elsewhere = tmp_path / "elsewhere.json"
    _record(root).rename(elsewhere)
    _record(root).symlink_to(elsewhere)
    assert run_endpoint(root, RUN) == (None, INVALID)


@pytest.mark.parametrize("below", ["configs", f"configs/{RUN}"])
def test_a_link_in_a_directory_below_the_root_is_invalid(root, tmp_path, below):
    elsewhere = tmp_path / "elsewhere"
    (root / below).rename(elsewhere)
    (root / below).symlink_to(elsewhere)
    assert run_endpoint(root, RUN) == (None, INVALID)


def test_a_record_that_is_no_regular_file_is_invalid(root):
    # a FIFO holding a good record: only its kind is wrong
    _record(root).unlink()
    os.mkfifo(_record(root))
    held = os.open(_record(root), os.O_RDWR | os.O_NONBLOCK)
    try:
        os.write(held, json.dumps(RECORD).encode())
        assert run_endpoint(root, RUN) == (None, INVALID)
    finally:
        os.close(held)


def test_a_fifo_nobody_writes_to_does_not_block(root):
    _record(root).unlink()
    os.mkfifo(_record(root))
    assert run_endpoint(root, RUN) == (None, INVALID)


@pytest.mark.parametrize("size, reason", [(ENDPOINT_MAX_BYTES, None),
                                          (ENDPOINT_MAX_BYTES + 1, INVALID)])
def test_a_record_over_4_kib_is_invalid(root, size, reason):
    assert ENDPOINT_MAX_BYTES == 4096
    _record(root).write_text(json.dumps(RECORD).ljust(size))
    assert run_endpoint(root, RUN)[1] == reason


@pytest.mark.parametrize("text", [
    pytest.param(json.dumps([RECORD]), id="a list"),
    pytest.param(json.dumps(RECORD) * 2, id="two objects"),
    pytest.param(json.dumps(RECORD)[:-1], id="cut short"),
    pytest.param("[" * 2000 + "]" * 2000, id="deeply nested"),
    pytest.param("", id="empty"),
])
def test_a_record_that_is_not_one_json_object_is_invalid(root, text):
    _record(root).write_text(text)
    assert run_endpoint(root, RUN) == (None, INVALID)


def test_an_extra_key_is_invalid(root):
    _rewrite(root, url="http://127.0.0.1:8123")
    assert run_endpoint(root, RUN) == (None, INVALID)


@pytest.mark.parametrize("key", sorted(RECORD))
def test_a_missing_key_is_invalid(root, key):
    _record(root).write_text(json.dumps({k: v for k, v in RECORD.items() if k != key}))
    assert run_endpoint(root, RUN) == (None, INVALID)


@pytest.mark.parametrize("key, value", [
    ("schema", "1"), ("schema", True), ("schema", 1.0), ("schema", 2),
    ("runId", None), ("container", 7), ("container", None),
    ("bind", 2130706433), ("bind", None), ("port", "8123"), ("port", 8123.0),
])
def test_a_wrong_type_or_schema_is_invalid(root, key, value):
    _rewrite(root, **{key: value})
    assert run_endpoint(root, RUN) == (None, INVALID)


def test_another_run_id_is_invalid(root):
    _rewrite(root, runId="r2")
    assert run_endpoint(root, RUN) == (None, INVALID)


@pytest.mark.parametrize("bind", [
    pytest.param("http://127.0.0.1", id="scheme"),
    pytest.param("user@127.0.0.1", id="user"),
    pytest.param("127.0.0.1/status", id="path"),
    pytest.param("127.0.0.1:80", id="port"),
    pytest.param("[::1]", id="brackets"),
    pytest.param("local host", id="space"),
    pytest.param("127.0.0.1\n", id="newline"),
    pytest.param("local\x00host", id="nul"),
    pytest.param("fe80::1%a user@host", id="zone"),
    pytest.param("", id="empty"),
    pytest.param("a." * 200 + "a", id="too long"),
])
def test_a_bind_that_is_more_than_a_host_is_invalid(root, bind):
    _rewrite(root, bind=bind)
    assert run_endpoint(root, RUN) == (None, INVALID)


@pytest.mark.parametrize("port", [0, 65536, True])
def test_a_port_out_of_range_or_boolean_is_invalid(root, port):
    _rewrite(root, port=port)
    assert run_endpoint(root, RUN) == (None, INVALID)


def test_another_container_id_is_stale(root):
    _namespace(root / "configs" / RUN, "b" * 64)
    assert run_endpoint(root, RUN) == (None, STALE)


def test_no_record_is_missing(root):
    _record(root).unlink()
    assert run_endpoint(root, RUN) == (None, MISSING)


@pytest.mark.parametrize("run_id", ["other", "", ".", "..", f"../configs/{RUN}", "a\0b"])
def test_a_run_without_a_config_directory_is_missing(root, run_id):
    assert run_endpoint(root, run_id) == (None, MISSING)


@pytest.mark.parametrize("container_id", [
    pytest.param(None, id="null"),
    pytest.param("a" * 12, id="short"),
    pytest.param("sha256:" + "a" * 64, id="prefixed"),
    pytest.param("A" * 64, id="upper case"),
])
def test_a_namespace_record_without_a_full_container_id_is_stale(root, container_id):
    # where the id is a string both records agree, so only its form is wrong
    _rewrite(root, container=container_id or CID)
    _namespace(root / "configs" / RUN, container_id)
    assert run_endpoint(root, RUN) == (None, STALE)


def test_a_namespace_record_with_no_container_id_is_stale(root):
    (root / "configs" / RUN / "namespace.json").write_text('{"labelPrefix": "ralphd"}')
    assert run_endpoint(root, RUN) == (None, STALE)


def _gone(path: Path) -> None:
    path.unlink()


def _a_directory(path: Path) -> None:
    path.unlink()
    path.mkdir()


def _damaged(path: Path) -> None:
    path.write_text('{"containerId": ')


def _not_an_object(path: Path) -> None:
    path.write_text(json.dumps([CID]))


def _a_link(path: Path) -> None:
    target = path.parent.parent / "good-namespace.json"
    path.rename(target)
    path.symlink_to(target)


@pytest.mark.parametrize("spoil", [_gone, _a_directory, _damaged, _not_an_object, _a_link])
def test_a_namespace_record_that_cannot_be_read_is_invalid(root, spoil):
    spoil(root / "configs" / RUN / "namespace.json")
    assert run_endpoint(root, RUN) == (None, INVALID)


def test_a_state_directory_that_is_itself_a_link_gives_the_endpoint(root, tmp_path):
    link = tmp_path / "link"
    link.symlink_to(root)
    assert run_endpoint(link, RUN) == (GOOD, None)


def test_the_writer_replaces_the_record_with_the_five_keys(root, tmp_path):
    cdir = root / "configs" / RUN
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_text("kept")
    _record(root).unlink()
    _record(root).symlink_to(elsewhere)

    write_endpoint(cdir, RUN, CID, "::1", 9000)

    assert elsewhere.read_text() == "kept"  # replaced, not written through
    assert not _record(root).is_symlink()
    assert json.loads(_record(root).read_text()) == {
        "schema": 1, "runId": RUN, "container": CID, "bind": "::1", "port": 9000}
    assert sorted(p.name for p in cdir.iterdir()) == [ENDPOINT_FILE, "namespace.json"]
    assert run_endpoint(root, RUN) == (Endpoint(RUN, CID, "::1", 9000), None)
