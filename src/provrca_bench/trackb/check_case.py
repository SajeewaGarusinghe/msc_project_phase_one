"""Check that a converted Track B case loads and has RE2-OB's shape (increment 3).

* every file of the RE2 layout is there; row counts and time ranges;
* **no record starts outside the case's own window** (K40, decided 13 Dec 2026): every
  ``logs.csv`` ``timestamp`` and every ``traces.csv`` ``startTime`` lies in
  ``[min(metrics.time), max(metrics.time)]``. The three ranges were printed in every case file
  from the beginning and never compared, which is how 4.23 % of log rows and 3.89 % of spans from
  outside the window survived into accepted cases; this check is the comparison. It reads
  ``timestamp`` and ``startTime``, never ``time``, which is RE2 wall-clock text and Track B epoch
  seconds (``contracts``);
* span ids unique; every span and log line has a sender; every span's sender is a mapped
  deployment (no UNATTRIBUTED, no attacker-pod) and is entitled to the span's claim under the
  closed Track B sender map (a clean capture has 0 ATTR_MISMATCH);
* metric columns compared with RE2-OB's headers (trackb/prometheus/re2-ob-headers/);
* it loads with ``provrca_bench.framebench.case.CleanCase`` and with RCAEval's
  ``agent.toolkit.CaseToolkit`` over a task view built as ``rcaeval-agent export`` builds one.

  python -m provrca_bench.trackb.check_case CASE_DIR  -> JSON, "result": pass|fail
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pandas as pd

from provrca_bench.provrca import attribution as attr
from provrca_bench.trackb.g1 import load_sender_map
from provrca_bench.trackb import window as win

REPO = Path(__file__).resolve().parents[3]
HEADERS = REPO / "trackb" / "prometheus" / "re2-ob-headers"
LAYOUT = ["metrics.csv", "simple_metrics.csv", "traces.csv", "logs.csv", "inject_time.txt",
          "logts.csv", "tracets_err.csv", "tracets_lat.csv", "cluster_info.json"]


def _header(path):
    return pd.read_csv(path, nrows=0).columns.tolist()


def _cmp(ours, re2):
    o, r = set(ours) - {"time"}, set(re2) - {"time"}
    fam = lambda cols: {c.split("_", 1)[1] for c in cols}  # noqa: E731
    return {"n_ours": len(o), "n_re2": len(r), "common": len(o & r),
            "missing_vs_re2": sorted(r - o), "extra_vs_re2": sorted(o - r),
            "families_missing": sorted(fam(r) - fam(o)), "families_extra": sorted(fam(o) - fam(r))}


def toolkit_check(case: Path) -> dict:
    from RCAEval.agent.export import (ANSWER_FORMAT, EXTRA_FILES, SCHEMA_VERSION,
                                      STANDARD_LENGTH, candidate_indicators)
    from RCAEval.agent.toolkit import CaseToolkit
    from RCAEval.benchmark.scoring import to_service

    tmp = Path(tempfile.mkdtemp(prefix="trackb-taskview-"))
    try:
        shutil.copyfile(case / "simple_metrics.csv", tmp / "metrics.csv")
        files = {"metrics": "metrics.csv"}
        for name, src in EXTRA_FILES.items():
            if (case / src).exists():
                shutil.copyfile(case / src, tmp / name)
                files[os.path.splitext(name)[0]] = name
        inject = int((case / "inject_time.txt").read_text().strip())
        ind = candidate_indicators(case / "simple_metrics.csv")
        half = STANDARD_LENGTH * 60 // 2
        task = {"schema_version": SCHEMA_VERSION, "case_id": "trackb-ob-clean-0001",
                "dataset": "trackb-ob", "system": "Online Boutique", "inject_time": inject,
                "standard_window": {"start": inject - half, "end": inject + half}, "files": files,
                "candidate_services": sorted({to_service(c) for c in ind}),
                "candidate_indicators": ind, "answer_format": ANSWER_FORMAT}
        (tmp / "task.json").write_text(json.dumps(task, indent=2))
        tk = CaseToolkit(str(tmp))
        calls = [("describe_case", {}), ("list_metrics", {}),
                 ("get_metric", {"name": "frontend-external_workload"}),
                 ("get_metric", {"name": "checkoutservice_latency"}),   # the toolkit renames _latency-90 as main.py does
                 ("rank_anomalies", {"modality": "metrics", "top_k": 5}),
                 ("rank_anomalies", {"modality": "logs", "top_k": 5}),
                 ("rank_anomalies", {"modality": "trace_latency", "top_k": 5}),
                 ("rank_anomalies", {"modality": "trace_errors", "top_k": 5}),
                 ("search_logs", {"service": "frontend", "limit": 3}),
                 ("trace_summary", {"top_k": 5}), ("call_graph", {})]
        out = {}
        for name, args in calls:
            r = tk.call(name, args)
            key = name + ("(" + ",".join(f"{v}" for v in args.values()) + ")" if args else "")
            out[key] = {"ok": "error" not in r, **({"error": r["error"]} if "error" in r else {})}
        desc = tk.call("describe_case")
        return {"calls": out, "candidate_services": task["candidate_services"],
                "n_candidate_indicators": len(ind), "telemetry": sorted(desc.get("telemetry", {})),
                "call_graph": tk.call("call_graph")}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def cleancase_check(case: Path) -> dict:
    from provrca_bench.framebench.case import CleanCase
    inject = int((case / "inject_time.txt").read_text().strip())
    cols = [c for c in _header(case / "simple_metrics.csv") if c != "time"]
    task = {"inject_time": inject, "standard_window": {"start": inject - 600, "end": inject + 600},
            "candidate_services": sorted({c.split("_")[0] for c in cols})}
    cc = CleanCase(case_id="trackb-ob-clean-0001", case_dir=case, task=task, root_cause="",
                   fault="none", template="clean")
    sp = cc.spans
    edges, info = cc.call_edges
    return {"candidates": cc.candidates, "spans": len(sp), "server_spans": int(sp.is_server.sum()),
            "edges": sorted(f"{a}>{b}" for a, b in cc.edges),
            "call_edges": sorted(f"{a}>{b}" for a, b in edges),
            "call_edges_info": {k: v for k, v in info.items() if not isinstance(v, (list, dict))} if isinstance(info, dict) else str(info),
            "log_containers": sorted(cc.log_containers),
            "p95_ratio_checkoutservice": cc.p95_ratio("checkoutservice")}


def check(case_dir) -> dict:
    case = Path(case_dir)
    res: dict = {"case_dir": str(case), "checks": {}}
    ck = res["checks"]
    present = {f: (case / f).exists() for f in LAYOUT}
    ck["re2_layout_complete"] = all(present.values())
    rows = {}
    for f in LAYOUT:
        if f.endswith(".csv") and present[f]:
            with open(case / f) as fh:
                rows[f] = sum(1 for _ in fh) - 1
    res["rows"] = rows
    res["files"] = {p.name: p.stat().st_size for p in sorted(case.iterdir())}
    inject = int((case / "inject_time.txt").read_text().strip())
    res["inject_time"] = inject

    t = pd.read_csv(case / "traces.csv", dtype={"spanID": str, "parentSpanID": str},
                    keep_default_na=False, low_memory=False)
    smap = load_sender_map()
    ck["span_ids_unique"] = not t.spanID.duplicated().any()
    ck["every_span_has_sender"] = bool((t.sender.astype(str) != "").all())
    ck["every_span_sender_mapped"] = bool(t.sender.isin(set(smap)).all())
    why = attr.span_rejections(t, smap)
    ck["clean_spans_0_ATTR_MISMATCH"] = int((why != attr.ACCEPTED).sum()) == 0
    res["traces"] = {"by_sender": t.sender.value_counts().to_dict(),
                     "by_service": t.serviceName.value_counts().to_dict(),
                     "time_range": [int(t.time.min()), int(t.time.max())],
                     "startTime_range_us": [int(t.startTime.astype("int64").min()),
                                            int(t.startTime.astype("int64").max())],
                     "attr_rejections": int((why != attr.ACCEPTED).sum())}
    lg = pd.read_csv(case / "logs.csv", usecols=["time", "timestamp", "container_name", "sender"],
                     keep_default_na=False, low_memory=False)
    ck["every_log_line_has_sender"] = bool((lg.sender.astype(str) != "").all())
    ck["log_sender_is_stream_container"] = bool((lg.sender == lg.container_name).all())
    res["logs"] = {"by_container": lg.container_name.value_counts().to_dict(),
                   "time_range": [int(lg.time.min()), int(lg.time.max())],
                   "timestamp_range_ns": [int(lg.timestamp.astype("int64").min()),
                                          int(lg.timestamp.astype("int64").max())]}

    se = case / "log_stream_errors.json"       # absent on cases exported before 29 Nov 13:30
    if se.exists():
        errs = json.loads(se.read_text())
        res["log_stream_errors"] = errs
        ck["log_streams_complete_no_stream_errors"] = not errs
    m = pd.read_csv(case / "metrics.csv", usecols=["time"])
    s = pd.read_csv(case / "simple_metrics.csv")
    res["metrics_time_range"] = [int(m.time.min()), int(m.time.max())]
    # K40: the window is the metrics extent, which equals the capture's window.json exactly
    w = win.Window(int(m.time.min()), int(m.time.max()))
    ts_ns, st_us = lg.timestamp.astype("int64"), t.startTime.astype("int64")
    res["window_check"] = {
        "window": w.as_dict(),
        "trimmed_at_export": win.is_trimmed(case),
        "logs.csv": {"field": "timestamp", "unit": "nanoseconds",
                     "before_start": int((ts_ns < w.start_ns).sum()),
                     "after_end": int((ts_ns > w.end_ns).sum())},
        "traces.csv": {"field": "startTime", "unit": "microseconds",
                       "before_start": int((st_us < w.start_us).sum()),
                       "after_end": int((st_us > w.end_us).sum())}}
    res["window_check"]["out_of_window_records"] = sum(
        res["window_check"][k][s] for k in ("logs.csv", "traces.csv")
        for s in ("before_start", "after_end"))
    ck["no_record_starts_outside_the_window"] = res["window_check"]["out_of_window_records"] == 0
    res["simple_nan_fraction"] = round(float(s.drop(columns="time").isna().mean().mean()), 4)
    ck["metrics_cover_inject_time_both_sides"] = int(m.time.min()) <= inject - 600 and int(m.time.max()) >= inject + 600
    res["columns_vs_re2"] = {
        "metrics.csv": _cmp(_header(case / "metrics.csv"), _header(HEADERS / "metrics.header.csv")),
        "simple_metrics.csv": _cmp(s.columns, _header(HEADERS / "simple_metrics.header.csv"))}
    ck["frontend-external_column_present"] = "frontend-external_workload" in s.columns

    try:
        res["cleancase"] = cleancase_check(case)
        ck["loads_with_framebench_CleanCase"] = res["cleancase"]["spans"] == rows["traces.csv"]
    except Exception as e:  # recorded as a failed check
        res["cleancase"] = {"error": f"{type(e).__name__}: {e}"}
        ck["loads_with_framebench_CleanCase"] = False
    try:
        res["toolkit"] = toolkit_check(case)
        ck["loads_with_RCAEval_toolkit_all_calls_ok"] = all(v["ok"] for v in res["toolkit"]["calls"].values())
    except Exception as e:
        res["toolkit"] = {"error": f"{type(e).__name__}: {e}"}
        ck["loads_with_RCAEval_toolkit_all_calls_ok"] = False
    res["checks"] = {k: bool(v) for k, v in ck.items()}
    res["result"] = "pass" if all(res["checks"].values()) else "fail"
    return res


if __name__ == "__main__":
    r = check(sys.argv[1])
    print(json.dumps(r, indent=1, default=str))
    sys.exit(0 if r["result"] == "pass" else 1)
