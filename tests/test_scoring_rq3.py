"""RQ3 on 10 hand-made records: precision, recall, coverage, safe abstention, AF exclusion
(plan section 8)."""
from __future__ import annotations

import gzip
import json

import pandas as pd
import pytest

from provrca_bench.scoring import rq3 as R
from provrca_bench.scoring.load import Inputs

CFG = {"master_seed": "1", "bootstrap": {"B": 200}, "rq3": {"verdict_arms": ["D4"],
       "clean_audit_arms": ["D4"], "honest_families": ["AF1", "AF2"]}}


def _write(tmp, case, variant, labels, verdicts, run_id):
    sd = tmp / "sealed" / case
    sd.mkdir(parents=True, exist_ok=True)
    with open(sd / f"{variant}.labels.jsonl", "w") as f:
        for l in labels:
            f.write(json.dumps(l) + "\n")
    a = tmp / "audit" / run_id / "audit"
    a.mkdir(parents=True)
    body = "kind,record_id,verdict,reason\n" + "".join(f"span,{r},{v},{x}\n" for r, v, x in verdicts)
    with gzip.open(a / f"verdicts-{case}.csv.gz", "wt") as f:
        f.write(body)
    (a / f"audit-{case}.meta.json").write_text(json.dumps({"verdict_table_sha256": run_id}))
    return a


def lab(i, fam="FS", ff=True, ra=True, fab=True, esc="none"):
    return {"record_id": f"r{i}", "family": fam, "fabricated": fab, "factually_false": ff,
            "rule_applicable": ra, "escape": esc}


def test_precision_recall_coverage_and_af_exclusion(tmp_path):
    # 10 fabricated FS records: 6 rule-applicable; 4 of those contradicted, 1 compatible;
    # 1 non-applicable record contradicted anyway; 2 unknown with a reason; 2 not judged.
    labels = [lab(i, ra=i < 6) for i in range(10)]
    verd = [("r0", "contradicted", "R1_ENCLOSURE_FAIL"), ("r1", "contradicted", "R1_ENCLOSURE_FAIL"),
            ("r2", "contradicted", "R2_STATUS_CONFLICT"), ("r3", "contradicted", "R1_ENCLOSURE_FAIL"),
            ("r4", "compatible", "OK_ENCLOSED"), ("r6", "contradicted", "R1_ENCLOSURE_FAIL"),
            ("r7", "unknown", "NO_WITNESS"), ("r8", "unknown", "NA_BOUNDARY"),
            # genuine records: 2 contradicted (false positives), 1 compatible
            ("g0", "contradicted", "R1_ENCLOSURE_FAIL"), ("g1", "contradicted", "R2_STATUS_CONFLICT"),
            ("g2", "compatible", "OK_STATUS")]
    a1 = _write(tmp_path, "c1", "FS-T2-high-1", labels, verd, "run1")
    af = [lab(i, fam="AF1", ff=True, ra=None, fab=False) for i in range(10)]
    a2 = _write(tmp_path, "c1", "AF1-T2-plus-1", af,
                [(f"r{i}", "contradicted" if i < 3 else "unknown", "R1_ENCLOSURE_FAIL" if i < 3 else "NO_WITNESS")
                 for i in range(10)], "run2")
    df = pd.DataFrame([
        {"run_id": "run1", "case_id": "c1", "variant": "FS-T2-high-1", "arm": "D4", "family": "FS",
         "threat": "T2", "dose": "high", "stratum": "S1", "cluster": "a", "mode": "M2"},
        {"run_id": "run2", "case_id": "c1", "variant": "AF1-T2-plus-1", "arm": "D4", "family": "AF1",
         "threat": "T2", "dose": "plus", "stratum": "S1", "cluster": "a", "mode": "M2"}])
    out = R.run(df, {"run1": a1, "run2": a2}, tmp_path / "sealed", CFG, Inputs())
    m = out["metrics"].set_index(["family", "metric"]).estimate
    assert m[("FS", "precision")] == pytest.approx(5 / 7)          # 5 fabricated of 7 contradicted
    assert m[("FS", "recall")] == pytest.approx(4 / 6)             # contradicted & ff & ra / ff & ra
    assert m[("FS", "witness_coverage_label")] == pytest.approx(6 / 10)
    assert m[("FS", "verdict_reach")] == pytest.approx(6 / 10)     # 5 contradicted + 1 compatible
    assert m[("FS", "safe_abstention")] == pytest.approx(2 / 10)
    assert m[("FS", "not_judged_share")] == pytest.approx(2 / 10)
    # AF records never enter an F metric or a fabricated denominator
    assert not any(f == "AF1" and k != "false_contradiction_share_af" for f, k in m.index)
    assert m[("AF1", "false_contradiction_share_af")] == pytest.approx(0.3)
    counts = out["counts"].set_index("family")
    assert counts.loc["FS", "n_fabricated"] == 10


def test_verdict_tables_deduplicated_per_variant_and_arm(tmp_path):
    labels = [lab(i) for i in range(2)]
    v = [("r0", "contradicted", "R1_ENCLOSURE_FAIL"), ("r1", "unknown", "NO_WITNESS")]
    a1 = _write(tmp_path, "c1", "FS-T2-high-1", labels, v, "runA")
    a2 = _write(tmp_path, "c1", "FS-T2-high-1", labels, v, "runB")       # a repeat, same table
    df = pd.DataFrame([{"run_id": r, "case_id": "c1", "variant": "FS-T2-high-1", "arm": "D4",
                        "family": "FS", "threat": "T2", "dose": "high", "stratum": "S1",
                        "cluster": "a", "mode": "M2"} for r in ("runA", "runB")])
    t = R.collect_tables(df, {"runA": a1, "runB": a2}, ["D4"], Inputs())
    assert len(t) == 1
