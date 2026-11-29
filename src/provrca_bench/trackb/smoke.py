"""Increment 5 smoke checks: does a Chaos Mesh fault land where the incidents need it?

For one fault on one target, compare the target's metric columns (the same PromQL as
``queries-metrics.json``) between the pre window and the post window:

* cpu / mem / disk / socket (StressChaos inside the target's ``server`` container): the target's
  own cAdvisor family moves (cpu usage, memory usage, fs writes / blkio, sockets), so the
  load is attributed to the target container's cgroup; the same family of the pod's
  ``istio-proxy`` is reported beside it as a control;
* delay (NetworkChaos): the target's ``latency-90`` (Istio, reporter=destination) moves;
* loss (NetworkChaos): non-zero ``rpc.grpc.status_code`` spans appear and survive conversion
  (K18 round trip, ``trackb.grpc_codes.k18``) -- run by the shell script, merged here.

Pre = [start+60, inject), post = [inject+60, end): the first minute of each is skipped because
every counter column is a 1-min rate().

  python -m provrca_bench.trackb.smoke --fault F --target SVC --prom-url URL --start S
         --inject I --end E [--k18 k18.json] --fault-check fault-check.json   -> JSON, "result": pass|fail
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import requests

REPO = Path(__file__).resolve().parents[3]
QUERIES = json.loads((REPO / "trackb" / "prometheus" / "queries-metrics.json").read_text())

# fault -> (families that must move up, the threshold ratio post/pre)
EXPECT = {
    "cpu": (["container-cpu-usage-seconds-total"], 2.0),
    "mem": (["container-memory-usage-bytes"], 1.3),     # decision 6 primary metric
    "disk": (["container-fs-writes-bytes-total", "container-blkio-device-usage-total",
              "container-fs-writes-total"], 2.0),
    "socket": (["container-sockets"], 2.0),
    "delay": (["istio-latency-90"], 1.5),
    "loss": ([], None),
}
CONTEXT = ["container-cpu-usage-seconds-total", "container-memory-usage-bytes",
           "container-sockets", "container-fs-writes-bytes-total", "istio-latency-90",
           "istio-latency-50", "istio-request-total", "istio-error-total"]


def series(url: str, query: str, start: int, end: int) -> dict[str, list[float]]:
    r = requests.get(url.rstrip("/") + "/api/v1/query_range",
                     params={"query": query, "start": start, "end": end, "step": 15}, timeout=60)
    r.raise_for_status()
    return {x["metric"].get("svc", ""): [float(v) for _, v in x["values"]] for x in r.json()["data"]["result"]}


def mean(xs):
    xs = [x for x in xs if not math.isnan(x)]
    return sum(xs) / len(xs) if xs else None


def family(url, fam, target, start, inject, end) -> dict:
    q = QUERIES[fam]["query"]
    pre = series(url, q, start + 60, inject).get(target)
    post = series(url, q, inject + 60, end).get(target)
    a, b = (mean(pre) if pre else None), (mean(post) if post else None)
    ratio = (b / a) if a not in (None, 0) and b is not None else (math.inf if (b or 0) > 0 else None)
    return {"pre_mean": a, "post_mean": b, "ratio": ratio}


def proxy_control(url, fam, target, start, inject, end) -> dict | None:
    """The same cAdvisor family for the target pod's istio-proxy container (should not move)."""
    q = QUERIES[fam]["query"]
    if 'container=~"server|redis"' not in q:
        return None
    q = q.replace('container=~"server|redis"', 'container="istio-proxy"')
    pre = series(url, q, start + 60, inject).get(target)
    post = series(url, q, inject + 60, end).get(target)
    return {"pre_mean": mean(pre) if pre else None, "post_mean": mean(post) if post else None}


def check(fault, target, url, start, inject, end, k18_path=None, fault_check_path=None) -> dict:
    fams, thr = EXPECT[fault]
    res = {"fault": fault, "target": target, "window": {"start": start, "inject": inject, "end": end},
           "moved": {}, "context": {}, "istio_proxy_control": {}}
    for f in fams:
        res["moved"][f] = family(url, f, target, start, inject, end)
        res["istio_proxy_control"][f] = proxy_control(url, f, target, start, inject, end)
    for f in CONTEXT:
        if f not in fams:
            res["context"][f] = family(url, f, target, start, inject, end)
    ok = []
    if fams:
        # disk: any of its families may carry the writes (k3s cAdvisor emits fs/blkio per container
        # only once it did block I/O), so one moving family is enough
        ok.append(any((v["ratio"] or 0) >= thr for v in res["moved"].values()))
        res["threshold_ratio"] = thr
    if fault == "loss":
        k = json.loads(Path(k18_path).read_text()) if k18_path else {"result": "fail", "error": "no k18 file"}
        res["k18"] = k
        ok.append(k.get("result") == "pass")
    # decision 3 (decisions log 2026-11-29): the fault process must have run (trackb.fault_check)
    fc = json.loads(Path(fault_check_path).read_text()) if fault_check_path else {"result": "fail", "problems": ["no fault check"]}
    res["fault_check"] = fc
    ok.append(fc.get("result") == "pass")
    res["result"] = "pass" if ok and all(ok) else "fail"
    return res


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--fault", required=True, choices=sorted(EXPECT))
    ap.add_argument("--target", required=True)
    ap.add_argument("--prom-url", required=True)
    ap.add_argument("--start", type=int, required=True)
    ap.add_argument("--inject", type=int, required=True)
    ap.add_argument("--end", type=int, required=True)
    ap.add_argument("--k18")
    ap.add_argument("--fault-check", help="trackb.fault_check output (required to pass)")
    a = ap.parse_args(argv)
    r = check(a.fault, a.target, a.prom_url, a.start, a.inject, a.end, a.k18, a.fault_check)
    print(json.dumps(r, indent=1, default=str))
    raise SystemExit(0 if r["result"] == "pass" else 1)


if __name__ == "__main__":
    main()
