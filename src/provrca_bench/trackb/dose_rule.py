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
* **Decision** per type (``decide``): keep the committed step if the Track B increment lies inside
  RE2's range (inclusive) on both services; otherwise walk the type's ladder upwards or downwards
  from the committed step and take the smallest step inside on both; if none, keep the committed
  step and disclose. Secondary metrics are reported, never tuned.
* **The step** is the stressor's **worker count** for cpu, disk and socket (ladder 1, 2, 4, 8) and
  the memory **size in bytes** for mem (ladder 64MB, 128MB, 192MB, 212MB at workers 1), amended
  before any mem probe on 2026-12-04 after memStress's ``size`` was measured to be the total split
  across workers, which leaves the worker ladder unable to reach either RE2 range. A step's label is
  ``w<N>`` or ``s<SIZE>``; ``format_step``/``parse_step`` are a bijection (no ``64000KB`` for
  ``64MB``) because the ledger and ``probe_state`` are label-keyed. **The ladder is a closed set:**
  ``DOSE_PROBE_OVERRIDE`` lets an operator take a step out of order, never a dose off the ladder,
  and ``decide`` iterates the ladder rather than the results, so an off-ladder probe can never be
  returned as the decision.

  python -m provrca_bench.trackb.dose_rule ranges [--cases cases/clean] [--json OUT]
      RE2 dev ranges table (primary + secondary metrics); --json writes the committed ranges file
  python -m provrca_bench.trackb.dose_rule decide --type T [--ranges JSON | --cases DIR] CASE_DIR...
      each CASE_DIR a probe export (.../dose_probe/<type>-<service>-<step>/1); prints the increments
      and the decision as JSON. Exit 0 always (a pending or disclosed decision is not an error).
  python -m provrca_bench.trackb.dose_rule step --type T (--format | --parse | --check | --committed
      | --ladder | --kind | --label-of SVC STEP | --glob)
      the one place a step label, glob or ladder is spelled; the shell scripts go through it.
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

# ---- the ladder step per type ------------------------------------------------------------------
# cpu, disk and socket step on the stressor's worker count. mem steps on the memory *size*, because
# memStress's `size` is the total split across workers, so the worker ladder moves the container
# increment by only ~2.6 MB a step and cannot reach either RE2 range (measured 4 Dec 2026,
# 09-results/p5/2026-12-04-dose-probes/memstress-semantics/; decisions log 4 Dec, which fixes the
# size ladder below before any mem probe). A mem step is held as an integer number of BYTES: every
# comparison in `decide` is numeric and order-based, so the walk is unchanged, while the "64MB"
# string would sort lexicographically ("128MB" < "64MB") and break "the smallest step inside".
# Chaos Mesh parses sizes with go-humanize, so 64MB is 64,000,000 B, not 67,108,864.
STEP_KIND = {"cpu": "workers", "disk": "workers", "socket": "workers", "mem": "size"}
LADDERS = {"cpu": LADDER, "disk": LADDER, "socket": LADDER,
           "mem": (64_000_000, 128_000_000, 192_000_000, 212_000_000)}
#: the committed step per type: the worker count for cpu/disk/socket, the size in bytes for mem.
#: COMMITTED keeps its old meaning (the committed *worker count* of every type, mem included: its
#: worker count stays 1) so that `template_workers` can still be checked against it for all four.
COMMITTED_STEP = {"cpu": 2, "disk": 1, "socket": 2, "mem": 64_000_000}
#: the step each type's dose campaign **decided**, which is what increment 7 captures at. It is a
#: separate fact from COMMITTED_STEP, which is the dose the plan committed to *before* probing and
#: stays as the walk's base in every campaign artefact. Three types' decisions landed on their
#: committed step; mem's did not, and reading the committed value as the decision would have run
#: every increment-7 mem incident at 64MB (decisions log 2026-12-05 cpu, 2026-12-06 socket and disk,
#: 2026-12-07 mem; 09-results/p5/2026-12-05-cpu-dose-probes/, 2026-12-06-dose-probes/,
#: 2026-12-07-mem-dose-probes/).
DECIDED_STEP = {"cpu": 2, "disk": 1, "socket": 2, "mem": 212_000_000}
DECIDED_SOURCE = {
    "cpu": "decisions log 2026-12-05; 09-results/p5/2026-12-05-cpu-dose-probes/",
    "socket": "decisions log 2026-12-06; 09-results/p5/2026-12-06-dose-probes/",
    "disk": "decisions log 2026-12-06; 09-results/p5/2026-12-06-dose-probes/",
    "mem": "decisions log 2026-12-07; 09-results/p5/2026-12-07-mem-dose-probes/",
}
_SIZE_UNITS = {"KB": 10 ** 3, "MB": 10 ** 6, "GB": 10 ** 9}
_SIZE_RE = re.compile(r"^(?P<n>[1-9]\d*)(?P<u>KB|MB|GB)$")


def format_step(ftype: str, step: int) -> str:
    """the canonical label form of a step: "w2" for a worker count, "s64MB" for a mem size.

    For mem the size is rendered in the largest unit that divides it exactly, so the label and the
    byte value are a bijection: 64_000_000 -> "s64MB" and never "s64000KB" (`parse_step` refuses
    non-canonical spellings, which would otherwise be two labels for one step, and the ledger and
    `probe_state` are label-keyed)."""
    if STEP_KIND[ftype] == "workers":
        if int(step) < 1:
            raise ValueError(f"{ftype}: a worker step must be >= 1, got {step!r}")
        return f"w{int(step)}"
    return "s" + format_size(step)


def format_size(step: int) -> str:
    """bytes -> the canonical go-humanize string ("64MB"); exact division only"""
    step = int(step)
    if step <= 0:
        raise ValueError(f"a size step must be > 0, got {step!r}")
    for unit in ("GB", "MB", "KB"):
        if step % _SIZE_UNITS[unit] == 0:
            return f"{step // _SIZE_UNITS[unit]}{unit}"
    raise ValueError(f"size {step} B is not a whole number of KB: no canonical label")


def parse_step(ftype: str, text: str) -> int:
    """the inverse of `format_step`, refusing the other type's form and any non-canonical spelling"""
    kind = STEP_KIND[ftype]
    if kind == "workers":
        if not re.fullmatch(r"w[1-9]\d*", text):
            raise ValueError(f"{ftype} takes a worker step like 'w2', got {text!r}")
        return int(text[1:])
    if not text.startswith("s"):
        raise ValueError(f"{ftype} takes a size step like 's64MB', got {text!r}")
    return parse_size(text[1:])


def parse_size(text: str) -> int:
    """the canonical go-humanize string -> bytes; refuses MiB, lower case and non-canonical units"""
    m = _SIZE_RE.match(text)
    if not m:
        raise ValueError(f"size {text!r}: expected a canonical go-humanize size such as 64MB "
                         f"(not MiB, not lower case, no leading zero)")
    n = int(m["n"]) * _SIZE_UNITS[m["u"]]
    if format_size(n) != text:
        raise ValueError(f"size {text!r} is not canonical for {n} B (expected {format_size(n)!r}): "
                         f"two labels for one step would split the ledger")
    return n


for _t, _s in DECIDED_STEP.items():
    if _s not in LADDERS[_t]:  # a decided dose off the closed ladder would be unrunnable anyway
        raise AssertionError(f"decided {_t} step {_s} is not on its ladder {LADDERS[_t]}")
del _t, _s


def decided_step(ftype: str) -> int:
    """the step the dose campaign decided for this type: what increment 7 captures at.

    Not ``COMMITTED_STEP``: that is the pre-probe dose and the walk's base. They agree for cpu, disk
    and socket and differ for mem (64MB committed, 212MB decided)."""
    return DECIDED_STEP[ftype]


def on_ladder(ftype: str, step: int) -> bool:
    """the ladder is a closed set: the pre-registered rule admits no dose outside it (decisions log
    4 Dec). A4's DOSE_PROBE_OVERRIDE lets an operator take a step out of ORDER, never off the ladder."""
    return int(step) in LADDERS[ftype]


_PROBE_DIR = re.compile(r"(?P<type>cpu|mem|disk|socket)-(?P<service>[a-z]+)-"
                        r"(?:w(?P<workers>\d+)|s(?P<size>[1-9]\d*(?:KB|MB|GB)))$")


def probe_step(m) -> int:
    """the step of a matched probe label, refusing the wrong form for the type (fail closed: a stale
    mem `-w1` label from before the 4 Dec amendment must not be read as a size, nor skipped)"""
    ftype = m["type"]
    if STEP_KIND[ftype] == "workers":
        if m["workers"] is None:
            raise ValueError(f"{ftype} probe label uses a size step, but {ftype} steps on workers")
        return int(m["workers"])
    if m["size"] is None:
        raise ValueError(f"mem probe label uses a worker step (-w{m['workers']}), but since the "
                         f"4 Dec amendment mem steps on size (-s64MB)")
    return parse_size(m["size"])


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
           committed: int, ladder=LADDER, invalid_twice=frozenset(), flagged: dict | None = None,
           step_kind: str = "workers", ftype: str | None = None) -> dict:
    """the pre-registered decision, with `step`/`step_label` added to every return (see
    `_decide_core` for the rule itself and `_with_step` for the added keys)."""
    d = _decide_core(results, ranges, committed, ladder, invalid_twice, flagged, step_kind, ftype)
    return _with_step({**d, "_ftype": ftype})


def _decide_core(results: dict[int, dict[str, float | None]], ranges: dict[str, tuple[float, float]],
                 committed: int, ladder=LADDER, invalid_twice=frozenset(), flagged: dict | None = None,
                 step_kind: str = "workers", ftype: str | None = None) -> dict:
    """Apply the per-type decision to the probes made so far.

    results: {workers: {service: increment}} of the complete probes; invalid_twice: {(workers,
    service)} whose probe was invalid twice (recorded missing: the step is done and not inside;
    inc7 review R4), as distinct from a step not yet probed (pending); flagged: {(workers, service):
    [flags]} of probes whose primary column is missing or whose post window is empty (inc7 review
    A2): any flag stops the walk with status "needs_review". ranges: {service: (lo, hi)}, the
    widened bounds. Returns {"status": "final" | "pending" | "needs_review", "workers", "rule",
    "disclose", "next_probe", "direction", "positions"}.

    Ladder walk (decisions log amendment, before any probe): the direction is up if the committed
    dose is below the range on every service, down if above on every service, both otherwise. Up:
    the ladder steps above the committed dose in ascending order, stopping at the first inside on both
    (the steps below it are taken to stay below the range: monotonicity assumed and disclosed), or once
    a service is above its range (same assumption). Down: every step below the committed dose is
    probed and the smallest inside on both is taken. Both: every other ladder step is probed and the
    smallest inside on both is taken. The committed dose invalid twice on a service leaves the
    direction unknown: needs_review."""
    svcs = sorted(ranges)
    inv = {(int(w), s) for w, s in invalid_twice}
    steps_seen = sorted(set(results) | {w for w, _ in inv})
    noun = "worker count" if step_kind == "workers" else "size"
    lab = (lambda w: format_step(ftype, w)) if ftype else (lambda w: f"w{w}")

    def pos_of(w, s):
        if (w, s) in inv:
            return "invalid_twice"
        if s not in (results.get(w) or {}):
            return "not_probed"
        return position(results[w][s], *ranges[s])
    pos = {w: {s: pos_of(w, s) for s in svcs} for w in steps_seen}
    done = lambda w: all(pos_of(w, s) != "not_probed" for s in svcs)          # noqa: E731
    ok = lambda w: all(pos_of(w, s) == "inside" for s in svcs)                # noqa: E731
    base = {"committed": committed, "positions": pos, "ranges": {s: list(ranges[s]) for s in svcs},
            "invalid_twice": sorted([w, s] for w, s in inv),
            "step_kind": step_kind, "committed_label": lab(committed),
            "ladder": list(ladder), "ladder_labels": [lab(w) for w in ladder]}
    if flagged:
        return {**base, "status": "needs_review", "workers": None, "next_probe": None, "direction": None,
                "disclose": False, "flags": {f"{lab(w)}/{s}": v for (w, s), v in sorted(flagged.items())},
                "rule": "a probe's primary column is missing or its post window empty: no walking, review"}
    if not done(committed):
        return {**base, "status": "pending", "workers": None, "next_probe": committed, "direction": None,
                "disclose": False, "rule": "probe the committed dose first"}
    if ok(committed):
        return {**base, "status": "final", "workers": committed, "next_probe": None, "direction": None,
                "disclose": False, "rule": "committed dose inside RE2's range on both services: keep it"}
    cp = set(pos[committed].values())
    if "invalid_twice" in cp or "missing" in cp:
        return {**base, "status": "needs_review", "workers": None, "next_probe": None, "direction": None,
                "disclose": False, "rule": "the committed dose has no valid probe on a service: direction unknown, review"}
    direction = "up" if cp == {"below"} else "down" if cp == {"above"} else "both"
    if direction == "up":
        steps = [w for w in ladder if w > committed]
    elif direction == "down":
        steps = [w for w in ladder if w < committed]
    else:
        steps = [w for w in ladder if w != committed]
    # K51 (fixed 2026-12-13). The walk may stop early, so the steps it VISITED are the only ones it
    # has evidence about: `inside_steps` ranges over `walked`, never over all of `steps`. Ranging
    # over all of them let a step beyond the stop win a verdict whose rule string claims minimality
    # the walk never established -- and suppressed the `pending` that a hole below it should raise.
    walked: list[int] = []
    stopped_on = None
    for w in steps:
        if not done(w):
            return {**base, "status": "pending", "workers": None, "next_probe": w, "direction": direction,
                    "disclose": False, "walked": list(walked), "walked_labels": [lab(x) for x in walked],
                    "skipped": [], "stopped_on": None,
                    "rule": f"committed dose outside; probe the ladder {direction}"}
        walked.append(w)
        if direction == "up" and ok(w):
            stopped_on = "inside"
            break
        if direction == "up" and "above" in pos[w].values():
            stopped_on = "above"
            break
    skipped = [w for w in steps if w not in walked]
    walk = {"walked": list(walked), "walked_labels": [lab(w) for w in walked],
            "skipped": skipped, "stopped_on": stopped_on}

    # Stopping on "above" asserts that no larger step can be inside, which is monotonicity. A larger
    # step already probed and inside on both says otherwise: the assumption the stop rests on is
    # false here, or the ladder was probed out of order (DOSE_PROBE_OVERRIDE). Either way the data
    # cannot support a verdict, and quietly disclosing the committed dose would bury the evidence.
    contradicts = sorted(w for w in skipped if done(w) and ok(w)) if stopped_on == "above" else []
    if contradicts:
        return {**base, **walk, "status": "needs_review", "workers": None, "next_probe": None,
                "direction": direction, "disclose": False,
                "rule": (f"the walk stopped at {lab(walked[-1])} because a service was above its range, "
                         f"but {', '.join(lab(w) for w in contradicts)} is already probed and inside on "
                         "both: the monotonicity the stop assumes does not hold here, review")}

    inside_steps = sorted(w for w in walked if ok(w))
    if inside_steps:
        # Every step smaller than the stop was walked, so the minimum over `walked` is the minimum
        # full stop: only larger steps can be skipped, and a larger step cannot be a smaller one.
        w = inside_steps[0]
        return {**base, **walk, "status": "final", "workers": w, "next_probe": None, "direction": direction,
                "disclose": False, "rule": f"smallest ladder {noun} inside RE2's range on both services"}
    rule = "no ladder step inside on both services: keep the committed dose and disclose"
    if skipped:
        rule = (f"no ladder step inside on both services up to {lab(walked[-1])}, where a service went "
                f"above its range: keep the committed dose and disclose "
                f"({', '.join(lab(w) for w in skipped)} unprobed, monotonicity assumed)")
    return {**base, **walk, "status": "final", "workers": committed, "next_probe": None,
            "direction": direction, "disclose": True, "rule": rule}


def _with_step(d: dict) -> dict:
    """every `decide` return carries `step` and `step_label` beside `workers`; `workers` stays
    populated only for worker-stepped types, so cpu/disk/socket output is byte-identical to before
    and a mem decision never reports a size under the name "workers"."""
    kind, ftype = d.get("step_kind", "workers"), d.get("_ftype")
    lab = (lambda w: format_step(ftype, w)) if ftype else (lambda w: f"w{w}")
    out = dict(d)
    out.pop("_ftype", None)
    step = d.get("workers")
    out["step"] = step
    out["step_label"] = lab(step) if step is not None else None
    out["next_probe_label"] = lab(d["next_probe"]) if d.get("next_probe") is not None else None
    if kind != "workers":
        out["workers"] = None           # a size is never reported under the name "workers"
    return out


def probe_permitted(decision: dict, step: int) -> bool:
    """inc7 review A4: a probe at `step` is on-rule only as the decision's next step"""
    return decision.get("status") == "pending" and decision.get("next_probe") == step


# ---- probe bookkeeping (dose_probes.sh; inc7 review R3, R4, A3) -----------------------------------

MARKER = ".export_complete"


def label_of(ftype: str, service: str, step: int) -> str:
    """the one place a probe label is spelled. dose_probes.sh goes through the `step` CLI rather
    than spelling labels itself, so the shell and the module cannot drift apart."""
    return f"dose_probe/{ftype}-{service}-{format_step(ftype, step)}"


def read_ledger(path) -> list[dict]:
    p = Path(path) if path else None
    if not p or not p.exists():
        return []
    return [json.loads(x) for x in p.read_text().splitlines() if x.strip()]


def probe_state(label: str, case_dir: Path, ledger: list[dict]) -> dict:
    """the state of one probe label, from its ledger entries and case dir.

    Ledger stages: "preflight" (refused before INJECT: lock busy, inotify, START gate, ...; never an
    attempt), "capture" (reached INJECT, per stress-actions.jsonl `inject_reached`; rc), "export" (rc
    0 done, 3 invalid, other failed), "retry_override" (an operator reset: only later entries count
    for failure). States: complete (CASE/.export_complete names the RAW of an export rc 0 entry);
    invalid_twice; export_due (the last entry is a capture rc 0 not yet exported); rerun_due (one
    invalid export: re-run with RERUN_OF, RERUN_INDEX 1); failed (a
    captured attempt failed, or an export failed other than invalid, or rc 0 without the marker);
    todo."""
    es = [e for e in ledger if e.get("label") == label]
    last_reset = max((i for i, e in enumerate(es) if e.get("stage") == "retry_override"), default=-1)
    live = es[last_reset + 1:]
    exports = [e for e in live if e.get("stage") == "export"]
    marker = Path(case_dir) / MARKER
    mk = json.loads(marker.read_text()) if marker.exists() else None
    ok_raws = {e.get("raw") for e in exports if e.get("rc") == 0}
    if mk and mk.get("raw") in ok_raws:
        return {"label": label, "state": "complete", "raw": mk["raw"]}
    invalid = [e for e in exports if e.get("rc") == 3]
    failed = [e for e in live if (e.get("stage") == "capture" and e.get("rc") != 0)
              or (e.get("stage") == "export" and e.get("rc") not in (0, 3))]
    if ok_raws:
        failed.append({"reason": "export rc 0 without a matching .export_complete marker"})
    if failed:
        return {"label": label, "state": "failed", "entries": failed}
    if live and live[-1].get("stage") == "capture" and live[-1].get("rc") == 0:
        return {"label": label, "state": "export_due", "raw": live[-1].get("raw"),
                "rerun_index": live[-1].get("rerun_index", 0)}
    if len(invalid) >= 2:
        return {"label": label, "state": "invalid_twice", "raws": [e.get("raw") for e in invalid]}
    if len(invalid) == 1:
        return {"label": label, "state": "rerun_due", "rerun_of": invalid[0].get("raw"), "rerun_index": 1}
    return {"label": label, "state": "todo", "rerun_index": 0}


def ledger_invalid_twice(ftype: str, ledger: list[dict], probe_root: Path) -> set[tuple[int, str]]:
    out = set()
    for lab in {e.get("label") for e in ledger if e.get("label")}:
        tail = lab.split("/")[-1]
        m = _PROBE_DIR.search(tail)
        if not m:
            # a label this type could own but whose step form is wrong (e.g. a stale mem `-w1` from
            # before the 4 Dec amendment) must not be skipped in silence: it would drop an
            # invalid-twice record and let the walk continue as if the step had never been tried.
            if tail.startswith(f"{ftype}-"):
                raise SystemExit(f"ledger label {lab!r} looks like a {ftype} probe but its step form "
                                 f"is not {STEP_KIND[ftype]}: refusing rather than ignoring it")
            continue
        if m["type"] != ftype:
            continue
        try:                       # the step form is checked before the state, so a stale label is
            step = probe_step(m)   # refused even when it has not yet reached invalid_twice
        except ValueError as e:
            raise SystemExit(f"ledger label {lab!r}: {e}") from None
        case = Path(probe_root) / tail / "1"
        if probe_state(lab, case, ledger)["state"] == "invalid_twice":
            out.add((step, m["service"]))
    return out


# ---- probes -----------------------------------------------------------------------------------

def plan_step(ftype: str, plan: dict) -> int:
    """the step a capture actually applied, from stress.json's plan. Fails closed when a mem capture
    carries no size: any capture made before the 4 Dec amendment, or any hand run without --size,
    must be refused rather than read as the committed dose."""
    if STEP_KIND[ftype] == "workers":
        return int(plan["workers"])
    if plan.get("size_bytes") is not None:
        n = int(plan["size_bytes"])
        if plan.get("size") and parse_size(plan["size"]) != n:
            raise SystemExit(f"stress.json disagrees with itself: size {plan['size']!r} is not "
                             f"{n} B")
        return n
    size = plan.get("size")
    if size in (None, ""):
        raise SystemExit("a mem probe whose stress.json plan has no `size`: since the 4 Dec "
                         "amendment the mem step IS the size, so this capture cannot be placed on "
                         "the ladder (re-run it with --size)")
    return parse_size(size)


def probe_identity(case_dir: Path) -> tuple[str, str, int]:
    """(type, service, step) of a probe export, from stress.json's plan, cross-checked with the path
    label (.../dose_probe/<type>-<service>-<step>/<run>; step "w<N>" for cpu/disk/socket, "s<SIZE>"
    for mem). The step is the worker count for cpu/disk/socket and the size in bytes for mem."""
    case_dir = Path(case_dir)
    m = _PROBE_DIR.search(case_dir.parent.name) or _PROBE_DIR.search(case_dir.name)
    path_id = (m["type"], m["service"], probe_step(m)) if m else None
    sj = case_dir / "stress.json"
    if sj.exists():
        p = json.loads(sj.read_text())["plan"]
        ident = (p["fault"], p["target"], plan_step(p["fault"], p))
        if path_id and path_id != ident:
            raise SystemExit(f"{case_dir}: path says {path_id}, stress.json says {ident}")
        return ident
    if not path_id:
        raise SystemExit(f"{case_dir}: no stress.json and no <type>-<service>-<step> label in the path")
    return path_id


def probe_flags(inc: dict) -> list[str]:
    """inc7 review A2: a missing primary column or an empty post window cannot be read as 'below'"""
    p = inc["primary"]
    return ["missing_column"] if p.get("missing_column") else ["post_missing"] if p.get("post_missing") else []


def cluster_fingerprint(case_dir: Path) -> str | None:
    sj = Path(case_dir) / "stress.json"
    if not sj.exists():
        return None
    return ((json.loads(sj.read_text())["plan"].get("cluster") or {}).get("fingerprint"))


def evaluate(ftype: str, case_dirs: list[Path], ranges_all: dict, ledger: list[dict] | None = None,
             probe_root: Path | None = None, require_marker: bool = True) -> dict:
    """increments and the decision over the complete probes of one type. A case without
    .export_complete is ignored (listed); probes of different cluster fingerprints (images, limits,
    chaos-daemon image; inc7 review A7) or without one are refused."""
    if ftype not in ranges_all:
        raise SystemExit(f"no RE2 range for {ftype}")
    rng = {s: (ranges_all[ftype][s]["primary"]["lo"], ranges_all[ftype][s]["primary"]["hi"]) for s in SERVICES}
    results: dict[int, dict[str, float | None]] = {}
    probes, ignored, flagged, fps = [], [], {}, {}
    for d in case_dirs:
        d = Path(d)
        if require_marker and not (d / MARKER).exists():
            ignored.append(str(d)); continue
        t, svc, w = probe_identity(d)
        if t != ftype:
            raise SystemExit(f"{d}: a {t} probe, not {ftype}")
        inc = case_increments(d, svc, ftype)
        if svc in results.setdefault(w, {}):
            raise SystemExit(f"two probes for ({ftype}, {svc}, {format_step(ftype, w)}): "
                             f"one probe per (type, service, dose)")
        results[w][svc] = inc["primary"]["increment"]
        fl = probe_flags(inc)
        if fl:
            flagged[(w, svc)] = fl
        fps[str(d)] = cluster_fingerprint(d)
        probes.append({"service": svc, "step": w, "step_label": format_step(ftype, w),
                       "workers": w if STEP_KIND[ftype] == "workers" else None,
                       "flags": fl, "cluster_fingerprint": fps[str(d)], **inc})
    results = {w: v for w, v in results.items() if v}
    if fps and (None in fps.values() or len(set(fps.values())) > 1):
        raise SystemExit(f"probes from different or unrecorded cluster states (A7): {fps}")
    inv = ledger_invalid_twice(ftype, ledger or [], probe_root) if ledger and probe_root else set()
    return {"type": ftype, "primary_metric": PRIMARY[ftype], "step_kind": STEP_KIND[ftype],
            "probes": probes, "ignored_incomplete": ignored,
            "re2_secondary": {s: ranges_all[ftype][s]["secondary"] for s in SERVICES},
            "decision": decide(results, rng, COMMITTED_STEP[ftype], ladder=LADDERS[ftype],
                               invalid_twice=inv, flagged=flagged,
                               step_kind=STEP_KIND[ftype], ftype=ftype)}


# ---- chaos templates (capture_incident.sh) ------------------------------------------------------

TEMPLATES = Path(__file__).resolve().parents[3] / "trackb" / "chaos" / "templates"
_STRESSORS_KEY = {"cpu": "cpu", "mem": "memory"}
_STRESSNG_OPT = {"disk": "--hdd", "socket": "--sock"}


def template_size(fault: str, text: str) -> int | None:
    """the committed memory size in a template, in bytes; None for every type but mem. Pins the
    committed mem dose to the YAML the way `template_workers` pins the committed worker count: since
    the 4 Dec amendment the mem dose is TWO numbers (workers 1 and size 64MB) and both must match."""
    if fault != "mem":
        return None
    m = re.findall(r'memory:\s*\{[^}]*size:\s*"([^"]+)"', text)
    if len(m) != 1:
        raise ValueError(f"mem template: expected one size, found {m!r}")
    return parse_size(m[0])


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


def fill_template(fault: str, text: str, name: str, target: str, duration: str, workers: int | None = None,
                  size: str | None = None) -> str:
    """fill __NAME__/__TARGET__/__DURATION__; ``workers`` replaces only the cpu/mem worker count
    (every other parameter stays as committed); delay and loss take no workers. ``size`` (mem only,
    default None = the committed size) exists so a later amendment can vary the memory size (inc7
    review R6: Chaos Mesh documents memory size as the total, not per worker); unused today."""
    if size is not None:
        if fault != "mem" or not re.fullmatch(r"[1-9]\d*(KB|MB|GB)", size):
            raise ValueError(f"size {size!r}: mem only, e.g. 64MB")
        text, n = re.subn(r'(memory:\s*\{[^}]*size:\s*")[^"]+(")', lambda m: m.group(1) + size + m.group(2), text)
        if n != 1:
            raise ValueError(f"mem template: {n} sizes replaced, expected 1")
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
    a2.add_argument("--ledger", help="dose_probe/attempts.jsonl: invalid-twice steps (R4)")
    a2.add_argument("--probe-root", help="the dose_probe dir holding <type>-<svc>-w<N>/1")
    a5 = sub.add_parser("probe-state", help="state of one probe label (dose_probes.sh)")
    a5.add_argument("--label", required=True); a5.add_argument("--case", required=True)
    a5.add_argument("--ledger", required=True)
    a3 = sub.add_parser("template", help="print a filled chaos template (capture_incident.sh)")
    a3.add_argument("--fault", required=True, choices=("cpu", "mem", "delay", "loss"))
    a3.add_argument("--name", required=True)
    a3.add_argument("--target", required=True)
    a3.add_argument("--duration", required=True)
    a3.add_argument("--workers", type=int)
    a3.add_argument("--size")
    a4 = sub.add_parser("committed", help="print the committed worker count of a fault's template ('null' for delay/loss)")
    a4.add_argument("--fault", required=True, choices=("cpu", "mem", "disk", "socket", "delay", "loss"))
    a6 = sub.add_parser("step", help="the ladder step of a type: format, parse, label and ladder "
                                     "(dose_probes.sh and capture_incident.sh go through this, so "
                                     "the shell never spells a label or a ladder itself)")
    a6.add_argument("--type", required=True, choices=STRESS_TYPES)
    a6.add_argument("--format", help="a step (worker count, or bytes for mem) -> its label, e.g. s64MB")
    a6.add_argument("--parse", help="a step label (w2, s64MB) -> the step")
    a6.add_argument("--parse-size", help="a size string (64MB) -> bytes; mem only")
    a6.add_argument("--check", help="exit 0 if the step is on the type's ladder, 2 if not")
    a6.add_argument("--committed", action="store_true", help="the committed step (pre-probe)")
    a6.add_argument("--decided", action="store_true",
                    help="the step the dose campaign decided: what increment 7 captures at")
    a6.add_argument("--ladder", action="store_true", help="the type's ladder, one step per line")
    a6.add_argument("--kind", action="store_true", help="'workers' or 'size'")
    a6.add_argument("--label-of", nargs=2, metavar=("SERVICE", "STEP"), help="the full probe label")
    a6.add_argument("--glob", action="store_true", help="the shell glob matching this type's probe dirs")
    a = ap.parse_args(argv)
    if a.cmd == "step":
        t = a.type
        if a.kind:
            print(STEP_KIND[t]); return
        if a.committed:
            print(COMMITTED_STEP[t]); return
        if a.decided:
            print(decided_step(t)); return
        if a.ladder:
            print("\n".join(str(x) for x in LADDERS[t])); return
        if a.glob:
            print(f"{t}-*-" + ("w*" if STEP_KIND[t] == "workers" else "s*")); return
        if a.parse_size is not None:
            if STEP_KIND[t] != "size":
                raise SystemExit(f"--parse-size: {t} steps on {STEP_KIND[t]}, not size")
            print(parse_size(a.parse_size)); return
        if a.parse is not None:
            print(parse_step(t, a.parse)); return
        if a.check is not None:
            step = parse_size(a.check) if (STEP_KIND[t] == "size" and not a.check.isdigit()) else int(a.check)
            if not on_ladder(t, step):
                raise SystemExit(f"{a.check} is not on the {t} ladder "
                                 f"{[format_step(t, x) for x in LADDERS[t]]}: the pre-registered rule "
                                 f"admits no dose outside it (decisions log 4 Dec)")
            print(step); return
        if a.label_of:
            svc, step = a.label_of
            step = parse_size(step) if (STEP_KIND[t] == "size" and not step.isdigit()) else int(step)
            print(label_of(t, svc, step)); return
        if a.format is not None:
            print(format_step(t, int(a.format))); return
        raise SystemExit("step: give one of --format, --parse, --parse-size, --check, --committed, "
                         "--decided, --ladder, --kind, --label-of, --glob")
    if a.cmd == "template":
        print(fill_template(a.fault, (TEMPLATES / f"{a.fault}.yaml").read_text(), a.name, a.target, a.duration,
                            a.workers, a.size), end="")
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
                   # added 4 Dec with the mem size ladder (decisions log): the step each type walks.
                   # `committed_workers` and `ladder` keep their old meaning and values.
                   "step_kind": STEP_KIND, "committed_step": COMMITTED_STEP,
                   # added 14 Dec, before increment 7: the step each type's campaign DECIDED, which
                   # is a different fact from the committed one and differs for mem.
                   "decided_step": DECIDED_STEP, "decided_source": DECIDED_SOURCE,
                   "ladders": {t: list(LADDERS[t]) for t in STRESS_TYPES},
                   "ranges": r}
            Path(a.json).write_text(json.dumps(doc, indent=1) + "\n")
        return
    if a.cmd == "probe-state":
        print(json.dumps(probe_state(a.label, Path(a.case), read_ledger(a.ledger))))
        return
    ranges_all = re2_ranges(Path(a.cases)) if a.cases else load_ranges(Path(a.ranges))
    out = evaluate(a.type, [Path(d) for d in a.case_dirs], ranges_all, read_ledger(a.ledger),
                   Path(a.probe_root) if a.probe_root else None)
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
