"""One parametrized test, its cases shared between sibling modules.

`--dist loadfile` keeps a module on one worker, so a test whose cases take minutes together is run
by several modules, each with a part of the cases. The test is written once, with its whole
parametrization; every module that runs it, its own included, binds its name to `cases_of(...)`:

    test_x = cases_of(test_x, scope="phase")  # in the module that defines it
    test_x = cases_of(other_module.test_x, scope="final")  # in the sibling

Each case keeps its id. A sibling imports the module, not the test: an imported test would be
collected there again.
"""

from __future__ import annotations

import types

import pytest


def cases_of(test, **chosen):
    """A copy of `test` with only the cases whose parameter `name` is `value`, for each `name=value`
    of `chosen`; `test` itself is not changed. The cases are chosen from the whole parametrization,
    also when `test` is such a copy already. A name must have one parametrize mark of its own, without
    ids, that lists the value exactly once; anything else raises ValueError."""
    test = getattr(test, "whole_test", test)
    marks = list(test.pytestmark)
    for name, value in chosen.items():
        at = [i for i, mark in enumerate(marks)
              if mark.name == "parametrize" and mark.args[:1] == (name,)]
        if len(at) != 1:
            raise ValueError(f"{test.__name__} has {len(at)} parametrize marks for {name!r} alone")
        mark = marks[at[0]]
        if len(mark.args) != 2 or mark.kwargs or list(mark.args[1]).count(value) != 1:
            raise ValueError(f"{test.__name__}: {name}={value!r} is not one plain case of {mark}")
        marks[at[0]] = pytest.mark.parametrize(name, [value]).mark
    copy = types.FunctionType(test.__code__, test.__globals__, test.__name__, test.__defaults__,
                              test.__closure__)
    copy.__kwdefaults__ = test.__kwdefaults__
    copy.__annotations__ = test.__annotations__
    copy.__doc__, copy.__module__ = test.__doc__, test.__module__
    copy.__qualname__ = test.__qualname__
    copy.__dict__.update(test.__dict__, pytestmark=marks, whole_test=test)
    return copy
