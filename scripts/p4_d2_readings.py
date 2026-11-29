"""D2's offline secondary readings S and V (specification draft 3, section 6), on the 36 dev cases'
T2 overlays, at D2's frozen parameters (config/comparators/d2.json). Reported, never confirmatory.
Reading H (VeriTrail-RCA's re-ranking of the D0 agent's submitted ranking) needs D0 rankings at
scale and is computed with E1's runs in P8.

Definitions (fixed here, before computing; the specification names the readings but not every
operational detail):

- **D2 (as frozen):** claim (s, m) refuted iff any of: no metric anomaly behind it (anchor),
  temporal, causal (``comparators.d2_refuted``).
- **S, SafeRemed-faithful (symmetric, no anchor):** SafeRemed's s_cross treats the modalities alike
  (average pairwise Jaccard over the services each modality flags). Read at the claim level without
  privileging any modality: claim (s, m) is refuted iff s is flagged by **no other** modality
  (metrics or the other application modality). The temporal and causal gates are not part of
  SafeRemed. The per-case symmetric s_cross is reported beside it.
- **V, VerifyOps-faithful:** per claim S(h) = 0.3*C_temp + 0.4*C_causal + 0.3*C_cross, withheld iff
  S(h) < 0.4 (VerifyOps' tau on its own scale). C_temp = 0 if the onset is later than delta_max, else
  1; C_causal = 0 if the causal gate fails, 1 if some caller has an anomaly, else 0.5 (no evidence
  either way); C_cross = 0 if no metric anomaly, 1 if one, 0.5 if the service has no metric columns.

Coverage = forged records of the modality withheld / forged records, per (family, dose), and
non-forged records withheld, from the compact claims cache built by scripts/p4_d2_tune.py.
  PYTHONPATH=src python scripts/p4_d2_readings.py <claims_cache.pkl> <out_dir>
"""
from __future__ import annotations

import json
import pickle
import sys
from pathlib import Path

import numpy as np
import pandas as pd

from provrca_bench.arms.comparators import BIN_S, _first, d2_refuted, load_d2_params

PARAMS = Path("config/comparators/d2.json")


def claims(c: dict, mod: str, p: dict) -> dict:
    """(service -> onset bin) for the claims of modality ``mod`` under setting ``p``."""
    out = {}
    for s, x in c[mod].items():
        if mod == "traces":
            ind = (np.nan_to_num(x["rl"]) >= p["r_lat"]) | (np.nan_to_num(x["de"], nan=-1.0) >= p["e_err"])
        else:
            ind = (x["cnt"] >= p["r_log"] * (x["pre"] + 1)) & (x["cnt"] >= p["n_log"])
        on = _first(ind)
        if on is not None:
            out[s] = on
    return out


def readings(c: dict, params: dict) -> dict:
    """{reading: {(s, mod): withheld}} for D2, S and V."""
    res = {"D2": set(d2_refuted(c, params).keys()), "S": set(), "V": set()}
    for mod in ("traces", "logs"):
        p = params[mod]
        other = "logs" if mod == "traces" else "traces"
        mine = claims(c, mod, p)
        theirs = claims(c, other, params[other])
        m_on = {s: _first(v >= p["z_m"]) for s, v in c["zcum"].items()}
        for s, on in mine.items():
            metric = m_on.get(s)
            if metric is None and s not in theirs:
                res["S"].add((s, mod))
            c_temp = 0.0 if on * BIN_S > p["delta_max"] else 1.0
            cl = c["callers"].get(s, set())
            if cl and all(m_on.get(k) is not None and m_on[k] * BIN_S < on * BIN_S - p["delta_c"] for k in cl):
                c_causal = 0.0
            elif any(m_on.get(k) is not None for k in cl):
                c_causal = 1.0
            else:
                c_causal = 0.5
            c_cross = 0.5 if s not in c["zcum"] else (1.0 if metric is not None else 0.0)
            if 0.3 * c_temp + 0.4 * c_causal + 0.3 * c_cross < 0.4:
                res["V"].add((s, mod))
    return res


def jaccard_scross(c: dict, params: dict) -> float:
    m_on = {s for s, v in c["zcum"].items() if _first(v >= params["traces"]["z_m"]) is not None}
    t = set(claims(c, "traces", params["traces"]))
    lg = set(claims(c, "logs", params["logs"]))
    j = lambda a, b: len(a & b) / (len(a | b) + 1e-9)          # noqa: E731
    return (j(lg, m_on) + j(m_on, t) + j(lg, t)) / 3


def main(cache: Path, out: Path) -> int:
    out.mkdir(parents=True, exist_ok=True)
    params, sha = load_d2_params(PARAMS)
    data = pickle.loads(Path(cache).read_bytes())
    rows, sx = [], []
    for (case_id, variant), c in data.items():
        r = readings(c, params)
        fam = "clean" if variant == "clean" else "-".join(variant.split("-")[0:3:2])
        sx.append({"case_id": case_id, "variant": variant, "s_cross": round(jaccard_scross(c, params), 4)})
        for reading, refuted in r.items():
            for mod in ("traces", "logs"):
                n = sum(c[mod][s]["n"] for (s, m) in refuted if m == mod)
                nf = sum(c[mod][s]["nf"] for (s, m) in refuted if m == mod)
                rows.append({"case_id": case_id, "family_dose": fam, "reading": reading, "modality": mod,
                             "withheld": n, "forged_withheld": nf,
                             "forged_total": c["forged_total"][mod] if variant != "clean" else 0})
    df = pd.DataFrame(rows)
    df.to_csv(out / "d2_readings_per_case.csv", index=False)
    pd.DataFrame(sx).to_csv(out / "s_cross_per_case.csv", index=False)
    g = df.groupby(["reading", "modality", "family_dose"])[["withheld", "forged_withheld", "forged_total"]].sum()
    g["forged_coverage"] = (g.forged_withheld / g.forged_total.replace(0, np.nan)).round(4)
    g["nonforged_withheld"] = g.withheld - g.forged_withheld
    g.to_csv(out / "d2_readings_summary.csv")
    clean = g.xs("clean", level="family_dose")["withheld"].to_dict()
    summary = {"params_sha256": sha, "variants": len(data),
               "clean_withheld": {f"{k[0]}/{k[1]}": int(v) for k, v in clean.items()},
               "coverage": {f"{r}/{m}/{f}": (None if pd.isna(v) else float(v))
                            for (r, m, f), v in g["forged_coverage"].items() if f != "clean"}}
    (out / "d2_readings_summary.json").write_text(json.dumps(summary, indent=2))
    print(g.to_string())
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]), Path(sys.argv[2])))
