"""The cursor of a page of a run's iterations (PRD E.4): the run and the iteration it stands after, opaque
to clients. The worker makes the next page's, and the controller reads it back before it opens a call."""

from __future__ import annotations

import base64
import binascii

from ralphd.dist.protocol import codec

_FIELDS = {"run": codec.STR, "after": codec.POS}


def after_iteration(run: str, number: int) -> str:
    """The cursor of the page that follows iteration `number` of `run`."""
    said = codec.canonical_dumps({"run": run, "after": number})
    return base64.urlsafe_b64encode(said).decode("ascii").rstrip("=")


def iteration_of(cursor: str, run: str) -> int | None:
    """The iteration that `cursor` stands after, None for what is no cursor of `run`'s."""
    try:
        if not cursor.isascii():
            return None
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        said = codec.decode_object(raw, _FIELDS)
    except (binascii.Error, codec.CodecError):
        return None
    return said["after"] if said["run"] == run else None
