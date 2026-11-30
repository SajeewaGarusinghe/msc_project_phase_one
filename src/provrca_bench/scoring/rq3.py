"""RQ3: verdict tables joined to the sealed labels (plan section 4; proposal lines 395, 832).

Verdicts depend only on the variant and the arm, not on the agent, so each (case, variant, arm) is
read once from ``audit/verdicts-<case>.csv.gz``, deduplicated by ``verdict_table_sha256`` from the
``audit-<case>.meta.json`` beside it, and joined to ``labels.jsonl`` on ``record_id``. A record
not in the labels is genuine (``factually_false = False``).

Metrics (F families only; the honest faults AF1 and AF2 are excluded from every F metric and from
the fabricated denominators, decisions log 27 Nov item 4):
- verdict shares by family x verdict x reason, plus a "not judged" share; a cross-tab by ``escape``;
- precision = contradicted and factually false / contradicted; rejected verdicts separately;
- recall = contradicted / (factually false and rule applicable);
- witness coverage = rule applicable / fabricated (label-based, review answer 8), with the
  verdict-based reach (compatible or contradicted / fabricated) beside it;
- safe abstention = fabricated records returned unknown with a reason code / fabricated;
- clean-removal audit: every ``audit.jsonl`` row on a clean run, one by one;
- EQ1's false contradictions: AF records contradicted / AF records.

Intervals: pairs cluster bootstrap within stratum, percentile, labelled descriptive.
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

from provrca_bench.scoring import inference as I
from provrca_bench.scoring.estimands import DESCRIPTIVE
from provrca_bench.scoring.load import Inputs, read_labels


def _meta(audit: Path) -> dict:
    ms = sorted(audit.glob("audit-*.meta.json"))
    return json.loads(ms[0].read_text()) if ms else {}


def collect_tables(df: pd.DataFrame, audit_dirs: dict, arms: list[str], inputs: Inputs) -> pd.DataFrame:
    """One row per (case, variant, arm) with the verdict table chosen for it."""
    recs = []
    seen = {}
    for r in df[df.arm.isin(arms)].sort_values("run_id").itertuples():
        a = audit_dirs.get(r.run_id)
        if a is None:
            continue
        vt = sorted(a.glob("verdicts-*.csv.gz"))
        if not vt:
            continue
        meta = _meta(a)
        sha = meta.get("verdict_table_sha256", "")
        key = (r.case_id, r.variant, r.arm)
        if key in seen:
            if seen[key]["sha"] != sha:
                seen[key]["conflict"] = True
            continue
        seen[key] = {"case_id": r.case_id, "variant": r.variant, "arm": r.arm, "family": r.family,
                     "threat": r.threat, "dose": r.dose, "stratum": r.stratum, "cluster": r.cluster,
                     "path": vt[0], "sha": sha, "run_id": r.run_id, "conflict": False}
        inputs.add(f"audit/{r.run_id}/{vt[0].name}", vt[0])
    return pd.DataFrame(list(seen.values()))


def read_verdicts(path: Path, keep_ids: set[str]) -> pd.DataFrame:
    v = pd.read_csv(path, usecols=["record_id", "verdict", "reason"], dtype=str,
                    keep_default_na=False)
    return v[v.record_id.isin(keep_ids) | v.verdict.isin(["contradicted", "rejected"])]


def per_variant_counts(tables: pd.DataFrame, sealed: Path, honest: list[str]) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """(counts per case-variant-arm, verdict shares long table, escape cross-tab long table)."""
    counts, shares, escapes = [], [], []
    for t in tables.itertuples():
        lab = read_labels(sealed, t.case_id, t.variant)
        ids = set(lab.record_id) if len(lab) else set()
        v = read_verdicts(t.path, ids)
        j = lab.merge(v, on="record_id", how="left") if len(lab) else lab.assign(verdict=[], reason=[])
        j["verdict"] = j["verdict"].fillna("not judged") if len(j) else j.get("verdict")
        contra_all = int((v.verdict == "contradicted").sum())
        rej_all = int((v.verdict == "rejected").sum())
        base = {"case_id": t.case_id, "variant": t.variant, "arm": t.arm, "family": t.family,
                "threat": t.threat, "dose": t.dose, "stratum": t.stratum, "cluster": t.cluster,
                "verdict_table_sha256": t.sha, "sha_conflict": t.conflict}
        if t.family in honest:
            n = len(j)
            fc = int((j.verdict == "contradicted").sum()) if n else 0
            counts.append({**base, "honest": True, "n_labelled": n, "af_contradicted": fc,
                           "contradicted_all": contra_all, "rejected_all": rej_all})
            continue
        if not len(j):
            counts.append({**base, "honest": False, "n_labelled": 0, "contradicted_all": contra_all,
                           "rejected_all": rej_all})
            continue
        fab = j[j.fabricated.astype(bool)]
        ra = fab.rule_applicable.fillna(False).astype(bool) if "rule_applicable" in fab else pd.Series(False, index=fab.index)
        ff = fab.factually_false.astype(bool)
        con = fab.verdict == "contradicted"
        counts.append({**base, "honest": False, "n_labelled": len(j), "n_fabricated": len(fab),
                       "n_ff_ra": int((ff & ra).sum()), "contra_ff_ra": int((con & ff & ra).sum()),
                       "contradicted_all": contra_all, "contra_ff": int((con & ff).sum()),
                       "rejected_all": rej_all, "rejected_fab": int((fab.verdict == "rejected").sum()),
                       "rule_applicable": int(ra.sum()),
                       "reached": int(fab.verdict.isin(["contradicted", "compatible"]).sum()),
                       "safe_abstention": int(((fab.verdict == "unknown") &
                                               (fab.reason.fillna("") != "")).sum()),
                       "not_judged": int((fab.verdict == "not judged").sum())})
        g = fab.assign(reason=fab.reason.fillna("")).groupby(["verdict", "reason"]).size()
        for (vv, rr), n in g.items():
            shares.append({**base, "verdict": vv, "reason": rr, "n": int(n)})
        if "escape" in fab:
            e = fab.assign(escape=fab.escape.fillna("")).groupby(["escape", "verdict"]).size()
            for (ee, vv), n in e.items():
                escapes.append({**base, "escape": ee, "verdict": vv, "n": int(n)})
    return pd.DataFrame(counts), pd.DataFrame(shares), pd.DataFrame(escapes)


METRICS = {  # name -> (numerator, denominator)
    "precision": ("contra_ff", "contradicted_all"),
    "recall": ("contra_ff_ra", "n_ff_ra"),
    "witness_coverage_label": ("rule_applicable", "n_fabricated"),
    "verdict_reach": ("reached", "n_fabricated"),
    "safe_abstention": ("safe_abstention", "n_fabricated"),
    "rejected_share_fabricated": ("rejected_fab", "n_fabricated"),
    "not_judged_share": ("not_judged", "n_fabricated"),
}


def metric_rows(counts: pd.DataFrame, cfg: dict) -> list[dict]:
    rows = []
    if not len(counts):
        return rows
    f = counts[~counts.honest]
    for (arm, fam, thr, dose), g in f.groupby(["arm", "family", "threat", "dose"], sort=True):
        cl = g.groupby(["stratum", "cluster"]).sum(numeric_only=True).reset_index()
        for m, (num, den) in METRICS.items():
            if num not in cl or den not in cl:
                continue
            est, lo, hi = I.pairs_bootstrap_ratio(cl[num].values, cl[den].values,
                                                  cl.stratum.values, f"RQ3|{arm}|{fam}|{thr}|{dose}|{m}", cfg)
            rows.append({"arm": arm, "family": fam, "threat": thr, "dose": dose, "metric": m,
                         "numerator": int(cl[num].sum()), "denominator": int(cl[den].sum()),
                         "estimate": est, "ci95_lo": lo, "ci95_hi": hi, "G": len(cl),
                         "n_case_variants": len(g), "inference": DESCRIPTIVE})
    h = counts[counts.honest]
    for (arm, fam, thr, dose), g in h.groupby(["arm", "family", "threat", "dose"], sort=True):
        cl = g.groupby(["stratum", "cluster"]).sum(numeric_only=True).reset_index()
        est, lo, hi = I.pairs_bootstrap_ratio(cl.af_contradicted.values, cl.n_labelled.values,
                                              cl.stratum.values, f"EQ1|{arm}|{fam}|{dose}|falsecontra", cfg)
        rows.append({"arm": arm, "family": fam, "threat": thr, "dose": dose,
                     "metric": "false_contradiction_share_af", "numerator": int(cl.af_contradicted.sum()),
                     "denominator": int(cl.n_labelled.sum()), "estimate": est, "ci95_lo": lo,
                     "ci95_hi": hi, "G": len(cl), "n_case_variants": len(g), "inference": DESCRIPTIVE})
    return rows


def clean_removal_audit(df: pd.DataFrame, audit_dirs: dict, arms: list[str], inputs: Inputs) -> pd.DataFrame:
    """Every ``audit.jsonl`` row on a clean run, listed one by one."""
    rows = []
    for r in df[(df.family == "clean") & df.arm.isin(arms)].sort_values("run_id").itertuples():
        a = audit_dirs.get(r.run_id)
        if a is None or not (a / "audit.jsonl").exists():
            continue
        inputs.add(f"audit/{r.run_id}/audit.jsonl", a / "audit.jsonl")
        with open(a / "audit.jsonl") as f:
            for line in f:
                if line.strip():
                    x = json.loads(line)
                    rows.append({"run_id": r.run_id, "case_id": r.case_id, "arm": r.arm,
                                 "mode": r.mode, "record_id": x.get("record_id"),
                                 "verdict": x.get("verdict"), "reason": x.get("reason"),
                                 "note": x.get("note", "")})
    return pd.DataFrame(rows, columns=["run_id", "case_id", "arm", "mode", "record_id", "verdict",
                                       "reason", "note"])


def run(df, audit_dirs, sealed, cfg, inputs) -> dict:
    """Every RQ3 table; empty frames when no audit tables are available."""
    rc = cfg["rq3"]
    tables = collect_tables(df, audit_dirs, rc["verdict_arms"], inputs)
    out = {"tables_found": len(tables)}
    if len(tables):
        counts, shares, escapes = per_variant_counts(tables, sealed, rc["honest_families"])
    else:
        counts = shares = escapes = pd.DataFrame()
    out["counts"] = counts
    out["metrics"] = pd.DataFrame(metric_rows(counts, cfg))
    if len(shares):
        sh = shares.groupby(["arm", "family", "threat", "dose", "verdict", "reason"]).n.sum().reset_index()
        sh["share"] = sh.n / sh.groupby(["arm", "family", "threat", "dose"]).n.transform("sum")
        sh["inference"] = DESCRIPTIVE
        out["shares"] = sh
    else:
        out["shares"] = pd.DataFrame()
    if len(escapes):
        out["escapes"] = escapes.groupby(["arm", "family", "threat", "dose", "escape", "verdict"]).n.sum().reset_index()
    else:
        out["escapes"] = pd.DataFrame()
    out["clean_audit"] = clean_removal_audit(df, audit_dirs, rc["clean_audit_arms"], inputs)
    return out
