"""The hub's own reads in a run directory follow no link (PRD B.1, B.3).

A linked file, or iteration directory, of a run answers as an absent one does, and
a run id that is `..` is no run. The shared readers the hub calls are in
`test_hub_shared_reader_links.py`.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

import pytest

from ralphd.cli import ui_server
from tests.event_wait import wait_bound
from tests.linked_log_run import outside_opens
from tests.linked_reader_run import MARKER, RUN, link_outside, seed

#: below /api/runs: the run list, the run view and the PRD, steering and iteration routes
ROUTES = ("", f"/{RUN}", f"/{RUN}/prd", f"/{RUN}/steering",
          f"/{RUN}/iterations/1", f"/{RUN}/iterations/1?log=0")


@pytest.fixture
def seeded(tmp_path):
    registry = tmp_path / "registry"
    run_dir = seed(registry)
    # prd.md is the PRD of a run that holds no composite one
    (run_dir / "composite-prd.md").unlink()
    return registry, run_dir


@pytest.fixture
def ask(hub_ui, seeded, capsys):
    server = hub_ui(seeded[0])

    def call(path: str, method: str = "GET") -> tuple[int, str, str | None]:
        ui_server._drop_run_detail_caches(RUN)
        request = urllib.request.Request(f"{server.base}/api/runs{path}", method=method,
                                         data=b"{}" if method == "POST" else None)
        try:
            with urllib.request.urlopen(request, timeout=wait_bound()) as answer:
                status, body, etag = answer.status, answer.read(), answer.headers.get("ETag")
        except urllib.error.HTTPError as error:
            status, body, etag = error.code, error.read(), None
        assert status < 500, (path, status, body)
        assert "Traceback" not in capsys.readouterr().err, path
        return status, body.decode(), etag

    return call


def _timeless(value):
    """An answer without what depends on the time it was made."""
    if isinstance(value, dict):
        return {k: _timeless(v) for k, v in value.items() if k not in ("timing", "timingLines")}
    if isinstance(value, list):
        return [_timeless(v) for v in value]
    return value


def _answers(ask) -> dict:
    out = {}
    for route in ROUTES:
        status, body, _etag = ask(route)
        assert MARKER not in body, (route, body)
        out[route] = status, _timeless(json.loads(body))
    return out


@pytest.mark.parametrize("name", ["status.json", "prd.md", "steering/001-note.md",
                                  "iterations/0001/meta.json", "iterations/0001"])
def test_a_link_answers_as_an_absent_file_does(tmp_path, seeded, ask, name):
    run_dir = seeded[1]
    link_outside(tmp_path, run_dir, name)

    linked = _answers(ask)

    path = run_dir / name
    path.unlink()
    assert linked == _answers(ask)


@pytest.mark.parametrize("name", ["status.json", "tasks.json", "events.jsonl",
                                  "iterations/0001/meta.json", "iterations/0001/output.jsonl"])
def test_the_tags_of_a_view_do_not_move_with_what_a_link_leads_to(tmp_path, seeded, ask, name):
    run_dir = seeded[1]
    (run_dir / "iterations" / "0001" / "output.jsonl").write_text("")
    link_outside(tmp_path, run_dir, name, "{}\n")
    routes = (f"/{RUN}", f"/{RUN}/logs")
    before = [ask(route)[2] for route in routes]
    assert all(before)

    (tmp_path / "outside" / name).write_text("{}\n" * 9)
    later = (tmp_path / "outside" / name).stat().st_mtime + 1000
    os.utime(tmp_path / "outside" / name, (later, later))

    assert [ask(route)[2] for route in routes] == before


#: every route below /api/runs/<id>
GET_ROUTES = ("", "/logs", "/prd", "/steering", "/documents", "/documents/notes",
              "/artifacts-raw/a", "/artifacts-download/a", "/artifacts-summary",
              "/artifacts", "/router", "/approaches", "/approaches/1", "/fault", "/cost",
              "/iterations/1")
POST_ROUTES = ("/steer", "/retry", "/tasks/001/undefer", "/unpause", "/rule", "/answer")


@pytest.mark.parametrize("run_id", ["..", "%2e%2e", "%2E%2E", ".%2e", ".", "%2e%2e%2fregistry"])
def test_a_run_id_that_leaves_the_runs_directory_is_an_unknown_run(seeded, ask, monkeypatch,
                                                                   run_id):
    registry = seeded[0]
    # what a run directory named `..` would hold: the registry's own files
    for name in ("status.json", "prd.md", "notes.md", "events.jsonl"):
        (registry / name).write_text(json.dumps({"state": MARKER}) + "\n")
    opened = outside_opens(monkeypatch, registry)

    asked = [("GET", route) for route in GET_ROUTES]
    asked += [("POST", route) for route in POST_ROUTES]
    for method, route in asked:
        status, body, _etag = ask(f"/{run_id}{route}", method)

        assert status == 404 and MARKER not in body, (method, route, status, body)
        assert json.loads(body) == {"error": f"run {run_id} not found"}, (method, route)
    status, body, _etag = ask(f"/{run_id}", "DELETE")
    assert status == 404 and "not found" in json.loads(body)["error"], (status, body)

    assert opened == []
