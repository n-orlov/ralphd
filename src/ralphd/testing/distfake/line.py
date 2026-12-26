"""The admin socket's line of version 2, written from a request in a1's flat form (PRD C.6).

a1's scenarios say a request as one object, ``verb`` beside the verb's arguments, with ``id`` for a
command and an abort. `line` is the one place that turns it into ``{"id", "verb", "args"}``, so that
each scenario keeps its stimulus. A write that names no id is given a new one.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

from ralphd.dist.protocol import codec
from ralphd.dist.protocol import line as wire


def line(request: Mapping[str, Any], *, request_id: str | None = None) -> bytes:
    """The line of `request`, without its newline."""
    args = dict(request)
    verb = args.pop("verb")
    ident = args.pop("id", request_id)
    if ident is None and verb in wire.WRITE_VERBS:
        ident = uuid.uuid4().hex
    return wire.encode_line(verb, args, request_id=ident)


def flat_line(data: bytes | str) -> bytes:
    """`line` of the bytes of an a1 request; anything that is none of one, as it is."""
    try:
        request = codec.decode(data)
    except codec.CodecError:
        request = None
    if not isinstance(request, dict) or not isinstance(request.get("verb"), str):
        return data.encode("utf-8") if isinstance(data, str) else data
    return line(request)
