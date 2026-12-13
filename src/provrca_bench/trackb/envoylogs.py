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

Given a window (K40, decided 13 Dec 2026) a line is kept only if its kubelet timestamp lies in the
closed ``[start, end]``, as in ``kubelogs``. This artefact is not an RE2 modality, so comparability
does not require it; it is bounded because ``grpc_codes`` is already given ``--start``/``--end``, and
an unbounded access log would disagree with the gRPC tally about the case's extent -- in the one
artefact the G2 / K20 evidence uses to cross-check the trace side.

  python -m provrca_bench.trackb.envoylogs RAW_DIR OUT.jsonl [START END]  -> JSON summary on stdout
"""
from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

from provrca_bench.trackb.kubelogs import deployment_of, is_stream_error, parse_line
from provrca_bench.trackb.window import Window, rfc3339_to_ns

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


def convert(raw_dir: str | Path, out: str | Path, window: Window | None = None) -> dict:
    raw_dir = Path(raw_dir)
    pods = {p["metadata"]["name"]: p for p in json.loads((raw_dir / "pods.json").read_text())["items"]}
    lines, kinds, unknown_pods = Counter(), Counter(), []
    trim = {"field": "time", "unit": "nanoseconds", "unit_per_second": 1_000_000_000,
            "input": 0, "kept": 0, "dropped_before_start": 0, "dropped_after_end": 0,
            "max_before_start_s": 0.0, "max_after_end_s": 0.0, "unparsable_timestamp_kept": 0}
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
                if window is not None:
                    trim["input"] += 1
                    try:
                        t = rfc3339_to_ns(ts)
                    except ValueError:
                        trim["unparsable_timestamp_kept"] += 1
                        trim["kept"] += 1
                        t = None
                    if t is not None:
                        if t < window.start_ns:
                            trim["dropped_before_start"] += 1
                            trim["max_before_start_s"] = max(
                                trim["max_before_start_s"], round((window.start_ns - t) / 1e9, 3))
                            continue
                        if t > window.end_ns:
                            trim["dropped_after_end"] += 1
                            trim["max_after_end_s"] = max(
                                trim["max_after_end_s"], round((t - window.end_ns) / 1e9, 3))
                            continue
                        trim["kept"] += 1
                rec = {"time": ts, "pod": pod, "workload": dep, **parse_message(msg)}
                f.write(json.dumps(rec) + "\n")
                lines[dep] += 1
                kinds[rec["kind"]] += 1
    res = {"lines_by_workload": dict(lines), "lines_by_kind": dict(kinds),
           "pods_without_owner": unknown_pods}
    if window is not None:
        got = trim["kept"] + trim["dropped_before_start"] + trim["dropped_after_end"]
        if got != trim["input"]:
            raise AssertionError(f"window trim accounting does not close: {got} != {trim['input']}")
        res["window"] = window.as_dict()
        res["window_trim"] = trim
    return res


if __name__ == "__main__":
    w = Window(int(sys.argv[3]), int(sys.argv[4])) if len(sys.argv) > 4 else None
    print(json.dumps(convert(sys.argv[1], sys.argv[2], w), indent=1))
