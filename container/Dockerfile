FROM python:3.12-slim-bookworm AS system

# system deps + node 22 (pi >=0.75 requires node >=22.19; with an older node,
# npm silently resolves an ancient pi version — pin both to fail loudly instead)
RUN apt-get update && apt-get install -y --no-install-recommends \
        git curl ca-certificates jq ripgrep procps \
    && curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*

# The npm packages, installed in a stage of their own and copied into the image below.
# The npm registry is a build argument defaulting to the public one: CI passes a site's
# dependency cache when its health check passed (docs/ci.md "The dependency cache"). Only
# this stage declares it, and the image's history is the final stage's, so a cache URL
# never reaches the image's config (history, ENV or LABEL). The hidden lockfile, which
# records where each package came from, is left behind with the stage.
FROM system AS npm-packages
ARG PI_VERSION=1.10.0
ARG CODEX_VERSION=0.171.0
ARG PLAYWRIGHT_CLI_VERSION=0.1.14
ARG NPM_REGISTRY=https://registry.npmjs.org
RUN npm install -g --prefix /opt/npm-global --registry "${NPM_REGISTRY}" \
        "@earendil-works/pi-coding-agent@${PI_VERSION}" \
        "@openai/codex@${CODEX_VERSION}" \
        "@playwright/cli@${PLAYWRIGHT_CLI_VERSION}" \
    && rm -f /opt/npm-global/lib/node_modules/.package-lock.json

# The image's runtime: everything up to the Python packages. The job base the docker tier builds on
# (src/ralphd/testing/l2/images.py) is this stage plus the runtime dependencies, so it needs no
# build context; the two stages below it are what a source change rebuilds.
FROM system AS runtime
# node's own global prefix is /usr: the packages and their (relative) bin links land
# exactly where a plain `npm install -g` puts them
COPY --from=npm-packages /opt/npm-global/lib/node_modules/ /usr/lib/node_modules/
COPY --from=npm-packages /opt/npm-global/bin/ /usr/bin/

# static docker CLI (client only — no daemon, no containerd, no buildx).
# Used with `ralphctl start --allow-docker`, which mounts the host docker
# socket; siblings run on the HOST daemon (volume paths resolve host-side).
# The static archive's arch name comes from TARGETARCH (BuildKit sets it;
# without BuildKit it is empty and the image's own dpkg arch stands in), so one
# recipe builds on amd64 and arm64.
ARG DOCKER_VERSION=29.7.2
ARG TARGETARCH
RUN case "${TARGETARCH:-$(dpkg --print-architecture)}" in \
      amd64) docker_arch=x86_64 ;; \
      arm64) docker_arch=aarch64 ;; \
      *) echo "unsupported TARGETARCH: ${TARGETARCH}" >&2; exit 1 ;; \
    esac \
    && curl -fsSL "https://download.docker.com/linux/static/stable/${docker_arch}/docker-${DOCKER_VERSION}.tgz" \
      | tar -xz -C /usr/local/bin --strip-components=1 docker/docker \
    && docker --version

# playwright-cli browser automation (web-UI e2e verification).
# Gotcha: playwright-cli's DEFAULT browser channel is 'chrome', not chromium —
# bare `playwright-cli open` needs Google Chrome at /opt/google/chrome/chrome,
# so `install chrome` is mandatory; `install-deps chromium` pulls the shared
# system libs. Run npx from the package dir so it resolves the playwright
# bundled with @playwright/cli instead of downloading another copy.
# Google Chrome has no Linux arm64 build, so on arm64 Playwright's Chromium is
# installed instead and linked at the paths `chrome` would have had.
# The package itself comes from the npm-packages stage above.
RUN cd "$(npm root -g)/@playwright/cli" \
    && npx playwright install-deps chromium \
    && case "${TARGETARCH:-$(dpkg --print-architecture)}" in \
      amd64) npx playwright install chrome ;; \
      arm64) PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright npx playwright install chromium \
             && chromium_bin="$(find /opt/ms-playwright -path '*/chrome-linux*/chrome' -type f | head -n 1)" \
             && test -n "$chromium_bin" \
             && chmod -R a+rX /opt/ms-playwright \
             && mkdir -p /opt/google/chrome \
             && ln -sf "$chromium_bin" /opt/google/chrome/chrome \
             && ln -sf /opt/google/chrome/chrome /usr/bin/google-chrome ;; \
      *) echo "unsupported TARGETARCH: ${TARGETARCH}" >&2; exit 1 ;; \
    esac \
    && rm -rf /var/lib/apt/lists/*

RUN useradd -m -u 1000 -s /bin/bash agent \
    && mkdir -p /workspace /run/ralphd /config \
    && chown -R agent:agent /workspace /run/ralphd /home/agent

# The Python packages, installed in a stage of their own under a prefix that is copied into
# /usr/local below, for the reason the npm packages are: the pip index is a build argument
# defaulting to the public one, CI passes a site's dependency cache when its health check passed
# (docs/ci.md "The dependency cache"), and only this stage declares it, so a cache URL never reaches
# the image's config. A package the stage's base already has (the job base's dependencies) is
# satisfied there and not installed again.
#
# opentelemetry-api 1.46.0 made the logger-provider arguments of _logs.get_logger
# keyword-only, and fastapi's native telemetry (0.165.x) still calls it
# positionally: once both are installed (claude-agent-sdk pulls the API in)
# every engine request fails with HTTP 500. Hold the API below 1.46 until
# fastapi ships a fix; tests/component/install/test_packaging_metadata.py
# checks the bound is still on this line.
FROM runtime AS pip-packages
ARG PIP_INDEX_URL=https://pypi.org/simple
ARG CLAUDE_AGENT_SDK_VERSION=0.2.187
COPY . /opt/ralphd
RUN pip install --no-cache-dir --prefix /opt/pip-prefix --index-url "${PIP_INDEX_URL}" /opt/ralphd "claude-agent-sdk==${CLAUDE_AGENT_SDK_VERSION}" "opentelemetry-api<1.46"

FROM runtime
COPY --chown=agent:agent . /opt/ralphd
COPY --from=pip-packages /opt/pip-prefix/ /usr/local/

# Docker access (SPEC.md 13.2): docker clients in the job use the usual socket path, which leads to
# the labelling proxy's socket in the directory `ralphctl` mounts there. A launcher that still mounts
# the daemon's socket at /var/run/docker.sock is followed through the link, and works as before. The
# label tells `ralphctl` that this image can run the proxy, so its name does not follow the prefix.
# Here and not in an earlier stage: CI's prebuilt job base ends before this stage, so it stays as is.
RUN mkdir -p /var/run \
    && rm -f /var/run/docker.sock \
    && ln -s /run/ralphd-docker-proxy/docker.sock /var/run/docker.sock
LABEL ralphd.docker-proxy=1

# Requirement I (#48): NO `USER agent` here, on purpose. The engine starts as
# root and immediately drops its *effective* uid to `agent` while keeping root
# as its real and saved uid (src/ralphd/engine/privsep.py), so:
#   * every file it writes -- run dir, workspace, $HOME -- is owned by uid 1000
#     exactly as before, and
#   * no process running as `agent` can signal it, because kill(2) permission
#     is decided by the target's real/saved uid. `pkill -f ralphd-engine` from
#     inside a task iteration is EPERM instead of the end of the run.
# Iterations themselves are spawned back down to uid 1000 (`user=`/`group=`),
# so the agent's own latitude is unchanged. HOME is the agent's home for both:
# the engine's $HOME config overlay, its ~/.creds placement and pi's own
# settings must all resolve to the one home pi reads.
WORKDIR /workspace
ENV HOME=/home/agent \
    RALPHD_RUN_DIR=/run/ralphd \
    RALPHD_CONFIG_DIR=/config \
    RALPHD_WORKSPACE_DIR=/workspace \
    PI_OFFLINE=1

EXPOSE 7777
ENTRYPOINT ["/opt/ralphd/container/entrypoint.sh"]
