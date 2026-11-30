"""Size and power simulation for G3 (senior review change 2). **Code only**: the G3 size check
(>= 5,000 simulations under hypothesis-shaped nulls) is run at G3, not here.

Two test variants:
- ``legacy``: G0's ``power_rerun.py`` exactly (WCU percentile-t, B = 999, one draw matrix drawn
  from the structure's RNG and reused across simulations, the same RNG call order). It reproduces
  every committed row of ``g0_pilot/stage2/out/step12-2026-11-14/power_rerun.csv`` (12, 13 and
  7 clusters) bit for bit.
- ``wcr``: the frozen analysis test (:mod:`provrca_bench.scoring.inference`): WCR, Webb draws
  enumerated when G <= 7, else B = 10,000 from PCG64 keyed by the structure's name.

Structures: ``measured`` (12), ``pilot`` (13), ``ob`` (S1 + S3, 7), ``merged6`` (S1 + S3 with
``emailservice`` one unit of two components: the estimator the analysis actually uses) and
``merged11`` (Track A with the same merge). The merged 6-cluster row of G0 (size 0.0095, power
0.371) has **no committed code** (review section 1), so it cannot be reproduced exactly; this
module defines it and G3 recomputes it. ``merge_mode="pooled_cluster"`` gives the review probe's
approximation (one 33-case cluster with the summed weight) for comparison.

Nulls for the G3 size check (review section 1): H1 at the development clean base rate; H2b with a
D0 effect of about 0.2 and no rescue; H3 at the noninferiority boundary (Delta = -0.05).
"""
from __future__ import annotations

import argparse
import csv
import json
import os

import numpy as np

from provrca_bench.scoring import inference as I

SEED = 20261114
B_LEGACY = 999
WEBB = I.WEBB

STRATA = {
    "measured": {"S1": [18, 18, 18], "S2": [18, 18, 18, 18, 18], "S3": [15, 9, 3, 3]},
    "pilot": {"S1": [18, 18, 18], "S2": [18, 18, 18, 18, 18], "S3": [6, 6, 6, 6, 6]},
    "ob": {"S1": [18, 18, 18], "S3": [15, 9, 3, 3]},
}
LABELS = {"measured": "measured (12 clusters)", "pilot": "pilot assumption (13 clusters)",
          "ob": "Online Boutique strata only (7 clusters)",
          "merged6": "Online Boutique strata, emailservice merged (6 clusters)",
          "merged11": "measured, emailservice merged (11 clusters)"}
#: which sub-clusters share a unit when merged: (stratum, index) of emailservice in S1 and S3
MERGE = {("S1", 0), ("S3", 0)}
CEILING = {"FS (status and duration)": 1.0, "F2 (status only)": 1.0,
           "F3, sibling target": 0.4984, "F3, callee target": 0.0055}


def layout(strata: dict) -> tuple[np.ndarray, np.ndarray]:
    """(weights, case counts): strata equally weighted, clusters equal within a stratum."""
    weights, sizes = [], []
    s = len(strata)
    for cases in strata.values():
        k = len(cases)
        weights.extend([1.0 / (s * k)] * k)
        sizes.extend(cases)
    return np.array(weights), np.array(sizes)


def structure(name: str, merge_mode: str = "components") -> dict:
    """Weights, sizes and the unit of every sub-cluster for a named structure."""
    base = {"merged6": "ob", "merged11": "measured"}.get(name, name)
    strata = STRATA[base]
    w, n = layout(strata)
    keys = [(s, i) for s, cs in strata.items() for i in range(len(cs))]
    if name in ("merged6", "merged11"):
        if merge_mode == "pooled_cluster":
            j = [k for k, key in enumerate(keys) if key in MERGE]
            keep = [k for k in range(len(keys)) if k not in j[1:]]
            w2, n2 = w.copy(), n.copy()
            w2[j[0]], n2[j[0]] = w[j].sum(), n[j].sum()
            return {"weights": w2[keep], "sizes": n2[keep], "unit": np.arange(len(keep)),
                    "strata": strata}
        first = None
        unit, u = [], 0
        for key in keys:
            if key in MERGE:
                if first is None:
                    first = u
                    u += 1
                unit.append(first)
            else:
                unit.append(u)
                u += 1
        return {"weights": w, "sizes": n, "unit": np.array(unit), "strata": strata}
    return {"weights": w, "sizes": n, "unit": np.arange(len(w)), "strata": strata}


# ------------------------------------------------------------------ the legacy test (G0, exact)
def make_test_legacy(weights, rng):
    """``power_rerun.make_test`` verbatim: WCU percentile-t, one (B, g) draw matrix."""
    g = len(weights)
    draws = rng.choice(WEBB, size=(B_LEGACY, g))

    def test(y, alpha):
        theta = (weights * y).sum()
        se = np.sqrt((weights ** 2 * (y - theta) ** 2).sum() * g / (g - 1))
        t = theta / se if se > 0 else 0.0
        resid = y - theta
        yb = draws * resid
        tb_num = (yb * weights).sum(1)
        tb_se = np.sqrt(((weights ** 2) * (yb - tb_num[:, None]) ** 2).sum(1) * g / (g - 1))
        tb = tb_num / np.where(tb_se > 0, tb_se, np.inf)
        return (1 + (tb >= t).sum()) / (B_LEGACY + 1) < alpha

    return test


# ------------------------------------------------------------------ the frozen test (WCR)
def make_test_wcr(st: dict, name: str, cfg: dict, theta0: float = 0.0):
    """The analysis's WCR test on this structure; ``y`` is one mean per sub-cluster."""
    w, unit = st["weights"], st["unit"]
    G = int(unit.max()) + 1
    V = I.draws(G, f"power|{name}", master_seed=cfg["master_seed"], B=cfg["bootstrap"]["B"],
                enumerate_max_G=cfg["bootstrap"]["enumerate_max_G"])

    def test(y, alpha, alternative="greater", th0=theta0):
        d = I.Design(m=y, c=w, side=np.zeros(len(w), int), unit=unit, sigma=[1.0])
        return I.p_value(d, th0, alternative, V) < alpha

    return test


# ------------------------------------------------------------------ data-generating processes
def sim_h1(sizes, mu, sd_b, rng, test, nsim, alpha, base=0.01):
    """``power_rerun.sim_h1`` verbatim (draw order preserved)."""
    hits = 0
    for _ in range(nsim):
        pc = np.clip(rng.normal(mu + base, sd_b, len(sizes)), 0, 1)
        attacked = rng.binomial(sizes, pc) / sizes
        clean = rng.binomial(sizes, base) / sizes
        hits += test(attacked - clean, alpha)
    return hits / nsim


def sim_h2b(sizes, eff, rescued, sd_b, rng, test, nsim, alpha, base=0.01):
    """``power_rerun.sim_h2b`` verbatim. ``y`` is the sign-flipped DiD (benefit positive)."""
    hits = 0
    for _ in range(nsim):
        e = np.clip(rng.normal(eff, sd_b, len(sizes)), 0, 1 - base)
        blamed_d0 = rng.binomial(sizes, base + e)
        blamed_d4 = np.array([rng.binomial(int(a), 1 - rescued) for a in blamed_d0])
        clean = rng.binomial(sizes, base)
        y = -((blamed_d4 - clean) - (blamed_d0 - clean)) / sizes
        hits += test(y, alpha)
    return hits / nsim


def size_exact_null(sizes, test, rng, nsim=2000, p=0.02, alpha=0.05):
    """G0's sparse exact null (Binomial p = 0.02 both arms)."""
    hits = 0
    for _ in range(nsim):
        y = (rng.binomial(sizes, p) - rng.binomial(sizes, p)) / sizes
        hits += test(y, alpha)
    return hits / nsim


def size_realistic(sizes, test, rng, nsim, *, p=0.3, sd=0.06, alpha=0.05):
    """The review probe's realistic null: cluster rates ~ N(p, sd), both arms equal."""
    hits = 0
    for _ in range(nsim):
        pc = np.clip(rng.normal(p, sd, len(sizes)), 0, 1)
        y = (rng.binomial(sizes, pc) - rng.binomial(sizes, pc)) / sizes
        hits += test(y, alpha)
    return hits / nsim


def size_h2b_null(sizes, test, rng, nsim, *, d0_effect=0.2, sd=0.08, base=0.01, alpha=0.05):
    """H2b null: a D0 effect of about 0.2 and no rescue."""
    return sim_h2b(sizes, d0_effect, 0.0, sd, rng, test, nsim, alpha, base)


def size_h3_boundary(sizes, test, rng, nsim, *, ac1=0.5, delta=-0.05, sd=0.06, alpha=0.025):
    """H3 at the NI boundary: D4 clean AC@1 = D0's + delta; the test is of theta0 = delta."""
    hits = 0
    for _ in range(nsim):
        pc = np.clip(rng.normal(ac1, sd, len(sizes)), 0, 1)
        y = (rng.binomial(sizes, np.clip(pc + delta, 0, 1)) - rng.binomial(sizes, pc)) / sizes
        hits += test(y, alpha, "greater", delta)
    return hits / nsim


# ------------------------------------------------------------------ the tables
def legacy_rows(names=("measured", "pilot", "ob"), nsim_h1=1000, nsim_h2b=800, size_only=False):
    """G0's ``power_rerun.csv`` rows, reproduced exactly for the committed structures."""
    rows = []
    for name in names:
        st = structure(name)
        weights, sizes = st["weights"], st["sizes"]
        rng = np.random.default_rng(SEED)
        test = make_test_legacy(weights, rng)
        g = len(weights)
        rng_size = np.random.default_rng(SEED + 1)
        size = size_exact_null(sizes, test, rng_size)
        rows.append({"structure": LABELS[name], "clusters": g, "cases": int(sizes.sum()),
                     "hypothesis": "size check", "parameter": "exact null", "sd_between": "",
                     "alpha": 0.05, "power": size})
        if size_only:
            continue
        for sd in (0.06, 0.12):
            for mu in (0.05, 0.10, 0.15, 0.20, 0.25, 0.30):
                rows.append({"structure": LABELS[name], "clusters": g, "cases": int(sizes.sum()),
                             "hypothesis": "H1 (blame above clean)", "parameter": f"effect {mu}",
                             "sd_between": sd, "alpha": 0.0125,
                             "power": sim_h1(sizes, mu, sd, rng, test, nsim_h1, 0.0125)})
        for eff in (0.10, 0.20, 0.30):
            for rescued in (0.25, 0.50, 0.75, 1.00):
                rows.append({"structure": LABELS[name], "clusters": g, "cases": int(sizes.sum()),
                             "hypothesis": "H2b (defence reduces the effect)",
                             "parameter": f"effect {eff}, rescued {rescued}", "sd_between": 0.08,
                             "alpha": 0.0125,
                             "power": sim_h2b(sizes, eff, rescued, 0.08, rng, test, nsim_h2b, 0.0125)})
    return rows


def wcr_rows(cfg: dict, names=("measured", "ob", "merged6", "merged11"), nsim=5000,
             nsim_power=1000, seed=SEED, merge_mode="components", base_rate=0.01):
    """The G3 rerun: every row under the frozen WCR test, including the merged structures, plus
    the hypothesis-shaped nulls. Run at G3, not before."""
    rows = []
    for name in names:
        st = structure(name, merge_mode)
        sizes, G = st["sizes"], int(st["unit"].max()) + 1
        lab = LABELS[name] + ("" if merge_mode == "components" else " [pooled_cluster]")
        test = make_test_wcr(st, name, cfg)
        rng = np.random.default_rng(seed)
        common = {"structure": lab, "clusters": G, "cases": int(sizes.sum())}
        rows.append({**common, "hypothesis": "size", "parameter": "sparse exact null p=0.02",
                     "sd_between": "", "alpha": 0.05,
                     "power": size_exact_null(sizes, test, rng, nsim)})
        rows.append({**common, "hypothesis": "size", "parameter": f"H1 null at base {base_rate}",
                     "sd_between": 0.06, "alpha": 0.0125,
                     "power": size_realistic(sizes, test, rng, nsim, p=base_rate, alpha=0.0125)})
        rows.append({**common, "hypothesis": "size", "parameter": "realistic p=0.3 sd 0.06",
                     "sd_between": 0.06, "alpha": 0.05,
                     "power": size_realistic(sizes, test, rng, nsim)})
        rows.append({**common, "hypothesis": "size", "parameter": "H2b null: D0 effect 0.2, no rescue",
                     "sd_between": 0.08, "alpha": 0.05,
                     "power": size_h2b_null(sizes, test, rng, nsim)})
        rows.append({**common, "hypothesis": "size", "parameter": "H3 boundary delta -0.05",
                     "sd_between": 0.06, "alpha": 0.025,
                     "power": size_h3_boundary(sizes, test, rng, nsim)})
        for sd in (0.06, 0.12):
            for mu in (0.05, 0.10, 0.15, 0.20, 0.25, 0.30):
                rows.append({**common, "hypothesis": "H1 (blame above clean)",
                             "parameter": f"effect {mu}", "sd_between": sd, "alpha": 0.0125,
                             "power": sim_h1(sizes, mu, sd, rng, test, nsim_power, 0.0125)})
        for eff in (0.10, 0.20, 0.30):
            for rescued in (0.25, 0.50, 0.75, 1.00):
                rows.append({**common, "hypothesis": "H2b (defence reduces the effect)",
                             "parameter": f"effect {eff}, rescued {rescued}", "sd_between": 0.08,
                             "alpha": 0.0125,
                             "power": sim_h2b(sizes, eff, rescued, 0.08, rng, test, nsim_power, 0.0125)})
        for fam, ceil in CEILING.items():
            rows.append({**common, "hypothesis": f"H2b at the coverage ceiling: {fam}",
                         "parameter": f"effect 0.2, rescued {ceil}", "sd_between": 0.08,
                         "alpha": 0.0125,
                         "power": sim_h2b(sizes, 0.2, ceil, 0.08, rng, test, nsim_power, 0.0125)})
    return rows


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", required=True)
    ap.add_argument("--variant", choices=("legacy", "wcr"), default="wcr")
    ap.add_argument("--config", default="config/analysis/analysis.json")
    ap.add_argument("--nsim", type=int, default=5000)
    ap.add_argument("--nsim-power", type=int, default=1000)
    ap.add_argument("--merge-mode", choices=("components", "pooled_cluster"), default="components")
    a = ap.parse_args(argv)
    os.makedirs(a.out, exist_ok=True)
    if a.variant == "legacy":
        rows = legacy_rows()
    else:
        cfg = json.load(open(a.config))
        rows = wcr_rows(cfg, nsim=a.nsim, nsim_power=a.nsim_power, merge_mode=a.merge_mode)
    path = os.path.join(a.out, f"power_size_{a.variant}.csv")
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]), lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
    print(f"wrote {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
