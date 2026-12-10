"""ci/node-health (docs/ci.md "Node health"): the check a shard stage runs on its node before the
shard. The real script runs over fakes: a `docker` that answers, hangs or fails, a `df` that reports
the free space, a meminfo file and a cgroup directory. The daemon's bound is injected small
(NODE_DOCKER_TIMEOUT=1), so no test waits the default 20 s."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "ci" / "node-health"
GIB_KB = 1048576  # one GB in the kilobytes df and meminfo report
INFRASTRUCTURE_STATUS = 75
DOCKER_ROOT = "/fake/docker-root"

# `docker info`: FAKE_DOCKER says what the daemon does. A hung one is replaced by a sleep the script's
# watcher ends at its bound.
FAKE_DOCKER = """#!/bin/sh
case "${FAKE_DOCKER:-ok}" in
  hung) exec sleep 30 ;;
  down) echo "Cannot connect to the Docker daemon" >&2; exit 1 ;;
  *) echo "$FAKE_DOCKER_ROOT" ;;
esac
"""

# `df -Pk <dir>`: the docker root and the workspace report their own free kilobytes.
FAKE_DF = """#!/bin/sh
if [ "$2" = "$FAKE_DOCKER_ROOT" ]; then kb=$FAKE_ROOT_KB; else kb=$FAKE_WS_KB; fi
echo "Filesystem 1024-blocks Used Available Capacity Mounted on"
echo "fake 999999999 1 $kb 1% $2"
"""


def _write(path: Path, text: str, mode: int = 0o644) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)
    return path


def run_health(tmp_path: Path, *args: str, docker: str = "ok", ws_gb: float = 50, root_gb: float = 50,
               mem_gb: float = 8, cpu_max: str | None = "max 100000", **env: str) -> subprocess.CompletedProcess:
    bin_dir = tmp_path / "bin"
    _write(bin_dir / "docker", FAKE_DOCKER, 0o755)
    _write(bin_dir / "df", FAKE_DF, 0o755)
    meminfo = _write(tmp_path / "meminfo", f"MemTotal: 99999999 kB\nMemAvailable: {int(mem_gb * GIB_KB)} kB\n")
    cgroup = tmp_path / "cgroup"
    cgroup.mkdir(exist_ok=True)
    if cpu_max is not None:
        _write(cgroup / "cpu.max", cpu_max + "\n")
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    full = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "TMPDIR": str(tmp_path),
        "HOME": str(tmp_path),
        "WORKSPACE": str(workspace),
        "NODE_MEMINFO": str(meminfo),
        "NODE_DOCKERD_CGROUP": str(cgroup),
        "NODE_DOCKER_TIMEOUT": "1",
        "FAKE_DOCKER": docker,
        "FAKE_DOCKER_ROOT": DOCKER_ROOT,
        "FAKE_WS_KB": str(int(ws_gb * GIB_KB)),
        "FAKE_ROOT_KB": str(int(root_gb * GIB_KB)),
        **env,
    }
    return subprocess.run(["sh", str(SCRIPT), *args], env=full, capture_output=True, text=True, timeout=60)


def failures(result: subprocess.CompletedProcess) -> list[str]:
    """The checks the script names as failed, in the order of its `FAIL <check>:` lines."""
    return re.findall(r"^node-health: FAIL (\w+):", result.stderr, re.M)


@pytest.mark.parametrize("shard_class", ["light", "docker", "heavy"])
def test_a_healthy_node_exits_zero_for_every_class(tmp_path, shard_class):
    result = run_health(tmp_path, shard_class)
    assert result.returncode == 0, result.stderr
    assert failures(result) == []
    assert f"healthy node, class {shard_class}" in result.stdout
    for check in ("disk", "memory", "quota"):
        assert f"node-health: {check} ok" in result.stdout


def test_the_class_defaults_to_docker(tmp_path):
    result = run_health(tmp_path)
    assert result.returncode == 0 and "docker ok" in result.stdout


@pytest.mark.parametrize("shard_class", ["docker", "heavy"])
def test_a_hung_docker_info_fails_naming_the_docker_check(tmp_path, shard_class):
    result = run_health(tmp_path, shard_class, docker="hung")
    assert result.returncode == INFRASTRUCTURE_STATUS
    assert failures(result) == ["docker"]
    assert "did not answer within 1 s" in result.stderr


def test_a_daemon_that_is_down_fails_naming_the_docker_check(tmp_path):
    result = run_health(tmp_path, "docker", docker="down")
    assert result.returncode == INFRASTRUCTURE_STATUS
    assert failures(result) == ["docker"]
    assert "Cannot connect" in result.stderr


def test_a_light_shard_skips_the_docker_check(tmp_path):
    """A light shard never asks the daemon: a hung one passes, and the docker root is not measured."""
    result = run_health(tmp_path, "light", docker="hung", root_gb=1)
    assert result.returncode == 0, result.stderr
    assert "node-health: docker skipped" in result.stdout
    assert DOCKER_ROOT not in result.stdout


def test_five_gb_of_free_workspace_disk_fails_naming_the_disk_check(tmp_path):
    result = run_health(tmp_path, "docker", ws_gb=5)
    assert result.returncode == INFRASTRUCTURE_STATUS
    assert failures(result) == ["disk"]
    assert "the workspace has 5.00 GB free, need at least 10 GB" in result.stderr


def test_five_gb_of_free_docker_root_disk_fails_naming_the_disk_check(tmp_path):
    result = run_health(tmp_path, "docker", root_gb=5)
    assert result.returncode == INFRASTRUCTURE_STATUS
    assert failures(result) == ["disk"]
    assert "the docker root has 5.00 GB free" in result.stderr


def test_a_light_shard_measures_the_workspace_disk(tmp_path):
    result = run_health(tmp_path, "light", ws_gb=5)
    assert result.returncode == INFRASTRUCTURE_STATUS
    assert failures(result) == ["disk"]


def test_one_gb_of_free_memory_fails_naming_the_memory_check(tmp_path):
    result = run_health(tmp_path, "docker", mem_gb=1)
    assert result.returncode == INFRASTRUCTURE_STATUS
    assert failures(result) == ["memory"]
    assert "1.00 GB of memory available, need at least 2 GB" in result.stderr


def test_memory_falls_back_to_memfree_without_memavailable(tmp_path):
    meminfo = _write(tmp_path / "old-meminfo", f"MemTotal: 99999999 kB\nMemFree: {GIB_KB} kB\n")
    result = run_health(tmp_path, "docker", NODE_MEMINFO=str(meminfo))
    assert failures(result) == ["memory"]


@pytest.mark.parametrize(("cpu_max", "throttled"), [
    ("50000 100000", True),
    ("99999 100000", True),
    ("100000 100000", False),
    ("200000 100000", False),
    ("max 100000", False),
])
def test_a_cgroup_cpu_max_below_one_cpu_fails_naming_the_quota_check(tmp_path, cpu_max, throttled):
    result = run_health(tmp_path, "docker", cpu_max=cpu_max)
    if throttled:
        assert result.returncode == INFRASTRUCTURE_STATUS
        assert failures(result) == ["quota"]
        assert "below one CPU" in result.stderr
    else:
        assert result.returncode == 0, result.stderr


def test_a_cgroup_v1_quota_below_one_cpu_fails_naming_the_quota_check(tmp_path):
    v1 = tmp_path / "v1"
    _write(v1 / "cpu.cfs_quota_us", "50000\n")
    _write(v1 / "cpu.cfs_period_us", "100000\n")
    result = run_health(tmp_path, "docker", NODE_DOCKERD_CGROUP=str(v1))
    assert failures(result) == ["quota"]
    _write(v1 / "cpu.cfs_quota_us", "-1\n")
    assert run_health(tmp_path, "docker", NODE_DOCKERD_CGROUP=str(v1)).returncode == 0


def test_a_quota_on_a_parent_of_the_daemons_cgroup_throttles_it_too(tmp_path):
    """dockerd's cgroup found through its pid file: a quota anywhere above it limits it."""
    root = tmp_path / "sys-cgroup"
    _write(root / "system.slice" / "cpu.max", "50000 100000\n")
    _write(root / "system.slice" / "docker.service" / "cpu.max", "max 100000\n")
    _write(tmp_path / "docker.pid", "321\n")
    _write(tmp_path / "proc" / "321" / "cgroup", "0::/system.slice/docker.service\n")
    found = {"NODE_DOCKERD_CGROUP": "", "NODE_CGROUP_ROOT": str(root), "NODE_DOCKERD_PIDFILE": str(tmp_path / "docker.pid"),
             "NODE_PROC": str(tmp_path / "proc")}
    result = run_health(tmp_path, "docker", **found)
    assert failures(result) == ["quota"]
    assert "system.slice" in result.stderr
    _write(root / "system.slice" / "cpu.max", "max 100000\n")
    assert run_health(tmp_path, "docker", **found).returncode == 0


def test_a_daemon_whose_cgroup_cannot_be_found_is_reported_and_left_out(tmp_path):
    result = run_health(tmp_path, "docker", NODE_DOCKERD_CGROUP="", NODE_DOCKERD_PIDFILE=str(tmp_path / "no-such.pid"))
    assert result.returncode == 0, result.stderr
    assert "node-health: quota skipped" in result.stdout


def test_every_failing_check_is_named_and_the_status_is_infrastructure(tmp_path):
    result = run_health(tmp_path, "docker", ws_gb=5, mem_gb=1, cpu_max="50000 100000")
    assert result.returncode == INFRASTRUCTURE_STATUS
    assert failures(result) == ["disk", "memory", "quota"]
    assert "unhealthy node (disk memory quota)" in result.stderr


def test_the_thresholds_are_settings(tmp_path):
    assert run_health(tmp_path, "docker", ws_gb=5, mem_gb=1).returncode == INFRASTRUCTURE_STATUS
    relaxed = run_health(tmp_path, "docker", ws_gb=5, mem_gb=1, NODE_MIN_DISK_GB="4.5", NODE_MIN_MEM_GB="0.5")
    assert relaxed.returncode == 0, relaxed.stderr
    strict = run_health(tmp_path, "docker", ws_gb=50, NODE_MIN_DISK_GB="60")
    assert failures(strict) == ["disk", "disk"]  # the workspace and the docker root
    assert "need at least 60 GB (NODE_MIN_DISK_GB)" in strict.stderr


@pytest.mark.parametrize(("args", "env"), [
    (("gigantic",), {}),
    (("docker",), {"NODE_MIN_DISK_GB": "plenty"}),
    (("docker",), {"NODE_MIN_MEM_GB": "-1"}),
    (("docker",), {"NODE_DOCKER_TIMEOUT": "0"}),
    (("docker",), {"NODE_DOCKER_TIMEOUT": "soon"}),
])
def test_a_wrong_class_or_setting_is_a_usage_error(tmp_path, args, env):
    result = run_health(tmp_path, *args, **env)
    assert result.returncode == 2
    assert "ci/node-health:" in result.stderr


def test_the_script_is_an_executable_posix_sh_script():
    assert SCRIPT.read_text().startswith("#!/bin/sh\n")
    assert os.access(SCRIPT, os.X_OK)


def _shard_branch() -> str:
    text = (REPO / "Jenkinsfile").read_text()
    start = text.index("def shardBranch(Map shard)")
    return text[start:text.index("\n}\n", start)]


def test_the_jenkinsfile_runs_the_check_inside_each_shard_stage_before_the_shard():
    """One call in shardBranch's stage, after the clean checkout and before the lane: no stage of its own."""
    body = _shard_branch()
    assert body.count("nodeHealthCommand(shard)") == 1
    assert body.count("stage(") == 1
    assert body.index("git clean -ffdxq") < body.index("nodeHealthCommand(shard)") < body.index("sh shardCommand(shard)")
    text = (REPO / "Jenkinsfile").read_text()
    assert text.count("'ci/node-health ") == 2  # the two commands nodeHealthCommand returns
    assert "'ci/node-health docker'" in text and "'ci/node-health light'" in text


def test_the_docs_describe_the_checks_and_their_settings():
    doc = (REPO / "docs" / "ci.md").read_text()
    assert "### Node health" in doc
    section = re.split(r"\n#{2,3} ", doc[doc.index("### Node health") + 5:], maxsplit=1)[0]
    for setting in ("NODE_MIN_DISK_GB", "NODE_MIN_MEM_GB", "NODE_DOCKER_TIMEOUT"):
        assert setting in section
    for phrase in ("docker info", "20 s", "10 GB", "2 GB", "one CPU", "75", "light"):
        assert phrase in section, phrase
