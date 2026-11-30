"""Export the ``istio-proxy`` streams of a Track B capture as a separate artefact (increment 5).

G2 (review change 5, K20) needs Envoy's own log strings: response flags (``UT`` upstream
timeout, ``UF``/``URX``/``UH`` ...), ``response_code_details``, the gRPC status Envoy saw or
generated, and the attempt count (retries). Istio's access log is turned on in ``helm/istiod.yaml``
(JSON). These lines never go into ``logs.csv`` (RE2-OB has no proxy logs); they are written to
``<case>/istio-proxy-access.jsonl``, one object per line:

* ``time`` -- the kubelet's timestamp of the line (``kubectl logs --timestamps``);
* ``pod``, ``workload`` -- the stream: pod name and its owning Deployment (from ``pods.json``,
  never from the log body), so ``workload`` is the sidecar's own identity;
* ``kind`` -- ``access`` (a JSON access-log entry) or ``other`` (Envoy/pilot-agent diagnostics);
* ``direction`` -- ``inbound`` / ``outbound`` for access entries (``upstream_cluster`` prefix);
* ``access`` -- the access-log object exactly as Envoy wrote it, or ``message`` for other lines.

  python -m provrca_bench.trackb.envoylogs RAW_DIR OUT.jsonl  -> JSON summary on stdout
"""
from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

from provrca_bench.trackb.kubelogs import deployment_of, is_stream_error, parse_line

PROXY_CONTAINER = "istio-proxy"


def direction(entry: dict) -> str:
    c = str(entry.get("upstream_cluster") or "")
    if c.startswith("inbound|"):
        return "inbound"
    if c.startswith("outbound|") or c in ("PassthroughCluster", "BlackHoleCluster"):
        return "outbound"
    return "unknown"


def parse_message(msg: str) -> dict:
    try:
        b = json.loads(msg)
    except (json.JSONDecodeError, ValueError):
        return {"kind": "other", "message": msg}
    if isinstance(b, dict) and "start_time" in b and "response_flags" in b:
        return {"kind": "access", "direction": direction(b), "access": b}
    return {"kind": "other", "message": msg}


def convert(raw_dir: str | Path, out: str | Path) -> dict:
    raw_dir = Path(raw_dir)
    pods = {p["metadata"]["name"]: p for p in json.loads((raw_dir / "pods.json").read_text())["items"]}
    lines, kinds, unknown_pods = Counter(), Counter(), []
    with open(out, "w") as f:
        for path in sorted((raw_dir / "logs").glob(f"*__{PROXY_CONTAINER}.log")):
            pod = path.stem.partition("__")[0]
            dep = deployment_of(pods[pod]) if pod in pods else None
            if dep is None:
                unknown_pods.append(pod)
                dep = ""
            for raw in open(path, errors="replace"):
                if not raw.strip() or is_stream_error(raw):
                    continue
                ts, msg = parse_line(raw)
                rec = {"time": ts, "pod": pod, "workload": dep, **parse_message(msg)}
                f.write(json.dumps(rec) + "\n")
                lines[dep] += 1
                kinds[rec["kind"]] += 1
    return {"lines_by_workload": dict(lines), "lines_by_kind": dict(kinds),
            "pods_without_owner": unknown_pods}


if __name__ == "__main__":
    print(json.dumps(convert(sys.argv[1], sys.argv[2]), indent=1))
