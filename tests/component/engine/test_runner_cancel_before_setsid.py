"""A cancel that lands before the child's `setsid()` must never signal the
caller's own process group.

`PiRunner.run` spawns the agent with `start_new_session=True`, which has the
child call `os.setsid()` before its exec. Until that call has run, the
child's process group is the CALLER's own, so the `finally` cleanup's
`os.killpg(os.getpgid(pid), SIGKILL)` would SIGKILL the engine and every
process sharing its group instead of the child.

The window is held open without any timing race: the driver below spawns the
child WITHOUT `start_new_session` (the child therefore stays in the driver's
group for good, exactly the pre-`setsid` state) and cancels the run right
after the spawn. The driver runs in its own throwaway session, with a sentinel
process beside it, so a regression kills only that session and never the
pytest run.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap

from tests.conftest import sigint_default_for_children
from tests.event_wait import settle

DRIVER = textwrap.dedent(
    """
    import asyncio, os, sys
    from pathlib import Path
    from ralphd.engine.runner import PiRunner

    work = Path(sys.argv[1])
    child_script = work / "held-child"
    child_script.write_text("#!%s\\nimport sys, time\\nsys.stdin.read()\\n"
                            "time.sleep(60)\\n" % sys.executable)
    child_script.chmod(0o755)

    # A sentinel in the driver's group: it dies iff that group is signalled.
    import subprocess
    sentinel = subprocess.Popen([sys.executable, "-c",
                                 "import time; time.sleep(60)"],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
    (work / "sentinel.pid").write_text(str(sentinel.pid))

    real = asyncio.create_subprocess_exec
    async def held_before_setsid(*cmd, **kw):
        kw.pop("start_new_session", None)   # the child never leaves our group
        return await real(*cmd, **kw)
    asyncio.create_subprocess_exec = held_before_setsid

    async def go():
        runner = PiRunner(work, pi_bin=str(child_script))
        task = asyncio.ensure_future(runner.run(
            "prompt", work / "output.jsonl", timeout_s=60,
            startup_timeout_s=30))
        while not runner.running:
            await asyncio.sleep(0.01)
        pid = runner._proc.pid
        assert os.getpgid(pid) == os.getpgid(0), "child must be pre-setsid"
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        (work / "child.pid").write_text(str(pid))
        return pid

    pid = asyncio.run(go())
    try:
        os.kill(pid, 0)
        alive = True
    except ProcessLookupError:
        alive = False
    print("driver-survived child-alive=%s" % alive, flush=True)
    """)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A zombie still answers signal 0; read its state.
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def test_cancel_before_setsid_spares_the_callers_group_and_kills_the_child(
        tmp_path):
    driver = tmp_path / "driver.py"
    driver.write_text(DRIVER)
    work = tmp_path / "work"
    work.mkdir()
    with sigint_default_for_children():
        proc = subprocess.Popen(
            [sys.executable, str(driver), str(work)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            start_new_session=True)
    sentinel_pid = None
    try:
        out, _ = proc.communicate(timeout=30)
        settle(0.2)
        sentinel_pid = int((work / "sentinel.pid").read_text())
        group_survived = _alive(sentinel_pid)
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    assert "driver-survived" in out, (
        f"the runner's cleanup signalled the caller's own group (driver "
        f"exit {proc.returncode}): {out[-400:]}")
    assert group_survived, "a process in the caller's group was killed"
    assert "child-alive=False" in out, (
        "the held child was not killed by pid: " + out[-200:])
