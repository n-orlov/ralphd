"""Task 005 (v0.27 PRD D.1, cure round, #275): the read bound over an arbitrary transcript prefix.

The cases of the main test written in test_live_logs_prefix_read_bound.py which that module does not
run: for every prefix, the combinations of index kind, surface and collapse index not in its
`_COMBINATIONS_HERE`.
"""

from __future__ import annotations

from tests.component.hub import test_live_logs_prefix_read_bound as prefix_read_bound
from tests.param_cases import cases_where

test_live_logs_prefix_stays_within_the_bound_and_renders_exactly = cases_where(
    prefix_read_bound.test_live_logs_prefix_stays_within_the_bound_and_renders_exactly,
    ("index_kind", "surface", "collapse"),
    lambda *combination: combination not in prefix_read_bound._COMBINATIONS_HERE)
