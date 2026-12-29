"""The controller's side of node keys (PRD C.1, C.2). The controller stores public keys only.

`parse` takes a public key as a frame or a request carries it, 64 lowercase hexadecimal characters,
and gives it with its id. A key is valid when it encodes a point of the curve (RFC 8032, 5.1.3) that
is not of small order: the library loads any 32 bytes, and against a key of small order a signature
can be made that needs no private key. `verify_proof` and `verify_enrol` check a signature over the
bytes ``ralphd.dist.protocol.signing`` defines.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from ralphd.dist.protocol import signing

_PUBLIC = re.compile(rf"[0-9a-f]{{{signing.PUBLIC_KEY_HEX}}}\Z")
_SIGNATURE = re.compile(rf"[0-9a-f]{{{signing.SIGNATURE_HEX}}}\Z")

# the field and the curve of Ed25519 (RFC 8032, 5.1)
_P = 2**255 - 19
_D = -121665 * pow(121666, -1, _P) % _P
_SQRT_M1 = pow(2, (_P - 1) // 4, _P)


class InvalidPublicKey(ValueError):
    """What was offered is no public key."""


@dataclass(frozen=True)
class PublicKey:
    """A valid public key: its hex form and its id."""

    hex: str
    key_id: str
    _key: Ed25519PublicKey = field(repr=False, compare=False)


def _point(encoded: bytes) -> tuple[int, int] | None:
    """The point `encoded` stands for, ``None`` when it stands for none."""
    number = int.from_bytes(encoded, "little")
    sign, y = number >> 255, number & ((1 << 255) - 1)
    if y >= _P:
        return None
    u, v = (y * y - 1) % _P, (_D * y * y + 1) % _P
    x = u * pow(v, 3, _P) * pow(u * pow(v, 7, _P), (_P - 5) // 8, _P) % _P
    if (v * x * x - u) % _P:
        x = x * _SQRT_M1 % _P
    if (v * x * x - u) % _P or (x == 0 and sign):
        return None
    return (_P - x if x & 1 != sign else x), y


def _small_order(x: int, y: int) -> bool:
    """Whether eight times the point is the neutral one, ``(0, 1)``."""
    for _ in range(3):
        t = _D * x * x * y * y % _P
        x, y = 2 * x * y * pow(1 + t, -1, _P) % _P, (y * y + x * x) * pow(1 - t, -1, _P) % _P
    return (x, y) == (0, 1)


def parse(public_key: object) -> PublicKey:
    """The public key that `public_key` is, with its id; `InvalidPublicKey` when it is none."""
    if not isinstance(public_key, str) or not _PUBLIC.match(public_key):
        raise InvalidPublicKey(f"a public key is {signing.PUBLIC_KEY_HEX} lowercase hexadecimal characters")
    encoded = bytes.fromhex(public_key)
    point = _point(encoded)
    if point is None or _small_order(*point):
        raise InvalidPublicKey("not a point of the curve a key may be")
    return PublicKey(public_key, signing.key_id(encoded), Ed25519PublicKey.from_public_bytes(encoded))


def _verify(public: PublicKey, signature: object, message: bytes) -> bool:
    if not isinstance(signature, str) or not _SIGNATURE.match(signature):
        return False
    try:
        public._key.verify(bytes.fromhex(signature), message)
    except InvalidSignature:
        return False
    return True


def verify_proof(
    public: PublicKey, signature: object, *, version: int, catalogue: str, random: str, stage1: str
) -> bool:
    """Whether `signature` is `public`'s over this ``proof``."""
    return _verify(
        public, signature, signing.proof_message(version=version, catalogue=catalogue, random=random, stage1=stage1)
    )


def verify_enrol(
    public: PublicKey, signature: object, *, version: int, catalogue: str, random: str, stage1: str
) -> bool:
    """Whether `signature` is `public`'s over an ``enrol`` of that same key."""
    return _verify(
        public,
        signature,
        signing.enrol_message(
            version=version, catalogue=catalogue, random=random, stage1=stage1, public_key=public.hex
        ),
    )
