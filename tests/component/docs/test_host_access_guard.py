"""PRD B.4: the static guard over how host code reads a run directory, reaches an engine and
uses the `apiUrl` key, over the syntax trees of the CLI, the log and index modules and
`engine/state.py`.

It reports a path call in a function with a run directory in hand (it calls `run_root` or its
like, builds a path under `runs`, or takes a run directory as a parameter), an HTTP or socket
client, and a use of `apiUrl` other than writing or displaying it. What is left is listed in
`PATH_EXEMPTIONS`, `CLIENT_EXEMPTIONS` and `API_URL_EXEMPTIONS`, each entry naming one
function and one call; an entry that matches nothing fails too. It is a tripwire for honest
changes, not a proof.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterable, Iterator
from functools import cache
from pathlib import Path
from typing import NamedTuple

import pytest

REPO = Path(__file__).resolve().parents[3]
PACKAGE = REPO / "src" / "ralphd"
SCANNED = ("log_merge.py", "render_index.py", "collapse_index.py", "engine/state.py")

PATH, CLIENT, API_URL = "path call", "network client", "apiUrl use"

PATH_METHODS = frozenset(
    "open read_text read_bytes write_text write_bytes iterdir glob rglob walk exists is_file is_dir "
    "is_symlink is_fifo is_socket stat lstat samefile resolve readlink".split())
PATH_FUNCTIONS = frozenset(
    "open io.open os.open os.listdir os.scandir os.walk os.fwalk os.stat os.lstat os.access "
    "os.readlink glob.glob glob.iglob tarfile.open zipfile.ZipFile zipfile.Path".split()
    + [f"os.path.{n}" for n in "exists lexists isfile isdir islink ismount getsize getmtime "
                               "getctime getatime samefile realpath".split()]
    + [f"shutil.{n}" for n in "copy copy2 copyfile copytree copymode copystat move rmtree "
                              "make_archive unpack_archive disk_usage".split()])
CLIENT_NAMES = frozenset(
    "urllib.request.urlopen urllib.request.urlretrieve urllib.request.build_opener "
    "urllib.request.OpenerDirector urllib.request.install_opener http.client.HTTPConnection "
    "http.client.HTTPSConnection socket.socket socket.create_connection "
    "asyncio.open_connection asyncio.open_unix_connection".split())
CLIENT_PACKAGES = ("requests", "httpx", "aiohttp", "urllib3", "websockets")
# What a run directory is called as a parameter, and the functions that return one or a path in it.
RUN_PARAMETERS = frozenset("run_root run_dir rdir itdir output_path artifacts_dir directory".split())
RUN_CALLS = frozenset("run_root run_directory _auto_resume_state_path".split())
DISPLAY_CALLS = frozenset({"print", "out", "die"})

# A file with none of these words holds nothing the guard looks for, so it is not parsed.
WORDS = re.compile("|".join(sorted(
    {re.escape(name.rsplit(".", 1)[-1]) for name in PATH_METHODS | PATH_FUNCTIONS | CLIENT_NAMES}
    | set(CLIENT_PACKAGES) | {"apiUrl"})))


class Found(NamedTuple):
    kind: str
    file: str
    function: str
    call: str

    def __str__(self) -> str:
        return f"{self.kind}: {self.file}, {self.function or '<module>'}: {self.call}"


def _aliases(tree: ast.Module) -> dict[str, str]:
    """Local name -> the dotted name it was imported as."""
    names: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                names[alias.asname or top] = alias.name if alias.asname else top
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for alias in node.names:
                names[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return names


def _dotted(node: ast.AST, aliases: dict[str, str]) -> str | None:
    if isinstance(node, ast.Name):
        return aliases.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value, aliases)
        return f"{base}.{node.attr}" if base else None
    return None


def _modules(tree: ast.Module) -> set[str]:
    """The local names of plain imports, whose `walk` or `open` is not a path's."""
    return {alias.asname or alias.name.split(".")[0] for node in ast.walk(tree)
            if isinstance(node, ast.Import) for alias in node.names}


def _on_module(node: ast.expr, modules: set[str]) -> bool:
    while isinstance(node, ast.Attribute):
        node = node.value
    return isinstance(node, ast.Name) and node.id in modules


def _names_runs(node: ast.expr) -> bool:
    if isinstance(node, ast.JoinedStr):
        return any(_names_runs(part) for part in node.values)
    return (isinstance(node, ast.Constant) and isinstance(node.value, str)
            and (node.value == "runs" or "runs/" in node.value))


def _has_run_directory(function: ast.AST, aliases: dict[str, str]) -> bool:
    args = function.args
    if any(a.arg in RUN_PARAMETERS for a in args.posonlyargs + args.args + args.kwonlyargs):
        return True
    for node in ast.walk(function):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            if _names_runs(node.left) or _names_runs(node.right):
                return True
        if isinstance(node, ast.Call):
            name = (_dotted(node.func, aliases) or "").rsplit(".", 1)[-1]
            if name in RUN_CALLS:
                return True
            if name in ("join", "joinpath", "Path") and any(map(_names_runs, node.args)):
                return True
    return False


def _is_written_or_displayed(node: ast.Constant, parents: dict[ast.AST, ast.AST],
                             aliases: dict[str, str]) -> bool:
    parent = parents[node]
    if isinstance(parent, ast.Dict):
        return node in parent.keys
    if isinstance(parent, ast.Subscript) and parent.slice is node:
        if isinstance(parent.ctx, ast.Store):
            return True
        read = parent
    elif isinstance(parent, ast.Call) and isinstance(parent.func, ast.Attribute) \
            and parent.func.attr == "get":
        read = parent
    else:
        return False
    while read in parents:
        read = parents[read]
        if isinstance(read, ast.Call):
            return _dotted(read.func, aliases) in DISPLAY_CALLS
        if not isinstance(read, (ast.JoinedStr, ast.FormattedValue, ast.BinOp, ast.Dict)):
            return False
    return False


def _path_call(node: ast.AST, aliases: dict[str, str], modules: set[str], parents) -> str | None:
    """The text that names a path call: the called expression for a method, the function and
    its first argument for a function of the standard library."""
    parent = parents.get(node)
    called = isinstance(parent, ast.Call) and parent.func is node
    if isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load):
        name = _dotted(node, aliases)
        if name in PATH_FUNCTIONS:
            first = ast.unparse(parent.args[0]) if called and parent.args else ""
            return f"{ast.unparse(node)}({first})"
        if isinstance(node, ast.Attribute) and node.attr in PATH_METHODS:
            unbound = name == f"pathlib.Path.{node.attr}"  # also when only passed on
            if unbound or (called and not _on_module(node, modules)):
                return ast.unparse(node)
    return None


def _is_client(node: ast.AST, aliases: dict[str, str]) -> bool:
    if not (isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load)):
        return False
    name = _dotted(node, aliases) or ""
    if name in CLIENT_NAMES or (isinstance(node, ast.Attribute) and node.attr == "urlopen"):
        return True
    return name.split(".")[0] in CLIENT_PACKAGES and name.count(".") == 1


def scan(source: str, file: str) -> list[Found]:
    """What the guard finds in one source, exempt or not."""
    if not WORDS.search(source):
        return []
    tree = ast.parse(source)
    aliases, modules = _aliases(tree), _modules(tree)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    annotations: set[ast.AST] = set()
    for node in ast.walk(tree):
        for field in ("annotation", "returns"):
            if (annotation := getattr(node, field, None)) is not None:
                annotations.update(ast.walk(annotation))
    found: list[Found] = []

    def visit(node: ast.AST, names: tuple[str, ...], in_hand: bool) -> None:
        for child in ast.iter_child_nodes(node):
            inner, held = names, in_hand
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                inner = names + (child.name,)
                held = in_hand or _has_run_directory(child, aliases)
            elif isinstance(child, ast.ClassDef):
                inner = names + (child.name,)
            if child not in annotations:
                function = ".".join(names)
                if held and (call := _path_call(child, aliases, modules, parents)):
                    found.append(Found(PATH, file, function, call))
                if _is_client(child, aliases):
                    found.append(Found(CLIENT, file, function, ast.unparse(child)))
                if (isinstance(child, ast.Constant) and child.value == "apiUrl"
                        and not _is_written_or_displayed(child, parents, aliases)):
                    found.append(Found(API_URL, file, function, ast.unparse(parents[child])))
            visit(child, inner, held)

    visit(tree, (), False)
    return found


def problems(found: Iterable[Found], exempt: Iterable[Found]) -> list[str]:
    found, exempt = set(found), set(exempt)
    return (sorted(f"not exempt -- {f}" for f in found - exempt)
            + sorted(f"exempts nothing -- {f}" for f in exempt - found))


# (file, function) -> call -> the one-line reason.
_Table = dict[tuple[str, str], dict[str, str]]

_HELPER = "the run directory helper itself: every part is opened or tested without following a link"
_RUN_ITSELF = "the run directory itself, which the job cannot replace: nothing in it is opened"
_NAMES_ONLY = "lists the names in the run directory itself; no entry is opened or followed"
_RUNS_DIR = "the registry's own list of run directories, which no job can write to"
_CONFIG = "a path in the run's config or control directory, which no job can write to"
_REGISTRY = "a host file of the registry, outside every run directory"
_OPERATOR = "a path the operator or the host's own environment names, not the run directory"
_ENGINE = "only the engine gets here; no host command or hub route calls it"

PATH_EXEMPTIONS: _Table = {
    ("cli/callbacks_store.py", "Store.runs_with_files"): {
        "os.listdir(self.root / 'runs')": "the callbacks' own store, not a run directory"},
    ("cli/main.py", "_give_owner_rights"): {
        "directory.is_symlink": "the docker proxy's socket directory, not a run directory"},
    ("cli/main.py", "_migrate_legacy_control_creds"): {
        "os.path.lexists(legacy)": "tests the last part only, which is a direct child of the run directory",
        "os.lstat(legacy)": "tests the last part only, which is a direct child of the run directory",
        "shutil.rmtree(legacy)": "removes a direct child that lstat shows to be a directory; no link is followed",
        "new.exists": _CONFIG,
        "new.write_bytes": _CONFIG},
    ("cli/main.py", "_require_run"): {"run_root(run_id).exists": _RUN_ITSELF},
    ("cli/main.py", "_prefix_problem"): {"run_root(run_id).is_dir": _RUN_ITSELF},
    ("cli/main.py", "inspect_job_container"): {"run_root(run_id).exists": _RUN_ITSELF},
    ("cli/main.py", "_write_auto_resume_state"): {"path.parent.is_dir": _RUN_ITSELF},
    ("cli/main.py", "_start"): {
        "rdir.exists": _RUN_ITSELF,
        "rdir.is_dir": _RUN_ITSELF,
        "rdir.iterdir": _NAMES_ONLY,
        "shutil.rmtree(made)": "removes what this failed start made; rmtree follows no link",
        "Path(args.prd).read_text": _OPERATOR,
        "aws.is_dir": _OPERATOR,
        "f.exists": _OPERATOR,
        "shutil.copy2(f)": _OPERATOR,
        "(cdir / 'prd.md').write_text": _CONFIG,
        "(cdir / 'job.yaml').write_text": _CONFIG,
        "tf.write_text": _CONFIG,
        "ctf.write_text": _CONFIG,
        "models_json_path.write_text": _CONFIG,
        "(dest / 'models.json').write_text": _CONFIG},
    ("cli/main.py", "_path_problem"): {
        "path.is_symlink": "a host directory the relaunch mounts, not a path in a run directory",
        "os.path.exists(source)": "a mount source from the host's launch record",
        "os.path.realpath(source)": "a mount source from the host's launch record"},
    ("cli/main.py", "_drop_deleted_runs_records"): {
        "rdir.exists": _RUN_ITSELF, "rdir.iterdir": _NAMES_ONLY},
    ("cli/main.py", "_only_made"): {
        "run_root(run_id).iterdir": _NAMES_ONLY,
        "os.path.lexists(config_root(run_id) / name)": _CONFIG},
    ("cli/main.py", "_exhausted_resume_refusal"): {"job_path.is_file": _CONFIG},
    ("cli/main.py", "cmd_resume"): {"cdir.is_dir": _CONFIG},
    ("cli/main.py", "_launch_refusal"): {"run_root(run_id).iterdir": _NAMES_ONLY},
    ("cli/main.py", "_resume_container"): {
        "token_file.exists": _CONFIG,
        "token_file.read_text": _CONFIG,
        "control_file.exists": _CONFIG,
        "control_file.read_text": _CONFIG,
        "models_json_path.is_file": _CONFIG,
        "models_json_path.write_text": _CONFIG},
    ("cli/main.py", "cmd_runs"): {"runs_dir.is_dir": _RUNS_DIR, "runs_dir.iterdir": _RUNS_DIR},
    ("cli/main.py", "cmd_status"): {
        "run_root(args.run_id).is_dir": _RUN_ITSELF,
        "_cfg_path.is_file": _CONFIG,
        "_secrets_dir.is_dir": _CONFIG},
    ("cli/main.py", "_amend_authoritative_task"): {
        "task_record_dir(run_id).is_dir": _CONFIG,
        "os.stat()": "passed on to stat the task record in the config directory"},
    ("cli/main.py", "_amend_status_door_check"): {"cfg_path.is_file": _CONFIG},
    ("cli/main.py", "cmd_amend"): {"Path(args.file).read_text": _OPERATOR},
    ("cli/main.py", "cmd_stop"): {"run_root(args.run_id).exists": _RUN_ITSELF},
    ("cli/main.py", "remove_run_state"): {
        "shutil.rmtree(run_root(run_id))": "deletes the run directory; rmtree follows no link",
        "shutil.rmtree(config_root(run_id))": _CONFIG},
    ("cli/main.py", "cmd_rm"): {"run_root(run_id).exists": _RUN_ITSELF},
    ("cli/main.py", "_suggestions_tree_ties"): {
        "Path(value).expanduser().resolve":
            "resolves a recorded workspace path to compare it with the target tree; reads nothing"},
    ("cli/main.py", "_suggestions_midflight"): {
        "runs_dir.is_dir": _RUNS_DIR, "runs_dir.iterdir": _RUNS_DIR},
    ("cli/main.py", "_suggestions_conflicts"): {
        "runs_dir.is_dir": _RUNS_DIR, "runs_dir.iterdir": _RUNS_DIR},
    ("cli/main.py", "_auto_resume_dangling"): {"cdir.is_dir": _CONFIG},
    ("cli/main.py", "_registry_uses_codex"): {
        "templates.is_dir": _REGISTRY, "templates.iterdir": _REGISTRY,
        "runs.is_dir": _RUNS_DIR, "runs.iterdir": _RUNS_DIR},
    ("cli/main.py", "_registry_uses_codex.load"): {
        "path.read_text": "a profile, a template or a config directory's job.yaml, never a run file"},
    ("cli/main.py", "_run_image_staleness"): {
        "runs_dir.is_dir": _RUNS_DIR, "runs_dir.iterdir": _RUNS_DIR},
    ("cli/main.py", "_run_notifier_configuration"): {
        "runs_dir.is_dir": _RUNS_DIR, "runs_dir.iterdir": _RUNS_DIR},
    ("cli/main.py", "_registry_schema_issues"): {
        "pdir.is_dir": _REGISTRY, "pdir.glob": _REGISTRY, "p.read_text": _REGISTRY,
        "runs_dir.is_dir": _RUNS_DIR, "runs_dir.iterdir": _RUNS_DIR},
    ("cli/main.py", "_stray_sibling_containers"): {"run_root(rid).exists": _RUN_ITSELF},
    ("cli/main.py", "_unknown_prefix_runs"): {
        "runs_dir.is_dir": _RUNS_DIR, "runs_dir.iterdir": _RUNS_DIR},
    ("cli/main.py", "_dangling_registry_entries"): {
        "runs_dir.is_dir": _RUNS_DIR, "runs_dir.iterdir": _RUNS_DIR},
    ("cli/ui_server.py", "run_list"): {
        "runs_dir.is_dir": _RUNS_DIR, "runs_dir.iterdir": _RUNS_DIR, "d.is_dir": _RUN_ITSELF},
    ("cli/ui_server.py", "cost_view"): {"job_path.is_file": _CONFIG},
    ("cli/ui_server.py", "_with_spend_bars"): {"cfg_path.is_file": _CONFIG},
    ("cli/ui_server.py", "run_detail"): {"run_dir.is_dir": _RUN_ITSELF},
    ("cli/ui_server.py", "delete_run"): {
        "run_dir.is_dir": _RUN_ITSELF,
        "run_dir.parent.resolve": _RUNS_DIR,
        "runs_dir.resolve": _RUNS_DIR,
        "reg.resolve": _REGISTRY,
        "cli.registry().resolve": _REGISTRY},
    ("cli/ui_server.py", "Handler.do_GET"): {"(reg / 'runs' / run_id).is_dir": _RUN_ITSELF},
    ("cli/ui_server.py", "Handler.do_POST"): {"(reg / 'runs' / run_id).is_dir": _RUN_ITSELF},
    ("engine/state.py", "_run_dir_fd"): {
        "os.open(run_dir)": _HELPER, "os.open(part)": _HELPER, "os.stat(part)": _HELPER},
    ("engine/state.py", "open_in_run_dir"): {"os.open(leaf)": _HELPER},
    ("engine/state.py", "list_run_dir"): {
        "os.scandir(at)": _HELPER, "entry.is_symlink": _HELPER,
        "entry.is_dir": _HELPER, "entry.is_file": _HELPER},
    ("engine/state.py", "run_dir_kind"): {"os.stat(leaf)": _HELPER},
    ("engine/state.py", "stat_in_run_dir"): {"os.stat(leaf)": _HELPER},
    ("engine/state.py", "write_in_run_dir"): {"os.open(tmp)": _HELPER},
    ("engine/state.py", "record_operator_termination"): {"run_root.is_dir": _RUN_ITSELF},
    ("engine/state.py", "archive_operator_termination"): {
        "src.is_file": _ENGINE, "shutil.move(str(src))": _ENGINE},
    ("engine/state.py", "detect_verdict_gate_peek"): {
        "path.is_file": _ENGINE, "path.read_text": _ENGINE},
    ("engine/state.py", "count_tool_calls"): {"path.is_file": _ENGINE, "path.read_text": _ENGINE},
    ("engine/state.py", "write_ruling"): {"rdir.glob": _ENGINE},
    ("engine/state.py", "ruling_entries"): {
        "rdir.is_dir": _ENGINE, "rdir.glob": _ENGINE, "p.read_text": _ENGINE},
    ("engine/state.py", "write_waiver"): {"wdir.glob": _ENGINE},
    ("engine/state.py", "review_probe_files"): {
        "base.is_symlink": _ENGINE, "base.is_dir": _ENGINE, "os.walk(base)": _ENGINE,
        "path.is_symlink": _ENGINE, "path.is_file": _ENGINE},
    ("engine/state.py", "run_documents"): {"path.is_file": _CONFIG, "path.stat": _CONFIG},
    ("engine/state.py", "RunDir._archive_previous_attempt"): {
        "itdir.iterdir": _ENGINE, "attempts.iterdir": _ENGINE,
        "p.is_dir": _ENGINE, "shutil.move(str(p))": _ENGINE},
}

CLIENT_EXEMPTIONS: _Table = {
    ("cli/endpoint.py", "open_engine"): {
        "urllib.request.build_opener": "the one function that sends engine requests"},
    ("cli/ui_server.py", "_api_reachable"): {
        "socket.create_connection": "the hub's probe: a bare TCP connection, without a token"},
    ("cli/main.py", "free_port"): {
        "socket.socket": "binds a local port to find a free one; connects to nothing"},
}

API_URL_EXEMPTIONS: _Table = {
    ("cli/main.py", "_diagnose_host_json"): {
        "('runId', 'container', 'port', 'apiUrl', 'image', 'startedAt')":
            "`repair` checks that host.json has the field; the value is not used"},
}

EXEMPTIONS = [
    (Found(kind, file, function, call), reason)
    for kind, table in ((PATH, PATH_EXEMPTIONS), (CLIENT, CLIENT_EXEMPTIONS),
                        (API_URL, API_URL_EXEMPTIONS))
    for (file, function), calls in table.items()
    for call, reason in calls.items()
]


def scanned_files() -> list[str]:
    cli = sorted(p.relative_to(PACKAGE).as_posix() for p in (PACKAGE / "cli").rglob("*.py"))
    return cli + list(SCANNED)


@cache
def found_in_tree() -> tuple[Found, ...]:
    return tuple(found for name in scanned_files()
                 for found in scan((PACKAGE / name).read_text(encoding="utf-8"), name))


def _of(kind: str, found: Iterable[Found]) -> Iterator[Found]:
    return (f for f in found if f.kind == kind)


@pytest.mark.parametrize("kind", [PATH, CLIENT, API_URL])
def test_host_code_obeys_the_guard(kind):
    assert problems(_of(kind, found_in_tree()), _of(kind, (f for f, _ in EXEMPTIONS))) == []


def test_every_exemption_has_a_one_line_reason():
    assert [str(f) for f, reason in EXEMPTIONS if not reason.strip() or "\n" in reason] == []


PLANTED = {
    "a run directory parameter": (
        PATH, "def show(run_root):\n    return (run_root / 'status.json').read_text()\n",
        "(run_root / 'status.json').read_text"),
    "a call of run_root": (
        PATH, "def show(run_id):\n    with open(run_root(run_id) / 'x') as fh:\n        return fh\n",
        "open(run_root(run_id) / 'x')"),
    "a path under runs": (
        PATH, "from os import listdir\n\ndef show(reg):\n    return listdir(reg / 'runs')\n",
        "listdir(reg / 'runs')"),
    "a nested function": (
        PATH, "def show(rdir):\n    def inner(p):\n        return p.exists()\n    return inner\n",
        "p.exists"),
    "a function passed on": (
        PATH, "import os.path\n\ndef show(run_dir, names):\n    return map(os.path.getsize, names)\n",
        "os.path.getsize()"),
    "an unbound Path method": (
        PATH, "from pathlib import Path\n\ndef show(run_dir, names):\n    return map(Path.is_dir, names)\n",
        "Path.is_dir"),
    "a urlopen": (
        CLIENT, "import urllib.request\n\ndef get(url):\n    return urllib.request.urlopen(url)\n",
        "urllib.request.urlopen"),
    "an imported connection": (
        CLIENT, "from http.client import HTTPConnection as C\n\ndef get(host):\n    return C(host)\n",
        "C"),
    "a socket": (
        CLIENT, "import socket\n\ndef get(a):\n    return socket.create_connection(a)\n",
        "socket.create_connection"),
    "a request package": (
        CLIENT, "import requests\n\ndef get(url):\n    return requests.get(url)\n", "requests.get"),
    "a read of apiUrl": (
        API_URL, "def get(meta):\n    return meta['apiUrl'] + '/status'\n", "meta['apiUrl']"),
    "a request to apiUrl, printed": (
        API_URL, "def get(meta):\n    print(fetch(f\"{meta.get('apiUrl')}/status\"))\n",
        "meta.get('apiUrl')"),
}


@pytest.mark.parametrize("name", PLANTED)
def test_a_planted_source_is_reported(name):
    kind, source, call = PLANTED[name]
    assert [(f.kind, f.call) for f in scan(source, "cli/planted.py")] == [(kind, call)]


def test_writing_and_displaying_apiUrl_and_other_paths_are_not_reported():
    source = (
        "def show(args, meta, url, cdir):\n"
        "    meta['apiUrl'] = url\n"
        "    record = {'apiUrl': url}\n"
        "    out(args, record, f\"api: {meta['apiUrl']}\")\n"
        "    print('api: ' + meta.get('apiUrl'))\n"
        "    return (cdir / 'job.yaml').read_text()\n")
    assert scan(source, "cli/planted.py") == []


def test_an_exemption_that_matches_nothing_fails():
    used = Found(PATH, "cli/a.py", "show", "rdir.exists")
    other = Found(PATH, "cli/a.py", "show", "rdir.iterdir")
    assert problems([used], [used]) == []
    assert problems([used], [used, other]) == [f"exempts nothing -- {other}"]
    assert problems([used, other], [used]) == [f"not exempt -- {other}"]
