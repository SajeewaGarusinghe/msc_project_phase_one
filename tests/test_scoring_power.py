"""power_size: reproduces G0's committed power table rows exactly and defines the merged
structures (review change 2). The G3 size check itself is not run here."""
from __future__ import annotations

import csv
import json
from pathlib import Path

import numpy as np
import pytest

from provrca_bench.scoring import power_size as P

G0 = Path("/home/opc/g0_pilot/stage2/out/step12-2026-11-14/power_rerun.csv")
REPO = Path(__file__).resolve().parents[1]


def test_legacy_size_rows_reproduce_g0_exactly():
    got = {r["structure"]: r["power"] for r in P.legacy_rows(size_only=True)}
    assert got["measured (12 clusters)"] == 0.044
    assert got["pilot assumption (13 clusters)"] == 0.0515
    assert got["Online Boutique strata only (7 clusters)"] == 0.026


def test_merged_structures():
    s6 = P.structure("merged6")
    assert int(s6["unit"].max()) + 1 == 6 and len(s6["weights"]) == 7
    assert s6["weights"].sum() == pytest.approx(1.0)
    assert s6["unit"][0] == s6["unit"][3]                      # S1 and S3 emailservice share a unit
    s11 = P.structure("merged11")
    assert int(s11["unit"].max()) + 1 == 11
    pc = P.structure("merged6", "pooled_cluster")
    assert list(pc["sizes"]) == [33, 18, 18, 9, 3, 3]


def test_wcr_test_callable_on_every_structure():
    cfg = json.loads((REPO / "config" / "analysis" / "analysis.json").read_text())
    cfg["bootstrap"]["B"] = 199
    rng = np.random.default_rng(0)
    for name in ("measured", "ob", "merged6", "merged11"):
        st = P.structure(name)
        test = P.make_test_wcr(st, name, cfg)
        y = rng.normal(0.3, 0.05, len(st["sizes"]))
        assert test(y, 0.05) in (True, False)


@pytest.mark.slow
@pytest.mark.skipif(not G0.exists(), reason="G0 output not on this machine")
def test_legacy_reproduces_the_whole_g0_power_table():
    with open(G0) as f:
        want = list(csv.DictReader(f))
    got = P.legacy_rows()
    assert len(got) == len(want)
    for g, w in zip(got, want):
        assert g["structure"] == w["structure"] and g["parameter"] == w["parameter"]
        assert float(g["power"]) == pytest.approx(float(w["power"]), abs=1e-12)
