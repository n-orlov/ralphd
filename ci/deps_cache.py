"""ci/deps_cache.py -- the build's one decision about a site's dependency cache (docs/ci.md
"The dependency cache").

A site may run a package cache (a PyPI index, an npm registry) close to its agents. The Jenkinsfile
resolves three settings, a build parameter over the site's RALPHD_CI_* variable, and Prepare runs
this once per build:

    DEPS_PIP_INDEX_URL   the pip index the cache serves
    DEPS_NPM_REGISTRY    the npm registry the cache serves
    DEPS_HEALTH_URL      a URL that answers 2xx while the cache is up

  * neither index is configured: nothing is asked, the public indexes are used;
  * an index is configured and there is no health URL: the cache is used unchecked;
  * an index is configured and a health URL too: one GET, bounded in total time (HEALTH_TIMEOUT), a
    redirect never followed. A 2xx uses the cache for the whole build. Anything else (a 3xx, another
    status, a refused connection, an answer not complete within the bound) logs one line and uses the
    public indexes for the whole build.

`decide` prints `CI_DEPS_PIP_INDEX_URL=<url>` and `CI_DEPS_NPM_REGISTRY=<url>` (empty: the public
index). The wheelhouse build, ImageSet and the Dockerfiles take only these two chosen values,
explicitly; nothing hashes them (ci/wheelhouse.py key, ImageSet's tree hash), and no image keeps one.

    python ci/deps_cache.py decide        # the three settings come from the environment
"""

from __future__ import annotations

import os
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TextIO

#: The one health request's bound on its total time, in seconds (connecting, the headers, everything).
HEALTH_TIMEOUT = 10.0

PIP_VAR, NPM_VAR, HEALTH_VAR = "DEPS_PIP_INDEX_URL", "DEPS_NPM_REGISTRY", "DEPS_HEALTH_URL"
CHOSEN_PIP_VAR, CHOSEN_NPM_VAR = "CI_DEPS_PIP_INDEX_URL", "CI_DEPS_NPM_REGISTRY"


@dataclass(frozen=True)
class Decision:
    pip_index_url: str  # "" = the public index
    npm_registry: str  # "" = the public registry
    requested: bool  # a health request was made


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: the health check is ONE request, and a 3xx is its answer (not a 2xx)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, PLR0913
        return None


def _get(url: str, timeout: float) -> int:
    """The HTTP status of one GET of ``url``, redirects not followed; 0 when nothing answered."""
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(url, timeout=timeout) as resp:  # http(s) from the site's own setting
            return int(resp.status)
    except urllib.error.HTTPError as err:
        return int(err.code)
    except Exception:  # refused, timed out, unresolvable, a malformed URL
        return 0


def probe(url: str, timeout: float = HEALTH_TIMEOUT, *, get: Callable[[str, float], int] = _get) -> int:
    """The status of one health request, bounded in TOTAL by ``timeout`` seconds; 0 when nothing answered
    within it. A socket timeout bounds only each wait for the next bytes, so a server that trickles its
    headers would hold the request open for as long as it likes: the request runs in a daemon thread,
    and an answer that is not complete when the bound is up counts as no answer (the thread is left to
    the process's exit)."""
    answer: list[int] = []
    worker = threading.Thread(target=lambda: answer.append(get(url, timeout)), name="deps-cache-health",
                              daemon=True)
    worker.start()
    worker.join(timeout)
    return answer[0] if answer else 0


def decide(pip_index_url: str = "", npm_registry: str = "", health_url: str = "", *,
           fetch: Callable[[str], int] = probe, log: TextIO | None = None) -> Decision:
    pip_index_url, npm_registry, health_url = (s.strip() for s in (pip_index_url, npm_registry, health_url))
    log = log or sys.stderr
    if not (pip_index_url or npm_registry):
        return Decision("", "", False)
    if not health_url:
        return Decision(pip_index_url, npm_registry, False)
    status = fetch(health_url)
    if 200 <= status < 300:
        return Decision(pip_index_url, npm_registry, True)
    why = f"HTTP {status}" if status else "no answer"
    print(f"dependency cache: health check failed ({why}); this build uses the public package indexes",
          file=log)
    return Decision("", "", True)


def main(argv: list[str] | None = None, *, env: Mapping[str, str] | None = None,
         fetch: Callable[[str], int] = probe, out: TextIO | None = None, err: TextIO | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv != ["decide"]:
        print("usage: ci/deps_cache.py decide", file=sys.stderr)
        return 2
    env = os.environ if env is None else env
    d = decide(env.get(PIP_VAR, ""), env.get(NPM_VAR, ""), env.get(HEALTH_VAR, ""), fetch=fetch, log=err)
    out = out or sys.stdout
    print(f"{CHOSEN_PIP_VAR}={d.pip_index_url}", file=out)
    print(f"{CHOSEN_NPM_VAR}={d.npm_registry}", file=out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
