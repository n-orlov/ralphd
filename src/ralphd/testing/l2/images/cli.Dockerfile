# l2/cli: the ralphd wheel (ralphctl --version proves the install) and l2client, the one path
# scenario traffic takes to the controller, and the fault proxy that scopes a fault to one scenario's route,
# on l2/base-cli (cli.base.Dockerfile). Thin: the wheel without dependencies and two copies.
ARG BASE
FROM ${BASE}
COPY wheels/ /tmp/wheels/
RUN /opt/ralphd/bin/pip install --no-cache-dir -q --no-deps /tmp/wheels/ralphd-*.whl
COPY l2client.py faultproxy.py /app/
USER l2
ENV PATH=/opt/ralphd/bin:$PATH PYTHONUNBUFFERED=1
ENTRYPOINT ["sleep", "infinity"]
