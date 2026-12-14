"""Incident validity rules for Track B (decisions log 2026-11-29, "Incident validity rules for
Track B, pre-registered before any incident"): pure predicates plus the Prometheus / cluster
probes that feed them. Subcommands (each prints JSON, exit 1 on a failed check):

  gate      decision 1: the START gate (restartCount 0, <= 30 socket fds in currencyservice and
            paymentservice, memory usage < 60 % of the limit for every server container)
  validity  decision 2 (as amended 29 Nov): the exported metrics.csv CPU and memory columns of
            every ob service (<= 1 % NaN, no NaN run > 30 s), `up` of the node's cAdvisor and
            node-exporter jobs, collector lag; raw cAdvisor sample counts and gaps are descriptive
  devices   decision 4: the block-device check over a window (+ the node's view of 8:0)
  inject    decision 3: inject_time = the fault process start; invalid if > 5 s after nominal
  target    dose-rule entry, amended 29 Nov: a restart or OOMKill of the target container during
            the fault makes the capture invalid for every fault type (capture_incident.sh polls the
            target's containerStatuses into target-status.jsonl; export_case.sh exits 3 on it)
  oom       inc7 review R7: no increase of the target's container_oom_events_total in the fault
            window (absent series = invalid, fail-closed)
  chaos-sample / chaos-liveness   inc7 review R7 / A10: the chaos object polled through the fault;
            every poll must pass fault_check with unchanged process identities
  Exit codes for export_case.sh: `inject` exits 3 when a start time exists but is late (R5), 1 when
  there is none; the others exit 1 when invalid (export_case.sh maps them to 3).

Thresholds are the pre-registered values; they are module constants, never tuned per run.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

# decision 1
GATE_MAX_SOCKETS = 30
GATE_SOCKET_SERVICES = ("currencyservice", "paymentservice")
GATE_MAX_MEM_FRAC = 0.60
# decision 2
MAX_NAN_FRAC = 0.01          # decision 2 as amended: metrics.csv columns, per window
MAX_NAN_RUN_S = 30.0
MAX_LAG_S = 60.0
OB_SERVICES = ("adservice", "cartservice", "checkoutservice", "currencyservice", "emailservice", "frontend",
               "paymentservice", "productcatalogservice", "recommendationservice", "shippingservice", "redis")
VALIDITY_FAMILIES = ("container-cpu-usage-seconds-total", "container-memory-usage-bytes")
SCRAPE_INTERVAL_S = 15.0
# decision 3
MAX_INJECT_DELAY_S = 5.0
# decision 4
DISK_DEV, DM_DEV = "/dev/sda", "/dev/dm-0"
DEV_TOL = 0.05

CADV = 'job="kubernetes-nodes-cadvisor"'


# ---- pure predicates ----------------------------------------------------------------------------

def gate_verdict(restarts: dict[str, int], sockets: dict[str, float], mem_usage: dict[str, float],
                 mem_limit: dict[str, float]) -> dict:
    """decision 1. restarts: {pod/container: restartCount} for every server container;
    sockets / mem_*: {svc: value} from cAdvisor at START."""
    reasons = [f"{k} restartCount {v}" for k, v in sorted(restarts.items()) if v != 0]
    for s in GATE_SOCKET_SERVICES:
        v = sockets.get(s)
        if v is None or v > GATE_MAX_SOCKETS:
            reasons.append(f"{s} socket fds {v} > {GATE_MAX_SOCKETS}")
    frac = {}
    for s, u in sorted(mem_usage.items()):
        lim = mem_limit.get(s)
        if not lim:
            reasons.append(f"{s} has no memory limit series")
            continue
        frac[s] = u / lim
        if frac[s] >= GATE_MAX_MEM_FRAC:
            reasons.append(f"{s} memory {u / 2**20:.1f}Mi = {frac[s]:.0%} of limit >= {GATE_MAX_MEM_FRAC:.0%}")
    return {"passed": not reasons, "reasons": reasons, "restarts": restarts, "sockets": sockets,
            "mem_frac_of_limit": {k: round(v, 4) for k, v in frac.items()}}


def window_samples(times: list[float], t0: float, t1: float, interval: float = SCRAPE_INTERVAL_S) -> dict:
    ts = sorted(t for t in times if t0 <= t < t1)
    expected = (t1 - t0) / interval
    gaps = [b - a for a, b in zip(ts, ts[1:])]
    return {"n": len(ts), "expected": expected,
            "missing_frac": max(0.0, expected - len(ts)) / expected if expected > 0 else 0.0,
            "max_gap_s": max(gaps) if gaps else None}


def lag_violations(lags: list[dict], t0: float, t1: float) -> list[tuple[float, float]]:
    """pairs of consecutive polls in [t0, t1) both over MAX_LAG_S"""
    xs = sorted((x for x in lags if t0 <= x["t"] < t1 and x.get("lag_s") is not None), key=lambda x: x["t"])
    return [(a["t"], b["t"]) for a, b in zip(xs, xs[1:]) if a["lag_s"] > MAX_LAG_S and b["lag_s"] > MAX_LAG_S]


def nan_stats(values, times) -> dict:
    """NaN fraction and the longest NaN run (seconds, as rows x the median step) of one column"""
    import math
    vals = [v is None or (isinstance(v, float) and math.isnan(v)) for v in values]
    ts = list(times)
    n = len(vals)
    if n == 0:
        return {"rows": 0, "nan_frac": 1.0, "longest_nan_run_s": float("inf")}
    steps = sorted(b - a for a, b in zip(ts, ts[1:]))
    step = steps[len(steps) // 2] if steps else 1.0
    run = best = 0
    for x in vals:
        run = run + 1 if x else 0
        best = max(best, run)
    return {"rows": n, "nan_frac": sum(vals) / n, "longest_nan_run_s": best * step}


def metrics_csv_verdict(df, windows: dict[str, tuple[float, float]], services=OB_SERVICES,
                        families=VALIDITY_FAMILIES) -> dict:
    """decision 2 (i): invalid if any ob service's CPU or memory column has > 1 % NaN rows or a NaN
    run > 30 s in a window; a missing column counts as all NaN"""
    reasons, per = [], {}
    for name, (t0, t1) in windows.items():
        w = df[(df["time"] >= t0) & (df["time"] < t1)]
        per[name] = {}
        for svc in services:
            for fam in families:
                col = f"{svc}_{fam}"
                st = nan_stats(w[col].tolist() if col in w else [None] * len(w), w["time"].tolist())
                if col not in w:
                    st["missing_column"] = True
                per[name][col] = st
                if st["nan_frac"] > MAX_NAN_FRAC:
                    reasons.append(f"{name}: {col} {st['nan_frac']:.2%} NaN > {MAX_NAN_FRAC:.0%}")
                if st["longest_nan_run_s"] > MAX_NAN_RUN_S:
                    reasons.append(f"{name}: {col} NaN run {st['longest_nan_run_s']:.0f}s > {MAX_NAN_RUN_S:.0f}s")
    return {"valid": not reasons, "reasons": reasons, "columns": per}


def validity_verdict(windows: dict[str, tuple[float, float]], cpu_times: list[float],
                     up_min: dict[str, dict[str, float | None]], lags: list[dict], metrics_df=None) -> dict:
    """decision 2 as amended, per window ("pre", "fault"): invalid if (i) [when metrics_df is given:
    the exported metrics.csv] an ob service's CPU or memory column is > 1 % NaN or has a NaN run
    > 30 s; (ii) `up` of the node's cAdvisor or node-exporter job < 1; (iii) collector lag > 60 s at
    two consecutive polls. Raw cAdvisor sample counts and gaps are descriptive only."""
    reasons, per = [], {}
    for name, (t0, t1) in windows.items():
        w = {"raw_cadvisor_samples": window_samples(cpu_times, t0, t1)}      # descriptive, never failing
        w["up_min"] = up_min.get(name, {})
        w["lag_violations"] = lag_violations(lags, t0, t1)
        w["lag_polls"] = sum(1 for x in lags if t0 <= x["t"] < t1)
        per[name] = w
        for job, v in w["up_min"].items():
            if v is None or v < 1:
                reasons.append(f"{name}: up of {job} min {v}")
        if w["lag_violations"]:
            reasons.append(f"{name}: collector lag > {MAX_LAG_S:.0f}s at two consecutive polls")
    mc = None
    if metrics_df is not None:
        mc = metrics_csv_verdict(metrics_df, windows)
        reasons += mc["reasons"]
    return {"valid": not reasons, "reasons": reasons, "windows": per, "metrics_csv": mc,
            "metrics_csv_checked": metrics_df is not None,
            "thresholds": {"max_nan_frac": MAX_NAN_FRAC, "max_nan_run_s": MAX_NAN_RUN_S,
                           "max_lag_s": MAX_LAG_S, "scrape_interval_s": SCRAPE_INTERVAL_S}}


def inject_verdict(nominal: float, issued: float | None, started: float | None, definition: str) -> dict:
    """decision 3: inject_time = the fault process start; invalid if it is > 5 s after nominal"""
    reasons = []
    if started is None:
        reasons.append("no fault-process start time")
    elif started - nominal > MAX_INJECT_DELAY_S:
        reasons.append(f"inject_time - nominal = {started - nominal:.2f}s > {MAX_INJECT_DELAY_S:.0f}s")
    return {"valid": not reasons, "reasons": reasons, "nominal": nominal, "issued": issued,
            "inject_time": started, "inject_time_int": int(started) if started is not None else None,
            "definition": definition}


def inject_exit_code(verdict: dict, fault_check_result: str | None) -> int:
    """inc7 review R5: 0 valid; 3 the fault process started but late (invalid: re-run once); 1 no
    start time or a failing fault-process check (stop)"""
    if fault_check_result != "pass" or verdict.get("inject_time") is None:
        return 1
    return 0 if verdict["valid"] else 3


def _close(a: float, b: float, tol: float = DEV_TOL) -> bool:
    if a == 0 and b == 0:
        return True
    return abs(a - b) <= tol * max(abs(a), abs(b))


def device_verdict(dev_increase: dict[str, float], sda_series_present: bool, blkio_sda: float,
                   fs_rw_sda: float, node_8_0: str | None, target_dev: dict[str, float] | None = None) -> dict:
    """decision 4. dev_increase: {device: bytes of `ob` container IO in the window (blkio)};
    blkio_sda / fs_rw_sda: unscaled blkio vs fs reads + writes on sda over the window;
    node_8_0: readlink of /sys/dev/block/8:0 on a k3d node; target_dev: for a disk fault, the
    target's {device: bytes} over the fault window."""
    reasons = []
    if not sda_series_present:
        reasons.append(f"{DISK_DEV} (8:0) absent from the ob cAdvisor series over the window")
    other = {d: v for d, v in dev_increase.items() if d not in (DISK_DEV, DM_DEV) and v > 0}
    if other:
        reasons.append(f"ob container IO on other devices: {other}")
    if not _close(blkio_sda, fs_rw_sda):
        reasons.append(f"blkio {blkio_sda:.4g} vs fs reads+writes {fs_rw_sda:.4g} on {DISK_DEV} differ > {DEV_TOL:.0%}")
    if node_8_0 is not None and not node_8_0.rstrip().endswith("/sda"):
        reasons.append(f"/sys/dev/block/8:0 is {node_8_0!r}, not sda")
    if target_dev is not None:
        a, b = target_dev.get(DISK_DEV, 0.0), target_dev.get(DM_DEV, 0.0)
        if a <= 0:
            reasons.append("disk fault: no target IO on /dev/sda in the fault window")
        elif not _close(a, b):
            reasons.append(f"disk fault: target sda {a:.4g} vs dm-0 {b:.4g} differ > {DEV_TOL:.0%}")
    return {"passed": not reasons, "reasons": reasons, "dev_increase": dev_increase,
            "blkio_sda": blkio_sda, "fs_rw_sda": fs_rw_sda, "node_8_0": node_8_0, "target_dev": target_dev}


# ---- target restart / OOMKill during the fault (dose-rule entry, amended 29 Nov) ----------------
TARGET_CONTAINER = "server"
TARGET_POLL_S = 5.0
TARGET_EDGE_S = 30.0       # the polls must reach within this of both ends of the fault window


def target_sample(pods_json: dict, app: str, t: float, container: str = TARGET_CONTAINER) -> dict:
    """one poll: the target's server container in every pod of `app` (deleting pods included)"""
    out = []
    for p in pods_json.get("items", []):
        if p["metadata"].get("labels", {}).get("app") != app:
            continue
        for cs in p.get("status", {}).get("containerStatuses") or []:
            if cs.get("name") != container:
                continue
            term = (cs.get("lastState") or {}).get("terminated")
            out.append({"pod": p["metadata"]["name"], "uid": p["metadata"].get("uid"), "id": cs.get("containerID"),
                        "restartCount": cs.get("restartCount"),
                        "last_terminated": {"reason": term.get("reason"), "finishedAt": term.get("finishedAt")} if term else None})
    return {"t": t, "containers": out}


def _iso_epoch(x):
    from datetime import datetime
    try:
        return datetime.fromisoformat(str(x).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _pods(sample: dict) -> dict:
    return {(c["pod"], c["uid"]): c for c in sample["containers"]}


def target_restart_verdict(samples: list[dict], t0: float, t1: float, edge_s: float = TARGET_EDGE_S) -> dict:
    """invalid if, over the fault window [t0, t1]: the target's pods (name, uid) change, or a server
    container's id or restartCount changes; or a lastState terminated (OOMKilled or any reason)
    finished in [t0, t1]. The baseline is the last poll at or before t0 (else the first poll, which
    must be within edge_s of t0). The first poll after t1 also counts (polls are discrete): a
    restart first seen there is valid only if its lastState finishedAt is after t1; a pod change
    seen there is invalid. Fail-closed: no poll near either end of the window, no server container
    at the start, or a failed poll inside the window is invalid."""
    reasons = []
    ok = [s for s in samples if "containers" in s]
    errs = [s for s in samples if "containers" not in s and t0 <= s.get("t", -1) <= t1]
    if errs:
        reasons.append(f"{len(errs)} target polls failed in the fault window")
    before = [s for s in ok if s["t"] <= t0]
    inwin = [s for s in ok if t0 < s["t"] <= t1]
    after = [s for s in ok if s["t"] > t1][:1]
    if before:
        base = before[-1]
    elif inwin and inwin[0]["t"] - t0 <= edge_s:
        base = inwin[0]
    else:
        return {"valid": False, "reasons": reasons + ["no target poll at the fault start"], "polls": len(ok)}
    if not (inwin + after) or max(s["t"] for s in inwin + after) < t1 - edge_s:
        reasons.append("no target poll near the fault end")
    if not base["containers"]:
        reasons.append("no target server container at the fault start")
    b = _pods(base)
    terminated = set()
    for s in [base] + inwin + after:
        for c in s["containers"]:
            lt = c.get("last_terminated")
            fin = _iso_epoch(lt.get("finishedAt")) if lt else None
            if fin is not None and t0 <= fin <= t1:
                terminated.add(f"{c['pod']}: container terminated ({lt.get('reason')}) at {lt.get('finishedAt')}, inside the fault window")
    reasons += sorted(terminated)
    for s in inwin + after:
        cur = _pods(s)
        if set(cur) != set(b):
            reasons.append(f"t={s['t']:.0f}: target pods changed {sorted(p for p, _ in b)} -> {sorted(p for p, _ in cur)}")
            break
        moved = [k for k in cur if (cur[k]["id"], cur[k]["restartCount"]) != (b[k]["id"], b[k]["restartCount"])]
        if not moved:
            continue
        if s["t"] > t1:
            fins = [_iso_epoch((cur[k].get("last_terminated") or {}).get("finishedAt")) for k in moved]
            if all(f is not None and f > t1 for f in fins):
                continue          # the restart happened after the fault ended
        reasons += [f"t={s['t']:.0f}: {k[0]} server container id {b[k]['id']} -> {cur[k]['id']}, "
                    f"restartCount {b[k]['restartCount']} -> {cur[k]['restartCount']}" for k in moved]
        break
    return {"valid": not reasons, "reasons": reasons, "polls": len(ok), "baseline_t": base["t"],
            "window": [t0, t1]}


# ---- inc7 review R7: OOM events and chaos liveness through the fault -------------------------------
CHAOS_POLL_S = 15.0


def oom_verdict(series: list[list[tuple[float, float]]], t0: float, t1: float) -> dict:
    """invalid if any container_oom_events_total series of the target container increases within
    [t0, t1] (the baseline is its last sample at or before t0, else 0 for a series that appears in
    the window); no series at all is invalid (fail-closed: the guard would be blind)"""
    if not series:
        return {"valid": False, "reasons": ["no container_oom_events_total series for the target"], "increase": None}
    inc = 0.0
    for pts in series:
        pts = sorted(pts)
        before = [v for t, v in pts if t <= t0]
        inwin = [v for t, v in pts if t0 < t <= t1]
        base = before[-1] if before else 0.0
        if inwin:
            inc += max(0.0, max(inwin) - base)
    reasons = [f"container_oom_events_total increased by {inc:g} in the fault window"] if inc > 0 else []
    return {"valid": not reasons, "reasons": reasons, "increase": inc, "series": len(series)}


def probe_oom(url, pod: str, t0: float, t1: float, container: str = "server") -> dict:
    import requests
    q = f'container_oom_events_total{{{CADV},namespace="ob",pod="{pod}",container="{container}"}}'
    r = requests.get(url.rstrip("/") + "/api/v1/query_range",
                     params={"query": q, "start": t0 - 120, "end": t1 + 30, "step": 15}, timeout=60)
    r.raise_for_status()
    series = [[(float(t), float(v)) for t, v in x["values"]] for x in r.json()["data"]["result"]]
    return {**oom_verdict(series, t0, t1), "query": q, "window": [t0, t1]}


def instance_identity(value) -> list:
    """what identifies one entry of `status.instances`, whatever kind of chaos wrote it.

    StressChaos records a dict per instance -- the stress-ng process, identified by its start time
    and uid. NetworkChaos records an int (the injection generation): there is no process, the fault
    is a tc qdisc in the pod's network namespace. Both are kept as they are, so a change in either
    is caught; assuming the dict shape made every NetworkChaos poll raise AttributeError and, since
    the poller writes `{"error": "poll failed"}` on any failure, made every delay and loss incident
    invalid on a check that had never run (14 Dec, increment 7 incident 05).
    """
    if isinstance(value, dict):
        return [value.get("startTime"), value.get("uid"),
                value.get("memoryStartTime"), value.get("memoryUid")]
    return [value]


def chaos_sample(obj: dict, t: float) -> dict:
    """one poll of a chaos object: the fault_check verdict and the fault's identity"""
    from provrca_bench.trackb import fault_check as fc
    r = fc.check(obj)
    st = obj.get("status") or {}
    inst = st.get("instances") or {}
    ids = sorted([k, *instance_identity(v)] for k, v in inst.items()) if isinstance(inst, dict) else []
    recs = sorted([x.get("id"), x.get("phase")] for x in (st.get("experiment") or {}).get("containerRecords") or [])
    conds = {c.get("type"): c.get("status") for c in st.get("conditions") or []}
    return {"t": t, "result": r["result"], "problems": r.get("problems", []), "ids": ids, "records": recs,
            "all_injected": conds.get("AllInjected"), "paused": conds.get("Paused")}


def chaos_liveness_verdict(polls: list[dict], t0: float, t1: float, edge_s: float = 30.0) -> dict:
    """every poll in [t0, t1] passes fault_check, reports AllInjected, is not paused, and keeps the
    first poll's process identities and records; polls must reach within edge_s of both ends;
    a failed poll is invalid (fail-closed on loss of the fault)"""
    w = [p for p in polls if t0 <= p.get("t", -1) <= t1]
    reasons = []
    if not w or w[0]["t"] - t0 > edge_s or t1 - w[-1]["t"] > edge_s:
        reasons.append("chaos object not polled near both ends of the fault window")
    first = next((p for p in w if "ids" in p), None)
    for p in w:
        if "ids" not in p:
            reasons.append(f"t={p['t']:.0f}: chaos poll failed"); continue
        if p["result"] != "pass":
            reasons.append(f"t={p['t']:.0f}: fault check {p['result']}: {p.get('problems')}")
        if p.get("all_injected") != "True":
            reasons.append(f"t={p['t']:.0f}: AllInjected {p.get('all_injected')!r}")
        if p.get("paused") == "True":
            reasons.append(f"t={p['t']:.0f}: paused")
        if first and (p["ids"] != first["ids"] or p["records"] != first["records"]):
            reasons.append(f"t={p['t']:.0f}: fault process identities changed")
    return {"valid": not reasons, "reasons": reasons[:20], "polls": len(w), "window": [t0, t1]}


# ---- probes ------------------------------------------------------------------------------------------

def _prom(url, expr, t):
    import requests
    r = requests.get(url.rstrip("/") + "/api/v1/query", params={"query": expr, "time": t}, timeout=60)
    r.raise_for_status()
    return r.json()["data"]["result"]


def _scalar(url, expr, t):
    res = _prom(url, expr, t)
    return float(res[0]["value"][1]) if res else None


def _by(url, expr, t, label):
    return {x["metric"].get(label, ""): float(x["value"][1]) for x in _prom(url, expr, t)}


def probe_gate(url, pods_json: dict, t) -> dict:
    restarts = {}
    for p in pods_json["items"]:
        if p["metadata"]["name"].startswith("loadgenerator"):
            continue
        for c in p["status"].get("containerStatuses", []):
            if c["name"] in ("server", "redis"):
                restarts[f"{p['metadata']['name']}/{c['name']}"] = c.get("restartCount", 0)
    sel = f'{CADV},namespace="ob",container=~"server|redis"'
    lr = 'label_replace({e}, "svc", "$1", "pod", "(.+)-[a-z0-9]+-[a-z0-9]+")'
    sockets = _by(url, f"sum by (svc) ({lr.format(e=f'container_sockets{{{sel}}}')})", t, "svc")
    usage = _by(url, f"sum by (svc) ({lr.format(e=f'container_memory_usage_bytes{{{sel}}}')})", t, "svc")
    limit = _by(url, f"sum by (svc) ({lr.format(e=f'container_spec_memory_limit_bytes{{{sel}}}')})", t, "svc")
    usage = {k: v for k, v in usage.items() if not k.startswith("loadgenerator")}
    return {**gate_verdict(restarts, sockets, usage, limit), "t": t}


def probe_validity(url, node: str, pod: str, windows: dict[str, tuple[float, float]], lags: list[dict],
                   container="server", metrics_df=None) -> dict:
    t_end = max(t1 for _, t1 in windows.values())
    t_beg = min(t0 for t0, _ in windows.values())
    span = int(t_end - t_beg) + 1
    res = _prom(url, f'container_cpu_usage_seconds_total{{{CADV},namespace="ob",pod="{pod}",container="{container}"}}[{span}s]', t_end)
    times = [float(v[0]) for v in res[0]["values"]] if res else []
    up = {}
    for name, (t0, t1) in windows.items():
        w = max(int(t1 - t0), 1)
        up[name] = {"cadvisor": _scalar(url, f'min_over_time(up{{{CADV},instance="{node}"}}[{w}s])', t1),
                    "node-exporter": _scalar(url, f'min_over_time(up{{job="node-exporter",node="{node}"}}[{w}s])', t1)}
    return {**validity_verdict(windows, times, up, lags, metrics_df), "node": node, "pod": pod}


def node_8_0(node: str) -> str | None:
    r = subprocess.run(["docker", "exec", node, "readlink", "/sys/dev/block/8:0"], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None


def probe_devices(url, t0: float, t1: float, node: str | None, target_pod: str | None = None,
                  fault_window: tuple[float, float] | None = None) -> dict:
    w = max(int(t1 - t0), 60)
    sel = f'{CADV},namespace="ob"'
    dev = _by(url, f"sum by (device) (increase(container_blkio_device_usage_total{{{sel}}}[{w}s]))", t1, "device")
    present = bool(_prom(url, f'last_over_time(container_blkio_device_usage_total{{{sel},device="{DISK_DEV}",major="8",minor="0"}}[{w}s])', t1))
    blk = _scalar(url, f'sum(increase(container_blkio_device_usage_total{{{sel},device="{DISK_DEV}"}}[{w}s]))', t1) or 0.0
    fs = sum(_scalar(url, f'sum(increase({m}{{{sel},device="{DISK_DEV}"}}[{w}s]))', t1) or 0.0
             for m in ("container_fs_reads_bytes_total", "container_fs_writes_bytes_total"))
    tdev = None
    if target_pod and fault_window:
        f0, f1 = fault_window
        fw = max(int(f1 - f0), 30)
        tdev = _by(url, f'sum by (device) (increase(container_blkio_device_usage_total{{{sel},pod="{target_pod}",container="server"}}[{fw}s]))', f1, "device")
    return {**device_verdict(dev, present, blk, fs, node_8_0(node) if node else None, tdev), "window": [t0, t1]}


def main(argv=None):
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("gate"); g.add_argument("--prom-url", required=True); g.add_argument("--pods", required=True)
    g.add_argument("--time", type=float, required=True)
    v = sub.add_parser("validity"); v.add_argument("--prom-url", required=True); v.add_argument("--node", required=True)
    v.add_argument("--pod", required=True); v.add_argument("--pre", nargs=2, type=float, required=True)
    v.add_argument("--fault", nargs=2, type=float, required=True); v.add_argument("--lags", help="jsonl of {t, lag_s}")
    v.add_argument("--metrics-csv", required=True, help="the exported metrics.csv (decision 2 (i))")
    d = sub.add_parser("devices"); d.add_argument("--prom-url", required=True); d.add_argument("--start", type=float, required=True)
    d.add_argument("--end", type=float, required=True); d.add_argument("--node"); d.add_argument("--target-pod")
    d.add_argument("--fault-window", nargs=2, type=float)
    i = sub.add_parser("inject"); i.add_argument("--nominal", type=float, required=True); i.add_argument("--fault-check", required=True)
    tg = sub.add_parser("target"); tg.add_argument("--status", required=True, help="target-status.jsonl (capture_incident.sh)")
    tg.add_argument("--fault", nargs=2, type=float, required=True)
    ts = sub.add_parser("target-sample", help="one poll from `kubectl get pods -o json` on stdin")
    ts.add_argument("--app", required=True); ts.add_argument("--time", type=float, required=True)
    o = sub.add_parser("oom"); o.add_argument("--prom-url", required=True); o.add_argument("--pod", required=True)
    o.add_argument("--fault", nargs=2, type=float, required=True)
    cs = sub.add_parser("chaos-sample", help="one poll from `kubectl get <chaos> -o json` on stdin")
    cs.add_argument("--time", type=float, required=True)
    cl = sub.add_parser("chaos-liveness"); cl.add_argument("--polls", required=True)
    cl.add_argument("--fault", nargs=2, type=float, required=True)
    a = ap.parse_args(argv)
    if a.cmd == "chaos-sample":
        print(json.dumps(chaos_sample(json.load(sys.stdin), a.time)))
        return
    if a.cmd == "oom":
        r = probe_oom(a.prom_url, a.pod, *a.fault)
        print(json.dumps(r, indent=1))
        raise SystemExit(0 if r["valid"] else 1)
    if a.cmd == "chaos-liveness":
        p = Path(a.polls)
        polls = [json.loads(x) for x in p.read_text().splitlines() if x.strip()] if p.exists() else []
        r = chaos_liveness_verdict(polls, *a.fault)
        print(json.dumps(r, indent=1))
        raise SystemExit(0 if r["valid"] else 1)
    if a.cmd == "target-sample":
        print(json.dumps(target_sample(json.load(sys.stdin), a.app, a.time)))
        return
    if a.cmd == "target":
        p = Path(a.status)
        samples = [json.loads(x) for x in p.read_text().splitlines() if x.strip()] if p.exists() else []
        r = target_restart_verdict(samples, *a.fault)
        if not p.exists():
            r = {"valid": False, "reasons": [f"no {p.name}: the target was not polled"], "polls": 0}
        print(json.dumps(r, indent=1))
        raise SystemExit(0 if r["valid"] else 1)
    if a.cmd == "gate":
        r = probe_gate(a.prom_url, json.loads(Path(a.pods).read_text()), a.time); ok = r["passed"]
    elif a.cmd == "validity":
        lags = [json.loads(x) for x in Path(a.lags).read_text().splitlines() if x.strip()] if a.lags and Path(a.lags).exists() else []
        import pandas as pd
        r = probe_validity(a.prom_url, a.node, a.pod, {"pre": tuple(a.pre), "fault": tuple(a.fault)}, lags,
                           metrics_df=pd.read_csv(a.metrics_csv))
        if not lags:
            r["reasons"].append("no collector lag polls recorded"); r["valid"] = False
        ok = r["valid"]
    elif a.cmd == "devices":
        r = probe_devices(a.prom_url, a.start, a.end, a.node, a.target_pod, tuple(a.fault_window) if a.fault_window else None)
        ok = r["passed"]
    else:
        fc = json.loads(Path(a.fault_check).read_text())
        r = inject_verdict(a.nominal, fc.get("issued"), fc.get("started"), fc.get("started_definition", ""))
        if fc.get("result") != "pass":
            r["valid"] = False; r["reasons"].append("fault-process check did not pass")
        r["exit"] = inject_exit_code(r, fc.get("result"))
        print(json.dumps(r, indent=1, default=str))
        raise SystemExit(r["exit"])
    print(json.dumps(r, indent=1, default=str))
    raise SystemExit(0 if ok else 1)


if __name__ == "__main__":
    main()
