"""The `docker` nodes of tests/test_run_secrets.py that need a real docker (split off by the layer move, A.2)."""

from __future__ import annotations

import json

import shutil

import stat

from pathlib import Path

from ralphd.engine import petitions

from tests.component.cli.test_cli_docker import Ctl, ctl, unix_sock

from tests.component.cli.test_cli_resume import _seed_run, _run_argv

__all__ = ["ctl", "unix_sock"]

import contextlib

import json

import os

import shutil

import subprocess

import textwrap

from pathlib import Path

import pytest

from ralphd.engine import petitions, privsep

from ralphd.engine.state import RunDir
from tests.event_wait import scaled

# A root-only file cannot be modelled at all when the tests themselves run
# as root: mode 0o000 would still be readable and the "unreadable at my own
# uid" premise every test below rests on would be vacuous.
#
# Task 028 (requirement D.7): this was `pytestmark` in the source module, i.e.
# module-scoped. In this merged module a module-scoped mark would also skip the
# seven folded `ralphctl` mount tests above, which have no such premise -- so
# the SAME mark is bound to a name and applied, unchanged (same predicate, same
# reason string), as a decorator on exactly the five tests it governed there.
_privsep_root_skip = pytest.mark.skipif(
    os.geteuid() == 0, reason="models a file root can read and this uid cannot")

# The nodes below label their sibling containers with the lane's own `RALPHD_RUN_ID` and
# read `RALPHD_HOST_WORKSPACE`, so they run in the ambient environment.
pytestmark = pytest.mark.ambient

DOCKER = shutil.which("docker")

HOST_WORKSPACE = os.environ.get("RALPHD_HOST_WORKSPACE")

PY_IMAGE = os.environ.get("RALPHD_E4_PYTHON_IMAGE", "python:3.12-slim")

REAL_PRIVSEP_SCRIPT = textwrap.dedent(
    """
    set -e
    useradd -u 1000 -m agent 2>/dev/null || true
    mkdir -p /var/lib/ralphd/run-secrets /run/ralphd
    chown 1000:1000 /var/lib/ralphd/run-secrets /run/ralphd
    chmod 700 /var/lib/ralphd/run-secrets
    python - <<'PY'
    import json, os, subprocess, sys
    from pathlib import Path
    from types import SimpleNamespace
    sys.path.insert(0, "/src")
    from ralphd.engine import petitions, privsep

    run = SimpleNamespace(root=Path("/run/ralphd"))
    out = {}
    privsep.separate_engine_identity()
    out["separated"] = privsep.separated()
    out["resuid"] = list(os.getresuid())
    minted = petitions._authority(run, create=True).key
    kp = petitions._stored_key_path(run)
    # The store dir is root-owned 0700 (`_persist_key` chowns it on every
    # write), so even a stat needs the same elevation the engine reads with.
    with privsep.root_for_write():
        st = kp.stat()
    out["keyFile"] = {"uid": st.st_uid, "mode": oct(st.st_mode & 0o777)}
    probe = subprocess.run(
        [sys.executable, "-c",
         "import sys\\n"
         "try:\\n"
         "    open(sys.argv[1], 'rb').read()\\n"
         "    print('READABLE')\\n"
         "except OSError as e:\\n"
         "    print('EACCES' if e.errno == 13 else 'ERR')\\n",
         str(kp)],
        user=1000, group=1000, capture_output=True, text=True)
    out["agentUidRead"] = probe.stdout.strip()
    petitions.forget_run_authority(run)
    recovered = petitions._authority(run, create=False)
    out["recovered"] = bool(recovered and recovered.key == minted)
    print("VERDICT " + json.dumps(out))
    PY
    """
).strip()

@_privsep_root_skip
@pytest.mark.docker
@pytest.mark.skipif(
    not DOCKER or not HOST_WORKSPACE or not Path("/var/run/docker.sock").is_socket(),
    reason="needs the host docker socket and $RALPHD_HOST_WORKSPACE")
def test_the_real_privsep_engine_reads_back_its_own_root_owned_key():
    """Root engine, real `separate_engine_identity()`, real root-owned 0600
    key file: a later episode recovers the key, and a process at the agent
    uid still cannot read it. This is the exact path task 020's second
    attempt was rejected for -- it failed here before the elevated read."""
    label_run = os.environ.get("RALPHD_RUN_ID", "local-dev")
    res = subprocess.run(
        [DOCKER, "run", "--rm", "-i",
         "--label", f"ralphd.run={label_run}",
         "--label", "ralphd.role=sibling",
         "-v", f"{HOST_WORKSPACE}/src:/src:ro",
         PY_IMAGE, "bash", "-s"],
        input=REAL_PRIVSEP_SCRIPT, capture_output=True, text=True, timeout=scaled(600))
    assert res.returncode == 0, (res.stdout[-4000:] + res.stderr[-4000:])
    line = [ln for ln in res.stdout.splitlines() if ln.startswith("VERDICT ")]
    assert line, res.stdout[-4000:] + res.stderr[-4000:]
    verdict = json.loads(line[-1][len("VERDICT "):])
    assert verdict["separated"] is True, verdict
    assert verdict["resuid"] == [0, 1000, 0], verdict
    assert verdict["keyFile"] == {"uid": 0, "mode": "0o600"}, verdict
    assert verdict["agentUidRead"] == "EACCES", verdict
    assert verdict["recovered"] is True, verdict


