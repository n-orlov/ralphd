"""The controller's side of the admin interface (PRD Decision 9; the wire is ``ralphd.dist.admin``).

`Admin.handle` answers one request line. What mutates goes through one ledger transition, what reads
runs under the ledger lock, so an answer never shows half a transition. The stop refuses every verb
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
from ralphd.dist.controller import assignments, commands
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Decision, Ledger, View, Write
from ralphd.dist.controller.stop_holds import held_causes, stop_causes
from ralphd.dist.protocol import codec, engine_records, names, seam
from ralphd.dist.store import backup, listing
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
        self._verbs: dict[str, Callable[[Arguments], Awaitable[Arguments]]] = {
            "register": self._register,
            "submit": self._submit,
            "resume": self._resume,
            "command": self._command,
            "abort": self._abort,
            "runs": functools.partial(self._list, "runs"),
            "jobs": functools.partial(self._list, "jobs"),
            "assignments": functools.partial(self._list, "assignments"),
            "events": functools.partial(self._list, "events"),
            "nodes": self._nodes,
            "catalogue": self._catalogue,
            "backup": self._backup,
        }

    async def handle(self, line: bytes | str) -> dict[str, Any]:
        """The reply to one request line."""
        try:
            verb, arguments = admin.decode_request(line)
            answer = await self._verbs[verb](arguments)
        except (admin.Refused, listing.ListingRefused, backup.BackupRefused) as refused:
            return admin.refusal(refused.reason)
        return {"ok": True, **answer}

    async def _register(self, arguments: Arguments) -> Arguments:
        node, identity = arguments["node"], arguments["identity"]
        if not node or not identity:
            raise admin.Refused("bad_request", "node and identity are non-empty")
        if names.too_long(node) or names.too_long(identity):
            raise admin.Refused("bad_request", f"node and identity are each {names.BOUND}")

        def decide(view: View) -> Decision:
            _refuse_under_stop(view)
            if view.one("SELECT 1 FROM nodes WHERE name = ?", (node,)):
                raise admin.Refused("node_registered")
            if view.one("SELECT 1 FROM nodes WHERE installation = ?", (identity,)):
                raise admin.Refused("identity_registered")
            return Decision([
                Write(
                    "INSERT INTO nodes (name, installation, registered_generation) VALUES (?, ?, ?)",
                    (node, identity, view.next_generation),
                )
            ])

        self.ledger.transition(decide)
        return {"node": node}

    async def _submit(self, arguments: Arguments) -> Arguments:
        run, payload, node = arguments["run"], arguments["payload"], arguments.get("node")
        if not engine_records.is_run_id(run):
            raise admin.Refused("bad_run")
        if not isinstance(payload, dict) or node == "":
            raise admin.Refused("bad_request", "payload is an object, node a name or null")
        if node is not None and names.too_long(node):
            raise admin.Refused("bad_request", f"node is {names.BOUND}")
        data = codec.canonical_dumps(payload)
        job = uuid.uuid4().hex

        def decide(view: View) -> Decision:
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
            return Decision([
                Write(
                    "INSERT INTO jobs (job_id, payload, payload_sha256, node, run_id, submitted_generation)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (job, data, hashlib.sha256(data).hexdigest(), node, run, view.next_generation),
                ),
                Write("INSERT INTO queue (job_id, node) VALUES (?, ?)", (job, node)),
            ])

        self.ledger.transition(decide)
        assignments.dispatch(self.controller, self.ledger)
        return {"job": job, "run": run}

    async def _resume(self, arguments: Arguments) -> Arguments:
        run = arguments["run"]
        if not engine_records.is_run_id(run):
            raise admin.Refused("bad_run")
        if "payload" in arguments and not isinstance(arguments["payload"], dict):
            raise admin.Refused("bad_request", "payload is an object")
        data = codec.canonical_dumps(arguments["payload"]) if "payload" in arguments else None
        assignment, epoch = assignments.resume(self.controller, self.ledger, run, data)
        return {"run": run, "assignment": assignment, "epoch": epoch}

    async def _command(self, arguments: Arguments) -> Arguments:
        command, run, kind = arguments["id"], arguments["run"], arguments["kind"]
        # an abort is its own verb, with its own admission
        if not command or not kind or kind == commands.ABORT:
            raise admin.Refused("bad_request", "id and kind are non-empty, and kind is no abort")
        if not engine_records.is_run_id(run):
            raise admin.Refused("bad_run")
        if not isinstance(arguments["arguments"], dict):
            raise admin.Refused("bad_request", "arguments is an object")
        return await self._bound(command, run, kind, codec.canonical_arguments(arguments["arguments"]))

    async def _abort(self, arguments: Arguments) -> Arguments:
        command, run = arguments["id"], arguments["run"]
        if not command:
            raise admin.Refused("bad_request", "id is non-empty")
        if not engine_records.is_run_id(run):
            raise admin.Refused("bad_run")
        return await self._bound(command, run, commands.ABORT, codec.canonical_arguments({}))

    async def _bound(self, command: str, run: str, kind: str, data: bytes) -> Arguments:
        """Bind the id, or find it bound, send it, and answer with what it gets in time."""
        if len(data) + len(command.encode()) + len(kind.encode()) > commands.MAX_COMMAND_BYTES:
            raise admin.Refused("bad_request", "id, kind and arguments are too long for a frame")
        commands.request(self.controller, self.ledger, command, run, kind, data.decode())
        return commands.reply(command, await commands.answered(self.controller, self.ledger, command))

    async def _list(self, kind: str, arguments: Arguments) -> Arguments:
        page = self.ledger.read(
            lambda view: listing.list_page(
                view, kind, limit=arguments.get("limit"), cursor=arguments.get("cursor"), run_id=arguments.get("run")
            )
        )
        return {"items": list(page.items), "cursor": page.next_cursor}

    async def _nodes(self, arguments: Arguments) -> Arguments:
        def look(view: View) -> list[dict[str, Any]]:
            registered = dict(view.rows("SELECT name, installation FROM nodes"))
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
                    "eligible": current is not None and current.eligible,
                    "link": None if current is None else current.link,
                    "disconnects": [{"link": link, "cause": cause, "at": at} for link, cause, at in reversed(last)],
                })
            return found

        return {"items": self.ledger.read(look)}

    async def _catalogue(self, arguments: Arguments) -> Arguments:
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

        return self.ledger.read(look)

    async def _backup(self, arguments: Arguments) -> Arguments:
        # in a thread: the controller goes on committing while the copy is taken
        try:
            target = await asyncio.to_thread(backup.backup, self.catalogue, arguments["path"])
        except (OSError, sqlite3.Error, CatalogueUnsupported) as exc:
            raise admin.Refused("backup_failed", str(exc)) from None
        return {"path": os.fspath(target)}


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
