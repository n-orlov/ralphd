"""A.1.2: the run record after a repair at the writer limit, final-gate cases.

The `scope="final"` cases of the test written in test_contract_ladder_run_record_repair.py, which
runs its `scope="phase"` cases.
"""

from __future__ import annotations

from tests.component.engine import test_contract_ladder_run_record_repair as repair
from tests.param_cases import cases_of

test_the_run_record_after_a_repair_at_the_writer_limit_carries_the_validated_list = cases_of(
    repair.test_the_run_record_after_a_repair_at_the_writer_limit_carries_the_validated_list,
    scope="final")
