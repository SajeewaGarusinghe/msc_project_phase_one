"""The capture window, and the one trim that bounds a case to it (K40, decided 13 Dec 2026).

Before this module, an exported case carried records from outside its own window: the post-hoc
``kubectl logs --since-time`` has no end bound (``lib_capture.sh:266``) and the trace converter was
given no window at all (``export_case.sh``), so ``logs.csv`` ran past ``window.json``'s ``end`` by up
to 83 s and ``traces.csv`` ran past it *and* before ``start`` -- 4.23 % of log rows and 3.89 % of
spans over the 41 cases of the first campaign. The overrun is the elapsed time of the capture
procedure after ``END``, not a measurement of the system; RE2-OB's released development cases carry
**0** out-of-window log rows in 5.92 M and 0 out-of-window spans in 35 of 36 cases, so an untrimmed
Track B case is not comparable with the track it is compared against.
Census, decision and pre-registration: ``09-results/p5/2026-12-13-k40-decision/``.

**The predicate is per modality, and it bounds a record's START.** The window is closed, both ends,
and the comparison is exact -- not on the whole second, which would keep up to 94 rows per case that
lie past ``end`` (the two conventions differ, and the earlier figures were the whole-second ones).

===============================  ====================  ==============  ================================
modality                         field                 unit            kept iff
===============================  ====================  ==============  ================================
``logs.csv``                     ``timestamp``         ns              ``start*10**9 <= t <= end*10**9``
``traces.csv``                   ``startTime``         us              ``start*10**6 <= t <= end*10**6``
``istio-proxy-access.jsonl``     the kubelet's ``time``  RFC3339Nano   as ``logs.csv``, after parsing
===============================  ====================  ==============  ================================

What this delivers is exactly *no record starts outside the window*. It does **not** deliver "no
record outside the window": a kept span's ``duration`` may still cross ``end``, because a span is an
interval and the window bounds its start. That count is reported (``crossing_end``) rather than
hidden. Trimming a span on its *end* instead was rejected: of the spans that start before the window,
at most 0.0036 % of a case's spans end inside it (measured on the three hardest cases), while
keeping whole traces would re-import the post-window tail through the back door.

The same ``Window`` filters G1-T4's live side (``live_reader.g1_t4``), so the gate's
``len(live) == len(conv)`` assertion still holds exactly on a trimmed case and the gate also tests
this trim's determinism. A case exported before this module has no ``window_trim.json`` and is not
filtered on either side, so G1-T4 is unchanged on the 41 earlier cases.
"""
from __future__ import annotations

import csv
import datetime as _dt
import json
import os
from dataclasses import dataclass
from pathlib import Path

NS = 1_000_000_000
US = 1_000_000

#: Written into the case by ``export_case.sh``; its presence is what marks a case as trimmed.
TRIM_FILE = "window_trim.json"


@dataclass(frozen=True)
class Window:
    """A capture window in whole unix seconds, closed at both ends."""

    start: int
    end: int

    def __post_init__(self) -> None:
        if not (isinstance(self.start, int) and isinstance(self.end, int)):
            raise TypeError("window bounds are whole unix seconds")
        if self.end < self.start:
            raise ValueError(f"window end {self.end} precedes start {self.start}")

    # -- bounds, in the unit each modality is stored in -----------------------------------
    @property
    def start_ns(self) -> int:
        return self.start * NS

    @property
    def end_ns(self) -> int:
        return self.end * NS

    @property
    def start_us(self) -> int:
        return self.start * US

    @property
    def end_us(self) -> int:
        return self.end * US

    def contains_ns(self, t: int) -> bool:
        return self.start_ns <= t <= self.end_ns

    def contains_us(self, t: int) -> bool:
        return self.start_us <= t <= self.end_us

    def as_dict(self) -> dict:
        return {"start": self.start, "end": self.end, "seconds": self.end - self.start}


def from_window_json(path: str | Path) -> Window:
    """The capture's own window (``$RAW/window.json``)."""
    w = json.loads(Path(path).read_text())
    return Window(int(w["start"]), int(w["end"]))


def from_metrics_csv(path: str | Path) -> Window:
    """The window a finished case states: the extent of ``metrics.csv``.

    The metrics are built by a range query over ``[start, end]`` at step 1, so this equals the
    capture's ``window.json`` exactly -- checked on all 41 cases of the first campaign. It is the
    only window a case carries, since the RE2 layout has no ``window.json``.
    """
    first = last = None
    with open(path, newline="") as f:
        r = csv.reader(f)
        next(r, None)
        for row in r:
            if row and row[0]:
                t = int(float(row[0]))
                first = t if first is None else first
                last = t
    if first is None:
        raise ValueError(f"{path} has no rows")
    return Window(first, last)


def rfc3339_to_ns(ts: str) -> int:
    """``kubectl logs --timestamps`` prefix -> integer nanoseconds.

    Exact, with no float step: the fraction is padded to nine digits and added as an integer.
    Agrees with ``RCAEval.convert.common.to_unix_ns``, which is what writes ``logs.csv``'s
    ``timestamp`` -- asserted in ``tests/test_p5_trackb.py``, so the trim cannot drift from the
    converter that reads the file afterwards.
    """
    s = ts.strip().rstrip("Z")
    sec, _, frac = s.partition(".")
    t = _dt.datetime.strptime(sec, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=_dt.timezone.utc)
    return int(t.timestamp()) * NS + int((frac + "000000000")[:9] or 0)


def _counts(unit_per_s: int) -> dict:
    return {"input": 0, "kept": 0, "dropped_before_start": 0, "dropped_after_end": 0,
            "max_before_start_s": 0.0, "max_after_end_s": 0.0, "_unit_per_s": unit_per_s}


def _count(acc: dict, t: int, window: Window) -> bool:
    """Count one record and say whether it is kept."""
    u = acc["_unit_per_s"]
    lo, hi = window.start * u, window.end * u
    acc["input"] += 1
    if t < lo:
        acc["dropped_before_start"] += 1
        acc["max_before_start_s"] = max(acc["max_before_start_s"], round((lo - t) / u, 3))
        return False
    if t > hi:
        acc["dropped_after_end"] += 1
        acc["max_after_end_s"] = max(acc["max_after_end_s"], round((t - hi) / u, 3))
        return False
    acc["kept"] += 1
    return True


def _close(acc: dict, field: str, unit: str) -> dict:
    """Finish a counter: drop the private unit and assert the arithmetic closes."""
    unit_per_s = acc.pop("_unit_per_s")
    total = acc["kept"] + acc["dropped_before_start"] + acc["dropped_after_end"]
    if total != acc["input"]:
        raise AssertionError(f"window trim accounting does not close: {total} != {acc['input']}")
    return {"field": field, "unit": unit, "unit_per_second": unit_per_s, **acc}


def count_ns(timestamps, window: Window, field: str = "timestamp") -> dict:
    """Count an iterable of nanosecond timestamps against the window (nothing is written)."""
    acc = _counts(NS)
    for t in timestamps:
        _count(acc, int(t), window)
    return _close(acc, field, "nanoseconds")


def trim_jsonl(src: str | Path, dst: str | Path, window: Window, key, field: str,
               unit_per_s: int = NS) -> dict:
    """Copy a JSON Lines file, keeping only records whose ``key(record)`` is in the window.

    ``key`` returns the record's start in ``unit_per_s`` units, or ``None`` for a record with no
    usable timestamp -- which is **kept**, never silently dropped: a record the trim cannot place is
    a parsing question, not a window question, and the stream checks already report it.
    """
    acc = _counts(unit_per_s)
    unplaced = 0
    with open(src) as fin, open(dst, "w") as fout:
        for line in fin:
            if not line.strip():
                continue
            rec = json.loads(line)
            t = key(rec)
            if t is None:
                unplaced += 1
                acc["input"] += 1
                acc["kept"] += 1
                fout.write(line if line.endswith("\n") else line + "\n")
                continue
            if _count(acc, int(t), window):
                fout.write(line if line.endswith("\n") else line + "\n")
    out = _close(acc, field, "nanoseconds" if unit_per_s == NS else "microseconds")
    out["kept_without_timestamp"] = unplaced
    return out


def trim_traces_csv(path: str | Path, window: Window, out: str | Path | None = None) -> dict:
    """Bound ``traces.csv`` to the window on ``startTime`` (microseconds), in place by default.

    Also reports what the trim costs, per the pre-registration: the parent/child pairs it splits
    (a split pair becomes an unmatched attempt -- a tier the matcher already has, and on which R1
    and R2 abstain) and the kept spans whose ``duration`` crosses ``end``.

    Two passes, so memory does not grow with the case: the first counts and learns which span ids
    are kept, the second streams the kept rows out. A case holds ~400,000 spans and this runs on the
    export path beside a live cluster. The output is written to a temporary file in the same
    directory and moved into place with ``os.replace``, so an interrupted trim cannot leave a
    half-written ``traces.csv`` where a whole one was.

    Duplicate span ids -- an attack class the project reports and never drops -- collapse in the
    parent map, so the split-pair counts treat them as one span. ``check_case`` asserts span-id
    uniqueness separately; the counts here are diagnostic, not a gate.
    """
    path = Path(path)
    out = Path(out) if out else path
    acc = _counts(US)
    keep_ids, drop_ids, parents = set(), set(), {}
    crossing_end = 0

    def _spans():
        with open(path, newline="") as f:
            reader = csv.DictReader(f)
            if not reader.fieldnames or "startTime" not in reader.fieldnames:
                raise ValueError(f"{path} has no startTime column")
            yield reader.fieldnames
            for rec in reader:
                v = rec.get("startTime")
                if v in (None, ""):
                    raise ValueError(f"{path} has a span with no startTime")
                yield rec, int(float(v))

    gen = _spans()
    fieldnames = next(gen)
    for rec, t in gen:
        kept = _count(acc, t, window)
        sid = rec.get("spanID", "")
        parents[sid] = rec.get("parentSpanID", "") or ""
        (keep_ids if kept else drop_ids).add(sid)
        if kept:
            d = rec.get("duration")
            if d not in (None, "") and t + int(float(d)) > window.end_us:
                crossing_end += 1

    tmp = out.with_name(out.name + ".window-trim.tmp")
    written = 0
    with open(tmp, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        gen = _spans()
        next(gen)
        for rec, t in gen:
            if window.contains_us(t):
                writer.writerow(rec)
                written += 1
    if written != acc["kept"]:
        tmp.unlink(missing_ok=True)
        raise AssertionError(f"window trim wrote {written} spans, counted {acc['kept']}")
    os.replace(tmp, out)

    split_child_kept = sum(1 for s in keep_ids if parents.get(s) in drop_ids)
    split_parent_kept = sum(1 for s in drop_ids if parents.get(s) in keep_ids)
    pairs = sum(1 for s, p in parents.items() if p in parents)
    res = _close(acc, "startTime", "microseconds")
    res["resolvable_parent_child_pairs"] = pairs
    res["pairs_split_child_kept_parent_dropped"] = split_child_kept
    res["pairs_split_parent_kept_child_dropped"] = split_parent_kept
    res["pairs_split_total"] = split_child_kept + split_parent_kept
    res["pairs_split_fraction"] = round((split_child_kept + split_parent_kept) / pairs, 6) if pairs else 0.0
    res["kept_spans_whose_duration_crosses_end"] = crossing_end
    return res


def filter_frame_us(frame, window: Window, column: str = "startTime"):
    """Restrict a span table to the window on ``column`` (microseconds); returns ``(frame, counts)``.

    Used on G1-T4's live side so that the gate compares like with like on a trimmed case.
    """
    t = frame[column].astype("int64")
    keep = (t >= window.start_us) & (t <= window.end_us)
    counts = {"field": column, "unit": "microseconds", "unit_per_second": US,
              "input": int(len(frame)), "kept": int(keep.sum()),
              "dropped_before_start": int((t < window.start_us).sum()),
              "dropped_after_end": int((t > window.end_us).sum())}
    counts["max_before_start_s"] = round(float((window.start_us - t[t < window.start_us]).max()) / US, 3) \
        if counts["dropped_before_start"] else 0.0
    counts["max_after_end_s"] = round(float((t[t > window.end_us] - window.end_us).max()) / US, 3) \
        if counts["dropped_after_end"] else 0.0
    return frame[keep].reset_index(drop=True), counts


def case_window(case: str | Path) -> Window:
    """The window of an exported case, from its own ``metrics.csv``."""
    return from_metrics_csv(Path(case) / "metrics.csv")


def is_trimmed(case: str | Path) -> bool:
    """Whether this case was exported with the window trim (K40). False for every earlier case."""
    return (Path(case) / TRIM_FILE).exists()


def out_of_window(case: str | Path) -> dict:
    """What, if anything, in a case starts outside its own window -- the check `check_case` runs.

    Reads ``logs.csv``'s ``timestamp`` (ns) and ``traces.csv``'s ``startTime`` (us), never ``time``:
    RE2 writes wall-clock ``HH:MM`` text there (``contracts.py``) while Track B writes epoch
    seconds, so a check on ``time`` would compare different things across the two tracks.
    """
    case = Path(case)
    w = case_window(case)
    res = {"window": w.as_dict()}
    with open(case / "logs.csv", newline="") as f:
        res["logs.csv"] = count_ns(
            (r["timestamp"] for r in csv.DictReader(f) if r.get("timestamp")), w)
    acc = _counts(US)
    with open(case / "traces.csv", newline="") as f:
        for rec in csv.DictReader(f):
            v = rec.get("startTime")
            if v not in (None, ""):
                _count(acc, int(float(v)), w)
    res["traces.csv"] = _close(acc, "startTime", "microseconds")
    res["out_of_window_records"] = sum(
        res[k]["dropped_before_start"] + res[k]["dropped_after_end"] for k in ("logs.csv", "traces.csv"))
    res["bounded"] = res["out_of_window_records"] == 0
    return res


if __name__ == "__main__":  # pragma: no cover - a reader for one case
    import sys
    print(json.dumps(out_of_window(sys.argv[1]), indent=1))
