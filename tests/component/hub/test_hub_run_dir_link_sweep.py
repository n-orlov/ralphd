"""The behavioural sweep over the hub's GET routes (PRD B.4).

Each file, and each directory, of the run directory of `tests/run_dir_sweep.py` is
replaced in turn by a link to a copy elsewhere whose texts hold `MARKER`, and
every route that shows what a run directory holds is asked for. The sweep fails
when the marker is in an answer, and also when the code under test opens, lists
or sizes something in the copy.

The routes are asked twice. First the run has no endpoint record, so the hub
answers from the run directory. Then an engine answers at its endpoint, for the
reads that the hub does beside the engine's answer. The routes are compared with
the branches of `do_GET`: each one is asked here or stands in `NOT_READING`.
"""

from __future__ import annotations

import ast
import inspect
import json
import sys
import urllib.error
import urllib.request

import pytest

from ralphd.cli import ui_server
from ralphd.engine.state import RUN_DOCUMENTS
from tests.engine_listener import listening
from tests.event_wait import wait_bound
from tests.run_dir_sweep import (
    ACCESS_IDS,
    ACCESSES,
    LINKED_DIRS,
    LINKED_FILES,
    MARKER,
    RUN,
    TS,
    RunTree,
    Watch,
)


def _json(obj: object) -> tuple[str, bytes]:
    return "application/json", json.dumps(obj).encode()


#: what the engine answers: `steering` names a file that the run directory holds
ENGINE = {
    "/status": _json({"runId": RUN, "state": "running"}),
    "/tasks": _json({"tasks": [{"id": "001", "title": "live", "status": "completed"}]}),
    "/steering": _json([{"file": "001-note.md", "consumed": False}]),
    "/prd": ("text/markdown", b"live prd\n"),
    "/logs": ("application/x-ndjson",
              (json.dumps({"ts": TS, "type": "log", "message": "live"}) + "\n").encode()),
}


# -- the routes -----------------------------------------------------------------

def _below(*paths: str) -> tuple[str, ...]:
    return tuple(f"/api/runs/{RUN}{path}" for path in paths)


_ARTIFACTS = ("report.md", "screens/shot.txt", "bundle.bin", "suggestions", "run-record")

#: branch of `do_GET` -> the requests that cover it
ROUTES = {
    "/api/runs": ("/api/runs",),
    "len(segs) == 3 and segs[:2] == ['api', 'runs']": _below(""),
    "logs": _below("/logs", "/logs?tail=0"),
    "prd": _below("/prd"),
    "steering": _below("/steering"),
    "documents": _below("/documents", *(f"/documents/{key}" for key, *_ in RUN_DOCUMENTS)),
    "documents > len(segs) == 4": _below("/documents"),
    "artifacts": _below(
        "/artifacts", "/artifacts?dir=screens", "/artifacts?top=1", "/artifacts?q=shot",
        *(f"/artifacts/{name}" for name in _ARTIFACTS)),
    "artifacts > len(segs) == 4": _below("/artifacts"),
    "artifacts-summary": _below("/artifacts-summary"),
    "artifacts-raw": _below(*(f"/artifacts-raw/{name}" for name in _ARTIFACTS)),
    "artifacts-download": _below(*(f"/artifacts-download/{name}" for name in _ARTIFACTS)),
    "router": _below("/router"),
    "approaches": _below("/approaches", "/approaches/1"),
    "approaches > len(segs) == 4": _below("/approaches"),
    "fault": _below("/fault"),
    "cost": _below("/cost"),
    "iterations": _below("/iterations/1", "/iterations/1?log=0"),
}

#: the branches that do not read a run directory
NOT_READING = (
    # refuses a run id that is no name of a run
    "segs[:2] == ['api', 'runs'] and len(segs) > 2 and (not _is_run_name(segs[2]))",
    "/api/version",
    # an unknown route below /api
    "segs and segs[0] == 'api'",
    # the page and its assets
    "self._serve_static",
)

SWEPT = tuple(dict.fromkeys(path for paths in ROUTES.values() for path in paths))

#: the requests whose answer holds no text of a file -> a name that they read or size
SHOWS_NO_TEXT = {
    **dict.fromkeys(_below("/documents", "/documents/job"), "notes.md"),
    **dict.fromkeys(_below("/artifacts", "/artifacts?dir=screens", "/artifacts?q=shot",
                           "/artifacts-raw/screens/shot.txt"), "artifacts/screens/shot.txt"),
    **dict.fromkeys(_below("/artifacts?top=1", "/artifacts-raw/report.md"),
                    "artifacts/report.md"),
    **dict.fromkeys(_below("/artifacts/bundle.bin", "/artifacts-raw/bundle.bin"),
                    "artifacts/bundle.bin"),
    **dict.fromkeys(_below("/artifacts-summary", "/artifacts-raw/suggestions"),
                    "artifacts/reflection/suggestions.diff"),
    **dict.fromkeys(_below("/artifacts-raw/run-record"), "artifacts/run-record.md"),
    **dict.fromkeys(_below("/approaches"), "approaches/01/tasks.json"),
}


# -- the branches of do_GET -----------------------------------------------------

def _name(test: ast.expr) -> str:
    """A branch is named by the path that its test compares, else by the test."""
    parts = test.values if isinstance(test, ast.BoolOp) else [test]
    for part in parts:
        if isinstance(part, ast.Compare) and isinstance(part.ops[0], ast.Eq):
            left, right = ast.unparse(part.left), part.comparators[0]
            if left == "segs[3]" and isinstance(right, ast.Constant):
                return right.value
            if left == "segs" and isinstance(right, ast.List):
                return "/" + "/".join(e.value for e in right.elts)
    return ast.unparse(test)


def _asks_the_path(test: ast.expr) -> bool:
    return any(isinstance(node, ast.Name) and node.id in ("segs", "parts")
               or isinstance(node, ast.Attribute) and node.attr == "path"
               and ast.unparse(node) == "self.path"
               for node in ast.walk(test))


def _nested(statements: list[ast.stmt], above: str) -> list[str]:
    """The `if`s on the path among `statements` and below them."""
    names = []
    for statement in statements:
        inner = above
        if isinstance(statement, ast.If) and _asks_the_path(statement.test):
            inner = f"{above} > {_name(statement.test)}"
            names.append(inner)
        elif isinstance(statement, ast.Match):
            names.append(f"{above} > match {ast.unparse(statement.subject)}")
        for field in ("body", "orelse", "finalbody"):
            names += _nested(getattr(statement, field, []), inner)
    return names


def branches(source: str) -> set[str]:
    """The ways in which `do_GET` can answer."""
    do_get = next(node for node in ast.walk(ast.parse(source))
                  if isinstance(node, ast.FunctionDef) and node.name == "do_GET")
    body = next(node for node in do_get.body if isinstance(node, ast.Try)).body
    names: set[str] = set()
    pending = list(body)
    while pending:
        statement = pending.pop(0)
        if isinstance(statement, ast.If):
            name = _name(statement.test)
            names.add(name)
            names.update(_nested(statement.body, name))
            pending += statement.orelse
        elif isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call):
            names.add(ast.unparse(statement.value.func))
        else:
            names.add(ast.unparse(statement))
    return names


# -- the sweep ------------------------------------------------------------------

class Hub(RunTree):
    """The run directory, and a hub asked about it."""

    def __init__(self, tmp, server, engine, capsys):
        super().__init__(tmp)
        self.server, self.engine, self.capsys = server, engine, capsys

    def get(self, path: str) -> tuple[int, str]:
        """The status, and the headers and body of the answer, with no cache of
        an earlier request."""
        ui_server._drop_run_detail_caches(RUN)
        try:
            with urllib.request.urlopen(self.server.base + path,
                                        timeout=wait_bound()) as answer:
                status, headers, body = answer.status, answer.headers, answer.read()
        except urllib.error.HTTPError as error:
            status, headers, body = error.code, error.headers, error.read()
        return status, str(headers) + body.decode(errors="replace")


@pytest.fixture
def hub(tmp_path, hub_ui, capsys):
    with listening(RUN, ENGINE) as engine:
        yield Hub(tmp_path, hub_ui(tmp_path / "registry"), engine, capsys)


def sweep(hub: Hub, monkeypatch, routes=SWEPT) -> list[tuple]:
    """Ask for the routes and return what they did wrong."""
    watch = Watch(hub.outside)
    wrong: list[tuple] = []
    with monkeypatch.context() as patched:
        watch.install(patched)
        for path in routes:
            hub.relink()
            watch.seen.clear()
            status, said = hub.get(path)
            if MARKER in said:
                wrong.append(("marker", path))
            if status >= 500 or "Traceback" in hub.capsys.readouterr().err:
                wrong.append(("failure", path, status, said))
            if "no such endpoint" in said:
                wrong.append(("no route", path))
            wrong += [("access", path, *seen) for seen in dict.fromkeys(watch.seen)]
    return wrong


@pytest.mark.parametrize("name", [*LINKED_FILES, *LINKED_DIRS])
def test_no_hub_route_follows_the_link(hub, monkeypatch, name):
    hub.link(name)

    assert sweep(hub, monkeypatch) == [], "without an engine"
    hub.start_engine(hub.engine.port)
    assert sweep(hub, monkeypatch) == [], "with an engine"


def test_the_routes_do_read_the_run_directory(hub, monkeypatch):
    """The same files with the marker in them and no link: the answers show it, so
    a silent sweep is not one over routes that read nothing."""
    hub.write(hub.dir, MARKER)

    showing = {path for kind, path, *_ in sweep(hub, monkeypatch) if kind == "marker"}

    assert set(SWEPT) - showing == set(SHOWS_NO_TEXT)


@pytest.mark.parametrize("engine", [False, True], ids=["no-engine", "engine"])
def test_a_route_that_shows_no_text_reads_the_run_directory(hub, monkeypatch, engine):
    if engine:
        hub.start_engine(hub.engine.port)
    watch = Watch(hub.dir)
    reads = {}
    with monkeypatch.context() as patched:
        watch.install(patched)
        for path in SHOWS_NO_TEXT:
            watch.seen.clear()
            hub.get(path)
            reads[path] = {name for _what, name in watch.seen}

    assert {path for path, name in SHOWS_NO_TEXT.items() if name not in reads[path]} == set()


def test_the_sweep_with_an_engine_asks_it(hub, monkeypatch):
    hub.start_engine(hub.engine.port)

    sweep(hub, monkeypatch)

    assert {path for _method, path, *_tokens in hub.engine.heard} == set(ENGINE)


# -- the two checks fire --------------------------------------------------------

FAULT = f"/api/runs/{RUN}/fault"


def _plant_fault(monkeypatch, body) -> None:
    """The fault route does `body(run directory)` and answers with what `body`
    says, and with nothing else."""
    def fault_view(reg, run_id):
        return {"text": str(body(reg / "runs" / run_id))[:200]}

    monkeypatch.setattr(ui_server, "fault_view", fault_view)


def test_the_marker_in_an_answer_is_reported(hub, monkeypatch):
    _plant_fault(monkeypatch, lambda run_dir: MARKER)

    assert sweep(hub, monkeypatch, [FAULT]) == [("marker", FAULT)]


@pytest.mark.parametrize(("linked", "body", "expected"), ACCESSES, ids=ACCESS_IDS)
def test_an_access_to_the_outside_copy_is_reported(hub, monkeypatch, linked, body, expected):
    hub.link(linked)
    def access_only(run_dir):
        body(run_dir)

    _plant_fault(monkeypatch, access_only)

    wrong = sweep(hub, monkeypatch, [FAULT])

    assert {kind for kind, *_ in wrong} == {"access"}
    assert expected in {what for _kind, _path, what, _name in wrong}


# -- every branch is accounted for ----------------------------------------------

def test_every_branch_of_do_get_is_swept_or_listed():
    found = branches(inspect.getsource(ui_server))
    swept, listed = set(ROUTES), set(NOT_READING)

    assert found - swept - listed == set(), "neither swept nor listed"
    assert swept & listed == set(), "both swept and listed"
    assert (swept | listed) - found == set(), "listed, and no branch"
    # each request of a branch below a run asks for that branch
    for name, paths in ROUTES.items():
        assert paths, name
        if not name.startswith(("/", "len(")):
            below = {path.split("?")[0].split("/")[4] for path in paths}
            assert below == {name.split(" > ")[0]}, name


#: a branch of its own, and one inside a covered branch -> the name it gets
ADDED = {
    "branch": ("            if segs == ['api', 'peek']:\n                return\n",
               "            if segs and segs[0] == \"api\":", "/api/peek"),
    "sub-branch": ("                if len(segs) == 6:\n                    return\n",
                   ("                if len(segs) == 4:\n"
                    "                    self._send_json(document_list("),
                   "documents > len(segs) == 6"),
}


@pytest.mark.parametrize("added", ADDED)
def test_an_added_branch_fails_until_it_is_covered_or_listed(monkeypatch, added):
    code, before, name = ADDED[added]
    source = inspect.getsource(ui_server)
    assert before in source
    changed = source.replace(before, code + before, 1)
    monkeypatch.setattr(inspect, "getsource", lambda _module: changed)

    with pytest.raises(AssertionError, match="neither swept nor listed"):
        test_every_branch_of_do_get_is_swept_or_listed()
    monkeypatch.setattr(sys.modules[__name__], "NOT_READING", (*NOT_READING, name))
    test_every_branch_of_do_get_is_swept_or_listed()
