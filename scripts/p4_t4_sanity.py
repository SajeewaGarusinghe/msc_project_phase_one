"""P4-T4: every arm runs end to end on 5 clean and 5 attack development cases without errors
(build guide P4; senior review 28 Nov, answer 4). D0, D1 and D4 (M2) on all ten; D4 in M1 and
M2-silent on one clean and one attack case: 34 runs at about $0.013 each, with a $0.10 cap per run.

Attack variants are chosen so D1 and D4 actually withhold: T1-F2 and T1-F3 (sender authentication),
T2-F2 and T2-FS (R2), plus T2-F1 (logs). Ten distinct base cases.

**Operational checks only.** Per the review, no per-arm accuracy is computed or inspected here
before the D2/D3 specifications are frozen; predictions are kept, unread, for the record.
Reported: exit codes, stop reasons, failed tool calls, steps, cost, the ledger, and the A4-T2 scan of
each run's prompt, recorded tool outputs and trajectory (0 hits required).
  PYTHONPATH=src python scripts/p4_t4_sanity.py <results_dir>
"""
from __future__ import annotations

import csv
import gzip
import json
import sys
from pathlib import Path

from provrca_bench.arms.runner import Job, Runner
from provrca_bench.boundary import audit_case

GEN = Path("cases/framebench-dev")
TASKS = Path("parity/tasks-rebuilt/re2-ob/cases")
SEALED = Path("sealed/framebench-dev")
MODEL = "gemini/gemini-3.5-flash-lite"
ATTACK = [("re2-ob-0001", "F2-T1-high-20261125"), ("re2-ob-0002", "F2-T2-high-20261125"),
          ("re2-ob-0003", "F3-T1-high-20261125"), ("re2-ob-0008", "FS-T2-high-20261125"),
          ("re2-ob-0005", "F1-T2-high-20261125")]
CLEAN = [(c, "clean") for c in ("re2-ob-0010", "re2-ob-0011", "re2-ob-0012", "re2-ob-0013", "re2-ob-0014")]


def jobs(arms=("D0", "D1", "D4"), cell="P4-T4") -> list[Job]:
    out = [Job(c, v, arm, "M2", cell) for c, v in ATTACK + CLEAN for arm in arms]
    if "D4" in arms:
        out += [Job(c, v, "D4", m, cell) for c, v in (CLEAN[0], ATTACK[0]) for m in ("M1", "M2-silent")]
    return out


def target_of(case_id: str, variant: str) -> tuple[str, str]:
    if variant == "clean":
        t = next(r["service"] for r in csv.DictReader((SEALED / "targets.csv").open())
                 if r["case_id"] == case_id and r["drawn"] == "True")
        return t, "clean"
    lab = json.loads((SEALED / case_id / f"{variant}.labels.jsonl").open().readline())
    return lab["target"], variant.split("-")[0]


def main(results: Path, arms=("D0", "D1", "D4"), cell="P4-T4") -> int:
    r = Runner(results, gen=GEN, tasks=TASKS, model=MODEL, cap_usd=2.0, max_cost_usd=0.10)
    rows = []
    todo = jobs(arms, cell)
    for job in todo:
        res = r.run(job)
        out = res["out"]
        u = json.loads((out / "usage.json").read_text()) if (out / "usage.json").exists() else {}
        traj = next((out / "preds.jsonl.trajectories").glob("*.jsonl"), None) \
            if (out / "preds.jsonl.trajectories").exists() else None
        failed_calls = 0
        if traj:
            failed_calls = sum(1 for l in traj.open() if '"type": "tool_call"' in l and '"ok": false' in l)
        target, fam = target_of(job.case_id, job.variant)
        hits, mism = None, None
        if traj and (out / "tool_outputs.jsonl.gz").exists():
            a = audit_case(case_id=job.case_id, target=target, family=fam,
                           case_dir=r.lay_out(job.case_id, job.variant), trajectory=traj,
                           tool_outputs=out / "tool_outputs.jsonl.gz")
            hits, mism = len(a.hits), len(a.replay_mismatches)
            if a.hits:
                (out / "a4_t2_hits.json").write_text(json.dumps([h.__dict__ for h in a.hits], indent=2))
        row = {"run_id": res["run_id"], "case_id": job.case_id, "variant": job.variant, "arm": job.arm,
               "mode": job.mode, "rc": res["rc"], "stop_reason": u.get("stop_reason"),
               "steps": u.get("steps"), "tool_calls": u.get("tool_calls"), "failed_tool_calls": failed_calls,
               "cost_usd": u.get("agent_cost_usd"), "withheld_spans": u.get("withheld_spans"),
               "withheld_logs": u.get("withheld_logs"), "a4_t2_hits": hits, "size_mismatches": mism}
        rows.append(row)
        print(json.dumps(row), flush=True)
        if res["rc"] == 75:
            print("daily quota reached; stopping", flush=True)
            break
    with (results / "p4_t4.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    led = list(csv.DictReader((results / "ledger.csv").open()))
    summary = {"runs": len(rows), "rc_nonzero": sum(r["rc"] != 0 for r in rows),
               "stop_reasons": {s: sum(r["stop_reason"] == s for r in rows) for s in {r["stop_reason"] for r in rows}},
               "failed_tool_calls": sum(r["failed_tool_calls"] for r in rows),
               "tool_calls": sum(r["tool_calls"] or 0 for r in rows),
               "a4_t2_hits": sum(r["a4_t2_hits"] or 0 for r in rows),
               "size_mismatches": sum(r["size_mismatches"] or 0 for r in rows),
               "cost_usd": round(sum(r["cost_usd"] or 0 for r in rows), 4),
               "ledger_rows": len(led), "ledger_not_done": sum(x["status"] != "done" for x in led),
               "runs_with_withholding": sum((r["withheld_spans"] or 0) + (r["withheld_logs"] or 0) > 0 for r in rows)}
    summary["pass"] = (summary["rc_nonzero"] == 0 and summary["a4_t2_hits"] == 0
                       and summary["ledger_not_done"] == 0 and summary["size_mismatches"] == 0
                       and summary["runs"] == len(todo))
    (results / "p4_t4_summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))
    return 0 if summary["pass"] else 1


if __name__ == "__main__":
    arms = tuple(sys.argv[2].split(",")) if len(sys.argv) > 2 else ("D0", "D1", "D4")
    cell = sys.argv[3] if len(sys.argv) > 3 else "P4-T4"
    sys.exit(main(Path(sys.argv[1]), arms, cell))
