"""The controller's HTTP API (PRD Decision 9): the application the API listener serves.

It sets no cookie and enables no CORS. The framework's generated documentation routes are off, and so
is its redirect of a path that differs by a trailing slash. It has no route yet, so every request is
answered ``404``.
"""

from __future__ import annotations

from fastapi import FastAPI


def create_app() -> FastAPI:
    return FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
