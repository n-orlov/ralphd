"""One `Corpus` per session: each checked document is parsed once."""

from __future__ import annotations

import pytest

from tests.doc_corpus import Corpus


@pytest.fixture(scope="session")
def corpus() -> Corpus:
    return Corpus()
