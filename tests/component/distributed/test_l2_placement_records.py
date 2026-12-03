"""L2 Placement and records (PRD D.1, D.3): the placement loads from the file
RALPHD_L2_PLACEMENT names and is local-only by default with an optional registry, and records and
logs name placement keys, never the hosts behind them."""

from __future__ import annotations

import logging

import pytest
import yaml

from ralphd.testing import l2
from ralphd.testing.l2.docker import DockerError, Result
from ralphd.testing.l2.images import ImageSet
from ralphd.testing.l2.placement import Placement
from ralphd.testing.l2.records import Records
from tests.l2_fakes import FakeDaemon

BASES = {"python:3.12-slim": "sha256:" + "a" * 64, "alpine:3.21": "sha256:" + "b" * 64}
FAKE_HOST = "fake-host-7.invalid"
FAKE_ADDR = "203.0.113.9"
FAKE_REGISTRY = f"registry.{FAKE_HOST}:5000"

DOC = {
    "endpoints": {"a": "unix:///var/run/docker.sock", "b": f"ssh://deploy@{FAKE_HOST}"},
    "roles": {"controller": "a", "cli": "a", "git": "a", "worker-1": "a", "worker-2": "b"},
    "reach": {"controller": {"publish": f"{FAKE_ADDR}:0"}, "git": {"publish": f"{FAKE_ADDR}:0"}},
    "registry": FAKE_REGISTRY,
}


def test_the_placement_defaults_to_all_local_with_no_registry(monkeypatch):
    monkeypatch.delenv("RALPHD_L2_PLACEMENT", raising=False)
    p = Placement.load()
    assert p.used_endpoints() == ["local"] and p.registry is None
    assert set(p.roles) == {"controller", "cli", "git", "worker-1", "worker-2"}
    assert Placement.load(env={"RALPHD_L2_PLACEMENT": "all-local"}).registry is None


def test_the_placement_loads_from_the_file_the_environment_names(tmp_path):
    f = tmp_path / "two-host.yaml"
    f.write_text(yaml.safe_dump(DOC))
    p = Placement.load(env={"RALPHD_L2_PLACEMENT": str(f)})
    assert p.endpoint_of("worker-2") == f"ssh://deploy@{FAKE_HOST}"
    assert p.registry == FAKE_REGISTRY
    assert not p.same_endpoint("controller", "worker-2")
    assert p.roles_on("a") == ["controller", "cli", "git", "worker-1"]


def test_a_placement_with_a_missing_role_or_unknown_endpoint_is_refused():
    with pytest.raises(ValueError, match="roles missing"):
        Placement.from_doc({"endpoints": {"a": ""}, "roles": {"controller": "a"}})
    bad = {**DOC, "roles": {**DOC["roles"], "git": "nowhere"}}
    with pytest.raises(ValueError, match="unknown endpoint"):
        Placement.from_doc(bad)


def test_the_records_of_a_session_on_a_placement_with_a_fake_host_name_keys_not_the_host(
        tmp_path, caplog, monkeypatch):
    caplog.set_level(logging.DEBUG, logger="ralphd.l2")
    placement = Placement.from_doc(DOC)
    sink = tmp_path / "records.jsonl"
    records = Records(placement.redact, path=str(sink))
    daemon = FakeDaemon(bases=BASES)
    w = tmp_path / "ralphd-0.0.0-py3-none-any.whl"
    w.write_bytes(b"w")
    factory = daemon.docker_for(placement)

    def emitting(endpoint, key):
        d = factory(endpoint, key)
        d._emit = records.emit
        return d

    images = ImageSet.plan(placement, wheel=w, work_dir=tmp_path / "ctx", docker=emitting,
                           records=records)
    images.ensure()
    # an endpoint that cannot be reached answers with an error that names the host
    daemon.fail.append(lambda h, a: Result(1, "", f"Cannot connect to ssh://deploy@{FAKE_HOST}")
                       if a[:1] == ["exec"] and h.startswith("ssh://") else None)
    with l2.Stack.up(placement, images, attempt="att-9", docker=emitting, records=records) as s:
        with pytest.raises(DockerError) as err:
            s.exec("worker-2", "true")
        records.emit("note", message=str(err.value))
    assert s.addr["controller"].endswith(":49153")

    haystack = "\n".join([records.text(), sink.read_text(), caplog.text, str(err.value)])
    assert FAKE_HOST not in haystack
    assert FAKE_ADDR not in haystack
    assert "ssh://" not in haystack
    # the keys stand in for them
    assert "endpoint:b" in haystack and "endpoint:a" in haystack
    assert "reach:controller" in haystack
    assert "<registry>" in haystack
    assert "att-9" in haystack and len(records.events) > 10


def test_redaction_names_the_key_for_each_literal_the_placement_holds():
    p = Placement.from_doc(DOC)
    text = f"-p {FAKE_ADDR}::8000 via ssh://deploy@{FAKE_HOST} pulled {FAKE_REGISTRY}/l2/x:1"
    out = p.redact(text)
    assert FAKE_HOST not in out and FAKE_ADDR not in out
    assert "<reach:controller>" in out or "<reach:git>" in out
    assert "<endpoint:b>" in out and "<registry>" in out
