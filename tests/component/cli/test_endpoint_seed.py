"""The shared fixture helper `tests/endpoint_seed.py`: what it writes for a run is a record that
`run_endpoint` accepts (PRD A.2)."""

from __future__ import annotations

import json

import pytest

from ralphd.cli.endpoint import run_endpoint
from tests.endpoint_seed import CONTAINER_ID, seed_endpoint

RUN = "seeded"
HELD = "a" * 64


def _namespace(root) -> dict:
    return json.loads((root / "configs" / RUN / "namespace.json").read_text())


@pytest.mark.parametrize("bind,url", [("127.0.0.1", "http://127.0.0.1:4321"),
                                      ("::1", "http://[::1]:4321")])
def test_a_seeded_run_has_an_endpoint_at_the_given_address(tmp_path, bind, url):
    seed_endpoint(tmp_path, RUN, 4321, bind=bind)

    endpoint, reason = run_endpoint(tmp_path, RUN)

    assert reason is None
    assert (endpoint.url, endpoint.container) == (url, CONTAINER_ID)
    assert _namespace(tmp_path) == {"labelPrefix": "ralphd", "containerId": CONTAINER_ID}


@pytest.mark.parametrize("before,given,expected", [
    (HELD, None, HELD),
    ("f" * 12, None, CONTAINER_ID),
    (None, None, CONTAINER_ID),
    (HELD, "b" * 64, "b" * 64),
], ids=["keeps-the-full-id", "replaces-a-short-id", "fills-a-null-id", "takes-the-given-id"])
def test_seeding_over_a_namespace_record_keeps_its_prefix(tmp_path, before, given, expected):
    cdir = tmp_path / "configs" / RUN
    cdir.mkdir(parents=True)
    record = {"labelPrefix": "other", "containerId": before}
    (cdir / "namespace.json").write_text(json.dumps(record))

    seed_endpoint(tmp_path, RUN, 4321, container=given)

    endpoint, reason = run_endpoint(tmp_path, RUN)
    assert reason is None
    assert endpoint.container == expected
    assert _namespace(tmp_path) == {"labelPrefix": "other", "containerId": expected}
