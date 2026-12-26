"""The hub's log route follows no link below the run directory (PRD B.1, B.3).

`ralphctl logs` is in `tests/component/cli/test_cli_log_links.py`.
"""

from __future__ import annotations

import json
import urllib.request

import pytest

from tests.event_wait import wait_bound
from tests.linked_log_run import LINKS, MARKER, link_outside, outside_opens, seed

#: the hub's own 200 lines, a short tail and the whole transcript
QUERIES = ("", "?tail=1", "?tail=0")


@pytest.fixture
def seeded(tmp_path):
    registry = tmp_path / "registry"
    return registry, *seed(registry)


@pytest.fixture
def ask(hub_ui, seeded, capsys):
    server = hub_ui(seeded[0])

    def call(query: str) -> str:
        url = f"{server.base}/api/runs/{seeded[1]}/logs{query}"
        with urllib.request.urlopen(url, timeout=wait_bound()) as answer:
            body = answer.read().decode()
        assert "Traceback" not in capsys.readouterr().err, query
        json.loads(body)
        return body

    return call


@pytest.mark.parametrize("query", ["", "?tail=0"])
def test_the_log_route_shows_the_transcript_of_a_run_without_links(ask, query):
    assert "inside words" in ask(query)


@pytest.mark.parametrize("name", LINKS)
def test_the_log_route_shows_nothing_of_what_a_link_leads_to(
        tmp_path, seeded, ask, monkeypatch, name):
    outside = link_outside(tmp_path, seeded[2], name)
    opened = outside_opens(monkeypatch, outside)

    answers = "".join(ask(query) for query in QUERIES)

    assert MARKER not in answers
    assert opened == []
