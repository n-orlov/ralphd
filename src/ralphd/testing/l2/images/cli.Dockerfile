# l2/cli: the ralphd wheel (ralphctl --version proves the install) and l2client, the one path
# scenario traffic takes to the controller, and the fault proxy that scopes a fault to one scenario's route
ARG BASE
FROM ${BASE}
COPY wheels/ /tmp/wheels/
RUN python -m venv /opt/ralphd && /opt/ralphd/bin/pip install --no-cache-dir -q /tmp/wheels/ralphd-*.whl httpx==0.29.0 \
 && useradd -u 1000 -m l2
COPY l2client.py faultproxy.py /app/
USER l2
ENV PATH=/opt/ralphd/bin:$PATH PYTHONUNBUFFERED=1
ENTRYPOINT ["sleep", "infinity"]
