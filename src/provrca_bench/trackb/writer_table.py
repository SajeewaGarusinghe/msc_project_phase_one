"""Track B writer table, in the style of B.10 (G0 step 11a ``column_writer_map.csv``): for every
metric column of a converted Track B case, which writer produced it (increment 3).

Two kinds of evidence per column:
* **identity**: each ``simple_metrics.csv`` column equals, timestamp for timestamp, one
  ``metrics.csv`` column (the B.10 test, here by construction of the query files, checked anyway);
* **writer**: the Prometheus series behind the column's query, grouped by the ``job`` that scraped
  them over the capture window. ``envoy-stats`` is pilot-agent's :15020 endpoint of the pod's
  ``istio-proxy`` sidecar (Envoy stats; Istio's app-metrics merge is off, so no application series
  arrive through it); ``kubernetes-nodes-cadvisor`` is the kubelet's cAdvisor. No query reads an
  application-written series: Prometheus's annotation-driven jobs are disabled (increment 1), so
  an application cannot get its own metrics scraped.

  python -m provrca_bench.trackb.writer_table --case CASE --prom-url URL --start S --end E --out DIR
"""
from __future__ import annotations

import argparse
import csv
import json
import re
from pathlib import Path

import pandas as pd
import requests

REPO = Path(__file__).resolve().parents[3]
QDIR = REPO / "trackb" / "prometheus"
WRITERS = {
    "envoy-stats": ("Envoy sidecar (istio-proxy) of the destination pod, reporter=destination",
                    "the callee pod's sidecar proxy measures each request it terminates; the "
                    "service process cannot write these series (no merge, no annotation scrape)"),
    "kubernetes-nodes-cadvisor": ("kubelet / cAdvisor on the node",
                                  "cgroup accounting read by the kubelet; the container's own "
                                  "process never writes it"),
    "node-exporter": ("node-exporter DaemonSet in `monitoring` (hostNetwork, reads the node's "
                      "/proc and /sys)", "kernel counters of the node, read by an infrastructure "
                      "pod in a namespace `ob` cannot reach; no application writes them"),
}


def metric_names(query: str) -> list[str]:
    return sorted(set(re.findall(r"\b((?:container|istio|node)_[A-Za-z_]+)\{", query)))


def jobs_of(url: str, metric: str, start: int, end: int) -> dict[str, int]:
    # node_* series are per node, not per namespace (increment 5)
    sel = "" if metric.startswith("node_") else 'namespace="ob"'
    q = f'count by (job) (count_over_time({metric}{{{sel}}}[{end - start}s]))'
    r = requests.get(url.rstrip("/") + "/api/v1/query", params={"query": q, "time": end}, timeout=60)
    r.raise_for_status()
    return {x["metric"].get("job", ""): int(float(x["value"][1])) for x in r.json()["data"]["result"]}


def identical(a: pd.Series, b: pd.Series) -> bool:
    return bool(((a == b) | (a.isna() & b.isna())).all())


def build(case, url, start, end) -> tuple[list[dict], dict]:
    case = Path(case)
    qm = json.loads((QDIR / "queries-metrics.json").read_text())
    qs = json.loads((QDIR / "queries-simple.json").read_text())
    m = pd.read_csv(case / "metrics.csv")
    s = pd.read_csv(case / "simple_metrics.csv")
    m, s = m.set_index("time"), s.set_index("time")
    jobs_cache: dict[str, dict] = {}
    src_family = {name: next(k for k, v in qm.items() if v == spec) for name, spec in qs.items()}
    rows = []
    for fname, cols in (("simple_metrics.csv", s.columns), ("metrics.csv", m.columns)):
        for col in cols:
            svc, family = col.split("_", 1)
            spec = (qs if fname == "simple_metrics.csv" else qm)[family]
            mets = metric_names(spec["query"])
            for x in mets:
                if x not in jobs_cache:
                    jobs_cache[x] = jobs_of(url, x, start, end)
            sel_job = sorted(set(re.findall(r'job="([^"]+)"', spec["query"])))
            row = {"file": fname, "column": col, "service": svc, "family": family,
                   "prometheus_metrics": "|".join(mets), "query_job_filter": "|".join(sel_job),
                   "jobs_with_series_in_ob": json.dumps({x: jobs_cache[x] for x in mets}),
                   "writer": "; ".join(WRITERS[j][0] for j in sel_job),
                   "writer_evidence": "; ".join(WRITERS[j][1] for j in sel_job),
                   "non_null_fraction": round(float((s if fname == 'simple_metrics.csv' else m)[col].notna().mean()), 4)}
            if fname == "simple_metrics.csv":
                src = f"{svc}_{src_family[family]}"
                row["metrics_source_column"] = src
                row["identical_to_source"] = src in m.columns and identical(s[col], m[src].reindex(s.index))
            rows.append(row)
    fam = {}
    for r in rows:
        if r["file"] != "simple_metrics.csv":
            continue
        f = fam.setdefault(r["family"], {"services": [], "source_family": src_family[r["family"]],
                                         "writer": r["writer"], "all_identical": True})
        f["services"].append(r["service"])
        f["all_identical"] &= bool(r["identical_to_source"])
    summary = {"families": fam, "jobs_by_metric": jobs_cache,
               "frontend-external_columns": [r["column"] for r in rows if r["service"] == "frontend-external"],
               "application_written_columns": [r["column"] for r in rows
                                               if r["query_job_filter"] not in WRITERS]}
    return rows, summary


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--case", required=True)
    ap.add_argument("--prom-url", required=True)
    ap.add_argument("--start", type=int, required=True)
    ap.add_argument("--end", type=int, required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    rows, summary = build(a.case, a.prom_url, a.start, a.end)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    keys = sorted({k for r in rows for k in r}, key=lambda k: list(rows[0]).index(k) if k in rows[0] else 99)
    with open(out / "trackb_column_writer_map.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        w.writerows(rows)
    (out / "trackb_writer_summary.json").write_text(json.dumps(summary, indent=1, default=str))
    print(json.dumps(summary["families"], indent=1, default=str))


if __name__ == "__main__":
    main()
