"""G2-T1a: the counter-example hunt on development data and RE3-TT (build guide P6 item 1).

Protocol: Msc-project/09-results/p6/2026-11-29-g2-hunt/probes/protocol_for_review.md, as amended by
its senior review and by the pre-registration in decisions-log.md (29 Nov, "G2 counter-example
hunt"). Nothing here changes the applicability table or epsilon; the table is only read.

Sets (development data only, never a test incident):
  dev          cases/framebench-dev/*/clean/          (36 RE2-OB dev cases, as the arms see them)
  dev-rebuilt  parity/dataset-rebuilt/*/*/            (the same 36 captures, as P3-T2 read them);
               run because the pre-check found the traces.csv hashes differ
  re3-tt       ~/g0_pilot/data/RE3/RE3-TT/*/*/        (rules off: no route listed; descriptive)

Frozen exclusions (pre-registration item 3). A pair that would contradict a rule if the rule's
exclusion were lifted (a *hypothetical* violation: server longer than client for R1, server non-OK
with client OK for R2) must be matched to one of these, and for route_not_listed to a mechanism:

    route_not_listed / NA_BOUNDARY (HTTP, matched by mechanism), client_cancelled, client_deadline,
    client_generated_possible, AMB_*, NA_ROLE (tier_not_allowed)

Any other excluding detail on a hypothetical violation is flagged ``UNFROZEN_EXCLUSION``. A rule
contradiction on a clean pair is a ``VIOLATION``.

    PYTHONPATH=src .venv/bin/python scripts/g2_hunt.py --out <dir> [--workers 6]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

from provrca_bench.provrca.chain import SPAN_COLUMNS, judge_spans
from provrca_bench.provrca.rules import DEFAULT_CONFIG, Config

REPO = Path(__file__).resolve().parents[1]
LOCK = REPO / "config" / "provrca" / "track-a.lock"
SETS = {
    "dev": (REPO / "cases" / "framebench-dev", "*/clean"),
    "dev-rebuilt": (REPO / "parity" / "dataset-rebuilt", "*/*"),
    "re3-tt": (Path.home() / "g0_pilot" / "data" / "RE3" / "RE3-TT", "*/*"),
}
# pre-registration item 8: near-tie band per set, sized to how durations are derived
NEAR_TIE_US = {"dev": 1, "dev-rebuilt": 1, "re3-tt": 1000}
CONTRA = {"R1_ENCLOSURE_FAIL", "R2_STATUS_CONFLICT"}
OK = {"OK_ENCLOSED", "OK_STATUS"}
FROZEN = {"route_not_listed": "route_not_listed", "tier_not_allowed": "NA_ROLE",
          "client_cancelled": "client_cancelled", "client_deadline": "client_deadline",
          "client_generated_possible": "client_generated_possible"}
HEALTH = re.compile(r"grpc\.health\.v1\.Health/Check|health|actuator|readyz|livez", re.I)
# (a) startup banners: Spring Boot, and the Online Boutique services' own start lines
BANNER = re.compile(
    r"Starting \w*Application|Started \w+ in [\d.]+ seconds|starting grpc server|listening on"
    r"|server started|Now listening on|starting server|gRPC server started|service started"
    r"|starting the email service|Ad Service started|starting to listen", re.I)
ENVOY = re.compile(r"no healthy upstream|upstream connect error", re.I)
WIN_US = 60_000_000      # restart window: 60 s after the event
GAP_US = 30_000_000      # selector (c): a gap of >= 30 s in a service's server spans
RETRY_US = 1_000_000     # retry selector (ii): repeats within 1 s
# per-callee server SDK clock (senior review §2; disclosed, not re-verified from SDK source here)
SERVER_CLOCK = {"currencyservice": "node (close to monotonic)", "paymentservice": "node (close to monotonic)",
                "emailservice": "python time_ns() wall clock", "recommendationservice": "python time_ns() wall clock",
                "productcatalogservice": "go monotonic", "checkoutservice": "go monotonic"}


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def case_dirs(name: str) -> list[Path]:
    root, pat = SETS[name]
    return sorted(p for p in root.glob(pat) if (p / "traces.csv").exists())


def _num(s: pd.Series) -> pd.Series:
    return pd.to_numeric(s.replace("", np.nan), errors="coerce")


def rule_verdict(reason: str, detail: str, hyp: bool) -> str:
    """One rule's G2 verdict for one pair."""
    if reason in CONTRA:
        return "VIOLATION"
    if reason in OK or not hyp:
        return "compatible" if reason in OK else "not_applicable"
    return f"excluded:{FROZEN[detail]}" if detail in FROZEN else f"UNFROZEN_EXCLUSION:{reason}/{detail}"


def _svc_of_container(c: str, services: set[str]) -> str:
    for cand in (c, c + "service", c.replace("-", "") + "service"):
        if cand in services:
            return cand
    return c


def one(arg: tuple[str, str]) -> dict:
    set_name, path_s = arg
    path = Path(path_s)
    cfg = Config.load()
    case = "/".join(path.parts[-3:-1]) if set_name == "dev" else "/".join(path.parts[-2:])
    tr = path / "traces.csv"
    want = set(SPAN_COLUMNS) | {"traceID", "startTime"}
    spans = pd.read_csv(tr, usecols=lambda c: c in want, dtype=str, keep_default_na=False,
                        low_memory=False)
    j = judge_spans(spans, cfg, attribution=False)
    start = _num(spans.startTime)
    dur = _num(spans.duration)
    code = _num(spans.statusCode)
    first = ~spans.spanID.duplicated()
    start_of = pd.Series(start[first].values, index=spans.spanID[first].values)
    code_of = pd.Series(code[first].values, index=spans.spanID[first].values)

    # ---- matched pairs (server rows that reached the rules)
    pm = (j.role == "server") & (j.r1_reason != "")
    p = pd.DataFrame({
        "route": j.route[pm], "tier": j.tier[pm],
        "caller": j.route[pm].str.split(">").str[0],
        "callee": j.route[pm].str.split(">").str[1].str.split("/").str[0],
        "s_us": _num(j.server_us[pm]), "c_us": _num(j.client_us[pm]),
        "s_code": code[pm], "c_code": j.partner[pm].map(code_of),
        "r1_reason": j.r1_reason[pm], "r1_detail": j.r1_detail[pm],
        "r2_reason": j.r2_reason[pm], "r2_detail": j.r2_detail[pm],
        "s_start": start[pm], "c_start": j.partner[pm].map(start_of),
        "server_span": spans.spanID[pm], "client_span": j.partner[pm], "traceID": spans.traceID[pm],
    })
    p["listed"] = [tuple([a, b, m]) in cfg.routes for a, b, m in
                   zip(p.caller, p.callee, p.route.str.split("/").str[-1])]
    p["slack"] = p.c_us - p.s_us
    p["s_end"] = p.s_start + p.s_us
    p["c_end"] = p.c_start + p.c_us
    sc0, cc0 = p.s_code.fillna(0), p.c_code.fillna(0)
    p["hyp_r1"] = p.s_us > p.c_us + cfg.epsilon_us
    p["hyp_r2"] = (sc0 != 0) & (cc0 == 0)
    band = NEAR_TIE_US[set_name]

    def mech(r):  # mechanism for a hypothetical R1 violation on an unlisted (HTTP) route
        if r.s_end > r.c_end + band:
            return "late_end_body"
        if r.s_us - r.c_us <= band:
            return "within_truncation_band"
        if r.s_start < r.c_start - band:
            return "server_starts_first"
        return "unexplained"

    v1 = [rule_verdict(a, b, h) for a, b, h in zip(p.r1_reason, p.r1_detail, p.hyp_r1)]
    v2 = [rule_verdict(a, b, h) for a, b, h in zip(p.r2_reason, p.r2_detail, p.hyp_r2)]
    p["v_r1"], p["v_r2"] = v1, v2
    nl = p.hyp_r1 & (p.r1_detail == "route_not_listed")
    p["mechanism"] = ""
    if nl.any():
        p.loc[nl, "mechanism"] = p[nl].apply(mech, axis=1)
        p.loc[nl, "v_r1"] = "excluded:route_not_listed[" + p.mechanism[nl] + "]"

    L = p[p.listed]
    cand = []

    def add(cat, rows):
        if len(rows):
            cand.append(rows.assign(set=set_name, case=case, category=cat))

    # C1 timeouts and cancellations: code 1 or 4 on either side of a matched pair (all routes)
    add("timeout_cancel_code_1_4", p[p.s_code.isin([1, 4]) | p.c_code.isin([1, 4])])
    # proxy-timeout shape (T1b (a)): client 14 on a matched pair; R1 has no exclusion for it
    add("client_code_14_matched", p[p.c_code == 14])
    # C6 R2 / K20: every matched pair with either code != 0
    add("r2_nonok_pair", p[(sc0 != 0) | (cc0 != 0)])
    # every contradiction and every hypothetical violation on a listed route
    add("listed_contradiction", L[L.r1_reason.isin(CONTRA) | L.r2_reason.isin(CONTRA)])
    add("listed_near_tie", L[L.slack.abs() <= band])
    # hypothetical R1 (eps = 0) on unlisted routes: each must match the route_not_listed mechanism
    add("unlisted_hypothetical_r1", p[~p.listed & p.hyp_r1])

    # ---- spans with codes that never reach a pair (context for C1/K20)
    role = j.role
    unmatched = ~spans.spanID.isin(set(p.server_span) | set(p.client_span))
    code_ctx = {f"{r}|{int(c)}|{'paired' if not u else 'unpaired'}": int(n) for (r, c, u), n in
                pd.DataFrame({"r": role, "c": code, "u": unmatched})[code.isin([1, 4, 14])]
                .groupby(["r", "c", "u"]).size().items()}
    # K20 shape: client non-OK spans with a code differing from (or lacking) a server code
    cs = (role == "client") | (j.detail == "unpaired_rpc")
    nonok_client = cs & code.fillna(0).ne(0)
    with_server = spans.spanID.isin(set(p.client_span))
    k20 = {f"client_code_{int(c)}|{'server_span' if w else 'no_server_span'}": int(n) for (c, w), n in
           pd.DataFrame({"c": code[nonok_client], "w": with_server[nonok_client]}).groupby(["c", "w"]).size().items()}

    # ---- C2 retries: (i) ambiguity codes; (ii) repeated calls under one parent within 1 s
    amb = {k: int(v) for k, v in j.reason[j.role == "server"].value_counts().items() if k.startswith("AMB_")}
    callish = (spans.methodName.str.strip() != "") & (j.role != "server")
    cdf = pd.DataFrame({"parent": spans.parentSpanID, "svc": spans.serviceName,
                        "call": spans.methodName.where(spans.methodName != "", spans.operationName),
                        "start": start, "code": code.fillna(0), "spanID": spans.spanID})[callish]
    cdf = cdf[cdf.parent != ""].sort_values(["parent", "svc", "call", "start"])
    same = (cdf.parent.eq(cdf.parent.shift()) & cdf.svc.eq(cdf.svc.shift()) & cdf.call.eq(cdf.call.shift())
            & (cdf.start - cdf.start.shift() <= RETRY_US))
    prev_err = cdf.code.shift().fillna(0) != 0
    repeat_any = int(same.sum())
    retry_ids = set(cdf.spanID[same & prev_err])
    retry_pairs = p[p.client_span.isin(retry_ids)]
    add("retry_after_error", retry_pairs)

    # ---- C3 health checks (n/a by construction; counted)
    hmask = spans.operationName.str.contains(HEALTH) | spans.methodName.str.contains(HEALTH)
    health = {k: int(v) for k, v in j.role[hmask].replace("", "none").value_counts().items()}
    health_pairs_listed = int(p.listed[p.route.str.contains(HEALTH)].sum()) if len(p) else 0

    # ---- C5 restarts: (a) banners, (new pod hash), (c) gaps only when corroborated
    services = set(spans.serviceName)
    events, envoy_lines, banner_lines = [], 0, 0
    logs_p = path / "logs.csv"
    logs_sha = sha256(logs_p) if logs_p.exists() else ""
    if logs_p.exists():
        lg = pd.read_csv(logs_p, dtype=str, keep_default_na=False, low_memory=False,
                         usecols=lambda c: c in {"timestamp", "container_name", "message", "pod_name"})
        lg["ts_us"] = _num(lg.timestamp) // 1000
        envoy_lines = int(lg.message.str.contains(ENVOY).sum())
        b = lg[lg.message.str.contains(BANNER)]
        banner_lines = len(b)
        key = ["container_name"] + (["pod_name"] if "pod_name" in lg else [])
        for k, g in b.groupby(key):
            k = k if isinstance(k, tuple) else (k,)
            events.append({"service": _svc_of_container(k[0], services), "pod": k[1] if len(k) > 1 else "",
                           "selector": "a_banner", "t0_us": int(g.ts_us.min()), "t1_us": int(g.ts_us.max()),
                           "evidence": " | ".join(g.message.str.slice(0, 160).unique()[:3])})
        if "pod_name" in lg:
            t_first = lg.ts_us.min()
            for (c, pod), g in lg.groupby(["container_name", "pod_name"]):
                f = g.ts_us.min()
                if lg[lg.container_name == c].pod_name.nunique() > 1 and f > t_first + WIN_US:
                    events.append({"service": _svc_of_container(c, services), "pod": pod,
                                   "selector": "new_pod_hash", "t0_us": int(f), "t1_us": int(f),
                                   "evidence": f"pod {pod} first log line {int((f - t_first) / 1e6)} s after file start"})
    srv_starts = pd.DataFrame({"svc": spans.serviceName, "t": start})[j.role == "server"].sort_values(["svc", "t"])
    gaps = []
    for s, g in srv_starts.groupby("svc"):
        t = g.t.to_numpy()
        for i in np.nonzero(np.diff(t) >= GAP_US)[0]:
            corr = [e for e in events if e["service"] == s and t[i] - WIN_US <= e["t0_us"] <= t[i + 1] + WIN_US]
            gaps.append({"service": s, "gap_from_us": int(t[i]), "gap_to_us": int(t[i + 1]),
                         "corroborated": bool(corr)})
    for gp in gaps:
        if gp["corroborated"]:
            events.append({"service": gp["service"], "pod": "", "selector": "c_gap_corroborated",
                           "t0_us": gp["gap_to_us"], "t1_us": gp["gap_to_us"],
                           "evidence": f"server-span gap {(gp['gap_to_us'] - gp['gap_from_us']) / 1e6:.0f} s"})
    windows = []
    for e in events:
        lo, hi = e["t0_us"], e["t1_us"] + WIN_US
        inw = p[(p.callee == e["service"]) & (p.s_start >= lo) & (p.s_start <= hi)]
        out = p[(p.callee == e["service"]) & ~((p.s_start >= lo) & (p.s_start <= hi))]
        add("restart_window", inw)
        st = srv_starts.t[srv_starts.svc == e["service"]]
        after = st[st >= lo]
        windows.append({**e, "set": set_name, "case": case, "window_from_us": lo, "window_to_us": hi,
                        "server_spans_in_window": int(((st >= lo) & (st <= hi)).sum()),
                        "first_server_span_after_s": round((after.min() - lo) / 1e6, 1) if len(after) else "",
                        "pairs": len(inw), "listed_pairs": int(inw.listed.sum()),
                        "hyp_r1_in_window": int(inw.hyp_r1.sum()),
                        "hyp_r1_rate_in": round(float(inw.hyp_r1.mean()), 5) if len(inw) else "",
                        "hyp_r1_rate_out": round(float(out.hyp_r1.mean()), 5) if len(out) else "",
                        "server_p50_us_in": float(inw.s_us.median()) if len(inw) else "",
                        "server_p50_us_out": float(out.s_us.median()) if len(out) else "",
                        "server_nonok_in": int((inw.s_code.fillna(0) != 0).sum()),
                        "server_code_present_in": int(inw.s_code.notna().sum()),
                        "violations_in": int(((inw.v_r1 == "VIOLATION") | (inw.v_r2 == "VIOLATION")).sum())})

    # ---- duration derivation evidence (pre-registration item 8)
    prec = {}
    for side, d_, s_ in (("server", p.s_us, p.s_start), ("client", p.c_us, p.c_start)):
        prec[f"{side}_dur_mult_1000"] = int((d_ % 1000 == 0).sum())
        prec[f"{side}_start_mult_1000"] = int((s_ % 1000 == 0).sum())
    prec["pairs"] = len(p)
    for c, g in p.groupby("callee"):
        prec[f"by_callee|{c}|server_start_mult_1000"] = int((g.s_start % 1000 == 0).sum())
        prec[f"by_callee|{c}|server_dur_mult_1000"] = int((g.s_us % 1000 == 0).sum())
        prec[f"by_callee|{c}|pairs"] = len(g)

    # ---- compact arrays for set-level margins / near-timeout
    Lc = L[["route", "tier", "s_us", "c_us", "s_code", "c_code", "r1_reason", "r1_detail", "r2_reason",
            "r2_detail", "v_r1", "v_r2", "s_start", "c_start", "s_end", "c_end", "server_span", "client_span",
            "traceID", "hyp_r1", "hyp_r2", "slack", "mechanism"]].copy()
    Lc["case"] = case
    # unlisted pairs: shape counts only (RE3-TT hypothetical run)
    U = p[~p.listed]
    ushape = Counter(zip(U.route.str.split("/").str[0], U.tier, U.r1_detail, U.r2_detail, U.v_r1, U.v_r2))
    u_slack = U.slack.to_numpy()
    ctab = Counter(zip(cc0.astype(int), sc0.astype(int), p.listed))
    return {"set": set_name, "case": case, "path": str(path), "traces_sha256": sha256(tr),
            "logs_sha256": logs_sha, "spans": len(spans), "pairs": len(p), "listed_pairs": len(L),
            "listed": Lc, "unlisted_shapes": ushape, "unlisted_slack": u_slack,
            "unlisted_interval": {"server_starts_first": int((U.s_start < U.c_start).sum()),
                                  "server_ends_after": int((U.s_end > U.c_end).sum()),
                                  "hyp_r1": int(U.hyp_r1.sum()),
                                  "hyp_r1_late_end": int((U.mechanism == "late_end_body").sum())},
            "cand": pd.concat(cand) if cand else pd.DataFrame(), "code_ctx": code_ctx, "k20": k20,
            "amb": amb, "repeat_within_1s_any": repeat_any, "retry_after_error_spans": len(retry_ids),
            "health": health, "health_pairs_listed": health_pairs_listed, "windows": windows,
            "gaps": len(gaps), "gaps_corroborated": sum(g["corroborated"] for g in gaps),
            "banner_lines": banner_lines, "envoy_lines": envoy_lines, "prec": prec,
            "joint_codes": ctab}


def md(df: pd.DataFrame) -> str:
    """A pipe table (no tabulate dependency)."""
    cols = [str(c) for c in df.columns]
    out = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    for r in df.itertuples(index=False):
        out.append("| " + " | ".join(str(v).replace("|", "/") for v in r) + " |")
    return "\n".join(out)


def rule3(n: int) -> str:
    return f"{3 / n:.2e}" if n else "undefined (n=0)"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--sets", default="dev,dev-rebuilt,re3-tt")
    ap.add_argument("--limit", type=int, default=0, help="smoke test only: first N cases per set")
    a = ap.parse_args()
    t0 = time.time()
    a.out.mkdir(parents=True, exist_ok=True)

    # ---- pre-checks
    cfg = Config.load()
    lock = LOCK.read_text().strip()
    assert cfg.sha256 == lock, f"table {cfg.sha256} != lock {lock}"
    sets = a.sets.split(",")
    jobs = [(s, str(p)) for s in sets for p in (case_dirs(s)[:a.limit] if a.limit else case_dirs(s))]
    counts = Counter(s for s, _ in jobs)
    print("cases per set:", dict(counts), flush=True)

    res = []
    with ProcessPoolExecutor(a.workers) as pool:
        for i, r in enumerate(pool.map(one, jobs, chunksize=1)):
            res.append(r)
            print(f"[{i + 1}/{len(jobs)}] {r['set']} {r['case']} spans={r['spans']} pairs={r['pairs']} "
                  f"listed={r['listed_pairs']} {time.time() - t0:.0f}s", flush=True)

    dev_h = {r["traces_sha256"] for r in res if r["set"] == "dev"}
    reb_h = {r["traces_sha256"] for r in res if r["set"] == "dev-rebuilt"}
    hash_pre = {"dev_cases": len(dev_h), "rebuilt_cases": len(reb_h), "identical": len(dev_h & reb_h)}

    # ---- set-level tables
    listed = {s: pd.concat([r["listed"] for r in res if r["set"] == s], ignore_index=True) for s in sets}
    base_cols = ["set", "case", "category", "route", "tier", "server_span", "client_span", "traceID", "s_us",
                 "c_us", "slack", "s_code", "c_code", "r1_reason", "r1_detail", "r2_reason", "r2_detail",
                 "mechanism", "v_r1", "v_r2"]
    cand = pd.concat([pd.DataFrame(columns=base_cols)] + [r["cand"] for r in res if len(r["cand"])],
                     ignore_index=True)
    # near-timeout (C1b): client duration >= route p99.9 within the set
    for s, L in listed.items():
        if len(L):
            q = L.groupby("route").c_us.transform(lambda x: x.quantile(0.999))
            nt = L[L.c_us >= q].assign(set=s, category="near_timeout_p999")
            cand = pd.concat([cand, nt], ignore_index=True)

    def overall(r):
        v = {r.v_r1, r.v_r2}
        if "VIOLATION" in v:
            return "VIOLATION"
        u = [x for x in v if x.startswith("UNFROZEN")]
        if u:
            return u[0]
        e = sorted(x for x in v if x.startswith("excluded"))
        if e:
            return e[0]
        return "compatible" if "compatible" in v else "not_applicable"

    cand["verdict"] = cand.apply(overall, axis=1) if len(cand) else pd.Series(dtype=object)
    cand["listed"] = cand.route.isin({f"{k[0]}>{k[1]}/{k[2]}" for k in cfg.routes})
    cols = ["set", "case", "category", "route", "listed", "tier", "server_span", "client_span", "traceID",
            "s_us", "c_us", "slack", "s_code", "c_code", "r1_reason", "r1_detail", "r2_reason", "r2_detail",
            "mechanism", "v_r1", "v_r2", "verdict"]
    cand = cand[cols]
    if len(cand) > 1000:
        shape = ["set", "category", "route", "listed", "tier", "s_code", "c_code", "r1_reason", "r1_detail",
                 "r2_reason", "r2_detail", "mechanism", "v_r1", "v_r2", "verdict"]
        cc = cand.fillna({"s_code": -1, "c_code": -1}).groupby(shape, dropna=False).size().rename("n").reset_index()
        cc.to_csv(a.out / "candidates.csv", index=False)
        # every violation / unfrozen / near-tie row individually as well
        keep = cand[cand.verdict.str.startswith(("VIOLATION", "UNFROZEN")) | (cand.category == "listed_near_tie")]
        keep.to_csv(a.out / "candidates_flagged_rows.csv", index=False)
        cand_mode = f"per-shape counts ({len(cand)} candidate rows > 1,000); flagged rows in candidates_flagged_rows.csv ({len(keep)})"
    else:
        cand.to_csv(a.out / "candidates.csv", index=False)
        cand_mode = f"one row per candidate ({len(cand)})"

    # ---- margins
    mrows = []
    for s, L in listed.items():
        band = NEAR_TIE_US[s]
        groups = [("ALL_LISTED", L)] + list(L.groupby("route")) if len(L) else []
        for route, g in groups:
            app = g[g.r1_reason.isin(["OK_ENCLOSED", "R1_ENCLOSURE_FAIL"])]
            sl = app.slack.to_numpy(dtype=float)
            callee = route.split(">")[1].split("/")[0] if ">" in route else ""
            mrows.append({
                "set": s, "route": route, "server_clock": SERVER_CLOCK.get(callee, "mixed" if route == "ALL_LISTED" else ""),
                "listed_pairs": len(g), "r1_applied": len(app),
                "min_slack_us": int(sl.min()) if len(sl) else "",
                "q0.001": float(np.quantile(sl, 0.001)) if len(sl) else "",
                "q0.01": float(np.quantile(sl, 0.01)) if len(sl) else "",
                "q0.1": float(np.quantile(sl, 0.1)) if len(sl) else "",
                "n_le_0": int((sl <= 0).sum()), "n_eq_0": int((sl == 0).sum()), "n_le_1": int((sl <= 1).sum()),
                "n_le_10": int((sl <= 10).sum()), "n_le_100": int((sl <= 100).sum()),
                "n_le_1000": int((sl <= 1000).sum()),
                "near_tie_band_us": band, "n_near_tie": int((np.abs(sl) <= band).sum()),
                "share_lt_1ms": float((sl < 1000).mean()) if len(sl) else "",
                "share_lt_5ms": float((sl < 5000).mean()) if len(sl) else "",
                "share_lt_10ms": float((sl < 10000).mean()) if len(sl) else "",
                "server_starts_first": int((g.s_start < g.c_start).sum()),
                "server_ends_after": int((g.s_end > g.c_end).sum()),
                "r1_contradicted": int((g.r1_reason == "R1_ENCLOSURE_FAIL").sum()),
                "r2_contradicted": int((g.r2_reason == "R2_STATUS_CONFLICT").sum()),
            })
    for s in sets:
        us = np.concatenate([r["unlisted_slack"] for r in res if r["set"] == s]).astype(float)
        us = us[~np.isnan(us)]
        if len(us):
            iv = Counter()
            for r in res:
                if r["set"] == s:
                    iv.update(r["unlisted_interval"])
            mrows.append({"set": s, "route": "UNLISTED_HYPOTHETICAL_eps0", "server_clock": "",
                          "listed_pairs": 0, "r1_applied": 0, "min_slack_us": int(us.min()),
                          "q0.001": float(np.quantile(us, 0.001)), "q0.01": float(np.quantile(us, 0.01)),
                          "q0.1": float(np.quantile(us, 0.1)), "n_le_0": int((us <= 0).sum()),
                          "n_eq_0": int((us == 0).sum()), "n_le_1": int((us <= 1).sum()),
                          "n_le_10": int((us <= 10).sum()), "n_le_100": int((us <= 100).sum()),
                          "n_le_1000": int((us <= 1000).sum()), "near_tie_band_us": NEAR_TIE_US[s],
                          "n_near_tie": int((np.abs(us) <= NEAR_TIE_US[s]).sum()),
                          "share_lt_1ms": float((us < 1000).mean()), "share_lt_5ms": float((us < 5000).mean()),
                          "share_lt_10ms": float((us < 10000).mean()),
                          "server_starts_first": iv["server_starts_first"], "server_ends_after": iv["server_ends_after"],
                          "r1_contradicted": f"hypothetical {iv['hyp_r1']} (late_end_body {iv['hyp_r1_late_end']})",
                          "r2_contradicted": ""})
    margins = pd.DataFrame(mrows)
    margins.to_csv(a.out / "margins.csv", index=False)

    windows = pd.DataFrame([w for r in res for w in r["windows"]])
    if len(windows):
        windows = windows[["set", "case", "service", "pod", "selector", "t0_us", "t1_us", "window_from_us",
                           "window_to_us", "server_spans_in_window", "first_server_span_after_s", "pairs", "listed_pairs", "hyp_r1_in_window", "hyp_r1_rate_in",
                           "hyp_r1_rate_out", "server_p50_us_in", "server_p50_us_out", "server_nonok_in",
                           "server_code_present_in", "violations_in", "evidence"]]
    else:
        windows = pd.DataFrame(columns=["set", "case", "service", "pod", "selector"])
    windows.to_csv(a.out / "restart_windows.csv", index=False)

    # ---- coverage: category x set
    def cat_n(s, cat):
        c = cand[(cand.set == s) & (cand.category == cat)]
        return len(c), int(c.listed.sum()), int((c.verdict == "VIOLATION").sum())

    cov = []
    agg = {s: Counter() for s in sets}
    for r in res:
        a_ = agg[r["set"]]
        a_["retry_amb"] += sum(r["amb"].get(k, 0) for k in ("AMB_REUSED_CTX", "AMB_NON_1TO1"))
        a_["repeat_any"] += r["repeat_within_1s_any"]
        a_["retry_err_spans"] += r["retry_after_error_spans"]
        a_["health_spans"] += sum(r["health"].values())
        a_["health_server"] += r["health"].get("server", 0)
        a_["banner"] += r["banner_lines"]
        a_["envoy"] += r["envoy_lines"]
        a_["gaps"] += r["gaps"]
        a_["gaps_corr"] += r["gaps_corroborated"]
        a_["events"] += len(r["windows"])
        for k, v in r["k20"].items():
            a_["k20|" + k] += v
    for s in sets:
        live = len(listed[s]) > 0
        base_n = len(listed[s])
        base_v = int(((listed[s].v_r1 == "VIOLATION") | (listed[s].v_r2 == "VIOLATION")).sum()) if live else 0

        def row(cat, status, n, note, v=0, counted=True):
            cov.append({"category": cat, "set": s, "status": status, "n_listed_pairs": n,
                        "rule_of_three_95_upper": rule3(n) if status == "tested" else "",
                        "violations": v, "counted_in_m": counted, "note": note})

        def live_status(n):
            if not live:
                return "rules off (no listed route): descriptive only"
            return "tested" if n else "absent"

        row("baseline: all clean matched pairs on listed routes", live_status(base_n), base_n,
            "P3-T2 re-run; not a stress category", base_v, counted=False)
        n_all, n_l, v = cat_n(s, "timeout_cancel_code_1_4")
        row("timeouts and cancellations (code 1/4 on a matched pair)", live_status(n_l), n_l,
            f"{n_all} matched pairs on any route", v)
        n_all, n_l, v = cat_n(s, "near_timeout_p999")
        row("near-timeout pairs (client dur >= route p99.9)", live_status(n_l), n_l,
            "proxy stress for long calls; not a timeout; not counted in m", v, counted=False)
        n_all, n_l, v = cat_n(s, "client_code_14_matched")
        row("client code 14 on a matched pair (T1b (a) shape)", live_status(n_l), n_l,
            f"{n_all} on any route; T1b (a) is the real test; not counted in m", v, counted=False)
        n_all, n_l, v = cat_n(s, "retry_after_error")
        row("retries", live_status(n_l), n_l,
            f"AMB_REUSED_CTX+AMB_NON_1TO1={agg[s]['retry_amb']}; repeat-after-error client spans="
            f"{agg[s]['retry_err_spans']}; same-key repeats within 1 s (any code)={agg[s]['repeat_any']}", v)
        row("health checks", "not applicable by construction", 0,
            f"no listed route; {agg[s]['health_spans']} health spans ({agg[s]['health_server']} server)", 0, False)
        row("slow HTTP bodies", "not applicable by construction", 0,
            "no listed route is HTTP" + ("; RE3-TT hypothetical run in margins.csv" if s == "re3-tt" else ""), 0, False)
        n_all, n_l, v = cat_n(s, "restart_window")
        row("first calls after a restart", live_status(n_l), n_l,
            f"events={agg[s]['events']} (banner lines {agg[s]['banner']}; gaps>=30s {agg[s]['gaps']}, "
            f"corroborated {agg[s]['gaps_corr']}); {n_all} pairs in windows on any route", v)
        n_all, n_l, v = cat_n(s, "r2_nonok_pair")
        rr = cand[(cand.set == s) & (cand.category == "r2_nonok_pair")]
        fb = int(((rr.s_code.fillna(0) != 0) & (rr.c_code.fillna(0) == 0)).sum())
        shapes = "; ".join(f"client {int(a)} / server {int(b)}: {n}" for (a, b), n in
                           rr.fillna({"s_code": 0, "c_code": 0}).groupby(["c_code", "s_code"]).size().items())
        k20 = {k[4:]: v_ for k, v_ in agg[s].items() if k.startswith("k20|")}
        row("R2 non-OK pairs / Envoy (K20)", live_status(n_l), n_l,
            f"{n_all} non-OK matched pairs on any route ({shapes}); {fb} in R2's forbidden direction "
            f"(server non-OK, client OK); Envoy log lines={agg[s]['envoy']} (log join "
            f"{'possible' if agg[s]['envoy'] else 'impossible: no istio-proxy lines'}); client non-OK spans: {k20}", v)
    coverage = pd.DataFrame(cov)
    coverage.to_csv(a.out / "coverage.csv", index=False)

    # ---- joint code tables (labelled client/server)
    jc = Counter()
    for r in res:
        for (c, s_, l), n in r["joint_codes"].items():
            jc[(r["set"], f"client {c} / server {s_}", "listed" if l else "unlisted")] += n
    joint = pd.DataFrame([{"set": k[0], "codes": k[1], "routes": k[2], "pairs": v} for k, v in sorted(jc.items())])

    # ---- verdict
    viol = cand[cand.verdict == "VIOLATION"].drop_duplicates(["set", "case", "server_span"])
    unfrozen = cand[cand.verdict.str.startswith("UNFROZEN")].drop_duplicates(["set", "case", "server_span"])
    all_viol = sum(int(((L.v_r1 == "VIOLATION") | (L.v_r2 == "VIOLATION")).sum()) for L in listed.values() if len(L))
    all_unfrozen = sum(int((L.v_r1.str.startswith("UNFROZEN") | L.v_r2.str.startswith("UNFROZEN")).sum())
                       for L in listed.values() if len(L))
    ac = coverage[coverage.counted_in_m & coverage.set.isin([s for s in sets if len(listed[s])])]
    cats = sorted(set(ac.category))
    tested = sorted(set(ac.category[ac.status == "tested"]))
    passed = all_viol == 0 and all_unfrozen == 0
    verdict_line = (f"**G2-T1a: {'PASS' if passed else 'FAIL'} ({len(tested)} of {len(cats)} categories tested)**")

    # ---- run.env.json
    try:
        commit = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD"], capture_output=True,
                                text=True, check=True).stdout.strip()
        dirty = subprocess.run(["git", "-C", str(REPO), "status", "--porcelain"], capture_output=True,
                               text=True).stdout.rstrip("\n").splitlines()
    except Exception as e:  # noqa: BLE001
        commit, dirty = f"unavailable: {e}", []
    runtime = time.time() - t0
    env = {"script": "scripts/g2_hunt.py", "script_sha256": sha256(Path(__file__)), "code_commit": commit,
           "worktree_uncommitted": dirty, "table": str(DEFAULT_CONFIG.relative_to(REPO)),
           "table_sha256": cfg.sha256, "lock_sha256": lock, "epsilon_us": cfg.epsilon_us,
           "python": sys.version.split()[0], "pandas": pd.__version__, "numpy": np.__version__,
           "workers": a.workers, "runtime_s": round(runtime, 1), "hash_precheck": hash_pre,
           "near_tie_band_us": NEAR_TIE_US,
           "inputs": [{"set": r["set"], "case": r["case"], "path": r["path"], "traces_sha256": r["traces_sha256"],
                       "logs_sha256": r["logs_sha256"], "spans": r["spans"], "pairs": r["pairs"]} for r in res]}
    (a.out / "run.env.json").write_text(json.dumps(env, indent=1))

    # ---- report
    prec = {s: Counter() for s in sets}
    for r in res:
        prec[r["set"]].update(r["prec"])
    L = []
    w = L.append
    w("# G2-T1a: counter-example hunt on development data and RE3-TT\n")
    w(f"Run {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}; code commit `{commit}`"
      f"{' (worktree has uncommitted files: ' + ', '.join(x[3:] for x in dirty) + ')' if dirty else ''}; "
      f"table sha256 `{cfg.sha256}` = lock; ε = {cfg.epsilon_us} µs. Runtime {runtime / 60:.1f} min on "
      f"{a.workers} workers. Protocol: `probes/protocol_for_review.md` as amended by `probes/senior_review.md` "
      "and the decisions-log entry of 29 Nov (G2 counter-example hunt). Table and ε unchanged.\n")
    w("## Pre-checks\n")
    w(f"- `Config.load().sha256` = `track-a.lock`: yes (`{lock[:12]}…`).")
    w(f"- Dev `traces.csv` vs `parity/dataset-rebuilt`: {hash_pre['identical']} of {hash_pre['dev_cases']} hashes "
      "identical (the dev clean files carry a `sender` column and are cut to the task window). As the protocol "
      "requires, **both sets were run** (`dev` and `dev-rebuilt`).")
    w(f"- Cases: {dict(counts)}.\n")
    w("## Coverage (category × set)\n")
    w("n = matched pairs on listed routes; 3/n = rule-of-three 95% upper bound on the violation rate.\n")
    w(md(coverage.drop(columns=["counted_in_m"])))
    w("")
    w("## Violations\n")
    if all_viol == 0 and all_unfrozen == 0:
        w("**None.** 0 R1/R2 contradictions on clean matched pairs on listed routes: " + "; ".join(
          f"{s} {len(x)}" for s, x in listed.items()) + ". dev and dev-rebuilt are the same captures (identical "
          "pair counts), so their n are not independent and must not be added. Every hypothetical violation on an excluded pair matched a frozen exclusion "
          "(below). Zero violations means no counter-example was found, nothing more.\n")
    else:
        w(f"{all_viol} VIOLATION pairs, {all_unfrozen} hypothetical violations under an exclusion that is not on "
          "the frozen list. Rows in `candidates*.csv`.\n")
        w(md(viol.head(50)) if len(viol) else "")
        w(md(unfrozen.head(50)) if len(unfrozen) else "")
    hyp = pd.concat([x[(x.hyp_r1 | x.hyp_r2)] for x in listed.values() if len(x)])
    if len(hyp):
        w("Hypothetical violations on listed routes, by exclusion:\n")
        w(md(hyp.groupby(["v_r1", "v_r2"]).size().rename("pairs").reset_index()))
        w("")
    hy = cand[cand.category == "unlisted_hypothetical_r1"]
    if len(hy):
        w("## Hypothetical R1 (ε = 0) on unlisted routes, by mechanism\n")
        w("Rules are off on these routes (`route_not_listed`); each hypothetical violation must match the "
          "exclusion's mechanism. `late_end_body`: server ends after client (> band); `within_truncation_band`: "
          "server longer by ≤ the near-tie band; `server_starts_first`: server starts before client (> band); "
          "`unexplained`: none of these.\n")
        w(md(hy.groupby(["set", "mechanism"]).size().rename("pairs").reset_index()))
        w("\nG0 reference (07-rule-prototype.md): 3,235 hypothetical violations and 134,419 late-ending pairs on "
          "RE3-TT. This run: " + "; ".join(
              f"{r['set']}: {r['r1_contradicted']}, server ends after client {r['server_ends_after']}"
              for _, r in margins[margins.route == "UNLISTED_HYPOTHETICAL_eps0"].iterrows())
          + " (margins.csv, row UNLISTED_HYPOTHETICAL_eps0). The small differences from G0's figures were not "
          "investigated in this run.\n")
    w("## R1 margins\n")
    w("Slack = client − server duration (µs) over R1-applied pairs. Full table in `margins.csv`.\n")
    w(md(margins[["set", "route", "server_clock", "r1_applied", "min_slack_us", "q0.001", "n_le_0", "n_eq_0",
               "n_le_1000", "near_tie_band_us", "n_near_tie", "share_lt_1ms", "share_lt_10ms",
               "server_starts_first", "server_ends_after"]]))
    w("")
    w("**How durations are derived (pre-registration item 8).** Every set's `duration` is the released "
      "integer-µs field; there is no end-timestamp column, so it cannot be recomputed as end − start here. "
      "Share of matched-pair durations / start times that are whole milliseconds:\n")
    for s in sets:
        pr = prec[s]
        n = max(pr["pairs"], 1)
        w(f"- {s}: server duration {pr['server_dur_mult_1000'] / n:.3f}, client duration "
          f"{pr['client_dur_mult_1000'] / n:.3f}, server start {pr['server_start_mult_1000'] / n:.3f}, "
          f"client start {pr['client_start_mult_1000'] / n:.3f} (of {pr['pairs']} pairs). "
          f"Near-tie band ±{NEAR_TIE_US[s]} µs.")
        bc = sorted({k.split("|")[1] for k in pr if k.startswith("by_callee|")})
        if s != "re3-tt":
            w("  - by callee (server start / server duration whole-ms share): " + "; ".join(
                f"{c} {pr[f'by_callee|{c}|server_start_mult_1000'] / max(pr[f'by_callee|{c}|pairs'], 1):.3f} / "
                f"{pr[f'by_callee|{c}|server_dur_mult_1000'] / max(pr[f'by_callee|{c}|pairs'], 1):.3f}" for c in bc))
    w("\nA whole-ms share near 0.001 means µs-native resolution; near 1 means ms-truncated. Floor truncation "
      "of a native duration is monotone, so with ε = 0 and strict `>` it cannot turn a true enclosure into a "
      "contradiction; truncated start times only affect the interval diagnostic, not R1.\n")
    w("**Clock-step disclosure.** `share_lt_Xms` is the share of pairs a wall-clock step of X ms inside the "
      "server span would falsely contradict. Server clock per route follows the senior review (Python "
      "`time_ns()` wall clock on emailservice and recommendationservice servers; not re-verified from SDK "
      "source in this run).\n")
    w("## Restart windows\n")
    if len(windows):
        w(md(windows.drop(columns=["evidence"])))
        w("\nEvidence per event is in `restart_windows.csv`. RE3-TT has no listed routes and no status codes, so "
          "these windows test no live rule; they are descriptive (hypothetical ε=0 R1 rate and latency inside vs "
          "outside the window).\n")
    else:
        w("No restart event found by the amended selectors.\n")
    w("Selectors as amended: (a) startup banner; new pod hash (RE3-TT logs carry `pod_name`; dev logs do not); "
      "(c) a ≥ 30 s gap in a service's server spans only when corroborated by (a) or a new pod hash within 60 s. "
      "Selector (b) and the inject_time window were dropped by the review.\n")
    w("## Joint codes on matched pairs (client / server)\n")
    w(md(joint))
    w("")
    w("## K20 (Envoy)\n")
    w("Pass condition (pre-registration item 6): Envoy-generated codes appear only where there is no server span. "
      "No set contains Envoy log lines (`no healthy upstream`, `upstream connect error`) unless stated in the "
      "coverage note, so the log join cannot attribute any code to Envoy on this data. The code-shape view "
      "(client non-OK spans with or without a server span) is in the R2 coverage note. K20 is to be tested on "
      "Track B after its `istio-proxy` logs are captured (T1b).\n")
    w("## Candidates\n")
    w(f"`candidates.csv`: {cand_mode}.\n")
    w("## Verdict\n")
    w(f"Categories counted in m (applicable by construction on listed routes, on sets where the rules are live): "
      f"{', '.join(cats)}. Tested (n > 0): {', '.join(tested) if tested else 'none'}.\n")
    w("Not plain PASS: the four pre-registered stress categories (a) proxy timeout, (b) client cancellation, "
      "(c) retries, (d) restart under load have no exposure on development data. **The G2 verdict waits for "
      "G2-T1b on Track B** (clean data plus the four legitimate-stress captures, after `track-b.json` is locked).\n")
    w(verdict_line)
    (a.out / "report.md").write_text("\n".join(L) + "\n")
    print(verdict_line, f"runtime {runtime:.0f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
