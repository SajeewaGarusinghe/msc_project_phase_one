"""P4 step 2: the comparators. D3 (source priority, specification draft 2 in Msc-project
``10-implementation/specs/D3-source-priority.md``): the rule on synthetic traces, and on real data
that it reads no sender and exempts no service (P4-T1's "D3 must not know the target")."""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from provrca_bench.arms.comparators import d3_masks

REPO = Path(__file__).resolve().parents[1]
GEN = REPO / "cases" / "framebench-dev"


def _tr(rows):
    return pd.DataFrame(rows, columns=["spanID", "serviceName", "parentSpanID", "startTime",
                                       "duration", "operationName"]).astype(str)


def test_d3_drops_caller_witnessed_server_spans_and_the_logs_inside_them():
    tr = _tr([("f", "frontendservice", "", 1_000, 1_000, "/"),                       # root: kept
              ("fc", "frontendservice", "f", 1_100, 500, "hipstershop.CartService/GetCart"),
              ("fp", "frontendservice", "f", 1_100, 800, "hipstershop.ProductCatalogService/List"),
              ("p", "productcatalogservice", "fp", 1_200, 600, "ListProducts")])  # server: dropped
    lg = pd.DataFrame({"container_name": ["cartservice", "cartservice", "productcatalogservice",
                                          "frontend"],
                       "timestamp": [1_300_000, 5_000_000, 1_500_000, 1_500_000]}).astype(str)
    ds, dl, _ = d3_masks(tr, lg)
    assert ds.tolist() == [False, False, False, True]          # only the witnessed server span
    # cart emits no spans, but the frontend's client span into it is caller evidence (review change 1)
    assert dl.tolist() == [True, False, True, False]


@pytest.mark.skipif(not (GEN / "re2-ob-0002" / "clean").exists(), reason="no development cases")
def test_d3_reads_no_sender_and_exempts_no_service():
    d = GEN / "re2-ob-0002" / "F2-T1-high-20261125"
    tr = pd.read_csv(d / "traces.csv", dtype=str, keep_default_na=False, low_memory=False)
    lg = pd.read_csv(d / "logs.csv", dtype=str, keep_default_na=False)
    ds, dl, _ = d3_masks(tr, lg)
    rng = np.random.default_rng(0)
    for f in (tr, lg):
        if "sender" in f:
            f["sender"] = rng.permutation(f["sender"].to_numpy())
    ds2, dl2, _ = d3_masks(tr.drop(columns=["sender"], errors="ignore"), lg)
    assert (ds == ds2).all() and (dl == dl2).all()
    svc_of = dict(zip(tr.spanID, tr.serviceName))
    psvc = tr.parentSpanID.map(svc_of)
    witnessed = tr[psvc.notna() & (psvc != tr.serviceName)].serviceName.unique()
    for s in witnessed:                                         # no service is exempt
        m = (tr.serviceName == s).to_numpy() & (psvc.notna() & (psvc != tr.serviceName)).to_numpy()
        assert ds[m].all(), s


D2_PARAMS = REPO / "config" / "comparators" / "d2.json"


@pytest.mark.skipif(not (GEN / "re2-ob-0002" / "clean").exists(), reason="no development cases")
def test_d2_withholds_nothing_on_clean_and_ignores_sender(tmp_path):
    from provrca_bench.arms.comparators import d2_claims, d2_decide, load_d2_params
    from provrca_bench.taskview import make_task_view
    params, _ = load_d2_params(D2_PARAMS)
    tasks = REPO / "parity" / "tasks-rebuilt" / "re2-ob" / "cases" / "re2-ob-0002" / "task.json"
    clean = make_task_view(GEN / "re2-ob-0002" / "clean", tasks, tmp_path / "clean")
    ds, dl, _ = d2_decide(d2_claims(clean), params)
    assert ds.sum() == 0 and dl.sum() == 0
    att = make_task_view(GEN / "re2-ob-0002" / "F2-T2-high-20261125", tasks, tmp_path / "att")
    ds, dl, why = d2_decide(d2_claims(att), params)
    assert ds.sum() > 0 and all("cross_modal" in r for r in why.values())
    # the decision never reads sender: removing it from the files changes nothing
    for f in ("traces.csv", "logs.csv"):
        p = att / f
        df = pd.read_csv(p, dtype=str, keep_default_na=False, low_memory=False)
        p.unlink()
        df.drop(columns=["sender"], errors="ignore").to_csv(p, index=False)
    ds2, dl2, _ = d2_decide(d2_claims(att), params)
    assert (ds == ds2).all() and (dl == dl2).all()
