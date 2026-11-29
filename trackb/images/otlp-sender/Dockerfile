# Throwaway test image for Track B: an OTLP/gRPC sender and network probes.
# Built on the worker and imported into k3d (never pushed). Versions: ../../versions.lock.
ARG BASE=python:3.12.16-slim
FROM ${BASE}
ARG PIP_PKGS
RUN pip install --no-cache-dir ${PIP_PKGS} && pip freeze > /pip-freeze.txt
COPY probe.py /app/probe.py
USER 10001:10001
ENTRYPOINT ["python", "/app/probe.py"]
