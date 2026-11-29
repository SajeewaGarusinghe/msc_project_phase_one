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

G2-T1b (Track B; pre-registration items 1, 3, 4, 6, 7) runs the set ``trackb`` on its own:

  trackb       <trackb-root>/<capture>/<n>/ for the captures in TRACKB_CASES (clean_baseline/2 and the
               five legitimate-stress captures), judged with the locked Track B table
               ``config/provrca/track-b.json`` (sha256 checked against ``track-b.lock``), attribution
               off as in T1a (the sender map ``trackb_sender_map.json`` is used for an attribution-on
               diagnostic and to name the sidecars' workloads as services)

  * stress windows come from each case's ``stress.json`` (actions with timestamps); a matched pair
    whose client span starts inside the window is attributed to that capture's category:
    (a) proxy_timeout, (b) client_cancel, (c) retries / retries_pertry, (d) restart;
  * the Envoy access log (``istio-proxy-access.jsonl``) is joined to client spans by traceparent
    (trace id + the client span's id) and time;
  * item 4, pre-registered (``item4_verdict``): an R1 contradiction with client code 14 is
    ``item4_proxy_timeout`` only where the joined outbound access-log line carries flag ``UT``; a
    joined line with another flag, or no joined line in a capture that has an access log, is a
    VIOLATION; only a capture with no access-log artefact at all takes item 4's second branch (code 14
    added to R1's client-generated set, narrowing R1). Applied responses are table amendments the
    coordinator must record. Any other contradiction is a VIOLATION (route removal);
  * K20 (item 6): an Envoy-generated client code (local reply in the caller's or the callee's
    sidecar) must have no server span. Counted per client span;
  * the report covers T1a (read from ``--t1a``) and T1b together and gives the G2-T1 line.

    PYTHONPATH=src .venv/bin/python scripts/g2_hunt.py --sets trackb --trackb-root cases/trackb-ob \\
        --out <dir> [--t1a <t1a dir>]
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

from provrca_bench.provrca import attribution as attr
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
# (Track B: rcaeval-convert writes duration = (end_ns - start_ns) // 1000, a floor of a native ns
# difference, so +-1 us)
NEAR_TIE_US = {"dev": 1, "dev-rebuilt": 1, "re3-tt": 1000, "trackb": 1}

# ---- G2-T1b (Track B)
TRACKB_TABLE = REPO / "config" / "provrca" / "track-b.json"
TRACKB_LOCK = REPO / "config" / "provrca" / "track-b.lock"
SENDER_MAP = REPO / "config" / "provrca" / "trackb_sender_map.json"
TRACKB_ROOT = REPO / "cases" / "trackb-ob"
T1A_DIR = Path.home() / "Msc-project" / "09-results" / "p6" / "2026-11-29-g2-hunt" / "t1a"
# the T1b cases (decisions log, "Track B parity decisions": clean_baseline/1 was taken at the old load)
TRACKB_CASES = ("clean_baseline/2", "stress_proxy_timeout/1", "stress_client_cancel/1", "stress_retries/1",
                "stress_retries_pertry/1", "stress_restart/1")
CAT_A, CAT_B, CAT_C, CAT_D = ("(a) proxy timeout", "(b) client cancellation", "(c) retries",
                              "(d) restart under load")
STRESS_CATS = (CAT_A, CAT_B, CAT_C, CAT_D)
CATEGORY_OF = {"proxy_timeout": CAT_A, "client_cancel": CAT_B, "retries": CAT_C, "retries_pertry": CAT_C,
               "restart": CAT_D}
# stress.json actions that open / close each capture's stressed window (trackb/scripts/capture_stress.sh)
WINDOW_ACTIONS = {"proxy_timeout": ("virtualservice_timeout_applied", "virtualservice_timeout_deleted"),
                  "retries": ("envoyfilter_unavailable_applied", "envoyfilter_unavailable_deleted"),
                  "retries_pertry": ("virtualservice_retries_applied", "virtualservice_retries_deleted"),
                  "client_cancel": ("timeouts_active_from_inject_at", "timeouts_inactive_from_timeout_until")}
RESTART_ACTIONS = ("rollout_restart", "delete_pod")
NARROW_RESTART_US = 5_000_000  # (d) narrow count: restart action .. ready + 5 s (review fix 5)
JOIN_TOL_US = 1_000_000  # access-log start_time (ms) must lie in [client start - 1 s, client end + 1 s]
ACCESS_LOG = "istio-proxy-access.jsonl"
ITEM4_UT = "excluded:item4_proxy_timeout[UT]"
ITEM4_14_NOLOG = ("excluded:item4_client_code_14[no access-log artefact in this capture: proxy marker "
                  "unavailable for the whole capture]")
CONTRA = {"R1_ENCLOSURE_FAIL", "R2_STATUS_CONFLICT"}
OK = {"OK_ENCLOSED", "OK_STATUS"}
FROZEN = {"route_not_listed": "route_not_listed", "tier_not_allowed": "NA_ROLE",
          "client_cancelled": "client_cancelled", "client_deadline": "client_deadline",
          "client_generated_possible": "client_generated_possible",
          # item 4 (iv), applied after G2-T1b (decisions log 29 Nov): R1-only, client code 14
          "proxy_timeout_possible": "proxy_timeout_possible"}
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


# ============================================================ G2-T1b (Track B) helpers

def lock_sha(p: Path) -> str:
    """The first sha256 in a lock file (track-a.lock is the bare hash; track-b.lock a sentence whose
    first hash is track-b.json's own)."""
    m = re.search(r"\b[0-9a-f]{64}\b", p.read_text())
    if not m:
        raise ValueError(f"no sha256 in {p}")
    return m.group(0)


def table_for(set_name: str) -> tuple[Path, Path]:
    return (TRACKB_TABLE, TRACKB_LOCK) if set_name == "trackb" else (DEFAULT_CONFIG, LOCK)


def load_table(set_name: str) -> Config:
    """The set's table, refused unless its sha256 equals the lock's (pre-registration item 7)."""
    table, lock = table_for(set_name)
    cfg = Config.load(table)
    want = lock_sha(lock)
    if cfg.sha256 != want:
        raise SystemExit(f"{table.name} sha256 {cfg.sha256} != {lock.name} {want}: table not the locked one")
    if set_name == "trackb":
        # track-b.json is locked as a verbatim copy of track-a.json (decisions log, "Track B parity decisions").
        # If item 7's scope rule ever changes Track B's table alone, this check changes with a decisions-log entry.
        a_lock = lock_sha(LOCK)
        if cfg.sha256 != a_lock:
            raise SystemExit(f"track-b.json sha256 {cfg.sha256} != track-a.lock {a_lock}: not the recorded copy")
    return cfg


def stress_kind(case: str) -> str:
    """'stress_proxy_timeout/1' -> 'proxy_timeout'; any other capture -> 'clean'."""
    cap = case.split("/")[0]
    return cap[len("stress_"):] if cap.startswith("stress_") else "clean"


def stress_windows(stress: dict | None, kind: str) -> list[dict]:
    """The stressed window(s) of one capture, in us, from stress.json (plan + window + actions).
    restart: one window per event, from the restart action to its 'ready' note + 60 s, on the target
    callee only. The others: one window between the actions that apply and delete the stress (client
    cancel: the plan's inject_at..timeout_until). A missing action falls back to the capture's
    post window (window.json), and the source says so."""
    if kind == "clean" or not stress:
        return []
    acts = sorted(stress.get("actions") or [], key=lambda x: float(x.get("t", 0)))
    win = stress.get("window") or {}
    plan = stress.get("plan") or {}
    target = str(plan.get("target") or "")
    cat = CATEGORY_OF.get(kind, f"unknown stress kind {kind}")

    def t_of(name: str) -> float | None:
        for x in acts:
            if x.get("action") == name:
                return float(x["t"])
        return None

    if kind == "restart":
        out = []
        for x in acts:
            if x.get("action") not in RESTART_ACTIONS:
                continue
            ev = (x.get("details") or {}).get("event")
            ready = next((y for y in acts if y.get("action") == "ready" and float(y["t"]) >= float(x["t"])
                          and (y.get("details") or {}).get("event") == ev), None)
            t1 = float(ready["t"]) if ready else float(x["t"])
            out.append({"kind": kind, "category": cat, "service": target, "event": ev,
                        "from_us": int(float(x["t"]) * 1e6), "to_us": int(t1 * 1e6) + WIN_US,
                        "ready_us": int(t1 * 1e6),
                        "source": f"stress.json {x['action']} event {ev} -> "
                                  f"{'ready' if ready else 'no ready note (action time)'} + 60 s"})
        return out
    lo = hi = None
    src = []
    if kind == "client_cancel" and plan.get("inject_at") and plan.get("timeout_until"):
        lo, hi = float(plan["inject_at"]), float(plan["timeout_until"])
        src.append("stress-plan inject_at..timeout_until")
    else:
        a0, a1 = WINDOW_ACTIONS.get(kind, ("", ""))
        lo, hi = t_of(a0), t_of(a1)
        src.append(f"stress.json {a0}..{a1}")
    if lo is None:
        lo = float(win.get("nominal_inject_time", 0))
        src.append("start: fallback window.json nominal_inject_time")
    if hi is None:
        hi = float(win.get("end", 0))
        src.append("end: fallback window.json end")
    return [{"kind": kind, "category": cat, "service": "", "event": "", "from_us": int(lo * 1e6),
             "to_us": int(hi * 1e6), "source": "; ".join(src)}]


ACCESS_COLS = ["direction", "workload", "service", "trace", "span", "start_us", "dur_us", "rflags",
               "details", "grpc", "code", "attempts", "path", "envoy_generated", "ut"]


def read_access(path: Path, smap: dict[str, str]) -> pd.DataFrame:
    """Access-log entries of the case's istio-proxy streams that carry a traceparent, one row each.
    ``span`` is the traceparent's parent id: the caller's client span (checked on Track B data: the
    outbound line sits in the caller's sidecar, the inbound line in the callee's). ``envoy_generated``:
    a local reply (response_code_details other than via_upstream) carrying a code (gRPC status non-0,
    or HTTP >= 400), excluding downstream-initiated ends (flag DC, details downstream_*: the client
    cancelled, so the code is the client's). ``ut``: response flag UT (upstream request timeout)."""
    rows = []
    drops = Counter()
    with open(path) as fh:
        for line in fh:
            if not line.strip():
                continue
            r = json.loads(line)
            if r.get("kind") != "access":
                continue
            drops["access_lines"] += 1
            a = r.get("access") or {}
            tp = str(a.get("traceparent") or "").strip().lower().split("-")
            if len(tp) != 4:
                drops["no_traceparent"] += 1
                continue
            if r.get("direction") not in ("inbound", "outbound"):
                drops["direction_unknown"] += 1  # no upstream_cluster (e.g. NR, early DC): cannot be joined
            rows.append((r.get("direction", ""), r.get("workload", ""), tp[1], tp[2], a.get("start_time"),
                         a.get("duration"), str(a.get("response_flags") or "-"),
                         str(a.get("response_code_details") or ""), a.get("grpc_status"), a.get("response_code"),
                         a.get("upstream_request_attempt_count"), str(a.get("path") or "")))
    df = pd.DataFrame(rows, columns=["direction", "workload", "trace", "span", "start", "dur", "rflags", "details",
                                     "grpc", "code", "attempts", "path"])
    df["service"] = df.workload.map(lambda w: smap.get(w, w))
    ts = pd.to_datetime(df.start, utc=True, errors="coerce", format="ISO8601")
    df["start_us"] = (ts - pd.Timestamp(0, tz="UTC")) // pd.Timedelta(microseconds=1)
    for c in ("dur", "grpc", "code", "attempts"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df["dur_us"] = df.dur * 1000
    fl = df["rflags"].str.split(",")
    # a downstream-initiated end (flag DC, details downstream_*) is the client's own code, not Envoy's
    down = fl.map(lambda f: "DC" in f) | df.details.str.startswith("downstream_")
    df["envoy_generated"] = (~df.details.isin(["via_upstream", ""])) & ~down & (
        (df.grpc.fillna(0) != 0) | (df.code.fillna(0) >= 400))
    df["ut"] = fl.map(lambda f: "UT" in f)
    df = df[ACCESS_COLS].copy()
    df.attrs["drops"] = dict(drops)
    return df


def join_access(clients: pd.DataFrame, acc: pd.DataFrame) -> pd.DataFrame:
    """Per client span (``cid``, ``trace``, ``svc``, ``c_start``, ``c_dur``): its joined access-log
    lines. Outbound lines must sit in the client's own service's sidecar; both directions must carry
    the client span's trace and span id, and start within [client start - 1 s, client end + 1 s]."""
    cols = ["n_out", "out_flags", "out_details", "attempts", "ut", "out_envoy", "n_in", "in_last_flags",
            "in_last_details", "in_last_envoy", "n_time_mismatch"]
    if clients.empty or acc.empty:
        return pd.DataFrame(columns=cols, index=pd.Index([], name="cid"))
    cl = clients[["cid", "trace", "svc", "c_start", "c_dur"]].copy()
    cl["cid"] = cl.cid.str.lower()
    cl["trace"] = cl.trace.str.lower()
    m = acc.merge(cl, left_on=["span", "trace"], right_on=["cid", "trace"])
    in_time = (m.start_us >= m.c_start - JOIN_TOL_US) & (m.start_us <= m.c_start + m.c_dur + JOIN_TOL_US)
    mism = m[~in_time].groupby("cid").size().rename("n_time_mismatch")
    m = m[in_time]
    o = m[(m.direction == "outbound") & (m.service == m.svc)]
    i = m[(m.direction == "inbound") & (m.service != m.svc)].sort_values("start_us")
    uniq = lambda s: ",".join(sorted(set(s)))  # noqa: E731
    og = o.groupby("cid").agg(n_out=("span", "size"), out_flags=("rflags", uniq), out_details=("details", uniq),
                              attempts=("attempts", "max"), ut=("ut", "all"), out_envoy=("envoy_generated", "any"))
    ig = i.groupby("cid").agg(n_in=("span", "size"), in_last_flags=("rflags", "last"),
                              in_last_details=("details", "last"), in_last_envoy=("envoy_generated", "last"))
    out = og.join(ig, how="outer").join(mism, how="outer")
    out["n_out"] = out.n_out.fillna(0).astype(int)
    out["n_in"] = out.n_in.fillna(0).astype(int)
    out["n_time_mismatch"] = out.n_time_mismatch.fillna(0).astype(int)
    for c in ("ut", "out_envoy", "in_last_envoy"):
        out[c] = out[c].astype("boolean").fillna(False).astype(bool)
    out.index.name = "cid"
    return out[cols]


def item4_verdict(has_log: bool, n_out: int, ut: bool, flags: str, *, allow_iv: bool = False) -> tuple[str, str]:
    """Pre-registration item 4, for an R1 contradiction whose client code is 14 (verdict, label):

    (i)   EVERY joined outbound access-log line carries flag UT -> exclusion ``proxy_timeout`` (``ut`` is
          the all-lines value from ``join_access``; one non-UT line among several makes it (ii));
    (ii)  a joined line with any other flag (e.g. a reset during a restart) -> VIOLATION, never narrowed;
    (iii) no joined line in a capture that HAS an access log -> join failure, reported as a VIOLATION;
    (iv)  the capture has no access-log artefact at all (the proxy marker is unavailable for the whole
          capture, as in the T1a sets) -> item 4's second branch: code 14 added to R1's client-generated
          set, disclosed as narrowing R1's reach. Only for T1a-type sets (``allow_iv``). On Track B the
          export always writes the access log, so its absence is an incomplete export: the case is
          untested and never reaches this function (guard, not a rule change).
    """
    if not has_log:
        if not allow_iv:
            raise ValueError("item 4 (iv) is not reachable on Track B: a case without an access log is an "
                             "incomplete export and must be marked untested")
        return ITEM4_14_NOLOG, ITEM4_14_NOLOG
    if n_out > 0 and ut:
        return ITEM4_UT, ITEM4_UT
    if n_out > 0:
        return "VIOLATION", f"VIOLATION:item4_(ii)_joined_line_without_UT[flags={flags or '-'}]"
    return "VIOLATION", "VIOLATION:item4_(iii)_join_failure[no joined outbound line; capture has an access log]"


def k20_class(row) -> str:
    """Who generated a non-OK client code: the caller's sidecar (outbound local reply), the callee's
    sidecar (its last inbound line is a local reply), the upstream application, or not joined."""
    if row.get("out_envoy", False):
        return f"envoy_outbound:{row.get('out_flags', '')}/{row.get('out_details', '')}"
    if row.get("in_last_envoy", False):
        return f"envoy_inbound:{row.get('in_last_flags', '')}/{row.get('in_last_details', '')}"
    if row.get("n_out", 0) or row.get("n_in", 0):
        return "upstream_application"
    return "unjoined"


MECH_DESC = {
    "proxy_timeout": "client code 14 generated by the caller's sidecar (joined outbound line is a local reply)",
    "proxy_timeout_nolog": "client code 14 (no access log: the proxy origin cannot be checked)",
    "client_cancel": "code 1 (CANCELLED) on either side",
    "retries": "retried request: joined outbound upstream_request_attempt_count > 1, or a repeat after an "
               "error under one parent within 1 s",
    "restart": "pair on the restarted callee inside an event window (restart action .. ready + 60 s)",
}


def in_windows(t: pd.Series, callee: pd.Series, wins: list[dict]) -> pd.Series:
    m = pd.Series(False, index=t.index)
    for w in wins:
        x = (t >= w["from_us"]) & (t <= w["to_us"])
        if w.get("service"):
            x &= callee == w["service"]
        m |= x
    return m


def trackb_case_stats(p: pd.DataFrame, spans: pd.DataFrame, j: pd.DataFrame, start: pd.Series, dur: pd.Series,
                      code: pd.Series, joined: pd.DataFrame, has_log: bool, kind: str, swins: list[dict],
                      retry_ids: set, routes, add) -> dict:
    """One Track B case: the stressed-window pairs and their mechanism subset (exposure), K20 per
    non-OK client span, and the hypothetical R1 check on AMB_* server spans. Sets ``p.stress_cat``."""
    out: dict = {"windows": swins}
    # ---- stressed window and mechanism (pairs are placed by the client span's start)
    cs = p.c_start.fillna(p.s_start)
    inwin = in_windows(cs, p.callee, swins)
    cat = CATEGORY_OF.get(kind, "")
    p.loc[inwin, "stress_cat"] = cat
    W = p[inwin]
    if kind == "proxy_timeout":
        mech = (W.c_code == 14) & (W.env_out_envoy if has_log else True)
        desc = MECH_DESC["proxy_timeout" if has_log else "proxy_timeout_nolog"]
    elif kind == "client_cancel":
        mech, desc = (W.c_code == 1) | (W.s_code == 1), MECH_DESC["client_cancel"]
    elif kind in ("retries", "retries_pertry"):
        mech = (W.env_attempts.fillna(1) > 1) | W.client_span.isin(retry_ids)
        desc = MECH_DESC["retries"] + ("" if has_log else " (no access log: attempt count unavailable)")
    elif kind == "restart":
        mech, desc = pd.Series(True, index=W.index), MECH_DESC["restart"]
    else:
        mech, desc = pd.Series(False, index=W.index), ""
    M = W[mech]
    if kind != "clean":
        add(f"stress_mechanism:{kind}", M)
    viol = lambda d: int(((d.v_r1 == "VIOLATION") | (d.v_r2 == "VIOLATION")).sum())  # noqa: E731
    # judged = R1 or R2 actually evaluated the pair (compatible or contradicted); excused = neither did
    # (a frozen exclusion, item 4 (i), NA): exposure n is kept as pre-registered, 3/n is put on n_judged
    judged = lambda d: (d.v_r1.isin(["compatible", "VIOLATION"]) | d.v_r2.isin(["compatible", "VIOLATION"]))  # noqa: E731
    ML = M[M.listed]
    RL = W[W.listed & ((W.env_attempts.fillna(1) > 1) | W.client_span.isin(retry_ids))]  # retried matched pairs
    narrow = [dict(w, to_us=w["ready_us"] + NARROW_RESTART_US) for w in swins if "ready_us" in w]
    NL = W[W.listed & in_windows(cs[W.index], W.callee, narrow)] if narrow else W.iloc[:0]
    hyp = ML[ML.hyp_r1 | ML.hyp_r2]
    srv_amb = (j.role == "server") & j.reason.isin(["AMB_REUSED_CTX", "AMB_NON_1TO1"])
    amb_t = start[srv_amb]
    amb_in = int(sum(((amb_t >= w["from_us"]) & (amb_t <= w["to_us"])).sum() for w in swins))
    out["cat"] = {
        "category": cat, "kind": kind, "mech_desc": desc,
        "n_window_all": len(W), "n_window_listed": int(W.listed.sum()),
        "n_mech_all": len(M), "n_mech_listed": len(ML),
        "viol_window": viol(W[W.listed]), "viol_mech": viol(ML),
        "mech_verdicts": Counter(f"R1 {a} / R2 {b}" for a, b in zip(ML.v_r1, ML.v_r2)),
        "mech_hyp_verdicts": Counter(f"R1 {a} / R2 {b}" for a, b in zip(hyp.v_r1, hyp.v_r2)),
        "window_codes": Counter(f"client {int(a)} / server {int(b)}" for a, b in
                                zip(W.c_code.fillna(0), W.s_code.fillna(0)) if a or b),
        "item4_window": Counter(W.item4[W.item4 != ""]),
        "item4_all": Counter(p.item4[p.listed & (p.item4 != "")]),
        "amb_server_spans_in_window": amb_in,
        "window_us": sum(w["to_us"] - w["from_us"] for w in swins),
        # the (a) counter-example shape: the server span ends after the client span
        "mech_server_ends_after_client": int((ML.s_end > ML.c_end).sum()),
        "window_server_ends_after_client": int((W[W.listed].s_end > W[W.listed].c_end).sum()),
        # (c), kept apart: retried matched pairs seen only through the access log's attempt count
        "n_attempts_gt1_listed": int((W.listed & (W.env_attempts.fillna(1) > 1)).sum()),
        "n_repeat_after_error_listed": int((W.listed & W.client_span.isin(retry_ids)).sum()),
        "n_mech_judged": int(judged(ML).sum()), "n_mech_excused": int((~judged(ML)).sum()),
        "n_retried_judged": int(judged(RL).sum()),
        # (d) narrow: client starts between the restart action and ready + 5 s (beside the pre-registered n)
        "n_restart_narrow_listed": len(NL), "n_restart_narrow_judged": int(judged(NL).sum()),
        "viol_restart_narrow": viol(NL),
    }

    # ---- K20 (item 6): every non-OK client RPC span; who generated its code; does a server span exist
    first = ~spans.spanID.duplicated()
    svc_of = pd.Series(spans.serviceName[first].values, index=spans.spanID[first].values)
    psvc = spans.parentSpanID.map(svc_of)
    child_of = set(spans.parentSpanID[psvc.notna() & (psvc != spans.serviceName)])
    cl = ((j.role == "client") | (j.detail == "unpaired_rpc")) & spans.methodName.str.strip().ne("")
    nonok = cl & code.fillna(0).ne(0)
    r2_of = dict(zip(p.client_span, p.r2_reason + "/" + p.r2_detail))
    K = pd.DataFrame({"cid": spans.spanID[nonok], "trace": spans.traceID[nonok], "svc": spans.serviceName[nonok],
                      "meth": spans.methodName[nonok].str.strip(), "code": code[nonok].astype(int)})
    K["has_srv"] = K.cid.isin(child_of)
    # K20 scope (decisions log, before any stress data): only non-OK client spans on a route listed in the
    # frozen table, i.e. ob service-to-service calls through the sidecars. In-pod health Check, the OTel
    # Export to the collector and any unlisted call are excluded, and counted apart. A listed method names
    # one callee per caller in the table; where a server child exists, its service must be that callee.
    callee_of = {}
    for (cr, ce, me) in routes:
        callee_of.setdefault((cr, me), set()).add(ce)
    xsvc = spans[psvc.notna() & (psvc != spans.serviceName)]
    child_svc = pd.Series(xsvc.serviceName.values, index=xsvc.parentSpanID.values)
    child_svc = child_svc[~child_svc.index.duplicated()]
    ch = K.cid.map(child_svc)
    K["listed"] = [(sv, me) in callee_of and (not isinstance(c_, str) or c_ in callee_of[(sv, me)])
                   for sv, me, c_ in zip(K.svc, K.meth, ch)]
    X = K[~K.listed]
    out["k20_excluded_nonok"] = len(X)
    out["k20_excluded_by"] = Counter(zip(X.svc, X.meth, X.code))
    K = K[K.listed]
    if has_log:
        jk = joined.reindex(K.cid.str.lower()).set_axis(K.index)
        K["n_out"] = jk.n_out.fillna(0).astype(int)
        K["cls"] = pd.Series([k20_class({k: v for k, v in r.items() if not (isinstance(v, float) and np.isnan(v))})
                              for r in jk.to_dict("records")], index=K.index, dtype=object)
    else:
        K["cls"] = "no_access_log"
    # start[K.index], not start[nonok]: with every non-OK span unlisted K is empty, and pandas then adopts
    # the assigned Series' index, adding an all-NaN row (clean_baseline/2's one OTel Export, 29 Nov 2026)
    K["in_window"] = in_windows(start[K.index], pd.Series("", index=K.index), [dict(w, service="") for w in swins])
    K["r2"] = K.cid.map(r2_of).fillna("not a matched pair")
    k20 = Counter(zip(K.cls, K.has_srv.map({True: "server_span", False: "no_server_span"}), K.svc, K.meth, K.code,
                      K.r2, K.in_window.map({True: "in_window", False: "outside_window"})))
    F = K[K.cls.str.startswith("envoy_") & K.has_srv]
    fails = F.head(200).rename(columns={"cid": "client_span", "trace": "traceID", "svc": "service", "meth": "method",
                                        "code": "client_code", "cls": "generated_by"}).to_dict("records")
    out["k20"] = k20
    # K20 is conclusive only if every in-scope non-OK client span joined an outbound line in its own sidecar
    # (an unjoined span's code could be Envoy's: e.g. a log-rotation gap in the caller's stream)
    U = K[K.n_out == 0] if has_log else K
    out["k20_unjoined_nonok"] = len(U)
    out["k20_unjoined_by"] = Counter(zip(U.svc, U.meth, U.code))
    out["k20_fail_rows"] = fails

    # ---- AMB_* server spans: hypothetical R1 against their (shared) client span, with retry evidence
    sid = spans.spanID[srv_amb]
    part = j.partner[srv_amb]
    dur_of = pd.Series(dur[first].values, index=spans.spanID[first].values)
    meth = spans.methodName[srv_amb].str.strip()
    a_hyp = dur[srv_amb] > part.map(dur_of)
    amb = Counter()
    for s_, pt, h, rsn, callee, m_ in zip(sid, part, a_hyp, j.reason[srv_amb], spans.serviceName[srv_amb], meth):
        caller = svc_of.get(pt, "")
        listed = (caller, callee, m_) in routes
        if not has_log:
            ev = "no_access_log"
        elif pt.lower() in joined.index:
            jr = joined.loc[pt.lower()]
            ev = ("retry_confirmed" if (pd.notna(jr.attempts) and jr.attempts > 1) or jr.n_in > 1
                  else "no_retry_evidence")
        else:
            ev = "unjoined"
        amb[(rsn, "listed" if listed else "unlisted", "hyp_r1" if h else "no_hyp", ev)] += 1
    out["amb"] = amb
    # (c) via the matcher: AMB_* server spans on listed routes inside the stressed window
    a_in = in_windows(start[srv_amb], pd.Series("", index=sid.index), [dict(w, service="") for w in swins])
    a_listed = pd.Series([(svc_of.get(pt, ""), cl_, m_) in routes for pt, cl_, m_ in
                          zip(part, spans.serviceName[srv_amb], meth)], index=sid.index, dtype=bool)
    # exposure counts requests, not attempts: distinct partner client spans ("AMB_* pairs")
    out["cat"]["amb_listed_in_window"] = int(part[a_in & a_listed].nunique())
    out["cat"]["amb_listed_in_window_hyp_r1"] = int(part[a_in & a_listed & a_hyp].nunique())
    out["cat"]["amb_server_spans_listed_in_window"] = int((a_in & a_listed).sum())
    return out


def one(arg: tuple[str, str]) -> dict:
    set_name, path_s = arg
    path = Path(path_s)
    cfg = load_table(set_name)
    tb = set_name == "trackb"
    case = "/".join(path.parts[-3:-1]) if set_name == "dev" else "/".join(path.parts[-2:])
    tr = path / "traces.csv"
    want = set(SPAN_COLUMNS) | {"traceID", "startTime"} | ({"sender"} if tb else set())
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

    # ---- G2-T1b: Envoy access-log join and pre-registration item 4 (Track B only)
    for c, d in (("stress_cat", ""), ("env_flags", ""), ("env_attempts", np.nan), ("item4", ""),
                 ("env_out_envoy", False)):
        p[c] = d
    acc, joined, has_log, tbx = None, None, False, {}
    if tb:
        smap = json.loads(SENDER_MAP.read_text())
        acc_p = path / ACCESS_LOG
        has_log = acc_p.exists()
        if not has_log:  # main() marks such a case untested before it gets here; this is the backstop
            raise ValueError(f"{case}: no {ACCESS_LOG}: export incomplete, case untested (item 4 (iv) is not "
                             "reachable on Track B)")
        acc = read_access(acc_p, smap)
        tbx["access_drops"] = acc.attrs.get("drops", {})
        crole = (j.role == "client") | (j.detail == "unpaired_rpc")  # client-side RPC spans
        clients = pd.DataFrame({"cid": spans.spanID, "trace": spans.traceID, "svc": spans.serviceName,
                                "c_start": start, "c_dur": dur})[crole & spans.methodName.str.strip().ne("")]
        joined = join_access(clients, acc)
        # access-log time coverage per sidecar stream against the trace file (log rotation can drop the start
        # of a busy sidecar's stream before `kubectl logs` reads it)
        t_lo, t_hi = float(start.min()), float(start.max())
        cov_ = acc.groupby(["workload", "direction"]).start_us.agg(["size", "min", "max"]).reset_index()
        tbx["access_coverage"] = [
            {"workload": r.workload, "direction": r.direction, "lines": int(r["size"]), "first_utc": _utc(r["min"]),
             "last_utc": _utc(r["max"]), "starts_late_s": round(max(0.0, (r["min"] - t_lo) / 1e6), 1),
             "ends_early_s": round(max(0.0, (t_hi - r["max"]) / 1e6), 1)} for _, r in cov_.iterrows()]
        tbx["join"] = {"client_rpc_spans": len(clients), "with_outbound_line": int((joined.n_out > 0).sum()),
                       "with_inbound_line": int((joined.n_in > 0).sum()),
                       "lines_outside_time_tolerance": int(joined.n_time_mismatch.sum())}
        jp = joined.reindex(p.client_span.str.lower()).set_axis(p.index)
        p["env_flags"] = jp.out_flags.fillna("")
        p["env_attempts"] = jp.attempts
        p["env_out_envoy"] = jp.out_envoy.astype("boolean").fillna(False).astype(bool)
        hit = (p.v_r1 == "VIOLATION") & (p.r1_reason == "R1_ENCLOSURE_FAIL") & (p.c_code == 14)
        if hit.any():
            h = jp[hit]
            vl = [item4_verdict(has_log, 0 if pd.isna(n) else int(n), False if pd.isna(u) else bool(u),
                                f if isinstance(f, str) else "")
                  for n, u, f in zip(h.n_out, h.ut, h.out_flags)]
            # annotate (iii): did the caller's sidecar log cover this request's time at all? (verdict unchanged)
            o_cov = acc[acc.direction == "outbound"].groupby("service").start_us.agg(["min", "max"])
            labs = []
            for (v, lab), cal, cst in zip(vl, p.caller[hit], p.c_start[hit]):
                if "(iii)" in lab:
                    if cal not in o_cov.index:
                        lab += "[caller sidecar has no outbound access-log line at all]"
                    elif not (o_cov.loc[cal, "min"] - JOIN_TOL_US <= cst <= o_cov.loc[cal, "max"] + JOIN_TOL_US):
                        lab += (f"[request outside the caller sidecar's logged span {_utc(o_cov.loc[cal, 'min'])}.."
                                f"{_utc(o_cov.loc[cal, 'max'])} UTC]")
                labs.append(lab)
            p.loc[hit, "v_r1"] = [v for v, _ in vl]
            p.loc[hit, "item4"] = labs
        if "sender" in spans.columns:  # diagnostic only: verdicts are attribution-off, as in T1a
            rej = attr.span_rejections(spans, smap)
            tbx["attribution_on_rejected"] = {k: int(v) for k, v in rej[rej != attr.ACCEPTED].value_counts().items()}
        else:
            tbx["attribution_on_rejected"] = {"no sender column": len(spans)}
        sh = (lambda f: sha256(f) if f.exists() else "")
        tbx.update({"access_log": has_log, "access_sha256": sh(acc_p), "access_lines": len(acc),
                    "stress_sha256": sh(path / "stress.json")})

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
    kind, swins = "", []
    if tb:
        kind = stress_kind(case)
        sp_ = path / "stress.json"
        stress = json.loads(sp_.read_text()) if sp_.exists() else None
        swins = stress_windows(stress, kind)
        tbx.update({"kind": kind, "stress_json": stress is not None})
        for w_ in swins:
            if w_["kind"] == "restart":  # restart actions are restart events (d), next to selectors (a)/(c)
                events.append({"service": w_["service"], "pod": "", "selector": "stress_json_action",
                               "t0_us": w_["from_us"], "t1_us": w_["to_us"] - WIN_US, "evidence": w_["source"]})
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

    if tb:
        tbx.update(trackb_case_stats(p, spans, j, start, dur, code, joined, has_log, kind, swins, retry_ids,
                                     cfg.routes, add))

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
    L = p[p.listed]  # again: the Track B block may have relabelled stress_cat after L was first taken
    Lc = L[["route", "tier", "s_us", "c_us", "s_code", "c_code", "r1_reason", "r1_detail", "r2_reason",
            "r2_detail", "v_r1", "v_r2", "s_start", "c_start", "s_end", "c_end", "server_span", "client_span",
            "traceID", "hyp_r1", "hyp_r2", "slack", "mechanism", "stress_cat", "env_flags", "env_attempts",
            "item4"]].copy()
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
            "joint_codes": ctab, "tb": tbx}


def md(df: pd.DataFrame) -> str:
    """A pipe table (no tabulate dependency)."""
    cols = [str(c) for c in df.columns]
    out = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    for r in df.itertuples(index=False):
        out.append("| " + " | ".join(str(v).replace("|", "/") for v in r) + " |")
    return "\n".join(out)


def rule3(n: int) -> str:
    return f"{3 / n:.2e}" if n else "undefined (n=0)"


def _top(c: Counter, n: int = 6) -> str:
    return "; ".join(f"{k}: {v}" for k, v in c.most_common(n)) if c else "none"


def trackb_rows(res: list[dict], missing: list[str]) -> tuple[list[dict], dict]:
    """Coverage rows (a)-(d) (counted in m), K20 and item 4 for the trackb set, and their aggregates."""
    tbr = [r for r in res if r["set"] == "trackb"]
    present = Counter(r["tb"].get("kind", "") for r in tbr)
    rows, agg = [], {"k20": Counter(), "k20_fail_rows": [], "amb": Counter(), "item4": Counter(),
                     "per_case": [], "has_log": [], "attr": Counter(), "k20_unjoined": 0,
                     "k20_unjoined_by": Counter(), "access_drops": Counter(), "k20_excluded": 0,
                     "k20_excluded_by": Counter()}
    for r in tbr:
        x = r["tb"]
        agg["k20"].update(x.get("k20", Counter()))
        agg["k20_fail_rows"] += [dict(f, case=r["case"]) for f in x.get("k20_fail_rows", [])]
        agg["amb"].update({(r["case"],) + k: v for k, v in x.get("amb", Counter()).items()})
        agg["attr"].update(x.get("attribution_on_rejected", {}))
        agg["k20_unjoined"] += x.get("k20_unjoined_nonok", 0)
        agg["k20_unjoined_by"].update({(r["case"],) + k: v for k, v in x.get("k20_unjoined_by", Counter()).items()})
        agg["k20_excluded"] += x.get("k20_excluded_nonok", 0)
        agg["k20_excluded_by"].update({(r["case"],) + k: v for k, v in x.get("k20_excluded_by", Counter()).items()})
        agg["access_drops"].update(x.get("access_drops", {}))
        if x.get("access_log"):
            agg["has_log"].append(r["case"])
        c = x.get("cat", {})
        agg["item4"].update(c.get("item4_all", Counter()))  # every listed pair, inside a window or not
        agg["per_case"].append({"case": r["case"], "kind": x.get("kind", ""), **{k: v for k, v in c.items()
                                if k not in ("category", "kind")}, "windows": x.get("windows", []),
                                "access_log": x.get("access_log", False), "stress_json": x.get("stress_json", False)})
    want = {CAT_A: ["proxy_timeout"], CAT_B: ["client_cancel"], CAT_C: ["retries", "retries_pertry"],
            CAT_D: ["restart"]}

    def case_note(c):
        extra = ""
        if c["kind"] == "proxy_timeout":
            extra = (f"; counter-example shape, server end > client end: {c['mech_server_ends_after_client']} of the "
                     f"mechanism pairs, {c['window_server_ends_after_client']} of the listed window pairs")
        if c["kind"] in ("retries", "retries_pertry"):
            extra = (f"; AMB_* requests (distinct client spans) on listed routes in window {c['amb_listed_in_window']} "
                     f"({c['amb_server_spans_listed_in_window']} server spans; requests with a hypothetical R1 "
                     f"{c['amb_listed_in_window_hyp_r1']}); matched listed pairs with access-log attempt count > 1 "
                     f"{c['n_attempts_gt1_listed']}; repeat-after-error {c['n_repeat_after_error_listed']}")
            if c["kind"] == "retries":
                extra += ("; NB an inbound-sidecar abort leaves no server span for the aborted attempt, so these "
                          "retries show only as the attempt count, not as matched-pair ambiguity")
        return (f"{c['case']}: window {c['window_us'] / 1e6:.0f} s [{'; '.join(w['source'] for w in c['windows'][:2])}"
                f"{' ...' if len(c['windows']) > 2 else ''}]; mechanism = {c['mech_desc']}; listed pairs in window "
                f"{c['n_window_listed']}, mechanism pairs listed {c['n_mech_listed']} (any route {c['n_mech_all']}); "
                f"verdicts on mechanism pairs: {_top(c['mech_verdicts'], 4)}; hypothetical violations among them: "
                f"{_top(c['mech_hyp_verdicts'], 4)}; item 4: {_top(c['item4_window'])}; AMB_* server spans in "
                f"window {c['amb_server_spans_in_window']}; non-OK codes in window: {_top(c['window_codes'], 4)}"
                f"{extra}{'' if c['access_log'] else '; NO access log'}{'' if c['stress_json'] else '; NO stress.json'}")

    for cat in STRESS_CATS:
        pcs = [c for c in agg["per_case"] if c["kind"] in want[cat]]
        v = sum(c["viol_window"] for c in pcs)
        miss = [k for k in want[cat] if not present.get(k)]
        basis = "mechanism pairs on listed routes in the window"
        if cat == CAT_C:
            # exposure for (c): AMB_* from retries_pertry; if none, the access-log attempt count (labelled)
            n_amb = sum(c["amb_listed_in_window"] for c in pcs if c["kind"] == "retries_pertry")
            n_att = sum(c["n_attempts_gt1_listed"] for c in pcs)
            if n_amb:
                n, basis = n_amb, ("AMB_REUSED_CTX / AMB_NON_1TO1 requests (distinct client spans) on listed routes, "
                                  "stress_retries_pertry")
            else:
                n, basis = n_att, ("access-log upstream_request_attempt_count > 1 on matched listed pairs "
                                   "(no AMB_* exposure from stress_retries_pertry)")
        else:
            n = sum(c["n_mech_listed"] for c in pcs)
        # judged / excused (review fix 4): n stays the pre-registered exposure; 3/n is also given on n_judged
        if cat == CAT_C:
            nj = sum(c["n_retried_judged"] for c in pcs)
        else:
            nj = sum(c["n_mech_judged"] for c in pcs)
        n_exc = (n - nj) if cat != CAT_C else ""
        inc = [m for m in missing if any(m.startswith(f"stress_{k}/") for k in want[cat]) and "export incomplete" in m]
        if not pcs:
            status = "untested: export incomplete (no istio-proxy-access.jsonl)" if inc else "untested: capture missing"
        elif n:
            status = "tested"
        else:
            status = f"absent: 0 on listed routes ({basis}; {sum(c['n_window_listed'] for c in pcs)} " \
                     "listed pairs in the window)"
        narrow = ""
        if cat == CAT_D and pcs:
            nn_ = sum(c["n_restart_narrow_listed"] for c in pcs)
            narrow = (f" || narrow count beside the pre-registered n (client start between restart action and ready + "
                      f"{NARROW_RESTART_US / 1e6:.0f} s): n={nn_}, judged {sum(c['n_restart_narrow_judged'] for c in pcs)}, "
                      f"3/n={rule3(nn_)}, violations {sum(c['viol_restart_narrow'] for c in pcs)}")
        jnote = (" || n_judged counts retried matched pairs that R1 or R2 evaluated; AMB_* requests are never judged"
                 if cat == CAT_C else "")
        note = f"exposure basis: {basis} || " + " || ".join(case_note(c) for c in pcs) + narrow + jnote + (
            f" || missing capture(s): {', '.join('stress_' + k for k in miss)}" if miss else "") + (
            f" || {'; '.join(inc)}" if inc else "")
        rows.append({"category": cat, "set": "trackb", "status": status, "n_listed_pairs": n,
                     "rule_of_three_95_upper": rule3(n) if status == "tested" else "",
                     "n_judged": nj, "n_excused": n_exc,
                     "rule_of_three_judged": rule3(nj) if nj else ("" if status != "tested" else "undefined (n_judged=0)"),
                     "violations": v, "counted_in_m": True, "note": note})
        if cat == CAT_C:  # each retries capture on its own row (not counted in m)
            for c in pcs:
                nn = c["amb_listed_in_window"] if c["kind"] == "retries_pertry" else c["n_attempts_gt1_listed"]
                b = ("AMB_* requests (distinct client spans) on listed routes in window" if c["kind"] == "retries_pertry"
                     else "matched listed pairs with access-log attempt count > 1 (aborted attempts have no server span)")
                rows.append({"category": f"(c) retries: {c['case']}", "set": "trackb",
                             "status": "tested" if nn else "absent", "n_listed_pairs": nn,
                             "rule_of_three_95_upper": rule3(nn) if nn else "", "violations": c["viol_window"],
                             "counted_in_m": False, "note": f"basis: {b}"})
    # K20 (item 6). A proxy route timeout (flag UT) generates 14 while the server span exists by
    # construction of capture (a); those are reported apart, mechanism named. The pass condition
    # holds for every other Envoy-generated code.
    def is_ut(cls: str) -> bool:
        return "UT" in cls.split(":", 1)[-1].split("/")[0].split(",")
    env = {k: v for k, v in agg["k20"].items() if k[0].startswith("envoy_")}
    ut = {k: v for k, v in env.items() if is_ut(k[0])}
    oth = {k: v for k, v in env.items() if not is_ut(k[0])}
    fail = sum(v for k, v in oth.items() if k[1] == "server_span")
    tot = sum(oth.values())
    ut_srv = sum(v for k, v in ut.items() if k[1] == "server_span")
    unj = agg["k20_unjoined"]
    if not agg["has_log"]:
        k20s = "untested: no access log in any case"
    elif fail:
        k20s = "FAIL"  # a found failure stands whatever else is unjoined
    elif unj:
        k20s = f"inconclusive ({unj} unjoined non-OK)"
    elif tot == 0:
        k20s = "PASS (vacuous: 0 non-UT Envoy-generated client codes)"
    else:
        k20s = "PASS"
    agg.update({"k20_status": k20s, "k20_fail": fail, "k20_envoy": tot, "k20_ut": sum(ut.values()),
                "k20_ut_server": ut_srv})
    agg["k20_fail_rows"] = [f for f in agg["k20_fail_rows"] if not is_ut(f["generated_by"])]
    byflag = Counter()
    for k, v in oth.items():
        byflag[(k[0], k[1], k[5])] += v
    rows.append({"category": "K20: Envoy-generated client codes (other than UT) only where there is no server span",
                 "set": "trackb", "status": k20s, "n_listed_pairs": "", "rule_of_three_95_upper": "",
                 "violations": fail, "counted_in_m": False,
                 "note": f"scope: non-OK client spans on a route listed in track-b.json; outside the scope (in-pod "
                         f"health Check, OTel Export, unlisted calls) {agg['k20_excluded']} non-OK client spans, by "
                         f"(case, service, method, code): {_top(agg['k20_excluded_by'], 8)}; "
                         f"cases with an access log: {agg['has_log'] or 'none'}; non-UT Envoy-generated non-OK client "
                         f"codes {tot}, with a server span {fail}; non-OK client spans with no joined outbound line "
                         f"{unj} (by case, service, method, code: {_top(agg['k20_unjoined_by'], 6)}); by (origin, "
                         f"server span, R2 reason/detail): {_top(byflag, 10)}. Reported; does not gate G2-T1"})
    utc = Counter()
    for k, v in ut.items():
        utc[(k[1], k[5], k[6])] += v
    rows.append({"category": "K20, UT lines (proxy route timeout: Envoy's 14 while the server continues; expected)",
                 "set": "trackb", "status": "reported apart", "n_listed_pairs": "", "rule_of_three_95_upper": "",
                 "violations": "", "counted_in_m": False,
                 "note": f"UT-generated client codes {sum(ut.values())}, with a server span {ut_srv}; by (server span, "
                         f"R2 reason/detail, window): {_top(utc, 8)}"})
    applied = Counter({k: v for k, v in agg["item4"].items() if k.startswith("excluded:")})
    as_viol = Counter({k: v for k, v in agg["item4"].items() if k.startswith("VIOLATION")})
    agg["item4_applied"], agg["item4_violation"] = applied, as_viol
    i4 = sum(applied.values())
    rows.append({"category": "pre-registered response, item 4 (client code 14 R1 contradictions)", "set": "trackb",
                 "status": "triggered" if i4 else "not triggered", "n_listed_pairs": i4,
                 "rule_of_three_95_upper": "", "violations": sum(as_viol.values()), "counted_in_m": False,
                 "note": f"applied: {_top(applied, 4)}; VIOLATION under item 4 (ii)/(iii): {_top(as_viol, 6)}"})
    return rows, agg


def route_drop_check(listed_tb: pd.DataFrame, routes, t1a: Path) -> list[dict]:
    """Pre-registration item 5: for each rule, the routes a VIOLATION removes, the listed routes left,
    and the share of the rule's development coverage left (dev pairs per route from T1a margins.csv:
    r1_applied for R1, listed_pairs for R2). Dropped if < 3 routes or < half the coverage remain."""
    mp = t1a / "margins.csv"
    have = mp.exists()
    dev = pd.read_csv(mp) if have else pd.DataFrame(columns=["set", "route"])
    dev = dev[(dev.set == "dev") & (dev.route != "ALL_LISTED") & dev.route.str.contains(">", na=False)]
    out = []
    for rule, col, cov in (("R1", "v_r1", "r1_applied"), ("R2", "v_r2", "listed_pairs")):
        on = {f"{k[0]}>{k[1]}/{k[2]}" for k, r in routes.items() if getattr(r, rule.lower())}
        bad = set(listed_tb.route[listed_tb[col] == "VIOLATION"]) if len(listed_tb) else set()
        left = on - bad
        tot = float(dev[dev.route.isin(on)][cov].sum()) if len(dev) else float("nan")
        kept = float(dev[dev.route.isin(left)][cov].sum()) if len(dev) else float("nan")
        share = kept / tot if tot else float("nan")
        unf = listed_tb[listed_tb[col].astype(str).str.startswith("UNFROZEN")] if len(listed_tb) else listed_tb
        dropped = bool(bad) and (len(left) < 3 or (share == share and share < 0.5))
        if bad and not have and len(left) >= 3:
            dropped = "unknown: T1a margins.csv missing, dev coverage not computable"
        out.append({"rule": rule, "routes_listed": len(on), "routes_removed": ", ".join(sorted(bad)) or "none",
                    "routes_left": len(left),
                    "dev_coverage_left": (round(share, 4) if share == share else
                                          ("n/a: T1a margins.csv missing" if not have else "n/a")),
                    "dropped": dropped,
                    # an unfrozen exclusion is a protocol breach in itself (G2 fails); flagged here, not removed
                    "unfrozen_pairs": len(unf),
                    "unfrozen_routes": ", ".join(sorted(set(unf.route))) if len(unf) else "none"})
    return out


def _utc(us) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(us / 1e6)) if us else ""


def read_t1a(t1a: Path, expect_report_sha256: str = "") -> dict | None:
    """T1a's verdict and coverage, as written by this script's T1a run (never recomputed here). With
    ``expect_report_sha256``, a T1a report.md with another sha256 (a stale --t1a) is refused."""
    rp, cp = t1a / "report.md", t1a / "coverage.csv"
    if not (rp.exists() and cp.exists()):
        return None
    if expect_report_sha256 and sha256(rp) != expect_report_sha256:
        raise SystemExit(f"{rp} sha256 {sha256(rp)} != expected {expect_report_sha256}: stale or wrong --t1a")
    m = re.search(r"\*\*G2-T1a: (PASS|FAIL) \((\d+) of (\d+) categories tested\)\*\*", rp.read_text())
    cov = pd.read_csv(cp, keep_default_na=False)
    return {"line": m.group(0) if m else "(verdict line not found)", "passed": bool(m) and m.group(1) == "PASS",
            "k": int(m.group(2)) if m else 0, "m": int(m.group(3)) if m else 0, "coverage": cov,
            "report_sha256": sha256(rp), "coverage_sha256": sha256(cp)}


T1A_ROWS = {  # T1a coverage.csv rows read for each T1b category (fix 6)
    CAT_A: ["timeouts and cancellations (code 1/4 on a matched pair)", "client code 14 on a matched pair (T1b (a) shape)"],
    CAT_B: ["timeouts and cancellations (code 1/4 on a matched pair)"],
    CAT_C: ["retries"],
    CAT_D: ["first calls after a restart"],
}
T1A_D_NOTE = ("not counted toward (d): (d) is pre-registered as the T1b capture of a callee restart under load "
              "(decisions log, G2 item 1(d)); T1a's dev windows are startup-banner windows in the RE2-OB logs, "
              "not a restart under load, and the T1a verdict counts them under its own category")


def t1a_text(t1a: dict | None, cat: str) -> str:
    if t1a is None:
        return "T1a outputs not found"
    c = t1a["coverage"]
    parts = []
    for name in T1A_ROWS[cat]:
        x = c[c.category == name]
        parts += [f"{name} — {s_}: {st} n={n}" for s_, st, n in zip(x.set, x.status, x.n_listed_pairs)]
    txt = "; ".join(parts) or "no matching T1a row"
    if cat == CAT_D:
        txt += f". {T1A_D_NOTE}"
    return txt


def g2_t1_line(t1a: dict | None, tb_cov: pd.DataFrame, tb_pass: bool, k20: str, k20_fail: int, item4: int,
               k20_ut: int = 0, k20_unjoined: int = 0, cases_note: str = "") -> tuple[str, pd.DataFrame]:
    """G2-T1 over T1a + T1b (pre-registration item 6): m = (a)-(d) + R2 non-OK pairs; plain PASS only
    if (a)-(d) all have exposure (from T1b) and neither stage has a violation or an unfrozen exclusion.
    K20 is reported in the line but does not gate it."""
    rows = []
    for cat in STRESS_CATS:
        r = tb_cov[(tb_cov.set == "trackb") & (tb_cov.category == cat)].iloc[0]
        nj = f"; n_judged={r.n_judged}" if "n_judged" in r and r.n_judged != "" else ""
        rows.append({"category": cat, "T1a": t1a_text(t1a, cat),
                     "T1b": f"{r.status}; n={r.n_listed_pairs}{nj}; violations={r.violations}",
                     "tested": r.status == "tested"})
    r2 = "R2 non-OK pairs / Envoy (K20)"
    a_t = False
    a_txt = "T1a outputs not found"
    if t1a is not None:
        c = t1a["coverage"]
        x = c[(c.category == r2) & (c.status == "tested")]
        a_t = len(x) > 0
        a_txt = "; ".join(f"{s}: {st} n={n}" for s, st, n in zip(c[c.category == r2].set, c[c.category == r2].status,
                                                                  c[c.category == r2].n_listed_pairs))
    b = tb_cov[(tb_cov.set == "trackb") & (tb_cov.category == r2)]
    b_t = bool(len(b)) and b.iloc[0].status == "tested"
    rows.append({"category": "R2 non-OK pairs", "T1a": a_txt,
                 "T1b": f"{b.iloc[0].status}; n={b.iloc[0].n_listed_pairs}" if len(b) else "n/a", "tested": a_t or b_t})
    tab = pd.DataFrame(rows)
    k, m = int(tab.tested.sum()), len(tab)
    if t1a is None:
        return "**G2-T1 (T1a + T1b): not computed (T1a outputs not found; pass --t1a)**", tab
    passed = t1a["passed"] and tb_pass
    plain = passed and all(tab.tested[:4])
    word = "PASS" if passed else "FAIL"
    extra = [f"K20 (reported, not gating) {k20}" + (f" ({k20_fail} non-UT Envoy-generated client codes with a server "
                                                    "span)" if k20_fail else "")
             + f"; unjoined non-OK client spans {k20_unjoined}"
             + (f"; UT reported apart: {k20_ut} codes" if k20_ut else "")]
    if item4:
        extra.append(f"pre-registered response item 4 applied to {item4} R1 pair(s): table amendment pending")
    if cases_note:
        extra.append(cases_note)
    return (f"**G2-T1 (T1a + T1b): {word}{'' if plain else f' ({k} of {m} categories tested)'}; "
            + "; ".join(extra) + "**"), tab


def write_trackb_report(a, cfg, lock, commit, dirty, runtime, res, missing, listed, cand, cand_mode, margins, windows,
                        coverage, joint, viol, unfrozen, all_viol, all_unfrozen, agg) -> int:
    out = a.out
    Ltb = listed.get("trackb", pd.DataFrame())
    # ---- per-capture windows and K20 / AMB tables
    wrows = [{"case": c["case"], "kind": c["kind"], "category": CATEGORY_OF.get(c["kind"], "clean"),
              "service": w.get("service", ""), "event": w.get("event", ""), "from_utc": _utc(w["from_us"]),
              "to_utc": _utc(w["to_us"]), "seconds": round((w["to_us"] - w["from_us"]) / 1e6, 1),
              "from_us": w["from_us"], "to_us": w["to_us"], "source": w["source"]}
             for c in agg["per_case"] for w in c["windows"]]
    sw = pd.DataFrame(wrows, columns=["case", "kind", "category", "service", "event", "from_utc", "to_utc", "seconds",
                                      "from_us", "to_us", "source"])
    sw.to_csv(out / "stress_windows.csv", index=False)
    k20 = pd.DataFrame([{"generated_by": k[0], "server_span": k[1], "client_service": k[2], "method": k[3],
                         "client_code": k[4], "r2": k[5], "window": k[6], "client_spans": v}
                        for k, v in agg["k20"].most_common()],
                       columns=["generated_by", "server_span", "client_service", "method", "client_code", "r2",
                                "window", "client_spans"])
    k20.to_csv(out / "k20.csv", index=False)
    pd.DataFrame(agg["k20_fail_rows"]).to_csv(out / "k20_fail_rows.csv", index=False)
    amb = pd.DataFrame([{"case": k[0], "reason": k[1], "route": k[2], "hyp_r1": k[3], "retry_evidence": k[4],
                         "server_spans": v} for k, v in sorted(agg["amb"].items())],
                       columns=["case", "reason", "route", "hyp_r1", "retry_evidence", "server_spans"])
    amb.to_csv(out / "amb.csv", index=False)
    drop = pd.DataFrame(route_drop_check(Ltb, cfg.routes, a.t1a))
    drop.to_csv(out / "route_drop_check.csv", index=False)

    cats4 = coverage[(coverage.set == "trackb") & coverage.category.isin(STRESS_CATS)]
    k_tb = int((cats4.status == "tested").sum())
    tb_pass = all_viol == 0 and all_unfrozen == 0
    plain_tb = tb_pass and k_tb == 4
    tb_line = f"**G2-T1b: {'PASS' if tb_pass else 'FAIL'}{'' if plain_tb else f' ({k_tb} of 4 categories tested)'}**"
    item4_n = sum(agg["item4_applied"].values())
    t1a = read_t1a(a.t1a, a.t1a_report_sha256)
    notes = []
    if missing:
        notes.append("cases missing or untested: " + ", ".join(missing))
    if [c for c in a.trackb_cases.split(",") if c] != list(TRACKB_CASES):
        notes.append("non-default case list: " + a.trackb_cases)
    g2_line, g2_tab = g2_t1_line(t1a, coverage, tb_pass, agg["k20_status"], agg["k20_fail"], item4_n,
                                 agg["k20_ut"], agg["k20_unjoined"], "; ".join(notes))

    L = []
    w = L.append
    w("# G2-T1b: counter-example hunt on Track B, and the G2-T1 verdict (T1a + T1b)\n")
    w(f"Run {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}; code commit `{commit}`"
      f"{' (worktree has uncommitted files: ' + ', '.join(x[3:] for x in dirty) + ')' if dirty else ''}; "
      f"table `config/provrca/track-b.json` sha256 `{cfg.sha256}` = `track-b.lock`; ε = {cfg.epsilon_us} µs; "
      f"sender map `config/provrca/trackb_sender_map.json` sha256 `{sha256(SENDER_MAP)[:12]}…`. Runtime "
      f"{runtime / 60:.1f} min on {a.workers} workers. Protocol: `probes/protocol_for_review.md` as amended by "
      "`probes/senior_review.md` and the decisions-log entries of 29 Nov (G2 counter-example hunt; Track B parity "
      "decisions). Table and ε unchanged; the exclusion list is the frozen one, plus item 4's pre-registered "
      "response.\n")
    w("## Pre-checks\n")
    w(f"- `track-b.json` sha256 = `track-b.lock`: yes (`{lock[:12]}…`); the run refuses any other table.")
    w(f"- Cases ({a.trackb_root}): " + ", ".join(f"`{r['case']}`" for r in res)
      + (f". **Missing: {', '.join(missing)}** (their categories are untested)." if missing else "."))
    w("- Access log (`istio-proxy-access.jsonl`) present: " + (", ".join(agg["has_log"]) or "**none**")
      + ". stress.json present: " + (", ".join(c["case"] for c in agg["per_case"] if c["stress_json"]) or "none") + ".")
    for r in res:
        jn = r["tb"].get("join")
        if jn and r["tb"].get("access_log"):
            w(f"- Access-log join, `{r['case']}`: of {jn['client_rpc_spans']} client RPC spans, "
              f"{jn['with_outbound_line']} joined an outbound line in their own sidecar and {jn['with_inbound_line']} "
              f"an inbound line in the callee's; {jn['lines_outside_time_tolerance']} lines matched by traceparent "
              "fell outside the time tolerance and were not used.")
            gaps = [c for c in r["tb"].get("access_coverage", []) if c["starts_late_s"] > 60 or c["ends_early_s"] > 60]
            if gaps:
                w(f"  - **Access-log coverage gap in `{r['case']}`** (sidecar stream starts > 60 s after the first span "
                  "or ends > 60 s before the last; cause not verified, possibly log rotation before export): " + "; ".join(
                      f"{c['workload']} {c['direction']} {c['first_utc']}..{c['last_utc']} UTC (late {c['starts_late_s']} s, "
                      f"early {c['ends_early_s']} s)" for c in gaps)
                  + ". Item 4 (iii) and K20 'unjoined' counts inside a gap reflect the missing log, not a join "
                  "fault; the verdict rule is unchanged (the label names the gap).")
    if agg["access_drops"]:
        d_ = agg["access_drops"]
        w(f"- Access-log lines not joinable, all cases: {d_.get('no_traceparent', 0)} without a traceparent, "
          f"{d_.get('direction_unknown', 0)} with direction `unknown` (no upstream cluster, e.g. NR or an early DC), "
          f"of {d_.get('access_lines', 0)} access lines.")
    w("- Verdicts with attribution **off**, as T1a judged. Attribution-on diagnostic with the sender map "
      f"(rejected spans by detail): {dict(agg['attr']) or 'none'}.\n")
    w("## Stress windows\n")
    w("A matched pair is in the window when its client span starts inside it (restart: and its callee is the "
      "restarted service). Full table in `stress_windows.csv`.\n")
    w(md(sw.drop(columns=["from_us", "to_us"])) if len(sw) else "No stressed window (no stress capture present).")
    w("")
    w("## Coverage (category × set)\n")
    w("n = matched pairs on listed routes that show the category's mechanism inside the stressed window; 3/n = "
      "rule-of-three 95% upper bound on the violation rate (nominal: it assumes independent pairs, and pairs cluster by "
      "trace and burst). n is the pre-registered exposure and sets the status; "
      "`n_judged` counts those pairs that R1 or R2 actually evaluated (compatible or contradicted), `n_excused` the "
      "rest (a frozen exclusion or item 4 (i)), and `rule_of_three_judged` is 3/n_judged, the bound the rules "
      "actually earn. (c): n counts requests (distinct client spans), not attempts; its n_judged counts retried "
      "matched pairs the rules evaluated. (d): the note gives a narrow count beside n (restart action to ready + 5 s). "
      "`violations` counts every listed pair in the window. Rows not counted in m describe the whole captures "
      "(T1a's selectors).\n")
    w(md(coverage.drop(columns=["counted_in_m"])))
    w("")
    w("## Violations\n")
    if all_viol == 0 and all_unfrozen == 0:
        w(f"**None.** 0 R1/R2 contradictions on {len(Ltb)} matched pairs on listed routes outside item 4's "
          "pre-registered response; every hypothetical violation matched a frozen exclusion. Zero violations means "
          "no counter-example was found, nothing more.\n")
    else:
        w(f"**{all_viol} VIOLATION pairs, {all_unfrozen} under an exclusion not on the frozen list.** Each "
          "VIOLATION removes its route (pre-registration items 3-5); no exclusion is written for it. Rows in "
          "`candidates*.csv`.\n")
        if len(viol):
            w(md(viol[["case", "category", "route", "s_us", "c_us", "s_code", "c_code", "r1_reason", "r2_reason",
                       "v_r1", "v_r2"]].head(50)))
        if len(unfrozen):
            w(md(unfrozen.head(50)))
        w("")
    w("**Route removal check (item 5).** A rule is dropped, not trimmed, if removals leave it fewer than 3 listed "
      "routes or less than half its development coverage (dev pairs per route from T1a `margins.csv`).\n")
    w(md(drop))
    w("")
    w("## Pre-registered response, item 4\n")
    w("For an R1 contradiction whose client code is 14, the caller's outbound access-log line for that request is "
      "joined by trace id + the client span's id (`traceparent`) and a start time within "
      f"±{JOIN_TOL_US / 1e6:.0f} s of the client span. Exactly as the decisions log's item 4 reads:\n")
    w("- (i) the joined line carries flag `UT` → exclusion `proxy_timeout`;")
    w("- (ii) a joined line with any other flag (e.g. a reset during a restart) → **VIOLATION**, never narrowed;")
    w("- (iii) no joined line, in a capture that has an access log → **join failure, reported as a VIOLATION**;")
    w("- (iv) only where the capture has **no access-log artefact at all** (the proxy marker unavailable for the "
      "whole capture, as in the T1a sets): item 4's second branch, client code 14 added to R1's client-generated "
      "set, disclosed as narrowing R1's reach.\n")
    w("An applied response, (i) or (iv), must be recorded in the decisions log with the amended table and its new "
      "lock hash. **Amended 29 Nov 2026 (decisions log; lock `afeef5f4…`):** branch (iv) in both tables, an R1-only "
      "field `r1_client_generated_extra` {14: proxy_timeout_possible}; with it in the table R1 abstains on every "
      "client code 14, so item 4 no longer fires. **Reach caveat:** an F3 forgery inflates the server span and leaves "
      "the client's code as the honest client recorded it; where that code is 14, R1 is now blind to F3 on that pair "
      "(0 such matched pairs on dev; counted per test set at G3).\n")
    if sum(agg["item4"].values()):
        w(md(pd.DataFrame([{"item 4 outcome": k, "pairs": v} for k, v in agg["item4"].most_common()])))
    else:
        w("Not triggered: no R1 contradiction with client code 14.")
    w("")
    w("## K20 (Envoy)\n")
    w("Pass condition (item 6): Envoy-generated codes appear only where there is no server span. Each in-scope "
      "non-OK client RPC span is joined to the access log: its code is Envoy-generated when the caller's outbound line, or "
      "the callee sidecar's last inbound line, is a local reply (`response_code_details` other than `via_upstream`, "
      "and not a downstream-initiated end) carrying a code. A server span exists when a span of another service has "
      "the client span as parent. **UT lines are reported apart:** a proxy route timeout generates 14 while the "
      "server continues, so capture (a) breaks the condition by construction (mechanism: proxy route timeout). The "
      "pass condition is kept for every other Envoy-generated code. Full table in `k20.csv`; non-UT failing spans in "
      f"`k20_fail_rows.csv`.\n\n**K20 (non-UT Envoy codes): {agg['k20_status']}** ({agg['k20_envoy']} codes; "
      f"{agg['k20_fail']} with a server span). **UT (proxy route timeout), reported apart:** {agg['k20_ut']} codes, "
      f"{agg['k20_ut_server']} with a server span. Non-OK client spans with no joined outbound line: "
      f"{agg['k20_unjoined']}; K20 is PASS only if this is 0, otherwise inconclusive (an unjoined code could be "
      "Envoy's). **Scope** (decisions log, fixed before any stress data): non-OK client spans on a route listed in "
      "`track-b.json` (ob service-to-service calls through the sidecars); the same scope applies to the unjoined "
      f"count. Outside it (in-pod health Check, OTel Export, unlisted calls): {agg['k20_excluded']} non-OK client "
      f"spans, by (case, service, method, code): {_top(agg['k20_excluded_by'], 8)}. "
      "**K20 is reported beside the G2-T1 verdict; it does not gate it.**\n")
    if len(k20):
        w(md(k20.head(40)))
    w("")
    w("## Retries: AMB_* server spans\n")
    w("Retried attempts that both reach the application share one client span, so the matcher marks them "
      "`AMB_REUSED_CTX` / `AMB_NON_1TO1` (a frozen exclusion) and the rules never judge them. Hypothetical R1 "
      "(server longer than the shared client span) with the access log's retry evidence (outbound attempt count > 1 "
      "or several inbound lines). Full table in `amb.csv`.\n")
    w(md(amb) if len(amb) else "No AMB_* server span.")
    w("")
    w("## R1 margins\n")
    w("Slack = client − server duration (µs) over R1-applied pairs. Full table in `margins.csv`. Track B durations "
      "are `(end_ns − start_ns) // 1000` (rcaeval-convert), a floor of a native difference, so the near-tie band is "
      "±1 µs. Server clock per route as in T1a (Python `time_ns()` wall clock on emailservice and "
      "recommendationservice).\n")
    if len(margins):
        w(md(margins[["set", "route", "server_clock", "r1_applied", "min_slack_us", "q0.001", "n_le_0", "n_eq_0",
                      "n_le_1000", "n_near_tie", "share_lt_1ms", "share_lt_10ms", "server_starts_first",
                      "server_ends_after"]]))
    w("")
    w("## Restart windows\n")
    w(md(windows.drop(columns=["evidence"])) if len(windows) and "evidence" in windows else "No restart event found.")
    w("")
    w("## Joint codes on matched pairs (client / server)\n")
    w(md(joint) if len(joint) else "none")
    w("")
    w("## Candidates\n")
    w(f"`candidates.csv`: {cand_mode}.\n")
    w("## Verdict\n")
    w(f"T1b categories counted in m: {', '.join(STRESS_CATS)}. Tested (n > 0): "
      f"{', '.join(cats4.category[cats4.status == 'tested']) or 'none'}.\n")
    w(tb_line + "\n")
    w("### G2-T1 (T1a + T1b)\n")
    if t1a is not None:
        w(f"T1a, read from `{a.t1a}` (report sha256 `{t1a['report_sha256'][:12]}…`): {t1a['line']}\n")
    w(md(g2_tab))
    w("\nPlain PASS needs (a)-(d) all exposed in T1b and no violation in either stage (item 6). Health checks and "
      "slow HTTP bodies are not applicable by construction (item 2). K20 and item 4 are stated in the line; K20 does "
      "not gate it.\n")
    w(g2_line)
    (out / "report.md").write_text("\n".join(L) + "\n")
    print(tb_line)
    print(g2_line, f"runtime {runtime:.0f}s")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--sets", default="dev,dev-rebuilt,re3-tt")
    ap.add_argument("--limit", type=int, default=0, help="smoke test only: first N cases per set")
    ap.add_argument("--trackb-root", type=Path, default=TRACKB_ROOT,
                    help="set trackb: directory holding <capture>/<n>/ (the worker's trackb/out/cases/trackb-ob)")
    ap.add_argument("--trackb-cases", default=",".join(TRACKB_CASES),
                    help="set trackb: comma-separated <capture>/<n> (default: the T1b cases)")
    ap.add_argument("--t1a", type=Path, default=T1A_DIR, help="set trackb: the T1a output directory, for G2-T1")
    ap.add_argument("--t1a-report-sha256", default="",
                    help="set trackb: refuse a T1a report.md with another sha256 (guards a stale --t1a)")
    a = ap.parse_args()
    t0 = time.time()
    a.out.mkdir(parents=True, exist_ok=True)

    # ---- pre-checks
    sets = a.sets.split(",")
    tb_run = "trackb" in sets
    if tb_run and sets != ["trackb"]:
        raise SystemExit("run --sets trackb on its own (T1b); T1a's outputs are read with --t1a")
    set0 = "trackb" if tb_run else "dev"
    cfg = load_table(set0)  # refuses a table whose sha256 differs from its lock
    table_p, lock_p = table_for(set0)
    lock = lock_sha(lock_p)
    missing = []
    if tb_run:
        want_cases = [c for c in a.trackb_cases.split(",") if c]
        has_tr = lambda c: (a.trackb_root / c / "traces.csv").exists()  # noqa: E731
        has_acc = lambda c: (a.trackb_root / c / ACCESS_LOG).exists()  # noqa: E731
        found = [a.trackb_root / c for c in want_cases if has_tr(c) and has_acc(c)]
        # export_case.sh always writes the access log: its absence is an incomplete export (case untested)
        missing = [c + (" (capture missing)" if not has_tr(c) else
                        f" (export incomplete: no {ACCESS_LOG}; case untested)")
                   for c in want_cases if not (has_tr(c) and has_acc(c))]
        jobs = [("trackb", str(p)) for p in found]
        print("trackb cases:", [str(p) for p in found], "missing:", missing, flush=True)
    else:
        jobs = [(s, str(p)) for s in sets for p in (case_dirs(s)[:a.limit] if a.limit else case_dirs(s))]
    counts = Counter(s for s, _ in jobs)
    print("cases per set:", dict(counts), flush=True)
    if not jobs:
        raise SystemExit("no cases found")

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
    tb_cols = ["stress_cat", "env_flags", "env_attempts", "item4"] if tb_run else []
    for c in tb_cols:
        if c not in cand:
            cand[c] = ""
    cand = cand[cols + tb_cols]
    if len(cand) > 1000:
        shape = ["set", "category", "route", "listed", "tier", "s_code", "c_code", "r1_reason", "r1_detail",
                 "r2_reason", "r2_detail", "mechanism", "v_r1", "v_r2", "verdict"] + (
                 ["stress_cat", "env_flags", "item4"] if tb_run else [])
        cc = cand.fillna({"s_code": -1, "c_code": -1}).groupby(shape, dropna=False).size().rename("n").reset_index()
        cc.to_csv(a.out / "candidates.csv", index=False)
        # every violation / unfrozen / near-tie row individually as well
        keep = cand[cand.verdict.str.startswith(("VIOLATION", "UNFROZEN")) | (cand.category == "listed_near_tie")
                    | (cand.item4.fillna("").astype(str) != "" if tb_run else False)]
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

        row("baseline: all clean matched pairs on listed routes" if s != "trackb" else
            "all matched pairs on listed routes, all Track B captures (stress windows included)",
            live_status(base_n), base_n,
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
            f"(server non-OK, client OK); "
            + ("Envoy: see the K20 row (access-log join)" if s == "trackb" else
               f"Envoy log lines={agg[s]['envoy']} (log join "
               f"{'possible' if agg[s]['envoy'] else 'impossible: no istio-proxy lines'})")
            + f"; client non-OK spans: {k20}", v)
    tb_agg = {}
    if tb_run:
        # T1a's whole-capture rows stay as description; T1b's m is the four pre-registered categories
        for c in cov:
            c["counted_in_m"] = False
        extra, tb_agg = trackb_rows(res, missing)
        cov += extra
    coverage = pd.DataFrame(cov)
    for c in ("n_judged", "n_excused", "rule_of_three_judged"):
        if c in coverage:
            coverage[c] = coverage[c].astype(object).where(coverage[c].notna(), "")

    def cell(r):
        if not r.counted_in_m:
            return ""
        if r.violations:
            return "FAIL"
        return "PASS" if r.status == "tested" else "untested"

    coverage["verdict"] = coverage.apply(cell, axis=1)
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
                       "logs_sha256": r["logs_sha256"], "spans": r["spans"], "pairs": r["pairs"],
                       **({k: r["tb"].get(k) for k in ("kind", "access_sha256", "access_lines", "stress_sha256")}
                          if r["set"] == "trackb" else {})} for r in res]}
    if tb_run:
        env.update({"table": str(table_p.relative_to(REPO)), "lock": str(lock_p.relative_to(REPO)),
                    "sender_map": str(SENDER_MAP.relative_to(REPO)), "sender_map_sha256": sha256(SENDER_MAP),
                    "attribution": "off for verdicts (as T1a); on as a diagnostic only",
                    "trackb_root": str(a.trackb_root), "trackb_cases_requested": a.trackb_cases.split(","),
                    "trackb_cases_missing": missing, "t1a_dir": str(a.t1a),
                    "t1a_report_sha256": sha256(a.t1a / "report.md") if (a.t1a / "report.md").exists() else "missing",
                    "t1a_coverage_sha256": (sha256(a.t1a / "coverage.csv") if (a.t1a / "coverage.csv").exists()
                                            else "missing"),
                    "t1a_report_sha256_expected": a.t1a_report_sha256 or "not given",
                    "narrow_restart_after_ready_us": NARROW_RESTART_US, "join_tolerance_us": JOIN_TOL_US,
                    "restart_window_after_ready_us": WIN_US})
        env.pop("hash_precheck")
    (a.out / "run.env.json").write_text(json.dumps(env, indent=1))
    if tb_run:
        return write_trackb_report(a, cfg, lock, commit, dirty, runtime, res, missing, listed, cand, cand_mode,
                                   margins, windows, coverage, joint, viol, unfrozen, all_viol, all_unfrozen, tb_agg)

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
