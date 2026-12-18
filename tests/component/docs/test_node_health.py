"""ci/node-health (docs/ci.md "Node health"): the check a shard stage runs on its node before the
shard. The real script runs over fakes: a `docker` that answers, hangs or fails, a `df` that reports
the free space, a meminfo file and a cgroup directory. The daemon's bound is injected small
(NODE_DOCKER_TIMEOUT=1), so no test waits the default 20 s."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "ci" / "node-health"
GIB_KB = 1048576  # one GB in the kilobytes df and meminfo report
INFRASTRUCTURE_STATUS = 75
DOCKER_ROOT = "/fake/docker-root"

# `docker info`: FAKE_DOCKER says what the daemon does. A hung one is replaced by a sleep the script
# ends at its bound; a stuck one records its pid, ignores SIGTERM and never ends by itself, so only the
# script's KILL ends it. A client that sleeps uses the real sleep (FAKE_REAL_SLEEP) even when the
# script's own `sleep` is the virtual clock below.
FAKE_DOCKER = """#!/bin/sh
real_sleep=${FAKE_REAL_SLEEP:-sleep}
case "${FAKE_DOCKER:-ok}" in
  hung) [ -z "${FAKE_DOCKER_PIDFILE:-}" ] || echo "$$" >"$FAKE_DOCKER_PIDFILE"; exec "$real_sleep" 30 ;;
  stuck) trap '' TERM; echo "$$" >"$FAKE_DOCKER_PIDFILE"; exec "$real_sleep" infinity ;;
  down) echo "Cannot connect to the Docker daemon" >&2; exit 1 ;;
  *) echo "$FAKE_DOCKER_ROOT" ;;
esac
"""

# A virtual clock for the script's own `sleep`: each call is recorded (its seconds) and returns at
# once, so the time its polls wait is the sum of the seconds it asked for, counted and never measured
# (a wait that bypasses this `sleep` is real, and _run_watching_waits finds it).
# A call first spins (no real sleep) until the client the script polls has started and the script has
# recorded its pid, so an instant poll cannot outrun a client that has not started yet.
FAKE_SLEEP = """#!/bin/sh
echo "$1" >>"$FAKE_SLEEP_LEDGER"
until [ -s "$FAKE_SLEEP_AWAIT" ] && set -- "$TMPDIR"/node-health.*/qpid && [ -s "$1" ]; do :; done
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


def run_health(tmp_path: Path, *args: str, **kwargs) -> subprocess.CompletedProcess:
    command, env = _health_command(tmp_path, *args, **kwargs)
    return subprocess.run(command, env=env, capture_output=True, text=True, timeout=60)


def _health_command(tmp_path: Path, *args: str, docker: str = "ok", ws_gb: float = 50, root_gb: float = 50,
                    mem_gb: float = 8, cpu_max: str | None = "max 100000", script: Path = SCRIPT,
                    virtual_clock: bool = False, **env: str) -> tuple[list[str], dict[str, str]]:
    bin_dir = tmp_path / "bin"
    if virtual_clock:
        _write(bin_dir / "sleep", FAKE_SLEEP, 0o755)
        env = {"FAKE_REAL_SLEEP": shutil.which("sleep"), "FAKE_SLEEP_LEDGER": str(tmp_path / "sleep.ledger"),
               "FAKE_SLEEP_AWAIT": env["FAKE_DOCKER_PIDFILE"], **env}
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
    return ["sh", str(script), *args], full


def failures(result: subprocess.CompletedProcess) -> list[str]:
    """The checks the script names as failed, in the order of its `FAIL <check>:` lines."""
    return re.findall(r"^node-health: FAIL (\w+):", result.stderr, re.MULTILINE)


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


def _running(pid: int) -> bool:
    """Whether the process is alive and not a zombie (a KILLed client whose reaper has not run yet)."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


TICK = Decimal("0.1")  # the script's poll interval: the bound is enforced to within one tick


def _requested_seconds(tmp_path: Path) -> Decimal:
    """The seconds the script asked its `sleep` for, summed: its whole wait on the virtual clock."""
    ledger = tmp_path / "sleep.ledger"
    return sum((Decimal(line) for line in ledger.read_text().split()), Decimal(0)) if ledger.exists() else Decimal(0)


def _session(sid: int) -> dict[int, tuple[str, int, int]]:
    """The live processes of a session, by pid: each one's state letter, parent pid and count of the times
    it went to sleep (/proc/<pid>/stat and voluntary_ctxt_switches of /proc/<pid>/status). An ended
    process (a zombie) is left out."""
    found = {}
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit():
            continue
        try:
            fields = Path(entry.path, "stat").read_text().rsplit(")", 1)[1].split()
            status = Path(entry.path, "status").read_text()
        except (OSError, IndexError):
            continue
        if int(fields[3]) == sid and fields[0] != "Z":
            slept = re.search(r"^voluntary_ctxt_switches:\s*(\d+)", status, re.MULTILINE)
            found[int(entry.name)] = (fields[0], int(fields[1]), int(slept.group(1)) if slept else -1)
    return found


def _command_line(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode().strip() or str(pid)
    except OSError:
        return str(pid)


# Looks in a row that must find the script's processes quiet before it counts as a wait. The kernel shows
# a process asleep for a moment while it ends or is woken, so a look or two can find even a script that
# never waits quiet; a wait fills hundreds of looks, and a loaded machine only spaces them out.
QUIET_LOOKS = 10


def _run_watching_waits(command: list[str], env: dict[str, str], pidfile: Path):
    """Runs the script in a session of its own and looks at its processes for as long as it runs, for a
    wait outside the virtual clock: QUIET_LOOKS looks in a row that find the same processes (the client
    and the wrapper that waits on it aside), every one asleep at each, and none woken in between. Nothing
    the script does on the virtual clock is quiet like that: a poll returns at once and the script is
    always running, ready to run or waiting on a process that is. A loaded machine only makes processes
    wait to run, which is not asleep. So a quiet tree is a wait the virtual clock never counted (a `sleep`
    by any path, a wait on another tool). Nothing reads a clock: the looks are counted, never timed.
    Returns the result and the command lines of the processes found quiet, empty when there were none."""
    proc = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            start_new_session=True)
    quiet: list[str] = []
    previous, client, looks = None, None, 0
    while proc.poll() is None:
        if client is None and pidfile.exists() and pidfile.read_text().strip():
            client = int(pidfile.read_text())
        processes = _session(proc.pid)
        if client in processes:
            wrapper = processes.pop(client)[1]
            if wrapper != proc.pid:
                processes.pop(wrapper, None)
        asleep = processes if processes and all(state == "S" for state, _, _ in processes.values()) else None
        looks = looks + 1 if asleep is not None and asleep == previous else 0
        if looks >= QUIET_LOOKS and not quiet:
            quiet = [_command_line(pid) for pid in sorted(asleep)]
        previous = asleep
    stdout, stderr = proc.communicate(timeout=60)
    return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr), quiet


def _check_bound(tmp_path: Path, result: subprocess.CompletedProcess, client: str, limit: int, pidfile: Path,
                 quiet: list[str]):
    """What a client that never answers must get from the script: the infrastructure exit naming the docker
    check and the bound, the client ended, and a return at the configured bound plus one tick at most.
    The script's own `sleep` is the virtual clock, so its polls cost no real time and are counted exactly:
    a bound that is shortened or a poll that overruns it changes the count. Any other wait (a `command -p
    sleep`, a sleep found on another PATH, a wait on another tool) is real time the count never sees, so
    it must not happen at all: the script's processes are never found quiet. Then the return is the polls
    and only the polls, and they are the bound to within a tick. The script's computing is not a wait, so
    a slow or loaded machine cannot fail it, and nothing here reads a clock or sets a limit loose enough
    to hide a delay."""
    assert result.returncode == INFRASTRUCTURE_STATUS
    assert failures(result) == ["docker"]
    assert f"did not answer within {limit} s" in result.stderr
    assert not _running(int(pidfile.read_text())), f"the {client} client outlived the script: it was never ended"
    polled = _requested_seconds(tmp_path)
    assert Decimal(limit) <= polled <= Decimal(limit) + TICK, (
        f"the script polled {polled} s on the virtual clock: not the bound of {limit} s to within a {TICK} s tick")
    assert not quiet, (
        f"the script waited outside the virtual clock ({'; '.join(quiet)} sat asleep through {QUIET_LOOKS} looks), so it returned later "
        f"than the {polled} s it polled: past the bound of {limit} s plus a {TICK} s tick")


def _run_never_answering(tmp_path: Path, client: str, limit: int, script: Path = SCRIPT) -> Path:
    pidfile = tmp_path / "client.pid"
    command, env = _health_command(tmp_path, "docker", docker=client, FAKE_DOCKER_PIDFILE=str(pidfile),
                                   NODE_DOCKER_TIMEOUT=str(limit), virtual_clock=True, script=script)
    result, quiet = _run_watching_waits(command, env, pidfile)
    _check_bound(tmp_path, result, client, limit, pidfile, quiet)
    return pidfile


def _end_leftover_client(pidfile: Path) -> None:
    if pidfile.exists() and _running(pid := int(pidfile.read_text())):
        os.kill(pid, 9)


def _planted(tmp_path: Path, old: str, new: str) -> Path:
    text = SCRIPT.read_text()
    assert text.count(old) == 1, f"the script no longer holds the line this plant edits: {old!r}"
    return _write(tmp_path / "planted" / "node-health", text.replace(old, new))


TERM_LINE = '    kill -TERM "$wrapper" $qpid 2>/dev/null || true\n'
KILL_LINE = '    kill -KILL "$wrapper" $qpid 2>/dev/null || true\n'
DISK_LINE = "# --- disk ---"
EXIT_LINE = "  exit 75\n"
# A wait that never calls `sleep`: another tool holds the script for 0.3 s.
TOOL_WAIT = "timeout 0.3 tail -f /dev/null || true\n"

# (checkpoint, the line of the script it edits, what replaces it): each breaks the bound while the client
# is still ended and the message still printed
PLANTED_DEFECTS = [
    ("a return delayed after the kill", KILL_LINE, KILL_LINE + "    sleep 4\n"),
    ("a bound cut in half", "ticks=$((limit * 10))", "ticks=$((limit * 5))"),
    ("a poll that overruns the bound", "ticks=$((limit * 10))", "ticks=$((limit * 10 + 5))"),
    ("a POSIX sleep between TERM and KILL", TERM_LINE, TERM_LINE + "    command -p sleep 1.2\n"),
    ("a sub-second POSIX sleep before the polls", "  n=0\n", "  command -p sleep 0.2\n  n=0\n"),
    ("a wait through another tool after the docker check", DISK_LINE, TOOL_WAIT + DISK_LINE),
    ("a sleep found on another PATH before the exit", EXIT_LINE, "  env PATH=/usr/bin:/bin sleep 0.2\n" + EXIT_LINE),
]


def test_a_client_that_never_answers_is_ended_at_the_configured_bound(tmp_path):
    """The bound holds whatever the client does, and it is the configured one. A hung client and one that
    ignores SIGTERM and never ends by itself (a script that waits on it never returns, one that only sends
    TERM leaves it running) are both failed, naming the docker check, once the configured bound has been
    waited, and the client is gone when the script returns. The script waits only on the virtual clock,
    and what it waits there is the bound (NODE_DOCKER_TIMEOUT) to within a poll tick,
    whatever the bound is set to. The same run over a copy of the script with the bound broken fails the
    check, though the client still dies and the message is still printed (what a delayed return did to a
    60 s wall-clock cap): a bound cut short, an overrunning poll, and a delay before, inside or after the
    check, whether it sleeps through the script's PATH, through POSIX's own path or another PATH, or waits
    on another tool."""
    scenarios = [(client, limit, None) for client in ("hung", "stuck") for limit in (1, 3)]
    scenarios += [(client, 1, (old, new)) for client in ("hung", "stuck") for _, old, new in PLANTED_DEFECTS]
    for n, (client, limit, plant) in enumerate(scenarios):
        where = tmp_path / str(n)
        pidfile = where / "client.pid"
        script = SCRIPT if plant is None else _planted(where, *plant)
        try:
            if plant is None:
                _run_never_answering(where, client, limit, script)
            else:
                with pytest.raises(AssertionError, match=r"the bound of 1 s"):
                    _run_never_answering(where, client, limit, script)
        finally:
            _end_leftover_client(pidfile)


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


# (checkpoint, shard class, the injected shortage, the check the script names, its message)
FAILING_CHECKS = [
    ("workspace disk", "docker", {"ws_gb": 5}, "disk",
     "the workspace has 5.00 GB free, need at least 10 GB"),
    ("docker root disk", "docker", {"root_gb": 5}, "disk", "the docker root has 5.00 GB free"),
    ("a light shard measures the workspace disk", "light", {"ws_gb": 5}, "disk", None),
    ("memory", "docker", {"mem_gb": 1}, "memory", "1.00 GB of memory available, need at least 2 GB"),
]


def test_each_failing_check_fails_the_node_naming_itself(tmp_path):
    """One scenario, a node per shortage: each exits with the infrastructure status and names exactly
    the check that failed (the checkpoint in the message names the shortage)."""
    for n, (checkpoint, shard_class, shortage, check, message) in enumerate(FAILING_CHECKS):
        result = run_health(tmp_path / str(n), shard_class, **shortage)
        assert result.returncode == INFRASTRUCTURE_STATUS, f"{checkpoint}: exit status"
        assert failures(result) == [check], f"{checkpoint}: the check it names"
        if message:
            assert message in result.stderr, f"{checkpoint}: its message"


@pytest.mark.parametrize(("where", "gb", "healthy"), [
    ("ws_gb", 9.999, False),
    ("root_gb", 9.999, False),
    ("ws_gb", 10, True),
    ("root_gb", 10, True),
])
def test_disk_just_under_the_minimum_fails_and_the_minimum_itself_passes(tmp_path, where, gb, healthy):
    """Compared as measured, never rounded first: 9.999 GB is below 10 GB, and the log never shows it as 10."""
    result = run_health(tmp_path, "docker", **{where: gb})
    if healthy:
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode == INFRASTRUCTURE_STATUS
        assert failures(result) == ["disk"]
        assert "has 9.99 GB free, need at least 10 GB" in result.stderr


@pytest.mark.parametrize(("mem_gb", "healthy"), [(1.999, False), (2, True)])
def test_memory_just_under_the_minimum_fails_and_the_minimum_itself_passes(tmp_path, mem_gb, healthy):
    result = run_health(tmp_path, "docker", mem_gb=mem_gb)
    if healthy:
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode == INFRASTRUCTURE_STATUS
        assert failures(result) == ["memory"]
        assert "1.99 GB of memory available, need at least 2 GB" in result.stderr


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


@pytest.mark.parametrize(("quota", "throttled"), [("9999999", True), ("10000000", False)])
def test_a_quota_is_compared_with_its_period_unrounded(tmp_path, quota, throttled):
    """quota < period, never a rounded ratio: 9999999 us per 10000000 us is below one CPU."""
    result = run_health(tmp_path, "docker", cpu_max=f"{quota} 10000000")
    assert (failures(result) == ["quota"]) is throttled, result.stderr
    assert result.returncode == (INFRASTRUCTURE_STATUS if throttled else 0)


def _found_through_the_pid(tmp_path: Path, proc_cgroup: str) -> dict[str, str]:
    _write(tmp_path / "docker.pid", "321\n")
    _write(tmp_path / "proc" / "321" / "cgroup", proc_cgroup)
    return {"NODE_DOCKERD_CGROUP": "", "NODE_CGROUP_ROOT": str(tmp_path / "sys-cgroup"),
            "NODE_DOCKERD_PIDFILE": str(tmp_path / "docker.pid"), "NODE_PROC": str(tmp_path / "proc")}


@pytest.mark.parametrize("mount", ["cpu,cpuacct", "cpu"])
def test_a_cgroup_v1_quota_found_through_the_daemons_pid_fails_naming_the_quota_check(tmp_path, mount):
    """A v1 node: /proc/<pid>/cgroup names the cpu controller's hierarchy, mounted under its controller
    list (or `cpu`); its cfs quota and period throttle the daemon below one CPU."""
    cg = tmp_path / "sys-cgroup" / mount / "system.slice" / "docker.service"
    _write(cg / "cpu.cfs_quota_us", "50000\n")
    _write(cg / "cpu.cfs_period_us", "100000\n")
    found = _found_through_the_pid(tmp_path, "12:memory:/system.slice/docker.service\n"
                                             "4:cpu,cpuacct:/system.slice/docker.service\n"
                                             "1:name=systemd:/system.slice/docker.service\n")
    result = run_health(tmp_path, "docker", **found)
    assert result.returncode == INFRASTRUCTURE_STATUS
    assert failures(result) == ["quota"]
    assert "a quota of 50000 us per 100000 us" in result.stderr and "docker.service" in result.stderr
    _write(cg / "cpu.cfs_quota_us", "-1\n")
    healthy = run_health(tmp_path, "docker", **found)
    assert healthy.returncode == 0, healthy.stderr
    assert "node-health: quota ok" in healthy.stdout


def test_a_cgroup_v1_quota_on_a_parent_throttles_the_daemon_too(tmp_path):
    root = tmp_path / "sys-cgroup" / "cpu,cpuacct"
    _write(root / "system.slice" / "cpu.cfs_quota_us", "50000\n")
    _write(root / "system.slice" / "cpu.cfs_period_us", "100000\n")
    _write(root / "system.slice" / "docker.service" / "cpu.cfs_quota_us", "-1\n")
    _write(root / "system.slice" / "docker.service" / "cpu.cfs_period_us", "100000\n")
    found = _found_through_the_pid(tmp_path, "4:cpu,cpuacct:/system.slice/docker.service\n")
    result = run_health(tmp_path, "docker", **found)
    assert failures(result) == ["quota"]
    assert f"in {root / 'system.slice'}, below one CPU" in result.stderr


def test_a_hybrid_node_checks_the_v1_cpu_hierarchy_and_the_v2_one(tmp_path):
    """Both hierarchies listed: a v1 quota throttles even when the unified hierarchy has none."""
    root = tmp_path / "sys-cgroup"
    _write(root / "unified" / "system.slice" / "docker.service" / "cgroup.procs", "321\n")
    _write(root / "cpu,cpuacct" / "system.slice" / "docker.service" / "cpu.cfs_quota_us", "50000\n")
    _write(root / "cpu,cpuacct" / "system.slice" / "docker.service" / "cpu.cfs_period_us", "100000\n")
    found = _found_through_the_pid(tmp_path, "4:cpu,cpuacct:/system.slice/docker.service\n"
                                             "0::/system.slice/docker.service\n")
    assert failures(run_health(tmp_path, "docker", **found)) == ["quota"]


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
    # a shard that says what disk it holds at its peak (a mutation shard, from its plan) adds it to the minimum
    below = run_health(tmp_path, "heavy", ws_gb=13, root_gb=40, NODE_EXTRA_DISK_GB="4.5")
    assert failures(below) == ["disk"] and below.returncode == INFRASTRUCTURE_STATUS  # the workspace: 13 < 10 + 4.5
    assert "need at least 14.5 GB (NODE_MIN_DISK_GB 10 plus NODE_EXTRA_DISK_GB 4.5)" in below.stderr
    assert "the workspace has 13.00 GB free" in below.stderr and "docker root" not in below.stderr
    assert run_health(tmp_path, "heavy", ws_gb=15, root_gb=15, NODE_EXTRA_DISK_GB="4.5").returncode == 0
    docker_root = run_health(tmp_path, "heavy", ws_gb=40, root_gb=14, NODE_EXTRA_DISK_GB="4.5")
    assert failures(docker_root) == ["disk"] and "the docker root has 14.00 GB free" in docker_root.stderr


@pytest.mark.parametrize(("args", "env"), [
    (("gigantic",), {}),
    (("docker",), {"NODE_MIN_DISK_GB": "plenty"}),
    (("docker",), {"NODE_MIN_MEM_GB": "-1"}),
    (("heavy",), {"NODE_EXTRA_DISK_GB": "a lot"}),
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


def _method(name: str) -> str:
    text = (REPO / "Jenkinsfile").read_text()
    start = text.index(f"def {name}(")
    return text[start:text.index("\n}\n", start)]


def test_the_jenkinsfile_runs_the_check_inside_each_shard_stage_before_the_shard():
    """One call in shardBranch's stage, after the checkout and before the reap (which asks the daemon),
    the clean and the lane: no stage of its own."""
    body = _shard_branch()
    assert body.count("nodeHealthCommand(shard)") == 1
    assert body.count("stage(") == 1
    order = ["checkout scm", "sh nodeHealthCommand(shard)", "sh 'ci/jenkins-reap.sh'", "sh 'git clean -ffdxq'",
             "sh shardCommand(shard)"]
    at = [body.index(step) for step in order]
    assert at == sorted(at), dict(zip(order, at))


def test_the_shard_steps_replayed_with_a_dead_daemon_stop_at_the_health_check(tmp_path):
    """The shard closure's own `sh` steps, in its order, up to the lane, over a fake docker that is down:
    the first step to fail is the health check, with the infrastructure status naming the docker check,
    never the reap's own docker error. Only the ci/ scripts are run (git steps are left out)."""
    body = _shard_branch()
    steps = re.findall(r"^\s*sh (nodeHealthCommand\(shard\)|'[^']*')$", body, re.MULTILINE)
    steps = steps[:steps.index("nodeHealthCommand(shard)") + 2]  # the check, and the step after it
    bin_dir = tmp_path / "bin"
    _write(bin_dir / "docker", FAKE_DOCKER, 0o755)
    _write(bin_dir / "df", FAKE_DF, 0o755)
    meminfo = _write(tmp_path / "meminfo", f"MemAvailable: {8 * GIB_KB} kB\n")
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "TMPDIR": str(tmp_path), "HOME": str(tmp_path),
           "WORKSPACE": str(tmp_path), "NODE_MEMINFO": str(meminfo), "NODE_DOCKERD_CGROUP": "",
           "NODE_DOCKERD_PIDFILE": str(tmp_path / "no.pid"), "NODE_DOCKER_TIMEOUT": "1", "FAKE_DOCKER": "down",
           "FAKE_DOCKER_ROOT": DOCKER_ROOT, "FAKE_WS_KB": str(50 * GIB_KB), "FAKE_ROOT_KB": str(50 * GIB_KB),
           "PY_IMAGE": "example.invalid/python", "BUILD_TAG": "replay", "RALPHD_RUN_ID": "replay"}
    for step in steps:
        argv = ["sh", str(SCRIPT), "docker"] if step == "nodeHealthCommand(shard)" else step.strip("'").split()
        if not argv[0].startswith(("sh", "ci/")):
            continue
        if argv[0].startswith("ci/"):
            argv = ["sh", str(REPO / argv[0]), *argv[1:]]
        result = subprocess.run(argv, env=env, cwd=tmp_path, capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            assert argv[1] == str(SCRIPT), f"{step} failed first: {result.returncode} {result.stderr}"
            assert result.returncode == INFRASTRUCTURE_STATUS and failures(result) == ["docker"]
            return
    pytest.fail(f"no step failed over a dead daemon: {steps}")


def test_the_check_runs_for_the_shards_class_in_its_plan():
    """nodeHealthCommand passes the plan's class through (a heavy shard without docker still checks the
    daemon), never a class derived from the docker flag; an unknown class fails the stage."""
    command = _method("nodeHealthCommand")
    assert "'ci/node-health ' + shard.shardClass" in command
    assert "shard.docker" not in command
    assert "['light', 'docker', 'heavy']" in command and "error(" in command
    text = (REPO / "Jenkinsfile").read_text()
    # the gate's plan line carries the class as its sixth field, the extended plan's as its fifteenth
    assert "io: f[3] == 'true' ? 'heavy-io' : 'busy', shardClass: f[5]]" in text
    assert "io: f[13], shardClass: f[14], ext: true]" in text
    assert "f.size() < 6 ||" in text and "f.size() < 15 ||" in text


def _plan_module(name: str):
    spec = importlib.util.spec_from_file_location(name, REPO / "ci" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, module)
    spec.loader.exec_module(module)
    return module


def test_the_plans_emit_each_shards_class_where_the_jenkinsfile_reads_it():
    sp = _plan_module("shard_plan")
    ep = _plan_module("extended_plan")
    gate = json.loads((REPO / "ci" / "shard-plan.json").read_text())
    shards = {sh["id"]: sh for sel in gate["selections"].values() for sh in sel["shards"]}
    for line in sp.emit_lines(gate):
        f = line.split("\t")
        assert f[5] == shards[f[0]]["class"] and f[5] in ("light", "docker", "heavy"), f
    ext = json.loads((REPO / "ci" / "extended-plan.json").read_text())
    shards = {sh["id"]: sh for sel in ext["selections"].values() for sh in sel["shards"]}
    for line in ep.emit_lines(ext):
        f = line.split("\t")
        assert f[14] == shards[f[0]]["class"] and f[14] in ("light", "docker", "heavy"), f
    # a heavy shard that needs no docker host keeps its class on the line the Jenkinsfile reads
    unit = next(iter(gate["selections"]["unit"]["shards"]))
    unit["class"] = "heavy"
    line = next(line for line in sp.emit_lines(gate) if line.startswith(unit["id"] + "\t")).split("\t")
    assert line[3] == "false" and line[5] == "heavy"


def test_the_docs_describe_the_checks_and_their_settings():
    doc = (REPO / "docs" / "ci.md").read_text()
    assert "### Node health" in doc
    section = re.split(r"\n#{2,3} ", doc[doc.index("### Node health") + 5:], maxsplit=1)[0]
    for setting in ("NODE_MIN_DISK_GB", "NODE_MIN_MEM_GB", "NODE_DOCKER_TIMEOUT"):
        assert setting in section
    for phrase in ("docker info", "20 s", "10 GB", "2 GB", "one CPU", "75", "light"):
        assert phrase in section, phrase
