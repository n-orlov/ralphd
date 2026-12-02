"""The other four install variants (PRD E.1), each built from the tree's wheel, in the full matrix
(the gate runs the two in test_l2_install_variants_docker.py). A worker installed that way signs up
with the controller and finishes a stub job, with the engine and mockagent running from the
variant's own install:

- ``uvtool``: ``uv tool install`` on Python 3.14, the newest supported;
- ``venv``: a plain ``python -m venv`` and ``pip install`` on Python 3.13;
- ``jobimage``: the job image's shape, ralphd pip-installed system-wide as root, the uid-1000
  ``agent`` account, ``HOME=/home/agent``;
- ``selfdev``: the self-dev host, ``pip install --user --break-system-packages`` into
  ``~/.local`` with ``PYTHONUSERBASE`` exported, so ``~/.local/bin/ralphctl`` starts with
  ``#!/usr/bin/python3``.

With ``pipx`` (3.12), ``pipuser`` (3.11, the floor) and these, the six variants run Python 3.11
through 3.14."""

from __future__ import annotations

import json
import re

import pytest

pytestmark = [pytest.mark.docker, pytest.mark.ambient]


def engine_record(stack, worker: str, run_id: str) -> dict:
    return json.loads(stack.exec(worker, "cat", f"/state/runs/{run_id}/engine.json").stdout)


def finish_a_stub_job(stack, worker: str, variant: str) -> dict:
    with stack.scenario(worker=worker) as sc:
        sc.submit("happy").expect(state="succeeded").expect_all_done()
        rec = engine_record(stack, worker, sc.id)
    assert rec["variant"] == variant
    return rec


def sh(stack, worker: str, script: str) -> str:
    return stack.exec(worker, "sh", "-c", script).stdout.strip()


def test_a_uv_tool_worker_on_the_newest_python_signs_up_and_finishes_a_stub_job(l2_stack):
    with l2_stack.variant_worker("uvtool") as worker:
        rec = finish_a_stub_job(l2_stack, worker, "uvtool")
        assert rec["engine_bin"] == "/home/l2/.local/bin/ralphd-engine"
        # the engine is uv's own app, in the tool environment uv made from the wheel
        target = sh(l2_stack, worker, f"readlink -f {rec['engine_bin']}")
        assert target.startswith("/home/l2/.local/share/uv/tools/ralphd/"), target
        version = sh(l2_stack, worker, "/home/l2/.local/share/uv/tools/ralphd/bin/python -c "
                     "'import sys; print(sys.version_info[:2])'")
        assert version == "(3, 14)", version
        launcher = l2_stack.exec(worker, "cat", "/opt/mockagent/bin/pi").stdout
        assert "/home/l2/.local/share/uv/tools/ralphd/bin/python" in launcher


def test_a_plain_venv_worker_signs_up_and_finishes_a_stub_job(l2_stack):
    with l2_stack.variant_worker("venv") as worker:
        rec = finish_a_stub_job(l2_stack, worker, "venv")
        assert rec["engine_bin"] == "/home/l2/ralphd-venv/bin/ralphd-engine"
        probe = sh(l2_stack, worker,
                   "/home/l2/ralphd-venv/bin/python -c 'import sys, ralphd; "
                   "print(sys.version_info[:2], sys.prefix != sys.base_prefix, ralphd.__file__)'")
        assert probe.startswith("(3, 13) True /home/l2/ralphd-venv/lib/python3.13/site-packages/"
                                "ralphd/"), probe
        launcher = l2_stack.exec(worker, "cat", "/opt/mockagent/bin/pi").stdout
        assert "/home/l2/ralphd-venv/bin/python" in launcher


def test_a_job_image_shaped_worker_signs_up_and_finishes_a_stub_job(l2_stack):
    with l2_stack.variant_worker("jobimage") as worker:
        rec = finish_a_stub_job(l2_stack, worker, "jobimage")
        # the job image's account, home and system-wide install, as container/Dockerfile makes them
        assert rec["engine_bin"] == "/usr/local/bin/ralphd-engine"
        assert rec["home"] == "/home/agent"
        assert sh(l2_stack, worker, "id -u; getent passwd 1000 | cut -d: -f1,6") == \
            "1000\nagent:/home/agent"
        probe = sh(l2_stack, worker, "python -c 'import sys, ralphd; "
                   "print(sys.version_info[:2], ralphd.__file__)'")
        assert probe.startswith("(3, 12) /usr/local/lib/python3.12/site-packages/ralphd/"), probe
        assert sh(l2_stack, worker, "echo $PI_OFFLINE") == "1"
        # nothing of it is a user-site install
        assert sh(l2_stack, worker, "ls /home/agent/.local 2>&1 | head -1") != "lib"


def test_a_self_dev_host_shaped_worker_signs_up_and_finishes_a_stub_job(l2_stack):
    with l2_stack.variant_worker("selfdev") as worker:
        rec = finish_a_stub_job(l2_stack, worker, "selfdev")
        assert rec["engine_bin"] == "/home/l2/.local/bin/ralphd-engine"
        assert rec["home"] == "/home/l2"
        # ~/.local/bin/ralphctl and the engine start with the distribution's own interpreter
        for script in ("ralphctl", "ralphd-engine"):
            first = sh(l2_stack, worker, f"head -n 1 /home/l2/.local/bin/{script}")
            assert first == "#!/usr/bin/python3", (script, first)
        # the console script on PATH is the user-base one, and it runs
        assert sh(l2_stack, worker, "command -v ralphctl") == "/home/l2/.local/bin/ralphctl"
        assert re.fullmatch(r"\d+\.\d+\.\d+\S*", sh(l2_stack, worker, "ralphctl --version"))
        # PYTHONUSERBASE is exported, on a PEP 668 interpreter, and ralphd is in the user site only
        assert sh(l2_stack, worker, "echo $PYTHONUSERBASE") == "/home/l2/.local"
        marker = sh(l2_stack, worker, "/usr/bin/python3 -c 'import sysconfig; "
                    "print(sysconfig.get_path(\"stdlib\"))'")
        assert sh(l2_stack, worker, f"test -f {marker}/EXTERNALLY-MANAGED && echo marked") == "marked"
        probe = sh(l2_stack, worker, "/usr/bin/python3 -c 'import sys, ralphd; "
                   "print(sys.version_info[:2], ralphd.__file__)'")
        assert probe.startswith("(3, 13) /home/l2/.local/lib/python3.13/site-packages/ralphd/"), probe
        assert sh(l2_stack, worker, "ls /usr/lib/python3/dist-packages /usr/local/lib/python3.13 "
                  "2>/dev/null | grep -c ralphd; true") == "0"
