"""The CPU time of a test item, in the junit report beside its wall time. A module that imports `cpu_time`
records it for its items; `conftest.py` does so for every module of this directory."""

from __future__ import annotations

import resource
import time

import pytest


def _cpu_seconds() -> float:
    """The CPU time of this process and of the children it has waited for."""
    children = resource.getrusage(resource.RUSAGE_CHILDREN)
    return time.process_time() + children.ru_utime + children.ru_stime


@pytest.fixture(autouse=True)
def cpu_time(request):
    """An item that records its own keeps that one."""
    started = _cpu_seconds()
    yield
    if all(name != "cpu_seconds" for name, _ in request.node.user_properties):
        request.node.user_properties.append(("cpu_seconds", f"{_cpu_seconds() - started:.2f}"))
