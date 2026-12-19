"""pytest plugin of the mutation job's clean pass: what each failure raised, recorded before pytest renders it.

A failed test case's report is text (the traceback, the assertion's message, the junit element), and a test can
write any words into it, so the words are never evidence that the machine failed. The exception object is: this
plugin writes, for every failed test, setup or collection, one JSON line naming the exception pytest was handed and
every exception it chains to (`__cause__`, `__context__`, the members of an exception group): the type, and for an
`OSError` its errno and its `strerror`. `ci/mutation.py` (`typed_environment_error`) decides from those lines, in
the file `RALPHD_FAILURE_EVIDENCE` names. The file is created when the session starts, so its absence says the
child died before pytest ran. A failure an `xfail` marker matches is recorded too: pytest never offers it to
`pytest_exception_interact` and ends the run with exit status 0, so the machine's own failure under a domain
exception the marker names would otherwise leave no trace. Standard library and pytest only: it runs inside the
tree under test.
"""
from __future__ import annotations

import json
import os

import pytest


def _members(exc):
    """The exceptions an exception group holds. Only a group's `exceptions` are members: any other exception may
    carry an attribute of that name holding anything (None, a count, a message), which says nothing, and reading
    it never stops the walk to what the exception chains to."""
    try:
        members = exc.exceptions if isinstance(exc, BaseExceptionGroup) else ()
        return [member for member in members if isinstance(member, BaseException)]
    except Exception:
        return []


def _chain(exc):
    seen, stack = set(), [exc]
    while stack:
        exc = stack.pop()
        if not isinstance(exc, BaseException) or id(exc) in seen:
            continue
        seen.add(id(exc))
        yield exc
        stack += [exc.__cause__, exc.__context__, *_members(exc)]


def _describe(exc):
    kind = type(exc)
    machine = isinstance(exc, OSError)
    return {"type": f"{getattr(kind, '__module__', '?')}.{getattr(kind, '__qualname__', '?')}",
            "errno": getattr(exc, "errno", None) if machine else None,
            "strerror": getattr(exc, "strerror", None) if machine else None}


def _path():
    return os.environ.get("RALPHD_FAILURE_EVIDENCE")


def pytest_sessionstart(session):
    path = _path()
    if path:
        open(path, "w").close()


def _record(report, call):
    path = _path()
    if not path or call.excinfo is None:
        return
    line = {"node": getattr(report, "nodeid", ""), "when": getattr(report, "when", "collect"),
            "exceptions": [_describe(exc) for exc in _chain(call.excinfo.value)]}
    with open(path, "a") as out:
        out.write(json.dumps(line, default=str) + "\n")


def pytest_exception_interact(node, call, report):
    _record(report, call)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    """The exception behind an xfail-matched outcome (`wasxfail`): pytest's xfail handling turns the failure into a
    skipped report, and `pytest_exception_interact` is never called for it. Every other failure is recorded there."""
    report = yield
    if getattr(report, "wasxfail", None) is not None:
        _record(report, call)
    return report
