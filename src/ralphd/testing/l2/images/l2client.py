"""l2client: runs inside the `cli` container; the only path scenario traffic takes to the controller.

  l2client.py wait-workers N            until N workers are online (prints /workers)
  l2client.py labels WORKER [--add L]... [--remove L]...
  l2client.py submit --deadline S < spec.json
      POST /jobs, follow the job until a terminal state; at the deadline send an `abort` command
      (the worker SIGKILLs the engine tree) and report kind=timeout. Prints one JSON line.
  l2client.py job ID                    GET /jobs/ID
  l2client.py get PATH                  GET PATH on the controller (status code + body as JSON)

L2_CONTROLLER names the route a command goes through (a scenario's own fault-proxy route, or the
controller). A transport failure, which a fault on that route causes, prints one JSON line
``{"fault": true, "error": ...}`` and exits 3. On the direct controller route (a scenario without a
fault route, which never sets L2_FAULT_ROUTE) nothing injects a failure, so a read timeout on one
poll of a job only means a slow answer: `submit` counts it as a missed poll and keeps following
until the job is terminal or its own deadline logic ends it.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

import httpx

BASE = os.environ.get("L2_CONTROLLER", "http://controller:8000")
FAULT_ROUTE = bool(os.environ.get("L2_FAULT_ROUTE"))   # set by a scenario that has a fault route
TERMINAL = ("succeeded", "completed", "failed", "aborted")


def client() -> httpx.Client:
    return httpx.Client(base_url=BASE, timeout=10.0)


def wait_workers(n: int, timeout: float = 60.0) -> int:
    t0 = time.monotonic()
    first_ok = None
    last = "no reply"
    with client() as c:
        while time.monotonic() - t0 < timeout:
            try:
                r = c.get("/workers")
                last = f"HTTP {r.status_code}, {len(r.content)} bytes: {r.text[:200]!r}"
                w = r.json()
                if first_ok is None:
                    first_ok = time.monotonic() - t0
                if len(w.get("online", [])) >= n:
                    print(json.dumps({**w, "controller_ok_s": round(first_ok, 3),
                                      "waited_s": round(time.monotonic() - t0, 3)}))
                    return 0
                last = f"{len(w.get('online', []))} online: {w.get('online')}"
            except (httpx.HTTPError, ValueError) as exc:
                # A controller that is still starting answers with a transport error or with a
                # body that is not JSON yet (ValueError): both mean "not up", never a failure.
                if not isinstance(exc, ValueError):
                    last = f"{type(exc).__name__}: {exc}"
            time.sleep(0.1)
    msg = {"error": f"fewer than {n} workers online after {timeout}s", "last_seen": last}
    print(json.dumps(msg))
    print(json.dumps(msg), file=sys.stderr)   # the exec failure shows stderr only
    return 1


def labels(worker: str, add: list[str], remove: list[str]) -> int:
    with client() as c:
        r = c.post(f"/workers/{worker}/labels", json={"add": add, "remove": remove})
        print(r.text)
        return 0 if r.status_code == 200 else 1


def submit(spec: dict, deadline: float, poll: float = 0.2) -> int:
    job_id = spec["job_id"]
    out = {"job_id": job_id, "t_submit": time.time()}
    t0 = time.monotonic()
    with client() as c:
        r = c.post("/jobs", json=spec)
        r.raise_for_status()
        state, assigned_at, j = None, None, r.json()
        timed_out = False
        while True:
            try:
                j = c.get(f"/jobs/{job_id}").json()
            except httpx.ReadTimeout:
                if FAULT_ROUTE:
                    raise
                pass   # one missed poll on the direct route: the last answer we had stands
            else:
                state = j["state"]
            if assigned_at is None and j.get("worker_id"):
                assigned_at = time.monotonic() - t0
            if state in TERMINAL:
                break
            if not timed_out and time.monotonic() - t0 >= deadline:
                timed_out = True
                out["deadline_at_s"] = round(time.monotonic() - t0, 3)
                try:
                    c.post(f"/jobs/{job_id}/commands",
                           json={"id": f"deadline-{job_id}", "type": "abort", "epoch": j["epoch"]})
                except httpx.ReadTimeout:
                    if FAULT_ROUTE:
                        raise   # the stop at deadline + 30 still bounds the wait
            if timed_out and time.monotonic() - t0 >= deadline + 30:
                out["stuck_after_abort"] = True
                break
            time.sleep(poll)
        out.update({
            "state": state, "reason": j.get("reason"), "worker_id": j.get("worker_id"),
            "events": j.get("events"), "kind": "timeout" if timed_out else state,
            "assign_s": round(assigned_at, 3) if assigned_at is not None else None,
            "duration_s": round(time.monotonic() - t0, 3),
        })
        try:
            evs = c.get(f"/runs/{spec['run_id']}/events").json()
            out["event_types_tail"] = [e.get("data", {}).get("type") for e in evs[-4:]]
        except (httpx.HTTPError, ValueError):
            pass
    print(json.dumps(out))
    return 0


FAULT_EXIT = 3


def main() -> int:
    try:
        return run()
    except httpx.HTTPError as exc:
        print(json.dumps({"fault": True, "error": f"{type(exc).__name__}: {exc}"}))
        return FAULT_EXIT


def run() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("wait-workers")
    w.add_argument("n", type=int)
    w.add_argument("--timeout", type=float, default=60.0)
    lb = sub.add_parser("labels")
    lb.add_argument("worker")
    lb.add_argument("--add", action="append", default=[])
    lb.add_argument("--remove", action="append", default=[])
    s = sub.add_parser("submit")
    s.add_argument("--deadline", type=float, default=60.0)
    jb = sub.add_parser("job")
    jb.add_argument("job_id")
    g = sub.add_parser("get")
    g.add_argument("path")
    a = ap.parse_args()
    if a.cmd == "get":
        with client() as c:
            r = c.get(a.path)
            try:
                body = r.json()
            except ValueError:
                body = r.text
            print(json.dumps({"status": r.status_code, "body": body}))
            return 0
    if a.cmd == "wait-workers":
        return wait_workers(a.n, a.timeout)
    if a.cmd == "labels":
        return labels(a.worker, a.add, a.remove)
    if a.cmd == "submit":
        return submit(json.load(sys.stdin), a.deadline)
    with client() as c:
        print(c.get(f"/jobs/{a.job_id}").text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
