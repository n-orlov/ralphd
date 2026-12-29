"""The shape of a token of ours (PRD B.5, C.4): ``<prefix><controller id>_<token id>_<secret>``, all
in hexadecimal. The controller that judges one and the worker that reads the controller id of its
enrolment token both ask `named`. It says nothing of whether a token is any good."""

from __future__ import annotations

import re

ID_BYTES = 16
SECRET_BYTES = 32
# after the prefix; the catalogue's id is 32 hexadecimal characters, a version 1 catalogue's may hold capitals
_SHAPE = re.compile(
    rf"([0-9a-fA-F]{{32}})_([0-9a-f]{{{2 * ID_BYTES}}})_([0-9a-f]{{{2 * SECRET_BYTES}}})\Z"
)


def named(presented: str, prefix: str) -> tuple[str, str] | None:
    """The controller id and the token id that `presented` names; ``None`` when it has no token's shape."""
    shaped = _SHAPE.match(presented, len(prefix)) if presented.startswith(prefix) else None
    return None if shaped is None else (shaped[1], shaped[2])
