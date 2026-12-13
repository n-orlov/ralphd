"""`ralphctl ui` as a real process, for the tests whose subject needs one.

`UiServer` launches the real `ralphctl ui` executable over a temp registry (via `RALPHD_REGISTRY`) and reads
the bound port back from its startup line; the `ui` fixture hands a test a factory of them and stops each one
at teardown. The e2e browser tests drive the hub through it, and the component modules that import it from
`tests/component/hub/test_cli_ui.py` (which re-exports both names) still do. It is not a test module, so the
ratchet scans do not read it: its waits go through the event-wait adapter (`tests/event_wait.py`), scaled by
`RALPHD_TEST_WAIT_SCALE`. A test whose subject is a payload or a proxied route serves the
hub in process instead (`tests/conftest.py`'s `hub_in_process`, or `tests/hub_inprocess.py`'s `hub_ui` for the
`ralphctl ui` command itself).
"""

from __future__ import annotations

import json
import os
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from tests.conftest import RALPHCTL
from tests.event_wait import scaled, wait_for_event


class UiServer:
    # The test never draws a port: `ralphctl ui` without `--port` picks its
    # own and prints it in its startup line, and this fixture reads the bound
    # port back from that line. The product's own pick can still lose the
    # probe-then-bind race under a loaded `-n 8` run (OSError EADDRINUSE,
    # which `cmd_ui` lets propagate as an uncaught traceback), so
    # `wait_ready` below detects that specific early exit and relaunches
    # instead of handing a lost race to the caller.
    _MAX_BIND_RETRIES = 5

    def __init__(self, registry: Path, env: dict | None = None,
                 bind: str = "127.0.0.1", extra_args: tuple[str, ...] = ()):
        self.registry = registry
        self._env_extra = env
        self._bind = bind
        self._extra_args = extra_args
        self._bind_retries = 0
        self._launch()

    def _launch(self):
        self.port = None
        self.startup_line = ""
        env = {**os.environ, "RALPHD_REGISTRY": str(self.registry),
               **(self._env_extra or {})}
        self.proc = subprocess.Popen(
            [str(RALPHCTL), "ui", "--bind", self._bind, *self._extra_args],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self._read_startup_line()
        # A non-loopback bind (e.g. 0.0.0.0) still accepts loopback
        # connections, so tests always talk to the server over 127.0.0.1
        # regardless of what was requested on --bind.
        self.base = f"http://127.0.0.1:{self.port}"

    def _read_startup_line(self, timeout: float = 60):
        """Read the hub's `serving hub at http://<bind>:<port>` line, which
        names the bound port. Output read before it (an early crash's
        traceback) is kept in `_early_out` for `wait_ready`."""
        import re
        import select
        self._early_out = ""

        def read_one():
            ready, _, _ = select.select([self.proc.stdout], [], [], 0.5)
            if not ready:
                return None
            line = self.proc.stdout.readline()
            if not line:
                return True  # EOF: the process is gone, `wait_ready` reports it
            m = re.search(r"serving hub at http://[^:\s]+:(\d+)", line)
            if m:
                self.port = int(m.group(1))
                self.startup_line = line
                return True
            self._early_out += line
            return None

        try:
            wait_for_event(read_one, what="the hub's startup line", bound=scaled(timeout), interval=0)
        except TimeoutError:
            pass  # no line in time: `wait_ready` reports it

    def wait_ready(self, timeout=60):
        def up():
            if self.port is None:
                try:
                    self.proc.wait(timeout=scaled(10))
                except subprocess.TimeoutExpired:
                    raise TimeoutError("ralphctl ui never printed its port")
            if self.proc.poll() is not None:
                out = self._early_out + (
                    self.proc.stdout.read() if self.proc.stdout else "")
                if ("Address already in use" in out
                        and self._bind_retries < self._MAX_BIND_RETRIES):
                    # Lost the probe-then-bind race after all: relaunch (the
                    # server picks a fresh port) rather than fail the test on
                    # a known, documented residual window.
                    self._bind_retries += 1
                    self._launch()
                    return None
                raise RuntimeError(f"ralphctl ui exited early: {out}")
            try:
                with urllib.request.urlopen(f"{self.base}/api/runs", timeout=scaled(2)):
                    return True
            except (urllib.error.URLError, ConnectionError, TimeoutError):
                return None

        try:
            wait_for_event(up, what="ralphctl ui coming up", bound=scaled(timeout), interval=0.2)
        except TimeoutError as e:
            if "never printed its port" in str(e):
                raise
            raise TimeoutError("ralphctl ui never came up") from e

    def get(self, path: str) -> tuple[int, dict]:
        try:
            with urllib.request.urlopen(f"{self.base}{path}", timeout=scaled(5)) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def post(self, path: str, body: dict) -> tuple[int, dict]:
        data = json.dumps(body).encode()
        req = urllib.request.Request(f"{self.base}{path}", method="POST", data=data)
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=scaled(5)) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def delete(self, path: str) -> tuple[int, dict]:
        """Task 030 (#19): the hub's DELETE endpoint."""
        req = urllib.request.Request(f"{self.base}{path}", method="DELETE")
        try:
            with urllib.request.urlopen(req, timeout=scaled(30)) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=scaled(10))
            except subprocess.TimeoutExpired:
                self.proc.kill()


@pytest.fixture
def ui(tmp_path):
    servers = []

    def make(registry, env: dict | None = None, bind: str = "127.0.0.1",
             extra_args: tuple[str, ...] = ()):
        s = UiServer(registry, env=env, bind=bind, extra_args=extra_args)
        servers.append(s)
        try:
            s.wait_ready()
        except Exception:
            s.stop()
            raise
        return s

    yield make
    for s in servers:
        s.stop()
