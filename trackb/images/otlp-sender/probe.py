"""Track B test probe: send one OTLP span, or test TCP / HTTP reachability.

Every subcommand prints exactly one JSON object on stdout and exits 0, so the calling script
decides pass or fail from the JSON, not from the exit code.

  probe.py send-span --endpoint H:P --service S --span-name N [--attr k=v ...]
                    [--kind server|client] [--count N] [--rpc-service S --rpc-method M]
  probe.py tcp  --host H --port P [--timeout 3]
  probe.py http --url URL [--method GET|POST] [--timeout 3]
"""
import argparse
import json
import os
import socket
import time
import urllib.error
import urllib.request


def send_span(a):
    import grpc
    from opentelemetry.proto.collector.trace.v1 import trace_service_pb2, trace_service_pb2_grpc
    from opentelemetry.proto.common.v1 import common_pb2
    from opentelemetry.proto.resource.v1 import resource_pb2
    from opentelemetry.proto.trace.v1 import trace_pb2

    attrs = [common_pb2.KeyValue(key="service.name",
                                 value=common_pb2.AnyValue(string_value=a.service))]
    for kv in a.attr or []:
        k, _, v = kv.partition("=")
        attrs.append(common_pb2.KeyValue(key=k, value=common_pb2.AnyValue(string_value=v)))
    kind = {"server": trace_pb2.Span.SPAN_KIND_SERVER,
            "client": trace_pb2.Span.SPAN_KIND_CLIENT}[a.kind]
    span_attrs = []
    if a.rpc_method:
        for k, v in (("rpc.system", "grpc"), ("rpc.service", a.rpc_service or ""),
                     ("rpc.method", a.rpc_method)):
            span_attrs.append(common_pb2.KeyValue(key=k, value=common_pb2.AnyValue(string_value=v)))
        span_attrs.append(common_pb2.KeyValue(key="rpc.grpc.status_code",
                                              value=common_pb2.AnyValue(int_value=0)))
    now = time.time_ns()
    trace_id = os.urandom(16)
    spans = []
    for i in range(a.count):
        t = now - (a.count - i) * 2_000_000
        spans.append(trace_pb2.Span(trace_id=trace_id if a.count == 1 else os.urandom(16),
                                    span_id=os.urandom(8), name=a.span_name, kind=kind,
                                    attributes=span_attrs,
                                    start_time_unix_nano=t - 1_000_000, end_time_unix_nano=t))
    span_id = spans[0].span_id
    req = trace_service_pb2.ExportTraceServiceRequest(resource_spans=[trace_pb2.ResourceSpans(
        resource=resource_pb2.Resource(attributes=attrs),
        scope_spans=[trace_pb2.ScopeSpans(spans=spans)])])
    out = {"op": "send-span", "endpoint": a.endpoint, "trace_id": trace_id.hex(),
           "span_id": span_id.hex(), "span_name": a.span_name,
           "sent_resource": {kv.key: kv.value.string_value for kv in attrs},
           "pod": os.environ.get("HOSTNAME"), "kind": a.kind,
           "span_ids": [sp.span_id.hex() for sp in spans]}
    try:
        with grpc.insecure_channel(a.endpoint) as ch:
            resp = trace_service_pb2_grpc.TraceServiceStub(ch).Export(req, timeout=a.timeout)
        out.update(ok=True, rejected_spans=resp.partial_success.rejected_spans)
    except Exception as e:  # report, do not raise: the caller judges
        out.update(ok=False, error=f"{type(e).__name__}: {e}"[:400])
    return out


def tcp(a):
    out = {"op": "tcp", "host": a.host, "port": a.port}
    t0 = time.monotonic()
    try:
        with socket.create_connection((a.host, a.port), timeout=a.timeout):
            out.update(connected=True)
    except Exception as e:
        out.update(connected=False, error=f"{type(e).__name__}: {e}"[:200])
    out["seconds"] = round(time.monotonic() - t0, 3)
    return out


def http(a):
    out = {"op": "http", "url": a.url, "method": a.method}
    try:
        data = b"" if a.method == "POST" else None
        req = urllib.request.Request(a.url, method=a.method, data=data)
        with urllib.request.urlopen(req, timeout=a.timeout) as r:
            out.update(responded=True, status=r.status, body=r.read(300).decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        out.update(responded=True, status=e.code, body=e.read(300).decode("utf-8", "replace"))
    except Exception as e:
        out.update(responded=False, error=f"{type(e).__name__}: {e}"[:200])
    return out


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("send-span")
    s.add_argument("--endpoint", required=True)
    s.add_argument("--service", required=True)
    s.add_argument("--span-name", required=True)
    s.add_argument("--attr", action="append")
    s.add_argument("--kind", choices=["server", "client"], default="server")
    s.add_argument("--count", type=int, default=1)
    s.add_argument("--rpc-service")
    s.add_argument("--rpc-method")
    s.add_argument("--timeout", type=float, default=10)
    t = sub.add_parser("tcp")
    t.add_argument("--host", required=True)
    t.add_argument("--port", type=int, required=True)
    t.add_argument("--timeout", type=float, default=3)
    h = sub.add_parser("http")
    h.add_argument("--url", required=True)
    h.add_argument("--method", default="GET")
    h.add_argument("--timeout", type=float, default=3)
    a = ap.parse_args()
    print(json.dumps({"send-span": send_span, "tcp": tcp, "http": http}[a.cmd](a)), flush=True)


if __name__ == "__main__":
    main()
