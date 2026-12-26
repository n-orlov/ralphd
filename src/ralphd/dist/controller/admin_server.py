"""The controller's side of the admin interface (PRD Decision 9; the wire is ``ralphd.dist.admin``).

`Admin.handle` answers one request line. It judges the line in the order of B.2: the credential
(``ralphd.dist.controller.credentials``), which gives the principal, the policy on the line's action
(``ralphd.dist.controller.policy``), the shape. Under ``auth: token`` a line without its token is nobody's
[``socket_needs_principal``], and an `abort` or a `command` is refused ``command_unavailable`` right after
the policy (``policy.unavailable``).
A write then is one request (principal, action, target, canonical arguments, request id), which the
ledger's transition takes whole, so what is performed is what was authorized
[``authorized_is_performed``]. The transition commits the write's effect, its request binding and its
audit row (``ralphd.dist.controller.writes``), and `backup` goes through two; what reads
runs under the ledger lock, so an answer never shows half a transition, and judges the credential again
in that snapshot (``ralphd.dist.controller.authority``). A refused read, and a failure to authenticate,
are counted (``ralphd.dist.controller.refusals``). The stop refuses every verb
that mutates [``stop_admission``] and answers the rest; a run's hold refuses what would act on that
run [``hold_admission``]. No verb clears a stop or a hold.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import os
import sqlite3
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from ralphd.dist import admin
from ralphd.dist.controller import (
    assignments,
    audit,
    authority,
    commands,
    credentials,
    delivery,
    enrolment,
    node_keys,
    policy,
    writes,
)
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Decision, Ledger, View, Write
from ralphd.dist.controller.stop_holds import held_causes, stop_causes
from ralphd.dist.protocol import codec, engine_records, names, seam
from ralphd.dist.protocol import line as wire
from ralphd.dist.store import backup, listing, schema2
from ralphd.dist.store.catalogue import CatalogueUnsupported

# what SQLite can store in one row (10^9 bytes), less room for the row's other columns: a payload
# filling a longer line could not be committed. It is no judgement of a payload, which is the launcher's to make
MAX_REQUEST_BYTES = 10**9 - (1 << 20)
MAX_DISCONNECTS = 64

Arguments = dict[str, Any]


def _refuse_under_stop(view: View) -> None:
    if stop_causes(view) and seam.enabled("stop_admission"):
        raise admin.Refused("stopped")


class Admin:
    def __init__(self, controller: Controller, ledger: Ledger, *, catalogue: str) -> None:
        self.controller = controller
        self.ledger = ledger
        self.catalogue = catalogue
        # each takes the line and its principal; a write's makes the one request of them
        self._verbs: dict[str, Callable[[wire.Line, audit.Principal], Awaitable[Arguments]]] = {
            "register": self._write,
            "submit": self._write,
            "resume": self._write,
            "command": self._write,
            "abort": self._write,
            "runs": functools.partial(self._list, "runs"),
            "jobs": functools.partial(self._list, "jobs"),
            "assignments": functools.partial(self._list, "assignments"),
            "events": functools.partial(self._list, "events"),
            "nodes": self._nodes,
            "catalogue": self._catalogue,
            "backup": self._write,
        }
        # what performs each action that writes and is not of the command family
        self._effects: dict[str, Callable[[audit.Request], Awaitable[Arguments]]] = {
            "register": self._register,
            "submit": self._submit,
            "resume": self._resume,
            "backup": self._backup,
        }

    async def handle(self, line: bytes | str) -> dict[str, Any]:
        """The reply to one request line."""
        try:
            arguments = self._read(line)
            principal = self._authenticate(arguments)
            verb = arguments.verb
            if verb not in self._verbs:
                raise admin.Refused("unknown_verb")
            try:
                answer = await self._verbs[verb](arguments, principal)
            except (wire.LineRefused, admin.Refused, listing.ListingRefused) as refused:
                if verb not in wire.WRITE_VERBS:  # a write's refusal has its own row
                    self._tally(_refused_read(arguments, principal), refused.reason)
                raise
        except (wire.LineRefused, admin.Refused, listing.ListingRefused, backup.BackupRefused) as refused:
            return admin.refusal(refused.reason)
        return {"ok": True, **answer}

    def _tally(self, request: audit.Request, reason: str) -> None:
        self.controller.refusals.tally(self.ledger, request, reason)

    def _read(self, line: bytes | str) -> wire.Line:
        """The line's envelope; the refusal of one that names a write by `local` has its row, and that of
        any other that names a write or a read, or has a credential, is counted."""
        try:
            return wire.decode_envelope(line)
        except wire.LineRefused as refused:
            # no credential of such a line is judged: under `auth: token` its sender is nobody
            local = self.controller.auth == "none"
            asked = wire.refused_write(line)
            if asked is not None and local:
                request = _refused_request(asked, audit.LOCAL, wire.refused_arguments(line))
                writes.refused(self.controller, self.ledger, request, refused.reason)
            elif asked is not None:
                self._tally(_unauthenticated(asked), refused.reason)
            elif wire.carries_token(line):
                self._tally(audit.Request(None, "socket"), refused.reason)
            elif (verb := wire.refused_read(line)) is not None:
                who = audit.LOCAL if local else None
                self._tally(audit.Request(who, "socket", policy.VERB_ACTIONS.get(verb)), refused.reason)
            raise

    def _authenticate(self, asked: wire.Line) -> audit.Principal:
        """The line's principal (B.2 step 1), before anything else of it is interpreted; a failure is
        counted."""
        presented = credentials.from_line(asked.token)

        def judged(view: View) -> audit.Principal:
            # the socket's file mode is no authority: a line without a token is judged like any other.
            # Disabled, it is `local`, whatever the mode
            if not presented.given and not seam.enabled("socket_needs_principal"):
                return audit.LOCAL
            return credentials.judge(view, presented, auth=self.controller.auth, now=self.controller.clock.time())

        try:
            return self.ledger.read(judged)
        except admin.Refused as refused:
            self._tally(_unauthenticated(asked), refused.reason)
            raise

    def _snapshot(self, principal: audit.Principal, look: Callable[[View], Any]) -> Any:
        """A read's catalogue snapshot, its credential judged again in it (B.2 step 4)."""

        def judged(view: View) -> Any:
            authority.still_holds(view, principal, now=self.controller.clock.time())
            return look(view)

        return self.ledger.read(judged)

    def _authorize(self, asked: wire.Line, principal: audit.Principal) -> None:
        """The policy on the line's action (B.2 step 2), before its shape is judged."""
        run = asked.args.get("run")
        action = policy.action_of(asked)
        if action is not None and not policy.allowed(principal, action, run if isinstance(run, str) else None):
            raise admin.Refused("not_allowed")

    def _asked(self, asked: wire.Line, principal: audit.Principal) -> Arguments:
        """A read's typed arguments, the policy judged first."""
        self._authorize(asked, principal)
        return wire.decode_args(asked, policy.KINDS)

    def _written(self, asked: wire.Line, principal: audit.Principal) -> audit.Request:
        """A write's request, the policy and then its shape judged; a refusal of either has its row."""
        try:
            self._authorize(asked, principal)
            self._offered(asked)
            return _request(asked, principal, wire.decode_args(asked, policy.KINDS))
        except (wire.LineRefused, admin.Refused) as refused:
            given = codec.canonical_dumps(asked.args["arguments"]) if "arguments" in asked.args else b""
            writes.refused(self.controller, self.ledger, _refused_request(asked, principal, given), refused.reason)
            raise

    def _offered(self, asked: wire.Line) -> None:
        """Refuse, right after the policy, an action that is offered to nobody: before its shape, its
        id or its run is looked at, so that nothing is bound, looked up or sent."""
        action = policy.action_of(asked)
        if action is not None and policy.unavailable(action, auth=self.controller.auth):
            raise admin.Refused("command_unavailable")

    async def _write(self, asked: wire.Line, principal: audit.Principal) -> Arguments:
        """Perform the request of a write."""
        request = self._written(asked, principal)
        action = request.action
        assert action is not None
        # what is done is what was authorized; disabled, it is what the verb is named for
        if not seam.enabled("authorized_is_performed") and asked.verb != "command":
            action = asked.verb
        if action in schema2.COMMAND_ACTIONS:
            return await self._bound(request)
        return await self._effects[action](request)

    def _commit(self, request: audit.Request, *, effect: Callable[[View, str], tuple[list[Write], Any]]) -> writes.Done:
        """The transition of a write that ends in its commit: `effect(view, at)` returns its writes
        and its answer, or raises its refusal."""

        def decide(view: View, at: str) -> Decision:
            found = writes.earlier(view, request)
            if found is not None:
                replay = audit.replay_rows(request, at=at, state=found.state)
                return Decision(replay, [writes.Done(found.outcome, replayed=True)])
            made, answer = effect(view, at)
            made += audit.acceptance_rows(view, request, at=at, outcome=answer)
            return Decision(made, [writes.Done(answer)])

        return writes.commit(self.controller, self.ledger, request, judge=decide)

    async def _register(self, request: audit.Request) -> Arguments:
        """A new name, or the first key of a node that never had one. Without a public key only under
        ``node_auth: none``. A key ends the node's link and closes its open enrolment token."""
        node, identity = request.target, request.given["identity"]
        public = request.given.get("public_key")
        key = None if public is None else node_keys.parse(public)

        def register(view: View, at: str) -> tuple[list[Write], Arguments]:
            _refuse_under_stop(view)
            made: list[Write] = []
            found = view.one("SELECT installation, revoked_generation FROM nodes WHERE name = ?", (node,))
            if found is not None:
                # a registration is never replaced: only a keyless node takes a key, its first
                keyless = found[1] is None and not view.one("SELECT 1 FROM node_keys WHERE node = ?", (node,))
                if key is None or not keyless or found[0] != identity:
                    raise admin.Refused("node_registered")
            else:
                if view.one("SELECT 1 FROM nodes WHERE installation = ?", (identity,)):
                    raise admin.Refused("identity_registered")
                made.append(Write(
                    "INSERT INTO nodes (name, installation, registered_generation) VALUES (?, ?, ?)",
                    (node, identity, view.next_generation),
                ))
            if key is None:
                if self.controller.node_auth != "none":
                    raise admin.Refused("node_key_missing")
                return made, {"node": node}
            if view.one("SELECT 1 FROM node_keys WHERE key_id = ?", (key.key_id,)):  # another node's, dead or not
                raise admin.Refused("key_not_acceptable")
            made.append(Write(
                "INSERT INTO node_keys (key_id, node, public_key, current, created_generation) VALUES (?, ?, ?, 1, ?)",
                (key.key_id, node, key.hex, view.next_generation),
            ))
            if seam.enabled("key_change_closes_tokens"):
                made.append(enrolment.close_open(node))
            return made, {"node": node}

        done = self._commit(request, effect=register)
        if key is not None and not done.replayed:
            delivery.key_changed(self.controller, self.ledger, node)  # nothing awaited since the commit
        return done.answer

    async def _submit(self, request: audit.Request) -> Arguments:
        run, node = request.target, request.given.get("node")
        data = codec.canonical_dumps(request.given["payload"])
        job = uuid.uuid4().hex

        def submit(view: View, at: str) -> tuple[list[Write], Arguments]:
            _refuse_under_stop(view)
            if held_causes(view, run) and seam.enabled("hold_admission"):
                raise admin.Refused("held")
            # a run belongs to one job for good: its first
            owned = view.one(
                "SELECT 1 FROM jobs WHERE run_id = ?"
                " UNION ALL SELECT 1 FROM runs WHERE run_id = ? AND owner_job IS NOT NULL",
                (run, run),
            )
            if owned and seam.enabled("owner_check"):
                raise admin.Refused("run_owned")
            return [
                Write(
                    "INSERT INTO jobs (job_id, payload, payload_sha256, node, run_id, submitted_generation)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (job, data, hashlib.sha256(data).hexdigest(), node, run, view.next_generation),
                ),
                Write("INSERT INTO queue (job_id, node) VALUES (?, ?)", (job, node)),
            ], {"job": job, "run": run}

        made = self._commit(request, effect=submit)
        if not made.replayed:
            assignments.dispatch(self.controller, self.ledger)
        return made.answer

    async def _resume(self, request: audit.Request) -> Arguments:
        run = request.target
        assert run is not None
        data = codec.canonical_dumps(request.given["payload"]) if "payload" in request.given else None
        eligible = frozenset(name for name, link in self.controller.links.items() if link.eligible)
        given: list[str] = []  # the node of the assignment made

        def resume(view: View, at: str) -> tuple[list[Write], Arguments]:
            made = assignments.resume_decision(view, eligible, run, data)
            [(node, assignment, epoch)] = made.effects
            given.append(node)
            return list(made.writes), {"run": run, "assignment": assignment, "epoch": epoch}

        made = self._commit(request, effect=resume)
        if not made.replayed:
            assignments.hand_out(
                self.controller, self.ledger, given[-1], made.answer["assignment"], assignments.ASSIGNMENT
            )
        return made.answer

    async def _bound(self, request: audit.Request) -> Arguments:
        """A command or an abort: bind the id, or find it bound, send it, and answer with what it gets
        in time."""
        command = request.request_id
        assert command is not None
        commands.bind(self.controller, self.ledger, request)
        return commands.reply(command, await commands.answered(self.controller, self.ledger, command))

    async def _list(self, kind: str, asked: wire.Line, principal: audit.Principal) -> Arguments:
        arguments = self._asked(asked, principal)
        page = self._snapshot(
            principal,
            lambda view: listing.list_page(
                view, kind, limit=arguments.get("limit"), cursor=arguments.get("cursor"), run_id=arguments.get("run")
            )
        )
        return {"items": list(page.items), "cursor": page.next_cursor}

    async def _nodes(self, asked: wire.Line, principal: audit.Principal) -> Arguments:
        self._asked(asked, principal)
        def look(view: View) -> list[dict[str, Any]]:
            registered = dict(view.rows("SELECT name, installation FROM nodes"))
            revoked = {name for (name,) in view.rows("SELECT name FROM nodes WHERE revoked_generation IS NOT NULL")}
            # an unregistered name is known only by its disconnect history
            names = set(registered).union(name for (name,) in view.rows("SELECT DISTINCT node FROM node_disconnects"))
            found = []
            for name in sorted(names):
                last = view.rows(
                    "SELECT link, cause, at FROM node_disconnects WHERE node = ? ORDER BY id DESC LIMIT ?",
                    (name, MAX_DISCONNECTS),
                )
                current = self.controller.links.get(name)
                found.append({
                    "node": name,
                    "identity": registered.get(name),
                    "revoked": name in revoked,
                    "eligible": current is not None and current.eligible,
                    "link": None if current is None else current.link,
                    "disconnects": [{"link": link, "cause": cause, "at": at} for link, cause, at in reversed(last)],
                })
            return found

        return {"items": self._snapshot(principal, look)}

    async def _catalogue(self, asked: wire.Line, principal: audit.Principal) -> Arguments:
        self._asked(asked, principal)
        def look(view: View) -> Arguments:
            stop = view.one("SELECT cause, evidence, generation FROM stop WHERE id = 1")
            return {
                "id": view.catalogue_id,
                "generation": view.generation,
                "stop": None if stop is None else {
                    "causes": stop[0].split(","), "evidence": codec.decode(stop[1]), "generation": stop[2],
                },
                "holds": [
                    {"run": run, "cause": cause, "installation": installation,
                     "evidence": codec.decode(evidence), "generation": generation}
                    for run, cause, installation, evidence, generation in view.rows(
                        "SELECT run_id, cause, installation, evidence, generation FROM holds ORDER BY run_id, cause"
                    )
                ],
                "assignments": [
                    {"assignment": assignment, "run": run, "epoch": epoch, "node": node, "delivery": delivery}
                    for assignment, run, epoch, node, delivery in view.rows(
                        "SELECT assignment_id, run_id, epoch, node, delivery FROM assignments"
                        " ORDER BY issue_generation, assignment_id"
                    )
                ],
                "completion_pending": [
                    {"assignment": assignment, "run": run, "epoch": epoch, "tuple": codec.decode(found)}
                    for assignment, run, epoch, found in view.rows(
                        "SELECT assignment_id, run_id, epoch, tuple_json FROM completion_pending"
                        " ORDER BY run_id, epoch"
                    )
                ],
            }

        return self._snapshot(principal, look)

    async def _backup(self, request: audit.Request) -> Arguments:
        """The journalled write: ``started`` commits before the file is made, and its outcome after."""
        command, path = request.request_id, request.given["path"]
        assert command is not None

        def begin(view: View, at: str) -> Decision:
            found = writes.earlier(view, request)
            if found is not None:
                replay = audit.replay_rows(request, at=at, state=found.state)
                return Decision(replay, [writes.Done(found.outcome, replayed=True)])
            try:  # what the path alone is refused for binds nothing
                backup.check_path(self.catalogue, path)
            except backup.BackupRefused as refused:
                raise admin.Refused(refused.reason) from None
            return Decision(audit.backup_started(view, request, at=at), [writes.Done()])

        made = writes.commit(self.controller, self.ledger, request, judge=begin)
        if made.replayed:
            record = made.answer
            if record is None:
                return {"state": "pending"}
        else:
            record = await self._copy(command, path)
        if record["outcome"] == "succeeded":
            return {"path": path}
        if record["outcome"] == audit.INDETERMINATE:
            return {"state": audit.INDETERMINATE}
        raise admin.Refused(record["reason"])

    async def _copy(self, command: str, path: str) -> dict[str, Any]:
        """Make the file of the started backup `command` and record what became of it."""
        outcome, reason = "succeeded", None
        # in a thread: the controller goes on committing while the copy is taken
        try:
            await asyncio.to_thread(backup.backup, self.catalogue, path)
        except backup.BackupRefused as refused:
            outcome, reason = "failed", refused.reason
        except (OSError, sqlite3.Error, CatalogueUnsupported):
            outcome, reason = "failed", "backup_failed"
        at = writes.now(self.controller)

        def finish(view: View) -> Decision:
            return Decision(audit.backup_finished(view, command, at=at, outcome=outcome, reason=reason))

        self.ledger.transition(finish)
        return {"outcome": outcome, "reason": reason}


def dispatched() -> tuple[str, ...]:
    """Every verb an interface dispatches, read from its own table, for the start to judge. Making an
    interface opens and reads nothing, so this one is given no controller and no ledger."""
    nothing: Any = None
    return tuple(Admin(nothing, nothing, catalogue="")._verbs)


def _unauthenticated(asked: wire.Line) -> audit.Request:
    """A line with a credential that is not accepted: of its claims the row holds the action alone."""
    action = None
    if asked.verb == "command":
        kind = asked.args.get("kind")
        action = kind if isinstance(kind, str) and kind in policy.KINDS else None
    else:
        action = policy.VERB_ACTIONS.get(asked.verb)
    return audit.Request(None, "socket", action)


def _refused_read(asked: wire.Line, principal: audit.Principal) -> audit.Request:
    """A refused read of `principal`: its action, and the run it asked about when that is a run's id."""
    run = asked.args.get("run")
    target = run if isinstance(run, str) and engine_records.is_run_id(run) else None
    return audit.Request(principal, "socket", policy.VERB_ACTIONS[asked.verb], target)


def _refused_request(asked: wire.Line, principal: audit.Principal, given: bytes) -> audit.Request:
    """What the row of a write refused before its transition says of it. `given` is what a `command` has as
    its ``arguments``, whatever they are, and empty when it has none; an `abort` never has any."""
    action: str | None = asked.verb or None
    if asked.verb == "command":
        kind = asked.args.get("kind")
        action = kind if isinstance(kind, str) and kind in policy.KINDS else None
    named = asked.args.get("node" if asked.verb == "register" else "run")
    target = named if isinstance(named, str) and asked.verb != "backup" else None
    arguments = given if asked.verb == "command" else codec.canonical_arguments({})
    return audit.Request(principal, "socket", action, target, arguments, asked.request_id)


def _request(asked: wire.Line, principal: audit.Principal, arguments: Arguments) -> audit.Request:
    """The request of a write whose arguments are typed, or the refusal of their shape."""
    verb = asked.verb
    action = policy.action_of(asked)
    assert action is not None  # a command's kind is a string once its arguments are typed
    if verb == "register":
        node, identity = arguments["node"], arguments["identity"]
        if not node or not identity:
            raise admin.Refused("bad_request", "node and identity are non-empty")
        if names.too_long(node) or names.too_long(identity):
            raise admin.Refused("bad_request", f"node and identity are each {names.BOUND}")
        target, given = node, {"identity": identity}
        if "public_key" in arguments:
            try:
                node_keys.parse(arguments["public_key"])
            except node_keys.InvalidPublicKey as exc:
                raise admin.Refused("bad_request", str(exc)) from None
            given["public_key"] = arguments["public_key"]
    elif verb == "backup":
        target, given = None, {"path": arguments["path"]}
    else:
        run = arguments["run"]
        if not engine_records.is_run_id(run):
            raise admin.Refused("bad_run")
        target, given = run, {}
        if verb == "submit":
            payload, node = arguments["payload"], arguments.get("node")
            if not isinstance(payload, dict) or node == "":
                raise admin.Refused("bad_request", "payload is an object, node a name or null")
            if node is not None and names.too_long(node):
                raise admin.Refused("bad_request", f"node is {names.BOUND}")
            given = {"node": node, "payload": payload}
        elif verb == "resume" and "payload" in arguments:
            if not isinstance(arguments["payload"], dict):
                raise admin.Refused("bad_request", "payload is an object")
            given = {"payload": arguments["payload"]}
        elif verb == "command":
            if not isinstance(arguments["arguments"], dict):
                raise admin.Refused("bad_request", "arguments is an object")
            given = arguments["arguments"]
    command = verb in ("command", "abort")
    data = codec.canonical_arguments(given) if command else codec.canonical_dumps(given)
    if command:
        length = len(data) + len((asked.request_id or "").encode()) + len(action.encode())
        if length > commands.MAX_COMMAND_BYTES:
            raise admin.Refused("bad_request", "id, kind and arguments are too long for a frame")
    return audit.Request(principal, "socket", action, target, data, asked.request_id, given=given)


async def _connection(served: Admin, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            try:
                line = await reader.readline()
            except ValueError:  # over the bound: what follows cannot be told apart from its rest
                writer.write(codec.canonical_dumps(admin.refusal("bad_request")) + b"\n")
                await writer.drain()
                break
            if not line.endswith(b"\n"):  # the end, or a request cut off
                break
            writer.write(codec.canonical_dumps(await served.handle(line)) + b"\n")
            await writer.drain()
    except ConnectionError:
        pass
    finally:
        writer.close()


async def serve(served: Admin, socket_path: str) -> asyncio.Server:
    """Serve the admin socket at `socket_path`, mode ``0600``."""
    server = await asyncio.start_unix_server(
        functools.partial(_connection, served), path=socket_path, limit=MAX_REQUEST_BYTES, start_serving=False
    )
    os.chmod(socket_path, 0o600)  # before the socket listens
    await server.start_serving()
    return server
