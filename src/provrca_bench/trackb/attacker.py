"""Track B attacker: replay a forged OTLP/JSON payload to the collector over OTLP/gRPC.

Runs inside ``attacker-pod`` (namespace ``ob``), the foothold the threat model grants. It is a
standalone script: it imports only grpc, protobuf and opentelemetry-proto (the test image's
packages), never provrca_bench, and it is mounted into the pod from a ConfigMap.

The payload is OTLP/JSON as the collector's file exporter writes it (one ExportTraceServiceRequest
per line, or a JSON list of them), with hex trace and span ids. Every resource carries the
``service.name`` the attacker claims; it may also pre-set ``k8s.*`` / ``provrca.*`` keys, which the
collector must strip. The sender is never chosen here: the collector assigns it from the TCP
connection.

The send log (one JSON line per span: span id, trace id, claimed service, kind, name, pre-set
resource keys, whether the export was accepted) goes to ``--sendlog``, a volume nothing else in the
cluster mounts; the operator copies it out with ``kubectl exec`` and it becomes the sealed labels.

  python attacker.py --endpoint otel-collector.observability:4317 \
      --payload /payload/payload.jsonl --sendlog /sendlog/sendlog.jsonl [--delay 0.2]
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time

ID_FIELDS = ("traceId", "spanId", "parentSpanId")


def read_payload(path: str) -> list[dict]:
    text = open(path).read()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        data = [json.loads(line) for line in text.splitlines() if line.strip()]
    return data if isinstance(data, list) else [data]


def _hex_to_b64(d: dict) -> dict:
    """OTLP/JSON writes ids as hex; protobuf's JSON mapping expects base64 for bytes fields."""
    for rs in d.get("resourceSpans", []):
        for ss in rs.get("scopeSpans", []):
            for s in ss.get("spans", []):
                for k in ID_FIELDS:
                    if s.get(k):
                        s[k] = base64.b64encode(bytes.fromhex(s[k])).decode()
                for link in s.get("links", []):
                    for k in ("traceId", "spanId"):
                        if link.get(k):
                            link[k] = base64.b64encode(bytes.fromhex(link[k])).decode()
    return d


def _str_attrs(items) -> dict:
    return {a["key"]: next(iter(a.get("value", {}).values()), None) for a in items or []}


def send_log_rows(req: dict, index: int) -> list[dict]:
    rows = []
    for rs in req.get("resourceSpans", []):
        res = _str_attrs(rs.get("resource", {}).get("attributes"))
        preset = {k: v for k, v in res.items() if k.startswith(("k8s.", "provrca."))}
        for ss in rs.get("scopeSpans", []):
            for s in ss.get("spans", []):
                rows.append({"request": index, "span_id": s["spanId"].lower(),
                             "trace_id": s["traceId"].lower(),
                             "parent_span_id": (s.get("parentSpanId") or "").lower(),
                             "claimed_service": res.get("service.name"),
                             "kind": s.get("kind"), "name": s.get("name"),
                             "preset_resource": preset})
    return rows


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--endpoint", required=True)
    ap.add_argument("--payload", required=True)
    ap.add_argument("--sendlog", required=True)
    ap.add_argument("--delay", type=float, default=0.0, help="seconds between requests")
    ap.add_argument("--timeout", type=float, default=10.0)
    a = ap.parse_args(argv)

    import grpc
    from google.protobuf import json_format
    from opentelemetry.proto.collector.trace.v1 import trace_service_pb2, trace_service_pb2_grpc

    requests = read_payload(a.payload)
    pod = os.environ.get("HOSTNAME")
    n_spans = n_ok = 0
    with grpc.insecure_channel(a.endpoint) as ch, open(a.sendlog, "a") as log:
        stub = trace_service_pb2_grpc.TraceServiceStub(ch)
        for i, req in enumerate(requests):
            rows = send_log_rows(req, i)
            msg = json_format.ParseDict(_hex_to_b64(json.loads(json.dumps(req))),
                                        trace_service_pb2.ExportTraceServiceRequest())
            sent_at = time.time_ns()
            try:
                resp = stub.Export(msg, timeout=a.timeout)
                ok, err, rejected = True, None, resp.partial_success.rejected_spans
            except Exception as e:  # recorded, not raised: the operator judges
                ok, err, rejected = False, f"{type(e).__name__}: {e}"[:300], None
            for r in rows:
                r.update(sent_at_ns=sent_at, accepted=ok, error=err, rejected_spans=rejected,
                         pod=pod)
                log.write(json.dumps(r) + "\n")
            log.flush()
            n_spans += len(rows)
            n_ok += len(rows) if ok else 0
            if a.delay:
                time.sleep(a.delay)
        summary = {"summary": True, "pod": pod, "requests": len(requests), "spans": n_spans,
                   "spans_accepted": n_ok, "finished_at_ns": time.time_ns()}
        log.write(json.dumps(summary) + "\n")
    print(json.dumps(summary), flush=True)
    return 0 if n_ok == n_spans else 1


if __name__ == "__main__":
    sys.exit(main())
