"""What a node key signs, and a key's id (PRD C.1, C.2). Both ends build the same bytes here.

A signature covers one canonical JSON object: the domain label (one for ``proof``, another for
``enrol``), the protocol version, the catalogue id, the random bytes of the challenge (as the frame
carries them) and the SHA-256 of the exact stage 1 text, and for ``enrol`` the public key that is
being enrolled. So a signature made for one frame, catalogue, challenge or opening verifies for no
other.

The keys themselves are not here: the private one is the worker's (``ralphd.dist.worker.keys``), and
the public one is checked by the controller (``ralphd.dist.controller.node_keys``).
"""

from __future__ import annotations

import hashlib

from ralphd.dist.protocol import codec

PROOF_DOMAIN = "ralphd.dist/proof"
ENROL_DOMAIN = "ralphd.dist/enrol"

# as the frames carry them: lowercase hexadecimal
PUBLIC_KEY_HEX = 64
SIGNATURE_HEX = 128


def key_id(public_key: bytes) -> str:
    """A node key's id: the SHA-256 of its public key, the 32 bytes of it."""
    return hashlib.sha256(public_key).hexdigest()


def signed_message(
    domain: str, *, version: int, catalogue: str, random: str, stage1: str, public_key: str | None = None
) -> bytes:
    """The bytes a signature of `domain` covers. `stage1` is the stage 1 frame's text, as sent."""
    parts: dict[str, object] = {
        "domain": domain,
        "version": version,
        "catalogue": catalogue,
        "random": random,
        "stage1_sha256": hashlib.sha256(stage1.encode("utf-8")).hexdigest(),
    }
    if public_key is not None:
        parts["public_key"] = public_key
    return codec.canonical_dumps(parts)


def proof_message(*, version: int, catalogue: str, random: str, stage1: str) -> bytes:
    """What ``proof`` signs."""
    return signed_message(PROOF_DOMAIN, version=version, catalogue=catalogue, random=random, stage1=stage1)


def enrol_message(*, version: int, catalogue: str, random: str, stage1: str, public_key: str) -> bytes:
    """What ``enrol`` signs: ``proof``'s parts under its own label, and the public key."""
    return signed_message(
        ENROL_DOMAIN, version=version, catalogue=catalogue, random=random, stage1=stage1, public_key=public_key
    )
