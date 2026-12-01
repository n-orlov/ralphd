"""L2 W1/W5: the worker-side launch of a real ``ralphd-engine`` (the worker image carries it as
``l2control/l2engine.py``). Mirrors tests/conftest.py::LiveRun's contract:
job.yaml + prd.md in a config dir, RALPHD_RUN_DIR/CONFIG_DIR/WORKSPACE_DIR/PORT, the agent (here
mockagent as ``pi``) first on PATH."""
from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import time

ENGINE = os.environ.get("L2_ENGINE_BIN", "ralphd-engine")
AGENT_BIN = os.environ.get("L2_AGENT_BIN_DIR", "/opt/mockagent/bin")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def launch(worker, job, msg: dict, env: dict) -> subprocess.Popen:
    spec = msg["engine"]
    state = worker.args.state_dir
    run_id = job.run_id
    ws = os.path.join(state, "ws", run_id)
    cfg = os.path.join(state, "configs", run_id)
    # An install variant that tests a populated $HOME (pip --user) runs the engine under that home.
    home = os.environ.get("L2_ENGINE_HOME") or os.path.join(state, "home", run_id)
    for d in (cfg, home):
        os.makedirs(d, exist_ok=True)
    t0 = time.monotonic()
    log = open(os.path.join(job.run_dir, "engine.log"), "ab")
    if spec.get("repo") and not os.path.isdir(os.path.join(ws, ".git")):
        subprocess.run(["git", "clone", "-q", spec["repo"], ws], check=True, timeout=60,
                       stdout=log, stderr=log)
    else:
        os.makedirs(ws, exist_ok=True)
    clone_s = time.monotonic() - t0
    job_doc = {"run_id": run_id, **(spec.get("job") or {})}
    with open(os.path.join(cfg, "job.yaml"), "w") as fh:
        fh.write("".join(f"{k}: {json.dumps(v)}\n" for k, v in job_doc.items()))
    with open(os.path.join(cfg, "prd.md"), "w") as fh:
        fh.write(spec.get("prd") or "# L2 scenario PRD\n\nDo the thing.\n")
    port = _free_port()
    child = {k: v for k, v in env.items() if not k.startswith(("RALPHD_", "STUB_"))}
    child.update({
        "PATH": ":".join([AGENT_BIN, os.path.dirname(ENGINE) or "", child.get("PATH", "")]),
        "HOME": home,
        "RALPHD_RUN_DIR": job.run_dir,
        "RALPHD_CONFIG_DIR": cfg,
        "RALPHD_WORKSPACE_DIR": ws,
        "RALPHD_PORT": str(port),
        "GIT_AUTHOR_NAME": "mockagent", "GIT_AUTHOR_EMAIL": "mockagent@l2.invalid",
        "GIT_COMMITTER_NAME": "mockagent", "GIT_COMMITTER_EMAIL": "mockagent@l2.invalid",
    })
    if spec.get("scenario"):
        path = os.path.join(cfg, "scenario.yaml")
        with open(path, "w") as fh:
            fh.write(spec["scenario"])
        child["MOCKAGENT_SCENARIO"] = path
    child.update(spec.get("env") or {})
    with open(os.path.join(job.run_dir, "engine.json"), "w") as fh:
        json.dump({"port": port, "clone_s": round(clone_s, 4), "launched_at": time.time(),
                   "engine_bin": ENGINE, "home": home,
                   "variant": os.environ.get("L2_VARIANT", "")}, fh)
    return subprocess.Popen([ENGINE], env=child, cwd=ws, stdout=log, stderr=log,
                            start_new_session=True)


def _descendants(pid: int) -> list[int]:
    children: dict[int, list[int]] = {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat") as fh:
                ppid = int(fh.read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        children.setdefault(ppid, []).append(int(name))
    out, todo = [], [pid]
    while todo:
        p = todo.pop()
        for c in children.get(p, []):
            out.append(c)
            todo.append(c)
    return out


def deadline_kill(job) -> dict:
    """SIGKILL the engine and everything under it (descendants first collected, then killed, so a
    child re-parented mid-walk is still named)."""
    if job.proc is None or job.proc.poll() is not None:
        job.deadline_killed = True
        return {"ok": True, "killed": 0, "already_exited": True}
    victims = _descendants(job.proc.pid) + [job.proc.pid]
    for p in victims:
        try:
            os.kill(p, signal.SIGKILL)
        except ProcessLookupError:
            pass
    job.deadline_killed = True
    try:
        job.proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    return {"ok": True, "killed": len(victims)}
