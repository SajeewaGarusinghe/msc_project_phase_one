# Throwaway test image for Track B: an OTLP/gRPC sender and network probes.
# Built on the worker and imported into k3d (never pushed). Versions: ../../versions.lock;
# base digest: ../../digests.lock (scripts/24-test-image.sh passes BASE=tag@digest).
ARG BASE=python:3.12.16-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
FROM ${BASE}
ARG PIP_PKGS
RUN pip install --no-cache-dir ${PIP_PKGS} && pip freeze > /pip-freeze.txt
COPY probe.py /app/probe.py
USER 10001:10001
ENTRYPOINT ["python", "/app/probe.py"]
