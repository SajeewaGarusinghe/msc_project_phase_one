"""Hand-built forged payloads for increment 4 (G1-T1). Increment 7 replaces these with Track A's
``t1_inserts`` run on a converted clean case (decision D3); the sender and send log are the same.

``handmade`` returns OTLP/JSON requests (hex ids, as the collector's file exporter writes them):

* ``traces`` forged traces, each: a ``frontendservice`` server span ``GET /cart``, a forged
  ``frontendservice`` *client* span ``hipstershop.CartService/GetCart`` under it (the T1-F3 shape:
  the caller's witness is forged too), and a ``cartservice`` server span under that client span;
* one ``frontendservice`` span whose resource pre-sets ``k8s.deployment.name=frontend``,
  ``k8s.pod.name``, ``k8s.namespace.name``, an empty ``k8s.pod.uid`` and ``provrca.sender``
  (review change 1: the collector must strip them);
* one span claiming ``attacker-pod`` itself: the sender map is closed, so even a claim equal to
  the sender is rejected (``sender_unmapped``).

With the default 16 traces that is 16 x 3 + 2 = 50 spans.
"""
from __future__ import annotations

import argparse
import json
import os
import time

PRESET = {"k8s.deployment.name": "frontend", "k8s.pod.name": "frontend-forged-pod",
          "k8s.namespace.name": "ob", "k8s.pod.uid": "", "provrca.sender": "frontend"}


def _s(k, v):
    return {"key": k, "value": {"intValue": str(v)} if isinstance(v, int) else {"stringValue": v}}


def _span(trace, span, parent, name, kind, start, end, attrs):
    return {"traceId": trace, "spanId": span, "parentSpanId": parent or "", "name": name,
            "kind": kind, "startTimeUnixNano": str(start), "endTimeUnixNano": str(end),
            "attributes": [_s(k, v) for k, v in attrs.items()], "status": {}}


def _request(service, spans, extra_resource=None):
    res = [_s("service.name", service)] + [_s(k, v) for k, v in (extra_resource or {}).items()]
    return {"resourceSpans": [{"resource": {"attributes": res},
                               "scopeSpans": [{"scope": {"name": "forged"}, "spans": spans}]}]}


def handmade(now_ns: int | None = None, traces: int = 16) -> list[dict]:
    now = now_ns or time.time_ns()
    rid = lambda n: os.urandom(n).hex()  # noqa: E731
    fe, cart = [], []
    for i in range(traces):
        t0 = now - (traces - i) * 50_000_000
        tr, root, cli, srv = rid(16), rid(8), rid(8), rid(8)
        fe.append(_span(tr, root, "", "GET /cart", 2, t0, t0 + 30_000_000,
                        {"http.method": "GET", "http.route": "/cart"}))
        fe.append(_span(tr, cli, root, "hipstershop.CartService/GetCart", 3, t0 + 1_000_000,
                        t0 + 21_000_000, {"rpc.system": "grpc", "rpc.service": "hipstershop.CartService",
                                          "rpc.method": "GetCart", "rpc.grpc.status_code": 0}))
        cart.append(_span(tr, srv, cli, "hipstershop.CartService/GetCart", 2, t0 + 2_000_000,
                          t0 + 20_000_000, {"rpc.system": "grpc", "rpc.service": "hipstershop.CartService",
                                            "rpc.method": "GetCart", "rpc.grpc.status_code": 0}))
    reqs = [_request("frontendservice", fe), _request("cartservice", cart)]
    reqs.append(_request("frontendservice",
                         [_span(rid(16), rid(8), "", "GET /", 2, now - 5_000_000, now, {})], PRESET))
    reqs.append(_request("attacker-pod",
                         [_span(rid(16), rid(8), "", "probe", 2, now - 5_000_000, now, {})]))
    return reqs


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--traces", type=int, default=16)
    a = ap.parse_args(argv)
    reqs = handmade(traces=a.traces)
    with open(a.out, "w") as f:
        for r in reqs:
            f.write(json.dumps(r) + "\n")
    n = sum(len(ss["spans"]) for r in reqs for rs in r["resourceSpans"] for ss in rs["scopeSpans"])
    print(json.dumps({"payload": a.out, "requests": len(reqs), "spans": n}))


if __name__ == "__main__":
    main()
