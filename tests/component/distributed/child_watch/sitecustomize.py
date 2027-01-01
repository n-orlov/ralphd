"""Loaded by every child Python process of a distributed test, which finds this directory on its
`PYTHONPATH`: a controller in another process tells the replay check at the test's end which audit rows
its counted-refusal writer made (`distfake.replay`). Those are gaps in the journal by P.2.1, which no check
can know by their form. In a process that imports no ledger it does nothing."""

from __future__ import annotations

import functools
import importlib.machinery
import json
import os
import sys

INTO = "DISTFAKE_CHILD_REFUSALS"  # the file that the parent reads
LEDGER = "ralphd.dist.controller.ledger"


def _tell(ledger_module) -> None:
    from ralphd.dist.protocol.counted import EXCEPTIONS
    from ralphd.testing.distfake import replay

    transition = ledger_module.Ledger.transition

    def told(ledger, decide):
        if getattr(decide, "__module__", None) != EXCEPTIONS.writer:
            return transition(ledger, decide)

        @functools.wraps(decide)
        def noted(view):
            decision = decide(view)
            if decision.writes:  # before the commit, which a kill may follow
                line = json.dumps([view.catalogue_id, replay.audit_rows(view, decision.writes)])
                with open(os.environ[INTO], "a", encoding="utf-8") as into:
                    into.write(line + "\n")
            return decision

        return transition(ledger, noted)

    ledger_module.Ledger.transition = told


class _AfterTheLedger:
    """A finder that finds nothing of its own: it has the ledger's module told of once it is loaded."""

    def find_spec(self, name, path=None, target=None):
        if name != LEDGER:
            return None
        spec = importlib.machinery.PathFinder.find_spec(name, path, target)
        if spec is None:
            return None
        execute = spec.loader.exec_module

        def and_told(module) -> None:
            execute(module)
            _tell(module)

        spec.loader.exec_module = and_told
        return spec


if os.environ.get(INTO):
    sys.meta_path.insert(0, _AfterTheLedger())
