"""D2's development tuning (specification draft 3, section 3): the pre-registered grids, run once.

1. For every dev case: ``d2_claims`` on the clean variant and every T2 attack overlay (F1-F4, FS and
   the adaptive variants F2c, F2cD, F3c, FSc, both doses). Each claim's carrying records are counted
   as forged or not using the dev sealed labels, **operator-side**; the labels never enter the arm.
2. Per modality (traces, logs) separately:
   - constraint: zero withheld records over all 36 clean cases;
   - objective: macro average over (family, dose) of the record-level share of forged records of
     that modality withheld;
   - tie-break: fewer non-forged records withheld on the overlays, then smaller z_m, then larger
     delta_max, then larger delta_c.
3. Reported: the chosen setting, its distance (single-parameter grid steps) to the nearest
   clean-failing point, every grid point's numbers, and a split-half stability check by template.

  PYTHONPATH=src python scripts/p4_d2_tune.py <out_dir> [--workers 6]
"""
from __future__ import annotations

import argparse
import itertools
import json
import pickle
import shutil
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

GEN = Path("cases/framebench-dev")
SEALED = Path("sealed/framebench-dev")
TASKS = Path("parity/tasks-rebuilt/re2-ob/cases")
FAMILIES = ("F1", "F2", "F3", "F4", "FS", "F2c", "F2cD", "F3c", "FSc")
INF = float("inf")
GRID = {
    "traces": {"z_m": [10, 20, 40, 80], "r_lat": [1.5, 2, 3], "e_err": [0.01, 0.05, 0.1],
               "delta_max": [60, 120, 300, INF], "delta_c": [10, 30, 60, INF]},
    "logs": {"z_m": [3, 5, 10, 20, 40, 80], "r_log": [2, 3, 5], "n_log": [5, 10],
             "delta_max": [60, 120, 300, INF], "delta_c": [10, 30, 60, INF]},
}


def compact(case_id: str, variant: str, scratch: str) -> dict:
    from provrca_bench.arms.comparators import d2_claims
    from provrca_bench.taskview import make_task_view
    base = Path(tempfile.mkdtemp(dir=scratch))
    try:
        tv = make_task_view(GEN / case_id / variant, TASKS / case_id / "task.json", base / "tv")
        c = d2_claims(tv)
        forged_spans, forged_ts = set(), set()
        lab = SEALED / case_id / f"{variant}.labels.jsonl"
        if lab.exists():
            for line in lab.read_text().splitlines():
                r = json.loads(line)
                if r.get("fabricated") or r.get("factually_false"):
                    rid = r["record_id"]
                    if rid.startswith("span:"):
                        forged_spans.add(rid[5:])
                    elif rid.startswith("log:"):
                        forged_ts.add(rid.split(":")[1])
        tr = pd.read_csv(tv / "traces.csv", usecols=["spanID"], dtype=str, keep_default_na=False)
        lg = pd.read_csv(tv / "logs.csv", usecols=["timestamp"], dtype=str, keep_default_na=False)
        fs = tr.spanID.isin(forged_spans).to_numpy()
        fl = lg.timestamp.isin(forged_ts).to_numpy()
        out = {"zcum": c["zcum"], "callers": c["callers"], "traces": {}, "logs": {},
               "forged_total": {"traces": int(fs.sum()), "logs": int(fl.sum())}}
        for mod, f in (("traces", fs), ("logs", fl)):
            for s, x in c[mod].items():
                y = {k: v for k, v in x.items() if k != "carry"}
                y["n"] = int(x["carry"].sum())
                y["nf"] = int((x["carry"] & f).sum())
                out[mod][s] = y
        return out
    finally:
        shutil.rmtree(base, ignore_errors=True)


def job(args):
    case_id, variant, scratch = args
    return case_id, variant, compact(case_id, variant, scratch)


def settings(mod):
    g = GRID[mod]
    keys = list(g)
    for vals in itertools.product(*(g[k] for k in keys)):
        yield dict(zip(keys, vals))


def evaluate(data: dict, mod: str, p: dict, cases: set[str]) -> dict:
    from provrca_bench.arms.comparators import d2_refuted
    clean_w = 0
    fam: dict[tuple, list] = {}
    nonforged = 0
    params = {mod: p}
    for (case_id, variant), c in data.items():
        if case_id not in cases:
            continue
        why = d2_refuted(c, params, mods=(mod,))
        n = sum(c[mod][s]["n"] for (s, m) in why)
        nf = sum(c[mod][s]["nf"] for (s, m) in why)
        if variant == "clean":
            clean_w += n
            continue
        famkey = tuple(variant.split("-")[0:3:2])          # (family, dose)
        acc = fam.setdefault(famkey, [0, 0])
        acc[0] += nf
        acc[1] += c["forged_total"][mod]
        nonforged += n - nf
    shares = {f"{k[0]}-{k[1]}": a / t for k, (a, t) in fam.items() if t > 0}
    return {"clean_withheld": clean_w, "objective": float(np.mean(list(shares.values()))) if shares else 0.0,
            "nonforged_withheld": nonforged, "shares": shares}


def choose(rows: list[dict]) -> dict | None:
    ok = [r for r in rows if r["clean_withheld"] == 0]
    if not ok:
        return None
    return sorted(ok, key=lambda r: (-round(r["objective"], 12), r["nonforged_withheld"], r["p"]["z_m"],
                                     -r["p"]["delta_max"], -r["p"]["delta_c"]))[0]


def distance_to_failure(mod: str, chosen: dict, rows: list[dict]) -> int | None:
    """Fewest single-parameter grid steps from the chosen point to a clean-failing point."""
    g = GRID[mod]
    pos = lambda p: tuple(g[k].index(p[k]) for k in g)          # noqa: E731
    c = pos(chosen["p"])
    fails = [pos(r["p"]) for r in rows if r["clean_withheld"] > 0]
    return min((sum(abs(a - b) for a, b in zip(c, f)) for f in fails), default=None)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("out", type=Path)
    ap.add_argument("--workers", type=int, default=6)
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    cache = a.out / "d2_claims_compact.pkl"
    if cache.exists():
        data = pickle.loads(cache.read_bytes())
    else:
        scratch = tempfile.mkdtemp(prefix="d2tune-")
        cases = sorted(d.name for d in GEN.iterdir() if d.name.startswith("re2-ob-"))
        jobs = [(c, v.name, scratch) for c in cases for v in sorted((GEN / c).iterdir())
                if v.name == "clean" or (v.name.split("-")[0] in FAMILIES and "-T2-" in v.name)]
        with ProcessPoolExecutor(a.workers) as ex:
            data = {(c, v): d for c, v, d in ex.map(job, jobs)}
        shutil.rmtree(scratch, ignore_errors=True)
        cache.write_bytes(pickle.dumps(data))
    all_cases = {c for c, _ in data}
    templates = {}
    for c in sorted(all_cases):
        t = json.loads((TASKS / c / "task.json").read_text())
        templates.setdefault(t.get("template") or c.rsplit("-", 1)[0], []).append(c)
    # split-half by template: the dev template list from the answers file
    ans = [json.loads(l) for l in Path("parity/tasks-rebuilt/re2-ob.answers.jsonl").read_text().splitlines()]
    tmpl_of = {r["case_id"]: r["source"].split("/")[0] for r in ans if r["case_id"] in all_cases}
    tmpls = sorted(set(tmpl_of.values()))
    rng = np.random.default_rng(20261128)
    half_a = set(rng.permutation(tmpls)[: len(tmpls) // 2])
    cases_a = {c for c, t in tmpl_of.items() if t in half_a}
    cases_b = all_cases - cases_a
    result = {"cases": len(all_cases), "variants": len(data), "templates": len(tmpls)}
    params = {}
    for mod in ("traces", "logs"):
        rows = [{"p": p, **evaluate(data, mod, p, all_cases)} for p in settings(mod)]
        pd.DataFrame([{**r["p"], **{k: v for k, v in r.items() if k not in ("p", "shares")},
                       **{f"share_{k}": v for k, v in r["shares"].items()}} for r in rows]) \
            .to_csv(a.out / f"grid_{mod}.csv", index=False)
        best = choose(rows)
        res = {"grid_points": len(rows), "clean_safe_points": sum(r["clean_withheld"] == 0 for r in rows)}
        if best is None:
            res["chosen"] = None
        else:
            res.update(chosen=best["p"], objective=best["objective"], shares=best["shares"],
                       nonforged_withheld=best["nonforged_withheld"],
                       grid_steps_to_clean_failure=distance_to_failure(mod, best, rows))
            stab = {}
            for name, sel, ev in (("A->B", cases_a, cases_b), ("B->A", cases_b, cases_a)):
                rs = [{"p": p, **evaluate(data, mod, p, sel)} for p in settings(mod)]
                b = choose(rs)
                stab[name] = None if b is None else {
                    "chosen": b["p"], "objective_on_selection_half": b["objective"],
                    **{f"on_other_half_{k}": v for k, v in evaluate(data, mod, b["p"], ev).items()
                       if k in ("clean_withheld", "objective")}}
            res["split_half"] = stab
        result[mod] = res
        params[mod] = best["p"] if best else None
    (a.out / "d2_tuning.json").write_text(json.dumps(result, indent=2, default=str))
    if all(params.values()):
        (a.out / "d2_params.json").write_text(json.dumps(
            {m: {k: ("inf" if v == INF else v) for k, v in p.items()} for m, p in params.items()},
            indent=2, sort_keys=True))
    print(json.dumps(result, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
