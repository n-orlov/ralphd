"""The relations version 2 adds to the start consistency check (PRD A.4), beside a1's.

``node_keys``
    a key belongs to a registered node, at most one per node is current, and a revoked node has none.
``enrolment_tokens``
    at most one token per node name is open; a used one, and no other, names a key, of its own node.
``command_requests``
    command bindings that are not legacy and request bindings of commands and aborts match one to one,
    with the same id, principal, run, kind and digest of the canonical arguments.
``request_states``
    a request binding is pending exactly while its command is unanswered or its backup unfinished. A
    command's answer is stored once, in its command binding, so its request binding holds no outcome;
    any other holds one exactly when it is final. A backup is finished exactly when its journal holds a
    second row, which is one, after `started`, by the same principal, and says what the binding holds.
``legacy_ids``
    a command binding has a principal exactly when it is not legacy, and no request id is a legacy
    command id.
``acceptances``
    request bindings and acceptance rows of the audit log match one to one, with the same id,
    principal, action and target; the writes that have no request id are excepted by name. A backup's
    is `started`, and no other write's is.
``principals``
    every principal, the creator of a token included, is a known token or one of B.7's fixed names, a
    node's only in the audit log; and a row for a caller who was not authenticated has none, nor
    anything such a caller claimed but a node name on the worker listener.
``audit_numbers``
    audit numbers are exactly 1..n.
"""

from __future__ import annotations

import hashlib
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping
from typing import Any

from ralphd.dist.protocol import codec
from ralphd.dist.store import schema2

RELATIONS: tuple[str, ...] = (
    "node_keys",
    "enrolment_tokens",
    "command_requests",
    "request_states",
    "legacy_ids",
    "acceptances",
    "principals",
    "audit_numbers",
)

Data = Mapping[str, list[dict[str, Any]]]
Found = Iterator[tuple[str, str]]  # (relation, detail)


def check(data: Data, *, by_installation: bool = False) -> Found:
    """Each violation of a version 2 relation; `data` is every table's rows, their types checked.

    `by_installation`: schema 3, where a node and its key are those of an installation, not of a name.
    """
    yield from _node_keys(data, by_installation)
    yield from _enrolment_tokens(data)
    yield from _command_requests(data)
    yield from _request_states(data)
    yield from _backup_journal(data)
    yield from _legacy_ids(data)
    yield from _acceptances(data)
    yield from _principals(data)
    yield from _audit_numbers(data)


def _node_keys(data: Data, by_installation: bool) -> Found:
    of, registered = ("installation", "installation") if by_installation else ("node", "name")
    nodes = {r[registered]: r for r in data["nodes"]}
    for key in data["node_keys"]:
        node = nodes.get(key[of])
        if node is None:
            yield "node_keys", f"key {key['key_id']} belongs to unregistered node {key['node']}"
        elif node["name"] != key["node"]:
            yield "node_keys", f"key {key['key_id']} is of node {key['node']}, its installation of {node['name']}"
        elif node["revoked_generation"] is not None and key["current"]:
            yield "node_keys", f"revoked node {key['node']} has current key {key['key_id']}"
    for name, n in Counter(k[of] for k in data["node_keys"] if k["current"]).items():
        if n > 1:
            yield "node_keys", f"node {name} has {n} current keys"


def _enrolment_tokens(data: Data) -> Found:
    keys = {k["key_id"]: k["node"] for k in data["node_keys"]}
    for name, n in Counter(t["node"] for t in data["enrolment_tokens"] if t["state"] == "open").items():
        if n > 1:
            yield "enrolment_tokens", f"node {name} has {n} open enrolment tokens"
    for token in data["enrolment_tokens"]:
        ident = f"enrolment token {token['token_id']}"
        if (token["state"] == "used") != (token["key_id"] is not None):
            yield "enrolment_tokens", f"{ident} is {token['state']} and names key {token['key_id']}"
        elif token["key_id"] is not None and keys.get(token["key_id"]) != token["node"]:
            yield "enrolment_tokens", f"{ident} names {token['key_id']}, no key of node {token['node']}"


def _command_requests(data: Data) -> Found:
    requests = {r["request_id"]: r for r in data["request_bindings"] if r["action"] in schema2.COMMAND_ACTIONS}
    commands = {c["command_id"]: c for c in data["command_bindings"] if not c["legacy"]}
    for missing in sorted(set(commands) - set(requests)):
        yield "command_requests", f"command {missing} has no request binding"
    for missing in sorted(set(requests) - set(commands)):
        yield "command_requests", f"request {missing} of a command has no command binding"
    for ident in sorted(set(commands) & set(requests)):
        command, request = commands[ident], requests[ident]
        digest = hashlib.sha256(command["arguments"].encode("utf-8")).hexdigest()
        for name, one, other in (
            ("principal", command["principal"], request["principal"]),
            ("run", command["run_id"], request["target"]),
            ("kind", command["kind"], request["action"]),
            ("arguments digest", digest, request["digest"]),
        ):
            if one != other:
                yield "command_requests", f"command {ident} and its request binding differ in {name}"


def _request_states(data: Data) -> Found:
    answers = {c["command_id"]: c["answer"] for c in data["command_bindings"]}
    for request in data["request_bindings"]:
        ident, state, outcome = request["request_id"], request["state"], request["outcome"]
        ident = f"request {ident}"
        if state not in schema2.BINDING_STATES:
            yield "request_states", f"{ident} is {state!r}"
            continue
        if request["action"] in schema2.COMMAND_ACTIONS:
            if outcome is not None:
                yield "request_states", f"{ident} stores a command's outcome a second time"
            # a command binding that is not there is `command_requests`' finding
            command = request["request_id"]
            if command in answers and (state == "pending") != (answers[command] is None):
                yield "request_states", f"{ident} is {state}, and its command's answer says otherwise"
            continue
        if state == "pending" and request["action"] != schema2.BACKUP_ACTION:
            yield "request_states", f"{ident} is pending, and only a backup or a command can be"
        if (state == "pending") != (outcome is None):
            yield "request_states", f"{ident} is {state} with{'out' if outcome is None else ''} an outcome"
        if outcome is not None:
            try:
                codec.decode_canonical(outcome.encode("utf-8"))
            except (codec.CodecError, UnicodeEncodeError) as exc:
                yield "request_states", f"{ident} outcome is not canonical JSON: {exc}"


def _backup_journal(data: Data) -> Found:
    backups = {
        schema2.capped(r["request_id"]): r for r in data["request_bindings"] if r["action"] == schema2.BACKUP_ACTION
    }
    started: dict[str, int] = {}
    ended: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in data["audit_log"]:
        # one who was not authenticated is `principals`' finding, whatever its outcome
        if row["principal"] is None:
            continue
        if row["outcome"] == "started" and row["request_id"] is not None:
            started.setdefault(row["request_id"], row["number"])
        elif row["outcome"] in schema2.BACKUP_OUTCOMES:
            if row["action"] != schema2.BACKUP_ACTION or row["request_id"] not in backups:
                yield "request_states", f"audit row {row['number']} is {row['outcome']}, and of no bound backup"
            else:
                ended[row["request_id"]].append(row)
    for held, request in backups.items():
        ident, rows = f"request {request['request_id']}", ended[held]
        if len(rows) != (0 if request["state"] == "pending" else 1):
            yield "request_states", f"{ident} is {request['state']}, and its backup's journal has {len(rows)} outcomes"
        for row in rows:
            if (row["principal"], row["target"]) != (request["principal"], schema2.capped(request["target"])):
                yield "request_states", f"audit row {row['number']} differs from {ident} in principal or target"
            # a backup without `started` is `acceptances`' finding
            if row["number"] < started.get(held, 0):
                yield "request_states", f"audit row {row['number']} ends {ident} before it started"
            if request["outcome"] is not None and _outcome(request["outcome"]) != (row["outcome"], row["reason"]):
                yield "request_states", f"audit row {row['number']} and {ident} differ in the backup's outcome"


def _outcome(text: str) -> tuple[object, object] | None:
    try:
        record = codec.decode_canonical(text.encode("utf-8"))
    except (codec.CodecError, UnicodeEncodeError):  # `_request_states` names it
        return None
    return (record.get("outcome"), record.get("reason")) if isinstance(record, dict) else None


def _legacy_ids(data: Data) -> Found:
    legacy = set()
    for command in data["command_bindings"]:
        ident = f"command {command['command_id']}"
        if command["legacy"] not in (0, 1):
            yield "legacy_ids", f"{ident} legacy is {command['legacy']}"
        if (command["principal"] is None) != bool(command["legacy"]) or (
            command["principal_name"] is None
        ) != bool(command["legacy"]):
            yield "legacy_ids", f"{ident} legacy is {command['legacy']} with principal {command['principal']}"
        if command["legacy"]:
            legacy.add(command["command_id"])
    for request in data["request_bindings"]:
        if request["request_id"] in legacy:
            yield "legacy_ids", f"request id {request['request_id']} is a legacy command id"


def _acceptances(data: Data) -> Found:
    requests = {schema2.capped(r["request_id"]): r for r in data["request_bindings"]}
    rows: Counter[str] = Counter()
    for row in data["audit_log"]:
        # one who was not authenticated is `principals`' finding, whatever its outcome
        if row["outcome"] not in schema2.ACCEPTANCES or row["principal"] is None:
            continue
        ident = f"audit row {row['number']}"
        if (row["outcome"] == "started") != (row["action"] == schema2.BACKUP_ACTION):
            yield "acceptances", f"{ident} is {row['outcome']} for {row['action']}, and only a backup is started"
        if row["request_id"] is None:
            if row["action"] not in schema2.NO_REQUEST_ID_ACTIONS:
                yield "acceptances", f"{ident} accepts {row['action']} without a request id"
            continue
        rows[row["request_id"]] += 1
        request = requests.get(row["request_id"])
        if request is None:
            yield "acceptances", f"{ident} accepts request {row['request_id']}, which is not bound"
            continue
        if (row["principal"], row["action"], row["target"]) != (
            request["principal"], request["action"], schema2.capped(request["target"])
        ):
            yield "acceptances", f"{ident} differs from request {row['request_id']} in principal, action or target"
    for ident in sorted(requests):
        if rows[ident] != 1:
            yield "acceptances", f"request {ident} has {rows[ident]} acceptance rows"


def _principals(data: Data) -> Found:
    known = {t["token_id"] for t in data["api_tokens"]} | set(schema2.FIXED_PRINCIPALS)
    nodes = {schema2.NODE_PRINCIPAL + n["name"] for n in data["nodes"]}
    for table, key, column, names in (
        ("api_tokens", "token_id", "creator", known),
        ("enrolment_tokens", "token_id", "creator", known),
        ("command_bindings", "command_id", "principal", known),
        ("request_bindings", "request_id", "principal", known),
        ("audit_log", "number", "principal", known | nodes),
    ):
        for row in data[table]:
            if row[column] is not None and row[column] not in names:
                yield "principals", f"{table}[{row[key]}] names unknown principal {row[column]}"
    claimed = ("name", "role", "request_id", "state", "kind", "arguments_sha256", "arguments_length")
    for row in data["audit_log"]:
        if row["principal"] is not None:
            continue
        said = claimed if row["interface"] == "worker" else (*claimed, "target")
        if row["outcome"] != "refused" or any(row[c] is not None for c in said):
            yield "principals", f"audit row {row['number']} of no principal holds what only one could"


def _audit_numbers(data: Data) -> Found:
    numbers = sorted(row["number"] for row in data["audit_log"])
    if numbers != list(range(1, len(numbers) + 1)):
        yield "audit_numbers", f"the {len(numbers)} audit numbers are not exactly 1..{len(numbers)}"
