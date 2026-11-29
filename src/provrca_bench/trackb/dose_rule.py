"""The pre-registered dose rule (decisions log 2026-11-29, "Dose-rule probes: the statistic and
design, fixed before any probe", operationalising decision 6 of "Disk and socket faults").

* **Statistic** (identical on RE2-OB dev cases and on Track B probes, from ``metrics.csv`` and
  ``inject_time.txt``): for the target's primary column ``<service>_<metric>``,
  ``increment = median over [t+60, t+600] - median over [t-600, t-60]`` (closed intervals on the
  ``time`` column, unix s), NaN rows dropped. A pre-fault window with no value (the column is absent
  there: RE2 and cAdvisor emit fs/blkio series only once a container did block IO) counts as 0; a
  column missing from the file entirely is 0 in both windows (increment 0). A post window with no
  value is treated the same way (0) and flagged ``post_missing`` (the entry names only the pre-fault
  case; this reading is an implementation choice, reported with the build).
* **RE2 range** for (service, type) = [min, max] of its 3 dev cases' increments, **widened** (entry
  amended the same day, before any probe) to [min - delta, max + delta], delta = max(the metric's
  resolution, 5 % of the median of the 3 increments) (resolution: sockets 1; cpu, memory, blkio 0).
  The decision uses the widened bounds (``lo``, ``hi``). Only the 36 dev cases of
  ``tests/fixtures/g0/re2_ob_case_sources.csv`` are opened.
* **Decision** per type (``decide``): keep the committed worker count if the Track B increment lies
  inside RE2's range (inclusive) on both services; otherwise probe the ladder 1, 2, 4, 8 upwards or
  downwards from the committed dose and take the smallest worker count inside on both; if none, keep
  the committed dose and disclose. Secondary metrics are reported, never tuned.

  python -m provrca_bench.trackb.dose_rule ranges [--cases cases/clean] [--json OUT]
      RE2 dev ranges table (primary + secondary metrics); --json writes the committed ranges file
  python -m provrca_bench.trackb.dose_rule decide --type T [--ranges JSON | --cases DIR] CASE_DIR...
      each CASE_DIR a probe export (.../dose_probe/<type>-<service>-w<N>/1); prints the increments
      and the decision as JSON. Exit 0 always (a pending or disclosed decision is not an error).
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path

import pandas as pd

from provrca_bench.trackb.re2_limits import FIXTURE, dev_case_ids

PRE = (-600, -60)
POST = (60, 600)
LADDER = (1, 2, 4, 8)
SERVICES = ("checkoutservice", "currencyservice")
STRESS_TYPES = ("cpu", "mem", "disk", "socket")
COMMITTED = {"cpu": 2, "mem": 1, "disk": 1, "socket": 2}
PRIMARY = {"cpu": "container-cpu-usage-seconds-total", "mem": "container-memory-usage-bytes",
           "disk": "container-blkio-device-usage-total", "socket": "container-sockets"}
RESOLUTION = {"container-sockets": 1.0}     # every other metric: 0 (continuous)
WIDEN_FRAC = 0.05
SECONDARY = {"cpu": (), "mem": (),
             "disk": ("container-cpu-usage-seconds-total", "container-memory-usage-bytes", "container-sockets"),
             "socket": ("container-cpu-usage-seconds-total",)}
RANGES_FILE = Path(__file__).resolve().parents[3] / "trackb" / "chaos" / "re2-dev-dose-ranges.json"
_PROBE_DIR = re.compile(r"(?P<type>cpu|mem|disk|socket)-(?P<service>[a-z]+)-w(?P<workers>\d+)$")


# ---- the statistic ----------------------------------------------------------------------------

def _frame(metrics_csv, column: str) -> pd.DataFrame | None:
    if isinstance(metrics_csv, pd.DataFrame):
        df = metrics_csv
        return df[["time", column]] if column in df.columns else None
    head = pd.read_csv(metrics_csv, nrows=0).columns
    if column not in head:
        return None
    return pd.read_csv(metrics_csv, usecols=["time", column])


def _window_median(df: pd.DataFrame, column: str, t0: float, t1: float) -> tuple[float | None, int, int]:
    w = df[(df["time"] >= t0) & (df["time"] <= t1)][column]
    v = pd.to_numeric(w, errors="coerce").dropna()
    return (float(v.median()) if len(v) else None), int(len(v)), int(len(w))


def increment_detail(metrics_csv, inject_time: float, column: str) -> dict:
    """the statistic with its parts: pre/post medians, non-NaN and total row counts, flags"""
    t = float(inject_time)
    df = _frame(metrics_csv, column)
    if df is None:
        return {"column": column, "increment": 0.0, "pre_median": 0.0, "post_median": 0.0,
                "missing_column": True, "pre_missing": True, "post_missing": True,
                "pre_n": 0, "post_n": 0, "pre_rows": 0, "post_rows": 0}
    pre, pre_n, pre_rows = _window_median(df, column, t + PRE[0], t + PRE[1])
    post, post_n, post_rows = _window_median(df, column, t + POST[0], t + POST[1])
    d = {"column": column, "missing_column": False, "pre_missing": pre is None, "post_missing": post is None,
         "pre_n": pre_n, "post_n": post_n, "pre_rows": pre_rows, "post_rows": post_rows}
    d["pre_median"] = 0.0 if pre is None else pre
    d["post_median"] = 0.0 if post is None else post
    d["increment"] = d["post_median"] - d["pre_median"]
    return d


def increment(metrics_csv, inject_time: float, column: str) -> float:
    """median over [t+60, t+600] - median over [t-600, t-60] (pre-registered; see the module doc)"""
    return increment_detail(metrics_csv, inject_time, column)["increment"]


def case_increments(case_dir: Path, service: str, ftype: str) -> dict:
    """primary + secondary increments of one case (RE2 dev or a Track B probe export)"""
    case_dir = Path(case_dir)
    t = float((case_dir / "inject_time.txt").read_text().strip())
    m = case_dir / "metrics.csv"
    out = {"case": str(case_dir), "inject_time": t,
           "primary": increment_detail(m, t, f"{service}_{PRIMARY[ftype]}"),
           "secondary": {x: increment_detail(m, t, f"{service}_{x}") for x in SECONDARY[ftype]}}
    return out


# ---- RE2 dev ranges ---------------------------------------------------------------------------

def dev_sources(fixture: Path = FIXTURE) -> dict[str, tuple[str, str]]:
    """{case id: (service, fault type)} for the 36 dev cases (source e.g. currencyservice_socket/2)"""
    ids = set(dev_case_ids(fixture))
    out = {}
    for _, r in pd.read_csv(fixture).iterrows():
        svc, _, rest = str(r["source"]).partition("_")
        out[str(r["g0_case_id"])] = (svc, rest.split("/")[0])
    assert set(out) == ids
    return out


def re2_ranges(cases_dir: Path, fixture: Path = FIXTURE) -> dict:
    """{type: {service: {"primary": {...}, "secondary": {metric: {...}}}}} with each {...} =
    {"min", "max", "cases": {case: increment}, "flags": [...]}; only the 36 dev cases are read"""
    cases_dir = Path(cases_dir)
    src = dev_sources(fixture)
    out: dict = {}
    for cid, (svc, ftype) in sorted(src.items()):
        if ftype not in STRESS_TYPES:
            continue
        d = cases_dir / cid
        if not (d / "metrics.csv").exists():
            raise SystemExit(f"missing dev case {d}")
        inc = case_increments(d, svc, ftype)
        slot = out.setdefault(ftype, {}).setdefault(svc, {"primary": _empty(), "secondary": {}})
        _add(slot["primary"], cid, inc["primary"])
        for metric, det in inc["secondary"].items():
            _add(slot["secondary"].setdefault(metric, _empty()), cid, det)
    for ftype in out:
        for svc in out[ftype]:
            n = len(out[ftype][svc]["primary"]["cases"])
            if n != 3:
                raise SystemExit(f"{ftype}/{svc}: {n} dev cases, expected 3")
            widen(out[ftype][svc]["primary"], PRIMARY[ftype])
            for metric, slot in out[ftype][svc]["secondary"].items():
                widen(slot, metric)
    return out


def widen(slot: dict, metric: str) -> dict:
    """adds delta = max(resolution, 5 % of |median increment|) and the widened lo, hi (in place)"""
    vals = sorted(slot["cases"].values())
    med = float(pd.Series(vals).median())
    slot["median"] = med
    slot["resolution"] = RESOLUTION.get(metric, 0.0)
    slot["delta"] = max(slot["resolution"], WIDEN_FRAC * abs(med))
    slot["lo"] = slot["min"] - slot["delta"]
    slot["hi"] = slot["max"] + slot["delta"]
    return slot


def _empty() -> dict:
    return {"min": None, "max": None, "cases": {}, "flags": []}


def _add(slot: dict, cid: str, det: dict):
    v = det["increment"]
    slot["cases"][cid] = v
    slot["min"] = v if slot["min"] is None else min(slot["min"], v)
    slot["max"] = v if slot["max"] is None else max(slot["max"], v)
    for f in ("missing_column", "pre_missing", "post_missing"):
        if det[f]:
            slot["flags"].append(f"{cid}: {f}")


def load_ranges(path: Path = RANGES_FILE) -> dict:
    return json.loads(Path(path).read_text())["ranges"]


# ---- the decision -----------------------------------------------------------------------------

def inside(x: float | None, lo: float, hi: float) -> bool:
    return x is not None and not (isinstance(x, float) and math.isnan(x)) and lo <= x <= hi


def position(x: float | None, lo: float, hi: float) -> str:
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return "missing"
    return "below" if x < lo else "above" if x > hi else "inside"


def decide(results: dict[int, dict[str, float | None]], ranges: dict[str, tuple[float, float]],
           committed: int, ladder=LADDER) -> dict:
    """Apply the per-type decision to the probes made so far.

    results: {workers: {service: increment or None (probe invalid twice / not available)}};
    ranges: {service: (min, max)} for this type. Returns {"status": "final" | "pending", "workers",
    "rule", "disclose", "next_probe", "direction", "positions"}.

    Ladder walk (the entry says only "upwards or downwards from the committed dose"; made explicit
    here, before any probe): the direction is up if the committed dose is below the range on every
    service, down if above on every service, both otherwise. Up: the ladder steps above the committed
    dose in ascending order, stopping at the first inside on both (the smallest inside above it; the
    steps below it are taken to stay below the range, monotonicity assumed and disclosed), or once a
    service is above its range (no larger step can bring it back, same assumption). Down: every step
    below the committed dose is probed and the smallest inside on both is taken. Both: every other
    ladder step is probed and the smallest inside on both is taken."""
    svcs = sorted(ranges)
    pos = {w: {s: position((results.get(w) or {}).get(s), *ranges[s]) for s in svcs} for w in results}
    ok = lambda w: w in pos and all(p == "inside" for p in pos[w].values())   # noqa: E731
    base = {"committed": committed, "positions": pos, "ranges": {s: list(ranges[s]) for s in svcs}}
    if committed not in results:
        return {**base, "status": "pending", "workers": None, "next_probe": committed, "direction": None,
                "disclose": False, "rule": "probe the committed dose first"}
    if ok(committed):
        return {**base, "status": "final", "workers": committed, "next_probe": None, "direction": None,
                "disclose": False, "rule": "committed dose inside RE2's range on both services: keep it"}
    cp = set(pos[committed].values())
    direction = "up" if cp == {"below"} else "down" if cp == {"above"} else "both"
    if direction == "up":
        steps = [w for w in ladder if w > committed]
    elif direction == "down":
        steps = [w for w in ladder if w < committed]
    else:
        steps = [w for w in ladder if w != committed]
    for w in steps:
        if w not in results:
            return {**base, "status": "pending", "workers": None, "next_probe": w, "direction": direction,
                    "disclose": False, "rule": f"committed dose outside; probe the ladder {direction}"}
        if direction == "up" and ok(w):
            break
        if direction == "up" and "above" in pos[w].values():
            break
    inside_steps = sorted(w for w in steps if w in results and ok(w))
    if inside_steps:
        w = inside_steps[0]
        return {**base, "status": "final", "workers": w, "next_probe": None, "direction": direction,
                "disclose": False, "rule": "smallest ladder worker count inside RE2's range on both services"}
    return {**base, "status": "final", "workers": committed, "next_probe": None, "direction": direction,
            "disclose": True, "rule": "no ladder step inside on both services: keep the committed dose and disclose"}


# ---- probes -----------------------------------------------------------------------------------

def probe_identity(case_dir: Path) -> tuple[str, str, int]:
    """(type, service, workers) of a probe export, from stress.json's plan, cross-checked with the
    path label (.../dose_probe/<type>-<service>-w<N>/<run>)"""
    case_dir = Path(case_dir)
    m = _PROBE_DIR.search(case_dir.parent.name) or _PROBE_DIR.search(case_dir.name)
    path_id = (m["type"], m["service"], int(m["workers"])) if m else None
    sj = case_dir / "stress.json"
    if sj.exists():
        p = json.loads(sj.read_text())["plan"]
        ident = (p["fault"], p["target"], int(p["workers"]))
        if path_id and path_id != ident:
            raise SystemExit(f"{case_dir}: path says {path_id}, stress.json says {ident}")
        return ident
    if not path_id:
        raise SystemExit(f"{case_dir}: no stress.json and no <type>-<service>-w<N> label in the path")
    return path_id


def evaluate(ftype: str, case_dirs: list[Path], ranges_all: dict) -> dict:
    if ftype not in ranges_all:
        raise SystemExit(f"no RE2 range for {ftype}")
    rng = {s: (ranges_all[ftype][s]["primary"]["lo"], ranges_all[ftype][s]["primary"]["hi"]) for s in SERVICES}
    results: dict[int, dict[str, float | None]] = {}
    probes = []
    for d in case_dirs:
        t, svc, w = probe_identity(d)
        if t != ftype:
            raise SystemExit(f"{d}: a {t} probe, not {ftype}")
        inc = case_increments(Path(d), svc, ftype)
        if svc in results.setdefault(w, {}):
            raise SystemExit(f"two probes for ({ftype}, {svc}, w{w}): one probe per (type, service, dose)")
        results[w][svc] = inc["primary"]["increment"]
        probes.append({"service": svc, "workers": w, **inc})
    for w in results:
        for s in SERVICES:
            results[w].setdefault(s, None)
    return {"type": ftype, "primary_metric": PRIMARY[ftype], "probes": probes,
            "re2_secondary": {s: ranges_all[ftype][s]["secondary"] for s in SERVICES},
            "decision": decide(results, rng, COMMITTED[ftype])}


# ---- chaos templates (capture_incident.sh) ------------------------------------------------------

TEMPLATES = Path(__file__).resolve().parents[3] / "trackb" / "chaos" / "templates"
_STRESSORS_KEY = {"cpu": "cpu", "mem": "memory"}
_STRESSNG_OPT = {"disk": "--hdd", "socket": "--sock"}


def template_workers(fault: str, text: str) -> int | None:
    """the committed worker count in a template (cpu/mem: stressors.<key>.workers; disk/socket:
    stressngStressors --hdd N / --sock N); None for delay and loss"""
    if fault in _STRESSORS_KEY:
        m = re.findall(r"stressors:\s*\{\s*%s:\s*\{\s*workers:\s*(\d+)" % _STRESSORS_KEY[fault], text)
    elif fault in _STRESSNG_OPT:
        m = re.findall(r'stressngStressors:\s*"%s\s+(\d+)[\s"]' % _STRESSNG_OPT[fault], text)
    else:
        return None
    if len(m) != 1:
        raise ValueError(f"{fault} template: expected one worker count, found {m!r}")
    return int(m[0])


def fill_template(fault: str, text: str, name: str, target: str, duration: str, workers: int | None = None) -> str:
    """fill __NAME__/__TARGET__/__DURATION__; ``workers`` replaces only the cpu/mem worker count
    (every other parameter stays as committed); delay and loss take no workers"""
    if workers is not None:
        if fault not in _STRESSORS_KEY:
            raise ValueError(f"{fault}: the chaos template takes no worker override")
        if int(workers) < 1:
            raise ValueError("workers must be >= 1")
        pat = re.compile(r"(stressors:\s*\{\s*%s:\s*\{\s*workers:\s*)(\d+)" % _STRESSORS_KEY[fault])
        text, n = pat.subn(lambda m: m.group(1) + str(int(workers)), text)
        if n != 1:
            raise ValueError(f"{fault} template: {n} worker counts replaced, expected 1")
    for k, v in (("__NAME__", name), ("__TARGET__", target), ("__DURATION__", duration)):
        if k not in text:
            raise ValueError(f"template lacks {k}")
        text = text.replace(k, v)
    return text


# ---- CLI --------------------------------------------------------------------------------------

def _fmt(x) -> str:
    if x is None:
        return "-"
    a = abs(x)
    return f"{x:.4g}" if a < 1e4 else f"{x:.4e}"


def ranges_table(r: dict) -> str:
    lines = ["| type | service | metric | role | RE2 dev increments (3 cases) | min | max | delta | widened [lo, hi] | flags |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for t in STRESS_TYPES:
        for s in SERVICES:
            e = r[t][s]
            rows = [("primary", PRIMARY[t], e["primary"])] + [("secondary", m, v) for m, v in e["secondary"].items()]
            for role, metric, v in rows:
                incs = ", ".join(f"{c[-4:]}: {_fmt(x)}" for c, x in sorted(v["cases"].items()))
                lines.append(f"| {t} | {s} | {metric} | {role} | {incs} | {_fmt(v['min'])} | {_fmt(v['max'])} | {_fmt(v['delta'])} | "
                             f"[{_fmt(v['lo'])}, {_fmt(v['hi'])}] | "
                             f"{'; '.join(v['flags']) or ''} |")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    a1 = sub.add_parser("ranges")
    a1.add_argument("--cases", default="cases/clean")
    a1.add_argument("--json", help="write the ranges file (default location: trackb/chaos/re2-dev-dose-ranges.json)")
    a2 = sub.add_parser("decide")
    a2.add_argument("--type", required=True, choices=STRESS_TYPES)
    g = a2.add_mutually_exclusive_group()
    g.add_argument("--ranges", default=str(RANGES_FILE))
    g.add_argument("--cases", help="recompute the RE2 ranges from the dev cases instead of the ranges file")
    a2.add_argument("case_dirs", nargs="*")
    a3 = sub.add_parser("template", help="print a filled chaos template (capture_incident.sh)")
    a3.add_argument("--fault", required=True, choices=("cpu", "mem", "delay", "loss"))
    a3.add_argument("--name", required=True)
    a3.add_argument("--target", required=True)
    a3.add_argument("--duration", required=True)
    a3.add_argument("--workers", type=int)
    a4 = sub.add_parser("committed", help="print the committed worker count of a fault's template ('null' for delay/loss)")
    a4.add_argument("--fault", required=True, choices=("cpu", "mem", "disk", "socket", "delay", "loss"))
    a = ap.parse_args(argv)
    if a.cmd == "template":
        print(fill_template(a.fault, (TEMPLATES / f"{a.fault}.yaml").read_text(), a.name, a.target, a.duration,
                            a.workers), end="")
        return
    if a.cmd == "committed":
        print(json.dumps(template_workers(a.fault, (TEMPLATES / f"{a.fault}.yaml").read_text())))
        return
    if a.cmd == "ranges":
        r = re2_ranges(Path(a.cases))
        print(ranges_table(r))
        if a.json:
            doc = {"source": "decisions log 2026-11-29 'Dose-rule probes'; 36 RE2-OB dev cases of "
                             "tests/fixtures/g0/re2_ob_case_sources.csv; python -m provrca_bench.trackb.dose_rule ranges",
                   "statistic": "median over [t+60, t+600] - median over [t-600, t-60] (signed, closed intervals), "
                                "NaN dropped, empty pre or post window -> 0 (flagged)",
                   "widening": "decide uses [lo, hi] = [min - delta, max + delta], delta = max(resolution, "
                               "0.05 x |median of the 3 increments|); resolution: container-sockets 1, else 0",
                   "resolution": RESOLUTION, "widen_frac": WIDEN_FRAC,
                   "committed_workers": COMMITTED, "ladder": list(LADDER), "primary": PRIMARY,
                   "ranges": r}
            Path(a.json).write_text(json.dumps(doc, indent=1) + "\n")
        return
    ranges_all = re2_ranges(Path(a.cases)) if a.cases else load_ranges(Path(a.ranges))
    out = evaluate(a.type, [Path(d) for d in a.case_dirs], ranges_all)
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
