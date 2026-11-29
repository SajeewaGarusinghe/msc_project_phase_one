"""G1-T4, pre-conversion equivalence (increment 6; review change 7, decision D6).

ProvRCA judges the **pre-conversion stream** (the OTLP/JSON the collector's file exporter wrote,
read here) and the **converted case** (``rcaeval-convert traces`` -> ``trackb.add_sender`` ->
``traces.csv``, read the way the runner reads a task view's traces). The verdicts are compared per
spanID on (verdict, reason, detail) and must be identical. This is judging after capture, *not*
online judging; the thesis calls it pre-conversion equivalence.

Independence (review change 7): this reader shares no parsing code with RCAEval's converter
(``RCAEval.convert.otlp``), ``trackb.otlp`` or ``trackb.add_sender``, and imports none of them. It is
written from the OTLP/JSON encoding (opentelemetry-proto ``ExportTraceServiceRequest``, protobuf
JSON mapping): ``resourceSpans[] -> scopeSpans[] -> spans[]``; ids are hex strings; 64-bit
integers (``startTimeUnixNano``, ``intValue``) may be JSON strings or numbers; enum fields may be
names or numbers. The column definitions it must agree with (``RCAEval/convert/otlp.py``'s
docstring and ``traces.csv``'s meaning) are:

* ``spanID`` / ``parentSpanID`` / ``traceID``: lower-case hex; no parent -> empty;
* ``duration``: integer microseconds, ``floor((end_ns - start_ns) / 1000)``;
* ``statusCode``: the span attribute ``rpc.grpc.status_code`` when present; otherwise, when the
  span status is ERROR, its HTTP status code (``http.response.status_code`` then
  ``http.status_code``) or 2 (gRPC UNKNOWN); otherwise 0;
* ``serviceName``: the resource's ``service.name`` (the claim);
* ``sender``: the resource's ``provrca.sender`` (set by the collector from the connection);
* ``methodName``: the span attribute ``rpc.method`` (empty when absent); ``operationName``: the
  span name.

All columns are strings, as the runner reads ``traces.csv`` (``dtype=str``,
``keep_default_na=False``).

**Duplicate span ids** are an attack class (``chain._pairs`` and the matcher keep the first row of a
duplicated id). They are detected and reported, never dropped: the live table keeps every span in
file order, and the comparison is per spanID on the multiset of verdicts.

  python -m provrca_bench.trackb.live_reader --otlp RAW.jsonl [--traces CASE/traces.csv]
         [--label NAME] [--out g1_t4.json]
"""
from __future__ import annotations

import argparse
import collections
import json
import sys
from pathlib import Path

import pandas as pd

from provrca_bench.provrca.chain import judge_spans
from provrca_bench.provrca.rules import Config

REPO = Path(__file__).resolve().parents[3]
TRACKB_CONFIG = REPO / "config" / "provrca" / "track-b.json"
TRACKB_SENDER_MAP = REPO / "config" / "provrca" / "trackb_sender_map.json"

LIVE_COLUMNS = ["spanID", "parentSpanID", "traceID", "serviceName", "sender", "methodName",
                "operationName", "startTime", "duration", "statusCode"]
#: the columns the chain reads (chain.SPAN_COLUMNS plus sender), compared as a diagnostic
CHAIN_COLUMNS = ["parentSpanID", "serviceName", "sender", "methodName", "operationName",
                 "duration", "statusCode"]
VERDICT_KEY = ["verdict", "reason", "detail"]

_ERROR_STATUS = {2, "2", "STATUS_CODE_ERROR"}
_GRPC_UNKNOWN = 2


# ------------------------------------------------------------------ OTLP/JSON, from the spec
def _any_value(v) -> object:
    """An OTLP ``AnyValue`` (protobuf JSON) as a Python scalar; non-scalars -> None."""
    if not isinstance(v, dict):
        return None
    if "stringValue" in v:
        return str(v["stringValue"])
    if "intValue" in v:              # int64: a JSON string in proto3 JSON, a number from some writers
        return int(str(v["intValue"]), 10)
    if "boolValue" in v:
        return bool(v["boolValue"])
    if "doubleValue" in v:
        return float(v["doubleValue"])
    return None


def _kv(items) -> dict:
    out = {}
    for kv in items or ():
        out[kv["key"]] = _any_value(kv.get("value"))
    return out


def _hex(x) -> str:
    return (x or "").strip().lower()


def _int64(x) -> int:
    return int(str(x), 10)


def _status_code(span: dict, sattr: dict) -> int:
    g = sattr.get("rpc.grpc.status_code")
    if g is not None:
        return int(g)
    st = span.get("status") or {}
    if st.get("code", 0) in _ERROR_STATUS:
        for k in ("http.response.status_code", "http.status_code"):
            if sattr.get(k) is not None:
                return int(sattr[k])
        return _GRPC_UNKNOWN
    return 0


def _str(x) -> str:
    return "" if x is None else str(x)


def read_otlp(path: str | Path) -> tuple[pd.DataFrame, dict]:
    """Every span of a collector file (one ExportTraceServiceRequest per line), in file order.

    Returns the span table (``LIVE_COLUMNS`` plus ``line``) and counts: lines, requests, resources,
    spans, resources with no ``service.name`` / no ``provrca.sender``.
    """
    rows = []
    stats = collections.Counter()
    with open(path, encoding="utf-8") as fh:
        for n, raw in enumerate(fh):
            if not raw.strip():
                continue
            stats["lines"] += 1
            req = json.loads(raw)
            stats["requests"] += 1
            for rs in req.get("resourceSpans") or ():
                stats["resources"] += 1
                rattr = _kv((rs.get("resource") or {}).get("attributes"))
                service = rattr.get("service.name")
                sender = rattr.get("provrca.sender")
                stats["resources_without_service_name"] += service is None
                stats["resources_without_sender"] += sender is None
                for ss in rs.get("scopeSpans") or ():
                    for sp in ss.get("spans") or ():
                        sattr = _kv(sp.get("attributes"))
                        t0, t1 = _int64(sp["startTimeUnixNano"]), _int64(sp["endTimeUnixNano"])
                        rows.append((
                            _hex(sp.get("spanId")), _hex(sp.get("parentSpanId")),
                            _hex(sp.get("traceId")), _str(service), _str(sender),
                            _str(sattr.get("rpc.method")), _str(sp.get("name")),
                            str(t0 // 1000), str((t1 - t0) // 1000),
                            str(_status_code(sp, sattr)), n))
    stats["spans"] = len(rows)
    return pd.DataFrame(rows, columns=LIVE_COLUMNS + ["line"]), dict(stats)


def read_converted(path: str | Path) -> pd.DataFrame:
    """``traces.csv`` exactly as the runner reads a task view's traces (demotion.scope_columns)."""
    return pd.read_csv(path, dtype=str, keep_default_na=False, low_memory=False)


# ------------------------------------------------------------------ checks
def duplicate_ids(rows: pd.DataFrame, limit: int = 20) -> dict:
    """Span ids that occur more than once, split by whether their senders differ (the attack
    class) or not. Nothing is dropped."""
    d = rows[rows.spanID.duplicated(keep=False)]
    groups = d.groupby("spanID", sort=False)
    diff, same, examples = 0, 0, []
    for sid, g in groups:
        senders = g.sender.tolist()
        if len(set(senders)) > 1:
            diff += 1
        else:
            same += 1
        if len(examples) < limit:
            examples.append({"spanID": sid, "senders": senders, "claims": g.serviceName.tolist(),
                             "lines": [int(x) for x in g.line] if "line" in g else None})
    # the duplicate is not resolved here; the chain (matcher, _pairs) keeps the first row
    return {"ids": int(groups.ngroups), "rows": int(len(d)),
            "ids_different_senders": diff, "ids_same_sender": same, "examples": examples}


def judge(rows: pd.DataFrame, cfg: Config, sender_map: dict) -> pd.DataFrame:
    spans = rows.reset_index(drop=True)
    j = judge_spans(spans, cfg, attribution=True, sender_map=sender_map)
    return spans[["spanID"]].assign(**{k: j[k].astype(str).values for k in VERDICT_KEY})


def _per_id(j: pd.DataFrame) -> pd.Series:
    """spanID -> its (verdict, reason, detail) items, sorted and joined (a multiset: one item per
    row, so a duplicated id compares all of its rows)."""
    k = j.verdict + "\x1f" + j.reason + "\x1f" + j.detail
    d = pd.DataFrame({"spanID": j.spanID.values, "k": k.values}).sort_values(["spanID", "k"])
    return d.groupby("spanID", sort=False)["k"].agg("\x1e".join)


def _items(s: str) -> list[list[str]]:
    return [x.split("\x1f") for x in s.split("\x1e")]


def _verdict_counts(j: pd.DataFrame) -> dict:
    return {f"{v}/{r}/{d}": int(c) for (v, r, d), c in j.groupby(VERDICT_KEY).size().items()}


def compare(live: pd.DataFrame, conv: pd.DataFrame, limit: int = 20) -> dict:
    a, b = _per_id(live), _per_id(conv)
    only_live = a.index.difference(b.index)
    only_conv = b.index.difference(a.index)
    both = a.index.intersection(b.index)
    eq = (a.reindex(both) == b.reindex(both)).to_numpy()
    bad = both[~eq]
    examples = [{"spanID": i, "live": _items(a[i]), "converted": _items(b[i])} for i in bad[:limit]]
    return {"span_ids_joined": int(len(both)), "identical": int(eq.sum()),
            "mismatched": int(len(bad)), "only_live": int(len(only_live)),
            "only_converted": int(len(only_conv)),
            "only_live_examples": list(only_live[:limit]),
            "only_converted_examples": list(only_conv[:limit]),
            "mismatch_examples": examples,
            "live_verdicts": _verdict_counts(live), "converted_verdicts": _verdict_counts(conv)}


def count_differences(live: pd.DataFrame, conv: pd.DataFrame, limit: int = 20) -> dict:
    """Span ids whose number of rows differs between the stream and traces.csv (an id on one side
    only counts 0 on the other). Empty exactly when the two hold the same span ids equally often,
    so every count difference is itemised here."""
    a, b = live.spanID.value_counts(), conv.spanID.value_counts()
    ids = a.index.union(b.index)
    a, b = a.reindex(ids, fill_value=0), b.reindex(ids, fill_value=0)
    d = ids[(a != b).to_numpy()]
    return {"ids": int(len(d)), "rows_live_minus_converted": int((a - b).sum()),
            "examples": [{"spanID": i, "live_rows": int(a[i]), "converted_rows": int(b[i])}
                         for i in d[:limit]]}


def column_diffs(live: pd.DataFrame, conv: pd.DataFrame, limit: int = 5) -> dict:
    """Diagnostic: per chain column, spans (unique id on both sides) whose value differs. If
    the verdicts differ, this says which conversion step changed the data."""
    lu = live[~live.spanID.duplicated(keep=False)].set_index("spanID")
    cu = conv[~conv.spanID.duplicated(keep=False)].set_index("spanID")
    ids = lu.index.intersection(cu.index)
    out = {}
    for c in CHAIN_COLUMNS:
        if c not in cu.columns:
            out[c] = {"differ": None, "note": "column absent from traces.csv"}
            continue
        x, y = lu.loc[ids, c].astype(str), cu.loc[ids, c].astype(str)
        d = ids[(x != y).values]
        out[c] = {"differ": int(len(d)),
                  "examples": [{"spanID": i, "live": x[i], "converted": y[i]} for i in d[:limit]]}
    return out


def load_sender_map(path=TRACKB_SENDER_MAP) -> dict[str, str]:
    m = json.loads(Path(path).read_text())
    if not isinstance(m, dict) or not all(isinstance(k, str) and isinstance(v, str)
                                          for k, v in m.items()):
        raise ValueError(f"{path}: expected a flat JSON object deployment -> trace service")
    return m


def g1_t4(otlp, traces=None, *, label=None, config=TRACKB_CONFIG,
          sender_map=TRACKB_SENDER_MAP) -> dict:
    """One stream. ``traces=None``: the live side only (no converted case exists)."""
    cfg, smap = Config.load(config), load_sender_map(sender_map)
    live, stats = read_otlp(otlp)
    dups = duplicate_ids(live)
    jl = judge(live, cfg, smap)
    out = {"label": label or str(otlp), "otlp": str(otlp), "traces": str(traces) if traces else None,
           "config": str(config), "config_sha256": cfg.sha256, "sender_map": str(sender_map),
           "otlp_stats": stats, "live_spans_by_sender": live.sender.value_counts().to_dict(),
           "duplicates_live": dups}
    if traces is None:
        out.update(result="live_only", live_verdicts=_verdict_counts(jl))
        return out
    conv = read_converted(traces)
    jc = judge(conv, cfg, smap)
    cmp = compare(jl, jc)
    counts = {"otlp_spans": int(len(live)), "traces_rows": int(len(conv)),
              "equal": len(live) == len(conv), "per_id": count_differences(live, conv)}
    out.update(span_counts=counts, duplicates_converted=duplicate_ids(conv.assign(line=-1)),
               equivalence=cmp, column_diffs=column_diffs(live, conv))
    ok = (counts["equal"] and counts["per_id"]["ids"] == 0 and cmp["mismatched"] == 0
          and cmp["only_live"] == 0 and cmp["only_converted"] == 0)
    out["result"] = "pass" if ok else "fail"
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--otlp", required=True)
    ap.add_argument("--traces", help="the converted case's traces.csv (omit: live side only)")
    ap.add_argument("--label")
    ap.add_argument("--config", default=str(TRACKB_CONFIG))
    ap.add_argument("--sender-map", default=str(TRACKB_SENDER_MAP))
    ap.add_argument("--out")
    a = ap.parse_args(argv)
    res = g1_t4(a.otlp, a.traces, label=a.label, config=a.config, sender_map=a.sender_map)
    text = json.dumps(res, indent=1, default=str)
    if a.out:
        Path(a.out).write_text(text + "\n")
    print(text)
    return 0 if res["result"] in ("pass", "live_only") else 1


if __name__ == "__main__":
    sys.exit(main())
