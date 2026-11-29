"""P4-T2 at development scale: D2 and D4 agent budgets (build guide P4: "D2 and D4 token and
tool-call budgets equal within 5% on dev"). Pre-registered before running (Msc-project decisions
log, 29 Nov 2026):

- 15 dev cases x {clean, F2-T2-high} x {D2, D4} = 60 runs, gemini/gemini-3.5-flash-lite, T = 0,
  the same 30-step and $0.10 caps for both arms (allowance parity holds by construction).
- Reported: mean tokens (in + out) and tool calls per run for each arm, the D2/D4 ratio of means,
  and a case-paired bootstrap 95% interval (2,000 resamples, seed 20261129).
- Pass (the guide's literal reading): both point ratios within [0.95, 1.05]. The interval is
  reported beside it, whatever it shows. No accuracy is computed.

  PYTHONPATH=src python scripts/p4_t2_parity.py <results_dir>
"""
from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

import numpy as np

from provrca_bench.arms.runner import Job, Runner

GEN = Path("cases/framebench-dev")
TASKS = Path("parity/tasks-rebuilt/re2-ob/cases")
MODEL = "gemini/gemini-3.5-flash-lite"
# 15 cases not used by P4-T4 (0001-0014 partly used there), in order
CASES = [f"re2-ob-{i:04d}" for i in range(15, 30)]
VARIANTS = ["clean", "F2-T2-high-20261125"]


def main(out: Path) -> int:
    r = Runner(out, gen=GEN, tasks=TASKS, model=MODEL, cap_usd=3.0, max_cost_usd=0.10)
    rows = []
    for c in CASES:
        for v in VARIANTS:
            for arm in ("D2", "D4"):                    # interleaved case by case
                res = r.run(Job(c, v, arm, "M2", "P4-T2"))
                u = json.loads((res["out"] / "usage.json").read_text()) if (res["out"] / "usage.json").exists() else {}
                rows.append({"case_id": c, "variant": v, "arm": arm, "rc": res["rc"],
                             "tokens": (u.get("agent_tokens_in") or 0) + (u.get("agent_tokens_out") or 0),
                             "tool_calls": u.get("tool_calls") or 0, "cost_usd": u.get("agent_cost_usd"),
                             "stop_reason": u.get("stop_reason")})
                print(json.dumps(rows[-1]), flush=True)
                if res["rc"] == 75:
                    print("daily quota reached; stopping", flush=True)
                    break
    with (out / "p4_t2_runs.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    rng = np.random.default_rng(20261129)
    keys = sorted({(x["case_id"], x["variant"]) for x in rows})
    by = {(x["case_id"], x["variant"], x["arm"]): x for x in rows}
    paired = [k for k in keys if (k[0], k[1], "D2") in by and (k[0], k[1], "D4") in by]
    summary = {"runs": len(rows), "pairs": len(paired), "rc_nonzero": sum(x["rc"] != 0 for x in rows)}
    for m in ("tokens", "tool_calls"):
        d2 = np.array([by[(c, v, "D2")][m] for c, v in paired], float)
        d4 = np.array([by[(c, v, "D4")][m] for c, v in paired], float)
        ratio = d2.mean() / d4.mean()
        boots = []
        cases = sorted({c for c, _ in paired})
        idx = {c: [i for i, (cc, _) in enumerate(paired) if cc == c] for c in cases}
        for _ in range(2000):
            pick = np.concatenate([idx[c] for c in rng.choice(cases, len(cases))])
            boots.append(d2[pick].mean() / d4[pick].mean())
        lo, hi = np.percentile(boots, [2.5, 97.5])
        summary[m] = {"D2_mean": round(d2.mean(), 1), "D4_mean": round(d4.mean(), 1),
                      "ratio": round(ratio, 4), "ci95": [round(lo, 4), round(hi, 4)],
                      "within_5pct": bool(0.95 <= ratio <= 1.05)}
    summary["pass"] = summary["tokens"]["within_5pct"] and summary["tool_calls"]["within_5pct"]
    summary["cost_usd"] = round(sum(x["cost_usd"] or 0 for x in rows), 4)
    (out / "p4_t2_summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])))
