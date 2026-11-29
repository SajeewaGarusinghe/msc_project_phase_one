"""The P4 comparators D2 and D3 (build guide P4; specifications in Msc-project
``10-implementation/specs/``, frozen with their sha256 before any test run).

Each comparator decides, once per case and before the agent starts, which span and log records to
withhold, and returns a records frame shaped like ProvRCA's (``demotion.case_records``) with its own
decision in ``verdict`` (``withheld`` or ``kept``) and ``reason`` (``SRC_PRIORITY``,
``CONSISTENCY_REFUTED``). These are **not** A3 verdicts. Everything after the decision is shared with
D1 and D4: the same scope columns, the same ``build_view`` recomputation, the same note template and
cap, so no arm differs from another in how its output is produced (decisions log, 25 Nov, item 3).

Neither comparator reads ``sender`` (D1's signal), ProvRCA's table or verdicts, or any label.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd

from provrca_bench.framebench.case import NOT_A_PEER, PEER_OF, trace_name
from provrca_bench.provrca.demotion import scope_columns

WITHHELD, KEPT = "withheld", "kept"


def _frame(tr: pd.DataFrame, lg: pd.DataFrame, span_cols: dict, log_cols: dict,
           drop_spans: np.ndarray, drop_logs: np.ndarray, reason: str,
           span_detail: np.ndarray | None = None, log_detail: np.ndarray | None = None) -> pd.DataFrame:
    def part(kind, ids, drop, detail, cols):
        return pd.DataFrame({"kind": kind, "record_id": ids,
                             "verdict": np.where(drop, WITHHELD, KEPT),
                             "reason": np.where(drop, reason, ""),
                             "detail": detail if detail is not None else ""}).assign(**cols)
    spans = part("span", ("span:" + tr["spanID"].astype(str)).values, drop_spans, span_detail, span_cols)
    logs = part("log", ("log:" + lg.index.astype(str)).values, drop_logs, log_detail, log_cols)
    return pd.concat([spans, logs], ignore_index=True)


# ------------------------------------------------------------------ D3: source priority
def _peer(op: str) -> str | None:
    """The trace name of the service a client span calls, from its gRPC ``operationName``."""
    op = (op or "").lstrip("/")
    if "/" not in op:
        return None
    grpc = op.split("/", 1)[0]
    grpc = grpc[5:] if grpc.startswith("grpc.") and grpc[5:] in PEER_OF else grpc
    if grpc in NOT_A_PEER:
        return None
    return PEER_OF.get(grpc)


def _merge(iv: np.ndarray) -> np.ndarray:
    """Sorted, merged closed intervals (n x 2, int64)."""
    if len(iv) == 0:
        return iv
    iv = iv[np.argsort(iv[:, 0], kind="stable")]
    out = [iv[0].copy()]
    for a, b in iv[1:]:
        if a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append(np.array([a, b]))
    return np.array(out)


def _inside(t: np.ndarray, iv: np.ndarray) -> np.ndarray:
    if len(iv) == 0 or len(t) == 0:
        return np.zeros(len(t), bool)
    k = np.searchsorted(iv[:, 0], t, side="right") - 1
    ok = k >= 0
    res = np.zeros(len(t), bool)
    res[ok] = t[ok] <= iv[k[ok], 1]
    return res


def d3_masks(tr: pd.DataFrame, lg: pd.DataFrame) -> tuple[np.ndarray, np.ndarray, dict]:
    """D3's drop masks (specification draft 2, section 2), as functions of the two files alone.

    Spans: a server span (its parent is in the file and belongs to another service: the caller's
    record of the same request) is dropped; roots, client spans and internal spans are kept.
    Logs: a line of service s is dropped when its timestamp lies inside a caller-recorded request
    into s: a client span whose operation names s (``PEER_OF``), or the parent of a dropped server
    span of s. Metrics are never touched."""
    svc = tr["serviceName"].astype(str).to_numpy()
    sid = tr["spanID"].astype(str).to_numpy()
    par = tr["parentSpanID"].astype(str).to_numpy()
    svc_of = dict(zip(sid, svc))
    psvc = np.array([svc_of.get(p, "") for p in par], dtype=object)
    drop_spans = (psvc != "") & (psvc != svc)
    start = pd.to_numeric(tr["startTime"], errors="coerce").fillna(0).astype("int64").to_numpy() * 1000
    dur = pd.to_numeric(tr["duration"], errors="coerce").fillna(0).astype("int64").to_numpy() * 1000
    row_of = {s: i for i, s in enumerate(sid)}
    ops = tr["operationName"].astype(str).to_numpy() if "operationName" in tr else np.array([""] * len(tr))
    iv: dict[str, list] = {}
    for i in range(len(tr)):                               # caller client spans naming their peer
        peer = _peer(ops[i])
        if peer and peer != svc[i]:
            iv.setdefault(peer, []).append((start[i], start[i] + dur[i]))
    for i in np.flatnonzero(drop_spans):                   # parents of dropped server spans
        j = row_of.get(par[i])
        if j is not None:
            iv.setdefault(svc[i], []).append((start[j], start[j] + dur[j]))
    merged = {s: _merge(np.array(v, dtype=np.int64)) for s, v in iv.items()}
    lsvc = lg["container_name"].astype(str).map(trace_name).to_numpy()
    lts = pd.to_numeric(lg["timestamp"], errors="coerce").fillna(-1).astype("int64").to_numpy()
    drop_logs = np.zeros(len(lg), bool)
    for s in np.unique(lsvc):
        m = lsvc == s
        drop_logs[m] = _inside(lts[m], merged.get(s, np.empty((0, 2), np.int64)))
    info = {"spans": int(len(tr)), "server_spans_dropped": int(drop_spans.sum()),
            "logs": int(len(lg)), "logs_dropped": int(drop_logs.sum()),
            "services_with_caller_intervals": sorted(merged)}
    return drop_spans, drop_logs, info


def d3_records(task_view: Path) -> tuple[pd.DataFrame, dict]:
    tr, lg, span_cols, log_cols = scope_columns(task_view)
    ds, dl, info = d3_masks(tr, lg)
    return _frame(tr, lg, span_cols, log_cols, ds, dl, "SRC_PRIORITY"), info


# ------------------------------------------------------------------ audit (comparators)
def write_comparator_audit(run_dir: Path, *, case_id: str, arm: str, records: pd.DataFrame,
                           info: dict, view: Path, config_sha256: str | None = None) -> dict:
    """The per-item decision table and a sidecar, as ProvRCA's audit writes them; no A3
    ``VerdictRecord`` lines, because these are not A3 verdicts."""
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    table = run_dir / f"verdicts-{case_id}.csv.gz"
    records.drop(columns=["message"]).to_csv(table, index=False,
                                             compression={"method": "gzip", "mtime": 0})
    meta = {"case_id": case_id, "arm": arm, "items": len(records),
            "withheld": int((records.verdict == WITHHELD).sum()), "info": info,
            "config_sha256": config_sha256,
            "verdict_table_sha256": hashlib.sha256(table.read_bytes()).hexdigest(), "view": view.name}
    (run_dir / f"audit-{case_id}.meta.json").write_text(json.dumps(meta, indent=2, sort_keys=True,
                                                                   default=str))
    return meta


# ------------------------------------------------------------------ D2: consistency verifier
# Specification draft 3 (Msc-project 10-implementation/specs/D2-consistency-verifier.md). Split in
# two so the pre-registered grid can be swept cheaply: ``d2_claims`` computes every threshold-free
# series once per case; ``d2_decide`` applies one parameter setting to them.
BIN_S = 10
MIN_SPANS = 20
WARN = frozenset({"warn", "warning", "error", "critical", "fatal"})


def _first(ind: np.ndarray) -> int | None:
    k = np.flatnonzero(ind)
    return int(k[0]) if len(k) else None


def d2_claims(task_view: Path) -> dict:
    """Per service: the cumulative per-bin series behind each modality's claim and onset, and the
    row masks of the records a refuted claim would withhold. No threshold is applied here."""
    tv = Path(task_view)
    task = json.loads((tv / "task.json").read_text())
    inj = int(task["inject_time"])
    end = int(task["standard_window"]["end"])
    nb = max(1, -(-(end - inj) // BIN_S))
    # metrics (the anchor): baro_scores' robust z, cumulative max per bin
    m = pd.read_csv(tv / task["files"]["metrics"])
    pre_m, post_m = m[m.time < inj], m[(m.time >= inj) & (m.time < end)]
    zcum: dict[str, np.ndarray] = {}
    pbin = ((post_m.time.to_numpy() - inj) // BIN_S).astype(int)
    for col in m.columns:
        if col == "time" or "_" not in col:
            continue
        s = trace_name(col.split("_", 1)[0])
        a = pd.to_numeric(pre_m[col], errors="coerce").dropna().to_numpy()
        b = pd.to_numeric(post_m[col], errors="coerce").to_numpy()
        if len(a) < 5 or np.isfinite(b).sum() < 1:
            continue
        q25, q50, q75 = np.percentile(a, [25, 50, 75])
        if q75 - q25 == 0:
            continue                                   # flat before the fault: skipped, as BARO
        scale = q75 - q25 if q75 - q25 >= 10 * np.finfo(float).eps else 1.0
        z = np.abs((b - q50) / scale)
        arr = zcum.setdefault(s, np.zeros(nb))
        ok = np.isfinite(z) & (pbin < nb)
        np.maximum.at(arr, pbin[ok], z[ok])
    zcum = {s: np.maximum.accumulate(v) for s, v in zcum.items()}
    # traces: inbound spans (cross-service or absent parent)
    tr = pd.read_csv(tv / task["files"]["traces"], dtype=str, keep_default_na=False, low_memory=False)
    svc = tr["serviceName"].map(trace_name).to_numpy()
    svc_of = dict(zip(tr["spanID"], svc))
    psvc = tr["parentSpanID"].map(svc_of).fillna("").to_numpy()
    inbound = psvc != svc                              # "" (absent) differs from any service
    ts = pd.to_numeric(tr["startTime"], errors="coerce").fillna(0).to_numpy() / 1e6
    dur = pd.to_numeric(tr["duration"], errors="coerce").fillna(0).to_numpy()
    err = pd.to_numeric(tr["statusCode"].replace("", "0"), errors="coerce").fillna(0).to_numpy() != 0
    edges = {(p, s) for p, s, i in zip(psvc, svc, inbound) if i and p}
    ops = tr["operationName"].astype(str).to_numpy() if "operationName" in tr else np.array([""] * len(tr))
    for s, op in set(zip(svc, ops)):
        peer = _peer(op)
        if peer and peer != s:
            edges.add((s, peer))
    traces: dict[str, dict] = {}
    for s in np.unique(svc[inbound]):
        mi = inbound & (svc == s)
        pre = mi & (ts < inj)
        post = mi & (ts >= inj) & (ts < end)
        if pre.sum() < MIN_SPANS or post.sum() < MIN_SPANS:
            continue
        p90 = max(float(np.percentile(dur[pre], 90)), 1.0)
        p99 = float(np.percentile(dur[pre], 99))
        e0 = float(err[pre].mean())
        idx = np.flatnonzero(post)
        idx = idx[np.argsort(ts[idx], kind="stable")]
        bi = ((ts[idx] - inj) // BIN_S).astype(int)
        rl = np.full(nb, np.nan)
        de = np.full(nb, np.nan)
        for k in range(nb):
            n = int(np.searchsorted(bi, k, side="right"))
            if n >= MIN_SPANS:
                rl[k] = np.percentile(dur[idx[:n]], 90) / p90
                de[k] = err[idx[:n]].mean() - e0
        carry = np.zeros(len(tr), bool)
        carry[idx] = err[idx] | (dur[idx] > p99)
        traces[s] = {"rl": rl, "de": de, "carry": carry}
    # logs: WARN-and-above lines
    lg = pd.read_csv(tv / task["files"]["logs"], dtype=str, keep_default_na=False)
    lsvc = lg["container_name"].map(trace_name).to_numpy()
    lts = pd.to_numeric(lg["timestamp"], errors="coerce").fillna(0).to_numpy() / 1e9
    warn = lg["level"].str.lower().isin(WARN).to_numpy()
    logs: dict[str, dict] = {}
    for s in np.unique(lsvc):
        mi = (lsvc == s) & warn
        pre_n = int((mi & (lts < inj)).sum())
        post = mi & (lts >= inj) & (lts < end)
        bi = ((lts[post] - inj) // BIN_S).astype(int)
        cnt = np.cumsum(np.bincount(bi[bi < nb], minlength=nb)) if post.any() else np.zeros(nb)
        logs[s] = {"pre": pre_n, "cnt": cnt, "carry": post}
    callers: dict[str, set] = {}
    for a, b in edges:
        if a != b:
            callers.setdefault(b, set()).add(a)
    return {"inject": inj, "nb": nb, "zcum": zcum, "traces": traces, "logs": logs,
            "callers": callers, "n_spans": len(tr), "n_logs": len(lg)}


def d2_refuted(c: dict, params: dict, mods=("traces", "logs")) -> dict:
    """Which (service, modality) claims one setting refutes, and by which checks: a claim is
    refuted iff any check fails (cross-modal disagreement with the metric anchor, temporal,
    causal). ``c`` may be the full claims (``d2_claims``) or the compact form used for tuning."""
    why: dict = {}
    for mod in mods:
        p = params[mod]
        m_on = {s: _first(v >= p["z_m"]) for s, v in c["zcum"].items()}
        for s, x in c[mod].items():
            if mod == "traces":
                ind = (np.nan_to_num(x["rl"]) >= p["r_lat"]) | (np.nan_to_num(x["de"], nan=-1.0) >= p["e_err"])
            else:
                ind = (x["cnt"] >= p["r_log"] * (x["pre"] + 1)) & (x["cnt"] >= p["n_log"])
            on = _first(ind)
            if on is None:
                continue                               # no claim
            reasons = []
            if s in c["zcum"] and m_on[s] is None:
                reasons.append("cross_modal")          # no metric anomaly behind the claim
            if on * BIN_S > p["delta_max"]:
                reasons.append("temporal")
            cl = c["callers"].get(s, set())
            if cl and all(m_on.get(k) is not None and m_on[k] * BIN_S < on * BIN_S - p["delta_c"]
                          for k in cl):
                reasons.append("causal")
            if reasons:
                why[(s, mod)] = reasons
    return why


def d2_decide(c: dict, params: dict) -> tuple[np.ndarray, np.ndarray, dict]:
    """Apply one setting; a refuted claim's carrying records are withheld. Returns the span and
    log drop masks and which check refuted which claim."""
    why = d2_refuted(c, params)
    drop = {"traces": np.zeros(c["n_spans"], bool), "logs": np.zeros(c["n_logs"], bool)}
    for (s, mod) in why:
        drop[mod] |= c[mod][s]["carry"]
    return drop["traces"], drop["logs"], {f"{s}/{m}": r for (s, m), r in why.items()}


def load_d2_params(path: Path | None) -> tuple[dict, str]:
    raw = Path(path).read_bytes()
    p = json.loads(raw)
    for mod in ("traces", "logs"):
        for k in ("delta_max", "delta_c"):
            if p[mod][k] in (None, "inf"):
                p[mod][k] = float("inf")
    return p, hashlib.sha256(raw).hexdigest()


def d2_records(task_view: Path, config: Path | None) -> tuple[pd.DataFrame, dict, str]:
    if config is None:
        raise ValueError("D2 needs its frozen parameter file (--config)")
    params, sha = load_d2_params(config)
    c = d2_claims(task_view)
    ds, dl, why = d2_decide(c, params)
    tr, lg, span_cols, log_cols = scope_columns(task_view)
    info = {"refuted": why, "spans_withheld": int(ds.sum()), "logs_withheld": int(dl.sum())}
    return _frame(tr, lg, span_cols, log_cols, ds, dl, "CONSISTENCY_REFUTED"), info, sha
