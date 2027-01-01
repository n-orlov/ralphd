"""No route, field, option or environment variable of the shipped code exists for tests only (PRD G.5).

`SURFACE` is all that ``ralphd.dist`` offers by name, table by table, each for its users. The live
tables are compared with it, both ways: the API's routes with their query parameters and body members,
the verbs of the admin socket with their arguments, the configuration keys of the three processes, the
arguments of every command line, and the environment variables read. A new name fails here until it is
listed, and what is listed is named by the pages for users.
"""

from __future__ import annotations

import argparse
import ast
import importlib
import inspect
import re
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.client import cli
from ralphd.dist.controller import api, config, enrolment, tokens
from ralphd.dist.launcher import server as launcher
from ralphd.dist.protocol import line as wire
from ralphd.dist.worker import start as worker

pytestmark = pytest.mark.component

REPOSITORY = Path(__file__).resolve().parents[3]
SOURCE = REPOSITORY / "src" / "ralphd" / "dist"
PAGES = ("docs/distributed.md", "docs/controller-api.md")


def words(text: str) -> set[str]:
    return set(text.split())


SURFACE: dict[str, set[str]] = {
    "routes": {
        "GET /healthz", "GET /api/v1/meta", "GET /api/v1/whoami", "GET /api/v1/runs", "GET /api/v1/runs/{id}",
        "GET /api/v1/runs/{id}/status", "GET /api/v1/runs/{id}/tasks", "GET /api/v1/runs/{id}/documents",
        "GET /api/v1/runs/{id}/documents/{name:any}", "GET /api/v1/runs/{id}/iterations",
        "GET /api/v1/runs/{id}/cost", "GET /api/v1/runs/{id}/artifacts",
        "GET /api/v1/runs/{id}/artifacts/{name:any}", "GET /api/v1/runs/{id}/logs",
        "GET /api/v1/runs/{id}/logs/stream", "GET /api/v1/runs/{id}/events/stream", "GET /api/v1/jobs",
        "GET /api/v1/assignments", "GET /api/v1/events", "GET /api/v1/commands", "GET /api/v1/nodes",
        "GET /api/v1/catalogue", "GET /api/v1/audit", "GET /api/v1/tokens", "POST /api/v1/tokens",
        "DELETE /api/v1/tokens/{id}", "POST /api/v1/runs", "POST /api/v1/runs/{id}/resume",
        "POST /api/v1/runs/{id}/abort", "POST /api/v1/runs/{id}/commands/{kind:any}",
        "POST /api/v1/nodes/enrolment-tokens", "DELETE /api/v1/nodes/{name:any}/key",
    },
    "query parameters": words("action cursor iteration limit node order principal run tail target"),
    "socket verbs": words("register submit resume command abort runs jobs assignments events commands nodes "
                          "catalogue backup"),
    "fields": words("token id verb args"  # a line of the socket
                    " node identity public_key run payload kind arguments limit cursor path"  # a verb's
                    " name role actions expires_days expires_hours"),  # a body of the API's alone
    "controller config": words(
        "listen_host listen_port catalogue admin_socket heartbeat_interval heartbeat_deadline api_host api_port "
        "api_host_names tls_cert_file tls_key_file api_tls_cert_file api_tls_key_file plaintext_behind_tls_proxy "
        "api_plaintext_behind_tls_proxy auth node_auth first_admin_file call_limit max_body_bytes "
        "token_default_days token_max_days max_unwelcomed_connections request_timeout link_max_calls "
        "link_credit_frames max_clients download_stall_timeout viewer_stall_timeout "
        "journal_dir marks_dir node_grace_seconds node_grace_seconds_per_node stop_timeout_seconds orphans"
    ),
    "worker config": words(
        "node controller_url state_dir run_root launcher_socket ca_file heartbeat_interval heartbeat_deadline "
        "backoff_base backoff_ceiling retransmit_interval read_threads"
    ),
    "launcher config": words("socket run_root engine_command launch_timeout"),
    # of the processes that read their arguments themselves: controller, worker and admin
    "process arguments": words("--init --new-admin-token --token-file --rotate identity join"),
    "environment": words("RALPHD_CONTROLLER RALPHD_TOKEN XDG_CONFIG_HOME HOME"),
}
# the client's command line: each verb and what it takes
CLIENT: dict[str, str] = {
    "": "--controller --token-file",
    "context add": "name --url --ca-file --token-file",
    "context use": "name",
    "context rm": "name",
    "context ls": "--json",
    "whoami": "--json",
    "runs": "--json --raw --node",
    "status": "run_id --json --raw --wait --timeout",
    "tasks": "run_id --json --raw",
    "logs": "run_id --json --raw --iteration --tail -f --follow",
    "iteration": "run_id number --json --raw --no-log",
    "docs": "run_id name --json --raw",
    "cost": "run_id --json --raw",
    "artifacts": "run_id action name --json --raw",
    "events": "run_id --json --raw",
    "nodes": "--json --raw",
    "audit": "--json --raw --principal --action --target --newest",
    "start": "--json --raw --request-id --timeout --run-id --node --payload",
    "resume": "run_id --json --raw --request-id --timeout --payload",
    "abort": "run_id --json --raw --request-id --timeout",
    "steer": "run_id message --json --raw --request-id --timeout --file --name",
    "budget": "run_id iterations --json --raw --request-id --timeout --approaches --iteration-timeout "
              "--cure-passes --rate-limit-wait --input-timeout --spend --spend-approach",
    "answer": "run_id --json --raw --request-id --timeout --waive --accept --cure-rounds --approaches "
              "--note-file --name",
    "rule": "run_id --json --raw --request-id --timeout --file --name",
    "amend": "run_id task_id text --json --raw --request-id --timeout --file --status --waive --wave --reopen",
    "node token": "name --json --raw --request-id --timeout --expires-hours",
    "node revoke": "name --json --raw --request-id --timeout",
    "token create": "name --json --raw --request-id --timeout --role --action --expires-days",
    "token ls": "--json --raw --request-id --timeout",
    "token revoke": "id --json --raw --request-id --timeout",
    "rm": "run_id --yes --force",
}


# --- the live tables ------------------------------------------------------------------------------------


def body_members() -> set[str]:
    """What the two bodies that no line of the socket has may hold, as their `shape` judges them."""
    sets = [node for node in ast.walk(ast.parse(inspect.getsource(enrolment.shape))) if isinstance(node, ast.Set)]
    return set(tokens._REQUIRED | tokens._OPTIONAL) | {one.value for node in sets for one in node.elts}


def arguments_of_sources(sources: dict[str, str]) -> set[str]:
    """The words a process compares its arguments with: every option text, and the worker's two forms."""
    found = set()
    for module, source in sources.items():
        if module.startswith("client"):  # its arguments are the parser's, walked
            continue
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if re.fullmatch(r"--[a-z][a-z-]*", node.value):
                    found.add(node.value)
            elif isinstance(node, ast.Compare) and ast.unparse(node.left).startswith("argv[:1]"):
                found |= {
                    one.value for side in node.comparators for one in ast.walk(side)
                    if isinstance(one, ast.Constant) and not one.value.startswith("--")
                }
    return found


def environment_of_sources(sources: dict[str, str]) -> set[str]:
    """The environment variables the sources read. A use of the environment that names none is told as
    itself, so that nothing reads it unseen."""
    found = set()
    for module, source in sources.items():
        tree = ast.parse(source)
        # the client is handed its environment as `env`
        names = ("os.environ", "env", "self.env") if module.startswith("client") else ("os.environ",)
        parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        imported = importlib.import_module(f"ralphd.dist.{module}")
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and ast.unparse(node.func) == "os.getenv":
                found.add(_named(node.args[0], imported))
            elif isinstance(node, ast.ImportFrom) and node.module == "os":
                found |= {f"from os import {one.name}" for one in node.names if "env" in one.name}
            elif isinstance(node, (ast.Name, ast.Attribute)) and ast.unparse(node) in names:
                found |= _read_of(node, parents, imported)
    return found


def _read_of(node: ast.AST, parents: dict, imported: object) -> set[str]:
    above = parents[node]
    if isinstance(above, ast.Subscript) and above.value is node:
        return {_named(above.slice, imported)}
    if isinstance(above, ast.Attribute) and above.attr == "get":
        return {_named(parents[above].args[0], imported)}
    # handed on, the choice of which mapping is handed on, or kept under one of the names that are followed
    if isinstance(above, (ast.Call, ast.IfExp, ast.keyword, ast.Compare)) or (
        isinstance(above, ast.Assign) and ast.unparse(above.targets[0]) in ("env", "self.env")
    ):
        return set()
    return {ast.unparse(above)}


def _named(key: ast.AST, imported: object) -> str:
    if isinstance(key, ast.Constant):
        return key.value
    if isinstance(key, ast.Name) and isinstance(getattr(imported, key.id, None), str):
        return getattr(imported, key.id)
    return ast.unparse(key)


def sources() -> dict[str, str]:
    """Every module of the package, by its name below it."""
    return {
        ".".join(path.relative_to(SOURCE).with_suffix("").parts).removesuffix(".__init__"):
            path.read_text(encoding="utf-8")
        for path in SOURCE.rglob("*.py") if path.name not in ("__init__.py", "__main__.py")
    }


def live(routes: tuple = api.ROUTES, package: dict[str, str] | None = None) -> dict[str, set[str]]:
    package = sources() if package is None else package
    verb_fields = {name for required, optional in wire.VERB_ARGS.values() for name in (*required, *optional)}
    return {
        "routes": {f"{route.method} {route.path}" for route in routes},
        "query parameters": {name for route in routes for name in route.query},
        "socket verbs": set(wire.VERB_ARGS),
        "fields": set(wire._ENVELOPE) | verb_fields | body_members(),
        "controller config": set(config.CONFIG_FIELDS) | set(config.OPTIONAL),
        "worker config": set(worker.CONFIG_FIELDS),
        "launcher config": set(launcher.CONFIG_FIELDS),
        "process arguments": arguments_of_sources(package),
        "environment": environment_of_sources(package),
    }


def client_table(parser: argparse.ArgumentParser, verb: str = "") -> dict[str, set[str]]:
    """Each verb of `parser` and what it takes, but for the options that are refused by their names."""
    taken: set[str] = set()
    under: dict[str, set[str]] = {}
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, inner in action.choices.items():
                under.update(client_table(inner, f"{verb} {name}".strip()))
        elif not isinstance(action, (argparse._HelpAction, cli._NeedsEngine)):
            taken |= set(action.option_strings or [action.dest])
    return under if under and verb else {verb: taken, **under}


def unlisted(found: dict[str, set[str]], listed: dict[str, set[str]]) -> set[tuple[str, str, str]]:
    """What a live table holds beyond its list, and what a list holds that no live table has."""
    return {
        (table, name, way)
        for table in found.keys() | listed.keys()
        for way, names in (
            ("not listed", found.get(table, set()) - listed.get(table, set())),
            ("not there", listed.get(table, set()) - found.get(table, set())),
        )
        for name in names
    }


# --- the tests ------------------------------------------------------------------------------------------


def test_the_live_tables_hold_what_is_listed_and_nothing_else() -> None:
    assert unlisted(live(), SURFACE) == set()
    assert unlisted(client_table(cli.parser()), {verb: words(taken) for verb, taken in CLIENT.items()}) == set()


def test_each_listed_name_is_one_the_pages_tell_their_users() -> None:
    pages = "\n".join((REPOSITORY / page).read_text(encoding="utf-8") for page in PAGES)

    def told(name: str) -> bool:
        return re.search(rf"(?<![A-Za-z0-9_-]){re.escape(name)}(?![A-Za-z0-9_-])", pages) is not None

    named = {name for table, names in SURFACE.items() if table != "routes" for name in names}
    # a route's path is told as the page writes it, its parameters by any name
    anywhere = re.sub(r"\{[^}]*\}", "{}", pages)
    paths = {re.sub(r"\{[^}]*\}", "{}", route.split()[1]) for route in SURFACE["routes"]}
    for verb, taken in CLIENT.items():
        if verb != "rm":  # it is there to be refused, with the two options `ralphctl` gives it
            named |= set(verb.split()) | {one for one in taken.split() if one.startswith("--")}
    named = named - {"HOME"} | {"~/.config"}  # the home directory, as the pages write it
    assert sorted(one for one in named if not told(one)) == []
    assert sorted(path for path in paths if path not in anywhere) == []


@pytest.mark.parametrize(
    "module, planted, found",
    [
        ("controller.start", "os.environ.get('RALPHD_TEST_CLOCK')", ("environment", "RALPHD_TEST_CLOCK")),
        ("worker.start", "os.environ['RALPHD_FAULT']", ("environment", "RALPHD_FAULT")),
        ("worker.start", "os.getenv('RALPHD_HOLD')", ("environment", "RALPHD_HOLD")),
        ("launcher.server", "dict(os.environ.items())", ("environment", "os.environ.items")),
        ("client.cli", "env.get('RALPHD_NO_WAIT')", ("environment", "RALPHD_NO_WAIT")),
        ("controller.start", "'--fake-clock' in argv", ("process arguments", "--fake-clock")),
        ("worker.start", "argv[:1] == ['barrier']", ("process arguments", "barrier")),
    ],
)
def test_a_name_planted_in_the_source_is_found(module: str, planted: str, found: tuple[str, str]) -> None:
    package = sources()
    package[module] += f"\n\ndef _planted(argv, env):\n    return {planted}\n"
    told = unlisted(live(package=package), SURFACE)
    assert any((table, way) == (found[0], "not listed") and name.startswith(found[1]) for table, name, way in told), told


def test_a_planted_route_and_a_planted_option_are_found() -> None:
    routes = (*api.ROUTES, api.Route("GET", "/api/v1/test/clock", "catalogue", api._catalogue,
                                     query=frozenset({"advance"})))
    assert unlisted(live(routes), SURFACE) == {
        ("routes", "GET /api/v1/test/clock", "not listed"), ("query parameters", "advance", "not listed"),
    }
    parser = cli.parser()
    parser.add_argument("--fault")
    listed = {verb: words(taken) for verb, taken in CLIENT.items()}
    assert unlisted(client_table(parser), listed) == {("", "--fault", "not listed")}
