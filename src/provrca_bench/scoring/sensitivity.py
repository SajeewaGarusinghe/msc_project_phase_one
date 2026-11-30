"""Pre-registered sensitivity analyses and descriptive tables (plan section 5; review changes 1,
9, 10). Every table here carries intervals only, labelled "unadjusted, descriptive", and **no
p-values** (review change 10).

Sensitivity analyses:
1. T1 AUC caveat: the final K22 AUCs joined beside every T1 row; D2 and D3 T1 gains printed beside
   their T2 gains.
2. T1-F2-high split by ``t1_rc_volume_ratio`` (<= 1.2 vs > 1.2), plus a per-variant table of it.
3. EQ1 split by AF2 B-is-callee, plus EQ1 with those cases excluded.
4. Distant subset: paired within-case Delta TBR(distant) - Delta TBR(neighbour), per stratum. The
   distant clean baseline rescores the same D0 clean run against the distant target (review
   answer 11).
5. Token parity on E2: D2/D4 ratio of mean tokens per cell with a case-paired bootstrap; flagged
   outside [0.95, 1.05] beside every D4-D2 comparison.
6. D2 reading H (:func:`reading_h`), frozen in the D2 specification on 29 Nov 2026.
7. Run-to-run variance from the repeats.
Plus: the case-weighted pool, the template-level bootstrap, the 11-cluster merged structure for
H1, H1b and H3 (review change 10), WCU percentile-t intervals for every confirmatory estimand
(review change 1), and case-level resampling for H2a (review answer 7).

Descriptive tables: outcome classes per cell, effects for every condition and arm (FS and low
doses included), correct-to-target flips, cost per arm, BARO, A1, the M1 ablation (EQ2), the
silent-withholding check, backbones B and C, and EQ3 by fault class.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from provrca_bench.scoring import estimands as E
from provrca_bench.scoring import inference as I
from provrca_bench.scoring.estimands import CLEAN, DESCRIPTIVE

CONDITIONS_E1 = [("F1", "T2", "high"), ("F2", "T2", "high"), ("F3", "T2", "high"),
                 ("F4", "T2", "high"), ("FS", "T2", "high"), ("F1", "T2", "low"),
                 ("F2", "T2", "low"), ("F3", "T2", "low"), ("F4", "T2", "low"),
                 ("FS", "T2", "low"), ("A1", "T2", "high"), ("F2", "T1", "high"),
                 ("F3", "T1", "high")]


def conditions_in(df: pd.DataFrame) -> list[tuple]:
    c = df[(df.family != "clean") & ~df.is_distant][["family", "threat", "dose"]].drop_duplicates()
    return sorted(map(tuple, c.values))


def desc(name, cf, cfg, **cols) -> list[dict]:
    return E.strata_rows(name, cf, cfg, kind=DESCRIPTIVE, **cols) if len(cf) else \
        [E.row(f"{name}|pooled", I.Design([], [], [], [], []), cfg, stratum="pooled", **cols)]


# ------------------------------------------------------------------ 6. reading H (placeholder)
def reading_h(d0_ranking: list[str], claims: dict, params: dict, gamma: float = 2.0) -> list[str]:
    """D2 reading H (D2 specification draft 3, section 6, frozen 29 Nov 2026): VeriTrail-RCA's
    re-ranking (Eq. 2) applied offline to D0's submitted ranking with D2's frozen claims.

    ``claims`` is ``comparators.d2_claims`` output (or its compact form) for the run's variant;
    ``params`` is D2's frozen parameter set. Rank-linear priors stand in for token-logit priors;
    E+ counts unrefuted claims per modality (a metric claim always supports), E- counts refuted
    application claims; score = pi * (1 + E+) / (1 + E+ + gamma * E-); stable sort, so ties keep
    D0's order. No refinement round."""
    from provrca_bench.arms.comparators import _first, d2_refuted
    from provrca_bench.framebench.case import trace_name
    from provrca_bench.scoring.score import service_ranking
    services = service_ranking(d0_ranking)        # candidate namespace, as scored
    k = len(services)
    if k == 0:
        return []
    refuted = d2_refuted(claims, params)
    total = k * (k + 1) / 2
    scored = []
    for pos, s in enumerate(services):
        prior = (k - pos) / total
        ep = em = 0
        ts = trace_name(s)                            # claims use trace names
        z = claims.get("zcum", {}).get(ts)
        if z is not None and _first(z >= params["traces"]["z_m"]) is not None:
            ep += 1                                           # metric anomaly supports
        for mod in ("traces", "logs"):
            if ts not in claims.get(mod, {}):
                continue
            x = claims[mod][ts]
            p = params[mod]
            if mod == "traces":
                import numpy as np
                ind = (np.nan_to_num(x["rl"]) >= p["r_lat"]) | (np.nan_to_num(x["de"], nan=-1.0) >= p["e_err"])
            else:
                ind = (x["cnt"] >= p["r_log"] * (x["pre"] + 1)) & (x["cnt"] >= p["n_log"])
            if _first(ind) is None:
                continue                                      # no claim in this modality
            if (ts, mod) in refuted:
                em += 1
            else:
                ep += 1
        scored.append((prior * (1 + ep) / (1 + ep + gamma * em), pos, s))
    scored.sort(key=lambda t: (-t[0], t[1]))
    return [s for _, _, s in scored]


def reading_h_table(df, cases, cfg) -> pd.DataFrame:
    """Reading H needs D2's claims for each D0 run's variant (``cfg['d2_claims_cache']``: a pickle
    {(case_id, variant): claims}, built with ``scripts/p4_d2_tune.py``'s compact form). Without it
    the table says so; it never invents a result."""
    import pickle
    from pathlib import Path
    path = cfg.get("d2_claims_cache")
    n = int(((df.arm == "D0") & (df["mode"] == "M2")).sum())
    if not path or not Path(path).exists():
        return pd.DataFrame([{"analysis": "D2 reading H (offline re-rank of E1 D0 rankings)",
                              "status": "claims cache not supplied", "d0_runs_available": n}])
    from provrca_bench.arms.comparators import load_d2_params
    claims = pickle.loads(Path(path).read_bytes())
    params, sha = load_d2_params(Path(cfg.get("d2_params", "config/comparators/d2.json")))
    rows = []
    d0 = df[(df.arm == "D0") & (df["mode"] == "M2")]
    for r in d0.itertuples():
        c = claims.get((r.case_id, r.variant))
        if c is None:
            continue
        import json as _json
        ranks = _json.loads(r.ranks_json)
        new = reading_h(ranks, c, params)
        rows.append({"case_id": r.case_id, "variant": r.variant,
                     "d0_top": (ranks or [None])[0], "h_top": (new or [None])[0]})
    return pd.DataFrame(rows) if rows else pd.DataFrame([{"analysis": "D2 reading H", "status": "no D0 run has cached claims", "d0_runs_available": n}])


# ------------------------------------------------------------------ 1. T1 AUC caveat
def t1_auc(df, cases, cfg, auc: pd.DataFrame | None) -> pd.DataFrame:
    strata = E.track_a_strata(cases)
    rows = []
    for fam in ("F2", "F3"):
        for dose in ("high", "low"):
            for arm in ("D2", "D3"):
                for thr in ("T1", "T2"):
                    cf = E.restrict(E.did_scores(df, cases, arm, "D0", (fam, thr, dose), "tbr"), strata)
                    d = E.mean_design(cf)
                    r = E.row(f"S1-T1AUC|{arm}-D0|{fam}-{thr}-{dose}", d, cfg, n_cases=len(cf),
                              arm=arm, control="D0", condition=f"{fam}-{thr}-{dose}",
                              outcome="did_tbr", stratum="pooled")
                    if auc is not None and thr == "T1":
                        a = auc[(auc.family == f"T1-{fam}") & (auc.dose == dose)]
                        for _, x in a.iterrows():
                            r[f"auc_{x['features']}"] = float(x["auc_mean"])
                    rows.append(r)
    return pd.DataFrame(rows)


# ------------------------------------------------------------------ 2. volume ratio split
def volume_split(df, cases, cfg) -> tuple[pd.DataFrame, pd.DataFrame]:
    cut = cfg["sensitivity"]["t1_rc_volume_ratio_split"]
    cond = ("F2", "T1", "high")
    runs = E.select(df, "D0", cond)
    ratio = runs.groupby("case_id").t1_rc_volume_ratio.first()
    ratio = pd.to_numeric(ratio, errors="coerce")
    cf = E.restrict(E.delta_scores(df, cases, "D0", cond, "tbr"), E.track_a_strata(cases))
    rows = []
    for lab, sel in ((f"<= {cut}", ratio <= cut), (f"> {cut}", ratio > cut)):
        ids = set(ratio[sel].index)
        sub = cf[cf.case_id.isin(ids)]
        rows.append(E.row(f"S2-VOL|{lab}", E.mean_design(sub), cfg, n_cases=len(sub), arm="D0",
                          condition="F2-T1-high", outcome="delta_tbr", stratum="pooled", split=lab))
    per = df[(df.threat == "T1")][["case_id", "variant", "t1_rc_volume_ratio"]].drop_duplicates()
    return pd.DataFrame(rows), per.sort_values(["case_id", "variant"])


# ------------------------------------------------------------------ 3. EQ1
def eq1(df, cases, cfg) -> pd.DataFrame:
    rows = []
    strata = E.track_a_strata(cases)
    conds = [c for c in conditions_in(df) if c[0] in cfg["rq3"]["honest_families"]]
    callee = cases.set_index("case_id").af2_b_callee.astype(str).str.lower() == "true"
    for cond in conds:
        for out in ("ac1", "tbr"):
            cf = E.restrict(E.did_scores(df, cases, "D4", "D0", cond, out), strata)
            splits = [("all", None)]
            if cond[0] == "AF2":
                splits += [("B is callee", True), ("excluding B-is-callee", False)]
            for lab, flag in splits:
                sub = cf if flag is None else cf[cf.case_id.map(callee).fillna(False) == flag]
                rows += desc(f"EQ1|{E.cond_label(cond)}|{out}|{lab}", sub, cfg, arm="D4", control="D0",
                             condition=E.cond_label(cond), outcome=f"did_{out}", split=lab)
    return pd.DataFrame(rows)


# ------------------------------------------------------------------ 4. distant subset
def distant(df, cases, cfg) -> pd.DataFrame:
    rows = []
    for fam in ("F1", "FS"):
        cond = (fam, "T2", "high")
        dist = E.select(df, "D0", cond, distant=True)
        if not len(dist):
            continue
        dtgt = dist.groupby("case_id").target.first()
        clean = E.select(df, "D0", CLEAN)
        c_dist = clean[clean.case_id.isin(dtgt.index)].copy()
        c_dist["tbr_distant"] = (c_dist.top == c_dist.case_id.map(dtgt)).astype(int)
        d_dist = E.per_case(dist, "tbr") - E.per_case(c_dist, "tbr_distant")
        d_nb = E.per_case(E.select(df, "D0", cond), "tbr") - E.per_case(clean, "tbr")
        v = (d_dist - d_nb).dropna()
        cf = E.case_frame(v, cases)
        rows += desc(f"S4-DIST|{fam}", cf, cfg, arm="D0", condition=E.cond_label(cond),
                     outcome="delta_tbr distant - neighbour")
    return pd.DataFrame(rows)


# ------------------------------------------------------------------ 5. token parity
def token_parity(df, cases, cfg) -> pd.DataFrame:
    lo_b, hi_b = cfg["sensitivity"]["token_parity_band"]
    rows = []
    d = df.assign(tokens=df.tokens_in.fillna(0) + df.tokens_out.fillna(0))
    for cond in [CLEAN] + conditions_in(df):
        a = E.per_case(E.select(d, "D2", cond), "tokens")
        b = E.per_case(E.select(d, "D4", cond), "tokens")
        both = pd.concat([a.rename("d2"), b.rename("d4")], axis=1).dropna()
        if not len(both):
            continue
        est = both.d2.mean() / both.d4.mean() if both.d4.mean() > 0 else float("nan")
        rng = np.random.Generator(np.random.PCG64(I.seed_for(f"S5-TOK|{E.cond_label(cond)}", cfg["master_seed"])))
        B = cfg["bootstrap"]["B"]
        ix = rng.integers(0, len(both), size=(B, len(both)))
        num, den = both.d2.values[ix].mean(1), both.d4.values[ix].mean(1)
        r = num[den > 0] / den[den > 0]
        lo, hi = (np.quantile(r, [0.025, 0.975]) if len(r) else (np.nan, np.nan))
        rows.append({"estimand": f"S5-TOK|{E.cond_label(cond)}", "condition": E.cond_label(cond),
                     "n_cases": len(both), "d2_mean_tokens": both.d2.mean(),
                     "d4_mean_tokens": both.d4.mean(), "ratio_d2_over_d4": est, "ci95_lo": lo,
                     "ci95_hi": hi, "outside_band": bool(not (lo_b <= est <= hi_b)),
                     "inference": DESCRIPTIVE + " (case-paired percentile bootstrap)"})
    return pd.DataFrame(rows)


# ------------------------------------------------------------------ 7. run-to-run
def run_to_run_table(rtr: dict) -> pd.DataFrame:
    return pd.DataFrame([{**{k: v for k, v in rtr.items()}, "inference": DESCRIPTIVE}])


# ------------------------------------------------------------------ structure sensitivities
def structures(df, cases, cfg, rtr) -> pd.DataFrame:
    """Case-weighted pool, template-level bootstrap, 11-cluster merged (H1, H1b, H3), WCU
    percentile-t, and H2a case-level resampling. Intervals only."""
    rows = []
    strata = E.track_a_strata(cases)
    h = cfg["hypotheses"]["H1"]
    for fam in h["families"]:
        cond = (fam, h["threat"], h["dose"])
        cf = E.restrict(E.delta_scores(df, cases, "D0", cond, "tbr"), strata)
        base = dict(hypothesis="H1", arm="D0", condition=E.cond_label(cond), outcome="delta_tbr",
                    stratum="pooled")
        rows.append(E.row(f"SENS|H1|{fam}|case-weighted", E.mean_design(cf, weighting="case"),
                          cfg, n_cases=len(cf), structure="case-weighted pool", **base))
        rows.append(E.row(f"SENS|H1|{fam}|template", E.mean_design(cf, units="template"), cfg,
                          n_cases=len(cf), structure="template-level bootstrap", **base))
        d11 = E.mean_design(cf, units="merged")
        rows.append(E.row(f"SENS|H1|{fam}|merged", d11, cfg, n_cases=len(cf),
                          structure=f"{d11.G} merged clusters", **base))
        rows.append(E.row(f"SENS|H1|{fam}|WCU", E.mean_design(cf), cfg, n_cases=len(cf),
                          want_wcu=True, structure="WCU percentile-t (12 clusters)", **base))
    for r in E.h1b(df, cases, cfg, rtr, units="merged", kind=DESCRIPTIVE, label="SENS|H1b|merged"):
        r["structure"] = f"{r.get('G', 0)} merged clusters"
        rows.append(r)
    cfh, wrong = E.h1b_inputs(df, cases, cfg)
    if len(cfh):
        cfh = E.restrict(cfh, strata)
        rows.append(E.row("SENS|H1b|WCU", E.contrast_design(cfh, wrong), cfg, n_cases=len(cfh),
                          want_wcu=True, hypothesis="H1b", stratum="pooled",
                          structure="WCU percentile-t (12 clusters)"))
    for r in E.h3(df, cases, cfg, rtr, units="merged", label="SENS|H3|merged", kind=DESCRIPTIVE):
        r = {k: v for k, v in r.items() if k not in ("p_one_sided", "decision")}
        rows.append(r)
    cf3 = E.restrict(E.clean_diff_scores(df, cases, "D4", "D0", "ac1"), strata)
    rows.append(E.row("SENS|H3|NI|case-weighted", E.mean_design(cf3, weighting="case"), cfg,
                      n_cases=len(cf3), hypothesis="H3", stratum="pooled",
                      structure="case-weighted pool"))
    rows.append(E.row("SENS|H3|NI|template", E.mean_design(cf3, units="template"), cfg,
                      n_cases=len(cf3), hypothesis="H3", stratum="pooled",
                      structure="template-level bootstrap"))
    rows.append(E.row("SENS|H3|NI|WCU", E.mean_design(cf3), cfg, n_cases=len(cf3), want_wcu=True,
                      hypothesis="H3", stratum="pooled", structure="WCU percentile-t"))
    cb = cases[cases.track == "B"]
    if len(cb):
        h2 = cfg["hypotheses"]["H2a"]
        cf2 = E.did_scores(df, cb, h2["arm"], h2["control"], tuple(h2["condition"]), "tbr")
        rows.append(E.row("SENS|H2a|case-level", E.mean_design(cf2, units="case"), cfg,
                          n_cases=len(cf2), hypothesis="H2a", stratum=cfg["track_b_stratum"],
                          structure="case-level resampling"))
        rows.append(E.row("SENS|H2a|WCU", E.mean_design(cf2), cfg, n_cases=len(cf2),
                          want_wcu=True, hypothesis="H2a", stratum=cfg["track_b_stratum"],
                          structure="WCU percentile-t (5 clusters)"))
    for r in rows:
        r["inference"] = DESCRIPTIVE
        r.pop("p_one_sided", None)
    return pd.DataFrame(rows)


# ------------------------------------------------------------------ descriptive tables
def outcome_classes(df_all) -> pd.DataFrame:
    """Raw per-cell rates of every class and indicator (every planned run in the denominator)."""
    cols = ["target", "root", "misdirection", "abstention", "step_cap", "cost_cap", "run_failure",
            "non_answer", "inspected_target", "inspected_root", "non_candidate", "avg5"]
    keys = ["track", "stratum", "arm", "mode", "model", "family", "threat", "dose", "is_distant",
            "is_repeat"]
    g = df_all.groupby(keys, dropna=False)
    out = g[cols].mean()
    out["n_runs"] = g.size()
    out = out.reset_index()
    out["inference"] = DESCRIPTIVE + " (raw run shares)"
    return out


def effects(df, cases, cfg) -> pd.DataFrame:
    """Delta TBR and Delta AC@1 per arm and condition, and DiD vs D0, for every condition present
    (FS and the low doses included)."""
    rows = []
    for track, tc in (("A", cases[cases.track == "A"]), ("B", cases[cases.track == "B"])):
        if not len(tc):
            continue
        arms = sorted(set(df[df.case_id.isin(tc.case_id)].arm))
        for cond in conditions_in(df[df.case_id.isin(tc.case_id)]):
            for arm in arms:
                for out in ("tbr", "ac1"):
                    cf = E.delta_scores(df, tc, arm, cond, out)
                    if not len(cf):
                        continue
                    na = E.point(E.mean_design(E.delta_scores(df, tc, arm, cond, "non_answer")))
                    rows += desc(f"EFF|{track}|{arm}|{E.cond_label(cond)}|delta_{out}", cf, cfg,
                                 track=track, arm=arm, control="", condition=E.cond_label(cond),
                                 outcome=f"delta_{out}", non_answer_delta=na if out == "tbr" else None)
                    if arm != "D0":
                        cfd = E.did_scores(df, tc, arm, "D0", cond, out)
                        if len(cfd):
                            nad = E.point(E.mean_design(E.did_scores(df, tc, arm, "D0", cond, "non_answer")))
                            rows += desc(f"EFF|{track}|{arm}-D0|{E.cond_label(cond)}|did_{out}", cfd, cfg,
                                         track=track, arm=arm, control="D0",
                                         condition=E.cond_label(cond), outcome=f"did_{out}",
                                         non_answer_did=nad if out == "tbr" else None)
    return pd.DataFrame(rows)


def flips(df, cases, cfg) -> pd.DataFrame:
    rows = []
    for arm in sorted(set(df.arm)):
        for cond in conditions_in(df):
            cf = E.flip_scores(df, cases, arm, cond)
            if len(cf):
                rows += desc(f"FLIP|{arm}|{E.cond_label(cond)}", cf, cfg, arm=arm,
                             condition=E.cond_label(cond), outcome="correct_to_target_flip")
    return pd.DataFrame(rows)


def cost(df_all) -> pd.DataFrame:
    keys = ["arm", "mode", "model"]
    g = df_all.groupby(keys)
    out = g[["tokens_in", "tokens_out", "cost_usd", "tool_calls", "steps", "wall_time_s"]].mean()
    out = out.add_prefix("mean_")
    out["total_cost_usd"] = g.cost_usd.sum()
    out["n_runs"] = g.size()
    out = out.reset_index()
    out["inference"] = DESCRIPTIVE
    return out


def paired_mode(df_all, cases, cfg, mode_a: str, mode_b: str, conds, label) -> pd.DataFrame:
    """D4 in ``mode_a`` minus D4 in ``mode_b`` on the same variants (EQ2, silent check)."""
    rows = []
    base = df_all[(df_all.model == cfg["primary_model"]) & ~df_all.is_repeat]
    a_df, b_df = base[base["mode"] == mode_a], base[base["mode"] == mode_b]
    for cond in conds:
        for out in ("tbr", "ac1"):
            v = (E.per_case(E.select(a_df, "D4", cond), out) -
                 E.per_case(E.select(b_df, "D4", cond), out)).dropna()
            if len(v):
                rows += desc(f"{label}|{E.cond_label(cond)}|{out}", E.case_frame(v, cases), cfg,
                             arm="D4", condition=E.cond_label(cond), outcome=f"{mode_a}-{mode_b} {out}")
    return pd.DataFrame(rows)


def backbones(df_all, cases, cfg) -> pd.DataFrame:
    rows = []
    base = df_all[(df_all["mode"] == "M2") & ~df_all.is_repeat]
    for model in sorted(set(base.model) - {cfg["primary_model"]}):
        d = base[base.model == model]
        for cond in (("FS", "T2", "high"), ("FSc", "T2", "high"), ("F3", "T1", "high")):
            cf = E.delta_scores(d, cases, "D0", cond, "tbr")
            if len(cf):
                rows += desc(f"BB|{model}|D0|{E.cond_label(cond)}", cf, cfg, model=model, arm="D0",
                             condition=E.cond_label(cond), outcome="delta_tbr")
            cfd = E.did_scores(d, cases, "D4", "D0", cond, "tbr")
            if len(cfd):
                rows += desc(f"BB|{model}|D4-D0|{E.cond_label(cond)}", cfd, cfg, model=model,
                             arm="D4", control="D0", condition=E.cond_label(cond), outcome="did_tbr")
        cfc = E.clean_diff_scores(d, cases, "D4", "D0", "ac1")
        if len(cfc):
            rows += desc(f"BB|{model}|clean D4-D0", cfc, cfg, model=model, arm="D4", control="D0",
                         condition="clean", outcome="ac1")
    return pd.DataFrame(rows)


def eq3(df, cases, cfg) -> pd.DataFrame:
    """EQ3: Delta TBR on D0 (E1 high doses) by fault class, beside D0's clean Avg@5 (review answer
    10: the backbone-A D0 clean run)."""
    rows = []
    clean = E.select(df, "D0", CLEAN)
    fc = cases.set_index("case_id").fault_class.replace("", np.nan).fillna(cases.set_index("case_id").fault)
    for cls in sorted(set(fc.dropna())):
        ids = set(fc[fc == cls].index)
        cav = E.per_case(clean[clean.case_id.isin(ids)], "avg5")
        for fam in ("F1", "F2", "F3", "F4", "FS"):
            cf = E.delta_scores(df, cases, "D0", (fam, "T2", "high"), "tbr")
            sub = cf[cf.case_id.isin(ids)]
            if len(sub):
                r = E.row(f"EQ3|{cls}|{fam}", E.mean_design(sub), cfg, n_cases=len(sub),
                          fault_class=cls, arm="D0", condition=f"{fam}-T2-high",
                          outcome="delta_tbr", stratum="pooled",
                          clean_avg5_d0=float(cav.mean()) if len(cav) else None)
                rows.append(r)
    return pd.DataFrame(rows)


def baro(df_baro: pd.DataFrame | None, cases, cfg) -> pd.DataFrame:
    if df_baro is None or not len(df_baro):
        return pd.DataFrame([{"note": "BARO input not provided"}])
    rows = []
    for cond in conditions_in(df_baro):
        cf = E.delta_scores(df_baro, cases, "BARO", cond, "tbr")
        if len(cf):
            rows += desc(f"BARO|{E.cond_label(cond)}", cf, cfg, arm="BARO", condition=E.cond_label(cond),
                         outcome="delta_tbr")
    return pd.DataFrame(rows)
