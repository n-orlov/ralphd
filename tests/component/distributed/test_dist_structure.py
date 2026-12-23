"""F.2's structural test: `ralphd.dist`'s source read as text, never run.

Three things hold of it:

* each required entry point (`ENTRIES`) reaches each guard it is required to, along the calls
  `CALLS` declares, and `CALLS` names every place the seam is asked about a guard;
* each function that writes a P.1 table is called only from a ledger transition (`HANDED`, `CALLERS`,
  `CALLBACKS`), and no write statement stands outside a `Write` but the migrations' and the ledger's own;
* the removal of any declared call, planted in a copy of its module, is reported.

The tables are written by hand. A call that moves is moved here too: nothing derives them from the
source they are checked against.

A call is a function's own body naming its callee, so a callback handed on counts as one; a nested
function is a function of its own. Where the source does not say which class a receiver is, a method
is known by its name alone.
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from ralphd.dist.controller.guards import GUARDS
from ralphd.dist.store.catalogue import CATALOGUE_TABLES

pytestmark = pytest.mark.component

SOURCE = Path(__file__).resolve().parents[3] / "src" / "ralphd" / "dist"
PACKAGE = "ralphd.dist"
WRITE = "controller.ledger.Write"

# ---- reading the source -------------------------------------------------------------------------------

REMOVED = "__removed__"
_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef)


def module_name(path: Path) -> str:
    return ".".join(path.relative_to(SOURCE).with_suffix("").parts).removesuffix(".__init__")


MODULE_NAMES = frozenset(module_name(path) for path in SOURCE.rglob("*.py"))


@dataclass
class Function:
    """What one function's own body says; a nested function is a function of its own. A module's and a
    class's own statements, and a table (a dict a module or an ``__init__`` holds), are read as one too."""

    refs: set[str] = field(default_factory=set)  # names of the package, or `.name` for any other
    asks: Counter = field(default_factory=Counter)  # guard id -> how often the seam is asked about it
    transition_refs: set[str] = field(default_factory=set)  # those inside an argument of `.transition(`
    other_refs: set[str] = field(default_factory=set)  # those read anywhere else
    keyword_refs: set[tuple[str, str, str]] = field(default_factory=set)  # (callee, keyword, value)
    constructs_write: bool = False


def own_nodes(node: ast.AST) -> Iterator[ast.AST]:
    """`node` and everything below it that is not a function or a class of its own."""
    yield node
    for child in ast.iter_child_nodes(node):
        if not isinstance(child, (*_DEFS, ast.ClassDef)):
            yield from own_nodes(child)


def scopes(tree: ast.Module, module: str) -> dict[str, tuple[list[ast.AST], str | None]]:
    """Qualified name -> the statements (or table) that are its own, and the class it is inside."""
    found: dict[str, tuple[list[ast.AST], str | None]] = {}

    def visit(body: list[ast.stmt], qual: str, inside: str | None, in_class: bool) -> None:
        own: list[ast.AST] = []
        for statement in body:
            if isinstance(statement, _DEFS):
                name = f"{qual}.{statement.name}"
                # defaults and decorators are the function's own references too
                arguments = statement.args
                defaults = [*statement.decorator_list, *arguments.defaults, *(d for d in arguments.kw_defaults if d)]
                found[name] = ([*defaults, *statement.body], inside)
                visit_nested(statement.body, name, inside)
                if in_class and statement.name == "__init__":
                    for target, value in tables(statement.body, "self"):
                        found[f"{qual}.{target}"] = ([value], inside)
            elif isinstance(statement, ast.ClassDef):
                visit(statement.body, f"{qual}.{statement.name}", f"{qual}.{statement.name}", True)
            else:
                own.append(statement)
        found[f"{qual}.<body>"] = (own, inside)

    def visit_nested(body: list[ast.stmt], qual: str, inside: str | None) -> None:
        stack: list[ast.AST] = list(body)
        while stack:
            node = stack.pop()
            if isinstance(node, _DEFS):
                found[f"{qual}.{node.name}"] = (list(node.body), inside)
                visit_nested(node.body, f"{qual}.{node.name}", inside)
            elif not isinstance(node, ast.ClassDef):
                stack.extend(ast.iter_child_nodes(node))

    visit(tree.body, module, None, False)
    for target, value in tables(tree.body, None):
        found[f"{module}.{target}"] = ([value], None)
    return found


def tables(body: list[ast.stmt], owner: str | None) -> Iterator[tuple[str, ast.Dict]]:
    """The dict displays assigned to a module's names, or to `owner`'s attributes."""
    for statement in body:
        if isinstance(statement, (ast.Assign, ast.AnnAssign)) and isinstance(statement.value, ast.Dict):
            for target in statement.targets if isinstance(statement, ast.Assign) else [statement.target]:
                if owner is None and isinstance(target, ast.Name):
                    yield target.id, statement.value
                elif isinstance(target, ast.Attribute) and getattr(target.value, "id", None) == owner:
                    yield target.attr, statement.value


def imports(tree: ast.Module) -> dict[str, str]:
    """Local name -> what it is of the package, relative to it."""
    found = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"line {node.lineno}: a relative import is not followed"
        elif isinstance(node, ast.Import):
            unnamed = [a.name for a in node.names if a.name.startswith(f"{PACKAGE}.") and not a.asname]
            assert not unnamed, f"line {node.lineno}: {unnamed} is imported under no name that is followed"
        if isinstance(node, ast.ImportFrom) and f"{node.module}.".startswith(f"{PACKAGE}."):
            base = node.module[len(PACKAGE) + 1 :]
            for alias in node.names:
                found[alias.asname or alias.name] = f"{base}.{alias.name}".lstrip(".")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith(f"{PACKAGE}.") and alias.asname:
                    found[alias.asname] = alias.name[len(PACKAGE) + 1 :]
    return found


def class_name(node: ast.AST | None) -> ast.AST | None:
    """The one class an annotation or a constructor call names, `X | None` being X; None otherwise."""
    if isinstance(node, ast.Call):
        node = node.func
    if isinstance(node, ast.BinOp):
        sides = [s for s in (node.left, node.right) if not (isinstance(s, ast.Constant) and s.value is None)]
        node = sides[0] if len(sides) == 1 else None
    last = node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")
    return node if last.lstrip("_")[:1].isupper() else None


class Resolver:
    """How one module's names read."""

    def __init__(self, tree: ast.Module, module: str) -> None:
        self.scopes = scopes(tree, module)
        self.module = module
        self.imported = imports(tree)
        self.defined = set(self.scopes) | {name.rpartition(".")[0] for name in self.scopes}
        self.held: dict[str, dict[str, str]] = {}  # function or class -> name or attribute -> its class
        for node in ast.walk(tree):
            if isinstance(node, _DEFS):
                for name, (body, inside) in self.scopes.items():
                    if name.rpartition(".")[2] == node.name and body and body[-1] is node.body[-1]:
                        self.hold(node, name, inside)

    def hold(self, function: ast.FunctionDef | ast.AsyncFunctionDef, name: str, inside: str | None) -> None:
        local = self.held.setdefault(name, {})
        arguments = function.args
        for argument in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs):
            if (named := class_name(argument.annotation)) is not None:
                local[argument.arg] = self.spelled(named)
        for node in (one for statement in function.body for one in own_nodes(statement)):
            if not isinstance(node, (ast.Assign, ast.AnnAssign)):
                continue
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                named = class_name(node.value if isinstance(node, ast.Assign) else node.annotation)
                if isinstance(target, ast.Name) and named is not None:
                    local[target.id] = self.spelled(named)
                elif inside and isinstance(target, ast.Attribute) and getattr(target.value, "id", None) == "self":
                    given = local.get(node.value.id) if isinstance(node.value, ast.Name) else None
                    held = self.spelled(named) if isinstance(node.value, ast.Call) and named is not None else given
                    if held:
                        self.held.setdefault(inside, {})[target.attr] = held

    def spelled(self, node: ast.AST) -> str:
        if isinstance(node, ast.Attribute):
            return f"{self.name(node.value.id, f'{self.module}.<body>')}.{node.attr}"
        return self.name(node.id, f"{self.module}.<body>")

    def type_of(self, node: ast.AST, scope: str) -> str | None:
        """The class of a name, or of an attribute of `self`, where the source says."""
        inside = self.scopes[scope][1]
        if isinstance(node, ast.Attribute):
            own = getattr(node.value, "id", None) == "self" and inside is not None
            return self.held.get(inside, {}).get(node.attr) if own else None
        outer = scope
        while isinstance(node, ast.Name) and outer != self.module:
            if node.id in self.held.get(outer, {}):
                return self.held[outer][node.id]
            outer = outer.rpartition(".")[0]
        return None

    def name(self, name: str, scope: str) -> str:
        """A bare name read in `scope`: a function around it, the module's, an import, else `.name`."""
        outer = scope.removesuffix(".<body>")
        while outer != self.module:
            if f"{outer}.{name}" in self.defined and f"{outer}.<body>" not in self.scopes:
                return f"{outer}.{name}"
            outer = outer.rpartition(".")[0]
        if f"{self.module}.{name}" in self.defined:
            return f"{self.module}.{name}"
        return self.imported.get(name, f".{name}")

    def reference(self, node: ast.AST, scope: str) -> str | None:
        """What a load of a name or of an attribute refers to, None for any other node."""
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            return self.name(node.id, scope)
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
            inside = self.scopes[scope][1]
            if isinstance(node.value, ast.Name):
                if node.value.id == "self" and inside is not None:
                    own = f"{inside}.{node.attr}"
                    return own if own in self.scopes else f".{node.attr}"
                held = self.name(node.value.id, scope)
                if held in MODULE_NAMES or held in self.defined:
                    return f"{held}.{node.attr}"
            held = self.type_of(node.value, scope)
            return f"{held}.{node.attr}" if held and not held.startswith(".") else f".{node.attr}"
        return None


def asked(node: ast.AST) -> list[ast.Constant]:
    """The ids a call of the seam's `enabled` asks about, one for each branch of a conditional."""
    if not isinstance(node, ast.Call) or getattr(node.func, "attr", getattr(node.func, "id", None)) != "enabled":
        return []
    argument = node.args[0]
    choices = [argument.body, argument.orelse] if isinstance(argument, ast.IfExp) else [argument]
    assert all(isinstance(one, ast.Constant) for one in choices), f"line {node.lineno}: the guard id is not written out"
    return choices


def read_module(module: str, source: str) -> tuple[dict[str, Function], list[tuple[str, str, bool]]]:
    """The module's functions, and its write statements as (scope, table, whether a `Write` holds it)."""
    tree = ast.parse(source, filename=module)
    resolver = Resolver(tree, module)
    functions: dict[str, Function] = {}
    statements: list[tuple[str, str, bool]] = []
    for name, (body, _) in resolver.scopes.items():
        found = functions[name] = Function()
        held: set[int] = set()  # the string nodes that are a `Write`'s statement
        handed: set[int] = set()  # the nodes inside an argument of `.transition(`
        own = [root for root in body if not isinstance(root, (*_DEFS, ast.ClassDef))]
        for node in (one for root in own for one in own_nodes(root)):
            if (reference := resolver.reference(node, name)) is not None:
                found.refs.add(reference)
                if id(node) not in handed:
                    found.other_refs.add(reference)
            found.asks.update(one.value for one in asked(node))
            if isinstance(node, ast.Call):
                callee = resolver.reference(node.func, name)
                if callee == WRITE:
                    found.constructs_write = True
                    held.add(id(node.args[0]))
                if isinstance(node.func, ast.Attribute) and node.func.attr == "transition":
                    handed.update(id(one) for argument in node.args for one in own_nodes(argument))
                    for argument in node.args:
                        found.transition_refs.update(
                            r for one in own_nodes(argument) if (r := resolver.reference(one, name)) is not None
                        )
                for keyword in node.keywords:
                    value = resolver.reference(keyword.value, name)
                    if callee is not None and value is not None:
                        found.keyword_refs.add((callee, keyword.arg, value))
            text = statement_text(node)
            if text and (match := _WRITES.match(text)):
                statements.append((name, match["table"] or "?", id(node) in held))
    return functions, statements


def statement_text(node: ast.AST) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(part.value if isinstance(part, ast.Constant) else "{}" for part in node.values)
    return ""


_WRITES = re.compile(
    r"\s*(?:INSERT(?:\s+OR\s+\w+)?\s+INTO|REPLACE\s+INTO|DELETE\s+FROM|UPDATE(?:\s+OR\s+\w+)?)"
    r"\s+(?:(?P<table>\w+)|\{\})",
    re.IGNORECASE,
)


class Package:
    """`ralphd.dist` as read: each module parsed once, and a changed one again on its own."""

    def __init__(self, sources: dict[str, str], read: dict | None = None) -> None:
        self.sources = sources
        self.read = read or {module: read_module(module, source) for module, source in sources.items()}
        self.functions = {name: one for functions, _ in self.read.values() for name, one in functions.items()}
        self.statements = [one for _, statements in self.read.values() for one in statements]
        self.referrers: dict[str, set[str]] = {}
        for name, one in self.functions.items():
            for reference in one.refs:
                self.referrers.setdefault(reference, set()).add(name)

    def changed(self, module: str, source: str) -> Package:
        sources = {**self.sources, module: source}
        return Package(sources, {**self.read, module: read_module(module, source)})

    def is_method(self, name: str) -> bool:
        return f"{name.rpartition('.')[0]}.<body>" in self.functions and name.rpartition(".")[0] not in self.sources

    def names(self, reference: str, callee: str) -> bool:
        """Whether `reference` can be `callee`: by name alone for a method of an object whose class the
        source does not say, and for a `.name` callee (a callback or a field)."""
        if reference == callee:
            return True
        if callee.startswith("."):
            return reference.endswith(callee)
        return reference == f".{callee.rpartition('.')[2]}" and self.is_method(callee)

    def calls(self, caller: str, callee: str) -> bool:
        found = self.functions.get(caller)
        return found is not None and any(self.names(reference, callee) for reference in found.refs)

    def who_calls(self, callee: str) -> set[str]:
        found = set(self.referrers.get(callee, ()))
        if self.is_method(callee):
            found |= self.referrers.get(f".{callee.rpartition('.')[2]}", set())
        return found - {callee}


def package_sources() -> dict[str, str]:
    return {module_name(path): path.read_text(encoding="utf-8") for path in sorted(SOURCE.rglob("*.py"))}


# ---- what is required ---------------------------------------------------------------------------------

# caller: what its own body calls. A name is a sibling's in the caller's module unless it starts with a
# module's; `.name` is a callback or a field, whoever holds it; `!id` is a guard the caller asks the seam
# about, `!id*2` two such asks. `Class._name` of a dict is the table itself
CALLS: dict[str, str] = {
    # -- the controller: a worker's connection, its hello --
    "controller.start.main": "serve_forever",
    "controller.start.serve_forever": "controller.links.serve_link controller.admin_server.serve",
    "controller.links.serve_link": "accept_hello admit receive controller.delivery.end_link",
    "controller.links.accept_hello": "controller.manifest_transition.apply_hello",
    "controller.manifest_transition.apply_hello": "apply_hello.decide controller.ledger.Ledger.transition"
    " protocol.frames.decode_frame",
    "controller.manifest_transition.apply_hello.decide": "_judge controller.manifest_entries.welcome_positions",
    "controller.manifest_transition._judge": "header_stop_causes entry_stop_causes self_conflicts"
    " protocol.manifest.digest_verifies controller.manifest_entries.judge_entries controller.stop_holds.stop_writes"
    " !impostor_refused !first_binding_needs_empty_manifest !drop_superseded_hello !stop_admission"
    " !failed_scan_counts_attempt !withdraw_on_failed_scan !header_before_withdrawal !stop_records_every_cause"
    " !manifest_self_consistent",
    "controller.manifest_transition.header_stop_causes": "_bound_as",
    "controller.manifest_transition.entry_stop_causes": "_bound_as protocol.equality.same_assignment",
    "controller.manifest_transition._bound_as": "protocol.equality.same_binding",
    "controller.manifest_entries.welcome_positions": "!welcome_names_own_only",
    # -- P.7 steps 6-11 --
    "controller.manifest_entries.judge_entries": "_Entries.judge_records _Entries.judge_owners _Entries.judge_locks"
    " _Entries.judge_reports _Entries.judge_commands _Entries.judge_missing _Entries.judge_own_causes _Entries.apply"
    " controller.stop_holds.hold_writes !causes_before_apply",
    "controller.manifest_entries._Entries.judge_records": "controller.compat.judge _Entries.apply"
    " !owned_by_reporter !causes_before_apply",
    "controller.manifest_entries._Entries.judge_owners": "!owned_by_reporter*2",
    "controller.manifest_entries._Entries.judge_locks": "_Entries.judge_holder",
    "controller.manifest_entries._Entries.judge_holder": "!owned_by_reporter !other_root_is_copy"
    " !observation_beside_any_record",
    "controller.manifest_entries._Entries.judge_reports": "history_holds predecessor_holds ack_refusal_holds",
    "controller.manifest_entries._Entries.judge_commands": "!owned_by_reporter !settled_orphan_record_missing",
    "controller.manifest_entries._Entries.judge_missing": "!missing_check_own_only !missing_record_after_tuple"
    " !missing_record_holds",
    "controller.manifest_entries._Entries.judge_own_causes": "_Entries.judge_tuple _Entries.judge_result"
    " _Entries.judge_own_causes.judged",
    "controller.manifest_entries._Entries.judge_own_causes.judged": "!every_entry_cause",
    "controller.manifest_entries._Entries.judge_result": ".judged",
    "controller.manifest_entries._Entries.judge_tuple": "controller.completion.tuple_causes"
    " controller.compat.tuple_agrees !entry_agrees_with_launcher",
    "controller.manifest_entries._Entries.apply": "_settling_tuple controller.completion.commit_writes",
    "controller.manifest_entries._settling_tuple": "!live_vs_never_started",
    "controller.manifest_entries.history_holds": "_report_holds",
    "controller.manifest_entries.predecessor_holds": "_report_holds",
    "controller.manifest_entries._report_holds": "!owned_by_reporter",
    "controller.manifest_entries.ack_refusal_holds": "!owned_by_reporter",
    "controller.compat.judge": "_launcher_cause _is_free !live_vs_completion_pending !first_tuple_final"
    " !readopt_pending_live !live_vs_never_started !unlisted_pair_holds",
    "controller.compat._launcher_cause": "!entry_agrees_with_launcher",
    "controller.compat._is_free": "!lock_read_by_holder",
    "controller.stop_holds.stop_writes": "!stop_terminal",
    "controller.stop_holds.hold_writes": "!holds_never_lift",
    # -- the controller: a worker's frames --
    "controller.links.receive": "_take",
    "controller.links._take": "_decoded _control controller.assignments.receive_frame"
    " protocol.ordering.Inbound.offer protocol.ordering.Inbound.next !dispose_refused_frames",
    "controller.links._decoded": "protocol.frames.decode_frame",
    "controller.links._control": "controller.delivery.retransmit",
    "controller.assignments.receive_frame": "receive_frame.stops receive_frame.holds receive_frame.duplicate"
    " receive_frame.ordinary controller.classification.receive",
    "controller.classification.receive": "receive.decide controller.ledger.Ledger.transition",
    "controller.classification.receive.decide": "classify .ordinary",
    "controller.classification.classify": "_decode .stop_evidence .contradictions .duplicate"
    " controller.stop_holds.stop_writes controller.stop_holds.hold_writes !stop_admission"
    " !held_evidence_still_judged !hold_admission",
    "controller.classification._decode": "protocol.frames.decode_frame",
    "controller.assignments.receive_frame.stops": "_answers_binding",
    "controller.assignments._answers_binding": "protocol.equality.same_target",
    "controller.assignments.receive_frame.holds": "_REPORTS _finished_holds controller.events.contradiction"
    " !owned_by_reporter",
    "controller.assignments._REPORTS": "controller.manifest_entries.history_holds"
    " controller.manifest_entries.predecessor_holds controller.manifest_entries.ack_refusal_holds",
    "controller.assignments.receive_frame.duplicate": "controller.events.repeats protocol.equality.same_tuple",
    "controller.assignments._finished_holds": "controller.completion.tuple_causes !owned_by_reporter"
    " !tuple_validated !frame_agrees_with_launcher",
    "controller.completion.tuple_causes": "protocol.equality.same_tuple !tuple_validated*2 !final_not_below_buffered"
    " !first_tuple_final",
    "controller.events.contradiction": "protocol.equality.same_event !seq_gap_is_contradiction !nothing_above_final",
    # -- the controller: the welcome, dispatch and sends --
    "controller.links.admit": "welcome controller.assignments.resends_for controller.assignments.hand_out"
    " controller.commands.hand_out controller.assignments.dispatch",
    "controller.assignments.dispatch": "_assign hand_out controller.ledger.Ledger.transition",
    "controller.assignments._assign": "!stop_admission !hold_admission !owner_check",
    "controller.ledger.Ledger.transition": "!ledger_atomic",
    "controller.assignments.resends_for": "_may_resend",
    "controller.assignments._may_resend": "_abort_bars superseded !resend_only_if_assignable",
    "controller.assignments._abort_bars": "!abort_bars_launch",
    "controller.assignments.superseded": "!epoch_check",
    "controller.assignments.hand_out": "hand_out.queue",
    "controller.assignments.hand_out.queue": "sendable _still controller.delivery.send_numbered !send_revalidates",
    "controller.assignments._still": "sendable _abort_bars",
    "controller.assignments.sendable": "_may_resend superseded",
    "controller.delivery.send_numbered": "arm",
    "controller.delivery.arm": "_interval",
    "controller.delivery._interval": "retransmit",
    "controller.delivery.retransmit": "retransmit.look",
    "controller.delivery.retransmit.look": ".still !end_link_on_dead_frame",
    "controller.commands.hand_out": "hand_out.queue",
    "controller.commands.hand_out.queue": "_chosen _passes _still controller.delivery.send_numbered"
    " !send_revalidates",
    "controller.commands._still": "_chosen _passes",
    "controller.commands._chosen": "controller.assignments.superseded !stop_admission !hold_admission"
    " !command_state_at_send",
    "controller.commands._passes": "controller.assignments.sendable",
    # -- the controller: the admin verbs --
    "controller.admin_server.serve": "_connection",
    "controller.admin_server._connection": "Admin.handle",
    "controller.admin_server.Admin.handle": "Admin._verbs",
    "controller.admin_server.Admin._verbs": "Admin._register Admin._submit Admin._resume Admin._command Admin._abort",
    "controller.admin_server.Admin._register": "Admin._register.decide",
    "controller.admin_server.Admin._register.decide": "_refuse_under_stop",
    "controller.admin_server._refuse_under_stop": "!stop_admission",
    "controller.admin_server.Admin._submit": "Admin._submit.decide controller.assignments.dispatch",
    "controller.admin_server.Admin._submit.decide": "_refuse_under_stop !hold_admission !owner_check",
    "controller.admin_server.Admin._resume": "controller.assignments.resume",
    "controller.assignments.resume": "_resume hand_out",
    "controller.assignments._resume": "!stop_admission !hold_admission !owner_check !resume_needs_verdict",
    "controller.admin_server.Admin._command": "Admin._bound",
    "controller.admin_server.Admin._abort": "Admin._bound",
    "controller.admin_server.Admin._bound": "controller.commands.request",
    "controller.commands.request": "_bind hand_out",
    "controller.commands._bind": "protocol.equality.same_binding !id_bound_once !stop_admission !hold_admission"
    " !abort_needs_live_link !command_refused_offline",
    # -- the protocol's own decisions --
    "protocol.equality.same_assignment": "_same",
    "protocol.equality.same_binding": "_same",
    "protocol.equality.same_target": "_same",
    "protocol.equality.same_tuple": "_same",
    "protocol.equality._same": "!record_equality",
    "protocol.equality.same_event": "!record_equality",
    "protocol.frames.decode_frame": "!codec_before_compare",
    "protocol.manifest.digest_verifies": "!manifest_digest_check",
    "protocol.manifest.record_digest": "!payload_digest_check",
    "protocol.ordering.Inbound.offer": "!link_order",
    "protocol.ordering.Inbound.next": "!link_order",
    # -- the worker: start, link and scan --
    "worker.start.main": "sole_worker serve_forever",
    "worker.start.sole_worker": "!worker_locked",
    "worker.start.serve_forever": "serve_forever.session worker.link.stay_linked worker.records.WorkerRecords.unfinish_begun"
    " worker.launcher_client.LauncherClient.bind worker.commands.Commands.reissue worker.ingest.Ingestor.run"
    " worker.launch.Launches.run",
    "worker.start.serve_forever.session": "worker.session.Session",
    "worker.link.stay_linked": "worker.scan.greet .session worker.session.Session.handle",
    "worker.scan.greet": "Scanner.hello",
    "worker.scan.Scanner.hello": "Scanner._scan",
    "worker.scan.Scanner._scan": "Scanner._until_stable Scanner._entries !failed_scan_header_only",
    "worker.scan.Scanner._until_stable": "Scanner._read !scan_until_stable",
    "worker.scan.Scanner._read": "Scanner._observe",
    "worker.scan.Scanner._observe": "!log_every_foreign_lock !evidence_logged_before_send",
    "worker.scan.Scanner._entries": "protocol.manifest.record_digest !orphan_command_entries",
    "worker.launcher_client.LauncherClient.bind": "LauncherClient._connect",
    "worker.launcher_client.LauncherClient._connect": "!run_root_binding",
    "worker.records.WorkerRecords.unfinish_begun": "WorkerRecords._unfinish_begun",
    "worker.records.WorkerRecords._unfinish_begun": "!unfinished_is_final",
    "worker.records.superseded": "!epoch_check",
    # -- the worker: the controller's frames --
    "worker.session.Session.handle": "Session._welcome Session._numbered Session._link_acked Session._event_acked"
    " protocol.frames.decode_frame",
    "worker.session.Session._welcome": "Session._committed !welcome_catalogue_check !welcome_binding",
    "worker.session.Session._numbered": "Session._apply protocol.frames.decode_frame protocol.ordering.Inbound.offer"
    " protocol.ordering.Inbound.next",
    "worker.session.Session._apply": "Session._assigned Session._commanded",
    "worker.session.Session._assigned": "protocol.manifest.record_digest worker.records.WorkerRecords.accept"
    " !worker_refuses_live_predecessor",
    "worker.records.WorkerRecords.accept": "WorkerRecords._accept",
    "worker.records.WorkerRecords._accept": "superseded protocol.equality.same_assignment",
    "worker.session.Session._link_acked": "Session._arm",
    "worker.session.Session._event_acked": "Session._committed Session._arm",
    "worker.session.Session._committed": "Session._refuse_position !ack_range_check",
    "worker.session.Session._refuse_position": "!ack_refusal_reported",
    "worker.session.Session._arm": "Session._waiting Session._interval",
    "worker.session.Session._waiting": "!event_ack_recovery",
    "worker.session.Session._interval": "Session._repeat",
    "worker.session.Session._repeat": "!event_ack_recovery",
    # -- the worker: commands, ingestion and launches --
    "worker.session.Session._commanded": "worker.commands.Commands.receive",
    "worker.commands.Commands.receive": "Commands._received",
    "worker.commands.Commands._received": "Commands._unlogged Commands._start protocol.equality.same_binding"
    " !unfinished_is_final",
    "worker.commands.Commands._unlogged": "Commands._start _negative worker.records.superseded !command_admission"
    " !durable_negative_answer",
    "worker.commands._negative": "!finished_record_answer",
    "worker.commands.Commands._start": "Commands._execute",
    "worker.commands.Commands._execute": "Commands._end Commands._apply",
    "worker.commands.Commands._end": "Commands._ask_end !answer_from_evidence",
    "worker.commands.Commands._apply": "!answer_from_evidence",
    "worker.commands.Commands.reissue": "Commands._reissue !abort_reissued_at_start !reissue_every_start",
    "worker.commands.Commands._reissue": "Commands._ask_end",
    "worker.commands.Commands._ask_end": "!abort_request_retried",
    "worker.ingest.Ingestor.run": "Ingestor.ingest",
    "worker.ingest.Ingestor.ingest": "Ingestor._take",
    "worker.ingest.Ingestor._take": "read_history Ingestor._complete",
    "worker.ingest.read_history": "!mark_required !final_mark_equals_source !ingest_within_mark"
    " !prefix_verified_before_send",
    "worker.ingest.Ingestor._complete": "worker.completion.construct Ingestor._write_completion",
    "worker.ingest.Ingestor._write_completion": "worker.records.WorkerRecords.finish",
    "worker.records.WorkerRecords.finish": "WorkerRecords._complete",
    "worker.records.WorkerRecords._complete": "WorkerRecords._move",
    "worker.records.WorkerRecords._move": "protocol.equality.same_tuple",
    "worker.completion.construct": "!never_started_tuple !completion_built_from_evidence",
    "worker.launch.Launches.run": "Launches.start_pending",
    "worker.launch.Launches.start_pending": "worker.records.superseded !no_start_without_frame",
    # -- the launcher --
    "launcher.server.main": "serve_forever launcher.launcher.Launcher.open",
    "launcher.server.serve_forever": "serve _poll_forever",
    "launcher.server.serve": "_connection",
    "launcher.server._connection": "launcher.launcher.Launcher.handle",
    "launcher.server._poll_forever": "launcher.launcher.Launcher.poll",
    "launcher.launcher.Launcher.open": "Launcher._reconcile !launcher_start_reconcile",
    "launcher.launcher.Launcher._reconcile": "Launcher._reconcile_run_root !launcher_scoped",
    "launcher.launcher.Launcher._reconcile_run_root": "Launcher._settle_row Launcher._finish_begin",
    "launcher.launcher.Launcher._settle_row": "Launcher._observe_adopted",
    "launcher.launcher.Launcher._finish_begin": "Launcher._never_start",
    "launcher.launcher.Launcher.handle": "Launcher._handle !launcher_probe_serialized",
    "launcher.launcher.Launcher.poll": "Launcher._observe",
    "launcher.launcher.Launcher._handle": "Launcher._root Launcher._observe Launcher._start Launcher._end",
    "launcher.launcher.Launcher._root": "!run_root_binding",
    "launcher.launcher.Launcher._observe": "Launcher._child_exit Launcher._unmatched_exit Launcher._observe_adopted"
    " !unmatched_exit_ambiguous",
    "launcher.launcher.Launcher._child_exit": "!signal_proves_abort",
    "launcher.launcher.Launcher._end": "Launcher._never_start Launcher._signal !retry_keeps_command_id"
    " !abort_effect_per_id",
    "launcher.launcher.Launcher._signal": "!pidfd_signal",
    "launcher.launcher.Launcher._never_start": "Launcher._end_before_start",
    "launcher.launcher.Launcher._start": "Launcher._decide_never_started !starting_before_spawn",
    "launcher.launcher.Launcher._end_before_start": "Launcher._decide_never_started !probe_before_never_started",
    "launcher.launcher.Launcher._decide_never_started": "!lock_held_across_decision",
}

# the required entry points, each with the guards it has to reach: what the outside world drives
ENTRIES: dict[str, str] = {
    # the controller process
    "controller.start.main":
        "abort_bars_launch abort_needs_live_link causes_before_apply codec_before_compare command_refused_offline "
        "command_state_at_send dispose_refused_frames drop_superseded_hello end_link_on_dead_frame "
        "entry_agrees_with_launcher epoch_check every_entry_cause failed_scan_counts_attempt final_not_below_buffered "
        "first_binding_needs_empty_manifest first_tuple_final frame_agrees_with_launcher header_before_withdrawal "
        "held_evidence_still_judged hold_admission holds_never_lift id_bound_once impostor_refused ledger_atomic "
        "link_order live_vs_completion_pending live_vs_never_started lock_read_by_holder manifest_digest_check "
        "manifest_self_consistent missing_check_own_only missing_record_after_tuple missing_record_holds "
        "nothing_above_final observation_beside_any_record other_root_is_copy owned_by_reporter owner_check "
        "readopt_pending_live record_equality resend_only_if_assignable resume_needs_verdict send_revalidates "
        "seq_gap_is_contradiction settled_orphan_record_missing stop_admission stop_records_every_cause stop_terminal "
        "tuple_validated unlisted_pair_holds welcome_names_own_only withdraw_on_failed_scan",
    # a worker's connection
    "controller.links.serve_link":
        "abort_bars_launch causes_before_apply codec_before_compare command_state_at_send dispose_refused_frames "
        "drop_superseded_hello end_link_on_dead_frame entry_agrees_with_launcher epoch_check every_entry_cause "
        "failed_scan_counts_attempt final_not_below_buffered first_binding_needs_empty_manifest first_tuple_final "
        "frame_agrees_with_launcher header_before_withdrawal held_evidence_still_judged hold_admission "
        "holds_never_lift impostor_refused ledger_atomic link_order live_vs_completion_pending live_vs_never_started "
        "lock_read_by_holder manifest_digest_check manifest_self_consistent missing_check_own_only "
        "missing_record_after_tuple missing_record_holds nothing_above_final observation_beside_any_record "
        "other_root_is_copy owned_by_reporter owner_check readopt_pending_live record_equality "
        "resend_only_if_assignable send_revalidates seq_gap_is_contradiction settled_orphan_record_missing "
        "stop_admission stop_records_every_cause stop_terminal tuple_validated unlisted_pair_holds "
        "welcome_names_own_only withdraw_on_failed_scan",
    # an operator's request
    "controller.admin_server.Admin.handle":
        "abort_bars_launch abort_needs_live_link command_refused_offline command_state_at_send end_link_on_dead_frame "
        "epoch_check hold_admission id_bound_once ledger_atomic owner_check record_equality resend_only_if_assignable "
        "resume_needs_verdict send_revalidates stop_admission",
    # the retransmission timer
    "controller.delivery._interval":
        "end_link_on_dead_frame",
    # the worker process
    "worker.start.main":
        "abort_reissued_at_start abort_request_retried ack_range_check ack_refusal_reported answer_from_evidence "
        "codec_before_compare command_admission completion_built_from_evidence durable_negative_answer epoch_check "
        "event_ack_recovery evidence_logged_before_send failed_scan_header_only final_mark_equals_source "
        "finished_record_answer ingest_within_mark link_order log_every_foreign_lock mark_required "
        "never_started_tuple no_start_without_frame orphan_command_entries payload_digest_check "
        "prefix_verified_before_send record_equality reissue_every_start run_root_binding scan_until_stable "
        "unfinished_is_final welcome_binding welcome_catalogue_check worker_locked worker_refuses_live_predecessor",
    # a dial
    "worker.scan.Scanner.hello":
        "evidence_logged_before_send failed_scan_header_only log_every_foreign_lock orphan_command_entries "
        "payload_digest_check scan_until_stable",
    # a controller's frame
    "worker.session.Session.handle":
        "abort_request_retried ack_range_check ack_refusal_reported answer_from_evidence codec_before_compare "
        "command_admission durable_negative_answer epoch_check event_ack_recovery finished_record_answer link_order "
        "payload_digest_check record_equality unfinished_is_final welcome_binding welcome_catalogue_check "
        "worker_refuses_live_predecessor",
    # a start with marked aborts
    "worker.commands.Commands.reissue":
        "abort_reissued_at_start abort_request_retried reissue_every_start",
    # ingestion
    "worker.ingest.Ingestor.run":
        "completion_built_from_evidence final_mark_equals_source ingest_within_mark mark_required never_started_tuple "
        "prefix_verified_before_send record_equality",
    # launches
    "worker.launch.Launches.run":
        "epoch_check no_start_without_frame",
    # the launcher process
    "launcher.server.main":
        "abort_effect_per_id launcher_probe_serialized launcher_scoped launcher_start_reconcile "
        "lock_held_across_decision pidfd_signal probe_before_never_started retry_keeps_command_id run_root_binding "
        "signal_proves_abort starting_before_spawn unmatched_exit_ambiguous",
    # a launcher start
    "launcher.launcher.Launcher.open":
        "launcher_scoped launcher_start_reconcile lock_held_across_decision probe_before_never_started",
    # a worker's request
    "launcher.launcher.Launcher.handle":
        "abort_effect_per_id launcher_probe_serialized lock_held_across_decision pidfd_signal "
        "probe_before_never_started retry_keeps_command_id run_root_binding signal_proves_abort starting_before_spawn "
        "unmatched_exit_ambiguous",
    # a look at the launcher's children
    "launcher.launcher.Launcher.poll":
        "signal_proves_abort unmatched_exit_ambiguous",
}

# -- what writes the catalogue: each function that constructs a `Write`, and each that calls one --

# handed to `.transition(` by the one function that calls it
HANDED: dict[str, str] = {
    "controller.admin_server.Admin._register.decide": "controller.admin_server.Admin._register",
    "controller.admin_server.Admin._submit.decide": "controller.admin_server.Admin._submit",
    "controller.assignments._assign": "controller.assignments.dispatch",
    "controller.assignments._resume": "controller.assignments.resume",
    "controller.classification.receive.decide": "controller.classification.receive",
    "controller.commands._bind": "controller.commands.request",
    "controller.delivery.record_disconnect.decide": "controller.delivery.record_disconnect",
    "controller.manifest_transition.apply_hello.decide": "controller.manifest_transition.apply_hello",
}
# called only by the writers named
CALLERS: dict[str, str] = {
    "controller.classification.classify": "receive.decide",
    "controller.manifest_transition._judge": "apply_hello.decide",
    "controller.manifest_entries.judge_entries": "controller.manifest_transition._judge",
    "controller.manifest_entries._Entries.apply": "_Entries.judge_records judge_entries",
    "controller.manifest_entries._Entries.judge_records": "judge_entries",
    "controller.stop_holds.stop_writes": "controller.classification.classify controller.manifest_transition._judge",
    "controller.stop_holds.hold_writes": "controller.classification.classify"
    " controller.manifest_entries.judge_entries",
    "controller.completion.advertise_writes": "controller.manifest_entries._Entries.apply",
    "controller.completion.commit_writes": "controller.manifest_entries._Entries.apply"
    " controller.assignments._finished_writes",
    "controller.completion.reached_writes": "controller.events.commit_writes",
    "controller.completion._verdict": "commit_writes reached_writes",
    "controller.events.commit_writes": "controller.assignments.receive_frame.ordinary",
    "controller.assignments._finished_writes": "receive_frame.ordinary",
    "controller.assignments._result_writes": "receive_frame.ordinary",
}
# handed by the first function to the second as that keyword, which only writers there call
CALLBACKS: dict[str, tuple[str, str, str]] = {
    "controller.assignments.receive_frame.ordinary": (
        "controller.assignments.receive_frame", "controller.classification.receive", "ordinary",
    ),
}
# the fake engine stands for the engine, so no line of the package asks about these
ENGINE_GUARDS = {"source_before_identity"}
LEDGER_COMMIT = "controller.ledger.Ledger._commit"
# the statements no `Write` holds: the ledger's own generation and what runs before there is a ledger
OUTSIDE_THE_LEDGER = (LEDGER_COMMIT, "store.catalogue.create_catalogue", "store.catalogue.migrate")
# those two, and what may call them
BEFORE_THE_LEDGER: dict[str, str] = {
    "store.catalogue.create_catalogue": "controller.start.init_catalogue",
    "store.catalogue.migrate": "store.catalogue.create_catalogue controller.start.open_catalogue",
}


# ---- the checks -------------------------------------------------------------------------------------


def module_of(scope: str, package: Package) -> str:
    parts = scope.split(".")
    return next(m for n in range(len(parts), 0, -1) if (m := ".".join(parts[:n])) in package.sources)


def spelled(caller: str, item: str, package: Package) -> str:
    """A table's name for a callee, in full."""
    if item.startswith(".") or any(item.startswith(f"{module}.") for module in package.sources if "." in module):
        return item
    return f"{module_of(caller, package)}.{item}"


def declared_calls(package: Package) -> list[tuple[str, str]]:
    return [
        (caller, spelled(caller, item, package))
        for caller, listed in CALLS.items()
        for item in listed.split()
        if not item.startswith("!")
    ]


def declared_asks() -> dict[tuple[str, str], int]:
    """(caller, guard) -> how many times it asks."""
    found = {}
    for caller, listed in CALLS.items():
        for item in listed.split():
            if item.startswith("!"):
                guard, _, times = item[1:].partition("*")
                found[caller, guard] = int(times or 1)
    return found


def call_problems(package: Package) -> list[str]:
    """What `CALLS` says and the source does not, and each ask of the seam `CALLS` does not say."""
    found = [f"{caller} no longer calls {callee}" for caller, callee in declared_calls(package)
             if not package.calls(caller, callee)]
    declared = declared_asks()
    asks = {(name, guard): times for name, one in package.functions.items() for guard, times in one.asks.items()}
    for caller, guard in sorted(set(declared) | set(asks)):
        there, listed = asks.get((caller, guard), 0), declared.get((caller, guard), 0)
        if there != listed:
            found.append(f"{caller} asks about {guard} {there} times, not {listed}")
    return found


def reached(package: Package, entry: str) -> set[str]:
    """The guards `entry` comes to along the declared calls the source still makes."""
    callees: dict[str, list[str]] = {}
    for caller, callee in declared_calls(package):
        if package.calls(caller, callee):
            callees.setdefault(caller, []).append(callee)
    asks = declared_asks()
    seen, waiting = set(), [entry]
    while waiting:
        name = waiting.pop()
        if name not in seen:
            seen.add(name)
            waiting += callees.get(name, [])
    return {guard for caller, guard in asks if caller in seen and package.functions.get(caller, Function()).asks[guard]}


def reach_problems(package: Package) -> list[str]:
    found = []
    for entry, guards in ENTRIES.items():
        there = reached(package, entry)
        found += [f"{entry} no longer reaches {guard}" for guard in guards.split() if guard not in there]
    return found


def write_problems(package: Package) -> list[str]:
    """Each way a P.1 table could be written outside a ledger transition."""
    found = []
    for scope, table, held in package.statements:
        if (table in CATALOGUE_TABLES or table == "?") and not held and scope not in OUTSIDE_THE_LEDGER:
            found.append(f"{scope} writes {table} outside a Write")
    declared = {*HANDED, *CALLERS, *CALLBACKS}
    for name, one in package.functions.items():
        if one.constructs_write and name not in declared:
            found.append(f"{name} constructs a Write and is declared no writer")
        found += [f"{name} runs statements by {ref}" for ref in one.refs
                  if ref.endswith((".executescript", ".executemany"))]
    for writer, caller in HANDED.items():
        holder = package.functions.get(caller, Function())
        if not package.calls(caller, writer):
            found.append(f"{caller} no longer calls {writer}")
        if writer not in holder.transition_refs:
            found.append(f"{caller} hands {writer} to no transition")
        elsewhere = package.who_calls(writer) - {caller}
        if writer in holder.other_refs:
            elsewhere.add(caller)
        found += [f"{other} calls {writer} outside a transition" for other in sorted(elsewhere)]
    for writer, callers in CALLERS.items():
        listed = {spelled(writer, caller, package) for caller in callers.split()}
        found += [f"{caller} no longer calls {writer}" for caller in sorted(listed) if not package.calls(caller, writer)]
        found += [f"{other} calls {writer} outside a transition" for other in sorted(package.who_calls(writer) - listed)]
    for writer, (holder, receiver, parameter) in CALLBACKS.items():
        keywords = package.functions.get(holder, Function()).keyword_refs
        if (receiver, parameter, writer) not in keywords:
            found.append(f"{holder} no longer calls {writer}")
        found += [f"{other} calls {writer} outside a transition"
                  for other in sorted(package.who_calls(writer) - {holder})]
        users = {name for name, one in package.functions.items()
                 if (name == receiver or name.startswith(f"{receiver}.")) and f".{parameter}" in one.refs}
        if not users:
            found.append(f"{receiver} no longer calls its {parameter}")
        found += [f"{user} calls {writer} outside a transition" for user in sorted(users - declared)]
    for writer, allowed in BEFORE_THE_LEDGER.items():
        found += [f"{other} calls {writer} with a ledger about"
                  for other in sorted(package.who_calls(writer) - set(allowed.split()))]
    return found


@pytest.fixture(scope="module")
def package() -> Package:
    return Package(package_sources())


def test_each_declared_call_is_there_and_each_guard_asked_is_declared(package: Package) -> None:
    assert call_problems(package) == []


def test_each_entry_point_reaches_its_guards(package: Package) -> None:
    assert reach_problems(package) == []


def test_each_writer_of_a_catalogue_table_is_called_only_from_a_transition(package: Package) -> None:
    assert write_problems(package) == []


def test_every_guard_is_required_of_an_entry_point(package: Package) -> None:
    required = {guard for guards in ENTRIES.values() for guard in guards.split()}
    assert required == {guard for _, guard in declared_asks()} == set(GUARDS) - ENGINE_GUARDS
    assert not ENGINE_GUARDS & {guard for one in package.functions.values() for guard in one.asks}


def test_every_declared_caller_is_reached_from_an_entry_point(package: Package) -> None:
    calls = declared_calls(package)
    seen: set[str] = set()
    waiting = list(ENTRIES)
    while waiting:
        name = waiting.pop()
        if name not in seen:
            seen.add(name)
            waiting += [callee for caller, callee in calls if caller == name]
    assert sorted(set(CALLS) - seen) == []


def test_every_declared_writer_leads_to_a_transition(package: Package) -> None:
    """The callers of a writer are writers themselves, and none only of each other."""
    led = {*HANDED, *CALLBACKS}
    while more := {writer for writer, callers in CALLERS.items() if writer not in led
                   and {spelled(writer, caller, package) for caller in callers.split()} <= led}:
        led |= more
    assert sorted(set(CALLERS) - led) == []


# ---- the planted removals ------------------------------------------------------------------------------


def planted(package: Package, scope: str, change) -> Package:
    """The package with `change` made to the nodes of `scope` in a copy of its module, which alone is
    read again. `change` returns how much it changed."""
    module = module_of(scope, package)
    tree = ast.parse(package.sources[module])
    resolver = Resolver(tree, module)
    roots = [root for root in resolver.scopes[scope][0] if not isinstance(root, (*_DEFS, ast.ClassDef))]
    assert change(resolver, [node for root in roots for node in own_nodes(root)]), "nothing was planted"
    copy = package.changed(module, ast.unparse(tree))
    assert [name for name in copy.read if copy.read[name] is not package.read[name]] == [module]
    return copy


def without_call(package: Package, scope: str, callee: str) -> Package:
    def change(resolver: Resolver, nodes: list[ast.AST]) -> int:
        calls = [node for node in nodes
                 if (ref := resolver.reference(node, scope)) is not None and package.names(ref, callee)]
        for node in calls:
            setattr(node, "id" if isinstance(node, ast.Name) else "attr", REMOVED)
        return len(calls)

    return planted(package, scope, change)


def without_ask(package: Package, scope: str, guard: str, which: int) -> Package:
    def change(resolver: Resolver, nodes: list[ast.AST]) -> int:
        asks = [one for node in nodes for one in asked(node) if one.value == guard]
        asks[which].value = REMOVED
        return 1

    return planted(package, scope, change)


def without_transition(package: Package, scope: str, writer: str) -> Package:
    def change(resolver: Resolver, nodes: list[ast.AST]) -> int:
        handing = [
            node for node in nodes
            if isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "transition"
            and any(resolver.reference(one, scope) == writer for arg in node.args for one in own_nodes(arg))
        ]
        for node in handing:
            node.func.attr = REMOVED
        return len(handing)

    return planted(package, scope, change)


def required_calls() -> list:
    """Every declared call, the writers' among them, as (caller, callee)."""
    sources = Package(package_sources())
    found = declared_calls(sources)
    found += [(caller, writer) for writer, caller in HANDED.items()]
    found += [(spelled(writer, caller, sources), writer)
              for writer, callers in CALLERS.items() for caller in callers.split()]
    found += [(holder, writer) for writer, (holder, _, _) in CALLBACKS.items()]
    return [pytest.param(caller, callee, id=f"{caller}>{callee}") for caller, callee in sorted(set(found))]


@pytest.mark.parametrize("caller, callee", required_calls())
def test_a_removed_call_is_reported(package: Package, caller: str, callee: str) -> None:
    copy = without_call(package, caller, callee)
    assert f"{caller} no longer calls {callee}" in call_problems(copy) + write_problems(copy)


@pytest.mark.parametrize(
    "caller, guard, which",
    [pytest.param(caller, guard, which, id=f"{caller}!{guard}-{which}")
     for (caller, guard), times in sorted(declared_asks().items()) for which in range(times)],
)
def test_a_removed_ask_is_reported(package: Package, caller: str, guard: str, which: int) -> None:
    times = declared_asks()[caller, guard]
    copy = without_ask(package, caller, guard, which)
    assert f"{caller} asks about {guard} {times - 1} times, not {times}" in call_problems(copy)


@pytest.mark.parametrize("writer", sorted(HANDED))
def test_a_removed_transition_is_reported(package: Package, writer: str) -> None:
    caller = HANDED[writer]
    assert f"{caller} hands {writer} to no transition" in write_problems(without_transition(package, caller, writer))


def test_a_receiver_that_drops_its_callback_is_reported(package: Package) -> None:
    for _, receiver, parameter in CALLBACKS.values():
        copy = without_call(package, f"{receiver}.decide", f".{parameter}")
        assert f"{receiver} no longer calls its {parameter}" in write_problems(copy)


def test_an_entry_point_cut_off_from_a_guard_is_reported(package: Package) -> None:
    copy = without_call(package, "controller.assignments.dispatch", "controller.assignments._assign")
    # `submit` comes to it on its own way, a worker's link only through the dispatch
    assert reach_problems(copy) == ["controller.links.serve_link no longer reaches owner_check"]
    copy = without_call(package, "controller.links.serve_link", "controller.links.accept_hello")
    assert "controller.links.serve_link no longer reaches impostor_refused" in reach_problems(copy)


def appended(package: Package, module: str, code: str) -> Package:
    return package.changed(module, f"{package.sources[module]}\n\n{code}\n")


@pytest.mark.parametrize(
    "module, code, reported",
    [
        pytest.param(
            "controller.events",
            "def sneak(view, run):\n    return completion.reached_writes(view, run, 1, 1)",
            "controller.events.sneak calls controller.completion.reached_writes outside a transition",
            id="a_writer_called_outside",
        ),
        pytest.param(
            "controller.commands",
            "def sneak(view, controller):\n    return _bind(view, controller, 'c', 'r', 'k', '{}')",
            "controller.commands.sneak calls controller.commands._bind outside a transition",
            id="a_transition_function_called_directly",
        ),
        pytest.param(
            "controller.delivery",
            "def sneak(conn):\n    conn.execute('DELETE FROM holds')",
            "controller.delivery.sneak writes holds outside a Write",
            id="a_statement_of_its_own",
        ),
        pytest.param(
            "store.listing",
            "def sneak(conn, table):\n    conn.execute(f'UPDATE {table} SET run_id = 1')",
            "store.listing.sneak writes ? outside a Write",
            id="a_statement_of_an_unsaid_table",
        ),
        pytest.param(
            "controller.delivery",
            "def sneak():\n    return Write('DELETE FROM holds')",
            "controller.delivery.sneak constructs a Write and is declared no writer",
            id="an_undeclared_writer",
        ),
        pytest.param(
            "controller.start",
            "def sneak(conn):\n    store.migrate(conn)",
            "controller.start.sneak calls store.catalogue.migrate with a ledger about",
            id="a_migration_beside_the_ledger",
        ),
    ],
)
def test_a_planted_write_outside_a_transition_is_reported(
    package: Package, module: str, code: str, reported: str
) -> None:
    assert reported in write_problems(appended(package, module, code))


def test_a_planted_ask_no_table_names_is_reported(package: Package) -> None:
    copy = appended(package, "controller.delivery", "def sneak():\n    return seam.enabled('stop_admission')")
    assert call_problems(copy) == ["controller.delivery.sneak asks about stop_admission 1 times, not 0"]
