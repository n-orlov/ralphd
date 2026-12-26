"""A node's private key at the worker (PRD C.1): an Ed25519 key in a 0600 file of the state directory.

The file is one record, ``{"private_key": <64 hex>}``, replaced whole as every record is
(``ralphd.dist.protocol.durable``), so a crash leaves the old key or the new one and the file is
never open to group or others. The private key leaves this module only into that file: a `NodeKey`
shows its id alone, it signs rather than hands the key out, and an unreadable file is reported by its
path and a reason code, never by anything read from it.

A state directory holds at most two keys, each in a file of its own: the current one and a candidate.
A key is made as a candidate (`new_candidate`), and becomes current only when the controller has shown
that it accepts it (`promote`).
"""

from __future__ import annotations

import os
import re

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ralphd.dist.protocol import codec, seam, signing
from ralphd.dist.protocol.durable import (
    REAL,
    Filesystem,
    UnreadableRecord,
    read_record,
    write_record,
)

CURRENT_FILE = "node_key.json"  # in the state directory
CANDIDATE_FILE = "node_key_candidate.json"  # in the state directory

_FIELDS = {"private_key": codec.STR}
_PRIVATE_HEX = re.compile(r"[0-9a-f]{64}\Z")


class NodeKey:
    """One private key, with its public key (hex) and its id."""

    __slots__ = ("_private", "key_id", "public_key")

    def __init__(self, private: Ed25519PrivateKey) -> None:
        self._private = private
        public = private.public_key().public_bytes_raw()
        self.public_key = public.hex()
        self.key_id = signing.key_id(public)

    def __repr__(self) -> str:
        return f"NodeKey(id={self.key_id})"

    def sign_proof(self, *, version: int, catalogue: str, random: str, stage1: str) -> str:
        """The signature of a ``proof``, hex."""
        message = signing.proof_message(version=version, catalogue=catalogue, random=random, stage1=stage1)
        return self._private.sign(message).hex()

    def sign_enrol(self, *, version: int, catalogue: str, random: str, stage1: str) -> str:
        """The signature of an ``enrol`` of this key, hex."""
        message = signing.enrol_message(
            version=version, catalogue=catalogue, random=random, stage1=stage1, public_key=self.public_key
        )
        return self._private.sign(message).hex()


def generate() -> NodeKey:
    """A new key, held in memory only."""
    return NodeKey(Ed25519PrivateKey.generate())


def write(path: str | os.PathLike[str], key: NodeKey, fs: Filesystem = REAL) -> None:
    """Replace the key file at `path`, durably and atomically, owner-only."""
    write_record(path, {"private_key": key._private.private_bytes_raw().hex()}, fs)


def read(path: str | os.PathLike[str], fs: Filesystem = REAL) -> NodeKey | None:
    """The key at `path`, or ``None`` when there is none. `UnreadableRecord` otherwise."""
    name = os.fspath(path)
    try:
        record = read_record(name, _FIELDS, fs)
    except UnreadableRecord as exc:
        # its detail can quote the file, a private key with it
        raise UnreadableRecord(name, exc.reason) from None
    if record is None:
        return None
    text = record["private_key"]
    if not _PRIVATE_HEX.match(text):
        raise UnreadableRecord(name, "not_a_private_key")
    return NodeKey(Ed25519PrivateKey.from_private_bytes(bytes.fromhex(text)))


def held(state_dir: str, fs: Filesystem = REAL) -> list[NodeKey]:
    """The node's keys in `state_dir`: the current one, then the candidate, as many as there are."""
    found = (read(os.path.join(state_dir, name), fs) for name in (CURRENT_FILE, CANDIDATE_FILE))
    return [key for key in found if key is not None]


def pair(state_dir: str, fs: Filesystem = REAL) -> tuple[NodeKey | None, NodeKey | None]:
    """The current key and the candidate, ``None`` for the one there is none of. Those found are
    durable when this returns, as `registrable`'s is."""
    current, candidate = (read(os.path.join(state_dir, name), fs) for name in (CURRENT_FILE, CANDIDATE_FILE))
    if current is not None or candidate is not None:
        fs.fsync_dir(state_dir)
    return current, candidate


def new_candidate(state_dir: str, fs: Filesystem = REAL) -> NodeKey:
    """A new key, stored as the candidate over any there was."""
    key = generate()
    write(os.path.join(state_dir, CANDIDATE_FILE), key, fs)
    return key


def registrable(state_dir: str, fs: Filesystem = REAL) -> NodeKey:
    """The key an admin can register for this node: the current one, else the candidate, which is
    made and stored if there is none. It is durable when this returns: one that was found may be one
    whose writer died before the directory was synced."""
    current = os.path.join(state_dir, CURRENT_FILE)
    candidate = os.path.join(state_dir, CANDIDATE_FILE)
    found = read(current, fs) or read(candidate, fs)
    if found is None:
        found = new_candidate(state_dir, fs)
    else:
        fs.fsync_dir(state_dir)
    return found


def promote(state_dir: str, proven: NodeKey | None, fs: Filesystem = REAL) -> bool:
    """The controller accepted a link or an enrolment of `proven`, ``None`` for a link without a
    key: the candidate becomes the current key, in one rename, only if it is that very key
    [``promote_only_proven``]. Whether it did."""
    candidate = os.path.join(state_dir, CANDIDATE_FILE)
    found = read(candidate, fs)
    if found is None:
        return False
    if (proven is None or proven.key_id != found.key_id) and seam.enabled("promote_only_proven"):
        return False
    fs.rename(candidate, os.path.join(state_dir, CURRENT_FILE))
    fs.fsync_dir(state_dir)
    return True
