"""The hub's run list and run view name why a run has no endpoint, and do not call its container gone (PRD A.3)."""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
import urllib.request
from contextlib import contextmanager
from pathlib import Path

import pytest

from ralphd.cli import ui_server
from ralphd.cli.endpoint import ENDPOINT_FILE
from ralphd.engine.state import NAMESPACE_FILE
from tests.component.hub.test_cli_ui import _write_dead_run
from tests.docker_boundary import InProcessCtl, fake_docker_installed
from tests.endpoint_seed import refusing_port, seed_endpoint
from tests.engine_listener import listening
from tests.event_wait import wait_bound

RUN = "hubwhy1"
APP_JS = Path(ui_server.__file__).parent / "web" / "app.js"


@pytest.fixture(autouse=True)
def fresh_caches():
    ui_server._drop_run_detail_caches(RUN)
    yield
    ui_server._drop_run_detail_caches(RUN)


def _list_and_view(registry: Path) -> list[tuple]:
    """`(containerGone, endpointReason)` of the run as the run list and as the run view give them."""
    (row,) = ui_server.run_list(registry)
    view = ui_server.run_detail(registry, RUN)
    return [(doc["containerGone"], doc["endpointReason"]) for doc in (row, view)]


def _missing(cdir: Path) -> None:
    (cdir / ENDPOINT_FILE).unlink()


def _invalid(cdir: Path) -> None:
    (cdir / ENDPOINT_FILE).write_text("{")


def _stale(cdir: Path) -> None:
    (cdir / NAMESPACE_FILE).write_text(json.dumps({"labelPrefix": "ralphd", "containerId": "d" * 64}))


@pytest.mark.parametrize("state", ["running", "paused"])
@pytest.mark.parametrize("reason, spoil", [("missing", _missing), ("invalid", _invalid), ("stale", _stale)])
def test_a_run_without_an_endpoint_is_not_called_gone(tmp_path, state, reason, spoil):
    _write_dead_run(tmp_path, RUN, state=state, verdict=None)
    with refusing_port() as port:
        seed_endpoint(tmp_path, RUN, port)
        spoil(tmp_path / "configs" / RUN)

        assert _list_and_view(tmp_path) == [(False, reason)] * 2


def test_an_endpoint_where_nothing_answers_is_a_gone_container(tmp_path):
    _write_dead_run(tmp_path, RUN, state="running", verdict=None)
    with refusing_port() as port:
        seed_endpoint(tmp_path, RUN, port)

        assert _list_and_view(tmp_path) == [(True, None)] * 2


def test_a_finished_run_carries_no_reason(tmp_path):
    _write_dead_run(tmp_path, RUN)

    assert _list_and_view(tmp_path) == [(False, None)] * 2


@contextmanager
def _hub(registry: Path):
    server = ui_server.make_server(registry, "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


def _view_etag(base: str) -> str:
    with urllib.request.urlopen(f"{base}/api/runs/{RUN}", timeout=wait_bound()) as resp:
        return resp.headers["ETag"]


def _files(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def _record_address(monkeypatch, capsys, tmp_path: Path, ctl_home: Path, port: int) -> Path:
    """Run `repair --record-address` with docker scripted for this command only: it answers that the
    run's container is at work and publishes the engine's port at `port`."""
    with monkeypatch.context() as patched, fake_docker_installed(patched, tmp_path) as fake:
        ctl = InProcessCtl(ctl_home, capsys, fake)
        ctl.keep_containers = True
        _write_dead_run(ctl.registry, RUN, state="running", verdict=None)
        fake.add_container(f"ralphd-{RUN}", labels={"ralphd.run": RUN},
                           binds=[f"{ctl.registry / 'runs' / RUN}:/run/ralphd"])
        inspection = fake.inspection

        def published(container):
            doc = inspection(container)
            doc["HostConfig"]["NetworkMode"] = "bridge"
            doc["Config"]["Env"] = []
            doc["NetworkSettings"] = {"Ports": {"7777/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(port)}]}}
            return doc

        patched.setattr(fake, "inspection", published)
        before = _files(ctl.registry / "runs")
        seen_before = _list_and_view(ctl.registry)
        with _hub(ctl.registry) as base:
            etag = _view_etag(base)
            res = ctl.run("repair", RUN, "--record-address")
            assert res.returncode == 0, res.stderr
            assert _view_etag(base) != etag
        assert _files(ctl.registry / "runs") == before
        assert seen_before == [(False, "missing")] * 2
        assert [call[0] for call in fake.calls] == ["inspect"]
    return ctl.registry


@pytest.mark.parametrize("answers", [True, False], ids=["the engine answers", "nothing answers"])
def test_list_and_view_agree_before_and_after_the_address_is_recorded(tmp_path, monkeypatch, capsys, answers):
    home = tmp_path / "ctl"
    home.mkdir()
    with listening(RUN) as engine, refusing_port() as closed:
        registry = _record_address(monkeypatch, capsys, tmp_path, home, engine.port if answers else closed)
        # no docker client from here on
        monkeypatch.setenv("PATH", str(tmp_path / "empty"))
        monkeypatch.setenv("RALPHD_DOCKER", str(tmp_path / "no-docker"))

        assert _list_and_view(registry) == [(not answers, None)] * 2


_NODE_RENDER = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[1], 'utf8');
function grab(name) {
  const start = src.indexOf('function ' + name + '(');
  if (start < 0) throw Error('missing function ' + name);
  return src.slice(start, src.indexOf('\n}\n', start) + 3);
}
const h = (tag, attrs, children) => ({ attrs: attrs || {}, children: children || [] });
const pill = () => h('span');
const stateMarkerSpans = () => [];
eval(grab('runRowStateChildren') + grab('renderContainerGone') + grab('renderEndpointReason'));
function walk(node, out) {
  if (typeof node === 'string') { out.text += node; return out; }
  if (node.attrs.class) out.classes.push(node.attrs.class);
  for (const c of node.children) walk(c, out);
  return out;
}
const doc = JSON.parse(process.argv[2]);
const card = h('div');
card.classList = { add: (c) => card.added = c };
card.appendChild = (c) => card.children.push(c);
renderContainerGone(card, doc.view);
console.log(JSON.stringify({
  row: walk(h('td', {}, runRowStateChildren(doc.row)), { text: '', classes: [] }),
  view: walk(card, { text: '', classes: [] }),
  card: card.added || null,
}));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_the_web_page_shows_the_reason_where_the_gone_marker_would_be(tmp_path):
    _write_dead_run(tmp_path, RUN, state="running", verdict=None)
    (row,) = ui_server.run_list(tmp_path)
    view = ui_server.run_detail(tmp_path, RUN)

    result = subprocess.run(["node", "-e", _NODE_RENDER, str(APP_JS), json.dumps({"row": row, "view": view})],
                            capture_output=True, text=True, timeout=wait_bound())
    assert result.returncode == 0, result.stderr
    shown = json.loads(result.stdout)

    assert shown["row"]["classes"] == ["endpoint-reason-marker"]
    assert "endpoint record missing" in shown["row"]["text"]
    assert shown["view"]["classes"] == ["endpoint-reason"]
    assert shown["card"] == "warning"
    assert "endpoint record is missing" in shown["view"]["text"]
    assert f"ralphctl repair {RUN} --record-address" in shown["view"]["text"]
