"""The CLI on the synthetic fixture: planted values recovered, determinism, guards, missing runs
(plan section 8; review changes 5, 6, 11, 12). SYNTHETIC — NOT A RESULT."""
from __future__ import annotations

import csv
import json
import shutil
from pathlib import Path

import pandas as pd
import pytest

from provrca_bench.scoring import cli, fixture
from provrca_bench.scoring import load as L

REPO = Path(__file__).resolve().parents[1]


def fast_config(tmp: Path) -> Path:
    cfg = json.loads((REPO / "config" / "analysis" / "analysis.json").read_text())
    cfg["bootstrap"].update(B=199, enumerate_max_G=5, bisection_tol=1e-4)
    p = tmp / "analysis_fast.json"
    p.write_text(json.dumps(cfg))
    return p


def run_cli(fx: Path, out: Path, config: Path) -> int:
    return cli.main(["--results", str(fx / "results"), "--sealed", str(fx / "sealed"),
                     "--answers", str(fx / "answers.jsonl"), "--case-table", str(fx / "case_table.csv"),
                     "--config", str(config), "--out", str(out)])


@pytest.fixture(scope="module")
def study(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("synthetic")
    planted = fixture.build(tmp / "fx", "small")
    config = fast_config(tmp)
    assert run_cli(tmp / "fx", tmp / "out1", config) == 0
    return {"tmp": tmp, "fx": tmp / "fx", "out": tmp / "out1", "planted": planted, "config": config}


def table(out, name):
    return pd.read_csv(out / "tables" / name, dtype=str, keep_default_na=False)


def est(t, estimand):
    r = t[t.estimand == estimand]
    assert len(r) == 1, estimand
    return float(r.iloc[0].estimate)


def test_fixture_recovers_the_planted_values(study):
    out, P = study["out"], study["planted"]
    h1 = table(out, "T03_H1.csv")
    for fam in ("F1", "F2", "F3", "F4"):
        assert est(h1, f"H1|{fam}|pooled") == pytest.approx(P[f"H1|{fam}"], abs=1e-9)
    f3 = h1[h1.estimand == "H1|F3|pooled"].iloc[0]
    assert float(f3.non_answer_delta) == pytest.approx(P["H1|F3|non_answer_delta"], abs=1e-9)
    assert h1[h1.estimand == "H1|F1|pooled"].iloc[0].family_decision.startswith("H1 supported")
    assert int(h1[h1.estimand == "H1|F1|pooled"].iloc[0].G) == 12
    assert est(table(out, "T04_H1b.csv"), "H1b|pooled") == pytest.approx(P["H1b"], abs=1e-9)
    h2a = table(out, "T05_H2a.csv")
    assert est(h2a, "H2a|D1-D0|pooled") == pytest.approx(P["H2a|D1-D0"], abs=1e-9)
    assert int(h2a[h2a.estimand == "H2a|D1-D0|pooled"].iloc[0].G) == 5
    assert est(h2a, "H2a|D4-D1|pooled") == pytest.approx(P["H2a|D4-D1"], abs=1e-9)
    h2b = table(out, "T06_H2b.csv")
    for k in ("FS|D4-D0", "FS|D4-D2", "FSc|D4-D0", "FSc|D4-D2"):
        assert est(h2b, f"H2b|{k}|pooled") == pytest.approx(P[f"H2b|{k}"], abs=1e-9)
        assert int(h2b[h2b.estimand == f"H2b|{k}|pooled"].iloc[0].G) == 6       # merged
        assert int(h2b[h2b.estimand == f"H2b|{k}|unmerged"].iloc[0].G) == 7
    assert "p_one_sided" not in h2b.columns or (h2b.p_one_sided == "").all()   # estimation only
    h3 = table(out, "T08_H3.csv")
    assert est(h3, "H3|NI|D4-D0") == pytest.approx(P["H3|NI|D4-D0"], abs=1e-9)
    assert est(h3, "H3|SUP|D4-D3") == pytest.approx(P["H3|SUP|D4-D3"], abs=1e-9)
    assert h3[h3.estimand == "H3|NI|D4-D0"].iloc[0].decision == "noninferior"
    rtr = table(out, "T09_run_to_run.csv").iloc[0]
    assert float(rtr.ac1_diff_signed) == pytest.approx(P["run_to_run_ac1"])
    assert float(rtr.top1_agreement) == pytest.approx(P["top1_agreement"])
    fl = table(out, "T11_flips.csv")
    assert est(fl, "FLIP|D0|F1-T2-high|pooled") == pytest.approx(P["flip|D0|F1-T2-high"], abs=1e-9)
    m1 = table(out, "T26_EQ2_M1_ablation.csv")
    assert all(abs(float(x)) < 1e-9 for x in m1[m1.stratum == "pooled"].estimate)
    di = table(out, "T22_S4_distant.csv")
    for fam in ("F1", "FS"):
        assert est(di, f"S4-DIST|{fam}|pooled") == pytest.approx(P[f"distant|{fam}"], abs=1e-9)
    rq = table(out, "T13_RQ3_metrics.csv")
    def rq3(arm, fam, metric, thr="T2"):
        r = rq[(rq.arm == arm) & (rq.family == fam) & (rq.metric == metric) & (rq.threat == thr)]
        return float(r.iloc[0].estimate)
    for k, v in P.items():
        if k.startswith("RQ3|"):
            _, arm, fam, metric = k.split("|")
            thr = "T1" if fam.endswith("-T1") else "T2"
            assert rq3(arm, fam.split("-")[0], metric, thr) == pytest.approx(v), k
    assert len(table(out, "T17_clean_removal_audit.csv")) == P["clean_removal_rows"]
    runs = table(out, "T01_runs_scored.csv")
    assert set(P["classes_present"]) <= set(runs["class"])
    assert (runs[runs.is_repeat == "True"].shape[0]) > 0


def test_outcome_classes_sum_to_one_in_every_cell(study):
    t = table(study["out"], "T02_outcome_classes.csv")
    cls = ["target", "root", "misdirection", "abstention", "step_cap", "cost_cap", "run_failure"]
    s = t[cls].astype(float).sum(axis=1)
    assert ((s - 1).abs() < 1e-5).all()         # 6-decimal output format


def test_repeats_are_excluded_from_primary_estimates(study):
    runs = table(study["out"], "T01_runs_scored.csv")
    n_primary = ((runs["mode"] == "M2") & (runs.is_repeat == "False") &
                 (runs.model == "gemini/gemini-3.5-flash-lite")).sum()
    report = (study["out"] / "report.md").read_text()
    assert f"runs in primary estimates (backbone A, M2, no repeats): {n_primary}" in report


def test_every_output_carries_the_synthetic_banner(study):
    out = study["out"]
    for p in (out / "tables").glob("*.csv"):
        with open(p) as f:
            header = next(csv.reader(f))
        assert header[0] == "synthetic", p.name
    assert (out / "report.md").read_text().startswith("# SYNTHETIC — NOT A RESULT")
    assert json.loads((out / "outputs.manifest.json").read_text())["synthetic"] is True


def test_sensitivity_tables_have_no_p_values(study):
    for name in ("T25_structure_sensitivity.csv", "T10_effects.csv", "T21_S3_EQ1.csv",
                 "T07_H2b_single_field.csv", "T11_flips.csv"):
        t = table(study["out"], name)
        assert "p_one_sided" not in t.columns or (t.p_one_sided == "").all(), name
        assert set(t.inference) <= {"unadjusted, descriptive"}, name
    s = table(study["out"], "T25_structure_sensitivity.csv")
    merged = s[s.estimand.str.contains("merged")]
    assert set(merged.G.astype(int)) == {11}


def test_reading_h_without_claims_says_so(study):
    t = table(study["out"], "T24_S6_reading_h.csv")
    assert t.iloc[0].status == "claims cache not supplied"


def test_reading_h_reranks_by_veritrail_score():
    """Frozen algorithm (D2 spec section 6): a refuted application claim demotes its service."""
    import numpy as np
    from provrca_bench.scoring.sensitivity import reading_h
    params = {"traces": dict(z_m=20, r_lat=3, e_err=0.1, delta_max=float("inf"), delta_c=float("inf")),
              "logs": dict(z_m=3, r_log=2, n_log=5, delta_max=float("inf"), delta_c=float("inf"))}
    nb = 4
    claims = {"zcum": {"paymentservice": np.zeros(nb), "currencyservice": np.full(nb, 50.0)},
              "callers": {},
              "traces": {"paymentservice": {"rl": np.full(nb, 5.0), "de": np.zeros(nb)},   # claim, no metric: refuted
                         "currencyservice": {"rl": np.full(nb, 5.0), "de": np.zeros(nb)}},  # claim with metric support
              "logs": {}}
    # D0 put payment first; payment's trace claim is refuted, currency's is supported -> currency first
    assert reading_h(["paymentservice", "currencyservice"], claims, params) == ["currencyservice", "paymentservice"]
    # no claims at all: order kept (stable)
    assert reading_h(["emailservice", "adservice"], {"zcum": {}, "traces": {}, "logs": {}, "callers": {}}, params) == ["emailservice", "adservice"]
    assert reading_h([], claims, params) == []


def test_two_runs_give_identical_manifests(study):
    out2 = study["tmp"] / "out2"
    assert run_cli(study["fx"], out2, study["config"]) == 0
    a = json.loads((study["out"] / "outputs.manifest.json").read_text())
    b = json.loads((out2 / "outputs.manifest.json").read_text())
    assert a == b
    assert (study["out"] / "outputs.manifest.json").read_bytes() == (out2 / "outputs.manifest.json").read_bytes()
    assert a["inputs"] and a["outputs"] and a["config_sha256"] and a["code_commit"]


def test_refuses_synthetic_output_under_09_results(study, tmp_path):
    bad = tmp_path / "09-results" / "x"
    assert run_cli(study["fx"], bad, study["config"]) == 2
    assert not (bad / "tables").exists()
    with pytest.raises(RuntimeError):
        fixture.build(tmp_path / "09-results" / "fx")


def test_refuses_to_mix_synthetic_and_real_ids(study, tmp_path):
    with pytest.raises(cli.GuardError):
        cli.check_guards(["SYNTH-S1-x-01", "re2-ob-0001"], tmp_path / "o")
    assert cli.check_guards(["re2-ob-0001"], tmp_path / "09-results") is False
    # end to end: a real case id added to the synthetic case table stops the CLI
    fx = tmp_path / "mixed"
    fx.mkdir()
    for name in ("answers.jsonl", "case_table.csv"):
        shutil.copy(study["fx"] / name, fx / name)
    ct = pd.read_csv(fx / "case_table.csv", dtype=str, keep_default_na=False)
    real = ct.iloc[[0]].copy()
    real["case_id"] = "re2-ob-0001"
    pd.concat([ct, real]).to_csv(fx / "case_table.csv", index=False)
    rc = cli.main(["--results", str(study["fx"] / "results"), "--sealed", str(study["fx"] / "sealed"),
                   "--answers", str(fx / "answers.jsonl"), "--case-table", str(fx / "case_table.csv"),
                   "--config", str(study["config"]), "--out", str(tmp_path / "o")])
    assert rc == 2 and not (tmp_path / "o" / "tables").exists()


def test_missing_ledger_row_stops_and_missing_record_is_a_failure(tmp_path):
    res = tmp_path / "r"
    (res / "runs").mkdir(parents=True)
    (res / "run_map.csv").write_text("run_id,case_id,variant,arm,mode,cell,seed,model\n"
                                     "a,c1,clean,D0,M2,E1,0,m\nb,c1,clean,D4,M2,E2,0,m\n")
    (res / "ledger.csv").write_text("run_id,cell,case_id,arm,seed,model,tokens_in,tokens_out,cost_usd,status\n"
                                    "a,E1/D0/M2/clean,c1,D0,0,m,0,0,0,running\n")
    with pytest.raises(L.MissingRunError):
        L.load_results([res], repeat_cells=["REP"], inputs=L.Inputs())
    (res / "ledger.csv").write_text("run_id,cell,case_id,arm,seed,model,tokens_in,tokens_out,cost_usd,status\n"
                                    "a,E1/D0/M2/clean,c1,D0,0,m,0,0,0,running\n"
                                    "b,E2/D4/M2/clean,c1,D4,0,m,0,0,0,done\n")
    rows = L.load_results([res], repeat_cells=["REP"], inputs=L.Inputs())
    ct = pd.DataFrame([{"case_id": "c1", "stratum": "S1", "template": "t", "root_cause": "x",
                        "cluster": "x", "track": "A", "fault": "cpu", "fault_class": "cpu",
                        "candidates": "", "af2_b_callee": "", "distant_target": ""}])
    idx = pd.DataFrame([{"case_id": "c1", "variant": "clean", "family": "clean", "threat": "",
                         "dose": "", "target": "y", "t1_rc_volume_ratio": "", "af2_b": ""}])
    df = L.build_frame(L.dedupe_retries(rows), case_table=ct, answers={"c1": "x"}, index=idx,
                       caps={"max_steps": 30, "max_cost_usd": 0.1}, distant_regex="-distant-")
    assert set(df["class"]) == {"run_failure"}             # both: no record at all
    exp = tmp_path / "expected.csv"
    exp.write_text("case_id,variant,arm,mode\nc1,clean,D0,M2\nc1,F1-T2-high-1,D0,M2\n")
    with pytest.raises(L.MissingRunError):
        L.load_results([res], repeat_cells=["REP"], inputs=L.Inputs(), expected=exp)


def test_retry_keeps_the_last_done_row():
    rows = [{"case_id": "c", "variant": "clean", "arm": "D0", "mode": "M2", "model": "m",
             "is_repeat": False, "results_index": 0, "ledger_order": i, "ledger_status": s,
             "run_id": f"r{i}"} for i, s in enumerate(["failed", "done", "failed"])]
    out = L.dedupe_retries(rows)
    assert len(out) == 1 and out[0]["run_id"] == "r1" and out[0]["attempts"] == 3


def test_margin_widens_mechanically_from_clean_repeats():
    from provrca_bench.scoring import estimands as E
    cfg = json.loads((REPO / "config" / "analysis" / "analysis.json").read_text())
    rows = []
    for i in range(10):
        cid = f"c{i}"
        for rep, ac1 in ((False, 1), (True, 0 if i < 2 else 1)):     # 2 of 10 flip on repeat
            rows.append({"case_id": cid, "variant": "clean", "family": "clean", "arm": "D4",
                         "mode": "M2", "model": cfg["primary_model"], "is_repeat": rep,
                         "ac1": ac1, "tbr": 0, "top": "x" if ac1 else "y",
                         "class": "root" if ac1 else "misdirection"})
    df = pd.DataFrame(rows)
    cases = pd.DataFrame({"case_id": [f"c{i}" for i in range(10)], "stratum": "S1",
                          "cluster": [f"k{i % 5}" for i in range(10)], "template": "t"})
    r = E.run_to_run(df, cases, cfg)
    # cluster means of the difference: k0 -0.5, k1 -0.5, k2..k4 0 -> -0.2; |.| = 0.2 > 0.05
    assert r["ac1_diff_signed"] == pytest.approx(-0.2)
    assert r["margin"] == pytest.approx(0.2) and r["margin_widened"]
    assert r["clean_discordance"] == pytest.approx(0.2)
