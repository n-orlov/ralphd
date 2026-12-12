"""The spend area's hermetic boundary: an in-process docker and a fixed pricing "today".

Every spend test sees `FakeDocker` in place of the docker client (tests/docker_boundary.py): no
docker process is started, no `STUB_*` variable is set, and the answers do not depend on whether
the host carries docker. A test that starts the docker client by any road fails. The built-in AWS rate table's staleness reads "today"; every spend test
reads `PRICING_TODAY` instead of the host clock, and no test reads the checkout's file dates.
"""

from __future__ import annotations

import datetime as dt

import pytest

from ralphd.engine import pricing_aws
from tests.docker_boundary import InProcessCtl, fake_docker_installed, frozen_datetime_module

# After the table's as-of date and inside its staleness window; move it forward with a refresh.
PRICING_TODAY = dt.date(2026, 12, 15)


@pytest.fixture(autouse=True)
def fake_docker(monkeypatch, tmp_path):
    with fake_docker_installed(monkeypatch, tmp_path) as fake:
        yield fake


@pytest.fixture(autouse=True)
def pricing_today(monkeypatch):
    monkeypatch.setattr(pricing_aws, "dt", frozen_datetime_module(dt, PRICING_TODAY))
    return PRICING_TODAY


@pytest.fixture
def ctl(tmp_path, capsys, fake_docker):
    return InProcessCtl(tmp_path, capsys, fake_docker)
