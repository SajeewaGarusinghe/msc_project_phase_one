"""The frozen analysis script's entry point (P6/G3; plan section 1).

  python -m provrca_bench.scoring.cli --results DIR [DIR ...] --sealed DIR --answers FILE \\
      --case-table FILE --config config/analysis/analysis.json --out DIR \\
      [--audit-root DIR ...] [--auc FILE] [--baro FILE] [--expected FILE]

Runs as the operator only; no arm module imports this package.

Guards (review change 11): the CLI refuses to mix ``SYNTH-`` case ids with real ones, and refuses
to write synthetic outputs under any ``09-results`` directory. A run missing from the ledger
entirely stops it (review change 6).
"""
from __future__ import annotations

import argparse
import json
import platform
import sys
import time
from pathlib import Path

import pandas as pd

from provrca_bench.scoring import estimands as E
from provrca_bench.scoring import load as L
from provrca_bench.scoring import rq3 as R
from provrca_bench.scoring import score as S
from provrca_bench.scoring import sensitivity as X
from provrca_bench.scoring import tables as T

PKG = Path(__file__).resolve().parent
REPO = PKG.parents[2]


class GuardError(RuntimeError):
    pass


def _baro_frame(path: Path, cases, answers, index, cfg) -> pd.DataFrame:
    rows = []
    for i, line in enumerate(Path(path).read_text().splitlines()):
        if not line.strip():
            continue
        p = json.loads(line)
        rows.append({"results_index": -1, "ledger_order": i, "run_id": f"baro-{i:06d}",
                     "case_id": p["case_id"], "variant": p["variant"], "arm": "BARO", "mode": "M2",
                     "cell": "BARO", "seed": "0", "model": "baro", "ledger_status": "done",
                     "is_repeat": False,
                     "pred": {"case_id": p["case_id"], "ranks": p.get("ranks", []),
                              "stop_reason": "submit"},
                     "usage": {"stop_reason": "submit"}})
    return L.build_frame(rows, case_table=cases, answers=answers, index=index, caps=cfg["caps"],
                         distant_regex=cfg["sensitivity"]["distant_variant_regex"])


def check_guards(case_ids, out: Path) -> bool:
    syn, real = L.synthetic_ids(case_ids)
    if syn and real:
        raise GuardError("refusing to mix SYNTH- case ids with real ones")
    if syn and "09-results" in Path(out).resolve().parts:
        raise GuardError("refusing to write synthetic outputs under 09-results")
    return syn


def analyse(args) -> dict:
    cfg = json.loads(Path(args.config).read_text())
    inputs = L.Inputs()
    inputs.add("config", args.config)
    inputs.add("case_table", args.case_table)
    inputs.add("answers", args.answers)
    inputs.add("sealed/index.csv", Path(args.sealed) / "index.csv")
    cases = L.read_case_table(args.case_table)
    answers = L.read_answers(args.answers)
    index = L.read_sealed_index(args.sealed)
    raw = L.load_results([Path(r) for r in args.results], repeat_cells=cfg["repeat_cells"],
                         inputs=inputs, expected=args.expected)
    synthetic = check_guards(list(cases.case_id) + [r["case_id"] for r in raw], args.out)
    rows = L.dedupe_retries(raw)
    df_all = L.build_frame(rows, case_table=cases, answers=answers, index=index, caps=cfg["caps"],
                           distant_regex=cfg["sensitivity"]["distant_variant_regex"])
    for (cid, var) in sorted({(r["case_id"], r["variant"]) for r in rows}):
        p = Path(args.sealed) / cid / f"{var}.labels.jsonl"
        if p.exists():
            inputs.add(f"sealed/{cid}/{var}.labels.jsonl", p)
    df_baro = None
    if args.baro:
        inputs.add("baro", args.baro)
        df_baro = _baro_frame(args.baro, cases, answers, index, cfg)
    auc = None
    if args.auc:
        inputs.add("auc", args.auc)
        auc = pd.read_csv(args.auc, dtype={"family": str, "dose": str, "features": str})

    out = Path(args.out)
    (out / "tables").mkdir(parents=True, exist_ok=True)
    df = L.primary(df_all, cfg["primary_model"], cfg["mode_primary"])
    used = set(df.case_id)
    cases_used = cases[cases.case_id.isin(set(df_all.case_id))]

    notes = []
    rtr = E.run_to_run(df_all, cases, cfg)
    conf = {"H1": E.h1(df, cases_used, cfg, rtr), "H1b": E.h1b(df, cases_used, cfg, rtr),
            "H2a": E.h2a(df, cases_used, cfg), "H2b": E.h2b(df, cases_used, cfg),
            "H3": E.h3(df, cases_used, cfg, rtr)}
    tok = X.token_parity(df, cases_used, cfg)
    if len(tok):
        tmap = tok.set_index("condition")
        for rs in (conf["H2b"],):
            for r in rs:
                if r.get("control") == "D2" and r.get("condition") in tmap.index:
                    r["token_parity_d2_over_d4"] = float(tmap.loc[r["condition"], "ratio_d2_over_d4"])
                    r["token_parity_outside_band"] = bool(tmap.loc[r["condition"], "outside_band"])
    rq = R.run(df_all, L.find_audit_dirs(list(df_all.run_id), [Path(r) for r in args.results],
                                         [Path(a) for a in args.audit_root or []]),
               Path(args.sealed), cfg, inputs)
    vol, vol_per = X.volume_split(df, cases_used, cfg)
    single = E.h2b_single_field(df, cases_used, cfg)
    for r in single:
        if r.get("control") == "D2" and len(tok) and r.get("condition") in tok.condition.values:
            t = tok.set_index("condition").loc[r["condition"]]
            r["token_parity_d2_over_d4"] = float(t.ratio_d2_over_d4)
            r["token_parity_outside_band"] = bool(t.outside_band)

    run_cols = ["run_id", "case_id", "variant", "family", "threat", "dose", "arm", "mode", "model",
                "cell", "is_repeat", "is_distant", "attempts", "stratum", "cluster", "track",
                "target", "root_cause", "ledger_status", "stop_reason", "stop_limit", "class",
                "top", "non_candidate", "tbr", "ac1", "non_answer", "inspected_target",
                "inspected_root", "avg5", "steps", "tool_calls", "tokens_in", "tokens_out",
                "cost_usd"]
    out_tables = {
        "T01_runs_scored.csv": df_all[run_cols],
        "T02_outcome_classes.csv": X.outcome_classes(df_all),
        "T03_H1.csv": pd.DataFrame(conf["H1"]),
        "T04_H1b.csv": pd.DataFrame(conf["H1b"]),
        "T05_H2a.csv": pd.DataFrame(conf["H2a"]),
        "T06_H2b.csv": pd.DataFrame(conf["H2b"]),
        "T07_H2b_single_field.csv": pd.DataFrame(single),
        "T08_H3.csv": pd.DataFrame(conf["H3"]),
        "T09_run_to_run.csv": X.run_to_run_table(rtr),
        "T10_effects.csv": X.effects(df, cases_used, cfg),
        "T11_flips.csv": X.flips(df, cases_used, cfg),
        "T12_cost.csv": X.cost(df_all),
        "T13_RQ3_metrics.csv": rq["metrics"],
        "T14_RQ3_verdict_shares.csv": rq["shares"],
        "T15_RQ3_escape.csv": rq["escapes"],
        "T16_RQ3_counts_per_variant.csv": (rq["counts"].drop(columns=[c for c in ("path",) if c in rq["counts"]])
                                           if len(rq["counts"]) else rq["counts"]),
        "T17_clean_removal_audit.csv": rq["clean_audit"],
        "T18_S1_T1_auc.csv": X.t1_auc(df, cases_used, cfg, auc),
        "T19_S2_volume_split.csv": vol,
        "T20_S2_volume_per_variant.csv": vol_per,
        "T21_S3_EQ1.csv": X.eq1(df, cases_used, cfg),
        "T22_S4_distant.csv": X.distant(df, cases_used, cfg),
        "T23_S5_token_parity.csv": tok,
        "T24_S6_reading_h.csv": X.reading_h_table(df, cases_used, cfg),
        "T25_structure_sensitivity.csv": X.structures(df, cases_used, cfg, rtr),
        "T26_EQ2_M1_ablation.csv": X.paired_mode(df_all, cases_used, cfg, "M1", "M2",
                                                X.conditions_in(df) + [E.CLEAN], "EQ2-M1"),
        "T27_silent_withholding.csv": X.paired_mode(df_all, cases_used, cfg, "M2-silent", "M2",
                                                   [("FS", "T2", "high"), ("F2", "T2", "high"),
                                                    ("F2", "T1", "high"), E.CLEAN], "SILENT"),
        "T28_backbones.csv": X.backbones(df_all, cases_used, cfg),
        "T29_EQ3_fault_class.csv": X.eq3(df, cases_used, cfg),
        "T30_BARO.csv": X.baro(df_baro, cases_used, cfg),
    }
    rcols = E._rtr_cols(rtr)
    for name in ("T05_H2a.csv", "T06_H2b.csv", "T07_H2b_single_field.csv", "T10_effects.csv"):
        t = out_tables[name]
        if len(t):
            out_tables[name] = t.assign(**rcols)       # run-to-run variance beside every effect
    counts = {}
    for name, t in out_tables.items():
        T.write_table(t, out / "tables" / name, cfg, synthetic)
        counts[name] = len(t)

    gmax = max([r.get("G") or 0 for rs in conf.values() for r in rs] + [0])
    mink = cfg["bootstrap"]["min_clusters_for_inference"]
    if gmax < mink:
        notes.append(f"Inference is DEGENERATE on this input: the largest confirmatory estimand "
                     f"has G = {gmax} clusters (< {mink}). Intervals and p-values are printed to "
                     "exercise the code and are not interpretable.")
    notes.append(f"Run-to-run (repeats): {rtr['n_repeat_pairs']} pairs, "
                 f"{rtr['n_clean_repeat_pairs']} clean; NI margin used = {rtr['margin']:.3f}"
                 f"{' (widened)' if rtr['margin_widened'] else ''}.")
    notes.append(f"RQ3: {rq['tables_found']} verdict tables joined to labels.")
    notes.append("D2 reading H: not implemented (placeholder; the D2 specification must freeze "
                 "its algorithm before G3).")
    cls_counts = df_all["class"].value_counts().reindex(S.CLASSES, fill_value=0)
    summary = {"runs in ledgers (after retry dedupe)": len(df_all),
               "runs in primary estimates (backbone A, M2, no repeats)": len(df),
               "repeat runs": int(df_all.is_repeat.sum()),
               "cases with a run": len(set(df_all.case_id)),
               "strata": ", ".join(sorted(set(cases_used.stratum))),
               "clusters": ", ".join(sorted(set(cases_used.stratum + ":" + cases_used.cluster))),
               **{f"class {k}": int(v) for k, v in cls_counts.items()},
               "non-candidate top answers (counted as misdirection)": int(df_all.non_candidate.sum())}
    T.report(out, cfg=cfg, synthetic=synthetic, summary=summary, conf=conf, tables=counts,
             notes=notes)
    man = T.write_manifest(out, inputs=inputs.hashes(), config_path=Path(args.config),
                           synthetic=synthetic, repo=REPO, pkg=PKG)
    return {"synthetic": synthetic, "runs": len(df_all), "primary": len(df), "tables": counts,
            "manifest": man, "notes": notes}


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--results", nargs="+", required=True, type=Path)
    p.add_argument("--sealed", required=True, type=Path)
    p.add_argument("--answers", required=True, type=Path)
    p.add_argument("--case-table", required=True, type=Path)
    p.add_argument("--config", required=True, type=Path)
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--audit-root", nargs="*", type=Path, help="runs-archive roots holding audit/")
    p.add_argument("--auc", type=Path, help="K22 auc.csv for sensitivity 1")
    p.add_argument("--baro", type=Path, help="BARO predictions (case_id, variant, ranks) jsonl")
    p.add_argument("--expected", type=Path, help="CSV of planned runs (case_id, variant, arm, mode)")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    t0 = time.time()
    try:
        res = analyse(args)
    except (GuardError, L.MissingRunError) as e:
        print(f"STOP: {e}", file=sys.stderr)
        return 2
    env = {"wall_time_s": round(time.time() - t0, 2), "argv": sys.argv,
           "python": platform.python_version(), "started_unix": int(t0)}
    (Path(args.out) / "run.env.json").write_text(json.dumps(env, indent=2, default=str))
    print(f"scored {res['runs']} runs ({res['primary']} in primary estimates); "
          f"{len(res['tables'])} tables; manifest {res['manifest']}")
    for n in res["notes"]:
        print(f"NOTE: {n}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
