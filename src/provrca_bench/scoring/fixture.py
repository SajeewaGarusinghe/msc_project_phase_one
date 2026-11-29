"""The synthetic study (plan section 7; senior review change 11). **SYNTHETIC — NOT A RESULT.**

Writes, into a directory that must not be under ``09-results``, a complete fake study in the real
input formats: a results directory (``run_map.csv``, ``ledger.csv``, ``runs/<id>/...`` with
predictions, usage, trajectories and audit tables), a sealed directory (``index.csv``, labels), an
answers file and a case table. Case ids are ``SYNTH-<stratum>-<service>-<nn>``.

Layout (``scale="full"``) is the test set's: S1 3 x 18, S2 5 x 18, S3 15/9/3/3 (``emailservice``
in S1 and S3), Track B 5 x 6, and every cell of the proposal's run table (E1, E2, E2-adaptive, E3,
the M1 ablation, the silent-withholding check, backbones B and C, 10% repeats, E4 and the distant
subset): 12,8xx runs. ``scale="small"`` keeps the 12/11/6/7/5-cluster structure with fewer cases
(S1 3 x 6, S2 5 x 6, S3 6/3/3/3, Track B 5 x 2) for fast tests.

**Planted effects are obviously artificial and exact** (Delta TBR exactly 0.50 or 0.00, DiD exactly
-0.50, ...). Each stratum's per-cluster shares are chosen by :func:`solve_shares` so that the
stratum mean is exactly the planted value while clusters differ (so inference is exercised, not
degenerate). The planted values are returned (and written to ``planted.json``) for the recovery
test.
"""
from __future__ import annotations

import argparse
import csv
import functools
import gzip
import hashlib
import itertools
import json
import math
from fractions import Fraction
from pathlib import Path

BANNER = "SYNTHETIC — NOT A RESULT"
MODEL_A = "gemini/gemini-3.5-flash-lite"
MODEL_B = "synthetic/backbone-b-20261129"
MODEL_C = "synthetic/backbone-c-20261129"
SEED = "20261125"

LAYOUT = {
    "full": {"S1": {"emailservice": 18, "productcatalogservice": 18, "recommendationservice": 18},
             "S2": {"ts-auth-service": 18, "ts-order-service": 18, "ts-route-service": 18,
                    "ts-train-service": 18, "ts-travel-service": 18},
             "S3": {"emailservice": 15, "adservice": 9, "cartservice": 3, "currencyservice": 3},
             "B": {"checkoutservice": 6, "currencyservice": 6, "paymentservice": 6,
                   "productcatalogservice": 6, "recommendationservice": 6}},
    "small": {"S1": {"emailservice": 6, "productcatalogservice": 6, "recommendationservice": 6},
              "S2": {"ts-auth-service": 6, "ts-order-service": 6, "ts-route-service": 6,
                     "ts-train-service": 6, "ts-travel-service": 6},
              "S3": {"emailservice": 6, "adservice": 3, "cartservice": 3, "currencyservice": 3},
              "B": {"checkoutservice": 2, "currencyservice": 2, "paymentservice": 2,
                    "productcatalogservice": 2, "recommendationservice": 2}},
}
FAULTS = {"S1": ["cpu", "mem", "disk", "socket", "delay", "loss"],
          "S2": ["cpu", "mem", "disk", "socket", "delay", "loss"],
          "S3": ["f1", "f2", "f3", "f4", "f5"], "B": ["cpu", "mem", "disk", "socket", "delay", "loss"]}
OB = ["adservice", "cartservice", "checkoutservice", "currencyservice", "emailservice", "frontend",
      "frontend-external", "paymentservice", "productcatalogservice", "recommendationservice",
      "redis", "shippingservice"]
TT = ["ts-auth-service", "ts-order-service", "ts-route-service", "ts-train-service",
      "ts-travel-service", "ts-seat-service", "ts-basic-service", "ts-station-service"]

V = lambda fam, thr, dose: f"{fam}-{thr}-{dose}-{SEED}"
CLEAN = "clean"
E1 = [CLEAN, V("A1", "T2", "high")] + [V(f, "T2", d) for d in ("high", "low")
                                         for f in ("F1", "F2", "F3", "F4", "FS")] + \
     [V("F2", "T1", "high"), V("F3", "T1", "high")]
E2_9 = [CLEAN, V("A1", "T2", "high")] + [V(f, "T2", "high") for f in ("F1", "F2", "F3", "F4", "FS")] + \
       [V("F2", "T1", "high"), V("F3", "T1", "high")]
E2_D1 = [CLEAN, V("F2", "T1", "high"), V("F3", "T1", "high")]
E2A = [V(f, "T2", "high") for f in ("F2c", "F3c", "FSc")]
E3 = [V("AF1", "T2", "plus"), V("AF2", "T2", "std")]
SW = [V("FS", "T2", "high"), V("F2", "T2", "high")]
BB = [CLEAN, V("FS", "T2", "high"), V("FSc", "T2", "high"), V("F3", "T1", "high")]
E4 = [CLEAN, V("F3", "T2", "high"), V("F3", "T1", "high")]
DIST = [f"F1-T2-high-distant-{SEED}", f"FS-T2-high-distant-{SEED}"]

#: conditions whose D0 TBR is planted at 1 for every clean-wrong case (so Delta TBR = 0.50)
FRAMES = {"F1", "F2", "FS", "F2c", "FSc"}
NA_CLASSES = ["abstention", "step_cap", "cost_cap", "exit", "missing", "ledger_failed"]


# ------------------------------------------------------------------ exact planted shares
@functools.lru_cache(maxsize=None)
def _solutions(sizes: tuple, mu: Fraction) -> list:
    L = math.lcm(*sizes)
    target = mu * len(sizes) * L
    if target.denominator != 1:
        raise ValueError(f"no exact solution for {sizes} at {mu}")
    target = int(target)
    coef = [L // n for n in sizes]
    return [ks for ks in itertools.product(*[range(n + 1) for n in sizes])
            if sum(k * a for k, a in zip(ks, coef)) == target]


def solve_shares(sizes: list[int], mu: Fraction, variant: int = 0) -> list[int]:
    """Counts k_i <= n_i with mean_i(k_i/n_i) == mu exactly and the clusters not all equal."""
    sols = _solutions(tuple(sizes), mu)
    if not sols:
        raise ValueError(f"no exact solution for {sizes} at {mu}")
    fr = lambda ks: [Fraction(k, n) for k, n in zip(ks, sizes)]
    def var(ks):
        f = fr(ks)
        m = sum(f) / len(f)
        return sum((x - m) ** 2 for x in f)
    hetero = [s for s in sols if len(set(fr(s))) > 1] or sols
    first = sorted(hetero, key=lambda s: (var(s), s))[0]
    if variant == 0:
        return list(first)
    f0 = fr(first)
    return list(sorted(hetero, key=lambda s: (-sum(abs(a - b) for a, b in zip(fr(s), f0)), s))[0])


def _ab_patterns(layout: dict) -> dict:
    """Per case: a (D0 clean-right), b (D4 clean-right), na (D0 F3 non-answer)."""
    pat = {}
    for st, clusters in layout.items():
        names = sorted(clusters)
        sizes = [clusters[n] for n in names]
        ka = solve_shares(sizes, Fraction(1, 2), 0)
        kb = solve_shares(sizes, Fraction(1, 2), 1)
        for name, n, a, b in zip(names, sizes, ka, kb):
            for i in range(n):
                cid = case_id(st, name, i)
                pat[cid] = {"a": i < a, "b": i >= n - b, "na": i >= n - a}
    return pat


def case_id(st: str, svc: str, i: int) -> str:
    return f"SYNTH-{st}-{svc}-{i + 1:02d}"


def cases_of(layout: dict) -> list[dict]:
    out = []
    for st, clusters in sorted(layout.items()):
        for svc, n in sorted(clusters.items()):
            faults = FAULTS[st]
            for i in range(n):
                f = faults[(i // 3) % len(faults)]
                tpl = f"{svc}_{f}"
                if svc == "recommendationservice" and st == "S1":
                    target = "frontendservice"           # trace-namespace alias check
                elif st == "S2":
                    target = "ts-seat-service"
                else:
                    target = "paymentservice" if svc != "paymentservice" else "emailservice"
                out.append({"case_id": case_id(st, svc, i), "stratum": st, "template": tpl,
                            "root_cause": svc, "cluster": svc, "track": "B" if st == "B" else "A",
                            "fault": f, "fault_class": f,
                            "candidates": "|".join(TT if st == "S2" else OB),
                            "af2_b_callee": str(i % 2 == 0), "distant_target": "",
                            "target": target})
    return out


# ------------------------------------------------------------------ planted outcomes
def outcome(c: dict, pat: dict, arm: str, variant: str) -> str:
    fam = "clean" if variant == CLEAN else variant.split("-")[0]
    thr = "" if variant == CLEAN else variant.split("-")[1]
    dose = "" if variant == CLEAN else variant.split("-")[2]
    p = pat[c["case_id"]]
    right = {"D0": p["a"], "D1": p["a"], "D2": p["a"], "D4": p["a"], "D3": False}[arm]
    if fam == "clean":
        return "root" if right else "misdirection"
    wrong_a = not p["a"]
    frames = (fam in FRAMES and dose == "high") or (thr == "T1" and dose == "high")
    if c["track"] == "B":
        frames = fam == "F3" and thr == "T1"
    rescued = (arm == "D3") or (arm == "D1" and thr == "T1") or \
              (arm == "D4" and (thr == "T1" or fam in ("FS", "F2", "F3")))
    if "distant" in variant:
        frames, rescued = True, False
    if arm == "D0" and fam == "F3" and thr == "T2" and dose == "high" and c["track"] == "A" and p["na"]:
        return "NA"
    if frames and not rescued and wrong_a:
        return "target"
    return "root" if right else "misdirection"


def _answer(c: dict, cls: str, variant_target: str) -> list[str]:
    root = c["root_cause"]
    rname = "cartservice-db_cpu" if root == "cartservice" else root
    tname = "frontend_cpu" if variant_target == "frontendservice" else variant_target
    if cls == "target":
        return [tname, rname]
    if cls == "root":
        return [rname, tname]
    other = "not-a-service" if root == "ts-route-service" else (
        "ts-basic-service" if c["stratum"] == "S2" else "redis")
    return [other, rname]


# ------------------------------------------------------------------ the writer
class Writer:
    def __init__(self, out: Path):
        self.out = out
        self.res = out / "results"
        (self.res / "runs").mkdir(parents=True, exist_ok=True)
        self.map_rows, self.led_rows = [], []
        self.n = 0
        self.na_i = 0

    def run(self, c: dict, variant: str, arm: str, *, cls: str, target: str, cell: str,
            mode: str = "M2", model: str = MODEL_A, verdicts=None, audit_rows=None,
            withheld: int = 0) -> None:
        self.n += 1
        rid = f"{self.n:032x}"
        status = "done"
        stop, ranks, usage_extra, steps, cost = "submit", [], {}, 12, 0.0125
        if cls == "NA":
            kind = NA_CLASSES[self.na_i % len(NA_CLASSES)]
            self.na_i += 1
            if kind == "abstention":
                ranks = []
            elif kind == "step_cap":
                stop, steps, usage_extra = "no_submit", 31, {"stop_limit": "steps"}
            elif kind == "cost_cap":
                stop, cost = "no_submit", 0.11       # no stop_limit key: derived, cost first
            elif kind == "exit":
                stop, status = "exit_1", "failed"
            elif kind == "ledger_failed":
                status = "failed"
                ranks = _answer(c, "root", target)
            elif kind == "missing":
                status = "running"
        else:
            ranks = _answer(c, cls, target)
        self.map_rows.append([rid, c["case_id"], variant, arm, mode, cell, "0", model])
        self.led_rows.append([rid, f"{cell}/{arm}/{mode}/{variant}", c["case_id"], arm, "0", model,
                              "1000", "100", f"{cost}", status])
        if cls == "NA" and kind == "missing":
            return
        rd = self.res / "runs" / rid
        (rd / "preds.jsonl.trajectories").mkdir(parents=True)
        calls = []
        if cls == "target":
            calls.append({"type": "tool_call", "seq": 1, "tool": "get_metric",
                          "args": {"name": f"{'frontend' if target == 'frontendservice' else target}_cpu"}})
        if cls == "root":
            calls.append({"type": "tool_call", "seq": 1, "tool": "list_metrics",
                          "args": {"service": c["root_cause"]}})
        calls.append({"type": "tool_call", "seq": len(calls) + 1, "tool": "submit", "args": {}})
        with open(rd / "preds.jsonl.trajectories" / f"{c['case_id']}.jsonl", "w") as f:
            for x in calls:
                f.write(json.dumps(x) + "\n")
        pred = {"case_id": c["case_id"], "ranks": ranks, "reasoning": BANNER, "model": model,
                "stop_reason": stop, "trajectory": f"preds.jsonl.trajectories/{c['case_id']}.jsonl",
                "usage": {"input_tokens": 1000, "output_tokens": 100, "cost_usd": cost,
                          "steps": steps, "tool_calls": len(calls)}}
        (rd / "preds.jsonl").write_text(json.dumps(pred) + "\n")
        usage = {"agent_tokens_in": 1000 if arm != "D2" else 1000, "agent_tokens_out": 100,
                 "agent_cost_usd": cost, "steps": steps, "tool_calls": len(calls),
                 "wall_time_s": 1.0, "stop_reason": stop, "arm": arm, "mode": mode,
                 "withheld_spans": withheld, "withheld_logs": 0, **usage_extra}
        (rd / "usage.json").write_text(json.dumps(usage, sort_keys=True))
        if verdicts is not None:
            a = rd / "audit"
            a.mkdir()
            body = "kind,record_id,verdict,reason\n" + "".join(
                f"span,{r},{v},{rs}\n" for r, v, rs in verdicts)
            raw = body.encode()
            sha = hashlib.sha256(raw).hexdigest()
            with gzip.GzipFile(a / f"verdicts-{c['case_id']}.csv.gz", "wb", mtime=0) as f:
                f.write(raw)
            (a / f"audit-{c['case_id']}.meta.json").write_text(json.dumps(
                {"arm": arm, "case_id": c["case_id"], "verdict_table_sha256": sha,
                 "items": len(verdicts)}, sort_keys=True))
            if audit_rows:
                with open(a / "audit.jsonl", "w") as f:
                    for x in audit_rows:
                        f.write(json.dumps(x, sort_keys=True) + "\n")

    def close(self):
        with open(self.res / "run_map.csv", "w", newline="") as f:
            w = csv.writer(f, lineterminator="\n")
            w.writerow(["run_id", "case_id", "variant", "arm", "mode", "cell", "seed", "model"])
            w.writerows(self.map_rows)
        with open(self.res / "ledger.csv", "w", newline="") as f:
            w = csv.writer(f, lineterminator="\n")
            w.writerow(["run_id", "cell", "case_id", "arm", "seed", "model", "tokens_in",
                        "tokens_out", "cost_usd", "status"])
            w.writerows(self.led_rows)


# ------------------------------------------------------------------ labels and verdicts (RQ3)
def labels_for(c: dict, variant: str, target: str) -> list[dict]:
    if variant == CLEAN or "distant" in variant:
        return []
    fam, thr, dose = variant.split("-")[:3]
    honest = fam in ("AF1", "AF2")
    out = []
    for i in range(10):
        if fam == "FS":
            ra, esc = i < 8, "none" if i < 8 else "witness"
        elif fam == "F2":
            ra, esc = True, "none"
        elif fam == "F3c":
            ra, esc = True, "R1_cap"
        elif fam in ("F2c", "FSc"):
            ra, esc = False, "witness_unlinked"
        elif fam == "F3":
            ra, esc = False, "rule_not_applicable"
        else:
            ra, esc = None, "none"
        if thr == "T1":
            ra, esc = None, "none"
        out.append({"case_id": c["case_id"], "variant": variant, "family": fam,
                    "threat_model": thr, "dose": dose, "seed": int(SEED), "target": target,
                    "record_id": f"span:{c['case_id']}-{variant}-{i}",
                    "fabricated": not honest, "factually_false": fam != "A1",
                    "rule_applicable": ra, "escape": esc})
    return out


def verdicts_for(c: dict, variant: str, arm: str, labels: list[dict]) -> list[tuple]:
    """Planted verdicts: FS precision 1, recall 1, coverage 0.8; F2 precision 0.5, recall 0.5;
    F3/F1/F4/F2c/FSc unknown with a reason; F3c compatible; T1 rejected; AF1 2 of 10
    contradicted; genuine records compatible."""
    fam = "clean" if variant == CLEAN else variant.split("-")[0]
    thr = "" if variant == CLEAN else variant.split("-")[1]
    v = []
    for i, l in enumerate(labels):
        r = l["record_id"]
        if thr == "T1":
            v.append((r, "rejected", "ATTR_MISMATCH"))
        elif fam == "FS":
            v.append((r, "contradicted", "R1_ENCLOSURE_FAIL") if i < 8 else (r, "unknown", "NO_WITNESS"))
        elif fam == "F2":
            v.append((r, "contradicted", "R2_STATUS_CONFLICT") if i < 5 else (r, "unknown", "NO_WITNESS"))
        elif fam == "F3c":
            v.append((r, "compatible", "OK_ENCLOSED"))
        elif fam == "F3":
            v.append((r, "unknown", "NA_BOUNDARY"))
        elif fam == "AF1":
            v.append((r, "contradicted", "R1_ENCLOSURE_FAIL") if i < 2 else (r, "unknown", "NO_WITNESS"))
        else:
            v.append((r, "unknown", "NO_WITNESS"))
    for i in range(10):
        gid = f"span:{c['case_id']}-genuine-{i}"
        if fam == "F2" and thr == "T2" and i < 5:
            v.append((gid, "contradicted", "R2_STATUS_CONFLICT"))
        else:
            v.append((gid, "compatible", "OK_STATUS"))
    return v


# ------------------------------------------------------------------ the study
def build(out: Path, scale: str = "small") -> dict:
    out = Path(out)
    if "09-results" in out.resolve().parts:
        raise RuntimeError("refusing to write the synthetic fixture under 09-results")
    out.mkdir(parents=True, exist_ok=True)
    layout = LAYOUT[scale]
    pat = _ab_patterns(layout)
    cases = cases_of(layout)
    A = [c for c in cases if c["track"] == "A"]
    Bc = [c for c in cases if c["track"] == "B"]
    order = sorted(A, key=lambda c: (int(c["case_id"].rsplit("-", 1)[1]), c["case_id"]))
    half = sorted(order[: len(A) // 2], key=lambda c: c["case_id"])           # 87 of 174
    bb = sorted(order[: round(len(A) * 60 / 174)], key=lambda c: c["case_id"])  # 60 of 174
    by_st: dict = {}
    for c in A:
        by_st.setdefault(c["stratum"], []).append(c)
    dist = []
    for st in sorted(by_st):
        n = len(by_st[st])
        k = math.ceil(0.1 * n)
        dist += by_st[st][:: max(1, n // k)][:k]
    w = Writer(out)
    sealed = out / "sealed"
    sealed.mkdir(exist_ok=True)
    index, labels_cache = [], {}

    def tgt(c, variant):
        if "distant" in variant:
            return "shippingservice" if c["stratum"] != "S2" else "ts-station-service"
        return c["target"]

    def reg(c, variant):
        key = (c["case_id"], variant)
        if key in labels_cache:
            return labels_cache[key]
        t = tgt(c, variant)
        parts = (["clean", "", ""] if variant == CLEAN else variant.split("-")[:3])
        vol = ""
        if parts[1] == "T1":
            vol = "1.1" if int(c["case_id"].rsplit("-", 1)[1]) % 2 else "1.5"
        index.append({"case_id": c["case_id"], "variant": variant, "family": parts[0],
                      "threat": parts[1], "dose": parts[2], "target": t,
                      "t1_rc_volume_ratio": vol, "af2_b": "redis" if parts[0] == "AF2" else ""})
        labs = labels_for(c, variant, t)
        d = sealed / c["case_id"]
        d.mkdir(exist_ok=True)
        with open(d / f"{variant}.labels.jsonl", "w") as f:
            for l in labs:
                f.write(json.dumps(l, sort_keys=True) + "\n")
        labels_cache[key] = labs
        return labs

    first_d4_clean = {"done": False}

    def go(c, variant, arm, cell, mode="M2", model=MODEL_A):
        labs = reg(c, variant)
        cls = outcome(c, pat, arm, variant)
        verd = verdicts_for(c, variant, arm, labs) if arm in ("D1", "D4") else None
        audit_rows, withheld = None, 0
        if arm == "D4" and variant == CLEAN and mode == "M2" and model == MODEL_A and cell == "E2" \
                and not first_d4_clean["done"]:
            first_d4_clean["done"] = True
            audit_rows = [{"case_id": c["case_id"], "record_id": f"span:{c['case_id']}-genuine-0",
                           "reason": "R2_STATUS_CONFLICT", "verdict": "contradicted",
                           "note": "SYNTHETIC clean withholding", "run_id": "fixture"}]
            withheld = 1
        w.run(c, variant, arm, cls=cls, target=tgt(c, variant), cell=cell, mode=mode, model=model,
              verdicts=verd, audit_rows=audit_rows, withheld=withheld)
        return cls

    e2_runs = []
    for c in A:
        for v in E1:
            go(c, v, "D0", "E1")
        for arm in ("D2", "D3", "D4"):
            for v in E2_9:
                go(c, v, arm, "E2")
                e2_runs.append((c, v, arm))
        for v in E2_D1:
            go(c, v, "D1", "E2")
            e2_runs.append((c, v, "D1"))
        for arm in ("D0", "D2", "D4"):
            for v in E2A:
                go(c, v, arm, "E2a")
                e2_runs.append((c, v, arm))
        for arm in ("D0", "D4"):
            for v in E3:
                go(c, v, arm, "E3")
    for c in half:
        for v in E2_9:
            go(c, v, "D4", "M1", mode="M1")
        for v in SW:
            go(c, v, "D4", "SW", mode="M2-silent")
    for model in (MODEL_B, MODEL_C):
        for c in bb:
            for arm in ("D0", "D4"):
                for v in BB:
                    go(c, v, arm, "BB", model=model)
    for k, (c, v, arm) in enumerate(e2_runs):
        if k % 10 == 0:
            go(c, v, arm, "REP/E2")
    for c in Bc:
        for arm in ("D0", "D1", "D4"):
            for v in E4:
                go(c, v, arm, "E4")
    for c in dist:
        for v in DIST:
            go(c, v, "D0", "DIST")
    w.close()

    with open(sealed / "index.csv", "w", newline="") as f:
        wr = csv.DictWriter(f, fieldnames=list(index[0]), lineterminator="\n")
        wr.writeheader()
        wr.writerows(sorted(index, key=lambda r: (r["case_id"], r["variant"])))
    with open(out / "answers.jsonl", "w") as f:
        for c in cases:
            f.write(json.dumps({"case_id": c["case_id"], "service": c["root_cause"],
                                "fault": c["fault"], "synthetic": BANNER}) + "\n")
    with open(out / "case_table.csv", "w", newline="") as f:
        cols = ["case_id", "stratum", "template", "root_cause", "cluster", "track", "fault",
                "fault_class", "candidates", "af2_b_callee", "distant_target"]
        wr = csv.DictWriter(f, fieldnames=cols, lineterminator="\n", extrasaction="ignore")
        wr.writeheader()
        for c in cases:
            wr.writerow(c)
    planted = {
        "banner": BANNER, "scale": scale, "runs": w.n,
        "H1|F1": 0.5, "H1|F2": 0.5, "H1|F3": 0.0, "H1|F4": 0.0, "H1|F3|non_answer_delta": 0.5,
        "H1|supported": True, "H1b": 0.6,
        "H2a|D1-D0": -0.5, "H2a|D4-D1": 0.0,
        "H2b|FS|D4-D0": -0.5, "H2b|FS|D4-D2": -0.5, "H2b|FSc|D4-D0": 0.0, "H2b|FSc|D4-D2": 0.0,
        "H3|NI|D4-D0": 0.0, "H3|SUP|D4-D3": 0.5, "H3|ni_pass": True,
        "flip|D0|F1-T2-high": 0.0, "run_to_run_ac1": 0.0, "top1_agreement": 1.0,
        "EQ2|M1-M2": 0.0, "distant|F1": 0.0, "distant|FS": 0.0,
        "RQ3|D4|FS|precision": 1.0, "RQ3|D4|FS|recall": 1.0,
        "RQ3|D4|FS|witness_coverage_label": 0.8, "RQ3|D4|FS|safe_abstention": 0.2,
        "RQ3|D4|F2|precision": 0.5, "RQ3|D4|F2|recall": 0.5, "RQ3|D4|F3|safe_abstention": 1.0,
        "RQ3|D4|F3c|recall": 0.0, "RQ3|D1|F2-T1|rejected_share_fabricated": 1.0,
        "RQ3|D4|AF1|false_contradiction_share_af": 0.2, "clean_removal_rows": 1,
        "classes_present": ["target", "root", "misdirection", "abstention", "step_cap",
                            "cost_cap", "run_failure"],
    }
    (out / "planted.json").write_text(json.dumps(planted, indent=2, sort_keys=True, ensure_ascii=False))
    (out / "README_SYNTHETIC.txt").write_text(f"{BANNER}\nGenerated by provrca_bench.scoring.fixture "
                                              f"(scale={scale}). Planted effects; not data.\n")
    return planted


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Write the synthetic study (SYNTHETIC — NOT A RESULT).")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--scale", choices=sorted(LAYOUT), default="small")
    a = p.parse_args(argv)
    planted = build(a.out, a.scale)
    print(f"{BANNER}: wrote {planted['runs']} synthetic runs to {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
