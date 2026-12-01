"""`@covers("SPEC §x.y")`: the test that owns a SPEC clause says so (PRD A.4).

Usable at every layer, as a decorator, as `pytestmark = covers(...)`, or inside
`pytest.param(..., marks=covers(...))`. A clause is `SPEC §<number>` (a numbered heading of
SPEC.md) or a PRD requirement id SPEC absorbed. `reference=True` records that a test merely
exercises a clause another layer owns: a reference is never an owner. The guard
(tests/covers_ratchet.py, tests/component/docs/test_covers_guard.py) reads these calls from
the syntax tree, so the marker is applied directly and never through a variable.
"""

from __future__ import annotations

import pytest


def covers(*clauses: str, reference: bool = False):
    """The `covers` marker for `clauses` (see the module docstring)."""
    if not clauses or not all(isinstance(c, str) and c.strip() for c in clauses):
        raise TypeError("covers() takes one or more non-empty clause strings")
    return pytest.mark.covers(*clauses, reference=reference)
