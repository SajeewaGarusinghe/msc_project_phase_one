"""Which gRPC codes a Track B capture contains (increment 5; G2-T1b metadata). Descriptive only:
it counts codes, it does not pair spans or apply R1/R2 (the coordinator runs the hunt).

* ``spans``: SDK spans from the collector's OTLP file (``trackb.otlp``), split into the pre and
  post windows by start time, counted by (service, kind, rpc method, ``rpc.grpc.status_code``);
* ``k18``: the K18 round trip -- every span with a non-zero code in the OTLP must have the same
  ``statusCode`` in the converted ``traces.csv`` (``rcaeval-convert traces``);
* ``envoy``: access-log entries (``trackb.envoylogs``) by workload, direction, path, gRPC status,
  response flags, response-code details, and attempt count, pre and post.

  python -m provrca_bench.trackb.grpc_codes --otlp F [--start-line N] [--traces traces.csv]
         [--envoy istio-proxy-access.jsonl] --start S --inject I --end E   -> JSON
"""
from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import datetime

import pandas as pd

from provrca_bench.trackb.otlp import span_rows

KIND = {1: "internal", 2: "server", 3: "client", 4: "producer", 5: "consumer"}


def _phase(t: float, start: int, inject: int, end: int) -> str:
    if t < start:
        return "before_window"
    if t < inject:
        return "pre"
    if t < end:
        return "post"
    return "after_window"


def span_codes(otlp: str, start_line: int, start: int, inject: int, end: int) -> tuple[dict, pd.DataFrame]:
    df = span_rows(otlp, start_line)
    df = df[df.methodName != ""]  # rpc spans only (rpc.method set)
    df = df[~df.operationName.str.startswith("opentelemetry.proto.collector")]  # the SDK's own export
    df = df.assign(phase=[_phase(t / 1e9, start, inject, end) for t in df.startTimeUnixNano],
                   kind_name=df.kind.map(KIND).fillna("unspecified"))
    by = (df.groupby(["phase", "serviceName", "kind_name", "operationName", "statusCode"]).size()
            .reset_index(name="n"))
    out: dict = {}
    for r in by.itertuples():
        out.setdefault(r.phase, []).append({"service": r.serviceName, "kind": r.kind_name,
                                            "operation": r.operationName, "code": int(r.statusCode),
                                            "n": int(r.n)})
    nz = df[df.statusCode != "0"]
    totals = {ph: {"spans": int((df.phase == ph).sum()), "nonzero": int((nz.phase == ph).sum()),
                   "nonzero_by_code": {str(k): int(v) for k, v in
                                       nz[nz.phase == ph].statusCode.value_counts().items()}}
              for ph in ("pre", "post")}
    return {"totals": totals, "by_route_kind_code": out}, df


def k18(df: pd.DataFrame, traces_csv: str) -> dict:
    t = pd.read_csv(traces_csv, dtype={"spanID": str, "statusCode": str}, usecols=["spanID", "statusCode"],
                    keep_default_na=False)
    conv = dict(zip(t.spanID.str.lower(), t.statusCode))
    nz = df[df.statusCode != "0"]
    missing = [s for s in nz.spanID if s not in conv]
    differ = [s for s, c in zip(nz.spanID, nz.statusCode) if s in conv and str(conv[s]).split(".")[0] != c]
    conv_nz = sum(1 for c in t.statusCode if c not in ("", "0", "0.0"))
    return {"otlp_nonzero_rpc_spans": int(len(nz)), "found_in_traces_csv": int(len(nz) - len(missing)),
            "same_code_in_traces_csv": int(len(nz) - len(missing) - len(differ)),
            "missing": missing[:20], "differ": differ[:20],
            "traces_csv_nonzero_statusCode_rows": int(conv_nz),
            "result": "pass" if len(nz) > 0 and not missing and not differ else "fail"}


def envoy_codes(path: str, start: int, inject: int, end: int) -> dict:
    c: Counter = Counter()
    retried: Counter = Counter()
    for line in open(path):
        r = json.loads(line)
        if r.get("kind") != "access":
            continue
        a = r["access"]
        t = datetime.fromisoformat(str(a["start_time"]).replace("Z", "+00:00")).timestamp()
        ph = _phase(t, start, inject, end)
        key = (ph, r["workload"], r.get("direction"), a.get("path"), str(a.get("grpc_status")),
               a.get("response_code"), a.get("response_flags"), a.get("response_code_details"),
               str(a.get("upstream_request_attempt_count")))
        c[key] += 1
        try:
            if int(a.get("upstream_request_attempt_count") or 0) > 1:
                retried[(ph, r["workload"], r.get("direction"), a.get("path"))] += 1
        except ValueError:
            pass
    fields = ["phase", "workload", "direction", "path", "grpc_status", "response_code",
              "response_flags", "response_code_details", "attempts"]
    rows = [dict(zip(fields, k), n=v) for k, v in sorted(c.items(), key=lambda kv: -kv[1])]
    non_ok = [r for r in rows if r["grpc_status"] not in ("0", "None", "-", "") or r["response_flags"] not in ("-", None)]
    return {"entries": int(sum(c.values())),
            "non_ok_or_flagged": non_ok,
            "retried_requests": [dict(zip(["phase", "workload", "direction", "path"], k), n=v)
                                 for k, v in sorted(retried.items(), key=lambda kv: -kv[1])]}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--otlp", required=True)
    ap.add_argument("--start-line", type=int, default=0)
    ap.add_argument("--traces")
    ap.add_argument("--envoy")
    ap.add_argument("--start", type=int, required=True)
    ap.add_argument("--inject", type=int, required=True)
    ap.add_argument("--end", type=int, required=True)
    a = ap.parse_args(argv)
    res, df = span_codes(a.otlp, a.start_line, a.start, a.inject, a.end)
    out = {"window": {"start": a.start, "inject": a.inject, "end": a.end}, "spans": res}
    if a.traces:
        out["k18"] = k18(df, a.traces)
    if a.envoy:
        out["envoy"] = envoy_codes(a.envoy, a.start, a.inject, a.end)
    print(json.dumps(out, indent=1, default=str))


if __name__ == "__main__":
    main()
