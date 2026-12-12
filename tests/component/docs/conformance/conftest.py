"""One `Corpus` per session: each checked document is parsed once, and every
test of the family is watched for the reads that would parse it again."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from tests.doc_corpus import Corpus, observing


@pytest.fixture(scope="session")
def corpus() -> Corpus:
    return Corpus()


@pytest.fixture(autouse=True)
def _watch_the_corpus(request: pytest.FixtureRequest) -> Iterator[None]:
    """Every test of the family runs under `observing()`, so the repeat guard
    (`repeated_work`) reads what the whole session did to the corpus's texts,
    not only what the guard's own run did. The drift tests are the exception:
    they run every clause on a drifted copy (`Corpus.drifted`), a corpus of
    its own that no guard reads, and the watch would only slow that run."""
    if "drifted" in request.node.name:
        yield
        return
    with observing():
        yield
