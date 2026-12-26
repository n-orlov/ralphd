"""The hub's artifact routes follow no link below the run directory (PRD B.1, B.3).

The listing names a link and marks it, with no size and no target; the file routes
(text view, raw bytes, download) answer as for a file that does not exist and say
that it is a link. The copy a link leads to holds `MARKER`, which may reach no
answer. A backslash in a name is a character like any other.
"""

from __future__ import annotations

import json
import shutil
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote

import pytest

from ralphd.engine import state
from tests.event_wait import wait_bound

RUN = "linked1"
MARKER = "OUTSIDE-MARKER-7d21"
PNG = b"\x89PNG\r\n\x1a\n"

# the path below the run directory that becomes a link -> what the flat listing shows then
PLACES = {
    "file": ("artifacts/reflection/report.md",
             {"reflection/report.md": True, "reflection/shot.png": False, "top.txt": False}),
    "subdirectory": ("artifacts/reflection", {"reflection": True, "top.txt": False}),
    "artifacts": ("artifacts", {}),
}


@pytest.fixture
def seeded(tmp_path):
    registry = tmp_path / "registry"
    run_dir = registry / "runs" / RUN
    (run_dir / "artifacts" / "reflection").mkdir(parents=True)
    (run_dir / "status.json").write_text(json.dumps({"runId": RUN, "state": "succeeded"}))
    (run_dir / "artifacts" / "reflection" / "report.md").write_text("inside\n")
    (run_dir / "artifacts" / "reflection" / "shot.png").write_bytes(PNG + b"inside")
    (run_dir / "artifacts" / "top.txt").write_text("top\n")
    return registry, run_dir


def link_outside(tmp_path: Path, run_dir: Path, name: str) -> None:
    """Replace `run_dir/name` with a link to a copy of it elsewhere, whose files hold the marker."""
    path, copy = run_dir / name, tmp_path / "outside" / name
    copy.parent.mkdir(parents=True, exist_ok=True)
    if path.is_dir():
        shutil.copytree(path, copy)
        for file in (p for p in copy.rglob("*") if p.is_file()):
            file.write_bytes(PNG + MARKER.encode())
        (copy / f"{MARKER}.txt").write_text(MARKER)
        shutil.rmtree(path)
    else:
        copy.write_bytes(PNG + MARKER.encode())
        path.unlink()
    path.symlink_to(copy)


def fetch(server, path: str) -> tuple[int, dict, bytes]:
    try:
        with urllib.request.urlopen(f"{server.base}/api/runs/{RUN}{path}", timeout=wait_bound()) as answer:
            return answer.status, dict(answer.headers), answer.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers), error.read()


def fetch_json(server, path: str) -> dict:
    code, _headers, body = fetch(server, path)
    assert code == 200, (path, code, body)
    assert MARKER.encode() not in body, path
    return json.loads(body)


@pytest.mark.parametrize("place", sorted(PLACES))
def test_listing_names_a_link_without_size_or_target(tmp_path, seeded, hub_ui, place):
    registry, run_dir = seeded
    name, listed = PLACES[place]
    link_outside(tmp_path, run_dir, name)
    server = hub_ui(registry)

    page = fetch_json(server, "/artifacts")

    entries = {e["path"]: e for e in page["entries"]}
    assert {path: e["kind"] == "link" for path, e in entries.items()} == listed
    for path, is_link in listed.items():
        if is_link:
            entry = entries[path]
            assert entry["size"] is None and entry["mtime"] is None
            assert entry["sizeDisplay"] == "(link)"
            assert str(tmp_path / "outside") not in json.dumps(entry)
    one_level = fetch_json(server, "/artifacts?top=1")["entries"]
    assert [e["kind"] for e in one_level if e["path"] == "reflection"] == {
        "file": ["dir"], "subdirectory": ["link"], "artifacts": []}[place]
    assert fetch_json(server, "/artifacts?dir=reflection")["total"] == (2 if place == "file" else 0)


@pytest.mark.parametrize("place", sorted(PLACES))
def test_file_routes_answer_as_for_a_missing_file_and_say_it_is_a_link(tmp_path, seeded, hub_ui, place):
    registry, run_dir = seeded
    link_outside(tmp_path, run_dir, PLACES[place][0])
    server = hub_ui(registry)

    view = fetch_json(server, "/artifacts/reflection/report.md")
    assert view["exists"] is False and view["kind"] == "link" and view["bytes"] is None
    assert "content" not in view and state.ARTIFACT_LINK in view["text"]

    code, headers, body = fetch(server, "/artifacts-raw/reflection/report.md")
    assert code == 200 and headers["Content-Type"].startswith("text/plain")
    assert body == state.ARTIFACT_LINK.encode()

    code, _headers, body = fetch(server, "/artifacts-download/reflection/report.md")
    assert code == 404 and state.ARTIFACT_LINK.encode() in body and MARKER.encode() not in body

    code, _headers, body = fetch(server, "/artifacts-download/never-written")
    assert code == 404 and (b"link" in body) == (place == "artifacts")


@pytest.mark.parametrize("place", sorted(PLACES))
def test_summary_counts_and_links_only_what_is_inside(tmp_path, seeded, hub_ui, place):
    registry, run_dir = seeded
    link_outside(tmp_path, run_dir, PLACES[place][0])

    summary = fetch_json(hub_ui(registry), "/artifacts-summary")

    assert summary["count"] == {"file": 2, "subdirectory": 1, "artifacts": 0}[place]
    assert summary["aliases"] == []


def test_a_name_with_backslashes_is_listed_shown_and_downloaded_under_that_name(seeded, hub_ui):
    registry, run_dir = seeded
    name = "reflection\\report.md"
    (run_dir / "artifacts" / name).write_text("its own content\n")
    server = hub_ui(registry)

    entry = next(e for e in fetch_json(server, "/artifacts")["entries"] if e["path"] == name)
    view = fetch_json(server, f"/artifacts/{quote(name, safe='')}")
    code, headers, body = fetch(server, f"/artifacts-download/{quote(name, safe='')}")

    assert entry["name"] == name and entry["key"] is None
    assert view["path"] == name and view["content"] == "its own content\n"
    assert code == 200 and body == b"its own content\n"
    assert f"filename*=UTF-8''{quote(name, safe='')}" in headers["Content-Disposition"]
