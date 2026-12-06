# l2/worker-selfdev: the self-dev host shape. The distribution's own interpreter is the only one
# (``/usr/bin/python3``, PEP 668 marked, Python 3.13 on trixie), and ralphd is ``pip install --user``ed
# from the wheel with ``--break-system-packages`` into the account's ``~/.local``, so ``ralphctl`` and
# ``ralphd-engine`` are ``~/.local/bin`` scripts whose shebang is ``#!/usr/bin/python3``.
# ``PYTHONUSERBASE`` is exported (the dev-layout cells' "exported" mode; the ``pipuser`` variant is
# their "unset" mode). The worker process runs from a separate venv (``/opt/l2``), so the proto
# requirements never land in the user site beside ralphd.
# On l2/base-worker-selfdev (worker-selfdev.base.Dockerfile); this top is the wheel and a copy, seconds on any node.
ARG BASE
FROM ${BASE}
COPY wheels/ /tmp/wheels/
COPY l2control /app/l2control
RUN /usr/bin/python3 -m pip install --user --break-system-packages --no-cache-dir -q --no-deps /tmp/wheels/ralphd-*.whl \
 && /usr/bin/python3 -m ralphd.testing.mockagent launchers /opt/mockagent/bin
WORKDIR /app
ENV PATH=/home/l2/.local/bin:$PATH PYTHONUNBUFFERED=1 L2_VARIANT=selfdev \
    L2_ENGINE_BIN=/home/l2/.local/bin/ralphd-engine L2_ENGINE_HOME=/home/l2 \
    L2_AGENT_BIN_DIR=/opt/mockagent/bin
ENTRYPOINT ["/opt/l2/bin/python", "-m", "l2control.worker", "--state-dir", "/state"]
