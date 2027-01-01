"""Loaded by every child Python process of a distributed test, which finds this directory on its
`PYTHONPATH`. A controller in another process tells the replay check at the test's end (`distfake.replay`)

- that it ran, on which catalogue and with which journal: the check then has to read that journal;
- when a transition of it begins and ends, so that of one that was killed is known whether it may have left
  the catalogue one entry behind;
- which audit rows its counted-refusal writer made. Those are gaps in the journal by P.2.1, which no check
  can know by their form.

In a process that imports no ledger it does nothing."""

from __future__ import annotations

import functools
import importlib.machinery
import json
import os
import sys

INTO = "DISTFAKE_CHILD_SAYS"  # the file that the parent reads, a JSON list in each line
LEDGER = "ralphd.dist.controller.ledger"
RAN, BEGINS, ENDS, REFUSED = "ran", "begins", "ends", "refused"


def _say(*said) -> None:
    """In one write: a kill leaves no half of a line for the next process to go on with."""
    into = os.open(os.environ[INTO], os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(into, json.dumps(said).encode() + b"\n")
    finally:
        os.close(into)


def _tell(ledger_module) -> None:
    from ralphd.dist.protocol.counted import EXCEPTIONS
    from ralphd.testing.distfake import replay

    begin, transition = ledger_module.Ledger.__init__, ledger_module.Ledger.transition

    def begun(ledger, conn, **options) -> None:
        # asked before the ledger bars its connection from all but reading rows
        [path] = [file for _, name, file in conn.execute("PRAGMA database_list").fetchall() if name == "main"]
        begin(ledger, conn, **options)
        ledger._told = os.path.realpath(path)
        journal = os.readlink(f"/proc/self/fd/{options['records'].journal._fd}")
        _say(RAN, ledger_module.View(conn, 0).catalogue_id, ledger._told, journal)

    def told(ledger, decide):
        @functools.wraps(decide)
        def noted(view):
            decision = decide(view)
            if decision.writes:  # before the commit, which a kill may follow
                _say(REFUSED, view.catalogue_id, replay.audit_rows(view, decision.writes))
            return decision

        counted_refusals = getattr(decide, "__module__", None) == EXCEPTIONS.writer
        _say(BEGINS, ledger._told)
        try:
            return transition(ledger, noted if counted_refusals else decide)
        finally:
            _say(ENDS, ledger._told)

    ledger_module.Ledger.__init__ = begun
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
