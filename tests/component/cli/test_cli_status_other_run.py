"""`ralphctl status` when another run's engine holds the run's recorded port (F.5): the answer is discarded and the
command goes on as when the API does not answer. The hub's reads are in tests/component/hub/test_hub_other_run.py."""

from __future__ import annotations

import json

import pytest

from tests.docker_boundary import InProcessCtl, fake_docker_installed
from tests.other_engine import ASKED, engine_on_recorded_port, seed_own_run


@pytest.fixture
def ctl(tmp_path, capsys, monkeypatch):
    with fake_docker_installed(monkeypatch, tmp_path) as daemon:
        yield InProcessCtl(tmp_path, capsys, daemon)


@pytest.fixture
def rdir(ctl):
    path = ctl.registry / "runs" / ASKED
    seed_own_run(path)
    return path


def test_another_runs_status_is_discarded_for_the_run_directorys(ctl, rdir):
    with engine_on_recorded_port(rdir) as asked:
        human = ctl.run("status", ASKED)
        as_json = ctl.run("--json", "status", ASKED)

    assert asked.count("/status") == 2
    assert human.returncode == 0, human.stderr
    assert as_json.returncode == 0, as_json.stderr
    for res in (human, as_json):
        assert "ENGINE" not in res.stdout + res.stderr, res.stdout + res.stderr
        assert "r-other" not in res.stdout + res.stderr, res.stdout + res.stderr
    assert "OWN-phase" in human.stdout, human.stdout + human.stderr
    doc = json.loads(as_json.stdout)
    assert (doc["live"], doc["runId"], doc["state"], doc["phase"]) == (False, ASKED, "succeeded", "OWN-phase")
    assert doc["tasks"]["total"] == 1 and doc["tasks"]["completed"] == 1, doc["tasks"]


@pytest.mark.parametrize("answered", [ASKED, None], ids=["equal-run-id", "no-run-id"])
def test_an_answer_naming_no_other_run_is_used(ctl, rdir, answered):
    with engine_on_recorded_port(rdir, answered):
        res = ctl.run("--json", "status", ASKED)

    assert res.returncode == 0, res.stderr
    doc = json.loads(res.stdout)
    assert (doc["live"], doc["state"], doc["phase"]) == (True, "running", "ENGINE-phase")


def test_steer_list_is_read_as_before(ctl, rdir):
    """Only `status` and the hub compare run ids; `ralphctl`'s other reads stay as they are."""
    with engine_on_recorded_port(rdir):
        res = ctl.run("steer", ASKED, "--list")

    assert res.returncode == 0, res.stderr
    assert "ENGINE steering" in res.stdout, res.stdout + res.stderr
