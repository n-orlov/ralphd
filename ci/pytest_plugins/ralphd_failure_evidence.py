"""pytest plugin of the mutation job's clean pass: what each failure raised, recorded before pytest renders it.

A failed test case's report is text (the traceback, the assertion's message, the junit element), and a test can
write any words into it, so the words are never evidence that the machine failed. The exception object is: this
plugin writes, for every failed test, setup or collection, one JSON line naming the exception pytest was handed and
every exception it chains to (`__cause__`, `__context__`, the members of an exception group): the type, and for an
`OSError` its errno and its `strerror`. `ci/mutation.py` (`typed_environment_error`) decides from those lines, in
the file `RALPHD_FAILURE_EVIDENCE` names. The file is created when the session starts, so its absence says the
child died before pytest ran. Standard library only: it runs inside the tree under test.
"""
from __future__ import annotations

import json
import os


def _chain(exc):
    seen, stack = set(), [exc]
    while stack:
        exc = stack.pop()
        if exc is None or id(exc) in seen:
            continue
        seen.add(id(exc))
        yield exc
        stack += [exc.__cause__, exc.__context__, *getattr(exc, "exceptions", ())]


def _describe(exc):
    kind = type(exc)
    machine = isinstance(exc, OSError)
    return {"type": f"{kind.__module__}.{kind.__qualname__}",
            "errno": exc.errno if machine else None, "strerror": exc.strerror if machine else None}


def _path():
    return os.environ.get("RALPHD_FAILURE_EVIDENCE")


def pytest_sessionstart(session):
    path = _path()
    if path:
        open(path, "w").close()


def pytest_exception_interact(node, call, report):
    path = _path()
    if not path or call.excinfo is None:
        return
    line = {"node": getattr(report, "nodeid", ""), "when": getattr(report, "when", "collect"),
            "exceptions": [_describe(exc) for exc in _chain(call.excinfo.value)]}
    with open(path, "a") as out:
        out.write(json.dumps(line, default=str) + "\n")
