"""Fixtures of the hub's component tests."""

from __future__ import annotations

import pytest

from tests.hub_inprocess import hub_factory, ui_factory


@pytest.fixture
def make_hub(tmp_path, monkeypatch, capsys):
    """`make_hub(container=..., siblings=...)`: a hub over an in-process docker (tests/hub_inprocess.py)."""
    with hub_factory(tmp_path, monkeypatch, capsys) as make:
        yield make


@pytest.fixture
def hub_ui(monkeypatch, capsys):
    """`hub_ui(registry, bind=..., extra_args=...)`: `ralphctl ui` served in process (tests/hub_inprocess.py)."""
    with ui_factory(monkeypatch, capsys) as make:
        yield make
