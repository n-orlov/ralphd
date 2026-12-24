"""The label prefix of the `ralphctl` that the e2e tests run on the host's daemon (PRD A.7).

Such a test may run inside a job. The outer run's proxy replaces the run id and the role `job` under
its own prefix and empties `ralphd.run` and `ralphd.role` under any other, so the nested `ralphctl`
gets a prefix that is neither. Its job containers are named after it, and a container that a test
labels by hand for it carries it. `tests/component/docs/test_e2e_label_prefix.py` holds the list of
the modules this binds.

A container that a test labels for the *outer* run to reap keeps the outer run's id under `ralphd`.
"""

from __future__ import annotations

from collections.abc import Mapping

from ralphd import siblings
from tests.conftest import AMBIENT_ENVIRON


def nested_prefix(environ: Mapping[str, str] = AMBIENT_ENVIRON) -> str:
    """A valid label prefix that is neither `ralphd` nor the one of the run around this process."""
    taken = {siblings.DEFAULT_LABEL_PREFIX, siblings.job_label_prefix(environ)}
    return next(prefix for prefix in ("nested", "nested.e2e") if prefix not in taken)


NESTED_PREFIX = nested_prefix()

#: what a nested `ralphctl`'s environment adds, for a launcher that takes only the additions
NESTED_ENV = {"RALPHD_LABEL_PREFIX": NESTED_PREFIX}


def nested_name(run_id: str) -> str:
    """The name of the job container the nested `ralphctl` makes for `run_id`."""
    return siblings.container_name(run_id, NESTED_PREFIX)


def nested_labels(run_id: str, role: str) -> list[str]:
    """The `--label` arguments of a container made by hand for the nested `ralphctl`."""
    return [arg for key, value in siblings.run_labels(run_id, role, NESTED_PREFIX).items()
            for arg in ("--label", f"{key}={value}")]
