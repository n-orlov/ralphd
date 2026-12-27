"""Which answers of `docker image inspect` say that the image is missing (PRD v0.45 G.3):
docker's sentence and podman's, beside the lines the client marks as a warning or a notice.
Any other line leaves the question undecided."""

from __future__ import annotations

import subprocess

import pytest

from ralphd.cli import main as cli

REF = "job:1"
SENTENCES = {
    "docker": f"Error response from daemon: No such image: {REF}",
    "podman": f"Error: {REF}: image not known",
}
FURTHER = {
    "WARNING": "WARNING: Error loading config file: permission denied",
    "level=warning": 'time="2026-01-01T00:00:00Z" level=warning msg="no systemd user session"',
    "notice": "Emulate Docker CLI using podman. Create /etc/containers/nodocker to quiet msg.",
}


def _asked(monkeypatch, stderr: str) -> list[str]:
    """What `inspect_image` leaves undecided after a failed inspection that says `stderr`."""
    monkeypatch.setattr(cli, "sh", lambda argv: subprocess.CompletedProcess(argv, 125, "", stderr))
    undecided: list[str] = []
    assert cli.inspect_image(REF, undecided) == (False, None)
    return undecided


@pytest.mark.parametrize("client", SENTENCES)
def test_a_sentence_alone_says_that_the_image_is_missing(monkeypatch, client):
    assert _asked(monkeypatch, SENTENCES[client] + "\n") == []


@pytest.mark.parametrize("client", SENTENCES)
@pytest.mark.parametrize("kind", FURTHER)
@pytest.mark.parametrize("first", ["further", "sentence"])
def test_a_warning_or_a_notice_beside_a_sentence_is_ignored(monkeypatch, client, kind, first):
    lines = [FURTHER[kind], SENTENCES[client]]
    if first == "sentence":
        lines.reverse()

    assert _asked(monkeypatch, "\n".join(lines) + "\n") == []


def test_every_kind_of_line_at_once_is_ignored(monkeypatch):
    said = "\n".join([*FURTHER.values(), SENTENCES["podman"]])

    assert _asked(monkeypatch, said) == []


@pytest.mark.parametrize("client", SENTENCES)
@pytest.mark.parametrize("unknown", [
    "Error: cannot connect to the daemon",
    'time="2026-01-01T00:00:00Z" level=error msg="storage is damaged"',
    "note: a WARNING in the middle of a line marks nothing",
])
def test_an_unknown_further_line_leaves_the_question_undecided(monkeypatch, client, unknown):
    said = "\n".join([FURTHER["notice"], unknown, SENTENCES[client]])

    assert _asked(monkeypatch, said) == [f"docker image inspect {REF} failed: {said}"]


@pytest.mark.parametrize("kind", FURTHER)
def test_a_warning_or_a_notice_without_a_sentence_leaves_it_undecided(monkeypatch, kind):
    assert _asked(monkeypatch, FURTHER[kind]) == [
        f"docker image inspect {REF} failed: {FURTHER[kind]}"]
