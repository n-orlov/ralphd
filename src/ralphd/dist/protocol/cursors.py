"""The cursors of a run's history (PRD E.4), opaque to clients: of a page of its iterations, the run and the
iteration it stands after; of its logs, the run, an iteration and a byte offset in that iteration's log,
``(0, 0)`` for the run's start, before its first iteration; of a page of its artifacts, the run and the
name it stands after. The worker makes them, and the controller reads them back before it opens a
call."""

from __future__ import annotations

import base64
import binascii
from collections.abc import Mapping
from typing import Any

from ralphd.dist.protocol import codec

_PAGE = {"run": codec.STR, "after": codec.POS}
_LOG = {"run": codec.STR, "iteration": codec.UINT, "offset": codec.UINT}
_ARTIFACTS = {"run": codec.STR, "after": codec.STR}


def after_iteration(run: str, number: int) -> str:
    """The cursor of the page that follows iteration `number` of `run`."""
    return _made({"run": run, "after": number})


def iteration_of(cursor: str, run: str) -> int | None:
    """The iteration that `cursor` stands after, None for what is no cursor of `run`'s."""
    said = _read(cursor, _PAGE, run)
    return None if said is None else said["after"]


def after_artifact(run: str, name: str) -> str:
    """The cursor of the page that follows the artifact `name` of `run`."""
    return _made({"run": run, "after": name})


def artifact_of(cursor: str, run: str) -> str | None:
    """The name that `cursor` stands after, None for what is no cursor of `run`'s artifacts."""
    said = _read(cursor, _ARTIFACTS, run)
    return None if said is None else said["after"]


def in_log(run: str, iteration: int, offset: int) -> str:
    """The cursor of the place `offset` bytes into the log of iteration `iteration` of `run`."""
    return _made({"run": run, "iteration": iteration, "offset": offset})


def log_place(cursor: str, run: str) -> tuple[int, int] | None:
    """The iteration and offset that `cursor` names, None for what is no log cursor of `run`'s. Whether
    the logs have that place is for who holds them."""
    said = _read(cursor, _LOG, run)
    return None if said is None else (said["iteration"], said["offset"])


def _made(said: dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(codec.canonical_dumps(said)).decode("ascii").rstrip("=")


def _read(cursor: str, fields: Mapping[str, codec.Field], run: str) -> dict[str, Any] | None:
    try:
        if not cursor.isascii():
            return None
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        said = codec.decode_object(raw, fields)
    except (binascii.Error, codec.CodecError):
        return None
    return said if said["run"] == run else None
