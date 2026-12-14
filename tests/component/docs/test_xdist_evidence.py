"""ci/xdist_evidence.py (docs/ci.md "Retry"): the plugin's own rules, with a fake pytest config, a fake
xdist node and a fake terminal. tests/e2e/test_xdist_evidence_session.py runs it in real quiet xdist sessions.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[3]


def _load():
    spec = importlib.util.spec_from_file_location("xdist_evidence", REPO / "ci" / "xdist_evidence.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["xdist_evidence"] = module
    spec.loader.exec_module(module)
    return module


ev = _load()


class Terminal:
    def __init__(self):
        self.lines: list[str] = []

    def ensure_newline(self):
        pass

    def write_line(self, line):
        self.lines.append(line)

    def records(self):
        return [json.loads(x[len(ev.PREFIX):]) for x in self.lines if x.startswith(ev.PREFIX)]


class Plugins:
    def __init__(self, terminal):
        self.terminal, self.registered = terminal, []

    def get_plugin(self, name):
        return self.terminal if name == "terminalreporter" else None

    def register(self, plugin, name=None):
        self.registered.append(name)


class Xml:
    def __init__(self):
        self.props: list[tuple[str, str]] = []

    def add_global_property(self, name, value):
        self.props.append((name, value))


class Config:
    def __init__(self, limit, terminal=None, xml=None, workerinput=None):
        from _pytest.junitxml import xml_key
        self.pluginmanager = Plugins(terminal or Terminal())
        self.stash = {xml_key: xml} if xml is not None else {}
        self._limit = limit
        if workerinput is not None:
            self.workerinput = workerinput

    def getoption(self, name, default=None):
        return self._limit if name == "maxworkerrestart" else default


def _controller(tmp_path, limit, monkeypatch, xml=None):
    monkeypatch.setattr(ev.Controller, "_limit", staticmethod(lambda config: config._limit))
    config = Config(limit, xml=xml)
    return ev.Controller(config, tmp_path), config.pluginmanager.terminal


def _down(controller, worker, error="Not properly terminated"):
    controller.pytest_testnodedown(SimpleNamespace(gateway=SimpleNamespace(id=worker)), error)


# restart limit -> workers lost -> which of them were over the limit
LIMITS = [
    (2, 3, [False, False, True]),
    (2, 2, [False, False]),
    (0, 1, [True]),
    (None, 5, [False] * 5),
]


@pytest.mark.parametrize(("limit", "lost", "exceeded"), LIMITS)
def test_a_worker_lost_past_the_restart_limit_is_counted_by_the_plugin_itself(tmp_path, monkeypatch, limit, lost, exceeded):
    controller, terminal = _controller(tmp_path, limit, monkeypatch)
    for n in range(lost):
        _down(controller, f"gw{n}")
    _down(controller, "gw9", error=None)  # an orderly shutdown is no loss
    downs = [r for r in terminal.records() if r["kind"] == "worker-down"]
    assert [r["exceeded"] for r in downs] == exceeded
    assert [r["down"] for r in downs] == list(range(1, lost + 1))
    assert all(r["limit"] == limit for r in downs)


def test_a_timeout_record_is_attributed_to_its_own_worker_only(tmp_path, monkeypatch):
    (tmp_path / "timeout-gw1-11.jsonl").write_text(
        json.dumps({"kind": "test-timeout", "worker": "gw1", "nodeid": "t.py::a", "timeout": 1.0, "at": 2}) + "\n"
        + "not json at all\n" + json.dumps({"kind": "other", "worker": "gw1"}) + "\n")
    (tmp_path / "timeout-gw2-12.jsonl").write_text(
        json.dumps({"kind": "test-timeout", "worker": "gw2", "nodeid": "t.py::b", "timeout": 1.0, "at": 1}) + "\n")
    assert [r["nodeid"] for r in ev.read_timeouts(tmp_path)] == ["t.py::b", "t.py::a"]
    assert [r["nodeid"] for r in ev.read_timeouts(tmp_path, "gw1")] == ["t.py::a"]
    controller, terminal = _controller(tmp_path, 2, monkeypatch)
    _down(controller, "gw1")
    _down(controller, "gw3")
    by_worker = {r["worker"]: r["timeouts"] for r in terminal.records() if r["kind"] == "worker-down"}
    assert by_worker == {"gw1": 1, "gw3": 0}
    assert [r["nodeid"] for r in terminal.records() if r["kind"] == "test-timeout"] == ["t.py::a"]


def test_the_summary_and_every_record_reach_the_junit_under_one_token(tmp_path, monkeypatch):
    xml = Xml()
    controller, terminal = _controller(tmp_path, 2, monkeypatch, xml=xml)
    _down(controller, "gw0")
    controller.pytest_sessionfinish(None, 1)
    names = [n for n, _ in xml.props]
    assert names[0] == ev.SESSION_PROPERTY and set(names[1:]) == {ev.PROPERTY}
    records = [json.loads(v) for n, v in xml.props if n == ev.PROPERTY]
    assert [r["kind"] for r in records] == ["worker-down", "summary"]
    assert {r["token"] for r in records} == {xml.props[0][1]}
    assert records == terminal.records()


def test_the_timer_wrapper_writes_its_record_before_the_hard_exit_runs(tmp_path, monkeypatch):
    import pytest_timeout
    order: list[str] = []

    def hard_exit(item, settings):
        order.append("exit")
        assert len(ev.read_timeouts(tmp_path, "gw4")) == 1  # the record is on disk when the worker would go

    monkeypatch.setattr(pytest_timeout, "timeout_timer", hard_exit)
    ev._wrap_timeout_timer(tmp_path, "gw4")
    wrapped = pytest_timeout.timeout_timer
    ev._wrap_timeout_timer(tmp_path, "gw4")
    assert pytest_timeout.timeout_timer is wrapped  # wrapping twice wraps once
    wrapped(SimpleNamespace(nodeid="t.py::slow"), SimpleNamespace(timeout=1.0, disable_debugger_detection=True))
    assert order == ["exit"]
    [record] = ev.read_timeouts(tmp_path, "gw4")
    assert (record["worker"], record["nodeid"], record["timeout"]) == ("gw4", "t.py::slow", 1.0)


def test_without_the_directory_the_plugin_does_nothing(tmp_path, monkeypatch):
    wrapped: list[str] = []
    monkeypatch.setattr(ev, "_wrap_timeout_timer", lambda directory, worker: wrapped.append(worker))
    monkeypatch.delenv(ev.ENV_DIR, raising=False)
    config = Config(2)
    ev.pytest_configure(config)
    assert (config.pluginmanager.registered, wrapped) == ([], [])
    monkeypatch.setenv(ev.ENV_DIR, str(tmp_path / "ev"))
    ev.pytest_configure(config)
    assert (config.pluginmanager.registered, wrapped) == (["ralphd-evidence-controller"], ["main"])
    worker = Config(2, workerinput={"workerid": "gw0"})
    ev.pytest_configure(worker)
    assert worker.pluginmanager.registered == []  # a worker only records its own timeouts
    assert wrapped == ["main", "gw0"]
