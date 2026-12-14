"""G1-T4, pre-conversion equivalence (increment 6; review change 7, decision D6; hardened after the
increments 5-6 post-build review, points 4-6, decisions log 29 Nov item 6).

ProvRCA judges the **pre-conversion stream** (the OTLP/JSON the collector's file exporter wrote,
read here) and the **converted case** (``rcaeval-convert traces`` -> ``trackb.add_sender`` ->
``traces.csv``, read the way the runner reads a task view's traces). The **full judged record** is
compared per spanID and must be identical: verdict, reason, detail, ``r1_reason``, ``r1_detail``,
``r2_reason``, ``r2_detail``, route, role, tier, partner, ``server_us``, ``client_us``,
``server_code``, ``client_code`` (``RECORD_FIELDS``). Comparing (verdict, reason, detail) alone is
not enough: ``rules.combine`` shows R1's reason whenever R1 is ``OK_ENCLOSED``, so a changed client
code that moves only R2 would be invisible. Differences are reported per field. This is judging
after capture, *not* online judging; the thesis calls it pre-conversion equivalence.

**What kind of independence this is.** This reader is an *independent implementation of a shared
specification (RCAEval's converter definitions)*. It shares no parsing code with RCAEval's
converter (``RCAEval.convert.otlp``), ``trackb.otlp`` or ``trackb.add_sender`` and imports none of
them (a unit test parses its imports), but its column definitions -- above all the ``statusCode``
precedence -- are taken from the converter's docstring. So G1-T4 guards against **parsing and
conversion bugs** (a field read wrongly, a unit or rounding slip, rows lost, duplicated or
reordered, a type coerced). It does **not** guard against a lossy specification: anything the
shared definitions throw away (span kind, span status beside a gRPC code, other attributes) is
thrown away on both sides identically, and the equivalence cannot see it. The raw-field
diagnostics (``raw_diagnostics``) look at some of what the specification drops; they are
reported, never part of pass/fail.

The OTLP/JSON encoding read (opentelemetry-proto ``ExportTraceServiceRequest``, protobuf JSON
mapping): ``resourceSpans[] -> scopeSpans[] -> spans[]``, or the legacy (before OTLP 0.15)
``instrumentationLibrarySpans[]`` -- both are read, and a resource carrying both is counted;
ids are hex strings; 64-bit integers (``startTimeUnixNano``, ``intValue``) may be JSON strings or
numbers; enum fields may be names or numbers. The shared column definitions are:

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
file order, and the comparison is per spanID on the multiset of records.

**Negative controls** (``--negative-controls``): on an in-memory copy of the converted table, one
matched pair's server ``statusCode``, then its client ``statusCode``, then its server duration is
altered; each must make the check fail and name the field. A control that is not detected fails
the stream.

  python -m provrca_bench.trackb.live_reader --otlp RAW.jsonl [--traces CASE/traces.csv]
         [--label NAME] [--negative-controls] [--out g1_t4.json]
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

WORDING = ("independent implementation of a shared specification (RCAEval's converter "
           "definitions): guards against parsing and conversion bugs, not against a lossy "
           "specification")

LIVE_COLUMNS = ["spanID", "parentSpanID", "traceID", "serviceName", "sender", "methodName",
                "operationName", "startTime", "duration", "statusCode"]
#: raw OTLP fields the specification drops, kept beside the span table for the diagnostics only
RAW_COLUMNS = ["kind", "otel_status", "grpc_code_raw"]
#: the columns the chain reads (chain.SPAN_COLUMNS plus sender), compared as a diagnostic
CHAIN_COLUMNS = ["parentSpanID", "serviceName", "sender", "methodName", "operationName",
                 "duration", "statusCode"]
VERDICT_KEY = ["verdict", "reason", "detail"]
#: the full judged record (chain.judge_spans), compared field by field
RECORD_FIELDS = VERDICT_KEY + ["r1_reason", "r1_detail", "r2_reason", "r2_detail", "route", "role",
                               "tier", "partner", "server_us", "client_us", "server_code",
                               "client_code"]

_ERROR_STATUS = {2, "2", "STATUS_CODE_ERROR"}
_GRPC_UNKNOWN = 2
_KIND_NAMES = {0: "SPAN_KIND_UNSPECIFIED", 1: "SPAN_KIND_INTERNAL", 2: "SPAN_KIND_SERVER",
               3: "SPAN_KIND_CLIENT", 4: "SPAN_KIND_PRODUCER", 5: "SPAN_KIND_CONSUMER"}
_STATUS_NAMES = {0: "UNSET", 1: "OK", 2: "ERROR", "STATUS_CODE_UNSET": "UNSET",
                 "STATUS_CODE_OK": "OK", "STATUS_CODE_ERROR": "ERROR"}
_SCOPE_CONTAINERS = ("scopeSpans", "instrumentationLibrarySpans")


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


def _kind_name(k) -> str:
    if k is None:
        return "absent"
    if isinstance(k, int) or (isinstance(k, str) and k.isdigit()):
        return _KIND_NAMES.get(int(k), f"unknown:{k}")
    return str(k)


def _status_name(span: dict) -> str:
    st = span.get("status")
    if not st or "code" not in st:
        return "UNSET"
    c = st["code"]
    if isinstance(c, str) and c.isdigit():
        c = int(c)
    return _STATUS_NAMES.get(c, f"unknown:{c}")


def _str(x) -> str:
    return "" if x is None else str(x)


def read_otlp(path: str | Path) -> tuple[pd.DataFrame, dict]:
    """Every span of a collector file (one ExportTraceServiceRequest per line), in file order.

    Returns the span table (``LIVE_COLUMNS``, then ``RAW_COLUMNS`` and ``line``) and counts:
    lines, requests, resources, spans, resources with no ``service.name`` / no ``provrca.sender``,
    and per scope container (``scopeSpans`` / ``instrumentationLibrarySpans``): resources, scopes,
    spans, the scope objects' field-name sets and scope names; plus the JSON types the ``kind``
    and ``status.code`` enums arrived as.
    """
    rows = []
    stats = collections.Counter()
    scope = {c: {"resources": 0, "scopes": 0, "spans": 0,
                 "scope_field_names": collections.Counter(), "scope_names": collections.Counter()}
             for c in _SCOPE_CONTAINERS}
    containers = collections.Counter()
    enc = {"kind": collections.Counter(), "status.code": collections.Counter()}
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
                present = [c for c in _SCOPE_CONTAINERS if c in rs]
                containers["+".join(present) or "none"] += 1
                for c in present:
                    sc = scope[c]
                    sc["resources"] += 1
                    for ss in rs.get(c) or ():
                        sc["scopes"] += 1
                        sc["scope_field_names"][",".join(sorted(ss))] += 1
                        meta = ss.get("scope") or ss.get("instrumentationLibrary") or {}
                        sc["scope_names"][_str(meta.get("name"))] += 1
                        for sp in ss.get("spans") or ():
                            sc["spans"] += 1
                            sattr = _kv(sp.get("attributes"))
                            t0, t1 = _int64(sp["startTimeUnixNano"]), _int64(sp["endTimeUnixNano"])
                            enc["kind"][type(sp.get("kind")).__name__] += 1
                            enc["status.code"][type((sp.get("status") or {}).get("code")).__name__] += 1
                            g = sattr.get("rpc.grpc.status_code")
                            rows.append((
                                _hex(sp.get("spanId")), _hex(sp.get("parentSpanId")),
                                _hex(sp.get("traceId")), _str(service), _str(sender),
                                _str(sattr.get("rpc.method")), _str(sp.get("name")),
                                str(t0 // 1000), str((t1 - t0) // 1000),
                                str(_status_code(sp, sattr)),
                                _kind_name(sp.get("kind")), _status_name(sp), _str(g), n))
    stats = dict(stats)
    stats["spans"] = len(rows)
    stats["resources_by_scope_container"] = dict(containers)
    stats["scope_containers"] = {c: {k: (dict(v.most_common(20)) if isinstance(v, collections.Counter)
                                         else v) for k, v in d.items()} for c, d in scope.items()}
    stats["enum_json_types"] = {k: dict(v) for k, v in enc.items()}
    return pd.DataFrame(rows, columns=LIVE_COLUMNS + RAW_COLUMNS + ["line"]), stats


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
    """The full judged record per row (``RECORD_FIELDS``, as strings), beside its spanID."""
    spans = rows[[c for c in rows.columns if c not in RAW_COLUMNS + ["line"]]].reset_index(drop=True)
    j = judge_spans(spans, cfg, attribution=True, sender_map=sender_map)
    return spans[["spanID"]].assign(**{k: j[k].astype(str).values for k in RECORD_FIELDS})


_US, _RS = "\x1f", "\x1e"


def _per_id(j: pd.DataFrame, fields=RECORD_FIELDS) -> pd.Series:
    """spanID -> its records over ``fields``, sorted and joined (a multiset: one item per row, so a
    duplicated id compares all of its rows)."""
    k = j[fields[0]].astype(str)
    for f in fields[1:]:
        k = k + _US + j[f].astype(str)
    d = pd.DataFrame({"spanID": j.spanID.values, "k": k.values}).sort_values(["spanID", "k"])
    return d.groupby("spanID", sort=False)["k"].agg(_RS.join)


def _records(s: str, fields=RECORD_FIELDS) -> list[dict]:
    return [dict(zip(fields, x.split(_US))) for x in s.split(_RS)]


def _verdict_counts(j: pd.DataFrame) -> dict:
    return {f"{v}/{r}/{d}": int(c) for (v, r, d), c in j.groupby(VERDICT_KEY).size().items()}


def rule_coverage(j: pd.DataFrame) -> dict:
    """What the judged stream exercises (matched pairs = rows with an ``r1_reason``): each rule's
    own reasons, the code pairs, and how many pairs have a non-zero code on either side. Says how
    strong an "identical" result is: identical on pairs that are all 0/0 and OK_ENCLOSED tests
    little of R2."""
    if not {"r1_reason", "r2_reason", "server_code", "client_code"} <= set(j.columns):
        return None
    p = j[j.r1_reason != ""]
    nz = lambda s: ~s.isin(["0", ""])  # noqa: E731
    return {"pairs": int(len(p)),
            "r1": {f"{r}/{d}": int(c) for (r, d), c in p.groupby(["r1_reason", "r1_detail"]).size().items()},
            "r2": {f"{r}/{d}": int(c) for (r, d), c in p.groupby(["r2_reason", "r2_detail"]).size().items()},
            "pairs_server_code_nonzero": int(nz(p.server_code).sum()),
            "pairs_client_code_nonzero": int(nz(p.client_code).sum()),
            "code_pairs_server_client": {f"{s}/{c}": int(n) for (s, c), n in
                                         p.groupby(["server_code", "client_code"]).size().items()}}


def compare(live: pd.DataFrame, conv: pd.DataFrame, limit: int = 20) -> dict:
    """Per spanID, the multiset of full records (``RECORD_FIELDS``) must be equal. Also: per field,
    the joined ids whose multiset of that field's values differs (``field_differences``), and how
    many ids the old (verdict, reason, detail) comparison would have flagged
    (``verdict_key_mismatched``)."""
    fields = [f for f in RECORD_FIELDS if f in live.columns and f in conv.columns]
    a, b = _per_id(live, fields), _per_id(conv, fields)
    only_live = a.index.difference(b.index)
    only_conv = b.index.difference(a.index)
    both = a.index.intersection(b.index)
    eq = (a.reindex(both) == b.reindex(both)).to_numpy()
    bad = both[~eq]
    lb, cb = live[live.spanID.isin(bad)], conv[conv.spanID.isin(bad)]
    per_field = {}
    for f in fields:
        fa, fb = _per_id(lb, [f]).reindex(bad), _per_id(cb, [f]).reindex(bad)
        d = bad[(fa != fb).to_numpy()]
        per_field[f] = {"differ": int(len(d)),
                        "examples": [{"spanID": i, "live": fa[i].split(_RS),
                                      "converted": fb[i].split(_RS)} for i in d[:5]]}
    # a verdict-key difference implies a full-record difference, so only ``bad`` can have one
    va, vb = _per_id(lb, VERDICT_KEY).reindex(bad), _per_id(cb, VERDICT_KEY).reindex(bad)
    examples = []
    for i in bad[:limit]:
        ra, rb = _records(a[i], fields), _records(b[i], fields)
        examples.append({"spanID": i,
                         "fields": [f for f in fields if per_field[f]["differ"] and
                                    sorted(r[f] for r in ra) != sorted(r[f] for r in rb)],
                         "live": ra, "converted": rb})
    return {"fields_compared": fields,
            "span_ids_joined": int(len(both)), "identical": int(eq.sum()),
            "mismatched": int(len(bad)), "only_live": int(len(only_live)),
            "only_converted": int(len(only_conv)),
            "fields_differing": [f for f in fields if per_field[f]["differ"]],
            "field_differences": per_field,
            "verdict_key_mismatched": int((va != vb).sum()),
            "only_live_examples": list(only_live[:limit]),
            "only_converted_examples": list(only_conv[:limit]),
            "mismatch_examples": examples,
            "live_verdicts": _verdict_counts(live), "converted_verdicts": _verdict_counts(conv),
            "live_rule_coverage": rule_coverage(live),
            "converted_rule_coverage": rule_coverage(conv)}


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


# ------------------------------------------------------------------ raw-field diagnostics
def raw_diagnostics(rows: pd.DataFrame, j: pd.DataFrame, limit: int = 10) -> dict:
    """Fields the shared specification drops, against what the chain inferred. Reported only;
    never part of pass/fail.

    * OTLP span ``kind`` against the matcher's role (server / client / none; ``attribution_rejected``
      for spans attribution removed before matching). Inconsistent: a server-role span whose kind
      is not SERVER, a client-role span whose kind is not CLIENT.
    * span ``status.code`` against the gRPC code attribute: ERROR with ``rpc.grpc.status_code`` 0,
      and UNSET/OK with a non-zero ``rpc.grpc.status_code``.
    """
    r = rows.reset_index(drop=True)
    role = j.role.replace("", "attribution_rejected").values
    df = pd.DataFrame({"spanID": r.spanID, "serviceName": r.serviceName,
                       "operationName": r.operationName, "kind": r.kind, "role": role,
                       "otel_status": r.otel_status, "grpc": r.grpc_code_raw,
                       "verdict": j.verdict.values, "reason": j.reason.values})

    def ex(m):
        cols = ["spanID", "serviceName", "operationName", "kind", "role", "otel_status", "grpc",
                "reason"]
        return df.loc[m, cols].head(limit).to_dict("records")

    def by_op(m):
        g = df[m].groupby(["serviceName", "operationName"]).size().sort_values(ascending=False)
        return {f"{s} {o}": int(n) for (s, o), n in g.head(20).items()}

    srv_bad = (df.role == "server") & (df.kind != "SPAN_KIND_SERVER")
    cli_bad = (df.role == "client") & (df.kind != "SPAN_KIND_CLIENT")
    g = pd.to_numeric(df.grpc.where(df.grpc != ""), errors="coerce")
    err0 = (df.otel_status == "ERROR") & (g == 0)
    ok_nz = df.otel_status.isin(["UNSET", "OK"]) & g.notna() & (g != 0)
    err_nogrpc = (df.otel_status == "ERROR") & g.isna()
    return {
        "note": "reported, not failing: fields the shared specification drops",
        "kind_vs_role": {ro: {k: int(n) for k, n in s.items() if n}
                         for ro, s in df.groupby("role")["kind"].value_counts().unstack(fill_value=0)
                         .iterrows()},
        "kind_role_inconsistent": {
            "server_role_kind_not_server": int(srv_bad.sum()),
            "client_role_kind_not_client": int(cli_bad.sum()),
            "by_service_operation": by_op(srv_bad | cli_bad), "examples": ex(srv_bad | cli_bad)},
        "otel_status_counts": {k: int(n) for k, n in df.otel_status.value_counts().items()},
        "status_vs_grpc_code": {
            "error_status_grpc_code_0": int(err0.sum()),
            "error_status_grpc_code_0_by_service_operation": by_op(err0),
            "error_status_grpc_code_0_examples": ex(err0),
            "unset_or_ok_status_grpc_code_nonzero": int(ok_nz.sum()),
            "unset_or_ok_status_grpc_code_nonzero_by_service_operation": by_op(ok_nz),
            "unset_or_ok_status_grpc_code_nonzero_examples": ex(ok_nz),
            "error_status_no_grpc_code": int(err_nogrpc.sum()),
            "error_status_no_grpc_code_by_service_operation": by_op(err_nogrpc)},
    }


# ------------------------------------------------------------------ negative controls
def _control_target(conv: pd.DataFrame, jc: pd.DataFrame):
    """A matched server span with a unique id (and a unique partner), preferring a pair on which
    R1 holds (``OK_ENCLOSED``) and R2 sees 0/0: there the combined reason is R1's, so a client-code
    change moves only R2 -- the case the old (verdict, reason, detail) key could not see."""
    uniq = ~jc.spanID.duplicated(keep=False)
    srv = jc[(jc.role == "server") & (jc.r1_reason != "") & uniq
             & jc.partner.isin(jc.spanID[uniq])]
    for m in (srv[(srv.r1_reason == "OK_ENCLOSED") & (srv.r2_reason == "OK_STATUS")
                  & (srv.server_code == "0") & (srv.client_code == "0")],
              srv[srv.r1_reason == "OK_ENCLOSED"], srv):
        if len(m):
            return m.index[0], m.partner.iloc[0]
    return None, None


def negative_controls(live_j: pd.DataFrame, conv: pd.DataFrame, jc: pd.DataFrame, cfg: Config,
                      smap: dict) -> dict:
    """Alter one matched pair in a copy of the converted table and re-run the comparison. Each
    control must be detected (mismatched > 0) and name its expected field."""
    conv = conv.reset_index(drop=True)
    i, partner = _control_target(conv, jc)
    if i is None:
        return {"ok": False, "note": "no matched pair to alter", "controls": []}
    ci = conv.index[conv.spanID == partner][0]
    target = {"server_spanID": conv.spanID[i], "client_spanID": partner,
              "route": jc.route[i], "record_before": jc.loc[i, RECORD_FIELDS].to_dict()}
    specs = [
        ("server_statusCode", i, "statusCode", "13", "server_code"),
        # 13, not 14: since the 29 Nov table amendment R1 abstains on client 14, which would move R1 too;
        # 13 over server 0 moves only R2 (client_generated_possible), the case the old key missed
        ("client_statusCode", ci, "statusCode", "13", "client_code"),
        ("server_duration", i, "duration", str(int(conv.duration[i]) + 1_000_000), "server_us"),
    ]
    out = []
    for name, row, col, new, field in specs:
        c = conv.copy()
        old = c.at[row, col]
        c.at[row, col] = new
        jm = judge(c, cfg, smap)
        cmp = compare(live_j, jm)
        detected = cmp["mismatched"] > 0
        out.append({"control": name, "row_spanID": c.spanID[row], "column": col,
                    "from": old, "to": new, "expected_field": field,
                    "detected": detected, "fields_differing": cmp["fields_differing"],
                    "verdict_key_mismatched": cmp["verdict_key_mismatched"],
                    "would_old_check_see_it": cmp["verdict_key_mismatched"] > 0,
                    "column_diffs": {k: v["differ"] for k, v in column_diffs(conv, c).items()
                                     if v["differ"]},
                    "converted_record_after": cmp["mismatch_examples"][0]["converted"]
                    if cmp["mismatch_examples"] else None,
                    "ok": detected and field in cmp["fields_differing"]})
    return {"ok": all(x["ok"] for x in out), "target": target, "controls": out}


def load_sender_map(path=TRACKB_SENDER_MAP) -> dict[str, str]:
    m = json.loads(Path(path).read_text())
    if not isinstance(m, dict) or not all(isinstance(k, str) and isinstance(v, str)
                                          for k, v in m.items()):
        raise ValueError(f"{path}: expected a flat JSON object deployment -> trace service")
    return m


def g1_t4(otlp, traces=None, *, label=None, config=TRACKB_CONFIG,
          sender_map=TRACKB_SENDER_MAP, controls: bool = False) -> dict:
    """One stream. ``traces=None``: the live side only (no converted case exists).

    **The window (K40, 13 Dec 2026).** A case exported with the window trim carries only the records
    that start inside its window, so the live side is restricted to the same window before anything
    is compared. The build guide's G1-T4 is *"ProvRCA verdicts on the live span stream and on the
    replayed case are identical for every incident"*: a claim about verdict equality per record,
    which the filter preserves, and the strict ``len(live) == len(conv)`` assertion stays strict. A
    case exported before the trim has no ``window_trim.json``, is not filtered on either side, and
    behaves exactly as it did -- which is why the 41 cases of the first campaign still pass
    unchanged.

    The window is read from the **case's own** ``window_trim.json`` and applied here as a plain
    numeric comparison, rather than by importing ``trackb.window``: this reader must import no Track
    B helper (``test_live_reader_imports_no_converter_code``), because G1-T4 is only worth running
    while its two sides are independent implementations. Reading the artefact is also the stronger
    check -- if the export were to trim to one window and record another, the span counts would
    disagree and this gate would fail, which sharing the function would hide.
    """
    cfg, smap = Config.load(config), load_sender_map(sender_map)
    live, stats = read_otlp(otlp)
    window_filter = None
    if traces is not None:
        marker = Path(traces).parent / "window_trim.json"
        if marker.exists():
            w = json.loads(marker.read_text())["window"]
            lo, hi = int(w["start"]) * 1_000_000, int(w["end"]) * 1_000_000
            t = live.startTime.astype("int64")
            inside = (t >= lo) & (t <= hi)
            window_filter = {"window": w, "field": "startTime", "unit": "microseconds",
                             "input": int(len(live)), "kept": int(inside.sum()),
                             "dropped_before_start": int((t < lo).sum()),
                             "dropped_after_end": int((t > hi).sum())}
            assert (window_filter["kept"] + window_filter["dropped_before_start"]
                    + window_filter["dropped_after_end"] == window_filter["input"])
            live = live[inside].reset_index(drop=True)
    dups = duplicate_ids(live)
    jl = judge(live, cfg, smap)
    out = {"label": label or str(otlp), "what": WORDING,
           "otlp": str(otlp), "traces": str(traces) if traces else None,
           "config": str(config), "config_sha256": cfg.sha256, "sender_map": str(sender_map),
           "otlp_stats": stats, "live_window_filter": window_filter,
           "live_spans_by_sender": live.sender.value_counts().to_dict(),
           "duplicates_live": dups, "raw_diagnostics": raw_diagnostics(live, jl)}
    if traces is None:
        out.update(result="live_only", live_verdicts=_verdict_counts(jl),
                   live_rule_coverage=rule_coverage(jl))
        return out
    conv = read_converted(traces)
    jc = judge(conv, cfg, smap)
    cmp = compare(jl, jc)
    counts = {"otlp_spans": int(len(live)), "traces_rows": int(len(conv)),
              "equal": len(live) == len(conv), "per_id": count_differences(live, conv)}
    out.update(span_counts=counts, duplicates_converted=duplicate_ids(conv.assign(line=-1)),
               equivalence=cmp, column_diffs=column_diffs(live, conv))
    why = []
    if not counts["equal"] or counts["per_id"]["ids"]:
        why.append("span counts differ")
    if cmp["mismatched"]:
        why.append("records differ in " + ", ".join(cmp["fields_differing"]))
    if cmp["only_live"] or cmp["only_converted"]:
        why.append("span ids on one side only")
    if controls:
        out["negative_controls"] = negative_controls(jl, conv, jc, cfg, smap)
        if not out["negative_controls"]["ok"]:
            why.append("a negative control was not detected")
    out["fail_reasons"] = why
    out["result"] = "fail" if why else "pass"
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--otlp", required=True)
    ap.add_argument("--traces", help="the converted case's traces.csv (omit: live side only)")
    ap.add_argument("--label")
    ap.add_argument("--config", default=str(TRACKB_CONFIG))
    ap.add_argument("--sender-map", default=str(TRACKB_SENDER_MAP))
    ap.add_argument("--negative-controls", action="store_true",
                    help="alter one pair's server/client statusCode and duration in memory; "
                         "each must be detected")
    ap.add_argument("--out")
    a = ap.parse_args(argv)
    res = g1_t4(a.otlp, a.traces, label=a.label, config=a.config, sender_map=a.sender_map,
                controls=a.negative_controls)
    text = json.dumps(res, indent=1, default=str)
    if a.out:
        Path(a.out).write_text(text + "\n")
    print(text)
    return 0 if res["result"] in ("pass", "live_only") else 1


if __name__ == "__main__":
    sys.exit(main())
