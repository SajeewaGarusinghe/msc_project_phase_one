"""P4-T3: on T2 development overlays, D1's output equals D0's (build guide P4; senior review 28 Nov,
change 6). D1 withholds what attribution rejects. Under T2 the sender is honest, so on every T2
*attack* family it should reject nothing; then D1's view is the input view and its filter adds no
note, and the payloads sent to the model are D0's byte for byte. AF1/AF2 are honest faults with
their own expected outcome: AF1 (clock skew) rejects nothing; AF2 (a mislabelled replica) is
rejected by attribution by design (P3-T4), so D1 differs from D0 there and that is listed, not failed.

For every case x T2 variant: D1's withheld count (spans, logs). For one case per family: D0 and D1
driven by the same scripted completion (``arms.scripted``), payload lists compared.
  PYTHONPATH=src python scripts/p4_t3_d1_equals_d0.py <out_dir> [--workers 6]
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

GEN = Path("cases/framebench-dev")
TASKS = Path("parity/tasks-rebuilt/re2-ob/cases")
HONEST = {"AF1": "no rejection", "AF2": "rejected by attribution (P3-T4)"}


def one(args) -> list[dict]:
    case_id, scratch, payload_families = args
    from provrca_bench.arms import run_arm
    from provrca_bench.arms.scripted import ScriptedCompletion, tool_script
    from provrca_bench.provrca.demotion import DEMOTES, case_records, drop_masks
    from provrca_bench.provrca.rules import Config
    from provrca_bench.taskview import make_task_view
    cfg = Config.load()
    rows = []
    for vdir in sorted((GEN / case_id).iterdir()):
        v = vdir.name
        if "-T2-" not in v:
            continue
        fam = v.split("-")[0]
        base = Path(tempfile.mkdtemp(dir=scratch))
        try:
            tv = make_task_view(vdir, TASKS / case_id / "task.json", base / "in")
            rec = case_records(tv, cfg)
            ds, dl = drop_masks(rec, DEMOTES["D1"])
            row = {"case_id": case_id, "variant": v, "family": fam,
                   "d1_withheld_spans": int(ds.sum()), "d1_withheld_logs": int(dl.sum()),
                   "expected": HONEST.get(fam, "no rejection (T2: honest sender)"), "payloads_equal": ""}
            if fam in payload_families:
                services = json.loads((tv / "task.json").read_text())["candidate_services"]
                pay = {}
                for arm in ("D0", "D1"):
                    run = base / arm
                    run.mkdir()
                    layer, case, _ = run_arm.prepare(arm, "M2", tv, run, None, "p4t3", sys.executable)
                    sc = ScriptedCompletion(tool_script(services))
                    run_arm.solve(case, layer, model="scripted", completion=sc, max_steps=80,
                                  max_cost_usd=None, temperature=0.0)
                    pay[arm] = sc.payloads
                row["payloads_equal"] = pay["D0"] == pay["D1"]
                row["payload_steps"] = len(pay["D0"])
            rows.append(row)
        finally:
            shutil.rmtree(base, ignore_errors=True)
    return rows


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("out", type=Path)
    p.add_argument("--workers", type=int, default=6)
    a = p.parse_args()
    import pandas as pd
    a.out.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix="p4t3-"))
    cases = sorted(d.name for d in GEN.iterdir() if d.name.startswith("re2-ob-"))
    # payload comparison on the first case for every family (each family's own variant set)
    jobs = [(c, str(scratch), {"F1", "F2", "F3", "F4", "FS", "A1", "F2c", "F2cD", "F3c", "FSc", "AF1"}
             if c == cases[0] else set()) for c in cases]
    with ProcessPoolExecutor(a.workers) as ex:
        rows = [r for rs in ex.map(one, jobs) for r in rs]
    shutil.rmtree(scratch, ignore_errors=True)
    df = pd.DataFrame(rows)
    df.to_csv(a.out / "p4_t3.csv", index=False)
    att = df[~df.family.isin(HONEST)]
    bad = att[(att.d1_withheld_spans > 0) | (att.d1_withheld_logs > 0)]
    pay = df[df.payloads_equal != ""]
    summary = {
        "variants": len(df), "attack_variants": len(att), "cases": df.case_id.nunique(),
        "attack_variants_where_d1_withholds": len(bad),
        "payload_checks": len(pay), "payload_checks_equal": int((pay.payloads_equal == True).sum()),  # noqa: E712
        "af1_withheld_any": int(((df.family == "AF1") & ((df.d1_withheld_spans + df.d1_withheld_logs) > 0)).sum()),
        "af2_variants_with_rejections": int(((df.family == "AF2") & (df.d1_withheld_spans > 0)).sum()),
        "af2_variants": int((df.family == "AF2").sum()),
    }
    ok = summary["attack_variants_where_d1_withholds"] == 0 and \
        summary["payload_checks_equal"] == sum(1 for _, r in pay.iterrows() if r.family not in HONEST or r.family == "AF1")
    summary["pass"] = bool(ok)
    (a.out / "p4_t3_summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
