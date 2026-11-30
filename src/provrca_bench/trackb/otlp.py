"""Read the Track B collector's file-exporter output (OTLP/JSON, one ExportTraceServiceRequest per
line) into span rows with the sender the collector attached.

This is Track B's own small reader for the G1 checks: it reads ``provrca.sender`` straight from
each resource, and shares no code with RCAEval's converter. (Increment 6's ``live_reader`` must be
independent of ``add_sender`` too; it will not import this module.)
"""
from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pandas as pd

SENDER_KEY = "provrca.sender"
ROW_COLUMNS = ["spanID", "parentSpanID", "traceID", "serviceName", "methodName", "operationName",
               "kind", "startTimeUnixNano", "duration", "statusCode", "sender",
               "claimed_service", "k8s.deployment.name", "k8s.pod.name", "k8s.namespace.name",
               "line"]


def _value(v: dict):
    for k in ("stringValue", "intValue", "doubleValue", "boolValue"):
        if k in v:
            return int(v[k]) if k == "intValue" else v[k]
    return None


def attrs(items) -> dict:
    return {a["key"]: _value(a.get("value", {})) for a in items or []}


def iter_resource_spans(path: str | Path, start_line: int = 0) -> Iterator[tuple[int, dict, list]]:
    """Yield (line number, resource attributes, spans) for every ResourceSpans, skipping the first
    ``start_line`` lines (the file is append-only, so a line count marks a point in time)."""
    with open(path) as f:
        for n, line in enumerate(f):
            if n < start_line or not line.strip():
                continue
            for rs in json.loads(line).get("resourceSpans", []):
                spans = [s for ss in rs.get("scopeSpans", []) for s in ss.get("spans", [])]
                yield n, attrs(rs.get("resource", {}).get("attributes")), spans


def _status(span: dict, a: dict) -> int:
    if "rpc.grpc.status_code" in a:
        return int(a["rpc.grpc.status_code"])
    return 2 if span.get("status", {}).get("code") in (2, "STATUS_CODE_ERROR") else 0


def span_rows(path: str | Path, start_line: int = 0) -> pd.DataFrame:
    """One row per span, in the chain's column names (``serviceName`` is the claim, ``sender`` is
    the collector's ``provrca.sender``; a span with no sender attribute gets ``""``, which
    attribution refuses as a configuration error, never as a pass)."""
    rows = []
    for n, res, spans in iter_resource_spans(path, start_line):
        for s in spans:
            a = attrs(s.get("attributes"))
            start, end = int(s["startTimeUnixNano"]), int(s["endTimeUnixNano"])
            rows.append({
                "spanID": s["spanId"].lower(), "parentSpanID": (s.get("parentSpanId") or "").lower(),
                "traceID": s["traceId"].lower(), "serviceName": res.get("service.name") or "",
                "methodName": a.get("rpc.method") or "", "operationName": s.get("name", ""),
                "kind": s.get("kind", 0), "startTimeUnixNano": start,
                "duration": str((end - start) // 1000), "statusCode": str(_status(s, a)),
                "sender": res.get(SENDER_KEY) or "",
                "claimed_service": res.get("provrca.claimed_service") or "",
                "k8s.deployment.name": res.get("k8s.deployment.name") or "",
                "k8s.pod.name": res.get("k8s.pod.name") or "",
                "k8s.namespace.name": res.get("k8s.namespace.name") or "", "line": n})
    return pd.DataFrame(rows, columns=ROW_COLUMNS)


def count_lines(path: str | Path) -> int:
    with open(path) as f:
        return sum(1 for _ in f)
