"""Add the ``sender`` column to a converted Track B case (increment 3; plan section 7 step 2).

* ``traces.csv``: each span's sender is the ``provrca.sender`` the collector attached to the
  resource it arrived in (decided from the TCP connection, never by the client). The map is
  spanID -> sender, built from the same OTLP file(s) ``rcaeval-convert traces`` read.
  **Span ids must be unique**: a span id seen twice in the OTLP input (even with the same sender),
  or twice in ``traces.csv``, is an error, because a spanID-keyed map cannot say which record is
  which (review change 7: duplicate ids from different senders are an attack class, recorded,
  never silently resolved). A row whose span id is not in the map, or whose sender is empty, is an
  error too.
* ``logs.csv`` (optional): the sender of a log line is the stream it was exported from, i.e. the
  kubelet's attribution of the container (``trackb.kubelogs`` already wrote it as
  ``container_name``; the body is never read for it). It is copied, not inferred.

  python -m provrca_bench.trackb.add_sender CASE_DIR OTLP.jsonl [OTLP2.jsonl ...] [--logs]
"""
from __future__ import annotations

import argparse
import collections
import json
import sys
from pathlib import Path

import pandas as pd

from provrca_bench.trackb.otlp import SENDER_KEY, iter_resource_spans


class DuplicateSpanId(ValueError):
    pass


class MissingSender(ValueError):
    pass


def sender_map(paths) -> dict[str, str]:
    seen: dict[str, list[str]] = collections.defaultdict(list)
    for p in paths:
        for _, res, spans in iter_resource_spans(p):
            for s in spans:
                seen[s["spanId"].lower()].append(res.get(SENDER_KEY) or "")
    dups = {k: v for k, v in seen.items() if len(v) > 1}
    if dups:
        sample = dict(list(dups.items())[:5])
        raise DuplicateSpanId(f"{len(dups)} span id(s) occur more than once in the OTLP input, "
                              f"e.g. {sample}")
    return {k: v[0] for k, v in seen.items()}


def add_trace_sender(traces: pd.DataFrame, smap: dict[str, str]) -> pd.DataFrame:
    ids = traces["spanID"].astype(str).str.lower()
    if ids.duplicated().any():
        raise DuplicateSpanId(f"{int(ids.duplicated().sum())} duplicate spanID(s) in traces.csv, "
                              f"e.g. {ids[ids.duplicated()].head(5).tolist()}")
    sender = ids.map(smap)
    missing = sender.map(lambda v: not isinstance(v, str) or v == "")
    if missing.any():
        raise MissingSender(f"{int(missing.sum())} span(s) have no provrca.sender, e.g. "
                            f"{ids[missing].head(5).tolist()}")
    return traces.assign(sender=sender.values)


def add_log_sender(logs: pd.DataFrame) -> pd.DataFrame:
    if logs["container_name"].isna().any() or (logs["container_name"].astype(str) == "").any():
        raise MissingSender("a log line has no container_name (stream identity)")
    return logs.assign(sender=logs["container_name"].values)


def run(case_dir, otlp_paths, logs: bool = False) -> dict:
    case = Path(case_dir)
    t = pd.read_csv(case / "traces.csv", dtype={"spanID": str, "parentSpanID": str,
                                                "traceID": str}, keep_default_na=False,
                    low_memory=False)
    t = add_trace_sender(t, sender_map(otlp_paths))
    t.to_csv(case / "traces.csv", index=False)
    out = {"traces_rows": len(t), "traces_by_sender": t.sender.value_counts().to_dict()}
    if logs:
        lg = pd.read_csv(case / "logs.csv", keep_default_na=False, low_memory=False)
        lg = add_log_sender(lg)
        lg.to_csv(case / "logs.csv", index=False)
        out.update(logs_rows=len(lg), logs_by_sender=lg.sender.value_counts().to_dict())
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("case_dir")
    ap.add_argument("otlp", nargs="+")
    ap.add_argument("--logs", action="store_true")
    a = ap.parse_args(argv)
    try:
        print(json.dumps(run(a.case_dir, a.otlp, a.logs)))
    except (DuplicateSpanId, MissingSender) as e:
        print(f"add_sender: error: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
