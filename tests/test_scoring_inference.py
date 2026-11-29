"""Estimands and inference on hand-computed toy data (plan section 8; review changes 1, 3, 4, 7,
8, 12)."""
from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from provrca_bench.scoring import estimands as E
from provrca_bench.scoring import inference as I

CFG = {"master_seed": "1", "bootstrap": {"B": 4999, "enumerate_max_G": 7, "bisection_tol": 1e-6,
                                         "min_clusters_for_inference": 5},
       "alpha": {"two_sided_interval": 0.95, "tost_interval": 0.90}}


def toy():
    """2 strata x 3 clusters; cluster sizes unequal so equal and case weights differ."""
    rows = []
    vals = {("S1", "a"): [1, 1], ("S1", "b"): [0, 0, 0, 1], ("S1", "c"): [1],
            ("S2", "d"): [0, 1], ("S2", "e"): [1, 1, 1], ("S2", "f"): [0]}
    for (s, k), vs in vals.items():
        for i, v in enumerate(vs):
            rows.append({"case_id": f"{s}{k}{i}", "stratum": s, "cluster": k,
                         "template": f"{k}_t{i % 2}", "value": float(v)})
    return pd.DataFrame(rows)


def test_equal_weights_by_hand():
    d = E.mean_design(toy())
    # S1 cluster means 1, 0.25, 1 -> 0.75; S2 0.5, 1, 0 -> 0.5; pooled 0.625
    assert d.theta == pytest.approx(0.625)
    assert d.G == 6
    # se by hand: w = 1/6 each; residuals of cluster means about 0.625
    m = np.array([1, .25, 1, .5, 1, 0])
    se = math.sqrt(((m - .625) ** 2 / 36).sum() * 6 / 5)
    assert d.se() == pytest.approx(se)


def test_case_weights_by_hand():
    d = E.mean_design(toy(), weighting="case")
    assert d.theta == pytest.approx(toy().value.mean())        # 9 / 13


def test_did_per_case_keeps_outcomes_together():
    runs = []
    for cid, (a0, c0, a1, c1) in {"x": (1, 0, 0, 0), "y": (1, 1, 1, 0)}.items():
        for arm, att, cln in (("D0", a0, c0), ("D4", a1, c1)):
            for fam, v in (("F1", att), ("clean", cln)):
                runs.append({"case_id": cid, "arm": arm, "family": fam,
                             "threat": "T2" if fam != "clean" else "", "dose": "high" if fam != "clean" else "",
                             "is_distant": False, "tbr": v})
    df = pd.DataFrame(runs)
    cases = pd.DataFrame({"case_id": ["x", "y"], "stratum": ["S1", "S1"], "cluster": ["a", "b"],
                          "template": ["t", "u"]})
    did = E.did_scores(df, cases, "D4", "D0", ("F1", "T2", "high"), "tbr").set_index("case_id").value
    assert did["x"] == -1.0            # (0-0) - (1-0)
    assert did["y"] == 1.0             # (1-0) - (1-1)


def test_merged_cluster_is_one_score_term_with_G_6():
    """Review change 4: S1 and S3 emailservice share one unit, one draw, one squared term."""
    rows = []
    s1 = {"email": 0.9, "pc": 0.2, "rec": 0.4}
    s3 = {"email": 0.1, "ad": 0.5, "cart": 0.3, "curr": 0.7}
    for st, cl in (("S1", s1), ("S3", s3)):
        for k, v in cl.items():
            rows.append({"case_id": f"{st}{k}", "stratum": st, "cluster": k, "template": k, "value": v})
    cf = pd.DataFrame(rows)
    d7 = E.mean_design(cf, units="cluster")
    d6 = E.mean_design(cf, units="merged")
    assert d7.G == 7 and d6.G == 6
    assert d6.theta == pytest.approx(d7.theta)
    w1, w3 = 1 / 6, 1 / 8
    th = d6.theta
    terms = {"email": w1 * (0.9 - th) + w3 * (0.1 - th),
             "pc": w1 * (0.2 - th), "rec": w1 * (0.4 - th),
             "ad": w3 * (0.5 - th), "cart": w3 * (0.3 - th), "curr": w3 * (0.7 - th)}
    se6 = math.sqrt(sum(t ** 2 for t in terms.values()) * 6 / 5)
    assert d6.se() == pytest.approx(se6)
    # squaring the two emailservice pieces separately (the wrong way) gives a different se
    wrong = math.sqrt((sum(t ** 2 for k, t in terms.items() if k != "email")
                       + (w1 * (0.9 - th)) ** 2 + (w3 * (0.1 - th)) ** 2) * 6 / 5)
    assert not math.isclose(d6.se(), wrong)
    # and the bootstrap gives the two components one draw: flipping only that unit's sign
    V = np.ones((1, 6))
    V[0, d6.unit_names.index("email")] = -1
    mu = d6.restricted_means(0.0)
    s = d6.scores(mu)
    assert (V @ s)[0] == pytest.approx(s.sum() - 2 * s[d6.unit_names.index("email")])


def test_vectorised_bootstrap_matches_brute_force():
    rng = np.random.default_rng(0)
    m = rng.random(8)
    unit = np.array([0, 0, 1, 2, 2, 3, 4, 4])
    side = np.array([0, 1, 0, 0, 1, 1, 0, 1])
    c = np.array([.2, -.25, .3, .1, -.25, -.3, .4, -.2])
    d = I.Design(m=m, c=c, side=side, unit=unit, sigma=[1, -1])
    V = I.WEBB[rng.integers(0, 6, (40, 5))]
    tb = I.t_boot_wcr(d, 0.1, V)
    mu = d.restricted_means(0.1)
    u = m - mu[side]
    for v, t in zip(V, tb):
        dd = I.Design(m=mu[side] + v[unit] * u, c=c, side=side, unit=unit, sigma=[1, -1])
        assert t == pytest.approx((dd.theta - 0.1) / dd.se())


def test_same_seed_same_output_and_stable_seed_hashing():
    G = 12
    a = I.draws(G, "H1|F1", master_seed="7", B=500)
    b = I.draws(G, "H1|F1", master_seed="7", B=500)
    c = I.draws(G, "H1|F2", master_seed="7", B=500)
    assert np.array_equal(a, b) and not np.array_equal(a, c)
    assert I.seed_for("H1|F1", "7") == int(
        __import__("hashlib").sha256(b"H1|F17").hexdigest(), 16)
    assert I.draws(4, "x", master_seed="7").shape == (6 ** 4, 4)          # enumeration


def test_enumeration_matches_sampled_p_value_at_G4():
    cf = pd.DataFrame({"case_id": list("abcd"), "stratum": "S", "cluster": list("abcd"),
                       "template": list("abcd"), "value": [0.4, 0.1, 0.35, 0.3]})
    d = E.mean_design(cf)
    V_exact = I.draws(4, "g4", master_seed="1", enumerate_max_G=7)
    rng = np.random.Generator(np.random.PCG64(3))
    V_samp = I.WEBB[rng.integers(0, 6, (200000, 4))]
    p_e = I.p_value(d, 0.0, "greater", V_exact)
    p_s = I.p_value(d, 0.0, "greater", V_samp)
    assert abs(p_e - p_s) < 4 * math.sqrt(p_e * (1 - p_e) / 200000) + 1e-3


def test_interval_inversion_is_consistent_with_the_test():
    cf = toy()
    d = E.mean_design(cf)
    V = I.draws(d.G, "inv", master_seed="1")
    lo, hi = I.invert(d, V, 0.95)
    assert lo < d.theta < hi
    assert I.p_value(d, lo - 1e-3, "greater", V) <= 0.025
    assert I.p_value(d, lo + 1e-3, "greater", V) > 0.025
    assert I.p_value(d, hi + 1e-3, "less", V) <= 0.025


def test_zero_variance_collapses_and_degenerate_G2_is_unbounded():
    cf = pd.DataFrame({"case_id": list("abcdef"), "stratum": "S", "cluster": list("abcdef"),
                       "template": list("abcdef"), "value": [-0.5] * 6})
    r = I.analyse(E.mean_design(cf), "zv", CFG, alternative="less", want_p=True)
    assert r.zero_variance and r.ci95 == pytest.approx((-0.5, -0.5), abs=1e-12)
    assert r.p == pytest.approx(1 / (6 ** 6 + 1), abs=1e-4)
    cf2 = pd.DataFrame({"case_id": list("ab"), "stratum": "S", "cluster": list("ab"),
                        "template": list("ab"), "value": [0.2, 0.6]})
    r2 = I.analyse(E.mean_design(cf2), "g2", CFG, alternative="greater", want_p=True)
    assert r2.G == 2 and math.isinf(r2.ci95[0]) and math.isinf(r2.ci95[1])
    assert "degenerate" in r2.note


def test_holm_by_hand():
    out = I.holm({"F1": 0.010, "F2": 0.020, "F3": 0.012, "F4": 0.30}, 0.05)
    assert out["F1"]["threshold"] == pytest.approx(0.0125) and out["F1"]["reject"]
    assert out["F3"]["threshold"] == pytest.approx(0.05 / 3) and out["F3"]["reject"]
    assert out["F2"]["threshold"] == pytest.approx(0.025) and out["F2"]["reject"]
    assert not out["F4"]["reject"]
    assert out["F1"]["p_holm"] == pytest.approx(0.04)
    assert out["F3"]["p_holm"] == pytest.approx(0.04)          # max(0.04, 3*0.012)
    assert out["F2"]["p_holm"] == pytest.approx(0.04)
    assert out["F4"]["p_holm"] == pytest.approx(0.30)
    stop = I.holm({"a": 0.02, "b": 0.021}, 0.05)                 # 0.02 > 0.025? no: rejects
    assert stop["a"]["reject"] and stop["b"]["reject"]
    stop = I.holm({"a": 0.03, "b": 0.001}, 0.05)
    assert stop["b"]["reject"] and stop["a"]["reject"]
    stop = I.holm({"a": 0.06, "b": 0.001}, 0.05)
    assert stop["b"]["reject"] and not stop["a"]["reject"]


def test_gatekeeping_failed_ni_leaves_superiority_not_tested():
    g = I.gatekeep_h3((-0.08, 0.02), 0.05, (0.01, 0.2))
    assert not g["ni_pass"] and g["ni_wording"] == "noninferiority not shown"
    assert g["sup_status"] == "not tested"
    g = I.gatekeep_h3((-0.03, 0.04), 0.05, (0.01, 0.2))
    assert g["ni_pass"] and g["sup_status"] == "superior"
    g = I.gatekeep_h3((-0.03, 0.04), 0.05, (-0.01, 0.2))
    assert g["sup_status"] == "superiority not shown"


def test_tost_toy():
    assert I.tost((-0.03, 0.04), 0.05)
    assert not I.tost((-0.06, 0.01), 0.05)
    assert not I.tost((-0.01, 0.05), 0.05)


def test_h1b_contrast_one_draw_per_cluster_across_sides():
    cf = pd.DataFrame({"case_id": list("abcdef"), "stratum": "S", "cluster": list("aabbcc"),
                       "template": "t", "value": [0.8, 0.0, 0.6, 0.2, 1.0, 0.0]})
    wrong = pd.Series([True, False, True, False, True, False], index=list("abcdef"))
    d = E.contrast_design(cf, wrong)
    assert d.G == 3
    assert d.theta == pytest.approx((0.8 + 0.6 + 1.0) / 3 - (0.0 + 0.2 + 0.0) / 3)
    # a cluster with only one group contributes to one side only
    wrong2 = pd.Series([True, True, True, False, True, False], index=list("abcdef"))
    d2 = E.contrast_design(cf, wrong2)
    assert d2.G == 3
    assert d2.theta == pytest.approx((0.4 + 0.6 + 1.0) / 3 - (0.2 + 0.0) / 2)


def test_wcu_sensitivity_runs():
    d = E.mean_design(toy())
    V = I.draws(d.G, "wcu", master_seed="1")
    lo, hi = I.wcu(d, V, 0.95)
    assert lo < d.theta < hi


@pytest.mark.slow
@pytest.mark.parametrize("structure", ["measured", "merged6"])
def test_size_and_coverage_under_the_null(structure):
    """Size and 95% coverage under a realistic null, 2,000 simulations (no target value quoted;
    asserts size <= nominal + Monte Carlo error)."""
    from provrca_bench.scoring import power_size as P
    st = P.structure(structure)
    cfg = dict(CFG, bootstrap=dict(CFG["bootstrap"], B=999))
    G = int(st["unit"].max()) + 1
    V = I.draws(G, f"size|{structure}", master_seed="1", B=999)
    rng = np.random.default_rng(11)
    n, rej, cover = 2000, 0, 0
    for _ in range(n):
        pc = np.clip(rng.normal(0.3, 0.06, len(st["sizes"])), 0, 1)
        y = (rng.binomial(st["sizes"], pc) - rng.binomial(st["sizes"], pc)) / st["sizes"]
        d = I.Design(m=y, c=st["weights"], side=np.zeros(len(y), int), unit=st["unit"], sigma=[1.0])
        rej += I.p_value(d, 0.0, "greater", V) < 0.05
        if _ < 200:
            lo, hi = I.invert(d, V, 0.95, tol=1e-4)
            cover += lo <= 0 <= hi
    mc = 3 * math.sqrt(0.05 * 0.95 / n)
    assert rej / n <= 0.05 + mc
    assert cover / 200 >= 0.95 - 3 * math.sqrt(0.05 * 0.95 / 200)
