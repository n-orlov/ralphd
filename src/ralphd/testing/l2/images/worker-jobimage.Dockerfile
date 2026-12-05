# l2/worker-jobimage: the install shape of the job image (container/Dockerfile): the python 3.12
# slim-bookworm base, ralphd pip-installed system-wide as root from the wheel (``pip install`` into
# ``/usr/local``, console scripts in ``/usr/local/bin``), and the job image's own uid-1000 account
# ``agent`` with ``HOME=/home/agent`` and ``PI_OFFLINE=1``. The worker runs as that account, the way
# ``docker run --user 1000`` runs the job image. The image's node, pi, codex, docker CLI and browser
# are not part of the install shape and are left out (mockagent stands in for the agent).
# On l2/base-worker-jobimage (worker-jobimage.base.Dockerfile); this top is the wheel and a copy, seconds on any node.
ARG BASE
FROM ${BASE}
COPY wheels/ /tmp/wheels/
RUN pip install --no-cache-dir -q --no-deps /tmp/wheels/ralphd-*.whl \
 && python -m ralphd.testing.mockagent launchers /opt/mockagent/bin
COPY l2control /app/l2control
WORKDIR /app
USER agent
ENV HOME=/home/agent PI_OFFLINE=1 PYTHONUNBUFFERED=1 L2_VARIANT=jobimage \
    L2_ENGINE_BIN=/usr/local/bin/ralphd-engine L2_ENGINE_HOME=/home/agent \
    L2_AGENT_BIN_DIR=/opt/mockagent/bin
ENTRYPOINT ["python", "-m", "l2control.worker", "--state-dir", "/state"]
