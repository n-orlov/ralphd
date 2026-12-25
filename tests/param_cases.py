"""One parametrized test, its cases shared between sibling modules.

`--dist loadfile` keeps a module on one worker, so a test whose cases take minutes together is run
by several modules, each with a part of the cases. The test is written once, with its whole
parametrization; every module that runs it, its own included, binds its name to `cases_of(...)`:

    test_x = cases_of(test_x, scope="phase")  # in the module that defines it
    test_x = cases_of(other_module.test_x, scope="final")  # in the sibling

`cases_where` divides the cases by several parameters together instead of by one.

Each case keeps its id. A sibling imports the module, not the test: an imported test would be
collected there again.
"""

from __future__ import annotations

import itertools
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
        at = _place_of(name, marks, test)
        if list(marks[at].args[1]).count(value) != 1:
            raise ValueError(f"{test.__name__}: {name}={value!r} is not one case of {marks[at]}")
        marks[at] = pytest.mark.parametrize(name, [value]).mark
    return _copy_with(test, marks)


def cases_where(test, names, keep):
    """A copy of `test`, as `cases_of` makes it, with only the cases for which `keep(*values)` is
    true, `values` being those of the parameters `names`. Two modules whose `keep` are each other's
    negation run every case once. Each name must have a parametrize mark of its own, without ids, and
    the marks must follow each other so that the ids show the values in the order of `names` (the
    decorator nearest the test comes first); anything else raises ValueError."""
    test = getattr(test, "whole_test", test)
    marks = list(test.pytestmark)
    places = [_place_of(name, marks, test) for name in names]
    if places != list(range(places[0], places[0] + len(places))):
        raise ValueError(f"{test.__name__}: the marks for {names} do not follow each other in this order")
    kept = [values for values in itertools.product(*(marks[at].args[1] for at in places))
            if keep(*values)]
    marks[places[0]:places[-1] + 1] = [pytest.mark.parametrize(tuple(names), kept).mark]
    return _copy_with(test, marks)


def _place_of(name, marks, test):
    """Where `marks` has the one plain parametrize mark for `name` alone."""
    at = [i for i, mark in enumerate(marks) if mark.name == "parametrize" and mark.args[:1] == (name,)]
    if len(at) != 1 or len(marks[at[0]].args) != 2 or marks[at[0]].kwargs:
        raise ValueError(f"{test.__name__} has no single plain parametrize mark for {name!r} alone")
    return at[0]


def _copy_with(test, marks):
    copy = types.FunctionType(test.__code__, test.__globals__, test.__name__, test.__defaults__,
                              test.__closure__)
    copy.__kwdefaults__ = test.__kwdefaults__
    copy.__annotations__ = test.__annotations__
    copy.__doc__, copy.__module__ = test.__doc__, test.__module__
    copy.__qualname__ = test.__qualname__
    copy.__dict__.update(test.__dict__, pytestmark=marks, whole_test=test)
    return copy
