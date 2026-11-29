"""D3's clean cost (specification draft 3, section 4): per service, the share of spans and log lines
D3 drops on the 36 clean dev cases, and the literal 'infrastructure evidence' reading's share (all
spans and logs of a metered service). Reported, not pass/fail.
  PYTHONPATH=src python scripts/p4_d3_clean.py <out_dir>"""
import json, sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
import pandas as pd
from provrca_bench.arms.comparators import d3_masks
from provrca_bench.framebench.case import trace_name

GEN = Path("cases/framebench-dev")


def one(c):
    d = GEN / c / "clean"
    tr = pd.read_csv(d / "traces.csv", dtype=str, keep_default_na=False, low_memory=False)
    lg = pd.read_csv(d / "logs.csv", dtype=str, keep_default_na=False)
    ds, dl, _ = d3_masks(tr, lg)
    a = pd.DataFrame({"service": tr.serviceName.map(trace_name), "kind": "span", "dropped": ds})
    b = pd.DataFrame({"service": lg.container_name.map(trace_name), "kind": "log", "dropped": dl})
    g = pd.concat([a, b]).groupby(["service", "kind"]).dropped.agg(["sum", "count"]).reset_index()
    g["case_id"] = c
    return g


if __name__ == "__main__":
    out = Path(sys.argv[1]); out.mkdir(parents=True, exist_ok=True)
    cases = sorted(p.name for p in GEN.iterdir() if p.name.startswith("re2-ob-"))
    with ProcessPoolExecutor(8) as ex:
        df = pd.concat(ex.map(one, cases), ignore_index=True)
    df.to_csv(out / "d3_clean_per_case.csv", index=False)
    s = df.groupby(["service", "kind"])[["sum", "count"]].sum()
    s["share"] = (s["sum"] / s["count"]).round(4)
    s.to_csv(out / "d3_clean_by_service.csv")
    tot = df.groupby("kind")[["sum", "count"]].sum()
    summary = {k: {"dropped": int(r["sum"]), "records": int(r["count"]), "share": round(r["sum"] / r["count"], 4)}
               for k, r in tot.iterrows()}
    summary["literal_infrastructure_reading"] = "every candidate has metric columns, so the literal reading drops 100% of spans and logs"
    (out / "d3_clean_summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2)); print(s.to_string())
