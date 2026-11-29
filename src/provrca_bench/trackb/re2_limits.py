"""Decision 4 (decisions log 2026-11-29, "Disk and socket faults"): each service's CPU and memory
limit as RE2-OB ran it, read from the cAdvisor spec columns of the 36 RE2-OB *dev* cases only.

Columns: ``<svc>_container-spec-cpu-quota`` (CFS quota in microseconds per 100 ms period, the
Kubernetes default: 20000 = 200m) and ``<svc>_container-spec-memory-limit-bytes``. A case's value
is the column's most frequent non-null value in that case (every dev case has one constant value);
a service's limit is the majority over cases, reported with the full count table.

  python -m provrca_bench.trackb.re2_limits CASES_DIR [--csv OUT.csv] [--fixture CSV]
      CASES_DIR holds re2-ob-NNNN/metrics.csv (cases/clean). Exactly the dev cases listed in the
      fixture (tests/fixtures/g0/re2_ob_case_sources.csv, column g0_case_id: 36 cases) are read; a
      missing case or a count other than 36 is an error. No other case directory is opened.
"""
from __future__ import annotations

import argparse
import collections
import csv
import json
import sys
from pathlib import Path

import pandas as pd

CPU_COL = "_container-spec-cpu-quota"
MEM_COL = "_container-spec-memory-limit-bytes"
CFS_PERIOD_US = 100_000
N_DEV_CASES = 36
FIXTURE = Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "g0" / "re2_ob_case_sources.csv"


def dev_case_ids(fixture: Path = FIXTURE, n: int = N_DEV_CASES) -> list[str]:
    ids = sorted(pd.read_csv(fixture)["g0_case_id"].astype(str))
    if len(ids) != n or len(set(ids)) != n or not all(i.startswith("re2-ob-") for i in ids):
        raise SystemExit(f"{fixture}: expected {n} distinct re2-ob-* dev cases, got {len(ids)}")
    return ids


def cpu_millicores(quota_us: float) -> int:
    return int(round(quota_us / CFS_PERIOD_US * 1000))


def mem_k8s(b: float) -> str:
    """bytes -> the Kubernetes quantity a manifest would use (Mi when whole, else bytes)."""
    b = int(b)
    return f"{b // 2**20}Mi" if b % 2**20 == 0 else str(b)


def case_limits(metrics_csv: Path) -> dict[str, dict[str, float]]:
    """{svc: {"cpu": quota_us, "mem": bytes}} for one case (mode of each column)."""
    head = pd.read_csv(metrics_csv, nrows=0).columns
    cols = [c for c in head if c.endswith(CPU_COL) or c.endswith(MEM_COL)]
    df = pd.read_csv(metrics_csv, usecols=cols)
    out: dict[str, dict[str, float]] = {}
    for c in cols:
        s = df[c].dropna()
        if s.empty:
            continue
        svc, kind = (c[: -len(CPU_COL)], "cpu") if c.endswith(CPU_COL) else (c[: -len(MEM_COL)], "mem")
        out.setdefault(svc, {})[kind] = float(s.mode().iloc[0])
    return out


def majority(cases: dict[str, dict[str, dict[str, float]]]) -> list[dict]:
    """Per service: the majority CPU and memory value over cases, with counts of every value."""
    cnt: dict[tuple[str, str], collections.Counter] = collections.defaultdict(collections.Counter)
    for lim in cases.values():
        for svc, kv in lim.items():
            for kind, v in kv.items():
                cnt[(svc, kind)][v] += 1
    rows = []
    for svc in sorted({s for s, _ in cnt}):
        r = {"service": svc, "n_cases": len(cases)}
        for kind in ("cpu", "mem"):
            c = cnt.get((svc, kind), collections.Counter())
            ranked = c.most_common()
            if not ranked:
                r.update({f"{kind}_majority": None, f"{kind}_majority_n": 0, f"{kind}_counts": "", f"{kind}_tie": False})
                continue
            v, n = ranked[0]
            fmt = (lambda x: f"{cpu_millicores(x)}m") if kind == "cpu" else mem_k8s
            r[f"{kind}_majority"] = fmt(v)
            r[f"{kind}_majority_n"] = n
            r[f"{kind}_tie"] = len(ranked) > 1 and ranked[1][1] == n
            r[f"{kind}_counts"] = "; ".join(f"{fmt(x)}:{k}" for x, k in ranked)
        rows.append(r)
    return rows


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("cases_dir")
    ap.add_argument("--csv")
    ap.add_argument("--fixture", default=str(FIXTURE))
    ap.add_argument("--n-cases", type=int, default=N_DEV_CASES)
    a = ap.parse_args(argv)
    dirs = [Path(a.cases_dir) / i for i in dev_case_ids(Path(a.fixture), a.n_cases)]
    missing = [d.name for d in dirs if not (d / "metrics.csv").exists()]
    if missing:
        raise SystemExit(f"dev cases without metrics.csv: {missing}")
    cases = {p.name: case_limits(p / "metrics.csv") for p in dirs}
    rows = majority(cases)
    if a.csv:
        with open(a.csv, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
    print(json.dumps({"n_cases": len(cases), "cases": list(cases), "services": rows}, indent=1))
    if any(r["cpu_tie"] or r["mem_tie"] for r in rows):
        print("a majority is tied; decide by hand", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
