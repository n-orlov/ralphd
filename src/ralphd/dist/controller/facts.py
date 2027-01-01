"""The facts that the controller's statements come with (P.1.2): what a change means, in words a later
version can read without knowing the tables.

A statement carries its fact (`ledger.Write.fact`), so whoever passes the statement on passes the fact.
Each fact agrees with the rows that its change leaves. A ledger without a journal ignores them all.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ralphd.dist.protocol import codec

Fact = Mapping[str, Any]


def node(installation: str, name: str, public_key: str | None, state: str) -> Fact:
    """The key `public_key` of a registration is `state`: registered, rotated, revoked or dead."""
    return {"fact": "node", "installation": installation, "name": name, "public_key": public_key, "state": state}


def reserve(
    *, assignment: str, job: str, run: str, epoch: int, owner: str, installation: str, payload: bytes,
    payload_sha256: str, catalogue: str, generation: int, request: str | None, principal: str | None,
) -> Fact:
    """A reservation, with the client's request it goes back to, unknown (``None``) where none is recorded."""
    return {
        "fact": "reserve", "assignment": assignment, "job": job, "run": run, "epoch": epoch, "owner": owner,
        "installation": installation, "payload": payload.decode("utf-8"), "payload_sha256": payload_sha256,
        "catalogue": catalogue, "generation": generation, "request": request, "principal": principal,
    }


def accept(assignment: str, run: str, epoch: int) -> Fact:
    return {"fact": "accept", "assignment": assignment, "run": run, "epoch": epoch}


def verdict(run: str, epoch: int, outcome: str, cause: str | None, clock: int | None, tup: Mapping[str, Any]) -> Fact:
    """The verdict of a holder's own outcome, which has its completion tuple."""
    return {
        "fact": "verdict", "run": run, "epoch": epoch, "outcome": outcome, "cause": cause, "clock": clock,
        "tuple": tup,
    }


def command(
    command: str, run: str, epoch: int, kind: str, assignment: str, arguments: str, principal: str
) -> Fact:
    return {
        "fact": "command", "command": command, "run": run, "epoch": epoch, "kind": kind,
        "assignment": assignment, "arguments": arguments, "principal": principal,
    }


def command_answer(command: str, run: str, epoch: int, record: str) -> Fact:
    """`record` is the answer record that the binding keeps."""
    answer = codec.decode(record)
    return {"fact": "command_answer", "command": command, "run": run, "epoch": epoch, "answer": answer}


def hold(run: str, cause: str, installation: str | None, evidence: str, epochs: list[int]) -> Fact:
    return {
        "fact": "hold", "run": run, "cause": cause, "installation": installation, "evidence": evidence,
        "epochs": epochs,
    }


def hold_end(run: str, cause: str) -> Fact:
    return {"fact": "hold_end", "run": run, "cause": cause}
