"""G2-T1b probe (increment 5): server-span durations of one callee, by caller and operation, from
an OTLP slice -- used only to set a stress capture's timeout before that capture (latency only;
no client/server pairing verdicts, no R1/R2).

  python -m provrca_bench.trackb.stress_probe OTLP START_LINE SERVICE FROM_UNIX -> JSON
  python -m provrca_bench.trackb.stress_probe --endpoints CASE/istio-proxy-access.jsonl -> JSON
      (client_cancel: per-endpoint p50 of the frontend sidecar's inbound durations, in seconds)
"""
from __future__ import annotations

import json
import sys

from provrca_bench.trackb.otlp import span_rows


def quantiles(otlp: str, start_line: int, service: str, t_from: float) -> dict:
    df = span_rows(otlp, start_line)
    df = df[df.startTimeUnixNano >= t_from * 1e9]
    parent_svc = dict(zip(df.spanID, df.serviceName))
    srv = df[(df.serviceName == service) & (df.kind == 2) & (df.methodName != "")].copy()
    srv["caller"] = srv.parentSpanID.map(parent_svc).fillna("?")
    srv["ms"] = srv.duration.astype(int) / 1000
    out = {}
    for (caller, op), g in srv.groupby(["caller", "operationName"]):
        q = g.ms.quantile([0.5, 0.75, 0.9]).round(2).tolist()
        out[f"{caller} -> {op}"] = {"n": int(len(g)), "p50_ms": q[0], "p75_ms": q[1], "p90_ms": q[2]}
    q = srv.ms.quantile([0.5, 0.75, 0.9]).round(2).tolist() if len(srv) else [None] * 3
    return {"service": service, "from": t_from, "all": {"n": int(len(srv)), "p50_ms": q[0],
            "p75_ms": q[1], "p90_ms": q[2]}, "by_caller_operation": out}


ENDPOINTS = {("GET", "/"): "GET /", ("POST", "/setCurrency"): "POST /setCurrency",
             ("GET", "/cart"): "GET /cart", ("POST", "/cart"): "POST /cart",
             ("POST", "/cart/checkout"): "POST /cart/checkout"}


def endpoint_p50(envoy_jsonl: str) -> dict:
    """Seconds, from the frontend sidecar's inbound access-log ``duration`` (ms) per endpoint."""
    import statistics
    d: dict[str, list[float]] = {}
    for line in open(envoy_jsonl):
        r = json.loads(line)
        if r.get("kind") != "access" or r["workload"] != "frontend" or r.get("direction") != "inbound":
            continue
        a = r["access"]
        path = str(a.get("path") or "").split("?")[0]
        key = "GET /product" if a.get("method") == "GET" and path.startswith("/product/") \
            else ENDPOINTS.get((a.get("method"), path))
        if key:
            d.setdefault(key, []).append(float(a["duration"]))
    return {k: round(statistics.median(v) / 1000, 4) for k, v in sorted(d.items())}, \
        {k: len(v) for k, v in sorted(d.items())}


if __name__ == "__main__":
    if sys.argv[1] == "--endpoints":
        p50, n = endpoint_p50(sys.argv[2])
        print(json.dumps({"p50_s": p50, "n": n}))
    else:
        print(json.dumps(quantiles(sys.argv[1], int(sys.argv[2]), sys.argv[3], float(sys.argv[4])), indent=1))
