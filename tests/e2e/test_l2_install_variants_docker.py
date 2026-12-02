"""The first two install variants (PRD E.1 and D.4), each built from the tree's wheel. A worker
installed that way signs up with the controller and finishes a stub job, with the engine and
mockagent running from the variant's own install: a pipx venv under ``~/.local/pipx``, and
``pip install --user`` on the Python floor (3.11) under a hostile ``$HOME``, one populated before the
install with an ambient ``~/.pi/agent/models.json`` that declares a provider the run never names.
There the engine runs with that ``$HOME``, ralphd imports from the home's user site (nothing sets
PYTHONUSERBASE), and the ambient file is left as it was. The engine rebuilds ``~/.pi/agent/skills``
at startup by design, so no skill is placed in it."""

from __future__ import annotations

import json

import pytest

pytestmark = [pytest.mark.docker, pytest.mark.ambient, pytest.mark.gate]

MODELS = "/home/l2/.pi/agent/models.json"


def engine_record(stack, worker: str, run_id: str) -> dict:
    return json.loads(stack.exec(worker, "cat", f"/state/runs/{run_id}/engine.json").stdout)


def test_a_pipx_worker_signs_up_and_finishes_a_stub_job(l2_stack):
    with l2_stack.variant_worker("pipx") as worker:
        with l2_stack.scenario(worker=worker) as sc:
            sc.submit("happy").expect(state="succeeded").expect_all_done()
            rec = engine_record(l2_stack, worker, sc.id)
        assert rec["variant"] == "pipx"
        assert rec["engine_bin"] == "/home/l2/.local/bin/ralphd-engine"
        # the engine is pipx's own app, in the venv pipx made from the wheel
        target = l2_stack.exec(worker, "readlink", "-f", rec["engine_bin"]).stdout.strip()
        assert target.startswith("/home/l2/.local/pipx/venvs/ralphd/"), target
        # and the agent the engine ran is mockagent from that same venv
        launcher = l2_stack.exec(worker, "cat", "/opt/mockagent/bin/pi").stdout
        assert "/home/l2/.local/pipx/venvs/ralphd/bin/python" in launcher


def test_a_pip_user_worker_under_a_hostile_home_signs_up_and_finishes_a_stub_job(l2_stack):
    with l2_stack.variant_worker("pipuser") as worker:
        before = l2_stack.exec(worker, "cat", MODELS).stdout
        with l2_stack.scenario(worker=worker) as sc:
            sc.submit("happy").expect(state="succeeded").expect_all_done()
            rec = engine_record(l2_stack, worker, sc.id)
        assert rec["variant"] == "pipuser"
        assert rec["home"] == "/home/l2", "the engine must run under the populated $HOME"
        assert rec["engine_bin"] == "/home/l2/.local/bin/ralphd-engine"
        # the floor interpreter, and ralphd imported from the home's user site, with no
        # PYTHONUSERBASE: $HOME alone decides where it comes from
        probe = l2_stack.exec(
            worker, "env", "-u", "PYTHONUSERBASE", "python", "-c",
            "import sys, ralphd; print(sys.version_info[:2], ralphd.__file__)").stdout.strip()
        assert probe.startswith("(3, 11)"), probe
        assert "/home/l2/.local/lib/python3.11/site-packages/ralphd/" in probe, probe
        # the console script on PATH is the user-base one, and the interpreter is not PEP 668
        # marked, so the install needed no --break-system-packages
        which = l2_stack.exec(worker, "sh", "-c", "command -v ralphctl").stdout.strip()
        assert which == "/home/l2/.local/bin/ralphctl", which
        stdlib = l2_stack.exec(worker, "python", "-c",
                               "import sysconfig; print(sysconfig.get_path('stdlib'))").stdout.strip()
        assert l2_stack.exec(worker, "sh", "-c", f"test ! -e {stdlib}/EXTERNALLY-MANAGED").returncode == 0
        # the ambient file the engine ran beside is as it was
        assert l2_stack.exec(worker, "cat", MODELS).stdout == before
        assert "l2-pipuser-decoy-provider" in before
