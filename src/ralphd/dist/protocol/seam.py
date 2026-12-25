"""The guard-decision seam (PRD section P): every bracketed id names one enforcement decision.

A guarded decision site asks `enabled("<id>")` and applies its refusal, hold or stop only when the
answer is true::

    if seam.enabled("hold_admission") and run_is_held:
        return refuse(...)

Every ask is a *hit*, recorded per id, whether or not the id is disabled; the asks answered false
are also kept apart so a witness can show the disabled decision was reached. Ids are enabled by
default. Production code calls `enabled` and nothing else from this module: `disabled`, `hits`,
`bypassed` and `reset_hits` are for tests and the test-support package (`ralphd.testing.distfake`),
and a unit test reads the source tree to hold every other call site to that.

State is process-wide (a controller serves from several threads), and `disabled` restores what it
found on exit, nested or not, so a disabling lasts for the `with` block of one test and no longer.
"""

from __future__ import annotations

import re
import threading
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager

_ID = re.compile(r"[a-z][a-z0-9_]*\Z")

_lock = threading.Lock()
_off: Counter[str] = Counter()  # id -> how many live `disabled` blocks switch it off
_hits: Counter[str] = Counter()
_bypassed: Counter[str] = Counter()


def _check(guard_id: str) -> str:
    if not isinstance(guard_id, str) or not _ID.match(guard_id):
        raise ValueError(f"not a guard id: {guard_id!r}")
    return guard_id


def enabled(guard_id: str) -> bool:
    """Record a hit for `guard_id` and say whether its decision is in force (true unless disabled)."""
    _check(guard_id)
    with _lock:
        _hits[guard_id] += 1
        if _off[guard_id] > 0:
            _bypassed[guard_id] += 1
            return False
        return True


@contextmanager
def disabled(*guard_ids: str) -> Iterator[None]:
    """Switch only the named ids off for the block; every other id stays enabled. Tests only."""
    ids = tuple(_check(one) for one in guard_ids)
    with _lock:
        for one in ids:
            _off[one] += 1
    try:
        yield
    finally:
        with _lock:
            for one in ids:
                _off[one] -= 1
                if _off[one] <= 0:
                    del _off[one]


def hits() -> dict[str, int]:
    """How often each id's decision site was reached (enabled or not) since the last reset."""
    with _lock:
        return dict(_hits)


def bypassed() -> dict[str, int]:
    """How often each id's decision site was reached while the id was disabled."""
    with _lock:
        return dict(_bypassed)


def reset_hits() -> None:
    """Forget every recorded hit (the disabled set is untouched)."""
    with _lock:
        _hits.clear()
        _bypassed.clear()


def disabled_ids() -> frozenset[str]:
    """The ids currently switched off (empty outside a `disabled` block)."""
    with _lock:
        return frozenset(_off)
