"""A.1.2: the dispatcher's tail after a differing readback at the writer limit, final-gate cases.

The `scope="final"` cases of the test written in test_contract_ladder_run_record.py, which runs its
`scope="phase"` cases.
"""

from __future__ import annotations

from tests.component.engine import test_contract_ladder_run_record as run_record
from tests.param_cases import cases_of

test_the_dispatcher_tail_after_a_differing_readback_at_the_writer_limit_ends_as_a_shallow_one = cases_of(
    run_record.test_the_dispatcher_tail_after_a_differing_readback_at_the_writer_limit_ends_as_a_shallow_one,
    scope="final")
