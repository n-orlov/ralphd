"""No write reaches the ledger without a principal (PRD D.1, G.2): the package's source read as text.

Every function that commits a ledger transition is named here with how it is told who writes. A client's
write takes the principal as a required argument. The others are D.1's exceptions: what worker frames
drive, what the process start drives, and the one transition of counted refusals, whose writes
``test_dist_structure.counted_problems`` holds to audit rows. A request of a caller who is nobody goes to
that count alone. Each way past this is planted in a copy of its module and has to be reported.
"""

from __future__ import annotations

import ast

import pytest

from tests.component.distributed.test_dist_structure import TRANSITION, Package, appended, whole_package

pytestmark = pytest.mark.component

CLIENT = "a client's write: an argument brings its principal"
FRAME = "driven by worker frames, and by what a write or a frame has left to hand out"
START = "driven by the process start"
OUTCOME = "a backup's second transition, under the principal of its row `started`"
COUNTED = "counted refusals, of callers who may be nobody"

TRANSITIONS: dict[str, str] = {
    "controller.writes.commit": CLIENT,
    "controller.writes.refused": CLIENT,
    "controller.first_admin._commit": CLIENT,  # `bootstrap` at a start, `offline` at a recovery
    "controller.admin_server.Admin._copy": OUTCOME,
    "controller.classification.receive": FRAME,
    "controller.manifest_transition.apply_hello": FRAME,
    "controller.manifest_transition.welcomed": FRAME,
    "controller.enrolment.enrol": FRAME,  # its principal is the node's own
    "controller.delivery.commit_contact": FRAME,
    "controller.delivery.record_disconnect": FRAME,
    "controller.assignments.dispatch": FRAME,
    "controller.start.recover_backups": START,
    "controller.refusals.Refusals._commit": COUNTED,
}
# a client's write: the argument that brings the principal, and its type
BRINGS: dict[str, tuple[str, str]] = {
    "controller.writes.commit": ("request", "audit.Request"),
    "controller.writes.refused": ("request", "audit.Request"),
    "controller.first_admin._commit": ("by", "audit.Principal"),
}
# these take a request, whose principal the type lets be none, and refuse one without
REFUSE_NOBODY = ("controller.writes.commit", "controller.writes.refused")
COUNTS = ("tally", "_tally")  # what a request of nobody may be handed to
COUNTER = "controller.refusals"  # the count's own module


def _function(tree: ast.Module, path: str) -> ast.FunctionDef | None:
    body: list[ast.stmt] = tree.body
    found = None
    for part in path.split("."):
        found = next((one for one in body if getattr(one, "name", None) == part), None)
        if found is None:
            return None
        body = found.body
    return found if isinstance(found, (ast.FunctionDef, ast.AsyncFunctionDef)) else None


def _required(function: ast.FunctionDef, name: str, annotation: str) -> bool:
    given = function.args
    positional = [*given.posonlyargs, *given.args]
    defaulted = {one.arg for one in positional[len(positional) - len(given.defaults):]}
    defaulted |= {one.arg for one, value in zip(given.kwonlyargs, given.kw_defaults, strict=True) if value is not None}
    found = next((one for one in [*positional, *given.kwonlyargs] if one.arg == name), None)
    if found is None or found.annotation is None or name in defaulted:
        return False
    return ast.unparse(found.annotation) == annotation


def _says_none(node: ast.AST | None) -> bool:
    """Whether the expression, or the type, can be ``None`` itself; an argument of a call is not it."""
    match node:
        case ast.Constant(value=None):
            return True
        case ast.IfExp():
            return _says_none(node.body) or _says_none(node.orelse)
        case ast.BoolOp():
            return any(_says_none(one) for one in node.values)
        case ast.BinOp(op=ast.BitOr()):
            return _says_none(node.left) or _says_none(node.right)
        case ast.Subscript(value=ast.Name(id="Optional")):
            return True
    return False


def _may_be_nobody(principal: ast.expr | None, function: ast.AST) -> bool:
    if principal is None or _says_none(principal):
        return True
    if not isinstance(principal, ast.Name):
        return False
    return any(
        (isinstance(one, ast.Assign) and any(getattr(to, "id", None) == principal.id for to in one.targets)
         and _says_none(one.value))
        or (isinstance(one, ast.arg) and one.arg == principal.id and _says_none(one.annotation))
        for one in ast.walk(function)
    )


def _only_counted(call: ast.AST, function: ast.AST, tree: ast.Module, parents: dict, seen: set) -> bool:
    """Whether what `call` makes goes to the count and nowhere else."""
    parent = parents[call]
    if isinstance(parent, ast.Call) and call in parent.args:
        return getattr(parent.func, "attr", getattr(parent.func, "id", None)) in COUNTS
    if isinstance(parent, ast.Assign) and all(isinstance(to, ast.Name) for to in parent.targets):
        names = {to.id for to in parent.targets}
        used = [one for one in ast.walk(function)
                if isinstance(one, ast.Name) and one.id in names and isinstance(one.ctx, ast.Load)]
        return bool(used) and all(_only_counted(one, function, tree, parents, seen) for one in used)
    if isinstance(parent, ast.Return) and isinstance(function, ast.FunctionDef) and function.name not in seen:
        seen.add(function.name)
        calls = [one for one in ast.walk(tree)
                 if isinstance(one, ast.Name) and one.id == function.name and isinstance(one.ctx, ast.Load)]
        return bool(calls) and all(
            isinstance(parents[one], ast.Call) and parents[one].func is one
            and _only_counted(parents[one], _holder(parents[one], parents), tree, parents, seen)
            for one in calls
        )
    return False


def _holder(node: ast.AST, parents: dict) -> ast.AST:
    while node in parents and not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        node = parents[node]
    return node


def _nobody_problems(module: str, source: str) -> list[str]:
    if module == COUNTER:
        return []
    tree = ast.parse(source)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        made = ast.unparse(node.func)
        if made != "audit.Request" and not (module == "controller.audit" and made == "Request"):
            continue
        function = _holder(node, parents)
        principal = node.args[0] if node.args else next(
            (one.value for one in node.keywords if one.arg == "principal"), None
        )
        if _may_be_nobody(principal, function) and not _only_counted(node, function, tree, parents, set()):
            name = getattr(function, "name", "<module>")
            found.append(f"{module}.{name} makes a request of nobody that is not only counted")
    return found


def principal_problems(package: Package) -> list[str]:
    """Each way a write could reach the ledger with nobody for its principal."""
    committers = package.who_calls(TRANSITION)
    found = [f"{name} commits a transition and is not said to have a principal"
             for name in sorted(committers - set(TRANSITIONS))]
    found += [f"{name} no longer commits a transition" for name in sorted(set(TRANSITIONS) - committers)]
    for name, (argument, annotation) in BRINGS.items():
        module, _, path = name.rpartition(".")
        function = _function(ast.parse(package.sources[module]), path)
        if function is None or not _required(function, argument, annotation):
            found.append(f"{name} does not require {argument}: {annotation}")
    found += [f"{name} no longer refuses a request of nobody" for name in REFUSE_NOBODY
              if not package.calls(name, "controller.writes._principal_needed")]
    request = next(one for one in ast.parse(package.sources["controller.audit"]).body
                   if isinstance(one, ast.ClassDef) and one.name == "Request")
    principal = next(one for one in request.body
                     if isinstance(one, ast.AnnAssign) and getattr(one.target, "id", None) == "principal")
    if principal.value is not None:
        found.append("controller.audit.Request.principal has a default")
    for module, source in package.sources.items():
        found += _nobody_problems(module, source)
    return found


def test_no_write_reaches_the_ledger_without_a_principal() -> None:
    assert principal_problems(whole_package()) == []


NOBODY = "controller.admin_server.sneak makes a request of nobody that is not only counted"


@pytest.mark.parametrize("code, reported", [
    pytest.param(
        "def sneak(ledger, decide):\n    ledger.transition(decide)",
        "controller.admin_server.sneak commits a transition and is not said to have a principal",
        id="a_transition_of_its_own",
    ),
    pytest.param(
        "def sneak(controller, ledger):\n    writes.refused(controller, ledger, audit.Request(None, 'socket'), 'x')",
        NOBODY, id="a_write_by_nobody",
    ),
    pytest.param(
        "def sneak(controller, ledger, judge):\n    who = None\n    request = audit.Request(who, 'socket')\n"
        "    writes.commit(controller, ledger, request, judge=judge)",
        NOBODY, id="a_write_by_a_name_for_nobody",
    ),
    pytest.param(
        "def sneak():\n    return audit.Request(principal=None, interface='socket')\n\n"
        "def other(controller, ledger):\n    writes.refused(controller, ledger, sneak(), 'x')",
        NOBODY, id="a_request_of_nobody_handed_on",
    ),
])
def test_a_planted_write_without_a_principal_is_reported(code: str, reported: str) -> None:
    assert reported in principal_problems(appended(whole_package(), "controller.admin_server", code))


@pytest.mark.parametrize("module, before, after, reported", [
    pytest.param(
        "controller.writes", "request: audit.Request, reason: str", "request: audit.Request | None, reason: str",
        "controller.writes.refused does not require request: audit.Request", id="an_optional_argument",
    ),
    pytest.param(
        "controller.writes", "    _principal_needed(request)\n    at = now(controller)\n\n    def decide",
        "    at = now(controller)\n\n    def decide",
        "controller.writes.commit no longer refuses a request of nobody", id="a_check_left_out",
    ),
    pytest.param(
        "controller.audit", "    principal: Principal | None\n", "    principal: Principal | None = None\n",
        "controller.audit.Request.principal has a default", id="a_default_principal",
    ),
])
def test_a_principal_made_optional_is_reported(module: str, before: str, after: str, reported: str) -> None:
    package = whole_package()
    source = package.sources[module]
    assert source.count(before) == 1
    assert reported in principal_problems(package.changed(module, source.replace(before, after)))
