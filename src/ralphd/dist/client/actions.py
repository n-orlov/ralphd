"""The writes of the command line and what each sends (PRD D.2, G.1), and the list of the tokens. A write
prints what the controller answers, a line for each member, or with ``--json`` as the document."""

from __future__ import annotations

import argparse
import hashlib
import sys
from typing import Any
from urllib.parse import quote

from ralphd.dist.client import writes
from ralphd.dist.client.connection import Connection, aside
from ralphd.dist.client.failure import DONE, REFUSED, TIMEOUT, UNKNOWN, USAGE, Failed
from ralphd.dist.client.output import Out
from ralphd.dist.client.session import Session
from ralphd.dist.protocol import codec

# the answers of an `abort` or a command that did what was asked
DID = ("ok", "stopped", "cancelled")
BUDGET = (
    "iterations", "approaches", "iteration_timeout", "cure_passes", "rate_limit_wait", "input_timeout",
    "spend", "spend_approach",
)


def _segment(text: str) -> str:
    return quote(text, safe="", errors="surrogatepass")


def _read(path: str, connection: Connection) -> str:
    """The text of the file `path`, of standard input for ``-``. It may be a pipe whose other end takes its
    time, so it is given up when the command's deadline is over."""
    if path == "-" and sys.stdin is None:
        raise Failed(USAGE, "there is no standard input")

    def whole() -> bytes:
        # unbuffered: a thread left behind in a buffered standard input aborts the interpreter's end
        own = path != "-"
        with open(path if own else sys.stdin.fileno(), "rb", buffering=0, closefd=own) as found:
            return found.read()

    late = f"--timeout passed: {path} is not read to its end, and nothing was sent"
    try:
        read = aside(whole, connection.remaining(), late)
    except TimeoutError:
        raise Failed(TIMEOUT, late) from None
    try:
        return read.decode("utf-8")
    except UnicodeDecodeError:
        raise Failed(USAGE, f"{path} holds no UTF-8 text") from None


def _payload(path: str, connection: Connection) -> dict[str, Any]:
    try:
        found = codec.decode(_read(path, connection))
    except codec.CodecError as error:
        raise Failed(USAGE, f"the payload of {path}: {error}") from None
    if not isinstance(found, dict):
        raise Failed(USAGE, f"the payload of {path} is no object")
    return found


def _given(args: argparse.Namespace, *names: str) -> dict[str, Any]:
    held = vars(args)
    return {name: held[name] for name in names if held[name] is not None and held[name] is not False}


def _arguments(args: argparse.Namespace, connection: Connection) -> dict[str, Any]:
    """The arguments of the command that the verb is named for."""
    if args.verb == "steer":
        if (args.message is None) == (args.file is None):
            raise Failed(USAGE, "`steer` takes a message or --file")
        message = args.message if args.file is None else _read(args.file, connection)
        return {"message": message, **_given(args, "name")}
    if args.verb == "budget":
        found = _given(args, *BUDGET)
        if not found:
            raise Failed(USAGE, "`budget` changes nothing as given")
        return found
    if args.verb == "rule":
        return {"message": _read(args.file, connection), **_given(args, "name")}
    if args.verb == "answer":
        found = _given(args, "waive", "accept", "cure_rounds", "approaches", "name")
        for name in ("waive", "accept"):
            if name in found:
                found[name] = [one for several in found[name] for one in several]
        if args.note_file is not None:
            found["note"] = _read(args.note_file, connection)
        return found
    if args.text is not None and args.file is not None:
        raise Failed(USAGE, "`amend` takes a text or --file, not both")
    found = _given(args, "task_id", "text", "waive", "status", "wave", "reopen")
    if args.file is not None:
        found["text"] = _read(args.file, connection)
    if "wave" in found and "task_id" in found:
        raise Failed(USAGE, "`amend --wave` names no task")
    if not ({"task_id", "wave"} & set(found) and {"text", "status"} & set(found)):
        raise Failed(USAGE, "`amend` takes a task or --wave, and a text or --status")
    return found


def _request(args: argparse.Namespace, ident: str, connection: Connection) -> tuple[str, str, dict[str, Any]]:
    """The method, path and body of the verb's write."""
    if args.verb == "start":
        # without a name of its own the run gets one of the id, so a retry asks for the same run
        run = args.run_id or f"run-{hashlib.sha256(ident.encode('utf-8')).hexdigest()[:24]}"
        payload = {} if args.payload is None else _payload(args.payload, connection)
        return "POST", "/api/v1/runs", {"run": run, "payload": payload, **_given(args, "node")}
    if args.verb == "node":
        if args.does == "token":
            body = {"node": args.name, **_given(args, "expires_hours")}
            return "POST", "/api/v1/nodes/enrolment-tokens", body
        return "DELETE", f"/api/v1/nodes/{_segment(args.name)}/key", {}
    if args.verb == "token":
        if args.does == "create":
            body = {"name": args.name, "role": args.role, **_given(args, "expires_days")}
            if args.action is not None:
                body["actions"] = args.action
            return "POST", "/api/v1/tokens", body
        return "DELETE", f"/api/v1/tokens/{_segment(args.id)}", {}
    run = f"/api/v1/runs/{_segment(args.run_id)}"
    if args.verb == "resume":
        body = {} if args.payload is None else {"payload": _payload(args.payload, connection)}
        return "POST", f"{run}/resume", body
    if args.verb == "abort":
        return "POST", f"{run}/abort", {}
    return "POST", f"{run}/commands/{args.verb}", {"arguments": _arguments(args, connection)}


def _tokens(session: Session, out: Out, as_json: bool) -> None:
    found = [item for page in session.pages("/api/v1/tokens") for item in page]
    if as_json:
        out.document({"items": found})
        return
    for item in found:
        words = [out.field(item.get(member)) for member in ("id", "role", "name", "expires_at")]
        if item.get("actions") is not None:
            words.append(f"actions={out.field(item['actions'])}")
        if item.get("revoked_at") is not None:
            words.append(f"revoked {out.field(item['revoked_at'])}")
        out.line("  ".join(words))


def perform(session: Session, out: Out, args: argparse.Namespace) -> int:
    """The verb's write, and its exit code."""
    if args.verb == "token" and args.does == "ls":
        _tokens(session, out, args.json)
        return DONE
    ident = writes.request_id(args.request_id)
    method, path, body = _request(args, ident, session.connection)
    answer = writes.send(session, method, path, body, ident)
    if args.json:
        out.document(answer)
    else:
        for name, value in answer.items():
            out.line(f"{out.field(name)}: {out.field(value)}")
    if args.verb in ("node", "token") and args.does in ("token", "create") and "token" not in answer:
        print("ralphd client: the secret was in the first answer to this request id only", file=sys.stderr)
    if answer.get("state") != "answered" or answer.get("answer") in DID:
        return DONE
    if answer.get("answer") == "indeterminate":
        print("ralphd client: the outcome is unknown: what became of the command is not known", file=sys.stderr)
        return UNKNOWN
    return REFUSED
