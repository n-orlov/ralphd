"""ci/xdist_evidence.py -- a pytest plugin that keeps what a lane's own tools erase about a lost worker.

The gate's shards run `pytest -n N --dist loadfile --max-worker-restart=2 --timeout=120` with pytest-timeout's
`thread` method. Two things are lost on the way, and a failed try's classifier (ci/failure_class.py, docs/ci.md
"Retry") needs both to tell a test that ran past its bound from a node that lost its workers:

* a test past `--timeout` under the `thread` method has its stack dump written to the worker's stdout, which
  xdist's worker discards, and then ends its worker with `os._exit(1)`. The controller sees a worker that went
  down and, for the test it held, a junit crash record: exactly what a worker the kernel killed under the test
  leaves. This plugin wraps pytest-timeout's timer function and appends one record to the worker's own file
  under $RALPHD_CI_EVIDENCE_DIR, with the worker id, the test's node id and the bound, BEFORE the dump and the
  exit.
* a worker that goes down is printed by xdist as `[gwN] node down: ...` and the restart limit as `maximum
  crashed workers reached`, but under `-q` the second is not printed at all, and the first is a free-form line.
  The controller side of this plugin counts every worker that went down against the limit itself.

The plugin is inert unless $RALPHD_CI_EVIDENCE_DIR names a directory (ci/jenkins-tier.sh makes a fresh one
per try, so one try's evidence never mixes with another's). It changes no bound: it reads the timeout and the
restart limit pytest and xdist were given.

What it leaves, as records, every one a JSON object with the keys `v` (1), `kind` and `token` (a random value
this session made up; it is the same in all of a session's records, in the log and in the junit):

    test-timeout   a test ran past its `--timeout` under the thread method: `worker` (`gwN`, or `main` without
                   xdist), `nodeid`, `timeout` (seconds), `pid`
    worker-down    a worker went down: `worker`, `error` (xdist's own first line), `down` (how many workers
                   went down so far), `limit` (`--max-worker-restart`, null for none), `exceeded` (down > limit),
                   `timeouts` (how many test-timeout records that worker left)
    summary        the session's end: `down`, `limit`, `exceeded`, `timeouts` (all workers')

Where they are: each one is one terminal line, the prefix `ralphd-evidence ` and the object, written by the
controller process (not by a test: a test's own output reaches the log only inside its failure section), and
one `<property name="ralphd.evidence" value="<the object>">` of the junit's test suite (the only
place a test cannot write to). A record whose `token` differs from the junit's `ralphd.evidence.session`
property is not this session's. A timeout record is attributed to a worker by the worker's own file, never by
the text of the log. The `summary` record is written by every session that loads the plugin, so no evidence of
a loss is not the same as no plugin.

pytest-timeout and xdist are imported only when present.
"""
from __future__ import annotations

import json
import os
import secrets
import time
from pathlib import Path
from typing import Any

import pytest

ENV_DIR = "RALPHD_CI_EVIDENCE_DIR"
PREFIX = "ralphd-evidence "
PROPERTY = "ralphd.evidence"
SESSION_PROPERTY = "ralphd.evidence.session"
VERSION = 1
WORKER_FILE = "timeout-{worker}-{pid}.jsonl"
ERROR_CHARS = 200


def _append(path: Path, record: dict[str, Any]) -> None:
    """One whole line, appended and flushed to the disk in one write; never raises (evidence must not
    break the test or the exit it protects)."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            os.write(fd, (json.dumps(record, sort_keys=True) + "\n").encode())
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def read_timeouts(directory: Path, worker: str | None = None) -> list[dict[str, Any]]:
    """The test-timeout records the workers left in `directory` (one worker's, or all), oldest first."""
    found: list[dict[str, Any]] = []
    pattern = WORKER_FILE.format(worker=worker or "*", pid="*")
    for path in sorted(directory.glob(pattern)):
        try:
            lines = path.read_text(errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict) and record.get("kind") == "test-timeout":
                found.append(record)
    return sorted(found, key=lambda r: r.get("at", 0))


def _wrap_timeout_timer(directory: Path, worker: str) -> None:
    """Make pytest-timeout's thread-method timer leave its record before it dumps and exits."""
    try:
        import pytest_timeout
    except ImportError:
        return
    original = pytest_timeout.timeout_timer
    if getattr(original, "_ralphd_evidence", False):
        return

    def timeout_timer(item: Any, settings: Any) -> None:
        try:
            if settings.disable_debugger_detection or not pytest_timeout.is_debugging():
                pid = os.getpid()
                _append(directory / WORKER_FILE.format(worker=worker, pid=pid), {
                    "v": VERSION, "kind": "test-timeout", "worker": worker, "pid": pid,
                    "nodeid": item.nodeid, "timeout": settings.timeout, "at": time.time(),
                })
        except Exception:
            pass
        return original(item, settings)

    timeout_timer._ralphd_evidence = True  # type: ignore[attr-defined]
    pytest_timeout.timeout_timer = timeout_timer


class Controller:
    """The controller process's side: what it prints and puts in the junit when workers go down."""

    def __init__(self, config: Any, directory: Path) -> None:
        self.config = config
        self.directory = directory
        self.token = secrets.token_hex(8)
        self.limit = self._limit(config)
        self.down = 0
        self.records: list[dict[str, Any]] = []
        self.timeouts = 0

    @staticmethod
    def _limit(config: Any) -> int | None:
        try:
            from xdist.dsession import get_default_max_worker_restart
            return get_default_max_worker_restart(config)
        except Exception:
            value = config.getoption("maxworkerrestart", None)
            return int(value) if value is not None else None

    def _emit(self, record: dict[str, Any]) -> None:
        record = {"v": VERSION, "token": self.token, **record}
        self.records.append(record)
        reporter = self.config.pluginmanager.get_plugin("terminalreporter")
        if reporter is not None:
            reporter.ensure_newline()
            reporter.write_line("")
            reporter.write_line(PREFIX + json.dumps(record, sort_keys=True))

    def pytest_testnodedown(self, node: Any, error: object) -> None:
        if not error:
            return  # an orderly shutdown, not a loss
        worker = node.gateway.id
        self.down += 1
        left = read_timeouts(self.directory, worker)
        for record in left:
            self._emit({k: v for k, v in record.items() if k != "at"})
        self.timeouts += len(left)
        self._emit({
            "kind": "worker-down", "worker": worker, "error": str(error).splitlines()[0][:ERROR_CHARS] if str(error) else "",
            "down": self.down, "limit": self.limit,
            "exceeded": self.limit is not None and self.down > self.limit, "timeouts": len(left),
        })

    @pytest.hookimpl(tryfirst=True)  # before LogXML writes the junit file
    def pytest_sessionfinish(self, session: Any, exitstatus: object) -> None:
        self._emit({
            "kind": "summary", "down": self.down, "limit": self.limit,
            "exceeded": self.limit is not None and self.down > self.limit, "timeouts": self.timeouts,
        })
        try:
            from _pytest.junitxml import xml_key
            xml = self.config.stash.get(xml_key, None)
        except ImportError:
            xml = None
        if xml is not None:
            xml.add_global_property(SESSION_PROPERTY, self.token)
            for record in self.records:
                xml.add_global_property(PROPERTY, json.dumps(record, sort_keys=True))


def pytest_configure(config: Any) -> None:
    where = os.environ.get(ENV_DIR)
    if not where:
        return
    directory = Path(where)
    directory.mkdir(parents=True, exist_ok=True)
    workerinput = getattr(config, "workerinput", None)
    if workerinput is not None:
        _wrap_timeout_timer(directory, workerinput.get("workerid", "?"))
        return
    _wrap_timeout_timer(directory, "main")
    config.pluginmanager.register(Controller(config, directory), "ralphd-evidence-controller")
